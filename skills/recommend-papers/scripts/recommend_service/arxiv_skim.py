"""Body passages for first-pass screening. Selection of papers stays with the reader."""
import re
from pathlib import Path
from textwrap import shorten

import requests
from bs4 import BeautifulSoup

from .arxiv_trace import _exhibit_parts, _fold, _local_fragments, _pdf_passages, _read_article, _table_entries, _text
from .http import arxiv_page_policy, get, redact_message
from .originals import _identifier, _original_from_abstract


def _abstract_page(key):
    """Read the official abstract and verify which version its history selects."""
    base = re.sub(r"v[0-9]+$", "", key)
    page = "https://arxiv.org/abs/" + key
    with arxiv_page_policy():
        response = get(page, timeout=15)
        response.raise_for_status()
    soup = BeautifulSoup(response.content, "html.parser")
    paper_id = soup.select_one('meta[name="citation_arxiv_id"]')
    if not paper_id or paper_id.get("content", "").lower() != base:
        raise ValueError("Abstract page does not identify the requested arXiv paper")
    history, current = {}, []
    for marker in soup.select(".submission-history > strong"):
        label = re.fullmatch(r"\[v([1-9][0-9]*)\]", _text(marker))
        # arXiv puts a withdrawal mark before the line break for that version.
        boundary = marker.find_next_sibling()
        if not label or not boundary or (boundary.name != "br" and _text(boundary).lower() != "(withdrawn)"):
            raise ValueError("Unrecognized arXiv submission history row")
        number = int(label[1])
        if number in history:
            raise ValueError("Duplicate arXiv submission history version")
        history[number] = "no_withdrawal_mark" if boundary.name == "br" else "withdrawn"
        if not marker.find("a"):
            current.append(number)
    if len(current) != 1:
        raise ValueError("Abstract page does not identify one selected version")
    selected, latest = current[0], max(history)
    version = f"{base}v{selected}"
    selected_url = "https://arxiv.org/abs/" + version
    if response.url not in (page, selected_url) or (key != base and version != key) or (key == base and selected != latest):
        raise ValueError("Abstract page selected a different arXiv version")
    info = {"version_status": history[selected], "version_status_url": selected_url}
    if selected != latest:
        info["latest_version"] = {"url": f"https://arxiv.org/abs/{base}v{latest}", "version_status": history[latest]}
    if history[selected] == "withdrawn":
        info["withdrawal_notice"] = f"v{selected} marked withdrawn in the arXiv submission history"
    comment = _text(soup.select_one("#abs td.comments"))
    if comment:
        info["arxiv_comment"] = comment
    return soup, info


def _excerpt(words, match):
    # Keep the complete matched phrase even at a clipping boundary.
    pos, matched_end = match.span() if match else (0, 0)
    start = max(0, pos - 100)
    if start and " " in words[start:pos]:
        start = words.index(" ", start, pos) + 1
    end = min(len(words), max(matched_end, start + 460))
    if end < len(words) and " " in words[matched_end:end]:
        end = words.rindex(" ", matched_end, end)
    return ("…" if start else "") + words[start:end] + ("…" if end < len(words) else "")


def _section_sample(section, needles):
    # Use a representative paragraph or caption from each section. A common term in
    # the introduction must not crowd out the experimental setup or a limitation.
    heading = section.find(["h2", "h3", "h4"], recursive=False)
    title = _text(heading)
    best = None
    for node in section.select("p.ltx_p, figcaption"):
        if node.find_parent(class_="ltx_bibliography") or node.find_parent(class_="ltx_abstract"):
            continue
        words = " ".join(_text(node).split())
        if not words:
            continue
        hits = [match for pattern in needles.values() if (match := pattern.search(words))]
        rank = (len(hits), node.name == "figcaption", len(words) >= 100)
        if best is None or rank > best[0]:
            best = rank, node, words, hits
    if best is None:
        return None
    _, node, words, hits = best
    first = min(hits, key=lambda m: m.start(), default=None)
    excerpt = _excerpt(words, first)
    anchor = node if node.has_attr("id") else node.find_parent(id=True)
    return {"section": title, "anchor": anchor["id"] if anchor else section.get("id", ""),
            "excerpt": excerpt, "kind": "caption" if node.name == "figcaption" else "paragraph"}, node, len(hits)


