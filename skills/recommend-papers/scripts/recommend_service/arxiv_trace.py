"""Trace measurements and cited leads in an arXiv original or a local source PDF."""
import base64
import hashlib
import re
from collections import Counter
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from . import storage
from .http import arxiv_page_policy, get
from .originals import _identifier


def _text(node):
    return " ".join(node.stripped_strings) if node else ""


def _fold(text):
    return " ".join(text.casefold().split())


def _pdf_passages(path, terms):
    import pymupdf as fitz

    if not terms or any(not term.strip() for term in terms):
        raise ValueError("Supply at least one phrase to locate in the PDF")
    needles = [_fold(term) for term in terms]
    passages = []
    pages_without_text = []
    with fitz.open(path) as document:
        if not document.is_pdf or document.needs_pass:
            raise ValueError("Expected a readable PDF")
        for page in document:
            blocks = [b for b in page.get_text("blocks") if b[6] == 0 and b[4].strip()]
            if not blocks:
                pages_without_text.append(page.number + 1)
                continue
            links = [link for link in page.get_links() if link.get("uri", "").startswith(("https://", "http://"))]
            for block in blocks:
                # PDF line wrapping can split both compound words and proper names.
                text = block[4].strip()
                joined = re.sub(r"(?<=\w)-\s*\n\s*(?=\w)", "", text)
                unwrapped = re.sub(r"(?<=\w)-\s*\n\s*(?=\w)", "-", text)
                variants = (_fold(joined), _fold(unwrapped))
                if not any(needle in variant for needle in needles for variant in variants):
                    continue
                area = fitz.Rect(block[:4])
                urls = [link["uri"] for link in links if (link["from"].tl + link["from"].br) / 2 in area]
                passages.append({"page": page.number + 1, "text": text, "links": list(dict.fromkeys(urls))})
        return {"status": "partial" if pages_without_text else "ok", "path": str(path.resolve()),
                "pages": len(document), "pages_without_text": pages_without_text, "passages": passages}


def _read_article(key):
    base = re.sub(r"v[0-9]+$", "", key)
    allowed = re.escape(key) if key != base else re.escape(base) + r"(?:v[1-9][0-9]*)?"
    prefix = "https://arxiv.org/html/"
    cache = storage.CACHE_ROOT / "arxiv-html"

    def check_url(url):
        if not re.fullmatch(re.escape(prefix) + allowed, url):
            raise ValueError("Unexpected arXiv HTML identity or version")

    def parse(content, fetched_url):
        soup = BeautifulSoup(content, "html.parser")
        article = soup.select_one("article.ltx_document")
        header = soup.select_one('a[aria-label="Back to abstract page"], a[title="Back to abstract page"]')
        abstract_url = urljoin(fetched_url, header["href"]) if header and header.get("href") else ""
        pinned = _identifier(abstract_url) if urlsplit(abstract_url).path.startswith("/abs/") else ""
        if (not article or not article.select_one("p.ltx_p, figure, table.ltx_tabular")
                or not re.fullmatch(allowed, pinned) or not re.search(r"v[1-9][0-9]*$", pinned)
                or fetched_url not in (prefix + base, prefix + pinned)):
            raise ValueError("HTML lacks a matching versioned arXiv abstract link or article")
        # LaTeXML includes both the rendered formula and a TeX annotation.
        for formula in article.select("math"):
            formula.replace_with(formula.get("alttext") or _text(formula.find("semantics") or formula))
        return article, prefix + pinned, fetched_url

    if key != base:
        try:
            entry = storage.read_json(cache / (key + ".json"))
            if isinstance(entry, dict) and entry.get("url") in (prefix + key, prefix + base):
                content = base64.b64decode(entry["html_base64"], validate=True)
                if hashlib.sha256(content).hexdigest() == entry["sha256"]:
                    return parse(content, entry["url"])
        except (KeyError, ValueError, TypeError, OSError):
            pass  # Recheck malformed or misplaced entries against the official source.

    with arxiv_page_policy():
        response = get(prefix + key, url_validator=check_url, timeout=20)
        response.raise_for_status()
    check_url(response.url)
    mime = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
    if response.status_code != 200 or (mime and mime not in {"text/html", "application/xhtml+xml"}):
        raise ValueError("Expected a complete arXiv HTML response")
    content = response.content
    article, original, fetched_url = parse(content, response.url)
    # Publish only the proven version. An unversioned lookup always contacts arXiv.
    try:
        storage.write_json(cache / (_identifier(original) + ".json"), {
            "url": fetched_url, "sha256": hashlib.sha256(content).hexdigest(),
            "html_base64": base64.b64encode(content).decode("ascii"),
        })
    except (OSError, ValueError):
        pass  # The verified article remains usable when the cache cannot be written.
    return article, original, fetched_url


