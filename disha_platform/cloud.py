"""Render edge admission. Team and private owner use separate databases and logins."""

from collections import deque
import os
import re
import secrets
import threading
import time
from urllib.parse import urlsplit
from . import patient, personal
from .storage import DomainError
from .storage.core import checksum


def configure(svc, private):
    if os.getenv("DISHA_TEAM", "0") not in ("0", "1"):
        raise RuntimeError("DISHA_TEAM must be 0 or 1")
    svc.team = os.getenv("DISHA_TEAM", "0") == "1"
    origin = os.getenv("DISHA_PUBLIC_ORIGIN", "")
    edge = os.getenv("DISHA_EDGE_SECRET", "")
    code = os.getenv("DISHA_ACCESS_CODE", "")
    if (
        not private
        or (svc.store.pg and not svc.team)
        or os.getenv("DISHA_PATIENT_COOKIE_SECURE") != "true"
        or not re.fullmatch(r"https://[a-z0-9]+(?:[a-z0-9.-]*[a-z0-9])?\.[a-z]{2,}", origin)
        or not urlsplit(origin).hostname
        or not re.fullmatch(r"[a-zA-Z0-9_-]{43,96}", edge)
        or (not svc.team and (not re.fullmatch(r"dpc_[a-zA-Z0-9_-]{43}", code) or code[4:] == edge))
    ):
        raise RuntimeError(
            "Configure a separate cloud owner, secure cookies, HTTPS origin and independent secrets"
        )
    svc.cloud = True
    svc.origin = origin
    svc.edge_digest = checksum(edge)
    svc.owner_digest = checksum(code)
    svc.failed_logins = deque()
    svc.login_lock = threading.Lock()


def bootstrap(svc):
    if svc.team:
        from . import accounts

        accounts.initialize(svc, os.getenv("DISHA_ADMIN_INVITE_HASH", ""))
        return
    # A restart closes previous sessions and mints a fresh internal credential.
    # The actual operator's access code is never inserted into the database.
    svc.internal_code = personal.create_access(svc)
    with svc.store.tx() as c:
        c.execute("UPDATE dp_logins SET revoked=1,active_session=NULL")
        c.execute(
            "UPDATE ds_credentials SET revoked=1 WHERE digest IN (SELECT proxy_digest FROM dp_accounts WHERE expires_at=0)"
        )
        c.execute(
            "UPDATE ds_subjects SET display_name='My space' WHERE tenant_id=? AND subject_id=?",
            personal.OWNER,
        )


def sign_in(svc, code):
    now = time.monotonic()
    with svc.login_lock:
        while svc.failed_logins and svc.failed_logins[0] <= now - 60:
            svc.failed_logins.popleft()
        if len(svc.failed_logins) >= 10:
            raise DomainError("login_throttled", 429)
        if not secrets.compare_digest(checksum(code), svc.owner_digest):
            svc.failed_logins.append(now)
            raise DomainError("invalid_patient_code", 401)
        db = svc.store
        # Extend the internal, boot-specific account only after successful owner authentication.
        # Expired logins retain their own immutable one-hour deadline.
        with db.tx() as c:
            key = checksum(svc.internal_code)
            until = db.clock() + 86400
            c.execute("UPDATE dp_accounts SET expires_at=? WHERE login_hash=?", (until, key))
            c.execute(
                "UPDATE ds_credentials SET expires_at=? WHERE digest=(SELECT proxy_digest FROM dp_accounts WHERE login_hash=?)",
                (until, key),
            )
        return patient.login(db, svc.internal_code)


def admitted(svc, req):
    path = req.url.path
    if req.method in ("GET", "HEAD") and path == "/health/awake":
        return True
    if req.method in ("GET", "HEAD") and path == "/health/ready":
        return not getattr(svc, "workers_ai", False)
    if req.method not in ("GET", "POST") or not (
        path.startswith("/api/patient/")
        or path == "/health/live"
        or (svc.team and path.startswith(("/api/auth/", "/api/care/")))
    ):
        return False
    if req.method == "POST" and req.headers.get("origin") != svc.origin:
        return False
    if svc.team and path in ("/api/patient/login", "/api/patient/quality"):
        return False
    if (
        path.startswith("/api/patient/")
        and path not in ("/api/patient/login", "/api/patient/me")
        and not req.headers.get("x-disha-view")
    ):
        return False
    return secrets.compare_digest(checksum(req.headers.get("x-disha-edge", "")), svc.edge_digest)
