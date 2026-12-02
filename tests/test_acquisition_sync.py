from pathlib import Path
import sys
import json
import pytest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"skills/recommend-papers/scripts"))


def test_emnlp_findings_identifier_comes_from_xml_collection(monkeypatch):
    import requests
    from recommend_service.channels import emnlp
    def response(url,**kwargs):
        r=requests.Response();r.status_code=200;r.url=url
        if url.endswith(".findings.xml"):
            xml='<collection id="2024.findings"><volume id="emnlp"><paper id="36"><title>A Verified Test Paper</title><author><first>Jane</first><last>Smith</last></author><abstract>This paper studies a carefully defined research question and evaluates the proposed method against several independently established baselines, discussing the limitations and empirical results in detail.</abstract><doi>10.18653/v1/2024.findings-emnlp.36</doi></paper></volume></collection>'
        else:xml='<collection id="2024.emnlp"><volume id="main"/></collection>'
        r._content=xml.encode();return r
    monkeypatch.setattr(emnlp,"get",response)
    rows,proof=emnlp.fetch_metadata({"type":"venue","venue_id":"emnlp","years":[2024]})
    assert len(rows)==1 and rows[0]["identifiers"]["acl_anthology_id"]=="2024.findings-emnlp.36"
    assert rows[0]["pdf_url"]=="https://aclanthology.org/2024.findings-emnlp.36.pdf"

def test_neurips_follows_all_same_year_proceedings_books(monkeypatch):
    import requests
    from recommend_service.channels import neurips
    def response(url,body):
        r=requests.Response();r.status_code=200;r.url=url;r._content=body.encode();return r
    root="https://proceedings.neurips.cc/paper_files/paper/2025"
    first=response(root,'<h1>Creative AI</h1>1 papers<a href="/paper_files/paper/2025/hash/a-Abstract-Creative_AI_Track.html">Creative paper</a><a href="/paper_files/paper/2025/vol38-main-conference">Main volume</a>')
    main=response(root+"/vol38-main-conference",'<h1>Main Conference</h1>1 papers<a href="/paper_files/paper/2025/hash/b-Abstract-Conference.html">Main paper</a>')
    calls=[]
    def get(url,**kw):
        calls.append(url);assert url==main.url;return main
    monkeypatch.setattr(neurips,"get",get)
    soup,proofs=neurips._proceedings_soup(first,2025)
    assert len(proofs)==2 and len(calls)==1
    assert len([a for a in soup.select("a[href]") if "-Abstract-" in a["href"]])==2

def test_sigweb_entries_do_not_borrow_adjacent_abstract_or_authors():
    from recommend_service.channels.www import _sigweb_rows
    html='<h2>SESSION: Research Track</h2><h3><a class="DLtitleLink" href="https://dl.acm.org/doi/10.1145/1.2">First complete paper</a></h3><ul class="DLauthors"><li>Jane Doe</li></ul><div class="DLabstract">First abstract.</div><h3><a class="DLtitleLink" href="https://dl.acm.org/doi/10.1145/1.3">Second missing abstract</a></h3><ul class="DLauthors"><li>John Smith</li></ul><h3><a class="DLtitleLink" href="https://dl.acm.org/doi/10.1145/1.4">Third complete paper</a></h3><ul class="DLauthors"><li>Joan Roe</li></ul><div class="DLabstract">Third abstract.</div>'
    rows=_sigweb_rows(html,"https://www.sigweb.org/toc/www24.html",2024)
    assert len(rows)==3 and rows[1]["abstract"]==""
    assert rows[1]["authors"]==["John Smith"] and rows[0]["track"]=="Research Track"

def test_pdf_identity_understands_reversed_citation_author_names():
    from recommend_service.fulltext import _identity_ok,_author_family_tokens
    paper={"title":"Shuffling Gradient-Based Methods for Nonconvex-Concave Minimax Optimization","authors":["Tran-Dinh, Quoc","Tran, Trang H."]}
    text=paper["title"]+"\nQuoc Tran-Dinh and Trang H. Tran\nAbstract\nResearch content"
    assert _author_family_tokens(paper["authors"])=={"tran-dinh","tran"}
    assert _identity_ok(paper,text)
    assert _identity_ok(paper,text.replace("Shuffling","Shufﬂing"))
    assert not _identity_ok(paper,text.replace("Quoc Tran-Dinh and Trang H. Tran","Mary Jones"))

def test_dblp_challenge_does_not_become_a_fallback_url(monkeypatch):
    import pytest
    from recommend_service.channels import acm_shared as acm
    from recommend_service.http import ServiceRequestDeferred
    def challenge(*args,**kw):raise ServiceRequestDeferred("challenge verification required")
    monkeypatch.setattr(acm,"_response",challenge)
    with pytest.raises(ServiceRequestDeferred):
        acm._dblp_year_xml_urls("www",2024,"https://dblp.org/db/conf/www/www{year}.xml")

def test_crossref_requires_exact_identity_before_enriching(monkeypatch):
    import requests
    from recommend_service.channels import acm_shared as acm
    candidate={"DOI":"10.1145/1.2","title":["A precise paper title"],"author":[{"given":"Jane","family":"Smith"}]}
    def get(*args,**kw):
        r=requests.Response();r.url="https://api.crossref.org/works";r.status_code=200;r._content=json.dumps({"message":{"items":[candidate]}}).encode();return r
    monkeypatch.setattr(acm,"get",get)
    row={"title":"A precise paper title","authors":["Jane Smith"],"year":2024,"venue":"KDD"}
    acm._crossref_enrich(row)
    assert row["identifiers"]["doi"]=="10.1145/1.2"
    wrong={"title":"A precise paper title","authors":["John Jones"],"year":2024,"venue":"KDD"}
    acm._crossref_enrich(wrong)
    assert not wrong["identifiers"].get("doi")

def test_icml_ignores_workshop_session_blocks_but_requires_paper_mapping(monkeypatch):
    import requests,pytest
    from recommend_service.channels import icml
    events=[{"id":1,"name":"A conference paper","virtualsite_url":"/virtual/2026/poster/1","event_type":"Poster"},
            {"id":2,"name":"Oral Presentations","virtualsite_url":"/virtual/2026/workshop/20","event_type":"Oral","authors":[]}]
    def response(*args,**kw):
        r=requests.Response();r.url="https://icml.cc/static/virtual/data/icml-2026-orals-posters.json";r.status_code=200;r._content=json.dumps({"results":events}).encode();return r
    monkeypatch.setattr(icml,"catalog_response",response)
    assert len(icml._official_events(2026,"https://icml.cc/virtual/2026/papers.html")[0])==1
    events[1]["virtualsite_url"]="/virtual/2026/oral/2"
    with pytest.raises(icml.IncompleteCatalogError):icml._official_events(2026,"https://icml.cc/virtual/2026/papers.html")

def test_openreview_short_cooldown_uses_explicit_primary_wait_budget(monkeypatch,tmp_path):
    from recommend_service import http,storage
    clock=[1000.0];waits=[]
    monkeypatch.setattr(storage,"WORK_ROOT",tmp_path)
    monkeypatch.setattr(http,"HTTP_STATE_ROOT",tmp_path/"http")
    monkeypatch.setattr(http.time,"time",lambda:clock[0])
    monkeypatch.setattr(http.time,"monotonic",lambda:clock[0])
    def sleep(delay):waits.append(delay);clock[0]+=delay
    monkeypatch.setattr(http.time,"sleep",sleep)
    http._mutate_state("openreview",lambda state:state.update(cooldown_until=1020.0,reason="http_429"))
    with http.request_slot("openreview",max_wait_seconds=30):pass
    assert sum(waits)==20.0

def test_reversed_author_identity_is_consistent_across_fallbacks():
    from recommend_service.channels import arxiv,acm_shared,fulltext_common
    names=["Zhu, Derui","Chen, Dingfan"]
    assert arxiv._author_families(names)=={"zhu","chen"}
    assert acm_shared._author_family_tokens(names)=={"zhu","chen"}
    assert fulltext_common._author_families(names)=={"zhu","chen"}
    assert 'au:"Derui Zhu"' in arxiv._title_search_query({"title":"PrivAuditor: A paper","authors":names})

