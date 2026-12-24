"""Single-process local synthetic application. All writes pass through server gates."""
from __future__ import annotations
import hashlib, json, sqlite3, os, threading, copy, subprocess, sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal
from fastapi import FastAPI, HTTPException, Request, Query
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, FileResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware
from pydantic import BaseModel, ConfigDict, Field, model_validator
from dotenv import load_dotenv
ROOT=Path(__file__).resolve().parents[1]
load_dotenv(ROOT/'.env')
from . import database as db, studio, benchmark, audio, interlock
from .auth import actor, auth_mode
from .profiles import PATIENTS, public_profiles
from .conversation import initial,step,cancel,note,silence,END
from .safety import screen, safety_reply
RUN_LOCK=threading.Lock()
@asynccontextmanager
async def life(a):
    a.state.store_hold=False
    db.init();db.disconnect_abandoned_transports()
    with db.keep_wal_attached():yield
app=FastAPI(title="Disha • Care Operations Lab",version="1.1.0-astra",lifespan=life,docs_url="/api/docs",openapi_url="/api/openapi.json",redoc_url=None)
app.add_middleware(TrustedHostMiddleware,allowed_hosts=['localhost','127.0.0.1','[::1]','testserver'])
@app.middleware('http')
async def perimeter(req, call_next):
    if req.method in ('POST','PUT','PATCH','DELETE'):
        origin=req.headers.get('origin')
        if origin and origin.rstrip('/')!=str(req.base_url).rstrip('/'):
            return JSONResponse({'detail':'Same-origin requests only'},403)
        # Lower JSON request ceiling. Audio router also enforces exact audio limits.
        size=req.headers.get('content-length')
        try:oversize=int(size or 0)>(1100000 if '/audio/' in req.url.path else 90000)
        except ValueError:return JSONResponse({'detail':'Invalid body length'},400)
        if oversize:return JSONResponse({'detail':'Request body too large'},413)
    response=await call_next(req)
    response.headers.update({'Cache-Control':'no-store','Referrer-Policy':'no-referrer','X-Content-Type-Options':'nosniff','X-Frame-Options':'DENY','Permissions-Policy':'camera=(), geolocation=(), microphone=(self)'})
    return response
@app.exception_handler(RequestValidationError)
async def validation_error(req,exc):
    # Validation errors sometimes carry raw inputs (including typed health-like
    # text or malformed secrets). Only return the field path and stable code.
    errors=[{'field':'.'.join(str(x) for x in e.get('loc',()) if isinstance(x,int) or str(x) in {'body','path','query','text','type','value','generation','utterance_seq','revision','event_id','patient_id','scenario_id','name','trigger','reply','id'}),'code':e.get('type','invalid_input')} for e in exc.errors()[:12]]
    return JSONResponse({'detail':'Request was not accepted. Check the named field(s).','fields':errors},422)
@app.exception_handler(sqlite3.Error)
async def db_error(req,exc):
    # A database write failure must not silently allow an uncertain opt-out.
    if req.method=='POST' and req.url.path.startswith('/api/sessions'):
        try:interlock.pause('uncertain session write after data-store failure')
        except OSError:pass  # A process-level guard also prevents unsafe continuation.
        app.state.store_hold=True
    msg="The local data store is unavailable. No successful action receipt can be confirmed; pause the check-in and retry."
    hint=getattr(req.state,'local_safety_hint',None)
    return JSONResponse({'detail':('Routine check-in stopped. '+hint+' Delivery and dispatch are unconfirmed.' if hint else msg),'action_confirmed':False,'synthetic_fallback':hint},503)
class Input(BaseModel):
    model_config=ConfigDict(extra='forbid',str_strip_whitespace=True)
class Start(Input):
    patient_id:str|None=None
    scenario_id:str|None=None
    faults:dict[str,bool]=Field(default_factory=dict,max_length=18)