def _local_fragments(node, original, fetched_url, selector="a[href]", *, owner=None):
    for link in node.select(selector):
        if owner is not None and link.find_parent("figure", id=True) is not owner:
            continue
        target = urlsplit(urljoin(original, link["href"]))
        if target.fragment and target._replace(fragment="").geturl() in (original, fetched_url):
            yield target.fragment


def _table_label(caption):
    marker = caption.select_one(".ltx_tag_table, .ltx_tag") if caption else None
    label = _fold(_text(marker)).rstrip(".: ").strip()
    return label if label.startswith("table ") else ""


def _exhibit_parts(figure):
    # LaTeXML can place two independently numbered tables in one minipage.
    nodes = [node for node in figure.select("figcaption, .ltx_tabular")
             if node.find_parent("figure", id=True) is figure
             and node.find_parent(class_="ltx_tabular") is None]
    captions = [n for n in nodes if n.name == "figcaption"]
    # Inline span grids also lay out images and questionnaires inside figures.
    # Read them as measurement tables only when the author labels the table.
    if not any(_table_label(c) for c in captions):
        nodes = [n for n in nodes if n.name in ("table", "figcaption")]
    grids = [n for n in nodes if n.name != "figcaption"]
    # LaTeXML also renders a numbered caption and its table as the two
    # children of a minipage. Only bind a following grid with no other content.
    panel = figure.parent
    if not grids and len(captions) == 1 and _table_label(captions[0]) and "ltx_minipage" in panel.get("class", []):
        children = panel.find_all(recursive=False)
        if len(children) == 2 and children[0] is figure:
            body = children[1]
            tables = [body] if body.name == "table" else body.select("table.ltx_tabular")
            if (len(tables) == 1 and "ltx_tabular" in tables[0].get("class", [])
                    and not body.select_one("figure, figcaption")
                    and panel.get_text(strip=True) == figure.get_text(strip=True) + tables[0].get_text(strip=True)):
                grids = tables
    if len(captions) > 1 and grids:
        # Pair only explicit alternating grids and numbered captions. Link to the
        # source grid ID because the surrounding figure can cover several tables.
        positions = [node.name == "figcaption" for node in nodes]
        if (len(grids) == len(captions) and all(g.get("id") for g in grids)
                and all(_table_label(c) for c in captions)
                and all(left != right for left, right in zip(positions, positions[1:]))):
            for grid, caption in zip(grids, captions):
                yield grid["id"], caption, [grid]
            return
        # A shared container alone cannot establish which caption owns a grid.
        yield figure["id"], None, grids
    elif captions or grids or not figure.find("figure"):
        yield figure["id"], captions[0] if captions else None, grids


def _table_entries(table):
    # Keep each source row beside its cells for readers that need its header group.
    for row in table.select("tr, .ltx_tr"):
        owner = row.find_parent("table") if row.name == "tr" else row.find_parent(class_="ltx_tabular")
        if owner is not table:
            continue
        cells = []
        for cell in row.find_all(recursive=False):
            if cell.name not in ("th", "td") and "ltx_td" not in cell.get("class", []):
                continue
            spans = {k: cell[k] for k in ("rowspan", "colspan") if cell.has_attr(k)}
            for cls in cell.get("class", []):
                if span := re.fullmatch(r"ltx_(rowspan|colspan)_([0-9]+)", cls):
                    spans.setdefault(span[1], span[2])
            value = " ".join(_text(cell).split())
            cells.append({"text": value, **spans} if spans else value)
        yield row, cells


