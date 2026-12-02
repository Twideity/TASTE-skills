"""Freeze local discovery outputs into one offline screening inventory."""
from __future__ import annotations

import json
import os
import re
from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile

from .metadata import clean, paper_identity
from .storage import now_iso


# Preserve the retrieval boundaries, including a source gap even when every
# *available* page was exported. Large HTTP logs stay in the original files.
SCOPE_FIELDS = """
status source channel query scope since until start_date end_date request_url coverage_scope coverage coverage_notices
provisional_days provisional missing_ids excluded_non_academic_ids warnings
coverage_complete pagination_complete complete page_counts total_matches article_scope ranking source_contributions contribution_scope
date_field registry_query effective_query phrase_mode literal_matches registry_total returned shown next_cursor offset next_offset matched searched_records match_groups priority_bands screening
inventory_status order more more_registry_records registry_exhausted registry_sort scanned pages
confirmed_matches unconfirmed_versions record_gaps registry_error native_error error snapshot_as_of
oldest_snapshot_as_of fetched_at generated_at exhaustion_proof exhausted truncated count server_total
missing_abstract_count datacite_abstract_count without_full_abstract new_or_unconfirmed repeated_records unresolved_reference_ids unresolved_exhibits
""".split()


def candidate_identity(row):
    """Use the key the reader saw, including keys from older exports."""
    return clean(row.get("identity") or row.get("mcp_id") or row.get("url") or paper_identity(row))


def candidate_records(rows, *, abstracts):
    """Use the same public fields for paging and checking a saved preview."""
    fields = ["title", "authors", "published", "updated", "published_date_type", "published_precision", "dates", "url", "identity", "mcp_id", "identifiers", "channel", "venue", "year",
              "type", "version", "discovery_source_indices", "arxiv_comment", "withdrawal_notice",
              "announcement",
              "screening_decision", "selection_reason", "query_match", "cited_reference"]
    # A saved candidate page can itself be pooled. Preserve its already projected fields, too.
    metadata_fields = ["pdf_revision", "corrections", "updates", "related_versions", "publication_dates", "arxiv_journal_ref", "publication_stage", "submission_status", "publication_status", "decision",
                       "is_retracted", "is_preprint", "official_paper_url", "official_title_variant_match", "snapshot_as_of"]
    if abstracts:
        fields.extend(("abstract", "abstract_source"))
        metadata_fields.extend(["attachments", "pdf_crc32"])
    candidates = []
    for row in rows:
        item = {key: row[key] for key in fields if key in row}
        meta = row.get("metadata") or {}
        for key in metadata_fields:
            if key in meta or key in row:
                item[key] = meta.get(key, row.get(key))
        if row.get("arxiv_doi"):
            item.update(publisher=row["publisher"], arxiv_doi=row["arxiv_doi"], categories=row["categories"])
            if not (row.get("identifiers") or {}).get("arxiv_versioned_id"):
                item["version_status"] = "unconfirmed"
        if abstracts:
            if not item.get("abstract") and row.get("abstract_excerpt"):
                item["abstract_excerpt"] = row["abstract_excerpt"]
            if row.get("pdf_url"):
                item["pdf_url"] = row["pdf_url"]
        candidates.append(item)
    return candidates


@contextmanager
def _new_output(target):
    """Publish a complete local export once; leave existing files alone."""
    target.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile("w", dir=target.parent, encoding="utf-8", newline="\n") as handle:
        yield handle
        handle.flush()
        os.link(handle.name, target)


