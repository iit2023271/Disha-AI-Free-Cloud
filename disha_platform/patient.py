"""Private synthetic patient boundary. A patient cookie is never a staff API token.

Account codes are generated locally, not names or health answers. Cookie and access
secrets have high entropy; only their stable hashes are retained. A user cannot submit
a tenant/subject identifier or choose another caller's encounter. This is a private
demo identity mechanism; replace with audited patient identity before a clinical pilot.
"""

from __future__ import annotations
import os, secrets
from datetime import datetime, timezone
from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from starlette.concurrency import run_in_threadpool
from . import dialogue_preflight
from .storage import Actor, DomainError
from .storage.core import checksum, uid
from disha import safety

COOKIE = "disha_personal_session" if os.getenv("DISHA_PERSONAL") == "1" else "disha_patient_session"
DDL = (
    """CREATE TABLE IF NOT EXISTS dp_accounts (
 login_hash TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, subject_id TEXT NOT NULL, actor_id TEXT NOT NULL,
 proxy_digest TEXT NOT NULL, expires_at DOUBLE PRECISION NOT NULL,
 FOREIGN KEY(tenant_id,subject_id) REFERENCES ds_subjects(tenant_id,subject_id),
 FOREIGN KEY(proxy_digest) REFERENCES ds_credentials(digest))""",
    """CREATE TABLE IF NOT EXISTS dp_logins (
 cookie_hash TEXT PRIMARY KEY, account_hash TEXT NOT NULL REFERENCES dp_accounts(login_hash),
 expires_at DOUBLE PRECISION NOT NULL, revoked INTEGER NOT NULL DEFAULT 0,
 active_session TEXT, created_at DOUBLE PRECISION NOT NULL)""",
    """CREATE INDEX IF NOT EXISTS dp_login_expiry ON dp_logins(expires_at)""",
)


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Login(Input):
    access_code: str = Field(min_length=12, max_length=96)


class Start(Input):
    consent: StrictBool
    allow_review_excerpt: StrictBool = False
    allow_workers_ai: StrictBool = False


class Turn(Input):
    ai_grant: str = Field(default="", pattern=r"^(?:[a-f0-9]{32})?$")
    converse: StrictBool = False
    channel: str = Field(default="chat", pattern="^(chat|voice)$")
    session_id: str = Field(min_length=1, max_length=96)
    event_id: str = Field(min_length=1, max_length=96)
    expected_version: int = Field(ge=0, lt=2**31 - 1)
    text: str = Field(min_length=1, max_length=2000)
    dialogue_assist: StrictBool = False
    dialogue_epoch: int | None = Field(default=None, ge=1, le=2147483647)


class DialoguePermission(Input):
    session_id: str = Field(min_length=1, max_length=96)
    allowed: StrictBool
    provider: str | None = Field(default=None, max_length=30)


class End(Input):
    session_id: str = Field(min_length=1, max_length=96)


class Empty(Input):
    pass


class Preferences(Input):
    scope: str
    allowed: StrictBool


def initialize(store):
    with store.tx() as c:
        if store.pg:
            c.execute("SELECT pg_advisory_xact_lock(537822147)")
        for q in DDL:
            c.execute(q)


def provision(store, a, subject, ttl=7 * 86400):
    if not 60 <= ttl <= 2592000:
        raise ValueError("Invalid fixture lifetime")
    secret = "dpc_" + secrets.token_urlsafe(32)
    proxy = checksum(secrets.token_urlsafe(48))
    # No staff bearer secret is ever materialized for this principal; only the internal
    # domain credential digest exists. Per-account random actor prevents cross-patient sessions.
    actor_id = "p-" + uid()
    with store.tx() as c:
        store.guard(c, a, "admin")
        store._subject(c, a, subject, True)
        c.execute("INSERT INTO ds_actors VALUES(?,?,?)", (a.tenant_id, actor_id, "clinician"))
        c.execute(
            "INSERT INTO ds_credentials VALUES(?,?,?,?,0)",
            (proxy, a.tenant_id, actor_id, store.clock() + ttl),
        )
        c.execute(
            "INSERT INTO dp_accounts VALUES(?,?,?,?,?,?)",
            (checksum(secret), a.tenant_id, subject, actor_id, proxy, store.clock() + ttl),
        )
        store.audit(c, a, "fictional_patient_invitation_created", subject)
    return secret


