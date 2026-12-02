from pathlib import Path
import sys
import json
import pytest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"skills/recommend-papers/scripts"))
import hashlib
import pytest
from recommend_service import pmc_cloud as cloud

PDF=b"%PDF-1.4 fixture"
DIGEST=hashlib.md5(PDF).hexdigest()

def record(**extra):
    return dict(pmcid="PMC123",version=2,doi="10.1126/test",is_manuscript=True,license_code="CC BY",pdf_url=f"s3://pmc-oa-opendata/PMC123.2/article.pdf?md5={DIGEST}",**extra)

def paper(**extra):
    return dict(channel="journal",title="Example scientific study",identifiers={"doi":"10.1126/test","pmcid":"PMC123"},metadata={"journal_source":"science"},**extra)

class Response:
    def __init__(self,content=b"",data=None):self.content=content;self.data=data
    def raise_for_status(self):pass
    def json(self):return self.data

def test_official_file_identity_and_checksum_are_required():
    url,digest=cloud.file_url(record()["pdf_url"],"PMC123",2,"pdf")
    assert url.startswith(cloud.BASE+"PMC123.2/") and digest==DIGEST
    for bad in [record()["pdf_url"].replace("pmc-oa-opendata/","attacker/"),record()["pdf_url"].replace("PMC123.2/","PMC124.2/"),record()["pdf_url"].replace("article.pdf","../article.pdf"),record()["pdf_url"].replace("article.pdf","%2e%2e/article.pdf"),record()["pdf_url"].split("?")[0]]:
        with pytest.raises(ValueError):cloud.file_url(bad,"PMC123",2,"pdf")

def test_load_discovers_versions_and_doi_conflicts(monkeypatch):
    def get(url,**kw):
        if url==cloud.BASE:
            assert kw['params']['prefix']=='metadata/PMC123.'
            return Response(b'<ListBucketResult><IsTruncated>false</IsTruncated><Contents><Key>metadata/PMC123.2.json</Key></Contents><Contents><Key>metadata/PMC123.3.json</Key></Contents></ListBucketResult>')
        r=record()
        if url.endswith('.3.json'):r.update(version=3,doi='10.1126/other')
        return Response(data=r)
    monkeypatch.setattr(cloud,'get',get)
    result=cloud.load(paper())
    assert len(result['versions'])==1 and result['versions'][0]['version']==2
    assert result['versions'][0]['pdf_md5']==DIGEST


def test_pmc_files_cli_lists_only_assets_from_the_matching_deposit(monkeypatch, capsys):
    from recommend_service import cli

    first = record(media_urls=[f"s3://pmc-oa-opendata/PMC123.2/Supp%20table?md5={DIGEST}"])
    second = {**first, "version": 3, "doi": "10.1126/other"}

    def get(url, **kwargs):
        if url == cloud.BASE:
            return Response(b"<ListBucketResult><Key>metadata/PMC123.2.json</Key>"
                            b"<Key>metadata/PMC123.3.json</Key></ListBucketResult>")
        return Response(data=first if url.endswith(".2.json") else second)

    monkeypatch.setattr(cloud, "get", get)
    assert cli.main(["pmc-files", "--pmcid", "pmc123", "--doi", "10.1126/test"]) == 0
    deposit, = json.loads(capsys.readouterr().out)["versions"]
    pdf, supplement = deposit["files"]
    assert deposit["is_manuscript"] is True and deposit["version"] == 2 and pdf["kind"] == "pdf"
    assert supplement == {"kind": "media", "name": "Supp table", "md5": DIGEST,
                          "url": f"{cloud.BASE}PMC123.2/Supp%20table?md5={DIGEST}"}
    assert cloud.article_files("PMC123", "10.1126/missing")["status"] == "no_matching_deposit"
    first["media_urls"] = [first["media_urls"][0].replace(".2/", ".3/")]
    with pytest.raises(ValueError, match="article/version"):
        cloud.article_files("PMC123", "10.1126/test")

def test_only_advertised_pdf_is_usable_and_provenance_survives(monkeypatch):
    p=paper();r=record(metadata_url=cloud.BASE+'metadata/PMC123.2.json')
    p['metadata']['pmc_cloud']={'versions':[r]}
    from recommend_service.fulltext import _candidate_urls
    candidates,_=_candidate_urls(p,include_oa_lookups=False)
    c=next(c for c in candidates if c['kind']=='journal_pmc_cloud_pdf')
    assert c['expected_md5']==DIGEST and c['pmc_source']['is_manuscript'] is True
    assert c['pmc_source']['version']==2
    r.pop('pdf_url')
    assert cloud.pdf_candidates(p,'journal_pmc_cloud_pdf')==[]

def test_xml_type_requires_matching_doi_and_checksum(monkeypatch):
    xml=b'<article article-type="research-article"><front><article-meta><article-id pub-id-type="doi">10.1126/test</article-id></article-meta></front></article>'
    r=record(xml_url=cloud.BASE+'PMC123.2/article.xml',xml_md5=hashlib.md5(xml).hexdigest())
    monkeypatch.setattr(cloud,'load',lambda p:{'versions':[r]})
    monkeypatch.setattr(cloud,'get',lambda *a,**k:Response(xml))
    result=cloud.enrich(paper(),classify_xml=True)
    assert result['academic_status']=='academic' and result['metadata']['article_type_evidence']['origin']=='PMC JATS'
    changed=paper();changed['identifiers']['doi']='10.1126/other'
    result=cloud.enrich(changed,classify_xml=True)
    assert result.get('academic_status') is None and 'DOI identity' in result['metadata']['pmc_cloud_error']['message']
    r['xml_md5']='0'*32
    assert 'checksum' in cloud.enrich(paper(),classify_xml=True)['metadata']['pmc_cloud_error']['message']