def test_sigweb_truncated_export_cannot_be_a_complete_catalog(monkeypatch):
    import pytest,requests
    from recommend_service.channels import www
    def get(url,**kw):
        r=requests.Response();r.status_code=200;r.url=url
        parent="1" if "www25a" in url else "2"
        r._content=(('<a href="/toc/www25a.html">TheWebConf’2025 Proceedings</a><a href="/toc/www25b.html">TheWebConf’2025 Companion Proceedings</a>') if url.endswith("the-web-conf/") else f'<h1>WWW 2025</h1><a href="https://dl.acm.org/doi/proceedings/10.1145/{parent}">Citation</a>').encode()
        return r
    monkeypatch.setattr(www,"get",get)
    monkeypatch.setattr(www,"_sigweb_rows",lambda html,url,year:[{"identifiers":{"doi":f"10.1145/{1 if 'www25a' in url else 2}.{n}"}} for n in range(100)])
    rows,receipts=www._sigweb_proceedings(2025)
    assert not rows and receipts[-1]["reason"]=="truncated_at_100"

def test_official_short_arxiv_abstract_is_preserved_without_accepting_missing_text():
    import xml.etree.ElementTree as ET
    import pytest
    from recommend_service.channels.arxiv import parse_atom_entries
    from recommend_service.metadata import normalize,_assert_complete_preprint_rows
    from recommend_service.channels.runtime import metadata_field_present,abstract_is_real
    xml='<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>http://arxiv.org/abs/2603.29936v1</id><title>Do Papers with Question Titles Have Short Answers?</title><summary>Yes.................</summary><author><name>Example Author</name></author><published>2026-03-31T00:00:00Z</published><category term="cs.DL"/></entry></feed>'
    row=normalize(parse_atom_entries(ET.fromstring(xml))[0],"arxiv")
    assert not abstract_is_real(row["abstract"])
    _assert_complete_preprint_rows([row],source="arxiv")
    assert row["abstract"]=="Yes................."
    row["abstract"]="A different short answer"
    assert not metadata_field_present(row,"abstract")
    row["abstract"]=""
    assert not metadata_field_present(row,"abstract")
    with pytest.raises(RuntimeError):_assert_complete_preprint_rows([row],source="arxiv")

def test_www_registry_exhausts_pages_and_preserves_same_title_distinct_dois(monkeypatch,tmp_path):
    import requests
    from recommend_service.channels import www
    from recommend_service import storage
    monkeypatch.setattr(www,"METADATA_CACHE_ROOT",tmp_path/"metadata")
    monkeypatch.setattr(storage,"WORK_ROOT",tmp_path)
    pages=[
        [{"DOI":"10.1145/9.1","title":["Unrelated"],"author":[{"family":"Else"}]}],
        [{"DOI":"10.1145/1.1","title":["Same paper title"],"author":[{"given":"Jane","family":"Smith"}]}],
        [{"DOI":"10.1145/1.2","title":["Same paper title"],"author":[{"given":"John","family":"Jones"}]}],
    ];calls=[]
    def get(url,params,**kw):
        calls.append(params["cursor"]);page=pages[len(calls)-1]
        r=requests.Response();r.status_code=200;r.url=url
        r._content=json.dumps({"status":"ok","message-type":"work-list","message":{"total-results":3,"items":page,"next-cursor":str(len(calls))}}).encode();return r
    monkeypatch.setattr(www,"get",get)
    books={"10.1145/1":{"url":"https://www.sigweb.org/toc/fixture.html","title":"WWW Main Proceedings"}}
    rows,receipts=www._registered_proceedings(2025,books,[])
    assert calls==["*","1","2"]
    assert len(rows)==2 and {r["identifiers"]["doi"] for r in rows}=={"10.1145/1.1","10.1145/1.2"}
    assert rows[0]["authors"]!=rows[1]["authors"]
    assert receipts[0]["registry_query_total"]==receipts[0]["registry_scanned_count"]==3
    assert www._registered_proceedings(2025,books,[])[0]==rows and len(calls)==3

def test_www_registry_rejects_missing_official_export_members(monkeypatch,tmp_path):
    import requests,pytest
    from recommend_service.channels import www
    from recommend_service import storage
    monkeypatch.setattr(www,"METADATA_CACHE_ROOT",tmp_path/"metadata");monkeypatch.setattr(storage,"WORK_ROOT",tmp_path)
    def get(url,**kw):
        r=requests.Response();r.status_code=200;r.url=url;r._content=json.dumps({"status":"ok","message-type":"work-list","message":{"total-results":1,"items":[{"DOI":"10.1145/1.1","title":["A paper"],"author":[{"family":"Author"}]}]}}).encode();return r
    monkeypatch.setattr(www,"get",get)
    with pytest.raises(www.IncompleteCatalogError,match="omitted"):
        www._registered_proceedings(2025,{"10.1145/1":{"url":"https://www.sigweb.org/toc/fixture.html","title":"WWW Main"}},[{"identifiers":{"doi":"10.1145/1.2"}}])

def test_acm_uses_shared_arxiv_index_and_keeps_distinct_doi_matches(monkeypatch,tmp_path):
    import sqlite3
    from recommend_service.channels import acm_shared as acm
    monkeypatch.setattr(acm,"WORK_ROOT",tmp_path)
    monkeypatch.setattr(acm,"METADATA_CACHE_ROOT",tmp_path/"empty-private-staging")
    (tmp_path/"state").mkdir()
    db=sqlite3.connect(tmp_path/"state/index.sqlite3")
    db.execute("CREATE TABLE papers(source,title,payload,directory)")
    rows=[]
    for n,name in [(1,"Jane Smith"),(2,"John Jones")]:
        paper={"title":"A Shared: Scientific Title","authors":[name],"abstract":f"This is the verified abstract for study number {n}, describing its distinct method, evaluation, and scientific conclusions.","identifiers":{"doi":f"10.1145/1.{n}","arxiv_versioned_id":f"2601.0000{n}v1"}}
        db.execute("INSERT INTO papers VALUES(?,?,?,?)",("arxiv",paper["title"],json.dumps(paper),str(tmp_path/f"cache/preprints/arxiv/2026-01")))
        rows.append({"title":"A Shared Scientific Title","authors":[name],"abstract":"","identifiers":{"doi":f"10.1145/1.{n}"}})
    db.commit();db.close()
    acm._batch_local_arxiv_enrich(rows)
    assert "study number 1" in rows[0]["abstract"] and "study number 2" in rows[1]["abstract"]
    assert rows[0]["metadata"]["indexed_enrichment"][0]["arxiv_versioned_id"]=="2601.00001v1"
    assert acm._acm_checkpoint_path("www",2025,rows[0])!=acm._acm_checkpoint_path("www",2025,rows[1])

def test_acm_legacy_title_checkpoint_remains_reusable_only_for_matching_doi(monkeypatch,tmp_path):
    from recommend_service.channels import acm_shared as acm
    monkeypatch.setattr(acm,"DATA_ROOT",tmp_path)
    row={"title":"A Legacy Scientific Paper","year":2025,"venue":"WWW","identifiers":{"doi":"10.1145/1.1"}}
    path=acm._acm_stage_dir("www",2025)/(acm.stable_id("paper",acm.title_key(row["title"])).split(":",1)[1]+".json")
    path.parent.mkdir(parents=True)
    saved={**row,"abstract":"This is a previously verified official abstract that describes an independent scientific study, its methods, results, and limitations."}
    path.write_text(json.dumps({"schema_version":2,"venue_id":"www","year":2025,"title_key":acm.title_key(row["title"]),"doi":"10.1145/1.1","paper":saved}))
    assert acm._restore_acm_checkpoints("www","WWW",2025,[row])==1 and row["abstract"]==saved["abstract"]
    different={**row,"abstract":"","identifiers":{"doi":"10.1145/1.2"}}
    assert acm._restore_acm_checkpoints("www","WWW",2025,[different])==0 and different["abstract"]==""

