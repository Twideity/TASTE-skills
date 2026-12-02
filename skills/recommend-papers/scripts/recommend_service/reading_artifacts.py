from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from .channels.identifiers import CONFERENCE_IDS, canonical
from .fulltext import cache_directory
from .metadata import clean, paper_identity
from .defaults import DEFAULT_READING_PREFERENCE, NATIVE_READING_PREFERENCES
from .storage import now_iso, read_json, require_run, safe_write_target, stable_hash, update_run, write_json, write_text


SECTIONS = ("摘要", "动机与核心创新", "方法", "实验结果", "优缺点总结")
READ_CONTRACT_VERSION = 6
_ENGLISH_WORD_RE = re.compile(r"[A-Za-z]+(?:[-'][A-Za-z]+)*")
_ENGLISH_FUNCTION_WORDS = {"a", "an", "and", "are", "as", "by", "for", "from", "in", "is", "of", "on", "our", "that", "the", "this", "to", "we", "which", "with"}
_PROSE_LATEX_COMMAND_RE = re.compile(r"\\[A-Za-z]+")
_MARKDOWN_PROTECTED_SPAN_RE = re.compile(r"```[\s\S]*?```|~~~[\s\S]*?~~~|`[^`\n]*`|\$\$[\s\S]*?\$\$|\\\[[\s\S]*?\\\]|\\\([^\n]*?\\\)|(?<!\\)\$[^$\n]*?(?<!\\)\$")


def _reading_workflow(run_dir: Path) -> dict[str, Any]:
    plan = read_json(run_dir / "plan.json", {})
    metadata = read_json(run_dir / "metadata.json", {})
    if not isinstance(plan, dict) or metadata.get("plan_fingerprint") != stable_hash(plan):
        raise ValueError("plan.json changed after metadata acquisition; create a child run or rerun metadata")
    workflow = plan.get("workflow") if isinstance(plan, dict) and isinstance(plan.get("workflow"), dict) else {}
    if clean(workflow.get("stop_after")).lower() not in {"reading", "recommendation"}:
        raise ValueError("Plan does not authorize a reading stage")
    return workflow


def _research_context(run_dir: Path) -> dict[str, Any]:
    """Keep the question with the reading, without making it part of paper identity."""
    plan = read_json(run_dir / "plan.json", {})
    workflow = plan.get("workflow") if isinstance(plan.get("workflow"), dict) else {}
    scope = plan.get("request_scope") if isinstance(plan.get("request_scope"), dict) else {}
    context = {key: workflow[key] for key in (
        "research_question", "original_request", "user_requirements", "subquestions",
        "comparison_targets", "open_questions", "output_audience", "output_language",
    ) if workflow.get(key) not in (None, "", [])}
    for key in ("original_request", "user_requirements"):
        if key not in context and scope.get(key) not in (None, "", []):
            context[key] = scope[key]
    if scope.get("as_of_date"):
        context["as_of_date"] = scope["as_of_date"]
    return context


def _source_evidence(paper: dict[str, Any]) -> dict[str, Any]:
    """Carry publication/status observations, excluding volatile popularity counts."""
    metadata = paper.get("metadata") if isinstance(paper.get("metadata"), dict) else {}
    status_fields = (
        "is_retracted", "corrections", "relations", "updates", "versions", "related_versions",
        "publication_status", "publication_stage", "submission_status", "is_publication_notice",
        "publication_notice_type", "publication_dates", "publication_date_warning",
        "publication_types", "article_type_evidence", "identity_conflicts", "author_affiliations",
    )
    observations = {key: metadata[key] for key in status_fields if key in metadata}
    records = []
    for record in metadata.get("source_records") or []:
        if not isinstance(record, dict):
            continue
        record_metadata = record.get("metadata") if isinstance(record.get("metadata"), dict) else {}
        relevant = {key: record_metadata[key] for key in status_fields if key in record_metadata}
        if relevant:
            records.append({"channel": record.get("channel"), "url": record.get("url"),
                            "identifiers": record.get("identifiers", {}), "observations": relevant})
    if records:
        observations["source_records"] = records
    ids = paper.get("identifiers") if isinstance(paper.get("identifiers"), dict) else {}
    versions = {key: ids[key] for key in ("arxiv_versioned_id", "biorxiv_version", "openreview_revision") if ids.get(key)}
    def stable_observation(value):
        if isinstance(value, dict):
            return {key: stable_observation(v) for key, v in value.items()
                    if key not in {"checked_at", "retrieved_at", "fetched_at", "snapshot_as_of"}}
        if isinstance(value, list):
            return [stable_observation(v) for v in value]
        return value

    return {"record_url": paper.get("url", ""), "published": paper.get("published", ""),
            "authors": paper.get("authors", []), "venue": paper.get("venue", ""),
            "published_date_type": paper.get("published_date_type", ""),
            "published_precision": paper.get("published_precision", ""),
            "version": paper.get("version", ""), "version_identifiers": versions,
            "observations": stable_observation(observations)}