def login(store, code):
    if not code.startswith("dpc_") or len(code) != 47:
        raise DomainError("invalid_patient_code", 401)
    key = checksum(code)
    cookie = "dpt_" + secrets.token_urlsafe(32)
    with store.tx() as c:
        row = c.one("SELECT expires_at FROM dp_accounts WHERE login_hash=?", (key,))
        if not row or row["expires_at"] <= store.clock():
            raise DomainError("invalid_patient_code", 401)
        c.execute(
            "INSERT INTO dp_logins VALUES(?,?,?,0,NULL,?)",
            (checksum(cookie), key, min(row["expires_at"], store.clock() + 3600), store.clock()),
        )
    return cookie


def _who(store, c, cookie, lock=False):
    if not cookie or len(cookie) != 47 or not cookie.startswith("dpt_"):
        raise DomainError("patient_sign_in_required", 401)
    row = c.one(
        """SELECT l.cookie_hash,l.active_session,a.tenant_id,a.subject_id,a.actor_id,a.proxy_digest
        FROM dp_logins l JOIN dp_accounts a ON a.login_hash=l.account_hash WHERE l.cookie_hash=?
        AND l.revoked=0 AND l.expires_at>? AND a.expires_at>?"""
        + (" FOR UPDATE OF l" if lock and store.pg else ""),
        (checksum(cookie), store.clock(), store.clock()),
    )
    if not row:
        raise DomainError("patient_sign_in_required", 401)
    actor = Actor(row["tenant_id"], row["actor_id"], "clinician", credential=row["proxy_digest"])
    store.guard(c, actor, "clinician")
    return actor, row


def identity(svc, cookie):
    from . import patient_provider

    with svc.store.tx(False) as c:
        a, r = _who(svc.store, c, cookie)
        subject = svc.store._subject(c, a, r["subject_id"])
        from .personal import is_private

        return {
            "local_understanding": svc.encoder is not None,
            "live": bool(svc.companion),
            "workers_ai": bool(getattr(svc, "workers_ai", None)),
            "cloud": bool(getattr(svc, "cloud", False)),
            "display_name": subject["display_name"],
            "subject_id": subject["subject_id"],
            "locale": "en-IN",
            "synthetic": not is_private((a.tenant_id, r["subject_id"])),
            "team": bool(getattr(svc, "team", False)),
            "codemix": bool(getattr(svc, "cloud", False) and patient_provider.available()),
            "view_id": checksum("view:" + cookie),
        }


def safety_preview(text, fragment=""):
    """Prompt for immediate attention without treating an ASR draft as a verified report."""
    result = safety.screen(text, [fragment] if fragment else [])
    if result["level"] == "none":
        return {}
    return {
        "warning": "The draft may describe an urgent situation. If anyone is in immediate danger, call local emergency services now. Disha cannot call for you."
    }


