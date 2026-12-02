"""Observable behavior for reasoned selection and bounded evidence acquisition."""
from __future__ import annotations

import json
import hashlib
from argparse import Namespace
from pathlib import Path
import sys
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/recommend-papers/scripts"))
from recommend_service import cli, metadata, pipeline, storage


@pytest.mark.parametrize(("mode", "has_report"), [
    ("codex_fast_three_batches", False), ("codex_fast_batches", True),
])
def test_run_search_and_child_expose_only_current_native_evidence(tmp_path, monkeypatch, mode, has_report):
    monkeypatch.setattr(storage, "WORK_ROOT", tmp_path)
    monkeypatch.setattr(storage, "RUNS_ROOT", tmp_path)
    monkeypatch.setattr(cli, "RUNS_ROOT", tmp_path)
    run = storage.create_run()
    storage.update_run(run, stage="reading_complete", status="complete")
    batches = []
    for number in (1, 2):
        manifest = run / f"codex_fast_batch_{number}.json"
        result = run / f"codex_fast_batch_{number}_results.json"
        batches.append({"batch_id": number, "manifest_path": str(manifest), "result_path": str(result)})
        storage.write_json(manifest, batches[-1])
    note = Path(batches[0]["result_path"])
    storage.write_json(note, [{"identity": "doi:10.test/paper", "decisive_evidence": ["Fig. 2"]}])
    obsolete = run / "codex_fast_batch_3_results.json"
    storage.write_json(obsolete, [{"identity": "unassigned"}])
    storage.write_json(run / "reading_mode.json", {"mode": mode})
    storage.write_json(run / "codex_fast_batches.json", {"status": "ready", "reading_mode": mode, "batches": batches})
    if has_report:
        (run / "recommendations.md").write_text("Earlier report")

    listing = cli._execute(Namespace(command="runs", query="", limit=1))["runs"][0]["available_artifacts"]
    child = cli.initialize_run(parent_run_dir=run)
    for artifacts in (listing, child["continuation"]["available_parent_artifacts"]):
        assert "codex_fast_batches.json" in artifacts and "codex_fast_batch_1.json" in artifacts
        assert Path(artifacts[note.name]).read_bytes() == note.read_bytes()
        assert Path(batches[1]["result_path"]).name not in artifacts and obsolete.name not in artifacts
        assert ("recommendations.md" in artifacts) == has_report


@pytest.mark.parametrize("mode", ["codex_fast_batches", "external_claude_per_paper"])
def test_exact_read_lookup_skips_newer_inventory_and_other_papers(tmp_path, monkeypatch, capsys, mode):
    monkeypatch.setattr(cli, "RUNS_ROOT", tmp_path)
    monkeypatch.setattr(storage, "WORK_ROOT", tmp_path)
    identity = "doi:10.test/paper"
    for name, stage in [("01", "reading_complete"), ("02", "reading_complete"), ("03", "metadata_complete")]:
        run = tmp_path / name
        storage.write_json(run / "run.json", {"run_id": name, "status": "complete", "stage": stage})
        storage.write_json(run / "metadata.json", {"papers": [{"identity": identity}]})
        storage.write_json(run / "reading_mode.json", {"mode": mode})
        actual_id = "doi:10.test/paper2" if name == "02" else identity
        if mode == "codex_fast_batches":
            note = run / 'codex_fast_batch_1_results.json'
            storage.write_json(note, [{"identity": actual_id}])
            storage.write_json(run / 'codex_fast_batches.json', {"status": "ready", "reading_mode": mode, "batches": [{"result_path": str(note)}]})
        else:
            note = run / 'read.md'
            note.write_text('historical study note')
            storage.write_json(run / 'read_artifacts.json', {"items": [{"identity": actual_id, "read_path": str(note)}]})
    assert cli.main(["runs", "--read-paper", "10.TEST/PAPER", "--limit", "1"]) == 0
    result, = json.loads(capsys.readouterr().out)["runs"]
    assert result["run_id"] == "01" and result["paper_identity"] == identity
    assert Path(result["note_path"]).is_file() and Path(result["note_path"]).parent == tmp_path / "01"


