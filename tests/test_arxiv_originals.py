from pathlib import Path
import json
import hashlib
import sys

import pymupdf as fitz
import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/recommend-papers/scripts"))
from recommend_service import arxiv_skim, cli, fulltext, originals, storage


@pytest.mark.parametrize("bad", ["https://example.org/abs/2401.00001", "wrong/abs/2401.00001v1",
                                 "https://arxiv.org/abs/path/2401.00001", "https://arxiv.org/abs/2401.00001?x=1",
                                 "https://user@arxiv.org/pdf/2401.00001v1.pdf", "2401.00001v0"])
def test_invalid_arxiv_locator(bad):
    with pytest.raises(ValueError):
        originals._identifier(bad)


@pytest.mark.parametrize("fields", [{}, {"paper": {"title": "Unidentified paper"}}])
def test_cached_ignores_receipts_without_an_identifiable_paper(tmp_path, monkeypatch, fields):
    monkeypatch.setattr(fulltext, "FULLTEXT_CACHE_ROOT", tmp_path)
    paper = {"channel": "arxiv", "identifiers": {"arxiv_versioned_id": "2401.00001v1"}}
    directory = fulltext.cache_directory(paper)
    directory.mkdir(parents=True)
    receipt = {"channel": "arxiv", "schema_version": fulltext.channel_for_paper(paper).fulltext_schema,
               "full_text_available": True, **fields}
    (directory / "acquisition.json").write_text(json.dumps(receipt), encoding="utf-8")
    assert fulltext.cached(paper) is None


def test_layout_is_separate_paged_text_from_verified_bytes(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "WORK_ROOT", tmp_path)
    monkeypatch.setattr(storage, "CACHE_ROOT", tmp_path / "cache")
    pdf = tmp_path / "paper.pdf"
    with fitz.open() as doc:
        doc.new_page().insert_text((50, 50), "Study")
        table = doc.new_page()
        table.insert_text((60, 80), "baseline")
        table.insert_text((280, 80), "47.9")
        doc.save(pdf)
    canonical = tmp_path / "full_text.txt"
    canonical.write_text("canonical text stays as acquired")
    digest = hashlib.sha256(pdf.read_bytes()).hexdigest()
    row = {"pdf_path": str(pdf), "text_path": str(canonical), "pdf_sha256": digest}
    result = Path(originals._layout_text(row))
    first, second = result.read_text().split("=== PDF page 2 ===")
    assert first.startswith("=== PDF page 1 ===") and "Study" in first
    assert any("baseline" in line and "47.9" in line for line in second.splitlines())
    assert canonical.read_text() == "canonical text stays as acquired"
    assert result.name == digest + ".txt" and hashlib.sha256(pdf.read_bytes()).hexdigest() == digest
    with pytest.raises(ValueError, match="changed"):
        originals._layout_text({**row, "pdf_sha256": "0" * 64})


