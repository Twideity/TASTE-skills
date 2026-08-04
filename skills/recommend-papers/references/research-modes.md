# Research modes

Choose the smallest evidence workflow that answers the current request.

## Setting precedence

Apply settings in this order:

1. The user's explicit instructions in the current turn.
2. Constraints already established in the current conversation unless the user changes them.
3. Reusable scope and evidence from a completed parent run.
4. `defaults.json` for fields that remain unspecified.

Defaults are fallbacks, not minimums. The user may independently change counts, channels, dates, categories, cache policy, reading backend, stopping stage, scoring priorities, output language, and final format.

Treat an explicit no-Claude instruction as conversation state unless the user limits it to the current turn. Record `reading_preference: codex_fast`, `user_disabled_claude: true`, and the matching `reading_preference_scope`; retain that choice until the user explicitly re-enables Claude. Treat temporary Claude unavailability as operational state, not a lasting user preference.

## Modes

- `comprehensive`: Run an end-to-end literature review. When the user supplied neither time nor channels, use the complete default scope and default 100/20 counts.
- `focused`: Answer a bounded question with only justified channels, dates, counts, and stages.
- `incremental`: Extend or challenge a completed result. Create a child run, inspect the parent artifacts, and acquire only evidence needed for the new gap.
- `metadata_only`: Discover terminology, authors, venues, candidates, or trends without full-text claims. Stop after metadata or shortlist.

Reuse an existing validated run when it already answers the follow-up. Continue an `active` run only when its scope is unchanged. A run blocked by metadata acquisition, metadata reuse, or source coverage requires a new run; a reading-validation block may receive only the one same-run `--only-failed` repair defined in `service-contract.md`. Before reuse, confirm that every source receipt satisfies the current channel contract, including any channel-specific selection or exhaustion evidence. Create a child run when the question, corpus, date range, or ranking objective materially changes; never overwrite a completed parent.

## Evidence stages

Valid endpoints are `metadata`, `shortlist`, `fulltext`, `reading`, and `recommendation`.

- Use metadata for landscape, terminology, and candidate discovery; label the evidence level.
- Acquire full text for method, experiment, limitation, or comparison claims not supported by abstracts.
- Reuse a validated read for the same paper and rescore it for the new objective when appropriate.
- Run final ranking only when the user asks for selection, comparison, recommendation, or synthesis.

Keep the research question, selected scope, rationale, targets, reading preference, and endpoint explicit in every plan. Distinguish metadata evidence, full-text reported evidence, and Codex inference, and preserve uncertainty and missing evidence in the answer.
