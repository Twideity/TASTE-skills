"""Discover arXiv deposits through DataCite when the native topic index is unavailable."""
from collections import Counter
from datetime import date, datetime, timezone
import re
from urllib.parse import parse_qs, urlencode, urlsplit

import requests

from .channels.arxiv import query_scope
from .http import ServiceRequestDeferred, bounded_request_policy, get, redact_message
from .metadata import _cache_fresh, clean
from .storage import METADATA_CACHE_ROOT, now_iso, read_json, stable_hash, write_json


INDEX = "https://api.datacite.org/dois"
SOURCE = "datacite-arxiv"
ARXIV_DOI = re.compile(r"10\.48550/arxiv\.(\d{4}\.\d{4,5}|[a-z][a-z0-9.-]*/\d{7})")
_FIELDS = {"ti": ("titles.title", "title"), "abs": ("descriptions.description", "abstract")}
_CATEGORY = r'[a-z][a-z0-9]*(?:-[a-z0-9]+)*(?:\.[A-Za-z][A-Za-z0-9]*(?:-[A-Za-z0-9]+)*)?'
_LITERAL = re.compile(r'(ti|abs|cat):("[^"\\]+"|[\w]+(?:[.-][\w]+)*\*?)')
_TOKEN = re.compile(r'\s*(?:' + _LITERAL.pattern + r'|(AND|OR)\b|([()]))')
_SYNTAX = "Use ti:/abs: words or quoted phrases, exact cat: codes, AND, OR, and parentheses. Explicit datacite-arxiv queries also accept a trailing * on a single word. Group mixed operators explicitly."


def native_unavailable(error):
    if isinstance(error, requests.HTTPError):
        return error.response is not None and (error.response.status_code in (408, 429) or 500 <= error.response.status_code < 600)
    return isinstance(error, (ServiceRequestDeferred, requests.Timeout, requests.ConnectionError))


def _topic_expression(query, *, allow_prefix=False):
    """Compile the same grouped expression for registry retrieval and local field checks."""
    tokens = []
    uses_categories = False
    query = query.strip()
    pos = 0
    while pos < len(query):
        match = _TOKEN.match(query, pos)
        if not match:
            raise ValueError(_SYNTAX)
        field, value, op, bracket = match.groups()
        if field == "cat":
            code = value.strip('"')
            if not re.fullmatch(_CATEGORY, code):
                raise ValueError(_SYNTAX)
            # An AND with a title/abstract anchor can retrieve all candidates
            # before category checks, including deposits with missing subjects.
            indexed = f'(subjects.subject:"{code}" OR (*:* AND NOT subjects.subjectScheme:"arXiv"))'
            tokens.append((indexed, lambda row, c=code: c in row["categories"], None))
            uses_categories = True
        elif field and allow_prefix and re.fullmatch(r'[^\W_]+\*', value):
            indexed, local = _FIELDS[field]
            stem = value[:-1].casefold()
            clause = f'{indexed}:{stem}*'
            pattern = re.compile(r'(?<!\w)' + re.escape(stem))
            tokens.append((clause, lambda row, k=local, p=pattern: p.search(row[k].casefold()), clause))
        elif field:
            value = value.strip('"')
            if not re.fullmatch(r'\w+(?:[ -]+\w+)*', value):
                raise ValueError(_SYNTAX)
            indexed, local = _FIELDS[field]
            words = re.findall(r'\w+', value.casefold())
            pattern = re.compile(r'(?<!\w)' + r'[^\w]+'.join(map(re.escape, words)) + r'(?!\w)')
            clause = f'{indexed}:"{value}"'
            # DataCite can index an English possessive as its own token.
            if re.fullmatch(r"[A-Za-z][A-Za-z0-9]{2,}", value):
                possessive = value + "'s"
                clause = f'({clause} OR {indexed}:"{possessive}")'
            tokens.append((clause, lambda row, k=local, p=pattern: p.search(row[k].casefold()), clause))
        else:
            tokens.append(op or bracket)
        pos = match.end()
    tokens.append(None)
    pos = 0

    def term():
        nonlocal pos
        token = tokens[pos]
        pos += 1
        if token == "(":
            value = group()
            if tokens[pos] != ")":
                raise ValueError(_SYNTAX)
            pos += 1
            return value
        if not isinstance(token, tuple):
            raise ValueError(_SYNTAX)
        return token

    def group():
        nonlocal pos
        parts = [term()]
        operator = tokens[pos]
        while tokens[pos] in ("AND", "OR"):
            if tokens[pos] != operator:
                raise ValueError(_SYNTAX)
            pos += 1
            parts.append(term())
        if len(parts) == 1:
            return parts[0]
        combine = all if operator == "AND" else any
        indexed, checks, anchors = zip(*parts)
        joiner = f" {operator} "
        text_terms = [q for q in anchors if q]
        # Removing a category from an OR broadens that branch to all deposits.
        text_query = None
        if text_terms and (operator == "AND" or len(text_terms) == len(anchors)):
            text_query = "(" + joiner.join(text_terms) + ")"
        return "(" + joiner.join(indexed) + ")", lambda row: combine(check(row) for check in checks), text_query

    indexed, matches, text_query = group()
    if tokens[pos] is not None:
        raise ValueError(_SYNTAX)
    return text_query or indexed, matches, uses_categories