class Turn(Input):
    type:Literal['text','partial','verify','interrupt','disconnect','play_start','play_end','play_error','consent_external']
    text:str=Field(default='',max_length=2000)
    generation:int|None=Field(default=None,ge=0)
    value:bool=False
    scopes:list[Literal['voice','clarification']]=Field(default_factory=list,max_length=2)
    partial:bool=False
    utterance_seq:int|None=Field(default=None,ge=1,le=1000000)
    revision:int|None=Field(default=None,ge=1,le=1000000)
    @model_validator(mode='after')
    def valid_asr(self):
        if (self.utterance_seq is None)!=(self.revision is None):raise ValueError('Supply both utterance_seq and revision')
        if self.utterance_seq is not None and self.type not in ('partial','text'):raise ValueError('ASR revisions apply to transcripts only')
        return self
    event_id:str|None=Field(default=None,min_length=1,max_length=90,pattern=r'^[\w.:-]+$')
class LocalReset(Input):
    phrase:Literal["RESET SYNTHETIC LAB"]
def record_suppression(c,s):
    tab='blocklist_guard' if s['faults'].get('suppression_store_down') else 'blocklist'
    c.execute('INSERT OR IGNORE INTO '+tab+'(subject,source,recorded) VALUES(?,?,?)',(s['patient_id'],s['id'],db.timestamp()))
    db.audit(c,'suppression_recorded',{'subject':s['patient_id'],'channel':'synthetic_calls','storage':tab})
    # Invalidate pending playback in ALL other already-open calls immediately.
    rows=c.execute("SELECT record FROM sessions WHERE subject=? AND id<>?",(s['patient_id'],s['id'])).fetchall()
    for row in rows:
        other=json.loads(row[0])
        if other['phase'] in END or other['suppressed']:continue
        other['suppressed']=True;other['external_consent']=False;other['external_scopes']=[]
        if not other['urgent']:
            cancel(other,'other_session_optout');other['phase']='closed';other['outcome']='opted_out'
        note(other,'contact_suppressed',scope='future_calls',source='other_session')
        db.session_save(c,other)
def run_event(c,s,evt):
    source=db.contact_hold(c,s['patient_id'])
    if source and source!=s['id'] and not s.get('urgent'):
        db.pause_routine(s)  # closed sessions still process a final contact opt-out below
    was_urgent=bool(s.get('urgent'))
    # Invalidate pending audio from a card revoked after the session began.
    cards=studio.active_cards(c,s['policy_version'])
    last=next((m for m in reversed(s['history']) if m['role']=='assistant'),{})
    if last.get('behavior_id') and last.get('generation')==s['generation'] and last['behavior_id'] not in {v['id'] for v in cards}:
        cancel(s,'released_behavior_revoked');note(s,'policy_revocation_applied',card_id=last['behavior_id'])
    if s['verified'] and s['consent'] and s['phase'] not in END:
        merged={o['id']:o for o in s['observations']}
        merged.update({o['id']:o for o in db.load_memory(c,s['patient_id'])})
        s['observations']=list(merged.values())
    before={o['id'] for o in s['observations']};supp=s['suppressed']
    # After independent approval, actually shadow new fictional input. Branch on
    # a DEEP COPY: no speech, patient mutation, writes or provider calls can escape.
    check_shadow=evt['type']=='text' and s['phase']=='check_in' and s['verified']
    bundles=studio.shadow_bundles(c,s['policy_version']) if check_shadow else []
    old=copy.deepcopy(s) if bundles else None
    r=step(s,evt,cards)
    if not was_urgent and s.get('urgent'):db.latch_contact_hold(c,s)
    for card_id,candidate in bundles:
        trial=step(copy.deepcopy(old),evt,candidate)
        note(s,'shadow_comparison',candidate=card_id,active_act=r['act'],candidate_act=trial['act'],
             changed=(r['act'],r['text'])!=(trial['act'],trial['text']),active_text=r['text'],candidate_text=trial['text'],
             candidate_spoken=False,candidate_writes=False)
    if not supp and s['suppressed']:record_suppression(c,s)
    if r['act']=='verified' and s['verified'] and not evt.get('partial'):
        s['observations']=db.load_memory(c,s['patient_id'])
    for o in s['observations']:
        if o['id'] not in before:db.remember(c,s['patient_id'],o)
    for t in s['receipts']:
        c.execute('INSERT OR IGNORE INTO actions VALUES(?,?,?,?,?,?)',(t['id'],s['id'],s['patient_id'],t['kind'],t['status'],db.timestamp()))
    db.session_save(c,s)
    return r
