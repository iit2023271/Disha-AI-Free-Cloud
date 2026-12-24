"""Synthetic-only, opt-in voice transport; no credentials or raw audio reach logs.

Transport returns observations. Only the conversation controller can decide, speak
or mutate a record. Provider silence/errors never mean a successful transcript.
"""
from __future__ import annotations

import asyncio
import base64
from contextlib import asynccontextmanager, suppress
from collections import defaultdict, deque
import io
import json
import os
import re
import struct
import threading
import time
from urllib.parse import urlsplit
import wave

import httpx
import websockets
from websockets.exceptions import ConnectionClosed
from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field

router = APIRouter()
SARVAM = "https://api.sarvam.ai"
OPENAI = "https://api.openai.com/v1/responses"
STREAM = ("wss://api.sarvam.ai/speech-to-text-realtime/ws?language_code=auto"
          "&model=saaras%3Av4&stream_type=fast&encoding=linear16&sample_rate=16000"
          "&mode=codemix&endpointing=manual")
MAX_SECONDS = 25
MAX_PCM = 32000 * MAX_SECONDS
TTS_BYTES = 4_000_000
CLARIFICATIONS = {
    "repeat": "Would you like me to repeat the last part?",
    "pace": "Would it help if I spoke more slowly?",
    "pause": "Would you like to pause this check-in?",
    "identity": "Are you asking whether I am an AI assistant?",
    "unknown": "I am not sure I understood. Could you put that another way?",
}
# Intentionally finite vocabulary for external intent clarification; this is
# not a PHI detector. No profile, medical narrative, name, number or history
# is included. Unsupported inputs simply never leave this application.
ROUTINE_WORDS = frozenset("""
a again am an and answer answering are as ask assistant at back be bit bot by
can cannot catch caught change chat check checkin clear clearly come could did
didnt do dont down earlier end enough explain fast faster follow following for
from get getting give go going hard have hear heard hearing hello hi how human i
im in is it just keep know last later less like listen listening little lost
louder make me mean meaning meant moment more my need next no not now of off
on once one or over part pause person please question quiet quite really
repeat repeating rest robot run said say saying seconds sentence short should
slow slower slowly so someone sorry speak speaking speed start stop talk
talking tell tempo than that the then there thing this time to too turn type
understand understanding until up wait waiting want was we what where whether
which who why will with word words would wrong yeah yes you your youre
aap ab abhi phir se thoda dheere bolo samajh nahi aaya baad mein baat kare
dobara ruk zara matlab kya mujhe awaaz tez hai kripya batao
""".split())
STATE_UNKNOWN = {"unknown", "unknown_question", "clarify_unknown", "unfamiliar", "unknown_intent", "abstain"}
class Generation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    generation: int = Field(ge=0)


def _ext() -> bool:
    return os.getenv("DISHA_ENABLE_EXTERNAL_PROVIDERS", "").strip().lower() == "true"


def _credential(kind: str) -> str:
    if not _ext():
        raise HTTPException(503, "External providers are off. Use typed input or synthetic replay.")
    key = os.getenv("SARVAM_API_KEY" if kind == "sarvam" else "OPENAI_API_KEY", "").strip()
    if not key:
        raise HTTPException(503, "Provider key not configured. Use typed input or replay.")
    return key


def _session(sid: str, *, scope: str = "voice") -> dict:
    from .interlock import paused
    if paused():raise HTTPException(503,"External processing paused until local storage recovery is confirmed.")
    from .database import session_get, transaction, is_suppressed, contact_hold
    from .studio import active_cards
    try:
        with transaction(write=False) as conn:
            state = session_get(conn, sid)
            if contact_hold(conn, state["patient_id"]):
                raise HTTPException(403, "External processing unavailable for this synthetic contact.")
            if is_suppressed(conn, state["patient_id"]):
                raise HTTPException(403, "This synthetic contact is suppressed.")
            # Old pinned calls may not speak a subsequently withdrawn card.
            last = next((m for m in reversed(state.get("history", [])) if m.get("role") == "assistant"), {})
            state["_current_behavior_permitted"] = (last.get("act") != "behavior" or
                bool(last.get("behavior_id") in {c["id"] for c in active_cards(conn, state.get("policy_version"))}))
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(503, "Session permissions cannot be verified.") from None
    if not state:
        raise HTTPException(404, "Unknown synthetic session.")
    if (state.get("phase") != "check_in" or not state.get("verified") or
        not state.get("consent") or not state.get("external_consent") or
        scope not in {"voice","clarification"} or scope not in (state.get("external_scopes") or []) or state.get("suppressed")):
        raise HTTPException(403, "Verified synthetic session and explicit external processing consent required.")
    if state.get("urgent"):
        raise HTTPException(409, "Use the built-in local safety response; no external processing.")
    return state


