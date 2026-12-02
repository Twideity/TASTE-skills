import json
import sys
from argparse import Namespace
from pathlib import Path
from urllib.parse import urlencode

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/recommend-papers/scripts"))
from recommend_service import cli, datacite_arxiv as dc, metadata, storage
from recommend_service.channels import arxiv
from recommend_service.http import ServiceRequestDeferred


@pytest.fixture
def args(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "WORK_ROOT", tmp_path)
    monkeypatch.setattr(dc, "METADATA_CACHE_ROOT", tmp_path / "metadata")
    return Namespace(command="topic", source="arxiv", query='(ti:"flow matching" OR abs:distillation) AND abs:protein',
                     since="2026-01-01", until="2026-01-31", limit=1, refresh=False, abstracts=True, sample=None)


def deposit(key, day="2026-01-11"):
    doi = "10.48550/arxiv." + key
    return {"id": doi, "relationships": {"client": {"data": {"id": "arxiv.content"}}},
            "attributes": {"doi": doi, "identifiers": [{"identifier": key, "identifierType": "arXiv"}],
                           "url": "https://arxiv.org/abs/" + key, "publisher": "arXiv",
                           "titles": [{"title": "Flow matching for proteins"}], "creators": [{"name": "A. Researcher"}],
                           "descriptions": [{"descriptionType": "Abstract", "description": "Protein design by generation."}],
                           "dates": [{"dateType": "Submitted", "dateInformation": "v2", "date": "2026-01-05"},
                                     {"dateType": "Submitted", "dateInformation": "v1", "date": day}]}}


def paginate(monkeypatch, pages, total):
    calls = []

    def get(url, *, params, **kwargs):
        index = len(calls)
        calls.append(params.copy())
        page = pages[index]
        if isinstance(page, Exception):
            raise page
        response = requests.Response()
        response.status_code = 200
        links = {}
        if index < len(pages) - 1:
            links["next"] = url + "?" + urlencode({**params, "page[cursor]": "opaque-first"})
        response._content = json.dumps({"data": page, "meta": {"total": total}, "links": links}).encode()
        return response

    monkeypatch.setattr(dc, "get", get)
    return calls


def native_error(monkeypatch, error):
    def unavailable(*args, **kw):
        raise error
    monkeypatch.setattr(metadata, "fetch_source", unavailable)
    monkeypatch.setattr(arxiv, "sample_topic", unavailable)


def test_topic_fallback_filters_exact_fields_and_days_and_pages_offline(args, monkeypatch):
    denied = requests.Response()
    denied.status_code = 429
    native_error(monkeypatch, requests.HTTPError("429 Too Many Requests", response=denied))
    annotation_only = deposit("2601.00002")
    annotation_only["attributes"]["descriptions"] = [
        {"descriptionType": "Other", "description": "Protein"}, {"descriptionType": "Abstract", "description": "Chemistry"}]
    by_abstract = deposit("2601.00004", "2026-01-30T23:30:00-02:00")
    by_abstract["attributes"]["titles"][0]["title"] = "Learning molecular sequences"
    by_abstract["attributes"]["descriptions"][0]["description"] = "Distillation for protein design."
    calls = paginate(monkeypatch, [[deposit("2601.00001"), annotation_only],
                                   [deposit("2512.00003", "2025-12-31"), by_abstract]], 4)
    result = cli._execute(args)
    assert result["status"] == "ok" and result["registry_exhausted"] is True
    assert result["source"] == dc.SOURCE and "429" in result["native_error"]["message"]
    assert result["registry_total"] == 4 and result["matched"] == 2 and result["next_offset"] == 1
    assert result["candidates"][0]["arxiv_doi"] == "10.48550/arxiv.2601.00004"
    assert result["candidates"][0]["published"] == "2026-01-31"
    assert calls[1]["page[cursor]"] == "opaque-first"
    assert 'descriptions.description:"protein"' in calls[0]["query"]
    later = cli._execute(Namespace(command="candidates", metadata_path=Path(result["metadata_path"]), offset=1, limit=1))
    assert later["candidates"][0]["publisher"] == "arXiv"
    args.source = dc.SOURCE
    assert cli._execute(args)["cache_status"] == "hit" and len(calls) == 2


@pytest.mark.parametrize("query", ["all:protein", "cat:cs.*", "ti:diffus*", "ti:foo bar", "abs:foo OR",
                                   'ti:"foo\\bar"', "ti:a OR abs:b AND ti:c", "(abs:test", "ti:foo ANDNOT abs:bar"])