def test_exact_originals_preserve_versions_and_skip_network_on_valid_pinned_hit(tmp_path, monkeypatch, capsys):
    for module, name, root in [(storage, "WORK_ROOT", tmp_path), (fulltext, "DATA_ROOT", tmp_path),
                               (fulltext, "FULLTEXT_CACHE_ROOT", tmp_path / "cache")]:
        monkeypatch.setattr(module, name, root)
    title = "Learning from comparative experiments"
    with fitz.open() as doc:
        page = doc.new_page()
        page.insert_text((50, 50), title + "\nJane Smith\nAbstract\n" +
                         "\n".join(["This study compares candidate methods on repeated experiments."] * 25))
        pdf = doc.tobytes()
    lookups, downloads = [], []

    def reply(url, content):
        r = requests.Response()
        r.status_code, r.url, r._content = 200, url, content
        r.headers["Content-Type"] = "application/pdf" if content.startswith(b"%PDF") else "application/atom+xml"
        return r

    def lookup(url, params, **kwargs):
        requested = params["id_list"].split(",")
        lookups.append(requested)
        entries = []
        for key in requested:
            # Simulate an upstream response that only knows a later version of the second paper.
            version = {"2401.00001v1":"2401.00001v1", "2401.00001":"2401.00001v2",
                       "2401.00002v1":"2401.00002v3"}[key]
            entries.append(f"<entry><id>http://arxiv.org/abs/{version}</id><title>{title}</title>"
                           "<author><name>Jane Smith</name></author><published>2024-01-01T00:00:00Z</published>"
                           "<updated>2024-01-02T00:00:00Z</updated><arxiv:journal_ref>Conference 2024</arxiv:journal_ref>"
                           "<arxiv:comment>Workshop paper</arxiv:comment></entry>")
        feed = '<feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">'
        return reply(url, (feed + "".join(entries) + "</feed>").encode())

    def download(url, **kwargs):
        downloads.append(url)
        return reply(url, pdf)

    monkeypatch.setattr(originals, "get", lookup)
    monkeypatch.setattr(fulltext, "get", download)
    command = ["originals", "https://arxiv.org/pdf/2401.00001v1.pdf#page=2", "2401.00002v1"]
    assert cli.main(command) == 2
    first, missing = json.loads(capsys.readouterr().out)["items"]
    assert first["arxiv_versioned_id"] == "2401.00001v1" and first["journal_ref"] == "Conference 2024"
    assert first["arxiv_comment"] == "Workshop paper"
    assert Path(first["pdf_path"]).read_bytes() == pdf and Path(first["text_path"]).is_file()
    assert missing["status"] == "unresolved"
    assert lookups == [["2401.00001v1", "2401.00002v1"]] and len(downloads) == 1
    assert cli.main(["originals", "2401.00001v1"]) == 0
    assert json.loads(capsys.readouterr().out)["items"][0]["cache_status"] == "hit"
    assert len(lookups) == len(downloads) == 1
    latest, pinned = originals.originals(["2401.00001", "2401.00001v1"])["items"]
    assert lookups[-1] == ["2401.00001"] and latest["arxiv_versioned_id"] == "2401.00001v2"
    assert pinned["pdf_path"] != latest["pdf_path"]


def test_offline_inventory_selects_only_explicit_matching_versions(tmp_path, monkeypatch):
    version = "2501.10001v1"
    def record(v):
        return {"source_type":"arxiv", "identifiers":{"arxiv_id":v.split("v")[0], "arxiv_versioned_id":v},
                "title":"Evaluating a classifier", "authors":["Alice Smith"], "url":"https://arxiv.org/abs/"+v}
    path = tmp_path / "inventory.json"
    # A stale or foreign landing page cannot supply the identity for another version.
    path.write_text(json.dumps({"papers":[record(version), {**record("2501.10002v1"), "url":"https://example.org/x"}]}))
    monkeypatch.setattr(originals, "_pinned_hit", lambda v:None)
    lookups = []
    def offline(url, params, **kwargs):
        lookups.append(params["id_list"])
        raise requests.HTTPError("429")
    monkeypatch.setattr(originals, "get", offline)
    monkeypatch.setattr(originals, "_fetch_original", lambda p:{"status":"ready", "pdf":p["pdf_url"]})
    result = originals.originals([version, "2501.10002v1", "2501.10001"], inventories=[tmp_path / "unavailable.json", path])
    assert result["unreadable_inventories"] == [str(tmp_path / "unavailable.json")]
    items = result["items"]
    assert items[0]["metadata_source"] == "supplied_inventory" and items[0]["pdf"].endswith(version)
    assert all(r["status"] == "lookup_failed" for r in items[1:])
    assert version not in ",".join(lookups).split(",") and lookups
    assert items[1]["url"] == "https://arxiv.org/abs/2501.10002v1"


