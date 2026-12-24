"""One-tap fictional plan dispute. No excerpt, routing to external care, or medical advice."""
import hmac
import json
from datetime import datetime

from fastapi import APIRouter, Request
from pydantic import Field, StrictBool

from . import checkins, patient, records
from .storage import DomainError


def initialize(store):
    with store.tx() as c:
        if store.pg:
            c.execute("SELECT pg_advisory_xact_lock(537822151)")
        c.execute("""CREATE TABLE IF NOT EXISTS dp_plan_feedback (
          cookie_hash TEXT NOT NULL REFERENCES dp_logins(cookie_hash) ON DELETE CASCADE,
          token TEXT NOT NULL, PRIMARY KEY(cookie_hash,token))""")


def plan_token(store, cookie, subject, evidence, day):
    """Receipt for this login and immutable source revisions effective on this date."""
    if not cookie or not evidence or not all(
        x.get("synthetic") is True and x.get("kind") == "meal" and x.get("subject_id") == subject
        for x in evidence
    ):
        raise DomainError("no_visible_plan",409)
    revs = sorted((x["source"],x["revision"],float(x["valid_from"]),float(x["valid_until"])) for x in evidence)
    payload = json.dumps(["disha-plan-feedback-v1",subject,str(day),revs], separators=(",",":")).encode()
    return hmac.digest(cookie.encode(),payload,"sha256").hex()


class Feedback(patient.Input):
    confirmed: StrictBool
    observed_revision_token: str = Field(pattern=r"^[a-f0-9]{64}$", max_length=64)


def submit(store, cookie, body):
    if not body.confirmed:
        raise DomainError("explicit_confirmation_required",422)
    with store.tx() as c:
        a, login = patient._who(store,c,cookie,lock=True)
        sub = login["subject_id"]
        store._subject(c,a,sub,True)
        if not store._allowed(c,a,sub,"contact"):
            raise DomainError("contact_consent_required",403)
        key = (login["cookie_hash"],body.observed_revision_token)
        prior = c.one("SELECT 1 AS found FROM dp_plan_feedback WHERE cookie_hash=? AND token=?",key)
        if not prior:
            if records.meal_gate(c,store,a,sub) != "eligible":
                raise DomainError("plan_changed_or_unavailable",409)
            profile = None
            if store._allowed(c,a,sub,"memory"):
                profile = c.one("SELECT timezone FROM dp_self_profile WHERE tenant_id=? AND subject_id=?",(a.tenant_id,sub))
            zone = checkins.tz(profile["timezone"] if profile else checkins.DEFAULT_TZ)
            day = datetime.fromtimestamp(store.clock(),zone).date()
            value, ev, status = records.resolve(c,store,a.tenant_id,sub,"meal")
            if (zone.key != checkins.DEFAULT_TZ or status != "current" or not value or not ev
                   or any(datetime.fromtimestamp(x["valid_from"],zone).date()!=day for x in ev)
                   or not hmac.compare_digest(plan_token(store,cookie,sub,ev,day),key[1])):
                raise DomainError("plan_changed_or_unavailable",409)
            records.flag(c,store,a,sub,"meal_dispute")
            c.execute("INSERT INTO dp_plan_feedback VALUES(?,?)",key)
    return {"recorded":True,"replayed":bool(prior),"external_contacted":False}


def create_router(svc):
    router = APIRouter(prefix="/api/patient",tags=["Fictional plan feedback"])

    @router.post("/plan-feedback")
    def report(req:Request, body:Feedback):
        return submit(svc.store,req.cookies.get(patient.COOKIE),body)
    return router
