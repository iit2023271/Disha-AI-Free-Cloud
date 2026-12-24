"""Read-only suitability preflight + single-attempt external egress permit.

Never perform inference here. Only an authenticated synthetic encounter is eligible.
All model results are optional suggestions; expiry, state mismatch, duplicate delivery,
unknown data shape or store outage means the deterministic controller keeps ownership.
"""
from __future__ import annotations
import hashlib
import hmac
import json
import re
from . import patient,records,language,studio,helpdesk,followups
from .storage import DomainError
from .storage.core import ident,bound
from disha import safety
from disha.conversation import normalize,HINDI
from disha.studio import match_card

TTL=60
PROVIDERS=frozenset({"openai","local-compatible","local-medgemma"})
# Safe context categories only. A private disease, care plan, receipt or even an
# internal category such as 'allergy' is never sent out as conversation history.
_PUBLIC={'identity':'identity','repeat':'repeat','clarify':'clarify','greeting':'social_greeting',
         'unknown':'clarify','ask_repeat':'repeat','thanks':'thanks','product_help':'help'}
_RISK=('urgent','crisis','risk_check','privacy_stop','end_unverified','opt_out')
_PERSONAL=re.compile(r"\b(?:mom|dad|sister|brother|cousin|mother|father|wife|husband|child|guardian|parent|grandma|grandmother|partner|daughter|son|niece|nephew|voicemail|privacy|private|consent|forget|withdraw|revoke|recording|unsubscribe|opt.out|password|otp|account|address|phone number|contact details|my name|call me|his|her|their|behen|bhai|meri maa|mera beta|mera naam)\b",re.I)
_PROTECT=re.compile(r"\b(?:urgent|hurt\w*|pain\w*|bleed\w*|dizz\w*|faint\w*|breath\w*|chok\w*|seiz\w*|stroke|attack|chest|numb\w*|overdos\w*|poison\w*|suicid\w*|dying|unsafe|self.harm|kill\w*|unconscious|collapse\w*|medicine|medication|symptom\w*|illness|diabet\w*|cancer|prescription|temperature|heart|pulse|glucose|blood|doctor|allerg\w*|dose|pill\w*|insulin|sick|emergency|ambulance|police|dard|saans|seene|chakkar|behosh|dawai|dava|bukhar)\b|दर्द|साँस|सांस|दवा|खून",re.I)
_EXTERNAL_SOCIAL=re.compile(r"(?:hello|hi|hey)(?: there| again)?|(?:many |oh )?thanks(?: (?:a lot|again))?|thank you(?: (?:so |very )?much)?|shukriya|dhanyavaad|can you (?:rephrase|clarify)(?: that)?|could you (?:rephrase|clarify)(?: that)?|could you explain that more simply|can you make that (?:clearer|simpler)",re.I)
DDL=(
"""CREATE TABLE IF NOT EXISTS dd_grants (
tenant_id TEXT NOT NULL,session_id TEXT NOT NULL,subject_id TEXT NOT NULL,owner_id TEXT NOT NULL,
epoch INTEGER NOT NULL,version INTEGER NOT NULL,allowed INTEGER NOT NULL,expires_at DOUBLE PRECISION NOT NULL,
PRIMARY KEY(tenant_id,session_id),FOREIGN KEY(tenant_id,session_id) REFERENCES ds_sessions(tenant_id,session_id))""",
"""CREATE INDEX IF NOT EXISTS dd_scope ON dd_grants(tenant_id,subject_id,allowed)""",
"""CREATE TABLE IF NOT EXISTS dd_attempts (
tenant_id TEXT NOT NULL,session_id TEXT NOT NULL,event_id TEXT NOT NULL,version INTEGER NOT NULL,
epoch INTEGER NOT NULL,snapshot TEXT NOT NULL,used INTEGER NOT NULL DEFAULT 0,
PRIMARY KEY(tenant_id,session_id,event_id),UNIQUE(tenant_id,session_id,version),
FOREIGN KEY(tenant_id,session_id) REFERENCES dd_grants(tenant_id,session_id))""")
_INVALIDATE="UPDATE dd_grants SET allowed=0,epoch=epoch+1 WHERE tenant_id=NEW.tenant_id AND subject_id=NEW.subject_id AND allowed=1"


def initialize(store):
    with store.tx() as c:
        if store.pg:c.execute('SELECT pg_advisory_xact_lock(537822165)')
        for q in DDL:c.execute(q)
        cols=({r['column_name'] for r in c.all("SELECT column_name FROM information_schema.columns WHERE table_schema=current_schema() AND table_name='dd_grants'")}
              if store.pg else {r['name'] for r in c.all('PRAGMA table_info(dd_grants)')})
        if 'provider' not in cols:c.execute("ALTER TABLE dd_grants ADD COLUMN provider TEXT NOT NULL DEFAULT ''")
        cond="NEW.scope IN ('contact','external') AND NEW.allowed=0"
        if store.pg:
            c.execute("CREATE OR REPLACE FUNCTION dd_invalidate_f() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "+_INVALIDATE+"; RETURN NEW; END $$")
            c.execute("DROP TRIGGER IF EXISTS dd_invalidate ON ds_consents")
            c.execute("CREATE TRIGGER dd_invalidate AFTER INSERT OR UPDATE ON ds_consents FOR EACH ROW WHEN ("+cond+") EXECUTE FUNCTION dd_invalidate_f()")
        else:
            for op in ('INSERT','UPDATE'):
                c.execute('CREATE TRIGGER IF NOT EXISTS dd_rev_'+op+' AFTER '+op+' ON ds_consents WHEN '+cond+' BEGIN '+_INVALIDATE+'; END')