def start(svc, cookie, consent, review_consent=False, allow_workers_ai=False):
    if not consent:
        raise DomainError("checkin_consent_required", 403)
    store = svc.store
    with store.tx() as c:
        a, r = _who(store, c, cookie, True)
        sub = r["subject_id"]
        from .personal import is_private

        if is_private((a.tenant_id, sub)):
            review_consent = False
        store._subject(c, a, sub, True)
        contact = c.one(
            "SELECT allowed FROM ds_consents WHERE tenant_id=? AND subject_id=? AND scope='contact'",
            (a.tenant_id, sub),
        )
        if contact and not contact["allowed"]:
            raise DomainError("contact_preference_off", 403)
        if not contact:
            c.execute(
                "INSERT INTO ds_consents VALUES(?,?,'contact',1,?)",
                (a.tenant_id, sub, store.clock()),
            )
            store.audit(c, a, "patient_checkin_accepted", sub)
        c.execute(
            """INSERT INTO ds_consents VALUES(?,?,'review',?,?) ON CONFLICT(tenant_id,subject_id,scope)
          DO UPDATE SET allowed=excluded.allowed,updated_at=excluded.updated_at""",
            (a.tenant_id, sub, int(review_consent), store.clock()),
        )
        if not review_consent:
            store.on_withdrawal(c, a, sub, "review")
        ss = r["active_session"]
        found = store._session(c, a, ss) if ss else None
        if not found or found["state"] != "open":
            ss = "visit-" + uid()
            c.execute(
                "INSERT INTO ds_sessions VALUES(?,?,?,?,0,'open',?)",
                (a.tenant_id, ss, sub, a.actor_id, store.clock()),
            )
            c.execute(
                "INSERT INTO dg_sessions(tenant_id,session_id,verified) VALUES(?,?,1)",
                (a.tenant_id, ss),
            )
            c.execute(
                "UPDATE dp_logins SET active_session=? WHERE cookie_hash=?", (ss, r["cookie_hash"])
            )
            store.audit(c, a, "patient_checkin_opened", ss)
            v = 0
        else:
            v = found["version"]
        remote = bool(getattr(svc, "workers_ai", None))
        grant = uid() if remote and allow_workers_ai else ""
        c.execute(
            "UPDATE dg_sessions SET review_optin=?,ai_optin=? WHERE tenant_id=? AND session_id=?",
            (int(review_consent), grant, a.tenant_id, ss),
        )
        if remote:
            svc.companion.clear(ss)
            store.audit(c, a, "workers_ai_allowed" if grant else "workers_ai_off", ss)
        from .followups import opening

        return {
            "session_id": ss,
            **({"ai_grant": grant} if grant else {}),
            "version": v,
            "greeting": opening(c, store, a, sub),
            "synthetic": not is_private((a.tenant_id, sub)),
        }


def bound_actor(svc, cookie, sid):
    with svc.store.tx(False) as c:
        a, r = _who(svc.store, c, cookie)
        if r["active_session"] != sid:
            raise DomainError("encounter_not_found", 404)
        return a


def end(svc, cookie, sid, logout=False):
    store = svc.store
    with store.tx() as c:
        a, r = _who(store, c, cookie, True)
        if sid and r["active_session"] != sid:
            raise DomainError("encounter_not_found", 404)
        active = r["active_session"]
        if active:
            store._subject(c, a, r["subject_id"], True)
            c.execute(
                "UPDATE ds_sessions SET state='closed' WHERE tenant_id=? AND session_id=? AND owner_id=?",
                (a.tenant_id, active, a.actor_id),
            )
            store.audit(c, a, "patient_checkin_ended", active)
        c.execute(
            "UPDATE dp_logins SET active_session=NULL,revoked=? WHERE cookie_hash=?",
            (int(logout), r["cookie_hash"]),
        )
    if svc.companion and active:
        svc.companion.clear(active)
    return {"ended": True}


def clear_subject_context(svc, cookie):
    # An account privacy change should never disrupt a different member's conversation.
    with svc.store.tx(False) as c:
        a, r = _who(svc.store, c, cookie)
        sessions = c.all(
            "SELECT active_session AS session_id FROM dp_logins l JOIN dp_accounts p ON l.account_hash=p.login_hash WHERE p.tenant_id=? AND p.subject_id=? AND l.active_session IS NOT NULL AND l.revoked=0 AND l.expires_at>?",
            (a.tenant_id, r["subject_id"], svc.store.clock()),
        )
    for session in sessions:
        svc.companion.clear(session["session_id"])


