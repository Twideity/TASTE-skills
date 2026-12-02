"""Local copies of PDF and ZIP supplements explicitly linked by a proceedings paper."""
from pathlib import Path
import hashlib
import os
import re
import tempfile
import time
import zlib
from urllib.parse import unquote, urlsplit
from zipfile import ZipFile

import pymupdf

from . import storage
from .channels.proceedings import ANTHOLOGY, PMLR
from .http import bounded_request_policy, get, redact_message


def _publisher_file(page, url):
    """Only fetch files in this paper's publisher directory or Anthology namespace."""
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.query or parsed.fragment or parsed.username or parsed.password:
        return False
    path = unquote(parsed.path)
    if any(part in (".", "..") for part in path.split("/")) or "\\" in path or "//" in path:
        return False
    if match := PMLR.fullmatch(page):
        volume, pid = match.groups()
        if parsed.netloc == "raw.githubusercontent.com":
            return path.startswith(f"/mlresearch/{volume}/main/assets/{pid}/")
        return parsed.netloc == "proceedings.mlr.press" and (path.startswith(f"/{volume}/{pid}/")
                    or re.fullmatch(rf"/{volume}/{re.escape(pid)}-supp\.[a-zA-Z0-9]+", path))
    if match := ANTHOLOGY.fullmatch(page):
        return parsed.netloc == "aclanthology.org" and path.startswith(f"/attachments/{match[1]}.")
    collection, paper_name = urlsplit(page).path.split("/html/")
    if parsed.netloc != "openaccess.thecvf.com" or not path.startswith(collection + "/supplemental/"):
        return False
    # For the standard CVF filename, the publisher truncates the title but
    # retains the first author, beginning of the title, conference and year.
    name = re.fullmatch(r"(.+?)_((?:CVPR|ICCV|WACV)[FW]?_[0-9]{4})_supplemental", Path(path).stem, re.I)
    if name:
        return paper_name.startswith(name[1] + "_") and paper_name.endswith("_" + name[2] + "_paper.html")
    return True


def _download(page, file):
    url = file["url"].replace("http://", "https://", 1)
    if not _publisher_file(page, url):
        return {**file, "status": "link_only"}

    return download_declared_file(url, file)


def download_declared_file(url, file, *, expected_md5=None):
    """Download a source-validated attachment. Preserve other formats as links."""
    suffix = Path(urlsplit(url).path).suffix.lower()
    if suffix not in {".pdf", ".zip"}:
        return {**file, "status": "link_only"}

    def same_file(candidate):
        if candidate != url:
            raise ValueError("Attachment redirected away from its declared URL")

    directory = storage.safe_write_target(storage.CACHE_ROOT / "attachments")
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=directory) as tmp:
        path = Path(tmp) / ("attachment" + suffix)
        deadline = time.monotonic() + 90
        with bounded_request_policy(max_attempts=2, max_wait_seconds=8, wall_timeout_seconds=90):
            with get(url, timeout=40, stream=True, url_validator=same_file) as response:
                response.raise_for_status()
                same_file(response.url)
                if response.status_code != 200:
                    raise ValueError("Incomplete publisher attachment response")
                digest = hashlib.sha256()
                advertised = hashlib.md5() if expected_md5 else None
                expected_crc32 = file.get("crc32")
                crc32 = 0
                with path.open("wb") as staged:
                    for chunk in response.iter_content(128 * 1024):
                        if time.monotonic() > deadline:
                            raise TimeoutError("Publisher attachment exceeded the download time limit")
                        digest.update(chunk)
                        if advertised is not None:
                            advertised.update(chunk)
                        if expected_crc32:
                            crc32 = zlib.crc32(chunk, crc32)
                        staged.write(chunk)
        if advertised is not None and advertised.hexdigest() != expected_md5:
            raise ValueError("Attachment checksum differs from the source deposit")
        if expected_crc32 and f"{crc32:08x}" != expected_crc32.lower():
            raise ValueError("Attachment CRC32 differs from the publisher checksum")
        target = directory / (digest.hexdigest() + suffix)
        result = {**file, "status": "ready", "local_path": str(target), "sha256": digest.hexdigest()}
        if expected_crc32:
            result["verified_crc32"] = f"{crc32:08x}"
        if advertised is not None:
            result["verified_md5"] = advertised.hexdigest()
        if suffix == ".pdf":
            with pymupdf.open(path) as doc:
                if not doc.is_pdf or not doc.page_count or doc.needs_pass:
                    raise ValueError("Unreadable publisher PDF attachment")
                text = "\n\n".join(f"=== PDF page {page.number + 1} ===\n{page.get_text(sort=True)}" for page in doc)
                result.update(pdf_path=str(target), page_count=doc.page_count)
            result["text_path"] = str(storage.write_text(target.with_suffix(".txt"), text))
        else:
            with ZipFile(path) as archive:
                result["member_count"] = len(archive.infolist())
        os.replace(path, target)
        return result


def fetch_attachments(paper):
    files = []
    for entry in paper["metadata"]["attachments"]:
        try:
            result = _download(paper["url"], entry)
        except Exception as exc:
            result = {**entry, "status": "acquisition_failed", "message": redact_message(exc)[:300]}
        files.append(result)
    incomplete = any(f["status"] == "acquisition_failed" or
                     (f["status"] == "link_only" and re.search(r"supp|appendix|attachment", f["kind"], re.I))
                     for f in files)
    return {"attachments": files, "attachment_status": "partial" if incomplete else "complete" if files else "none_declared"}
