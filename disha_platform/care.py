"""Only the content library and anonymous counts cross from staff to patient workflows."""

import json
from typing import Literal
from fastapi import APIRouter, Request
from pydantic import Field
from . import library, patient, studio, records
from .accounts import staff
from .storage import DomainError
from .storage.core import checksum


class Transition(patient.Input):
    id: str = Field(pattern=r"^[a-f0-9]{32}$")
    revision: int = Field(ge=1)
    op: Literal["test", "approve", "reject", "shadow", "publish", "withdraw", "rollback"]
    reason: str = Field(default="", max_length=180)
    reviewed: bool = False


class Feedback(patient.Input):
    event_id: str = Field(min_length=1, max_length=96)
    session_id: str = Field(min_length=1, max_length=96)
    reason: Literal["unclear", "wrong_topic", "outdated", "helpful"]


def router(svc):
    db = svc.store
    api = APIRouter()
    roles = ("clinician", "reviewer")

    @api.post("/api/care/connection")
    def check_connection(req: Request, data: patient.Empty):
        a = staff(svc, req, "admin")
        gateway = getattr(svc, "workers_ai", None)
        if not gateway:
            raise DomainError("not_configured", 404)
        with db.tx(False) as c:
            db.guard(c, a, "admin")
        result = gateway.check()
        with db.tx() as c:
            db.guard(c, a, "admin")
            db.audit(c, a, "account.check_ai", result)
        return {"chat": result, "storage": "postgresql" if db.pg else "sqlite"}

    @api.get("/api/care/library")
    def library_view(req: Request):
        a = staff(svc, req, *roles)
        with db.tx(False) as c:
            db.guard(c, a, *roles)
            epoch, active = library.head(c, db.clock())
            changes = c.all("""SELECT d.*,m.alias FROM care_changes d JOIN care_members m ON d.author=m.id
                ORDER BY d.created DESC LIMIT 100""")
            known = {d["id"] for d in changes}
            # Counts reflect returned decisions, never confirmed listening or clinical outcomes.
            deliveries = c.all(
                """SELECT payload::json->>'release' AS version,
                payload::json->>'channel' AS channel,COUNT(*) AS count
                FROM ds_events WHERE tenant_id=? AND kind='turn' AND created_at>=?
                AND payload::json->>'act' IN ('education','approved_behavior')
                GROUP BY 1,2"""
                if db.pg
                else """SELECT json_extract(payload,'$.release') AS version,
                json_extract(payload,'$.channel') AS channel,COUNT(*) AS count
                FROM ds_events WHERE tenant_id=? AND kind='turn' AND created_at>=?
                AND json_extract(payload,'$.act') IN ('education','approved_behavior')
                GROUP BY version,channel""",
                (a.tenant_id, db.clock() - 7 * 86400),
            )
            for item in active:
                if item["id"] not in known:
                    changes.append(
                        c.one(
                            "SELECT d.*,m.alias FROM care_changes d JOIN care_members m ON d.author=m.id WHERE d.id=?",
                            (item["id"],),
                        )
                    )
            return {
                "epoch": epoch,
                "active": [i["id"] for i in active],
                "deliveries": deliveries,
                "changes": [library.read(r) for r in changes],
                "actions": list(studio.ACTIONS.values()),
                "feedback": c.all(
                    "SELECT release,reason,COUNT(*) AS count FROM care_feedback GROUP BY release,reason"
                ),
            }

    @api.post("/api/care/draft")
    def draft(req: Request, data: library.Draft):
        return library.draft(db, staff(svc, req, "clinician"), data)

    @api.post("/api/care/transition")
    def transition(req: Request, data: Transition):
        a = staff(svc, req, "clinician" if data.op == "test" else "reviewer")
        if data.op == "approve" and not data.reviewed:
            raise DomainError("review_source_and_scope", 422)
        if data.op in ("withdraw", "reject", "rollback") and (
            len(data.reason) < 5 or studio._CONTACT.search(data.reason)
        ):
            raise DomainError("give_a_reason_without_contact_details", 422)
        return library.transition(svc, a, data)

    @api.get("/api/care/audit")
    def audit(req: Request):
        a = staff(svc, req, *roles, "admin")
        with db.tx(False) as c:
            db.guard(c, a, *roles, "admin")
            patterns = (
                ("library.%",) if a.role != "admin" else ("account.%", "invite.%", "passkey_%")
            )
            condition = " OR ".join("d.action LIKE ?" for _ in patterns)
            return {
                "events": c.all(
                    f"""SELECT m.alias,d.at,d.action,d.ref FROM ds_audit d JOIN care_members m ON m.id=d.actor_id
             WHERE d.tenant_id=? AND ({condition}) ORDER BY d.at DESC LIMIT 100""",
                    (a.tenant_id, *patterns),
                )
            }

    @api.get("/api/patient/topics")
    def topics(req: Request):
        with db.tx(False) as c:
            a, r = patient._who(db, c, req.cookies.get(patient.COOKIE))
            sid = r["active_session"]
            session = db._session(c, a, sid) if sid else None
            if (
                not session
                or session["state"] != "open"
                or not db._allowed(c, a, r["subject_id"], "contact")
                or records.flagged(c, a.tenant_id, r["subject_id"], "urgent")
                or not c.one(
                    "SELECT verified FROM dg_sessions WHERE tenant_id=? AND session_id=? AND verified=1 AND local_hold=0",
                    (a.tenant_id, sid),
                )
            ):
                return {"topics": []}
            _, items = library.head(c, db.clock())
            topics = []
            for item in items:
                spec = item["spec"]
                if spec["kind"] != "education":
                    continue
                # Construct only from a tested trigger. Never show a staff's private review examples.
                term = spec["phrases"][0]
                question = library.topic_question(term, spec["language"])
                topics.append(dict(title=spec["title"], question=question))
            return {"topics": topics}

    @api.post("/api/patient/feedback")
    def feedback(req: Request, data: Feedback):
        with db.tx() as c:
            a, r = patient._who(db, c, req.cookies.get(patient.COOKIE))
            if r["active_session"] != data.session_id:
                raise DomainError("encounter_not_found", 404)
            row = c.one(
                """SELECT e.payload FROM ds_events e JOIN ds_sessions s
                         ON e.session_id=s.session_id AND e.tenant_id=s.tenant_id
                         WHERE e.tenant_id=? AND e.session_id=? AND e.event_id=? AND s.subject_id=? AND s.owner_id=? AND s.state='open'""",
                (a.tenant_id, data.session_id, data.event_id, r["subject_id"], a.actor_id),
            )
            if not row:
                raise DomainError("event_not_found", 404)
            d = json.loads(row["payload"])
            if d.get("act") not in (
                "education",
                "approved_behavior",
                "education_offer",
            ) or not d.get("release"):
                raise DomainError("review_unavailable", 409)
            ref = checksum(data.session_id + "|" + data.event_id)
            c.execute(
                "INSERT INTO care_feedback VALUES(?,?,?,?) ON CONFLICT(ref) DO UPDATE SET reason=excluded.reason",
                (ref, d["release"], data.reason, db.clock()),
            )
            return {"received": True}

    return api
