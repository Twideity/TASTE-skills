import json
from pathlib import Path
import sys
from urllib.parse import urljoin

import pytest
import requests
from bs4 import BeautifulSoup

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/recommend-papers/scripts"))
from recommend_service import arxiv_skim, arxiv_trace, cli


def test_focus_uses_whole_words_and_clips_at_the_real_hit(monkeypatch):
    markup = """<article><h1>Audit</h1><section class="ltx_section"><h2>Study</h2>
    <p class="ltx_p" id="wrong">In each country, human reviewers were recruited.</p>
    <p class="ltx_p" id="actual">Discount rates were recorded. """ + "Unrelated details. " * 40 + """
    Human reviewers verified the counts.</p></section></article>"""
    url = "https://arxiv.org/html/2501.00001v1"
    monkeypatch.setattr(arxiv_skim, "_read_article", lambda key: (BeautifulSoup(markup, "html.parser").article, url, url))
    item, = arxiv_skim.skim(["2501.00001"], ["count", "human"])["items"]
    sample, = item["passages"]
    assert sample["url"].endswith("#actual")
    assert "Human reviewers verified the counts" in sample["excerpt"]


def test_skim_uses_body_context_preserves_citations_and_keeps_unread_candidates(monkeypatch, capsys):
    base = "https://arxiv.org/html/2501.00001v2"
    markup = """<article><h1>A comparison</h1><div class="ltx_abstract"><p class="ltx_p">label-free claim</p></div>
    <section class="ltx_section" id="m"><h2>Protocol</h2><p class="ltx_p">Method overview.</p>
    <p class="ltx_p" id="budget">The transfer step needs feedback. See <a href="#b1">[1]</a>.</p></section>
    <section class="ltx_section" id="e"><h2>Experiments</h2><figure id="table"><figcaption>Table: observed outcomes</figcaption></figure></section>
    <section class="ltx_bibliography"><p class="ltx_p">feedback only in bibliography</p>
    <li class="ltx_bibitem" id="b1">Other team. Independent measurement.</li></section></article>"""
    calls = []
    def read(key):
        calls.append(key)
        if key.endswith("2"):
            raise ValueError("unavailable")
        return BeautifulSoup(markup, "html.parser").article, base, base
    monkeypatch.setattr(arxiv_skim, "_read_article", read)
    assert cli.main(["skim", "2501.00001", "2501.00002", "--focus", "feedback"]) == 2
    output = json.loads(capsys.readouterr().out)
    paper, missing = output["items"]
    assert calls == ["2501.00001", "2501.00002"] and output["status"] == "partial"
    assert missing["status"] == "unavailable"
    passage, caption = paper["passages"]
    assert passage["url"] == base + "#budget" and "needs feedback" in passage["excerpt"]
    assert passage["cited_in_passage"] == [{"reference": "Other team. Independent measurement.", "url": base+"#b1"}]
    assert caption["kind"] == "caption" and caption["url"] == base+"#table"
    assert "claim" not in str(paper) and "only in bibliography" not in str(paper)


def test_unsampled_exhibits_remain_discoverable_and_open_to_original_rows(monkeypatch):
    base = "https://arxiv.org/html/2501.00001v2"
    body = "".join(f'<section class="ltx_section"><h2>Study {i}</h2>'
                   '<p class="ltx_p">A measured outcome.</p></section>' for i in range(6))
    markup = f"""<article><h1>Comparisons</h1>{body}
    <section class="ltx_appendix" id="A"><h2>Additional experiments</h2>
    <figure id="wrapper"><figure id="A.T2">
    <figcaption>Table 2. Ablation of the training conditions. {"Details " * 40}</figcaption>
    <table class="ltx_tabular"><tr><th>Condition</th><th>Accuracy</th></tr>
    <tr><td>Held out</td><td>0.27</td></tr></table></figure></figure>
    <figure id="A.F3"><figcaption>Figure 3. Transfer to easier tasks.</figcaption>
    <figcaption>Figure 4. Transfer to harder tasks.</figcaption></figure></section></article>"""
    original = BeautifulSoup(markup, "html.parser").article, base, base
    monkeypatch.setattr(arxiv_skim, "_read_article", lambda key: original)
    monkeypatch.setattr(arxiv_trace, "_read_article", lambda key: original)
    item, = arxiv_skim.skim(["2501.00001"], ["measured outcome"])["items"]
    assert item["shown"] == 6 and item["other_sections"] == ["Additional experiments"]
    exhibits = item["exhibit_captions_by_fragment"]
    assert set(exhibits) == {"#A.T2", "#A.F3"}
    assert exhibits["#A.F3"] == ["Figure 3. Transfer to easier tasks.", "Figure 4. Transfer to harder tasks."]
    preview, = exhibits["#A.T2"]
    assert preview.startswith("Table 2. Ablation") and preview.endswith("…") and len(preview) <= 96
    assert "0.27" not in str(item)
    exhibit, = arxiv_trace.trace(urljoin(item["url"], "#A.T2"), [])["exhibits"]
    assert exhibit["url"] == base + "#A.T2" and exhibit["tables"] == [[["Condition", "Accuracy"], ["Held out", "0.27"]]]


