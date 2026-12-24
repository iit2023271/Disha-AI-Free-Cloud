"""Private fictional patient diary. No diagnoses, generated plans or outbound contact.

All subjects/actors come from a patient cookie. Consent is checked under the same
subject lock used by the consent writer. 'Reminder' means an on-screen due card
only when the patient opens the app. Dates use IANA rules, never server time.
"""

import calendar
from datetime import datetime, timedelta
import hashlib
import json
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Request, Query
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from disha import safety
from . import patient, records, followups, memory, personal
from .storage import DomainError
from .storage.core import ident

KINDS = tuple(followups.JOURNAL)
DEFAULT_TZ = "Asia/Kolkata"
DDL = (
    """CREATE TABLE IF NOT EXISTS dp_daily_windows (
 tenant_id TEXT NOT NULL, subject_id TEXT NOT NULL, time_local TEXT NOT NULL,
 window_minutes INTEGER NOT NULL, timezone TEXT NOT NULL, PRIMARY KEY(tenant_id,subject_id),
 FOREIGN KEY(tenant_id,subject_id) REFERENCES ds_subjects(tenant_id,subject_id))""",
    """CREATE TABLE IF NOT EXISTS dp_reminder_topics (
 tenant_id TEXT NOT NULL,subject_id TEXT NOT NULL,topic TEXT NOT NULL,
 PRIMARY KEY(tenant_id,subject_id),
 FOREIGN KEY(tenant_id,subject_id) REFERENCES dp_daily_windows(tenant_id,subject_id) ON DELETE CASCADE)""",
    """CREATE TABLE IF NOT EXISTS dp_proposals (
 tenant_id TEXT NOT NULL, subject_id TEXT NOT NULL, session_id TEXT NOT NULL,
 event_id TEXT NOT NULL, digest TEXT NOT NULL, expires_at DOUBLE PRECISION NOT NULL,
 saved INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(tenant_id,session_id),
 FOREIGN KEY(tenant_id,session_id) REFERENCES ds_sessions(tenant_id,session_id))""",
    """CREATE TABLE IF NOT EXISTS dp_self_profile (
 tenant_id TEXT NOT NULL, subject_id TEXT NOT NULL, profile_json TEXT NOT NULL,
 timezone TEXT NOT NULL, PRIMARY KEY(tenant_id,subject_id),
 FOREIGN KEY(tenant_id,subject_id) REFERENCES ds_subjects(tenant_id,subject_id))""",
    """CREATE TABLE IF NOT EXISTS dp_self_entries (
 tenant_id TEXT NOT NULL, subject_id TEXT NOT NULL, event_id TEXT NOT NULL, kind TEXT NOT NULL,
 note TEXT NOT NULL, created_at DOUBLE PRECISION NOT NULL, local_date TEXT NOT NULL,
 timezone TEXT NOT NULL, digest TEXT NOT NULL, PRIMARY KEY(tenant_id,subject_id,event_id),
 FOREIGN KEY(tenant_id,subject_id) REFERENCES ds_subjects(tenant_id,subject_id))""",
    """CREATE INDEX IF NOT EXISTS dp_self_month ON dp_self_entries(tenant_id,subject_id,local_date,created_at)""",
)
FIELDS = ("goal", "routine", "food", "activity_constraint")


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Onboarding(Model):
    expected_version: str | None = Field(default=None, max_length=64)
    reconfirm: list[str] = Field(default_factory=list, max_length=4)
    goal: str = Field(default="", max_length=180)
    routine: str = Field(default="", max_length=180)
    food: str = Field(default="", max_length=180)
    activity_constraint: str = Field(default="", max_length=180)
    timezone: str = Field(default=DEFAULT_TZ, max_length=80)
    confirm: StrictBool = False


