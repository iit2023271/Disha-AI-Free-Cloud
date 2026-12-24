"""Bounded fictional fact bank. No open medical text, private production EHR or model.

Each fact records a tenant, subject, kind, issuer, integer revision and an effective
interval expressed as Unix seconds. Revisions are immutable. An expired current
revision cannot resurrect an older one. Unapproved summaries never answer a turn.
"""
from __future__ import annotations
import json, math
from .storage.core import DomainError, ident, checksum, encoded

KINDS = {
    "meal": {"clinic.plan","clinic.order"},
    "offer": {"billing.offer","billing.contract"},
    "exercise": {"clinic.plan","clinic.order"},
    "allergy": {"clinic.plan","clinic.order"},
    "coaching": {"coaching.plan"},
}
FOODS = {"dal","rice","roti","idli","oats","vegetables","fruit","khichdi"}
DDL = (
"""CREATE INDEX IF NOT EXISTS ds_recent_turns ON ds_events(tenant_id,kind,created_at DESC,session_id,seq DESC)""",
"""CREATE TABLE IF NOT EXISTS dg_records (
 tenant_id TEXT NOT NULL, subject_id TEXT NOT NULL, kind TEXT NOT NULL, source TEXT NOT NULL,
 revision INTEGER NOT NULL, starts_at DOUBLE PRECISION NOT NULL, ends_at DOUBLE PRECISION NOT NULL,
 value_json TEXT NOT NULL, digest TEXT NOT NULL, recorded_at DOUBLE PRECISION NOT NULL,
 PRIMARY KEY(tenant_id,subject_id,kind,source,revision),
 FOREIGN KEY (tenant_id,subject_id) REFERENCES ds_subjects(tenant_id,subject_id))""",
"""CREATE INDEX IF NOT EXISTS dg_effective ON dg_records(tenant_id,subject_id,kind,source,revision DESC)""",
"""CREATE TABLE IF NOT EXISTS dg_sessions (
 tenant_id TEXT NOT NULL, session_id TEXT NOT NULL, verified INTEGER NOT NULL DEFAULT 0,
 last_fragment TEXT NOT NULL DEFAULT '', local_hold INTEGER NOT NULL DEFAULT 0, review_optin INTEGER NOT NULL DEFAULT 0,
 ai_optin TEXT NOT NULL DEFAULT '',
 coaching_offered INTEGER NOT NULL DEFAULT 0, food_pause INTEGER NOT NULL DEFAULT 0, travel_pause INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(tenant_id,session_id),
 FOREIGN KEY (tenant_id,session_id) REFERENCES ds_sessions(tenant_id,session_id))""",
"""CREATE TABLE IF NOT EXISTS dg_flags (
 tenant_id TEXT NOT NULL, subject_id TEXT NOT NULL, flag TEXT NOT NULL, active INTEGER NOT NULL,
 at DOUBLE PRECISION NOT NULL, PRIMARY KEY(tenant_id,subject_id,flag),
 FOREIGN KEY(tenant_id,subject_id) REFERENCES ds_subjects(tenant_id,subject_id))""",
)

def validate_record(spec):
    kind,source,value=spec.get("kind"),spec.get("source"),spec.get("value")
    if kind not in KINDS or source not in KINDS[kind]|{"summary","self.report"}:
        raise DomainError("invalid_record_source")
    if not isinstance(value,dict):
        raise DomainError("invalid_record_value")
    def enum(k, options):
        return set(value)=={k} and isinstance(value[k],str) and value[k] in options
    if kind=="meal":
        items=value.get("items")
        ok=(set(value)=={"items"} and isinstance(items,list) and 1<=len(items)<=6
            and all(isinstance(x,str) and x in FOODS for x in items) and len(set(items))==len(items))
    elif kind=="offer":
        fee=value.get("minor_units")
        ok=(set(value)=={"minor_units","currency","period"} and type(fee) is int and 0<=fee<=10**8
            and value["currency"]=="INR" and value["period"] in ("month","visit"))
    elif kind=="exercise":ok=enum("status",{"restricted","review_first","listed","gym_listed"})
    elif kind=="allergy":ok=enum("mango",{"reported","unknown","reviewed_for_demo"})
    else:ok=enum("topic",{"pause_and_listen","offer_to_discuss","fictional_examples_v1"})
    if not ok:raise DomainError("invalid_record_value")
    rev=spec.get("revision")
    if type(rev) is not int or not 1<=rev<=2**31-1:raise DomainError("invalid_revision")
    start,end=spec.get("starts_at"),spec.get("ends_at")
    if not all(type(x) in (int,float) and math.isfinite(x) for x in (start,end)) or not 0<=start<end<9000000000:
        raise DomainError("invalid_effective_window")
    return kind,source,rev,float(start),float(end),encoded(value)

