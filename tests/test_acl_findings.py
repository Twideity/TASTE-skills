from pathlib import Path
import sys

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/recommend-papers/scripts"))
from recommend_service.channels import acl
from recommend_service.channels.registry import channel_for_paper
from recommend_service.channels.runtime import AuthoritativeEmptyCatalog, IncompleteCatalogError

SPEC = {"type": "venue", "venue_id": "acl", "years": [2025]}
PAPER = """<paper id="1"><title>A Paper about Language</title><author><last>Author</last></author>
<abstract>This study describes an experiment that tests language representation methods on public datasets.</abstract></paper>"""
MAIN = f'<collection id="2025.acl"><volume id="srw">{PAPER}</volume></collection>'
FINDINGS = f'<collection id="2025.findings"><volume id="emnlp">{PAPER}</volume><volume id="acl">{PAPER}</volume></collection>'


def serve(monkeypatch, main, findings):
    def get(url, **kwargs):
        value = findings if url.endswith(".findings.xml") else main
        if isinstance(value, Exception):
            raise value
        response = requests.Response()
        response.url = url
        response.status_code = value if isinstance(value, int) else 200
        response._content = b"" if isinstance(value, int) else value.encode()
        return response
    monkeypatch.setattr(acl, "get", get)


def test_acl_census_reconciles_both_collections_and_retains_official_workshop(monkeypatch):
    serve(monkeypatch, MAIN, FINDINGS)
    rows, proof = acl.CHANNEL.fetch_metadata(SPEC)
    assert [(r["identifiers"]["acl_anthology_id"], r["track"]) for r in rows] == [
        ("2025.acl-srw.1", "Student Research Workshop"), ("2025.findings-acl.1", "Findings of ACL"),
    ]
    assert [r["volumes"] for r in proof["requests"]] == [{"srw": 1}, {"acl": 1}]
    payload = {"papers": rows, "receipt": proof}
    assert acl._catalog_coverage(payload, SPEC)[0]
    assert not acl._catalog_coverage({**payload, "papers": rows[:1]}, SPEC)[0]
    assert not acl.CHANNEL.validate_cache({"schema_version": 4}, SPEC)[0]


@pytest.mark.parametrize("findings", [404, f'<collection id="2025.findings"><volume id="emnlp">{PAPER}</volume></collection>'])
def test_acl_main_only_requires_a_checked_findings_route(monkeypatch, findings):
    serve(monkeypatch, MAIN, findings)
    rows, proof = acl.CHANNEL.fetch_metadata(SPEC)
    assert len(rows) == 1 and proof["requests"][1]["volumes"] == {}
    assert acl._catalog_coverage({"papers": rows, "receipt": proof}, SPEC)[0]


