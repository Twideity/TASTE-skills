"""Anonymous access to the NLM-maintained PMC Article Datasets (2026 layout)."""
from __future__ import annotations
import copy,hashlib,re,xml.etree.ElementTree as ET
from datetime import datetime,timezone
from urllib.parse import urlparse,urlunparse,parse_qs,unquote
from .http import get,bounded_request_policy,redact_message
from .storage import now_iso
BASE='https://pmc-oa-opendata.s3.amazonaws.com/'
# These are interactive sites; use NLM's supported dataset API for automation.
WEBSITE_HOSTS={'europepmc.org','www.europepmc.org','pmc.ncbi.nlm.nih.gov','www.ncbi.nlm.nih.gov'}

def file_url(value,pmcid,version,extension=None):
    parsed=urlparse(value or '')
    if (parsed.scheme,parsed.netloc) not in {('s3','pmc-oa-opendata'),('https','pmc-oa-opendata.s3.amazonaws.com')}:raise ValueError('PMC file must belong to the public NLM bucket')
    if not re.fullmatch(r'PMC\d+',str(pmcid)) or not re.fullmatch(r'[1-9]\d*',str(version)):raise ValueError('Invalid PMC identity/version')
    decoded=unquote(parsed.path)
    if any(x in {'.','..'} for x in decoded.split('/')) or '\\' in decoded or '\x00' in decoded:raise ValueError('Unsafe PMC file path')
    prefix=f'{pmcid}.{version}/'
    if (not parsed.path.startswith('/' + prefix) or not decoded.rsplit('/', 1)[-1]
            or (extension and not parsed.path.lower().endswith('.' + extension))):
        raise ValueError('PMC file does not match article/version/format')
    digest=(parse_qs(parsed.query).get('md5') or [''])[0].lower()
    if not re.fullmatch('[0-9a-f]{32}',digest):raise ValueError('PMC file lacks its advertised MD5')
    return urlunparse(('https','pmc-oa-opendata.s3.amazonaws.com',parsed.path,'',parsed.query,'')),digest

def load(paper,refresh=False):
    ids=paper.get('identifiers') or {};pmcid=str(ids.get('pmcid') or '').upper();doi=str(ids.get('doi') or '').lower()
    if not re.fullmatch(r'PMC\d+',pmcid):return {'status':'not_indexed_in_pmc','versions':[]}
    cached=(paper.get('metadata') or {}).get('pmc_cloud') or {}
    try:age=(datetime.now(timezone.utc)-datetime.fromisoformat(cached['checked_at'].replace('Z','+00:00'))).total_seconds()
    except (KeyError,ValueError,TypeError):age=86401
    if not refresh and 0<=age<86400 and cached.get('pmcid')==pmcid and cached.get('doi')==doi:return cached
    versions=[];token=None;seen=set()
    while True:
        params={'list-type':'2','prefix':'metadata/'+pmcid+'.','max-keys':1000}
        if token:params['continuation-token']=token
        with bounded_request_policy(max_attempts=2,max_wait_seconds=15,wall_timeout_seconds=60):response=get(BASE,params=params,timeout=40)
        response.raise_for_status();tree=ET.fromstring(response.content)
        for node in tree.iter():
            if node.tag.split('}')[-1]!='Key':continue
            key=node.text or ''
            match=re.fullmatch('metadata/'+re.escape(pmcid)+r'\.(\d+)\.json',key)
            if not match:raise ValueError('Unexpected PMC metadata key')
            with bounded_request_policy(max_attempts=2,max_wait_seconds=15,wall_timeout_seconds=60):meta=get(BASE+key,timeout=40)
            meta.raise_for_status();record=meta.json();version=int(match[1])
            if record.get('pmcid')!=pmcid or int(record.get('version',0))!=version:raise ValueError('PMC metadata identity mismatch')
            if doi and str(record.get('doi') or '').lower()!=doi:continue
            record['metadata_url']=BASE+key
            for kind in ['pdf','xml']:
                if record.get(kind+'_url'):
                    url,digest=file_url(record[kind+'_url'],pmcid,version,kind);record[kind+'_url']=url;record[kind+'_md5']=digest
            versions.append(record)
        truncated=next((n.text for n in tree.iter() if n.tag.split('}')[-1]=='IsTruncated'),'false')=='true'
        if not truncated:break
        token=next((n.text for n in tree.iter() if n.tag.split('}')[-1]=='NextContinuationToken'),None)
        if not token or token in seen:raise ValueError('PMC metadata pagination did not advance')
        seen.add(token)
    # Prefer the newest deposited publisher record, then the newest author manuscript.
    # Deposit order does not establish a publication date or prove a version of record.
    versions.sort(key=lambda x:(bool(x.get('is_manuscript')),-int(x['version'])))
    return {'status':'available' if versions else 'not_in_public_dataset','pmcid':pmcid,'doi':doi,'checked_at':now_iso(),'versions':versions}