def _selected_fulltexts(fulltext: dict[str, Any], shortlist: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """Use the frozen shortlist's rationale, even after resolving a paper to a new source."""
    selected = {paper_identity(paper): paper for paper in shortlist.get("papers") or []}
    for item in fulltext.get("items") or []:
        if isinstance(item, dict):
            paper = selected.get(item.get("identity"), item.get("paper") or {})
            reason = paper.get("selection_reason") or (paper.get("metadata_evaluation") or {}).get("reason")
            yield {**item, "selection_reason": clean(reason)}


def fulltext_coverage(fulltext: dict[str, Any], shortlist: dict[str, Any]) -> dict[str, Any]:
    items = list(_selected_fulltexts(fulltext, shortlist))
    missing = []
    for item in items:
        if item.get("full_text_available") is True:
            continue
        paper = item.get("paper") or {}
        entry = {"identity": item["identity"], "title": paper.get("title"),
                 "status": item.get("status"), "selection_reason": item["selection_reason"]}
        entry.update({key: paper[key] for key in ("url", "pdf_url") if paper.get(key)})
        doi = (paper.get("identifiers") or {}).get("doi")
        if doi:
            entry["doi_url"] = "https://doi.org/" + doi
        missing.append(entry)
    return {"selected_count": len(shortlist.get("papers") or []), "available_count": len(items) - len(missing),
            "missing": missing}


def _fulltext_items(run_dir: Path) -> list[dict[str, Any]]:
    run_dir = require_run(run_dir)
    payload = read_json(run_dir / "full_text_results.json", {})
    items = payload.get("items") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        raise ValueError("full_text_results.json is missing")
    if payload.get("status") not in {"complete", "complete_with_gaps"}:
        raise ValueError("full_text_results.json is not a completed acquisition pass")
    metadata = read_json(run_dir / "metadata.json", {})
    shortlist = read_json(run_dir / "shortlist.json", {})
    if payload.get("metadata_fingerprint") != metadata.get("metadata_fingerprint") or payload.get("shortlist_fingerprint") != stable_hash(shortlist):
        raise ValueError("full_text_results.json is stale because metadata or shortlist changed")
    ready = [item for item in _selected_fulltexts(payload, shortlist) if item.get("full_text_available") is True]
    if not ready:
        raise ValueError("No successfully acquired full texts are available for reading")
    identities = [clean(item.get("identity")) for item in ready]
    if not all(identities) or len(identities) != len(set(identities)):
        raise ValueError("Acquired full texts require unique, nonempty paper identities")
    return ready


def _file_sha256(path: Path) -> str:
    if not path.is_file():
        return ""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _fingerprints(item: dict[str, Any]) -> dict[str, str]:
    path = Path(clean(item.get("text_path"))).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"Acquired full text is missing: {path}")
    pdf_path = Path(clean(item.get("pdf_path"))).expanduser() if clean(item.get("pdf_path")) else Path()
    if str(pdf_path) != "." and not pdf_path.is_file():
        raise FileNotFoundError(f"Acquired PDF is missing: {pdf_path}")
    full_text_sha256 = _file_sha256(path)
    pdf_sha256 = _file_sha256(pdf_path) if str(pdf_path) != "." else ""
    paper = item.get("paper") if isinstance(item.get("paper"), dict) else {}
    source_abstract_sha256 = _sha256_text(_source_abstract(paper))
    fixed_abstract_zh_sha256 = _sha256_text(_fixed_abstract_zh(paper))
    revision = hashlib.sha256(
        f"full_text_sha256={full_text_sha256}\npdf_sha256={pdf_sha256}\nsource_abstract_sha256={source_abstract_sha256}\nfixed_abstract_zh_sha256={fixed_abstract_zh_sha256}\n".encode("ascii")
    ).hexdigest()
    return {
        "full_text_sha256": full_text_sha256,
        "pdf_sha256": pdf_sha256,
        "source_abstract_sha256": source_abstract_sha256,
        "fixed_abstract_zh_sha256": fixed_abstract_zh_sha256,
        "content_revision": revision,
    }


def _source_abstract(paper: dict[str, Any]) -> str:
    metadata = paper.get("metadata") if isinstance(paper.get("metadata"), dict) else {}
    return clean(paper.get("abstract_en") or paper.get("abstract") or metadata.get("abstract_en") or metadata.get("abstract"))


def _fixed_abstract_zh(paper: dict[str, Any]) -> str:
    metadata = paper.get("metadata") if isinstance(paper.get("metadata"), dict) else {}
    return clean(paper.get("abstract_zh") or metadata.get("abstract_zh"))


def _accepted_pdf_url(item: dict[str, Any], paper: dict[str, Any]) -> str:
    attempts = item.get("attempts") if isinstance(item.get("attempts"), dict) else {}
    for attempt in attempts.get("pdf") or []:
        if isinstance(attempt, dict) and attempt.get("accepted") is True and clean(attempt.get("url")):
            return clean(attempt.get("url"))
    return clean(paper.get("pdf_url"))


def _pmc_reading_source(item: dict[str, Any]) -> dict[str, Any]:
    """Reuse only the deposit or structured original actually accepted for this text."""
    kind = item.get("text_kind")
    if kind not in ("pdf", "xml"):
        return {}
    for attempt in (item.get("attempts") or {}).get(kind) or []:
        if not isinstance(attempt, dict) or attempt.get("accepted") is not True:
            continue
        source = attempt.get("pmc_source")
        if kind == "pdf" and isinstance(source, dict) and source.get("metadata_url"):
            return {key: source[key] for key in ("pmcid", "version", "is_manuscript", "metadata_url") if key in source}
        if kind == "xml" and attempt.get("kind") == "europepmc_fulltext_xml" and attempt.get("pmcid") and attempt.get("url"):
            return {"pmcid": attempt["pmcid"], "xml_url": attempt["url"]}
    return {}


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _source_label(item: dict[str, Any], paper: dict[str, Any]) -> str:
    source = clean(paper.get("venue") or paper.get("source") or item.get("source")) or "来源未提供"
    submission = _submission_fields(paper) or item
    if submission.get("publication_stage") == "submission":
        return f"{source}（投稿；状态：{clean(submission.get('submission_status')) or 'unknown'}）"
    published = clean(paper.get("published") or paper.get("year") or item.get("published"))
    conference_key = canonical(source)
    year_match = re.search(r"\b(?:19|20)\d{2}\b", published)
    source_date = year_match.group(0) if conference_key in CONFERENCE_IDS and year_match else published
    if conference_key in CONFERENCE_IDS and year_match:
        # A proceedings edition identifies the meeting year, not an inferred
        # publication day or an index date requiring correction.
        return f"{source} {source_date}"
    return f"{source}（索引日期：{source_date}；日期类型需与正文核对）" if source_date else source


def _submission_fields(paper: dict[str, Any]) -> dict[str, Any]:
    metadata = paper.get("metadata") if isinstance(paper.get("metadata"), dict) else {}
    if metadata.get("publication_stage") != "submission":
        return {}
    return {"publication_stage": "submission", "submission_status": metadata.get("submission_status", "unknown"),
            "snapshot_as_of": metadata.get("snapshot_as_of"), "published": clean(paper.get("published"))}


def _normalize_read_metadata(text: str, item: dict[str, Any]) -> str:
    """Normalize only deterministic front matter; never rewrite scientific prose."""
    paper = item.get("paper") if isinstance(item.get("paper"), dict) else {}
    title = clean(paper.get("title") or item.get("title"))
    normalized = text
    if title:
        normalized = re.sub(r"(?m)^#\s+.*$", f"# {title}", normalized, count=1)
    # A reader may resolve online/issue/version dates from the actual paper.
    # Never overwrite that finding with the index's generic `published` field.
    normalized = re.sub(
        r"(?m)^- \*\*论文链接：\*\*.*$",
        f"- **论文链接：** URL：{_markdown_link('论文页面', paper.get('url') or item.get('paper_url'))}；PDF：{_markdown_link('PDF', _accepted_pdf_url(item, paper) or item.get('pdf_url'))}",
        normalized,
        count=1,
    )
    return normalized


