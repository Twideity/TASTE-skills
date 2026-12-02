import json
from pathlib import Path
import sys

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/recommend-papers/scripts"))
from recommend_service import cli, pmlr, storage


@pytest.fixture
def volume(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "WORK_ROOT", tmp_path)
    monkeypatch.setattr(storage, "METADATA_CACHE_ROOT", tmp_path)
    url = "https://proceedings.mlr.press/v100/"
    roster = '<a href="./assets/bib/citeproc.yaml">citeproc</a>'
    records = []
    for name in ("first", "second"):
        row_url = url + name + ".html"
        roster += f'<div class="paper"><p class="title">{name}</p><a href="{row_url}">abs</a></div>'
        records.append({"volume": 100, "URL": row_url, "title": name, "abstract": f"study {name}",
                        "author": [{"given": "A.", "family": "Smith"}], "published": "2025-01-03"})
    def get_page(page):
        return roster.encode() if page == url else json.dumps(records).encode()
    monkeypatch.setattr(pmlr, "_fetch", get_page)
    return url, records


@pytest.mark.parametrize("condition", ["complete", "missing", "conflicting_title", "duplicate", "offline"])
def test_volume_retains_full_official_roster(volume, condition, monkeypatch, capsys):
    url, records = volume
    if condition == "missing":
        records.pop()
    if condition == "conflicting_title":
        records[1]["title"] = "Different paper"
    if condition == "duplicate":
        records.append(records[0])
    if condition == "offline":
        orig = pmlr._fetch
        def unavailable(page):
            if page != url:
                raise requests.Timeout("upstream timeout")
            return orig(page)
        monkeypatch.setattr(pmlr, "_fetch", unavailable)
    assert cli.main(["candidates", url, "--remaining", "--limit", "1"]) == 0
    page = json.loads(capsys.readouterr().out)
    assert page["matched"] == 2 and page["next_offset"] == 1 and page["screening"]["unreviewed"] == 2
    snapshot = json.loads(Path(page["metadata_path"]).read_text())
    assert len(snapshot["papers"]) == 2
    if condition == "complete":
        assert snapshot["status"] == "complete" and page["missing_abstract_count"] == 0
        assert page["candidates"][0]["authors"] == ["A. Smith"]
        assert page["candidates"][0]["published_date_type"] == "proceedings"
    else:
        assert snapshot["status"] == "partial" and page["record_gaps"] and page["missing_abstract_count"] > 0
        assert not snapshot["papers"][1].get("abstract")
