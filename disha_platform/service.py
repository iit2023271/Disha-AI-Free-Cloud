"""Ordered synthetic conversations. Factual replies only come from effective records.

No raw utterances/audio are written by this plane. Local lab profiles are never used
as a fallback for a missing subject. A duplicate returns its original receipt, never
an old answer that might now be revoked. An urgent cue creates a durable routine hold,
not a dispatch. All routine mutations lock the same subject row in PostgreSQL.
"""

from __future__ import annotations
from dataclasses import asdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import json, re
from . import (
    records,
    studio,
    review,
    projection,
    patient,
    language,
    checkins,
    patient_provider,
    helpdesk,
    plan_feedback,
)
from . import (
    agent,
    dialogue,
    dialogue_preflight,
    model_routing,
    conversation_context,
    followups,
    coaching,
    memory,
    personal,
)
from .storage import Store, DomainError
from .storage.core import checksum, ident, encoded, bound
from disha import safety
from disha.conversation import classify, normalize, HINDI
from disha.studio import match_card, templates

ROLE = ("admin", "clinician")
TZ = ZoneInfo("Asia/Kolkata")
TEMPLATES = {item["id"]: item["reply"] for item in templates()}


def answer(act, text, evidence=None, **extra):
    return {"act": act, "text": text, "evidence": evidence or [], "external_action": False, **extra}


