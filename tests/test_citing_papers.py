import json
import sys
from pathlib import Path

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/recommend-papers/scripts"))
from recommend_service import citing_papers as graph
from recommend_service import cli


def paper(number, **fields):
    return {"paperId": f"{number:040x}", "title": f"Paper {number}", "externalIds": {}, **fields}


def page(offset, rows, **fields):
    return {"offset": offset, "data": [{"citingPaper": r} for r in rows], **fields}


def fake(monkeypatch, pages, anchor=None):
    anchor = anchor or paper(1, externalIds={"ArXiv": "2503.21774"})
    calls = []

    def fetch(identifier, suffix, params):
        if not suffix:
            return anchor
        assert identifier == anchor["paperId"]
        calls.append(params)
        response = pages.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    monkeypatch.setattr(graph, "_fetch", fetch)
    return calls


def test_paginated_cli_output_feeds_candidates_and_pool(monkeypatch, tmp_path, capsys):
    calls = fake(monkeypatch, [
        page(0, [paper(2, publicationDate="2025-01-05"), paper(3, year=2025)], next=2),
        page(2, [paper(4, externalIds={"ArXiv": "2611.05407", "DOI": "10.1234/abc"},
                      abstract="Relevant experiment", publicationDate="2026-11-19")]),
    ])
    assert cli.main(["neighbors", "--source", "semantic-scholar", "--id", "10.48550/arXiv.2503.21774",
                     "--page-size", "2", "--since", "2025-03-01", "--until", "2026-11-20"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["pagination_complete"] and result["coverage"]["citing_papers_with_unknown_date"] == 1
    assert result["scope"]["request_filter"] == "2025:2026" and [c["offset"] for c in calls] == [0, 2]
    assert [r["title"] for r in result["papers"]] == ["Paper 3", "Paper 4"]
    assert result["papers"][1]["url"] == "https://arxiv.org/abs/2611.05407"
    path = tmp_path / "citing.json"
    path.write_text(json.dumps(result))
    pool = tmp_path / "pool.json"
    assert cli.main(["pool", str(path), "--output", str(pool)]) == 0
    assert json.loads(capsys.readouterr().out)["pooled_records"] == 2
    assert cli.main(["candidates", str(pool), "--match", "Relevant experiment"]) == 0
    assert json.loads(capsys.readouterr().out)["candidates"][0]["title"] == "Paper 4"


@pytest.mark.parametrize("bad_page", [
    page(5, []), page(1, [paper(2)]), page(1, [], next=2), page(1, [None]),
    page(1, [paper(3)], next=4), requests.HTTPError("429 Too Many Requests")
])
def test_page_or_identity_gaps_preserve_partial_results(monkeypatch, bad_page):
    fake(monkeypatch, [page(0, [paper(2)], next=1), bad_page])
    result = graph.citing_papers("ARXIV:2503.21774v1")
    assert result["papers"][0]["title"] == "Paper 2"
    assert result["status"] == "partial" and result["record_gaps"] and not result["pagination_complete"]
    assert cli._command_exit_code("neighbors", result) != 0


def test_full_page_without_next_probes_and_fails_on_repetition(monkeypatch):
    fake(monkeypatch, [page(0, [paper(2)]), page(1, [paper(2)])])
    result = graph.citing_papers("2503.21774", page_size=1)
    assert result["status"] == "partial" and len(result["papers"]) == 1


def test_anchor_requires_matching_identifier_and_accepts_real_doi(monkeypatch):
    fake(monkeypatch, [])
    with pytest.raises(ValueError, match="unconfirmed"):
        graph.citing_papers("ARXIV:2503.00001")
    fake(monkeypatch, [page(0, [])], paper(1, externalIds={"DOI": "10.1234/A"}))
    result = graph.citing_papers("https://doi.org/10.1234/a")
    assert result["status"] == "complete" and result["papers"] == []


def test_existing_graph_identity_queries_only_its_citation_list(monkeypatch):
    sid = "b" * 40
    def fetch(identifier, suffix, params):
        assert (identifier, suffix) == (sid, "/citations")
        assert "publicationDateOrYear" not in params
        return page(0, [paper(3)])
    monkeypatch.setattr(graph, "_fetch", fetch)
    result = graph.citing_papers(sid)
    assert result["status"] == "complete" and result["scope"]["anchor"]["semantic_scholar_id"] == sid
