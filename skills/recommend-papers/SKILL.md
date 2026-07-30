---
name: recommend-papers
description: Find, acquire, read, compare, and recommend scholarly papers across one-shot or multi-turn research. Use when the user explicitly invokes $recommend-papers or when Codex needs real literature evidence to answer discovery, follow-up, related-work, method, experiment, trend, evidence-mapping, or comparison questions. Supports comprehensive, focused, incremental, metadata-only, and custom-stage workflows with reusable metadata/full-text/read caches and per-turn settings.
---

# Recommend papers

Keep research scoping, metadata scoring, final comparison, and synthesis in the controlling Codex. Use the bundled backend for crawling, normalization, identity checks, caching, artifact validation, and run state. Use external Claude processes for default per-paper reading; use Codex subagents only for the explicit fallback below.

## Load the contracts

Read only the references needed for the current stage:

- Read `references/service-contract.md` before backend commands. It defines plans, normal workflow commands, artifacts, reading branches, and completion rules.
- Read `references/channel-contracts.md` before selecting or acquiring channels.
- Read `references/research-modes.md` before choosing a mode, reusing evidence, or selecting an endpoint.
- Read `references/scoring-rubric.md` before metadata scoring or final ranking.
- Apply `references/defaults.json` only to fields the user and conversation did not specify.

## Runtime and safety

Resolve `SERVICE` from this installed file's directory as `scripts/paper_service.py`; never search the workspace for another copy. Use only the interpreter recorded in the skill work directory's `installation.json`. The work directory is `%LOCALAPPDATA%\TASTE\recommend-papers` on Windows, `~/Library/Application Support/TASTE/recommend-papers` on macOS, and `${XDG_DATA_HOME:-$HOME/.local/share}/taste/recommend-papers` on other systems. The installer records its `taste`, `taste1`, or later sequential environment there; the service deterministically hands off to that exact interpreter. Keep it fixed for the run. All runtime configuration, caches, intermediate state, and run artifacts must remain below this work directory. Never guess or create an environment, install dependencies, migrate caches, or write inside the skill during normal use; if the recorded runtime is missing or incomplete, stop and instruct the user to rerun the repository root `install.py`.

Write only the current run artifacts required by `service-contract.md`; do not edit the skill or unrelated files.

## Scope and plan

Apply the precedence, mode, reuse, and conversation-state rules in `research-modes.md`. Use `defaults.json` only for unspecified settings, select sources under `channel-contracts.md`, and write `<run_dir>/plan.json` exactly as required by `service-contract.md`.

## Workflow

1. Run `doctor`; stop and report its diagnostic unless it returns `status: ok`. Inspect any known reusable run evidence and choose the mode and endpoint.
2. When backend work is needed and no same-scope active run exists, run `init-run`, optionally with a completed parent, mode, and question. Use `catalog` for registered conference choices. A `blocked`, `error`, or `temporarily_unresolved` run is not an active run and must not be resumed as if it were one.
3. For a new run, write and review the plan, then run `metadata`; for a same-scope active run, continue from its first incomplete stage only when `inspect` reports `reuse_audit.reusable: true` and its source receipts still satisfy the current channel contracts. If the audit is stale or a receipt lacks a required current selection/exhaustion field, create a new run and reacquire metadata. If a command yields a live session, wait on that same process until its final receipt.
4. Inspect every source receipt. Require complete coverage and the channel-specific exhaustion proof; treat transient failures as unresolved, never as absence. Do not continue past weak coverage.
5. For a metadata endpoint, run `finish-stage --stage metadata`. Otherwise score every metadata identity using only title and abstract, run `shortlist`, and finish there if requested.
6. When stronger evidence is needed, run `fulltext` for every shortlisted paper. Treat cooldown/challenge results as temporary. Finish at `fulltext` when requested.
7. Select the reading branch from the whole conversation before dispatch:
   - Default: run `prepare-reads`, `claude-reads --workers 16`, and `validate-reads`. Give each paper one fresh external Claude process through the bounded pool. Retry failed validations once with `--only-failed`; report remaining failures.
   - Proven Claude unavailable or explicitly disabled: run `prepare-fast-read-batches`, start exactly three Codex subagents for the three manifests, and merge their complete batch evidence. Do not run or emulate the per-paper Claude artifact path.
8. Finish at `reading` when requested. For recommendations, create one evidence card per successfully acquired full text, reread close calls, run `finalize`, write the cross-paper synthesis, and run `complete`.

## Evidence discipline

Treat metadata relevance as triage, not scientific proof. Acquire full text before making method, experiment, limitation, or comparison claims not supported by abstracts. Preserve exact paper identity across every fallback, separate reported evidence from Codex inference, and record retraction, supersession, uncertainty, and missing evidence.

Never claim success while the run is active or any selected source lacks its completion proof. Report the chosen reading mode, channel/date coverage, full-text gaps, read/scored counts, and recommendation shortfall. Never upload, push, or export unless the user separately requests it.