def _normalize_read_artifacts(
    read_path: Path,
    receipt_path: Path,
    item: dict[str, Any],
) -> tuple[str, dict[str, Any]]:
    """Bind a newly completed read once; validation must never call this repair."""
    text = read_path.read_text(encoding="utf-8", errors="replace")
    old_heading_match = re.search(r"(?m)^#\s+(.+?)\s*$", text)
    old_heading = clean(old_heading_match.group(1)) if old_heading_match else ""
    normalized = _normalize_read_metadata(text, item)
    receipt = read_json(receipt_path, {})
    if not isinstance(receipt, dict):
        receipt = {}
    paper = item.get("paper") if isinstance(item.get("paper"), dict) else {}
    audit = receipt.get("deep_read_audit") if isinstance(receipt.get("deep_read_audit"), dict) else {}
    fingerprints = _fingerprints(item)
    for key, expected in (("full_text_sha256", fingerprints["full_text_sha256"]),
                          ("source_abstract_sha256", fingerprints["source_abstract_sha256"]),
                          ("read_sha256", _sha256_text(text))):
        if audit.get(key) and audit[key] != expected:
            raise ValueError(f"Cannot rebind an existing receipt with a changed {key}")
    if normalized != text:
        write_text(read_path, normalized)
    current_title = clean(paper.get("title") or item.get("title"))
    receipt_title = clean(receipt.get("title"))
    if receipt_title and _normalized_title(receipt_title) == _normalized_title(old_heading):
        receipt["title"] = current_title
    if clean(receipt.get("source")):
        receipt["source"] = clean(paper.get("venue") or paper.get("source") or item.get("source"))
    receipt.pop("abstract_sentence_map", None)
    receipt["article_markdown_path"] = str(read_path)
    audit.update({
        "article_markdown_path": str(read_path),
        "text_path": str(Path(clean(item.get("text_path"))).expanduser()),
        "full_text_sha256": fingerprints["full_text_sha256"],
        "source_abstract_sha256": fingerprints["source_abstract_sha256"],
        "pdf_sha256": fingerprints["pdf_sha256"],
        "read_sha256": _sha256_text(normalized),
        "reading_task": item.get("reading_task", "full_read"),
        "research_context": item.get("research_context", {}),
        "source_evidence": item.get("source_evidence", _source_evidence(paper)),
        "coverage_basis": "reader_self_report; not independently measured reading or scientific correctness",
    })
    if normalized != text:
        audit["deterministic_metadata_normalization"] = True
    receipt["deep_read_audit"] = audit
    write_json(receipt_path, receipt)
    return normalized, receipt


def _cached_read_valid(item: dict[str, Any], cached_md: Path, cached_receipt: Path) -> bool:
    receipt = read_json(cached_receipt, {})
    audit = receipt.get("deep_read_audit") if isinstance(receipt, dict) else {}
    if not isinstance(audit, dict) or not cached_md.is_file():
        return False
    fingerprints = _fingerprints(item)
    return bool(
        receipt.get("status") == "complete"
        and clean(receipt.get("paper_id")) == clean(item.get("identity"))
        and _normalized_title(receipt.get("title")) == _normalized_title((item.get("paper") or {}).get("title"))
        and audit.get("full_text_sha256") == fingerprints["full_text_sha256"]
        and audit.get("pdf_sha256", "") == fingerprints["pdf_sha256"]
        and audit.get("source_abstract_sha256") == fingerprints["source_abstract_sha256"]
        and audit.get("read_sha256") == _sha256_text(cached_md.read_text(encoding="utf-8"))
    )


def _legacy_note_valid(item: dict[str, Any], manifest: dict[str, Any],
                       cached_md: Path, cached_receipt: Path) -> bool:
    """Recognize exact v5 bytes as navigation notes, never as a current read."""
    if manifest.get("read_contract_version") != 5 or not cached_md.is_file() or not cached_receipt.is_file():
        return False
    fingerprints = _fingerprints(item)
    if clean(manifest.get("identity")) != clean(item.get("identity")):
        return False
    if any(manifest.get(key) != value for key, value in fingerprints.items()):
        return False
    receipt = read_json(cached_receipt, {})
    if not isinstance(receipt, dict):
        return False
    audit = receipt.get("deep_read_audit")
    if not isinstance(audit, dict):
        return False
    return bool(
        receipt.get("status") == "complete"
        and clean(receipt.get("paper_id")) == clean(item.get("identity"))
        and _normalized_title(receipt.get("title")) == _normalized_title((item.get("paper") or {}).get("title"))
        and audit.get("full_text_sha256") == fingerprints["full_text_sha256"]
        and audit.get("source_abstract_sha256") == fingerprints["source_abstract_sha256"]
        # V5 recorded PDF integrity in its cache manifest, not always its receipt.
        and ("pdf_sha256" not in audit or audit["pdf_sha256"] == fingerprints["pdf_sha256"])
        and audit.get("read_sha256") == _sha256_text(cached_md.read_text(encoding="utf-8"))
    )


def _restore_read(item: dict[str, Any], cached_md: Path, cached_receipt: Path,
                  target: Path, receipt_target: Path) -> None:
    """Relocate valid cached artifacts; preserve the hashes of the actual read."""
    write_text(target, cached_md.read_text(encoding="utf-8"))
    receipt = read_json(cached_receipt, {})
    receipt["article_markdown_path"] = str(target)
    audit = dict(receipt["deep_read_audit"])
    audit.update({"article_markdown_path": str(target), "text_path": str(item["text_path"])})
    receipt["deep_read_audit"] = audit
    write_json(receipt_target, receipt)


def _paper_dir(run_dir: Path, item: dict[str, Any]) -> Path:
    return run_dir / "papers" / f"{int(item.get('index') or 0):04d}"


def _read_cache(item: dict[str, Any]) -> Path:
    paper = item.get("paper") if isinstance(item.get("paper"), dict) else {}
    return cache_directory(paper) / "reading"


def _markdown_link(label: str, url: Any) -> str:
    value = clean(url)
    return f"[{label}](<{value}>)" if value.startswith("http") else "未提供"


