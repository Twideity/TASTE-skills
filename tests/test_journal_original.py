import hashlib
import io
from pathlib import Path
import sys
from zipfile import ZipFile

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/recommend-papers/scripts"))
from recommend_service import journal_original as journal, proceedings_attachments as attachments


def test_recognizes_only_supported_article_ids():
    doi = "10.1038/s41467-023-37236-y"
    assert journal.journal_identifier("https://doi.org/" + doi.upper()) == doi
    assert journal.journal_identifier("https://pubmed.ncbi.nlm.nih.gov/37045814/") == "https://europepmc.org/article/MED/37045814"
    assert journal.journal_identifier("https://pmc.ncbi.nlm.nih.gov/articles/PMC10097814/") == "PMC10097814"
    assert journal.journal_identifier("https://other.example/article/MED/37045814") is None
    assert journal.journal_identifier("https://aclanthology.org/2025.acl-long.7/") is None


def response(data):
    import json
    r = requests.Response()
    r.status_code = 200
    r._content = json.dumps(data).encode()
    return r


def test_exact_crossref_article_outside_configured_catalog(monkeypatch):
    doi = "10.21105/joss.02104"
    def get(url, **kwargs):
        if url.startswith(journal.europepmc.API):
            return response({"hitCount": 0})
        assert url == "https://api.crossref.org/works/" + doi
        return response({"status": "ok", "message-type": "work", "message": {
            "type": "journal-article", "DOI": doi, "container-title": ["Journal of Open Source Software"],
            "title": ["PySINDy"], "author": [{"family": "Silva"}]}})
    monkeypatch.setattr(journal, "get", get)
    paper = journal.journal_paper(doi)
    assert (paper["channel"], paper["venue"], paper["identifiers"]["doi"]) == ("journal", "Journal of Open Source Software", doi)


def test_identifier_mismatch_and_index_ambiguity(monkeypatch):
    monkeypatch.setattr(journal, "get", lambda *args, **kw: response({"hitCount": 1, "resultList": {"result": [
        {"source": "MED", "id": "111", "title": "Wrong record", "pmcid": "PMC111"}]}}))
    with pytest.raises(ValueError, match="different article"):
        journal.journal_paper("PMC999")
    monkeypatch.setattr(journal, "get", lambda *args, **kw: response({"hitCount": 2, "resultList": {"result": []}}))
    with pytest.raises(ValueError, match="unique"):
        journal.journal_paper("https://europepmc.org/article/MED/999")
    monkeypatch.setattr(journal, "get", lambda *args, **kw: response({"status": "ok", "message-type": "work", "message": {"DOI": "10.1000/unrelated", "type": "journal-article"}}))
    with pytest.raises(ValueError, match="matching journal"):
        journal.journal_paper("10.1000/test")


def test_only_downloads_labels_from_selected_pmc_deposit(monkeypatch):
    versions = [{"pmcid": "PMC7", "version": v, "metadata_url": f"https://example.test/v{v}"} for v in (2, 1)]
    paper = {"identifiers": {"doi": "10.1000/test"}, "metadata": {"pmc_cloud": {"versions": versions}}}
    def files(record, **kwargs):
        assert record is versions[1] and kwargs["labels"]
        return {"label_status": "jats_checked", "files": [
            {"name": "s.pdf", "url": "https://example.test/s.pdf", "md5": "123", "jats_roles": ["supplement"]},
            {"name": "figure.jpg", "jats_roles": ["figure"]}], "other_supplement_references": ["s2.csv"]}
    monkeypatch.setattr(journal.pmc_cloud, "deposit_files", files)
    monkeypatch.setattr(journal, "download_declared_file", lambda url, f, *, expected_md5: {**f, "status": "ready", "verified_md5": expected_md5})
    result = journal.journal_attachments(paper, {"pmc_source": {"version": 1, "pmcid": "PMC7"}})
    assert result["attachment_status"] == "partial" and result["attachment_scope"].endswith("/v1")
    assert [f["status"] for f in result["attachments"]] == ["ready", "link_only"]
    assert result["attachments"][0]["verified_md5"] == "123"


def test_corrupted_deposit_attachment_is_rejected_before_publication(monkeypatch, tmp_path):
    url = "https://pmc-oa-opendata.s3.amazonaws.com/PMC123.1/s1.zip"
    raw = io.BytesIO()
    with ZipFile(raw, "w") as z:
        z.writestr("data.txt", "measurements")
    content = raw.getvalue()
    def get(*args, **kwargs):
        r = requests.Response()
        r.status_code, r.url, r.raw = 200, url, io.BytesIO(content)
        return r
    monkeypatch.setattr(attachments, "get", get)
    monkeypatch.setattr(attachments.storage, "CACHE_ROOT", tmp_path)
    monkeypatch.setattr(attachments.storage, "safe_write_target", lambda p: p)
    with pytest.raises(ValueError, match="checksum"):
        attachments.download_declared_file(url, {}, expected_md5="0" * 32)
    assert not list((tmp_path / "attachments").iterdir())
    expected = hashlib.md5(content).hexdigest()
    assert attachments.download_declared_file(url, {}, expected_md5=expected)["verified_md5"] == expected


def test_identified_but_unsupported_work_type_names_the_crossref_type(monkeypatch):
    doi = "10.9999/example-dataset"
    def get(url, **kwargs):
        if url.startswith(journal.europepmc.API):
            return response({"hitCount": 0})
        return response({"status": "ok", "message-type": "work", "message": {"type": "dataset", "DOI": doi}})
    monkeypatch.setattr(journal, "get", get)
    with pytest.raises(ValueError, match="Unsupported Crossref work type.*dataset"):
        journal.journal_paper(doi)