def test_revision_bound_submission_title_variant_needs_strong_abstract_agreement():
    from recommend_service.channels.openreview_submissions import validate_fulltext_identity
    abstract=" ".join(f"scientificword{i}" for i in range(70))
    paper={"title":"Causal analysis of social bias in CLIP","abstract":abstract,"authors":[],
           "identifiers":{"openreview_id":"ExactNote"},"metadata":{"pdf_revision":"revision1"}}
    attempt={"kind":"openreview_authenticated_attachment","openreview_id":"ExactNote","pdf_revision":"revision1",
             "attachment_field":"pdf","revision_verified":True,"identity_evidence":{"type":"openreview_id","openreview_id":"ExactNote"}}
    text="CAUSAL ANALYSIS OF SOCIAL BIAS TOWARDS FACES IN CLIP\nAnonymous authors\nABSTRACT\n"+abstract+"\n1 INTRODUCTION\n"
    accepted,audit=validate_fulltext_identity(paper,text,attempt,False)
    assert accepted and not audit["front_matter_title_match"] and audit["title_variant"]["verified"]
    assert not validate_fulltext_identity(paper,text,{**attempt,"pdf_revision":"different"},False)[0]
    assert not validate_fulltext_identity(paper,text.replace(abstract,"An unrelated study with different methods and results"),attempt,False)[0]

def test_europepmc_short_cursor_delivery_restarts_original_query_once(monkeypatch,tmp_path):
    from recommend_service.channels import europepmc as epmc
    from recommend_service import storage
    monkeypatch.setattr(storage,"WORK_ROOT",tmp_path)
    path=tmp_path/"snapshot.json";path.write_text(json.dumps({"receipt":{}}));calls=[]
    spec={"query":"ISSN:1476-4687 OR ISSN:1095-9203","start_date":"2025-11-01","end_date":"2025-11-30"}
    def once(got):
        calls.append(dict(got))
        if len(calls)==1:raise RuntimeError("Europe PMC incomplete pagination: expected=495, fetched=460")
        return [],{"cache_path":str(path),"status":"complete","count":495}
    monkeypatch.setattr(epmc,"_fetch_metadata_once",once)
    rows,proof=epmc.fetch_metadata(spec)
    assert len(calls)==2 and calls[1]=={**spec,"_cache_policy":"refresh"}
    assert proof["snapshot_restart"]["attempts"]==1
    def always_fails(got):calls.append(got);raise RuntimeError("Europe PMC incomplete pagination")
    monkeypatch.setattr(epmc,"_fetch_metadata_once",always_fails)
    import pytest
    before=len(calls)
    with pytest.raises(RuntimeError):epmc.fetch_metadata(spec)
    assert len(calls)-before==2

def test_biorxiv_408_retries_the_same_cursor_with_bounded_shared_backoff(monkeypatch,tmp_path):
    import requests
    from recommend_service import http,storage
    monkeypatch.setattr(storage,"WORK_ROOT",tmp_path)
    monkeypatch.setattr(http,"HTTP_STATE_ROOT",tmp_path/"http")
    clock=[1000.0];waits=[];calls=[]
    monkeypatch.setattr(http.time,"time",lambda:clock[0])
    monkeypatch.setattr(http.time,"monotonic",lambda:clock[0])
    def sleep(delay):waits.append(delay);clock[0]+=delay
    monkeypatch.setattr(http.time,"sleep",sleep)
    def wire(url,**kwargs):
        calls.append(url);r=requests.Response();r.url=url;r.status_code=408 if len(calls)==1 else 200
        r._content=b'{"status":"ok"}';r._content_consumed=True
        r.headers.update({"Content-Type":"application/json","Retry-After":"2"})
        return r
    monkeypatch.setattr(http.requests,"get",wire)
    url="https://api.biorxiv.org/details/biorxiv/2026-04-01/2026-04-30/5340/json"
    result=http.get(url)
    assert result.status_code==200 and calls==[url,url] and sum(waits)==2.0
    assert result._taste_retry_history[0]["status_code"]==408

def test_neurips_title_variant_requires_canonical_file_authors_and_abstract():
    from recommend_service.channels.neurips import FULLTEXT_IDENTITY_VALIDATOR
    key="a"*32
    landing=f"https://proceedings.neurips.cc/paper_files/paper/2024/hash/{key}-Abstract-Conference.html"
    url=f"https://proceedings.neurips.cc/paper_files/paper/2024/file/{key}-Paper-Conference.pdf"
    abstract=" ".join(f"scientificword{i}" for i in range(70))
    paper={"title":"PrivAuditor: Benchmarking Data Protection Vulnerabilities in LLM Adaptation Techniques",
           "abstract":abstract,"authors":["Alice Smith","Bob Jones","Carol Brown"],"year":2024,
           "url":landing,"pdf_url":url,"metadata":{"detail_receipt":{"url":landing,"status_code":200}}}
    attempt={"kind":"neurips_official_pdf","requested_url":url,"url":url}
    text="PrivAuditor: Benchmarking Privacy Vulnerabilities in LLM Adaptation Techniques\nAlice Smith Bob Jones Carol Brown\nAbstract\n"+abstract+"\n1 Introduction\n"
    accepted,audit=FULLTEXT_IDENTITY_VALIDATOR(paper,text,attempt,False)
    assert accepted and audit["title_variant"]["verified"]
    assert not FULLTEXT_IDENTITY_VALIDATOR(paper,text,{**attempt,"url":url.replace(key,"b"*32)},False)[0]
    assert not FULLTEXT_IDENTITY_VALIDATOR(paper,text.replace(abstract,"Unrelated study"),attempt,False)[0]
    assert not FULLTEXT_IDENTITY_VALIDATOR({**paper,"authors":[]},text,attempt,False)[0]

def test_crossref_html_titles_and_constrained_registered_variants(monkeypatch):
    import requests
    from recommend_service.channels import acm_shared as acm
    items=[{"DOI":"10.1145/1.2","title":["Study of top-<i>k</i> scientific models"],"author":[{"given":"Jane","family":"Smith"},{"given":"John","family":"Jones"}],
            "event":{"acronym":"KDD '24","start":{"date-parts":[[2024,8,24]]}}}]
    def get(url,**kw):
        r=requests.Response();r.url=url;r.status_code=200;r._content=json.dumps({"message":{"items":items}}).encode();return r
    monkeypatch.setattr(acm,"get",get)
    def row(title,year=2024):return {"title":title,"authors":["Jane Smith","John Jones"],"year":year,"venue":"KDD"}
    exact=row("Study of top-k scientific models");acm._crossref_enrich(exact)
    assert exact["identifiers"]["doi"]=="10.1145/1.2"
    variant=row("Study of top-k scientific model");acm._crossref_enrich(variant)
    assert variant["identifiers"]["doi"]=="10.1145/1.2" and variant["metadata"]["official_title_variant_match"]["registered_title"]=="Study of top- k scientific models"
    wrong_year=row("Study of top-k scientific model",2025);acm._crossref_enrich(wrong_year)
    assert not wrong_year["identifiers"].get("doi")
    ambiguous=row("Study of top-k scientific model");items.append({**items[0],"DOI":"10.1145/1.3"});acm._crossref_enrich(ambiguous)
    assert not ambiguous["identifiers"].get("doi")

def test_iclr_public_catalog_filters_private_notes_and_fields(monkeypatch,tmp_path):
    from types import SimpleNamespace
    from recommend_service.channels import iclr
    from recommend_service import storage
    monkeypatch.setattr(iclr,"DATA_ROOT",tmp_path);monkeypatch.setattr(storage,"WORK_ROOT",tmp_path)
    body={"title":{"value":"A Public Scientific Paper"},"abstract":{"value":"This is a sufficiently detailed scientific abstract describing a research question, methodology, empirical validation, results, and limitations."},
          "authors":{"value":["Jane Smith"]},"venue":{"value":"ICLR 2026 Poster"}}
    public=SimpleNamespace(id="Public",readers=["everyone"],content=body)
    private=SimpleNamespace(id="Private",readers=["~Researcher1"],content=body)
    monkeypatch.setattr(iclr,"create_openreview_client",lambda **kw:SimpleNamespace(get_notes=lambda **kw:[public,private]))
    monkeypatch.setattr(iclr,"openreview_retry_history",lambda client:[])
    rows,proof=iclr.fetch_metadata({"years":[2026]})
    assert len(rows)==1 and rows[0]["identifiers"]["openreview_id"]=="Public" and rows[0]["metadata"]["public_note"]
    assert proof["excluded_nonpublic_count"]==1
    assert iclr._value({"value":["Restricted Author"],"readers":["~Researcher1"]}) is None
    assert not iclr._staged_page_ok({"schema_version":3,"venue_id":"ICLR.cc/2026/Conference","offset":0,"source_count":1,"papers":rows},"ICLR.cc/2026/Conference",0)

