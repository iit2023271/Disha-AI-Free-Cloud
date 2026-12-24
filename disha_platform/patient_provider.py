"""Explicitly gated Sarvam STT for disposable fictional encounters only.

This adapter never commits a conversational turn, stores audio, uses client-supplied
provider URLs/keys, or retries a request with an uncertain provider outcome.
"""
from __future__ import annotations
import asyncio
import array
import math
import re
import sys
import os
from dataclasses import dataclass
from fastapi import APIRouter,HTTPException,Request
from pydantic import BaseModel,ConfigDict,Field,StrictBool
from starlette.concurrency import run_in_threadpool
from . import patient,records
from .storage import DomainError
from .storage.core import ident,uid,checksum
from disha import audio

MAX_SECONDS=8
MAX_WAV=MAX_SECONDS*32000+4096
CLIPS_PER_ENCOUNTER=6
CLIPS_PER_TENANT_DAY=120
GLOBAL_PER_DAY=240
INFLIGHT_TENANT=3
BUDGET_TTL=40
POLL=.20
DDL=(
"""CREATE TABLE IF NOT EXISTS dpv_grants (
 tenant_id TEXT NOT NULL,session_id TEXT NOT NULL,subject_id TEXT NOT NULL,
 allowed INTEGER NOT NULL,epoch INTEGER NOT NULL,attempts INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(tenant_id,session_id),
 FOREIGN KEY(tenant_id,session_id) REFERENCES ds_sessions(tenant_id,session_id))""",
"""CREATE INDEX IF NOT EXISTS dpv_subject_grants ON dpv_grants(tenant_id,subject_id,allowed)""",
"""CREATE TABLE IF NOT EXISTS dpv_daybudget (
 scope TEXT NOT NULL,day INTEGER NOT NULL,attempts INTEGER NOT NULL,PRIMARY KEY(scope,day))""",
"""CREATE TABLE IF NOT EXISTS dpv_reservations (
 ticket TEXT PRIMARY KEY,tenant_id TEXT NOT NULL,session_id TEXT NOT NULL,expires_at DOUBLE PRECISION NOT NULL,
 FOREIGN KEY(tenant_id,session_id) REFERENCES dpv_grants(tenant_id,session_id))""",
"""CREATE INDEX IF NOT EXISTS dpv_res_active ON dpv_reservations(tenant_id,expires_at)""",
"""CREATE TABLE IF NOT EXISTS dpv_autotickets (
 tenant_id TEXT NOT NULL,session_id TEXT NOT NULL,event_id TEXT NOT NULL,owner_id TEXT NOT NULL,
 epoch INTEGER NOT NULL,version INTEGER NOT NULL,digest TEXT NOT NULL,expires_at DOUBLE PRECISION NOT NULL,
 PRIMARY KEY(tenant_id,session_id,event_id),
 FOREIGN KEY(tenant_id,session_id) REFERENCES dpv_grants(tenant_id,session_id))""",
"""CREATE INDEX IF NOT EXISTS dpv_auto_expiry ON dpv_autotickets(tenant_id,expires_at)""",
)
_INVALIDATE="""UPDATE dpv_grants SET allowed=0,epoch=epoch+1
 WHERE tenant_id=NEW.tenant_id AND subject_id=NEW.subject_id AND allowed=1"""


