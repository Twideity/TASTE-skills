from types import SimpleNamespace

import pytest
from bs4 import BeautifulSoup
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/recommend-papers/scripts"))
from recommend_service.channels import icml

SLIDES = "https://icml.cc/media/icml-2024/Slides/34602.pdf"
POSTER = "https://icml.cc/media/PosterPDFs/ICML%202024/34602.pdf"
LANDING = "https://proceedings.mlr.press/v235/yang24p.html"
PDF = "https://proceedings.mlr.press/v235/yang24p/yang24p.pdf"
EVENT = "https://icml.cc/virtual/2024/poster/34602"


@pytest.mark.parametrize("asset", [SLIDES, POSTER])
def test_presentation_urls_cannot_be_papers_even_if_title_and_authors_match(asset):
    paper = {"venue": "ICML", "year": 2024, "url": EVENT, "pdf_url": asset,
             "metadata": {"official_paper_pdf_url": LANDING, "pdf_url": asset}}
    cleaned = icml.clean_paper_links(paper)
    assert cleaned["pdf_url"] == PDF and paper["pdf_url"] == asset
    candidates = icml.CHANNEL.pdf_candidates(paper)
    assert PDF in [c["url"] for c in candidates]
    assert all(c["url"] != asset for c in candidates)
    for first, final in ((PDF, asset), (asset, PDF)):
        attempt = {"kind": "icml_official_pdf", "requested_url": first, "url": final}
        assert not icml.CHANNEL.validate_fulltext_identity(paper, "", attempt, True)[0]
    attempt = {"kind": "icml_official_pdf", "requested_url": PDF, "url": PDF}
    assert icml.CHANNEL.validate_fulltext_identity(paper, "", attempt, True)[0]
    assert not icml.CHANNEL.validate_fulltext_identity(paper, "", attempt, False)[0]


def test_legacy_record_can_recover_separately_labeled_paper_from_same_event(monkeypatch):
    page = f'<a title="Slides" href="{SLIDES}">Slides</a><a href="{POSTER}">Poster</a><a class="href_Poster" title="PDF" href="{PDF}">PDF</a>'
    paper = {"url": EVENT, "year": 2024, "pdf_url": SLIDES}
    response = SimpleNamespace(url=EVENT, text=page)
    monkeypatch.setattr(icml, "response", lambda *a, **k: response)
    assert icml.resolve_paper(paper)["pdf_url"] == PDF
    response.url = EVENT.replace("2024", "2023")
    assert not icml.resolve_paper(paper)["pdf_url"]
    assert icml._detail_pdf(BeautifulSoup('<a title="Poster" href="https://example.org/opaque.pdf">PDF</a>', "html.parser"), EVENT) == ""


def test_legacy_record_keeps_known_note_identity_without_network(monkeypatch):
    monkeypatch.setattr(icml, "response", lambda *a, **k: pytest.fail("unnecessary detail request"))
    paper = {"url": EVENT, "year": 2024, "pdf_url": SLIDES, "identifiers": {"openreview_id": "PaperA"}}
    cleaned = icml.resolve_paper(paper)
    assert cleaned["pdf_url"] == "https://openreview.net/pdf?id=PaperA"
    assert not icml.CHANNEL.validate_fulltext_identity(cleaned, "", {"kind": "icml_official_pdf", "url": "https://openreview.net/pdf?id=Papera"}, True)[0]


def test_paper_button_requires_a_pdf_or_recognized_paper_locator():
    html = f'<a href="https://example.org/research">Paper</a><a href="{LANDING}">Paper PDF</a>'
    assert icml._detail_pdf(BeautifulSoup(html, "html.parser"), EVENT) == PDF
    forum = '<a href="https://openreview.net/forum?id=PaperA">Paper</a>'
    assert icml._detail_pdf(BeautifulSoup(forum, "html.parser"), EVENT) == "https://openreview.net/pdf?id=PaperA"
    assert not icml._paper_pdf("https://openreview.net/forum?id=bad%20id")
    assert icml.clean_paper_links({"pdf_url": LANDING})["pdf_url"] == PDF


def test_detail_with_only_slides_retains_official_paper_link(monkeypatch):
    import requests
    result = requests.Response()
    result.url = EVENT
    result.status_code = 200
    result._content = (f'<meta name="citation_abstract" content="We study a rigorous evaluation of the generalization of learning algorithms and compare with baselines across a range of settings."><meta name="citation_author" content="Jane Smith"><a href="{SLIDES}">Slides</a>').encode()
    monkeypatch.setattr(icml, "response", lambda *a, **k: result)
    paper = {"url": EVENT, "metadata": {"official_paper_url": "https://openreview.net/forum?id=PaperA"}}
    icml._detail(paper)
    assert paper["pdf_url"] == "https://openreview.net/pdf?id=PaperA"


def test_pdf_candidate_collection_drops_a_presentation_from_any_route(monkeypatch):
    from recommend_service import fulltext

    channel = SimpleNamespace(id="icml", fulltext=SimpleNamespace(fallback_routes=[]),
                              pdf_candidates=lambda _: [{"url": SLIDES, "kind": "example"},
                                                        {"url": PDF, "kind": "example"}])
    monkeypatch.setattr(fulltext, "channel_for_paper", lambda _: channel)
    candidates, _ = fulltext._candidate_urls({}, include_oa_lookups=False)
    assert [c["url"] for c in candidates] == [PDF]