def test_focus_recovers_distant_phrase_and_other_nested_appendix_passage(monkeypatch):
    base = "https://arxiv.org/html/2501.00001v1"
    markup = f"""<article><h1>Study</h1><section class="ltx_section" id="S1"><h2>Experiments</h2>
    <section class="ltx_subsection"><h3>Main comparison</h3><p class="ltx_p" id="result">
    First signal. {"Detail. " * 90} Separate outcome fell by 5% in the held-out comparison.</p></section></section>
    <section class="ltx_appendix" id="A"><h2>Appendix</h2><figure id="cap">
    <figcaption>First signal and separate outcome.</figcaption></figure>
    <section class="ltx_subsection"><h3>Paired comparison</h3><p class="ltx_p" id="paired">
    Separate outcomes increased under the second condition.</p></section></section>
    <section class="ltx_bibliography"><p class="ltx_p">A reference-only phrase.</p></section></article>"""
    original = BeautifulSoup(markup, "html.parser").article, base, base
    monkeypatch.setattr(arxiv_skim, "_read_article", lambda key: original)
    default, = arxiv_skim.skim(["2501.00001v1"])["items"]
    assert "additional_focus_samples" not in default
    paper, = arxiv_skim.skim(["2501.00001v1"], ["first signal", "separate outcome", "reference-only"])["items"]
    assert paper["shown"] == 2
    assert "Separate outcome" not in paper["passages"][0]["excerpt"]
    samples = paper["additional_focus_samples"]
    assert set(samples) == {"separate outcome"}
    body, appendix = samples["separate outcome"]["body"], samples["separate outcome"]["appendix"]
    assert body["url"] == base + "#result" and body["section"] == "Main comparison"
    assert "Separate outcome fell by 5% in the held-out comparison." in body["excerpt"]
    assert appendix["url"] == base + "#paired" and appendix["section"] == "Paired comparison"
    assert "increased under the second condition" in appendix["excerpt"]


def test_focus_table_rows_keep_grid_conditions_and_match_inside_a_cell(monkeypatch):
    base = "https://arxiv.org/html/2501.00001v1"
    markup = """<article><h1>Study</h1><section class="ltx_section"><h2>Experiments</h2>
    <figure id="list"><figcaption>Model catalogue</figcaption><table class="ltx_tabular">
    <tr><td>Frozen model</td><td>Released</td></tr></table></figure>
    <figure id="study"><figcaption>Study conditions</figcaption><table class="ltx_tabular">
    <tr><th>Model</th><th colspan="2">Error (two seeds)</th></tr>
    <tr><td rowspan="2">Frozen model</td><td>0.91</td><td>0.93</td></tr>
    <tr><td>0.99</td><td>0.98</td></tr>
    <tr><td>Adapted model</td><td>0.81</td><td>0.78</td></tr></table></figure>
    </section></article>"""
    original = BeautifulSoup(markup, "html.parser").article, base, base
    monkeypatch.setattr(arxiv_skim, "_read_article", lambda key: original)
    paper, = arxiv_skim.skim(["2501.00001v1"], ["frozen model", "adapted model", "0.99", "0.81 0.78"])["items"]
    samples = paper["additional_focus_samples"]
    assert set(samples) == {"frozen model", "adapted model", "0.99"}
    row = samples["frozen model"]["table"]
    assert row == {"url": base + "#study", "row_number": 2, "caption": "Study conditions",
                   "cells": [{"text": "Frozen model", "rowspan": "2"}, "0.91", "0.93"],
                   "first_row": ["Model", {"text": "Error (two seeds)", "colspan": "2"}]}
    assert samples["adapted model"]["table"]["cells"] == ["Adapted model", "0.81", "0.78"]
    inherited = samples["0.99"]["table"]
    assert inherited["cells"] == ["0.99", "0.98"]
    assert inherited["preceding_merged_rows"] == [{"row_number": 2, "cells": row["cells"]}]


