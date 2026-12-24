"""ASGI for the fictional multi-tenant platform. No legacy simulator routes are mounted.

Use CLI 'api' for loopback defaults; do not expose to patients. Docs and console ship
locally. The legacy workbench is an explicitly separate local-only process.
"""

from __future__ import annotations
import asyncio, os, re, sqlite3, uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal
from fastapi import FastAPI, Request, Query
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware
from .service import Service, ROLE
from . import __version__
from .storage import DomainError
from .storage.core import ALL_ROLES
from . import (
    studio,
    voice_routes,
    review,
    projection,
    patient,
    checkins,
    patient_provider,
    plan_feedback,
)

ROOT = Path(__file__).resolve().parent.parent


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Subject(Input):
    subject_id: str = Field(min_length=1, max_length=96)
    display_name: str = Field(min_length=6, max_length=64)


class Bundle(Input):
    bundle: dict


class Consent(Input):
    subject_id: str
    scope: Literal["contact", "memory", "voice", "external"]
    allowed: bool


class Session(Input):
    subject_id: str
    session_id: str


class NoFields(Input):
    pass


class ProviderProbe(Input):
    provider: Literal["openai", "local-compatible"]
    approval: Literal["send_fixed_synthetic_probe"]


class Turn(Input):
    event_id: str = Field(min_length=1, max_length=96)
    expected_version: int = Field(ge=0, lt=2**31 - 1)
    text: str = Field(min_length=1, max_length=2000)


class Job(Input):
    kind: Literal["service.check"]
    key: str = Field(min_length=1, max_length=96)
    payload: NoFields = Field(default_factory=NoFields)


class Record(Input):
    kind: Literal["meal", "offer", "exercise", "allergy", "coaching"]
    source: str
    revision: int = Field(ge=1, lt=2**31)
    starts_at: float
    ends_at: float
    value: dict


class BodyLimit:
    """Cap streamed/chunked requests too; rejecting a false or absent Content-Length alone is insufficient."""

    def __init__(self, app, limit=300000):
        self.app, self.limit = app, limit

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] not in {"POST", "PUT", "PATCH"}:
            return await self.app(scope, receive, send)
        size = 0
        parts = bytearray()
        while True:
            msg = await receive()
            if msg["type"] == "http.disconnect":
                return
            if msg["type"] != "http.request":
                continue
            body = msg.get("body", b"")
            size += len(body)
            if size > (
                385000
                if scope["path"]
                in (
                    "/api/patient/speech",
                    "/api/patient/live/speech",
                    "/api/patient/provider/transcribe",
                )
                else self.limit
            ):
                return await JSONResponse({"detail": "payload_too_large"}, 413)(
                    scope, receive, send
                )
            parts.extend(body)
            if not msg.get("more_body", False):
                break
        consumed = False

        async def replay():
            nonlocal consumed
            if not consumed:
                consumed = True
                return {"type": "http.request", "body": bytes(parts), "more_body": False}
            return await receive()

        await self.app(scope, replay, send)


def default_dsn():
    val = os.environ.get("DISHA_PLATFORM_DSN")
    if val:
        return val
    root = Path(os.environ.get("DISHA_PLATFORM_HOME", str(ROOT / ".disha-local")))
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return str(root / "synthetic.sqlite3")


