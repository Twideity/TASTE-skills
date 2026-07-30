# Channel contracts

Select only registered channels. Each selected conference must return a complete effective edition bound to the requested year, and each preprint channel must return its complete requested date range, with real abstracts before topical scoring. The backend owns crawling, retries, validation, and cache reuse; Codex owns channel selection and checks the final source receipt before continuing.

| Channel | Complete metadata route | First official full-text route |
|---|---|---|
| NeurIPS/NIPS | Official proceedings and paper pages, joined with official event data for scientific track and oral/spotlight/poster classification | NeurIPS proceedings PDF |
| ICLR | Exhaustive OpenReview accepted-note pagination; official venue data supplies track and oral/spotlight/poster classification | OpenReview attachment or direct PDF |
| ICML | Official virtual paper index, detail pages, and event graph for track and oral/spotlight/poster classification | ICML or PMLR PDF, then OpenReview |
| KDD | Official cycle/track paper catalog with exact-identity abstract enrichment | ACM DOI PDF |
| SIGIR | Official program/proceedings with program track and exact-identity abstract enrichment | ACM DOI PDF |
| CIKM | Official proceedings/program with session track and exact-identity abstract enrichment | ACM DOI PDF |
| AAAI | Every matching official OJS issue and article page; the article section is the track | OJS article PDF |
| ICCV | CVF Open Access index and every paper page; the collection identifies the main-conference track | CVF paper PDF |
| WWW | Official accepted/program paper containers across tracks, excluding explicitly labeled non-paper program items, with a closed set of official title identities and exact-identity enrichment; validate ACM PDFs reached through the server-side Google viewer by exact DOI, title, and author before accepting an abstract | ACM DOI PDF, with the same exact-source Google viewer as a server-side fallback |
| CVPR | CVF Open Access index and every paper page; the collection identifies the main-conference track | CVF paper PDF |
| ACL | Complete ACL Anthology yearly XML; the owning volume identifies the track | ACL Anthology PDF |
| IJCAI | Official track pages or proceedings sections and every proceedings paper | IJCAI proceedings PDF |
| ECCV | ECVA virtual index and every paper page; the collection identifies the main-conference track | ECVA proceedings PDF |
| EMNLP | Complete matching ACL Anthology main and Findings collections; the owning volume identifies the track | ACL Anthology PDF |
| arXiv | Exhaustive Atom pagination for every selected category and inclusive date | arXiv PDF |
| bioRxiv | Exhaustive official cursor pagination for the inclusive date range with DOI-version reconciliation | bioRxiv paper PDF |

## Acceptance rules

- For KDD with `latest_usable_year: true`, try all numbered acceptance cycles published in the requested year as one corpus, then retain the largest complete cycle-1 prefix when a later cycle is incomplete. Record available, selected, excluded, and attempted cycles in the receipt; preserve existing complete-prefix cache rows and per-paper checkpoints as enrichment inputs rather than discarding them. A later-cycle gap may reduce the selected corpus within the same year, but must never force a fallback to an older year.
- Require a unique identity, title, authors, venue/source, year, complete abstract, paper or PDF URL, owning channel, and channel-declared fields for every record. A rare record whose official publication has no abstract may remain only with structured exact-identity evidence that the official detail and full text were both checked; never fabricate an abstract or treat a transient failure as verified absence. Preserve `published` only when an official source provides a real date; never synthesize `YYYY-01-01`.
- Preserve every official conference track in `track`, `metadata.track`, and `metadata.track_source`. Do not filter tracks during acquisition; apply topical or main-track preferences only after the complete catalog is available.
- For NeurIPS, ICLR, and ICML, additionally require `presentation_type` to be exactly `oral`, `spotlight`, or `poster`, with matching metadata and official provenance. Presentation type never replaces track.
- Require structured exhaustion evidence from the owning source. Do not infer completeness from a caller-supplied count, a percentage threshold, a title-only pool, or missing DBLP results.
- Bind every conference receipt and cache to the requested year and the effective year actually acquired. Try ordinary candidate years through the same production route, and fall back to an older edition only after the requested edition is authoritatively empty. Treat network failures, cooldowns, challenges, and parser failures as unresolved rather than empty.
- Accept DBLP or other indexes only as exact-identity enrichment when the channel's official source already defines the corpus. For a closed historical ACM edition whose event site has been retired, a channel may explicitly accept a complete DOI-bound ACM proceedings index as historical corpus evidence; never use that exception to invent membership in a current edition.
- Validate full text in two layers: shared minimum-length/title/author checks establish only a baseline, with TASTE's additional paper-body signal required for HTML/XML but not for a channel-validated PDF; then the owning channel must accept its channel-namespaced official candidate kind plus official host/path and any required stable locator, or one of that channel's explicitly declared fallback routes with structured DOI, OpenReview ID, metadata-locator, or exact-title-and-author evidence. Adding an official kind or fallback to one channel must not enable it for another.
- Bind arXiv full text and cache reuse to the exact versioned arXiv ID. A conference may use arXiv only when its own fallback allowlist permits it; exact-title discovery and the versioned official PDF candidate must then delegate to the registered arXiv adapter, while the resulting cache remains namespaced to the conference. Bind bioRxiv full text and cache reuse to the exact DOI-version pair. Conference caches reject conflicting stable identifiers.
- Obtain ACM DOI PDFs for both abstract enrichment and full-text acquisition through the same ACM-owned direct-then-exact-source-viewer resolver. Only downstream parsing and cache output may differ between the two purposes.
- Reuse only current-schema full-text caches that pass the owning channel's current body, identity, path, and hash contracts. Treat older, malformed, or mismatched entries as misses; normal skill commands never rewrite cache formats or infer a fallback route from stored attempts.
- Publish and reuse current-schema metadata or full text only after the owning validator passes. Identity-bound partial acquisition checkpoints may preserve usable fields and are supplemented only while incomplete; they are never published as complete caches. Treat older schemas as misses and never upgrade or rewrite them during normal commands. Reject papers without a registered owning channel before full-text acquisition. PDF is the preferred full-text route, not a guarantee that every selected paper is publicly obtainable; report unresolved and unavailable items as gaps.

Inspect each selected source receipt for `status: complete`, complete abstract/required-field coverage, catalog or pagination exhaustion, requested/effective-year binding where applicable, and the absence of unresolved transient failures. Do not shortlist from an incomplete source.