def test_matched_inventory_keeps_complementary_fields_and_defers_conflicts(tmp_path):
    version = "2501.11111v2"
    row = {"channel":"arxiv","url":"https://arxiv.org/abs/"+version,"title":"Two inputs",
           "authors":["Elena Song"],"categories":["cs.CL"],"identifiers":{"arxiv_id":"2501.11111","arxiv_versioned_id":version,"doi":"10.1234/a"},
           "metadata":{"arxiv_journal_ref":"Proceedings 2025"}}
    other = {**row,"identifiers":{**row["identifiers"],"doi":""},"categories":["cs.LG"],"metadata":{}}
    paths = [tmp_path / "a.json", tmp_path / "b.json"]
    for path, item in zip(paths,(row,other)):
        path.write_text(json.dumps({"papers":[item]}))
    for order in (paths,paths[::-1]):
        records, unreadable = originals._inventory_versions(order, {version})
        assert not unreadable
        paper = records[version]
        assert paper["identifiers"]["doi"]=="10.1234/a" and paper["metadata"]["arxiv_journal_ref"]=="Proceedings 2025"
        assert paper["categories"]==["cs.CL","cs.LG"]
    other["identifiers"]["doi"]="10.1234/conflict"
    paths[1].write_text(json.dumps({"papers":[other]}))
    records, _ = originals._inventory_versions(paths, {version})
    assert records[version] is None


def test_rate_limited_originals_use_the_selected_history_and_pinned_pdf_for_each_id(monkeypatch):
    base = "2401.00001"
    calls, pdfs = [], []
    def offline(url, **kwargs):
        response = requests.Response()
        response.url, response.status_code = url, 429
        response.raise_for_status()
    def landing(url, **kwargs):
        key = url.rsplit("/", 1)[1]
        calls.append(key)
        response = requests.Response()
        response.url, response.status_code = url, 200
        # A bare ID must select the latest. A stale page for the other ID cannot answer it.
        paper_id = key.split("v")[0]
        selected = 3 if key == base else int(key[-1]) if "v" in key else 1
        history = []
        for n in (1, 2, 3):
            label = f"[v{n}]"
            if n != selected:
                label = f'<a href="/abs/{paper_id}v{n}">{label}</a>'
            history.append(f"<strong>{label}</strong> date" + ("<em>(withdrawn)</em>" if n == 2 else "") + "<br>")
        publication = '<meta name="citation_doi" content="10.1234/paper">' if selected == 3 else ""
        coauthor = '<meta name="citation_author" content="Lee, Ann">' if selected == 1 else ""
        journal = '<table><tr><td class="jref">Journal 8 (2026)</td></tr></table>' if selected == 3 else ""
        comment = '<table><tr><td class="comments">Under review</td></tr></table>' if selected == 1 else ""
        response._content = (f'<meta name="citation_arxiv_id" content="{paper_id}">'
                             f'<meta name="citation_title" content="Study v{selected}">'
                             f'<meta name="citation_author" content="Smith, Jane">'
                             f'<meta name="citation_pdf_url" content="https://arxiv.org/pdf/{paper_id}">'
                             f'{publication}{coauthor}<div id="abs"><div class="authors"><a>Jane Smith</a></div>{journal}{comment}</div>'
                             f'<div class="submission-history">{"".join(history)}</div>').encode()
        return response
    def fetch(paper):
        pdfs.append(paper["pdf_url"])
        return originals._result(paper, {"status": "ready"})
    monkeypatch.setattr(originals, "_pinned_hit", lambda _: None)
    monkeypatch.setattr(originals, "get", offline)
    monkeypatch.setattr(arxiv_skim, "get", landing)
    monkeypatch.setattr(originals, "_fetch_original", fetch)
    keys = [base, base + "v1", base + "v2", "2401.00002", base + "v1"]
    result = originals.originals(keys)
    latest, historical, withdrawn, stale, repeat = result["items"]
    assert [item["requested"] for item in result["items"]] == keys
    assert latest["arxiv_versioned_id"] == base + "v3" and latest["title"] == "Study v3"
    assert latest["authors"] == ["Jane Smith"]
    assert latest["doi"] == "10.1234/paper" and latest["journal_ref"] == "Journal 8 (2026)"
    assert historical == repeat and historical["title"] == "Study v1"
    assert historical["authors"] == ["Smith, Jane", "Lee, Ann"]  # The visible byline was incomplete.
    assert not historical["doi"] and not historical["journal_ref"] and historical["arxiv_comment"] == "Under review"
    assert historical["latest_version"]["url"].endswith(base + "v3")
    assert historical["metadata_source"] == "arxiv_abstract_page" and historical["version_checked_at"]
    assert withdrawn["status"] == "withdrawn" and "v2" in withdrawn["withdrawal_notice"]
    assert stale["status"] == "lookup_failed" and "different arXiv version" in stale["abstract_page_error"]
    assert sorted(calls) == sorted(set(keys))
    assert sorted(pdfs) == ["https://arxiv.org/pdf/" + base + suffix for suffix in ("v1", "v3")]


