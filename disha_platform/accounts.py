"""Invitation-only WebAuthn for the clinic deployment. The browser never chooses its role."""

from collections import deque
import json
import re
import secrets
import threading
from typing import Literal
from urllib.parse import urlsplit
from fastapi import APIRouter, Request, Response
from pydantic import Field
from fido2.server import Fido2Server, reject_cross_origin
from fido2.webauthn import (
    PublicKeyCredentialRpEntity,
    PublicKeyCredentialUserEntity,
    UserVerificationRequirement,
    ResidentKeyRequirement,
    AttestedCredentialData,
    AuthenticationResponse,
)
from fido2.utils import websafe_encode, websafe_decode

from . import patient, personal
from .storage import DomainError, Actor
from .storage.core import checksum, uid

TENANT = personal.CLINIC
STAFF_COOKIE = "disha_care_session"
REQUIRED = UserVerificationRequirement.REQUIRED
STAFF = ("admin", "clinician", "reviewer")
DDL = (
    """CREATE TABLE IF NOT EXISTS care_members(
        id TEXT PRIMARY KEY, alias TEXT UNIQUE NOT NULL, role TEXT NOT NULL,
        status TEXT NOT NULL, invitation TEXT UNIQUE, until DOUBLE PRECISION NOT NULL,
        credential_id TEXT UNIQUE, public_data TEXT, counter BIGINT NOT NULL DEFAULT 0,
        generation INTEGER NOT NULL DEFAULT 1)""",
    """CREATE TABLE IF NOT EXISTS care_challenges(
        ticket TEXT PRIMARY KEY, state TEXT NOT NULL, account TEXT, generation INTEGER,
        audience TEXT NOT NULL, until DOUBLE PRECISION NOT NULL)""",
    "CREATE UNIQUE INDEX IF NOT EXISTS care_unique_alias ON care_members(lower(alias))",
    """CREATE TABLE IF NOT EXISTS care_bootstrap(id INTEGER PRIMARY KEY, digest TEXT NOT NULL)""",
)


def initialize(svc, admin_digest):
    from . import library

    svc.retrieval = library.Retrieval()
    svc.policy_lock = threading.Lock()
    db = svc.store
    if not re.fullmatch("[a-f0-9]{64}", admin_digest):
        raise RuntimeError("Configure DISHA_ADMIN_INVITE_HASH before starting team mode")
    svc.passkeys = Fido2Server(
        PublicKeyCredentialRpEntity(id=urlsplit(svc.origin).hostname, name="Disha"),
        verify_origin=lambda value: value == svc.origin,
        verify_top_origin=reject_cross_origin,
    )
    svc.passkeys.timeout = 90000
    svc.auth_attempts = deque()
    svc.auth_lock = threading.Lock()
    with db.tx() as c:
        if db.pg:
            c.execute("SELECT pg_advisory_xact_lock(537822196)")
        if c.one("SELECT tenant_id FROM ds_tenants WHERE tenant_id<>? LIMIT 1", (TENANT,)):
            raise RuntimeError("Use a separate clinic database")
        c.execute("INSERT INTO ds_tenants VALUES(?,?) ON CONFLICT DO NOTHING", (TENANT, db.clock()))
        for ddl in DDL:
            c.execute(ddl)
        library.initialize(c)
        bootstrap = c.one("SELECT digest FROM care_bootstrap WHERE id=1")
        if not bootstrap:
            c.execute("INSERT INTO care_bootstrap VALUES(1,?)", (admin_digest,))
            c.execute(
                "INSERT INTO care_members(id,alias,role,status,invitation,until) VALUES(?,?,'admin','invited',?,?)",
                (uid(), "Workspace admin", admin_digest, db.clock() + 86400),
            )
        elif db.pg and bootstrap["digest"] != admin_digest:
            # Render Free has no interactive shell. A replacement hash only works
            # before the first successful enrollment and after the original expires.
            renewed = c.execute(
                """UPDATE care_members SET invitation=?,until=?,generation=generation+1
                WHERE invitation=? AND role='admin' AND status='invited' AND until<=?
                AND credential_id IS NULL AND (SELECT COUNT(*) FROM care_members)=1
                AND NOT EXISTS (SELECT 1 FROM ds_audit)""",
                (admin_digest, db.clock() + 86400, bootstrap["digest"], db.clock()),
            )
            if renewed.rowcount == 1:
                c.execute("UPDATE care_bootstrap SET digest=? WHERE id=1", (admin_digest,))
        c.execute("DELETE FROM care_challenges")
        c.execute("UPDATE ds_credentials SET revoked=1")
        c.execute("UPDATE dp_logins SET revoked=1,active_session=NULL")
        c.execute("UPDATE ds_sessions SET state='closed' WHERE state='open'")