def test_metadata_keeps_query_provenance_after_merge_without_mutating_sources(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "WORK_ROOT", tmp_path)
    run = tmp_path / "run"
    run.mkdir()
    storage.write_json(run / "run.json", {"run_id": "run", "status": "active"})
    fields = ["FIRST_PDATE", "FIRST_IDATE", "UPDATE_DATE"]
    plan = {"request_scope": {"user_specified_time": True, "user_specified_channels": True, "as_of_date": "2026-11-17"},
            "workflow": {"mode": "focused", "stop_after": "metadata", "research_question": "Which queries add relevant work?", "rationale": "Check complementary discovery", "allow_partial_sources": True},
            "channel_decisions": [{"channel": "europepmc", "decision": "include", "reason": "Index discovery"}],
            "sources": [{"type": "europepmc", "query": "protein", "date_field": field, "start_date": "2026-11-01", "end_date": "2026-11-17"} for field in fields]}
    storage.write_json(run / "plan.json", plan)
    records = [metadata.normalize({"title": f"Study {i}", "abstract": "Primary abstract", "identifiers": {"doi": f"10.test/{i}"}, "discovery_source_indices": [99]}, "europepmc") for i in range(3)]
    raw_before = json.dumps(records, sort_keys=True)
    def fetch(spec, **kwargs):
        if spec["date_field"] == "UPDATE_DATE":
            raise RuntimeError("Source temporarily unavailable")
        rows = records[:2] if spec["date_field"] == "FIRST_PDATE" else records[1:]
        return rows, {"status": "cache_hit", "details": {"status": "complete"}}
    with patch.object(pipeline, "fetch_source", side_effect=fetch):
        result = pipeline.run_metadata(run / "plan.json", run)
    by_id = {row["identity"]: row for row in result["papers"]}
    assert by_id["doi:10.test/0"]["discovery_source_indices"] == [1]
    assert by_id["doi:10.test/1"]["discovery_source_indices"] == [1, 2]
    assert by_id["doi:10.test/2"]["discovery_source_indices"] == [2]
    assert json.dumps(records, sort_keys=True) == raw_before
    assert result["status"] == "complete_with_gaps"
    summary = cli._compact_metadata_result(result)
    assert [row["date_field"] for row in summary["source_receipts"]] == fields
    assert summary["source_receipts"][2]["status"] == "error"


@pytest.fixture
def research_run(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "WORK_ROOT", tmp_path)
    run = tmp_path / "research"
    run.mkdir()
    plan = {"workflow": {"stop_after": "reading", "research_question": "Which methods generalize?"}}
    papers = [{"identity": f"doi:10.test/{i}", "identifiers": {"doi": f"10.test/{i}"},
               "title": f"Paper {i}", "metadata": {}} for i in (1, 2)]
    storage.write_json(run / "run.json", {"run_id": "research", "status": "active"})
    storage.write_json(run / "plan.json", plan)
    storage.write_json(run / "metadata.json", {"status": "complete", "papers": papers,
                       "plan_fingerprint": storage.stable_hash(plan), "metadata_fingerprint": "meta",
                       "source_receipts": [{"status": "complete", "index": 1}]})
    selection = run / "selection.json"
    storage.write_json(selection, {"selections": [{"identity": "doi:10.test/1", "decision": "read",
                       "reason": "Independent generalization assessment"}]})
    return run, selection


def test_reasoned_selection_preserves_unreviewed_and_frozen_inventory(research_run):
    run, selection = research_run
    before = (run / "metadata.json").read_bytes()
    result = pipeline.select_papers(run, selection)
    assert result["actual_count"] == 1
    assert result["unreviewed_identities"] == ["doi:10.test/2"]
    assert "metadata_score" not in result["decisions"][0]
    assert (run / "metadata.json").read_bytes() == before