def test_cli_acquires_exact_edition_on_empty_cache_and_screens_it_offline(tmp_path, monkeypatch, capsys):
    import json
    from recommend_service import cli, storage
    from recommend_service.channels import base

    monkeypatch.setattr(base, "METADATA_CACHE_ROOT", tmp_path)
    monkeypatch.setattr(storage, "WORK_ROOT", tmp_path)
    command = ["candidates", "ACL:2025", "--first", "unseen terminology", "--limit", "1"]
    assert cli.main(command) == 2
    assert "--fetch" in json.loads(capsys.readouterr().out)["message"]
    serve(monkeypatch, MAIN, FINDINGS)
    assert cli.main([*command, "--fetch"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["matched"] == 2 and result["next_offset"] == 1
    assert result["inventory_status"] == "complete" and result["adapter"] == "acl_anthology"
    assert len(json.loads(Path(result["metadata_path"]).read_text())["papers"]) == 2
    serve(monkeypatch, requests.ConnectionError("offline"), requests.ConnectionError("offline"))
    assert cli.main([*command, "--fetch", "--offset", "1"]) == 0
    assert json.loads(capsys.readouterr().out)["candidates"][0]["url"].endswith("/2025.findings-acl.1/")
    serve(monkeypatch, 403, FINDINGS)
    assert cli.main(["candidates", "ACL:2024", "--fetch"]) == 2
    failure = json.loads(capsys.readouterr().out)
    assert "403" in failure["message"] and not (tmp_path / "acl" / "2024.json").exists()


def test_cli_reads_legacy_edition_offline_and_refreshes_expired_edition(tmp_path, monkeypatch, capsys):
    import json
    from recommend_service import cli, metadata, storage
    from recommend_service.channels import base

    monkeypatch.setattr(base, "METADATA_CACHE_ROOT", tmp_path)
    monkeypatch.setattr(storage, "WORK_ROOT", tmp_path)
    serve(monkeypatch, MAIN, 404)
    old_date = "2020-01-01T00:00:00Z"
    with monkeypatch.context() as clock:
        clock.setattr(metadata, "now_iso", lambda: old_date)
        metadata.fetch_source(SPEC, policy="refresh", max_age_days=7)
    cached = tmp_path / "acl" / "2025.json"
    assert "allow_metadata_gaps" not in json.loads(cached.read_text())["source"]

    command = ["candidates", "ACL:2025"]
    serve(monkeypatch, requests.ConnectionError("offline"), requests.ConnectionError("offline"))
    assert cli.main(command) == 0
    assert json.loads(capsys.readouterr().out)["snapshot_as_of"] == old_date
    assert cli.main([*command, "--fetch"]) == 2
    assert json.loads(capsys.readouterr().out)["error_type"] == "ConnectionError"
    assert json.loads(cached.read_text())["fetched_at"] == old_date
    serve(monkeypatch, MAIN, FINDINGS)
    assert cli.main([*command, "--fetch"]) == 0
    refreshed = json.loads(capsys.readouterr().out)
    assert refreshed["matched"] == 2
    assert refreshed["fetched_at"] == json.loads(cached.read_text())["fetched_at"] != old_date


@pytest.mark.parametrize("main, findings, error", [
    (404, 404, AuthoritativeEmptyCatalog),
    (404, FINDINGS, IncompleteCatalogError),
    (MAIN.replace(PAPER, ""), FINDINGS, IncompleteCatalogError),
    (MAIN, FINDINGS.replace("2025.findings", "2024.findings"), IncompleteCatalogError),
    (MAIN, FINDINGS.replace(f'<volume id="acl">{PAPER}', '<volume id="acl">'), IncompleteCatalogError),
    (MAIN, 206, IncompleteCatalogError),
    (MAIN, 503, requests.HTTPError),
    (MAIN, requests.Timeout(), requests.Timeout),
])
def test_incomplete_or_failed_routes_cannot_publish_acl_coverage(monkeypatch, main, findings, error):
    serve(monkeypatch, main, findings)
    with pytest.raises(error):
        acl.fetch_metadata(SPEC)


def test_findings_pdf_owner_exact_id_and_redirect_version():
    paper_id = "2025.findings-acl.1"
    landing = f"https://aclanthology.org/{paper_id}/"
    pdf = f"https://aclanthology.org/{paper_id}.pdf"
    assert channel_for_paper({"url": landing}).id == "acl"
    paper = {"identifiers": {"acl_anthology_id": paper_id}}
    candidate, = acl.CHANNEL.fulltext.candidates(paper)
    assert (candidate["url"], candidate["kind"]) == (pdf, "acl_anthology_pdf")
    attempt = {**candidate, "requested_url": pdf}
    validate = acl.CHANNEL.validate_fulltext_identity
    assert validate(paper, "", attempt, True)[0]
    assert not validate(paper, "", attempt, False)[0]
    for other in (pdf.replace(".1.pdf", ".10.pdf"), pdf.replace("findings-acl", "findings-emnlp"), pdf.replace("aclanthology.org", "example.com")):
        assert not validate(paper, paper_id, {**attempt, "url": other}, True)[0]
    versioned = pdf.replace(".pdf", "v2.pdf")
    pinned = {**paper, "pdf_url": versioned}
    assert [c["url"] for c in acl.CHANNEL.fulltext.candidates(pinned)] == [versioned]
    assert validate(pinned, "", {**attempt, "url": versioned, "requested_url": versioned}, True)[0]
    assert not validate(pinned, "", {**attempt, "url": pdf.replace(".pdf", "v1.pdf"), "requested_url": versioned}, True)[0]


def test_named_workshop_volume_yields_full_offline_inventory(tmp_path, monkeypatch, capsys):
    import json
    from recommend_service import cli, storage
    from recommend_service.channels import anthology

    attached = PAPER.replace("</paper>", '<pdf hash="12345678"/><attachment type="note" hash="0000000f">odd.spelling.zip</attachment><attachment type="data"/></paper>')
    collection = '<collection id="2024.bea"><volume id="1">' + attached + '<paper id="2"><title>Uncertain</title></paper></volume><volume id="2">' + PAPER + '</volume></collection>'
    calls = []
    def fetch(url, **kwargs):
        calls.append(url)
        response = requests.Response()
        response.url, response.status_code, response._content = url, 200, collection.encode()
        return response
    monkeypatch.setattr(anthology, "get", fetch)
    monkeypatch.setattr(storage, "METADATA_CACHE_ROOT", tmp_path)
    monkeypatch.setattr(storage, "WORK_ROOT", tmp_path)
    assert cli.main(["candidates", "https://aclanthology.org/volumes/2024.bea-1/", "--limit", "1"]) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["matched"] == 2 and first["next_offset"] == 1
    assert first["missing_abstract_count"] == 1
    assert first["candidates"][0]["pdf_crc32"] == "12345678"
    file, unresolved = first["candidates"][0]["attachments"]
    assert file == {"url":"https://aclanthology.org/attachments/odd.spelling.zip", "kind":"note", "crc32":"0000000f"}
    assert unresolved["status"] == "unresolved_locator"
    assert first["candidates"][0]["abstract"] and first["candidates"][0]["url"].endswith("2024.bea-1.1/")
    assert cli.main(["candidates", first["metadata_path"], "--offset", "1"]) == 0
    last = json.loads(capsys.readouterr().out)
    assert last["next_offset"] is None and last["candidates"][0]["abstract"] == ""
    assert len(calls) == 1
    assert cli.main(["candidates", "https://aclanthology.org/volumes/2024.bea-3/"]) == 2
    assert "No unique volume" in json.loads(capsys.readouterr().out)["message"]