def test_authenticated_pdf_does_not_publish_private_openreview_attachments(monkeypatch):
    from types import SimpleNamespace
    from recommend_service import fulltext
    calls=[]
    note=SimpleNamespace(readers=["~Researcher1"],content={"pdf":{"value":"private.pdf"}})
    client=SimpleNamespace(get_note=lambda _:note,get_attachment=lambda **kw:calls.append(kw))
    monkeypatch.setattr(fulltext,"_openreview_client",lambda:(client,{"authenticated":True}))
    paper={"venue":"ICLR","identifiers":{"openreview_id":"Private"}}
    body,audit=fulltext._authenticated_openreview_pdf(paper)
    assert not body and audit["reason"]=="note_not_public" and not calls
    note.readers=["everyone"];note.content={"pdf":{"value":"private.pdf","readers":["~Researcher1"]}}
    body,audit=fulltext._authenticated_openreview_pdf(paper)
    assert not body and not calls

def test_acm_resume_recovers_enriched_doi_from_unchanged_official_title_pool(monkeypatch,tmp_path):
    from recommend_service.channels import acm_shared as acm
    from recommend_service import storage
    monkeypatch.setattr(acm,"DATA_ROOT",tmp_path);monkeypatch.setattr(storage,"WORK_ROOT",tmp_path)
    seed={"title":"A Stable Accepted Paper","authors":["Jane Smith","John Jones"],"url":"https://conference.example/accepted","venue":"KDD","year":2024,"identifiers":{}}
    saved={**seed,"identifiers":{"doi":"10.1145/1.2"},"abstract":"This verified abstract describes a complete scientific study, including its proposed method, controlled evaluation, results, and limitations."}
    acm._save_acm_checkpoint("kdd",2024,saved)
    resumed={**seed,"identifiers":{}}
    assert acm._restore_acm_checkpoints("kdd","KDD",2024,[resumed])==1
    assert resumed["identifiers"]["doi"]=="10.1145/1.2" and resumed["abstract"]==saved["abstract"]
    different={**seed,"authors":["Other Author"],"identifiers":{}}
    assert acm._restore_acm_checkpoints("kdd","KDD",2024,[different])==0
    acm._save_acm_checkpoint("kdd",2024,{**saved,"identifiers":{"doi":"10.1145/1.3"}})
    ambiguous={**seed,"identifiers":{}}
    assert acm._restore_acm_checkpoints("kdd","KDD",2024,[ambiguous])==0

def test_detail_workers_respect_destination_http_capacity(monkeypatch,tmp_path):
    import threading,time
    from recommend_service.channels import runtime
    from recommend_service import storage
    monkeypatch.setattr(runtime,"DATA_ROOT",tmp_path);monkeypatch.setattr(storage,"WORK_ROOT",tmp_path)
    monkeypatch.setattr(runtime,"concurrency_limit",lambda service:2)
    active=0;peak=0;lock=threading.Lock()
    def enrich(row):
        nonlocal active,peak
        with lock:active+=1;peak=max(active,peak)
        time.sleep(0.01)
        row["abstract"]="This is a valid scientific abstract describing the problem, research methods, empirical evaluations, findings, and important limitations."
        with lock:active-=1
    rows=[{"title":f"Scientific study {n}","url":f"https://neurips.cc/virtual/2026/poster/{n}","metadata":{"detail_error":"previous local slot timeout"}} for n in range(10)]
    stats=runtime.checkpointed_details({"venue_id":"neurips","years":[2026]},rows,adapter="fixture",enrich=enrich,workers=8)
    assert peak==2 and stats["completed"]==10 and stats["partial_saved"]==0
    assert all("detail_error" not in p["metadata"] for p in rows)

def test_journal_directory_alias_requires_each_article_title_and_issn(monkeypatch):
    import requests,pytest
    from recommend_service import journals
    from recommend_service.channels import europepmc
    article={"DOI":"10.1038/test","title":["A <i>scientific</i> result"],"author":[{"family":"Smith"}],
             "ISSN":["1548-7105"],"container-title":["Nature Methods"],"published":{"date-parts":[[2026,1,1]]}}
    def get(url,**kw):
        r=requests.Response();r.status_code=200;r.url=url
        data={"status":"ok","message":{"title":"Nature Chemical Biology","ISSN":["1548-7105","1552-4450"]}}
        if url.endswith("/works"):data={"status":"ok","message-type":"work-list","message":{"total-results":1,"items":[article]}}
        r._content=json.dumps(data).encode();return r
    monkeypatch.setattr(journals,"get",get);monkeypatch.setattr(journals,"_publisher_abstracts",lambda rows,source:{})
    monkeypatch.setattr(journals,"nature_types",lambda rows,source:None)
    monkeypatch.setattr(europepmc,"fetch_metadata",lambda spec:([],{}))
    spec={"journal":"nature-methods","start_date":"2026-01-01","end_date":"2026-01-31"}
    rows,proof=journals.fetch_metadata(spec)
    assert rows[0]["title"]=="A scientific result" and proof["article_journal_identity_verified"]
    assert proof["crossref_directory_title"]=="Nature Chemical Biology"
    article["container-title"]=["Nature Chemical Biology"]
    with pytest.raises(RuntimeError,match="container title"):journals.fetch_metadata(spec)

def test_governed_redirects_preserve_scoped_cookies_without_leaking_hosts(monkeypatch,tmp_path):
    from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
    import threading
    from recommend_service import http,storage
    monkeypatch.setattr(storage,"WORK_ROOT",tmp_path);monkeypatch.setattr(http,"HTTP_STATE_ROOT",tmp_path/"http")
    seen=[]
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):pass
        def do_GET(self):
            seen.append((self.path,self.headers.get("Cookie","")))
            if self.path=="/start":
                self.send_response(302);self.send_header("Set-Cookie","session=normal; Path=/")
                self.send_header("Location","/pdf");self.end_headers()
            elif self.path=="/pdf":
                self.send_response(200);self.end_headers()
                self.wfile.write(b"%PDF-fixture" if self.headers.get("Cookie")=="session=normal" else b"cookies_not_supported")
            elif self.path=="/foreign":
                self.send_response(302);self.send_header("Set-Cookie","secret=host-only; Path=/")
                self.send_header("Location",f"http://localhost:{self.server.server_port}/check");self.end_headers()
            else:self.send_response(200);self.end_headers();self.wfile.write(b"done")
    server=ThreadingHTTPServer(("127.0.0.1",0),Handler);thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    try:
        base=f"http://127.0.0.1:{server.server_port}"
        assert http.get(base+"/start").content==b"%PDF-fixture"
        http.get(base+"/foreign")
        assert seen[-1]==("/check","")
        assert seen[2]==("/foreign","")  # Separate calls have separate cookie jars.
    finally:server.shutdown();server.server_close();thread.join(timeout=2)

def test_complete_author_identity_handles_name_order_without_surname_only_matches():
    from recommend_service.channels.acm_shared import _complete_author_names_match
    assert _complete_author_names_match(["Zhao Zhuo","Xie Zhiwen","Huang Xiangji"],["Zhuo Zhao","Zhiwen Xie","Jimmy Xiangji Huang"])
    assert not _complete_author_names_match(["Alice Smith","Bob Jones"],["Alan Smith","Ben Jones"])
    assert not _complete_author_names_match(["Smith","Jones"],["Alice Smith","Bob Jones"])
    assert not _complete_author_names_match(["Alice Smith","Alice Smith"],["Alice Smith","Alice Smith"])

def test_crossref_author_fallback_uses_existing_venue_variant_policy(monkeypatch):
    import requests
    from recommend_service.channels import acm_shared as acm
    authors=[{"given":"Jane","family":"Smith"},{"given":"John","family":"Jones"},{"given":"Alice","family":"Brown"}]
    paper={"title":"The Old Accepted Paper Title","authors":["Jane Smith","John Jones","Alice Brown"],"venue":"SIGIR","year":2024}
    calls=[]
    def get(url,params,**kw):
        calls.append(params)
        items=[] if "query.title" in params else [{"DOI":"10.1145/1.2","title":["A Revised Publication Title"],"author":authors,"event":{"acronym":"SIGIR 2024","start":{"date-parts":[[2024,7,14]]}}}]
        r=requests.Response();r.status_code=200;r.url=url;r._content=json.dumps({"message":{"items":items}}).encode();return r
    monkeypatch.setattr(acm,"get",get)
    acm._crossref_enrich(paper,allow_title_variants=True,complete_author_only_min_count=3)
    assert len(calls)==2 and paper["identifiers"]["doi"]=="10.1145/1.2"
    assert paper["title"]=="The Old Accepted Paper Title" and paper["metadata"]["official_title_variant_match"]