async def _permitted(sid, scope, initial, operation):
    """Lease one purpose. Reject late bytes and cancel local wait on a revoked lease.
    A provider request already transmitted cannot be recalled. No automatic retry.
    """
    epoch = (initial.get("scope_epochs") or {}).get(scope, 0)
    def check():
        state=_session(sid,scope=scope)
        if (state.get("scope_epochs") or {}).get(scope,0)!=epoch:
            raise HTTPException(403,"External permission was changed; discard this result.")
    check()
    task=asyncio.create_task(operation())
    try:
        while True:
            done,_=await asyncio.wait({task},timeout=0.15)
            check()
            if done:return task.result()
    finally:
        if not task.done():task.cancel()
        await asyncio.gather(task,return_exceptions=True)


def _actor(req: Request):
    from .auth import actor
    return actor(req, "operator")


@router.get("/api/providers")
def providers() -> dict:
    return {
        "external_enabled": _ext(),
        "sarvam_configured": bool(os.getenv("SARVAM_API_KEY", "").strip()),
        "openai_configured": bool(os.getenv("OPENAI_API_KEY", "").strip()),
        "stt_model": "saaras:v4",
        "tts_model": "bulbul:v4-flash",
        "clarification_model": "gpt-5.4-mini",
        "connection_tested": False,
        "mode": "synthetic participant laboratory; no telephone carrier",
    }


# Per-process circuit budget for a single local lab (not multi-tenant metering).
_lock = threading.Lock()
_inflight = 0
_recent: dict[str, deque] = defaultdict(deque)


@asynccontextmanager
async def _budget(sid: str):
    global _inflight
    with _lock:
        ts = time.monotonic()
        for old, history in list(_recent.items()):
            if not history or history[-1] <= ts - 60:
                _recent.pop(old, None)
        q = _recent[sid]
        while q and q[0] <= ts - 60:
            q.popleft()
        if len(q) >= 18 or _inflight >= 4:
            raise HTTPException(429, "Lab voice budget reached. Wait briefly or use typed input.")
        q.append(ts)
        _inflight += 1
    try:
        yield
    finally:
        with _lock:
            _inflight -= 1


def _language(raw, *, allow_unknown=False) -> str:
    low = str(raw or "").strip().lower()
    if low in {"hi", "hi-in", "hin", "hinglish"}: return "hi-IN"
    if low in {"en", "en-in", "en-us", "en-gb", "english"}: return "en-IN"
    if low in {"", "auto", "unknown"} and allow_unknown: return "unknown"
    raise HTTPException(422, "Language not verified for this Hindi/English lab.")


def _wav(blob: bytes, *, source: bool) -> bytes:
    cap = MAX_PCM + 8192 if source else TTS_BYTES
    err = 422 if source else 502
    # Read PCM, not recorder metadata, and reconstruct a plain WAV before use.
    try:
        if not 45 <= len(blob) <= cap or blob[:4]!=b"RIFF" or blob[8:12]!=b"WAVE":
            raise ValueError
        if struct.unpack_from("<I",blob,4)[0]!=len(blob)-8:raise ValueError
        pos=12;fmt=None;pcm=None
        while pos<len(blob):
            if pos+8>len(blob):raise ValueError
            tag=blob[pos:pos+4];length=struct.unpack_from("<I",blob,pos+4)[0]
            start=pos+8;end=start+length;pos=end+(length%2)
            if pos>len(blob):raise ValueError
            if tag==b"fmt ":
                if fmt is not None or length not in (16,18):raise ValueError
                fmt=struct.unpack_from("<HHIIHH",blob,start)
                if length==18 and blob[start+16:end]!=b"\0\0":raise ValueError
            elif tag==b"data":
                if fmt is None or pcm is not None or length%2:raise ValueError
                pcm=memoryview(blob)[start:end]
        if fmt!=(1,1,16000,32000,2,16) or pcm is None or not 0<len(pcm)<=32000*(MAX_SECONDS if source else 100):
            raise ValueError
        out=io.BytesIO()
        with wave.open(out,"wb") as clip:
            clip.setnchannels(1);clip.setsampwidth(2);clip.setframerate(16000)
            clip.writeframes(pcm)
        return out.getvalue()
    except (struct.error, EOFError, wave.Error, ValueError, OverflowError):
        raise HTTPException(err, "Invalid 16 kHz mono 16-bit PCM WAV, duration or byte count.") from None


