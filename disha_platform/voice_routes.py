"""Synthetic WebSocket entry point. Deploy with transport-level ws_max_size,
ws_max_queue, allowed-host TLS termination and upstream connection limits.
No credentials in URLs, subprotocols, errors or logs. No raw audio accepted.
"""
from __future__ import annotations
import asyncio
import inspect
import ipaddress
import json
import time
from urllib.parse import urlsplit

from fastapi import APIRouter, WebSocket
from starlette.concurrency import run_in_threadpool
from starlette.websockets import WebSocketDisconnect

from .voice import Admission, FIXTURES, Limits, ProtocolError, ROLES, Stream

def _local(host):
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except (TypeError,ValueError):
        return False

def permitted_transport(ws):
    # Do not trust forwarded headers here. Configure authenticated forwarding
    # at the ASGI server or terminate TLS directly. No cross-site embedding.
    url = ws.url
    if url.scheme != "wss" and not _local(url.hostname):
        return False
    origin = ws.headers.get("origin")
    if origin:
        try:
            o = urlsplit(origin)
            scheme = "https" if url.scheme == "wss" else "http"
            default = 443 if scheme == "https" else 80
            if (o.scheme != scheme or o.hostname != url.hostname or o.username is not None
                    or o.password is not None or o.path or o.query or o.fragment
                    or (o.port or default) != (url.port or default)):
                return False
        except ValueError:
            return False
    return not ws.scope.get("query_string")

def unique_object(pairs):
    item = {}
    for k,v in pairs:
        if k in item: raise ProtocolError("duplicate_key")
        item[k] = v
    return item

async def read(ws, deadline, limit):
    if deadline <= 0:
        raise ProtocolError("timeout")
    try:
        msg = await asyncio.wait_for(ws.receive(), deadline)
    except asyncio.TimeoutError:
        raise ProtocolError("timeout") from None
    if msg["type"] == "websocket.disconnect":
        raise WebSocketDisconnect(msg.get("code",1000))
    raw = msg.get("text")
    if not isinstance(raw,str) or len(raw) > limit or len(raw.encode("utf-8")) > limit:
        raise ProtocolError("frame_size_or_type")
    try:
        obj = json.loads(raw,object_pairs_hook=unique_object)
    except (ValueError,RecursionError):
        raise ProtocolError("invalid_json") from None
    if not isinstance(obj,dict): raise ProtocolError("invalid_object")
    return obj

async def authenticate(service, token):
    if not isinstance(token,str) or not 1 <= len(token) <= 512 or any(ord(c)<33 or ord(c)>126 for c in token):
        raise ProtocolError("unauthorized")
    try:
        if inspect.iscoroutinefunction(service.actor):
            a = await service.actor(token)
        else:
            a = await run_in_threadpool(service.actor, token)
        if not isinstance(a, dict) or not a.get("tenant_id") or not a.get("actor_id") or a.get("role") not in ROLES:
            raise ProtocolError("unauthorized")
        return a
    except Exception:
        raise ProtocolError("unauthorized") from None

def build_router(service, *, limits=None):
    router = APIRouter()
    cfg = limits or Limits()
    admission = Admission(cfg)
    # Protect the credential-verification path too; unauthenticated idle peers
    # must not hold a stream lease. Limits are per ASGI worker, not fleet-wide.
    pending = asyncio.Semaphore(cfg.total)
    @router.get("/api/v2/voice/protocol")
    def protocol():
        return {"version":1,"mode":"synthetic_fixture_transcripts","path":"/api/v2/voice/stream",
                "fixtures":FIXTURES,"retention":"no persisted voice frames","real_audio":False,
                "reconnect":"starts a new unrelated fixture stream; no delivery receipt",
                "auth":"Bearer header, or first frame {type:auth, token} on same-origin WSS or localhost",
                "order":"seq starts at 1; turn starts at 1; revision increments from 1 until final",
                "frames":["partial","final","interrupt","playback_done","close"],
                "example":{"seq":1,"turn":1,"revision":1,"type":"final","fixture":"night_shift"},
                "limits":{"scope":"per replica","total":cfg.total,"per_tenant":cfg.per_tenant,
                          "reserved_operator_slots":cfg.reserved,"max_bytes":cfg.max_frame_bytes,
                          "max_frames":cfg.frames,"idle_seconds":cfg.idle_seconds,
                          "lifetime_seconds":cfg.lifetime_seconds}}
    @router.websocket("/api/v2/voice/stream")
    async def socket(ws:WebSocket):
        if not permitted_transport(ws) or pending.locked():
            await ws.close(code=1008)
            return
        key = None
        stream = None
        try:
            async with pending:
                await ws.accept()
                started = time.monotonic()
                h = ws.headers.get("authorization")
                if h:
                    if not h.startswith("Bearer "):raise ProtocolError("unauthorized")
                    token = h[7:]
                else:
                    auth = await read(ws,cfg.auth_seconds,cfg.max_frame_bytes)
                    if set(auth) != {"type","token"} or auth["type"] != "auth":
                        raise ProtocolError("unauthorized")
                    token = auth["token"]
                a = await asyncio.wait_for(authenticate(service,token),
                                           max(.001, cfg.auth_seconds - (time.monotonic()-started)))
                # Only explicit internal actors can request priority lane. This
                # is not an emergency service and does not route real calls.
                priority = (ws.headers.get("x-disha-fixture-priority")=="reserve"
                            and a["role"] in {"admin","clinician"})
                key = admission.take(a["tenant_id"],priority)
            stream = Stream(cfg)
            await asyncio.wait_for(ws.send_json({"type":"ready","protocol":1,"synthetic":True,"seq":0}),cfg.auth_seconds)
            while not stream.closed:
                msg = await read(ws, stream.remaining(), cfg.max_frame_bytes)
                # Revalidate every admitted frame; revoked tokens do not retain
                # an open authority grant for the rest of the socket lifetime.
                current = await asyncio.wait_for(authenticate(service,token), min(cfg.auth_seconds,max(.001,stream.remaining())))
                if any(current.get(k) != a.get(k) for k in ("actor_id","tenant_id","role")):
                    raise ProtocolError("unauthorized")
                result = stream.advance(msg)
                await asyncio.wait_for(ws.send_json(result),cfg.auth_seconds)
            await ws.close(code=1000)
        except WebSocketDisconnect:
            pass
        except (ProtocolError, asyncio.TimeoutError) as exc:
            why = exc.code if isinstance(exc,ProtocolError) else "timeout"
            try:
                await asyncio.wait_for(ws.send_json({"type":"error","code":why,"dispatch_confirmed":False}),cfg.auth_seconds)
                await ws.close(code=1013 if why=="replica_busy" else 1008)
            except (RuntimeError,WebSocketDisconnect,asyncio.TimeoutError):pass
        finally:
            if stream is not None:stream.close()
            if key is not None:admission.give_back(key)
    return router
