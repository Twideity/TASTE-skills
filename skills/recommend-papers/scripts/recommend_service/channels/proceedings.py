"""Read a paper in an explicitly selected proceedings volume, including workshops."""
import re
from urllib.parse import urlsplit

from .base import FullTextCachePolicy, FullTextChannel, FullTextPolicy
from .fulltext_common import conference_html_policy, identity_validator

PMLR = re.compile(r"https://proceedings\.mlr\.press/(v[0-9]+)/([A-Za-z0-9][A-Za-z0-9_.-]*)\.html")
ANTHOLOGY = re.compile(r"https://aclanthology\.org/(\d{4}\.[a-z0-9]+-[a-z0-9][a-z0-9-]*\.\d+)/")
HOSTS = {"pmlr": ("proceedings.mlr.press", "raw.githubusercontent.com"),
         "anthology": ("aclanthology.org",), "cvf": ("openaccess.thecvf.com",)}


def official_pdfs(page):
    """Only locators for this paper may be accepted, even on the publisher host."""
    pmlr = PMLR.fullmatch(page)
    if pmlr:
        volume, pid = pmlr.groups()
        return {f"https://proceedings.mlr.press/{volume}/{pid}.pdf",
                f"https://proceedings.mlr.press/{volume}/{pid}/{pid}.pdf",
                f"https://raw.githubusercontent.com/mlresearch/{volume}/main/assets/{pid}/{pid}.pdf"}
    anthology = ANTHOLOGY.fullmatch(page)
    if anthology:
        return {f"https://aclanthology.org/{anthology[1]}.pdf"}
    from ..cvf import PAPER
    parsed = PAPER.fullmatch(page)
    if parsed and parsed["workshop"] not in {".", ".."}:
        return {page.replace("/html/", "/papers/").removesuffix(".html") + ".pdf"}
    return set()


def _channel(source):
    kind = source + "_declared_pdf"

    def candidates(paper):
        page, pdf = paper.get("url", ""), paper.get("pdf_url", "")
        if (urlsplit(pdf).hostname in HOSTS[source] and pdf in official_pdfs(page)
                and pdf == (paper.get("metadata") or {}).get("proceedings_pdf_url")):
            return [{"url": pdf, "kind": kind, "official_source": page}]
        return []

    policy = FullTextPolicy(workers=3, candidates=candidates, html_policy=conference_html_policy,
                            identity_validator=identity_validator(source, identifiers=("doi",), official_hosts=HOSTS[source],
                                                                  official_candidate_kinds=(kind,), fallback_routes=()),
                            official_candidate_kinds=(kind,), fallback_routes=(), allow_pmc_xml=False)
    cache = FullTextCachePolicy(schema=1, identity_builder=lambda paper: {"url": paper["url"]},
                                alias_builder=lambda paper: [f"channel:{source}|url:{paper['url']}"],
                                matcher=lambda paper, previous: paper["url"] == previous.get("url"))
    return FullTextChannel(id=source, fulltext=policy, fulltext_cache=cache)


CHANNELS = {source: _channel(source) for source in HOSTS}