def revoke(c, db, account):
    c.execute(
        "UPDATE ds_credentials SET revoked=1 WHERE tenant_id=? AND actor_id=?", (TENANT, account)
    )
    c.execute(
        """UPDATE dp_logins SET revoked=1,active_session=NULL WHERE account_hash IN
        (SELECT login_hash FROM dp_accounts WHERE tenant_id=? AND actor_id=?)""",
        (TENANT, account),
    )
    c.execute(
        "UPDATE ds_sessions SET state='closed' WHERE tenant_id=? AND owner_id=?", (TENANT, account)
    )
    c.execute("DELETE FROM care_challenges WHERE account=?", (account,))


def staff(svc, req, *roles):
    token = req.cookies.get(STAFF_COOKIE, "")
    a = svc.store.authenticate(token)
    if a.tenant_id != TENANT or a.role not in roles:
        raise DomainError("forbidden", 403)
    if req.url.path != "/api/care/me" and req.headers.get("x-disha-view") != checksum(
        "staff:" + token
    ):
        raise DomainError("staff_view_changed", 401)
    return a


def session(c, db, row, response):
    staff_member = row["role"] != "patient"
    account = row["id"]
    ttl = 1800 if staff_member else 3600
    until = db.clock() + ttl
    # The domain layer uses a clinician proxy scoped to a single patient cookie.
    # Its internal credential is random and is never returned as a bearer token.
    role = row["role"] if staff_member else "clinician"
    c.execute("INSERT INTO ds_actors VALUES(?,?,?) ON CONFLICT DO NOTHING", (TENANT, account, role))
    token = "ds2_" + secrets.token_urlsafe(32)
    digest = checksum(token)
    c.execute("INSERT INTO ds_credentials VALUES(?,?,?,?,0)", (digest, TENANT, account, until))
    if staff_member:
        cookie = STAFF_COOKIE
        path = "/api/care"
    else:
        sub = "member-" + account
        c.execute(
            "INSERT INTO ds_subjects VALUES(?,?,?,?) ON CONFLICT DO NOTHING",
            (TENANT, sub, row["alias"], db.clock()),
        )
        login = checksum(secrets.token_urlsafe(32))
        c.execute(
            "INSERT INTO dp_accounts VALUES(?,?,?,?,?,?)",
            (login, TENANT, sub, account, digest, until),
        )
        token = "dpt_" + secrets.token_urlsafe(32)
        c.execute(
            "INSERT INTO dp_logins VALUES(?,?,?,0,NULL,?)",
            (checksum(token), login, until, db.clock()),
        )
        cookie = patient.COOKIE
        path = "/api/patient"
    response.set_cookie(
        cookie, token, max_age=ttl, httponly=True, secure=True, samesite="strict", path=path
    )
    db.audit(c, Actor(TENANT, account, role), "passkey_sign_in", account)
    return {"signed_in": True, "expires_in_seconds": ttl}


class Begin(patient.Input):
    invitation: str | None = Field(default=None, min_length=40, max_length=80)
    audience: Literal["patient", "staff"]


class Finish(patient.Input):
    ticket: str = Field(pattern=r"^[a-f0-9]{32}$")
    response: dict


class Invite(patient.Input):
    role: Literal["patient", "clinician", "reviewer", "admin"]
    alias: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9 ._-]{2,39}$")


class Manage(patient.Input):
    id: str = Field(pattern=r"^[a-f0-9]{32}$")
    generation: int = Field(ge=1)
    action: Literal["disable", "reissue", "signout"]


