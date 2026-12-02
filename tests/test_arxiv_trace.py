from pathlib import Path
import base64
import hashlib
import json
import sys

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/recommend-papers/scripts"))
from recommend_service import arxiv_skim, arxiv_trace, cli, http, storage


PAPER = "2501.00001"
URL = "https://arxiv.org/html/" + PAPER
HTML = """
<a aria-label="Back to abstract page" href="/abs/2501.00001v2">Abstract</a>
<article class="ltx_document"><h1>A comparison</h1>
<div id="p1"><p class="ltx_p">We repeated <a href="#b1">[1]</a>; see <a href="#T1">Table 1</a>.</p></div>
<p class="ltx_p" id="p2">Other matters.</p>
<figure id="T1"><figcaption>Table 1. Measurements from <a href="#b2">[2]</a></figcaption>
<table class="ltx_tabular"><tr><th rowspan="2">Model</th><th colspan="2">Cost</th></tr>
<tr><td>Time</td><td>Space</td></tr><tr><td>A</td><td>1</td><td>2</td></tr></table></figure>
<figure id="F2"><figcaption>Other figure</figcaption></figure>
<ul class="ltx_bibliography"><li class="ltx_bibitem" id="b1">The cited method</li>
<li class="ltx_bibitem" id="b2">Other data, <a href="https://example.org/study">paper</a></li></ul>
</article>"""


@pytest.fixture(autouse=True)
def isolated_reader(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "WORK_ROOT", tmp_path.resolve())
    monkeypatch.setattr(storage, "CACHE_ROOT", tmp_path / "cache")
    monkeypatch.setattr(http, "HTTP_STATE_ROOT", tmp_path / "http")


def serve(monkeypatch, *, body=HTML, final=URL):
    def get(url, *, url_validator, timeout):
        url_validator(url)
        response = requests.Response()
        response.status_code, response.url, response._content = 200, final, body.encode()
        return response
    monkeypatch.setattr(arxiv_trace, "get", get)