class Window(Model):
    enabled: StrictBool
    topic: str = Field(default="any", max_length=16)
    time: str = Field(default="09:00", pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    window_minutes: int = Field(default=60, ge=15, le=240)
    timezone: str = Field(default=DEFAULT_TZ, max_length=80)


class Entry(Model):
    event_id: str = Field(min_length=1, max_length=95)
    kind: str = Field(max_length=16)
    note: str = Field(min_length=1, max_length=320)
    confirm: StrictBool = False


class Suggest(Model):
    text: str = Field(min_length=1, max_length=320)


class RemoveNote(Model):
    event_id: str = Field(min_length=1, max_length=96)
    expected_created_at: float
    confirm: StrictBool


class Confirmation(Suggest):
    kind: str | None = Field(default=None, max_length=16)
    session_id: str = Field(min_length=1, max_length=96)
    event_id: str = Field(min_length=1, max_length=96)
    confirm: StrictBool


def initialize(store):
    with store.tx() as c:
        if store.pg:
            c.execute("SELECT pg_advisory_xact_lock(537822151)")
        for statement in (*DDL, *memory.DDL, personal.DDL):
            c.execute(statement)


def forget(c, tenant, subject):
    """Use inside memory withdrawal transaction; do not retain old diary data."""
    for table in (
        "dm_changes",
        "dm_removed_notes",
        "dm_plans",
        "dm_notes",
        "dm_fields",
        "dm_heads",
        "dp_self_profile",
        "dp_daily_windows",
        "dp_self_entries",
        "dp_proposals",
    ):
        c.execute("DELETE FROM " + table + " WHERE tenant_id=? AND subject_id=?", (tenant, subject))


def disable_schedule(c, tenant, subject):
    c.execute("DELETE FROM dp_daily_windows WHERE tenant_id=? AND subject_id=?", (tenant, subject))


def tz(value):
    try:
        return ZoneInfo(value)
    except (ValueError, TypeError, ZoneInfoNotFoundError):
        raise DomainError("unknown_timezone") from None


def textok(s):
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in s):
        raise DomainError("invalid_text")
    return s


def bind(store, c, cookie, write=False):
    actor, row = patient._who(store, c, cookie, write)
    sub = row["subject_id"]
    store._subject(c, actor, sub, write)
    return actor, sub, (actor.tenant_id, sub)


def require_memory(store, c, a, sub):
    if not store._allowed(c, a, sub, "memory"):
        raise DomainError("memory_consent_required", 403)


def profile(store, cookie, body, *, interactive=False):
    if not body.confirm:
        raise DomainError("explicit_confirmation_required", 422)
    zone = tz(body.timezone)
    fields = {k: textok(getattr(body, k)).strip() for k in FIELDS}
    if any(safety.screen(value)["level"] in {"urgent", "crisis"} for value in fields.values()):
        raise DomainError("possible_urgent_signal_use_conversation_not_diary", 422)
    with store.tx() as c:
        a, sub, key = bind(store, c, cookie, True)
        require_memory(store, c, a, sub)
        if any(field not in FIELDS for field in body.reconfirm):
            raise DomainError("unknown_profile_field", 422)
        before = memory.assemble(c, key, store.clock(), allowed=True)
        stale = (interactive or body.expected_version is not None) and (
            body.expected_version or "new"
        ) != before.version
        if stale:
            memory.count(c, store, a.tenant_id, "conflict")
        else:
            version = save_profile(c, store, a, sub, fields, zone.key, reconfirm=body.reconfirm)
    if stale:
        raise DomainError("profile_changed", 409)
    return {
        "saved": True,
        "profile": fields,
        "version": version,
        "timezone": zone.key,
        "source": "patient_self_report",
        "is_medical_order": False,
    }


def save_profile(c, store, a, sub, fields, zone, *, channel="form", reconfirm=()):
    token = memory.revise(c, store, (a.tenant_id, sub), fields, channel, reconfirm=reconfirm)
    c.execute(
        """INSERT INTO dp_self_profile VALUES(?,?,?,?) ON CONFLICT(tenant_id,subject_id)
      DO UPDATE SET profile_json=excluded.profile_json,timezone=excluded.timezone""",
        (
            a.tenant_id,
            sub,
            json.dumps({k: fields.get(k, "") for k in FIELDS}, ensure_ascii=False),
            zone,
        ),
    )
    store.audit(c, a, "self_profile_updated", sub)
    return token