def _deep_read_prompt(item: dict[str, Any]) -> str:
    source = clean(item.get("source")) or "来源未提供"
    source_label = _source_label(item, {}) if item.get("publication_stage") == "submission" else source
    source_abstract = clean(item.get("source_abstract"))
    fixed_abstract_zh = clean(item.get("fixed_abstract_zh"))
    submission_rule = (
        f"这是投稿稿件，元数据状态为 {item.get('submission_status', 'unknown')}，快照时间为 {item.get('snapshot_as_of', '')}。"
        "保留该状态；不得把投稿会议视为已录用/发表或质量背书，不得推测匿名作者或撤稿/拒稿原因。\n\n"
        if item.get("publication_stage") == "submission" else ""
    )
    abstract_rule = (
        "把提供的 fixed_abstract_zh 原样写入，不改写。"
        if fixed_abstract_zh else
        "依据 source_abstract 简述作者解决的问题、主要方法和结果。这里只概括作者主张；关键数字及其条件集中放在实验结果，避免在多处重复转抄。"
        if source_abstract else
        "来源摘要缺失，明确说明；不得臆造作者摘要。"
    )
    question_update = item.get("reading_task") == "question_update"
    reading_instruction = (
        f"先读既有笔记 `{item.get('prior_read_path')}`，其中可能有未经核验的本地修改。围绕本次问题或更正回到原文核查，"
        "补读相关方法、结果、图表和限制，返回完整更新笔记。保留正确证据，但不沿袭旧稿的篇幅和重复。"
        "旧稿仅供定位；无需重读无关段落，也不得声称本次重新通读了全文。"
        if question_update else
        "从头到尾检查全文，不得只读摘要或开头。回执中的覆盖范围是阅读者自报，不能证明读懂或科学正确。"
    )
    research_context = json.dumps(item.get("research_context") or {}, ensure_ascii=False, indent=2)
    date_observations = json.dumps(item.get("publication_dates") or [], ensure_ascii=False)
    return f"""你是 TASTE Reading 为这一篇论文启动的专用外部阅读进程（通过 Claude CLI 调用；接口名称不证明上游模型身份）。只处理本队列项，不得读取其他论文，也不得调用 Agent 或 Task。

当前研究问题与用户要求（这是本次阅读的目的，不是待证事实）：
{research_context}

本篇来源、版本及出版状态观察：
{json.dumps(item.get('source_evidence') or {}, ensure_ascii=False, indent=2)}
保留撤稿、更正、相关版本及身份冲突；说明其对本篇结论的影响。记录未列出通知不证明没有通知，未读外部通知不得声称已核实。补读原因：{json.dumps(item.get('update_reasons') or [], ensure_ascii=False)}。

允许读取：
- 全文阅读输入：`{item.get('reader_input_path') or item.get('full_text_path')}`
- 本地 PDF（如存在）：`{item.get('local_pdf_path') or '未提供'}`
- 本任务说明：`{item.get('prompt_path')}`
- 既有本篇笔记（仅在提供时）：`{item.get('prior_read_path') or '未提供'}`

不得调用写文件工具。最终严格返回结构化对象：`read_markdown` 是完整 read.md 文本，`receipt` 是回执对象；后端只会把它们写入 `{item.get('read_path')}` 和 `{item.get('receipt_path')}`。

{reading_instruction}
输入文本共 {int(item.get('full_text_chars') or 0)} 字符、{int(item.get('full_text_lines') or 0)} 行。提供 source.txt 时，Read 的 file_path 始终使用 `source.txt`，按工具返回上限分块；截断部分须补读。提取文本可能丢失或错排图表、公式和页码。决定结论的图表应读取原始 PDF 对应页。Read 的 pages 每次仅用单页或一个连续范围（如 `3`、`6-9`），不同范围分次读取，不能使用逗号列表；核对工具实际返回页数，不能把请求页码当成已读范围。核对面板、坐标、图例、指标及比较对象；读不清则明确未确认。只有实际查看图像才能声称核验原图。无法看图时列出具体图号/页码交由主控补核，继续有文本依据的分析，不反复请求整篇 PDF。附件、代码或外部通知未提供时，只记录影响当前判断的缺口；不能由提取文本缺失断言原文没有证据。回执 text_path 使用下方原始全文路径。

元数据日期观察：{date_observations}
日期精度：{item.get('published_precision') or '未说明'}；日期类型：{item.get('published_date_type') or '索引字段，类型未核实'}。
作者：{json.dumps(item.get('authors') or [], ensure_ascii=False)}
机构线索：{json.dumps(item.get('author_affiliations') or [], ensure_ascii=False)}
来源行写已核实的日期类型（首发、修订、录用或在线发表）及机构/团队；未核实的日期标为索引观察。作者只列识别研究团队所需的姓名，不从拼音猜中文名，不推测匿名作者。

{submission_rule}本篇元数据英文摘要（`source_abstract`，JSON字符串；没有 fixed_abstract_zh 时，“摘要”栏目以此概括作者主张）：
{json.dumps(source_abstract, ensure_ascii=False)}

本篇元数据中文摘要（`fixed_abstract_zh`，JSON字符串；非空时必须优先原样使用）：
{json.dumps(fixed_abstract_zh, ensure_ascii=False)}

read.md 必须严格使用：
# {item.get('title')}

- **来源：** {source_label}
- **论文链接：** URL：{_markdown_link('论文页面', item.get('paper_url'))}；PDF：{_markdown_link('PDF', item.get('pdf_url'))}

## 摘要
## 动机与核心创新
## 方法
## 实验结果
## 优缺点总结

按当前问题组织中文笔记：
- 摘要：{abstract_rule}
- 动机与核心创新：用“动机：”“核心创新：”说明作者要解决的问题，以及相对已有工作的具体变化。
- 方法：解释关键步骤、输入输出或理论假设。必要公式使用 `$...$` 或独占行 `$$` 并解释含义。
- 实验结果：给出决定判断的原文证据和适用条件。对实证工作核对比较对象、指标、分母及不确定性；对理论工作说明结论、假设和证明位置。
- 优缺点总结：解释哪些结论可信、哪些仍待核实，以及这如何影响用户的判断。

关键事实与批评就近标明原文页、节、图表或 source.txt 行位置。区分作者主张、独立证据和你的推断。使用标准专业词汇，首次解释必要术语；同一事实和限制集中说明一次。

receipt JSON 必须满足：
- `status="complete"`, `paper_id="{item.get('paper_id')}"`, `title="{item.get('title')}"`, `source="{source}"`, `subagent_deep_read=true`, `article_markdown_path="{item.get('read_path')}"`。
- `deep_read_audit.mode="dedicated_claude_subagent"`（兼容性字段，表示外部 CLI 阅读进程）, `subagent_used=true`, `status="complete"`, `text_path="{item.get('full_text_path')}"`, `article_markdown_path` 为上述 read.md，`article_markdown_written=true`。
- `deep_read_audit.reading_task="{'question_update' if question_update else 'full_read'}"`。完整首读在 deep_read_audit 填写自报 `evidence_chars` 和实际检查范围；问题补读在 deep_read_audit 填写非空 `inspected_locations`，列明本次核查位置与剩余缺口。科学准确性由证据核对支持，不能由回执状态保证。
"""