def _submitted(value):
    if re.fullmatch(r'\d{4}-\d\d-\d\d', value):
        return date.fromisoformat(value).isoformat()
    if not re.match(r'\d{4}-\d\d-\d\dT', value):
        raise ValueError("missing exact Submitted v1 date")
    timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if timestamp.tzinfo is None:
        raise ValueError("missing timezone in Submitted v1 date")
    return timestamp.astimezone(timezone.utc).date().isoformat()


def _record(item):
    a = item["attributes"]
    doi = a["doi"].lower()
    match = ARXIV_DOI.fullmatch(doi)
    if (not match or doi != item["id"].lower() or item["relationships"]["client"]["data"]["id"] != "arxiv.content"
            or a["publisher"].casefold() != "arxiv"):
        raise ValueError("inconsistent arXiv deposit identity or publisher")
    key = match[1]
    ids = {i["identifier"].lower() for i in a["identifiers"] if i["identifierType"].lower() == "arxiv"}
    url = f"https://arxiv.org/abs/{key}"
    if ids != {key} or clean(a["url"]).lower() != url:
        raise ValueError("inconsistent arXiv identifier or landing page")
    dates = {_submitted(d["date"]) for d in a["dates"] if d.get("dateType") == "Submitted" and d.get("dateInformation") == "v1"}
    if len(dates) != 1:
        raise ValueError("missing or ambiguous Submitted v1 date")
    title = next((clean(t["title"]) for t in a["titles"] if not t.get("titleType") and clean(t.get("title"))), "")
    if not title:
        raise ValueError("missing primary title")
    abstract = " ".join(clean(d["description"]) for d in a.get("descriptions") or [] if d.get("descriptionType") == "Abstract")
    authors = []
    for creator in a.get("creators") or []:
        name = clean(creator.get("name"))
        if creator.get("nameType") != "Organizational" and creator.get("givenName") and creator.get("familyName"):
            name = clean(f'{creator["givenName"]} {creator["familyName"]}')
        if name:
            authors.append(name)
    categories, subjects_complete = [], True
    for subject in a.get("subjects") or []:
        if subject.get("subjectScheme") != "arXiv":
            continue
        label = clean(subject.get("subject"))
        code = re.search(r"\((" + _CATEGORY + r")\)$", label) or re.fullmatch("(" + _CATEGORY + ")", label)
        if code:
            categories.append(code[1])
        else:
            subjects_complete = False
    row = {"identity": f"arxiv_id:{key}", "source_type": "arxiv", "url": url, "arxiv_doi": doi,
           "publisher": a["publisher"], "identifiers": {"arxiv_doi": doi, "arxiv_id": key},
           "published": dates.pop(), "published_date_type": "arxiv_v1_submission",
           "title": title, "abstract": abstract, "authors": authors,
           "categories": categories, "arxiv_categories_complete": bool(categories) and subjects_complete}
    # The repository often supplies only the month when v1 became available.
    # Preserve that observation independently from the day of submission.
    for stamp in a["dates"]:
        if stamp.get("dateType") != "Available" or stamp.get("dateInformation") != "v1":
            continue
        value = clean(stamp.get("date"))
        if re.fullmatch(r"\d{4}(?:-(?:0[1-9]|1[0-2]))?", value):
            precision = "month" if "-" in value else "year"
        else:
            try:
                value = _submitted(value)
            except ValueError:
                continue
            precision = "day"
        row.setdefault("publication_dates", []).append({"kind": "arxiv_v1_available", "value": value,
                "precision": precision, "source": f"{INDEX}/{doi}"})
    version = clean(a.get("version"))
    if re.fullmatch(r"[1-9][0-9]*", version):
        for stamp in a["dates"]:
            notice = clean(stamp.get("dateInformation"))
            if stamp.get("dateType") == "Withdrawn" and re.match(rf"v{version}(?:\b|$)", notice):
                row["withdrawal_notice"] = notice
    submitted = {d.get("dateInformation"): d.get("date") for d in a["dates"] if d.get("dateType") == "Submitted"}
    if re.fullmatch(r"[1-9][0-9]*", version) and f"v{version}" in submitted:
        try:
            _submitted(clean(submitted[f"v{version}"]))
        except ValueError:
            return row
        if any(int(v[1:]) > int(version) for v in submitted if re.fullmatch(r"v[1-9][0-9]*", str(v))):
            return row
        pinned = f"{key}v{version}"
        row["identifiers"]["arxiv_versioned_id"] = pinned
        row.update(url=f"https://arxiv.org/abs/{pinned}", pdf_url=f"https://arxiv.org/pdf/{pinned}")
    return row