def test_unsupported_query_never_broadens_after_native_failure(args, monkeypatch, query):
    native_error(monkeypatch, ServiceRequestDeferred("arxiv request deferred"))
    args.query = query
    with monkeypatch.context() as guard:
        guard.setattr(dc, "get", lambda *a, **kw: pytest.fail("unsupported expression was sent"))
        result = cli._execute(args)
    assert result["status"] == "unavailable" and result["native_error"]
    assert "datacite_error" in result


@pytest.mark.parametrize("bad", ["copyright_year_only", "other_publisher", "different_doi", "different_id",
                                  "incorrect_client", "missing_abstract", "duplicate", "page_failure", "short_total"])
def test_partial_inventory_preserves_the_valid_match(args, monkeypatch, bad):
    args.source = dc.SOURCE
    valid = deposit("2601.00001")
    broken = deposit("2601.00002")
    a = broken["attributes"]
    if bad == "copyright_year_only":
        a["dates"] = [{"dateType": "Submitted", "dateInformation": "v1", "date": "2026"}]
    elif bad == "other_publisher":
        a["publisher"] = "Other repository"
    elif bad == "different_doi":
        a["doi"] = "10.1234/arxiv.2601.00002"
    elif bad == "different_id":
        a["identifiers"][0]["identifier"] = "2601.11111"
    elif bad == "incorrect_client":
        broken["relationships"]["client"]["data"]["id"] = "other.content"
    elif bad == "missing_abstract":
        a["descriptions"] = [{"descriptionType": "Other", "description": "Protein design"}]
    elif bad == "duplicate":
        broken = valid
    pages = [[valid], requests.Timeout("later page unavailable") if bad == "page_failure" else [broken]]
    paginate(monkeypatch, pages, 3 if bad == "short_total" else 2)
    result = cli._execute(args)
    assert result["status"] == "partial" and not result["registry_exhausted"]
    assert cli._command_exit_code("topic", result) != 0
    saved = json.loads(Path(result["metadata_path"]).read_text())
    assert "arxiv_id:2601.00001" in [r["identity"] for r in saved["papers"]]
    assert result.get("registry_error") or result["record_gaps"]


def test_one_page_sample_preserves_native_failure_and_registry_order(args, monkeypatch):
    native_error(monkeypatch, ServiceRequestDeferred("arxiv cooldown"))
    args.sample = "relevance"
    calls = paginate(monkeypatch, [[deposit("2601.00001")], [deposit("2601.00002")]], 2)
    result = cli._execute(args)
    assert result["status"] == "ok" and result["scanned"] == 1 and not result["registry_exhausted"]
    assert "metadata_path" not in result and len(calls) == 1 and calls[0]["sort"] == "relevance"


def test_validation_failures_stay_native(args, monkeypatch):
    native_error(monkeypatch, RuntimeError("arXiv repeated an identity"))
    with pytest.raises(RuntimeError, match="repeated an identity"):
        cli._execute(args)


def test_repeated_cursor_preserves_both_collected_pages(args, monkeypatch):
    args.source = dc.SOURCE
    calls = paginate(monkeypatch, [[deposit("2601.00001")], [deposit("2601.00002")], [deposit("2601.00003")]], 3)
    result = cli._execute(args)
    assert result["status"] == "partial" and "repeated a cursor" in result["registry_error"]
    assert result["matched"] == 2 and len(calls) == 2


def test_both_failures_visible_and_no_empty_snapshot(args, monkeypatch):
    native_error(monkeypatch, ServiceRequestDeferred("arxiv cooldown"))
    paginate(monkeypatch, [requests.Timeout("DataCite timed out")], 0)
    result = cli._execute(args)
    assert result["status"] == "unavailable" and result["registry_total"] is None
    assert result["native_error"]["message"] == "arxiv cooldown" and result["registry_error"] == "DataCite timed out"
    assert not result["registry_exhausted"] and "metadata_path" not in result


def test_category_filter_checks_scheme_cross_lists_and_unknowns(args, monkeypatch):
    args.source = dc.SOURCE
    args.query = 'ti:"Flow matching" AND (cat:cs.CV OR cat:cs.CL)'
    actual, decoy, unknown = [deposit(f"2601.0000{index}") for index in (1, 2, 3)]
    actual["attributes"]["subjects"] = [{"subjectScheme": "arXiv", "subject": "Machine Learning (cs.LG)"},
                                        {"subjectScheme": "arXiv", "subject": "Computation and Language (cs.CL)"}]
    decoy["attributes"]["subjects"] = [{"subjectScheme": "arXiv", "subject": "Cryptography and Security (cs.CR)"},
                                       {"subjectScheme": "FOS", "subject": "Computer Vision (cs.CV)"}]
    decoy["attributes"]["descriptions"][0]["description"] = "Both cs.CV and cs.CL appear in the abstract."
    unknown["attributes"]["subjects"] = [{"subjectScheme": "FOS", "subject": "Computer Vision (cs.CV)"}]
    calls = paginate(monkeypatch, [[actual, decoy, unknown]], 3)
    result = cli._execute(args)
    assert result["matched"] == 1 and result["candidates"][0]["categories"] == ["cs.LG", "cs.CL"]
    assert result["record_gaps"] == {"missing_or_unresolved_arxiv_categories": 1}
    assert result["status"] == "partial" and not result["registry_exhausted"]
    assert "subjects." not in calls[0]["query"] and 'titles.title:"Flow matching"' in calls[0]["query"]


