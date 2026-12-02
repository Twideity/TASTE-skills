"""Recent listing dates and Atom submission dates stay independent through screening."""
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/recommend-papers/scripts"))
from recommend_service import arxiv_announcements as recent, cli


DAYS = [("Mon, 23 Nov 2020", 1), ("Fri, 20 Nov 2020", 3), ("Thu, 19 Nov 2020", 3)]


def page(numbers, *, dates=DAYS, total=3):
    links = "".join(f'<li><a href="/list/cs.CL/recent?show=2#item{start}">{day}</a></li>' for day, start in dates)
    items = []
    for n in numbers:
        key = f"2011.1000{n}"
        cross = "(cross-list from cs.LG)" if n == 2 else ""
        items.append(f'<dt><a name="item{n}">[{n}]</a><a id="{key}" href="/abs/{key}" title="Abstract">arXiv:{key}</a>{cross}</dt>'
                     f'<dd><div class="list-title"><span>Title:</span> Paper {n}</div></dd>')
    return f'<div id="dlpage"><ul>{links}</ul><div class="paging">Total of {total} entries</div><dl>{"".join(items)}</dl></div>'


class Response:
    def __init__(self, html):
        self.content = html.encode()

    def raise_for_status(self):
        pass


@pytest.fixture
def listing(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(recent, "PAGE_SIZE", 2)
    def get(url, *, params, timeout):
        calls.append(params["skip"])
        return Response(page([1, 2] if params["skip"] == 0 else [3]))
    monkeypatch.setattr(recent, "get", get)
    monkeypatch.setattr(recent.storage, "METADATA_CACHE_ROOT", tmp_path)
    monkeypatch.setattr(recent.storage, "WORK_ROOT", tmp_path)
    def lookup(keys):
        return [{"identifiers": {"arxiv_id": key, "arxiv_versioned_id": key + "v2"}, "abstract": "Evidence about drafting",
                 "published": "2020-10-19T06:38:03Z"} for key in reversed(keys)]
    monkeypatch.setattr(recent, "lookup_atom_ids", lookup)
    return calls


def test_cli_dates_cross_lists_pagination_and_screening(listing, capsys):
    assert cli.main(["announcements", "cs.CL", "--since", "2020-11-19", "--until", "2020-11-23"]) == 0
    proof = json.loads(capsys.readouterr().out)
    assert proof["status"] == "complete" and proof["count"] == 3 and listing == [0, 2]
    assert cli.main(["candidates", proof["metadata_path"], "--match", "drafting"]) == 0
    seen = json.loads(capsys.readouterr().out)["candidates"]
    assert [r["announcement"]["date"] for r in seen] == ["2020-11-23", "2020-11-23", "2020-11-19"]
    assert seen[1]["announcement"] == {"date": "2020-11-23", "type": "cross_list", "category": "cs.CL", "from_category": "cs.LG"}
    assert seen[1]["published"].startswith("2020-10") and seen[1]["identifiers"]["arxiv_versioned_id"].endswith("v2")


def test_empty_day_weekend_and_uncovered_range(listing):
    empty = recent.announcements("cs.CL", "2020-11-20", "2020-11-22")
    assert empty["count"] == 0 and empty["status"] == "complete" and empty["scope"]["recent_batches"]["2020-11-20"] == 0
    partial = recent.announcements("cs.CL", "2020-11-18", "2020-11-24")
    assert partial["count"] == 3 and partial["status"] == "partial" and len(partial["coverage_notices"]) == 2


def test_failed_listing_or_abstract_lookup_keeps_scope(listing, monkeypatch, capsys):
    monkeypatch.setattr(recent.datacite_arxiv, "lookup_deposits", lambda keys: [])
    monkeypatch.setattr(recent, "lookup_atom_ids", lambda keys: [])
    result = recent.announcements("cs.CL", "2020-11-23", "2020-11-23")
    assert result["status"] == "partial" and result["count"] == result["missing_abstract_count"] == 2
    assert cli.main(["candidates", result["metadata_path"]]) == 0
    view = json.loads(capsys.readouterr().out)
    assert view["coverage_notices"] == result["coverage_notices"] and view["missing_abstract_count"] == 2
    row = json.loads(Path(result["metadata_path"]).read_text())["papers"][0]
    assert row["title"] and row["url"] and "published" not in row and "arxiv_versioned_id" not in row["identifiers"]
    monkeypatch.setattr(recent, "get", lambda url, **kw: Response(page([1, 2]) if kw["params"]["skip"] == 0 else "truncated"))
    partial = recent.announcements("cs.CL", "2020-11-19", "2020-11-23")
    assert partial["status"] == "partial" and partial["count"] == 2 and any("2 of 3" in n for n in partial["coverage_notices"])
    monkeypatch.setattr(recent, "get", lambda url, **kw: Response("unexpected HTML"))
    unavailable = recent.announcements("cs.CL", "2020-11-23", "2020-11-23")
    assert unavailable["status"] == "unavailable" and "metadata_path" not in unavailable


def test_duplicate_atom_versions_and_partial_batch_use_only_missing_ids(listing, monkeypatch, capsys):
    keys = [f"2011.1000{n}" for n in (1, 2, 3)]
    def entry(key, version):
        return {"identifiers": {"arxiv_id": key, "arxiv_versioned_id": key + version}, "abstract": version}
    monkeypatch.setattr(recent, "lookup_atom_ids", lambda batch: [entry(keys[0], "v1"), entry(keys[0], "v2"), entry(keys[2], "v3")])
    def lookup(missing):
        assert missing == keys[:2]
        rows = [{**entry(k, "v1"), "arxiv_doi": "10.48550/arxiv." + k, "published": "2020-10-19"} for k in missing]
        rows[0].update(authors=["Research Group"], withdrawal_notice="v1 withdrawn")
        rows[1]["identifiers"].pop("arxiv_versioned_id")
        return rows
    monkeypatch.setattr(recent.datacite_arxiv, "lookup_deposits", lookup)
    proof = recent.announcements("cs.CL", "2020-11-19", "2020-11-23")
    assert proof["status"] == "complete" and proof["datacite_abstract_count"] == 2
    assert cli.main(["candidates", proof["metadata_path"]]) == 0
    a, b, c = json.loads(capsys.readouterr().out)["candidates"]
    assert a["abstract_source"]["versioned_id"] == keys[0] + "v1" and a["url"].endswith(keys[0])
    assert (a["authors"], a["withdrawal_notice"], a["published_date_type"]) == (["Research Group"], "v1 withdrawn", "arxiv_v1_submission")
    assert "arxiv_versioned_id" not in a["identifiers"] and "versioned_id" not in b["abstract_source"]
    assert c["identifiers"]["arxiv_versioned_id"].endswith("v3") and "abstract_source" not in c


def test_failed_batch_preserves_titles_and_checks_the_next_native_batch(monkeypatch):
    from requests import Timeout
    keys = [f"2011.{n:05d}" for n in range(52)]
    records = {key: {"title": key} for key in keys}
    def lookup(batch):
        if batch == keys[:50]:
            raise Timeout("temporary failure")
        return [{"identifiers": {"arxiv_id": k}, "abstract": "native"} for k in batch]
    def no_registry(batch):
        assert batch == keys[:50]
        raise Timeout("repository unavailable")
    monkeypatch.setattr(recent, "lookup_atom_ids", lookup)
    monkeypatch.setattr(recent.datacite_arxiv, "lookup_deposits", no_registry)
    gaps = []
    recent._fill_abstracts(records, gaps)
    assert all(records[k] == {"title": k} for k in keys[:50])
    assert all(records[k]["abstract"] == "native" for k in keys[50:])
    assert gaps and "repository unavailable" in gaps[0]


@pytest.mark.parametrize("feed", ["match", "empty", "different_new", "wrong_section", "different_version"])
def test_latest_replacements_pinned_unpinned_and_uncovered_dates(monkeypatch, tmp_path, capsys, feed):
    day = "2020-11-23"
    header = ('<div id="dlpage"><ul><li><a href="#item2">Replacements</a></li></ul>'
              '<a href="/list/cs.CL/recent">recent</a><h3>Showing new listings for Monday, 23 November 2020</h3>'
              '<div class="paging">Total of 3 entries</div><dl>')
    def item(n, *, version=None):
        key = f"2010.0000{n}"
        marker = "(replaced)" if n > 1 else ""
        link = f'<a title="View HTML" href="https://arxiv.org/html/{key}v{version}">html</a>' if version else ""
        return (f'<dt><a name="item{n}">[{n}]</a><a id="{key}" href="/abs/{key}" title="Abstract">arXiv:{key}</a>{marker}{link}</dt>'
                f'<dd><div class="meta"><div class="list-title">Title: Paper {n}</div>'
                '<div class="list-comments">Comments: Author revision note</div><p class="mathjax">Listed abstract.</p></div></dd>')
    def rss_item(n, kind, version):
        key = f"2010.0000{n}"
        return (f"<item><link>https://arxiv.org/abs/{key}</link><arxiv:announce_type>{kind}</arxiv:announce_type>"
                f"<guid>oai:arXiv.org:{key}v{version}</guid></item>")
    def get(url, *, timeout, params=None):
        if url == "https://rss.arxiv.org/rss/cs.CL":
            items = (rss_item(4 if feed == "different_new" else 1, "new", 1)
                     + rss_item(2, "replace", 3 if feed == "different_version" else 4)
                     + rss_item(3, "cross" if feed == "wrong_section" else "replace-cross", 5))
            return Response('<rss xmlns:arxiv="http://arxiv.org/schemas/atom"><channel>'
                            '<title>cs.CL updates on arXiv.org</title><pubDate>Tue, 24 Nov 2020 00:00:00 -0500</pubDate>'
                            + ("" if feed == "empty" else items) + '</channel></rss>')
        assert url.endswith("/list/cs.CL/new")
        entries = item(1, version=1) + item(2, version=4) if params["skip"] == 0 else item(3)
        return Response(header + entries + "</dl></div>")
    monkeypatch.setattr(recent, "PAGE_SIZE", 2)
    monkeypatch.setattr(recent, "get", get)
    monkeypatch.setattr(recent.storage, "METADATA_CACHE_ROOT", tmp_path)
    monkeypatch.setattr(recent.storage, "WORK_ROOT", tmp_path)
    assert (cli.main(["announcements", "cs.CL", "--replacements", "--since", day, "--until", day]) == 0) == (feed == "match")
    result = json.loads(capsys.readouterr().out)
    assert result["pages"] == 2 and result["count"] == 2 and result["missing_abstract_count"] == 0
    assert result["status"] == ("complete" if feed == "match" else "partial")
    assert cli.main(["candidates", result["metadata_path"]]) == 0
    a, b = json.loads(capsys.readouterr().out)["candidates"]
    assert a["announcement"] == {"date": day, "category": "cs.CL", "type": "replacement", "previous_versioned_id": "2010.00002v3"}
    assert a["identifiers"]["arxiv_versioned_id"] == "2010.00002v4" and a["url"].endswith("v4")
    assert (a["arxiv_comment"], a["abstract"]) == ("Author revision note", "Listed abstract.")
    assert "published" not in a and b["announcement"]["date"] == day
    if feed == "match":
        assert b["identifiers"]["arxiv_versioned_id"] == "2010.00003v5"
        assert b["announcement"]["previous_versioned_id"] == "2010.00003v4"
        assert b["announcement"]["version_source"] == "https://rss.arxiv.org/rss/cs.CL"
    else:
        assert "arxiv_versioned_id" not in b["identifiers"] and "1 replacement" in result["coverage_notices"][0]
    next_day = recent.announcements("cs.CL", "2020-11-24", "2020-11-24", replacements=True)
    assert (next_day["pages"], next_day["count"], next_day["status"]) == (1, 0, "partial")


def test_empty_daily_listing():
    html = ('<div id="dlpage"><a href="/list/cs.CL/recent">recent</a>'
            '<h3>Showing new listings for Monday, 23 November 2020</h3><p>No updates today.</p></div>')
    assert recent._page(html, "cs.CL", 0, replacements=True) == ({"2020-11-23": 0}, [], 0, {})
