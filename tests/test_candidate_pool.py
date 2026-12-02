"""Frozen local discovery inventories use exactly the acquired source records."""
import json
import sys
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/recommend-papers/scripts"))
from recommend_service import cli


def save(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def invoke(capsys, args, exit_code=0):
    assert cli.main(list(map(str, args))) == exit_code
    return json.loads(capsys.readouterr().out)


def test_real_cli_views_and_duplicate_source_names(tmp_path, capsys):
    row = {"identity": "arxiv_id:A", "title": "Target", "abstract": "Evidence", "url": "https://example/A"}
    rows = [row, {**row, "identity": "arxiv_id:B", "title": "Other"}, {**row, "identity": "arxiv_id:C"}]
    proof = {"status": "complete", "snapshot_as_of": "2026-03-01", "count": 3,
             "scope": {"search_query": "(ti:test) AND submittedDate:[202501010000 TO 202512312359]"},
             "exhaustion_proof": "opensearch_total_results_reached"}
    inventory = save(tmp_path / "meta.json", {"channel": "arxiv", "receipt": proof, "papers": rows})
    args = ["candidates", inventory, "--limit", 1]
    page = invoke(capsys, args)
    topic = save(tmp_path / "arxiv" / "query.json", {
        **{k: v for k, v in page.items() if k not in ("inventory_status", "snapshot_as_of")},
        "source": "arxiv", "status": "complete", "snapshot_as_of": proof["snapshot_as_of"], "query": "ti:test",
        "exhaustion_proof": proof["exhaustion_proof"]})
    filtered = save(tmp_path / "icml" / "query.json", invoke(capsys, [*args, "--match", "target", "--offset", 1]))
    pool = tmp_path / "pool.json"
    totals = invoke(capsys, ["pool", topic, filtered, "--output", pool])
    assert [(i["kind"], i["records"]) for i in totals["inputs"]] == [("topic_snapshot", 3), ("candidate_page", 1)]
    sources = json.loads(pool.read_text())["inputs"]
    assert [i["path"] for i in sources] == list(map(str, [topic, filtered]))
    assert sources[1]["scope"]["match_groups"] == [["target"]]
    assert sources[1]["scope"]["offset"] == 1
    separate = tmp_path / "page.json"
    invoke(capsys, ["pool", filtered, "--output", separate])
    assert [r["identity"] for r in json.loads(separate.read_text())["papers"]] == ["arxiv_id:C"]

    for key, replacement in [("snapshot_as_of", "old"), ("query", "ti:other"), ("matched", 2), ("metadata_path", "missing.json"),
                             ("candidates", [{**page["candidates"][0], "title": "Wrong snapshot"}])]:
        changed = save(tmp_path / "bad.json", {**json.loads(topic.read_text()), key: replacement})
        rejected = tmp_path / "reject.json"
        error = invoke(capsys, ["pool", changed, "--output", rejected], 2)
        assert str(changed) in error["message"] and not rejected.exists()


def test_freeze_exact_observations_and_screen_variants(tmp_path, capsys):
    row = {"identity": "shared", "title": "Same", "abstract": "Original", "url": "https://example/article"}
    weak = {"title": "Title only"}
    original = save(tmp_path / "a.json", {"source": "one", "papers": [row, weak]})
    variants = [{**row, "metadata": {"is_retracted": True}}, {**row, "version": "2"}, {**row, "abstract": "Changed"}]
    other = save(tmp_path / "b.json", {"source": "one", "papers": [row, *variants, weak]})
    third = save(tmp_path / "c.json", {"source": "two", "papers": [row]})
    pool = tmp_path / "pool.json"
    summary = invoke(capsys, ["pool", original, other, third, "--output", pool])
    assert (summary["input_records"], summary["pooled_records"]) == (8, 7)
    snapshot = json.loads(pool.read_text())
    first, second, last = snapshot["inputs"]
    assert (first["only_here"], first["shared"], second["new_records"], last["only_here"]) == (1, 1, 4, 1)
    assert first["pool_rows"][0] == second["pool_rows"][0] != last["pool_rows"][0]
    rows = snapshot["papers"]
    assert len({r["identity"] for r in rows}) == 7
    assert sum(r.get("source_identity") == "shared" for r in rows) == 5
    assert sum(r.get("metadata", {}).get("is_retracted", False) for r in rows) == 1
    ledger = save(tmp_path / "decisions.json", [{"identity": rows[0]["identity"], "decision": "read", "reason": "Checks the control"}])
    left = invoke(capsys, ["candidates", pool, "--remaining", ledger, "--match", "Same"])
    assert left["screening"]["unreviewed"] == 6 and left["matched"] == 4
    for existing in (pool, original):
        before = existing.read_bytes()
        invoke(capsys, ["pool", original, "--output", existing], 2)
        assert existing.read_bytes() == before


def test_datacite_query_matches_share_only_identical_pinned_records(tmp_path, capsys):
    def paper(arxiv_id, version=""):
        ids = {"arxiv_id": arxiv_id}
        if version:
            ids["arxiv_versioned_id"] = arxiv_id + version
        return {"identity": "arxiv_id:" + arxiv_id, "identifiers": ids, "title": "Same title",
                "abstract": "Same abstract", "url": "https://arxiv.org/abs/" + arxiv_id + version}

    def words(row):
        return {**row, "query_match": "words_only"}

    a = paper("2511.00001", "v1")
    b = paper("2511.00002", "v2")
    unpinned = paper("2511.00003")
    first = save(tmp_path / "first.json", {"source": "datacite-arxiv", "papers": [words(a), b, words(unpinned)]})
    second = save(tmp_path / "second.json", {"source": "datacite-arxiv", "papers": [
        a, words(b), unpinned, words(paper("2511.00001", "v2")), words({**a, "metadata": {"is_retracted": True}})]})
    other = save(tmp_path / "other.json", {"source": "arxiv", "papers": [words(a)]})
    pool = tmp_path / "pool.json"
    invoke(capsys, ["pool", first, second, other, "--output", pool])
    frozen = json.loads(pool.read_text())
    one, two, three = frozen["inputs"]
    assert frozen["input_records"] == 9 and frozen["pooled_records"] == 7
    assert one["pool_rows"] == [1, 2, 3] and one["words_only_input_rows"] == [1, 3]
    assert two["pool_rows"] == [1, 2, 4, 5, 6] and two["words_only_input_rows"] == [2, 4, 5]
    assert three["pool_rows"] == [7]
    assert (one["shared"], one["only_here"], two["shared"], two["only_here"]) == (2, 1, 2, 3)
    assert ["query_match" in row for row in frozen["papers"]] == [False, False, True, False, True, True, True]


def test_original_locators_and_source_status_survive_candidate_page_pooling(tmp_path, capsys):
    paper_url = "https://openreview.net/forum?id=AbCde"
    ids = {"openreview_id": "AbCde"}
    record = {"title": "Solver", "abstract": "Comparison", "identity": "openreview_id:abcde",
              "identifiers": ids, "mcp_id": "icml:2025:remote-key", "url": "https://icml.cc/virtual/2025/poster/1",
              "venue": "ICML", "year": 2025, "metadata": {"official_paper_url": paper_url, "decision": "Accept (poster)",
              "official_title_variant_match": {"registered_title": "Revised title", "identity_gate": "exact_doi"}}}
    submission = {"title": "A submission", "identity": "openreview_submission:Example", "metadata": {
        "publication_stage": "submission", "submission_status": "withdrawn", "snapshot_as_of": "2026-11-20"}}
    journal = {"title": "An article", "identity": "doi:10.1234/example", "metadata": {
        "publication_status": "published", "is_retracted": True, "is_preprint": False}}
    inventory = save(tmp_path / "export.json", {"papers": [record, submission, journal]})
    page = invoke(capsys, ["candidates", inventory])
    original, withdrawn, retracted = page["candidates"]
    assert original == {**{k: v for k, v in record.items() if k != "metadata"}, **record["metadata"]}
    assert withdrawn == {"title": submission["title"], "identity": submission["identity"], **submission["metadata"]}
    assert retracted == {"title": journal["title"], "identity": journal["identity"], **journal["metadata"]}

    pool = tmp_path / "pool.json"
    invoke(capsys, ["pool", save(tmp_path / "page.json", page), "--output", pool])
    assert invoke(capsys, ["candidates", pool])["candidates"] == page["candidates"]


def test_ranked_and_partial_pages_do_not_expand(tmp_path, capsys):
    row = {"title": "Page hit", "url": "https://doi.org/10.1234/x"}
    page = save(tmp_path / "c.json", {"source": "crossref", "registry_total": 999, "returned": 2, "shown": 1,
                                      "next_cursor": "keep", "candidates": [row]})
    taste = save(tmp_path / "t.json", {"papers": [row], "total_matches": 120, "pagination_complete": False,
                                      "source_contributions": {"icml": {"only_here": 119, "unresolved": 1}},
                                      "coverage_complete": False, "page_counts": [1], "status": "partial"})
    result = invoke(capsys, ["pool", page, taste, "--output", tmp_path / "pool.json"])
    first, second = result["inputs"]
    assert first["kind"] == "ranked_page" and first["scope"]["next_cursor"] == "keep"
    assert first["scope"]["registry_total"] == 999 and first["records"] == 1
    assert second["scope"]["pagination_complete"] is False and second["records"] == 1
    assert second["scope"]["source_contributions"]["icml"]["only_here"] == 119
    save(taste, {**json.loads(taste.read_text()), "pagination_complete": True})
    assert "pagination counts" in invoke(capsys, ["pool", taste, "--output", tmp_path / "bad"], 2)["message"]


def test_keyword_priority_pages_the_entire_unjudged_inventory(tmp_path, capsys):
    rows = [{"identity": str(i), "title": t, "abstract": a} for i, (t, a) in enumerate([
        ("Older", "Cold item"), ("Adjacent task", ""), ("Both", "Invalid ID"), ("Newer", "New item"),
        ("Cold item", "Semantic code"), ("Already read", "Semantic code")])]
    inv = save(tmp_path / "inventory.json", {"papers": rows})
    prior = save(tmp_path / "prior.json", {"papers": rows[:1]})
    done = save(tmp_path / "decisions.json", [{"identity": "5", "decision": "read", "reason": "Verified result"}])
    args = ["candidates", inv, "--prior", prior, "--remaining", done, "--first", "cold item", "new item",
            "--first", "semantic code", "--limit", 2]
    first = invoke(capsys, args)
    assert first["priority_bands"] == [{"groups_matched": 2, "offset": 0, "records": 1},
                                        {"groups_matched": 1, "offset": 1, "records": 2},
                                        {"groups_matched": 0, "offset": 3, "records": 2}]
    assert first["matched"] == first["screening"]["unreviewed"] == 5
    all_rows = first["candidates"]
    for offset in (2, 4):
        all_rows += invoke(capsys, [*args, "--offset", offset])["candidates"]
    assert [r["identity"] for r in all_rows] == ["4", "3", "0", "1", "2"]


def test_prior_promotes_status_or_pdf_changes_without_changing_paper_identity(tmp_path, capsys):
    def entry(i, status, revision, timestamp):
        return {"identity": f"note:{i}", "title": "Same title", "abstract": "Unchanged abstract",
                "metadata": {"submission_status": status, "pdf_revision": revision, "snapshot_as_of": timestamp}}
    old = [entry(i, "under_review", "original", "October") for i in range(3)]
    prior = save(tmp_path / "october.json", {"papers": old})
    current = save(tmp_path / "november.json", {"papers": [entry(0, "under_review", "original", "November"),
                        entry(1, "withdrawn", "original", "November"), entry(2, "under_review", "edited", "November")]})
    view = invoke(capsys, ["candidates", current, "--prior", prior])
    assert [r["identity"] for r in view["candidates"]] == ["note:1", "note:2", "note:0"]
    assert view["new_or_unconfirmed"] == 2 and view["repeated_records"] == 1
    assert view["candidates"][0]["submission_status"] == "withdrawn"
    assert view["candidates"][1]["pdf_revision"] == "edited"


def test_screen_preserves_abstracts_and_measured_ranges_with_resumable_decisions(tmp_path, capsys):
    rows = [
        {"identity": "a", "title": "Baseline", "abstract": "Observed.\n" + "界" * 4210 + " Late exception.",
         "attachments": [{"kind":"supplement","url":"https://example.org/supp.pdf"}]},
        {"identity": "b", "title": "Narrow lead", "abstract_excerpt": "Only an excerpt.",
         "identifiers": {"openreview_id": "N0teId"}, "pdf_url":"https://example.org/paper.pdf"},
        {"identity": "c", "title": "Withdrawn", "metadata": {"submission_status": "withdrawn"}},
        {"identity": "d", "title": "Control", "abstract": "Paired observations."}]
    src = save(tmp_path / "pool.json", {"status": "partial", "papers": rows})
    decisions = tmp_path / "decisions.jsonl"
    decisions.write_text(json.dumps({"identity": "d", "decision": "read", "reason": "Paired baseline"}) + "\n")
    dest = tmp_path / "screen.jsonl"
    result = invoke(capsys, ["candidates", src, "--remaining", decisions, "--first", "Baseline", "--screen", dest])
    lines = dest.read_bytes().splitlines()
    data = [json.loads(line) for line in lines]
    assert result["screen_line_ranges"] == [[1, 1], [2, 3]]
    assert result["oversized_line_bytes"] == {"1":len(lines[0]) + 1}
    assert (result["exported"], result["matched"], result["next_offset"]) == (3, 3, None)
    assert result["inventory_status"] == "partial" and result["screening"]["unreviewed"] == 3
    assert [r["identity"] for r in data] == ["a", "b", "c"]
    assert data[0]["abstract"] == rows[0]["abstract"]
    assert data[1]["abstract_status"] == "excerpt_only" and data[1]["abstract_excerpt"] == "Only an excerpt."
    assert data[1]["identifiers"] == {"openreview_id": "N0teId"}
    assert data[1]["pdf_url"] == rows[1]["pdf_url"] and "attachments" not in data[0]
    assert data[2]["abstract_status"] == "missing" and data[2]["submission_status"] == "withdrawn"
    args = ["candidates", src, "--remaining", decisions, "--first", "Baseline", "--screen"]
    first = invoke(capsys, args)
    second = invoke(capsys, [*args, "--offset", first["next_offset"]])
    assert (first["shown"], first["next_offset"], second["next_offset"]) == (1, 1, None)
    assert first["candidates"] + second["candidates"] == data
    before = dest.read_bytes()
    invoke(capsys, ["candidates", src, "--screen", dest], 2)
    assert dest.read_bytes() == before
    more = tmp_path / "more.jsonl"
    with decisions.open("a") as f:
        f.write(json.dumps({"identity": "a", "decision": "defer", "reason": "Check exception"}) + "\n")
    result = invoke(capsys, ["candidates", src, "--follow-up", decisions, "--screen", more, "--limit", 1])
    assert result["exported"] == 1 and result["next_offset"] == 1
    assert json.loads(more.read_text())["selection_reason"] == "Check exception"
    assert json.loads(more.read_text())["attachments"] == rows[0]["attachments"]


def test_deferred_lead_can_be_resolved_explicitly_after_reading(tmp_path, capsys):
    pool = save(tmp_path / "papers.json", {"papers": [{"identity": k, "title": k, "abstract": "Study"}
                                                      for k in ("a", "b", "c")]})
    first = save(tmp_path / "screen.json", [{"identity":"a","decision":"defer","reason":"Check the comparator"},
                                             {"identity":"b","decision":"read","reason":"Direct comparison"}])
    revision = {"identity":"a","resolves":"defer","decision":"read","reason":"Appendix tests the same comparator"}
    later = save(tmp_path / "recheck.json", [revision])
    view = invoke(capsys, ["candidates",pool,"--deferred",first,"--match","comparator"])
    assert [(r["identity"],r["selection_reason"]) for r in view["candidates"]] == [("a","Check the comparator")]
    view = invoke(capsys, ["candidates",pool,"--deferred",first,later])
    assert view["matched"] == 0 and view["screening"] == {"inventory_records":3,"read":2,"defer":0,"exclude":0,"unreviewed":1}
    follow = invoke(capsys, ["candidates",pool,"--follow-up",first,later,"--match","Appendix"])
    assert follow["candidates"][0]["selection_reason"] == revision["reason"]
    for changed in ({"identity":"b"}, {"identity":"c"}, {"decision":"defer"}, {"resolves":"read"}):
        save(later,[{**revision,**changed}])
        assert "requires the recorded prior decision" in invoke(capsys, ["candidates",pool,"--remaining",first,later],2)["message"]

    save(first,[{"identity":"a","decision":"exclude","reason":"Main method uses different inputs"}])
    save(later,[{**revision,"resolves":"exclude"}])
    corrected = invoke(capsys, ["candidates",pool,"--follow-up",first,later])
    assert corrected["screening"]["read"] == 1 and corrected["screening"]["exclude"] == 0
    assert "requires the recorded prior decision" in invoke(capsys, ["candidates",pool,"--follow-up",first,later,later],2)["message"]
    save(later,[{**revision,"decision":"exclude","resolves":"exclude","reason":"The measured outcome is navigation"}])
    reviewed = invoke(capsys, ["candidates",pool,"--remaining",first,later])
    assert reviewed["screening"]["exclude"] == 1
    assert "unchanged decision and reason" in invoke(capsys, ["candidates",pool,"--remaining",first,later,later],2)["message"]