def _client():
    return httpx.AsyncClient(timeout=httpx.Timeout(12.0, connect=4.0), follow_redirects=False)


async def _json(url: str, key: str, *, cap=180_000, **kw) -> dict:
    headers = {"api-subscription-key": key} if url.startswith(SARVAM + "/") else {"Authorization": f"Bearer {key}"}
    try:
        async with asyncio.timeout(16), _client() as client:
            async with client.stream("POST", url, headers=headers, **kw) as resp:
                if resp.status_code != 200:
                    raise HTTPException(503, "Provider unavailable or credentials/quota declined. No result confirmed.")
                content_type=resp.headers.get("content-type","").split(";",1)[0].strip().lower()
                if content_type!="application/json" and not (content_type.startswith("application/") and content_type.endswith("+json")):
                    raise ValueError
                raw = bytearray()
                async for piece in resp.aiter_bytes():
                    if len(raw) + len(piece) > cap: raise ValueError
                    raw.extend(piece)
                obj = json.loads(raw)
                if not isinstance(obj, dict): raise ValueError
                return obj
    except HTTPException:
        raise
    except (httpx.HTTPError, OSError, TimeoutError, ValueError, UnicodeError, RecursionError):
        raise HTTPException(503, "Provider did not return a usable result. No action was taken.") from None


def _txt(value) -> str:
    if not isinstance(value, str) or not 0 < len(value.strip()) <= 2500:
        raise HTTPException(502, "Provider returned no usable transcript.")
    return value.strip()


@router.post("/api/sessions/{sid}/audio/transcribe")
async def transcribe(sid: str, request: Request):
    _actor(request)
    start = _session(sid)
    key = _credential("sarvam")
    if request.headers.get("content-type", "").split(";")[0].lower() not in {"audio/wav", "audio/x-wav", "audio/wave"}:
        raise HTTPException(415, "Send a raw audio/wav body.")
    raw = bytearray()
    try:
        async with asyncio.timeout(30):
            async for piece in request.stream():
                if len(raw) + len(piece) > MAX_PCM + 8192: raise HTTPException(413, "Recording exceeds 25 seconds.")
                raw.extend(piece)
    except TimeoutError:
        raise HTTPException(408,"Recording upload timed out.") from None
    wavefile = _wav(bytes(raw), source=True)
    async with _budget(sid):
        _session(sid)
        res = await _permitted(sid,"voice",start,lambda:_json(SARVAM + "/speech-to-text", key,
            files={"file": ("synthetic.wav", wavefile, "audio/wav")},
            data={"model": "saaras:v4", "mode": "codemix", "language_code": "unknown"}))
        end = _session(sid)
        if end.get("generation") != start.get("generation"):
            raise HTTPException(409, "Recording is no longer current.")
    return {"text": _txt(res.get("transcript")), "language": _language(res.get("language_code")),
            "provider": "sarvam", "final": True, "committed": False}


def _spoken(state: dict, gen: int) -> dict:
    if gen != state.get("generation"):
        raise HTTPException(409, "Reply has been superseded.")
    item = next((x for x in reversed(state.get("history", [])) if x.get("role")=="assistant"
                 and x.get("generation")==gen), None)
    receipt = state.get("playback", {}).get(str(gen))
    if isinstance(receipt,dict): receipt=receipt.get("status")
    if not item or receipt not in {"selected", "playing"} or not state.get("_current_behavior_permitted", True):
        raise HTTPException(409, "Reply is no longer available for playback.")
    return item