def _screen_pages(rows):
    """Keep complete candidate records together in reading-sized chunks."""
    fields = ("title", "url", "identifiers", "published", "published_date_type", "abstract", "abstract_excerpt",
              "abstract_source", "cited_reference", "announcement", "publication_stage", "decision",
              "arxiv_comment", "withdrawal_notice", "submission_status", "publication_status",
              "is_retracted", "corrections", "version_status", "official_title_variant_match",
              "screening_decision", "selection_reason")
    batch, used = [], 0
    for source in rows:
        candidate = candidate_records([source], abstracts=True)[0]
        item = {"identity": candidate_identity(source)}
        item.update({k: candidate[k] for k in fields if candidate.get(k)})
        if not item.get("abstract") or item.get("screening_decision") in {"read", "defer"}:
            item.update({k: candidate[k] for k in ("pdf_url", "attachments") if candidate.get(k)})
        if not item.get("abstract"):
            if candidate.get("authors"):
                item["authors"] = candidate["authors"]
            item["abstract_status"] = "excerpt_only" if item.get("abstract_excerpt") else "missing"
        line = json.dumps(item, ensure_ascii=False, separators=(",", ":")) + "\n"
        size = len(line.encode("utf-8"))
        if batch and used + size > 12_000:
            yield batch, used
            batch, used = [], 0
        batch.append((item, line))
        used += size
    if batch:
        yield batch, used


def screen_view(rows, path):
    pages = _screen_pages(rows)
    if path == Path("-"):
        batch, size = next(pages, ([], 0))
        return {"shown": len(batch), "candidates": [record for record, _ in batch],
                **({"oversized_line_bytes": {1: size}} if size > 12_000 else {})}
    target = path.expanduser().absolute()
    ranges, oversized = [], {}
    start = 1
    with _new_output(target) as handle:
        for batch, size in pages:
            end = start + len(batch) - 1
            ranges.append([start, end])
            if size > 12_000:
                oversized[start] = size
            handle.writelines(line for _, line in batch)
            start = end + 1
    return {"exported": len(rows), "screen_path": str(target), "screen_line_ranges": ranges,
            **({"oversized_line_bytes": oversized} if oversized else {})}


def _scope(payload):
    return {k: payload[k] for k in SCOPE_FIELDS if k in payload}


def _load(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"Cannot read inventory {path}: {exc}") from exc
    if not isinstance(data, dict) or ("receipt" in data and not isinstance(data["receipt"], dict)):
        raise ValueError(f"Expected a JSON inventory object with valid receipt metadata in {path}")
    if data.get("status") in ("error", "unavailable", "blocked"):
        raise ValueError(f"{path}: {data['status']}: {data.get('message') or data.get('error') or 'no usable inventory'}")
    return data


def _check_page(data, rows):
    count = len(rows)
    if "shown" in data and data["shown"] != count:
        raise ValueError("shown disagrees with the candidate page length")
    matched = data.get("matched", count)
    offset = data.get("offset", 0)
    if type(matched) is not int or type(offset) is not int or offset < 0 or offset + count > matched:
        raise ValueError("candidate page exceeds its reported matched/offset range")
    if "next_offset" in data and data["next_offset"] != (offset + count if offset + count < matched else None):
        raise ValueError("next_offset disagrees with the candidate page range")


def _topic_rows(path, data, preview):
    if not data.get("metadata_path"):
        raise ValueError("topic receipt lacks its saved metadata_path")
    backing_path = (path.parent / Path(data["metadata_path"]).expanduser()).resolve()
    backing = _load(backing_path)
    rows = backing.get("papers")
    proof = backing.get("receipt") or {}
    if (not isinstance(rows, list) or len(rows) != data.get("matched")
            or data["source"] != (backing.get("channel") or proof.get("source"))
            or not data.get("snapshot_as_of") or data["snapshot_as_of"] != proof.get("snapshot_as_of")
            or data.get("status") != proof.get("status")
            or any(data[k] != proof[k] for k in SCOPE_FIELDS if k in data and k in proof and k != "query")
            or any(k in data and k not in proof for k in ("exhaustion_proof", "registry_exhausted"))
            or any(proof[k] != len(rows) for k in ("count", "confirmed_matches") if k in proof)):
        raise ValueError(f"topic receipt disagrees with saved snapshot {backing_path}")
    query = clean(data.get("query"))
    if data["source"] == "datacite-arxiv":
        query_matches = proof.get("query") == data["query"]
    else:
        native_query = (proof.get("scope") or {}).get("search_query") or proof.get("query") or ""
        query_matches = native_query == f"({query})" or native_query.startswith(f"({query}) AND ")
    if not query_matches:
        raise ValueError(f"topic query disagrees with saved snapshot {backing_path}")
    projected = candidate_records(rows[:len(preview)], abstracts=True)
    for index, (item, full) in enumerate(zip(preview, projected), 1):
        if (not isinstance(item, dict) or not (item.get("identity") or item.get("url"))
                or any(key not in full or full[key] != value for key, value in item.items())):
            raise ValueError(f"topic preview row {index} disagrees with saved snapshot {backing_path}")
    scope = {**_scope(proof), **_scope(data), "metadata_path": str(backing_path)}
    if proof.get("query") and proof["query"] != data["query"]:
        scope["indexed_query"] = proof["query"]
    return rows, scope