def _table_rows(table):
    return [cells for _, cells in _table_entries(table)]


def _reference_inventory(bibliography, occurrences, original):
    papers = []
    for ref, places in occurrences.items():
        node = bibliography[ref]
        words = " ".join(" ".join(value.split()) for value in node.find_all(string=True)
                         if value.strip() and not value.find_parent(class_="ltx_bib_cited"))
        reference = {"text": words, "cited_at": places}
        links = [a["href"] for a in node.select("a[href]") if a["href"].startswith(("https://", "http://"))
                 and not a.find_parent(class_="ltx_bib_cited")]
        # Record the source's own locators. A code or data URL in a reference need not identify a paper.
        printed_ids = []
        for token in re.findall(r"\barxiv:\s*([\w./-]+)", words, re.I):
            try:
                printed_ids.append(_identifier(token.rstrip(".")))
            except ValueError:
                continue
        if links:
            reference["links_in_entry"] = list(dict.fromkeys(links))
        if printed_ids:
            reference["printed_arxiv_ids"] = list(dict.fromkeys(printed_ids))
        row = {"identity": original + "#" + ref, "cited_reference": reference}
        title = node.select_one(".ltx_bib_title")
        if title and _text(title):
            row["title"] = " ".join(_text(title).split())
        papers.append(row)
    return {"source": "arxiv-html-citations", "url": original, "papers": papers,
            "coverage_scope": "Works cited by the selected HTML paragraphs and exhibits"}