def _deposit_xml(record, doi):
    with bounded_request_policy(max_attempts=2, max_wait_seconds=15, wall_timeout_seconds=60):
        response = get(record["xml_url"], timeout=40)
        response.raise_for_status()
    if hashlib.md5(response.content).hexdigest() != record["xml_md5"]:
        raise ValueError("PMC XML checksum mismatch")
    root = ET.fromstring(response.content)
    ids = root.findall("./front/article-meta/article-id")
    for node in ids:
        token = (node.text or "").strip().upper()
        if node.get("pub-id-type") in {"pmc", "pmcid"} and token.removeprefix("PMC") != record["pmcid"].removeprefix("PMC"):
            raise ValueError("PMC XML article identity mismatch")
        if node.get("pub-id-type") == "pmcid-ver" and token != f"{record['pmcid']}.{record['version']}":
            raise ValueError("PMC XML deposit version mismatch")
    dois = {n.text.strip().lower() for n in ids if n.get("pub-id-type") == "doi" and n.text}
    if doi and doi.lower() not in dois:
        raise ValueError("PMC XML DOI identity mismatch")
    return root


def _label_media(root, files):
    by_name = {f["name"]: f for f in files if f["kind"] == "media"}
    unbound = {}
    def visit(node, role):
        tag = node.tag.rsplit("}", 1)[-1]
        if tag in {"sub-article", "response"}:
            return
        heading = (node.findtext("title") or "").strip() if tag in {"sec", "app"} else ""
        if (tag in {"supplementary-material", "inline-supplementary-material"}
                or re.fullmatch(r"(?:supplementary|supplemental|supporting|additional) (?:materials?|information|data|files?)", heading, re.I)
                or node.get("supplemental") == "yes" or node.get("sec-type") == "supplementary-material"):
            role = "supplement"
        elif tag == "fig" and role != "supplement":
            role = "figure"
        elif not role and tag in {"graphic", "inline-graphic"}:
            role = "graphic"
        href = node.get("{http://www.w3.org/1999/xlink}href")
        if href and role:
            ref = unquote(href).removeprefix("./")
            if ref in by_name:
                roles = by_name[ref].setdefault("jats_roles", [])
                if role not in roles:
                    roles.append(role)
            elif role == "supplement":
                unbound[href] = None
        for child in node:
            visit(child, role)
    visit(root, None)
    return list(unbound)


def article_files(pmcid, doi="", *, labels=False):
    """Expose the original files advertised by each matching NLM deposit."""
    pmcid = pmcid.strip().upper()
    if not re.fullmatch(r"PMC\d+", pmcid):
        raise ValueError("Use a PMC article ID such as PMC7612213")
    dataset = load({"identifiers": {"pmcid": pmcid, "doi": doi.strip().lower()}})
    deposits = [deposit_files(record, doi=doi, labels=labels) for record in dataset["versions"]]
    return {"status": "available" if deposits else "no_matching_deposit", "pmcid": pmcid, "versions": deposits}