@router.post("/api/sessions/{sid}/audio/speak")
async def speak(sid: str, body: Generation, request: Request):
    _actor(request)
    s = _session(sid)
    msg = _spoken(s, body.generation)
    if not isinstance(msg.get("text"), str) or not 0 < len(msg["text"]) <= 1600:
        raise HTTPException(409, "No eligible verified response text.")
    if msg.get("safety") or any(k in str(msg.get("act", "")).lower() for k in ("urgent","safety","emergency","crisis")):
        raise HTTPException(409, "Safety audio must stay local.")
    key = _credential("sarvam")
    lang = _language(msg.get("lang", s.get("language", "en-IN")))
    async with _budget(sid):
        res = await _permitted(sid,"voice",s,lambda:_json(SARVAM + "/text-to-speech", key, cap=5_400_000, json={
            "model":"bulbul:v4-flash", "text":msg["text"], "language_code":lang,
            "output_audio_codec":"wav", "speech_sample_rate":16000}))
        _spoken(_session(sid),body.generation)
    try:
        a = res["audios"]
        if not isinstance(a, list) or len(a)!=1 or not isinstance(a[0],str): raise ValueError
        data = _wav(base64.b64decode(a[0],validate=True), source=False)
    except (KeyError,ValueError,TypeError):
        raise HTTPException(502,"Provider returned unusable audio.") from None
    # No 'played' receipt: only the browser can report what playback actually did.
    return Response(data, media_type="audio/wav", headers={"Cache-Control":"no-store","X-Disha-Generation":str(body.generation)})


def _safe_phrase(text: str) -> str|None:
    v = re.sub(r"['’]", "", text.lower())
    if len(v)>180 or not re.fullmatch(r"[a-z ,.!?]+",v): return None
    words = re.findall(r"[a-z]+", v)
    if not 2<=len(words)<=24 or any(w not in ROUTINE_WORDS for w in words): return None
    return " ".join(words)


async def select_clarification(phrase: str,key: str) -> str:
    # The output enum, not model-generated prose, is the full authority.
    options=list(CLARIFICATIONS)
    schema={"type":"object","additionalProperties":False,"properties":{"intent":{"type":"string","enum":options}},"required":["intent"]}
    r=await _json(OPENAI,key,json={"model":"gpt-5.4-mini","store":False,"reasoning":{"effort":"none"},
        "instructions":"Select the closest routine conversation repair act for this synthetic phrase. If unclear choose unknown. Do not infer health conditions or perform actions.",
        "input":phrase, "max_output_tokens":120,
        "text":{"format":{"type":"json_schema","name":"routine_intent","strict":True,"schema":schema}}})
    if r.get("status")!="completed": return "unknown"
    try:
        outputs=[p for m in r["output"] if m.get("type")=="message" and m.get("role")=="assistant"
                 for p in m.get("content",[])]
        if len(outputs)!=1 or outputs[0].get("type")!="output_text": return "unknown"
        obj=json.loads(outputs[0]["text"])
        if isinstance(obj,dict) and set(obj)=={"intent"} and obj["intent"] in options: return obj["intent"]
    except (TypeError,KeyError,ValueError,AttributeError):
        pass
    return "unknown"


@router.post("/api/sessions/{sid}/clarify")
async def clarify(sid:str,body:Generation,request:Request):
    _actor(request)
    state=_session(sid,scope="clarification")
    reply=_spoken(state,body.generation)
    if reply.get("act") not in STATE_UNKNOWN:
        raise HTTPException(409,"Only a current unanswered routine turn is eligible.")
    hist=state.get("history",[])
    q=next((m.get("text") for m in reversed(hist) if m.get("role")=="user"),None)
    phrase=_safe_phrase(q) if isinstance(q,str) else None
    if not phrase:
        return {"intent":"unknown","question":CLARIFICATIONS["unknown"],"provider":"local","authority":"clarification_only"}
    key=_credential("openai")
    async with _budget(sid):
        intent=await _permitted(sid,"clarification",state,lambda:select_clarification(phrase,key))
        _spoken(_session(sid,scope="clarification"),body.generation)
    return {"intent":intent,"question":CLARIFICATIONS[intent],"provider":"openai","authority":"clarification_only"}


def _ws_authorize(ws:WebSocket,handshake:dict):
    # Browser cannot set Authorization on WS; use first message, never URL or logs.
    origin=urlsplit(ws.headers.get("origin",""))
    if (origin.scheme!=("https" if ws.url.scheme=="wss" else "http") or
        origin.netloc.lower()!=ws.headers.get("host","").lower() or not origin.netloc):
        raise HTTPException(403,"A same-origin browser session is required.")
    if not isinstance(handshake,dict) or handshake.get("type")!="auth":
        raise HTTPException(403,"Expected voice authentication.")
    token=handshake.get("token",""); who=handshake.get("actor","operator-a")
    if not isinstance(token,str) or len(token)>512 or not isinstance(who,str) or len(who)>80:
        raise HTTPException(403,"Invalid session credentials.")
    try:
        headers=[(b"host",ws.headers.get("host","").encode("ascii")),(b"x-demo-actor",who.encode("ascii"))]
        if token: headers.append((b"authorization",("Bearer "+token).encode("ascii")))
    except UnicodeError:
        raise HTTPException(403,"Invalid session credentials.") from None
    req=Request({**ws.scope,"type":"http","method":"POST","headers":headers,"scheme":origin.scheme})
    _actor(req)


