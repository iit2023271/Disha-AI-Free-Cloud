"""Opt-in, bounded projection of purpose-built *fictional* FHIR-shaped fixtures.

This adapter isn't a general FHIR validator or a trusted provider integration.
Source enrollment authorizes this lab feed in one tenant, but doesn't attest
origin cryptographically. No raw bundle or unknown fields may enter storage.
"""
from __future__ import annotations
import json
import re
from datetime import datetime
from pathlib import Path
from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict
from . import records
from .storage.core import DomainError, encoded, ident

BASE='urn:disha:fictional:'
ROOT=Path(__file__).resolve().parents[1]/'fixtures'/'platform'
FEEDS={'demo-fixture-lab':{'summary','clinic.plan','billing.offer'}}
ADMIN=('admin',)
EDITORS=('admin','clinician')
READERS=('admin','clinician','reviewer','auditor','support')


def initialize(store):
    with store.tx() as c:
        if store.pg:c.execute('SELECT pg_advisory_xact_lock(537822148)')
        c.execute('''CREATE TABLE IF NOT EXISTS dp_sources (
        tenant_id TEXT NOT NULL REFERENCES ds_tenants(tenant_id),source_id TEXT NOT NULL,
        enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),changed_at DOUBLE PRECISION NOT NULL,
        PRIMARY KEY(tenant_id,source_id))''')


def example(sample='anika'):
    if sample not in ('anika','ravi'):raise DomainError('example_not_found',404)
    return json.loads((ROOT/(sample+'.json')).read_text(encoding='utf-8'))


def keys(o,required,optional=()):
    if not isinstance(o,dict) or set(o)-set(required)-set(optional) or set(required)-set(o):
        raise DomainError('fixture_structure_not_supported')
    return o


def single(v):
    if not isinstance(v,list) or len(v)!=1:raise DomainError('one_coding_required')
    return v[0]


def code(v,system):
    inner=keys(single(keys(v,('coding',))['coding']),('system','code'))
    if inner['system']!=BASE+system:raise DomainError('unknown_fixture_code_system')
    return ident(inner['code'])


