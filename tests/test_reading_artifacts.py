from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "skills" / "recommend-papers" / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from recommend_service import claude_reads, reading_artifacts, storage  # noqa: E402


def _read_markdown(title: str) -> str:
    return f"""# {title}

- **来源：** arXiv 2026
- **论文链接：** URL：[论文页面](<https://example.com/paper>)；PDF：[PDF](<https://example.com/paper.pdf>)

## 摘要

该方法能够有效解决问题。

## 动机与核心创新

动机：现有方案存在不足。

核心创新：提出新的训练机制。

## 方法

使用目标函数 $L=x$ 完成优化，并说明公式表示训练目标。

## 实验结果

实验显示性能提升。

## 优缺点总结

优点是有效，局限是规模较小。
"""


class ReadingArtifactContractTests(unittest.TestCase):
    def test_experimental_paper_does_not_need_an_invented_formula(self) -> None:
        title = "Experimental Protein Design"
        report = _read_markdown(title).replace("使用目标函数 $L=x$ 完成优化，并说明公式表示训练目标。", "通过实验对照测量蛋白结合能力，并记录筛选总数与成功比例。")
        self.assertEqual(reading_artifacts.validate_read(report, title, {"abstract": "The proposed method solves the problem effectively."}), [])

    def test_reader_rejects_empty_or_incomplete_structured_success(self) -> None:
        for value in ({"read_markdown": "", "receipt": {"status": "complete"}}, {"read_markdown": "Some text", "receipt": {"status": "incomplete"}}):
            with self.assertRaises(ValueError):
                claude_reads._reader_output(json.dumps({"structured_output": value}))

    def test_reader_stages_exact_text_and_correct_character_count(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            paper_dir = root / "paper"
            paper_dir.mkdir()
            source = root / "cache" / "long-original-path.txt"
            source.parent.mkdir()
            text = "Protein paper.\n正文证据。\n"
            source.write_text(text, encoding="utf-8")
            item = {"identity": "paper", "paper_id": "paper", "title": "Test", "source": "Science", "full_text_path": str(source), "full_text_chars": len(text) - 1, "read_path": str(paper_dir / "read.md"), "receipt_path": str(paper_dir / "read_receipt.json"), "prompt_path": str(paper_dir / "read_prompt.md")}

            def run(command, **kwargs):
                self.assertEqual((paper_dir / "source.txt").read_text(encoding="utf-8"), text)
                self.assertIn(f"输入文本共 {len(text)} 字符", kwargs["input"])
                self.assertIn("file_path 始终使用 `source.txt`", kwargs["input"])
                rules = command[command.index("--allowedTools") + 1]
                self.assertIn(f"Read(/{paper_dir}/**)", rules)
                self.assertNotIn("bypassPermissions", command)
                return type("Result", (), {"returncode": 0, "stderr": "", "stdout": json.dumps({"structured_output": {"read_markdown": "A nonempty result", "receipt": {"status": "complete"}}})})()

            with patch.object(storage, "WORK_ROOT", root), patch.object(claude_reads.subprocess, "run", side_effect=run):
                result = claude_reads._run_one("claude", item, 360, "")
            self.assertEqual(result["status"], "complete")

    def test_section_length_limits_do_not_reject_otherwise_valid_read(self) -> None:
        title = "A Test Paper"
        errors = reading_artifacts.validate_read(
            _read_markdown(title),
            title,
            {"abstract": "The proposed method solves the problem effectively."},
        )

        self.assertEqual(errors, [])

    def test_prompt_preserves_exact_abstract_and_question_specific_context(self) -> None:
        source_abstract = "Exact metadata abstract, including 3.14 and every stated limitation."
        item = {
            "paper_id": "arxiv_id:1234.56789",
            "title": "A Test Paper",
            "source": "arXiv",
            "published": "2026-08-04",
            "paper_url": "https://example.com/paper",
            "pdf_url": "https://example.com/paper.pdf",
            "full_text_path": "/tmp/full_text.txt",
            "local_pdf_path": "/tmp/paper.pdf",
            "prompt_path": "/tmp/read_prompt.md",
            "read_path": "/tmp/read.md",
            "receipt_path": "/tmp/read_receipt.json",
            "full_text_chars": 1000,
            "source_abstract": source_abstract,
            "research_context": {"research_question": "Which methods work on unseen proteins?",
                                 "subquestions": ["What is the full compute cost?"],
                                 "output_audience": "general researchers"},
        }

        prompt = reading_artifacts._deep_read_prompt(item)

        self.assertIn(source_abstract, prompt)
        self.assertIn("Which methods work on unseen proteins?", prompt)
        self.assertIn("What is the full compute cost?", prompt)
        self.assertIn("general researchers", prompt)
        self.assertNotIn("20–150 个中文字符", prompt)
        self.assertNotIn("abstract_sentence_map", prompt)
        self.assertNotIn("source_sha256", prompt)
        self.assertNotIn("source_abstract_sha256", prompt)
        self.assertNotIn("full_text_sha256", prompt)

    def test_reader_schema_requires_only_one_abstract_translation(self) -> None:
        receipt_schema = claude_reads._READER_OUTPUT_SCHEMA["properties"]["receipt"]

        self.assertNotIn("abstract_sentence_map", receipt_schema["properties"])
        self.assertNotIn("abstract_sentence_map", receipt_schema["required"])

    def test_backend_binds_hashes_and_validates_without_sentence_map(self) -> None:
        title = "A Test Paper"
        source_abstract = "The proposed method solves the problem effectively."
        read_markdown = _read_markdown(title)
        full_text = "Complete paper body with methods and experiments."

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            read_path = root / "papers" / "0001" / "read.md"
            receipt_path = root / "papers" / "0001" / "read_receipt.json"
            full_text_path = root / "cache" / "full_text.txt"
            read_path.parent.mkdir(parents=True)
            full_text_path.parent.mkdir(parents=True)
            read_path.write_text(read_markdown, encoding="utf-8")
            full_text_path.write_text(full_text, encoding="utf-8")
            item = {
                "identity": "arxiv_id:1234.56789",
                "title": title,
                "text_path": str(full_text_path),
                "pdf_path": "",
                "paper": {
                    "title": title,
                    "abstract": source_abstract,
                    "venue": "arXiv",
                    "published": "2026-08-04",
                    "url": "https://example.com/paper",
                    "pdf_url": "https://example.com/paper.pdf",
                },
            }
            raw_receipt = {
                "status": "complete",
                "paper_id": item["identity"],
                "title": title,
                "source": "arXiv",
                "subagent_deep_read": True,
                "article_markdown_path": str(read_path),
                "abstract_sentence_map": [
                    {
                        "source_sha256": "legacy-model-generated-value",
                        "translation_zh": "旧的第二份摘要不应继续保留。",
                    }
                ],
                "deep_read_audit": {
                    "mode": "dedicated_claude_subagent",
                    "subagent_used": True,
                    "status": "complete",
                    "text_path": str(full_text_path),
                    "evidence_chars": len(full_text),
                    "article_markdown_path": str(read_path),
                    "article_markdown_written": True,
                },
            }

            with patch.object(storage, "WORK_ROOT", root):
                storage.write_json(receipt_path, raw_receipt)
                normalized_text, normalized_receipt = reading_artifacts._normalize_read_artifacts(
                    read_path, receipt_path, item
                )

            audit = normalized_receipt["deep_read_audit"]
            self.assertEqual(audit["full_text_sha256"], hashlib.sha256(full_text.encode()).hexdigest())
            self.assertEqual(audit["source_abstract_sha256"], hashlib.sha256(source_abstract.encode()).hexdigest())
            self.assertEqual(audit["read_sha256"], hashlib.sha256(normalized_text.encode()).hexdigest())
            self.assertNotIn("abstract_sentence_map", normalized_receipt)
            self.assertEqual(
                reading_artifacts._validate_receipt(
                    normalized_receipt, item, read_path, full_text
                ),
                [],
            )

    def test_source_abstract_prefers_metadata_english_abstract(self) -> None:
        paper = {
            "abstract_en": "Exact English metadata abstract.",
            "abstract": "Fallback abstract.",
            "metadata": {"abstract_en": "Nested fallback."},
        }

        self.assertEqual(
            reading_artifacts._source_abstract(paper),
            "Exact English metadata abstract.",
        )

    def test_fixed_abstract_zh_prefers_top_level_then_nested_metadata(self) -> None:
        self.assertEqual(
            reading_artifacts._fixed_abstract_zh({
                "abstract_zh": "顶层中文摘要。",
                "metadata": {"abstract_zh": "嵌套中文摘要。"},
            }),
            "顶层中文摘要。",
        )
        self.assertEqual(
            reading_artifacts._fixed_abstract_zh({
                "metadata": {"abstract_zh": "嵌套中文摘要。"},
            }),
            "嵌套中文摘要。",
        )

    def test_prompt_uses_metadata_abstract_zh_verbatim_when_available(self) -> None:
        fixed_abstract_zh = "这是元数据已经提供的中文摘要，必须原样使用。"
        item = {
            "paper_id": "arxiv_id:1234.56789",
            "title": "A Test Paper",
            "source": "arXiv",
            "full_text_path": "/tmp/full_text.txt",
            "prompt_path": "/tmp/read_prompt.md",
            "read_path": "/tmp/read.md",
            "receipt_path": "/tmp/read_receipt.json",
            "full_text_chars": 1000,
            "source_abstract": "The English metadata abstract.",
            "fixed_abstract_zh": fixed_abstract_zh,
        }

        prompt = reading_artifacts._deep_read_prompt(item)

        self.assertIn(fixed_abstract_zh, prompt)
        self.assertIn("原样写入", prompt)
        self.assertNotIn("把上面提供的 source_abstract 完整翻译", prompt)

    def test_fixed_abstract_zh_does_not_require_an_english_abstract(self) -> None:
        title = "A Chinese Metadata Paper"
        fixed_abstract_zh = "元数据直接提供的中文摘要。"
        read_markdown = _read_markdown(title).replace(
            "该方法能够有效解决问题。", fixed_abstract_zh
        )
        full_text = "Complete paper body."

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            read_path = root / "papers" / "0001" / "read.md"
            receipt_path = root / "papers" / "0001" / "read_receipt.json"
            full_text_path = root / "full_text.txt"
            read_path.parent.mkdir(parents=True)
            read_path.write_text(read_markdown, encoding="utf-8")
            full_text_path.write_text(full_text, encoding="utf-8")
            item = {
                "identity": "local:chinese-metadata",
                "text_path": str(full_text_path),
                "pdf_path": "",
                "paper": {
                    "title": title,
                    "metadata": {"abstract_zh": fixed_abstract_zh},
                    "venue": "Local",
                },
            }
            receipt = {
                "status": "complete",
                "paper_id": item["identity"],
                "title": title,
                "source": "Local",
                "subagent_deep_read": True,
                "article_markdown_path": str(read_path),
                "deep_read_audit": {
                    "mode": "dedicated_claude_subagent",
                    "subagent_used": True,
                    "status": "complete",
                    "text_path": str(full_text_path),
                    "evidence_chars": len(full_text),
                    "article_markdown_path": str(read_path),
                    "article_markdown_written": True,
                },
            }

            with patch.object(storage, "WORK_ROOT", root):
                storage.write_json(receipt_path, receipt)
                _, normalized_receipt = reading_artifacts._normalize_read_artifacts(
                    read_path, receipt_path, item
                )

            self.assertEqual(
                reading_artifacts._validate_receipt(
                    normalized_receipt, item, read_path, full_text
                ),
                [],
            )

    def test_read_cache_fingerprint_changes_with_metadata_abstract(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            full_text_path = Path(temporary) / "full_text.txt"
            full_text_path.write_text("The same full paper body.", encoding="utf-8")
            base = {
                "text_path": str(full_text_path),
                "pdf_path": "",
                "paper": {"abstract": "First metadata abstract."},
            }
            changed = {
                **base,
                "paper": {"abstract": "Revised metadata abstract."},
            }

            first = reading_artifacts._fingerprints(base)
            revised = reading_artifacts._fingerprints(changed)

            self.assertIn("source_abstract_sha256", first)
            self.assertIn("source_abstract_sha256", revised)
            self.assertNotEqual(first["source_abstract_sha256"], revised["source_abstract_sha256"])
            self.assertNotEqual(first["content_revision"], revised["content_revision"])

    def test_read_cache_fingerprint_changes_with_fixed_abstract_zh(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            full_text_path = Path(temporary) / "full_text.txt"
            full_text_path.write_text("The same full paper body.", encoding="utf-8")
            base = {
                "text_path": str(full_text_path),
                "pdf_path": "",
                "paper": {
                    "abstract": "The same English abstract.",
                    "metadata": {"abstract_zh": "第一版中文摘要。"},
                },
            }
            changed = {
                **base,
                "paper": {
                    "abstract": "The same English abstract.",
                    "metadata": {"abstract_zh": "修订后的中文摘要。"},
                },
            }

            first = reading_artifacts._fingerprints(base)
            revised = reading_artifacts._fingerprints(changed)

            self.assertNotEqual(first["fixed_abstract_zh_sha256"], revised["fixed_abstract_zh_sha256"])
            self.assertNotEqual(first["content_revision"], revised["content_revision"])


if __name__ == "__main__":
    unittest.main()
