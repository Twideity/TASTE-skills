"""Catalog identity and coverage regressions; all external calls are mocked."""
from __future__ import annotations

import copy
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/recommend-papers/scripts"))
from recommend_service import cvf, storage
from recommend_service.channels import acm_shared as acm, cikm, cvpr, iclr, ijcai, runtime, www, conference_common
from recommend_service.channels.base import CONFERENCE_METADATA_FIELDS


ABSTRACT = "We study a scientific prediction problem using controlled experiments and report comparative results, uncertainty, and limitations."


def response(body, url="https://example.org/catalog", status=200):
    result = requests.Response()
    result.status_code = status
    result.url = url
    result._content = body.encode()
    result.headers["Content-Type"] = "text/html"
    return result


def paper(doi="10.1145/1.1", authors=None):
    return {"title": "A Shared Scientific Paper Title", "authors": authors or ["Alice Smith"],
            "abstract": "", "identifiers": {"doi": doi}, "year": 2026, "venue": "WWW",
            "url": "https://dl.acm.org/doi/" + doi, "metadata": {}}


class TitleIdentityTests(unittest.TestCase):
    def test_official_title_fields_preserve_first_words_and_punctuation(self):
        templates = (
            (acm._www_title_page, '<li class="paper-item"><a class="paper-title" href="/paper">{}</a></li>'),
            (acm._sigir_title_page, '<p>[full] <i>{}</i> Alice Smith</p>'),
            (acm._cikm_title_page, '<table><tr><td>fp1234</td><td>{}</td><td>Alice Smith</td></tr></table>'),
        )
        for parser, template in templates:
            for title in ("Paperless Retrieval Methods", "Research on Retrieval", "Applied: A Retrieval Study",
                          "(Mis-)Informed Consent", "[Dataset] A Retrieval Study", "RNA2024 Retrieval Study"):
                with self.subTest(parser=parser.__name__, title=title):
                    rows, _ = parser(template.format(title), "https://example.org/program", 2026, [])
                    self.assertEqual([row["title"] for row in rows], [title])

    def test_www_plain_entries_remove_only_marked_identifiers_and_authors(self):
        title = "Paper Retrieval — An Applied Study"
        html = (f'<li><span class="paper-id">(rfp0110)</span> {title} — '
                '<span class="paper-authors">Alice Smith</span></li>'
                '<li><span class="paper-id">(srp003)</span> Research Methods — An Overview</li>')
        rows, _ = acm._www_title_page(html, "https://example.org/program", 2026, [])
        self.assertEqual([row["title"] for row in rows], [title, "Research Methods — An Overview"])
        self.assertEqual(rows[0]["authors"], ["Alice Smith"])

    def test_same_title_conflicting_doi_cannot_supply_abstract(self):
        primary = paper()
        other = {**paper("10.1145/1.2"), "abstract": "Wrong paper's abstract"}
        result = acm._merge_title_rows([primary], [other], allow_title_variants=True)[0]
        self.assertEqual(result["abstract"], "")
        self.assertEqual(result["identifiers"]["doi"], "10.1145/1.1")

    def test_same_title_known_author_conflict_cannot_supply_doi(self):
        primary = paper("")
        other = {**paper("10.1145/1.2", ["Bob Jones"]), "abstract": ABSTRACT}
        result = acm._merge_title_rows([primary], [other])[0]
        self.assertEqual(result["abstract"], "")
        self.assertFalse(result["identifiers"]["doi"])

    def test_exact_doi_wins_over_different_paper_with_identical_title(self):
        primary = paper()
        correct = {**paper(), "title": "Updated Version of This Scientific Paper", "abstract": ABSTRACT}
        wrong = {**paper("10.1145/1.2"), "abstract": "Wrong"}
        result = acm._merge_title_rows([primary], [correct, wrong])[0]
        self.assertEqual(result["abstract"], ABSTRACT)
        self.assertEqual(result["metadata"]["official_title_variant_match"]["identity_gate"], "exact_doi")

    def test_ambiguous_identical_titles_without_primary_doi_are_not_guessed(self):
        result = acm._merge_title_rows([paper("")], [
            {**paper("10.1145/1.1"), "abstract": ABSTRACT},
            {**paper("10.1145/1.2"), "abstract": ABSTRACT},
        ])[0]
        self.assertEqual(result["abstract"], "")


