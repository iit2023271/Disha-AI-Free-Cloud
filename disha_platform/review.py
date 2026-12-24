"""Fictional clinician operations queue, separate from policy authoring.

A review receipt records only the simulated reviewer action in THIS application:
it is not proof that a doctor received a referral, a patient is safe or a new
condition was diagnosed. Urgent and food holds cannot be released here.
"""
from __future__ import annotations

import base64
import re
import unicodedata
import json
import uuid
from typing import Literal

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from . import records
from .studio import Action
from .storage import DomainError
from .storage.core import bound, ident

REASONS = {
    "meal_dispute": ("authoritative_record_updated",),
    "urgent": ("acknowledge_urgent_hold",),
    "reported_allergy": ("retain_reported_food_constraint",),
    "allergy_review": ("retain_unverified_food_constraint",),
}
ROLES = ("clinician", "reviewer")

DDL = (
    """CREATE TABLE IF NOT EXISTS dr_requests(
           tenant_id TEXT NOT NULL, request_id TEXT NOT NULL, subject_id TEXT NOT NULL,
           flag TEXT NOT NULL, state TEXT NOT NULL, is_current INTEGER NOT NULL,
           watermark_json TEXT NOT NULL, created DOUBLE PRECISION NOT NULL,
           PRIMARY KEY(tenant_id,request_id),
           FOREIGN KEY(tenant_id,subject_id) REFERENCES ds_subjects(tenant_id,subject_id))""",
    """CREATE UNIQUE INDEX IF NOT EXISTS dr_current_subject_flag
       ON dr_requests(tenant_id,subject_id,flag) WHERE is_current=1""",
    """CREATE INDEX IF NOT EXISTS dr_pending
       ON dr_requests(tenant_id,is_current,created,request_id)""",
    """CREATE TABLE IF NOT EXISTS dr_observations(
           tenant_id TEXT NOT NULL, observation_id TEXT NOT NULL, subject_id TEXT NOT NULL,
           session_id TEXT NOT NULL, event_id TEXT NOT NULL, category TEXT NOT NULL,
           excerpt TEXT NOT NULL, draft_id TEXT NOT NULL, draft_input_hash TEXT NOT NULL,
           created DOUBLE PRECISION NOT NULL, PRIMARY KEY(tenant_id,observation_id),
           UNIQUE(tenant_id,session_id,event_id),
           FOREIGN KEY(tenant_id,session_id,event_id) REFERENCES ds_events(tenant_id,session_id,event_id),
           FOREIGN KEY(tenant_id,subject_id) REFERENCES ds_subjects(tenant_id,subject_id))""",
    """CREATE INDEX IF NOT EXISTS dr_obs_order ON dr_observations(tenant_id,created,observation_id)""",
    """CREATE INDEX IF NOT EXISTS dr_obs_consent ON dr_observations(tenant_id,subject_id)""",
    """CREATE TABLE IF NOT EXISTS dr_receipts(
           tenant_id TEXT NOT NULL, acknowledgment_id TEXT NOT NULL, request_id TEXT NOT NULL,
           actor_id TEXT NOT NULL, reason TEXT NOT NULL, response_json TEXT NOT NULL,
           PRIMARY KEY(tenant_id,acknowledgment_id),
           UNIQUE(tenant_id,request_id),
           FOREIGN KEY(tenant_id,request_id) REFERENCES dr_requests(tenant_id,request_id))""",
)


def initialize(store):
    """Install only review tables; never reconstruct a fabricated old dispute baseline."""
    with store.tx() as c:
        if store.pg:
            c.execute("SELECT pg_advisory_xact_lock(537822146)")
        for q in DDL:
            c.execute(q)


def capture(c, store, actor, subject, name):
    """Capture the watermark in the SAME transaction as the original flag, under subject lock.

    All pre-existing authority revisions count, including records not yet
    effective. A preloaded future plan cannot silently resolve this dispute.
    No patient values, clinical text, audio or summary is copied to the queue.
    """
    if name not in REASONS:
        return None
    p = (actor.tenant_id, subject)
    store._subject(c, actor, subject, lock=True)
    baseline = {}
    if name == "meal_dispute":
        rows = c.all("""SELECT source, MAX(revision) AS revision FROM dg_records
                        WHERE tenant_id=? AND subject_id=? AND kind='meal' GROUP BY source""", p)
        baseline = {r["source"]:r["revision"] for r in rows if r["source"] in records.KINDS["meal"]}
    c.execute("""UPDATE dr_requests SET is_current=0,state='superseded'
                 WHERE tenant_id=? AND subject_id=? AND flag=? AND is_current=1""", (*p, name))
    request_id = uuid.uuid4().hex
    c.execute("""INSERT INTO dr_requests(tenant_id,request_id,subject_id,flag,state,is_current,watermark_json,created)
                 VALUES(?,?,?,?,'pending',1,?,?)""",
              (actor.tenant_id, request_id, subject, name, json.dumps(baseline, sort_keys=True), store.clock()))
    store.audit(c, actor, "review_requested", request_id)
    return request_id


