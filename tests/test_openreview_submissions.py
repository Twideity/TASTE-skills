from __future__ import annotations

import copy
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/recommend-papers/scripts"))
from recommend_service import fulltext, metadata, reading_artifacts, storage
from recommend_service.channels import iclr, openreview_submissions as sub
from recommend_service.channels.registry import channel_for_spec

VENUE = "ICLR.cc/2027/Conference"
SPEC = {"type": sub.ID, "venue_id": VENUE, "years": [2027], "complete_catalog": True}
TITLE = "Mind the Gaps: Learning Positions That Generalise"


def note(identifier="AbC", status="Submission", public=True):
    return SimpleNamespace(id=identifier, number=1, cdate=1, mdate=2, readers=["everyone"] if public else ["private"], content={
        "title": {"value": TITLE},
        "abstract": {"value": "We study a learning method and evaluate its generalization properties with controlled experiments and careful comparisons."},
        "venueid": {"value": f"{VENUE}/{status}"}, "pdf": {"value": "/pdf/revision-one.pdf"},
        "authors": {"value": ["Private Author"], "readers": ["authors_only"]},
    })


def client_with(pages, count):
    client = Mock()
    client.token = "test-token"
    client.get_group.return_value = SimpleNamespace(content={
        "submission_id": {"value": VENUE + "/-/Submission"},
        **{key: {"value": VENUE + "/" + status} for key, status in [
            ("submission_venue_id", "Submission"), ("withdrawn_venue_id", "Withdrawn_Submission"),
            ("desk_rejected_venue_id", "Desk_Rejected_Submission")]},
    })
    client.get_notes.side_effect = [(pages[0], count), *pages[1:], ([], count)]
    return client


def plan(endpoint="fulltext"):
    return {"request_scope": {"user_specified_time": True, "user_specified_channels": True, "as_of_date": "2026-10-10"},
            "workflow": {"mode": "focused", "research_question": "Acquire public ICLR submissions", "rationale": "Test submission acquisition", "stop_after": endpoint},
            "channel_decisions": [{"channel": sub.ID, "decision": "include", "reason": "All public statuses"}],
            "sources": [copy.deepcopy(SPEC)], "cache_policy": "refresh"}


class SubmissionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        for context in (patch.object(storage, "WORK_ROOT", self.root), patch.object(sub, "METADATA_CACHE_ROOT", self.root / "cache")):
            context.start()
            self.addCleanup(context.stop)

    def fetch(self, client):
        with patch.object(sub, "create_openreview_client", return_value=client):
            return metadata.fetch_source(SPEC, policy="refresh", max_age_days=7)

    def test_exact_forum_lookup_reports_only_public_official_decisions(self):
        item = note("PaperA")
        item.forum, item.replyto, item.domain = item.id, None, VENUE
        item.invitations = [VENUE + "/-/Submission"]
        item.odate, item.pdate = 3000, None
        paper_group = VENUE + "/Submission1"
        decision = {"id": "DecisionA", "forum": item.id, "replyto": item.id, "readers": ["everyone"],
                    "invitations": [paper_group + "/-/Final_Result"], "signatures": [VENUE + "/Program_Chairs"],
                    "content": {"result": {"value": "Reject"}}}
        item.details = {"directReplies": [
            {**decision, "invitations": [paper_group + "/-/Official_Comment"], "signatures": [paper_group + "/Authors"],
             "content": {"result": {"value": "Accept"}}},
            {**decision, "invitations": [paper_group + "/-/Official_Review"]},
            {**decision, "readers": [VENUE + "/Program_Chairs"]},
            {**decision, "content": {"result": {"value": "private", "readers": ["chair"]}}},
            {**decision, "forum": "Other"}, {**decision, "replyto": "Other"}, decision]}
        client = client_with([[]], 0)
        group = client.get_group.return_value
        group.id = VENUE
        group.content.update(decision_name={"value": "Final_Result"}, decision_field_name={"value": "result"})
        second = copy.deepcopy(item)
        second.id = second.forum = "PaperB"
        second.details["directReplies"] = []
        client.get_notes.side_effect = [[item], [second]]
        with patch.object(sub, "create_openreview_client", return_value=client) as connect:
            batch = sub.submissions(["https://openreview.net/forum?id=PaperA", "PaperB"])
        connect.assert_called_once()
        self.assertEqual(batch["status"], "ok")
        result, other = batch["items"]
        self.assertEqual(other["public_decisions"], [])
        self.assertEqual([call.kwargs for call in client.get_notes.call_args_list],
                         [{"id": key, "details": "directReplies"} for key in ("PaperA", "PaperB")])
        client.get_group.assert_called_once_with(VENUE)
        self.assertEqual(result["public_decisions"], [{"decision": "Reject", "signatures": [VENUE + "/Program_Chairs"],
                                                       "url": "https://openreview.net/forum?id=PaperA&noteId=DecisionA"}])
        self.assertEqual(result["submission_status"], "under_review")  # The root note and decision are separate evidence.
        self.assertEqual(result["pdf_revision"], "/pdf/revision-one.pdf")
        self.assertEqual(result["dates"]["note_first_public_at"], "1970-01-01T00:00:03+00:00")
        self.assertNotIn("venue_marked_accepted_at", result["dates"])
        self.assertEqual(result["authors"], [])

    def test_exact_lookup_checks_case_public_visibility_and_forum_identity(self):
        item = note("AbC")
        client = Mock()
        client.get_notes.return_value = [item]
        hidden = note("Hidden", public=False)
        reply = note("Review")
        reply.forum, reply.replyto = "Parent", "Parent"
        client.get_notes.side_effect = [[item], [hidden], [reply]]
        with patch.object(sub, "create_openreview_client", return_value=client) as connect:
            result = sub.submissions(["openreview_submission:abc", "openreview_id:Hidden", "Review"])
        connect.assert_called_once()
        self.assertEqual(result["status"], "unavailable")
        messages = [record["message"] for record in result["items"]]
        self.assertTrue(all("Exact public" in message for message in messages[:2]))
        self.assertIn("submission forum", messages[2])
        client.get_group.assert_not_called()

    def test_new_source_plan_and_existing_proceedings_are_separate(self):
        self.assertEqual(metadata.validate_plan(plan())["sources"], [SPEC])
        self.assertEqual(channel_for_spec(SPEC).id, sub.ID)
        self.assertEqual(channel_for_spec({"type": "venue", "venue_id": "iclr"}).id, "iclr")
        self.assertIsNone(iclr.CHANNEL.fulltext.authenticated_attachment)
        # Acceptance is supplied by the official venue query; a missing
        # poster/oral label must not silently remove an accepted paper.
        self.assertNotIn("presentation_type", iclr.REQUIRED_METADATA_FIELDS)
        self.assertIn("metadata.public_note", iclr.REQUIRED_METADATA_FIELDS)
        self.assertNotIn("authors", sub.REQUIRED)
        self.assertNotIn("presentation_type", sub.REQUIRED)

    def test_invalid_year_filters_and_caps_are_rejected(self):
        for change in ({"years": [2026]}, {"limit": 10}, {"statuses": ["Submission"]}, {"latest_usable_year": True}, {"complete_catalog": False}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                sub.scope({**SPEC, **change})

    def test_full_cursor_snapshot_includes_statuses_and_strips_private_fields(self):
        rows = [note("AbC"), note("abc", "Withdrawn_Submission"), note("Desk", "Desk_Rejected_Submission"), note("Hidden", public=False)]
        client = client_with([rows[:2], rows[2:], []], 4)
        papers, receipt = self.fetch(client)
        self.assertEqual(len(papers), 3)
        self.assertEqual({r["metadata"]["submission_status"] for r in papers}, {"under_review", "withdrawn", "desk_rejected"})
        self.assertTrue(all(r["authors"] == [] and "presentation_type" not in r for r in papers))
        self.assertNotEqual(papers[0]["identity"], papers[1]["identity"])
        self.assertEqual(receipt["details"]["nonpublic_notes_excluded"], 1)
        self.assertEqual(client.get_notes.call_args_list[1].kwargs["after"], "abc")
        self.assertNotIn("content", client.get_notes.call_args_list[0].kwargs)
        payload = json.loads(Path(receipt["cache_path"]).read_text())
        self.assertNotIn("Private Author", json.dumps(payload))
        self.assertTrue(sub.CHANNEL.validate_cache(payload, SPEC)[0])
        with patch.object(sub, "create_openreview_client", side_effect=AssertionError("cache must not log in")):
            cached, proof = metadata.fetch_source(SPEC, policy="only", max_age_days=0)
        self.assertEqual(cached, papers)
        self.assertEqual(proof["status"], "cache_hit")
        self.assertFalse(sub.CHANNEL.validate_cache(payload, {**SPEC, "venue_id": "Other.cc/2027/Conference"})[0])

    def test_changing_counts_and_repeated_cursor_do_not_publish_cache(self):
        client = client_with([[note()], []], 1)
        client.get_notes.side_effect = [([note()], 1), [], ([], 2)]
        with self.assertRaisesRegex(RuntimeError, "count changed"):
            self.fetch(client)
        client = client_with([[note()], [note()]], 2)
        with self.assertRaisesRegex(RuntimeError, "repeated"):
            self.fetch(client)
        self.assertEqual(list((self.root / "cache").rglob("*.json")), [])

    def test_placeholder_abstract_is_preserved_as_a_visible_quality_gap(self):
        item = note()
        item.content["abstract"]["value"] = "placeholder"
        papers, receipt = self.fetch(client_with([[item], []], 1))
        self.assertEqual(len(papers), 1)
        self.assertFalse(papers[0]["metadata"]["has_usable_abstract"])
        self.assertEqual(receipt["details"]["missing_or_placeholder_abstract_count"], 1)

    def test_refresh_keeps_old_snapshot_and_revision_caches_separate(self):
        first, a = self.fetch(client_with([[note()], []], 1))
        updated = note()
        updated.content["pdf"]["value"] = "/pdf/revision-two.pdf"
        second, b = self.fetch(client_with([[updated], []], 1))
        self.assertNotEqual(a["cache_path"], b["cache_path"])
        self.assertTrue(Path(a["cache_path"]).exists())
        self.assertNotEqual(fulltext.cache_key(first[0]), fulltext.cache_key(second[0]))
        self.assertNotEqual(sub.CHANNEL.fulltext_aliases(first[0]), sub.CHANNEL.fulltext_aliases(second[0]))
        withdrawn = copy.deepcopy(first[0])
        withdrawn["metadata"]["submission_venueid"] = VENUE + "/Withdrawn_Submission"
        self.assertNotEqual(fulltext.cache_key(first[0]), fulltext.cache_key(withdrawn))
        self.assertEqual(len(metadata.deduplicate([first[0], metadata.normalize({**first[0], "channel": "iclr"}, "venue")])), 2)

    def test_empty_public_snapshot_does_not_claim_venue_absence(self):
        papers, receipt = self.fetch(client_with([[]], 0))
        self.assertEqual(papers, [])
        self.assertEqual(receipt["details"]["status"], "complete")
        self.assertNotIn("authoritative_empty", receipt["details"])

    def test_pdf_validation_requires_title_exact_case_id_and_revision(self):
        paper = sub._record(note(), sub.scope(SPEC), {VENUE + "/Submission": "under_review"}, storage.now_iso())
        paper["authors"] = ["Now Public Author"]  # Withdrawn metadata, still-blind PDF.
        text = "\n".join(f"{n:03d}" for n in range(55)) + "\nUnder review at ICLR 2027\nMIND THE GAPS: LEARNING POSITIONS THAT GEN-\nERALISE\nAnonymous authors\nABSTRACT\n" + "Experiment results. " * 100
        attempt = {"kind": "openreview_authenticated_attachment", "openreview_id": "AbC", "pdf_revision": "/pdf/revision-one.pdf", "attachment_field": "pdf", "revision_verified": True, "identity_evidence": {"type": "openreview_id", "openreview_id": "AbC"}}
        self.assertTrue(sub.CHANNEL.validate_fulltext_identity(paper, text, attempt, False)[0])
        for broken in ({"openreview_id": "abc"}, {"pdf_revision": "/pdf/other.pdf"}, {"revision_verified": False}, {"kind": "other_pdf"}):
            self.assertFalse(sub.CHANNEL.validate_fulltext_identity(paper, text, {**attempt, **broken}, True)[0])
        self.assertFalse(sub.CHANNEL.validate_fulltext_identity({**paper, "title": "A different scientific paper"}, text, attempt, True)[0])
        self.assertFalse(iclr.CHANNEL.validate_fulltext_identity({**paper, "channel": "iclr"}, text, attempt, False)[0])

    def test_revision_and_public_access_rechecked_around_download(self):
        paper = sub._record(note(), sub.scope(SPEC), {VENUE + "/Submission": "under_review"}, storage.now_iso())
        client = Mock(token="test-token")
        client.get_note.return_value = note()
        client.get_attachment.return_value = b"%PDF sample"
        body, proof = sub.authenticated_attachment(paper, client)
        self.assertTrue(proof["revision_verified"])
        self.assertEqual(client.get_note.call_count, 2)
        for changed in (note(public=False), note("abc")):
            client.get_note.return_value = changed
            client.get_attachment.reset_mock()
            with self.assertRaisesRegex(RuntimeError, "changed"):
                sub.authenticated_attachment(paper, client)
            client.get_attachment.assert_not_called()
        changed = note()
        changed.content["pdf"]["value"] = "/pdf/revised.pdf"
        client.get_note.side_effect = [note(), changed]
        with self.assertRaisesRegex(RuntimeError, "changed"):
            sub.authenticated_attachment(paper, client)

    def test_reading_keeps_submission_status_without_inventing_publication_date(self):
        paper = sub._record(note(status="Withdrawn_Submission"), sub.scope(SPEC), {VENUE + "/Withdrawn_Submission": "withdrawn"}, storage.now_iso())
        fields = reading_artifacts._submission_fields(paper)
        self.assertEqual(fields["published"], "")
        self.assertEqual(fields["submission_status"], "withdrawn")
        prompt = reading_artifacts._deep_read_prompt({"title": TITLE, "source": VENUE, **fields})
        self.assertIn("状态：withdrawn", prompt)
        self.assertIn("不得把投稿会议视为已录用/发表", prompt)
        self.assertEqual(reading_artifacts._submission_fields({"venue": "ICLR", "year": 2026}), {})
        self.assertEqual(reading_artifacts._source_label({}, {"venue": "ICLR", "year": 2026}), "ICLR 2026")

    def test_explicit_selection_does_not_fabricate_scores_or_enter_recommendation(self):
        papers, _ = self.fetch(client_with([[note("AbC"), note("abc")], []], 2))
        run = self.root / "runs" / "test"
        run.mkdir(parents=True)
        chosen_plan = metadata.validate_plan(plan())
        storage.write_json(run / "run.json", {"run_id": "test", "status": "active"})
        storage.write_json(run / "plan.json", chosen_plan)
        storage.write_json(run / "metadata.json", {"status": "complete", "papers": papers, "metadata_fingerprint": "sample", "plan_fingerprint": storage.stable_hash(chosen_plan)})
        result = sub.select_for_reading(run, ["AbC"])
        self.assertEqual(result["count"], 1)
        selected = storage.read_json(run / "shortlist.json")
        self.assertEqual(selected["papers"][0]["identifiers"]["openreview_id"], "AbC")
        self.assertNotIn("metadata_evaluation", selected["papers"][0])
        with self.assertRaises(ValueError):
            sub.select_for_reading(run, ["ABC"])
        with self.assertRaises(ValueError):
            sub.select_for_reading(run, ["AbC", "AbC"])
        self.assertEqual(sub.select_for_reading(run, all_submissions=True)["count"], 2)
        chosen_plan["workflow"]["stop_after"] = "recommendation"
        storage.write_json(run / "plan.json", chosen_plan)
        saved = storage.read_json(run / "metadata.json")
        saved["plan_fingerprint"] = storage.stable_hash(chosen_plan)
        storage.write_json(run / "metadata.json", saved)
        with self.assertRaisesRegex(ValueError, "Recommendation runs"):
            sub.select_for_reading(run, ["AbC"])


if __name__ == "__main__":
    unittest.main()