@pytest.mark.parametrize("query", ["cat:cs.CV", 'cat:cs.CV OR ti:"Flow matching"'])
def test_category_without_shared_text_anchor_stays_scoped_at_registry(args, monkeypatch, query):
    args.source, args.query = dc.SOURCE, query
    calls = paginate(monkeypatch, [[]], 0)
    result = cli._execute(args)
    assert result["status"] == "ok" and 'subjects.subject:"cs.CV"' in calls[0]["query"]
    assert 'NOT subjects.subjectScheme:"arXiv"' in calls[0]["query"]


def test_confirmed_registration_versions_feed_originals_and_withdrawals_remain_visible(args, monkeypatch):
    from recommend_service.originals import _inventory_versions

    args.source, args.query, args.limit = dc.SOURCE, 'ti:"Flow matching"', 20
    valid, withdrawn = [deposit(f"2601.0000{index}") for index in (1, 2)]
    valid["attributes"]["version"] = "2"
    valid["attributes"]["creators"] = [{"nameType": "Personal", "familyName": "Smith", "givenName": "Alice", "name": "Smith, Alice"},
                                      {"nameType": "Organizational", "name": "Survey Team"}]
    withdrawn["attributes"]["version"] = "3"
    withdrawn["attributes"]["dates"].append({"dateType": "Withdrawn", "date": "2026-01-31", "dateInformation": "v3; author notice"})
    paginate(monkeypatch, [[valid, withdrawn]], 2)
    result = cli._execute(args)
    assert result["matched"] == 2 and result["unconfirmed_versions"] == 1
    rows = {r["identity"]: r for r in result["candidates"]}
    assert rows["arxiv_id:2601.00001"]["url"].endswith("/2601.00001v2")
    latest = rows["arxiv_id:2601.00002"]
    assert latest["version_status"] == "unconfirmed" and latest["withdrawal_notice"] == "v3; author notice"
    assert "pdf_url" not in latest
    extracted, unreadable = _inventory_versions([Path(result["metadata_path"])], {"2601.00001v2", "2601.00002v3"})
    assert set(extracted) == {"2601.00001v2"} and not unreadable
    paper = extracted["2601.00001v2"]
    assert paper["pdf_url"] == "https://arxiv.org/pdf/2601.00001v2" and paper["authors"] == ["Alice Smith", "Survey Team"]
    assert paper["identifiers"]["arxiv_doi"] == "10.48550/arxiv.2601.00001" and not paper["identifiers"].get("doi")


def test_possessive_retrieval_keeps_the_original_word_boundary():
    for field, local in (("ti", "title"), ("abs", "abstract")):
        indexed, matches, _ = dc._topic_expression(field + ":TabPFN")
        assert "TabPFN's" in indexed and "*" not in indexed
        assert matches({local: "TabPFN's Attention Mechanisms"})
        assert not matches({local: "TabPFNet's Attention Mechanisms"})
    for query in ('ti:"tabular foundation"', "abs:AI", "ti:3D"):
        assert "'s" not in dc._topic_expression(query)[0]


def test_explicit_prefix_export_rechecks_field_and_word_start(args, monkeypatch):
    args.source = dc.SOURCE
    args.query = 'ti:solv* AND (abs:sampl* OR abs:"time grid")'
    source = [deposit(f"2601.{i:05d}") for i in range(1, 5)]
    for row, (title, abstract) in zip(source, [
        ("Solver", "Sampling slowly"), ("Solvers", "A non-uniform time grid"),
        ("Resolving", "A sampler"), ("A solver", "We resample")]):
        row["attributes"]["titles"][0]["title"] = title
        row["attributes"]["descriptions"][0]["description"] = abstract
    calls = paginate(monkeypatch, [source], 4)
    args.limit = 10
    result = cli._execute(args)
    assert {r["title"] for r in result["candidates"]} == {"Solver", "Solvers"}
    assert 'titles.title:solv*' in calls[0]["query"] and result["registry_exhausted"]
    for malformed in ("ti:*solver", "ti:so*ver", 'abs:"sample*"', "cat:cs.*"):
        with pytest.raises(ValueError):
            dc._topic_expression(malformed, allow_prefix=True)