@app.get('/')
def root():return FileResponse(ROOT/'web'/'index.html')
@app.get('/api/health')
def health():
    with db.transaction(False) as c:version=studio.active_version(c)
    held=bool(getattr(app.state,'store_hold',False) or interlock.paused());invalid=auth_mode()=='misconfigured'
    return {'status':'paused' if held else ('misconfigured' if invalid else 'ok'),'ready_for_new_sessions':not (held or invalid),'product':'Disha Care Operations Lab','synthetic_only':True,'active_version':version,'policy_version':version,'auth_mode':auth_mode(),'storage':'sqlite','clinical_release':'not approved','telephony':False}
@app.get('/api/meta')
def meta(req:Request):
    actor(req,'operator','author','reviewer','publisher')
    return {'patients':public_profiles(),'scenarios':benchmark.scenarios(),'safe_reply_templates':studio.templates(),'providers':audio.providers(),'auth_mode':auth_mode(),'synthetic_only':True,'languages':['English','Hinglish'],'market':'India synthetic fixture only','capabilities':{'outbound_phone':False,'whatsapp':False,'human_transfer':False,'local_review_notes':True,'emergency_dispatch':False}}
@app.get('/api/metrics')
def metrics(req:Request):
    actor(req,'operator','author','reviewer','publisher')
    with db.transaction(False) as c:
        out=dict(c.execute("SELECT count(*) AS sessions,coalesce(sum(user_turns),0) AS turns,coalesce(sum(urgent),0) AS urgent,coalesce(sum(unresolved),0) AS unresolved,coalesce(sum(blocked),0) AS blocked FROM session_stats").fetchone())
        out.update(opt_outs=c.execute('SELECT count(*) FROM (SELECT subject FROM blocklist UNION SELECT subject FROM blocklist_guard)').fetchone()[0],active_version=studio.active_version(c),scope='local synthetic database')
        return out
@app.post('/api/sessions')
def create(b:Start,req:Request):
    actor(req,'operator')
    if getattr(app.state,'store_hold',False) or interlock.paused():raise HTTPException(503,'New sessions paused after a store failure. Restore and explicitly resume the local lab.')
    scenario=next((x for x in benchmark.scenarios() if x['id']==b.scenario_id),None)
    if b.scenario_id and not scenario:raise HTTPException(404,'Unknown synthetic scenario')
    subject=b.patient_id or (scenario or {}).get('patient_id') or 'anaya'
    if subject not in PATIENTS:raise HTTPException(404,'Unknown synthetic participant')
    flags=(scenario or {}).get('faults',{})|b.faults
    with db.transaction() as c:
        hold=db.contact_hold(c,subject)
        s=initial(subject,studio.active_version(c),flags|({'open_urgent':True} if hold else {}),db.is_suppressed(c,subject))
        if hold:
            s.update(contact_hold=True,contact_hold_reason=db.HOLD_MESSAGE,outcome='routine_contact_paused')
            note(s,'routine_contact_paused',reason='unresolved_synthetic_signal',new_contact=False,dispatch=False)
        s['scenario_id']=b.scenario_id;s['agenda']={'dinner':'not_discussed','activity':'not_discussed'}
        db.session_save(c,s);db.audit(c,'synthetic_session_created',{'id':s['id'],'phase':s['phase'],'policy_version':s['policy_version']})
        return s
@app.get('/api/sessions')
def sessions(req:Request,limit:int=Query(30,ge=1,le=100)):
    actor(req,'operator','reviewer')
    with db.transaction(False) as c:
        rows=[json.loads(r[0]) for r in c.execute('SELECT record FROM sessions ORDER BY touched DESC LIMIT ?',(limit,))]
        return {'sessions':[{k:s[k] for k in ('id','patient_id','scenario_id','phase','created_at','outcome','urgent','policy_version')} for s in rows]}
