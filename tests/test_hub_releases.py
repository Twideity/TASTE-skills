import json
import sys
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/recommend-papers/scripts"))
from recommend_service import cli, hub_releases


def test_cli_keeps_each_papers_matches_next_page_empty_and_failure(monkeypatch, capsys):
    calls = []

    def reply(url, *, params, timeout):
        tag = params["filter"]
        calls.append(tag)
        assert url.endswith("/api/models") and params["search"] == "small"
        r = requests.Response()
        r.url, r.status_code = url, 200
        records = []
        if tag.endswith("001"):
            records.append({"id": "team/small", "tags": [tag]})
            r.headers["link"] = '<https://huggingface.co/api/models?cursor=abc>; rel="next"'
        if tag.endswith("003"):
            r.status_code = 503
        if tag.endswith("004"):
            records.append({"id": "unrelated/small", "tags": ["arxiv:other"]})
        r._content = json.dumps(records).encode()
        return r

    monkeypatch.setattr(hub_releases, "get", reply)
    args = ["releases", "2401.00001", "2401.00001v2", "2401.00002", "2401.00003", "2401.00004", "--search", "small"]
    assert cli.main(args) == 2
    result = json.loads(capsys.readouterr().out)
    found, empty, failed, unrelated = result["studies"]
    assert result["status"] == "partial" and len(calls) == 4
    assert found["repositories"] == ["team/small"] and found["next"].endswith("cursor=abc")
    assert empty["status"] == "ok" and empty["repositories"] == [] and not empty["next"]
    assert failed["status"] == unrelated["status"] == "unavailable"
    assert "repositories" not in failed and "repositories" not in unrelated
