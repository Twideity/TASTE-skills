from pathlib import Path
import hashlib
import json
import sys

import pymupdf as fitz
import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/recommend-papers/scripts"))
from recommend_service import cli, fulltext, originals, storage


PAGE = "https://proceedings.mlr.press/v306/xie26y.html"
PDF = "https://raw.githubusercontent.com/mlresearch/v306/main/assets/xie26y/xie26y.pdf"
VENUE = "International Conference on Machine Learning"
TITLE = "Learning from comparative experiments"
HTML = (f'<meta name="citation_conference_title" content="{VENUE}"><meta name="citation_title" content="{TITLE}">'
        f'<meta name="citation_author" content="Jane Smith"><meta name="citation_abstract_html_url" content="{PAGE}">'
        f'<meta name="citation_publication_date" content="2026/09/29"><meta name="citation_pdf_url" content="{PDF}">'
        f'<a href="{PDF}">Download PDF</a>')


def reply(url, content, status=200):
    r = requests.Response()
    r.status_code, r.url, r._content = status, url, content
    return r


def document(title, author):
    with fitz.open() as doc:
        doc.new_page().insert_text((50, 50), f"{title}\n{author}\nAbstract\n" +
                                   "\n".join(["We compared several methods across repeated experiments."] * 27))
        return doc.tobytes()


@pytest.fixture
def empty_cache(monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "WORK_ROOT", tmp_path)
    monkeypatch.setattr(fulltext, "DATA_ROOT", tmp_path)
    monkeypatch.setattr(fulltext, "FULLTEXT_CACHE_ROOT", tmp_path / "cache")
    monkeypatch.setattr(fulltext, "cooldown_remaining", lambda _: 0)


def test_mixed_originals_cli_follows_declared_pdf_and_reuses_verified_bytes(empty_cache, monkeypatch, capsys):
    arxiv = "2401.00001v2"
    feed = (f'<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>http://arxiv.org/abs/{arxiv}</id>'
            f'<title>{TITLE}</title><author><name>Jane Smith</name></author></entry></feed>')
    official = document(TITLE, "Jane Smith")
    preprint = document(TITLE, "Jane Smith\nPreprint")
    lookups, downloads = [], []

    def lookup(url, **kwargs):
        lookups.append(url)
        return reply(url, (HTML if url == PAGE else feed).encode())

    def download(url, **kwargs):
        downloads.append(url)
        assert url in (PDF, f"https://arxiv.org/pdf/{arxiv}")
        return reply(url, official if url == PDF else preprint)

    monkeypatch.setattr(originals, "get", lookup)
    monkeypatch.setattr(fulltext, "get", download)
    assert cli.main(["originals", arxiv, PAGE, PAGE]) == 0
    first, second, duplicate = json.loads(capsys.readouterr().out)["items"]
    assert first["requested"] == arxiv and first["arxiv_versioned_id"] == arxiv
    assert second == duplicate and second["channel"] == "icml" and second["venue"] == "ICML"
    assert second["requested"] == second["url"] == PAGE and second["pdf_url"] == PDF
    assert second["title"] == TITLE and second["authors"] == ["Jane Smith"] and second["published"] == "2026-09-29"
    assert all(field not in second for field in ("arxiv_versioned_id", "journal_ref", "updated"))
    assert Path(second["pdf_path"]).read_bytes() == official and Path(first["pdf_path"]).read_bytes() == preprint
    assert second["pdf_sha256"] == hashlib.sha256(official).hexdigest()
    assert sorted(downloads) == sorted([PDF, f"https://arxiv.org/pdf/{arxiv}"])
    assert lookups.count(PAGE) == 1
    assert originals.originals([PAGE])["items"][0]["cache_status"] == "hit"
    assert len(downloads) == 2 and lookups.count(PAGE) == 2


@pytest.mark.parametrize(("before", "after"), [
    (VENUE, ""),
    (TITLE, ""), ("Jane Smith", ""), (PAGE, PAGE.replace("xie26y", "other26")),
    ('name="citation_pdf_url" content="' + PDF, 'name="citation_pdf_url" content="' + PDF.replace("xie26y", "other26")),
    (PDF, PDF.replace("/mlresearch/", "/another-owner/")), (PDF, PDF.replace("/v306/", "/v305/")),
])
def test_incomplete_or_conflicting_pmlr_metadata_never_starts_acquisition(monkeypatch, before, after):
    monkeypatch.setattr(originals, "get", lambda url, **kw: reply(url, HTML.replace(before, after).encode()))
    monkeypatch.setattr(fulltext, "get", lambda *a, **kw: pytest.fail("unexpected acquisition"))
    assert originals.originals([PAGE])["items"][0]["status"] == "unresolved"