def prepare_reads(run_dir: Path) -> dict[str, Any]:
    directory = require_run(run_dir)
    workflow = _reading_workflow(directory)
    if clean(workflow.get("reading_preference")).lower() != "external_claude":
        raise ValueError("Codex reads directly by default; external preparation requires reading_preference=external_claude")
    research_context = _research_context(directory)
    items = _fulltext_items(directory)
    restored = []
    pending = []
    for item in items:
        paper = item.get("paper") if isinstance(item.get("paper"), dict) else {}
        source_evidence = _source_evidence(paper)
        paper_dir = _paper_dir(directory, item)
        paper_dir.mkdir(parents=True, exist_ok=True)
        target = paper_dir / "read.md"
        local_receipt = read_json(paper_dir / "read_receipt.json", {})
        local_audit = local_receipt.get("deep_read_audit", {}) if isinstance(local_receipt, dict) else {}
        local_valid = False
        if target.is_file() and isinstance(local_audit, dict):
            local_text = target.read_text(encoding="utf-8")
            full_text = Path(item["text_path"]).read_text(encoding="utf-8")
            local_valid = (not validate_read(local_text, clean(paper.get("title")), paper)
                           and not _validate_receipt(local_receipt, item, target, full_text))
        if (local_valid and local_audit.get("research_context", {}) == research_context
                and local_audit.get("source_evidence") == source_evidence):
            # A completed local reader response can be newer than the
            # cache even when validate-reads has not yet published it.
            restored.append({"identity": item.get("identity"), "read_path": str(target), "receipt_path": str(paper_dir / "read_receipt.json"), "cache": "local", "question_applicability": "same_recorded_context", "source_applicability": "same_recorded_source_evidence"})
            continue
        cache_dir = _read_cache(item)
        manifest = read_json(cache_dir / "manifest.json", {})
        fingerprints = _fingerprints(item)
        cached_md = cache_dir / "read.md"
        cached_receipt = cache_dir / "read_receipt.json"
        reusable = (isinstance(manifest, dict) and manifest.get("read_contract_version") == READ_CONTRACT_VERSION
                    and manifest.get("content_revision") == fingerprints["content_revision"]
                    and _cached_read_valid(item, cached_md, cached_receipt))
        legacy_note = isinstance(manifest, dict) and _legacy_note_valid(item, manifest, cached_md, cached_receipt)
        local_changed = target.is_file() and (
            not isinstance(local_audit, dict)
            or local_audit.get("read_sha256") != _file_sha256(target)
        )
        prior_available = local_valid or reusable or legacy_note or local_changed
        if (reusable or legacy_note) and not (local_valid or local_changed):
            _restore_read(item, cached_md, cached_receipt, target, paper_dir / "read_receipt.json")
        prior_context = local_audit if local_valid else manifest
        same_question = prior_context.get("research_context", {}) == research_context
        same_source_evidence = prior_context.get("source_evidence") == source_evidence
        if reusable and same_question and same_source_evidence and not (local_valid or local_changed):
            restored.append({"identity": item.get("identity"), "read_path": str(target), "receipt_path": str(paper_dir / "read_receipt.json"), "cache": "hit", "question_applicability": "same_recorded_context", "source_applicability": "same_recorded_source_evidence"})
        else:
            paper = item.get("paper") if isinstance(item.get("paper"), dict) else {}
            paper_metadata = paper.get("metadata") if isinstance(paper.get("metadata"), dict) else {}
            source_abstract = _source_abstract(paper)
            fixed_abstract_zh = _fixed_abstract_zh(paper)
            queue_item = {
                "identity": item.get("identity"),
                "paper_id": item.get("identity"),
                "title": (item.get("paper") or {}).get("title"),
                "source": clean(paper.get("venue") or paper.get("source")),
                "authors": paper.get("authors") if isinstance(paper.get("authors"), list) else [],
                "published": clean(paper.get("published") or paper.get("year")),
                "published_precision": paper.get("published_precision"),
                "published_date_type": paper.get("published_date_type"),
                "publication_dates": paper_metadata.get("publication_dates", []),
                "author_affiliations": paper_metadata.get("author_affiliations", []),
                "paper_url": clean(paper.get("url")),
                "pdf_url": _accepted_pdf_url(item, paper),
                "local_pdf_path": clean(item.get("pdf_path")),
                "run_dir": str(directory),
                "full_text_path": item.get("text_path"),
                "read_path": str(target),
                "receipt_path": str(paper_dir / "read_receipt.json"),
                "prompt_path": str(paper_dir / "read_prompt.md"),
                "full_text_chars": len(Path(item["text_path"]).read_text(encoding="utf-8")),
                "full_text_sha256": fingerprints["full_text_sha256"],
                "pdf_sha256": fingerprints["pdf_sha256"],
                "source_abstract": source_abstract,
                "source_abstract_sha256": fingerprints["source_abstract_sha256"],
                "fixed_abstract_zh": fixed_abstract_zh,
                "research_context": research_context,
                "source_evidence": source_evidence,
                "reading_task": "question_update" if prior_available else "full_read",
                "prior_read_path": str(target) if prior_available else "",
                "prior_note_contract_version": None if local_changed else READ_CONTRACT_VERSION if local_valid else 5 if legacy_note else READ_CONTRACT_VERSION if reusable else None,
                "update_reasons": (["local_note_changed_requires_review"] if local_changed else []) + (["legacy_note_requires_current_evidence_review"] if legacy_note else []) + (["research_question_changed"] if prior_available and not same_question else []) + (["source_evidence_changed"] if prior_available and not same_source_evidence else []),
                **_submission_fields(paper),
            }
            write_text(Path(queue_item["prompt_path"]), _deep_read_prompt(queue_item))
            pending.append(queue_item)
    payload = {"schema_version": 1, "status": "pending" if pending else "ready_for_validation", "ready_full_text_count": len(items), "restored_count": len(restored), "pending_count": len(pending), "question_update_count": sum(x["reading_task"] == "question_update" for x in pending), "research_context": research_context, "restored": restored, "pending": pending, "generated_at": now_iso()}
    write_json(directory / "reading_queue.json", payload)
    write_json(directory / "reading_mode.json", {"mode": "external_claude_per_paper", "selected_at": now_iso()})
    update_run(directory, stage="single_paper_reading", counts={"full_text_ready": len(items), "reads_restored": len(restored), "reads_pending": len(pending)})
    return payload


