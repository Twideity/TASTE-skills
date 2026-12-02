from io import BytesIO
from pathlib import Path
from zipfile import ZipFile
import hashlib
import json
import sys
import zlib

import pymupdf
import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/recommend-papers/scripts"))
from recommend_service import cli, cvf, fulltext, originals, proceedings_attachments, storage

ANTHOLOGY = "https://aclanthology.org/2024.bea-1.5/"
CVF = "https://openaccess.thecvf.com/content/WACV2024W/Foo/html/Smith_Test_WACVW_2024_paper.html"
TITLE = "Comparative experiments across several methods"
AUTHOR = "Jane Smith"


def response(url, content):
    reply = requests.Response()
    reply.status_code, reply.url = 200, url
    reply._content, reply._content_consumed = content, True
    return reply


def document(title, author):
    with pymupdf.open() as doc:
        doc.new_page().insert_text((50, 50), f"{title}\n{author}\nAbstract\n" +
                                   "\n".join(["We studied the performance of different methods across datasets."] * 26))
        return doc.tobytes()


def landing(page, pdf, supplement):
    if page == ANTHOLOGY:
        return (f'<link rel="canonical" href="{page}"><meta name="citation_title" content="{TITLE}">'
                f'<meta name="citation_author" content="{AUTHOR}"><meta name="citation_pdf_url" content="{pdf}">'
                f'<meta name="citation_conference_title" content="BEA Workshop"><a class="btn-attachment" href="{supplement}">Supplement</a>').encode()
    return (f'<meta name="citation_author" content="{AUTHOR}"><meta name="citation_pdf_url" content="{pdf}">'
            f'<div id="content"><div id="papertitle">{TITLE}</div><a href="{pdf}">pdf</a>'
            f'<a href="{supplement}">supp</a></div>').encode()


def collection(pdf_crc=None, supplement=None, supplement_crc=None):
    pdf = f'<pdf hash="{pdf_crc}"/>' if pdf_crc else ""
    extra = f'<attachment type="supplement" hash="{supplement_crc}">{supplement}</attachment>' if supplement else ""
    return f'<collection id="2024.bea"><volume id="1"><paper id="5">{pdf}{extra}</paper></volume></collection>'.encode()


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    for owner, name, path in [(storage, "WORK_ROOT", tmp_path), (storage, "CACHE_ROOT", tmp_path / "cache"),
                              (fulltext, "DATA_ROOT", tmp_path), (fulltext, "FULLTEXT_CACHE_ROOT", tmp_path / "cache/fulltext")]:
        monkeypatch.setattr(owner, name, path)
    monkeypatch.setattr(fulltext, "cooldown_remaining", lambda _: 0)


@pytest.mark.parametrize("page, venue", [(ANTHOLOGY, "BEA Workshop"), (CVF, "WACV Workshop Foo")])
def test_exact_publisher_original_and_opt_in_attachment(isolated, monkeypatch, capsys, page, venue):
    pdf = originals.official_pdfs(page).pop()
    appendix = ("https://aclanthology.org/attachments/2024.bea-1.5.supplement.zip" if page == ANTHOLOGY else
                page.split("/html/")[0] + "/supplemental/Smith_Test_WACVW_2024_supplemental.pdf")
    paper = document(TITLE, AUTHOR)
    if page == ANTHOLOGY:
        with BytesIO() as handle:
            with ZipFile(handle, "w") as archive:
                archive.writestr("README.txt", "Official supporting material")
            extra = handle.getvalue()
    else:
        extra = document("Supplemental Material", "")
    def metadata(u, **kw):
        if u.endswith(".xml"):
            crc = f"{zlib.crc32(extra):08x}"
            return response(u, collection(f"{zlib.crc32(paper):08x}", appendix.rsplit("/", 1)[1], crc))
        return response(u, landing(page, pdf, appendix))
    monkeypatch.setattr(originals if page == ANTHOLOGY else cvf, "get", metadata)
    downloads = []
    def fetch(u, **kw):
        assert u in (pdf, appendix)
        downloads.append(u)
        return response(u, paper if u == pdf else extra)
    monkeypatch.setattr(fulltext, "get", fetch)
    monkeypatch.setattr(proceedings_attachments, "get", fetch)
    assert cli.main(["originals", page]) == 0
    assert json.loads(capsys.readouterr().out)["items"][0]["attachments"][0]["url"] == appendix
    assert downloads == [pdf]
    assert cli.main(["originals", "--attachments", "--layout", page]) == 0
    row = json.loads(capsys.readouterr().out)["items"][0]
    assert row["venue"] == venue and row["cache_status"] == "hit"
    assert Path(row["pdf_path"]).read_bytes() == paper and "PDF page 1" in Path(row["layout_text_path"]).read_text()
    assert row["attachment_status"] == "complete" and downloads == [pdf, appendix]
    supplement = row["attachments"][0]
    assert Path(supplement["local_path"]).read_bytes() == extra and supplement["sha256"] == hashlib.sha256(extra).hexdigest()
    if page == CVF:
        assert "PDF page 1" in Path(supplement["text_path"]).read_text()
    else:
        assert supplement["member_count"] == 1 and supplement["verified_crc32"] == f"{zlib.crc32(extra):08x}"
        assert row["verified_crc32"] == row["pdf_crc32"] == f"{zlib.crc32(paper):08x}"