def _focus_samples(article, needles, url, visible):
    # Look beyond the representative excerpts, including other experiments under
    # the same top-level heading. Sample by phrase so distant terms cannot hide.
    found = {term: {} for term in needles}
    for node in article.select("section p.ltx_p, section figcaption"):
        owner = node.find_parent("section", class_=["ltx_section", "ltx_appendix"])
        if (not owner or node.find_parent(class_="ltx_abstract") or node.find_parent(class_="ltx_bibliography")
                or node.find_parent(class_="ltx_tabular")):
            continue
        region = "appendix" if node.find_parent("section", class_="ltx_appendix") else "body"
        anchor = node if node.get("id") else node.find_parent(id=True)
        place = url + ("#" + anchor["id"] if anchor else "")
        words = " ".join(_text(node).split())
        for term, pattern in needles.items():
            if region in found[term] or not (hit := pattern.search(words)) or pattern.search(visible.get(id(node), "")):
                continue
            heading = node.find_parent("section").find(["h2", "h3", "h4", "h5", "h6"], recursive=False)
            found[term][region] = {"section": _text(heading), "url": place, "excerpt": _excerpt(words, hit),
                                   "kind": "caption" if node.name == "figcaption" else "paragraph"}

    for term, row in _focus_table_rows(article, needles, url).items():
        found[term]["table"] = row
    return {term: samples for term, samples in found.items() if samples}


def _row_sample(entries, index):
    node, cells = entries[index]
    sample = {"row_number": index + 1, "cells": cells}
    if index:
        sample["first_row"] = entries[0][1]

    previous_was_header = False
    headings, prior = {}, []
    group_heading = None
    for i, (row, values) in enumerate(entries):
        in_header = row.parent.name == "thead" or "ltx_thead" in row.parent.get("class", ())
        if not in_header:
            in_header = any(c.get("scope") in ("col", "colgroup") or "ltx_th_column" in c.get("class", ())
                            for c in row.find_all(recursive=False))
        if i > index and not (in_header and previous_was_header):
            break
        if in_header and not previous_was_header:
            headings = {}
        previous_was_header = in_header
        # LaTeXML can put the first panel label in the head and later labels in
        # the body. Keep the closest explicit merged heading before the sample.
        colspan = values[0].get("colspan", "") if len(values) == 1 and isinstance(values[0], dict) else ""
        cell = row.find(recursive=False)
        if colspan.isdecimal() and int(colspan) > 1 and (in_header or cell.name == "th" or "ltx_th" in cell.get("class", ())):
            if i <= index:
                group_heading = i
        elif in_header and i > 0 and i != index:
            headings[i] = values
        if 0 < i < index and row.parent is node.parent:
            spans = (c.get("rowspan", "") for c in values if isinstance(c, dict))
            if any(span.isdecimal() and (int(span) == 0 or int(span) > index - i) for span in spans):
                prior.append({"row_number": i + 1, "cells": values})
    if group_heading and group_heading != index:
        headings[group_heading] = entries[group_heading][1]
    if headings:
        sample["additional_heading_rows"] = [{"row_number": i + 1, "cells": headings[i]} for i in sorted(headings)]
    if prior:
        sample["preceding_merged_rows"] = prior
    return sample


def _focus_table_rows(article, needles, url):
    best, scores = {}, {}
    for figure in article.select("section.ltx_section figure[id], section.ltx_appendix figure[id]"):
        if figure.find_parent(class_="ltx_abstract") or figure.find_parent(class_="ltx_bibliography"):
            continue
        for fragment, caption, grids in _exhibit_parts(figure):
            for grid_index, grid in enumerate(grids, 1):
                entries = list(_table_entries(grid))
                hits = {}
                for index, (_, row) in enumerate(entries):
                    cells = [cell["text"] if isinstance(cell, dict) else cell for cell in row]
                    for term, pattern in needles.items():
                        if term not in hits and any(pattern.search(cell) for cell in cells):
                            hits[term] = index
                # Prefer a grid covering more of the requested alternatives, e.g.
                # two compared models. A shared grid does not imply a shared condition.
                for term, index in hits.items():
                    if len(hits) <= scores.get(term, 0):
                        continue
                    entry = {"url": url + "#" + fragment, **_row_sample(entries, index)}
                    if len(grids) > 1:
                        entry["grid_number"] = grid_index
                    if caption:
                        entry["caption"] = shorten(_text(caption), width=160, placeholder="…")
                    scores[term], best[term] = len(hits), entry
    return best