def build_app(service=None):
    svc = service or Service(default_dsn())
    private = os.getenv("DISHA_PERSONAL") == "1"
    cloud = os.getenv("DISHA_CLOUD") == "1"
    if cloud:
        from . import cloud as deployment

        deployment.configure(svc, private)
    if os.getenv("DISHA_WORKERS_AI") == "1":
        if not cloud or not private:
            raise RuntimeError("Workers AI requires the cloud care team profile")
        from . import workers_ai

        workers_ai.configure(svc)

    @asynccontextmanager
    async def life(app):
        svc.initialize()
        if cloud:
            deployment.bootstrap(svc)
        remote = getattr(svc, "workers_ai", None)
        if not remote and service is None and os.getenv("DISHA_LOCAL_ENCODER"):
            from .semantic import load

            svc.encoder = load(os.environ["DISHA_LOCAL_ENCODER"])
        if not remote and private and service is None and os.getenv("DISHA_LIVE_MODELS"):
            from .companion import load as load_companion

            svc.companion = load_companion(
                os.environ["DISHA_LIVE_MODELS"], int(os.getenv("DISHA_THREADS", "4"))
            )
        if cloud and (not svc.companion or (not svc.encoder and not remote)):
            raise RuntimeError("Cloud models unavailable")

        async def expire_context():
            while True:
                await asyncio.sleep(15)
                svc.companion.sweep()

        task = asyncio.create_task(expire_context()) if svc.companion else None
        try:
            yield
        finally:
            if task:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                svc.companion.clear()
            if remote:
                remote.client.close()
            svc.store.close()

    app = FastAPI(
        title="Disha · synthetic care operations",
        version=__version__,
        lifespan=life,
        docs_url="/docs",
        redoc_url=None,
    )
    app.state.service = svc
    hosts = [
        v.strip()
        for v in os.getenv(
            "DISHA_PLATFORM_ALLOWED_HOSTS", "localhost,127.0.0.1,[::1],testserver"
        ).split(",")
        if v.strip()
    ]
    if not hosts or "*" in hosts:
        raise ValueError("use explicit allowed hosts")
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=hosts)
    app.add_middleware(BodyLimit)

    @app.middleware("http")
    async def headers(req, call_next):
        rid = uuid.uuid4().hex
        if cloud and not deployment.admitted(svc, req):
            return JSONResponse({"detail": "forbidden"}, 403, headers={"Cache-Control": "no-store"})
        if private and req.url.path.startswith(
            ("/api/v2", "/console", "/api/patient/provider", "/docs", "/openapi", "/redoc")
        ):
            return JSONResponse({"detail": "personal_only"}, 404)
        if req.url.path.startswith("/api/patient/") and req.headers.get("x-disha-view"):
            # Cookies are shared across tabs. A stale form must not update a new login.
            from .storage.core import checksum

            if req.headers["x-disha-view"] != checksum(
                "view:" + req.cookies.get(patient.COOKIE, "")
            ):
                return JSONResponse(
                    {"detail": "patient_view_changed"}, 401, headers={"Cache-Control": "no-store"}
                )
        if (
            not cloud
            and req.method not in {"GET", "HEAD", "OPTIONS"}
            and req.headers.get("origin")
            and req.headers["origin"] != str(req.base_url).rstrip("/")
        ):
            return JSONResponse({"detail": "origin_not_allowed", "request_id": rid}, 403)
        res = await call_next(req)
        res.headers.update(
            {
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
                "X-Content-Type-Options": "nosniff",
                "X-Frame-Options": "DENY",
                "X-Request-ID": rid,
                "Content-Security-Policy": "frame-ancestors 'none'; base-uri 'none'; object-src 'none'",
                "Permissions-Policy": "camera=(), microphone=(self), geolocation=()",
            }
        )
        return res

    @app.exception_handler(DomainError)
    async def domain(req, exc):
        return (
            JSONResponse({"detail": exc.code, "retryable": True}, 503, headers={"Retry-After": "1"})
            if exc.code == "database_pool_busy"
            else JSONResponse({"detail": exc.code}, exc.status)
        )

    @app.exception_handler(RequestValidationError)
    async def bad(req, exc):
        return JSONResponse({"detail": "invalid_input"}, 422)

    async def down(req, exc):
        return JSONResponse(
            {
                "detail": "store_unavailable",
                "action_confirmed": False,
                "message": "Routine processing is paused. No feedback, delivery or action can be confirmed.",
            },
            503,
            headers={"Retry-After": "3"},
        )

    app.add_exception_handler(sqlite3.Error, down)
    if svc.store.pg:
        import psycopg

        app.add_exception_handler(psycopg.Error, down)

    @app.get("/", include_in_schema=False)
    def home():
        from fastapi.responses import FileResponse

        return FileResponse(ROOT / "web" / "patient" / "index.html")

    @app.get("/health/live")
    def live():
        return {
            "status": "live",
            "mode": "personal" if private else "synthetic",
            "cloud": cloud,
            "team": bool(getattr(svc, "team", False)),
            "assistant": bool(svc.companion),
            "workers_ai": bool(getattr(svc, "workers_ai", None)),
        }

    @app.get("/health/awake")
    def awake():
        # Repeated infrastructure probes must not keep a scale-to-zero database awake.
        return {"status": "awake"}

    @app.get("/health/ready")
    def ready():
        with svc.store.tx(False) as c:
            c.one("SELECT v FROM ds_versions ORDER BY v DESC LIMIT 1")
            c.one("SELECT COUNT(*) AS n FROM dg_sessions WHERE 1=0")
        return {
            "status": "ready",
            "database": "postgresql" if svc.store.pg else "sqlite",
            "clinical_release": False,
        }

    @app.post("/api/v2/admin/dialogue-provider-check")
    async def provider_check(request: Request, d: ProviderProbe):
        # An optional commercial provider cannot be probed by a patient or as
        # an implicit local health check. No user-supplied text is accepted.
        from starlette.concurrency import run_in_threadpool

        await run_in_threadpool(svc.require, request, ("admin",))
        caps = svc.model_router.caps()
        if not caps["enabled"] or caps["provider"] != d.provider:
            raise DomainError("provider_not_configured", 409)
        return await svc.model_router.smoke()

    @app.get("/api/v2/me")
    def me(request: Request):
        a = svc.require(request, ALL_ROLES)
        return {"tenant_id": a.tenant_id, "actor_id": a.actor_id, "role": a.role}

    @app.get("/api/v2/subjects")
    def subjects(request: Request, limit: int = 100, after: str = ""):
        return {"items": svc.store.list_subjects(svc.require(request, ROLE), limit, after)}

    @app.post("/api/v2/subjects")
    def create(request: Request, d: Subject):
        return svc.store.register_subject(svc.require(request, ROLE), d.subject_id, d.display_name)

    @app.post("/api/v2/imports/fhir")
    def import_fhir(request: Request, d: Bundle):
        return svc.store.import_fhir(svc.require(request, ROLE), d.bundle)

    @app.post("/api/v2/consents")
    def consent(request: Request, d: Consent):
        return svc.store.set_consent(svc.require(request, ROLE), d.subject_id, d.scope, d.allowed)

    @app.get("/api/v2/subjects/{sid}/records")
    def evidence(request: Request, sid: str):
        return svc.evidence(svc.require(request, ROLE), sid)

    @app.post("/api/v2/subjects/{sid}/records")
    def new_record(request: Request, sid: str, d: Record):
        return svc.add_record(svc.require(request, ROLE), sid, d.model_dump())

    @app.post("/api/v2/sessions")
    def start(request: Request, d: Session):
        return svc.store.open_session(svc.require(request, ROLE), d.subject_id, d.session_id)

    @app.post("/api/v2/sessions/{sid}/verify")
    def verify(request: Request, sid: str, d: NoFields):
        return svc.verify(svc.require(request, ROLE), sid)

    @app.get("/api/v2/sessions/{sid}")
    def session(request: Request, sid: str):
        return svc.store.get_session(svc.require(request, ROLE), sid)

    @app.get("/api/v2/sessions/{sid}/events")
    def events(request: Request, sid: str, after: int = 0, limit: int = 100):
        return {"items": svc.store.list_events(svc.require(request, ROLE), sid, after, limit)}

    @app.post("/api/v2/sessions/{sid}/turns")
    def turn(request: Request, sid: str, d: Turn):
        return svc.turn(svc.require(request, ROLE), sid, d.event_id, d.expected_version, d.text)

    @app.post("/api/v2/jobs")
    def enqueue(request: Request, d: Job):
        return svc.store.enqueue(svc.require(request, ("admin",)), d.kind, d.key, {})

    @app.get("/api/v2/jobs/{jid}")
    def job(request: Request, jid: str):
        return svc.store.get_job(svc.require(request, ALL_ROLES), jid)

    @app.get("/api/v2/metrics")
    def metrics(request: Request):
        return svc.metrics(svc.require(request, ALL_ROLES))

    @app.get("/api/v2/audit")
    def audit(request: Request, limit: int = 100):
        return {
            "items": svc.store.audit_log(
                svc.require(request, ("admin", "auditor", "reviewer")), limit
            )
        }

    app.include_router(studio.build_router(svc), prefix="/api/v2")
    app.include_router(review.build_router(svc), prefix="/api/v2")
    if not private:
        app.include_router(voice_routes.build_router(svc))
        app.include_router(projection.build_router(svc))
    app.include_router(patient.build_router(svc))
    if cloud and svc.team:
        from . import accounts, care

        app.include_router(accounts.router(svc))
        app.include_router(care.router(svc))
    if private:
        from . import personal

        app.include_router(personal.router(svc))
    app.include_router(checkins.build_router(svc))
    app.include_router(plan_feedback.create_router(svc))
    app.include_router(patient_provider.build_router(svc))
    app.mount(
        "/console", StaticFiles(directory=ROOT / "web" / "platform", html=True), name="console"
    )
    app.mount("/", StaticFiles(directory=ROOT / "web" / "patient", html=True), name="patient")
    return app