def initialize(store):
    with store.tx() as c:
        if store.pg:c.execute('SELECT pg_advisory_xact_lock(537822151)')
        for q in DDL:c.execute(q)
        columns=({r['column_name'] for r in c.all("SELECT column_name FROM information_schema.columns WHERE table_schema=current_schema() AND table_name='dpv_grants'")}
                 if store.pg else {r['name'] for r in c.all('PRAGMA table_info(dpv_grants)')})
        if 'hands_free' not in columns:
            c.execute('ALTER TABLE dpv_grants ADD COLUMN hands_free INTEGER NOT NULL DEFAULT 0 CHECK(hands_free IN (0,1))')
        # Ordinary patient/staff preference withdrawal must invalidate old encounter
        # grants irreversibly. Regrant of a global scope cannot reauthorize old audio.
        condition="NEW.scope IN ('voice','external','contact') AND NEW.allowed=0"
        if store.pg:
            c.execute("CREATE OR REPLACE FUNCTION dpv_invalidate_f() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "+_INVALIDATE+"; RETURN NEW; END $$")
            c.execute("DROP TRIGGER IF EXISTS dpv_invalidate ON ds_consents")
            c.execute("CREATE TRIGGER dpv_invalidate AFTER INSERT OR UPDATE ON ds_consents FOR EACH ROW WHEN ("+condition+") EXECUTE FUNCTION dpv_invalidate_f()")
        else:
            for op in ('INSERT','UPDATE'):
                c.execute('CREATE TRIGGER IF NOT EXISTS dpv_rev_'+op+' AFTER '+op+' ON ds_consents WHEN '+condition+' BEGIN '+_INVALIDATE+'; END')


def available():
    return os.getenv('DISHA_PATIENT_SARVAM_STT','').lower()=='true' and bool(os.getenv('SARVAM_API_KEY','').strip())


def credential():
    if not available():raise DomainError('external_transcription_disabled',503)
    return os.environ['SARVAM_API_KEY'].strip()


def _context(svc,c,cookie,sid,*,lock=False,allow_stop=False):
    store=svc.store
    a,r=patient._who(store,c,cookie,lock=lock)
    if not sid or r['active_session']!=sid:raise DomainError('encounter_not_found',404)
    store._subject(c,a,r['subject_id'],lock)
    s=store._session(c,a,sid)
    if s['subject_id']!=r['subject_id'] or s['owner_id']!=a.actor_id:raise DomainError('encounter_not_found',404)
    if allow_stop:return a,r,s
    state=c.one('SELECT verified,local_hold FROM dg_sessions WHERE tenant_id=? AND session_id=?',(a.tenant_id,sid))
    if not state or not state['verified'] or s['state']!='open':raise DomainError('open_verified_checkin_required',403)
    if not store._allowed(c,a,r['subject_id'],'contact'):raise DomainError('contact_not_permitted',403)
    if state['local_hold'] or records.flagged(c,a.tenant_id,r['subject_id'],'urgent'):raise DomainError('local_safety_hold',409)
    # No prior general preference is implicitly a cloud grant. Explicit "no" blocks.
    off=c.one("""SELECT scope FROM ds_consents WHERE tenant_id=? AND subject_id=?
      AND scope IN ('voice','external') AND allowed=0 LIMIT 1""",(a.tenant_id,r['subject_id']))
    if off:raise DomainError('voice_preference_off',403)
    return a,r,s


def choose(svc,cookie,sid,allowed,hands_free_low_risk=False):
    if type(allowed) is not bool or type(hands_free_low_risk) is not bool or (not allowed and hands_free_low_risk):raise DomainError('invalid_consent')
    if allowed:credential()
    with svc.store.tx() as c:
        a,r,s=_context(svc,c,cookie,sid,lock=True,allow_stop=not allowed)
        c.execute("""INSERT INTO dpv_grants(tenant_id,session_id,subject_id,allowed,epoch,hands_free) VALUES(?,?,?,?,1,?)
            ON CONFLICT(tenant_id,session_id) DO UPDATE SET allowed=excluded.allowed,epoch=dpv_grants.epoch+1,hands_free=excluded.hands_free""",
            (a.tenant_id,sid,r['subject_id'],int(allowed),int(hands_free_low_risk)))
        row=c.one('SELECT epoch FROM dpv_grants WHERE tenant_id=? AND session_id=?',(a.tenant_id,sid))
        svc.store.audit(c,a,'external_stt_'+('enabled' if allowed else 'withdrawn'),sid)
    return {'session_id':sid,'allowed':allowed,'hands_free_low_risk':hands_free_low_risk,'epoch':row['epoch'],'purpose':'one_encounter_sarvam_stt'}