def build_router(svc):
    router = APIRouter(prefix="/api/patient", tags=["Private fictional patient"])

    def tok(req):
        return req.cookies.get(COOKIE)

    @router.post("/login")
    def signin(req: Request, body: Login, response: Response):
        if getattr(svc, "team", False):
            raise DomainError("passkey_required", 403)
        old = tok(req)
        if getattr(svc, "cloud", False):
            from .cloud import sign_in

            cookie = sign_in(svc, body.access_code)
        else:
            cookie = login(svc.store, body.access_code)
        if old:
            try:
                end(svc, old, None, logout=True)
            except DomainError:
                pass
        secure = (
            req.url.scheme == "https"
            or os.getenv("DISHA_PATIENT_COOKIE_SECURE", "").lower() == "true"
        )
        response.set_cookie(
            COOKIE,
            cookie,
            max_age=3600,
            httponly=True,
            secure=secure,
            samesite="strict",
            path="/api/patient",
        )
        return {"signed_in": True, "expires_in_seconds": 3600}

    @router.get("/me")
    def me(req: Request):
        return identity(svc, tok(req))

    @router.post("/start")
    def begin(req: Request, body: Start):
        return start(svc, tok(req), body.consent, body.allow_review_excerpt, body.allow_workers_ai)

    @router.get("/dialogue-capabilities")
    def dialogue_caps(req: Request):
        identity(svc, tok(req))
        return svc.model_router.caps()

    @router.post("/local-model-check")
    async def local_check(req: Request, body: Empty):
        await run_in_threadpool(identity, svc, tok(req))
        if svc.model_router.caps()["provider"] != "local-medgemma":
            raise DomainError("local_model_not_enabled", 409)
        result = await svc.model_router.smoke()
        await run_in_threadpool(identity, svc, tok(req))
        return result

    @router.post("/dialogue-consent")
    def permission(req: Request, body: DialoguePermission):
        current = svc.model_router.caps()
        if body.allowed and (not current["enabled"] or body.provider != current["provider"]):
            raise DomainError("model_configuration_changed", 409)
        return dialogue_preflight.set_grant(
            svc, tok(req), body.session_id, body.allowed, body.provider
        )

    @router.post("/turn")
    async def turn(req: Request, body: Turn, response: Response):
        cookie = tok(req)
        sid = body.session_id
        a = await run_in_threadpool(bound_actor, svc, cookie, sid)
        suggestion = None
        if body.dialogue_assist and body.dialogue_epoch:
            suggestion = await svc.model_router.suggest(
                svc,
                cookie,
                sid,
                body.event_id,
                body.expected_version,
                body.text,
                body.dialogue_epoch,
            )
        result = await run_in_threadpool(
            svc.turn,
            a,
            sid,
            body.event_id,
            body.expected_version,
            body.text,
            patient_cookie=cookie,
            suggestion=suggestion,
            channel=body.channel,
            converse=body.converse,
            ai_grant=body.ai_grant,
        )
        if result.get("reauth_required"):
            response.delete_cookie(COOKIE, path="/api/patient")
        return result

    @router.post("/end")
    def stop(req: Request, body: End):
        return end(svc, tok(req), body.session_id)

    @router.post("/logout")
    def logout(req: Request, response: Response):
        if tok(req):
            try:
                end(svc, tok(req), None, logout=True)
            except DomainError:
                pass
        response.delete_cookie(COOKIE, path="/api/patient")
        return {"signed_out": True}

    @router.post("/preferences")
    def pref(req: Request, body: Preferences):
        # Start does not implicitly reverse opted-out contacts. An explicit user preference can.
        if body.scope not in {"contact", "memory", "review", "voice"}:
            raise DomainError("invalid_consent")
        with svc.store.tx(False) as c:
            a, r = _who(svc.store, c, tok(req))
        result = svc.store.set_consent(a, r["subject_id"], body.scope, body.allowed)
        if not body.allowed and svc.companion:
            clear_subject_context(svc, tok(req))
        return result

    @router.get("/quality")
    def quality(req: Request):
        from . import memory, personal

        with svc.store.tx(False) as c:
            a, r = _who(svc.store, c, tok(req))
            if (a.tenant_id, r["subject_id"]) != personal.OWNER:
                raise DomainError("personal_only", 403)
            return {
                "memory_7d": memory.summary(c, svc.store, a.tenant_id),
                "since_restart": svc.companion.metrics() if svc.companion else {},
            }

    @router.post("/live/speech")
    async def live_speech(req: Request):
        from .live_speech import eligible

        if not svc.companion or not svc.companion.asr:
            raise DomainError("speech_unavailable", 503)
        if req.headers.get("content-type", "").split(";")[0].lower() != "audio/wav":
            raise DomainError("wav_required", 415)
        cookie = tok(req)
        args = (svc, cookie, req.headers.get("x-disha-session"), req.headers.get("x-disha-version"))
        before = await run_in_threadpool(eligible, *args)
        data = await req.body()
        if getattr(svc, "workers_ai", None):
            if not before[3] or req.headers.get("x-disha-clip-consent") != "cf-" + before[3]:
                raise DomainError("external_audio_not_authorized", 403)
            if req.headers.get("x-disha-language") == "codemix":
                raise DomainError("invalid_language", 422)
        if req.headers.get("x-disha-language") == "codemix":
            from . import patient_provider as provider
            from .patient_speech import _pcm, SpeechProblem

            if (
                not getattr(svc, "cloud", False)
                or not provider.available()
                or req.headers.get("x-disha-clip-consent") != "sarvam-one-clip"
            ):
                raise DomainError("external_audio_not_authorized", 403)
            try:
                _pcm(data)
            except SpeechProblem as exc:
                raise DomainError(exc.code, exc.status) from None
            sid = before[0]
            grant = await run_in_threadpool(provider.choose, svc, cookie, sid, True)
            try:
                result = await provider.transcribe(
                    svc,
                    cookie,
                    sid,
                    grant["epoch"],
                    data,
                    sender=provider.send_to_sarvam,
                    expected_version=before[1],
                )
                if before != await run_in_threadpool(eligible, *args):
                    raise DomainError("recording_no_longer_current", 409)
                svc.companion.count("asr_review")
                return {**result, "requires_confirmation": True}
            finally:
                await run_in_threadpool(provider.close_grant, svc.store, sid, grant["epoch"])
        try:
            result = await run_in_threadpool(
                svc.companion.asr.hear, data, req.headers.get("x-disha-language", "auto")
            )
        except DomainError:
            svc.companion.count("asr_error")
            raise
        if before != await run_in_threadpool(eligible, *args):
            raise DomainError("recording_no_longer_current", 409)
        warn = safety_preview(result["text"], before[2])
        if warn or getattr(svc, "team", False):
            result["requires_confirmation"] = True
        svc.companion.count("asr_review" if result["requires_confirmation"] else "asr_clear")
        return {**result, **warn}

    @router.get("/speech/status")
    def status(req: Request):
        identity(svc, tok(req))
        try:
            from .patient_speech import capabilities

            return capabilities()
        except ImportError:
            return {
                "available": False,
                "language": "en-US",
                "mode": "offline",
                "reason": "engine_not_installed",
            }

    @router.post("/speech")
    async def recognize(req: Request):
        if req.headers.get("content-type", "").split(";")[0].lower() not in {
            "audio/wav",
            "audio/x-wav",
        }:
            raise DomainError("wav_required", 415)
        cookie = tok(req)

        def eligible():
            with svc.store.tx(False) as c:
                a, r = _who(svc.store, c, cookie)
                if not r["active_session"]:
                    raise DomainError("open_checkin_required", 403)
                s = svc.store._session(c, a, r["active_session"])
                if s["state"] != "open":
                    raise DomainError("open_checkin_required", 403)
                if not svc.store._allowed(c, a, r["subject_id"], "contact"):
                    raise DomainError("contact_preference_off", 403)
                meta = c.one(
                    "SELECT last_fragment FROM dg_sessions WHERE tenant_id=? AND session_id=?",
                    (a.tenant_id, s["session_id"]),
                )
                return s["session_id"], s["version"], meta["last_fragment"]

        snapshot = await run_in_threadpool(eligible)
        data = await req.body()
        if len(data) > 385000:
            raise DomainError("clip_too_large", 413)
        try:
            from .patient_speech import transcribe_local, SpeechProblem
        except ImportError:
            raise DomainError("offline_speech_unavailable", 503) from None
        try:
            result = await run_in_threadpool(transcribe_local, data)
        except SpeechProblem as exc:
            raise DomainError(exc.code, exc.status) from None
        if snapshot != await run_in_threadpool(eligible):
            raise DomainError("recording_no_longer_current", 409)
        text = result.get("transcript", "")
        return {
            "text": text,
            "requires_confirmation": True,
            "language": "en-US",
            "mode": "offline",
            "committed": False,
            **safety_preview(text, snapshot[2]),
        }

    return router
