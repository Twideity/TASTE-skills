from pathlib import Path
import sys,json,copy
import pytest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'skills/recommend-papers/scripts'))
from recommend_service import metadata,fulltext,storage
from recommend_service.channels import journal
from test_service_contract import _focused_plan

SPEC={'type':'journal','journal':'nature','start_date':'2025-01-01','end_date':'2025-01-02'}

def test_crossref_topic_is_a_ranked_page_and_preserves_missing_metadata(monkeypatch):
    from recommend_service import journals
    from argparse import Namespace
    from recommend_service.cli import _execute

    captured = {}
    def lookup(params):
        captured.update(params)
        return "https://api.crossref.org/works", {"total-results": 91, "items": [
            {"title": ["Regional <i>study</i>"], "DOI": "10.1234/a", "type": "journal-article",
             "author": [{"given":"Ann","family":"Smith"},{"name":"Study Group"}],
             "published-online": {"date-parts": [[2025, 8]]}, "abstract": "<p>A comparison.</p>"},
            {"title": ["Registered dataset"], "DOI": "10.1234/b", "type": "dataset"}]}
    monkeypatch.setattr(journals, "_crossref_search", lookup)
    args = Namespace(command="topic", source="crossref", query="topic", since="2025-01-01",
                     until="2025-12-31", limit=2, abstracts=True)
    result = _execute(args)
    assert (result["registry_total"], result["returned"], result["shown"]) == (91, 2, 2)
    assert "page" in result["coverage_scope"] and "exhaustion_proof" not in result
    assert captured["filter"] == "from-pub-date:2025-01-01,until-pub-date:2025-12-31"
    first, second = result["candidates"]
    assert "author" in captured["select"].split(",") and first["authors"] == ["Ann Smith","Study Group"]
    assert result["missing_abstract_count"] == 1
    assert (first["title"], first["abstract"], first["dates"][0]["value"]) == ("Regional study", "A comparison.", "2025-08")
    assert second["type"] == "dataset" and second["abstract"] == "" and second["dates"] == []
    args.since = "2026-01-01"
    with pytest.raises(ValueError, match="start date"):
        _execute(args)

def test_crossref_continuation_preserves_relevance_and_stops_on_a_short_page(monkeypatch, tmp_path):
    from recommend_service import cli, journals

    requests = []
    def lookup(params):
        requests.append(params.copy())
        names = ["a", "b"] if params["cursor"] == "*" else ["c"]
        return "https://api.crossref.org/works", {
            "total-results": 3, "next-cursor": "opaque", "items": [
                {"DOI": "10.1234/" + name, "title": [name]} for name in names]}
    monkeypatch.setattr(journals, "_crossref_search", lookup)
    from argparse import Namespace
    args = Namespace(command="topic", source="crossref", query="a topic", since="2025-01-01",
                     until="2026-11-23", limit=2, abstracts=True)
    first = cli._execute(args)
    args.cursor = first["next_cursor"]
    second = cli._execute(args)
    assert requests[0]["cursor"] == "*" and requests[0]["sort"] == "score"
    assert requests[1] == {**requests[0], "cursor": "opaque"}
    assert [row["title"] for row in second["candidates"]] == ["c"] and second["next_cursor"] is None
    saved = tmp_path / "page.json"
    saved.write_text(json.dumps(second))
    page = cli._execute(Namespace(command="candidates", metadata_path=saved, offset=0, limit=10, remaining=[]))
    assert page["inventory_status"] == "ranked_page" and page["registry_total"] == 3
    assert page["screening"]["unreviewed"] == 1 and page["snapshot_as_of"] == second["snapshot_as_of"]
    args.source = "arxiv"
    with pytest.raises(ValueError, match="Crossref"):
        cli._execute(args)


def test_publication_lookup_distinguishes_registration_from_related_work(monkeypatch):
    from recommend_service import journals
    import requests
    title = "A study of two benchmarks"
    article = {"DOI": "10.1234/a", "title": [title], "author": [{"given": "Alice", "family": "Smith"}],
               "type": "proceedings-article", "container-title": ["Workshop proceedings"],
               "published": {"date-parts": [[2026, 6]]}}
    records = [article,
               {**article, "DOI": "10.1234/b", "title": ["A related paper by the same team"]},
               {**article, "DOI": "10.1234/c", "author": [{"given": "Bob", "family": "Smith"}]},
               {**article, "DOI": "10.1234/d", "type": "posted-content"},
               {**article, "DOI": "10.48550/arXiv.2601.00001"}]

    def registry(url, *, params, timeout):
        assert "Alice Smith" in params["query.bibliographic"]
        response = requests.Response()
        response.status_code = 200
        response.url = url
        response._content = json.dumps({"message": {"items": records}}).encode()
        return response

    monkeypatch.setattr(journals, "get", registry)
    result = journals.publication_lookup(title, ["Alice Smith"])
    hit, = result["matching_registrations"]
    assert hit["doi"] == "10.1234/a" and hit["dates"][0]["precision"] == "month"
    renamed, different_author = result["candidates_to_verify"]
    assert not renamed["title_matches"] and renamed["matched_authors"] == ["Alice Smith"]
    assert different_author["title_matches"] and not different_author["matched_authors"]

def test_journal_plan_is_explicit_and_rejects_filters_or_wrong_journal():
    plan=_focused_plan(sources=[dict(SPEC)],decisions=[{'channel':'journal','decision':'include','reason':'Official research articles'}])
    assert metadata.validate_plan(copy.deepcopy(plan))['sources'][0]['journal']=='nature'
    for change in ({'journal':'unregistered'},{'limit':5},{'end_date':'2024-01-01'}):
        changed=copy.deepcopy(plan);changed['sources'][0].update(change)
        with pytest.raises(ValueError):metadata.validate_plan(changed)