@pytest.mark.parametrize("code,payload", [(403, ""), (404, ""), (200, "<wrong/>")])
def test_originals_do_not_replace_permanent_or_invalid_atom_responses(monkeypatch, code, payload):
    def response(url, **kwargs):
        reply = requests.Response()
        reply.status_code, reply.url, reply._content = code, url, payload.encode()
        return reply
    monkeypatch.setattr(originals, "get", response)
    monkeypatch.setattr(arxiv_skim, "get", lambda *a, **k: pytest.fail("unexpected fallback"))
    assert originals.originals(["2401.00001"])["items"][0]["status"] == "lookup_failed"


def test_originals_honor_a_persisted_challenge(monkeypatch):
    from recommend_service.http import ServiceRequestDeferred

    def blocked(url, **kwargs):
        raise ServiceRequestDeferred("arxiv request deferred: challenge verification required")
    monkeypatch.setattr(originals, "get", blocked)
    monkeypatch.setattr(arxiv_skim, "get", lambda *a, **k: pytest.fail("unexpected fallback"))
    assert originals.originals(["2401.00001"])["items"][0]["status"] == "lookup_failed"


def test_cli_arxiv_attachments_use_resolved_versions_across_cache_and_lookup(monkeypatch, capsys):
    key = "2401.00001"
    version = key + "v2"
    record = {"channel": "arxiv", "title": "An example", "authors": ["Jane Smith"],
              "url": "https://arxiv.org/abs/" + version,
              "identifiers": {"arxiv_id": key, "arxiv_versioned_id": version}}
    monkeypatch.setattr(originals, "_pinned_hit", lambda v: {"paper": record, "status": "ready", "cache_status": "hit"} if v == version else None)
    monkeypatch.setattr(originals, "lookup_atom_ids", lambda batch: [record])
    monkeypatch.setattr(originals, "_fetch_original", lambda paper: originals._result(paper, {"status": "ready"}))
    checked = []
    def unavailable(v):
        checked.append(v)
        return {"attachment_status": "partial", "attachment_error": "Connection timed out", "attachments": []}
    monkeypatch.setattr(originals, "arxiv_attachments", unavailable)
    assert cli.main(["originals", "--attachments", version, key, "2401.00002v1"]) == 2
    result = json.loads(capsys.readouterr().out)
    pinned, latest, missing = result["items"]
    assert result["status"] == "partial" and result["ready"] == 2
    assert checked == [version] and pinned["cache_status"] == "hit"
    assert pinned["attachment_status"] == latest["attachment_status"] == missing["attachment_status"] == "partial"
    assert latest["attachment_error"] == "Connection timed out"
    assert missing["status"] == "unresolved" and "specific arXiv version" in missing["attachment_error"]


def test_confirmed_withdrawn_version_keeps_its_status_when_checking_attachments(monkeypatch):
    key = "2401.00001v1"
    monkeypatch.setattr(originals, "_pinned_hit", lambda _: None)
    monkeypatch.setattr(originals, "lookup_atom_ids", lambda _: (_ for _ in ()).throw(requests.Timeout()))
    monkeypatch.setattr(originals, "_abstract_original", lambda _: {"status": "withdrawn", "arxiv_versioned_id": key})
    checked = []
    def absent(v):
        checked.append(v)
        return {"attachment_status": "none_declared", "attachments": []}
    monkeypatch.setattr(originals, "arxiv_attachments", absent)
    row = originals.originals([key], attachments=True)["items"][0]
    assert checked == [key] and row["status"] == "withdrawn" and row["attachment_status"] == "none_declared"