def test_phrase_words_preserves_scope_and_labels_only_extra_records(args, monkeypatch, tmp_path, capsys):
    args.source, args.phrase_words = dc.SOURCE, True
    args.query = 'ti:"item code" AND (abs:sampl* OR abs:"new items") AND cat:cs.IR'
    rows = [deposit(f"2601.{i:05d}") for i in range(1, 6)]
    for row, (title, abstract, cat) in zip(rows, [
        ("Item code", "Sampling", "cs.IR"), ("Code for the item", "New cold items", "cs.IR"),
        ("Item retrieval", "New code for items", "cs.IR"), ("Item with code", "Resampling", "cs.IR"),
        ("Item and code", "Sampling", "cs.CV")]):
        a = row["attributes"]
        a["titles"][0]["title"], a["descriptions"][0]["description"] = title, abstract
        a["subjects"] = [{"subjectScheme": "arXiv", "subject": cat}]
    calls = paginate(monkeypatch, [rows], len(rows))
    result = cli._execute(args)
    assert (result["shown"], result["matched"], result["literal_matches"]) == (1, 2, 1)
    assert result["effective_query"].startswith("(ti:item AND ti:code) AND (abs:sampl*")
    assert "subjects." not in calls[0]["query"]  # exact category is checked on each local record
    assert cli._execute(args)["cache_status"] == "hit"
    receipt = tmp_path / "topic.json"
    receipt.write_text(json.dumps(result))
    frozen = tmp_path / "pool.json"
    assert cli.main(["pool", str(receipt), "--output", str(frozen)]) == 0
    capsys.readouterr()
    assert cli.main(["candidates", str(frozen)]) == 0
    candidates = json.loads(capsys.readouterr().out)["candidates"]
    assert {r["title"]:r.get("query_match") for r in candidates} == {"Item code":None, "Code for the item":"words_only"}


def test_known_id_batch_matches_exact_dois_and_checks_v1_provenance(monkeypatch):
    keys = ["2601.00001", "2601.00002"]
    invalid = deposit(keys[1])
    invalid["attributes"]["dates"] = []
    calls = paginate(monkeypatch, [[deposit("2601.00003"), invalid, deposit(keys[0], "2025-09-30")]], 3)
    found = dc.lookup_deposits(keys)
    assert len(found) == 1 and found[0]["identifiers"]["arxiv_id"] == keys[0] and found[0]["published"] == "2025-09-30"
    assert calls == [{"client-id": "arxiv.content", "query": 'doi:("10.48550/arxiv.2601.00001" OR "10.48550/arxiv.2601.00002")',
                      "page[size]": 2, "disable-facets": "true"}]


def test_small_gap_uses_matching_doi_resource_and_keeps_the_batch(monkeypatch):
    keys = ["2601.00001", "2601.00002", "2601.00003"]
    calls = []
    def get(url, **kw):
        calls.append(url)
        reply = requests.Response()
        reply.status_code = 200
        if "params" in kw:
            items = [deposit(keys[0])]
        elif url.endswith(keys[1]):
            items = deposit(keys[1])
        else:
            items = deposit(keys[1])  # Wrong identity for the third requested DOI.
        reply._content = json.dumps({"data": items}).encode()
        return reply
    monkeypatch.setattr(dc, "get", get)
    rows = dc.lookup_deposits(keys)
    assert [r["identifiers"]["arxiv_id"] for r in rows] == keys[:2]
    assert calls == [dc.INDEX, *[f"{dc.INDEX}/10.48550/arxiv.{k}" for k in keys[1:]]]
    calls = paginate(monkeypatch, [[]], 0)
    assert dc.lookup_deposits(keys) == [] and len(calls) == 1

    def only_direct(url, **kw):
        reply = requests.Response()
        reply.status_code = 200
        reply._content = json.dumps({"data": [] if url == dc.INDEX else deposit(keys[0])}).encode()
        return reply
    monkeypatch.setattr(dc, "get", only_direct)
    assert dc.lookup_deposits(keys[:1])[0]["identifiers"]["arxiv_id"] == keys[0]


def test_availability_is_independent_of_first_submission_and_keeps_its_precision():
    item = deposit("2611.00001", "2026-10-12T20:53:18Z")
    item["attributes"]["dates"] += [
        {"dateType": "Available", "date": "2026-11", "dateInformation": "v1"},
        {"dateType": "Available", "date": "2026-11-19", "dateInformation": "v2"}]
    row = dc._record(item)
    assert row["published"] == "2026-10-12" and row["published_date_type"] == "arxiv_v1_submission"
    assert [(x["kind"], x["value"], x["precision"]) for x in row["publication_dates"]] == [
        ("arxiv_v1_available", "2026-11", "month")]
