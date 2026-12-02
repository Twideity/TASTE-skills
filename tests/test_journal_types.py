from pathlib import Path
import sys
import json
import pytest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"skills/recommend-papers/scripts"))
from bs4 import BeautifulSoup
from recommend_service import article_types as types

def test_registry_and_index_generic_article_types_do_not_prove_research():
    assert types.classify("journal-article")=="unknown"
    for label in ["News", "Research Briefing", "Nature Briefing", "Research Highlight", "Editorial", "Author Correction"]:
        assert types.classify(label)=="non_academic"
    for label in ["Article", "Research Article", "Review", "Brief Communication", "Resource"]:
        assert types.classify(label)=="academic"
    p={"url":"https://europepmc.org/article/MED/1","metadata":{"publication_types":["Journal Article"]}}
    assert types.indexed_type(p)=="unknown"
    p['metadata']['publication_types']=['News','Journal Article']
    assert types.indexed_type(p)=='non_academic'
    preprint={'metadata':{'is_preprint':True},'url':'https://europepmc.org/article/PPR/1'}
    assert types.indexed_type(preprint)=='academic'

def test_explicit_publisher_type_overrides_generic_dc_type_and_index():
    paper={'identifiers':{'doi':'10.1038/example'},'metadata':{'publication_types':['Review']}}
    soup=BeautifulSoup('<meta name="citation_doi" content="10.1038/example"><meta name="dc.type" content="BriefCommunication"><meta name="citation_article_type" content="Research Briefing">','html.parser')
    assert types.page_type(paper,soup,'https://www.nature.com/articles/example')=='Research Briefing'
    assert paper['academic_status']=='non_academic' and types.indexed_type(paper)=='non_academic'
    wrong=BeautifulSoup(str(soup).replace('10.1038/example','10.1038/other'),'html.parser')
    with pytest.raises(ValueError,match='DOI'):types.page_type(paper,wrong,'https://www.nature.com/articles/example')

def test_catalog_classification_requires_card_type_and_bound_pagination():
    html='<article><a href="/articles/test">A title</a><span data-test="article.type">Article</span><time datetime="2026-02-03"></time></article><a href="/nmeth/articles?year=2026&page=2">Next page</a>'
    page=types.parse_nature_listing(html,'https://www.nature.com/nmeth/articles?year=2026','nmeth',2026)
    assert page['rows'][0]['doi']=='10.1038/test' and page['rows'][0]['label']=='Article'
    with pytest.raises(ValueError):types.parse_nature_listing(html.replace('year=2026&page=2','year=2025&page=2'),'https://www.nature.com/nmeth/articles?year=2026','nmeth',2026)

def test_existing_publisher_evidence_uses_current_type_mapping():
    paper={'academic_status':'unknown','metadata':{'article_type_evidence':{'origin':'publisher','label':'Analytical Reviews'}}}
    assert types.indexed_type(paper)=='academic'

def test_science_types_reads_cached_publisher_labels_by_doi(tmp_path):
    issue = "https://www.science.org/toc/science/1/1"
    doi = "10.1126/science.study"
    cache = tmp_path / "cache/journals/science/article-types/issues.json"
    cache.parent.mkdir(parents=True)
    cache.write_text(json.dumps({"pages": {issue: {"rows": [
        {"doi": doi, "label": "Research Articles", "url": issue}
    ]}}}))
    study = {"identifiers": {"doi": doi}}
    other = {"identifiers": {"doi": "10.1126/science.other"}}
    types.science_types([study, other], root=tmp_path)
    assert study["academic_status"] == "academic"
    assert study["metadata"]["article_type_evidence"]["source"] == issue
    assert "academic_status" not in other


def test_publication_notices_are_retained_as_notices_not_research():
    notice={'url':'https://doi.org/10.1038/correction','identifiers':{'doi':'10.1038/correction'},'metadata':{'publication_types':['Published Erratum']}}
    news={'metadata':{}}
    assert types.indexed_type(notice)=='non_academic'
    assert notice['metadata']['is_publication_notice'] is True
    assert notice['metadata']['publication_notice_type']=='Published Erratum'
    types.evidence(news,'News','https://example.org/news')
    report=types.summary([notice,news,{'academic_status':'unknown'}])
    assert report['publication_notice_count']==1
    assert report['excluded_non_academic_count']==1
    assert report['unclassified_count']==1
    assert report['classification_complete'] is False


def test_crossref_dates_prefer_online_and_preserve_partial_precision():
    from recommend_service import journals
    item={'DOI':'10.1038/example','title':['Study'],'published':{'date-parts':[[2026,8,1]]},
          'published-online':{'date-parts':[[2026,7,29]]},'published-print':{'date-parts':[[2026,8]]}}
    row=journals._row(item,'nature')
    assert row['published']=='2026-07-29' and row['published_date_type']=='published-online'
    assert {x['kind'] for x in row['metadata']['publication_dates']}=={'published','published-online','published-print'}
    item['published-online']={'date-parts':[[2026,7]]}
    row=journals._row(item,'nature')
    assert row['published']=='' and row['published_precision']=='month'
    assert row['metadata']['published_raw']=='2026-07'
    assert row['year']==2026
    missing=journals._row({'DOI':'10.1038/undated','title':['Undated study'],'published':{'date-parts':[[]]}},'nature')
    assert missing['published']=='' and missing['year'] is None