def prepare_fast_batches(run_dir: Path, *, batch_count: int | None = None) -> dict[str, Any]:
    directory = require_run(run_dir)
    workflow = _reading_workflow(directory)
    native_selected = clean(workflow.get("reading_preference") or DEFAULT_READING_PREFERENCE).lower() in NATIVE_READING_PREFERENCES
    observed_unavailable = read_json(directory / "claude_read_results.json", {}).get("status") == "claude_unavailable"
    if not native_selected and not observed_unavailable:
        raise ValueError("Plan selects the external reader; select Codex or record actual external unavailability")
    items = _fulltext_items(directory)
    requested_batches = batch_count if batch_count is not None else workflow.get("codex_batch_count", 1)
    if isinstance(requested_batches, bool) or not isinstance(requested_batches, int) or requested_batches < 1:
        raise ValueError("batch_count must be a positive integer chosen for available authorized agents")
    count = min(requested_batches, len(items))
    research_context = _research_context(directory)
    fulltext = read_json(directory / "full_text_results.json", {})
    fulltext_fingerprint = stable_hash(fulltext)
    base, remainder = divmod(len(items), count)
    sizes = [base + (1 if index < remainder else 0) for index in range(count)]
    batches = []
    cursor = 0
    for batch_index, size in enumerate(sizes, 1):
        assigned = []
        for item in items[cursor:cursor + size]:
            paper = item.get("paper") if isinstance(item.get("paper"), dict) else {}
            fingerprints = _fingerprints(item)
            for recorded, current in (("text_sha256", "full_text_sha256"), ("pdf_sha256", "pdf_sha256")):
                if item.get(recorded) and item[recorded] != fingerprints[current]:
                    raise ValueError(f"{item['identity']}: reading input differs from acquisition; reacquire the original before preparing it")
            entry = {
                "identity": item.get("identity"),
                "selection_reason": item["selection_reason"],
                "title": paper.get("title"),
                "authors": paper.get("authors") if isinstance(paper.get("authors"), list) else [],
                "source": clean(paper.get("venue") or paper.get("source")),
                "published": clean(paper.get("published") or paper.get("year")),
                "published_precision": paper.get("published_precision"),
                "published_date_type": paper.get("published_date_type"),
                "publication_dates": (paper.get("metadata") or {}).get("publication_dates", []),
                "author_affiliations": (paper.get("metadata") or {}).get("author_affiliations", []),
                "paper_url": clean(paper.get("url")),
                "pdf_url": _accepted_pdf_url(item, paper),
                "full_text_path": item.get("text_path"),
                "local_pdf_path": item.get("pdf_path"),
                "full_text_sha256": fingerprints["full_text_sha256"],
                "pdf_sha256": fingerprints["pdf_sha256"],
                "full_text_chars": item.get("text_chars"),
                "source_abstract": _source_abstract(paper),
                "fixed_abstract_zh": _fixed_abstract_zh(paper),
                "research_context": research_context,
                "source_evidence": _source_evidence(paper),
                **_submission_fields(paper),
            }
            # Per-paper ID covers the existing byte hashes and the reading context.
            entry["reading_input_id"] = stable_hash(entry)
            # Navigation to the already-bound original does not invalidate an existing reading.
            if pmc_source := _pmc_reading_source(item):
                entry["pmc_source"] = pmc_source
            assigned.append(entry)
        cursor += size
        manifest_path = directory / f"codex_fast_batch_{batch_index}.json"
        result_path = directory / f"codex_fast_batch_{batch_index}_results.json"
        if result_path.is_file():
            previous = read_json(result_path, None)
            bindings = {entry["identity"]: entry["reading_input_id"] for entry in assigned}
            retained = []
            for card in previous if isinstance(previous, list) else []:
                if isinstance(card, dict) and card.get("reading_input_id") and bindings.get(clean(card.get("identity"))) == card["reading_input_id"]:
                    retained.append(card)
            if retained != previous:
                # Keep the exact original file for consultation, including old
                # unbound notes. Only still-bound cards stay in the current set.
                archive = result_path.with_suffix(f".{_file_sha256(result_path)}.prior.json")
                safe_write_target(result_path).replace(safe_write_target(archive))
                write_json(result_path, retained)
        batch = {"batch_id": batch_index, "paper_count": len(assigned), "research_context": research_context,
                 "reading_guidance": "Use the research question and each selection_reason to locate the decisive evidence in the original. Give its location, relevant comparison or assumptions, limits and uncertainty. If a source is incomplete, record what remains unverified. Return the assigned reading_input_id with each entry.",
                 "items": assigned, "result_path": str(result_path)}
        write_json(manifest_path, batch)
        batches.append({**batch, "manifest_path": str(manifest_path)})
    payload = {
        "schema_version": 1,
        "status": "ready",
        "reading_mode": "codex_fast_batches",
        "paper_count": len(items),
        "fulltext_coverage": fulltext_coverage(fulltext, read_json(directory / "shortlist.json", {})),
        "batch_count": count,
        "research_context": research_context,
        "batch_sizes": sizes,
        "fulltext_results_fingerprint": fulltext_fingerprint,
        "authorization": "native_selected" if native_selected else "observed_claude_unavailable",
        "batches": batches,
    }
    manifest_path = directory / "codex_fast_batches.json"
    previous_manifest = read_json(manifest_path, {})
    # An identical re-prepare also keeps a ranking based on these inputs valid.
    if previous_manifest and payload == {k: v for k, v in previous_manifest.items() if k != "generated_at"}:
        payload = previous_manifest
    else:
        payload["generated_at"] = now_iso()
        write_json(manifest_path, payload)
    write_json(directory / "reading_mode.json", {"mode": "codex_fast_batches", "selected_at": now_iso()})
    update_run(directory, stage="codex_fast_batch_reading", counts={"full_text_ready": len(items), "codex_fast_batches": count})
    return payload


def _section(text: str, name: str) -> str:
    match = re.search(rf"(?ms)^##\s+{re.escape(name)}\s*$\n(.*?)(?=^##\s+|\Z)", text)
    return match.group(1).strip() if match else ""


def _cjk_count(text: str) -> int:
    return len(re.findall(r"[\u3400-\u9fff]", text))


def _normalized_title(value: Any) -> str:
    text = clean(value)
    text = re.sub(r"[\u2010-\u2015\u2212]", "-", text)
    text = re.sub(r"\s*-\s*", "-", text)
    text = re.sub(r"[^\w-]+", " ", text, flags=re.UNICODE)
    return " ".join(text.casefold().split())


def _english_words(value: Any) -> list[str]:
    return [word.casefold() for word in _ENGLISH_WORD_RE.findall(str(value or ""))]


def _translation_issue(value: str, source_english: str) -> str:
    chinese = _cjk_count(value)
    latin = len(re.findall(r"[A-Za-z]", value))
    if chinese < 4 or (latin and chinese / (chinese + latin) < 0.15):
        return "missing_substantive_chinese"
    source_words = _english_words(source_english)
    candidate_words = _english_words(value)
    if len(source_words) >= 10 and len(candidate_words) >= 10:
        windows = {tuple(source_words[i:i + 10]) for i in range(len(source_words) - 9)}
        if any(tuple(candidate_words[i:i + 10]) in windows for i in range(len(candidate_words) - 9)):
            return "copied_english_source"
    scrubbed = re.sub(r"https?://\S+|`[^`]*`|\$[^$]*\$", " ", value)
    for segment in re.split(r"(?<=[.!?])\s+|\n+", scrubbed):
        words = _english_words(segment)
        if len(words) >= 12 and _cjk_count(segment) <= 2 and sum(word in _ENGLISH_FUNCTION_WORDS for word in words) >= 2:
            return "long_english_prose"
    return ""


