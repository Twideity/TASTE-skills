"""Resolve a single journal identifier for the existing local full-text acquisition."""
import re
from urllib.parse import quote, unquote, urlsplit

from . import pmc_cloud
from .channels import channel_for_paper, europepmc
from .http import bounded_request_policy, get, redact_message
from .journal_catalog import JOURNALS
from .journals import _row
from .proceedings_attachments import download_declared_file


def journal_identifier(value):
    value = value.strip()
    if "://" in value:
        url = urlsplit(value)
        if url.scheme not in ("http", "https") or url.query or url.fragment:
            return None
        host = url.netloc.lower()
        if host in {"doi.org", "dx.doi.org"}:
            value = unquote(url.path.lstrip("/"))
        elif host in {"europepmc.org", "www.europepmc.org"}:
            match = re.fullmatch(r"/article/([a-z]+)/([a-z0-9.]+)/?", url.path, re.I)
            if match:
                source, identifier = match.groups()
                if source.upper() != "PMC":
                    return f"https://europepmc.org/article/{source.upper()}/{identifier.upper()}"
                return identifier.upper() if re.fullmatch(r"PMC[0-9]+", identifier, re.I) else None
            match = re.fullmatch(r"/articles/(PMC[0-9]+)/?", url.path, re.I)
            return match[1].upper() if match else None
        elif host == "pmc.ncbi.nlm.nih.gov":
            match = re.fullmatch(r"/articles/(PMC[0-9]+)/?", url.path, re.I)
            return match[1].upper() if match else None
        elif host == "pubmed.ncbi.nlm.nih.gov" and re.fullmatch(r"/[0-9]+/?", url.path):
            value = "PMID:" + url.path.strip("/")
        else:
            return None
    if pmid := re.fullmatch(r"PMID:\s*([0-9]+)", value, re.I):
        return "https://europepmc.org/article/MED/" + pmid[1]
    if re.fullmatch(r"PMC[0-9]+", value, re.I):
        return value.upper()
    doi = re.sub(r"^doi:\s*", "", value, flags=re.I)
    if re.fullmatch(r"10\.[0-9]{4,9}/[^\s<>\"?#]+", doi, re.I):
        return doi.lower()
    return None


def _index_record(key):
    if key.startswith("10."):
        field, query = "doi", f'DOI:"{key}"'
    elif key.startswith("PMC"):
        field, query = "pmcid", "PMCID:" + key
    else:
        source, identifier = key.rsplit("/", 2)[1:]
        field, query = "europepmc_id", f'EXT_ID:"{identifier}" AND SRC:{source}'
        key = f"{source}/{identifier}"
    response = get(europepmc.API + "/search", params={
        "query": query, "format": "json", "resultType": "core", "pageSize": 2}, timeout=20)
    response.raise_for_status()
    data = response.json()
    if "errCode" in data or not str(data.get("hitCount")).isdigit():
        raise RuntimeError("Europe PMC exact identifier lookup failed")
    if int(data["hitCount"]) == 0:
        return None
    rows = (data.get("resultList") or {}).get("result") or []
    if int(data["hitCount"]) != 1 or len(rows) != 1:
        raise ValueError("The identifier did not resolve to a unique Europe PMC record")
    paper = europepmc._record(rows[0])
    if (paper["identifiers"].get(field) or "").casefold() != key.casefold():
        raise ValueError("Europe PMC returned a different article identifier")
    return paper


def _crossref_record(doi):
    response = get("https://api.crossref.org/works/" + quote(doi, safe="/"), timeout=25)
    if response.status_code == 404:
        raise ValueError("No matching Crossref journal article")
    response.raise_for_status()
    data = response.json()
    item = data["message"]
    if (data.get("status") != "ok" or data.get("message-type") != "work"
            or item.get("DOI", "").lower() != doi):
        raise ValueError("Crossref did not return a matching journal article")
    if item.get("type") != "journal-article":
        raise ValueError(f"Unsupported Crossref work type for this DOI: {item.get('type') or 'unspecified'}")
    titles = {t.casefold() for t in item.get("container-title") or []}
    source = next((name for name, journal in JOURNALS.items()
                   if journal["title"].casefold() in titles
                   and set(journal["issns"]) & set(item.get("ISSN") or [])), "crossref")
    return _row(item, source)


def journal_paper(key):
    doi = key.startswith("10.")
    try:
        with bounded_request_policy(max_attempts=2, max_wait_seconds=5, wall_timeout_seconds=35):
            paper = _index_record(key)
    except (ValueError, RuntimeError, OSError) as exc:
        if not doi:
            raise
        paper = None
        index_error = redact_message(exc)[:300]
    else:
        index_error = ""
    if doi and (not paper or not paper["identifiers"].get("pmcid")):
        try:
            with bounded_request_policy(max_attempts=2, max_wait_seconds=5, wall_timeout_seconds=35):
                paper = _crossref_record(key)
        except Exception:
            if not paper:
                raise
    if not paper or not paper["title"] or not paper["authors"]:
        raise ValueError("No exact article record with title and authors")
    if index_error:
        paper.setdefault("metadata", {})["europepmc_lookup_error"] = index_error
    # Prefer the deposited PDF or original JATS body for an indexed PMC article.
    if paper["identifiers"].get("pmcid") and not paper["metadata"].get("is_preprint"):
        return pmc_cloud.enrich(paper)
    resolve = channel_for_paper(paper).fulltext.resolve_paper
    return resolve(paper) if resolve else paper


def journal_attachments(paper, row):
    """Check supplements declared by an identified PMC deposit, reporting its version."""
    data = (paper.get("metadata") or {}).get("pmc_cloud") or {}
    versions = data.get("versions") or []
    source = row.get("pmc_source") or {}
    if source.get("version"):
        versions = [v for v in versions if v["version"] == source["version"] and v["pmcid"] == source.get("pmcid")]
    if not versions:
        return {"attachments": [], "attachment_status": "partial",
                "attachment_scope": "No matching public PMC deposit checked; inspect the publisher page"}
    record = versions[0]
    files = []
    result = {"attachments": files, "attachment_status": "partial", "attachment_scope": record["metadata_url"]}
    try:
        deposit = pmc_cloud.deposit_files(record, doi=paper["identifiers"].get("doi") or "", labels=True)
        if deposit["label_status"] != "jats_checked":
            return {**result, "attachment_message": deposit.get("label_error") or deposit["label_status"]}
        for f in deposit["files"]:
            if "supplement" not in f.get("jats_roles", []):
                continue
            try:
                files.append(download_declared_file(f["url"], f, expected_md5=f["md5"]))
            except Exception as exc:
                files.append({**f, "status": "acquisition_failed", "message": redact_message(exc)[:300]})
        for ref in deposit.get("other_supplement_references", []):
            files.append({"reference": ref, "status": "link_only"})
    except Exception as exc:
        return {**result, "attachment_message": redact_message(exc)[:300]}
    if all(f["status"] == "ready" for f in files):
        result["attachment_status"] = "complete" if files else "none_declared_in_deposit"
    return result