@pytest.mark.parametrize("endpoint", ["reading", "recommendation"])
def test_selected_evidence_survives_resolution_and_missing_fulltext(research_run, endpoint):
    run, selection = research_run
    plan = storage.read_json(run / "plan.json")
    plan["workflow"]["stop_after"] = endpoint
    storage.write_json(run / "plan.json", plan)
    meta = storage.read_json(run / "metadata.json")
    meta["plan_fingerprint"] = storage.stable_hash(plan)
    storage.write_json(run / "metadata.json", meta)
    reasons = ["Check the measured effect", "Check independent reproduction"]
    papers = meta["papers"]
    storage.write_json(selection, {"selections": [{"identity": p["identity"], "decision": "read", "reason": why}
                                                   for p, why in zip(papers, reasons)]})
    pipeline.select_papers(run, selection)
    text_file = run / "source.txt"
    text_file.write_text("The primary study reports its own measurements.")
    # Resolved source records do not carry the run-specific reasons.
    items = [{"index": 1, "identity": papers[0]["identity"], "paper": papers[0], "status": "ready",
              "full_text_available": True, "text_path": str(text_file)},
             {"index": 2, "identity": papers[1]["identity"], "paper": papers[1],
              "status": "temporarily_unavailable", "full_text_available": False}]
    with patch.object(pipeline, "acquire_many", return_value={"status": "complete_with_gaps", "items": items,
                                                              "requested_count": 2, "full_text_ready_count": 1}):
        result = cli._execute(Namespace(command="fulltext", run_dir=run, workers=1, candidates=None))
    expected = {"selected_count": 2, "available_count": 1, "missing": [{"identity": papers[1]["identity"],
                "title": papers[1]["title"], "status": "temporarily_unavailable", "selection_reason": reasons[1],
                "doi_url": "https://doi.org/10.test/2"}]}
    assert result["fulltext_coverage"] == expected and result["source_gaps"] == []
    batch = cli._execute(Namespace(command="prepare-codex-reads", run_dir=run, batch_count=None))
    assert batch["fulltext_coverage"] == expected
    assigned, = batch["batches"][0]["items"]
    assert assigned["selection_reason"] == reasons[0]
    # Older acquisitions already have these receipts; exposing them needs no new fetch or reread.
    document = storage.read_json(run / "full_text_results.json")
    acquired = document["items"][0]
    if endpoint == "reading":
        source = {"pmcid": "PMC123", "xml_url": "https://www.ebi.ac.uk/europepmc/webservices/rest/PMC123/fullTextXML"}
        acquired.update(text_kind="xml", attempts={"xml": [{"kind": "europepmc_fulltext_xml", "accepted": True,
                                                            "pmcid": "PMC123", "url": source["xml_url"]}]})
    else:
        source = {"pmcid": "PMC123", "version": 2, "is_manuscript": True,
                  "metadata_url": "https://pmc-oa-opendata.s3.amazonaws.com/metadata/PMC123.2.json"}
        acquired.update(text_kind="pdf", attempts={"pdf": [{"accepted": False, "pmc_source": {"version": 1}},
                                                            {"accepted": True, "pmc_source": source}]})
    storage.write_json(run / "full_text_results.json", document)
    updated = cli._execute(Namespace(command="prepare-codex-reads", run_dir=run, batch_count=None))["batches"][0]["items"][0]
    assert updated["pmc_source"] == source and assigned["reading_input_id"] == updated["reading_input_id"]
    card = {"identity": assigned["identity"], "title": assigned["title"], "batch_id": 1,
            "reading_input_id": assigned["reading_input_id"], "full_text_path": str(text_file),
            "summary": "Author evaluation", "decisive_evidence": ["Methods"], "limitations": ["One study"],
            "borrowable_elements": ["Measurement"], "confidence": "One source"}
    storage.write_json(Path(batch["batches"][0]["result_path"]), [card])
    if endpoint == "reading":
        result = pipeline.finish_stage(run, endpoint)
        assert result["item_count"] == 1 and result["report_path"] is None
    else:
        evidence = run / "cards.jsonl"
        evidence.write_text(json.dumps({**card, "match_score": 8, "transferability_score": 7, "final_score": 15,
                                        "recommendation_status": "recommend", "quality_assessment": "Bounded"}) + "\n")
        assert pipeline.finalize(run, evidence, None)["fulltext_coverage"] == expected
        report = run / "ranked.md"
        report.write_text(papers[0]["title"] + "\n" + "One original is available. " * 12)
        result = pipeline.complete(run, report)
    assert result["fulltext_coverage"] == expected