@pytest.mark.parametrize("header_group, column_mark", [("ltx_thead", ""), ("ltx_tbody", "ltx_th_column")])
def test_table_sample_uses_headers_from_its_own_grid_and_current_panel(monkeypatch, header_group, column_mark):
    base = "https://arxiv.org/html/2501.00001v1"
    markup = f"""<article><h1>Study</h1><section class="ltx_section"><h2>Experiments</h2>
    <figure id="study"><figcaption><span class="ltx_tag_table">Table 1:</span> Measurements</figcaption>
    <table class="ltx_tabular"><thead><tr><th>Calories</th></tr></thead><tr><td>7</td></tr></table>
    <span class="ltx_tabular"><span class="{header_group}">
    <span class="ltx_tr"><span class="ltx_td {column_mark}">Model</span><span class="ltx_td {column_mark}">Time</span></span>
    <span class="ltx_tr"><span class="ltx_td {column_mark}">Size</span><span class="ltx_td {column_mark}">Milliseconds</span></span>
    <span class="ltx_tr"><span class="ltx_td ltx_th ltx_colspan_2 {column_mark}">Older panel</span></span></span>
    <span class="ltx_tbody"><span class="ltx_tr"><span class="ltx_td">Small</span><span class="ltx_td">8</span></span>
    <span class="ltx_tr"><span class="ltx_td ltx_th ltx_colspan_2">Larger panel</span></span>
    <span class="ltx_tr"><span class="ltx_td">Deep</span><span class="ltx_td">19.64</span></span></span></span>
    </figure></section></article>"""
    original = BeautifulSoup(markup, "html.parser").article, base, base
    monkeypatch.setattr(arxiv_skim, "_read_article", lambda key: original)
    paper, = arxiv_skim.skim(["2501.00001v1"], ["19.64"])["items"]
    sample = paper["additional_focus_samples"]["19.64"]["table"]
    assert sample["grid_number"] == 2 and sample["row_number"] == 6
    assert sample["first_row"] == ["Model", "Time"] and sample["cells"] == ["Deep", "19.64"]
    assert sample["additional_heading_rows"] == [
        {"row_number": 2, "cells": ["Size", "Milliseconds"]},
        {"row_number": 5, "cells": [{"text": "Larger panel", "colspan": "2"}]},
    ]


def test_skim_distinguishes_version_withdrawals_from_author_comments(monkeypatch):
    paper_id = "2501.00001"
    url = "https://arxiv.org/abs/" + paper_id
    withdrawn = {1, 3}
    def landing(page, **kwargs):
        selected = int(page[-1])
        history = []
        for version in (1, 2, 3):
            label = f"[v{version}]"
            if version != selected:
                label = f'<a href="{url}v{version}">{label}</a>'
            mark = "<em>(withdrawn)</em>" if version in withdrawn else ""
            history.append(f"<strong>{label}</strong> Mon, 1 Jan (13 KB){mark}<br/>")
        resp = requests.Response()
        resp.status_code, resp.url = 200, page
        resp._content = (f'<meta name="citation_arxiv_id" content="{paper_id}"><div id="abs">'
                         '<span class="error">A newer version of this paper has been withdrawn</span>'
                         '<table><tr><td class="comments">Previous work was withdrawn.</td></tr></table></div>'
                         f'<div class="submission-history">{"".join(history)}</div>').encode()
        return resp
    def html(key, needles):
        if key.endswith("v3"):
            resp = requests.Response()
            resp.status_code = 404
            resp.raise_for_status()
        return {"status": "ok", "url": "https://arxiv.org/html/" + key}
    monkeypatch.setattr(arxiv_skim, "get", landing)
    monkeypatch.setattr(arxiv_skim, "_skim_one", html)
    current, = arxiv_skim.skim([paper_id + "v3"])["items"]
    assert current["status"] == "withdrawn" and current["version_status_url"] == url + "v3"
    assert current["arxiv_comment"] == "Previous work was withdrawn."
    old, replaced = arxiv_skim.skim([paper_id + "v1", paper_id + "v2"], check_status=True)["items"]
    assert old["status"] == "withdrawn" and old["version_status_url"] == url + "v1"
    assert replaced["status"] == "ok" and replaced["version_status"] == "no_withdrawal_mark"
    assert replaced["latest_version"] == {"url": url + "v3", "version_status": "withdrawn"}
    assert "withdrawal_notice" not in replaced
    withdrawn.remove(3)
    rereleased, = arxiv_skim.skim([paper_id + "v3"])["items"]
    assert rereleased["version_status"] == "no_withdrawal_mark" and "withdrawal_notice" not in rereleased
    # A landing page for a different identity cannot clear the requested version.
    wrong = arxiv_skim.skim(["2501.99999v2"], check_status=True)
    assert wrong["status"] == "partial" and wrong["items"][0]["version_status"] == "unverified"