def _input(path):
    data = _load(path)
    if "papers" in data and "candidates" in data:
        raise ValueError("ambiguous inventory contains both papers and candidates")
    if isinstance(data.get("papers"), list):
        kind = "saved_inventory"
        rows = data["papers"]
        proof = data.get("receipt") or {}
        if any(n != len(rows) for n in (data.get("deduplicated_count", len(rows)), proof.get("count", len(rows)),
                                         proof.get("confirmed_matches", len(rows)))):
            raise ValueError("inventory row count disagrees with its receipt")
        if "total_matches" in data:
            kind = "taste_export" if "pagination_complete" in data else "taste_page"
            total = data["total_matches"]
            if (type(total) is not int or len(rows) > total or (data.get("pagination_complete") and len(rows) != total)
                    or ("page_counts" in data and sum(data["page_counts"]) != len(rows))):
                raise ValueError("TASTE inventory rows disagree with pagination counts")
        scope = {**_scope(proof), **_scope(data)}
        if "source_receipts" in data:
            fields = ("index", "source", "effective_source", "status", "paper_count", "message")
            scope["source_receipts"] = [{k: item[k] for k in fields if k in item} for item in data["source_receipts"]]
        return rows, kind, scope
    rows = data.get("candidates")
    if not isinstance(rows, list):
        raise ValueError("expected an inventory with papers or a saved discovery page with candidates")
    _check_page(data, rows)
    if data.get("source") == "crossref" and "registry_total" in data:
        if not len(rows) <= data.get("returned", len(rows)) <= data["registry_total"]:
            raise ValueError("Crossref page disagrees with returned/registry_total")
        kind = "ranked_page"
    elif (data.get("source") in ("arxiv", "europepmc", "datacite-arxiv")
          and ("exhaustion_proof" in data or "registry_exhausted" in data) and not data.get("offset")
          and not any(k in data for k in ("match_groups", "screening", "inventory_status", "coverage"))):
        rows, scope = _topic_rows(path, data, rows)
        return rows, "topic_snapshot", scope
    else:
        kind = "candidate_page"
    scope = _scope(data)
    if data.get("metadata_path"):
        scope["metadata_path"] = data["metadata_path"]
    return rows, kind, scope