@app.get('/api/sessions/{sid}')
def get(sid:str,req:Request,after_seq:int|None=Query(None,ge=0)):
    actor(req,'operator','reviewer')
    with db.transaction(False) as c:
        if after_seq is not None:
            row=c.execute("SELECT json_extract(record,'$.seq') FROM sessions WHERE id=?",(sid,)).fetchone()
            if not row:raise HTTPException(404,'Unknown synthetic session')
            if row[0]==after_seq:return {'id':sid,'seq':after_seq,'unchanged':True}
        return db.session_get(c,sid)
_inflight_lock = threading.Lock()
_inflight_events = {}


def _prior_event(c, sid, event_id, signature):
    prior = c.execute(
        'SELECT event_sig,result FROM event_replies WHERE session_id=? AND key=?',
        (sid, event_id),
    ).fetchone()
    if not prior:
        return None
    if prior['event_sig'] != signature:
        raise HTTPException(409, 'Event key reused for different input')
    session = db.session_get(c, sid)
    return {
        'session': session,
        'reply': silence(session, 'noop'),
        'duplicate': True,
        'original_act': json.loads(prior['result'])['act'],
    }


@app.post('/api/sessions/{sid}/events')
def submit(sid:str,b:Turn,req:Request):
    actor(req,'operator');payload=b.model_dump(exclude={'event_id'});priority=False
    if b.type in ('text','partial') and b.text:
        r0=screen(b.text)
        from .safety import contact_intent
        priority=r0['level'] in ('urgent','crisis') or contact_intent(b.text) in ('end','opt_out')
        if r0['level'] in ('urgent','crisis'):req.state.local_safety_hint=safety_reply(r0['level'],'unknown','en')
    if b.type in ('text','partial') and not b.text:raise HTTPException(422,'Transcript text is required')
    if not b.event_id:
        return _apply_event(sid,b,payload,priority,None)

    # Retries for a single stop must not queue a separate SQLite writer each.
    # Share only a completion signal. Each caller reads its own durable receipt.
    sig = hashlib.sha256(db.jsontext(payload).encode()).hexdigest()
    key = (str(db._path()),sid,b.event_id)
    with _inflight_lock:
        pending = _inflight_events.get(key)
        if pending is None:
            leader = _inflight_events[key] = threading.Event()
    if pending is not None:
        pending.wait(0.22 if priority else 5.0)
        with db.transaction(False,wait_ms=100 if priority else 1000) as c:
            prior = _prior_event(c,sid,b.event_id,sig)
            if prior is not None:
                return prior
        # The first writer may have failed. Retry inside the original atomic boundary.
        return _apply_event(sid,b,payload,priority,sig)
    try:
        return _apply_event(sid,b,payload,priority,sig)
    finally:
        with _inflight_lock:
            _inflight_events.pop(key,None)
            leader.set()


def _apply_event(sid,b,payload,priority,sig):
    with db.transaction(wait_ms=220 if priority else 10000) as c:
        if b.event_id:
            prior = _prior_event(c,sid,b.event_id,sig)
            if prior is not None:
                return prior
        s=db.session_get(c,sid)
        if (interlock.paused() or getattr(app.state,'store_hold',False)) and payload['type'] in ('text','partial','verify','consent_external'):
            # Do not resume ordinary advice; permit stop, consent withdrawal and safety events only.
            from .safety import contact_intent
            text=payload.get('text','');risk=screen(text)
            permitted=(contact_intent(text) in ('end','opt_out') or risk['level'] in ('urgent','crisis') or s['urgent'] or
                       (payload['type']=='consent_external' and not payload.get('value')))
            if not permitted:raise HTTPException(503,'Routine check-ins paused after data-store failure.')
        if b.utterance_seq is not None:
            cur=s.get('asr_cursor') or {'seq':0,'revision':0,'final':False}
            stale=b.utterance_seq<cur['seq'] or (b.utterance_seq==cur['seq'] and (cur['final'] or b.revision<=cur['revision']))
            if stale:
                note(s,'stale_transcript_ignored',utterance_seq=b.utterance_seq,revision=b.revision)
                db.session_save(c,s)
                return {'session':s,'reply':silence(s,'noop'),'duplicate':True,'reason':'stale_transcript'}
            s['asr_cursor']={'seq':b.utterance_seq,'revision':b.revision,'final':b.type=='text'}
        r=run_event(c,s,payload)
        if b.event_id:c.execute('INSERT INTO event_replies VALUES(?,?,?,?)',(sid,b.event_id,sig,db.jsontext({'act':r['act'],'generation':r['generation']})))
        return {'session':s,'reply':r,'duplicate':False}
