# HTTP throttling and recovery

## Find the limits for a request

Open the [HTTP implementation in this installation](../scripts/recommend_service/http.py).
`service_for(url)` maps a URL to its service. Look up that service in
`MIN_INTERVALS` for the seconds between request starts and `DEFAULT_CONCURRENCY`
for simultaneous requests. Unlisted hosts use the `generic` defaults.
`concurrency_limit(service)` applies environment overrides and hard ceilings.

`RECOMMEND_PAPERS_HTTP_CONCURRENCY` accepts a JSON object keyed by service.
For example, `{"host-aclanthology.org": 2, "default_host": 1}` limits ACL Anthology
to two requests and sets a fallback for hosts without a named default. The hard
ceiling is one request for the arXiv Atom API, OpenReview, Crossref, Semantic
Scholar, and each of the bioRxiv, medRxiv, Nature and Science websites. The ceiling
for other services is 32. Use consistent overrides across processes sharing a work root.
`RECOMMEND_PAPERS_METADATA_SOURCE_WORKERS` controls the separate source pool
(maximum 8). Full-text acquisition has at most 16 workers and also observes each
channel's PDF limit.

Runs sharing a work root reserve start times and request slots in `state/http`.
For a deferred request, inspect the service name in the error and its state file
for `reason`, `cooldown_until` and `last_request_at`. The next start must satisfy
request spacing, cooldown and any hourly quota. Anonymous OpenAIRE counts 60
starts per rolling hour. OpenAIRE tokens and OpenAlex keys have separate quota
state identified by a credential hash. Keep retries in the same work root.

## Interpret an acquisition failure

- **429.** Honor a positive `Retry-After` in seconds or as a future HTTP date.
  Missing or expired hints trigger increasing delays of 5 to 60 seconds across
  processes. On a bioRxiv or medRxiv website 429, the client returns immediately
  and defers queued requests to that site. Their shared metadata API has an independent limit.
  Europe PMC's website and its EBI API also have separate limits.
- **403 or a verification page.** A plain refusal ends that request. A positive
  `Retry-After` sets a cooldown. An explicit challenge from OpenReview, DBLP or
  the `CF-Mitigated: challenge` header pauses the service for at least 15 minutes,
  including when the page returns 200. Stop that route, report the required
  verification and use the provider's normal verification flow when needed.
- **408, 500, 502, 503 or 504.** The transport honors a positive `Retry-After` and
  otherwise uses short exponential delays. Connection, TLS and proxy errors
  use local retry waits. DBLP may switch official mirrors after a transport or
  server error. All its mirrors share one limit.
- **Retries and redirects.** GET, POST and OpenReview SDK transport allow up
  to three attempts per URL. OpenReview login and SDK calls share one slot.
  GET follows up to ten redirects, reserving the receiving service's slot and
  dropping custom credentials across origins. POST uses exact endpoints.
  When Google Viewer is still preparing a PDF, the fallback can query the viewer
  up to three times through the same HTTP controls.

## Wait budgets and batch recovery

`ServiceRequestDeferred` means the request cannot start within its allowed
wait or an access challenge is active. The persisted cooldown still applies.
DBLP and ACM cap the time a request will wait with `DBLP_MAX_RETRY_AFTER_WAIT_SEC`
and `ACM_MAX_COOLDOWN_WAIT_SEC`. Full-text acquisition uses
`RECOMMEND_PAPERS_FULLTEXT_RETRY_AFTER_WAIT_CAP_SECONDS` for queueing per request
and `RECOMMEND_PAPERS_FULLTEXT_REQUEST_WALL_BUDGET_SECONDS` for elapsed time per
paper. Nested fallbacks may shorten either budget. Bounded body reads check the
deadline between chunks and discard incomplete responses.

After acquisition, eligible transient failures get one serial recovery pass.
Ready services go first. Each recovery request gets one attempt per URL and
up to five seconds of queueing. `RECOMMEND_PAPERS_COOLDOWN_REQUEUE_WAIT_CAP_SECONDS`
limits time spent sleeping for cooldowns across that pass. Check
`cooldown_requeue` in the full-text results for attempts, recoveries and skipped
indices. Cache reuse still checks paper identity, body completeness and file
hashes. Resume metadata collection from verified pages. Report
unresolved papers as acquisition gaps. [Acquisition and recovery implementation](../scripts/recommend_service/fulltext.py)

## Provider documentation

Check the applicable service terms before tuning local limits.

- [arXiv API terms](https://info.arxiv.org/help/api/tou.html), [Crossref access limits](https://www.crossref.org/documentation/retrieve-metadata/rest-api/access-and-authentication/) and [Semantic Scholar API tutorial](https://webflow.semanticscholar.org/product/api/tutorial)
- [OpenAIRE terms](https://graph.openaire.eu/docs/10.1.0/apis/terms/), [Unpaywall API](https://data.unpaywall.org/products/api) and [OpenAlex authentication](https://help.openalex.org/api/authentication/)
- [bioRxiv and medRxiv metadata API](https://api.biorxiv.org/) and [HTTP Retry-After semantics](https://www.rfc-editor.org/rfc/rfc9110.html#name-retry-after)