def _ws_upstream(key):
    return websockets.connect(STREAM,additional_headers={"api-subscription-key":key},open_timeout=4,
                              close_timeout=1,max_size=128_000,ping_interval=None)


async def _relay(ws:WebSocket,remote,sid:str,epoch:int):
    def check_lease():
        state=_session(sid)
        if (state.get("scope_epochs") or {}).get("voice",0)!=epoch:
            raise HTTPException(403,"Stream permission changed. Start a new utterance.")
    check_lease()
    await remote.send('{"event":"speech_start"}')
    await ws.send_json({"type":"ready","sample_rate":16000,"codec":"pcm_s16le","max_seconds":MAX_SECONDS})
    done_sending=asyncio.Event()
    async def send_up():
        total=0
        while True:
            m=await ws.receive()
            if m["type"]=="websocket.disconnect": raise WebSocketDisconnect()
            if m.get("bytes") is not None:
                piece=m["bytes"]
                if not 0<len(piece)<=32_000 or len(piece)%2: raise ValueError
                total+=len(piece)
                if total>MAX_PCM: raise HTTPException(413,"Voice recording limit reached.")
                check_lease()
                await remote.send(piece)
            elif m.get("text") is not None:
                if len(m["text"])>100 or json.loads(m["text"])!={"type":"flush"} or not total: raise ValueError
                check_lease()
                await remote.send('{"event":"flush"}')
                done_sending.set()
                return
            else: raise ValueError
    async def receive_down():
        async for wire in remote:
            check_lease()
            event=json.loads(wire);typ=event.get("event")
            if typ=="error": raise HTTPException(503,"Speech service could not complete this utterance.")
            if typ in {"transcript.partial","transcript.final"}:
                text=event.get("text")
                if not text and typ=="transcript.partial": continue
                lang=_language(event.get("language"),allow_unknown=typ=="transcript.partial")
                await ws.send_json({"type":"partial" if typ=="transcript.partial" else "final","text":_txt(text),"language":lang})
                if typ=="transcript.final":return
        raise HTTPException(503,"Speech connection ended without a final transcript.")
    sender=asyncio.create_task(send_up());listener=asyncio.create_task(receive_down())
    try:
        complete,_=await asyncio.wait((sender,listener),return_when=asyncio.FIRST_COMPLETED)
        for t in complete:t.result()
        if listener not in complete:
            await asyncio.wait_for(listener,12)
        if done_sending.is_set():
            await remote.send('{"event":"end"}')
            # Best-effort usage acknowledgement after the one final transcript.
            # Never allow receipt wait to block the browser's result.
            with suppress(TimeoutError,StopAsyncIteration,ConnectionClosed):
                async with asyncio.timeout(0.6):
                    async for wire in remote:
                        if json.loads(wire).get("event")=="session.end":break
    finally:
        for t in (sender,listener):t.cancel()
        await asyncio.gather(sender,listener,return_exceptions=True)


@router.websocket("/api/sessions/{sid}/audio/stream")
async def stream(ws:WebSocket,sid:str):
    await ws.accept()
    try:
        raw=await asyncio.wait_for(ws.receive_text(),4)
        if len(raw)>900: raise ValueError
        _ws_authorize(ws,json.loads(raw))
        start=_session(sid);key=_credential("sarvam")
        async def connect_and_relay():
            async with _ws_upstream(key) as remote:await _relay(ws,remote,sid,(start.get("scope_epochs") or {}).get("voice",0))
        async with _budget(sid),asyncio.timeout(36):
            await _permitted(sid,"voice",start,connect_and_relay)
        await ws.close(code=1000)
    except WebSocketDisconnect:
        return
    except Exception as exc:
        # Never echo provider exception bodies, tokens or raw transcripts.
        detail=exc.detail if isinstance(exc,HTTPException) else "Live audio failed. Reconnect or use typed input."
        with suppress(Exception):
            await ws.send_json({"type":"error","detail":str(detail)})
            await ws.close(code=1008 if isinstance(exc,HTTPException) and exc.status_code in (401,403) else 1011)
