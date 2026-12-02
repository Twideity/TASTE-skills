from __future__ import annotations

import json
from itertools import permutations
from pathlib import Path
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/recommend-papers/scripts"))
from recommend_service import cli, fulltext, http, metadata, pipeline, storage
from recommend_service.reading_artifacts import READ_CONTRACT_VERSION
from recommend_service.channels import arxiv, biorxiv, europepmc


def response(payload, url="https://example.org/api", xml=False):
    result = requests.Response()
    result.status_code = 200
    result.url = url
    result.headers["Content-Type"] = "application/xml" if xml else "application/json"
    result._content = (payload if xml else json.dumps(payload)).encode()
    return result


def epmc_item(identifier="123", abstract=True):
    return {
        "id": identifier, "source": "MED", "pmid": identifier,
        "doi": f"10.1000/{identifier}", "pmcid": f"PMC{identifier}",
        "title": f"Protein design with experimentally validated function {identifier}",
        "authorList": {"author": [{"firstName": "Alice", "lastName": "Smith"}]},
        "abstractText": "This study reports a protein design method tested with controlled experiments and independent measurements." if abstract else "",
        "firstPublicationDate": "2025-01-02", "pubYear": "2025",
        "journalInfo": {"journal": {"title": "Nature"}},
    }


def atom(entries, total=None):
    body = []
    for identifier, published, updated in entries:
        body.append(f'<entry><id>https://arxiv.org/abs/{identifier}</id><title>Protein sequence design and reliable experiments</title><summary>This paper studies protein design with independent measurements and a carefully controlled evaluation of functional performance.</summary><author><name>Alice Smith</name></author><published>{published}T00:00:00Z</published><updated>{updated}T00:00:00Z</updated><category term="q-bio.BM"/></entry>')
    return '<feed xmlns="http://www.w3.org/2005/Atom" xmlns:o="http://a9.com/-/spec/opensearch/1.1/"><o:totalResults>' + str(total if total is not None else len(entries)) + '</o:totalResults>' + ''.join(body) + '</feed>'


class IsolatedCacheTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        for obj, attr, value in (
            (storage, "WORK_ROOT", self.root),
            (europepmc, "METADATA_CACHE_ROOT", self.root / "cache"),
            (biorxiv, "METADATA_CACHE_ROOT", self.root / "cache"),
            (biorxiv, "DATA_ROOT", self.root),
            (arxiv, "METADATA_CACHE_ROOT", self.root / "cache"),
            (arxiv, "DATA_ROOT", self.root),
        ):
            p = patch.object(obj, attr, value)
            p.start()
            self.addCleanup(p.stop)