def _bound(c,svc,cookie,sid,write=False):
    a,who=patient._who(svc.store,c,cookie,write)
    if who['active_session']!=sid:raise DomainError('encounter_not_found',404)
    sub=svc.store._subject(c,a,who['subject_id'],write)
    s=svc.store._session(c,a,sid)
    if s['subject_id']!=sub['subject_id'] or s['owner_id']!=a.actor_id or not sub['display_name'].startswith(('Demo ','Synthetic ')):
        raise DomainError('encounter_not_found',404)
    return a,s


def _ready(c,svc,cookie,sid,write=False):
    a,s=_bound(c,svc,cookie,sid,write)
    p=(a.tenant_id,s['subject_id']);e=(a.tenant_id,sid)
    contact=c.one("SELECT allowed,updated_at FROM ds_consents WHERE tenant_id=? AND subject_id=? AND scope='contact'",p)
    meta=c.one("SELECT verified,local_hold,last_fragment,last_topic FROM dg_sessions WHERE tenant_id=? AND session_id=?",e)
    if not contact or not contact['allowed'] or not meta or not meta['verified'] or s['state']!='open' or meta['local_hold'] or records.flagged(c,*p,'urgent'):
        return None
    return a,s,contact,meta


def inspect_locked(c,svc,cookie,session_id,event_id,expected_version,text):
    """Use an existing transaction, optionally already subject-locked. No writes."""
    try:
        ident(session_id);ident(event_id);bound(expected_version,0,128)
        if not isinstance(text,str) or not 1<=len(text.strip())<=300 or event_id.startswith('asr-'):return None
        ready=_ready(c,svc,cookie,session_id)
        if not ready:return None
        a,s,consent,meta=ready;e=(a.tenant_id,session_id)
        if s['version']!=expected_version or c.one('SELECT 1 AS n FROM ds_events WHERE tenant_id=? AND session_id=? AND event_id=?',(*e,event_id)):return None
        # Reject another speaker, withdrawal and ANY last unresolved risk in this
        # small encounter. Even a short negation ("no", "not now") never goes to a model.
        t=normalize(text)
        if (not t or any(ord(ch)<32 for ch in text) or re.search(r'[\d@:/<>]',text) or
            meta['last_fragment'] or safety.wrong_speaker(text) or safety.recording_declined(text)
            or safety.contact_intent(text) or safety.screen(text)['level']!='none'
            or _PERSONAL.search(t) or _PROTECT.search(t) or language.DISALLOW_OTHERS.search(t)):return None
        # No raw utterance or full historical event selected, only a typed public act.
        expr="(payload::jsonb ->> 'act')" if svc.store.pg else "json_extract(payload,'$.act')"
        if c.one("SELECT 1 AS n FROM ds_events WHERE tenant_id=? AND session_id=? AND kind='turn' AND "+expr+" IN ("+','.join('?' for _ in _RISK)+") LIMIT 1",(*e,*_RISK)):return None
        if (followups.intent(text)[0] or followups.TRAVEL.search(t) or followups.SCOPE.search(t)
                or language.intents(t,meta['last_topic']) or language.personal_activity_concern(t) or language.activity_order(t)
                or language.RESTRICT_ACTIVITY.search(t) or language.plan_disputed(t,meta['last_topic'])
                or language.SEEK_CLEARANCE.search(t) or helpdesk.answer_help(text)):return None
        head=studio._head(c,a.tenant_id)
        if any(match_card([card],text,'hinglish' if HINDI.search(text) else 'en') for card in json.loads(head['cards'])):return None
        last=c.one('SELECT '+expr+" AS act FROM ds_events WHERE tenant_id=? AND session_id=? AND kind='turn' ORDER BY seq DESC LIMIT 1",e)
        context=_PUBLIC.get(last['act'],'unknown') if last else 'check_in'
        social=bool(_EXTERNAL_SOCIAL.fullmatch(t.strip(' .!?')))
        snapshot=hmac.new(cookie.encode(),json.dumps([a.tenant_id,a.actor_id,s['subject_id'],session_id,event_id,expected_version,
                                 consent['updated_at'],head['epoch'],context,text],ensure_ascii=False,separators=(',',':')).encode(),hashlib.sha256).hexdigest()
        return {'context':context,'local_eligible':True,'external_eligible':social,'snapshot':snapshot}
    except Exception:
        # No inference if auth, DB, schema, fixture, policy, or argument is uncertain.
        return None