def test_missing_acquisition_status_is_not_treated_as_complete(research_run):
    run, selection = research_run
    meta = storage.read_json(run / "metadata.json")
    del meta["status"]
    storage.write_json(run / "metadata.json", meta)
    with pytest.raises(ValueError, match="incomplete"):
        pipeline.select_papers(run, selection)


def test_identity_collision_is_explicit_and_does_not_hide_other_records(research_run):
    run, selection = research_run
    meta = storage.read_json(run / "metadata.json")
    meta["papers"].append({**meta["papers"][0], "title": "Conflicting work", "identifiers": {"doi": "10.test/1", "pmid": "other"}})
    storage.write_json(run / "metadata.json", meta)
    with pytest.raises(ValueError, match="ambiguous"):
        pipeline.select_papers(run, selection)
    storage.write_json(selection, {"selections": [{"identity": "doi:10.test/2", "decision": "read", "reason": "Independent unaffected record"}]})
    result = pipeline.select_papers(run, selection)
    assert result["actual_count"] == 1
    assert len(result["unresolved_identity_conflicts"]["doi:10.test/1"]) == 2


@pytest.mark.parametrize("entries", [
    [{"identity": "doi:unknown", "decision": "read", "reason": "Important"}],
    [{"identity": "doi:10.test/1", "decision": "read", "reason": ""}],
    [{"identity": "doi:10.test/1", "decision": "read", "reason": "Important"}] * 2,
])
def test_selection_rejects_invalid_identity_or_missing_reason(research_run, entries):
    run, selection = research_run
    storage.write_json(selection, {"selections": entries})
    with pytest.raises(ValueError):
        pipeline.select_papers(run, selection)
    assert not (run / "shortlist.json").exists()


def test_source_failure_is_disclosed_not_relabelled_complete(research_run):
    run, selection = research_run
    meta = storage.read_json(run / "metadata.json")
    meta.update(status="complete_with_gaps", source_receipts=[{"status": "complete", "index": 1},
                 {"status": "error", "index": 2, "message": "Service unavailable"}])
    storage.write_json(run / "metadata.json", meta)
    with pytest.raises(ValueError, match="incomplete"):
        pipeline.select_papers(run, selection)
    plan = storage.read_json(run / "plan.json")
    plan["workflow"]["allow_partial_sources"] = True
    storage.write_json(run / "plan.json", plan)
    meta["plan_fingerprint"] = storage.stable_hash(plan)
    storage.write_json(run / "metadata.json", meta)
    result = pipeline.select_papers(run, selection)
    assert result["source_gaps"][0]["index"] == 2
    assert storage.read_json(run / "metadata.json")["status"] == "complete_with_gaps"