class IclrInventoryTests(unittest.TestCase):
    def test_openreview_note_identity_is_case_sensitive(self):
        first = {"identifiers": {"openreview_id": "PaperA"}}
        second = {"identifiers": {"openreview_id": "Papera"}}
        self.assertNotEqual(conference_common._paper_identity(first), conference_common._paper_identity(second))

    def notes(self):
        return [SimpleNamespace(id=ident, readers=["everyone"], content={
            "title": {"value": "Scientific Study " + ident}, "abstract": {"value": ABSTRACT},
            "authors": {"value": ["Alice Smith"]}, "venue": {"value": label},
        }) for ident, label in [("A", "ICLR 2026 Poster"), ("B", "ICLR 2026 Accepted")]]

    def test_accepted_without_presentation_is_retained(self):
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(storage, "WORK_ROOT", Path(tmp).resolve()), patch.object(iclr, "DATA_ROOT", Path(tmp).resolve()), \
                patch.object(iclr, "openreview_settings", return_value={}), \
                patch.object(iclr, "openreview_retry_history", return_value=[]), \
                patch.object(iclr, "create_openreview_client", return_value=SimpleNamespace(get_notes=lambda **_: self.notes())):
            rows, proof = iclr.CHANNEL.fetch_metadata({"type": "venue", "venue_id": "iclr", "years": [2026]})
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1]["presentation_type"], "")
        self.assertEqual(rows[1]["metadata"]["publication_status"], "accepted")
        self.assertEqual(proof["presentation_not_reported_count"], 1)
        self.assertEqual(proof["requests"][0]["excluded_nonaccepted_count"], 0)

    def test_staged_page_requires_fresh_timestamp(self):
        row = paper()
        row.update(abstract=ABSTRACT, venue="ICLR", track="Conference")
        row["metadata"] = {"track": "Conference", "track_source": "official", "public_note": True}
        payload = {"schema_version": 5, "venue_id": "ICLR.cc/2026/Conference", "offset": 0,
                   "source_count": 1, "papers": [row]}
        self.assertFalse(iclr._staged_page_ok(payload, payload["venue_id"], 0))
        payload["fetched_at"] = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
        self.assertFalse(iclr._staged_page_ok(payload, payload["venue_id"], 0))
        payload["fetched_at"] = datetime.now(timezone.utc).isoformat()
        self.assertTrue(iclr._staged_page_ok(payload, payload["venue_id"], 0))

    def test_staged_prefix_cannot_be_mixed_with_a_new_traversal(self):
        first = {"snapshot_id": "traversal-a", "raw_source_count": 1000}
        second = {"snapshot_id": "traversal-b", "raw_source_count": 2}
        with patch.object(iclr, "_staged_page_ok", return_value=True), \
                patch.object(iclr, "read_json", side_effect=[first, second]):
            self.assertEqual(iclr._staged_snapshot(Path("/unused"), "ICLR.cc/2026/Conference"), {})


