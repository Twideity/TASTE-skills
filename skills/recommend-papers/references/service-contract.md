# Normal recommendation service contract

## Contents

- [Boundaries](#boundaries)
- [Start or resume a run](#start-or-resume-a-run)
- [Plan](#plan)
- [Metadata](#metadata)
- [Metadata scoring and shortlist](#metadata-scoring-and-shortlist)
- [Full text](#full-text)
- [Reading](#reading)
- [Final ranking and completion](#final-ranking-and-completion)
- [Evidence discipline](#evidence-discipline)

## Boundaries

Use the backend only for normal paper discovery, metadata acquisition, shortlisting, full-text acquisition, reading, ranking, and run completion. The backend owns network behavior, channel parsing, validation, caching, and resumable state. Codex owns the research plan, title-and-abstract scores, evidence cards, synthesis, and the user-facing answer.

Resolve `SERVICE` as `scripts/paper_service.py` relative to the installed `SKILL.md`. Resolve the command prefix once from `installation.json` in the skill work directory: `%LOCALAPPDATA%/TASTE/recommend-papers` on Windows, `~/Library/Application Support/TASTE/recommend-papers` on macOS, or `${XDG_DATA_HOME:-$HOME/.local/share}/taste/recommend-papers` on other systems. Use its exact `python` path, which belongs to the installer-created `taste` environment or its first available sequential suffix. The entry point performs the same handoff when invoked with another Python. Keep the prefix fixed, and use only backend-returned paths below this work directory. Do not guess or create an environment, install dependencies, migrate caches, or write inside the skill during a run. If the recorded runtime is missing or incomplete, tell the user to rerun the repository root `install.py` and stop. Start with:

```text
<python-prefix> <service> doctor
```

Continue only when the receipt reports `status: ok`, `python_version_supported: true`, and `standalone: true`. If it fails, report the diagnostic and stop.

Use only paths returned by the backend. Write only the current run's `plan.json`, metadata score input, three-Codex fallback results when selected, evidence cards, and recommendation synthesis. Do not write inside the skill or another Git repository.

## Start or resume a run

Create a run with:

```text
<python-prefix> <service> init-run [--mode MODE] [--question QUESTION] [--parent-run-dir COMPLETED_RUN]
```

Use `inspect --run-dir <run-dir>` to inspect an existing run. It returns `status: stale` with a non-success exit when current channel validators reject any conference cache or arXiv/bioRxiv partition. Continue only an active same-scope run whose `reuse_audit.reusable` is true and whose source receipts satisfy the current channel contracts. Never resume a `blocked`, `error`, or `temporarily_unresolved` run as a metadata source; create a new run and reacquire metadata when the audit is stale or a receipt lacks current channel-specific selection/exhaustion evidence. A `blocked` state produced by `validate-reads` is not metadata reuse and may receive exactly the one same-run repair defined under Reading. Use `--parent-run-dir` only for a completed run when a materially different question, corpus, date range, or ranking objective needs a child run.

The normal workflow uses these artifacts:

```text
run.json
continuation.json
plan.json
source_receipts/*.json
metadata.json
metadata_scores.raw.json
metadata_scores.json
shortlist.json
full_text_results.json
reading_mode.json
reading_queue.json, claude_read_results.json, papers/<index>/read.md, papers/<index>/read_receipt.json, read_artifacts.json, and read.md (external-Claude branch)
codex_fast_batches.json, codex_fast_batch_<1..3>.json, and codex_fast_batch_<1..3>_results.json (three-Codex branch)
evidence_cards.jsonl
evidence_cards.validated.json
final_ranking.json
recommendations.md
```

## Plan

Write `<run-dir>/plan.json` with:

- `request_scope.user_specified_time`, `request_scope.user_specified_channels`, and concrete ISO `request_scope.as_of_date`;
- `workflow.mode`, `workflow.research_question`, `workflow.rationale`, `workflow.stop_after`, and `workflow.reading_preference`;
- optional positive `workflow.shortlist_target` and `workflow.final_target`;
- `channel_decisions`, each with `channel`, `decision` (`include` or `exclude`), and `reason`; every selected source must have a matching registered include decision, and every registered include decision must have a source;
- a non-empty `sources` array;
- `cache_policy` (`reuse`, `refresh`, or `only`) and optional `metadata_cache_max_age_days`.

Valid modes are `comprehensive`, `focused`, `incremental`, and `metadata_only`. Valid endpoints are `metadata`, `shortlist`, `fulltext`, `reading`, and `recommendation`. Valid reading preferences are `auto`, `external_claude`, and `codex_fast`. A non-comprehensive plan requires a concrete research question and rationale.

Use registered source shapes:

```json
{"type":"venue","venue_id":"cvpr","years":[2025],"complete_catalog":true}
{"type":"arxiv","start_date":"2025-01-01","end_date":"2025-06-30","categories":["cs.AI","cs.LG"]}
{"type":"biorxiv","start_date":"2025-01-01","end_date":"2025-06-30"}
```

Select conference IDs with `catalog [--query QUERY]`. A venue source requires exactly one year and `complete_catalog: true`; set `latest_usable_year: true` when the plan intentionally requests the channel's latest usable edition. Do not add limits, samples, topic queries, category filters, or track filters to venue acquisition. arXiv and bioRxiv require concrete inclusive dates and forbid result limits.

When a comprehensive request specifies neither time nor channels, include the latest usable complete NeurIPS, ICLR, and ICML editions, one arXiv source covering the trailing six calendar months, and one to three justified topic-adaptive channels. Use the same six-month dates for adaptive non-conference sources. Otherwise use the narrower scope justified by the request.

If the user explicitly disables Claude, set `reading_preference: codex_fast`, `user_disabled_claude: true`, and `reading_preference_scope` to `conversation` or `current_turn`. Use `conversation_reading_preference_locked: true` for a conversation-scoped choice. Use `claude_unavailable: true` only for known operational unavailability.

## Metadata

Run:

```text
<python-prefix> <service> metadata --plan <run-dir>/plan.json --run-dir <run-dir>
```

Wait for the command's final exit and receipt. Inspect every selected source receipt. Require `status: complete`, complete abstracts and channel-declared fields, structured catalog or pagination exhaustion, requested/effective-year binding for conferences, and no unresolved transient failure. Retain a rare official record without an abstract only when the owning channel records structured exact-identity proof that both its official detail and full text publish none; this is not a transient or partial cache. Do not continue from partial coverage.

Treat the normalized plan as frozen after metadata acquisition. If its scope or ranking objective changes, create a child run or rerun metadata with a new run instead of editing downstream artifacts against a stale plan.

The backend may reuse as a completed source only a current-schema metadata cache that passes the same current channel validation. While acquisition is incomplete, it may retain identity-bound partial pages or paper checkpoints and later fetch only their missing fields; these checkpoints never count as completed source coverage, and a complete cache hit does not run supplementation. Older, malformed, or mismatched cache/checkpoint formats are misses and normal commands never upgrade or rewrite them. `reuse` permits valid fresh cache reuse and resumable supplementation, `refresh` fetches selected sources again while retaining valid checkpoints, and `only` forbids network access and therefore requires a complete validated cache.

## Metadata scoring and shortlist

Score every identity in `metadata.json` using `scoring-rubric.md`. Write `<run-dir>/metadata_scores.raw.json` with this shape:

```json
{
  "scores": [{
    "identity": "doi:10.x/example",
    "metadata_score": 87,
    "components": {
      "topic_fit": 45,
      "transferability_potential": 26,
      "abstract_specificity": 16
    },
    "reason": "...",
    "uncertainty": "..."
  }]
}
```

Then run:

```text
<python-prefix> <service> shortlist --run-dir <run-dir> --scores <run-dir>/metadata_scores.raw.json [--target N]
```

The backend requires complete identity coverage and correct component arithmetic, then deterministically selects the requested count.

## Full text

Run:

```text
<python-prefix> <service> fulltext --run-dir <run-dir> [--workers N]
```

The backend first tries the owning channel's official locators, then only the fallback routes explicitly declared by that channel. Shared minimum-length/title/author checks are a baseline; HTML/XML additionally requires TASTE's paper-body signal, while a channel-validated PDF need not contain conventional section headings. The owning channel separately validates its channel-namespaced official candidate kind, host/path, available stable locators, versions, and structured fallback evidence before publishing a channel-namespaced cache entry. Reuse only current-schema entries that pass the same body, identity, path, and hash contracts; treat every older, malformed, or mismatched entry as a cache miss and never rewrite it during a normal command. Treat cooldown, challenge, and rate-limit outcomes as temporary gaps rather than permanent absence. PDF is preferred but not guaranteed to exist publicly. Use only items with `full_text_available: true` for reading and final evidence, and report every remaining gap.

## Reading

Use exactly one branch for all successfully acquired full texts.

### Default external-Claude branch

Run:

```text
<python-prefix> <service> prepare-reads --run-dir <run-dir>
<python-prefix> <service> claude-reads --run-dir <run-dir> --workers 16
<python-prefix> <service> validate-reads --run-dir <run-dir>
```

The backend creates one self-contained prompt and one fresh read-only Claude process per paper. The process may read only that paper's run/cache directories and returns structured output; the backend writes the two fixed run artifacts, rebinds deterministic paths and hashes, validates them against the exact full text, and reuses only fingerprint-matching reads. The per-paper timeout defaults to 360 seconds. Normal Codex calls must omit `--timeout`; do not pass a lower value unless the user explicitly requests it. If validation fails, run `claude-reads --only-failed` once in the same run and validate again, even though the first validation marked the run `blocked`. Report any remaining failures and do not start a second repair.

### Three-Codex fallback

Use this branch only when the user explicitly disabled Claude, the plan records known Claude unavailability, or `claude-reads` returned `status: claude_unavailable`. Run `prepare-fast-read-batches --run-dir <run-dir>`, then start exactly three Codex subagents, one per returned manifest.

Each subagent must read every assigned `full_text_path` completely and write exactly one JSON array to its manifest's `result_path`. Include one object per assigned paper:

```json
{
  "identity": "doi:10.x/example",
  "batch_id": 1,
  "title": "Exact paper title",
  "full_text_path": "/exact/acquired/full_text.txt",
  "summary": "...",
  "decisive_evidence": ["..."],
  "limitations": ["..."],
  "borrowable_elements": ["..."],
  "confidence": "high",
  "match_score": 9.2,
  "transferability_score": 8.7,
  "final_score": 17.9
}
```

Merge all three complete arrays into the evidence-card JSONL input. Do not create or emulate per-paper Claude artifacts in this branch.

## Final ranking and completion

Write one evidence-card JSON object per line for every successfully acquired full text. Use the fields shown above. In the external-Claude branch replace `batch_id` with the exact validated `read_path`. Ground every scientific statement in the exact acquired text or validated read, and make `final_score` equal `match_score + transferability_score`.

Run:

```text
<python-prefix> <service> finalize --run-dir <run-dir> --evidence-cards <evidence_cards.jsonl> [--target N]
```

Use `final_ranking.json` to write `<run-dir>/recommendations.md`. Include the selected scope, channel/date coverage, reading mode, full-text and reading gaps, recommendation shortfall, ranked recommendations, decisive evidence, limitations, reusable ideas, and cross-paper synthesis. Then run:

```text
<python-prefix> <service> complete --run-dir <run-dir> --recommendations <run-dir>/recommendations.md
```

For an intentional intermediate endpoint, run `finish-stage --run-dir <run-dir> --stage <metadata|shortlist|fulltext|reading>` after its required artifact is complete.

## Evidence discipline

Treat metadata scoring as triage, not proof of methods or results. Preserve paper identity across fallbacks, distinguish authors' reported evidence from Codex inference, and record retraction, supersession, uncertainty, and missing evidence. Never claim completion while the run is active or a selected source lacks its completion proof. Never upload, push, or export artifacts unless the user separately asks.