def schedule(store, cookie, body):
    z = tz(body.timezone)
    if body.topic not in (*KINDS, "any"):
        raise DomainError("invalid_reminder_topic", 422)
    with store.tx() as c:
        a, sub, key = bind(store, c, cookie, True)
        if body.enabled:
            require_memory(store, c, a, sub)
            if not store._allowed(c, a, sub, "contact"):
                raise DomainError("contact_consent_required", 403)
            c.execute(
                """INSERT INTO dp_daily_windows VALUES(?,?,?,?,?) ON CONFLICT(tenant_id,subject_id)
                DO UPDATE SET time_local=excluded.time_local,window_minutes=excluded.window_minutes,timezone=excluded.timezone""",
                (*key, body.time, body.window_minutes, z.key),
            )
            c.execute(
                """INSERT INTO dp_reminder_topics VALUES(?,?,?) ON CONFLICT(tenant_id,subject_id)
                DO UPDATE SET topic=excluded.topic""",
                (*key, body.topic),
            )
        else:
            disable_schedule(c, *key)
        store.audit(c, a, "local_window_on" if body.enabled else "local_window_off", sub)
    return {
        "enabled": body.enabled,
        "time": body.time,
        "timezone": z.key,
        "window_minutes": body.window_minutes,
        "kind": "on_screen_only",
        "topic": body.topic,
        "outbound_call_scheduled": False,
    }


def add_entry(store, cookie, body):
    if not body.confirm:
        raise DomainError("explicit_confirmation_required", 422)
    if body.kind not in KINDS:
        raise DomainError("unknown_checkin_kind")
    note = textok(body.note)
    if not note.strip():
        raise DomainError("empty_note")
    if safety.screen(note)["level"] in {"urgent", "crisis"}:
        raise DomainError("possible_urgent_signal_use_conversation_not_diary", 422)
    eid = ident(body.event_id)
    with store.tx() as c:
        a, sub, key = bind(store, c, cookie, True)
        require_memory(store, c, a, sub)
        return insert_entry(c, store, a, sub, eid, body.kind, note)


def remove_note(store, cookie, body):
    if not body.confirm:
        raise DomainError("explicit_confirmation_required", 422)
    eid = ident(body.event_id)
    request_hash = hashlib.sha256(eid.encode()).hexdigest()
    with store.tx() as c:
        a, sub, key = bind(store, c, cookie, True)
        require_memory(store, c, a, sub)
        row = c.one(
            "SELECT created_at FROM dp_self_entries WHERE tenant_id=? AND subject_id=? AND event_id=?",
            (*key, eid),
        )
        if not row:
            if c.one(
                "SELECT 1 FROM dm_removed_notes WHERE tenant_id=? AND subject_id=? AND request_hash=?",
                (*key, request_hash),
            ):
                return {"removed": True, "replayed": True}
            raise DomainError("note_not_found", 404)
        if row["created_at"] != body.expected_created_at:
            raise DomainError("note_changed", 409)
        c.execute(
            "DELETE FROM dp_self_entries WHERE tenant_id=? AND subject_id=? AND event_id=?",
            (*key, eid),
        )
        # Only an opaque request marker remains to prevent a delayed retry restoring the note.
        c.execute("INSERT INTO dm_removed_notes VALUES(?,?,?)", (*key, request_hash))
        store.audit(c, a, "self_entry_removed", sub)
        return {"removed": True, "replayed": False}


def insert_entry(c, store, a, sub, eid, kind, note, channel="form"):
    key = (a.tenant_id, sub)
    if c.one(
        "SELECT 1 FROM dm_removed_notes WHERE tenant_id=? AND subject_id=? AND request_hash=?",
        (*key, hashlib.sha256(eid.encode()).hexdigest()),
    ):
        raise DomainError("entry_removed", 409)
    digest = hashlib.sha256((kind + "\n" + note).encode()).hexdigest()
    existing = c.one(
        "SELECT digest,local_date FROM dp_self_entries WHERE tenant_id=? AND subject_id=? AND event_id=?",
        (*key, eid),
    )
    if existing:
        if existing["digest"] != digest:
            raise DomainError("idempotency_conflict", 409)
        return {
            "id": eid,
            "replayed": True,
            "local_date": existing["local_date"],
            "source": "patient_self_report",
        }
    pr = c.one("SELECT timezone FROM dp_self_profile WHERE tenant_id=? AND subject_id=?", key)
    zone = tz(pr["timezone"] if pr else DEFAULT_TZ)
    now = store.clock()
    day = datetime.fromtimestamp(now, zone).date().isoformat()
    c.execute(
        "INSERT INTO dp_self_entries VALUES(?,?,?,?,?,?,?,?,?)",
        (*key, eid, kind, note, now, day, zone.key, digest),
    )
    c.execute("INSERT INTO dm_notes VALUES(?,?,?,?)", (*key, eid, channel))
    memory.count(c, store, key[0], "confirmed")
    store.audit(c, a, "self_entry_saved", eid)
    return {
        "id": eid,
        "replayed": False,
        "local_date": day,
        "source": "patient_self_report",
        "is_medical_order": False,
        "external_action": False,
    }