def test_local_pdf_traces_wrapped_terms_to_their_own_page_links(tmp_path, capsys):
    import pymupdf as fitz

    path = tmp_path / "paper.pdf"
    with fitz.open() as doc:
        page = doc.new_page()
        page.insert_text((40, 70), "Human post-editing and trans-\nlation effort.")
        page.insert_text((320, 70), "A different reference.")
        for label, url in [("Human", "https://example.org/study"), ("different", "https://example.org/other")]:
            page.insert_link({"kind": fitz.LINK_URI, "from": page.search_for(label)[0], "uri": url})
        doc.new_page()
        doc.save(path)
    assert cli.main(["trace", str(path), "translation effort"]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["pages_without_text"] == [2] and result["status"] == "partial"
    passage, = result["passages"]
    assert passage["page"] == 1 and passage["links"] == ["https://example.org/study"]
    assert "post-editing" in passage["text"]


def test_cli_traces_citation_to_experiment_and_preserves_table_provenance(monkeypatch, capsys):
    serve(monkeypatch)
    assert cli.main(["trace", URL + "#T1", "the cited method"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["url"] == URL + "v2"
    assert result["matched_reference_ids"] == ["b1"]
    passage, = result["passages"]
    assert passage["url"].endswith("#p1") and passage["cites"] == ["b1"]
    exhibit, = result["exhibits"]
    assert exhibit["url"].endswith("#T1") and exhibit["cites"] == ["b2"]
    assert exhibit["tables"][0][0] == [{"text": "Model", "rowspan": "2"}, {"text": "Cost", "colspan": "2"}]
    assert exhibit["tables"][0][-1] == ["A", "1", "2"]
    assert result["references"]["b2"]["links"] == ["https://example.org/study"]
    absent = arxiv_trace.trace(PAPER, ["unknown"])
    assert not any(absent[k] for k in ("passages", "exhibits", "references"))


@pytest.mark.parametrize(("requested", "final", "body"), [
    (PAPER + "v1", URL + "v1", HTML), (PAPER, URL + "v1", HTML),
    (PAPER, URL, HTML.replace('aria-label="Back to abstract page"', 'class="unrelated"')),
    (PAPER, "https://example.org/html/" + PAPER, HTML)])
def test_inconsistent_version_or_identity_fails(monkeypatch, requested, final, body):
    serve(monkeypatch, body=body, final=final)
    with pytest.raises(ValueError):
        arxiv_trace.trace(requested, ["method"])


def test_numbered_tables_and_anchors_return_only_the_requested_exhibits(monkeypatch, capsys):
    body = HTML.replace("Table 1. Measurements", '<span class="ltx_tag_table">Table 1:</span> Measurements')
    serve(monkeypatch, body=body)
    assert cli.main(["trace", URL, "--table"]) == 0
    index = json.loads(capsys.readouterr().out)
    entry, = index["tables"]
    assert entry["url"] == URL + "v2#T1" and "Measurements" in entry["caption"]
    for args in ([URL, "--table", "1"], [URL + "#T1"]):
        assert cli.main(["trace", *args]) == 0
        data = json.loads(capsys.readouterr().out)
        assert not data["passages"] and data["exhibits"][0]["url"] == URL + "v2#T1"
        assert len(data["exhibits"]) == 1 and list(data["references"]) == ["b2"]
    assert cli.main(["trace", URL, "--table", "1", "10"]) == 2
    partial = json.loads(capsys.readouterr().out)
    assert partial["status"] == "partial" and partial["unresolved_exhibits"] == ["10"]
    assert cli.main(["trace", URL + "#unknown"]) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "unavailable"
    serve(monkeypatch, body=body.replace("/abs/", "/html/"))
    with pytest.raises(ValueError, match="abstract link"):
        arxiv_trace.trace(PAPER, [], ["1"])


def test_comparison_search_matches_within_one_table_and_preserves_other_rows(monkeypatch, capsys):
    extra = '<figure id="T2"><figcaption>Cost overview</figcaption><table class="ltx_tabular"><tr><td>Cost</td></tr></table></figure>'
    serve(monkeypatch, body=HTML.replace("</article>", extra + "</article>"))
    assert cli.main(["trace", PAPER, "model", "cost", "--table"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["table_search"] == {"terms": ["model", "cost"], "tables_searched": 2}
    only, = result["exhibits"]
    assert only["url"].endswith("v2#T1") and only["tables"][0][-1] == ["A", "1", "2"]
    assert not result["passages"] and "b2" in result["references"]
    miss = arxiv_trace.trace(PAPER, ["repeated", "cost"], tables=[])
    assert not miss["exhibits"]
    assert [t["url"].split("#")[-1] for t in miss["tables"]] == ["T1", "T2"]


def test_comparison_search_keeps_separate_grids_under_a_shared_caption_separate(monkeypatch):
    extra = """<figure id="T3"><figcaption>SFT and OPD results</figcaption>
    <table class="ltx_tabular"><tr><td>SFT</td><td>5</td></tr></table>
    <table class="ltx_tabular"><tr><td>OPD</td><td>7</td></tr></table></figure>"""
    serve(monkeypatch, body=HTML.replace("</article>", extra + "</article>"))
    result = arxiv_trace.trace(PAPER, ["SFT", "OPD"], tables=[])
    assert not result["exhibits"]
    assert result["caption_matches"] == [{"url": URL + "v2#T3", "caption": "SFT and OPD results"}]
    only, = arxiv_trace.trace(PAPER, ["OPD"], tables=[])["exhibits"]
    assert only["tables"] == [[["OPD", "7"]]]


def test_numbered_tables_share_a_panel_but_keep_their_own_caption_and_grid(monkeypatch):
    # Layout used for Tables 2 and 3 in arXiv:2608.18040v1.
    extra = """<figure id="wrapper"><div><figure id="panel">
    <div><table class="ltx_tabular" id="g2"><tr><td>Text-to-image</td></tr></table></div>
    <figcaption><span class="ltx_tag ltx_tag_figure">Table 2:</span> Schedule</figcaption>
    <div><table class="ltx_tabular" id="g3"><tr><td>Inpainting</td></tr></table></div>
    <figcaption><span class="ltx_tag ltx_tag_figure">Table 3:</span> Reconstruction</figcaption>
    </figure></div></figure>"""
    serve(monkeypatch, body=HTML.replace("</article>", extra + "</article>"))
    index = arxiv_trace.trace(PAPER, [], tables=[])["tables"]
    assert [t["url"].split("#")[-1] for t in index] == ["T1", "g2", "g3"]
    for result in (arxiv_trace.trace(PAPER, [], tables=["3"]),
                   arxiv_trace.trace(PAPER, ["inpainting"], tables=[]),
                   arxiv_trace.trace(index[-1]["url"], [])):
        exhibit, = result["exhibits"]
        assert exhibit["caption"] == "Table 3: Reconstruction"
        assert exhibit["tables"] == [[["Inpainting"]]]
    group = arxiv_trace.trace(URL + "#wrapper", [])["exhibits"]
    assert [e["caption"] for e in group] == ["Table 2: Schedule", "Table 3: Reconstruction"]


def test_forward_citations_in_nested_grids_belong_to_their_own_table(monkeypatch):
    extra = """<figure id="outer"><figcaption>Combined results</figcaption><figure id="pair">
    <table class="ltx_tabular" id="g1"><tr><td>Schedule</td></tr></table>
    <figcaption><span class="ltx_tag">Table 2:</span><cite><a href="#b1">1</a></cite></figcaption>
    <table class="ltx_tabular" id="g2"><tr><td>Inpainting <cite><a href="#b2">2</a></cite></td></tr></table>
    <figcaption><span class="ltx_tag">Table 3:</span> Fidelity</figcaption></figure></figure>"""
    serve(monkeypatch, body=HTML.replace("</article>", extra + "</article>"))
    for terms, tables in [([], ["3"]), (["Inpainting"], [])]:
        paper, = arxiv_trace.trace(PAPER, terms, tables=tables, references=True)["papers"]
        assert paper["identity"].endswith("#b2")
        assert paper["cited_reference"]["cited_at"] == [URL + "v2#g2"]
    both = arxiv_trace.trace(PAPER, [], references=True)["papers"]
    assert {p["identity"].split("#")[-1]: p["cited_reference"]["cited_at"] for p in both} == {
        "b1": [URL + "v2#g1"], "b2": [URL + "v2#g2"]}


def test_unpaired_captions_are_exposed_without_joining_them_to_data(monkeypatch):
    extra = """<figure id="amb"><table class="ltx_tabular" id="g1"><tr><td>A</td></tr></table>
    <table class="ltx_tabular" id="g2"><tr><td>Selected</td></tr></table>
    <figcaption><span class="ltx_tag">Table 2:</span><cite><a href="#b1">1</a></cite></figcaption>
    <figcaption><span class="ltx_tag">Table 3:</span> Caption</figcaption></figure>"""
    serve(monkeypatch, body=HTML.replace("</article>", extra + "</article>"))
    exhibit, = arxiv_trace.trace(PAPER, ["Selected"], tables=[])["exhibits"]
    assert not exhibit["caption"] and exhibit["unassigned_captions"] == ["Table 2: 1", "Table 3: Caption"]
    assert not arxiv_trace.trace(PAPER, ["Selected"], tables=[], references=True)["papers"]
    assert arxiv_trace.trace(PAPER, [], tables=["2"])["status"] == "unavailable"


def test_caption_and_standalone_grid_in_one_minipage(monkeypatch):
    panel = """<div class="ltx_minipage"><figure id="TX"><figcaption>
    <span class="ltx_tag">Table S4:</span>Matched latency</figcaption></figure>
    <div><table class="ltx_tabular"><tr><td>Control</td><td>7</td></tr></table></div></div>"""
    for content, linked in ((panel, True), (panel.replace("<div><table", "<div>Separate result<table"), False)):
        serve(monkeypatch, body=HTML.replace("</article>", content + "</article>"))
        item, = arxiv_trace.trace(PAPER, [], tables=["S4"])["exhibits"]
        assert item.get("tables", []) == ([[["Control", "7"]]] if linked else [])


def test_latexml_span_grid_preserves_its_grouped_headers(monkeypatch):
    # A-FloPS Tables 1 and 2 use LaTeXML classes on spans instead of HTML table elements.
    extra = """<figure id="S"><span class="ltx_tabular"><span class="ltx_tr">
    <span class="ltx_td ltx_rowspan_2">Steps</span><span class="ltx_td ltx_colspan_2">UniPC</span>
    </span><span class="ltx_tr"><span class="ltx_td">FID</span><span class="ltx_td">IS</span></span>
    </span><figcaption><span class="ltx_tag_table">Table 2:</span>DiT results</figcaption></figure>
    <figure id="F"><span class="ltx_tabular"><span class="ltx_tr"><span class="ltx_td">Panel</span>
    </span></span><figcaption><span class="ltx_tag">Figure 9:</span>Rating form</figcaption></figure>"""
    serve(monkeypatch, body=HTML.replace("</article>", extra + "</article>"))
    result = arxiv_trace.trace(PAPER, ["unipc", "fid"], tables=[])
    assert result["table_search"]["tables_searched"] == 2
    only, = result["exhibits"]
    assert only["tables"] == [[[{"text": "Steps", "rowspan": "2"}, {"text": "UniPC", "colspan": "2"}],
                               ["FID", "IS"]]]


def test_pinned_trace_and_skim_reuse_offline_but_latest_and_status_stay_live(monkeypatch):
    body = HTML.replace('</h1>', '</h1><section class="ltx_section"><h2>Results</h2>').replace('</article>', '</section></article>')
    body = body.replace('href="#b2"', f'href="{URL}#b2"')  # The server rendered an unversioned local link.
    serve(monkeypatch, body=body)
    first = arxiv_trace.trace(URL + "#T1", [])
    assert first["url"] == URL + "v2"

    def offline(*args, **kwargs):
        raise requests.ConnectionError("offline")
    monkeypatch.setattr(arxiv_trace, "get", offline)
    assert arxiv_trace.trace(first["url"] + "#T1", []) == first
    with pytest.raises(requests.ConnectionError):
        arxiv_trace.trace(PAPER, [], tables=[])

    status_calls = []
    def check_status(url, **kwargs):
        status_calls.append(url)
        raise requests.ConnectionError("offline")
    monkeypatch.setattr(arxiv_skim, "get", check_status)
    row, = arxiv_skim.skim([PAPER + "v2"], check_status=True)["items"]
    assert row["status"] == "ok" and row["version_status"] == "unverified"
    assert status_calls == [URL.replace("/html/", "/abs/") + "v2"]

    serve(monkeypatch, body=body.replace("/abs/" + PAPER + "v2", "/abs/" + PAPER + "v3"))
    assert arxiv_trace.trace(PAPER, [], tables=[])["url"] == URL + "v3"


@pytest.mark.parametrize("damage", ["source", "digest", "version", "not_article", "bad_bytes"])
def test_invalid_cached_html_must_return_to_the_source(monkeypatch, damage):
    serve(monkeypatch)
    arxiv_trace.trace(PAPER, [], tables=[])
    cached, = storage.CACHE_ROOT.rglob("*.json")
    entry = json.loads(cached.read_text())
    if damage == "source":
        entry["url"] = "https://example.org/html/" + PAPER
    elif damage == "digest":
        entry["sha256"] = "wrong"
    elif damage == "bad_bytes":
        cached.write_bytes(b"\xff")
    else:
        body = HTML.replace("/abs/" + PAPER + "v2", "/abs/" + PAPER + "v1") if damage == "version" else "<h1>Verify your browser</h1>"
        entry.update(html_base64=base64.b64encode(body.encode()).decode(), sha256=hashlib.sha256(body.encode()).hexdigest())
    if damage != "bad_bytes":
        cached.write_text(json.dumps(entry))
    def unavailable(*args, **kwargs):
        raise requests.ConnectionError("must refetch")
    monkeypatch.setattr(arxiv_trace, "get", unavailable)
    with pytest.raises(requests.ConnectionError, match="must refetch"):
        arxiv_trace.trace(PAPER + "v2", [], tables=[])


def test_readonly_cache_still_yields_the_live_exhibit(monkeypatch):
    serve(monkeypatch, final=URL + "v2")
    def cannot_write(*args):
        raise PermissionError("read-only cache")
    monkeypatch.setattr(storage, "write_json", cannot_write)
    exhibit, = arxiv_trace.trace(URL + "v2#T1", [])["exhibits"]
    assert exhibit["tables"][0][-1] == ["A", "1", "2"]


@pytest.mark.parametrize("status,headers,body", [
    (404, {}, HTML),
    (206, {"Content-Type": "text/html"}, HTML),
    (200, {"Content-Type": "application/json"}, HTML),
    (200, {"CF-Mitigated": "challenge"}, HTML),
    (200, {}, "<title>Just a moment...</title>"),
])
def test_failed_or_challenged_html_is_never_cached(monkeypatch, status, headers, body):
    response = requests.Response()
    response.url, response.status_code = URL + "v2", status
    response.headers.update(headers)
    response._content, response._content_consumed = body.encode(), True
    monkeypatch.setattr(http.requests, "get", lambda *args, **kwargs: response)
    with pytest.raises((requests.HTTPError, ValueError, http.ServiceRequestDeferred)):
        arxiv_trace.trace(PAPER + "v2", [], tables=[])
    assert not list(storage.CACHE_ROOT.rglob("*.json"))


@pytest.mark.parametrize("retry_after", [6, 120])
def test_reader_queues_and_honors_shared_retry_after(monkeypatch, retry_after):
    from types import SimpleNamespace
    clock = [10000.0]
    def advance(seconds):
        clock[0] += seconds
    monkeypatch.setattr(http, "time", SimpleNamespace(time=lambda: clock[0], monotonic=lambda: clock[0], sleep=advance))
    http._record_response("arxiv_pdf", 503, 12)
    starts = []

    def transport(url, **kwargs):
        starts.append(clock[0])
        response = requests.Response()
        response.url, response.status_code = url, 429 if len(starts) == 1 else 200
        if response.status_code == 429:
            response.headers["Retry-After"] = str(retry_after)
        response._content, response._content_consumed = HTML.encode(), True
        return response
    monkeypatch.setattr(http.requests, "get", transport)
    if retry_after == 6:
        assert arxiv_trace.trace(PAPER + "v2", [], tables=[])["status"] == "ok"
        assert starts == [10012, 10018]
    else:
        with pytest.raises(http.ServiceRequestDeferred):
            arxiv_trace.trace(PAPER + "v2", [], tables=[])
        assert starts == [10012] and http.cooldown_remaining("arxiv_pdf") == 120
        assert not list(storage.CACHE_ROOT.rglob("*.json"))


def test_cited_leads_from_a_table_enter_screening_with_their_source(monkeypatch, tmp_path, capsys):
    body = HTML.replace("Table 1. Measurements", '<span class="ltx_tag_table">Table 1:</span> Measurements')
    body = body.replace('<a href="#b2">[2]</a>', '''<cite><a href="#b2">[2]</a></cite>
        <a href="#b1">Navigation</a><cite><a href="https://arxiv.org/html/2501.99999#b1">[1]</a></cite>
        <cite><a href="#b3">[3]</a></cite>''')
    body = body.replace("Other data,", '''<span class="ltx_bib_title">An unfamiliar comparison</span>,
        arXiv:2502.10001v2, arXiv:2502.100010;''')
    body = body.replace('</ul>', '<li class="ltx_bibitem" id="b3">M. Lee, Plain text citation, 2021.</li></ul>')
    serve(monkeypatch, body=body)
    assert cli.main(["trace", PAPER, "--table", "1", "--references"]) == 0
    leads = json.loads(capsys.readouterr().out)
    first, plain = leads["papers"]
    assert first == {
        "identity": URL + "v2#b2", "title": "An unfamiliar comparison",
        "cited_reference": {"text": "An unfamiliar comparison , arXiv:2502.10001v2, arXiv:2502.100010; paper",
                            "cited_at": [URL + "v2#T1"], "links_in_entry": ["https://example.org/study"],
                            "printed_arxiv_ids": ["2502.10001v2"]}}
    assert plain["identity"] == URL + "v2#b3" and "title" not in plain and "url" not in plain
    assert first["identity"] != first["cited_reference"]["links_in_entry"][0]
    source, pool, decisions = (tmp_path / name for name in ("cited.json", "pool.json", "decisions.json"))
    source.write_text(json.dumps(leads))
    assert cli.main(["pool", str(source), "--output", str(pool)]) == 0
    capsys.readouterr()
    assert cli.main(["candidates", str(pool), "--remaining", "--match", "M. Lee"]) == 0
    page = json.loads(capsys.readouterr().out)
    assert page["screening"] == {"inventory_records": 2, "read": 0, "defer": 0, "exclude": 0, "unreviewed": 2}
    assert page["candidates"] == [plain]
    decisions.write_text(json.dumps([{"identity": plain["identity"], "decision": "defer", "reason": "Check its original"}]))
    assert cli.main(["candidates", str(pool), "--follow-up", str(decisions)]) == 0
    selected, = json.loads(capsys.readouterr().out)["candidates"]
    assert selected["cited_reference"] == plain["cited_reference"] and selected["screening_decision"] == "defer"


def test_reference_inventory_flags_unresolved_targets_and_omits_uncited_entries(monkeypatch):
    body = HTML.replace('<a href="#b1">[1]</a>', '<cite><a href="#b1">1</a><a href="#missing">2</a></cite>')
    body = body.replace("</ul>", '<li class="ltx_bibitem" id="b1">A different work with the same anchor.</li></ul>')
    serve(monkeypatch, body=body)
    result = arxiv_trace.trace(PAPER, [], references=True)
    assert result["status"] == "partial" and result["unresolved_reference_ids"] == ["b1", "missing"]
    assert result["papers"] == []