def test_metadata_endpoint_can_preserve_report_with_explicit_source_gap(research_run):
    run, _ = research_run
    plan = storage.read_json(run / "plan.json")
    plan["workflow"].update(stop_after="metadata", allow_partial_sources=True)
    storage.write_json(run / "plan.json", plan)
    meta = storage.read_json(run / "metadata.json")
    meta.update(status="complete_with_gaps", plan_fingerprint=storage.stable_hash(plan),
                source_receipts=[{"index": 1, "status": "complete"}, {"index": 2, "status": "error"}])
    storage.write_json(run / "metadata.json", meta)
    report = run / "draft.md"
    report.write_text("Verified evidence from source 1; source 2 remains unavailable. Not exhaustive.")
    result = pipeline.finish_stage(run, "metadata", report)
    assert result["source_gaps"][0]["index"] == 2
    assert (run / "recommendations.md").read_text().strip() == report.read_text()
    assert storage.read_json(run / "metadata.json")["status"] == "complete_with_gaps"


def test_inspect_distinguishes_planned_gaps_from_stale_completed_source(research_run):
    run, _ = research_run
    plan = storage.read_json(run / "plan.json")
    plan["workflow"]["allow_partial_sources"] = True
    storage.write_json(run / "plan.json", plan)
    meta = storage.read_json(run / "metadata.json")
    meta.update(status="complete_with_gaps", plan_fingerprint=storage.stable_hash(plan),
                source_receipts=[{"index": 1, "status": "error", "source": {"type": "europepmc"}}])
    storage.write_json(run / "metadata.json", meta)
    audit = cli._metadata_reuse_audit(run)
    assert audit["usable_with_gaps"] and not audit["reusable"]
    meta["source_receipts"][0]["status"] = "complete"
    storage.write_json(run / "metadata.json", meta)
    audit = cli._metadata_reuse_audit(run)
    assert not audit["usable_with_gaps"] and not audit["reusable"]


def test_public_candidates_reach_acquisition_without_changing_shortlist(research_run):
    run, selection = research_run
    pipeline.select_papers(run, selection)
    before = (run / "shortlist.json").read_bytes()
    entries = [{"url": "https://example.org/paper.pdf", "source_url": "https://example.org/article", "doi": "10.test/1"}]
    candidate_file = run / "public-candidates.json"
    storage.write_json(candidate_file, {"doi:10.test/1": entries})
    def acquire(papers, directory, workers):
        assert papers[0]["metadata"]["public_fulltext_candidates"] == entries
        return {"status": "complete_with_gaps", "items": [], "requested_count": 1, "full_text_ready_count": 0}
    with patch.object(pipeline, "acquire_many", side_effect=acquire):
        pipeline.run_fulltext(run, 1, candidate_file)
    assert (run / "shortlist.json").read_bytes() == before


def test_unknown_candidate_identity_rejected_before_network(research_run):
    run, selection = research_run
    pipeline.select_papers(run, selection)
    candidate_file = run / "public-candidates.json"
    storage.write_json(candidate_file, {"doi:not-selected": []})
    with patch.object(pipeline, "acquire_many") as acquire:
        with pytest.raises(ValueError, match="shortlisted"):
            pipeline.run_fulltext(run, 1, candidate_file)
        acquire.assert_not_called()


def test_cli_summary_keeps_status_counts_and_path_not_whole_abstracts(tmp_path):
    result = cli._compact_stage_result({"status": "complete", "actual_count": 2,
              "papers": [{"abstract": "Very long source text"}],
              "unreviewed_identities": ["a", "b"]}, tmp_path, "shortlist.json")
    assert result["actual_count"] == 2 and result["unreviewed_count"] == 2
    assert "papers" not in result
    assert Path(result["artifact_path"]).name == "shortlist.json"