def deposit_files(record, *, doi="", labels=False):
    """Inventory the files from one identified NLM deposit."""
    pmcid = record["pmcid"]
    version = record["version"]
    files = []
    for kind in ("xml", "pdf", "media"):
        locators = record.get("media_urls", []) if kind == "media" else [record.get(kind + "_url")]
        for locator in locators or []:
            if not locator:
                continue
            url, digest = file_url(locator, pmcid, version, None if kind == "media" else kind)
            files.append({"kind": kind, "name": unquote(urlparse(url).path.rsplit("/", 1)[-1]),
                          "url": url, "md5": digest})
    deposit = {key: record.get(key) for key in ("doi", "version", "is_manuscript", "metadata_url")}
    if labels:
        if record.get("xml_url"):
            try:
                root = _deposit_xml(record, record.get("doi") or doi)
                deposit["other_supplement_references"] = _label_media(root, files)
                deposit["label_status"] = "jats_checked"
            except Exception as exc:
                deposit.update(label_status="unavailable", label_error=redact_message(exc)[:300])
        else:
            deposit["label_status"] = "no_deposited_xml"
    return {**deposit, "files": files}

def enrich(paper,classify_xml=False):
    from .article_types import evidence
    result=copy.deepcopy(paper);meta=result.setdefault('metadata',{})
    try:
        data=load(result);meta['pmc_cloud']=data;meta.pop('pmc_cloud_error',None)
        if classify_xml and result.get('academic_status') not in {'academic','non_academic'} and meta.get('article_type_evidence',{}).get('origin')!='publisher':
            for version in data['versions']:
                if not version.get('xml_url'):continue
                root = _deposit_xml(version, (result.get("identifiers") or {}).get("doi") or "")
                label=root.get('article-type','')
                if label and label!='article':
                    evidence(result,label,version['xml_url'],'PMC JATS')
                    meta['article_type_evidence'].update(pmcid=version['pmcid'],version=version['version'],is_manuscript=version.get('is_manuscript'))
                break
    except Exception as exc:meta['pmc_cloud_error']={'type':type(exc).__name__,'message':str(exc)[:300]}
    return result

def pdf_candidates(paper,kind):
    ids=paper.get('identifiers') or {};doi=str(ids.get('doi') or '').lower();pmcid=str(ids.get('pmcid') or '').upper();rows=[]
    versions=(paper.get('metadata') or {}).get('pmc_cloud',{}).get('versions',[])
    for version in sorted(versions,key=lambda x:(bool(x.get('is_manuscript')),-int(x['version']))):
        if not version.get('pdf_url') or version.get('pmcid')!=pmcid or (doi and str(version.get('doi','')).lower()!=doi):continue
        url,digest=file_url(version['pdf_url'],pmcid,version['version'],'pdf')
        rows.append({'url':url,'kind':kind,'expected_md5':digest,'identity_evidence':{'type':'metadata_locator','url':url},
                     'pmc_source':{'pmcid':pmcid,'version':version['version'],'is_manuscript':version.get('is_manuscript'),
                                   'title':version.get('title'),'license':version.get('license_code'),'metadata_url':version['metadata_url'],
                                   'record_type':'author_manuscript' if version.get('is_manuscript') is True else 'publisher_record' if version.get('is_manuscript') is False else 'unspecified',
                                   'selection_order':'newest_publisher_record_then_newest_manuscript'}})
    return rows

def validate_pdf_identity(paper,text,attempt,baseline):
    """Bind the deposited version's own title to its DOI-bound metadata and bytes."""
    from .fulltext import _best_full_text_title
    requested=attempt.get('requested_url',attempt.get('url'))
    candidate=next((c for c in pdf_candidates(paper,attempt.get('kind')) if c['url']==requested and c['expected_md5']==attempt.get('expected_md5')),None)
    version=candidate['pmc_source'] if candidate else {}
    title=version.get('title') or ''
    similarity=_best_full_text_title({**paper,'title':title},text)[1] if title else 0
    accepted=bool(candidate and attempt.get('advertised_checksum_verified') is True and baseline and similarity>=0.92)
    return accepted,{'repository_declared_doi_bound_pdf':bool(candidate),'advertised_checksum_verified':attempt.get('advertised_checksum_verified') is True,
                    'repository_front_matter_title_similarity':similarity,'baseline_title_author_ok':baseline,'repository_version':version,'accepted':accepted}