def test_journal_raw_cache_preserves_exclusions_and_unknowns(monkeypatch,tmp_path):
    monkeypatch.setattr(journal,'METADATA_CACHE_ROOT',tmp_path)
    monkeypatch.setattr(storage,'WORK_ROOT',tmp_path)
    rows=[{'channel':'journal','title':f'Paper {i}','url':f'https://doi.org/10.1038/{i}',
           'identifiers':{'doi':f'10.1038/{i}'},'academic_status':status}
          for i,status in enumerate(['academic','non_academic','unknown'])]
    proof={'status':'complete','exhausted':True,'truncated':False,'server_total':3,'exhaustion_proof':'unique_DOIs_reached_total_results'}
    calls=[]
    def fetch(spec):calls.append(spec);return rows,proof
    monkeypatch.setattr(journal,'fetch_registry_metadata',fetch)
    selected,receipt=metadata.fetch_source(SPEC,policy='refresh',max_age_days=1)
    assert len(selected)==2 and receipt['details']['status']=='complete'
    assert receipt['details']['classification_complete'] is False
    assert {row['academic_status'] for row in selected}=={'academic','unknown'}
    assert calls[0]['_cache_policy']=='refresh'
    raw=json.loads(journal.metadata_cache_path(SPEC).read_text())
    assert len(raw['papers'])==3 and journal.validate_cache(raw,SPEC)[0]
    again,hit=metadata.fetch_source(SPEC,policy='only',max_age_days=0)
    assert again==selected and hit['status']=='cache_hit' and len(calls)==1
    with pytest.raises(FileNotFoundError):metadata.fetch_source({**SPEC,'journal':'science'},policy='only',max_age_days=1)


def test_journal_notices_survive_discovery_without_becoming_recommendations(monkeypatch,tmp_path):
    from recommend_service.article_types import evidence
    monkeypatch.setattr(journal,'METADATA_CACHE_ROOT',tmp_path)
    monkeypatch.setattr(storage,'WORK_ROOT',tmp_path)
    rows=[{'channel':'journal','title':title,'url':f'https://doi.org/10.1038/{i}',
           'identifiers':{'doi':f'10.1038/{i}'},'metadata':{}}
          for i,title in enumerate(['Original paper','Correction to original paper','News headline'])]
    for row,label in zip(rows,['Article','Author Correction','News']):evidence(row,label,row['url'])
    rows[1]['metadata']['relations']={'is-correction-of':[{'id':'10.1038/0','id-type':'doi'}]}
    proof={'status':'complete','exhausted':True,'truncated':False,'server_total':3,'exhaustion_proof':'unique_DOIs_reached_total_results'}
    monkeypatch.setattr(journal,'fetch_registry_metadata',lambda spec:(rows,proof))
    selected,receipt=metadata.fetch_source(SPEC,policy='refresh',max_age_days=1)
    assert len(selected)==2
    assert selected[1]['academic_status']=='non_academic'
    assert selected[1]['metadata']['relations']['is-correction-of'][0]['id']=='10.1038/0'
    assert receipt['details']['publication_notice_count']==1
    assert receipt['details']['excluded_non_academic_count']==1


def test_verified_doi_enrichment_preserves_frozen_run_identity(monkeypatch,tmp_path):
    from recommend_service.channels import acm_shared
    monkeypatch.setattr(storage,'WORK_ROOT',tmp_path)
    original={'channel':'cikm','venue':'CIKM','year':2026,'title':'Example research paper','authors':['Alice Smith'],'identifiers':{}}
    def enrich(paper):
        paper['identifiers']['doi']='10.1145/1.2'
        paper['metadata']['indexed_enrichment']=[{'source':'crossref_exact_identity','accepted':True,'doi':'10.1145/1.2'}]
    monkeypatch.setattr(acm_shared,'_crossref_enrich',enrich)
    monkeypatch.setattr(fulltext,'cached',lambda p:None)
    monkeypatch.setattr(fulltext,'acquire',lambda p,d:{'identity':metadata.paper_identity(p),'paper':p,'status':'unavailable','full_text_available':False})
    monkeypatch.setattr(fulltext,'publish_cache',lambda p,d,r:r)
    run=tmp_path/'run';run.mkdir()
    result=fulltext.acquire_many([original],run,1)['items'][0]
    assert result['status']=='unavailable' and result['identity']==metadata.paper_identity(original)
    assert result['paper']['identifiers']['doi']=='10.1145/1.2'
    assert original['identifiers']=={}


def test_journal_contract_supports_local_fulltext_cache_lookup(monkeypatch,tmp_path):
    monkeypatch.setattr(fulltext,'FULLTEXT_CACHE_ROOT',tmp_path)
    paper={'channel':'journal','title':'Research article','identifiers':{'doi':'10.1038/test'}}
    assert journal.CHANNEL.fulltext_aliases(paper)
    assert fulltext.cached(paper) is None


def test_local_arxiv_title_fallback_does_not_require_server_sqlite(monkeypatch):
    import requests
    from recommend_service.channels import arxiv
    response=requests.Response();response.status_code=200;response.url='https://export.arxiv.org/api/query'
    response._content=b'<feed xmlns="http://www.w3.org/2005/Atom"></feed>'
    monkeypatch.setattr(arxiv,'get',lambda *a,**kw:response)
    monkeypatch.setattr(arxiv,'cooldown_remaining',lambda *a:0)
    candidates,receipts=arxiv.exact_title_pdf_candidates({'title':'A title without a match','authors':['Alice Smith']})
    assert not candidates and receipts[0].get('match')=='none'