class CoverageTests(unittest.TestCase):
    def test_registry_snapshot_never_becomes_publisher_census(self):
        rows = [paper()]
        books = {"10.1145/1": {"title": "Main Proceedings", "url": "https://www.sigweb.org/toc/x"}}
        scope = "Crossref registrations only; unregistered publisher records may be absent"
        with patch.object(www, "_sigweb_proceedings", return_value=(rows, [{"complete_catalog": False, "books": books}])), \
                patch.object(www, "www_official_catalog", return_value=([], [])), \
                patch.object(www, "_registered_proceedings", return_value=(rows, [{"coverage_scope": scope}])), \
                patch.object(www, "fetch_acm_venue", return_value=(rows, {"status": "complete", "complete_catalog": True})):
            observed, proof = www.fetch_metadata({"years": [2026]})
        self.assertEqual(observed, rows)
        self.assertEqual(proof["status"], "partial")
        self.assertFalse(proof["complete_catalog"])
        self.assertEqual(proof["coverage_scope"], scope)

    def test_current_or_future_cikm_never_requests_historical_fallback(self):
        with patch.object(cikm, "fetch_acm_venue", return_value=([], {})) as fetch:
            cikm.fetch_metadata({"years": [9999]})
        self.assertFalse(fetch.call_args.kwargs["historical_index_fallback"])

    def test_common_acm_cannot_apply_historical_exception_to_future_year(self):
        xml = '<dblp><inproceedings key="x"><title>A Scientific Paper</title><author>Alice Smith</author><year>9999</year><ee>https://doi.org/10.1145/1.1</ee></inproceedings></dblp>'
        with patch.object(acm, "_dblp_year_xml_urls", return_value=(["https://dblp.org/x.xml"], [])), \
                patch.object(acm, "get", return_value=response(xml)):
            with self.assertRaisesRegex(runtime.IncompleteCatalogError, "structured official catalog"):
                acm.fetch_acm_venue({"venue_id": "cikm", "years": [9999]}, venue_name="CIKM", dblp_template="unused",
                                    official_catalog_fetcher=lambda _: ([], []), historical_index_fallback=True)

    def test_missing_optional_fields_are_reported_but_identity_still_required(self):
        row = paper()
        spec = {"venue_id": "www", "years": [2026], "allow_metadata_gaps": True,
                "_channel_required_metadata_fields": CONFERENCE_METADATA_FIELDS}
        rows, proof = runtime.finish(spec, [row], adapter="official", requests=[], proof="all_ids_enumerated")
        self.assertEqual(len(rows), 1)
        self.assertTrue(proof["complete_catalog"])
        self.assertFalse(proof["metadata_complete"])
        self.assertEqual(proof["abstract_gap_count"], 1)
        with self.assertRaises(runtime.IncompleteCatalogError):
            runtime.finish({**spec, "allow_metadata_gaps": False}, [row], adapter="official", requests=[], proof="all_ids_enumerated")
        with self.assertRaises(runtime.IncompleteCatalogError):
            runtime.finish(spec, [{**row, "title": ""}], adapter="official", requests=[], proof="all_ids_enumerated")

    def test_cvpr_404_preserves_catalog_identity_and_access_gap(self):
        url = "https://openaccess.thecvf.com/content/CVPR2026/html/A_Scientific_Study_CVPR_2026_paper.html"
        index = f'<dt class="ptitle"><a href="{url}">A Scientific Study</a></dt><dd><form class="authsearch"><a>Alice Smith</a></form><a href="https://openaccess.thecvf.com/content/CVPR2026/papers/A_Scientific_Study_CVPR_2026_paper.pdf">pdf</a></dd>'
        error = requests.HTTPError("not found", response=response("", status=404))
        with tempfile.TemporaryDirectory() as tmp, patch.object(storage, "WORK_ROOT", Path(tmp).resolve()), \
                patch.object(runtime, "DATA_ROOT", Path(tmp).resolve()), \
                patch.object(cvpr, "catalog_response", return_value=response(index)), \
                patch.object(cvpr, "get", return_value=response("", url, 404)), \
                patch.object(cvpr, "official_pdf_abstract", side_effect=error), \
                patch.object(cvpr, "arxiv_exact_title_match", return_value=(None, {})):
            rows, proof = cvpr.CHANNEL.fetch_metadata({"type": "venue", "venue_id": "cvpr", "years": [2026], "allow_metadata_gaps": True})
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["url"], url)
        self.assertEqual(rows[0]["metadata"]["access_status"], "not_obtained")
        self.assertEqual(len(proof["official_access_gaps"]), 1)
        self.assertNotIn("official_nonpublished_exclusions", proof)

    def test_cvf_findings_roster_and_paper_have_separate_abstract_coverage(self):
        volume = cvf.HOST + "/CVPR2026_findings"
        page = cvf.HOST + "/content/CVPR2026F/html/Smith_A_Study_CVPRF_2026_paper.html"
        pdf = page.replace("/html/", "/papers/").replace(".html", ".pdf")
        supp = cvf.HOST + "/content/CVPR2026F/supplemental/Smith_Study.zip"
        roster = f'<dl><dt class="ptitle"><a href="{page}">A Study</a></dt><dd><a href="{pdf}">pdf</a></dd></dl>'
        detail = (f'<div id="content"><div id="papertitle">A Study</div><div id="abstract">{ABSTRACT}</div>'
                  f'<a href="{pdf}">pdf</a><a href="{supp}">supp</a></div>')
        with tempfile.TemporaryDirectory() as tmp, patch.object(storage, "WORK_ROOT", Path(tmp).resolve()), \
                patch.object(storage, "METADATA_CACHE_ROOT", Path(tmp).resolve()), \
                patch.object(cvf, "get", side_effect=[
                    response(roster, volume + "?day=all"), response(detail, page),
                    response(roster.replace("CVPR2026F/html", "CVPR2026/html"), volume + "?day=all")]):
            index, index_path = cvf.inventory(volume)
            paper, paper_path = cvf.inventory(page)
            self.assertTrue(index_path.is_file() and paper_path.is_file())
            with self.assertRaisesRegex(ValueError, "outside this CVF volume"):
                cvf.inventory(volume)
        self.assertFalse(cvpr._official_paper_url(page, 2026))
        self.assertTrue(cvpr._official_paper_url(page.replace("2026F/", "2026/").replace("_CVPRF_", "_CVPR_"), 2026))
        self.assertEqual((index["status"], index["missing_abstract_count"]), ("partial", 1))
        self.assertEqual(index["papers"][0]["url"], paper["papers"][0]["identity"])
        self.assertEqual((paper["status"], paper["missing_abstract_count"]), ("complete", 0))
        row = paper["papers"][0]
        self.assertEqual((row["abstract"], row["abstract_source"], row["venue"]), (ABSTRACT, page, "CVPR Findings"))
        self.assertEqual((row["pdf_url"], row["attachments"][0]["url"]), (pdf, supp))

    def test_cvf_volume_resumes_only_missing_and_mismatched_abstracts(self):
        volume = cvf.HOST + "/CVPR2026_workshops/Example"
        paper_dir = cvf.HOST + "/content/CVPR2026W/Example/html/"
        titles = ["First title", "Second title", "Third title"]
        pages = {paper_dir + str(i) + "_paper.html": title for i, title in enumerate(titles)}
        roster = "".join(f'<dt class="ptitle"><a href="{page}">{title}</a></dt>' for page, title in pages.items())
        replies = {**pages}
        def get(page, **kwargs):
            if page == volume:
                return response(roster, page)
            title = replies[page]
            if title is None:
                return response("Unavailable", page, 503)
            return response(f'<div id="papertitle">{title}</div><div id="abstract">{ABSTRACT}</div>', page)

        with tempfile.TemporaryDirectory() as tmp, patch.object(storage, "WORK_ROOT", Path(tmp).resolve()), \
                patch.object(storage, "METADATA_CACHE_ROOT", Path(tmp).resolve()), \
                patch.object(runtime, "DATA_ROOT", Path(tmp).resolve()), patch.object(cvf, "get", side_effect=get) as wire:
            second, third = list(pages)[1:]
            replies.update({second: None, third: "Wrong title"})
            partial, _ = cvf.inventory(volume, abstracts=True)
            self.assertEqual((len(partial["papers"]), partial["missing_abstract_count"]), (3, 2))
            self.assertTrue(all(row["metadata"]["detail_error"] for row in partial["papers"][1:]))
            replies.update(pages)
            wire.reset_mock()
            complete, path = cvf.inventory(volume, abstracts=True)
            self.assertCountEqual([call.args[0] for call in wire.call_args_list], [volume, second, third])
            self.assertEqual((complete["status"], complete["detail_counts"]["partial_restored"]), ("complete", 2))
            wire.reset_mock()
            resumed, restored_path = cvf.inventory(volume, abstracts=True)
            self.assertEqual(path, restored_path)
            self.assertEqual(resumed["papers"], complete["papers"])
            self.assertEqual(resumed["detail_counts"]["restored"], 3)
            self.assertEqual([call.args[0] for call in wire.call_args_list], [volume])

    def test_cvf_volume_pauses_new_reads_after_upstream_limit(self):
        rows = [{"url": cvf.HOST + f"/paper{i}", "title": f"Paper {i}", "abstract": ""} for i in range(5)]
        error = requests.HTTPError("Too Many Requests", response=response("", rows[0]["url"], 429))
        with tempfile.TemporaryDirectory() as tmp, patch.object(storage, "WORK_ROOT", Path(tmp).resolve()), \
                patch.object(runtime, "DATA_ROOT", Path(tmp).resolve()), patch.object(runtime, "concurrency_limit", return_value=1), \
                patch.object(cvf, "_paper", side_effect=error) as wire:
            counts, notice = cvf._volume_abstracts(rows, "CVPR", 2026)
        self.assertEqual(wire.call_count, 1)
        self.assertIn("429", notice)
        self.assertEqual(counts["partial_saved"], len(rows))
        self.assertTrue(all(row["metadata"]["detail_error"] for row in rows))

    def test_unknown_sigir_track_with_publication_identity_is_retained(self):
        entries = {"resource-list": [{"paper": {"title": "A Scientific Study of Retrieval", "abstract": ABSTRACT,
                    "track_id": 42, "sheridan_id": "new42", "doi": "10.1145/1.2", "hashed_id": "x"}}]}
        tracks = {"resource-list": [{"track": {"id": 42, "type": "NEW_RESEARCH_TRACK", "name": "New Research"}}]}
        with patch.object(acm, "get", side_effect=[response(json.dumps(entries)), response(json.dumps(tracks))]):
            rows, proof = acm._official_sigir_final_catalog(2026)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["metadata"]["track_classification"], "unrecognized_paper_track")
        self.assertEqual(proof[0]["excluded_program_entries"]["non_paper_track"], 0)

    def test_unresolved_ijcai_container_is_not_called_cross_listing(self):
        with self.assertRaisesRegex(runtime.IncompleteCatalogError, "unresolved title"):
            ijcai._accepted('<div class="ij-paper"><div class="ij-ptitle">Title TBD</div></div>', 2026,
                            "https://2026.ijcai.org/accepted-papers/", "Main")


if __name__ == "__main__":
    unittest.main()