def _cursor(row):
    return base64.urlsafe_b64encode(json.dumps([row["created"], row["request_id"]]).encode()).decode()


def _unpack(cursor):
    try:
        a,b = json.loads(base64.b64decode(cursor.encode(), altchars=b"-_", validate=True))
        if isinstance(a,bool) or not isinstance(a,(int,float)) or not 0 <= a < 9000000000:
            raise ValueError("invalid")
        return float(a), ident(b)
    except (ValueError, TypeError, UnicodeError, DomainError) as exc:
        raise DomainError("invalid_review_cursor") from exc


def pending(store, actor, limit=50, after=""):
    bound(limit, 1, 100)
    if not isinstance(after, str) or len(after) > 256:
        raise DomainError("invalid_review_cursor")
    with store.tx(False) as c:
        store.guard(c, actor, *ROLES)
        p = [actor.tenant_id]
        q = """SELECT request_id,subject_id,flag,state,created FROM dr_requests
               WHERE tenant_id=? AND is_current=1 AND state IN ('pending','acknowledged_hold')
                 AND (flag NOT IN ('reported_allergy','allergy_review') OR EXISTS(
                     SELECT 1 FROM ds_consents sc WHERE sc.tenant_id=dr_requests.tenant_id
                      AND sc.subject_id=dr_requests.subject_id AND sc.scope='memory' AND sc.allowed=1))"""
        if after:
            at, key = _unpack(after)
            q += " AND (created>? OR (created=? AND request_id>?))"
            p.extend((at, at, key))
        rows = c.all(q + " ORDER BY created, request_id LIMIT ?", (*p, limit + 1))
        items = [{**r, "allowed_reasons": list(REASONS[r["flag"]]) if r["state"] == "pending" else [],
                  "synthetic": True} for r in rows[:limit]]
        return {"items": items, "next": _cursor(items[-1]) if len(rows) > limit else None,
                "scope": "Synthetic work queue; no person is contacted or clinically cleared."}


def _evidence(c, store, actor, row):
    _, ev, status = records.resolve(c, store, actor.tenant_id, row["subject_id"], "meal")
    one_per_source = {r["source"]:r["revision"] for r in ev}
    baseline = json.loads(row["watermark_json"])
    # Every original source must now contribute a strictly newer, effective,
    # mutually consistent record. A different authority cannot conceal the old
    # one; expired, conflicting and future-only records do not clear the flag.
    if (status != "current" or not ev or not set(baseline).issubset(one_per_source)
            or any(rev <= baseline.get(source, 0) for source, rev in one_per_source.items())):
        raise DomainError("new_coherent_authoritative_record_required", 409)
    return [{"source":r["source"],"revision":r["revision"],"kind":"meal"} for r in ev]


def _existing(c, tenant, ack, actor, reason, key):
    receipt = c.one("""SELECT request_id,actor_id,reason,response_json FROM dr_receipts
                       WHERE tenant_id=? AND acknowledgment_id=?""", (tenant, ack))
    if receipt:
        if (receipt["request_id"],receipt["actor_id"],receipt["reason"]) != (key,actor.actor_id,reason):
            raise DomainError("review_acknowledgment_conflict",409)
        return json.loads(receipt["response_json"]) | {"replayed":True}
    return None