class PreprintReliabilityTests(IsolatedCacheTest):
    def test_topic_and_sample_recover_from_short_retry_after_at_the_http_boundary(self):
        from argparse import Namespace

        args = Namespace(command="topic", source="arxiv", query="ti:forecasting", since="2025-01-01",
                         until="2025-01-02", limit=10, refresh=False, abstracts=True)
        feed = atom([("2501.12341v1", "2025-01-02", "2025-01-02")])
        for sample, wait in (("recent", 6), (None, 36)):
            with self.subTest(sample=sample):
                args.sample = sample
                state = self.root / str(sample)
                clock = 10000.0
                starts = []

                def advance(seconds):
                    nonlocal clock
                    clock += seconds

                def wire(url, **kwargs):
                    starts.append(clock)
                    result = response(feed, url=url, xml=True)
                    result._content_consumed = True
                    if len(starts) == 1:
                        result.status_code = 429
                        result.headers["Retry-After"] = str(wait)
                    return result

                with (patch.object(http, "HTTP_STATE_ROOT", state),
                      patch.object(http.time, "time", side_effect=lambda: clock),
                      patch.object(http.time, "monotonic", side_effect=lambda: clock),
                      patch.object(http.time, "sleep", side_effect=advance),
                      patch.object(http.requests, "get", side_effect=wire)):
                    result = cli._execute(args)
                    self.assertEqual((result["matched"], result["shown"]), (1, 1))
                    if sample:
                        self.assertEqual(result["coverage"], "one_index_page")
                    else:
                        self.assertEqual(result["exhaustion_proof"], "opensearch_total_results_reached")
                        self.assertEqual(cli._execute(args)["metadata_path"], result["metadata_path"])
                self.assertEqual(starts, [10000, 10000 + wait])

    def test_topic_preview_keeps_all_matches_and_reuses_the_existing_query_cache(self):
        from argparse import Namespace

        args = Namespace(command="topic", source="arxiv", query='ti:"forecasting"',
                         since="2025-01-01", until="2025-01-02", limit=1, refresh=False)
        feed = atom([(f"2501.1234{i}v1", "2025-01-02T00:00:00Z", "2025-01-02T00:00:00Z") for i in (1, 2)])
        with patch.object(arxiv, "get", return_value=response(feed, xml=True)) as network:
            result = cli._execute(args)
            self.assertEqual((result["matched"], result["shown"], len(result["candidates"])), (2, 1, 1))
            self.assertEqual(len(json.loads(Path(result["metadata_path"]).read_text())["papers"]), 2)
            self.assertEqual(result["next_offset"], 1)
            self.assertTrue(result["candidates"][0]["abstract"])
            later = cli._execute(Namespace(command="candidates", metadata_path=Path(result["metadata_path"]),
                                           offset=result["next_offset"], limit=1))
            self.assertEqual(later["inventory_status"], "complete")
            self.assertEqual(later["shown"], 1)
            self.assertIsNone(later["next_offset"])
            self.assertEqual(later["candidates"][0]["identity"], "arxiv_id:2501.12342")
            self.assertTrue(later["candidates"][0]["abstract"])
            args.limit = 2
            self.assertEqual(cli._execute(args)["shown"], 2)
            self.assertEqual(network.call_count, 1)

    def test_arxiv_sample_accepts_a_page_without_promoting_it_to_inventory(self):
        spec = {"query": 'ti:"forecasting"', "start_date": "2025-01-01", "end_date": "2025-01-02"}
        feed = atom([("2501.12341v1", "2025-01-02", "2025-01-02")], total=427)
        feed = feed.replace("</entry>", '<comment xmlns="http://arxiv.org/schemas/atom">false information</comment></entry>')
        with patch.object(arxiv, "get", return_value=response(feed, xml=True)) as network:
            page = arxiv.sample_topic(spec, "relevance", 1, abstracts=True)
            self.assertEqual(network.call_args.kwargs["params"]["max_results"], 1)
            self.assertEqual(network.call_args.kwargs["params"]["sortBy"], "relevance")
            self.assertEqual(network.call_count, 1)
        self.assertEqual((page["matched"], page["shown"], page["more"]), (427, 1, True))
        self.assertIn("abstract", page["candidates"][0])
        candidate = page["candidates"][0]
        self.assertEqual(candidate["arxiv_comment"], "false information")
        self.assertNotIn("withdrawal_notice", candidate)
        self.assertEqual(cli._candidate_page([candidate], 0, 1, abstracts=False)["candidates"][0]["arxiv_comment"], "false information")
        self.assertFalse(arxiv.query_cache_path(spec).exists())
        with patch.object(arxiv, "get", return_value=response(atom([], total=427), xml=True)):
            with self.assertRaisesRegex(RuntimeError, "count"):
                arxiv.sample_topic(spec, "recent", 1)

    def test_submitted_topic_splits_and_resumes_without_claiming_a_partial_parent(self):
        spec = {"query": "cat:cs.CL", "start_date": "2025-01-01", "end_date": "2025-01-04"}
        entries = [(f"2501.2345{i}v1", f"2025-01-0{i}", f"2025-01-0{i}") for i in (4, 3, 1)]
        calls = []
        def serve(url, params, **kwargs):
            query = params["search_query"]
            calls.append(query)
            if "202501030000" in query:
                return response(atom(entries[:2]), xml=True)
            if "202501022359" in query:
                if len(calls) == 3:
                    raise RuntimeError("temporary source failure")
                return response(atom(entries[2:]), xml=True)
            return response(atom(entries[:1], total=3), xml=True)
        with patch.object(arxiv, "QUERY_PAGE_DEPTH", 2), patch.object(arxiv, "get", side_effect=serve):
            with self.assertRaisesRegex(RuntimeError, "temporary source failure"):
                arxiv.fetch_query_metadata(spec)
            self.assertFalse(arxiv.query_cache_path(spec).exists())
            rows, proof = arxiv.fetch_query_metadata(spec)
        self.assertEqual([r["identifiers"]["arxiv_versioned_id"] for r in rows], [e[0] for e in entries])
        self.assertEqual(sum("202501030000" in q for q in calls), 1)
        self.assertEqual(proof["count"], proof["server_total"])
        snapshot = json.loads(Path(proof["cache_path"]).read_text())
        snapshot["papers"].pop()
        snapshot["receipt"]["count"] -= 1
        self.assertFalse(arxiv.validate_query_cache(snapshot, spec)[0])

    def test_topic_refreshes_child_that_contradicts_parent_even_at_equal_count(self):
        spec = {"type": "arxiv", "query": "cat:cs.CL", "start_date": "2025-01-01", "end_date": "2025-01-04"}
        early = ("2501.23451v1", "2025-01-01", "2025-01-01")
        late = [("2501.23454v1", "2025-01-04", "2025-01-04"), ("2501.23453v1", "2025-01-03", "2025-01-03")]
        revised = ("2501.23454v2", *late[0][1:])
        with patch.object(arxiv, "QUERY_PAGE_DEPTH", 2), patch.object(arxiv, "get", side_effect=[
            response(atom(late), xml=True), response(atom([revised], total=3), xml=True),
            response(atom([early]), xml=True), response(atom([revised, late[1]]), xml=True)
        ]) as net:
            arxiv.fetch_query_metadata({**spec, "start_date": "2025-01-03"})
            rows, details = metadata.fetch_source(spec, policy="reuse", max_age_days=1)
            self.assertEqual(net.call_count, 4)
        proof = details["details"]
        self.assertEqual(proof["exhaustion_proof"], "submitted_date_partitions_reconciled")
        self.assertEqual(rows[0]["identifiers"]["arxiv_versioned_id"], revised[0])
        self.assertLessEqual(proof["oldest_snapshot_as_of"], proof["snapshot_as_of"])
        payload = json.loads(Path(proof["cache_path"]).read_text())
        payload["receipt"]["requests"][1]["count"] -= 1
        self.assertFalse(arxiv.validate_query_cache(payload, spec)[0])

    def test_updated_query_finds_older_revisions_and_stops_at_verified_boundary(self):
        spec = {"type": "arxiv", "query": "ti:protein", "date_field": "updated", "start_date": "2025-06-01", "end_date": "2025-06-30"}
        page = atom([("2001.12345v2", "2020-01-01", "2025-06-20"), ("2001.12346v1", "2020-01-01", "2025-05-01")], total=100)
        with patch.object(arxiv, "get", return_value=response(page, xml=True)) as network:
            rows, proof = metadata.fetch_source(spec, policy="refresh", max_age_days=0)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["published"], "2020-01-01")
        self.assertEqual(network.call_args.kwargs["params"]["sortBy"], "lastUpdatedDate")
        self.assertEqual(proof["details"]["exhaustion_proof"], "updated_order_crossed_start_date")
        with patch.object(arxiv, "get", side_effect=AssertionError("validated cache expected")):
            cached, _ = metadata.fetch_source(spec, policy="only", max_age_days=0)
        self.assertEqual(cached, rows)

    def test_updated_query_rejects_wrong_order_and_unsupported_search_field(self):
        spec = {"query": "ti:protein", "date_field": "updated", "start_date": "2025-06-01", "end_date": "2025-06-30"}
        page = atom([("2001.12345v2", "2020-01-01", "2025-06-02"), ("2001.12346v1", "2020-01-01", "2025-06-03")])
        with patch.object(arxiv, "get", return_value=response(page, xml=True)):
            with self.assertRaisesRegex(RuntimeError, "non-monotonic"):
                arxiv.fetch_query_metadata(spec)
        with self.assertRaisesRegex(ValueError, "Unsupported"):
            arxiv.query_scope({**spec, "query": "lastUpdatedDate:2025"})

    def test_topic_queries_have_distinct_caches(self):
        spec = {"query": "ti:protein", "date_field": "submitted", "start_date": "2025-06-01", "end_date": "2025-06-30"}
        self.assertNotEqual(arxiv.query_cache_path(spec), arxiv.query_cache_path({**spec, "query": "ti:enzyme"}))
        self.assertNotEqual(arxiv.query_cache_path(spec), arxiv.query_cache_path({**spec, "date_field": "updated"}))

    def test_preprint_and_journal_are_distinct_even_with_same_journal_doi(self):
        journal = metadata.normalize({"title": "Protein design", "identifiers": {"doi": "10.1234/paper"}}, "europepmc")
        preprint = metadata.normalize({"title": "Protein design", "identifiers": {"doi": "10.1234/paper", "arxiv_id": "2501.12345", "arxiv_versioned_id": "2501.12345v2"}}, "arxiv")
        self.assertEqual(len(metadata.deduplicate([journal, preprint])), 2)

    def test_latest_native_preprint_wins_without_splicing_old_abstract(self):
        old = metadata.normalize({"abstract": "Older and much longer abstract " * 20, "identifiers": {"doi": "10.1101/123", "biorxiv_version": "1"}}, "biorxiv")
        new = metadata.normalize({"abstract": "Latest short abstract", "identifiers": {"doi": "10.1101/123", "biorxiv_version": "2"}}, "biorxiv")
        row = metadata.deduplicate([old, new])[0]
        self.assertEqual(row["identifiers"]["biorxiv_version"], "2")
        self.assertEqual(row["abstract"], "Latest short abstract")

    def test_biorxiv_http_200_error_is_not_an_empty_success(self):
        with patch.object(metadata, "get", return_value=response({"messages": [{"status": "error"}], "collection": []})):
            with self.assertRaisesRegex(RuntimeError, "application error"):
                metadata._fetch_biorxiv_range("2025-01-01", "2025-01-01")

    def test_official_no_posts_response_is_a_proven_empty_range(self):
        with patch.object(metadata, "get", return_value=response({"messages": [{"status": "no posts found"}], "collection": []})):
            rows, proof = metadata._fetch_biorxiv_range("2025-01-01", "2025-01-01")
        self.assertEqual(rows, [])
        self.assertEqual(proof["server_total"], 0)
        self.assertTrue(proof["exhausted"])

    def test_refresh_and_expired_reuse_ignore_staging(self):
        for policy, stamp in (("refresh", storage.now_iso()), ("reuse", "2020-01-01T00:00:00Z")):
            with self.subTest(policy=policy):
                stage = biorxiv.page_stage_path("2025-01-01", "2025-01-01", 0)
                storage.write_json(stage, {"schema_version": 2, "start_date": "2025-01-01", "end_date": "2025-01-01", "cursor": 0, "collection": [], "server_total": 0, "fetched_at": stamp})
                with patch.object(metadata, "get", return_value=response({"messages": [{"status": "error"}], "collection": []})) as network:
                    with self.assertRaisesRegex(RuntimeError, "application error"):
                        metadata.fetch_biorxiv_cached({"start_date": "2025-01-01", "end_date": "2025-01-01"}, policy=policy, max_age_days=1)
                self.assertEqual(network.call_count, 1)

    def test_today_snapshot_finishes_but_day_cache_is_not_permanent(self):
        today = datetime.now(timezone.utc).date().isoformat()
        spec = {"start_date": today, "end_date": today}
        with patch.object(metadata, "get", return_value=response({"messages": [{"status": "ok", "total": 0}], "collection": []})) as network:
            rows, proof = metadata.fetch_biorxiv_cached(spec, policy="refresh", max_age_days=7)
            metadata.fetch_biorxiv_cached(spec, policy="reuse", max_age_days=7)
        self.assertEqual(network.call_count, 2)
        self.assertEqual(proof["status"], "complete")
        self.assertEqual(proof["coverage_scope"], "snapshot")
        self.assertTrue(proof["snapshot_as_of"])
        payload = storage.read_json(biorxiv.day_cache_path(today))
        self.assertTrue(payload["provisional"])
        self.assertFalse(payload["complete"])

    def test_arxiv_http_200_missing_total_is_rejected(self):
        with patch.object(metadata, "get", return_value=response('<feed xmlns="http://www.w3.org/2005/Atom"/>', xml=True)):
            with self.assertRaisesRegex(RuntimeError, "totalResults"):
                metadata._fetch_arxiv_category_range("q-bio.BM", "2025-01-01", "2025-01-01")

    def test_redirect_must_match_the_requested_preprint_version(self):
        cases = [
            (arxiv, {"identifiers": {"arxiv_versioned_id": "2501.12345v1"}}, "arxiv_official_pdf", "https://arxiv.org/pdf/2501.12345v1", "https://arxiv.org/pdf/2501.12345v2"),
            (biorxiv, {"identifiers": {"doi": "10.1101/2025.01.01.123456", "biorxiv_version": "1"}}, "biorxiv_official_pdf", "https://www.biorxiv.org/content/10.1101/2025.01.01.123456v1.full.pdf", "https://www.biorxiv.org/content/10.1101/2025.01.01.123456v2.full.pdf"),
        ]
        for module, paper, kind, requested, redirected in cases:
            with self.subTest(channel=module.ID):
                self.assertFalse(module.validate_fulltext_identity(paper, "", {"kind": kind, "requested_url": requested, "url": redirected}, True)[0])
                self.assertTrue(module.validate_fulltext_identity(paper, "", {"kind": kind, "requested_url": requested, "url": requested}, True)[0])

    def test_biorxiv_preserves_formal_publication_relationship(self):
        row = metadata._biorxiv_item({"doi": "10.1101/123", "version": 2, "published": "10.1038/example", "jatsxml": "https://www.biorxiv.org/example.xml"})
        self.assertEqual(row["identifiers"]["published_doi"], "10.1038/example")
        self.assertEqual(row["identifiers"]["biorxiv_version"], "2")


