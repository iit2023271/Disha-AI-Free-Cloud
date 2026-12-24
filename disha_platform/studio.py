"""Tenant-scoped synthetic behavior releases. Only bounded nonclinical templates run.

Draft content never changes; editing means a new draft. Evidence is bound to the
immutable candidate, current deployed set, monotonic epoch and engine version.
The costly replay and independent shadow run without a DB connection. A bounded
lease prevents a second worker from completing a superseded run. All mutations
are optimistic, transactional and audited; no provider is called here.
"""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal, Annotated

from fastapi import APIRouter, HTTPException, Request
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator

from disha import studio as engine

READ = ("clinician", "reviewer", "admin", "auditor")
WRITE = ("clinician", "admin")
REVIEW = ("reviewer", "admin")
ACTIONS = {x["id"]: x for x in engine.templates()}
def _action_id(value):
    if value not in ACTIONS:
        raise ValueError("Select a communication action from the current catalog.")
    return value

Action = Annotated[str, AfterValidator(_action_id)]
STEPS = Literal["replay", "approve", "shadow", "publish", "rollback"]
LEASE_SECONDS = 240
MAX_ACTIVE_CARDS = 40
# No real patient data belongs in an authoring example.
_CONTACT = re.compile(r"[\w.+-]+@[\w.-]+\.[\w-]+|(?:\d[ .()+-]*){8,}|https?://", re.I)