def trace(identifier, terms, tables=None, *, references=False):
    search_terms = list(terms)
    list_tables = tables is not None and not tables
    if "://" not in identifier and identifier.lower().endswith(".pdf"):
        if tables is not None or references:
            raise ValueError("Table and cited-work inventories require an arXiv HTML original")
        return _pdf_passages(Path(identifier).expanduser(), terms)
    key = _identifier(identifier)
    anchor = urlsplit(identifier).fragment if not terms and tables is None else ""
    all_references = references and not terms and tables is None and not anchor
    if (key.startswith("https://") or (not terms and tables is None and not anchor and not all_references)
            or any(not term.strip() for term in terms)):
        raise ValueError("Supply an arXiv paper with search terms, --table, --references, or an exhibit anchor")
    if terms and tables:
        raise ValueError("Choose keyword search or numbered tables")

    article, original, fetched_url = _read_article(key)
    selected = set()
    matched_grids = {}
    table_search = {}
    figures = {node["id"]: node for node in article.select("figure[id]")}
    parts = [(key, figure, caption, grids) for figure in figures.values()
             for key, caption, grids in _exhibit_parts(figure)]
    if list_tables:
        index = [{"url": original + "#" + key, "caption": " ".join(_text(caption).split())}
                 for key, _, caption, grids in parts if grids or _table_label(caption)]
        if not terms and not references:
            return {"status": "ok" if index else "unavailable", "url": original, "tables": index}
        labels = [_fold(term) for term in terms]
        searched = 0
        for key, _, _, grids in parts:
            for grid in grids:
                searched += 1
                content = _fold(_text(grid))
                if all(label in content for label in labels):
                    selected.add(key)
                    matched_grids.setdefault(key, []).append(grid)
        table_search = {"table_search": {"terms": list(terms), "tables_searched": searched}}
        caption_matches = [entry for entry in index if labels and all(label in _fold(entry["caption"]) for label in labels)]
        if caption_matches:
            table_search["caption_matches"] = caption_matches
        if not selected and not references:
            table_search["tables"] = index  # Published method names may differ from the row labels.
        terms = ()
    needles = [_fold(term) for term in terms]

    def matches(node):
        value = _fold(_text(node))
        return any(needle in value for needle in needles)

    bibliography = {node["id"]: node for node in article.select(".ltx_bibitem[id]")}
    matched_refs = {key for key, node in bibliography.items() if terms and matches(node)}
    cited_refs = set(matched_refs)
    missing = []
    if tables:
        by_label = {}
        for fig_id, _, caption, _ in parts:
            label = _table_label(caption)
            if label:
                by_label.setdefault(label, []).append(fig_id)
        for number in tables:
            hits = by_label.get("table " + _fold(number), [])
            if len(hits) == 1:
                selected.add(hits[0])
            else:
                missing.append(number)
    elif anchor:
        if anchor in figures or any(key == anchor for key, _, _, _ in parts):
            selected.add(anchor)
        else:
            missing.append(anchor)

    occurrences = {}
    unresolved = set()
    id_counts = Counter(node["id"] for node in article.select("[id]")) if references else {}

    def collect_references(nodes, place, *, owner=None):
        for node in nodes:
            if node is None:
                continue
            for ref in _local_fragments(node, original, fetched_url, "cite a[href], .ltx_cite a[href]", owner=owner):
                if ref not in bibliography or id_counts[ref] != 1:
                    unresolved.add(ref)
                    continue
                places = occurrences.setdefault(ref, [])
                if place not in places:
                    places.append(place)

    passages = []
    for para in (article.select("p.ltx_p") if terms or all_references else ()):
        if para.find_parent("figure") or para.find_parent(class_="ltx_bibliography"):
            continue
        targets = set(_local_fragments(para, original, fetched_url))
        if not all_references and not matches(para) and matched_refs.isdisjoint(targets):
            continue
        anchor = para if para.get("id") else para.find_parent(id=True)
        place = original + ("#" + anchor["id"] if anchor else "")
        selected.update(targets & figures.keys())
        if references:
            collect_references([para], place)
            continue
        citations = sorted(targets & bibliography.keys())
        passages.append({"url": place,
                         "text": " ".join(_text(para).split()), "cites": citations})
        cited_refs.update(citations)

    exhibits = []
    for anchor, figure, caption, grids in parts:
        requested = (anchor in selected or figure.get("id") in selected
                     or any(parent.get("id") in selected for parent in figure.find_parents("figure")))
        if not all_references and not terms and not requested:
            continue
        if table_search:
            if anchor not in matched_grids:
                continue
            grids = matched_grids[anchor]
        unassigned = (figure.find_all("figcaption", recursive=False) if grids and caption is None else [])
        link_nodes = ([caption, *grids] if table_search or anchor != figure["id"] or unassigned
                      or any(grid.find_parent("figure") is not figure for grid in grids)
                      else [figure])
        if all_references or (not table_search and figure["id"] in selected):
            link_nodes.extend(unassigned)
        targets = {fragment for node in link_nodes if node is not None
                   for fragment in _local_fragments(node, original, fetched_url, owner=figure)}
        if (not all_references and not requested and matched_refs.isdisjoint(targets)
                and not any(matches(n) for n in link_nodes if n is not None)):
            continue
        if references:
            collect_references(link_nodes, original + "#" + anchor, owner=figure)
            continue
        citations = sorted(targets & bibliography.keys())
        cited_refs.update(citations)
        item = {"url": original + "#" + anchor, "caption": " ".join(_text(caption).split()),
                "cites": citations}
        if len(unassigned) > 1:
            item["unassigned_captions"] = [" ".join(_text(c).split()) for c in unassigned]
        cell_tables = [_table_rows(table) for table in grids]
        if cell_tables:
            item["tables"] = cell_tables
        exhibits.append(item)
    if references:
        result = {"status": "ok", **table_search, **_reference_inventory(bibliography, occurrences, original),
                  "scope": {"source": identifier, "terms": search_terms, "tables": tables}}
        if unresolved:
            result.update(status="partial", unresolved_reference_ids=sorted(unresolved))
        if missing:
            result.update(status="partial" if selected else "unavailable", unresolved_exhibits=missing)
        return result
    refs = {}
    for ref in sorted(cited_refs):
        node = bibliography[ref]
        links = [a["href"] for a in node.select("a[href]") if a["href"].startswith(("https://", "http://"))]
        refs[ref] = {"text": " ".join(_text(node).split()), "links": list(dict.fromkeys(links))}
    result = {**table_search, "status": "ok", "title": _text(article.select_one("h1")), "url": original,
              "matched_reference_ids": sorted(matched_refs), "references": refs, "passages": passages, "exhibits": exhibits}
    if missing:
        result.update(status="partial" if exhibits else "unavailable", unresolved_exhibits=missing)
    return result