def insert(c,store,actor,subject,spec):
    kind,source,revision,start,end,data=validate_record(spec)
    key=(actor.tenant_id,subject,kind,source,revision)
    digest=checksum(encoded({"value":json.loads(data),"start":start,"end":end}))
    old=c.one("SELECT digest FROM dg_records WHERE tenant_id=? AND subject_id=? AND kind=? AND source=? AND revision=?",key)
    if old:
        if old["digest"]!=digest:raise DomainError("immutable_revision_conflict",409)
        return {"created":False,"kind":kind,"source":source,"revision":revision}
    c.execute("INSERT INTO dg_records VALUES(?,?,?,?,?,?,?,?,?,?)",(*key,start,end,data,digest,store.clock()))
    store.audit(c,actor,"grounded_record_added",subject)
    return {"created":True,"kind":kind,"source":source,"revision":revision}

def resolve(c,store,tenant,subject,kind):
    now=store.clock()
    winners=[]
    for source in sorted(KINDS[kind]):
        record=c.one("""SELECT source,revision,starts_at,ends_at,value_json FROM dg_records
           WHERE tenant_id=? AND subject_id=? AND kind=? AND source=? AND starts_at<=?
           ORDER BY revision DESC LIMIT 1""",(tenant,subject,kind,source,now))
        if record is not None:winners.append(record)
    if not winners:return None,[],"missing"
    if any(r["ends_at"]<=now for r in winners):return None,[],"expired"
    if len({r["value_json"] for r in winners})!=1:return None,[],"conflict"
    evidence=[{"source":r["source"],"revision":r["revision"],"kind":kind,"subject_id":subject,
               "valid_from":r["starts_at"],"valid_until":r["ends_at"],"synthetic":True} for r in winners]
    return json.loads(winners[0]["value_json"]),evidence,"current"

def flagged(c,tenant,subject,flag):
    r=c.one("SELECT active FROM dg_flags WHERE tenant_id=? AND subject_id=? AND flag=?",(tenant,subject,flag))
    return bool(r and r["active"])

def flag(c,store,actor,subject,name,value=True):
    c.execute("""INSERT INTO dg_flags VALUES(?,?,?,?,?) ON CONFLICT(tenant_id,subject_id,flag)
       DO UPDATE SET active=excluded.active,at=excluded.at""",(actor.tenant_id,subject,name,int(value),store.clock()))
    store.audit(c,actor,"flag_"+name+("_set" if value else "_cleared"),subject)
    if value and name in {"urgent","meal_dispute","reported_allergy","allergy_review"}:
        from .review import capture
        capture(c,store,actor,subject,name)



def meal_gate(c,store,actor,subject):
    """Shared between patient dashboard and turn engine: no split-brain plan answers."""
    k=(actor.tenant_id,subject)
    if flagged(c,*k,"urgent"):return "urgent"
    if flagged(c,*k,"meal_dispute"):return "disputed"
    if flagged(c,*k,"reported_allergy") or flagged(c,*k,"allergy_review"):return "food_caution"
    pause=c.one("""SELECT MAX(g.food_pause) AS food, MAX(g.travel_pause) AS travel FROM dg_sessions g JOIN ds_sessions s
         ON s.tenant_id=g.tenant_id AND g.session_id=s.session_id
         WHERE s.tenant_id=? AND s.subject_id=? AND s.state='open'""",k)
    if pause["food"]:return "food_caution"
    if pause["travel"]:return "unsupported_local_date"
    if store._allowed(c,actor,subject,"memory"):
        r=c.one("SELECT timezone,profile_json FROM dp_self_profile WHERE tenant_id=? AND subject_id=?",k)
        if r and r["timezone"]!="Asia/Kolkata":return "unsupported_local_date"
        if r:
            from .coaching import CAUTION
            if CAUTION.search(json.loads(r["profile_json"]).get("food","").casefold()):return "food_caution"
    return "eligible"