def test_pdf_author_affiliation_suffix_needs_matching_full_name_and_marker():
    from recommend_service.fulltext import _identity_ok
    paper={"title":"Determining Insolvency Regions in Banks","authors":["Nader Karimi","Davood Ahmadian"]}
    text="Determining Insolvency Regions in Banks\nNader Karimia, Davood Ahmadianb,*\naFaculty of Mathematics\nbFaculty of Sciences\nAbstract\n"
    assert _identity_ok(paper,text)
    assert not _identity_ok(paper,text.replace("aFaculty","Faculty").replace("bFaculty","Faculty"))
    assert not _identity_ok(paper,text.replace("Nader","Another").replace("Davood","Different"))

def test_publisher_pdf_links_require_exact_doi_and_main_document(monkeypatch):
    import requests
    from recommend_service.channels import journal
    doi="10.1038/s41467-fixture";url="https://www.nature.com/articles/s41467-fixture"
    html=f'<meta name="citation_doi" content="{doi}"><a href="/articles/s41467-fixture_reference.pdf">Download PDF</a><a href="/supplement/other.pdf">Download PDF</a><a href="/articles/another.pdf">Download PDF</a><a href="https://outside.example/paper.pdf">Download PDF</a>'
    def get(*args,**kw):
        r=requests.Response();r.status_code=200;r.url=url;r._content=html.encode();return r
    monkeypatch.setattr(journal,"get",get)
    paper={"title":"A <i>real</i> paper","pdf_url":url+".pdf","identifiers":{"doi":doi},"metadata":{"journal_source":"nature-communications"}}
    resolved=journal.resolve_paper(paper)
    assert resolved["pdf_url"]==url+"_reference.pdf" and resolved["title"]=="A real paper"
    assert resolved["metadata"]["publisher_pdf_links"]["links"]==[url+"_reference.pdf"]
    assert paper["pdf_url"]==url+".pdf"
    html=html.replace(doi,"10.1038/wrong")
    assert journal.resolve_paper(paper)["pdf_url"]==paper["pdf_url"]

def test_neurips_location_redirects_keep_exact_event_identity():
    from recommend_service.channels.neurips import _same_virtual_poster
    assert _same_virtual_poster("https://neurips.cc/virtual/2026/poster/123",2026,"123")
    assert _same_virtual_poster("https://neurips.cc/virtual/2026/loc/sydney/poster/123",2026,"123")
    assert not _same_virtual_poster("https://neurips.cc/virtual/2026/loc/sydney/poster/124",2026,"123")
    assert not _same_virtual_poster("https://neurips.cc/virtual/2025/poster/123",2026,"123")
    assert not _same_virtual_poster("https://unrelated.example/virtual/2026/poster/123",2026,"123")

def test_cikm_program_keeps_papers_separate_from_event_descriptions():
    import pytest
    from recommend_service.channels.cikm import _program_rows
    node='<div class="paper" data-pid="p1"><span class="badge">FULL</span><a class="ptitle" href="https://doi.org/10.1145/1.2">A Scientific Paper</a><div class="pauth"><span class="au">Jane Smith</span><span class="aff">Example University</span></div><div class="abstxt">A real abstract.</div></div>'
    event='<div class="paper" data-pid="w1"><span class="badge">WORKSHOP</span><span class="ptitle">A Workshop Event</span><div class="abstxt">Event description</div></div>'
    rows,proof=_program_rows(node+event,"https://conference.example/program/",2026)
    assert len(rows)==1 and rows[0]["authors"]==["Jane Smith"] and rows[0]["metadata"]["publication_status"]=="accepted"
    assert proof["program_entry_count"]==2 and proof["excluded_nonpublication_program_items"]=={"WORKSHOP":1}
    with pytest.raises(Exception,match="lacks its declared DOI"):_program_rows(node.replace("https://doi.org/10.1145/1.2",""),"https://conference.example/program/",2026)

def test_journal_consortium_layout_requires_exact_doi_and_strong_title():
    from recommend_service.channels.journal import validate
    paper={"title":"A Prospective Benchmark of Scientific Prediction","authors":["Jane Smith"],
           "pdf_url":"https://www.nature.com/articles/test.pdf","identifiers":{"doi":"10.1038/test"}}
    attempt={"kind":"journal_official_pdf","requested_url":paper["pdf_url"],"url":paper["pdf_url"]}
    text="Nature Example\nhttps://doi.org/10.1038/test\nA Prospective Benchmark of Scientific Prediction\nAbstract\nThe consortium authors are printed at the end of this paper."
    accepted,audit=validate(paper,text,attempt,False)
    assert accepted and audit["front_matter_doi_match"] and not audit["baseline_title_author_ok"]
    assert not validate(paper,text.replace("10.1038/test","10.1038/other"),attempt,False)[0]
    assert not validate(paper,text.replace(paper["title"],"An Unrelated Research Result"),attempt,False)[0]

def test_acm_pdf_lookup_resolves_doi_despite_complete_abstract(monkeypatch):
    from recommend_service.channels import acm_shared as acm,sigir,kdd
    original={"title":"P107 · A Scientific Retrieval Paper","abstract":"Already complete abstract",
              "authors":["Jane Smith"],"metadata":{"official_program_source":"https://conference.example/program.pdf"},"identifiers":{}}
    def enrich(row,**kwargs):
        assert row["abstract"]=="Already complete abstract" and row["title"]=="A Scientific Retrieval Paper"
        row["identifiers"]["doi"]="10.1145/1.2";row["pdf_url"]="https://dl.acm.org/doi/pdf/10.1145/1.2"
    monkeypatch.setattr(acm,"_crossref_enrich",enrich)
    resolved=sigir.CHANNEL.fulltext.resolve_paper(original)
    assert resolved["identifiers"]["doi"]=="10.1145/1.2" and original["identifiers"]=={}
    assert resolved["metadata"]["original_program_title"]==original["title"]
    assert kdd.CHANNEL.fulltext.resolve_paper

def test_bibliographic_index_reuses_matching_journal_doi_acquisition(monkeypatch):
    from recommend_service.channels import europepmc,journal
    seen=[]
    def resolve(paper):seen.append(paper);return paper
    monkeypatch.setattr(journal,"resolve_paper",resolve)
    paper={"channel":"europepmc","venue":"Nature","title":"An indexed paper","identifiers":{"doi":"10.1038/test","europepmc_id":"MED/123"},"metadata":{"is_preprint":False},"url":"https://europepmc.org/article/MED/123"}
    result=europepmc.resolve_fulltext_paper(paper)
    assert result["channel"]=="journal" and result["pdf_url"]=="https://www.nature.com/articles/test.pdf"
    assert result["metadata"]["resolved_from_index"]["europepmc_id"]=="MED/123"
    assert paper["channel"]=="europepmc" and "journal_source" not in paper["metadata"]
    wrong={**paper,"venue":"Unrelated Journal"}
    assert europepmc.resolve_fulltext_paper(wrong)==wrong and len(seen)==1

def test_review_line_numbers_do_not_consume_the_front_matter_window():
    from recommend_service.fulltext import _best_full_text_title,_identity_ok
    paper={"title":"A Scientific Paper on Reliable Learning","authors":["Jane Smith"]}
    numbers="\n".join(f"{i:03d}" for i in range(60))
    text=numbers+"\nA Scientific Paper on Reliable Learning\nJane Smith\nAbstract\n"
    assert _identity_ok(paper,text) and _best_full_text_title(paper,text)[1]==1.0
    assert not _identity_ok(paper,text.replace(paper["title"],"A Different Unrelated Scientific Paper"))

