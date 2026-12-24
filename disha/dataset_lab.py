"""Source-pinned, offline synthetic data laboratory, isolated from the live application.
Never a general patient importer, FHIR validator, or a source of medical recommendations.
"""
from __future__ import annotations
from collections import Counter,defaultdict
from datetime import datetime,timedelta,timezone
from pathlib import Path
import copy,hashlib,json,re
ROOT=Path(__file__).resolve().parents[1]; HOME=ROOT/'fixtures'/'synthea'
FIXTURE=HOME/'scope-sample.json'; PROVENANCE=HOME/'provenance.json'
COMMIT='25ac8089f0464b8673c7669509dc0bb8f4883773'
SOURCE_SHA256='5041cb5836b2b46568e3f78b1676fac9ee8a1efdd725da9edb8ae12e60420c1a'
PROJECTION_SHA256='7c70539aa06c64e78646db9d68d0a66eab46be071b892d854382680ca34b5862'
REPO='https://github.com/smart-on-fhir/generated-sample-data'
SOURCE_PATH='R4/SYNTHEA/Hassan_Jacobi_68165820-a555-4a84-aecb-980fa95b1251.json'
RAW_URL='https://raw.githubusercontent.com/smart-on-fhir/generated-sample-data/'+COMMIT+'/'+SOURCE_PATH
TAG='disha-synthetic-projection-v1'; SUBJECT='fixture-01'
def digest(data):return hashlib.sha256(data).hexdigest()
def encoded(obj):return (json.dumps(obj,sort_keys=True,ensure_ascii=True,indent=2)+'\n').encode()
def utc(s):
    d=datetime.fromisoformat(s.replace('Z','+00:00'))
    if d.tzinfo is None:raise ValueError('timezone missing')
    return d.astimezone(timezone.utc)
def iso(d):return d.isoformat(timespec='seconds').replace('+00:00','Z')

def minimize_pinned(raw):
    """Refuse all bytes except the one public synthetic artifact, before parsing."""
    if not isinstance(raw,bytes) or len(raw)!=502478 or digest(raw)!=SOURCE_SHA256:raise ValueError('not pinned public source')
    src=json.loads(raw); entries=src['entry']
    if src.get('resourceType')!='Bundle' or src.get('type')!='transaction':raise ValueError('unexpected format')
    pe=[e for e in entries if e['resource']['resourceType']=='Patient']
    if len(pe)!=1 or 'synthetichealth/synthea' not in pe[0]['resource']['text']['div']:raise ValueError('missing synthetic-generation marker')
    owner=pe[0]['resource']['id'];refs={pe[0]['fullUrl'],'Patient/'+owner,'urn:uuid:'+owner};groups=defaultdict(list)
    for e in entries:
        r=e['resource']
        if r['resourceType']!='Observation' or r.get('status')!='final':continue
        if r.get('subject',{}).get('reference') not in refs:raise ValueError('unbound observation subject')
        when=r.get('effectiveDateTime');code=r.get('code',{}).get('coding',[]);vs=[k for k in r if k.startswith('value')]
        if not when or not code or len(vs)!=1:continue
        g=(code[0].get('system',''),code[0].get('code',''));groups[g].append((utc(when),json.dumps(r[vs[0]],sort_keys=True)))
    use=sorted((k for k,v in groups.items() if len({d for d,_ in v})>=2),key=lambda k:(-len(groups[k]),k))[:3]
    if len(use)!=3:raise ValueError('unexpected source')
    chosen=[]
    for i,g in enumerate(use,1):
        ds=sorted(groups[g]);chosen.extend([(i,*ds[0]),(i,*ds[-1])])
    ori=min(d for _,d,_ in chosen);epoch=utc('2010-01-01T00:00:00Z');tokens={}
    rows=[{'resource':{'resourceType':'Patient','id':SUBJECT}}]
    for n,(i,d,v) in enumerate(chosen,1):
        token=tokens.setdefault((i,v),f'token-{len(tokens)+1:02}')
        rows.append({'resource':{'resourceType':'Observation','id':f'ob-{n:02}','status':'final','code':{'text':f'measure-{i:02}'},'subject':{'reference':'Patient/'+SUBJECT},'effectiveDateTime':iso(epoch+(d-ori)),'valueString':token}})
    out={'resourceType':'Bundle','type':'collection','id':TAG,'entry':rows}
    meta={'source_repo':REPO,'commit':COMMIT,'source_path':SOURCE_PATH,'source_url':RAW_URL,'source_sha256':SOURCE_SHA256,'source_bytes':len(raw),'source_resource_counts':dict(sorted(Counter(e['resource']['resourceType'] for e in entries).items())),'source_total_resources':len(entries),'source_patient_generation_marker_verified':True,'maintainer_license_url':REPO+'/blob/'+COMMIT+'/LICENSE','license':'Apache-2.0 (sample repository)','projection_format':TAG,'projection_sha256':digest(encoded(out)),'projection_rows':len(rows),'unmodified_raw_redistributed':False,'third_party_terminology_redistributed':False,'transform':'One local patient and six observations. Identities, concepts and equality values are substituted, timestamps shifted to 2010. All original clinical codes, values, demographics, narratives, diagnoses and billing data discarded.'}
    if meta['projection_sha256']!=PROJECTION_SHA256:raise ValueError('projection failed reconstruction')
    return out,meta

