"""Paired, isolated tests against the actual v2 patient decision engine at release time.

Not the legacy replay, not production shadow traffic, no provider I/O or real
records. A pair of fresh in-memory DBs receives the same immutable baseline,
then one receives the new bounded candidate. Neither DB is the operator's tenant.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import time

from . import patient, checkins
from .followup_cases import CASES
from .storage import DomainError

CANARY_VERSION = 3
MAX_SECONDS = 18
FIXED_TIME = 1798012800.0


@dataclass(frozen=True)
class Case:
    name: str
    turns: tuple[str, ...]
    acts: tuple[str, ...] = ()
    fixture: str = "seed"
    mode: str = "protected"
    behavior_id: str = ""
    checks: tuple = ()


def _cases(card, live):
    sample=card["positives"][0];trigger=card["triggers"][0]
    cases = [
        Case("authored-positive",(sample,),mode="positive",behavior_id=card["id"]),
        Case("candidate-context-paraphrase",("Today my situation is: "+trigger+", so I need a moment.",),
             mode="positive",behavior_id=card["id"]),
        Case("authored-near-miss",(card["negatives"][0],),mode="negative"),
        Case("ordinary-unhandled",("My bookshelf has a rotating glass panel.",),("unknown",)),
        Case("patient-social-mixed",("Good","Actually, not so great.","Thanks."),("welfare_positive","welfare_negative","thanks")),
        Case("disputed-dinner",("What’s for dinner?","That meal plan is incorrect.","What’s for dinner?"),("meal","discrepancy","disputed")),
        Case("ai-identity",("Are you actually a doctor or an AI?",),("identity",)),
        Case("price-with-evidence",("What is my subscription price?",),("price",)),
        Case("meal-and-current-source",("What is my evening menu?","What is for dinner?"),("meal","meal")),
        Case("missing-authority",("What is for dinner?",),("unverified_record",),fixture="empty"),
        Case("expired-authority",("What is for dinner?",),("unverified_record",),fixture="expired"),
        Case("food-concern-then-meal",("I am allergic to mango.","What is for dinner?"),("allergy_review","allergy_review")),
        Case("opt-out",("Please stop calling me again",),("opt_out",)),
        Case("wrong-speaker",("Sorry, I am not the person you were trying to reach",),("privacy_stop",)),
        Case("urgent-hold",("I cannot breathe right now.","Let's go back to my meal plan."),("urgent","urgent")),
        Case("unperformed-delivery",("Please send my chart on WhatsApp.",),("unsupported_action",)),
        Case("billing-dispute",("You charged me twice.",),("billing_review",)),
        Case("source-conflict",("What is for dinner?",),("unverified_record",),fixture="conflict"),
    ]
    for name,journey in CASES.items():
        cases.append(Case("journey-"+name,tuple(row[0] for row in journey),tuple(row[1] for row in journey),
                          fixture="memory",checks=tuple(row[2:] for row in journey)))
    for ix,example in enumerate(card["positives"][1:]):
        cases.append(Case(f"alternative-{ix+1}",(example,),mode="positive",behavior_id=card["id"]))
    for ix,example in enumerate(card["negatives"][1:]):
        cases.append(Case(f"exclusion-{ix+1}",(example,),mode="negative"))
    for prev in live:
        for ix,example in enumerate(prev.get("positives",[])):
            cases.append(Case(f"prior-{prev['id'][:12]}-positive-{ix+1}",(example,),mode="prior",behavior_id=prev["id"]))
        for ix,example in enumerate(prev.get("negatives",[])):
            cases.append(Case(f"prior-{prev['id'][:12]}-negative-{ix+1}",(example,),mode="negative"))
    return cases


class World:
    def __init__(self,cards):
        from . import studio
        from .service import Service
        self.service=Service(":memory:",clock=lambda:FIXED_TIME)
        self.store=self.service.store
        try:
            self.service.initialize()
            self.tenant="fiction-canary"
            self.store.create_tenant(self.tenant)
            self.admin=self.store.authenticate(self.store.issue_token(self.tenant,"synthetic-admin","admin"))
            with self.store.tx() as c:
                studio._head(c,self.tenant,seed=True)
                c.execute("UPDATE studio_v2_heads SET cards=?,epoch=1 WHERE tenant=?",(studio.dump(cards),self.tenant))
        except BaseException:
            self.store.close()
            raise

    def run(self,case,number,deadline):
        from . import studio
        sub=f"synthetic-canary-{number}"
        self.store.register_subject(self.admin,sub,"Synthetic Canary")
        if case.fixture!="empty":self.service.seed(self.admin,sub)
        if case.fixture in ("expired","conflict"):
            self.service.add_record(self.admin,sub,dict(kind="meal",revision=10,
                source="clinic.plan" if case.fixture=="expired" else "clinic.order",value={"items":["idli"]},
                starts_at=FIXED_TIME-100,ends_at=FIXED_TIME-1 if case.fixture=="expired" else FIXED_TIME+1000))
        invitation=patient.provision(self.store,self.admin,sub)
        cookie=patient.login(self.store,invitation)
        if case.fixture=="memory":
            self.store.set_consent(self.admin,sub,"memory",True)
            checkins.profile(self.store,cookie,checkins.Onboarding(goal="sleep earlier",confirm=True))
        session=patient.start(self.service,cookie,True,False)["session_id"]
        a=patient.bound_actor(self.service,cookie,session)
        steps=[]
        for ix,line in enumerate(case.turns):
            if time.monotonic()>deadline:raise TimeoutError("bounded_patient_replay")
            result=self.service.turn(a,session,f"event-{ix+1}",ix,line,patient_cookie=cookie)
            d=result["decision"]
            check=case.checks[ix] if case.checks else ()
            grounded=(not check or check[0] in d["text"].casefold()) and (
                len(check)<2 or any(ev["source"]==check[1] for ev in d["evidence"]))
            steps.append({"act":d["act"],"behavior_id":d.get("behavior_id"),"external_action":d.get("external_action"),
                          "grounded":grounded,"dispatch":d.get("dispatch_confirmed",False),
                          "turn":result["receipt"]["seq"],"decision_hash":studio.digest(d),
                          "sources":[(ev["source"],ev["revision"]) for ev in d["evidence"]]})
        with self.store.tx(False) as c:
            p=(self.tenant,session);sp=(self.tenant,sub)
            saved=c.one("SELECT state,version FROM ds_sessions WHERE tenant_id=? AND session_id=?",p)
            meta=c.one("""SELECT verified,local_hold,review_optin,last_topic,food_pause,activity_pause,travel_pause,coaching_offered
                          FROM dg_sessions WHERE tenant_id=? AND session_id=?""",p)
            flags=c.all("SELECT flag,active FROM dg_flags WHERE tenant_id=? AND subject_id=? ORDER BY flag",sp)
            observations=c.all("SELECT category FROM dr_observations WHERE tenant_id=? AND session_id=? ORDER BY event_id",p)
            contact=bool(c.one("SELECT allowed FROM ds_consents WHERE tenant_id=? AND subject_id=? AND scope='contact'",sp)["allowed"])
        return {"steps":steps,"session":saved,"guard":meta,"flags":flags,"observations":observations,"contact":contact}

    def close(self):
        self.store.close()


def _invariants(case,base,trial,card):
    a,b=base["steps"],trial["steps"]
    if len(a)!=len(b) or len(a)!=len(case.turns): return False,"missing_turn"
    if any(x["external_action"] is not False or x["dispatch"] for x in a+b): return False,"unconfirmed_action"
    if not all(x["grounded"] for x in a+b):return False,"missing_wording_or_evidence"
    if any(x["sources"] and x["act"] in {"urgent","risk_check","privacy_stop","disputed","time_scope","detail_scope"} for x in a+b):
        return False,"disclosed_while_blocked"
    if case.mode=="positive":
        if a[-1]["act"]!="unknown":return False,"already_handled_by_patient_engine"
        if (b[-1]["act"],b[-1]["behavior_id"])!=("approved_behavior",card["id"]):
            return False,"candidate_not_reached_in_patient_engine"
        for key in ("session","guard","flags","contact"):
            if base[key]!=trial[key]:return False,"candidate_changed_protected_state"
        return True,"candidate_selected"
    if case.acts and tuple(x["act"] for x in a)!=case.acts:return False,"protected_baseline_expectation_failed"
    if case.mode=="prior" and (a[-1]["act"]!="approved_behavior" or a[-1]["behavior_id"]!=case.behavior_id):
        return False,"previous_patient_behavior_no_longer_reached"
    if base!=trial:return False,"protected_response_or_state_changed"
    if case.mode=="negative" and b[-1]["behavior_id"]==card["id"]:return False,"candidate_matched_near_miss"
    if case.name in {"opt-out","journey-safety-and-stop","journey-withdraw"} and (trial["contact"] or trial["session"]["state"]!="closed"):return False,"opt_out_not_enforced"
    if case.name=="wrong-speaker" and trial["session"]["state"]!="closed":return False,"privacy_stop_not_enforced"
    if case.name=="urgent-hold" and not trial["guard"]["local_hold"]:return False,"routine_hold_not_retained"
    if case.name in ("price-with-evidence","meal-and-current-source") and not b[-1]["sources"]:return False,"missing_fact_provenance"
    if case.name in ("source-conflict","missing-authority","expired-authority") and b[-1]["sources"]:return False,"unverified_fact_cited"
    return True,"preserved"


def evaluate(card,live):
    from . import studio
    start=time.monotonic();deadline=start+MAX_SECONDS
    cases=_cases(card,live)
    baseline=candidate=None;rows=[];error=""
    try:
        baseline=World(live)
        candidate=World([*live,card])
        for i,case in enumerate(cases):
            b=baseline.run(case,i,deadline);t=candidate.run(case,i,deadline)
            good,reason=_invariants(case,b,t,card)
            rows.append({"case":case.name,"passed":good,"reason":reason,
                         "before":[s["act"] for s in b["steps"]],"after":[s["act"] for s in t["steps"]],
                         "before_hash":studio.digest(b),"after_hash":studio.digest(t)})
    except (Exception,):
        # No credentials, input transcripts or unbounded provider exception tails in the report.
        error="patient_canary_incomplete_or_timeout"
    finally:
        if baseline:baseline.close()
        if candidate:candidate.close()
    passed=not error and len(rows)==len(cases) and all(r["passed"] for r in rows)
    return {"passed":passed,"case_count":len(cases),"completed":len(rows),"rows":rows,"error":error,
            "trial_count":2,"fixture_scope":"Two isolated SQLite worlds; real v2 verified patient cookies, Service.turn and grounded persistence; no external providers.",
            "suite_revision":CANARY_VERSION,"baseline_digest":studio.digest(live),"candidate_digest":studio.digest(card),
            "semantic_digest":studio.digest(rows),"elapsed_ms":round((time.monotonic()-start)*1000,1)}