class EuropePmcTests(IsolatedCacheTest):
    spec = {"type": "europepmc", "query": 'TITLE_ABS:"protein design"', "date_field": "FIRST_PDATE", "start_date": "2025-01-01", "end_date": "2025-12-31"}

    def test_pdf_challenge_cannot_cool_down_the_xml_api(self):
        self.assertNotEqual(http.service_for("https://europepmc.org/articles/PMC123?pdf=render"), http.service_for("https://www.ebi.ac.uk/europepmc/webservices/rest/PMC123/fullTextXML"))

    def test_only_indexed_free_pdf_with_matching_doi_is_accepted(self):
        item = epmc_item()
        item["fullTextUrlList"] = {"fullTextUrl": [
            {"documentStyle": "pdf", "availabilityCode": "OA", "url": "https://publisher.example/article.pdf"},
            {"documentStyle": "pdf", "availabilityCode": "S", "url": "https://publisher.example/paid.pdf"},
        ]}
        paper = europepmc._record(item)
        self.assertEqual(len(europepmc.pdf_candidates(paper)), 1)
        attempt = {"kind": "europepmc_indexed_oa_pdf", "requested_url": "https://publisher.example/article.pdf"}
        self.assertTrue(europepmc.validate_fulltext_identity(paper, "Title doi:10.1000/123", attempt, True)[0])
        self.assertFalse(europepmc.validate_fulltext_identity(paper, "Title doi:10.1000/wrong", attempt, True)[0])
        self.assertFalse(europepmc.validate_fulltext_identity(paper, "Title doi:10.1000/123", {**attempt, "requested_url": "https://other.example/paper.pdf"}, True)[0])

    def test_reference_expansion_exhausts_pages_and_keeps_unresolved_records(self):
        pages = [response({"hitCount": 2, "referenceList": {"reference": [{"source": "MED", "id": "1"}]}}), response({"hitCount": 2, "referenceList": {"reference": [{"title": "Unindexed older work", "citedOrder": 2}]}})]
        with patch.object(europepmc, "get", side_effect=pages) as network:
            result = europepmc.neighbors("MED", "123")
        self.assertEqual(network.call_count, 2)
        self.assertEqual(result["count"], 2)
        self.assertEqual(result["unresolved_identifier_count"], 1)
        self.assertEqual(len(storage.read_json(Path(result["records_path"]))["records"]), 2)

    def test_pagination_cache_and_missing_abstract_preservation(self):
        pages = [
            response({"hitCount": 3, "nextCursorMark": "page2", "resultList": {"result": [epmc_item("1"), epmc_item("2", abstract=False)]}}),
            response({"hitCount": 3, "resultList": {"result": [epmc_item("3")]}}),
        ]
        with patch.object(europepmc, "get", side_effect=pages) as network:
            rows, proof = europepmc.fetch_metadata(self.spec)
        self.assertEqual(network.call_count, 2)
        self.assertEqual(network.call_args.kwargs["params"]["cursorMark"], "page2")
        self.assertEqual(len(rows), 3)
        self.assertEqual(proof["missing_abstract_count"], 1)
        self.assertEqual(rows[1]["metadata"]["abstract_status"], "not_supplied_by_index")
        self.assertNotIn("abstract_unavailable_verified", rows[1]["metadata"])
        with patch.object(europepmc, "get", side_effect=AssertionError("cache-only must not fetch")):
            cached, cache_proof = europepmc.fetch_metadata({**self.spec, "_cache_policy": "only"})
        self.assertEqual(cached, rows)
        self.assertEqual(cache_proof["cache_status"], "hit")
        with self.assertRaises(FileNotFoundError):
            europepmc.fetch_metadata({**self.spec, "query": "enzyme", "_cache_policy": "only"})

    def test_overlapping_query_snapshots_keep_newer_indexed_content(self):
        old_item = epmc_item()
        old_item.update(abstractText="Obsolete claim with a longer explanation. " * 20,
                        versionNumber="1", dateOfRevision="2025-01-02")
        old = europepmc._record(old_item)
        for version, revised in (("2", "2025-01-02"), ("1", "2025-02-01")):
            current_item = {**old_item, "abstractText": "Corrected scientific conclusion.",
                            "versionNumber": version, "dateOfRevision": revised}
            current = europepmc._record(current_item)
            for rows in ([old, current], [current, old]):
                with self.subTest(version=version, revised=revised, first=rows[0]["abstract"]):
                    merged = metadata.deduplicate(rows)
                    self.assertEqual(len(merged), 1)
                    self.assertEqual(merged[0]["abstract"], current["abstract"])
                    self.assertEqual(europepmc.cache_identity(merged[0]), europepmc.cache_identity(current))

    def test_application_error_cannot_be_an_empty_result(self):
        for data in ({"errCode": 1, "hitCount": 0, "resultList": {"result": []}}, {"resultList": {"result": []}}):
            with patch.object(europepmc, "get", return_value=response(data)):
                with self.assertRaisesRegex(RuntimeError, "application error"):
                    europepmc.fetch_metadata(self.spec)

    def test_indexed_biorxiv_version_takes_precedence_over_first_publication_date(self):
        indexed = epmc_item("PPR123")
        indexed.update(source="PPR", doi="10.1101/2025.01.01.123456", pmid="", pmcid="",
                       versionNumber="2", firstPublicationDate="2025-01-02",
                       abstractText="Corrected scientific conclusion.",
                       journalInfo={"journal": {"title": "bioRxiv"}})
        paper = europepmc._record(indexed)
        first = {"doi": indexed["doi"], "title": indexed["title"], "authors": "Alice Smith",
                 "date": "2025-01-02", "version": "1", "abstract": "Obsolete conclusion."}
        current = {**first, "date": "2025-02-01", "version": "2", "abstract": indexed["abstractText"]}
        payload = {"messages": [{"status": "ok"}], "collection": [first, current]}
        with patch.object(europepmc, "get", return_value=response(payload)):
            native = europepmc.resolve_fulltext_paper(paper)
        self.assertEqual(native["identifiers"]["biorxiv_version"], "2")
        self.assertEqual(native["abstract"], current["abstract"])
        self.assertEqual(native["published"], current["date"])
        self.assertEqual(native["metadata"]["resolved_from_index"]["matched_by"], "exact_doi_title_version")
        for collection in ([first], [first, current, current]):
            with self.subTest(collection=collection):
                with patch.object(europepmc, "get", return_value=response({**payload, "collection": collection})):
                    with self.assertRaisesRegex(RuntimeError, "retain the evidence gap"):
                        europepmc.resolve_fulltext_paper(paper)

    def test_incomplete_or_duplicate_pagination_is_rejected(self):
        sequences = [
            [{"hitCount": 2, "resultList": {"result": [epmc_item()]}}],
            [{"hitCount": 2, "nextCursorMark": "two", "resultList": {"result": [epmc_item()]}}, {"hitCount": 2, "resultList": {"result": [epmc_item()]}}],
            [{"hitCount": 2, "nextCursorMark": "two", "resultList": {"result": [epmc_item()]}}, {"hitCount": 3, "resultList": {"result": [epmc_item("456")]}}],
        ]
        for sequence in sequences:
            with patch.object(europepmc, "get", side_effect=[response(data) for data in sequence * 2]):
                with self.assertRaises(RuntimeError):
                    europepmc.fetch_metadata(self.spec)
        self.assertFalse(europepmc.metadata_cache_path(self.spec).exists())

    def test_cache_rejects_changed_query_counts_and_missing_identity(self):
        row = europepmc._record(epmc_item())
        payload = {"schema_version": 1, "channel": "europepmc", "query": europepmc.search_query(self.spec), "papers": [row], "receipt": {"status": "complete", "query": europepmc.search_query(self.spec), "server_total": 2, "exhausted": True, "truncated": False, "exhaustion_proof": "unique_source_ids_reached_hit_count"}}
        self.assertFalse(europepmc.CHANNEL.validate_cache(payload, self.spec)[0])
        payload["receipt"]["server_total"] = 1
        self.assertTrue(europepmc.CHANNEL.validate_cache(payload, self.spec)[0])
        self.assertFalse(europepmc.CHANNEL.validate_cache(payload, {**self.spec, "query": "unrelated"})[0])
        row["identifiers"] = {}
        self.assertFalse(europepmc.CHANNEL.validate_cache(payload, self.spec)[0])

    def test_jats_metadata_without_body_is_not_full_text(self):
        paper = europepmc._record(epmc_item())
        xml = '<article><front><article-meta><abstract>' + 'Long metadata only. ' * 1000 + '</abstract></article-meta></front></article>'
        url = "https://www.ebi.ac.uk/europepmc/webservices/rest/PMC123/fullTextXML"
        with patch.object(fulltext, "get", return_value=response(xml, url, xml=True)), patch.object(fulltext, "cooldown_remaining", return_value=0):
            text, attempts = fulltext._pmc_xml(paper)
        self.assertEqual(text, "")
        self.assertEqual(attempts[0]["reason"], "JATS has no article body")

    def test_jats_requires_exact_identifiers_and_rejects_conflicts(self):
        paper = europepmc._record(epmc_item())
        attempt = {"kind": "europepmc_fulltext_xml", "url": "https://www.ebi.ac.uk/europepmc/webservices/rest/PMC123/fullTextXML", "has_article_body": True, "article_identifiers": {"pmcid": "PMC123", "doi": "10.1000/123"}}
        self.assertTrue(europepmc.validate_fulltext_identity(paper, "", attempt, True)[0])
        attempt["article_identifiers"]["doi"] = "10.1000/wrong"
        self.assertFalse(europepmc.validate_fulltext_identity(paper, "", attempt, True)[0])

    def test_structured_article_doi_wins_over_funder_doi_only_for_jats(self):
        paper = europepmc._record(epmc_item())
        text = paper["title"] + "\nAlice Smith\nFunding: https://doi.org/10.13039/123\nAbstract"
        attempt = {"kind": "europepmc_fulltext_xml", "url": "https://www.ebi.ac.uk/europepmc/webservices/rest/PMC123/fullTextXML",
                   "has_article_body": True, "article_identifiers": {"pmcid": "PMC123", "doi": "10.1000/123"}}
        self.assertTrue(fulltext._identity_validation(paper, text, attempt)[0])
        for ids in ({}, {"doi": "10.1000/wrong", "pmcid": "PMC123"}, {"doi": "10.1000/123", "pmcid": "PMC999"}):
            self.assertFalse(fulltext._identity_validation(paper, text, {**attempt, "article_identifiers": ids})[0])
        self.assertFalse(fulltext._identity_validation(paper, text, {**attempt, "kind": "europepmc_indexed_oa_pdf"})[0])

    def test_jats_reading_copy_retains_attribute_only_assets_after_body_validation(self):
        paper = europepmc._record(epmc_item())
        url = "https://www.ebi.ac.uk/europepmc/webservices/rest/PMC123/fullTextXML"
        xml = (f'<article xmlns:xlink="http://www.w3.org/1999/xlink"><front><article-meta>'
               f'<article-id pub-id-type="doi">10.1000/123</article-id><article-id pub-id-type="pmc">123</article-id>'
               '<pub-date pub-type="ppub"><month>8</month><year>2021</year></pub-date>'
               '<pub-date publication-format="electronic" date-type="pub"><day>15</day><month>7</month><year>2021</year></pub-date>'
               f'<title-group><article-title>{paper["title"]}</article-title></title-group>'
               '<contrib-group><contrib><name><surname>Smith</surname><given-names>Alice</given-names></name></contrib>'
               '</contrib-group></article-meta></front><body><p>BODY</p><fig><graphic xlink:href="fig1.jpg"/></fig>'
               '<supplementary-material><media xlink:href="appendix.pdf"/></supplementary-material></body></article>')
        with patch.object(fulltext, "cooldown_remaining", return_value=0):
            with patch.object(fulltext, "get", return_value=response(xml.replace("BODY", "Results and methods. " * 350), url, xml=True)):
                text, attempts = fulltext._pmc_xml(paper)
            self.assertTrue(attempts[-1]["accepted"])
            self.assertIn(url, text)
            self.assertIn("fig1.jpg\nappendix.pdf", text)
            self.assertIn('<pub-date pub-type="ppub"><month>8</month><year>2021</year></pub-date>', text)
            self.assertIn('publication-format="electronic" date-type="pub"><day>15</day>', text)
            with patch.object(fulltext, "get", return_value=response(xml.replace("fig1.jpg", "x" * 9000), url, xml=True)):
                text, _ = fulltext._pmc_xml(paper)
            self.assertEqual(text, "")

    def test_index_date_query_and_source_are_registered(self):
        plan = {
            "request_scope": {"user_specified_time": True, "user_specified_channels": True, "as_of_date": "2025-12-31"},
            "workflow": {"mode": "metadata_only", "research_question": "Latest indexed protein work", "rationale": "Catch delayed indexing", "stop_after": "metadata"},
            "channel_decisions": [{"channel": "europepmc", "decision": "include", "reason": "Free journal discovery"}],
            "sources": [{**self.spec, "date_field": "FIRST_IDATE"}],
        }
        validated = metadata.validate_plan(plan)
        self.assertIn("FIRST_IDATE", europepmc.search_query(validated["sources"][0]))
        with self.assertRaises(ValueError):
            europepmc.search_query({**self.spec, "date_field": "unknown"})