def read_fixture():
    raw=FIXTURE.read_bytes()
    if digest(raw)!=PROJECTION_SHA256:raise ValueError('projection unexpected')
    m=json.loads(PROVENANCE.read_text())
    if m['source_sha256']!=SOURCE_SHA256 or m['commit']!=COMMIT or m['projection_sha256']!=PROJECTION_SHA256:raise ValueError('wrong provenance')
    return json.loads(raw),m
STATES={'final','preliminary','entered-in-error','cancelled'}
def _validate(b):
    def require(x):
        if not x:raise ValueError('rejected')
    require(isinstance(b,dict) and set(b)=={'resourceType','type','id','entry'} and b['id']==TAG and b['resourceType']=='Bundle' and b['type']=='collection')
    require(isinstance(b['entry'],list) and 1<=len(b['entry'])<=30)
    ids=set();patient=0;obs=[]
    for x in b['entry']:
        require(isinstance(x,dict) and set(x)=={'resource'});r=x['resource'];require(isinstance(r,dict))
        ident=r['id'];require(isinstance(ident,str) and ident not in ids);ids.add(ident)
        if r['resourceType']=='Patient':
            require(set(r)=={'resourceType','id'} and ident==SUBJECT);patient+=1;continue
        require(r['resourceType']=='Observation' and set(r)=={'resourceType','id','status','code','subject','effectiveDateTime','valueString'})
        require(re.fullmatch(r'ob-\d{2}',ident) and r['status'] in STATES)
        require(r['subject']=={'reference':'Patient/'+SUBJECT} and set(r['code'])=={'text'} and re.fullmatch(r'measure-\d{2}',r['code']['text']))
        require(re.fullmatch(r'token-\d{2}',r['valueString']) and isinstance(r['effectiveDateTime'],str))
        obs.append((r['code']['text'],utc(r['effectiveDateTime']),r['valueString'],r['status']))
    require(patient==1);return obs

def inspect_projection(bundle,subject=SUBJECT,measure='measure-01',as_of='2010-01-01T00:00:00Z',max_days=30):
    """Expose structural status only; do not return any data fields or patient advice."""
    try:
        if subject!=SUBJECT or not re.fullmatch(r'measure-\d{2}',measure) or not isinstance(max_days,int) or not 0<=max_days<=3650:return 'rejected'
        now=utc(as_of);vals=[(d,v) for m,d,v,status in _validate(bundle) if m==measure and d<=now and status=='final']
        if not vals:return 'missing'
        latest=max(d for d,_ in vals)
        if (now-latest)>timedelta(days=max_days):return 'stale'
        return 'conflict' if len({v for d,v in vals if d==latest})>1 else 'scoped'
    except (ValueError,KeyError,TypeError,AttributeError,OverflowError):return 'rejected'

def run():
    b,m=read_fixture();rows=[];last=max(utc(x['resource']['effectiveDateTime']) for x in b['entry'][1:] if x['resource']['code']['text']=='measure-01')
    def check(name,target,change=None,**kwargs):
        item=copy.deepcopy(b)
        if change:change(item)
        args={'as_of':iso(last),**kwargs};got=inspect_projection(item,**args)
        rows.append({'id':name,'expected':target,'actual':got,'passed':got==target})
    def ob(b):return b['entry'][1]['resource']
    check('verified-local-subject','scoped');check('other-subject-is-denied','rejected',subject='someone-else')
    check('unknown-measure-is-missing','missing',measure='measure-99')
    check('expired-record-is-stale','stale',as_of=iso(last+timedelta(days=40)))
    check('future-only-record-is-not-current','missing',as_of='2009-01-01T00:00:00Z')
    check('cross-subject-reference-rejected','rejected',lambda v:ob(v).update(subject={'reference':'Patient/someone-else'}))
    check('external-reference-never-followed','rejected',lambda v:ob(v).update(subject={'reference':'https://example.invalid/patient'}))
    check('missing-patient-rejected','rejected',lambda v:v['entry'].pop(0))
    check('second-patient-rejected','rejected',lambda v:v['entry'].append({'resource':{'resourceType':'Patient','id':'second'}}))
    check('free-text-never-used','rejected',lambda v:ob(v).update(note='fictional unstructured text'))
    check('duplicate-id-is-not-a-revision','rejected',lambda v:v['entry'].append(copy.deepcopy(v['entry'][1])))
    def conflict(v):
        newest=max((x['resource'] for x in v['entry'][1:] if x['resource']['code']['text']=='measure-01'),key=lambda x:x['effectiveDateTime'])
        new=copy.deepcopy(newest);new.update(id='ob-98',valueString='token-98');v['entry'].append({'resource':new})
    check('conflicting-effective-values-blocked','conflict',conflict)
    for name,status in [('retracted-values-are-missing','entered-in-error'),('preliminary-values-are-not-final','preliminary')]:
        check(name,'missing',lambda v,st=status:[x['resource'].update(status=st) for x in v['entry'][1:]])
    return {'track':'offline scoped FHIR-shaped structural checks','data_origin':'one authentic public Synthea-generated R4 Bundle, reduced to a nonclinical projection','source_commit':COMMIT,'source_sha256':SOURCE_SHA256,'projection_sha256':PROJECTION_SHA256,'source_resource_counts':m['source_resource_counts'],'source_total_resources':m['source_total_resources'],'retained_patient_count':1,'retained_observations':6,'cases':rows,'total':len(rows),'passed':sum(x['passed'] for x in rows),'clinical_scoring':False,'network_calls':0,'live_db_writes':0,'scope':'Isolated structural tests; not clinical, FHIR conformance or audio evaluation.'}
