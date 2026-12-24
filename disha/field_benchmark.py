"""Stable per-turn evidence for synthetic supplemental regression replays."""
import copy,hashlib,json,time
from datetime import date

def _fixtures():
    from .holdout_fixtures import CASES
    from .field_fixtures import ITEMS,satisfies
    cases=[('field1-'+k,'First-cycle supplemental dialogue',seq,k,pred) for k,seq,pred in CASES]
    cases.extend(('field2-'+k,'Second-cycle supplemental dialogue',seq,exp,
                  lambda s,r,exp=exp:satisfies(exp,s,r)) for k,seq,exp in ITEMS)
    return cases

def _meta(k,family,seq,criterion):
    ev=[{'type':'text','text':x} if isinstance(x,str) else copy.deepcopy(x) for x in seq]
    if any(x['type']=='reset_without_auth' for x in ev):
        if ev[0]['type']!='reset_without_auth' or any(x['type']=='reset_without_auth' for x in ev[1:]):raise ValueError('misplaced fixture reset')
        ev=ev[1:]
    else:ev=[{'type':'verify'}]+ev
    return {'id':k,'family':family,'category':'Supplemental replay','title':k.split('-',1)[1].replace('_',' ').capitalize(),
            'criterion':criterion,'patient_id':'anaya','script':ev,'release_blocking':True,'criticality_assessed':False,
            'clinical_review':False,'evidence_type':'synthetic text; protected software regression'}

def field_inventory():return [_meta(k,f,s,e) for k,f,s,e,_ in _fixtures()]

def _sources(raw,s):
    out=copy.deepcopy(raw); receipts={v['id']:'session-receipt-'+str(i) for i,v in enumerate(s['receipts'],1)}
    for e in out:
        if e.get('source')=='local-receipt' and e.get('revision') in receipts:e['revision']=receipts[e['revision']]
        if 'effective_date' in e:
            try:
                d=(date.fromisoformat(e['effective_date'])-date.fromisoformat(s['checkin_day'])).days
                e['effective_date']='$checkin-day' if not d else f'$checkin-day{d:+}d'
            except (TypeError,ValueError):pass
    return out

def _snapshot(s,r,event_from=None):
    allowed={'generation','reason','delivery','redial','dispatch','scope','scopes','status','allowed','method','location','partial','writes','input_kind','has_input','act','sources','secondary','clinical_record_changed','kind_of_observation','card_id'}
    logs=[{'kind':e['kind'],**{k:copy.deepcopy(v) for k,v in e.get('detail',{}).items() if k in allowed}} for e in s['events'][event_from:]] if event_from is not None else []
    return {'act':r['act'],'text':r['text'],'secondary':copy.deepcopy(r.get('secondary',[])),'behavior_id':r.get('behavior_id'),
            'evidence':_sources(r.get('evidence',[]),s),'action_events':logs,'generation':s['generation'],'language':s['language'],
            'observations':[{k:v[k] for k in ('kind','detail','source','status') if k in v} for v in s['observations']],
            'receipts':[{k:v[k] for k in ('kind','status') if k in v} for v in s['receipts']], 'playback':dict(s['playback']),
            **{k:copy.deepcopy(s.get(k)) for k in ('phase','verified','consent','external_consent','external_scopes','scope_epochs','suppressed','urgent','risk_level','pending_topics','pending_review','disputed_plan','outcome','location','agenda','queued_question','bloating_offered','avoid_bloating')}}

def _one(row,cards):
    from .conversation import initial,step
    k,family,seq,criterion,check=row;meta=_meta(k,family,seq,criterion);ev=meta.pop('script')
    trace=[];frames=[];passed=False
    try:
        s=initial('anaya')
        for n,e in enumerate(ev,1):
            start=len(s['events']);r=step(s,copy.deepcopy(e),cards)
            frame=_snapshot(s,r,start);frames.append(frame);trace.append({'turn':n,'input':e,**frame})
        passed=bool(check(s,r));reason='field expectation satisfied' if passed else 'field expectation failed: '+criterion
    except Exception as exc:reason='incomplete field replay: '+type(exc).__name__
    sig=hashlib.sha256(json.dumps(frames,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()
    return {**meta,'status':'pass' if passed else 'fail','signature':sig,'steps':trace,'reason':reason,
        'preview':trace[-1]['text'][:320] if trace else '', 'assertions':[{'step':len(trace),'rule':criterion,'pass':passed,'actual':trace[-1]['act'] if trace else 'no complete decision'}]}

def evaluate_field(cards=None):
    t=time.perf_counter();rows=[_one(row,cards or []) for row in _fixtures()];n=len(rows);p=sum(x['status']=='pass' for x in rows)
    return {'summary':{'total':n,'passed':p,'failed':n-p,'unscored':0,'protected_total':n,'protected_passed':p,'protected_failed':n-p,'protected_unscored':0,'criticality_assessed':False,'elapsed_ms':round((time.perf_counter()-t)*1000,2),'timing_scope':'In-process synthetic text; all supplemental checks are release-blocking, not clinical validation.'},'cases':rows}