class DiscoveryQualityTests(IsolatedCacheTest):
    def _partial_conference_fixture(self):
        from dataclasses import replace
        from recommend_service.channels import www
        row = {"title": "Verified proceedings paper", "abstract": "A sufficiently detailed abstract describes the proposed method and evaluation results.",
               "authors": ["Alice Smith"], "year": 2025, "venue": "WWW", "url": "https://dl.acm.org/doi/10.1145/1.2",
               "identifiers": {"doi": "10.1145/1.2"}, "track": "Research", "metadata": {"track": "Research", "track_source": "registry_record"}}
        proof = {"status": "partial", "complete_catalog": False, "publisher_catalog_complete": False,
                 "exhausted": True, "truncated": False, "exhaustion_proof": "crossref_unique_dois_reached_total",
                 "coverage_scope": "Registered proceedings snapshot; publisher coverage unverified",
                 "adapter": "www_acm_enriched", "count": 1, "discovered_count": 1,
                 "catalog_completion_evidence": {"kind": "crossref_registered_proceedings", "channel": "www", "year": 2025,
                                                  "observed_count": 1, "source_candidate_count": 1}}
        channel = replace(www.CHANNEL, metadata=replace(www.CHANNEL.metadata,
            fetcher=lambda spec: ([row], dict(proof)), cache_path=lambda spec: self.root / 'partial-conference.json'))
        spec = {"type": "venue", "venue_id": "www", "years": [2025], "complete_catalog": True, "allow_metadata_gaps": True}
        return channel, spec, row, proof

    def test_verified_registry_partial_records_are_retained_only_when_planned(self):
        channel, spec, _, _ = self._partial_conference_fixture()
        with patch.object(metadata, 'channel_for_spec', return_value=channel):
            rows, result = metadata.fetch_source(spec, policy='refresh', max_age_days=0)
            self.assertEqual(len(rows), 1)
            self.assertEqual(result['details']['status'], 'partial')
            self.assertFalse(result['details']['complete_catalog'])
            self.assertEqual(result['details']['cache_write'], 'skipped_incomplete_catalog')
            self.assertNotIn('cache_path', result)
            self.assertFalse((self.root / 'partial-conference.json').exists())
            with self.assertRaisesRegex(RuntimeError, 'complete-catalog'):
                metadata.fetch_source({**spec, 'allow_metadata_gaps': False}, policy='refresh', max_age_days=0)

    def test_partial_registry_does_not_relax_identity_year_or_evidence_checks(self):
        for mutation in ('wrong_year', 'missing_url', 'untrusted_evidence'):
            with self.subTest(mutation=mutation):
                channel, spec, row, proof = self._partial_conference_fixture()
                if mutation == 'wrong_year': row['year'] = 2024
                elif mutation == 'missing_url': row['url'] = ''
                else: proof['catalog_completion_evidence']['kind'] = 'arbitrary_search_results'
                with patch.object(metadata, 'channel_for_spec', return_value=channel):
                    with self.assertRaises(RuntimeError):
                        metadata.fetch_source(spec, policy='refresh', max_age_days=0)

    def test_local_edition_discovery_saves_partial_records_apart_from_the_verified_edition(self):
        from argparse import Namespace
        channel, _, _, proof = self._partial_conference_fixture()
        args = Namespace(command="candidates", metadata_path="www:2025", fetch=True, offset=0, limit=1)
        with (patch.object(cli, "channel_for_spec", return_value=channel),
              patch.object(metadata, "channel_for_spec", return_value=channel)):
            result = cli._execute(args)
            self.assertEqual(result["inventory_status"], "partial")
            self.assertEqual(result["coverage_scope"], proof["coverage_scope"])
            self.assertFalse((self.root / "partial-conference.json").exists())
            args.metadata_path, args.fetch = result["metadata_path"], False
            self.assertEqual(cli._execute(args)["candidates"], result["candidates"])

    def test_same_doi_retains_retraction_and_correction_evidence(self):
        native = metadata.normalize({"title": "New title", "abstract": "Current abstract", "url": "https://example.org/v2",
            "identifiers": {"doi": "10.1101/123", "biorxiv_version": "2"}}, "biorxiv")
        index = metadata.normalize({"title": "Old title", "abstract": "Old abstract " * 30,
            "url": "https://europepmc.org/article/PPR/1", "identifiers": {"doi": "10.1101/123", "europepmc_id": "PPR/1"},
            "metadata": {"is_retracted": True, "corrections": {"commentCorrection": [{"type": "Retraction in", "id": "2", "source": "MED"}]}, "versions": {"version": ["v1"]}}}, "europepmc")
        original = json.dumps([native, index], sort_keys=True)
        rows = metadata.deduplicate([native, index])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["abstract"], "Current abstract")
        self.assertEqual(rows[0]["title"], "New title")
        self.assertTrue(rows[0]["metadata"]["is_retracted"])
        self.assertEqual(rows[0]["metadata"]["corrections"], index["metadata"]["corrections"])
        self.assertEqual(rows[0]["metadata"]["versions"], index["metadata"]["versions"])
        self.assertEqual(len(rows[0]["metadata"]["source_records"]), 2)
        self.assertEqual(json.dumps([native, index], sort_keys=True), original)

    def test_shared_pmcid_connects_duplicate_without_title_matching(self):
        indexed = metadata.normalize({"title": "A revised display title", "identifiers": {"doi": "10.1000/a", "pmcid": "PMC123"}}, "europepmc")
        pmc = metadata.normalize({"title": "Original display title", "identifiers": {"pmcid": "pmc123"}, "metadata": {"is_retracted": True}}, "europepmc")
        for rows in ([indexed, pmc], [pmc, indexed]):
            merged = metadata.deduplicate(rows)
            self.assertEqual(len(merged), 1)
            self.assertEqual(merged[0]["identity"], "doi:10.1000/a")
            self.assertTrue(merged[0]["metadata"]["is_retracted"])

    def test_conflicting_identifiers_are_not_joined_by_ambiguous_bridge(self):
        rows = [metadata.normalize({"title": "Same title", "identifiers": ids}, "europepmc") for ids in (
            {"doi": "10.1000/a", "pmcid": "PMC123"},
            {"doi": "10.1000/b", "pmcid": "PMC123"},
            {"pmcid": "PMC123"},
        )]
        rows[-1].setdefault("metadata", {})["is_retracted"] = True
        for order in permutations(rows):
            merged = metadata.deduplicate(list(order))
            self.assertEqual(len(merged), 3)
            bridge = next(r for r in merged if r["identity"].startswith("pmcid:"))
            self.assertEqual(len(bridge["metadata"]["identity_conflicts"]), 2)
            self.assertEqual([r["identity"] for r in merged if r["metadata"].get("is_retracted")], [bridge["identity"]])

    def test_distinct_publication_records_can_be_selected_after_pooling(self):
        def row(source, url, **ids):
            return metadata.normalize({"title": "One study", "url": url, "identifiers": ids}, source)

        cases = [
            (row("venue", "https://openaccess.thecvf.com/paper.html", arxiv_id="2308.16876"),
             row("arxiv", "https://arxiv.org/abs/2308.16876", arxiv_id="2308.16876")),
            (row("europepmc", "https://europepmc.org/article/MED/37265999", europepmc_id="MED/37265999", doi="10.12688/gatesopenres.13666.1", pmid="37265999"),
             row("europepmc", "https://europepmc.org/article/PPR/PPR520272", europepmc_id="PPR/PPR520272", doi="10.12688/gatesopenres.13666.1")),
        ]
        pub, pre = cases[1]
        for paper, other in ((pre, pub), (pub, pre)):
            paper.setdefault("metadata", {})["related_versions"] = [{
                "identity": "europepmc_id:" + other["identifiers"]["europepmc_id"], "source": paper["url"]}]
        for published, preprint in cases:
            for pair in permutations((published, preprint)):
                inventory = metadata.deduplicate(list(pair))
                selectable, conflicts = pipeline._paper_lookup(inventory)
                self.assertFalse(conflicts)
                self.assertEqual(len(selectable), 2)
                for record in inventory:
                    self.assertEqual(selectable[record["identity"]]["url"], record["url"])
                    for relation in record["metadata"].get("related_versions", []):
                        self.assertIn(relation["identity"], selectable)
                        self.assertNotEqual(relation["identity"], record["identity"])
                kept_preprint = next(r for r in inventory if r["url"] == preprint["url"])
                self.assertFalse(kept_preprint["identifiers"].get("pmid"))
            self.assertEqual(metadata.paper_identity(published), published["identity"])

    def test_openreview_note_identity_remains_case_sensitive(self):
        rows=[metadata.normalize({'title':'Same title','identifiers':{'openreview_id':identifier}},'venue') for identifier in ('aBc123','AbC123')]
        self.assertNotEqual(rows[0]['identity'],rows[1]['identity'])
        self.assertEqual(len(metadata.deduplicate(rows)),2)

    def test_preprint_version_selection_preserves_other_version_locator(self):
        rows = [metadata.normalize({"title": "Protein study", "abstract": abstract,
            "url": f"https://www.biorxiv.org/content/10.1101/123v{version}",
            "identifiers": {"doi": "10.1101/123", "biorxiv_version": str(version), "published_doi": "10.1038/article"}}, "biorxiv")
            for version, abstract in ((1, "Older abstract"), (2, "Current abstract"))]
        merged = metadata.deduplicate(rows)[0]
        self.assertEqual(merged["abstract"], "Current abstract")
        relations = merged["metadata"]["related_versions"]
        self.assertTrue(any(x.get("identifiers", {}).get("biorxiv_version") == "1" for x in relations))
        self.assertTrue(any(x.get("identity") == "doi:10.1038/article" for x in relations))

    def test_valid_empty_epmc_query_is_cacheable_but_not_a_field_absence_claim(self):
        spec = {"type": "europepmc", "query": 'TITLE:"nonexistent exact phrase"', "start_date": "2025-01-01", "end_date": "2025-01-02"}
        data = {"hitCount": 0, "resultList": {"result": []}}
        with patch.object(europepmc, "get", return_value=response(data)) as network:
            rows, proof = metadata.fetch_source(spec, policy="refresh", max_age_days=1)
        self.assertEqual(rows, [])
        self.assertEqual(network.call_count, 1)
        self.assertEqual(proof["details"]["server_total"], 0)
        self.assertEqual(proof["details"]["coverage_scope"], "query_snapshot")
        with patch.object(europepmc, "get", side_effect=AssertionError("should use empty cache")):
            self.assertEqual(metadata.fetch_source(spec, policy="only", max_age_days=0)[0], [])

    def test_epmc_dates_affiliations_and_related_report_are_explicit(self):
        item = epmc_item()
        item["firstPublicationDate"] = "2025-01"
        item["authorList"]["author"][0]["authorAffiliationDetailsList"] = {"authorAffiliation": [{"affiliation": "Example University"}]}
        item["commentCorrectionList"] = {"commentCorrection": [{"type": "Preprint in", "source": "PPR", "id": "PPR2"}]}
        row = europepmc._record(item)
        self.assertEqual(row["published"], "")
        self.assertEqual(row["published_precision"], "month")
        self.assertEqual(row["published_date_type"], "indexed_first_publication")
        self.assertEqual(row["metadata"]["publication_dates"][0]["value"], "2025-01")
        self.assertEqual(row["metadata"]["author_affiliations"][0]["affiliations"], ["Example University"])
        self.assertEqual(row["metadata"]["related_versions"][0]["identity"], "europepmc_id:PPR/PPR2")

    def test_index_date_format_does_not_invent_a_publication_day(self):
        item = epmc_item()
        item.update(firstPublicationDate="2021-08-01")
        item["journalInfo"].update(dateOfPublication="2021 Aug", printPublicationDate="2021-08-01")
        row = europepmc._record(item)
        dates = row["metadata"]["publication_dates"]
        self.assertEqual((row["published"], row["published_precision"], dates[0]["precision"]),
                         ("2021-08-01", "unknown", "unknown"))
        self.assertEqual(dates[1]["value"], "2021 Aug")
        item.update(firstPublicationDate="2021-07-15", electronicPublicationDate="2021-07-15")
        row = europepmc._record(item)
        self.assertEqual(row["published_precision"], "day")
        self.assertEqual({d["kind"]: d["value"] for d in row["metadata"]["publication_dates"]},
                         {"indexed_first_publication": "2021-07-15", "indexed_electronic_publication": "2021-07-15",
                          "indexed_issue_label": "2021 Aug"})

    def test_epmc_native_resolution_keeps_current_status_and_exact_version_content(self):
        indexed = epmc_item('PPR123')
        indexed.update(source='PPR', doi='10.1101/2025.01.01.123456', pmid='', pmcid='',
            journalInfo={'journal':{'title':'bioRxiv'}}, pubTypeList={'pubType':['Preprint','Retracted Publication']},
            commentCorrectionList={'commentCorrection':[{'type':'Retraction in','source':'MED','id':'999'}]})
        paper = europepmc._record(indexed)
        paper['metadata']['identity_conflicts']=[{'field':'publication_status','sources':['index','archive']}]
        paper['metadata_evaluation']={'reason':'Check reliability status before use'}
        original = json.dumps(paper,sort_keys=True)
        item={'doi':paper['identifiers']['doi'],'date':paper['published'],'title':paper['title'],
              'abstract':'Native version abstract with corrected wording','authors':'Alice Smith','version':'2','published':'10.1038/formal-version'}
        payload={'messages':[{'status':'ok'}],'collection':[item]}
        with patch.object(europepmc,'get',return_value=response(payload)):
            native=europepmc.resolve_fulltext_paper(paper)
        self.assertEqual(native['channel'],'biorxiv')
        self.assertEqual(native['abstract'],item['abstract'])
        self.assertEqual(native['identifiers']['biorxiv_version'],'2')
        self.assertEqual(native['published_date_type'],'preprint_version_posted')
        self.assertTrue(native['metadata']['is_retracted'])
        self.assertEqual(native['metadata']['corrections'],paper['metadata']['corrections'])
        self.assertEqual(native['metadata']['identity_conflicts'],paper['metadata']['identity_conflicts'])
        self.assertEqual(native['metadata_evaluation'],paper['metadata_evaluation'])
        self.assertEqual({x['kind'] for x in native['metadata']['publication_dates']}, {'preprint_version_posted','indexed_first_publication'})
        self.assertTrue(any(x['metadata'].get('is_retracted') for x in native['metadata']['source_records']))
        self.assertTrue(any(x['identity']=='doi:10.1038/formal-version' for x in native['metadata']['related_versions']))
        self.assertEqual(json.dumps(paper,sort_keys=True),original)

    def test_comprehensive_scope_follows_research_question_not_fixed_venues(self):
        plan = {"request_scope": {"user_specified_time": False, "user_specified_channels": False, "as_of_date": "2025-12-31"},
            "workflow": {"mode": "comprehensive", "research_question": "Which enzyme assays support this claim?", "rationale": "Biomedical article coverage fits the question", "stop_after": "metadata"},
            "sources": [{"type": "europepmc", "query": 'TITLE_ABS:"enzyme assay"', "start_date": "2024-01-01", "end_date": "2025-12-31"}],
            "channel_decisions": [{"channel": "europepmc", "decision": "include", "reason": "Biomedical papers"}]}
        self.assertEqual(metadata.validate_plan(plan)["sources"][0]["type"], "europepmc")
        plan["workflow"]["research_question"] = ""
        with self.assertRaisesRegex(ValueError, "research_question"):
            metadata.validate_plan(plan)

    def test_partial_source_choice_allows_optional_conference_fields_only(self):
        plan = {"request_scope": {"user_specified_time": True, "user_specified_channels": True, "as_of_date": "2025-12-31"},
            "workflow": {"mode": "focused", "research_question": "Recent ICLR methods", "rationale": "Inspect known identities even if some abstracts are unavailable", "allow_partial_sources": True},
            "sources": [{"type": "venue", "venue_id": "iclr", "years": [2025], "complete_catalog": True}],
            "channel_decisions": [{"channel": "iclr", "decision": "include", "reason": "Relevant conference"}]}
        validated = metadata.validate_plan(plan)
        self.assertTrue(validated["sources"][0]["allow_metadata_gaps"])
        self.assertFalse(validated["sources"][0]["require_complete_abstracts"])
        validated["sources"][0]["limit"] = 3
        with self.assertRaisesRegex(ValueError, "result limit"):
            metadata.validate_plan(validated)


