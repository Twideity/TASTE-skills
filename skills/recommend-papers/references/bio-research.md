# Finding biology and protein papers

Search for the biological task, its synonyms and the names used for the same
gene, protein or assay. A relevant paper may describe the experimental task
without mentioning AI in its title. Choose sources and dates to match the
question.

| Source | When to use it |
|---|---|
| Europe PMC | Search indexed journal articles and preprints across venues. Use `TITLE_ABS` to search titles and abstracts. |
| bioRxiv | Browse postings within a date range or look up a known preprint DOI. A date sweep can find work still missing from a topic index. [API](https://api.biorxiv.org/) |
| arXiv | Search titles and abstracts for computational methods. Use a category filter only when the requested scope calls for one. Search first submissions for new papers and last updates for revisions. [API manual](https://info.arxiv.org/help/api/user-manual.html) |
| Named journals or conferences | Use a dedicated channel when the question concerns a particular venue and edition. See the [channel list](channel-contracts.md) for supported venues. |

In Europe PMC, `FIRST_PDATE` is the earliest indexed print or online publication
date. The index estimates this value when the source gives only a partial date.
If a day matters, check the publisher's online and issue dates. `FIRST_IDATE`
finds newly indexed records, including papers published earlier. `UPDATE_DATE`
also includes metadata changes. [Europe PMC field guide](https://europepmc.org/docs/EBI_Europe_PMC_Web_Service_Reference.pdf)

For citation follow-up, `neighbors --source MED --id <PMID> --relation references`
retrieves indexed references. To search for citing papers on a particular topic,
combine `CITES:<id>_<source>` with the topic query. Follow a preprint's
`published_doi` to its journal article when available, and attribute results to
the version that reports them.