def test_candidate_inventory_keeps_partial_status_and_missing_abstracts(tmp_path, capsys):
    path = tmp_path / "metadata.json"
    path.write_text(json.dumps({"status": "complete_with_gaps", "papers": [
        {"identity": "first", "title": "One"},
        {"identity": "second", "abstract": "", "discovery_source_indices": [1, 2]}]}))
    assert cli.main(["candidates", str(path), "--offset", "1"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["inventory_status"] == "complete_with_gaps" and result["matched"] == 2
    assert result["next_offset"] is None
    assert result["candidates"] == [{"identity": "second", "abstract": "", "discovery_source_indices": [1, 2]}]
    assert cli.main(["candidates", str(path), "--offset", "3"]) == 2


def test_cached_edition_matches_full_abstracts_and_requires_the_requested_edition(tmp_path, monkeypatch, capsys):
    from types import SimpleNamespace

    path = tmp_path / "2025.json"
    path.write_text(json.dumps({"year": 2025, "fetched_at": "2025-12-04", "receipt": {"status": "complete"},
        "papers": [{"title": "A different name", "abstract": "A draft-model experiment."},
                   {"title": "Speculative decoding", "abstract": "Another study."},
                   {"title": "Draft models", "abstract": ""}]}))
    ch = SimpleNamespace(kind="conference", metadata_cache_path=lambda spec: path,
                         validate_cache=lambda data, spec: (spec["years"] == [data["year"]], {"reason": "wrong year"}))
    monkeypatch.setattr(cli, "channel_for_spec", lambda spec: ch)
    command = ["candidates", "icml:2025", "--match", "draft model", "speculative decoding", "--limit", "1"]
    assert cli.main(command) == 0
    first = json.loads(capsys.readouterr().out)
    assert (first["searched_records"], first["matched"], first["without_full_abstract"]) == (3, 2, 1)
    assert first["candidates"][0]["title"] == "A different name" and first["snapshot_as_of"] == "2025-12-04"
    assert cli.main([*command, "--offset", str(first["next_offset"])]) == 0
    assert json.loads(capsys.readouterr().out)["candidates"][0]["title"] == "Speculative decoding"
    assert cli.main([*command, "--match", "different name"]) == 0
    narrowed = json.loads(capsys.readouterr().out)
    assert narrowed["searched_records"] == 3 and narrowed["matched"] == 1
    assert narrowed["candidates"][0]["title"] == "A different name"
    assert cli.main(["candidates", "icml:2026", "--match", "draft model"]) == 2
    assert "wrong year" in json.loads(capsys.readouterr().out)["message"]


def test_candidate_comparison_keeps_revisions_excerpts_and_unread_repeats(tmp_path, capsys):
    same = {"identity": "arxiv_id:1", "title": "A", "abstract": "Full text", "url": "https://arxiv.org/abs/1v1"}
    changed = {**same, "url": "https://arxiv.org/abs/1v2"}
    excerpt = {"mcp_id": "acl:1", "title": "A", "abstract_excerpt": "Full text"}
    uncertain = {"identity": "title:a", "title": "A", "abstract": "Full text"}
    prior, current = tmp_path / "prior.json", tmp_path / "current.json"
    prior.write_text(json.dumps({"papers": [{**same, "mcp_id": "arxiv:local-key"}, excerpt, uncertain]}))
    current.write_text(json.dumps({"papers": [same, changed, excerpt, uncertain, {**same, "abstract": "Revised"}]}))
    command = ["candidates", str(current), "--prior", str(prior), "--limit", "4"]
    assert cli.main(command) == 0
    first = json.loads(capsys.readouterr().out)
    assert (first["new_or_unconfirmed"], first["repeated_records"], first["matched"]) == (4, 1, 5)
    assert first["candidates"] == [changed, excerpt, uncertain, {**same, "abstract": "Revised"}]
    assert cli.main([*command, "--offset", str(first["next_offset"])]) == 0
    last = json.loads(capsys.readouterr().out)
    assert last["candidates"] == [same] and last["next_offset"] is None
    assert cli.main(["candidates", str(current), "--prior", str(tmp_path / "missing")]) == 2


def test_candidate_remainder_uses_full_inventory_and_exact_frozen_keys(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(storage, "WORK_ROOT", tmp_path)
    path = tmp_path / "inventory.json"
    batch1, batch2 = tmp_path / "batch1.json", tmp_path / "batch2.json"
    rows = [
        {"identity": "openreview_id:abc", "identifiers": {"openreview_id": "AbC"},
         "title": "Shared title", "abstract": "A benchmark.", "url": "https://openreview.net/forum?id=AbC"},
        {"identity": "arxiv_id:123", "title": "Shared title", "abstract": "Earlier benchmark.", "url": "https://arxiv.org/abs/123v1"},
        {"mcp_id": "acl:123", "title": "Other route", "abstract": "A test beyond the keyword."},
        {"identity": "unrelated", "title": "Unrelated task"},
        {"identity": "excerpt", "title": "Short record", "abstract_excerpt": "Preliminary result."},
    ]
    storage.write_json(path, {"status": "partial", "papers": rows})
    before = path.read_bytes()
    storage.write_json(batch1, {"selections": [{"identity": rows[0]["identity"], "decision": "read", "reason": "Contains the comparison"}]})
    storage.write_json(batch2, [{"identity": "unrelated", "decision": "exclude", "reason": "Different endpoint"},
                                {"identity": "excerpt", "decision": "defer", "reason": "Need original methods"}])
    command = ["candidates", str(path), "--remaining", str(batch1), str(batch2)]
    assert cli.main([*command, "--match", "benchmark"]) == 0
    narrowed = json.loads(capsys.readouterr().out)
    assert narrowed["screening"] == {"inventory_records": 5, "read": 1, "defer": 1, "exclude": 1, "unreviewed": 2}
    assert narrowed["inventory_status"] == "partial" and narrowed["searched_records"] == 2
    assert narrowed["matched"] == 1 and narrowed["candidates"][0]["abstract"] == rows[1]["abstract"]
    assert cli.main([*command, "--limit", "1", "--prior", str(path)]) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["screening"] == narrowed["screening"] and first["repeated_records"] == 2
    assert cli.main([*command, "--offset", str(first["next_offset"])]) == 0
    last = json.loads(capsys.readouterr().out)
    assert last["candidates"] == [{**rows[2], "identity": "acl:123"}] and last["next_offset"] is None
    assert cli.main(["candidates", str(path), "--remaining"]) == 0
    assert json.loads(capsys.readouterr().out)["screening"]["unreviewed"] == 5
    assert path.read_bytes() == before


def test_candidate_remainder_never_collapses_conflicting_versions(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(storage, "WORK_ROOT", tmp_path)
    path, batch = tmp_path / "papers.json", tmp_path / "batch.json"
    shared = {"identity": "arxiv_id:100", "title": "Same title"}
    rows = [{**shared, "url": "https://arxiv.org/abs/100v1", "abstract": "First version"},
            {**shared, "url": "https://arxiv.org/abs/100v2", "abstract": "Changed result"},
            {"identity": "another", "title": "A separate paper"}]
    storage.write_json(path, {"papers": rows})
    storage.write_json(batch, [{"identity": "another", "decision": "exclude", "reason": "Different question"}])
    assert cli.main(["candidates", str(path), "--remaining", str(batch)]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["screening"]["ambiguous_identities"] == [shared["identity"]]
    assert result["candidates"] == rows[:2] and result["screening"]["unreviewed"] == 2
    for key, message in [(shared["identity"], "ambiguous"), ("not-in-inventory", "unknown")]:
        storage.write_json(batch, [{"identity": key, "decision": "exclude", "reason": "Different question"}])
        assert cli.main(["candidates", str(path), "--remaining", str(batch), "--match", "no match"]) == 2
        assert message in json.loads(capsys.readouterr().out)["message"]


def test_candidate_remainder_rejects_conflicting_batches_and_unreasoned_decisions(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(storage, "WORK_ROOT", tmp_path)
    path, batch1, batch2 = (tmp_path / name for name in ("papers.json", "a.json", "b.json"))
    storage.write_json(path, {"papers": [{"identity": "paper", "abstract": "Source abstract"}]})
    first = {"identity": "paper", "decision": "defer", "reason": "Inspect original figure"}
    storage.write_json(batch1, [first])
    assert cli.main(["candidates", str(path), "--remaining", str(batch1)]) == 0
    deferred = json.loads(capsys.readouterr().out)
    assert deferred["screening"] == {"inventory_records": 1, "read": 0, "defer": 1, "exclude": 0, "unreviewed": 0}
    assert deferred["candidates"] == [] and deferred["next_offset"] is None
    storage.write_json(batch2, [{**first, "decision": "read", "reason": "Inspect figure now"}])
    assert cli.main(["candidates", str(path), "--remaining", str(batch1), str(batch2)]) == 2
    assert "duplicate identity" in json.loads(capsys.readouterr().out)["message"]
    for entry in [{**first, "reason": "  "}, {**first, "decision": "maybe"}]:
        storage.write_json(batch2, [entry])
        assert cli.main(["candidates", str(path), "--remaining", str(batch2)]) == 2
        assert "specific reason" in json.loads(capsys.readouterr().out)["message"]


def test_follow_up_returns_reasons_for_reads_and_open_questions(tmp_path, capsys):
    inventory = tmp_path / "pool.json"
    decisions = tmp_path / "screen.json"
    inventory.write_text(json.dumps({"papers": [
        {"identity": k, "title": k, "abstract": "Common abstract", "url": "https://example.org/" + k}
        for k in ("a", "b", "c", "d")]}))
    decisions.write_text(json.dumps({"selections": [
        {"identity": "a", "decision": "read", "reason": "对比不同教师的SFT结果和预算。"},
        {"identity": "b", "decision": "defer", "reason": "Check the historical teacher."},
        {"identity": "c", "decision": "exclude", "reason": "Different research question."}]}))
    args = ["candidates", str(inventory), "--follow-up", str(decisions)]
    assert cli.main(args) == 0
    page = json.loads(capsys.readouterr().out)
    assert [(row["identity"], row["screening_decision"]) for row in page["candidates"]] == [("a", "read"), ("b", "defer")]
    assert page["screening"] == {"inventory_records": 4, "read": 1, "defer": 1, "exclude": 1, "unreviewed": 1}
    assert cli.main([*args, "--match", "teacher"]) == 0
    row, = json.loads(capsys.readouterr().out)["candidates"]
    assert row["url"].endswith("/b") and row["selection_reason"] == "Check the historical teacher."
    assert cli.main([*args, "--match", "教师", "--match", "SFT"]) == 0
    assert [r["identity"] for r in json.loads(capsys.readouterr().out)["candidates"]] == ["a"]
    assert cli.main([*args, "--match", "SF"]) == 0
    assert json.loads(capsys.readouterr().out)["matched"] == 0


def test_native_reading_does_not_require_recommendation_scores(tmp_path):
    source = tmp_path / "paper.txt"
    source.write_text("Primary evidence")
    card = {"identity": "paper", "batch_id": 1, "full_text_path": str(source),
            "title": "Paper", "summary": "Evidence", "decisive_evidence": ["Result"],
            "limitations": ["Limited scope"], "borrowable_elements": ["Method"], "confidence": "bounded"}
    assert pipeline._fast_card_valid(card, card, 1)
    assert not pipeline._fast_card_valid({**card, "batch_id": 2}, card, 1)
    expected = {**card, "full_text_sha256": hashlib.sha256(source.read_bytes()).hexdigest()}
    source.write_text("A different document replaced the source")
    assert not pipeline._fast_card_valid(card, expected, 1)


def test_fulltext_command_signals_an_empty_acquisition():
    summary = {"status": "complete_with_gaps", "requested_count": 3, "full_text_ready_count": 0}
    assert cli._command_exit_code("fulltext", summary) == 2
    assert cli._command_exit_code("fulltext", {**summary, "full_text_ready_count": 1}) == 0