class WorkflowSelectionTests(IsolatedCacheTest):
    def test_initialized_run_can_be_inspected_before_metadata(self):
        storage.write_json(self.root / "run.json", {"stage": "initialized", "status": "active"})
        audit = cli._metadata_reuse_audit(self.root)
        self.assertTrue(audit["reusable"])
        self.assertEqual(audit["status"], "not_acquired")

    def _selection_fixture(self, disposition, retracted=False):
        root = self.root / "run"
        storage.write_json(root / "run.json", {"run_id": "run", "stage": "reading_complete", "status": "active"})
        plan = {"workflow": {"stop_after": "recommendation", "final_target": 3}}
        storage.write_json(root / "plan.json", plan)
        meta = {"status": "complete", "plan_fingerprint": storage.stable_hash(plan), "metadata_fingerprint": "metadata"}
        storage.write_json(root / "metadata.json", meta)
        shortlist = {"metadata_fingerprint": "metadata"}
        storage.write_json(root / "shortlist.json", shortlist)
        text_path, read_path = root / "fulltext.txt", root / "read.md"
        storage.write_text(text_path, "Original paper text for selection test.")
        storage.write_text(read_path, "Validated reading for selection test.")
        ft = {"metadata_fingerprint": "metadata", "shortlist_fingerprint": storage.stable_hash(shortlist), "items": [{"identity": "doi:10.1/test", "text_path": str(text_path), "full_text_available": True, "paper": {"metadata": {"is_retracted": retracted}}}]}
        storage.write_json(root / "full_text_results.json", ft)
        storage.write_json(root / "reading_mode.json", {"mode": "external_claude_per_paper"})
        storage.write_json(root / "read_artifacts.json", {"status": "complete", "read_contract_version": READ_CONTRACT_VERSION, "fulltext_results_fingerprint": storage.stable_hash(ft), "items": [{"identity": "doi:10.1/test", "read_path": str(read_path)}]})
        # These tests isolate disposition/selection rules. Receipt and byte
        # validation are exercised by test_reading_completion_integrity.py.
        validated = storage.read_json(root / "read_artifacts.json")
        validated["reading_fingerprint"] = "selection-fixture"
        check = patch.object(pipeline, "_current_reads", return_value=validated)
        check.start()
        self.addCleanup(check.stop)
        card = {"identity": "doi:10.1/test", "full_text_path": str(text_path), "read_path": str(read_path), "summary": "Test", "decisive_evidence": ["Evidence"], "limitations": ["Limit"], "borrowable_elements": ["Method"], "confidence": "medium", "match_score": 10, "transferability_score": 10, "final_score": 20, "recommendation_status": disposition, "quality_assessment": "The outcome claimed lacks decisive validation in this test case."}
        path = root / "evidence_cards.jsonl"
        storage.write_text(path, json.dumps(card) + "\n")
        return root, path

    def test_watchlist_is_not_used_to_fill_a_recommendation_count(self):
        root, cards = self._selection_fixture("watch")
        result = pipeline.finalize(root, cards, None)
        self.assertEqual(result["actual_count"], 0)
        self.assertEqual(result["shortfall"], 3)
        self.assertEqual(len(result["watchlist"]), 1)

    def test_known_retracted_paper_cannot_be_recommended(self):
        root, cards = self._selection_fixture("recommend", retracted=True)
        with self.assertRaisesRegex(ValueError, "retracted"):
            pipeline.finalize(root, cards, None)


if __name__ == "__main__":
    unittest.main()
