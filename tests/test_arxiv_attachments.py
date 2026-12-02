from pathlib import Path
import sys

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/recommend-papers/scripts"))
from recommend_service import arxiv_attachments as ancillary


VERSION = "2505.06975v2"
PAGE = "https://arxiv.org/src/" + VERSION + "/anc"


def directory(monkeypatch, links=(), *, version=VERSION, status=200, count=1, no_files=False):
    response = requests.Response()
    response.status_code, response.url = status, PAGE
    heading = "There are no ancillary files for" if no_files else "Ancillary files for"
    items = "".join(f'<li><a class="anc-file-name" href="{url}">file</a></li>' for url in links)
    response._content = (f'<div id="content"><h2>{heading} <a href="/abs/{version}">{version}</a></h2>'
                         f'<p>There are {count} ancillary files associated with this article.</p><ul>{items}</ul></div>').encode()
    monkeypatch.setattr(ancillary, "get", lambda url, **kwargs: response)


def test_only_version_bound_downloads_and_exact_links(monkeypatch):
    links = [PAGE + "/supplement.pdf", PAGE + "/tables/data.csv"]
    directory(monkeypatch, links, count=2)
    def download(url, file):
        if url.endswith(".pdf"):
            return {**file, "status": "ready"}
        return {**file, "status": "link_only"}
    monkeypatch.setattr(ancillary, "download_declared_file", download)
    result = ancillary.arxiv_attachments(VERSION)
    assert result["attachment_status"] == "partial"
    assert [f["url"] for f in result["attachments"]] == links
    assert [f["status"] for f in result["attachments"]] == ["ready", "link_only"]
    directory(monkeypatch, links[:1])
    assert ancillary.arxiv_attachments(VERSION)["attachment_status"] == "complete"


@pytest.mark.parametrize("bad", [PAGE.replace("v2", "v1") + "/appendix.pdf", PAGE + "/%2e%2e/displaced.zip",
                                 "https://elsewhere.example/file.pdf"])
def test_other_file_and_directory_count_mismatch_stay_partial(monkeypatch, bad):
    directory(monkeypatch, [bad])
    result = ancillary.arxiv_attachments(VERSION)
    assert result["attachment_status"] == "partial" and not result["attachments"]
    assert "found 0" in result["attachment_error"]


def test_only_bound_explicit_absence_counts_as_no_files(monkeypatch):
    directory(monkeypatch, status=404, no_files=True)
    assert ancillary.arxiv_attachments(VERSION)["attachment_status"] == "none_declared"
    directory(monkeypatch, version="2505.06975v1", status=404, no_files=True)
    assert ancillary.arxiv_attachments(VERSION)["attachment_status"] == "partial"
    directory(monkeypatch, status=404)
    assert ancillary.arxiv_attachments(VERSION)["attachment_status"] == "partial"