@app.post('/api/sessions/{sid}/replay')
def replay(sid:str,req:Request):
    actor(req,'operator')
    if getattr(app.state,'store_hold',False) or interlock.paused():raise HTTPException(503,'Scripted replays paused after storage failure.')
    with db.transaction() as c:
        s=db.session_get(c,sid)
        if s.get('replayed'):return s
        hold=db.contact_hold(c,s['patient_id'])
        if hold and hold!=s['id']:
            db.pause_routine(s)
            note(s,'replay_blocked',reason='unresolved_synthetic_signal')
            db.session_save(c,s)
            return s  # do not run scripted writes/turns through a held contact
        scenario=next((a for a in benchmark.scenarios() if a['id']==s.get('scenario_id')),None)
        if not scenario:raise HTTPException(409,'Select a scenario before replay')
        for e in scenario['events']:run_event(c,s,e)
        s['replayed']=True;note(s,'replay_finished',audio_received=False);db.session_save(c,s)
        return s
@app.get('/api/inbox')
def inbox(req:Request):
    actor(req,'operator','author','reviewer','publisher')
    out=[{'id':'night-shift-seed','title':'A night-shift caller needs a pause','description':'A synthetic caller was resting after working overnight. Teach a routine acknowledgement and test near misses.','severity':'routine','session_id':None,'seeded':True}]
    with db.transaction(False) as c:
        for row in c.execute('SELECT record FROM sessions ORDER BY touched DESC LIMIT 80'):
            s=json.loads(row[0])
            for x in s['events']:
                if x['kind'] in ('safety_interrupt','risk_clarification','observation_recorded','disconnected','policy_revocation_applied','preflight_denied'):
                    out.append({'id':s['id']+'-'+str(x['seq']),'title':x['kind'].replace('_',' ').capitalize(),'description':x['detail'].get('reason','Inspect the synthetic decision timeline.'),'severity':'critical' if x['kind']=='safety_interrupt' else 'review','session_id':s['id'],'seeded':False})
    return {'cases':out}
def compact_suite(result):
    keys=('id','title','family','status','critical','reason')
    return {'summary':result['summary'],'cases':[{k:r[k] for k in keys if k in r} for r in result['cases']]}
@app.get('/api/evaluation')
def latest(req:Request,compact:bool=False):
    actor(req,'operator','author','reviewer','publisher')
    with db.transaction(False) as c:
        col='catalog' if compact else 'record'
        r=c.execute('SELECT id,'+col+' AS value FROM evaluations ORDER BY id DESC LIMIT 1').fetchone()
        if r:
            data=json.loads(r['value']) if r['value'] else compact_suite(json.loads(c.execute('SELECT record FROM evaluations WHERE id=?',(r['id'],)).fetchone()[0]))
            return {**data,'run_id':r['id']}
        return {'run_id':None,'summary':{'total':len(benchmark.inventory()),'passed':0,'failed':0,'unscored':len(benchmark.inventory()),'run_at':None,'timing_scope':'not run'},'cases':[]}
