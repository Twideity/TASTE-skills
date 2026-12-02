# Managed recommendation runs

Use a managed run when you want a reproducible inventory, acquisition results or reusable reading notes. For ordinary searches and direct reading, see the [research commands](research-modes.md).

## Start or resume a run

Run the commands below through the installed `scripts/paper_service.py`, for example `python3 <skill-dir>/scripts/paper_service.py init-run`. The entry point selects the interpreter recorded by the installer. Use `doctor` to diagnose the runtime and `doctor --check-claude` for optional reader authentication. If the managed runtime is missing, run the `setup_command` printed in the error. It invokes the `install.py` included in the skill folder.

- `init-run [--mode MODE] [--question QUESTION] [--parent-run-dir COMPLETED_RUN]` returns the run directory. Keep managed inputs and outputs there. A completed run is immutable and can be the parent of a new run.
- `runs --query TERM --limit 10` finds existing runs. `runs --read-paper ID` finds completed readings by identity or DOI.
- `inspect --run-dir RUN` reports stage, files and metadata reuse. `not_acquired` means acquisition can start. Resume the same scope when the plan still matches and `reuse_audit.reusable` is true. With `usable_with_gaps`, continue from the verified sources and disclose the gaps. Reacquire stale metadata. For evidence outside the frozen plan, read the original directly or start a separate run.

## Plan

Write `RUN/plan.json`. This example selects one complete conference edition.

```json
{
  "request_scope": {"user_specified_time": true, "user_specified_channels": true, "as_of_date": "2025-12-31"},
  "workflow": {"mode": "focused", "research_question": "Which CVPR 2025 studies evaluate retrieval on unseen domains?", "rationale": "The question concerns this edition.", "stop_after": "reading"},
  "channel_decisions": [{"channel": "cvpr", "decision": "include", "reason": "Requested edition"}],
  "sources": [{"type": "venue", "venue_id": "cvpr", "years": [2025], "complete_catalog": true}]
}
```

Each selected channel requires a matching include decision and source. Use `catalog [--query TERM]` for conference IDs. Modes are `comprehensive`, `focused`, `incremental` and `metadata_only`. The endpoint can be `metadata`, `shortlist`, `fulltext`, `reading` or `recommendation`. The default is `metadata` in metadata-only mode and `reading` otherwise.

Put the original request, important comparisons or open questions in `workflow.original_request`, `user_requirements`, `subquestions`, `comparison_targets`, `open_questions` or `output_audience` as appropriate. Readers receive this context. Set `workflow.allow_partial_sources` to true when verified records may proceed despite source gaps. `cache_policy` accepts `reuse` (default), `refresh` and `only` (validated local caches only). `metadata_cache_max_age_days` adjusts the reuse window subject to channel limits.

| Source | Scope in `sources[]` |
|---|---|
| `venue` | One registered `venue_id`, one year in `years`, and `complete_catalog: true`. Apply topic or track selection after catalog acquisition. Set `latest_usable_year: true` only for a latest-edition request that allows fallback after authoritative absence. |
| `openreview_submissions` | Exact official venue ID, one matching year, and `complete_catalog: true`. For selection, anonymity, status and revision handling, see [public submissions](submissions.md). |
| `arxiv` | Inclusive `start_date` and `end_date`, with optional `categories` or a supported `query`. `date_field` is `submitted` or `updated`. Updated-date discovery can return older papers revised within the window. |
| `biorxiv` | Inclusive `start_date` and `end_date`. |
| `europepmc` | Boolean `query` and inclusive dates. `date_field` accepts `FIRST_PDATE` (publication), `FIRST_IDATE` (indexing) or `UPDATE_DATE` (updates). |
| `journal` | Configured `journal` ID and inclusive dates. IDs include `nature`, `science`, `nature-communications`, `nature-machine-intelligence`, `nature-computational-science`, `nature-methods` and `nature-biotechnology`. |

## Metadata

```text
check-plan --plan RUN/plan.json
metadata --plan RUN/plan.json --run-dir RUN
```

`check-plan` validates without fetching. `metadata` freezes the validated plan and records whether each selected scope was exhausted in `metadata.json` and `source_receipts/`. For each source, report the scope actually obtained, snapshot date, missing fields and any access or pagination gaps. Merged records' `discovery_source_indices` point to their one-based source receipt entries. A current-day preprint snapshot is provisional. A missing indexed abstract leaves a candidate eligible for further inspection. [Channel coverage and cache rules](channel-contracts.md)

The backend shares request limits and server cooldowns across operations. When a source is blocked, use an independent permitted source or report the gap. The same host's cooldown also applies to manual retries. [HTTP policy](http-policy.md)

## Metadata scoring and shortlist

Use `select-papers --run-dir RUN --selection SELECTION.json` for question-driven selection. Copy identities from the inventory and record a reason for each decision. A `read` decision selects an original for acquisition. `defer` retains an open lead, `exclude` records a scope decision, and unlisted records remain unreviewed.

```json
{"selections":[{"identity":"doi:10.x/example","decision":"read","reason":"Tests retrieval on an unseen domain using the same training set."}]}
```