def test_openreview_attachment_error_preserves_transport_retry_evidence(monkeypatch):
    from recommend_service import fulltext,http
    exc=http.ServiceRequestDeferred("openreview request deferred for persisted cooldown")
    exc._taste_retry_history=[{"status_code":429,"path":"/login","method":"POST","retry_after_seconds":40}]
    def client():raise exc
    monkeypatch.setattr(fulltext,"_openreview_client",client)
    body,audit=fulltext._authenticated_openreview_pdf({"venue":"ICLR","identifiers":{"openreview_id":"Public"}})
    assert not body and audit["retry_history"]==exc._taste_retry_history

def test_publisher_declared_pdf_without_printed_doi_requires_complete_source_chain():
    import copy
    from recommend_service.channels.journal import validate
    from recommend_service.fulltext import _identity_ok
    for source,doi,page,pdf in [
        ("nature-methods","10.1038/example","https://www.nature.com/articles/example","https://www.nature.com/articles/example.pdf"),
        ("science","10.1126/science.example","https://www.science.org/doi/10.1126/science.example","https://www.science.org/doi/pdf/10.1126/science.example"),
    ]:
        paper={"title":"A Scientific Commentary on Measurement","authors":[],"identifiers":{"doi":doi},"pdf_url":pdf,
               "metadata":{"journal_source":source,"publisher_pdf_links":{"doi_verified":True,"url":page,"links":[pdf]}}}
        attempt={"kind":"journal_official_pdf","requested_url":pdf,"url":pdf}
        text=paper["title"]+"\nA short editorial with no printed DOI."
        ok,audit=validate(paper,text,attempt,_identity_ok(paper,text))
        assert ok and audit["publisher_declared_doi_bound_pdf"] and not audit["front_matter_doi_match"]
        for changed in [
            {**attempt,"url":"https://repository.example/other.pdf"},
            {**attempt,"url":pdf.replace("example","wrong")},
        ]:assert not validate(paper,text,changed,True)[0]
        for field,value in [("doi_verified",False),("url",page+"-wrong"),("links",[])]:
            wrong=copy.deepcopy(paper);wrong["metadata"]["publisher_pdf_links"][field]=value
            assert not validate(wrong,text,attempt,True)[0]
        wrong=copy.deepcopy(paper);wrong["metadata"]["publisher_pdf_links"]["links"].append("https://repository.example/other.pdf")
        assert not validate(wrong,text,{**attempt,"url":"https://repository.example/other.pdf"},True)[0]
        assert not validate(paper,"An Unrelated Scientific Commentary",attempt,False)[0]
        assert not validate(paper,text,attempt,False)[0]
        with_author={**paper,"authors":["Jane Smith"]}
        assert not validate(with_author,text,attempt,_identity_ok(with_author,text))[0]
        assert validate(with_author,text+"\nJane Smith",attempt,_identity_ok(with_author,text+"\nJane Smith"))[0]

def test_pdf_title_discretionary_hyphens_join_wrapped_words_only():
    from recommend_service.fulltext import _best_full_text_title,_title_tokens,_identity_ok
    paper={"title":"Mapping microtomography and ultrasonography","authors":["Jane Smith"]}
    text="Research briefing\nMapping micro\u00ad\ntomography and ultra\u00adsonography\nJane Smith\nAbstract\nA technical overview."
    assert _best_full_text_title(paper,text)[1]==1.0 and _identity_ok(paper,text)
    assert _title_tokens("high-throughput")=={"high","throughput"}
    assert not _identity_ok(paper,text.replace("tomography","scopy"))

def test_publisher_multicolumn_title_uses_layout_not_reference_body(tmp_path):
    import copy
    import pymupdf as fitz
    from recommend_service.fulltext import _validate_pdf_content
    page="https://www.nature.com/articles/example";pdf=page+".pdf"
    paper={"channel":"journal","title":"Identifying Scientific Signals Reliably","authors":["Jane Smith"],
           "pdf_url":pdf,"identifiers":{"doi":"10.1038/example"},
           "metadata":{"journal_source":"nature","publisher_pdf_links":{"doi_verified":True,"url":page,"links":[pdf]}}}
    def document(heading):
        doc=fitz.open();p=doc.new_page(width=850,height=900)
        p.insert_text((35,35),"\n".join(["Measurements from this scientific study were examined carefully."]*45),fontsize=10)
        p.insert_text((430,50),"Identifying Scientific\nSignals Reliably",fontsize=20 if heading else 10)
        p.insert_text((430,120),"Jane Smith",fontsize=10)
        result=doc.tobytes();doc.close();return result
    attempt={"kind":"journal_official_pdf","requested_url":pdf,"url":pdf}
    text,path,audit=_validate_pdf_content(paper,document(True),tmp_path,dict(attempt))
    assert path and audit["accepted"] and audit["identity_audit"]["publisher_layout"]["page"]==1
    assert not audit["identity_audit"]["baseline_title_author_ok"]
    import hashlib
    from recommend_service import fulltext
    text_path=tmp_path/'paper.txt';text_path.write_text(text)
    payload={'channel':'journal','schema_version':1,'paper':paper,'full_text_available':True,'text_kind':'pdf',
             'text_path':str(text_path),'text_sha256':hashlib.sha256(text_path.read_bytes()).hexdigest(),
             'pdf_path':str(path),'pdf_sha256':hashlib.sha256(path.read_bytes()).hexdigest(),'attempts':{'pdf':[audit]}}
    assert fulltext._payload_files_valid(paper,payload,allowed_roots=[tmp_path])
    assert not _validate_pdf_content(paper,document(False),tmp_path,dict(attempt))[1]
    wrong=copy.deepcopy(paper);wrong["metadata"]["publisher_pdf_links"]["doi_verified"]=False
    assert not _validate_pdf_content(wrong,document(True),tmp_path,dict(attempt))[1]
    wrong={**paper,"authors":["Bob Jones"]}
    assert not _validate_pdf_content(wrong,document(True),tmp_path,dict(attempt))[1]


def test_layout_recovery_survives_full_acquisition(monkeypatch, tmp_path):
    import pymupdf as fitz
    from recommend_service import fulltext, storage
    monkeypatch.setattr(storage, "WORK_ROOT", tmp_path)
    page_url = "https://www.nature.com/articles/example"
    pdf_url = page_url + ".pdf"
    paper = {"channel": "journal", "title": "Identifying Scientific Signals Reliably", "authors": ["Jane Smith"],
             "pdf_url": pdf_url, "identifiers": {"doi": "10.1038/example"},
             "metadata": {"journal_source": "nature", "publisher_pdf_links": {"doi_verified": True, "url": page_url, "links": [pdf_url]}}}
    doc = fitz.open(); page = doc.new_page(width=850, height=900)
    page.insert_text((35,35), "\n".join(["Measurements from this scientific study were examined carefully."]*45), fontsize=10)
    page.insert_text((430,50), "Identifying Scientific\nSignals Reliably", fontsize=20)
    page.insert_text((430,120), "Jane Smith", fontsize=10)
    content = doc.tobytes(); doc.close()
    def download(paper, folder):
        text, path, attempt = fulltext._validate_pdf_content(paper, content, folder,
            {"kind": "journal_official_pdf", "requested_url": pdf_url, "url": pdf_url})
        return text, path, [attempt]
    monkeypatch.setattr(fulltext, "_download_pdf", download)
    result = fulltext._acquire_with_bounded_requests(paper, tmp_path / "paper")
    assert result["full_text_available"] and result["identity_audit"]["publisher_layout"]["accepted"]


def test_conflicting_explicit_doi_rejected_even_when_title_author_match():
    from recommend_service.channels.fulltext_common import identity_validator
    validator = identity_validator("test", identifiers=("doi",), official_hosts=("publisher.example",),
                                   official_candidate_kinds=("test_pdf",), fallback_routes=())
    paper = {"identifiers": {"doi": "10.1234/right"}}
    attempt = {"kind": "test_pdf", "url": "https://publisher.example/paper.pdf", "doi": "10.1234/wrong"}
    accepted, audit = validator(paper, "A matching title and author", attempt, True)
    assert not accepted and audit["identifier_conflicts"]["doi"]["observed"] == "10.1234/wrong"
    attempt.pop("doi")
    accepted, audit = validator(paper, "A matching title\nDOI: 10.1234/wrong\nAbstract", attempt, True)
    assert not accepted and "front_matter_doi" in audit["identifier_conflicts"]
    attempt['url']='https://publisher.example/article-pdf/doi/10.1234/right/1234/right.pdf'
    assert validator(paper,'A matching title\nDOI: 10.1234/right\nAbstract',attempt,True)[0]
    attempt['url']='https://publisher.example/article-pdf/doi/10.1234/wrong/1234/wrong.pdf'
    assert not validator(paper,'A matching title\nDOI: 10.1234/right\nAbstract',attempt,True)[0]