def suggestion(store, cookie, text):
    # Language heuristics suggest a diary category only; not interpreted as
    # adherence, severity, a diagnosis, a prescription or a saved patient fact.
    with store.tx(False) as c:
        a, sub, key = bind(store, c, cookie)
        mem = store._allowed(c, a, sub, "memory")
    t = textok(text).strip()
    response = {
        "suggestion": None,
        "committed": False,
        "external_action": False,
        "memory_allowed": mem,
    }
    if safety.screen(t)["level"] != "none":
        return response | {"route": "conversation", "reason": "possible_safety_signal"}
    if (
        "?" in t
        or re.search(
            r"\b(?:should|can i|what if|could i|do not save|don't save|did not|didn't)\b", t, re.I
        )
        or not mem
    ):
        return response
    kind = followups.journal_kind(t)
    return response | {"suggestion": ({"kind": kind, "note": t} if kind else None)}


def reminder(c, key, zone, timestamp, allowed):
    data = {
        "enabled": False,
        "time": "09:00",
        "window_minutes": 60,
        "timezone": zone,
        "due_now": False,
        "kind": "on_screen_only",
        "topic": "any",
    }
    if not allowed:
        return data
    row = c.one(
        """SELECT w.time_local,w.window_minutes,w.timezone,t.topic
             FROM dp_daily_windows w LEFT JOIN dp_reminder_topics t
             ON w.tenant_id=t.tenant_id AND w.subject_id=t.subject_id
             WHERE w.tenant_id=? AND w.subject_id=?""",
        key,
    )
    if not row:
        return data
    here = datetime.fromtimestamp(timestamp, tz(row["timezone"]))
    hour, minute = map(int, row["time_local"].split(":"))
    # Use the first occurrence on a fall-back day. Compare elapsed instants across DST.
    candidate = here.replace(hour=hour, minute=minute, second=0, microsecond=0, fold=0)
    prior = (candidate - timedelta(days=1)).replace(fold=0)
    opened = max(t.timestamp() for t in (prior, candidate) if t.timestamp() <= timestamp)
    topic = row["topic"] or "any"
    params = (*key, opened, timestamp)
    completed = c.one(
        """SELECT 1 AS n FROM dp_self_entries WHERE tenant_id=? AND subject_id=?
                     AND created_at>=? AND created_at<=?"""
        + (" AND kind=?" if topic != "any" else "")
        + " LIMIT 1",
        (*params, topic) if topic != "any" else params,
    )
    return {
        **data,
        "enabled": True,
        "time": row["time_local"],
        "timezone": row["timezone"],
        "topic": topic,
        "window_minutes": row["window_minutes"],
        "due_now": timestamp - opened < row["window_minutes"] * 60 and not completed,
    }