class Service:
    def __init__(self, dsn, *, clock=None):
        self.model_router = model_routing.ModelRouter()
        self.encoder = None
        self.companion = None
        self.store = Store(dsn, **({"clock": clock} if clock else {}))

    def initialize(self):
        self.store.initialize()
        studio.initialize(self.store)
        with self.store.tx() as c:
            if self.store.pg:
                c.execute("SELECT pg_advisory_xact_lock(537822145)")
            for q in records.DDL:
                c.execute(q)
            # Additive upgrade for prior v2 development checkpoints; v1 remains a separate database.
            names = (
                {
                    r["column_name"]
                    for r in c.all(
                        "SELECT column_name FROM information_schema.columns WHERE table_schema=current_schema() AND table_name='dg_sessions'"
                    )
                }
                if self.store.pg
                else {r["name"] for r in c.all("PRAGMA table_info(dg_sessions)")}
            )
            for col, decl in (
                ("coaching_offered", "INTEGER NOT NULL DEFAULT 0"),
                ("travel_pause", "INTEGER NOT NULL DEFAULT 0"),
                ("food_pause", "INTEGER NOT NULL DEFAULT 0"),
                ("activity_pause", "INTEGER NOT NULL DEFAULT 0"),
                ("local_hold", "INTEGER NOT NULL DEFAULT 0"),
                ("review_optin", "INTEGER NOT NULL DEFAULT 0"),
                ("ai_optin", "TEXT NOT NULL DEFAULT ''"),
                ("last_topic", "TEXT NOT NULL DEFAULT ''"),
                ("language", "TEXT NOT NULL DEFAULT 'en'"),
            ):
                if col not in names:
                    c.execute("ALTER TABLE dg_sessions ADD COLUMN " + col + " " + decl)
        review.initialize(self.store)
        projection.initialize(self.store)
        patient.initialize(self.store)
        checkins.initialize(self.store)
        plan_feedback.initialize(self.store)
        patient_provider.initialize(self.store)
        dialogue_preflight.initialize(self.store)

    def actor(self, token):
        a = self.store.authenticate(token)
        return {"actor_id": a.actor_id, "role": a.role, "tenant_id": a.tenant_id}

    def require(self, req, allowed_roles):
        scheme, _, token = req.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not token:
            raise DomainError("unauthenticated", 401)
        a = self.store.authenticate(token)
        if a.role not in allowed_roles:
            raise DomainError("forbidden", 403)
        return a

    def metrics(self, a):
        totals = self.store.metrics(a)
        # Only the clinical workspace sees outcome counts. Do not echo arbitrary
        # payload keys, source names, patient IDs, text or individual timestamps.
        if a.role not in studio.READ:
            return totals
        counts = dict(
            safety_pause=0,
            unresolved=0,
            record_withheld=0,
            reviewed_behavior=0,
            memory_preview=0,
            with_evidence=0,
            other=0,
        )
        with self.store.tx(False) as c:
            self.store.guard(c, a, *studio.READ)
            recent_memory = memory.summary(c, self.store, a.tenant_id)
            rows = c.all(
                """SELECT payload FROM ds_events WHERE tenant_id=? AND kind='turn'
                ORDER BY created_at DESC,session_id,seq DESC LIMIT 500""",
                (a.tenant_id,),
            )
        for row in rows:
            data = json.loads(row["payload"])
            if not isinstance(data, dict):
                continue
            act = data.get("act")
            if act in ("urgent", "crisis", "possible_urgent", "risk_check", "clarify_urgent"):
                key = "safety_pause"
            elif act == "unknown":
                key = "unresolved"
            elif act in (
                "unverified_record",
                "disputed",
                "discrepancy",
                "time_scope",
                "meal_scope",
                "allergy_review",
            ):
                key = "record_withheld"
            elif act == "approved_behavior":
                key = "reviewed_behavior"
            elif act in ("profile_offer", "journal_offer"):
                key = "memory_preview"
            elif data.get("sources"):
                key = "with_evidence"
            else:
                key = "other"
            counts[key] += 1
        return {**totals, "recent_decisions": counts, "memory_7d": recent_memory}

    def add_record(self, a, subject_id, spec):
        with self.store.tx() as c:
            self.store.guard(c, a, *ROLE)
            self.store._subject(c, a, subject_id, True)
            return records.insert(c, self.store, a, subject_id, spec)

    def seed(self, a, subject_id, *, days=1):
        fixture = json.loads((projection.ROOT / "week.json").read_text(encoding="utf-8"))
        bound(days, 1, len(fixture["dinners"]))
        now = datetime.fromtimestamp(self.store.clock(), TZ)
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        end = start + timedelta(days=days)
        catalog = [
            ("meal", "summary", 8, {"items": ["roti"]}),
            ("exercise", "clinic.plan", 3, fixture["exercise"]),
            ("allergy", "clinic.plan", 1, fixture["allergy"]),
            ("offer", "billing.offer", 2, fixture["offer"]),
            ("coaching", "coaching.plan", 1, fixture["coaching"]),
        ]
        with self.store.tx() as c:
            self.store.guard(c, a, *ROLE)
            self.store._subject(c, a, subject_id, True)
            # Seed once; never refresh expired evidence by moving its date silently.
            existing = c.one(
                "SELECT COUNT(*) AS n FROM dg_records WHERE tenant_id=? AND subject_id=?",
                (a.tenant_id, subject_id),
            )["n"]
            if existing:
                return {"created": 0, "status": "existing_records_unchanged"}
            for kind, source, rev, value in catalog:
                records.insert(
                    c,
                    self.store,
                    a,
                    subject_id,
                    {
                        "kind": kind,
                        "source": source,
                        "revision": rev,
                        "value": value,
                        "starts_at": start.timestamp(),
                        "ends_at": end.timestamp(),
                    },
                )
            for offset, items in enumerate(fixture["dinners"][:days]):
                day = start + timedelta(days=offset)
                records.insert(
                    c,
                    self.store,
                    a,
                    subject_id,
                    {
                        "kind": "meal",
                        "source": "clinic.plan",
                        "revision": 2 + offset,
                        "value": {"items": items},
                        "starts_at": day.timestamp(),
                        "ends_at": (day + timedelta(days=1)).timestamp(),
                    },
                )
        return {
            "created": len(catalog) + days,
            "status": "fictional_fixture_seeded",
            "valid_date": str(now.date()),
        }

    def _locked_session(self, c, a, sid):
        self.store.guard(c, a, *ROLE)
        s = self.store._session(c, a, sid)
        self.store._subject(c, a, s["subject_id"], True)
        return self.store._session(c, a, sid)

    def verify(self, a, session_id):
        with self.store.tx() as c:
            s = self._locked_session(c, a, session_id)
            if s["state"] != "open" or not self.store._allowed(c, a, s["subject_id"], "contact"):
                raise DomainError("session_not_eligible", 403)
            c.execute(
                """INSERT INTO dg_sessions(tenant_id,session_id,verified) VALUES(?,?,1)
              ON CONFLICT(tenant_id,session_id) DO UPDATE SET verified=1""",
                (a.tenant_id, session_id),
            )
            self.store.audit(c, a, "synthetic_identity_attestation", session_id)
            return {
                "verified": True,
                "method": "staff_attested_fictional_caller",
                "session_id": session_id,
            }

    def evidence(self, a, subject):
        with self.store.tx(False) as c:
            self.store.guard(c, a, *ROLE)
            self.store._subject(c, a, subject)
            out = []
            for kind in records.KINDS:
                _, ev, status = records.resolve(c, self.store, a.tenant_id, subject, kind)
                out.append({"kind": kind, "status": status, "evidence": ev})
            return {"subject_id": subject, "items": out}

    @staticmethod
    def _fragment(t):
        # Keep only a controlled category for one adjacent fragment. Never transcript content.
        return safety.fragment_category(t)

    def turn(
        self,
        a,
        session_id,
        event_id,
        expected_version,
        text,
        *,
        patient_cookie=None,
        suggestion=None,
        channel="chat",
        converse=False,
        ai_grant="",
    ):
        if channel not in ("chat", "voice"):
            raise DomainError("invalid_channel")
        if event_id.startswith("asr-"):
            channel = "voice"
        ident(event_id)
        bound(expected_version, 0, 2147483646)
        if not isinstance(text, str) or not 1 <= len(text.strip()) <= 2000:
            raise DomainError("invalid_utterance")
        t = normalize(text)
        fingerprint = checksum(encoded({"version": expected_version, "text": text}))
        # CPU inference never holds a database lock. Skip known risks and stop requests.
        match = None
        hint = None
        if (
            patient_cookie is not None
            and self.encoder is not None
            and not event_id.startswith("asr-")
            and not safety.contact_intent(text)
            and not safety.wrong_speaker(text)
            and not safety.recording_declined(text)
            and safety.screen(text)["level"] == "none"
            and not conversation_context.choice(text)
        ):
            if self.companion and converse:
                from .companion import LOOKUP
                from .semantic import Encoder

                opts = (
                    {"recall": True}
                    if isinstance(self.encoder, Encoder) and LOOKUP.search(text)
                    else {}
                )
                match = self.encoder.propose(text, **opts)
            else:
                match = self.encoder.propose(text)
            if getattr(self, "team", False) and (not match or match.tool != "support:risk"):
                hint = self.retrieval.suggest(self, text)
        proposal = None
        if patient_cookie and self.companion and converse and not event_id.startswith("asr-"):
            proposal = self.companion.propose(
                self,
                patient_cookie,
                session_id,
                expected_version,
                text,
                channel,
                match,
                **({"ai_grant": ai_grant} if getattr(self, "workers_ai", None) else {}),
            )
        with self.store.tx() as c:
            if patient_cookie is not None:
                bound_actor, login = patient._who(self.store, c, patient_cookie, True)
                if login["active_session"] != session_id or bound_actor != a:
                    raise DomainError("encounter_not_found", 404)
            s = self._locked_session(c, a, session_id)
            p = (a.tenant_id, s["subject_id"])
            e = (a.tenant_id, session_id)
            old = c.one(
                "SELECT seq,digest FROM ds_events WHERE tenant_id=? AND session_id=? AND event_id=?",
                (*e, event_id),
            )
            if old:
                if old["digest"] != fingerprint:
                    raise DomainError("idempotency_conflict", 409)
                return {
                    "receipt": {
                        "session_id": session_id,
                        "event_id": event_id,
                        "seq": old["seq"],
                        "replayed": True,
                    },
                    "closed": s["state"] != "open",
                    "stop_audio": True,
                    "decision": answer(
                        "already_processed",
                        "This event already has a receipt. Previous personal content is not replayed.",
                    ),
                }
            if event_id.startswith("asr-"):
                patient_provider.consume_auto(
                    self.store, c, a, session_id, event_id, expected_version, text
                )
            if not self.store._allowed(c, a, s["subject_id"], "contact"):
                raise DomainError("consent_required", 403)
            if s["state"] != "open":
                raise DomainError("session_closed", 409)
            if s["version"] != expected_version:
                raise DomainError("version_conflict", 409)
            c.execute(
                "INSERT INTO dg_sessions(tenant_id,session_id) VALUES(?,?) ON CONFLICT DO NOTHING",
                e,
            )
            meta = c.one(
                "SELECT verified,last_fragment,local_hold,review_optin,last_topic,language,activity_pause,travel_pause,coaching_offered,ai_optin FROM dg_sessions WHERE tenant_id=? AND session_id=?",
                e,
            )
            lang = language.preferred(t, meta["language"])
            remote = getattr(self, "workers_ai", None)
            if remote:
                if not ai_grant or ai_grant != meta["ai_optin"]:
                    proposal = None
                elif proposal and proposal[1].topic:
                    hint = proposal[1].topic
                    proposal = None
            # A one-shot language suggestion can only survive a second, transactional
            # verification of the same signed-in account, utterance, turn and grant.
            if suggestion is not None:
                if not patient_cookie or not dialogue_preflight.consume(
                    c,
                    self,
                    patient_cookie,
                    session_id,
                    event_id,
                    expected_version,
                    text,
                    suggestion.epoch,
                    suggestion.snapshot,
                    suggestion.provider,
                ):
                    suggestion = None
            prev = "opening"
            previous = {}
            if s["version"]:
                row = c.one(
                    "SELECT payload FROM ds_events WHERE tenant_id=? AND session_id=? AND seq=?",
                    (*e, s["version"]),
                )
                previous = json.loads(row["payload"]) if row else {}
                prev = previous.get("act", "")
            other_speaker = safety.wrong_speaker(text)
            is_hold = (
                meta["verified"] and not other_speaker and records.flagged(c, *p, "urgent")
            ) or bool(meta["local_hold"])
            risk = safety.screen(text, [meta["last_fragment"]] if meta["last_fragment"] else [])
            want = safety.contact_intent(text)
            follow = conversation_context.safety_followup(prev, text)
            if follow == "urgent" and not other_speaker and want not in {"end", "defer"}:
                risk = {"level": "urgent"}
            close = False
            if want == "opt_out" and meta["verified"] and not other_speaker:
                # A stop request revokes future contact, even when urgent guidance takes precedence.
                c.execute(
                    """UPDATE ds_consents SET allowed=0,updated_at=? WHERE tenant_id=? AND subject_id=? AND scope='contact'""",
                    (self.store.clock(), *p),
                )
                c.execute(
                    "UPDATE ds_sessions SET state='closed' WHERE tenant_id=? AND subject_id=?", p
                )
                self.store.on_withdrawal(c, a, s["subject_id"], "contact")
                self.store.audit(c, a, "contact_opt_out", s["subject_id"])
                close = True
            if risk["level"] in ("urgent", "crisis") or is_hold:
                level = risk["level"] if risk["level"] in ("urgent", "crisis") else "urgent"
                if meta["verified"] and not other_speaker and not is_hold:
                    records.flag(c, self.store, a, s["subject_id"], "urgent")
                c.execute(
                    "UPDATE dg_sessions SET local_hold=1 WHERE tenant_id=? AND session_id=?", e
                )
                close = (
                    close
                    or other_speaker
                    or safety.recording_declined(text)
                    or want in {"end", "defer", "opt_out"}
                )
                d = answer(
                    level,
                    safety.safety_reply(level, None, lang),
                    status="local_safety_guidance_only",
                    dispatch_confirmed=False,
                )
            elif want == "opt_out" and not other_speaker:
                close = True
                d = answer(
                    "opt_out" if meta["verified"] else "end_unverified",
                    "Your check-in preference is off."
                    if meta["verified"]
                    else "I will stop this conversation without changing anyone's profile.",
                )
            elif safety.wrong_speaker(text) or safety.recording_declined(text):
                close = True
                d = answer(
                    "privacy_stop", "I will stop here. No personal information will be shared."
                )
            elif want in ("end", "defer"):
                close = True
                d = answer("defer", "We can stop here. No callback has been scheduled.")
            elif follow == "not_current" and risk["level"] == "none":
                d = answer(
                    "clarified_past",
                    "Thanks for clarifying that it isn’t happening now. What would you like to talk about next?",
                )
            elif follow == "clarify" and risk["level"] == "none":
                d = answer(
                    "risk_check",
                    "Before we move on, is this happening right now, or were you describing a past or hypothetical situation?",
                )
            elif risk["level"] == "uncertain":
                d = answer(
                    "risk_check",
                    "I will pause the check-in. Is this happening now, or are you describing a past or hypothetical situation?",
                )
            elif suggestion and suggestion.intent == "urgent_possible":
                d = answer(*model_routing.render(suggestion), language_assist=suggestion.provider)
            elif (match and match.tool == "support:risk") or (
                proposal and proposal[1].action == "support:risk"
            ):
                if not match or match.tool != "support:risk":
                    from .semantic import Match

                    match = Match("support:risk", 0, 0)
                    risk_model = self.companion.model
                else:
                    risk_model = "local-e5"
                d = agent.reply(c, self.store, a, s["subject_id"], text, match, lang)
                d.update(tool=match.tool, language_assist=risk_model)
            else:
                d = self._routine(
                    c,
                    a,
                    s,
                    meta,
                    t,
                    text,
                    prev=prev,
                    suggestion=suggestion,
                    private=patient_cookie is not None,
                    match=match,
                    proposal=proposal,
                    previous=previous,
                    hint=hint,
                )
                if d["act"] == "farewell":
                    close = True
                if d["act"] == "possible_urgent":
                    # Model-origin uncertainty can pause suggestions; it cannot
                    # diagnose a patient or report that help was dispatched.
                    c.execute(
                        "UPDATE dg_sessions SET local_hold=1 WHERE tenant_id=? AND session_id=?", e
                    )
            d = language.localize(d, lang)
            if d["act"] not in {
                "unsupported_action",
                "urgent",
                "crisis",
                "possible_urgent",
                "risk_check",
                "clarify_urgent",
                "privacy_stop",
                "defer",
                "opt_out",
                "end_unverified",
            } and "wa" in language.intents(t):
                d["text"] += " " + (
                    "WhatsApp par kuch nahin bheja gaya."
                    if lang == "hinglish"
                    else "I can't send that on WhatsApp; nothing was sent."
                )
                d["secondary"] = ["unsupported_channel"]
            if meta["verified"]:
                possible = language.intents(t, meta["last_topic"]) & language.TOPICS
                topic = (
                    next(iter(possible))
                    if len(possible) == 1
                    else (meta["last_topic"] if not possible else "")
                )
                c.execute(
                    "UPDATE dg_sessions SET last_topic=?,language=? WHERE tenant_id=? AND session_id=?",
                    (topic, lang, *e),
                )
            seq = s["version"] + 1
            if self.companion:
                if d["act"] == "conversation" and proposal and not close:
                    self.companion.remember(session_id, seq, proposal[0], channel, text, d["text"])
                    self.companion.count("conversation")
                else:
                    self.companion.clear(session_id)
                    if d.get("tool"):
                        self.companion.count("tool")
                    if d["act"] in (
                        "urgent",
                        "crisis",
                        "risk_check",
                        "clarify_urgent",
                        "unknown",
                        "human_review",
                    ):
                        self.companion.count(d["act"])
            if patient_cookie and d.get("proposal"):
                c.execute(
                    """INSERT INTO dp_proposals VALUES(?,?,?,?,?,?,0)
                    ON CONFLICT(tenant_id,session_id) DO UPDATE SET event_id=excluded.event_id,
                    digest=excluded.digest,expires_at=excluded.expires_at,saved=0""",
                    (
                        *p,
                        session_id,
                        event_id,
                        checksum(encoded(d["proposal"])),
                        self.store.clock() + 300,
                    ),
                )
                # The random concurrency marker is server-only. The confirmation
                # reconstructs it and compares the full digest in the transaction.
                d["proposal"].pop("base_version", None)
            # Evidence pointers/receipt metadata only, not words, audio, personal answers or excerpts.
            if patient_cookie:
                memory.observe(c, self.store, a.tenant_id, channel, d)
            stored = encoded(
                {
                    "act": d["act"],
                    "channel": channel,
                    "sources": [
                        {"source": x["source"], "revision": x["revision"]} for x in d["evidence"]
                    ],
                    "external_action": False,
                    **({"tool": d["tool"]} if "tool" in d else {}),
                    **({"release": d["release"], "epoch": d["epoch"]} if "release" in d else {}),
                }
            )
            c.execute(
                "INSERT INTO ds_events VALUES(?,?,?,?,?,?,?,?)",
                (*e, event_id, seq, "turn", stored, fingerprint, self.store.clock()),
            )
            if meta["verified"] and not other_speaker and not personal.is_private(p):
                review.record_observed(
                    c,
                    self.store,
                    a,
                    s["subject_id"],
                    session_id,
                    event_id,
                    d,
                    text,
                    bool(meta["review_optin"]),
                )
            c.execute(
                "UPDATE ds_sessions SET version=?,state=? WHERE tenant_id=? AND session_id=?",
                (seq, "closed" if close else "open", *e),
            )
            c.execute(
                "UPDATE dg_sessions SET last_fragment=? WHERE tenant_id=? AND session_id=?",
                (self._fragment(t) if not close else "", *e),
            )
            if not getattr(self, "cloud", False):
                self.store._enqueue(
                    c,
                    a,
                    "session.event",
                    checksum(session_id + "|" + event_id),
                    {"session_id": session_id, "event_id": event_id, "seq": seq},
                )
            self.store.audit(c, a, "synthetic_turn", session_id)
            must_sign_in = bool(other_speaker and patient_cookie)
            if must_sign_in:
                c.execute(
                    "UPDATE dp_logins SET revoked=1,active_session=NULL WHERE cookie_hash=?",
                    (login["cookie_hash"],),
                )
                self.store.audit(c, a, "patient_login_closed_for_privacy", session_id)
            return {
                "receipt": {
                    "session_id": session_id,
                    "event_id": event_id,
                    "seq": seq,
                    "replayed": False,
                },
                "decision": d,
                **(
                    {"ai_unavailable": True} if remote and ai_grant and remote.unavailable() else {}
                ),
                "reauth_required": must_sign_in,
                "closed": close,
                "stop_audio": bool(
                    close and (want or other_speaker or safety.recording_declined(text))
                ),
            }

    def _routine(
        self,
        c,
        a,
        s,
        meta,
        t,
        text,
        *,
        prev="",
        suggestion=None,
        private=False,
        match=None,
        proposal=None,
        previous=None,
        hint=None,
    ):
        # An ellipsis can only revisit the immediately preceding public response;
        # an old meal/price must not be resurrected after another topic or dispute.
        prior = prev if language.FOLLOW.fullmatch(t) else meta["last_topic"]
        flags = language.intents(t, prior)
        pending = agent.pending(prev) if private else None
        if pending and conversation_context.choice(text) == "no":
            return answer("clarify", "Okay, I didn’t open it. What did you want to check?")
        if pending in {"meal", "price"} and conversation_context.choice(text) == "yes":
            flags.add(pending)
        if (
            prev in {"confirm_meal_lookup", "confirm_price_lookup"}
            and conversation_context.choice(text) == "yes"
        ):
            flags.add("meal" if prev == "confirm_meal_lookup" else "price")
        if (
            prev in {"confirm_meal_lookup", "confirm_price_lookup"}
            and conversation_context.choice(text) == "no"
        ):
            return answer("clarify", "Okay. What did you want to ask instead?")
        identity = answer(
            "identity", "I’m Disha, an AI health coach. I’m not a doctor or a human caller."
        )
        channel = answer(
            "unsupported_action",
            "I cannot send WhatsApp messages. Nothing was sent. I can offer to read a verified record aloud here after the identity check.",
        )
        if not meta["verified"]:
            if "id" in flags:
                return identity
            if "wa" in flags:
                return channel
            return answer(
                "verify_required",
                "Before I discuss anything personal, please complete the fictional identity check.",
            )
        sub = s["subject_id"]
        p = (a.tenant_id, sub)
        if language.DISALLOW_OTHERS.search(t):
            return answer(
                "detail_scope", "I can only check your own verified record, not another person's."
            )

        def has(flag):
            return records.flagged(c, *p, flag)

        def setflag(name):
            records.flag(c, self.store, a, sub, name)

        def mark_offered():
            c.execute(
                "UPDATE dg_sessions SET coaching_offered=1 WHERE tenant_id=? AND session_id=?",
                (a.tenant_id, s["session_id"]),
            )

        lang = language.preferred(t, meta["language"])
        request = followups.intent(text)
        activity = (
            language.personal_activity_concern(t)
            or language.activity_order(t)
            or language.RESTRICT_ACTIVITY.search(t)
        )
        disputed = "dispute" in flags or language.plan_disputed(t, meta["last_topic"])
        travel = followups.TRAVEL.search(t)
        # Process constraints independently of spoken answer priority. An identity
        # question or delivery request cannot swallow a correction or restriction.
        if travel:
            c.execute(
                "UPDATE dg_sessions SET travel_pause=1 WHERE tenant_id=? AND session_id=?",
                (a.tenant_id, s["session_id"]),
            )
        if disputed:
            setflag("meal_dispute")
        if activity:
            c.execute(
                "UPDATE dg_sessions SET activity_pause=1 WHERE tenant_id=? AND session_id=?",
                (a.tenant_id, s["session_id"]),
            )
            if self.store._allowed(c, a, sub, "memory"):
                setflag("activity_caution")
        if "allergy" in flags:
            c.execute(
                "UPDATE dg_sessions SET food_pause=1 WHERE tenant_id=? AND session_id=?",
                (a.tenant_id, s["session_id"]),
            )
            if self.store._allowed(c, a, sub, "memory"):
                setflag("reported_allergy")
            return answer(
                "allergy_review",
                "Thanks for telling me. I’ll pause food suggestions. This doesn’t change your care plan.",
            )
        if activity:
            return answer(
                "exercise_restricted",
                "Thanks for telling me about that limitation. I will pause workout suggestions instead of repeating a routine that may not suit you.",
            )
        if disputed:
            if personal.is_private(p):
                return answer(
                    "discrepancy",
                    "I’ve paused this plan. Check the original and correct the copy on Today. No one has been contacted.",
                    language=lang,
                )
            return answer(
                "discrepancy",
                "I’ve marked the meal plan for review. I won’t repeat it as current or change the source plan.",
            )
        if "human" in flags or "review" in flags or conversation_context.HUMAN_CONTACT.search(t):
            return answer(
                "human_unavailable",
                "I cannot connect or book a clinician from this system. No one has been contacted.",
            )
        if "id" in flags:
            return identity
        if "wa" in flags and not (flags & {"meal", "price"} and language.DUAL_CHANNEL.search(t)):
            return channel
        if re.search(
            r"\b(?:refund|charged (?:me )?twice|cancel my (?:subscription|membership))\b", t
        ):
            return answer(
                "billing_review",
                "I cannot refund a charge or cancel a subscription here. I have not changed the account or charged you.",
            )
        if "scope" in flags:
            return answer(
                "human_review",
                "I cannot interpret results, advise on medication or change treatment. Please ask your care team. No referral was sent.",
            )
        if (
            "refuse" in flags
            or (prev == "coaching_offer" and conversation_context.choice(text) == "no")
            or any(
                x in t
                for x in (
                    "not interested",
                    "no suggestions",
                    "do not suggest",
                    "don't want suggestions",
                )
            )
        ):
            setflag("declined_coaching")
            return answer("declined", "Understood. I will not offer that coaching topic again.")
        if prev == "coaching_offer" and conversation_context.choice(text) == "yes":
            return answer(
                "question_prompt",
                "One question to take to your care team is “What would be appropriate for my symptoms and my plan?” Nothing was sent.",
            )
        if prev == "budget_support" and not flags and not request[0]:
            return answer(
                "question_prompt",
                "You could ask your care team “Can we replace that item with a lower-cost option that fits my plan?” I haven’t sent anything.",
            )
        if prev in {"profile_offer", "journal_offer"} and conversation_context.choice(text):
            return answer(
                "acknowledge",
                "No change was made. To save it, share the note again and use the confirmation button.",
            )
        if pending and conversation_context.choice(text) == "yes" and agent.READS[pending][2]:
            return followups.respond(
                c, self.store, a, sub, text, agent.READS[pending][2], lang == "hinglish"
            )
        if (
            request[0]
            and (private or request[0] in {"language", "budget", "distress"})
            and not flags.intersection({"mango", "bloat"})
        ):
            return followups.respond(c, self.store, a, sub, text, request, lang == "hinglish")
        if (
            private
            and getattr(self, "team", False)
            and a.tenant_id == personal.CLINIC
            and not flags
            and not travel
        ):
            from . import library
            from .companion import PROTECTED

            # Never let a rule override clinical boundaries. A general definition
            # may use a reviewed article verbatim. Personal advice remains blocked.
            guided = library.respond(
                c,
                self.store,
                text,
                lang,
                previous or {},
                conversation_context.choice(text),
                hint,
                education_only=bool(
                    PROTECTED.search(text)
                    or (proposal and proposal[1].action == "support:clinical")
                ),
            )
            if guided:
                return guided
        if private and proposal and proposal[1].action == "support:clinical":
            clinical = self.companion.resolve(
                c, self.store, a, sub, s["session_id"], proposal, text, lang, match
            )
            if clinical:
                return clinical
        if (
            travel
            or ("meal" in flags and (meta["travel_pause"] or language.NONCURRENT.search(t)))
            or ("price" in flags and language.BILLING_UNIT.search(t))
        ):
            return answer(
                "time_scope",
                "I cannot verify the requested date, location or billing terms. I won’t substitute a different record.",
            )
        if (
            private
            and self.companion
            and not flags.intersection({"meal", "price", "gym", "bloat", "mango"})
        ):
            # An explicit logging request may include a meal as a time reference.
            # Never execute a read from a tool inference, ask first.
            from .companion import SAVE_REQUEST

            if match and (
                (match.tool == "read:food" and "pref" in flags)
                or (match.tool.startswith("note:") and SAVE_REQUEST.search(text))
            ):
                result = agent.reply(c, self.store, a, sub, text, match, lang)
                if result:
                    return {**result, "tool": match.tool, "language_assist": "local-e5"}
            if proposal and proposal[1].action.startswith(("note:", "profile:", "read:food")):
                result = self.companion.resolve(
                    c, self.store, a, sub, s["session_id"], proposal, text, lang, match
                )
                if result:
                    return result
        if followups.SCOPE.search(t):
            return answer(
                "meal_scope",
                "I can only look up today’s verified dinner. I don’t have a verified record for that meal.",
            )
        if len(flags & {"meal", "price", "gym", "bloat", "mango"}) > 1:
            return answer(
                "clarify", "There are two different topics. Which one should we check first?"
            )
        kind = next(
            (
                k
                for f, k in (
                    ("price", "offer"),
                    ("meal", "meal"),
                    ("gym", "exercise"),
                    ("mango", "allergy"),
                    ("bloat", "coaching"),
                )
                if f in flags
            ),
            None,
        )
        if kind:
            if personal.is_private(p) and kind == "meal":
                plan = personal.read(c, self.store, a, sub)
                if plan["status"] != "current":
                    return answer(
                        "unverified_record",
                        plan["text"],
                        record_status=plan["status"],
                        language=lang,
                    )
                return answer(
                    "meal",
                    "Your saved dinner is on screen. I can’t verify its suitability.",
                    plan["evidence"],
                    self_report={"label": "Personal copy", "value": plan["text"]},
                    language=lang,
                )
            if personal.is_private(p):
                return answer(
                    "unverified_record",
                    "There’s no verified source for that in your personal workspace.",
                    record_status="missing",
                )
            gate = records.meal_gate(c, self.store, a, sub) if kind == "meal" else None
            if gate == "food_caution":
                return answer(
                    "allergy_review",
                    "There is a food concern. I won't repeat a meal as suitable until it is reviewed.",
                )
            if gate == "unsupported_local_date":
                return answer(
                    "unverified_record",
                    "I cannot verify a meal for your current local date and time zone.",
                    record_status="timezone",
                )
            if gate == "disputed":
                return answer(
                    "disputed", "The meal plan is under review; I cannot verify today's dinner."
                )
            if kind == "coaching" and (
                has("declined_coaching")
                or meta["coaching_offered"]
                or coaching.NEGATED.search(t)
                or coaching.OTHER.search(t)
            ):
                return answer("listen", "I hear you. I will leave coaching suggestions aside.")
            if kind == "allergy" and records.meal_gate(c, self.store, a, sub) == "food_caution":
                return answer(
                    "allergy_review",
                    "There is an unresolved food concern. I cannot confirm that mango suits you.",
                )
            value, ev, reason = records.resolve(c, self.store, *p, kind)
            if not value:
                return answer(
                    "unverified_record",
                    "I cannot verify a current, consistent record for this. I will not guess.",
                    record_status=reason,
                )
            if kind == "meal":
                day = datetime.fromtimestamp(self.store.clock(), TZ).date()
                if any(datetime.fromtimestamp(x["valid_from"], TZ).date() != day for x in ev):
                    return answer(
                        "unverified_record",
                        "I cannot verify a dinner plan for today's local date.",
                        record_status="different_local_day",
                    )
                return answer(
                    "meal",
                    "Your fictional plan for "
                    + str(day)
                    + " lists "
                    + " and ".join(value["items"])
                    + " for dinner.",
                    ev,
                )
            if kind == "offer":
                paise = value["minor_units"]
                amount = f"{paise // 100}.{paise % 100:02d}"
                return answer(
                    "price",
                    f"Your current synthetic offer is INR {amount} per {value['period']}. No charge was made.",
                    ev,
                )
            if kind == "exercise":
                profile = (
                    c.one(
                        "SELECT profile_json FROM dp_self_profile WHERE tenant_id=? AND subject_id=?",
                        p,
                    )
                    if self.store._allowed(c, a, sub, "memory")
                    else None
                )
                limitation = (
                    json.loads(profile["profile_json"]).get("activity_constraint", "").strip()
                    if profile
                    else ""
                )
                if limitation or meta["activity_pause"] or has("activity_caution"):
                    return answer(
                        "exercise_restricted",
                        "You reported an activity constraint. I will not assume that a listed exercise is suitable for you or recommend it.",
                    )
                if value["status"] not in {"listed", "gym_listed"}:
                    return answer(
                        "exercise_restricted",
                        "Thanks for sharing the update. The current plan calls for review before exercise; I won't recommend a workout.",
                        ev,
                    )
                if language.SEEK_CLEARANCE.search(t):
                    return answer(
                        "exercise_restricted",
                        "A routine being listed is not clearance to start or resume exercise. Please check that question with your care team; I will not recommend it.",
                        ev,
                    )
                if value["status"] == "gym_listed" and re.search(r"\bgym\b|जिम", t):
                    return answer(
                        "exercise_ack",
                        "Thanks for the update. Your current plan includes gym workouts. I won’t switch you to a home routine.",
                        ev,
                        gym_listed=True,
                    )
                return answer(
                    "exercise_ack",
                    "Thanks for sharing your progress. Your current synthetic plan lists exercise. I won't change your routine.",
                    ev,
                )
            example = coaching.example(
                c, self.store, a, sub, "mango" if kind == "allergy" else "bloat", t, lang
            )
            if example:
                if kind == "coaching":
                    mark_offered()
                return example
            if kind == "allergy":
                return answer(
                    "mango_check",
                    "The record lists a mango concern; I will not recommend it."
                    if value["mango"] == "reported"
                    else "The record does not confirm whether mango is suitable for you. I will not guess.",
                    ev,
                )
            if value["topic"] == "offer_to_discuss":
                mark_offered()
                return answer(
                    "coaching_offer",
                    "That sounds uncomfortable. Would you like to discuss this with your care team, or leave the topic here?",
                    ev,
                )
            return answer("listen", "I hear you. We can pause here.", ev)
        if "pref" in flags:
            return answer(
                "acknowledge",
                "I hear that preference. I will not treat it as a prescription or change the approved plan.",
            )
        if "pace" in flags:
            return answer("repeat", "I can slow down. Which part would you like repeated?")
        cards = json.loads(studio._head(c, a.tenant_id)["cards"])
        card = match_card(cards, text, lang)
        if card and card.get("template_id") in TEMPLATES:
            return answer(
                "approved_behavior", TEMPLATES[card["template_id"]], behavior_id=card["id"]
            )
        product = helpdesk.answer_help(text)
        if product:
            return product
        response = dialogue.reply(text, dialogue.context_after(prev))
        if (
            private
            and proposal
            and (
                not response
                or response["act"]
                in {
                    "social_reply",
                    "welfare_positive",
                    "welfare_negative",
                    "greeting",
                    "topic_change",
                    "clarify",
                }
            )
        ):
            result = self.companion.resolve(
                c, self.store, a, sub, s["session_id"], proposal, text, lang, match
            )
            if result:
                return result
        if response:
            # Lookup requests never read cached text. Re-enter the current
            # authorization, date/hold, conflict and source checks.
            if response["lookup"] in {"meal", "price"}:
                phrase = (
                    "what is for dinner"
                    if response["lookup"] == "meal"
                    else "what is my subscription price"
                )
                return self._routine(c, a, s, meta, phrase, phrase)
            return answer(response["act"], response["text"])
        if private and match:
            result = agent.reply(c, self.store, a, sub, text, match, lang)
            if result:
                return {**result, "tool": match.tool, "language_assist": "local-e5"}
        if suggestion is not None:
            choice = model_routing.render(suggestion)
            if choice:
                return answer(choice[0], choice[1], language_assist=suggestion.provider)
        return answer("unknown", "I’m not sure I understood. What would you like help with?")
