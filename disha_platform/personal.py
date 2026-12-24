"""Single-owner local wellness mode. No demo records, outbound services or staff login."""

from datetime import date, datetime
import json
import re
from typing import Literal
from zoneinfo import ZoneInfo
from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from .storage import DomainError
from .storage.core import checksum
from . import memory, patient, records
from disha import safety

OWNER = ("local-owner", "private-journal")
CLINIC = "care-team"


def is_private(key):
    return key == OWNER or (key[0] == CLINIC and bool(re.fullmatch(r"member-[a-f0-9]{32}", key[1])))


DDL = """CREATE TABLE IF NOT EXISTS dm_plans (
 tenant_id TEXT NOT NULL,subject_id TEXT NOT NULL,local_date TEXT NOT NULL,
 origin TEXT NOT NULL,revision BIGINT NOT NULL,items TEXT NOT NULL,updated DOUBLE PRECISION NOT NULL,
 PRIMARY KEY(tenant_id,subject_id,local_date,origin),
 FOREIGN KEY(tenant_id,subject_id) REFERENCES ds_subjects(tenant_id,subject_id))"""


def create_access(svc):
    # Only the local launch process can mint a code. Never reuse a demo store.
    if svc.store.pg:
        raise DomainError("private_sqlite_only")
    svc.initialize()
    db = svc.store
    with db.tx(False) as c:
        if c.one("SELECT tenant_id FROM ds_tenants WHERE tenant_id<>? LIMIT 1", (OWNER[0],)):
            raise DomainError("separate_personal_database_required")
    db.create_tenant(OWNER[0])
    token = db.issue_token(OWNER[0], "bootstrap", "admin", ttl_seconds=60)
    try:
        admin = db.authenticate(token)
        with db.tx() as c:
            c.execute(
                "INSERT INTO ds_subjects VALUES(?,?,?,?) ON CONFLICT DO NOTHING",
                (*OWNER, "My journal", db.clock()),
            )
            c.execute(
                "INSERT INTO ds_consents VALUES(?,?,'contact',1,?) ON CONFLICT DO NOTHING",
                (*OWNER, db.clock()),
            )
            c.execute(
                "UPDATE dp_accounts SET expires_at=0 WHERE tenant_id=? AND subject_id=?", OWNER
            )
            c.execute(
                "UPDATE ds_sessions SET state='closed' WHERE tenant_id=? AND subject_id=?", OWNER
            )
        return patient.provision(db, admin, OWNER[1], ttl=86400)
    finally:
        with db.tx() as c:
            c.execute("UPDATE ds_credentials SET revoked=1 WHERE digest=?", (checksum(token),))


class Plan(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    origin: Literal["coach", "app"]
    local_date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    items: list[str] = Field(min_length=1, max_length=10)
    expected_revision: int = Field(ge=0, le=2147483646)
    confirm: StrictBool


def put(db, cookie, plan):
    from . import checkins

    if not plan.confirm:
        raise DomainError("explicit_confirmation_required", 422)
    try:
        day = date.fromisoformat(plan.local_date)
    except ValueError:
        raise DomainError("invalid_date", 422) from None
    foods = [" ".join(x.split()) for x in plan.items]
    if any(
        not 1 <= len(x) <= 64
        or not re.fullmatch(r"[\w \u0900-\u097f'()-]+", x)
        or safety.screen(x)["level"] != "none"
        for x in foods
    ):
        raise DomainError("use_simple_food_names", 422)
    normalized = json.dumps(sorted({x.casefold() for x in foods}), ensure_ascii=False)
    with db.tx() as c:
        a, sub, key = checkins.bind(db, c, cookie, True)
        if not is_private(key):
            raise DomainError("personal_only", 403)
        checkins.require_memory(db, c, a, sub)
        zone = memory.assemble(c, key, db.clock(), allowed=True).timezone
        today = datetime.fromtimestamp(db.clock(), ZoneInfo(zone)).date()
        if not 0 <= (day - today).days <= 30:
            raise DomainError("outside_plan_window", 422)
        old = c.one(
            "SELECT revision,items FROM dm_plans WHERE tenant_id=? AND subject_id=? AND local_date=? AND origin=?",
            (*key, plan.local_date, plan.origin),
        )
        rev = old["revision"] if old else 0
        if old and old["items"] == normalized:
            return {"revision": rev, "unchanged": True}
        if plan.expected_revision != rev:
            raise DomainError("plan_changed", 409)
        c.execute(
            """INSERT INTO dm_plans VALUES(?,?,?,?,?,?,?) ON CONFLICT(tenant_id,subject_id,local_date,origin)
          DO UPDATE SET revision=excluded.revision,items=excluded.items,updated=excluded.updated""",
            (*key, plan.local_date, plan.origin, rev + 1, normalized, db.clock()),
        )
        memory.count(c, db, key[0], "corrected" if rev else "confirmed")
        db.audit(c, a, "local_plan_updated", sub)
        if today == day and records.flagged(c, *key, "meal_dispute"):
            # A correction applies only to the owner's own manually copied plan.
            # Conflicts and safety restrictions still block display independently.
            records.flag(c, db, a, sub, "meal_dispute", False)
        return {"revision": rev + 1, "unchanged": False}


def read(c, db, a, sub):
    key = (a.tenant_id, sub)
    if (
        not is_private(key)
        or not db._allowed(c, a, sub, "memory")
        or not db._allowed(c, a, sub, "contact")
    ):
        return {"status": "unavailable", "text": "No current dinner is available.", "evidence": []}
    zone = memory.assemble(c, key, db.clock(), allowed=True).timezone
    day = datetime.fromtimestamp(db.clock(), ZoneInfo(zone)).date().isoformat()
    rows = c.all(
        """SELECT origin,revision,items FROM dm_plans WHERE tenant_id=? AND subject_id=?
                   AND local_date=? ORDER BY origin""",
        (*key, day),
    )
    revisions = {r["origin"]: r["revision"] for r in rows}
    view = dict(
        day=day,
        revisions=revisions,
        evidence=[],
        status="missing",
        text="You haven’t entered a dinner plan for today.",
    )
    gate = records.meal_gate(c, db, a, sub)
    if gate != "eligible":
        return {
            **view,
            "status": gate,
            "text": "Dinner is paused. Please verify your current plan directly with the source.",
        }
    if not rows:
        return view
    if len(set(r["items"] for r in rows)) > 1:
        return {
            **view,
            "status": "conflict",
            "text": "The coach and app copies disagree. Check both originals and correct the outdated copy before using it.",
        }
    items = ", ".join(json.loads(rows[0]["items"]))
    return {
        **view,
        "status": "current",
        "text": "Your saved dinner for " + day + " lists " + items + ".",
        "evidence": [
            dict(source="local." + r["origin"], revision=r["revision"], kind="meal", date=day)
            for r in rows
        ],
    }


def router(svc):
    api = APIRouter(prefix="/api/patient")

    @api.post("/plans")
    def save(req: Request, body: Plan):
        return put(svc.store, req.cookies.get(patient.COOKIE), body)

    return api
