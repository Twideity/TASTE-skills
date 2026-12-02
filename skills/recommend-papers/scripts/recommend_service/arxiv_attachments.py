"""Read arXiv's ancillary-file directory for an identified submission version."""
import re
from urllib.parse import unquote, urljoin, urlsplit

from bs4 import BeautifulSoup

from .http import arxiv_page_policy, get, redact_message
from .proceedings_attachments import download_declared_file


def arxiv_attachments(version):
    page = f"https://arxiv.org/src/{version}/anc"
    result = {"attachment_source": page, "attachment_status": "partial", "attachments": []}
    try:
        if not re.fullmatch(r"(?:\d{4}\.\d{4,5}|[a-z][a-z0-9.-]*/\d{7})v[1-9]\d*", version):
            raise ValueError("A versioned arXiv identifier is required")
        with arxiv_page_policy():
            response = get(page, timeout=20)
        soup = BeautifulSoup(response.content, "html.parser")
        paper = soup.select_one("#content > h2 a[href]")
        if response.url != page or not paper or paper["href"] != "/abs/" + version:
            raise ValueError("Ancillary listing does not identify the requested arXiv version")
        if response.status_code == 404 and "no ancillary files" in paper.parent.get_text(" ", strip=True).lower():
            result["attachment_status"] = "none_declared"
            return result
        response.raise_for_status()
        notice = soup.select_one("#content > p")
        count = notice and re.search(r"\b(\d+) ancillary files?\b", notice.get_text(" ", strip=True))
        if response.status_code != 200 or not count:
            raise ValueError("Missing arXiv ancillary-file count")
        seen = set()
        gaps = []
        for link in soup.select("#content li a.anc-file-name[href]"):
            url = urljoin(page, link["href"])
            parsed = urlsplit(url)
            path = unquote(parsed.path)
            if (not url.startswith(page + "/") or parsed.query or parsed.fragment or "\\" in path
                    or any(part in ("", ".", "..") for part in path.split("/")[1:]) or url in seen):
                gaps.append("Unexpected or repeated ancillary-file link")
                continue
            seen.add(url)
            file = {"url": url, "name": link.get_text(strip=True), "kind": "arXiv ancillary file"}
            try:
                file = download_declared_file(url, file)
            except Exception as exc:
                file.update(status="acquisition_failed", message=redact_message(exc)[:300])
            result["attachments"].append(file)
        if len(seen) != int(count[1]):
            gaps.append(f"Directory lists {int(count[1])} ancillary files; found {len(seen)}")
        if gaps:
            result["attachment_error"] = ". ".join(gaps)
        elif all(file["status"] == "ready" for file in result["attachments"]):
            result["attachment_status"] = "complete" if seen else "none_declared"
    except Exception as exc:
        result["attachment_error"] = redact_message(exc)[:300]
    return result