@pytest.mark.parametrize("case", ["foreign_page", "other_primary", "foreign_redirect", "wrong_document", "bad_attachment", "cross_paper_attachment", "wrong_crc"])
def test_conflicting_provenance_and_broken_files(isolated, monkeypatch, case):
    pdf = "https://aclanthology.org/2024.bea-1.5.pdf"
    supplementary = "https://aclanthology.org/attachments/2024.bea-1.5.supp.pdf"
    if case == "cross_paper_attachment":
        supplementary = supplementary.replace("1.5.", "1.6.")
    html = landing(ANTHOLOGY, pdf if case != "other_primary" else pdf.replace("1.5.", "1.6."), supplementary)
    if case == "foreign_page":
        html = html.replace(ANTHOLOGY.encode(), ANTHOLOGY.replace("1.5/", "1.6/").encode())
    monkeypatch.setattr(originals, "get", lambda u, **kw: response(u, collection("01234567" if case == "wrong_crc" else None) if u.endswith(".xml") else html))
    calls = []
    def fetch(u, **kw):
        calls.append(u)
        returned = pdf.replace("1.5.", "1.6.") if case == "foreign_redirect" else u
        return response(returned, document("Another paper" if case == "wrong_document" else TITLE, AUTHOR))
    monkeypatch.setattr(fulltext, "get", fetch)
    monkeypatch.setattr(proceedings_attachments, "get", lambda u, **kw: response(u, b"An HTML error page"))
    result = originals.originals([ANTHOLOGY], attachments=True)
    row = result["items"][0]
    if case in ("bad_attachment", "cross_paper_attachment"):
        assert row["status"] == "ready" and row["attachment_status"] == result["status"] == "partial"
        assert "local_path" not in row["attachments"][0]
    else:
        assert "pdf_path" not in row and result["ready"] == 0
        assert calls == ([] if case in ("foreign_page", "other_primary") else [pdf])



def test_standard_cvf_supplement_filename_for_another_paper_is_not_downloaded(monkeypatch):
    prefix = CVF.split("/html/")[0] + "/supplemental/"
    assert proceedings_attachments._publisher_file(CVF, prefix + "Smith_Test_WACVW_2024_supplemental.pdf")
    other = prefix + "Jones_Test_WACVW_2024_supplemental.pdf"
    monkeypatch.setattr(proceedings_attachments, "get", lambda *a, **kw: pytest.fail("foreign paper"))
    assert proceedings_attachments._download(CVF, {"url": other})["status"] == "link_only"


def test_attachment_rejects_well_formed_bytes_with_a_different_publisher_checksum(isolated, monkeypatch):
    url = "https://aclanthology.org/attachments/2024.bea-1.5.supp.pdf"
    data = document("An Appendix", AUTHOR)
    monkeypatch.setattr(proceedings_attachments, "get", lambda u, **kw: response(u, data))
    with pytest.raises(ValueError, match="CRC32"):
        proceedings_attachments._download(ANTHOLOGY, {"url": url, "crc32": "00000000"})
    assert not list((storage.CACHE_ROOT / "attachments").iterdir())


def test_official_arxiv_and_anthology_doi_namespaces_and_versions():
    assert originals._identifier("https://doi.org/10.48550/arXiv.2611.41777") == "2611.41777"
    assert originals._identifier("DOI: 10.48550/arXiv.hep-th/9711200") == "hep-th/9711200"
    for doi in ("10.48550/arxiv.2611.41777v1", "10.48551/arxiv.2611.41777", "10.18653/v2/2020.acl-main.703"):
        assert originals._identifier(doi) == doi
    for doi in ("doi:10.18653/V1/2024.BEA-1.5", "https://doi.org/10.18653/2024.bea-1.5"):
        assert originals._identifier(doi) == ANTHOLOGY


@pytest.mark.parametrize("declared", ["10.18653/v1/2024.bea-1.5", "10.18653/2024.bea-1.5", ""])
def test_anthology_doi_must_match_official_page_even_with_a_direct_url_in_the_batch(isolated, monkeypatch, declared):
    def fetch(page, collection):
        assert page == ANTHOLOGY
        return {"identifiers": {"doi": declared}, "url": page}
    acquired = []
    def acquire(paper):
        acquired.append(paper["url"])
        return {"status": "ready", "doi": paper["identifiers"]["doi"]}
    monkeypatch.setattr(originals, "_proceedings_original", fetch)
    monkeypatch.setattr(originals, "_fetch_original", acquire)
    a, b = "10.18653/v1/2024.bea-1.5", "10.18653/2024.bea-1.5"
    rows = originals.originals([a, ANTHOLOGY, b])["items"]
    assert rows[1]["status"] == "ready"
    for row, wanted in ((rows[0], a), (rows[2], b)):
        assert row["status"] == ("ready" if declared == wanted else "unresolved")
    assert len(acquired) == (2 if declared else 1)
