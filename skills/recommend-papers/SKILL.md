---
name: recommend-papers
description: Find, acquire, read, compare, and recommend scholarly papers across one-shot or multi-turn research. Use when the user explicitly invokes $recommend-papers or when Codex needs real literature evidence to answer discovery, follow-up, related-work, method, experiment, trend, evidence-mapping, or comparison questions. Supports comprehensive, focused, incremental, metadata-only, and custom-stage workflows with reusable metadata/full-text/read caches and per-turn settings.
---

# Recommend papers

Keep research scoping, metadata scoring, final comparison, and synthesis in the controlling Codex. Use the bundled backend for deterministic crawling, normalization, identity checks, caching, artifact validation, and run state. Use external Claude processes for default per-paper reading; use Codex subagents only for the explicit fallback below.

## Load the contracts

Read only the references needed for the current stage:

- Read `references/service-contract.md` before backend commands. It defines runtime resolution, plans, storage, cache publication, full-text validation, reading artifacts, and command contracts.
- Read `references/channel-contracts.md` before selecting or acquiring channels.
- Read `references/research-modes.md` for focused, incremental, metadata-only, follow-up, or partial-stage work.
- Read `references/scoring-rubric.md` before metadata scoring or final ranking.
- Apply `references/defaults.json` only to fields the user and conversation did not specify.

## Runtime and safety

Resolve `SERVICE` from this installed file's directory as `scripts/paper_service.py`; never search the workspace for another copy. Select one Python 3.10+ command prefix for the run, prefer the installer-managed environment, and keep it fixed. Run `doctor`; install missing requirements only into a user-writable isolated environment and rerun `doctor`.

Keep runtime writes outside the skill and every Git repository. Use the XDG state/cache roots or the absolute documented overrides. Never print OpenReview credentials.

Do not run `migrate-metadata-cache` during ordinary research. It is an explicit, global maintenance command for legacy layouts, not a prerequisite for `metadata`. Run it only when the user asks for migration, or when `doctor` reports layout drift that blocks the requested work and the user explicitly approves its global scope. Migration must quarantine unaccepted artifacts with an audit; it must never delete them. A normal run may read, validate, fetch, and replace only the channels named in its plan.

## Scope and plan

Apply settings in this order: explicit current request, established conversation settings, reusable parent scope, then defaults. Do not turn defaults into minimums.

Choose `comprehensive`, `focused`, `incremental`, or `metadata_only`, and stop at the smallest sufficient stage: `metadata`, `shortlist`, `fulltext`, `reading`, or `recommendation`. Reuse validated evidence for the same scope. Create a child run only when the question, corpus, date range, or ranking objective materially changes.

Write only `<run_dir>/plan.json`. Include:

- `request_scope.user_specified_time`, `user_specified_channels`, and concrete `as_of_date`;
- `workflow.mode`, `research_question`, `rationale`, `stop_after`, and `reading_preference`;
- `channel_decisions` for channels actually considered;
- concrete sources, dates/years, cache policy, and any explicit targets.

When the user specifies neither time nor channels in comprehensive mode, use the latest usable complete NeurIPS, ICLR, and ICML editions, trailing-six-calendar-month arXiv, and one to three justified topic-adaptive channels. Otherwise honor the narrower explicit or evidence-driven scope. For every selected conference, acquire one complete edition with real abstracts before topical filtering; never use a limit, sample, or title-only corpus as formal metadata. For arXiv and bioRxiv, use concrete inclusive dates and exhaustive registered-channel pagination without task-keyword or result-limit narrowing.

Treat an explicit no-Claude choice as conversation state unless the user limits it to one turn. Record `reading_preference: codex_fast`, `user_disabled_claude: true`, its scope, and the conversation lock in every later plan until the user explicitly re-enables Claude.

## Workflow

1. Run `doctor`. Inspect reusable run/cache evidence and choose the mode and endpoint.
2. Run `init-run`, optionally with a completed parent, mode, and question. Use `catalog` for registered conference choices.
3. Write and review the plan, then run `metadata`. If the command yields a live session, wait on that same process until its final receipt.
4. Inspect every source receipt. Require complete coverage and the channel-specific exhaustion proof; treat transient failures as unresolved, never as absence. Do not continue past weak coverage.
5. For a metadata endpoint, run `finish-stage --stage metadata`. Otherwise score every metadata identity using only title and abstract, run `shortlist`, and finish there if requested.
6. When stronger evidence is needed, run `fulltext` for every shortlisted paper. Treat cooldown/challenge results as temporary. Finish at `fulltext` when requested.
7. Select the reading branch from the whole conversation before dispatch:
   - Default: run `prepare-reads`, `claude-reads --workers 16`, and `validate-reads`. Give each paper one fresh external Claude process through the bounded pool. Retry failed validations once with `--only-failed`; report remaining failures.
   - Proven Claude unavailable or explicitly disabled: run `prepare-fast-read-batches`, start exactly three Codex subagents for the three manifests, and merge their complete batch evidence. Do not run or emulate the per-paper Claude artifact path.
8. Finish at `reading` when requested. For recommendations, create one evidence card per acquired paper, reread close calls, run `finalize`, write the cross-paper synthesis, and run `complete`.

## Evidence discipline

Treat metadata relevance as triage, not scientific proof. Acquire full text before making method, experiment, limitation, or comparison claims not supported by abstracts. Preserve exact paper identity across every fallback, separate reported evidence from Codex inference, and record retraction, supersession, uncertainty, and missing evidence.

Never claim success while the run is active or any selected source lacks its completion proof. Report the chosen reading mode, channel/date coverage, full-text gaps, read/scored counts, and recommendation shortfall. Never upload, push, or export unless the user separately requests it.