def _unresolved_prose_latex(value: str) -> bool:
    protected = [(match.start(), match.end()) for match in _MARKDOWN_PROTECTED_SPAN_RE.finditer(value)]
    return any(not any(start <= match.start() < end for start, end in protected) for match in _PROSE_LATEX_COMMAND_RE.finditer(value))


def _formula_structure_error(text: str) -> str:
    scrubbed = re.sub(r"```[\s\S]*?```|~~~[\s\S]*?~~~|`[^`\n]*`", "", text)
    opened = ""
    index = 0
    while index < len(scrubbed):
        if scrubbed[index] == "\\":
            index += 2
            continue
        if scrubbed[index] != "$":
            if opened == "$" and scrubbed[index] == "\n":
                return "inline formula is not closed on one line"
            index += 1
            continue
        marker = "$$" if scrubbed.startswith("$$", index) else "$"
        if opened and marker != opened:
            return "mismatched formula delimiters"
        opened = "" if opened else marker
        index += len(marker)
    return "unclosed formula delimiter" if opened else ""


def validate_read(text: str, title: str, paper: dict[str, Any] | None = None) -> list[str]:
    errors = []
    if any(ord(char) < 32 and char not in "\n\r\t" for char in text):
        errors.append("read.md contains control characters; check JSON escaping and formula rendering")
    lines = text.splitlines()
    actual_title = lines[0].strip()[2:] if lines and lines[0].strip().startswith("# ") else ""
    if not actual_title or _normalized_title(actual_title) != _normalized_title(title):
        errors.append("first heading must exactly match the paper title")
    headings = re.findall(r"(?m)^##\s+(.+?)\s*$", text)
    if headings != list(SECTIONS):
        errors.append("second-level headings must be the five required sections in order")
    if not re.search(r"(?m)^- \*\*来源：\*\* .+", text):
        errors.append("source metadata line is missing")
    if not re.search(r"(?m)^- \*\*论文链接：\*\* URL：.+；PDF：.+", text):
        errors.append("paper URL/PDF metadata line is missing")
    sections = {name: _section(text, name) for name in SECTIONS}
    if any(not value for value in sections.values()):
        errors.append("every required section must contain text")
    paper = paper if isinstance(paper, dict) else {}
    source_abstract = _source_abstract(paper)
    fixed_abstract = _fixed_abstract_zh(paper)
    issue = _translation_issue(sections["摘要"], source_abstract) if sections["摘要"] else ""
    if issue:
        errors.append(f"Chinese abstract quality failed: {issue}")
    if fixed_abstract and sections["摘要"].strip() != fixed_abstract.strip():
        errors.append("provided fixed Chinese abstract must be preserved verbatim")
    if _unresolved_prose_latex(text):
        errors.append("LaTeX commands remain outside math delimiters")
    formula_error = _formula_structure_error(text)
    if formula_error:
        errors.append(formula_error)
    for name, value in sections.items():
        chinese = _cjk_count(value)
        latin = len(re.findall(r"[A-Za-z]", value))
        if chinese < 4 or (latin and chinese / (chinese + latin) < 0.15):
            errors.append(f"section lacks substantive Chinese: {name}")
    motivation = sections["动机与核心创新"]
    if motivation and ("动机：" not in motivation or "核心创新：" not in motivation):
        errors.append("motivation section must contain 动机： and 核心创新： paragraphs")
    return errors


def _validate_receipt(receipt: Any, item: dict[str, Any], read_path: Path, full_text: str) -> list[str]:
    errors = []
    if not isinstance(receipt, dict):
        return ["dedicated Claude read_receipt.json is missing or invalid"]
    audit = receipt.get("deep_read_audit") if isinstance(receipt.get("deep_read_audit"), dict) else {}
    paper = item.get("paper") if isinstance(item.get("paper"), dict) else {}
    source_abstract = _source_abstract(paper)
    fingerprints = _fingerprints(item)
    if receipt.get("status") != "complete" or receipt.get("subagent_deep_read") is not True:
        errors.append("receipt must report complete dedicated deep reading")
    if clean(receipt.get("paper_id")) != clean(item.get("identity")) or _normalized_title(receipt.get("title")) != _normalized_title(paper.get("title")):
        errors.append("receipt paper identity/title mismatch")
    if not clean(receipt.get("source")):
        errors.append("receipt source is missing")
    declared_read_path = Path(clean(receipt.get("article_markdown_path"))).expanduser()
    if str(declared_read_path) == "." or declared_read_path.resolve(strict=False) != read_path.resolve(strict=False):
        errors.append("receipt article_markdown_path mismatch")
    if audit.get("mode") != "dedicated_claude_subagent" or audit.get("subagent_used") is not True or audit.get("article_markdown_written") is not True:
        errors.append("each paper must be read by its dedicated external Claude process")
    if clean(audit.get("full_text_sha256")) != fingerprints["full_text_sha256"]:
        errors.append("receipt full-text fingerprint mismatch")
    if clean(audit.get("source_abstract_sha256")) != _sha256_text(source_abstract):
        errors.append("receipt source-abstract fingerprint mismatch")
    if clean(audit.get("pdf_sha256")) != fingerprints["pdf_sha256"]:
        errors.append("receipt PDF fingerprint mismatch")
    if clean(audit.get("read_sha256")) != _sha256_text(read_path.read_text(encoding="utf-8")):
        errors.append("receipt read.md fingerprint mismatch")
    declared_text_path = Path(clean(audit.get("text_path"))).expanduser()
    expected_text_path = Path(clean(item.get("text_path"))).expanduser()
    if str(declared_text_path) == "." or declared_text_path.resolve(strict=False) != expected_text_path.resolve(strict=False):
        errors.append("receipt full-text path mismatch")
    if audit.get("reading_task") == "question_update":
        if not isinstance(audit.get("inspected_locations"), list) or not audit["inspected_locations"]:
            errors.append("question update must report inspected locations and remaining gaps")
    else:
        try:
            declared_chars = int(audit.get("evidence_chars") or 0)
        except (ValueError, TypeError, OverflowError):
            declared_chars = 0
        if declared_chars < len(full_text):
            errors.append("receipt does not attest inspection of the complete extracted full text")
    return errors