def lookup_deposits(keys):
    """Resolve a batch of known arXiv IDs through the depositing repository."""
    requested = [f"10.48550/arxiv.{key}" for key in keys]
    if not 1 <= len(requested) <= 50 or not all(ARXIV_DOI.fullmatch(doi) for doi in requested):
        raise ValueError("Expected 1 to 50 arXiv IDs without version suffixes")
    dois = " OR ".join(f'"{doi}"' for doi in requested)
    params = {"client-id": "arxiv.content", "query": f"doi:({dois})", "page[size]": len(keys), "disable-facets": "true"}
    with bounded_request_policy(max_attempts=2, max_wait_seconds=8, wall_timeout_seconds=35):
        response = get(INDEX, params=params, timeout=25)
        response.raise_for_status()
        items = response.json()["data"]
    if not isinstance(items, list):
        raise ValueError("DataCite returned no DOI record list")
    # A findable DOI can already have a public record while its search entry is absent.
    returned = {str(item.get("id", "")).lower() for item in items if isinstance(item, dict)}
    missing = [doi for doi in requested if doi not in returned]
    if returned.intersection(requested) or len(requested) == 1:
        for doi in missing:
            try:
                with bounded_request_policy(max_attempts=1, max_wait_seconds=5, wall_timeout_seconds=25):
                    reply = get(f"{INDEX}/{doi}", timeout=20)
                    reply.raise_for_status()
                    item = reply.json()["data"]
                if item["id"].lower() == doi:
                    items.append(item)
            except (requests.RequestException, ServiceRequestDeferred) as exc:
                if not (isinstance(exc, requests.HTTPError) and exc.response is not None
                        and exc.response.status_code in (404, 410)):
                    break  # Only a missing DOI is specific to that record.
            except (KeyError, TypeError, AttributeError, ValueError):
                continue
    rows = []
    for item in items:
        try:
            row = _record(item)
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
        if row["identifiers"]["arxiv_id"] in keys:
            rows.append(row)
    return rows


def _cursor(link, params):
    target = urlsplit(link)
    fields = parse_qs(target.query)
    cursor = fields.pop("page[cursor]", [])
    if (target._replace(query="").geturl() != INDEX or len(cursor) != 1
            or fields != {k: [str(v)] for k, v in params.items() if k != "page[cursor]"}):
        raise ValueError("DataCite returned a next link outside the requested query")
    return cursor[0]


def _phrase_words(match):
    field, value = match.groups()
    words = re.findall(r'\w+', value)
    if field in _FIELDS and value.startswith('"') and len(words) > 1:
        return "(" + " AND ".join(f"{field}:{word}" for word in words) + ")"
    return match[0]