@app.get('/api/evaluations/{run_id}/cases/{case_id}')
def evaluation_case(run_id:int,case_id:str,req:Request):
    actor(req,'operator','author','reviewer','publisher')
    with db.transaction(False) as c:
        r=c.execute('SELECT catalog FROM evaluations WHERE id=?',(run_id,)).fetchone()
        if not r:raise HTTPException(404,'This replay is no longer retained. Refresh the quality lab.')
        data=json.loads(r[0]) if r[0] else compact_suite(json.loads(c.execute('SELECT record FROM evaluations WHERE id=?',(run_id,)).fetchone()[0]))
        i=next((i for i,v in enumerate(data['cases']) if v['id']==case_id),None)
        if i is None:raise HTTPException(404,'Unknown scenario in this replay')
        full=c.execute('SELECT json_extract(record,?) FROM evaluations WHERE id=?',(f'$.cases[{i}]',run_id)).fetchone()[0]
        return {**json.loads(full),'run_id':run_id}
def run_dashboard_quality(cards):
    env={k:v for k,v in os.environ.items() if k.upper() in {'PATH','SYSTEMROOT','WINDIR','COMSPEC','TEMP','TMP','TMPDIR','LANG','LC_ALL','LIBRARY_PATH','LD_LIBRARY_PATH','DYLD_LIBRARY_PATH','PYTHONUTF8'}}
    env.update(PYTHONNOUSERSITE='1',PYTHONDONTWRITEBYTECODE='1',DISHA_ENABLE_EXTERNAL_PROVIDERS='false')
    try:
        r=subprocess.run([sys.executable,'-m','disha.quality_worker'],cwd=ROOT,env=env,input=db.jsontext(cards).encode(),stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=45,check=True)
        data=json.loads(r.stdout);rows=data['cases'];s=data['summary'];ids={r['id'] for r in benchmark.inventory()}
        if len(rows)!=len(ids) or {r['id'] for r in rows}!=ids or s['total']!=len(rows):raise ValueError
        if any(r.get('status') not in ('pass','fail','unscored') for r in rows) or any(s[key]!=sum(r['status']==val for r in rows) for key,val in [('passed','pass'),('failed','fail'),('unscored','unscored')]):raise ValueError
        return data
    except (OSError,subprocess.SubprocessError,KeyError,ValueError,TypeError,AttributeError):
        raise HTTPException(503,'Quality replay did not finish. No passing result was recorded; the previous report remains historical.') from None
@app.post('/api/evaluation')
def run(req:Request,compact:bool=False):
    actor(req,'operator','author','reviewer','publisher')
    if not RUN_LOCK.acquire(False):raise HTTPException(409,'Another evaluation is running')
    try:
        with db.transaction(False) as c:ver=studio.active_version(c);cards=studio.active_cards(c)
        result=run_dashboard_quality(cards);result['summary'].update(policy_version=ver,run_at=db.timestamp())
        catalog=compact_suite(result);full_json=db.jsontext(result);cat_json=db.jsontext(catalog)
        with db.transaction() as c:
            rid=c.execute('INSERT INTO evaluations(record,recorded,catalog) VALUES(?,?,?)',(full_json,db.timestamp(),cat_json)).lastrowid
            c.execute('DELETE FROM evaluations WHERE id NOT IN (SELECT id FROM evaluations ORDER BY id DESC LIMIT 3)')
        return {**(catalog if compact else result),'run_id':rid}
    finally:RUN_LOCK.release()
@app.get('/api/sessions/{sid}/summary')
def summary(sid:str,req:Request):
    actor(req,'operator','reviewer')
    with db.transaction(False) as c:s=db.session_get(c,sid)
    return {'scope':'Synthetic review; never a diagnosis or proof of delivery','session_id':sid,
        'phase':s['phase'],'outcome':s['outcome'],'agenda':s.get('agenda',{}),'reported_observations':s['observations'] if s['verified'] else [],
        'local_action_receipts':s['receipts'],'unresolved_safety':s['urgent'] or s['phase']=='risk_check',
        'playback':s['playback'],'sources':list({(e['source'],e['revision']):e for m in s['history'] for e in m.get('evidence',[])}.values()),
        'external_action_taken':False,'active_version_at_start':s['policy_version'],'contact_suppressed':s['suppressed']}
app.include_router(studio.router)
app.include_router(audio.router)
app.mount('/static',StaticFiles(directory=ROOT/'web'),name='static')