def test_openreview_attachment_redirect_ids_are_case_sensitive():
    from recommend_service.channels import iclr
    paper={'channel':'iclr','identifiers':{'openreview_id':'aBc123'}}
    attempt={'kind':'iclr_openreview_pdf','requested_url':'https://openreview.net/pdf?id=aBc123',
             'url':'https://openreview.net/pdf?id=aBc123'}
    assert iclr.CHANNEL.validate_fulltext_identity(paper,'Matching title and authors',attempt,True)[0]
    for changed in [
        {'url':'https://openreview.net/pdf?id=AbC123'},
        {'url':'https://openreview.net/pdf?id=otherNote'},
        {'openreview_id':'AbC123'},
        {'identity_evidence':{'type':'openreview_id','openreview_id':'AbC123'}},
    ]:
        accepted,audit=iclr.CHANNEL.validate_fulltext_identity(paper,'Matching title and authors',{**attempt,**changed},True)
        assert not accepted and audit['identifier_conflicts']


@pytest.mark.parametrize('kind,suffix',[('biorxiv_official_pdf','.full.pdf'),('biorxiv_official_html','.full')])
def test_rxiv_version_suffix_is_not_a_doi_conflict_but_redirect_version_is(kind,suffix):
    from recommend_service import fulltext
    from recommend_service.channels.fulltext_common import explicit_identifier_conflicts
    doi='10.64898/2026.06.03.729735'
    paper={'channel':'biorxiv','title':'Language Modeling Materializes a World Model of Protein Biology','authors':['Salvatore Candido'],
           'identifiers':{'doi':doi,'biorxiv_version':'1'}}
    text=paper['title']+'\nSalvatore Candido\nDOI: '+doi+'\nAbstract\nScientific results.'
    url='https://www.biorxiv.org/content/'+doi+'v1'+suffix
    attempt={'kind':kind,'requested_url':url,'url':url}
    assert fulltext._identity_validation(paper,text,attempt)[0]
    for final in [url.replace('v1','v2'),url.replace('729735','729736')]:
        accepted,audit=fulltext._identity_validation(paper,text,{**attempt,'url':final})
        assert not accepted and audit['identifier_conflicts']
    medrxiv={**attempt,'requested_url':url.replace('biorxiv.org','medrxiv.org'),'url':url.replace('biorxiv.org','medrxiv.org')}
    assert not explicit_identifier_conflicts(paper,text,medrxiv)
    assert explicit_identifier_conflicts(paper,text,{**medrxiv,'url':medrxiv['url'].replace('v1','v2')})
    # A similarly spelled suffix on another publisher must remain a DOI conflict.
    unrelated={**attempt,'url':'https://publisher.example/doi/pdf/'+doi+'v1.full.pdf'}
    assert explicit_identifier_conflicts(paper,text,unrelated)['doi_locator']


def test_arxiv_redirect_version_must_match_native_or_delegated_identity():
    from recommend_service import fulltext
    from recommend_service.channels.fulltext_common import explicit_identifier_conflicts
    paper={'channel':'arxiv','title':'A Scientific Article','authors':['Jane Smith'],
           'identifiers':{'arxiv_id':'2411.14199','arxiv_versioned_id':'2411.14199v1'}}
    text='A Scientific Article\nJane Smith\nAbstract\nScientific results.'
    attempt={'kind':'arxiv_official_pdf','requested_url':'https://arxiv.org/pdf/2411.14199v1','url':'https://arxiv.org/pdf/2411.14199v1'}
    assert fulltext._identity_validation(paper,text,attempt)[0]
    assert not fulltext._identity_validation(paper,text,{**attempt,'url':'https://arxiv.org/pdf/2411.14199v2'})[0]
    delegated={'identifiers':{'doi':'10.1234/article'}}
    evidence={'type':'arxiv_identity','arxiv_versioned_id':'2411.14199v1','doi':'10.1234/article'}
    assert explicit_identifier_conflicts(delegated,text,{**attempt,'identity_evidence':evidence,'url':'https://arxiv.org/pdf/2411.14199v2'})['arxiv_version_locator']


@pytest.mark.parametrize('mode',['shared_cache','run_resume'])
def test_cached_document_carries_current_retraction_metadata_without_mutation(monkeypatch,tmp_path,mode):
    import copy
    from recommend_service import fulltext,storage
    monkeypatch.setattr(storage,'WORK_ROOT',tmp_path)
    old={'channel':'biorxiv','title':'A scientific paper','identifiers':{'doi':'10.1101/example','biorxiv_version':'1'},
         'published':'2025-01-01','metadata':{'is_retracted':False}}
    current=copy.deepcopy(old)
    current.update(published='2025-01-02')
    current['metadata'].update(is_retracted=True,corrections={'notice':'10.1101/correction'},publication_dates=[{'kind':'online','value':'2025-01-02'}])
    document=tmp_path/'document.txt';document.write_text('Unchanged verified document bytes')
    payload={'paper':old,'status':'ready','full_text_available':True,'text_path':str(document),'text_sha256':fulltext._file_sha256(document),
             'attempts':{'pdf':[{'accepted':True,'url':'https://www.biorxiv.org/content/10.1101/examplev1.full.pdf'}]}}
    frozen=copy.deepcopy(payload)
    run=tmp_path/'run';storage.write_json(run/'run.json',{'run_id':'run'})
    if mode=='run_resume':
        storage.write_json(run/'papers/0001/acquisition.json',payload)
        monkeypatch.setattr(fulltext,'_payload_files_valid',lambda paper,result,**kw:bool(result))
        monkeypatch.setattr(fulltext,'cached',lambda *a:pytest.fail('Valid run document should be reused'))
    else:
        monkeypatch.setattr(fulltext,'cached',lambda *a:payload)
    monkeypatch.setattr(fulltext,'acquire',lambda *a:pytest.fail('Do not download unchanged valid cached bytes'))
    result=fulltext.acquire_many([current],run,1)['items'][0]
    assert result['paper']['metadata']['is_retracted'] is True
    assert result['paper']['metadata']['corrections']==current['metadata']['corrections']
    assert result['paper']['published']=='2025-01-02'
    assert result['document_paper']==old
    assert result['text_sha256']==frozen['text_sha256'] and result['attempts']==frozen['attempts']
    result['paper']['metadata']['corrections']['notice']='changed locally'
    assert payload==frozen and current['metadata']['corrections']['notice']=='10.1101/correction'
    assert fulltext._file_sha256(document)==frozen['text_sha256']


def test_discovered_public_pdf_requires_source_doi_link_and_pdf_identity(monkeypatch, tmp_path):
    import copy
    import hashlib

    import pymupdf as fitz
    import requests
    from recommend_service import fulltext, storage
    monkeypatch.setattr(storage, "WORK_ROOT", tmp_path)
    monkeypatch.setattr(fulltext, "cooldown_remaining", lambda service: 0)
    source_url = "https://university.example/papers/study"
    pdf_url = "https://university.example/files/study.pdf"
    paper = {"channel": "europepmc", "title": "Reliable Scientific Findings", "authors": ["Jane Smith"],
             "url": "https://europepmc.org/article/MED/1", "identifiers": {"doi": "10.1234/study", "europepmc_id": "MED/1"},
             "metadata": {"public_fulltext_candidates": [{"url": pdf_url, "source_url": source_url, "doi": "10.1234/study"}]}}
    doc = fitz.open(); page = doc.new_page(width=800, height=1000)
    page.insert_text((35,35), paper["title"] + "\nJane Smith\nDOI: 10.1234/study\nAbstract\n" + "\n".join(["Measurements and independent experiments support these findings."]*45), fontsize=10)
    content = doc.tobytes(); doc.close()
    html = '<meta name="citation_doi" content="10.1234/study"><a href="/files/study.pdf">Manuscript PDF</a>'
    calls = []
    def get(url, **kwargs):
        calls.append(url)
        result = requests.Response(); result.status_code = 200; result.url = url
        result._content = html.encode() if url == source_url else content
        return result
    monkeypatch.setattr(fulltext, "get", get)
    result = fulltext._acquire_with_bounded_requests(paper, tmp_path / "article")
    assert result["full_text_available"] and calls == [source_url, pdf_url]
    assert result["identity_audit"]["public_source_verified"]
    result["text_sha256"] = fulltext._file_sha256(Path(result["text_path"]))
    result["pdf_sha256"] = fulltext._file_sha256(Path(result["pdf_path"]))
    assert fulltext._payload_files_valid(paper, result, allowed_roots=[tmp_path])
    source_path = Path(result["attempts"]["pdf"][-1]["public_source"]["source_path"])
    source_path.write_text(html.replace("study.pdf", "wrong.pdf"))
    assert not fulltext._payload_files_valid(paper, result, allowed_roots=[tmp_path])
    wrong = copy.deepcopy(paper); wrong["metadata"]["public_fulltext_candidates"][0]["doi"] = "10.1234/wrong"
    assert fulltext._public_pdf_candidates(wrong, tmp_path)[0] == []
    assert not fulltext._public_page_binding(html.replace("10.1234/study", "10.1234/wrong"), source_url, pdf_url, "10.1234/study")
    assert not fulltext._public_page_binding(html, source_url, pdf_url + "-other", "10.1234/study")
    for url in ["file:///secret", "http://localhost/a", "https://127.0.0.1/a", "https://example.org/a?api_key=secret"]:
        with pytest.raises(ValueError): fulltext._public_url(url)