def instant(value):
    if not isinstance(value,str) or not re.fullmatch(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ',value):raise DomainError('utc_time_required')
    try:return datetime.fromisoformat(value.replace('Z','+00:00')).timestamp()
    except (ValueError,OverflowError,OSError):raise DomainError('invalid_time') from None


def parse_obs(r,subject,sources):
    keys(r,('resourceType','id','status','meta','subject','code','extension','effectivePeriod','component'))
    ident(r['id'])
    if r['status']!='final':raise DomainError('nonfinal_record')
    reference=keys(r['subject'],('reference',))['reference']
    if reference!='Patient/'+subject:raise DomainError('subject_reference_mismatch')
    rev=keys(r['meta'],('versionId',))['versionId']
    if not isinstance(rev,str) or not re.fullmatch('[1-9][0-9]{0,9}',rev):raise DomainError('invalid_revision')
    ext=keys(single(r['extension']),('url','valueCode'))
    if ext['url']!=BASE+'record-source' or not isinstance(ext['valueCode'],str) or ext['valueCode'] not in sources:
        raise DomainError('issuer_source_not_allowed')
    kind=code(r['code'],'kind')
    period=keys(r['effectivePeriod'],('start','end'))
    components=r['component']
    if not isinstance(components,list) or not 1<=len(components)<=8:raise DomainError('invalid_components')
    value={}
    for component in components:
        keys(component,('code',),('valueInteger','valueCodeableConcept'))
        k=code(component['code'],'component')
        field='valueInteger' if k=='minor_units' else 'valueCodeableConcept'
        if set(component)!={'code',field}:raise DomainError('component_value_type_mismatch')
        v=component[field] if field=='valueInteger' else code(component[field],'value')
        if k=='item' and kind=='meal':
            value.setdefault('items',[]).append(v)
        elif k not in value:value[k]=v
        else:raise DomainError('duplicate_component')
    spec={'kind':kind,'source':ext['valueCode'],'revision':int(rev),'starts_at':instant(period['start']),
          'ends_at':instant(period['end']),'value':value}
    records.validate_record(spec)
    return spec


def parse(bundle,expected_subject=None):
    encoded(bundle,65000)
    keys(bundle,('resourceType','type','id','meta','identifier','entry'))
    if bundle['resourceType']!='Bundle' or bundle['type']!='collection':raise DomainError('fictional_collection_required')
    ident(bundle['id'])
    if keys(bundle['meta'],('tag',))['tag']!=[{'system':BASE+'marker','code':'synthetic'}]:
        raise DomainError('synthetic_marker_required')
    issuer=keys(bundle['identifier'],('system','value'))
    if issuer['system']!=BASE+'issuer' or not isinstance(issuer['value'],str) or issuer['value'] not in FEEDS:
        raise DomainError('unknown_fixture_issuer')
    entries=bundle['entry']
    if not isinstance(entries,list) or not 2<=len(entries)<=64:raise DomainError('invalid_entries')
    resources=[keys(e,('resource',))['resource'] for e in entries]
    if any(not isinstance(r,dict) or r.get('resourceType') not in ('Patient','Observation') for r in resources):raise DomainError('unsupported_resource')
    pats=[r for r in resources if r['resourceType']=='Patient']
    if len(pats)!=1:raise DomainError('one_patient_required')
    p=keys(pats[0],('resourceType','id'))
    sid=ident(p['id'])
    if not re.fullmatch(r'(?:demo|synthetic)-[a-z0-9-]{1,48}',sid):raise DomainError('synthetic_subject_id_required')
    if expected_subject is not None and expected_subject!=sid:raise DomainError('subject_binding_mismatch')
    seen=set();mapped=[]
    for r in resources:
        if r['resourceType']=='Patient':continue
        spec=parse_obs(r,sid,FEEDS[issuer['value']])
        if r['id'] in seen:raise DomainError('duplicate_resource_id')
        seen.add(r['id']);mapped.append(spec)
    return issuer['value'],sid,mapped


def configure_source(store,a,issuer,enabled):
    if not isinstance(issuer,str) or issuer not in FEEDS or type(enabled) is not bool:raise DomainError('invalid_source_configuration')
    with store.tx() as c:
        store.guard(c,a,*ADMIN)
        c.execute('''INSERT INTO dp_sources VALUES(?,?,?,?) ON CONFLICT(tenant_id,source_id)
            DO UPDATE SET enabled=excluded.enabled,changed_at=excluded.changed_at''',(a.tenant_id,issuer,int(enabled),store.clock()))
        store.audit(c,a,'fixture_source_enabled' if enabled else 'fixture_source_disabled',issuer)
    return {'source_id':issuer,'enabled':enabled,'verified_signature':False,'synthetic_only':True}


def apply_projection(store,a,bundle,subject_id=None):
    issuer,subject,mapped=parse(bundle,subject_id)
    with store.tx() as c:
        store.guard(c,a,*EDITORS)
        grant=c.one('SELECT enabled FROM dp_sources WHERE tenant_id=? AND source_id=?'+(' FOR SHARE' if store.pg else ''),(a.tenant_id,issuer))
        if not grant or not grant['enabled']:raise DomainError('fixture_source_not_enrolled',403)
        existing=c.one('SELECT subject_id FROM ds_subjects WHERE tenant_id=? AND subject_id=?',(a.tenant_id,subject))
        if not existing:
            # Concurrent importer either registers the same deterministic label or rejects atomically.
            from .storage.core import checksum
            store._register(c,a,subject,'Synthetic '+checksum(subject)[:8])
        store._subject(c,a,subject,True)
        inserted=sum(records.insert(c,store,a,subject,s)['created'] for s in mapped)
        if inserted:store.audit(c,a,'fixture_projection_applied',subject)
    return {'subject_id':subject,'source_id':issuer,'created':inserted,'unchanged':len(mapped)-inserted,
            'synthetic':True,'raw_bundle_retained':False,'grants_consent':False}


class Envelope(BaseModel):
    model_config=ConfigDict(extra='forbid',strict=True)
    bundle:dict
    subject_id:str|None=None

class Feed(BaseModel):
    model_config=ConfigDict(extra='forbid',strict=True)
    source_id:str
    enabled:bool


def build_router(service):
    router=APIRouter(prefix='/api/v2/imports/fictional-records')
    @router.get('/example')
    def get_example(req:Request,sample:str='anika'):
        service.require(req,READERS);return example(sample)
    @router.get('/sources')
    def list_sources(req:Request):
        a=service.require(req,READERS)
        with service.store.tx(False) as c:
            service.store.guard(c,a,*READERS)
            rows=c.all('SELECT source_id,enabled FROM dp_sources WHERE tenant_id=?',(a.tenant_id,))
        enabled={s['source_id']:bool(s['enabled']) for s in rows}
        return {'items':[{'source_id':k,'enabled':enabled.get(k,False),'allowed_record_sources':sorted(v)} for k,v in sorted(FEEDS.items())]}
    @router.post('/sources')
    def enroll(item:Feed,req:Request):
        return configure_source(service.store,service.require(req,ADMIN),item.source_id,item.enabled)
    @router.post('')
    def do_import(item:Envelope,req:Request):
        return apply_projection(service.store,service.require(req,EDITORS),item.bundle,item.subject_id)
    return router