@pytest.mark.parametrize("code", [404, 410])
def test_missing_html_hands_off_the_selected_pdf_and_marks_unsearchable_pages(tmp_path, monkeypatch, capsys, code):
    import pymupdf as fitz
    from recommend_service import originals

    pdf = tmp_path / "paper.pdf"
    with fitz.open() as doc:
        doc.new_page().insert_text((72, 72), "Introduction")
        doc.new_page().insert_text((72, 72), "Ablation on skipped steps.")
        doc.new_page()
        doc.save(pdf)
    def missing(url, **kwargs):
        response = requests.Response()
        response.status_code, response.url = code, url
        return response
    def fetch(paper):
        assert paper["title"] == "Study" and paper["pdf_url"] == "https://arxiv.org/pdf/2501.00001v2"
        return originals._result(paper, {"status": "ready", "pdf_path": str(pdf), "text_path": "verified.txt"})
    soup = BeautifulSoup('<meta name="citation_title" content="Study"><meta name="citation_author" content="A. Author">', "html.parser")
    history = {"version_status": "no_withdrawal_mark", "version_status_url": "https://arxiv.org/abs/2501.00001v2"}
    monkeypatch.setattr(arxiv_trace, "get", missing)
    monkeypatch.setattr(arxiv_skim, "_abstract_page", lambda key: (soup, history.copy()))
    monkeypatch.setattr(originals, "_fetch_original", fetch)
    assert cli.main(["skim", "2501.00001", "--focus", "skipped steps"]) == 2
    result = json.loads(capsys.readouterr().out)
    paper, = result["items"]
    assert result["status"] == "partial" and paper["status"] == "ok" and str(code) in paper["html_error"]
    assert paper["url"].endswith("2501.00001v2") and paper["pdf_path"] == str(pdf) and paper["text_path"] == "verified.txt"
    assert paper["pdf_focus"] == {"status": "partial", "phrases": ["skipped steps"], "pages": 3,
                                 "pages_without_text": [3], "pages_matching_any_phrase": [2]}

    monkeypatch.setattr(originals, "_fetch_original", lambda p: {"status": "unavailable", "failure_kind": "identity_mismatch"})
    failed, = arxiv_skim.skim(["2501.00001"])["items"]
    assert failed["status"] == "unavailable" and failed["pdf_error"] == "identity_mismatch" and str(code) in failed["message"]
    assert "pdf_path" not in failed


def test_pdf_fallback_respects_access_and_unverified_version(monkeypatch):
    def fail(code):
        response = requests.Response()
        response.status_code = code
        response.raise_for_status()
    monkeypatch.setattr(arxiv_skim, "_skim_one", lambda *args: fail(403))
    monkeypatch.setattr(arxiv_skim, "_abstract_page", lambda key: pytest.fail("unexpected status request"))
    monkeypatch.setattr(arxiv_skim, "_original_from_abstract", lambda *args: pytest.fail("unexpected PDF request"))
    denied, = arxiv_skim.skim(["2501.00001"])["items"]
    assert denied["status"] == "unavailable" and "403" in denied["message"]
    monkeypatch.setattr(arxiv_skim, "_skim_one", lambda *args: fail(404))
    monkeypatch.setattr(arxiv_skim, "_abstract_page", lambda key: fail(429))
    unverified, = arxiv_skim.skim(["2501.00001"])["items"]
    assert unverified["status"] == "unavailable" and unverified["version_status"] == "unverified"
    assert "429" in unverified["version_check_error"] and "404" in unverified["message"]