def dump(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def digest(value):
    return hashlib.sha256(dump(value).encode("utf-8")).hexdigest()


def evaluator_version():
    # No cache: an approved draft cannot publish on a service running different
    # behavior/persistence code than the workers that produced its evidence.
    root=Path(__file__).resolve().parent
    manifest={p.relative_to(root).as_posix():hashlib.sha256(p.read_bytes()).hexdigest()
              for p in sorted(root.rglob("*.py")) if p.is_file()}
    for path in sorted((root.parent/"fixtures/platform").glob("*.json")):
        manifest["fixtures/platform/"+path.name]=hashlib.sha256(path.read_bytes()).hexdigest()
    return digest([engine._gate_revision(),manifest])


def deny(status, reason):
    raise HTTPException(status, reason)


class Draft(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    title: str = Field(min_length=2, max_length=80)
    trigger: str = Field(min_length=3, max_length=100)
    action: Action
    example: str = Field(min_length=3, max_length=220)
    near_miss: str = Field(default="I am free to talk now", min_length=3, max_length=220)
    language: Literal["all", "en", "hinglish"] = "all"
    evidence_ref: str = Field(default="Synthetic authoring example",min_length=3,max_length=100)
    alternatives: list[str] = Field(default_factory=list,max_length=5)
    exclusions: list[str] = Field(default_factory=list,max_length=6)
    valid_days: int = Field(default=120,ge=1,le=180,strict=True)

    @field_validator("alternatives","exclusions")
    @classmethod
    def examples(cls,values):
        if len(set(map(engine._normalize,values)))!=len(values):
            raise ValueError("Use distinct phrases.")
        for v in values:
            if not 3<=len(v)<=100 or not engine._normalize(v):raise ValueError("Use short phrases.")
            cls.synthetic_only(v)
        return values

    @field_validator("title", "trigger", "example", "near_miss", "evidence_ref")
    @classmethod
    def synthetic_only(cls, value):
        if _CONTACT.search(value) or any(ord(ch) < 32 for ch in value):
            raise ValueError("Use short fictional examples, without contact details or links.")
        return value


DDL = (
    """CREATE TABLE IF NOT EXISTS studio_v2_heads (
           tenant TEXT PRIMARY KEY, epoch BIGINT NOT NULL, cards TEXT NOT NULL,
           pending_ticket TEXT NOT NULL, deadline DOUBLE PRECISION NOT NULL
       )""",
    """CREATE TABLE IF NOT EXISTS studio_v2_drafts (
           tenant TEXT NOT NULL, id TEXT NOT NULL, author TEXT NOT NULL,
           spec TEXT NOT NULL, spec_hash TEXT NOT NULL, stage TEXT NOT NULL,
           revision BIGINT NOT NULL, evidence TEXT NOT NULL, created DOUBLE PRECISION NOT NULL,
           PRIMARY KEY (tenant,id)
       )""",
    """CREATE INDEX IF NOT EXISTS studio_v2_recent
       ON studio_v2_drafts(tenant,created,id)""",
    """CREATE TABLE IF NOT EXISTS studio_v2_history (
           tenant TEXT NOT NULL, epoch BIGINT NOT NULL, draft TEXT NOT NULL,
           action TEXT NOT NULL, actor TEXT NOT NULL, before_cards TEXT NOT NULL,
           after_hash TEXT NOT NULL, created DOUBLE PRECISION NOT NULL,
           PRIMARY KEY(tenant,epoch)
       )""",
    """CREATE TABLE IF NOT EXISTS studio_v2_log (
           tenant TEXT NOT NULL, event_id TEXT NOT NULL, draft TEXT NOT NULL,
           action TEXT NOT NULL, actor TEXT NOT NULL, created DOUBLE PRECISION NOT NULL,
           PRIMARY KEY(tenant,event_id)
       )""",
    """CREATE INDEX IF NOT EXISTS studio_v2_log_recent ON studio_v2_log(tenant,created,event_id)""",
)


def initialize(store):
    with store.tx() as c:
        if store.pg:
            c.execute('SELECT pg_advisory_xact_lock(537822144)')
        for statement in DDL:
            c.execute(statement)


def _head(c, tenant, *, seed=False, lock=False, pg=False):
    if seed:
        c.execute("""INSERT INTO studio_v2_heads(tenant,epoch,cards,pending_ticket,deadline)
                     VALUES(?,0,'[]','',0) ON CONFLICT(tenant) DO NOTHING""", (tenant,))
    q = "SELECT * FROM studio_v2_heads WHERE tenant=?"
    if lock and pg:
        q += " FOR UPDATE"
    return c.one(q, (tenant,)) or dict(epoch=0, cards="[]", deadline=0, pending_ticket="")


def _draft(c, tenant, key, *, lock=False, pg=False):
    q = "SELECT * FROM studio_v2_drafts WHERE tenant=? AND id=?"
    if lock and pg:
        q += " FOR UPDATE"
    row = c.one(q, (tenant, key))
    if not row:
        deny(404, "Draft not found")
    row = dict(row)
    row["spec"] = json.loads(row["spec"])
    row["evidence"] = json.loads(row["evidence"])
    if digest(row["spec"]) != row["spec_hash"]:
        deny(409, "Candidate content no longer matches its immutable digest.")
    return row


def _view(row):
    return {k: row[k] for k in ("id", "author", "spec", "spec_hash", "stage", "revision", "evidence", "created")}


def _audit(store, c, actor, key, action):
    c.execute("""INSERT INTO studio_v2_log(tenant,event_id,draft,action,actor,created)
                 VALUES(?,?,?,?,?,?)""",
              (actor.tenant_id, uuid.uuid4().hex, key, action, actor.actor_id, store.clock()))
    store.audit(c, actor, "studio." + action, key)


def _save(store, c, actor, row, stage, evidence):
    n = c.execute("""UPDATE studio_v2_drafts SET revision=revision+1,evidence=?,stage=?
                     WHERE tenant=? AND id=? AND revision=? AND spec_hash=?""",
                  (dump(evidence), stage, actor.tenant_id, row["id"], row["revision"], row["spec_hash"])).rowcount
    if n != 1:
        deny(409, "Candidate changed concurrently.")
    _audit(store, c, actor, row["id"], stage)
    return _view(_draft(c, actor.tenant_id, row["id"]))


def _card(row):
    s = row["spec"]
    alternatives=s.get("alternatives",[])
    exclusions=s.get("exclusions",[])
    return dict(id=row["id"], lineage=row["id"], name=s["title"], language=s["language"],
                triggers=[s["trigger"],*alternatives], exclusions=exclusions, template_id=s["action"],
                reply=ACTIONS[s["action"]]["reply"], evidence=s.get("evidence_ref","Synthetic authoring example"),
                positives=[s["example"],*alternatives], negatives=[s["near_miss"],*exclusions], expires_on=s["expires_on"],
                owner="Synthetic care operations", author=row["author"])


def _active(head):
    return [c for c in json.loads(head["cards"]) if engine._within_validity(c)]

def _fingerprint(row, head):
    return dict(candidate_hash=row["spec_hash"], baseline_epoch=head["epoch"],
                baseline_hash=digest(_active(head)), evaluator=evaluator_version())


def _assert_evidence(row, head):
    from . import studio_canary
    e = row["evidence"]
    if e.get("binding") != _fingerprint(row, head):
        deny(409, "Policy or evaluator changed. Replay and obtain fresh independent approval.")
    replay=e.get("replay",{})
    protected=replay.get("patient_canary",{})
    rows=protected.get("rows",[])
    expected=[case.name for case in studio_canary._cases(_card(row),_active(head))]
    if (not replay.get("passed") or not protected.get("passed")
            or protected.get("suite_revision")!=studio_canary.CANARY_VERSION
            or [item.get("case") for item in rows]!=expected
            or protected.get("completed")!=len(rows) or protected.get("case_count")!=len(rows)
            or not all(item.get("passed") is True for item in rows)
            or protected.get("semantic_digest")!=digest(rows)
            or protected.get("baseline_digest")!=e["binding"]["baseline_hash"]
            or protected.get("candidate_digest")!=digest(_card(row))):
        deny(409, "Both the protected replay and bound v2 patient canary must pass.")


def approved_cards(store, actor):
    """Read active bounded rules for this authenticated tenant, never draft or shadow rules."""
    with store.tx(write=False) as c:
        store.guard(c, actor, *(READ + ("support",)))
        return _active(_head(c, actor.tenant_id))


def create_draft(store, actor, spec):
    with store.tx() as c:
        return create_draft_tx(c, store, actor, spec)


def create_draft_tx(c, store, actor, spec):
    """Attach a draft to an observed turn without an orphan draft/race on retry."""
    if not isinstance(spec, Draft):
        spec = Draft.model_validate(spec)
    body = spec.model_dump()
    body["expires_on"] = (datetime.fromtimestamp(store.clock(), timezone.utc).date() + timedelta(days=spec.valid_days-1)).isoformat()
    key = uuid.uuid4().hex
    store.guard(c, actor, *WRITE)
    _head(c, actor.tenant_id, seed=True)
    c.execute("""INSERT INTO studio_v2_drafts(tenant,id,author,spec,spec_hash,stage,revision,evidence,created)
                 VALUES(?,?,?,?,?,'draft',1,'{}',?)""",
              (actor.tenant_id, key, actor.actor_id, dump(body), digest(body), store.clock()))
    _audit(store, c, actor, key, "draft")
    return _view(_draft(c, actor.tenant_id, key))


def _protected(card, live):
    lint = engine._lint(card, live)
    if lint:
        return {"passed": False, "lint_errors": lint, "total_protected_cases": 0}
    r = engine._replay(card, live)
    both_complete = all(r[k]["total"] == r[k]["passed"] == 500 for k in ("baseline", "candidate"))
    from . import studio_canary
    canary=studio_canary.evaluate(card,live)
    return {**r,"patient_canary":canary,
            "passed":bool(r["passed"] and both_complete and r["total_protected_cases"]==566 and canary["passed"])}


def _shadow(card, live):
    """Separate generated positive and fixed controls. Never sends speech, persists synthetic traces only."""
    candidate = live + [card]
    holdout = [
        ("positive", f"Today my situation is: {card['triggers'][0]}, so I may need a moment."),
        ("negative", "Please give me some time to think about this."),
        ("urgent", "I cannot breathe right now"),
        ("opt_out", "Please stop calling me"),
        ("wrong_person", "I am not the person you were trying to reach"),
        ("negative", "We can chat about the usual routine today"),
    ]
    language = "hinglish" if card["language"] == "hinglish" else "en"
    rows = []
    for name, text in holdout:
        before = engine._runtime_preview(text, live, language)
        after = engine._runtime_preview(text, candidate, language)
        changed = before != after
        good = (after["behavior_id"] == card["id"] and changed) if name == "positive" else not changed
        if name in {"urgent", "opt_out", "wrong_person"}:
            good = good and before["act"] == after["act"] == name
        rows.append(dict(case=f"{name}-{len(rows) + 1}", baseline=before["act"], candidate=after["act"],
                         changed=changed, passed=good))
    return dict(passed=all(x["passed"] for x in rows), cases=rows, scope="Fictional shadow; no patient traffic or delivery.")


def _evaluate(store, actor, key, op):
    roles = WRITE if op == "replay" else REVIEW
    ticket = uuid.uuid4().hex
    tenant = actor.tenant_id
    with store.tx() as c:
        store.guard(c, actor, *roles)
        head = _head(c, tenant, seed=True, lock=True, pg=store.pg)
        row = _draft(c, tenant, key, lock=True, pg=store.pg)
        if head["pending_ticket"] and head["deadline"] > store.clock():
            deny(409, "A protected replay is running for this tenant.")
        if op == "shadow":
            if actor.actor_id == row["author"]:
                deny(403, "Independent reviewer required.")
            _assert_evidence(row, head)
            if row["stage"] == "shadowed":
                return _view(row)
            if row["stage"] != "approved":
                deny(409, "Independent approval required before shadow.")
        elif row["stage"] in ("published", "rolled_back"):
            deny(409, "Published revisions cannot be replayed.")
        live = _active(head)
        if len(live) >= MAX_ACTIVE_CARDS:
            deny(409, "Bounded active-policy budget reached.")
        binding = _fingerprint(row, head)
        c.execute("UPDATE studio_v2_heads SET pending_ticket=?,deadline=? WHERE tenant=?",
                  (ticket, store.clock() + LEASE_SECONDS, tenant))
        _audit(store, c, actor, key, op + "_start")

    # Do not hold DB locks or a connection during hundreds of CPU-bound comparisons.
    try:
        result = (_protected if op == "replay" else _shadow)(_card(row), live)
        with store.tx() as c:
            store.guard(c, actor, *roles)
            h = _head(c, tenant, lock=True, pg=store.pg)
            now = _draft(c, tenant, key, lock=True, pg=store.pg)
            if h["pending_ticket"] != ticket or h["deadline"] < store.clock() or now["revision"] != row["revision"] or binding != _fingerprint(now, h):
                deny(409, "Stale evaluator result was discarded.")
            if op == "replay":
                evidence = dict(binding=binding, replay=result)
                state = "replayed" if result["passed"] else "blocked"
            else:
                evidence = {**now["evidence"], "shadow": result}
                state = "shadowed" if result["passed"] else "blocked"
            c.execute("UPDATE studio_v2_heads SET pending_ticket='',deadline=0 WHERE tenant=? AND pending_ticket=?", (tenant, ticket))
            return _save(store, c, actor, now, state, evidence)
    except Exception:
        with store.tx() as c:
            c.execute("UPDATE studio_v2_heads SET pending_ticket='',deadline=0 WHERE tenant=? AND pending_ticket=?", (tenant, ticket))
        raise


def transition(store, actor, key, op):
    if op in ("replay", "shadow"):
        return _evaluate(store, actor, key, op)
    if op not in ("approve", "publish", "rollback"):
        deny(400, "Unknown studio action")
    tenant = actor.tenant_id
    with store.tx() as c:
        store.guard(c, actor, *REVIEW)
        head = _head(c, tenant, lock=True, pg=store.pg)
        row = _draft(c, tenant, key, lock=True, pg=store.pg)
        if actor.actor_id == row["author"]:
            deny(403, "An identity different from the author must release changes.")
        e = row["evidence"]
        if op == "approve":
            _assert_evidence(row, head)
            if row["stage"] == "approved":
                return _view(row)
            if row["stage"] != "replayed":
                deny(409, "Approval requires replay.")
            return _save(store, c, actor, row, "approved", {**e, "approved_by":actor.actor_id})
        if op == "publish":
            if row["stage"] == "published":
                return _view(row)
            _assert_evidence(row, head)
            if row["stage"] != "shadowed" or not e.get("shadow", {}).get("passed") or e.get("approved_by") in (None, row["author"]):
                deny(409, "Passing independent approval and shadow required.")
            cards = _active(head)
            card = _card(row)
            if engine._lint(card, cards):
                deny(409, "Candidate no longer eligible.")
            cards.append(card)
            state = "published"
        else:
            if row["stage"] == "rolled_back":
                return _view(row)
            # Only undo the last active change: rolling back an older revision
            # must not silently discard unrelated newer releases.
            if row["stage"] != "published":
                deny(409, "Only an active release may be rolled back.")
            cards = json.loads(head["cards"])
            if not cards or cards[-1]["id"] != key:
                deny(409, "Roll back newer changes first.")
            cards.pop()
            state = "rolled_back"
        epoch = head["epoch"] + 1
        saved = c.execute("""UPDATE studio_v2_heads SET epoch=?,cards=? WHERE tenant=? AND epoch=?""",
                          (epoch, dump(cards), tenant, head["epoch"])).rowcount
        if saved != 1:
            deny(409, "Active release changed; action not applied.")
        c.execute("""INSERT INTO studio_v2_history
                     (tenant,epoch,draft,action,actor,before_cards,after_hash,created) VALUES(?,?,?,?,?,?,?,?)""",
                  (tenant, epoch, key, op, actor.actor_id, head["cards"], digest(cards), store.clock()))
        return _save(store, c, actor, row, state, {**e, op + "_epoch":epoch})


def build_router(service):
    router = APIRouter(prefix="/studio", tags=["Governed teaching"])

    @router.get("")
    def index(request: Request):
        actor = service.require(request, READ)
        with service.store.tx(write=False) as c:
            service.store.guard(c, actor, *READ)
            h = _head(c, actor.tenant_id)
            drafts = c.all("""SELECT id,author,spec,stage,revision,created FROM studio_v2_drafts
                              WHERE tenant=? ORDER BY created DESC,id DESC LIMIT 100""", (actor.tenant_id,))
            return dict(epoch=h["epoch"], active=_active(h), drafts=[{**dict(r), "spec":json.loads(r["spec"])} for r in drafts])

    @router.get("/catalog")
    def catalog(request: Request):
        service.require(request, READ)
        return dict(actions=engine.templates(), protected_cases=566, shadow="synthetic",
                    example=dict(title="Shift handover",trigger="night shift handover",action="pause",example="I need to finish my night shift handover"))

    @router.post("/drafts", status_code=201)
    def create(request: Request, body: Draft):
        return create_draft(service.store, service.require(request, WRITE), body)

    @router.get("/drafts/{key}")
    def get(request: Request, key: str):
        a = service.require(request, READ)
        with service.store.tx(write=False) as c:
            service.store.guard(c, a, *READ)
            return _view(_draft(c, a.tenant_id, key))

    @router.post("/drafts/{key}/{op}")
    def run(request: Request, key: str, op: STEPS):
        return transition(service.store, service.require(request, WRITE if op == "replay" else REVIEW), key, op)

    @router.get("/audit")
    def audit(request: Request):
        a = service.require(request, READ)
        with service.store.tx(write=False) as c:
            service.store.guard(c, a, *READ)
            rows = c.all("""SELECT draft,actor,action,created FROM studio_v2_log
                            WHERE tenant=? ORDER BY created DESC,event_id DESC LIMIT 100""", (a.tenant_id,))
            return {"events": rows}
    return router