def test_mismatched_pdf_checksum_fails_before_any_identity_acceptance(tmp_path):
    from recommend_service.fulltext import _validate_pdf_content
    text,path,result=_validate_pdf_content(paper(),PDF,tmp_path,{'expected_md5':'0'*32})
    assert path is None and result['reason']=='advertised_checksum_mismatch' and not (tmp_path/'paper.pdf').exists()

def test_repository_version_title_is_bound_to_official_checksum():
    p=paper();r=record(metadata_url=cloud.BASE+'metadata/PMC123.2.json',title='Example scientific study')
    p['metadata']['pmc_cloud']={'versions':[r]}
    c=cloud.pdf_candidates(p,'journal_pmc_cloud_pdf')[0]
    text='Example scientific study\nJane Scientist\nAbstract\n'+('This study provides measured evidence. '*50)
    c['advertised_checksum_verified']=True
    assert cloud.validate_pdf_identity(p,text,c,True)[0]
    c['advertised_checksum_verified']=False
    assert not cloud.validate_pdf_identity(p,text,c,True)[0]
    c['advertised_checksum_verified']=True
    assert not cloud.validate_pdf_identity(p,text,c,False)[0]
    r['title']='Entirely different research topic'
    assert not cloud.validate_pdf_identity(p,text,c,True)[0]

def test_retired_website_pdf_locators_do_not_precede_supported_dataset():
    from recommend_service.channels import journal,europepmc
    p=paper();p['metadata']['pdf_candidates']=['https://europepmc.org/articles/PMC123?pdf=render']
    p['metadata']['full_text_urls']=[{'url':'https://pmc.ncbi.nlm.nih.gov/articles/PMC123/pdf/test.pdf','documentStyle':'pdf','availabilityCode':'OA'}]
    assert not journal.candidates(p) and not europepmc.pdf_candidates(p)

def test_repository_type_does_not_override_explicit_publisher_genre(monkeypatch):
    p=paper(academic_status='unknown');p['metadata']['article_type_evidence']={'origin':'publisher','label':'Essay'}
    monkeypatch.setattr(cloud,'load',lambda p:{'versions':[record(xml_url=cloud.BASE+'PMC123.2/article.xml')]})
    monkeypatch.setattr(cloud,'get',lambda *a,**kw:pytest.fail('Do not replace a publisher genre with a weaker repository type'))
    result=cloud.enrich(p,classify_xml=True)
    assert result['academic_status']=='unknown' and result['metadata']['article_type_evidence']['label']=='Essay'


def test_newest_publisher_deposit_is_preferred_without_claiming_publication_date():
    from recommend_service import fulltext
    import copy
    p=paper()
    versions=[]
    for version,manuscript in [(1,False),(2,False),(3,True)]:
        r=record(metadata_url=cloud.BASE+f'metadata/PMC123.{version}.json')
        r.update(version=version,is_manuscript=manuscript,pdf_url=f'{cloud.BASE}PMC123.{version}/article.pdf?md5={DIGEST}')
        versions.append(r)
    p['metadata']['pmc_cloud']={'versions':versions}
    candidates=cloud.pdf_candidates(p,'journal_pmc_cloud_pdf')
    assert [c['pmc_source']['version'] for c in candidates]==[2,1,3]
    assert candidates[0]['pmc_source']['record_type']=='publisher_record'
    old=copy.deepcopy(p);old['metadata']['pmc_cloud']['versions']=[versions[0]]
    assert fulltext.cache_key(p)!=fulltext.cache_key(old)
    assert not fulltext._cache_identity_matches(p,old)


def test_pmc_files_labels_verified_deposit_and_preserves_unassigned_media(monkeypatch):
    xml = b'''<article xmlns:xlink="http://www.w3.org/1999/xlink"><front><article-meta>
    <article-id pub-id-type="doi">10.1126/test</article-id><article-id pub-id-type="pmcid-ver">PMC123.2</article-id>
    </article-meta></front><body><fig><graphic xlink:href="f.png"/></fig>
    <sec><title>Supplementary information</title><p><media xlink:href="table.xlsx"/>
    <ext-link xlink:href="https://example.edu/source-data"/></p></sec>
    <sub-article><supplementary-material xlink:href="unassigned.pdf"/></sub-article></body></article>'''
    md = hashlib.md5(xml).hexdigest()
    data = record(xml_url=f"{cloud.BASE}PMC123.2/article.xml?md5={md}", xml_md5=md,
                  media_urls=[f"{cloud.BASE}PMC123.2/{name}?md5={DIGEST}" for name in ("f.png", "table.xlsx", "unassigned.pdf")])
    monkeypatch.setattr(cloud, "load", lambda paper: {"versions":[data]})
    monkeypatch.setattr(cloud, "get", lambda *a, **k: Response(xml))
    dep, = cloud.article_files("PMC123", labels=True)["versions"]
    assert dep["label_status"] == "jats_checked"
    assert dep["other_supplement_references"] == ["https://example.edu/source-data"]
    assert [f.get("jats_roles") for f in dep["files"] if f["kind"] == "media"] == [["figure"], ["supplement"], None]
    bad = xml.replace(b"PMC123.2", b"PMC123.1")
    monkeypatch.setattr(cloud, "get", lambda *a, **k: Response(bad))
    for digest, error in [(md, "checksum"), (hashlib.md5(bad).hexdigest(), "version")]:
        data.update(xml_url=f"{cloud.BASE}PMC123.2/article.xml?md5={digest}", xml_md5=digest)
        result, = cloud.article_files("PMC123", labels=True)["versions"]
        assert result["label_status"] == "unavailable" and error in result["label_error"]
        assert len(result["files"]) == 5 and all("jats_roles" not in f for f in result["files"])