For a numerical shortlist, supply one score per metadata identity to `shortlist --run-dir RUN --scores SCORES.json [--target N]`. The three component maxima are 50, 30 and 20. The declared score must equal their sum. The backend sorts by score, then identity. The plan's optional `workflow.shortlist_target` and the CLI target must agree when both are supplied. With neither specified, this command selects up to 100 papers. Reasoned selection has no such cap.

```json
{"scores":[{"identity":"doi:10.x/example","metadata_score":87,"components":{"topic_fit":45,"transferability_potential":26,"abstract_specificity":16},"reason":"Evaluates the requested setting.","uncertainty":"The abstract omits training cost."}]}
```

## Full text

`fulltext --run-dir RUN [--workers N] [--candidates CANDIDATES.json]` uses the official locators and fallbacks allowed by each channel. It verifies identity, body content, version and file integrity before reusing a cached original. The result records the papers obtained and those still missing. Only items with `full_text_available: true` go to the managed reader.

For supported journal or index records, supply up to five public leads per shortlisted identity. The source page must identify the paper's DOI and link to the PDF, and the PDF must match the paper. Include a `version` only when the source page supports it.

```json
{"doi:10.x/example":[{"url":"https://publisher.example/paper.pdf","source_url":"https://publisher.example/article","doi":"10.x/example"}]}
```

Use the landing page, DOI or repository to follow up missing originals, figures and supplements. Check the version actually inspected. For a PMC deposit, `pmc-files --pmcid PMC… --doi 10.… --labels` lists available files and their labels. Verify the checksum of a downloaded file before using it. [Original and attachment lookup](research-modes.md)

## Reading

### Direct Codex reading

`prepare-codex-reads --run-dir RUN [--batch-count N]` returns the originals, selection reasons, missing papers and result paths. The default is one group. `workflow.reading_preference` values `codex` (default), `auto` and `codex_fast` use this branch. The alias `prepare-fast-read-batches` and the existing batch filenames also work.

Read the necessary original pages, including decisive figures or appendices. Write a JSON array at each assigned `result_path`, with one entry per assigned paper. Copy the identity, title, path and input ID from the assignment.

```json
[{
  "identity": "doi:10.x/example", "batch_id": 1, "reading_input_id": "<assigned ID>",
  "title": "<paper title>", "full_text_path": "<acquired text path>",
  "summary": "<answer to the question>",
  "decisive_evidence": ["<table, figure or section and the comparison it supports>"],
  "limitations": ["<what limits this result>"],
  "borrowable_elements": ["<what transfers to this question>"],
  "confidence": "<what was checked and what remains open>"
}]
```

If the acquired bytes change, reacquire the original. If the question, source evidence or selection reason changes, recheck the affected entry. Preparing again keeps matching cards and preserves displaced results in `.prior.json` files.

### Optional external-Claude reading

Set `workflow.reading_preference` to `external_claude` when the user chooses this reader.

```text
prepare-reads --run-dir RUN
claude-reads --run-dir RUN
validate-reads --run-dir RUN
```

The service launches a read-only Claude CLI process per pending paper, respecting the configured provider and model. The default whole-paper timeout is 900 seconds and includes the CLI's request retries. `--timeout` and `--workers` adjust the call. A completed response produces `papers/<index>/read.md` and its receipt. Validation checks file integrity, paper identity and reading context. The reader self-reports inspected locations and coverage.

Matching current notes can be reused. A changed question or publication status calls for a targeted update against the original. Verified legacy v5 notes and locally edited notes can inform this update. The existing local reading is preserved during preparation.

Inspect `claude_read_results.json` on failure. For retryable paper-level failures use `claude-reads --run-dir RUN --only-failed`, then validate again. A timeout alone does not identify a provider failure. On recorded `claude_unavailable`, retain successful work and use the direct Codex branch. The saved trace records returned PDF page ranges, retries and whether a final response arrived. Usage and cost are client reports.

## Final ranking and completion

To finish a planned intermediate stage, use `finish-stage --run-dir RUN --stage STAGE`. Deliver the synthesis in the conversation by default. Add `--report PATH` when the user wants a saved report.

For a managed ranked report (`workflow.stop_after: recommendation`), write one JSON object per line in `evidence_cards.jsonl` for every successfully acquired original. Use the reading fields above. External-Claude cards cite the exact validated `read_path` in place of the native batch and input IDs. Each card also includes the following ranking fields.

```json
{"match_score":8,"transferability_score":7,"final_score":15,"recommendation_status":"recommend","quality_assessment":"<judgment grounded in the cited evidence>"}
```

Both component scores range from 0 to 10 and must sum to `final_score`. Disposition is `recommend`, `watch` or `exclude`. Known retracted papers require `exclude`.

```text
finalize --run-dir RUN --evidence-cards RUN/evidence_cards.jsonl [--target N]
complete --run-dir RUN --recommendations RUN/recommendations.md
```

Between these commands, write the requested report from `final_ranking.json`, using each recommended paper's exact title and primary source link. Explain material coverage and evidence gaps. Only `recommend` papers enter the list, which can be empty. The CLI and `workflow.final_target` must agree when both are supplied. This ranking command defaults to 20 when neither is set. Completion checks the current reading evidence, identities and report.