def freeze_pool(paths, output):
    target = output.expanduser().absolute()
    if os.path.lexists(target):
        raise FileExistsError(f"Output already exists: {target}")
    papers, inputs, memberships = [], [], []
    exact, bases, seen_paths = {}, Counter(), set()
    for supplied in paths:
        path = supplied.expanduser().resolve()
        if path in seen_paths:
            raise ValueError(f"Duplicate input: {path}")
        seen_paths.add(path)
        try:
            rows, kind, scope = _input(path)
            indices, words_only_input_rows = [], []
            before = len(papers)
            for index, row in enumerate(rows, 1):
                # A source may print an unstructured citation without a separately marked paper title.
                cited = row.get("cited_reference") if isinstance(row, dict) else None
                unparsed = (isinstance(cited, dict) and isinstance(cited.get("text"), str) and cited["text"].strip()
                            and isinstance(cited.get("cited_at"), list) and cited["cited_at"]
                            and row.get("identity") and "title" not in row)
                if not unparsed and (not isinstance(row, dict) or not isinstance(row.get("title"), str)
                                     or not row["title"].strip()):
                    raise ValueError(f"row {index} lacks a paper title")
                if any(row.get(k) is not None and not isinstance(row[k], str)
                       for k in ("abstract", "abstract_excerpt", "identity", "mcp_id", "url")) or any(
                       row.get(k) is not None and not isinstance(row[k], dict) for k in ("metadata", "identifiers")):
                    raise ValueError(f"row {index} has invalid paper metadata")
                base = candidate_identity(row)
                # Discovery deduplicate() selects a representative version. Here
                # each distinct source observation must remain independently screenable.
                source = scope.get("source") or scope.get("channel") or row.get("channel") or row.get("source_type")
                if kind == "candidate_page" and scope.get("metadata_path"):
                    source = (str(scope["metadata_path"]), scope.get("snapshot_as_of"))
                evidence = row
                if source == "datacite-arxiv" and row.get("query_match") == "words_only":
                    words_only_input_rows.append(index)
                    ids = row.get("identifiers") or {}
                    arxiv_id = ids.get("arxiv_id")
                    pinned = ids.get("arxiv_versioned_id")
                    if (isinstance(arxiv_id, str) and arxiv_id and base == f"arxiv_id:{arxiv_id}"
                            and isinstance(pinned, str) and re.fullmatch(re.escape(arxiv_id) + r"v[1-9][0-9]*", pinned)):
                        evidence = {k: v for k, v in row.items() if k != "query_match"}
                key = json.dumps([source, evidence], ensure_ascii=False, sort_keys=True)
                weak = base.startswith("title:") and not (row.get("url") or row.get("mcp_id"))
                position = None if weak else exact.get(key)
                if position is None:
                    position = len(papers) + 1
                    exact[key] = position
                    bases[base] += 1
                    papers.append({**row, "identity": base})
                elif "query_match" not in row:
                    # One literal hit takes precedence in the shared screening view.
                    papers[position - 1].pop("query_match", None)
                indices.append(position)
            # A position is one-based and follows the corresponding input's original order.
            membership = {"pool_rows": indices}
            if words_only_input_rows:
                membership["words_only_input_rows"] = words_only_input_rows
            memberships.append(membership)
            inputs.append({"path": str(path), "kind": kind, "records": len(rows), "new_records": len(papers) - before,
                           "scope": scope})
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"{path}: {exc}") from exc

    # Do not assign a generated key that is already someone's source identity.
    used_keys = set(bases)
    for position, row in enumerate(papers, 1):
        base = row["identity"]
        if bases[base] > 1:
            key = f"{base} [pool row {position}]"
            while key in used_keys:
                key += "#"
            row.setdefault("source_identity", base)
            row["identity"] = key
            used_keys.add(key)
    frequency = Counter(i for membership in memberships for i in set(membership["pool_rows"]))
    for item, membership in zip(inputs, memberships):
        positions = set(membership["pool_rows"])
        item["only_here"] = sum(frequency[i] == 1 for i in positions)
        item["shared"] = len(positions) - item["only_here"]
    summary = {"status": "frozen_inputs_only", "generated_at": now_iso(), "input_records": sum(item["records"] for item in inputs),
               "pooled_records": len(papers), "missing_abstract_count": sum(not clean(r.get("abstract")) for r in papers)}
    snapshot = {**summary, "inputs": [{**item, **membership} for item, membership in zip(inputs, memberships)], "papers": papers}
    with _new_output(target) as handle:
        json.dump(snapshot, handle, ensure_ascii=False, separators=(",", ":"))
        handle.write("\n")
    return {**summary, "metadata_path": str(target), "inputs": inputs}
