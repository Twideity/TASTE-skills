# Public conference submissions

For known papers, `submission NOTE_ID_OR_FORUM_URL [NOTE ...]` returns the current public status, decision links, note dates and PDF revision. An empty decision list means the lookup found no public decision in the venue's configured decision invitation.

Use `openreview_submissions` for an edition's public submission inventory. Use its proceedings channel for accepted or published work. Choose according to the user's question and the venue's current official status. [Channel scopes](channel-contracts.md)

## Snapshot scope

In a [managed run](service-contract.md), include `openreview_submissions` in `channel_decisions` and use the exact OpenReview API-v2 venue group with its matching year. This example identifies the group for one edition.

```json
{"type":"openreview_submissions","venue_id":"ICLR.cc/2025/Conference","years":[2025],"complete_catalog":true}
```

The group defines the submission invitation. Acquisition covers all public statuses in that invitation at retrieval time. Select topics, statuses or individual notes after acquisition. The receipt requires an empty final page, unique case-sensitive note IDs and agreement between the initial count, final count and unique IDs seen. It records the public count and any nonpublic notes excluded. For a fresh snapshot use `cache_policy: refresh`. Normal reuse is capped at one hour. `only` reads a validated saved snapshot.

Private fields are omitted. Missing or placeholder abstracts are marked `has_usable_abstract: false`. Hidden authors have `author_visibility: anonymous_or_not_public`; respect their anonymity. Keep the original `submission_venueid`, derived `submission_status`, `publication_stage: submission` and snapshot time. Report withdrawals, desk rejections, rejections and unknown statuses as recorded. An accepted note can precede its published proceedings version.

## Choosing the endpoint

| Requested result | Command after metadata acquisition |
|---|---|
| Inventory | Plan `stop_after: metadata` and run `finish-stage --run-dir RUN --stage metadata`. |
| Specific manuscripts | For a complete submission-only inventory, use `select-submissions --run-dir RUN --ids NOTE_ID [NOTE_ID ...]` with distinct, case-sensitive IDs. |
| All public manuscripts | On a complete submission-only inventory, use `select-submissions --run-dir RUN --all` when the user wants to acquire every manuscript. |
| Related work or recommendations | Use `select-papers` with question-specific reasons, or `shortlist` for numerical ranking. These routes support a planned recommendation endpoint. |

For manuscript acquisition, use `fulltext --run-dir RUN` after selection. Choose `stop_after: fulltext` for downloads or `reading` for a synthesis. Report separate counts for visible public records, selected manuscripts, obtained originals and completed readings.

## Full text and claims

The reader uses the public PDF attached to the exact note ID. The backend verifies its visibility, revision, title and submission status around the download. A changed attachment or status calls for fresh metadata. The PDF must match the front-matter title, or a documented title variant corroborated by the front-matter abstract. An anonymous manuscript can still match its official revision. When the attachment cannot be verified, report the gap. Ground scientific conclusions in the observed manuscript version.