def test_download_button_with_historical_single_file_path(monkeypatch):
    link = "http://proceedings.mlr.press/v306/xie26y.pdf"
    page = HTML.replace(f'<meta name="citation_pdf_url" content="{PDF}">', "").replace(PDF, link)
    monkeypatch.setattr(originals, "get", lambda url, **kw: reply(url, page.encode()))
    assert originals._pmlr_original(PAGE)["pdf_url"] == link.replace("http:", "https:")


def test_same_title_cache_from_other_source_is_replaced_by_advertised_pdf(empty_cache, monkeypatch):
    previous_url = "https://proceedings.mlr.press/v306/xie26y/xie26y.pdf"
    documents = {previous_url: document(TITLE, "Jane Smith\nPrevious version"),
                 PDF: document(TITLE, "Jane Smith\nProceedings version")}
    downloads = []

    def download(url, **kwargs):
        downloads.append(url)
        return reply(url, documents[url])

    monkeypatch.setattr(originals, "get", lambda url, **kw: reply(url, HTML.encode()))
    monkeypatch.setattr(fulltext, "get", download)
    paper = originals._pmlr_original(PAGE)
    previous = originals._fetch_original({**paper, "pdf_url": previous_url, "metadata": {}})
    current = originals.originals([PAGE])["items"][0]
    assert previous["status"] == current["status"] == "ready" and downloads == [previous_url, PDF]
    assert current["pdf_sha256"] == hashlib.sha256(documents[PDF]).hexdigest() != previous["pdf_sha256"]


@pytest.mark.parametrize("failure", ["wrong_pdf", "redirect", "http_error"])
def test_advertised_pdf_failure_does_not_return_other_version(empty_cache, monkeypatch, failure):
    content = document("Different paper", "Luis Lopez") if failure == "wrong_pdf" else document(TITLE, "Jane Smith")
    downloads = []

    def download(url, **kwargs):
        downloads.append(url)
        return reply(PDF.replace("xie26y", "other26") if failure == "redirect" else url,
                     content, 404 if failure == "http_error" else 200)

    monkeypatch.setattr(originals, "get", lambda url, **kw: reply(url, HTML.encode()))
    monkeypatch.setattr(fulltext, "get", download)
    result = originals.originals([PAGE])
    assert result["ready"] == 0 and "pdf_path" not in result["items"][0]
    assert downloads == [PDF]


def test_pmlr_keeps_declared_extra_separate_from_primary(monkeypatch):
    supplement = "https://proceedings.mlr.press/v306/xie26y/author-supp.pdf"
    html = HTML + f'<div id="extras"><a href="{PDF}">Download PDF</a><a href="{supplement}">Supplementary PDF</a></div>'
    monkeypatch.setattr(originals, "get", lambda url, **kw: reply(url, html.encode()))
    paper = originals._pmlr_original(PAGE)
    assert paper["pdf_url"] == PDF
    assert originals._result(paper, {"status":"ready"})["attachments"] == [{"kind":"Supplementary PDF","url":supplement}]


def test_other_pmlr_proceedings_use_their_published_venue(empty_cache, monkeypatch):
    venue = "Workshop at the International Conference on Machine Learning"
    monkeypatch.setattr(originals, "get", lambda url, **kw: reply(url, HTML.replace(VENUE, venue).encode()))
    monkeypatch.setattr(fulltext, "get", lambda url, **kw: reply(url, document(TITLE, "Jane Smith")))
    row = originals.originals([PAGE])["items"][0]
    assert row["status"] == "ready" and row["venue"] == venue and row["channel"] == "pmlr"


def test_publisher_and_tex_pdf_umlaut_spellings_agree_without_accepting_different_authors():
    paper = {"title": TITLE, "authors": ["David Ruegamer"]}
    for spelling in ("R¨ugamer", "Rügamer"):
        assert fulltext._identity_ok(paper, f"{TITLE}\nDavid {spelling}\nAbstract")
    assert not fulltext._identity_ok(paper, f"{TITLE}\nDavid Reugamer\nAbstract")