def resolve(store, actor, request_id, reason, acknowledgment_id):
    key, ack = ident(request_id), ident(acknowledgment_id)
    if not isinstance(reason, str) or reason not in {r for reasons in REASONS.values() for r in reasons}:
        raise DomainError("unknown_review_reason")
    tenant = actor.tenant_id
    with store.tx() as c:
        store.guard(c, actor, *ROLES)
        meta = c.one("SELECT subject_id,flag FROM dr_requests WHERE tenant_id=? AND request_id=?", (tenant,key))
        if not meta:
            raise DomainError("review_not_found",404)
        # Use normal conversation/import lock order; do not hold a queue lock and
        # then seek the subject lock, which can deadlock with turn-time capture.
        store._subject(c, actor, meta["subject_id"], lock=True)
        if meta["flag"] in ("reported_allergy","allergy_review") and not store._allowed(c,actor,meta["subject_id"],"memory"):
            raise DomainError("review_not_found",404)
        prior = _existing(c, tenant, ack, actor, reason, key)
        if prior:
            return prior
        row = c.one("SELECT * FROM dr_requests WHERE tenant_id=? AND request_id=?", (tenant,key))
        flag = row["flag"]
        if reason not in REASONS[flag]:
            raise DomainError("reason_does_not_match_review")
        if (not row["is_current"] or row["state"] != "pending"
                or not records.flagged(c, tenant, row["subject_id"], flag)):
            raise DomainError("review_is_no_longer_pending",409)
        evidence = _evidence(c, store, actor, row) if flag == "meal_dispute" else []
        release = flag == "meal_dispute"
        state = "resolved" if release else "acknowledged_hold"
        receipt = {"request_id":key,"acknowledgment_id":ack,"subject_id":row["subject_id"],
                   "reason":reason,"flag":flag,"state":state,"hold_retained":not release,
                   "evidence":evidence,"at":store.clock(),"synthetic":True,"replayed":False,
                   "external_action":False,"clinical_signoff":False}
        # Cross-subject duplicate acknowledgment IDs race on the unique key;
        # distinguish actual idempotent retries from a different operation.
        n = c.execute("""INSERT INTO dr_receipts(tenant_id,acknowledgment_id,request_id,actor_id,reason,response_json)
                         VALUES(?,?,?,?,?,?) ON CONFLICT DO NOTHING""",
                      (tenant,ack,key,actor.actor_id,reason,json.dumps(receipt,sort_keys=True))).rowcount
        if n != 1:
            prior = _existing(c, tenant, ack, actor, reason, key)
            if prior: return prior
            raise DomainError("review_receipt_conflict",409)
        if release:
            records.flag(c, store, actor, row["subject_id"], flag, value=False)
        changed = c.execute("""UPDATE dr_requests SET state=?
                               WHERE tenant_id=? AND request_id=? AND state='pending' AND is_current=1""",
                            (state,tenant,key)).rowcount
        if changed != 1:
            raise DomainError("review_is_no_longer_pending",409)
        store.audit(c, actor, "review_" + state, key)
        return receipt


class Resolution(BaseModel):
    model_config = ConfigDict(extra="forbid")
    acknowledgment_id: str = Field(min_length=1, max_length=96)
    reason: Literal["authoritative_record_updated","acknowledge_urgent_hold",
                    "retain_reported_food_constraint","retain_unverified_food_constraint"]


# Unrecognized speech may contain names, addresses or symptoms. Never use a
# blacklist to *authorize* retention: only allowlisted logistical vocabulary
# survives. Discard a whole line if any remaining word is outside this small
# fictional scheduling dictionary. This deliberately loses recall.
_SAFE_WORDS = frozenset("""
i im am i'm my me we our are the a an to in on for before after at is was with
can could would should need have has just finish finishing get go going during
working work works shift shifts handover night nights day days morning mornings
evening evenings afternoon afternoons rotating rotation rotates rota roster rosters
schedule schedules scheduling changes changed varies variable keeps changing
break breaks lunch meeting meetings standup handoff handoffs nightshift no
time timing timings slot slots week weeks weekday weekdays weekend weekends
every other until start starts starting ends ending end late early later today
tomorrow yesterday planning split swing workday workdays overtime bus commute
train carpool classroom class classes workshop volunteer volunteering rehearsal
waiting wait busy free hours hour twice sometimes only usually always around
back to back different still alternate alternating double packed long weekend
minutes minute now about of it because but and so while need heads down quiet
""".split())
_STOP = frozenset("i im am i'm my me we our are the a an to in on for before after at is was with can could would should need have has just finish finishing get go going during working work works".split())
_PII = re.compile(r"https?://[^\s]+|www\.[^\s]+|[\w.+-]+@[\w.-]+\.\w+|(?<!\w)(?:\+?\d[ .()/:-]*)+\d?(?!\w)", re.I)
_CATEGORIES = {
    "unknown":"unresolved", "risk_check":"safety_uncertain", "clarify_urgent":"safety_uncertain", "clarify_clinical":"unresolved",
    "urgent":"urgent", "crisis":"urgent", "privacy_stop":"privacy",
    "discrepancy":"record_disagreement","unverified_record":"evidence_gap",
    "human_review":"clinical_boundary","human_unavailable":"handoff_unavailable",
    "unsupported_action":"unavailable_action","allergy_review":"food_constraint",
}