def topic(spec, *, sample=None, limit=20, refresh=False):
    bounds = query_scope(spec)
    explicit = spec.get("type") == SOURCE
    query_text = spec["query"]
    translated, literal_match, uses_categories = _topic_expression(query_text, allow_prefix=explicit)
    matches = literal_match
    effective = _LITERAL.sub(_phrase_words, query_text) if spec.get("phrase_words") else query_text
    if effective != query_text:
        translated, matches, _ = _topic_expression(effective, allow_prefix=explicit)
    start, end = bounds["start_date"], bounds["end_date"]
    query = f"({translated}) AND publicationYear:[{start[:4]} TO {end[:4]}]"
    params = {"query": query, "client-id": "arxiv.content", "page[size]": limit if sample else 100}
    if sample:
        params.update({"page[number]": 1, "sort": {"recent": "-published", "relevance": "relevance"}[sample]})
    else:
        params["page[cursor]"] = "1"
    request_url = INDEX + "?" + urlencode(params)
    scope = {"source": SOURCE, "query": spec["query"], "registry_query": query, "since": start, "until": end,
             "coverage_scope": "DataCite arxiv.content deposits indexed in the queried publication years. Words and phrases are checked locally against the title and Abstract, and the date against UTC Submitted v1. The submitted date may precede public availability. Available v1 dates retain the deposited precision. DataCite and the native arXiv index can return different records.",
             "request_url": request_url}
    if uses_categories:
        scope["category_filter"] = "Exact codes from DataCite subjects with subjectScheme=arXiv, including cross-lists."
    if effective != query_text:
        scope.update(effective_query=effective, phrase_mode="all words in the same field, any order")
    path = METADATA_CACHE_ROOT / SOURCE / (stable_hash(scope) + ".json")
    if not sample and not refresh:
        cached = read_json(path, {})
        if isinstance(cached, dict) and _cache_fresh(cached, 1):
            proof, rows = cached.get("receipt") or {}, cached.get("papers")
            if (all(proof.get(k) == value for k, value in scope.items()) and proof.get("registry_exhausted") is True
                    and proof.get("status") == "ok" and "unconfirmed_versions" in proof and proof.get("scanned") == proof.get("registry_total")
                    and isinstance(rows, list) and proof.get("confirmed_matches") == len(rows)
                    and (effective == query_text or proof.get("literal_matches") ==
                         sum("query_match" not in row for row in rows if isinstance(row, dict)))
                    and all(isinstance(row, dict) and all(row.get(k) for k in
                            ("identity", "arxiv_doi", "source_type", "url", "publisher", "published", "title", "abstract", "authors"))
                            and (not uses_categories or row.get("arxiv_categories_complete") is True)
                            and (effective == query_text or row.get("query_match") == (None if literal_match(row) else "words_only"))
                            and start <= row["published"] <= end and matches(row) for row in rows)
                    and len({row["identity"] for row in rows}) == len(rows)):
                return rows, {**proof, "cache_status": "hit", "metadata_path": str(path)}

    rows, ids, cursors, gaps = [], set(), set(), Counter()
    pages = scanned = 0
    total = None
    failure, link = "", None
    try:
        while True:
            with bounded_request_policy(max_attempts=2, max_wait_seconds=8, wall_timeout_seconds=35):
                response = get(INDEX, params=params, timeout=25)
                response.raise_for_status()
                data = response.json()
            records, count = data["data"], data["meta"]["total"]
            if not isinstance(records, list) or type(count) is not int or count < 0:
                raise ValueError("DataCite page lacks records or a valid total")
            if total is not None and total != count:
                gaps["registry_total_changed"] += 1
            total = count
            pages += 1
            scanned += len(records)
            for item in records:
                try:
                    row = _record(item)
                except (ValueError, KeyError, TypeError, AttributeError) as exc:
                    gaps[str(exc)] += 1
                    continue
                if row["identity"] in ids:
                    gaps["duplicate_identity"] += 1
                    continue
                ids.add(row["identity"])
                if not row["abstract"] or not row["authors"]:
                    gaps["missing_abstract_or_authors"] += 1
                if start <= row["published"] <= end:
                    if uses_categories and not row["arxiv_categories_complete"]:
                        gaps["missing_or_unresolved_arxiv_categories"] += 1
                    if matches(row):
                        if effective != query_text and not literal_match(row):
                            row["query_match"] = "words_only"
                        rows.append(row)
            link = data["links"].get("next")
            if scanned > total or (not link and scanned != total) or (not records and link):
                raise ValueError("DataCite pagination disagrees with the reported total")
            if not link or sample:
                break
            cursor = _cursor(link, params)
            if cursor == "1" or cursor in cursors:
                raise ValueError("DataCite repeated a cursor")
            cursors.add(cursor)
            params["page[cursor]"] = cursor
    except (requests.RequestException, ServiceRequestDeferred, ValueError, KeyError, TypeError, AttributeError) as exc:
        failure = redact_message(exc) or type(exc).__name__
    exhausted = bool(pages and not gaps and not failure and not link and scanned == total)
    status = "unavailable" if not pages else "partial" if failure or gaps else "ok"
    if not sample:
        rows.sort(key=lambda row: (row["published"], row["identity"]), reverse=True)
    proof = {**scope, "status": status, "snapshot_as_of": now_iso(), "registry_exhausted": exhausted,
             "pages": pages, "scanned": scanned, "registry_total": total, "confirmed_matches": len(rows),
             "unconfirmed_versions": sum("arxiv_versioned_id" not in row["identifiers"] for row in rows),
             "record_gaps": dict(gaps)}
    if effective != query_text:
        proof["literal_matches"] = sum("query_match" not in row for row in rows)
    if failure:
        proof["registry_error"] = failure
    if sample:
        proof.update(coverage="one_registry_page", registry_sort=params["sort"], more_registry_records=bool(link))
    elif pages:
        if not exhausted:
            path = path.with_suffix("." + proof["snapshot_as_of"].replace(":", "") + ".partial.json")
        write_json(path, {"fetched_at": proof["snapshot_as_of"], "receipt": proof, "papers": rows})
        proof["metadata_path"] = str(path)
    return rows, proof