def challenge(svc, data):
    db = svc.store
    now = db.clock()
    with svc.auth_lock:
        while svc.auth_attempts and svc.auth_attempts[0] < now - 60:
            svc.auth_attempts.popleft()
        if len(svc.auth_attempts) >= 90:
            raise DomainError("too_many_requests", 429)
        svc.auth_attempts.append(now)
    with db.tx() as c:
        c.execute("DELETE FROM care_challenges WHERE until<=?", (now,))
        account = generation = None
        if data.invitation:
            member = c.one(
                "SELECT * FROM care_members WHERE invitation=? AND status='invited' AND until>?",
                (checksum(data.invitation), now),
            )
            if not member or (member["role"] == "patient") != (data.audience == "patient"):
                raise DomainError("invalid_invitation", 401)
            account = member["id"]
            generation = member["generation"]
            opts, state = svc.passkeys.register_begin(
                PublicKeyCredentialUserEntity(
                    id=bytes.fromhex(account), name=member["alias"], display_name=member["alias"]
                ),
                user_verification=REQUIRED,
                resident_key_requirement=ResidentKeyRequirement.REQUIRED,
            )
        else:
            opts, state = svc.passkeys.authenticate_begin(user_verification=REQUIRED)
        ticket = uid()
        c.execute(
            "INSERT INTO care_challenges VALUES(?,?,?,?,?,?)",
            (ticket, json.dumps(state), account, generation, data.audience, now + 120),
        )
        return {"ticket": ticket, "options": dict(opts)["publicKey"]}


def complete(svc, data, response):
    db = svc.store
    with db.tx() as c:
        item = c.one(
            "DELETE FROM care_challenges WHERE ticket=? AND until>? RETURNING *",
            (data.ticket, db.clock()),
        )
    if not item:
        raise DomainError("challenge_expired", 401)
    state = json.loads(item["state"])
    try:
        if item["account"]:
            auth = svc.passkeys.register_complete(state, data.response)
            cred = auth.credential_data
            if not cred or not cred.credential_id or len(cred) > 8192:
                raise ValueError()
            with db.tx() as c:
                key = websafe_encode(cred.credential_id)
                if c.one("SELECT id FROM care_members WHERE credential_id=?", (key,)):
                    raise ValueError()
                updated = c.execute(
                    """UPDATE care_members SET credential_id=?,public_data=?,counter=?,status='active',
                    invitation=NULL,until=0,generation=generation+1 WHERE id=? AND generation=? AND status='invited' AND until>?""",
                    (
                        key,
                        websafe_encode(bytes(cred)),
                        auth.counter,
                        item["account"],
                        item["generation"],
                        db.clock(),
                    ),
                )
                if updated.rowcount != 1:
                    raise ValueError()
                db.audit(
                    c, Actor(TENANT, item["account"], "member"), "passkey_enrolled", item["account"]
                )
            # Registration alone never opens a session. Require proof of possession.
            return {"enrolled": True}
        assertion = AuthenticationResponse.from_dict(data.response)
        with db.tx(False) as c:
            member = c.one(
                "SELECT * FROM care_members WHERE credential_id=? AND status='active'",
                (websafe_encode(assertion.raw_id),),
            )
        if (
            not member
            or (member["role"] == "patient") != (item["audience"] == "patient")
            or assertion.response.user_handle != bytes.fromhex(member["id"])
        ):
            raise ValueError()
        cred = AttestedCredentialData(websafe_decode(member["public_data"]))
        svc.passkeys.authenticate_complete(state, [cred], assertion)
        counter = assertion.response.authenticator_data.counter
        with db.tx() as c:
            updated = c.execute(
                """UPDATE care_members SET counter=? WHERE id=? AND generation=? AND status='active'
                AND (counter<? OR (counter=0 AND ?=0))""",
                (counter, member["id"], member["generation"], counter, counter),
            )
            if updated.rowcount != 1:
                raise ValueError()
            return session(c, db, member, response)
    except (
        ValueError,
        TypeError,
        KeyError,
        IndexError,
        AttributeError,
        OverflowError,
        AssertionError,
        RecursionError,
    ):
        raise DomainError("passkey_verification_failed", 401) from None