@pytest.mark.parametrize('target', ['https://127.0.0.1/private', 'https://private-dns.example/private'])
def test_public_ingress_redirect_is_rejected_before_private_request(monkeypatch, tmp_path, target):
    import socket, requests
    from contextlib import nullcontext
    from recommend_service import fulltext, http
    public_url='https://publisher.example/article'
    monkeypatch.setattr(http,'request_slot',lambda *a,**kw:nullcontext())
    monkeypatch.setattr(http,'_record_response',lambda *a,**kw:None)
    monkeypatch.setattr(socket,'getaddrinfo',lambda host,*a,**kw:[(socket.AF_INET,socket.SOCK_STREAM,6,'',('10.0.0.5' if host=='private-dns.example' else '93.184.216.34',443))])
    calls=[]
    def wire(url,**kwargs):
        calls.append(url)
        response=requests.Response();response.url=url;response.status_code=302
        response.headers['Location']=target;response._content=b'';response._content_consumed=True
        return response
    monkeypatch.setattr(http.requests,'get',wire)
    with pytest.raises(ValueError,match='private addresses|public addresses'):
        http.get(public_url,url_validator=fulltext._public_request_url)
    assert calls==[public_url]


def test_public_ingress_initial_private_dns_is_rejected_before_request(monkeypatch):
    import socket
    from contextlib import nullcontext
    from recommend_service import fulltext,http
    monkeypatch.setattr(http,'request_slot',lambda *a,**kw:nullcontext())
    monkeypatch.setattr(socket,'getaddrinfo',lambda *a,**kw:[(socket.AF_INET,socket.SOCK_STREAM,6,'',('192.168.0.2',443))])
    monkeypatch.setattr(http.requests,'get',lambda *a,**kw:pytest.fail('Private DNS destination must not be fetched'))
    with pytest.raises(ValueError,match='public addresses'):
        http.get('https://private-dns.example/article',url_validator=fulltext._public_request_url)
def test_indexed_journal_resolution_prefers_issn_and_handles_registered_names(monkeypatch):
    import copy
    from recommend_service.channels import europepmc,journal
    monkeypatch.setattr(journal,"resolve_paper",lambda paper:paper)
    item={"source":"MED","id":"12345","title":"Indexed Scientific Paper","pubYear":"2026","doi":"10.1126/science.example",
          "journalInfo":{"journal":{"title":"Science (New York, N.Y.)","issn":"0036-8075","essn":"1095-9203"}}}
    row=europepmc._record(item)
    assert row["metadata"]["journal_issns"]==["0036-8075","1095-9203"]
    assert europepmc.resolve_fulltext_paper(row)["channel"]=="journal"
    old=copy.deepcopy(row);old["metadata"].pop("journal_issns")
    assert europepmc.resolve_fulltext_paper(old)["metadata"]["journal_source"]=="science"
    wrong=copy.deepcopy(row);wrong["metadata"]["journal_issns"]=["0000-0000"]
    assert europepmc.resolve_fulltext_paper(wrong)==wrong
    different_spelling={**row,"venue":"An indexed display name"}
    assert europepmc.resolve_fulltext_paper(different_spelling)["metadata"]["journal_source"]=="science"
    wrong=copy.deepcopy(old);wrong["venue"]="Science Advances"
    assert europepmc.resolve_fulltext_paper(wrong)==wrong

def test_journal_html_scripts_preserve_attached_formula_identity(monkeypatch):
    from recommend_service.channels import journal
    def no_page(*a,**kw):raise RuntimeError("No network in fixture")
    monkeypatch.setattr(journal,"get",no_page)
    paper={"title":"A Si <sub>5</sub> ring and an x <sup>2</sup> model", "identifiers":{"doi":"10.1126/science.example"},"metadata":{"journal_source":"science"}}
    assert journal.resolve_paper(paper)["title"]=="A Si5 ring and an x2 model"

def test_journal_appended_citation_page_binds_doi_to_front_title_and_authors(tmp_path):
    import pymupdf as fitz
    from recommend_service.fulltext import _validate_pdf_content
    title="A Scientific Investigation of Reliable Measurements";doi="10.1126/science.example";url="https://www.science.org/doi/pdf/"+doi+"?download=true"
    paper={"channel":"journal","title":title,"authors":["Jane Smith"],"pdf_url":url,"identifiers":{"doi":doi},"metadata":{"journal_source":"science"}}
    def document(front_title=title,last_title=title,last_doi=doi):
        doc=fitz.open();p=doc.new_page(width=800,height=1000)
        p.insert_text((35,35),front_title+"\nJane Smith\nAbstract\n"+"\n".join(["Measurements in this scientific study were examined carefully."]*45),fontsize=10)
        for _ in range(6):
            middle=doc.new_page(width=800,height=1000)
            middle.insert_text((35,35),"\n".join(["Measurements in this scientific study were examined carefully."]*45),fontsize=10)
        last=doc.new_page();last.insert_text((35,35),last_title+"\nJane Smith\nDOI: "+last_doi+"\nView the article online",fontsize=10)
        result=doc.tobytes();doc.close();return result
    attempt={"kind":"journal_official_pdf","requested_url":url,"url":url}
    _,path,audit=_validate_pdf_content(paper,document(),tmp_path,dict(attempt))
    assert path and audit["identity_audit"]["publisher_citation_page"]["accepted"]
    for content in [document(front_title="An Unrelated Research Article"),document(last_title="An Unrelated Research Article"),document(last_doi="10.1126/science.wrong")]:
        assert not _validate_pdf_content(paper,content,tmp_path,dict(attempt))[1]
    assert not _validate_pdf_content(paper,document(),tmp_path,{**attempt,"url":"https://www.science.org/doi/pdf/10.1126/science.wrong"})[1]


def test_iclr_refresh_does_not_reuse_old_staged_catalog(monkeypatch,tmp_path):
    from types import SimpleNamespace
    from recommend_service.channels import iclr
    from recommend_service import storage
    monkeypatch.setattr(storage,'WORK_ROOT',tmp_path)
    monkeypatch.setattr(iclr,'DATA_ROOT',tmp_path)
    monkeypatch.setattr(iclr,'_staged_page_ok',lambda *a:True)
    monkeypatch.setattr(iclr,'read_json',lambda *a:{'papers':[],'raw_source_count':0})
    calls=[]
    def get_notes(**kw):calls.append(kw);return []
    monkeypatch.setattr(iclr,'create_openreview_client',lambda **kw:SimpleNamespace(get_notes=get_notes))
    monkeypatch.setattr(iclr,'openreview_retry_history',lambda *a:[])
    monkeypatch.setattr(iclr,'openreview_settings',lambda:{})
    import pytest
    from recommend_service.channels.runtime import AuthoritativeEmptyCatalog
    with pytest.raises(AuthoritativeEmptyCatalog):
        iclr.fetch_metadata({'years':[2026],'_cache_policy':'refresh'})
    assert len(calls)==1