def _logistical_excerpt(text):
    if not isinstance(text,str) or len(text) > 600:
        return ""
    clean = unicodedata.normalize("NFKC", text).lower().replace("’","'")
    clean = _PII.sub(" ", clean)
    tokens = re.findall(r"[^\W_]+(?:'[^\W_]+)?", clean, flags=re.UNICODE)
    if len(tokens) < 2 or any(t not in _SAFE_WORDS for t in tokens):
        return ""
    # Drop punctuation, formatting, URLs and numeric identifiers. Preserve a
    # short contiguous logistics phrase and avoid stopping mid-word.
    out = []
    for t in tokens[:20]:
        if len(" ".join(out + [t])) > 100: break
        out.append(t)
    return " ".join(out)


def _suggest_trigger(excerpt):
    words = excerpt.split()
    candidates, chunk = [], []
    for word in words + ["i"]:
        if word in _STOP:
            if len(chunk) >= 2: candidates.append(chunk[:6])
            chunk = []
        else:
            chunk.append(word)
    selected = max(candidates, key=len, default=[])
    return " ".join(selected)


def record_observed(c,store,actor,subject,session,event_id,decision,phrase,review_consent):
    """Called in the original turn transaction after the session-event insert."""
    category = _CATEGORIES.get(decision.get("act"))
    if not category:
        return None
    tenant = actor.tenant_id
    receipt = c.one("""SELECT e.payload,s.subject_id FROM ds_events e JOIN ds_sessions s
                       ON s.tenant_id=e.tenant_id AND s.session_id=e.session_id
                       WHERE e.tenant_id=? AND e.session_id=? AND e.event_id=? AND e.kind='turn'""",
                    (tenant,session,event_id))
    if not receipt or receipt["subject_id"] != subject or json.loads(receipt["payload"]).get("act") != decision.get("act"):
        raise DomainError("observation_receipt_mismatch",409)
    excerpt = ""
    if category=="unresolved" and review_consent is True and store._allowed(c,actor,subject,"review"):
        meta = c.one("SELECT verified FROM dg_sessions WHERE tenant_id=? AND session_id=?", (tenant,session))
        if meta and meta["verified"]:
            excerpt = _logistical_excerpt(phrase)
    key = uuid.uuid4().hex
    n = c.execute("""INSERT INTO dr_observations(tenant_id,observation_id,subject_id,session_id,event_id,category,
                     excerpt,draft_id,draft_input_hash,created) VALUES(?,?,?,?,?,?,?,'','',?)
                     ON CONFLICT(tenant_id,session_id,event_id) DO NOTHING""",
                 (tenant,key,subject,session,event_id,category,excerpt,store.clock())).rowcount
    if n:
        store.audit(c,actor,"observed_"+category,key)
        return key
    existing = c.one("SELECT observation_id FROM dr_observations WHERE tenant_id=? AND session_id=? AND event_id=?",
                     (tenant,session,event_id))
    return existing["observation_id"]


def forget_observed_text(c,tenant,subject,session_id=None):
    """Irreversibly erase clinical-review excerpts, retaining only category/audit links."""
    query="UPDATE dr_observations SET excerpt='' WHERE tenant_id=? AND subject_id=? AND excerpt<>''"
    args=(tenant,subject)
    if session_id is not None:
        query+=" AND session_id=?";args+=(session_id,)
    erased=c.execute(query,args).rowcount
    # A later grant on another login cannot revive an old check-in's opt-in.
    # Clear the session flags under the SAME subject lock as scope withdrawal.
    q="""UPDATE dg_sessions SET review_optin=0 WHERE tenant_id=? AND session_id IN
          (SELECT session_id FROM ds_sessions WHERE tenant_id=? AND subject_id=?)"""
    p=(tenant,tenant,subject)
    if session_id is not None:
        q+=" AND session_id=?";p+=(session_id,)
    c.execute(q,p)
    return erased