def status(svc,cookie):
    with svc.store.tx(False) as c:
        a,r=patient._who(svc.store,c,cookie)
        row=c.one('SELECT allowed,epoch,hands_free FROM dpv_grants WHERE tenant_id=? AND session_id=?',(a.tenant_id,r['active_session'])) if r['active_session'] else None
    return {'available':available(),'provider':'sarvam','mode':'optional_external_stt','scope':'one_encounter_sarvam_stt',
            'max_seconds':MAX_SECONDS,'granted':bool(row and row['allowed']),'epoch':row['epoch'] if row else 0,
            'hands_free_low_risk':bool(row and row['allowed'] and row['hands_free']),'connection_verified':False,'requires_confirmation':True}


@dataclass(frozen=True)
class Lease:
    tenant:str
    session:str
    epoch:int
    version:int
    ticket:str
    hands_free:bool


def authorize(svc,cookie,sid,epoch,*,reserve=False,lease=None,finalize=False,auto_ticket=None):
    credential()
    store=svc.store
    with store.tx(write=reserve or finalize) as c:
        a,r,s=_context(svc,c,cookie,sid,lock=reserve or finalize)
        g=c.one('SELECT allowed,epoch,attempts,hands_free FROM dpv_grants WHERE tenant_id=? AND session_id=?',(a.tenant_id,sid))
        if not g or not g['allowed'] or epoch!=g['epoch']:raise DomainError('external_voice_permission_changed',403)
        now=store._job_now(c)
        if lease:
            active=c.one('SELECT ticket FROM dpv_reservations WHERE ticket=? AND tenant_id=? AND session_id=? AND expires_at>?',
                         (lease.ticket,a.tenant_id,sid,now))
            if not active or lease.version!=s['version']:raise DomainError('recording_no_longer_current',409)
            if finalize:
                if auto_ticket:
                    event_id,text=auto_ticket
                    c.execute('DELETE FROM dpv_autotickets WHERE tenant_id=? AND expires_at<=?',(a.tenant_id,now))
                    c.execute('INSERT INTO dpv_autotickets VALUES(?,?,?,?,?,?,?,?)',
                              (a.tenant_id,sid,event_id,a.actor_id,epoch,s['version'],checksum(event_id+'|'+text),now+30))
                c.execute('DELETE FROM dpv_reservations WHERE ticket=? AND tenant_id=?',(lease.ticket,a.tenant_id))
        if finalize and lease:
            state=c.one("SELECT last_fragment FROM dg_sessions WHERE tenant_id=? AND session_id=?",(a.tenant_id,sid))
            return state["last_fragment"]
        if not reserve:return None
        if g['attempts']>=CLIPS_PER_ENCOUNTER:raise DomainError('encounter_voice_budget_reached',429)
        day=int(now//86400)
        # One global budget row, then tenant budget in a consistent order. Neither is a
        # long-lived lock: no outbound I/O inside the transaction. Count *attempts*, not success.
        for scope,cap in (('global',GLOBAL_PER_DAY),('tenant:'+a.tenant_id,CLIPS_PER_TENANT_DAY)):
            c.execute('INSERT INTO dpv_daybudget VALUES(?,?,0) ON CONFLICT DO NOTHING',(scope,day))
            changed=c.execute('UPDATE dpv_daybudget SET attempts=attempts+1 WHERE scope=? AND day=? AND attempts<?',(scope,day,cap)).rowcount
            if not changed:raise DomainError('daily_voice_budget_reached',429)
        c.execute('DELETE FROM dpv_reservations WHERE tenant_id=? AND expires_at<=?',(a.tenant_id,now))
        if c.one('SELECT COUNT(*) AS n FROM dpv_reservations WHERE tenant_id=?',(a.tenant_id,))['n']>=INFLIGHT_TENANT:raise DomainError('external_voice_busy',429)
        ticket=uid()
        c.execute('UPDATE dpv_grants SET attempts=attempts+1 WHERE tenant_id=? AND session_id=?',(a.tenant_id,sid))
        c.execute('INSERT INTO dpv_reservations VALUES(?,?,?,?)',(ticket,a.tenant_id,sid,now+BUDGET_TTL))
        return Lease(a.tenant_id,sid,epoch,s['version'],ticket,bool(g['hands_free']))


def consume_auto(store,c,a,session_id,event_id,expected_version,text):
    """Call inside normal turn's subject-locked transaction after idempotent replay.
    Tickets authorize only the very same non-personal phrase for 30s. No new provider
    call, no regrant resurrection; an expired ticket cannot bypass manual confirmation.
    """
    row=c.one("""SELECT t.owner_id,t.epoch,t.version,t.digest,t.expires_at,g.allowed,g.epoch AS current_epoch,g.hands_free
               FROM dpv_autotickets t JOIN dpv_grants g ON t.tenant_id=g.tenant_id AND t.session_id=g.session_id
               WHERE t.tenant_id=? AND t.session_id=? AND t.event_id=?""",(a.tenant_id,session_id,event_id))
    if (not row or a.actor_id!=row['owner_id'] or expected_version!=row['version'] or row['digest']!=checksum(event_id+'|'+text)
            or row['expires_at']<=store._job_now(c) or row['epoch']!=row['current_epoch']
            or not row['allowed'] or not row['hands_free'] or not available()):
        raise DomainError('hands_free_confirmation_required',409)
    c.execute('DELETE FROM dpv_autotickets WHERE tenant_id=? AND session_id=? AND event_id=?',(a.tenant_id,session_id,event_id))


def release(store,lease):
    with store.tx() as c:c.execute('DELETE FROM dpv_reservations WHERE ticket=? AND tenant_id=?',(lease.ticket,lease.tenant))


async def send_to_sarvam(wavefile):
    # Same provider multipart contract as the v1 WAV adapter. No redirects/retry,
    # no contact/session IDs, source text, original filename or recorder metadata.
    return await audio._json(audio.SARVAM+'/speech-to-text',credential(),cap=32000,
        files={'file':('synthetic.wav',wavefile,'audio/wav')},
        data={'model':'saaras:v4','mode':'codemix','language_code':'unknown'})


# Deliberately finite. No fuzzy matching, keywords, digits, pronoun resolution,
# language translation, contextual "yes"/"no", or arbitrary punctuation removal.
_AUTO_PHRASES={
    'who are you':'identity',
    'are you an ai':'identity',
    'can you speak more slowly':'pace',
    'please speak more slowly':'pace',
}
_NEUTRAL='Review these words or type what you meant. The conversation is paused; nothing was submitted.'


def usable_signal(wavefile):
    """Gross recording checks only; this is NOT confidence, ASR accuracy or a speech detector."""
    samples=array.array('h');samples.frombytes(wavefile[44:])
    if sys.byteorder!='little':samples.byteswap()
    if not 10400<=len(samples)<=68000:return False
    n=len(samples);mean=sum(samples)/n
    if abs(mean)>2000 or sum(abs(x)>=32112 for x in samples)>n*.0005:return False
    # Require both quiet endpoint windows (do not auto-submit a likely truncated clip)
    # and multiple active 20ms windows. Silence, DC, continuous hum and clipping fail.
    rms=[math.sqrt(sum((x-mean)**2 for x in samples[k:k+320])/320) for k in range(0,n-319,320)]
    peak=max(rms)
    if not 180<=peak<=16000:return False
    quiet=max(90,peak*.10);active=max(150,peak*.22)
    return max(rms[:3]+rms[-3:])<=quiet and sum(x>=active for x in rms)>=12


def handsfree_hint(text,language,wavefile,opt_in):
    ok=False;purpose=None
    if opt_in and language=='en-IN' and text.isascii() and len(text)<=48 and re.fullmatch(r'[A-Za-z]+(?: [A-Za-z]+)*[?.]?',text):
        purpose=_AUTO_PHRASES.get(text.lower().rstrip('?.'))
        ok=bool(purpose and usable_signal(wavefile))
    return {'auto_eligible':ok,'low_risk_purpose':purpose if ok else None,
            'requires_confirmation':not ok,'routine_paused':not ok,
            'review_prompt':None if ok else _NEUTRAL,'confidence_basis':'no_model_confidence_available'}


def close_grant(store,sid,epoch):
    from .personal import CLINIC,OWNER
    with store.tx() as c:
        c.execute("""UPDATE dpv_grants SET allowed=0,epoch=epoch+1 WHERE tenant_id IN (?,?)
            AND session_id=? AND epoch=?""",(CLINIC,OWNER[0],sid,epoch))

async def transcribe(svc,cookie,sid,epoch,raw,*,sender=send_to_sarvam,expected_version=None):
    if len(raw)>MAX_WAV:raise DomainError('clip_too_large',413)
    try:wavefile=audio._wav(raw,source=True)
    except HTTPException:raise DomainError('pcm16_mono_16khz_required',422) from None
    if len(wavefile)>44+MAX_SECONDS*32000:raise DomainError('clip_too_long',413)
    lease=await run_in_threadpool(authorize,svc,cookie,sid,epoch,reserve=True)
    task=None;finalized=False
    try:
        if expected_version is not None and lease.version!=expected_version:
            raise DomainError("recording_no_longer_current",409)
        await run_in_threadpool(authorize,svc,cookie,sid,epoch,lease=lease)
        async with asyncio.timeout(17):
            task=asyncio.create_task(sender(wavefile))
            while True:
                done,_=await asyncio.wait({task},timeout=POLL)
                await run_in_threadpool(authorize,svc,cookie,sid,epoch,lease=lease)
                if done:break
            try:
                obj=task.result();text=audio._txt(obj.get('transcript'))
                language=audio._language(obj.get('language_code'))
                if len(text)>2000:raise ValueError
            except (HTTPException,ValueError,AttributeError):raise DomainError('external_transcription_unavailable',503) from None
            # Last authorization check and permit closure share one locked transaction.
            # There is no additional async cleanup before returning these draft words.
            hint=handsfree_hint(text,language,wavefile,lease.hands_free)
            event_id='asr-'+uid() if hint['auto_eligible'] else None
            fragment=await run_in_threadpool(authorize,svc,cookie,sid,epoch,lease=lease,finalize=True,auto_ticket=(event_id,text) if event_id else None)
            finalized=True
            return {'text':text,'language':language,'provider':'sarvam','committed':False,'stored_audio':False,
                    'expected_version':lease.version,'event_id':event_id,**hint,**patient.safety_preview(text,fragment)}
    except TimeoutError:raise DomainError('external_transcription_timeout',504) from None
    finally:
        if task and not finalized:
            if not task.done():task.cancel()
            await asyncio.gather(task,return_exceptions=True)
        # Never return a transcript if storage failed. Crashes free slots via TTL.
        if not finalized:await run_in_threadpool(release,svc.store,lease)


class Choice(BaseModel):
    model_config=ConfigDict(extra='forbid',strict=True)
    session_id:str=Field(min_length=1,max_length=96)
    allowed:StrictBool
    hands_free_low_risk:StrictBool=False


def build_router(svc):
    router=APIRouter(prefix='/api/patient/provider',tags=['Fictional external speech'])
    @router.get('/status')
    def info(req:Request):return status(svc,req.cookies.get(patient.COOKIE))
    @router.post('/consent')
    def consent(req:Request,item:Choice):
        return choose(svc,req.cookies.get(patient.COOKIE),item.session_id,item.allowed,item.hands_free_low_risk)
    @router.post('/transcribe')
    async def clip(req:Request):
        cookie=req.cookies.get(patient.COOKIE);sid=ident(req.headers.get('x-disha-encounter'))
        epoch=req.headers.get('x-disha-voice-epoch','')
        if not epoch.isascii() or not epoch.isdigit() or not 1<=len(epoch)<=9:raise DomainError('invalid_voice_epoch')
        epoch=int(epoch)
        if req.headers.get('content-type','').split(';')[0].lower() not in ('audio/wav','audio/x-wav'):raise DomainError('wav_required',415)
        await run_in_threadpool(authorize,svc,cookie,sid,epoch)
        raw=bytearray()
        try:
            async with asyncio.timeout(12):
                async for part in req.stream():
                    if len(raw)+len(part)>MAX_WAV:raise DomainError('clip_too_large',413)
                    raw.extend(part)
        except TimeoutError:raise DomainError('clip_upload_timeout',408) from None
        return await transcribe(svc,cookie,sid,epoch,bytes(raw))
    return router