def dashboard(store, cookie, month=None):
    with store.tx(False) as c:
        a, sub, key = bind(store, c, cookie)
        mem = store._allowed(c, a, sub, "memory")
        contact = store._allowed(c, a, sub, "contact")
        who = store._subject(c, a, sub)
        timestamp = store.clock()
        ctx = memory.assemble(c, key, timestamp, allowed=mem)
        fields = ctx.values or {k: "" for k in FIELDS}
        zone = tz(ctx.timezone)
        now = datetime.fromtimestamp(timestamp, zone)
        day = now.date().isoformat()
        selected = month or day[:7]
        if not re.fullmatch(r"[0-9]{4}-(?:0[1-9]|1[012])", selected) or selected[:4] == "0000":
            raise DomainError("invalid_month")
        first = selected + "-01"
        last = selected + "-" + str(calendar.monthrange(int(selected[:4]), int(selected[5:7]))[1])
        plan = {
            "status": "unavailable",
            "text": "No verified plan is available for this date.",
            "evidence": [],
        }
        # Seeded clinic plans use India-local dates. On travel do not reinterpret
        # last night's meal as today's, or a self-report as an authorized plan.
        gate = (
            records.meal_gate(c, store, a, sub)
            if contact and zone.key == DEFAULT_TZ
            else "unavailable"
        )
        if gate == "disputed":
            plan.update(
                review_status="pending",
                text="You flagged this plan. It stays hidden until the clinic has an updated source and reviews it here.",
            )
        if gate == "eligible":
            v, ev, why = records.resolve(c, store, *key, "meal")
            if v and all(
                datetime.fromtimestamp(x["valid_from"], zone).date() == now.date() for x in ev
            ):
                plan = {
                    "status": "current",
                    "text": "Your fictional care plan lists "
                    + ", ".join(v["items"])
                    + " for dinner.",
                    "evidence": ev,
                    "source": "care_plan",
                }
                from .plan_feedback import plan_token

                plan["feedback_token"] = plan_token(store, cookie, sub, ev, day)
        counts = {k: 0 for k in ("meal", "activity", "symptom")}
        days = 0
        entries = []
        if mem:
            results = c.all(
                """SELECT kind,COUNT(*) AS n FROM dp_self_entries WHERE tenant_id=? AND subject_id=?
                AND local_date BETWEEN ? AND ? GROUP BY kind""",
                (*key, first, last),
            )
            counts.update({r["kind"]: r["n"] for r in results})
            days = c.one(
                """SELECT COUNT(DISTINCT local_date) AS n FROM dp_self_entries WHERE tenant_id=? AND subject_id=?
                AND local_date BETWEEN ? AND ?""",
                (*key, first, last),
            )["n"]
            rows = c.all(
                """SELECT e.event_id,e.kind,e.note,e.created_at,e.local_date,e.timezone,n.channel FROM dp_self_entries e
                LEFT JOIN dm_notes n ON e.tenant_id=n.tenant_id AND e.subject_id=n.subject_id AND e.event_id=n.event_id
                WHERE e.tenant_id=? AND e.subject_id=? AND e.local_date BETWEEN ? AND ? ORDER BY e.created_at DESC,e.event_id DESC LIMIT 100""",
                (*key, first, last),
            )
            entries = [
                {
                    "id": r["event_id"],
                    "kind": r["kind"],
                    "note": r["note"],
                    "at": r["created_at"],
                    "channel": r["channel"] or "legacy",
                    "local_date": r["local_date"],
                    "timezone": r["timezone"],
                    "source": "patient_self_report",
                }
                for r in rows
            ]
        schedule_data = reminder(c, key, zone.key, timestamp, mem and contact)
        paused = records.flagged(c, *key, "urgent")
        if paused:
            schedule_data["due_now"] = False
        if personal.is_private(key):
            plan = personal.read(c, store, a, sub)
        pref = c.one(
            "SELECT allowed FROM ds_consents WHERE tenant_id=? AND subject_id=? AND scope='contact'",
            key,
        )
        return {
            "today": day,
            "timezone": zone.key,
            "month": selected,
            "display_name": who["display_name"],
            "memory_allowed": mem,
            "contact_off": bool(pref and not pref["allowed"]),
            "routine_paused": paused,
            "week": followups.week(c, key, zone.key, timestamp) if mem else None,
            "profile": fields,
            "profile_version": ctx.version,
            "memory_fields": ctx.meta,
            "plan": plan,
            "schedule": schedule_data,
            "entries": entries,
            "memory_history": memory.change_history(c, key, allowed=mem),
            "progress": {
                "by_kind": counts,
                "days_with_entries": days,
                "total": sum(counts.values()),
            },
            "synthetic": not personal.is_private(key),
            "not_a_clinical_score": True,
        }


def build_router(svc):
    router = APIRouter(prefix="/api/patient", tags=["Private synthetic diary"])

    def cookie(req):
        return req.cookies.get(patient.COOKIE)

    @router.get("/dashboard")
    def show(req: Request, month: str | None = Query(default=None, max_length=7)):
        return dashboard(svc.store, cookie(req), month)

    @router.post("/onboarding")
    def onboard(req: Request, body: Onboarding):
        return profile(svc.store, cookie(req), body, interactive=True)

    @router.post("/schedule")
    def set_window(req: Request, body: Window):
        return schedule(svc.store, cookie(req), body)

    @router.post("/checkins")
    def save(req: Request, body: Entry):
        return add_entry(svc.store, cookie(req), body)

    @router.post("/checkins/suggest")
    def propose(req: Request, body: Suggest):
        return suggestion(svc.store, cookie(req), body.text)

    @router.post("/checkins/confirm")
    def confirm(req: Request, body: Confirmation):
        return followups.confirm(svc.store, cookie(req), body)

    @router.post("/checkins/remove")
    def remove(req: Request, body: RemoveNote):
        result = remove_note(svc.store, cookie(req), body)
        if svc.companion:
            patient.clear_subject_context(svc,cookie(req))
        return result

    return router
