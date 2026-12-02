# Channel contracts

Choose the source that defines the requested collection. For conference papers, use the official accepted list or published proceedings when available. Use public submissions when the question asks about submissions, or when the venue confirms that acceptance results are still pending and a public submission inventory exists. An inaccessible catalog leaves its publication status unresolved.

## Catalogs and originals

| Channel | Collection represented by the receipt | Official original |
|---|---|---|
| NeurIPS/NIPS | Proceedings joined to event records, or a dated accepted-paper snapshot from the virtual poster catalog before proceedings. Multiple presentations of one paper count once. Journal-to-conference presentations are identified separately. | Proceedings PDF or the accepted catalog's linked OpenReview PDF |
| ICLR | Accepted OpenReview notes for the edition. Acceptance can be established without an oral, spotlight or poster label. | OpenReview paper |
| OpenReview submissions | All public notes and statuses under the edition's submission invitation at the snapshot time. [Selection and status](submissions.md) | Exact public note attachment |
| ICML | Official virtual paper index and event records, with tracks and presentation types. | ICML, PMLR or OpenReview paper. Posters and slides are presentation materials. |
| KDD | Official acceptance cycles and tracks. A latest-usable request can return the largest consecutive set of complete cycles starting at cycle 1. Report the selected and missing cycles within that year. | ACM DOI PDF |
| SIGIR / CIKM | Official program or proceedings with tracks or sessions. CIKM identifies the DOI-bound papers when its program also contains nonpublication events. | ACM DOI PDF |
| WWW | Official accepted lists, program or SIGWEB main and companion proceedings. When coverage is established through Crossref registrations for the official parent DOIs, report that registry subset. | ACM DOI PDF |
| AAAI | Official annual contents or OJS archive, with issues and their articles reconciled. | OJS article PDF |
| ICCV / CVPR | The edition's CVF Open Access main-conference index and paper pages. | CVF paper PDF |
| ECCV | The edition's ECVA static or virtual main-conference index and paper pages. | ECVA paper PDF |
| ACL / EMNLP | The venue's ACL Anthology collection and its volume in Findings, when present. This includes the ACL Student Research Workshop when it belongs to the ACL collection. Independently published workshop volumes have their own inventories. | PDF for the exact Anthology paper ID |
| IJCAI | Official track pages or proceedings sections for the edition. | IJCAI proceedings PDF |
| arXiv | Native Atom results for the selected categories or query and date field. Updated-date queries can include earlier papers revised during the window. | PDF for the versioned arXiv ID |
| bioRxiv | Official date-range inventory reconciled by DOI and version. | PDF for the selected DOI and version |
| Named journals | Crossref registrations for the selected journal ISSNs and dates. The inventory distinguishes scholarly articles, uncertain types and linked correction or retraction notices. | DOI-verified publisher PDF or checksum-verified PMC deposit |
| Europe PMC | Indexed records for the specified query and date field, reconciled against the hit count by source and record ID. A missing indexed abstract or author remains visible. | Indexed public PDF or PMC JATS article. An indexed bioRxiv preprint must resolve to its native version. |

## Acceptance rules

A conference receipt identifies the requested and effective edition, covered volumes or tracks, and evidence that the official catalog was exhausted. An explicitly requested year stays fixed. Only a latest-usable request can move to an earlier year after authoritative absence. A retired ACM event site can leave only a DOI-bound historical index, whose publisher coverage remains unverified.

For preprints and index queries, report the dates, query and snapshot time. A current-day preprint inventory is provisional. Counts or identities that fail to reconcile leave the query incomplete. Preserve the version actually obtained, even if a later journal article shares its title or is linked by DOI.

## Continuing with explicit gaps

For a run with `complete_with_gaps`, selection and reading can use identified records when the frozen plan enabled `workflow.allow_partial_sources` and at least one paper is available. On resumption, `inspect` reports `usable_with_gaps` only if the plan still matches, completed-source caches validate and the unresolved sources account for the gaps. Name those sources in the report.

For conferences this option also allows missing abstracts, authors, tracks or presentation labels. Catalog identity, title, year, venue, paper locator and inventory reconciliation still apply. In a strict census, an absent abstract needs identity-matched evidence from both the official detail and full text. Reading counts and PDF access are reported separately from catalog coverage. See the [managed run commands](service-contract.md) and [access and cooldown policy](http-policy.md).