def _exact_duplicate_section_failures(validated_texts: list[tuple[str, str]]) -> dict[str, list[str]]:
    seen: dict[tuple[str, str], str] = {}
    failures: dict[str, list[str]] = {}
    for identity, text in validated_texts:
        for section in SECTIONS:
            normalized = re.sub(r"\s+", "", _section(text, section))
            if len(normalized) < 120:
                continue
            key = (section, normalized)
            other = seen.get(key)
            if other and other != identity:
                message = f"section {section} is exactly duplicated across distinct papers"
                failures.setdefault(other, []).append(message)
                failures.setdefault(identity, []).append(message)
            else:
                seen[key] = identity
    return failures


def _aggregate(items: list[dict[str, Any]]) -> str:
    output = ["# 论文精读", ""]
    for number, item in enumerate(items, 1):
        text = Path(item["read_path"]).read_text(encoding="utf-8").strip()
        lines = text.splitlines()
        title = lines[0][2:].strip()
        body = "\n".join(lines[1:])
        body = re.sub(r"(?m)^##\s+", "### ", body)
        output.extend([f"## {number:03d}. {title}", body.strip(), ""])
    return "\n".join(output).rstrip() + "\n"


def validate_reads(run_dir: Path, *, persist: bool = True) -> dict[str, Any]:
    directory = require_run(run_dir)
    workflow = _reading_workflow(directory)
    if clean(workflow.get("reading_preference")).lower() in {"codex", "codex_fast"}:
        raise ValueError("Plan selects direct Codex reading; external-reader validation is not applicable")
    research_context = _research_context(directory)
    items = _fulltext_items(directory)
    validated = []
    validated_texts = []
    candidates = []
    failures = []
    queue = read_json(directory / "reading_queue.json", {})
    pending_ids = {clean(row.get("identity")) for row in queue.get("pending", []) if isinstance(row, dict)}
    restored_ids = {clean(row.get("identity")) for row in queue.get("restored", []) if isinstance(row, dict)
                    and row.get("cache") in {"hit", "local"} and row.get("question_applicability") == "same_recorded_context"
                    and row.get("source_applicability") == "same_recorded_source_evidence"} - pending_ids
    execution_failures = {clean(row.get("identity")): row for row in read_json(directory / "claude_read_results.json", {}).get("items", []) if row.get("status") != "complete"}
    for item in items:
        paper = item.get("paper") if isinstance(item.get("paper"), dict) else {}
        title = clean(paper.get("title"))
        read_path = _paper_dir(directory, item) / "read.md"
        # A prior failed attempt does not invalidate a freshly checked, valid
        # note for this exact question/source context. Its bytes and binding are
        # still checked below. Failed pending updates never take this route.
        execution = {} if clean(item.get("identity")) in restored_ids else execution_failures.get(clean(item.get("identity")), {})
        if not read_path.is_file() or execution:
            details = {key: execution[key] for key in ("failure_kind", "message", "retryable", "stdout_path", "stderr_path") if key in execution}
            failures.append({"identity": item.get("identity"), "read_path": str(read_path), "errors": [execution.get("message") or execution.get("failure_kind") or "read.md is missing"], **details})
            continue
        receipt_path = _paper_dir(directory, item) / "read_receipt.json"
        text = read_path.read_text(encoding="utf-8")
        receipt = read_json(receipt_path, {})
        errors = validate_read(text, title, paper)
        full_text_path = Path(clean(item.get("text_path"))).expanduser()
        full_text = full_text_path.read_text(encoding="utf-8") if full_text_path.is_file() else ""
        errors.extend(_validate_receipt(receipt, item, read_path, full_text))
        receipt_audit = receipt.get("deep_read_audit", {}) if isinstance(receipt, dict) else {}
        if not isinstance(receipt_audit, dict) or receipt_audit.get("research_context", {}) != research_context:
            errors.append("read belongs to a different research question; prepare a targeted question update")
        if not isinstance(receipt_audit, dict) or receipt_audit.get("source_evidence") != _source_evidence(paper):
            errors.append("publication/version evidence changed or was not inspected; prepare a targeted source update")
        if errors:
            failures.append({"identity": item.get("identity"), "read_path": str(read_path), "errors": errors})
            continue
        candidates.append((item, title, read_path, receipt_path, text, receipt))
        validated_texts.append((clean(item.get("identity")), text))
    duplicate_failures = _exact_duplicate_section_failures(validated_texts)
    if duplicate_failures:
        bad = set(duplicate_failures)
        candidates = [candidate for candidate in candidates if clean(candidate[0].get("identity")) not in bad]
        for identity, errors in duplicate_failures.items():
            item = next((candidate for candidate in items if clean(candidate.get("identity")) == identity), {})
            failures.append({"identity": identity, "read_path": str(_paper_dir(directory, item) / "read.md"), "errors": errors})
    for item, title, read_path, receipt_path, text, receipt in candidates:
        cache_dir = _read_cache(item)
        if persist:
            cache_dir = safe_write_target(cache_dir)
            cache_dir.mkdir(parents=True, exist_ok=True)
            write_text(cache_dir / "read.md", text)
            fingerprints = _fingerprints(item)
            write_json(cache_dir / "manifest.json", {"schema_version": 1, "read_contract_version": READ_CONTRACT_VERSION, "identity": item.get("identity"), **fingerprints, "research_context": research_context, "source_evidence": _source_evidence(item.get("paper") or {}), "validated_at": now_iso()})
            write_json(cache_dir / "read_receipt.json", receipt)
        validated.append({"identity": item.get("identity"), "title": title, "full_text_path": item.get("text_path"), "read_path": str(read_path), "receipt_path": str(receipt_path), "cache_path": str(cache_dir / "read.md")})
    status = "complete" if len(validated) == len(items) and items else "blocked"
    payload = {"schema_version": 1, "read_contract_version": READ_CONTRACT_VERSION, "status": status, "validation_scope": "artifact format, identity and file integrity; reading coverage is self-reported", "scientific_claims_verified": False, "required_count": len(items), "validated_count": len(validated), "failed_count": len(failures), "items": validated, "failures": failures, "fulltext_results_fingerprint": stable_hash(read_json(directory / "full_text_results.json", {})), "generated_at": now_iso()}
    payload["reading_fingerprint"] = stable_hash({clean(item.get("identity")): receipt for item, _, _, _, _, receipt in candidates})
    if not persist:
        return payload
    write_json(directory / "read_artifacts.json", payload)
    if status == "complete":
        write_text(directory / "read.md", _aggregate(validated))
        update_run(directory, stage="single_paper_reads_ready", status="active", counts={"full_text_ready": len(items), "single_paper_reads": len(validated), "read_failures": 0})
    else:
        update_run(directory, stage="single_paper_reads_blocked", status="blocked", counts={"full_text_ready": len(items), "single_paper_reads": len(validated), "read_failures": len(failures)})
    return payload
