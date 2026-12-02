"""Completion must check present evidence and preserve pending local corrections."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

import test_reading_quality as fixtures
from recommend_service import pipeline, reading_artifacts, storage


@pytest.fixture
def reading_case():
    case = fixtures.ReadingQualityTests()
    case.setUp()
    try:
        yield case
    finally:
        case.doCleanups()


@pytest.mark.parametrize("preference", [None, "auto", "codex", "codex_fast"])
def test_direct_reading_needs_no_external_call_or_saved_report(reading_case, preference):
    run, item = reading_case.make_pdf_run()
    plan = storage.read_json(run / "plan.json")
    plan["workflow"].pop("reading_preference")
    if preference is not None:
        plan["workflow"]["reading_preference"] = preference
    storage.write_json(run / "plan.json", plan)
    metadata = storage.read_json(run / "metadata.json")
    metadata["plan_fingerprint"] = storage.stable_hash(plan)
    storage.write_json(run / "metadata.json", metadata)
    with patch.object(fixtures.claude_reads, "claude_status") as authenticate, \
            patch.object(fixtures.claude_reads, "_run_one") as external_read:
        batches = reading_artifacts.prepare_fast_batches(run)
        assert batches["batch_count"] == 1 and batches["authorization"] == "native_selected"
        with pytest.raises(ValueError, match="external_claude"):
            reading_artifacts.prepare_reads(run)
        with pytest.raises(ValueError, match="external_claude"):
            fixtures.claude_reads.run_claude_reads(run)
        card = {"identity": item["identity"], "batch_id": 1, "title": item["paper"]["title"],
                "reading_input_id": batches["batches"][0]["items"][0]["reading_input_id"],
                "full_text_path": item["text_path"], "summary": "Evidence for the question",
                "decisive_evidence": ["Methods: 28/40"], "limitations": ["One task"],
                "borrowable_elements": ["Method"], "confidence": "Limited to these data"}
        storage.write_json(Path(batches["batches"][0]["result_path"]), [card])
        result = pipeline.finish_stage(run, "reading")
        assert result["status"] == "complete" and result["report_path"] is None
        assert not (run / "recommendations.md").exists()
        authenticate.assert_not_called()
        external_read.assert_not_called()


def prepare(case, endpoint, *, native=False):
    run, item = case.make_pdf_run()
    plan = storage.read_json(run / "plan.json")
    plan["workflow"]["stop_after"] = "reading" if endpoint == "finish" else "recommendation"
    if native:
        plan["workflow"].update(reading_preference="codex_fast", user_disabled_claude=True)
    storage.write_json(run / "plan.json", plan)
    metadata = storage.read_json(run / "metadata.json")
    metadata["plan_fingerprint"] = storage.stable_hash(plan)
    storage.write_json(run / "metadata.json", metadata)
    shortlist = storage.read_json(run / "shortlist.json")
    shortlist["metadata_fingerprint"] = metadata["metadata_fingerprint"]
    storage.write_json(run / "shortlist.json", shortlist)
    fulltext = storage.read_json(run / "full_text_results.json")
    fulltext["shortlist_fingerprint"] = storage.stable_hash(shortlist)
    storage.write_json(run / "full_text_results.json", fulltext)
    card = {"identity": item["identity"], "title": item["paper"]["title"],
            "full_text_path": item["text_path"], "match_score": 8, "transferability_score": 7,
            "final_score": 15, "summary": "Measured evidence", "decisive_evidence": "Methods: 28/40",
            "limitations": "One task", "borrowable_elements": "Method", "confidence": "bounded",
            "recommendation_status": "recommend", "quality_assessment": "Supported in this task"}
    if native:
        batches = reading_artifacts.prepare_fast_batches(run)
        card["batch_id"] = 1
        card["reading_input_id"] = batches["batches"][0]["items"][0]["reading_input_id"]
        storage.write_json(Path(batches["batches"][0]["result_path"]), [card])
        queued = None
    else:
        queued = reading_artifacts.prepare_reads(run)["pending"][0]
        case.finish_reader(queued)
        assert reading_artifacts.validate_reads(run)["status"] == "complete"
        card["read_path"] = queued["read_path"]
    evidence = run / "cards.jsonl"
    evidence.write_text(json.dumps(card) + "\n")
    report = run / "report.md"
    report.write_text("A Test Paper\n" + "Evidence and limitations are described for the present task. " * 8)
    if endpoint == "complete":
        pipeline.finalize(run, evidence, None)
    return run, item, queued, evidence, report


def finish(endpoint, run, evidence, report):
    if endpoint == "finish":
        return pipeline.finish_stage(run, "reading", report)
    if endpoint == "finalize":
        return pipeline.finalize(run, evidence, None)
    return pipeline.complete(run, report)


@pytest.mark.parametrize("endpoint", ["finish", "finalize", "complete"])
@pytest.mark.parametrize("damage", ["text", "pdf", "note"])
def test_external_completion_rejects_changed_bytes(reading_case, endpoint, damage):
    run, item, queued, evidence, report = prepare(reading_case, endpoint)
    path = Path(item["text_path"] if damage == "text" else item["pdf_path"] if damage == "pdf" else queued["read_path"])
    path.write_bytes(path.read_bytes() + b"\nChanged evidence.\n")
    before = {p: p.read_bytes() for p in (Path(queued["receipt_path"]), reading_case.root / "read-cache/read.md")}
    with pytest.raises(ValueError):
        finish(endpoint, run, evidence, report)
    assert storage.read_json(run / "run.json").get("status") != "complete"
    assert all(path.read_bytes() == content for path, content in before.items())


@pytest.mark.parametrize("endpoint", ["finish", "finalize", "complete"])
@pytest.mark.parametrize("damage", ["text", "pdf"])
def test_native_completion_rejects_changed_bytes(reading_case, endpoint, damage):
    run, item, _, evidence, report = prepare(reading_case, endpoint, native=True)
    path = Path(item["text_path"] if damage == "text" else item["pdf_path"])
    path.write_bytes(path.read_bytes() + b"\nChanged evidence.\n")
    with pytest.raises(ValueError):
        finish(endpoint, run, evidence, report)
    assert storage.read_json(run / "run.json").get("status") != "complete"


@pytest.mark.parametrize("endpoint", ["finish", "finalize", "complete"])
def test_reprepare_cannot_certify_stale_native_card(reading_case, endpoint):
    run, item, _, evidence, report = prepare(reading_case, endpoint, native=True)
    batch = storage.read_json(run / "codex_fast_batches.json")["batches"][0]
    result = Path(batch["result_path"])
    original = result.read_bytes()
    old_card, = storage.read_json(result)
    source = Path(item["text_path"])
    source.write_text(source.read_text().replace("28 hits", "2 hits"))
    batch = reading_artifacts.prepare_fast_batches(run)["batches"][0]
    assert next(run.glob("codex_fast_batch_1_results.*.prior.json")).read_bytes() == original
    assert storage.read_json(result) == []
    # Even if an old card is explicitly submitted via JSONL, restored into the
    # result path, or already present in a ranking, it must not complete.
    storage.write_json(result, [old_card])
    with pytest.raises(ValueError):
        finish(endpoint, run, evidence, report)
    new_card = {**old_card, "reading_input_id": batch["items"][0]["reading_input_id"], "decisive_evidence": "Methods: 2/40"}
    assert new_card["reading_input_id"] != old_card["reading_input_id"]
    storage.write_json(result, [new_card])
    evidence.write_text(json.dumps(new_card) + "\n")
    if endpoint == "complete":
        pipeline.finalize(run, evidence, None)
    completed = finish(endpoint, run, evidence, report)
    assert completed.get("status") == "complete" or completed.get("read_and_scored_count") == 1


@pytest.mark.parametrize("change", ["pdf", "question", "source_notice"])
def test_native_card_binding_tracks_pdf_question_and_source(reading_case, change):
    run, item, _, _, _ = prepare(reading_case, "finish", native=True)
    old = storage.read_json(run / "codex_fast_batches.json")["batches"][0]
    if change == "pdf":
        Path(item["pdf_path"]).write_bytes(b"Replacement figure")
    elif change == "question":
        plan = storage.read_json(run / "plan.json")
        plan["workflow"]["research_question"] = "What did the corrected figure show?"
        storage.write_json(run / "plan.json", plan)
        metadata = storage.read_json(run / "metadata.json")
        metadata["plan_fingerprint"] = storage.stable_hash(plan)
        storage.write_json(run / "metadata.json", metadata)
    else:
        fulltext = storage.read_json(run / "full_text_results.json")
        fulltext["items"][0]["paper"]["metadata"]["is_retracted"] = True
        storage.write_json(run / "full_text_results.json", fulltext)
    new = reading_artifacts.prepare_fast_batches(run)["batches"][0]
    assert old["items"][0]["reading_input_id"] != new["items"][0]["reading_input_id"]
    assert not storage.read_json(Path(new["result_path"]))
    with pytest.raises(ValueError):
        pipeline.finish_stage(run, "reading")


def test_reprepare_keeps_matching_native_cards_and_preserves_unbound_draft(reading_case):
    run, item, _, _, _ = prepare(reading_case, "finish", native=True)
    source2 = run / "second.txt"
    source2.write_text("The second paper")
    paper2 = {**item["paper"], "title": "Another paper"}
    fulltext = storage.read_json(run / "full_text_results.json")
    fulltext["items"].append({**item, "index": 2, "identity": "doi:10.test/other", "paper": paper2, "text_path": str(source2)})
    storage.write_json(run / "full_text_results.json", fulltext)
    batch = reading_artifacts.prepare_fast_batches(run)["batches"][0]
    result = Path(batch["result_path"])
    card, = storage.read_json(result)
    # Draft supplied in the legacy format, with no document/context binding.
    other = {**card, "identity": "doi:10.test/other", "title": paper2["title"], "full_text_path": str(source2)}
    del other["reading_input_id"]
    storage.write_json(result, [card, other])
    reading_artifacts.prepare_fast_batches(run)
    assert storage.read_json(result) == [card]
    assert storage.read_json(next(run.glob("*.prior.json"))) == [card, other]
    with pytest.raises(ValueError):
        pipeline.finish_stage(run, "reading")


def test_identical_native_reprepare_preserves_notes_and_completed_ranking(reading_case):
    run, _, _, _, report = prepare(reading_case, "complete", native=True)
    manifest = (run / "codex_fast_batches.json").read_bytes()
    batch = storage.read_json(run / "codex_fast_batches.json")["batches"][0]
    result = Path(batch["result_path"])
    original = result.read_bytes()
    reading_artifacts.prepare_fast_batches(run)
    assert result.read_bytes() == original
    assert (run / "codex_fast_batches.json").read_bytes() == manifest
    assert not list(run.glob("*.prior.json"))
    assert pipeline.complete(run, report)["status"] == "complete"


@pytest.mark.parametrize("changed_file", ["text_path", "pdf_path"])
def test_native_reprepare_requires_reacquisition_of_replaced_bytes(reading_case, changed_file):
    run, item, _, _, _ = prepare(reading_case, "finish", native=True)
    fulltext = storage.read_json(run / "full_text_results.json")
    fulltext["items"][0].update(text_sha256=reading_artifacts._file_sha256(Path(item["text_path"])),
                                pdf_sha256=reading_artifacts._file_sha256(Path(item["pdf_path"])))
    storage.write_json(run / "full_text_results.json", fulltext)
    batch, = reading_artifacts.prepare_fast_batches(run)["batches"]
    result = Path(batch["result_path"])
    old_card = result.read_bytes()
    original = Path(item[changed_file])
    original.write_bytes(original.read_bytes() + b"\nChanged locally\n")
    with pytest.raises(ValueError, match="reacquire the original"):
        reading_artifacts.prepare_fast_batches(run)
    assert result.read_bytes() == old_card


@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("endpoint", ["finish", "finalize", "complete"])
def test_unchanged_reading_can_complete(reading_case, endpoint, native):
    run, _, _, evidence, report = prepare(reading_case, endpoint, native=native)
    result = finish(endpoint, run, evidence, report)
    assert result.get("status") == "complete" or result.get("read_and_scored_count") == 1


@pytest.mark.parametrize("endpoint", ["finish", "finalize", "complete"])
def test_native_completion_rejects_another_papers_title(reading_case, endpoint):
    run, _, _, evidence, report = prepare(reading_case, endpoint, native=True)
    if endpoint == "complete":
        path = run / "final_ranking.json"
        payload = storage.read_json(path)
        payload["ranking"][0]["title"] = "An unrelated study"
        storage.write_json(path, payload)
    else:
        batch = storage.read_json(run / "codex_fast_batches.json")["batches"][0]
        card = storage.read_json(Path(batch["result_path"]))[0]
        card["title"] = "An unrelated study"
        if endpoint == "finish":
            storage.write_json(Path(batch["result_path"]), [card])
        else:
            evidence.write_text(json.dumps(card) + "\n")
    with pytest.raises(ValueError):
        finish(endpoint, run, evidence, report)
    assert storage.read_json(run / "run.json").get("status") != "complete"


@pytest.mark.parametrize("native", [False, True])
def test_completion_rejects_changed_question(reading_case, native):
    run, _, _, evidence, report = prepare(reading_case, "complete", native=native)
    plan = storage.read_json(run / "plan.json")
    plan["workflow"]["research_question"] = "What is the clinical evidence?"
    storage.write_json(run / "plan.json", plan)
    metadata = storage.read_json(run / "metadata.json")
    metadata["plan_fingerprint"] = storage.stable_hash(plan)
    storage.write_json(run / "metadata.json", metadata)
    with pytest.raises(ValueError):
        pipeline.complete(run, report)


@pytest.mark.parametrize("native", [False, True])
def test_completion_rejects_missing_ranked_identity(reading_case, native):
    run, _, _, _, report = prepare(reading_case, "complete", native=native)
    ranking = storage.read_json(run / "final_ranking.json")
    ranking["ranking"] = []
    storage.write_json(run / "final_ranking.json", ranking)
    with pytest.raises(ValueError):
        pipeline.complete(run, report)


@pytest.mark.parametrize("native", [False, True])
def test_completion_rejects_unranked_recommendation(reading_case, native):
    run, _, _, _, report = prepare(reading_case, "complete", native=native)
    ranking = storage.read_json(run / "final_ranking.json")
    ranking["recommendations"][0]["identity"] = "doi:10.test/unread-paper"
    storage.write_json(run / "final_ranking.json", ranking)
    with pytest.raises(ValueError, match="recommendations do not match"):
        pipeline.complete(run, report)


@pytest.mark.parametrize("native", [False, True])
def test_duplicate_acquired_identity_cannot_prepare_reading(reading_case, native):
    run, _, _, _, _ = prepare(reading_case, "finish", native=native)
    fulltext = storage.read_json(run / "full_text_results.json")
    fulltext["items"].append(fulltext["items"][0])
    storage.write_json(run / "full_text_results.json", fulltext)
    with pytest.raises(ValueError, match="unique, nonempty"):
        (reading_artifacts.prepare_fast_batches if native else reading_artifacts.prepare_reads)(run)


def test_new_valid_read_requires_reranking(reading_case):
    run, _, queued, _, report = prepare(reading_case, "complete")
    reading_case.finish_reader(queued, source_line="- **来源：** Science，2026-09-12 在线发表，已核对正文。")
    assert reading_artifacts.validate_reads(run)["status"] == "complete"
    with pytest.raises(ValueError, match="Reading evidence changed"):
        pipeline.complete(run, report)


def test_edited_aggregate_cannot_complete(reading_case):
    run, _, _, _, report = prepare(reading_case, "complete")
    aggregate = run / "read.md"
    aggregate.write_text(aggregate.read_text() + "\nUnverified final claim.\n")
    with pytest.raises(ValueError, match="Aggregated read.md changed"):
        pipeline.complete(run, report)


def test_local_scientific_correction_survives_prepare_and_remains_unverified(reading_case):
    run, _, queued, _, _ = prepare(reading_case, "finish")
    note = Path(queued["read_path"])
    receipt = Path(queued["receipt_path"])
    corrected = note.read_text().replace("实验显示性能提升。", "原图核对：图7c为0.493，原笔记0.491有误。")
    note.write_text(corrected)
    before_receipt = receipt.read_bytes()
    cache = reading_case.root / "read-cache/read.md"
    before_cache = cache.read_bytes()
    for _ in range(2):
        prepared = reading_artifacts.prepare_reads(run)
        assert prepared["restored_count"] == 0
        assert prepared["pending_count"] == 1
        pending = prepared["pending"][0]
        assert pending["reading_task"] == "question_update"
        assert "local_note_changed_requires_review" in pending["update_reasons"]
        assert Path(pending["prior_read_path"]).read_text() == corrected
        assert "未经核验的本地修改" in Path(pending["prompt_path"]).read_text()
    assert receipt.read_bytes() == before_receipt
    assert reading_artifacts.validate_reads(run)["status"] == "blocked"
    assert cache.read_bytes() == before_cache
    assert note.read_text() == corrected


def test_unreceipted_local_note_is_preserved_as_pending_input(reading_case):
    run, _, queued, _, _ = prepare(reading_case, "finish")
    note = Path(queued["read_path"])
    note.write_text("Local source correction awaiting review.\n")
    Path(queued["receipt_path"]).unlink()
    prepared = reading_artifacts.prepare_reads(run)
    assert prepared["restored_count"] == 0
    assert prepared["pending_count"] == 1
    assert note.read_text() == "Local source correction awaiting review.\n"


@pytest.mark.parametrize("changed_context", [None, "question", "source"])
def test_new_reader_correction_precedes_older_cache_before_validation(reading_case, changed_context):
    run, _, queued, _, _ = prepare(reading_case, "finish")
    note = Path(queued["read_path"])
    receipt = Path(queued["receipt_path"])
    cache = reading_case.root / "read-cache/read.md"
    old_cache = cache.read_bytes()
    corrected = note.read_text().replace("实验显示性能提升。", "原文方法部分报告：40个候选中有28个命中，不能写成全部命中。")
    note.write_text(corrected)
    pending = reading_artifacts.prepare_reads(run)["pending"][0]
    with patch.object(fixtures, "_read_markdown", return_value=corrected):
        reading_case.finish_reader(pending)
    validation = reading_artifacts.validate_reads(run, persist=False)
    assert validation["status"] == "complete"
    assert validation["scientific_claims_verified"] is False
    current_note, current_receipt = note.read_bytes(), receipt.read_bytes()
    assert current_note != old_cache
    assert cache.read_bytes() == old_cache

    if changed_context == "question":
        plan = storage.read_json(run / "plan.json")
        plan["workflow"]["research_question"] = "Which results transfer to a new task?"
        storage.write_json(run / "plan.json", plan)
        metadata = storage.read_json(run / "metadata.json")
        metadata["plan_fingerprint"] = storage.stable_hash(plan)
        storage.write_json(run / "metadata.json", metadata)
    elif changed_context == "source":
        fulltext = storage.read_json(run / "full_text_results.json")
        fulltext["items"][0]["paper"]["metadata"]["is_retracted"] = True
        storage.write_json(run / "full_text_results.json", fulltext)

    for _ in range(2):
        prepared = reading_artifacts.prepare_reads(run)
        assert prepared["pending_count"] == (1 if changed_context else 0)
        if changed_context:
            update = prepared["pending"][0]
            assert update["reading_task"] == "question_update"
            assert Path(update["prior_read_path"]) == note
        else:
            assert prepared["restored"][0]["cache"] == "local"
        assert note.read_bytes() == current_note
        assert receipt.read_bytes() == current_receipt
        assert cache.read_bytes() == old_cache

    validation = reading_artifacts.validate_reads(run)
    assert validation["status"] == ("blocked" if changed_context else "complete")
    assert validation["scientific_claims_verified"] is False
    assert cache.read_bytes() == (old_cache if changed_context else current_note)
