from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/recommend-papers/scripts"))
from recommend_service import fulltext

import pymupdf as fitz
import pytest

TITLE = "Tabular Models 3.5: Technical Report"
VERSION = "2609.12345v2"
URL = f"https://arxiv.org/pdf/{VERSION}"
PAPER = {"channel": "arxiv", "title": TITLE, "authors": ["Alice Winters", "Ben Silva"],
         "identifiers": {"arxiv_versioned_id": VERSION}}
BYLINE = "Example Team (see Appendix A for the list of contributors)"


def paper_pdf(*, byline=BYLINE, stamp=VERSION, target=2, heading="A Contributors", roster="Research: Alice Winters, Ben Silva", front_authors=""):
    with fitz.open() as doc:
        for _ in range(3):
            doc.new_page()
        first, references, appendix = doc[0], doc[1], doc[2]
        first.insert_text((50, 45), TITLE)
        first.insert_text((50, 80), byline)
        if front_authors:
            first.insert_text((50, 105), front_authors)
        first.insert_text((50, 130), "Abstract")
        first.insert_text((50, 165), "arXiv:" + stamp)
        first.insert_text((50, 210), "\n".join(["The experiments compare predictions for tabular data."] * 31))
        references.insert_text((50, 45), "References")
        references.insert_text((50, 80), "Previous study: Alice Winters, Ben Silva.")
        appendix.insert_text((50, 45), heading)
        appendix.insert_text((50, 85), roster + ".")
        appendix.insert_text((50, 130), "B Acknowledgements")
        appendix.insert_text((50, 170), "Reviewers: Alice Winters, Ben Silva.")
        if target is not None:
            first.insert_link({"kind": fitz.LINK_GOTO, "from": first.search_for(byline)[0],
                               "page": target, "to": fitz.Point(50, 45)})
        return doc.tobytes()


def check(content, target_dir, paper=PAPER, url=URL, kind="arxiv_official_pdf"):
    return fulltext._validate_pdf_content(paper, content, target_dir,
                                         {"url": url, "requested_url": URL, "kind": kind})[2]


def test_official_team_pdf_verifies_linked_roster(tmp_path):
    result = check(paper_pdf(), tmp_path)
    assert result["accepted"]
    audit = result["identity_audit"]
    assert not audit["baseline_title_author_ok"]
    assert audit["linked_contributor_roster"] == {
        "appendix": "A", "page": 3, "expected_authors": 2, "roster_authors": 2, "accepted": True,
    }


@pytest.mark.parametrize("pdf,paper,attempt", [
    ({}, {"title": "Tabular Models 3.0: Technical Report"}, {}),
    ({}, {"authors": ["Alice Winters", "Another Silva"]}, {}),
    ({"roster": "Research: Alice Winters, Ben Silva, Unlisted Author"}, {}, {}),
    ({"roster": "Related work by Alice Winters and Ben Silva"}, {}, {}),
    ({"roster": "Different Contributors"}, {}, {}),  # names appear in references and acknowledgements
    ({"stamp": "2609.12345v1"}, {}, {}),
    ({"heading": "C Contributors"}, {}, {}),
    ({"target": 1}, {}, {}),  # the byline points to the references page
    ({"target": None}, {}, {}),
    ({}, {}, {"url": URL.replace("v2", "v1")}),
    ({}, {}, {"url": URL.replace("arxiv.org", "example.org")}),
    ({}, {}, {"kind": "other_pdf"}),
])
def test_team_pdf_requires_the_declared_source_version_title_and_full_roster(tmp_path, pdf, paper, attempt):
    assert not check(paper_pdf(**pdf), tmp_path, {**PAPER, **paper}, **attempt)["accepted"]


def test_personal_byline_keeps_existing_identity_check(tmp_path):
    result = check(paper_pdf(byline="Alice Winters and Ben Silva", target=None), tmp_path)
    assert result["accepted"] and result["identity_audit"]["baseline_title_author_ok"]
    assert "linked_contributor_roster" not in result["identity_audit"]


def test_complete_plain_author_list_in_declared_appendix(tmp_path):
    content = paper_pdf(byline="Example Consortium (authors listed in Appendix A)",
                        heading="Appendix A: Authors", roster="Alice Winters and Ben Silva")
    audit = check(content, tmp_path)["identity_audit"]
    assert audit["linked_contributor_roster"]["accepted"]


def test_front_personal_authors_remain_sufficient_without_an_appendix_link(tmp_path):
    result = check(paper_pdf(front_authors="Alice Winters and Ben Silva", target=None), tmp_path)
    assert result["accepted"] and result["identity_audit"]["baseline_title_author_ok"]


def test_team_pdf_revalidates_on_cache_read(tmp_path, monkeypatch):
    import requests
    from recommend_service import storage

    content = paper_pdf()

    def fetch(url, **kwargs):
        assert url == URL
        response = requests.Response()
        response.status_code, response.url, response._content = 200, URL, content
        return response

    monkeypatch.setattr(fulltext, "get", fetch)
    monkeypatch.setattr(fulltext, "cooldown_remaining", lambda service: 0)
    monkeypatch.setattr(storage, "WORK_ROOT", tmp_path)
    monkeypatch.setattr(fulltext, "DATA_ROOT", tmp_path)
    monkeypatch.setattr(fulltext, "FULLTEXT_CACHE_ROOT", tmp_path / "cache")
    work = tmp_path / "article"
    result = fulltext.acquire(PAPER, work)
    assert result["full_text_available"]
    fulltext.publish_cache(PAPER, work, result)
    assert fulltext.cached(PAPER)["cache_status"] == "hit"
    assert fulltext.cached({**PAPER, "authors": ["Another Winters", "Ben Silva"]}) is None


@pytest.mark.parametrize("stamp,authors,locator,accepted", [
    (VERSION,"Alice Winters, Ben Silva",URL,True),
    ("2609.12345v1","Alice Winters, Ben Silva",URL,False),
    (VERSION,"Unrelated Author",URL,False),
    (VERSION,"Alice Winters, Ben Silva",URL.replace("v2","v1"),False),
])
def test_registered_subtitle_requires_exact_stamp_title_and_visible_byline(tmp_path, stamp, authors, locator, accepted):
    with fitz.open() as doc:
        page=doc.new_page()
        page.insert_text((40,50),"Unrelated-looking printed title")
        page.insert_text((40,75),authors)
        page.insert_text((40,105),"Abstract")
        page.insert_text((40,145),"arXiv:"+stamp+"  [cs.LG]  1 Apr 2026")
        page.insert_text((40,180),"\n".join(["We measure the quality of classification results."]*30))
        doc.set_metadata({"title":TITLE})
        content=doc.tobytes()
    result=check(content,tmp_path,url=locator)
    assert result["accepted"] is accepted
    if accepted: assert result["identity_audit"]["arxiv_front_page_evidence"] == "stamped_pdf_title_and_byline"


def test_wrong_printed_version_overrules_matching_title_and_authors(tmp_path):
    data = paper_pdf(front_authors="Alice Winters, Ben Silva", stamp="2609.12345v1  [cs.LG]  1 Apr 2026")
    result = check(data, tmp_path)
    assert not result["accepted"]
    assert result["identity_audit"]["conflicting_printed_versions"] == ["2609.12345v1"]


def test_unrelated_team_name_cannot_match_only_the_word_team(tmp_path):
    result = check(paper_pdf(), tmp_path, {**PAPER, "authors":["Unrelated Team"]})
    assert not result["accepted"]