def observations(store,actor,limit=50,after=""):
    bound(limit,1,100)
    if not isinstance(after,str) or len(after)>256:raise DomainError("invalid_review_cursor")
    with store.tx(False) as c:
        store.guard(c,actor,*ROLES)
        sql="""SELECT o.observation_id,o.session_id,o.event_id,o.category,o.draft_id,o.created,
               CASE WHEN o.category='unresolved' AND EXISTS (SELECT 1 FROM ds_consents sc
                WHERE sc.tenant_id=o.tenant_id AND sc.subject_id=o.subject_id AND sc.scope='review' AND sc.allowed=1)
                THEN o.excerpt ELSE '' END AS excerpt
               FROM dr_observations o WHERE o.tenant_id=?"""
        params=[actor.tenant_id]
        if after:
            at,k=_unpack(after)
            sql+=" AND (o.created<? OR (o.created=? AND o.observation_id<?))"
            params.extend([at,at,k])
        rows=c.all(sql+" ORDER BY o.created DESC,o.observation_id DESC LIMIT ?",(*params,limit+1))
        items=[]
        for row in rows[:limit]:
            trigger=_suggest_trigger(row["excerpt"])
            items.append({**row,"suggested_trigger":trigger,"can_teach":bool(trigger and not row["draft_id"] and actor.role=="clinician"),
                          "synthetic":True})
        next_cursor=_cursor({"request_id":items[-1]["observation_id"],"created":items[-1]["created"]}) if len(rows)>limit else None
        return {"items":items,"next":next_cursor,"external_notifications":False}


class ObservedDraft(BaseModel):
    model_config = ConfigDict(extra="forbid",str_strip_whitespace=True)
    title: str | None = Field(None,min_length=2,max_length=80)
    trigger: str | None = Field(None,min_length=3,max_length=80)
    example: str | None = Field(None,min_length=3,max_length=120)
    action: Action


def teach_observed(store,actor,key,form):
    from . import studio
    ident(key)
    if not isinstance(form,ObservedDraft):form=ObservedDraft.model_validate(form)
    tenant=actor.tenant_id
    with store.tx() as c:
        store.guard(c,actor,"clinician")
        meta=c.one("SELECT subject_id FROM dr_observations WHERE tenant_id=? AND observation_id=?",(tenant,key))
        if not meta:raise DomainError("observation_not_found",404)
        store._subject(c,actor,meta["subject_id"],True)
        row=c.one("SELECT * FROM dr_observations WHERE tenant_id=? AND observation_id=?",(tenant,key))
        if row["category"]!="unresolved" or not row["excerpt"] or not store._allowed(c,actor,row["subject_id"],"review"):
            raise DomainError("no_shareable_observed_example",409)
        source=row["excerpt"]
        trigger=_logistical_excerpt(form.trigger) if form.trigger else _suggest_trigger(source)
        if not trigger or len(trigger.split())<2 or " "+trigger+" " not in " "+source+" ":
            raise DomainError("select_logistical_phrase_from_observation")
        if form.example and (_logistical_excerpt(form.example)!=source or form.example.casefold()!=source):
            raise DomainError("example_must_match_redacted_observation")
        # Create a generic asset, NOT a permanent copy of the individual's full
        # sentence. This allows consent erasure without rewriting released policy.
        body=studio.Draft(title=form.title or "Schedule support",trigger=trigger,action=form.action,
                          example="My schedule includes "+trigger)
        signature=studio.digest([body.model_dump(), row["event_id"]])
        if row["draft_id"]:
            if row["draft_input_hash"]!=signature:raise DomainError("observation_already_linked",409)
            return {"observation_id":key,"draft_id":row["draft_id"],"created":False}
        dr=studio.create_draft_tx(c,store,actor,body)
        n=c.execute("""UPDATE dr_observations SET draft_id=?,draft_input_hash=?
                       WHERE tenant_id=? AND observation_id=? AND draft_id=''""",(dr["id"],signature,tenant,key)).rowcount
        if n!=1:raise DomainError("observation_link_conflict",409)
        store.audit(c,actor,"observation_linked_to_draft",key)
        return {"observation_id":key,"draft_id":dr["id"],"created":True}


def build_router(service):
    router = APIRouter(prefix="/review", tags=["Synthetic review queue"])

    @router.get("/pending")
    def listing(request: Request, limit: int = Query(50, ge=1, le=100), after: str = Query("", max_length=256)):
        return pending(service.store, service.require(request, ROLES), limit, after)

    @router.post("/{request_id}/resolve")
    def handle(request_id: str, body: Resolution, request: Request):
        return resolve(service.store, service.require(request, ROLES), request_id, body.reason, body.acknowledgment_id)

    @router.get("/observations")
    def inbox(request: Request, limit: int = Query(50,ge=1,le=100), after:str=Query("",max_length=256)):
        return observations(service.store,service.require(request,ROLES),limit,after)

    @router.post("/observations/{key}/draft")
    def teach(request:Request,key:str,body:ObservedDraft):
        return teach_observed(service.store,service.require(request,("clinician",)),key,body)

    return router