def _skim_one(key, needles):
    article, url, fetched_url = _read_article(key)
    sections = article.select("section.ltx_section, section.ltx_appendix")
    samples = []
    last_main = None
    for section in sections:
        sample = _section_sample(section, needles)
        if sample:
            if "ltx_section" in section.get("class", []):
                last_main = len(samples)
            samples.append(sample)
    if not samples:
        raise ValueError("No readable body sections in the HTML rendering; inspect the PDF")
    # Show matched sections first if the paper is long, keeping source order on ties.
    # Reserve space for the paper's own closing discussion when no phrase matches.
    ranked = sorted(range(len(samples)), key=lambda i: -samples[i][2])
    chosen = ranked[:6]
    if len(ranked) > 6 and not samples[chosen[-1]][2] and last_main is not None and last_main not in chosen:
        chosen[-1] = last_main
    bibliography = {item["id"]: item for item in article.select(".ltx_bibitem[id]")}
    passages, visible = [], {}
    for i in sorted(chosen):
        entry, node, _ = samples[i]
        entry["url"] = url + "#" + entry.pop("anchor")
        leads = list(dict.fromkeys(frag for frag in _local_fragments(node, url, fetched_url) if frag in bibliography))
        if leads:
            # These are from the sampled paragraph/caption, whose displayed text may be clipped.
            entry["cited_in_passage"] = [{"reference": " ".join(_text(bibliography[x]).split())[:260],
                                          "url": url + "#" + x} for x in leads[:2]]
            entry["cited_count"] = len(leads)
        passages.append(entry)
        visible[id(node)] = entry["excerpt"]
    # A second experiment in the same section, or in an unsampled appendix, can
    # change the reading. Fragments resolve against the paper's pinned URL and can
    # be opened with trace. Keep the full caption inventory compact.
    exhibits = {}
    for caption in article.select("figure[id] > figcaption"):
        preview = shorten(_text(caption), width=96, placeholder="…")
        if preview:
            fragment = "#" + caption.parent["id"]
            exhibits.setdefault(fragment, []).append(preview)
    result = {"status": "ok", "title": _text(article.select_one("h1")), "url": url,
              "body_sections": len(samples), "shown": len(passages), "passages": passages,
              "exhibit_captions_by_fragment": exhibits,
              "other_sections": [sample[0]["section"] for i, sample in enumerate(samples) if i not in chosen]}
    if needles:
        result["additional_focus_samples"] = _focus_samples(article, needles, url, visible)
    return result


def _screen(key, needles, check_status):
    missing_html = False
    try:
        row = _skim_one(key, needles)
    except Exception as exc:
        row = {"status": "unavailable", "message": redact_message(exc)[:300]}
        missing_html = isinstance(exc, requests.HTTPError) and exc.response is not None and exc.response.status_code in (404, 410)
    if not (check_status or missing_html):
        return row

    requested = _identifier(row["url"]) if row.get("url") else key
    try:
        soup, history = _abstract_page(requested)
    except Exception as exc:
        return {**row, "version_status": "unverified", "version_status_url": "https://arxiv.org/abs/" + requested,
                "version_check_error": redact_message(exc)[:300]}
    row.update(history)
    if history["version_status"] == "withdrawn":
        return {**row, "status": "withdrawn"}
    if not missing_html:
        return row

    try:
        original = _original_from_abstract(soup, history)
    except Exception as exc:
        return {**row, "pdf_error": redact_message(exc)[:300]}
    if original["status"] != "ready":
        return {**row, "pdf_error": original.get("message") or original.get("failure_kind") or original["status"]}

    if not (original.get("pdf_path") and original.get("text_path")):
        return {**row, "pdf_error": "The original has no verified PDF and extracted text pair"}
    row["html_error"] = row.pop("message")
    row.update(status="ok", title=original["title"], url="https://arxiv.org/pdf/" + original["arxiv_versioned_id"],
               pdf_path=original["pdf_path"], text_path=original["text_path"])
    if needles:
        try:
            scan = _pdf_passages(Path(row["pdf_path"]), needles)
        except Exception as exc:
            row["pdf_focus"] = {"status": "unavailable", "message": redact_message(exc)[:300]}
        else:
            row["pdf_focus"] = {"status": scan["status"], "phrases": list(needles), "pages": scan["pages"],
                                "pages_matching_any_phrase": sorted({p["page"] for p in scan["passages"]}),
                                "pages_without_text": scan["pages_without_text"]}
    return row


def skim(ids, focus=(), *, check_status=False):
    needles = {}
    for term in dict.fromkeys(_fold(term) for term in focus if term.strip()):
        pattern = re.escape(term)
        if re.fullmatch(r"[a-z]+(?: [a-z]+)*", term):
            # Keep counts/counting as matches for count, but not country or discount.
            pattern = r"\b" + pattern + r"(?:s|es|ed|ing)?\b"
        needles[term] = re.compile(pattern, re.IGNORECASE)
    seen, items = {}, []
    for value in ids:
        try:
            key = _identifier(value)
            if key.startswith("https://"):
                raise ValueError("Use originals for PMLR paper pages")
            if key not in seen:
                seen[key] = _screen(key, needles, check_status)
            row = seen[key]
        except Exception as exc:
            row = {"status": "unavailable", "message": redact_message(exc)[:300]}
        items.append({"requested": value, **row})
    ready = sum(row["status"] == "ok" for row in items)
    complete = ready == len(items) and all(row.get("version_status") != "unverified" and row.get("pdf_focus", {}).get("status", "ok") == "ok"
                                          for row in items)
    return {"status": "ok" if complete else "partial" if ready else "unavailable", "items": items}