def inspect(svc,cookie,session_id,event_id,expected_version,text):
    try:
        with svc.store.tx(False) as c:return inspect_locked(c,svc,cookie,session_id,event_id,expected_version,text)
    except Exception:return None


def set_grant(svc,cookie,sid,allowed,provider='local-medgemma'):
    if allowed and (not isinstance(provider,str) or provider not in PROVIDERS):raise DomainError('unknown_model_provider')
    if type(allowed) is not bool:raise DomainError('invalid_consent')
    with svc.store.tx() as c:
        if allowed:
            ready=_ready(c,svc,cookie,sid,True)
            if not ready or ready[1]['version']>128:raise DomainError('model_permission_unavailable',403)
            a,s=ready[:2]
            off=c.one("SELECT allowed FROM ds_consents WHERE tenant_id=? AND subject_id=? AND scope='external'",(a.tenant_id,s['subject_id']))
            if provider!='local-medgemma' and off and not off['allowed']:raise DomainError('external_preference_off',403)
        else:a,s=_bound(c,svc,cookie,sid,True)
        now=svc.store._job_now(c)
        c.execute("""INSERT INTO dd_grants(tenant_id,session_id,subject_id,owner_id,epoch,version,allowed,expires_at,provider) VALUES(?,?,?,?,1,?,?,?,?) ON CONFLICT(tenant_id,session_id)
            DO UPDATE SET epoch=dd_grants.epoch+1,version=excluded.version,allowed=excluded.allowed,expires_at=excluded.expires_at,provider=excluded.provider""",
            (a.tenant_id,sid,s['subject_id'],a.actor_id,s['version'],int(allowed),now+TTL if allowed else now,provider if allowed else ''))
        epoch=c.one('SELECT epoch FROM dd_grants WHERE tenant_id=? AND session_id=?',(a.tenant_id,sid))['epoch']
        svc.store.audit(c,a,'dialogue_model_permit_on' if allowed else 'dialogue_model_permit_off',sid)
    return {'epoch':epoch,'allowed':allowed,'provider':provider if allowed else None,'version':s['version'],'expires_in_seconds':TTL if allowed else 0}


def authorized(c,svc,cookie,sid,epoch,provider='local-medgemma'):
    try:
        if type(epoch) is not int or epoch<1:return False
        ready=_ready(c,svc,cookie,sid)
        if not ready:return False
        a,s=ready[:2]
        g=c.one('SELECT * FROM dd_grants WHERE tenant_id=? AND session_id=?',(a.tenant_id,sid))
        return bool(g and provider in PROVIDERS and g['provider']==provider and g['allowed'] and g['owner_id']==a.actor_id and g['subject_id']==s['subject_id']
                    and g['epoch']==epoch and g['version']==s['version'] and g['expires_at']>svc.store._job_now(c))
    except Exception:return False


def current_eligible(svc,cookie,sid,epoch,provider='local-medgemma'):
    try:
        with svc.store.tx(False) as c:return authorized(c,svc,cookie,sid,epoch,provider)
    except Exception:return False


def claim(svc,cookie,sid,event_id,expected_version,text,epoch,snapshot,provider='local-medgemma'):
    """Reserve at most one egress attempt for an event AND for a session version.
    Successful reservation is never undone/retried even if the provider times out.
    """
    try:
        with svc.store.tx() as c:
            a,s=_bound(c,svc,cookie,sid,True)
            view=inspect_locked(c,svc,cookie,sid,event_id,expected_version,text)
            if not view or not view['local_eligible' if provider=='local-medgemma' else 'external_eligible'] or view['snapshot']!=snapshot or not authorized(c,svc,cookie,sid,epoch,provider):return False
            return c.execute('INSERT INTO dd_attempts VALUES(?,?,?,?,?,?,0) ON CONFLICT DO NOTHING',
                (a.tenant_id,sid,event_id,expected_version,epoch,snapshot)).rowcount==1
    except Exception:return False


def consume(c,svc,cookie,sid,event_id,expected_version,text,epoch,snapshot,provider='local-medgemma'):
    """Caller already holds subject lock in ordinary event transaction. No external I/O."""
    a,s=_bound(c,svc,cookie,sid)
    view=inspect_locked(c,svc,cookie,sid,event_id,expected_version,text)
    if not view or not view['local_eligible' if provider=='local-medgemma' else 'external_eligible'] or view['snapshot']!=snapshot or not authorized(c,svc,cookie,sid,epoch,provider):return False
    changed=c.execute("""UPDATE dd_attempts SET used=1 WHERE tenant_id=? AND session_id=? AND event_id=?
       AND version=? AND epoch=? AND snapshot=? AND used=0""",(a.tenant_id,sid,event_id,expected_version,epoch,snapshot)).rowcount
    if changed:c.execute('UPDATE dd_grants SET allowed=0 WHERE tenant_id=? AND session_id=? AND epoch=?',(a.tenant_id,sid,epoch))
    return changed==1