def router(svc):
    api = APIRouter()
    db = svc.store

    @api.post("/api/auth/begin")
    def begin(data: Begin):
        return challenge(svc, data)

    @api.post("/api/auth/finish")
    def finish(data: Finish, response: Response):
        return complete(svc, data, response)

    @api.get("/api/care/me")
    def me(req: Request):
        a = staff(svc, req, *STAFF)
        with db.tx(False) as c:
            db.guard(c, a, *STAFF)
            row = c.one(
                """SELECT m.alias,k.expires_at FROM care_members m JOIN ds_credentials k ON m.id=k.actor_id
                WHERE k.digest=? AND m.status='active'""",
                (a._credential,),
            )
            if not row:
                raise DomainError("unauthenticated", 401)
            return {
                **row,
                "role": a.role,
                "workers_ai": bool(getattr(svc, "workers_ai", None)),
                "id": a.actor_id,
                "view": checksum("staff:" + req.cookies[STAFF_COOKIE]),
            }

    @api.post("/api/care/logout")
    def logout(req: Request, response: Response):
        a = staff(svc, req, *STAFF)
        with db.tx() as c:
            db.guard(c, a, *STAFF)
            c.execute("UPDATE ds_credentials SET revoked=1 WHERE digest=?", (a._credential,))
            db.audit(c, a, "staff_logout", a.actor_id)
        response.delete_cookie(
            STAFF_COOKIE, path="/api/care", secure=True, httponly=True, samesite="strict"
        )
        return {"signed_out": True}

    @api.get("/api/care/members")
    def members(req: Request):
        a = staff(svc, req, "admin")
        with db.tx(False) as c:
            db.guard(c, a, "admin")
            return {
                "members": c.all(
                    "SELECT id,alias,role,status,until,generation FROM care_members ORDER BY alias"
                )
            }

    @api.post("/api/care/invite")
    def invite(req: Request, data: Invite):
        a = staff(svc, req, "admin")
        secret = "inv_" + secrets.token_urlsafe(32)
        with db.tx() as c:
            db.guard(c, a, "admin")
            if c.one("SELECT id FROM care_members WHERE lower(alias)=lower(?)", (data.alias,)):
                raise DomainError("choose_unique_alias", 409)
            account = uid()
            inserted = c.execute(
                "INSERT INTO care_members(id,alias,role,status,invitation,until) VALUES(?,?,?,'invited',?,?) ON CONFLICT DO NOTHING",
                (account, data.alias, data.role, checksum(secret), db.clock() + 1800),
            )
            if inserted.rowcount != 1:
                raise DomainError("choose_unique_alias", 409)
            db.audit(c, a, "invite." + data.role, account)
        return {"invitation": secret}

    @api.post("/api/care/manage")
    def manage(req: Request, data: Manage):
        a = staff(svc, req, "admin")
        with db.tx() as c:
            db.guard(c, a, "admin")
            row = c.one(
                "SELECT * FROM care_members WHERE id=? AND generation=?"
                + (" FOR UPDATE" if db.pg else ""),
                (data.id, data.generation),
            )
            if not row or row["id"] == a.actor_id:
                raise DomainError("member_changed_or_self", 409)
            revoke(c, db, data.id)
            result = {}
            if data.action != "signout":
                secret = "inv_" + secrets.token_urlsafe(32) if data.action == "reissue" else None
                c.execute(
                    """UPDATE care_members SET status=?,invitation=?,until=?,credential_id=NULL,public_data=NULL,
                    counter=0,generation=generation+1 WHERE id=?""",
                    (
                        "invited" if secret else "disabled",
                        checksum(secret) if secret else None,
                        db.clock() + 1800 if secret else 0,
                        data.id,
                    ),
                )
                if secret:
                    result["invitation"] = secret
            else:
                c.execute("UPDATE care_members SET generation=generation+1 WHERE id=?", (data.id,))
            db.audit(c, a, "account." + data.action, data.id)
        return result

    return api
