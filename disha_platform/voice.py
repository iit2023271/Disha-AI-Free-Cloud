"""In-memory synthetic transcript transport. No microphones, audio or real patients.

A connection owns its stream; reconnect starts a distinct stream, never replays
old playback or claims a durable handoff. Replica limits are explicitly local.
"""
from __future__ import annotations
from collections import Counter, deque
from dataclasses import dataclass
from threading import Lock
from typing import Protocol
import time
import uuid

from disha.safety import screen

# Fixed fictional phrases allow demonstrating provider revisions, code switching,
# wrong-speaker and consent revocation without accepting free-form health data.
FIXTURES = {
    "check_in": "I'm here for my scheduled synthetic check-in.",
    "night_shift": "I work the night shift.",
    "hindi_check_in": "Haan, main check-in ke liye ready hoon.",
    "breathing_interim": "I cannot breathe.",
    "breathing_hindi": "सांस नहीं आ रही",
    "corrected_interim": "I was reading a training example.",
    "ambiguous": "My chest",
    "fragment": "hurts",
    "wrong_speaker": "This is her sister.",
    "revoke": "Please stop recording.",
    "silence": "",
}
ROLES = frozenset({"admin", "operator", "clinician", "reviewer", "coach", "support"})
class ProtocolError(Exception):
    """A stable, non-sensitive error code, never reflects the input."""
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)

@dataclass(frozen=True)
class Limits:
    total: int = 48
    per_tenant: int = 12
    reserved: int = 2
    idle_seconds: float = 30.0
    lifetime_seconds: float = 300.0
    frames: int = 512
    max_frame_bytes: int = 1024
    auth_seconds: float = 5.0
    def __post_init__(self):
        if not (0 < self.reserved < self.per_tenant <= self.total):
            raise ValueError("need 0 < reserved < per_tenant <= total")
        if min(self.frames, self.idle_seconds, self.lifetime_seconds, self.auth_seconds, self.max_frame_bytes) <= 0:
            raise ValueError("limits must be positive")

class Admission:
    """Replica-wide gate; a second gate prevents one tenant monopolizing slots."""
    def __init__(self, limits: Limits):
        self.limits = limits
        self.active: dict[str,str] = {}
        self.per_tenant = Counter()
        self.lock = Lock()
    def take(self, tenant: str, priority: bool = False) -> str:
        with self.lock:
            reserve = 0 if priority else self.limits.reserved
            if len(self.active) >= self.limits.total - reserve or self.per_tenant[tenant] >= self.limits.per_tenant - reserve:
                raise ProtocolError("replica_busy")
            key = uuid.uuid4().hex
            self.active[key] = tenant
            self.per_tenant[tenant] += 1
            return key
    def give_back(self, key: str):
        with self.lock:
            tenant = self.active.pop(key, None)
            if tenant is not None:
                self.per_tenant[tenant] -= 1
                if not self.per_tenant[tenant]:
                    del self.per_tenant[tenant]

class TranscriptAdapter(Protocol):
    def decode_fixture(self, name: str) -> str: ...

class FictionalAdapter:
    def decode_fixture(self, name: str) -> str:
        if not isinstance(name,str) or name not in FIXTURES:
            raise ProtocolError("unknown_fixture")
        return FIXTURES[name]

def valid_int(value, lo=1):
    return type(value) is int and lo <= value <= 2**31 - 1

class Stream:
    """Exactly one reader/writer. Frames commit only after validation."""
    def __init__(self, limits: Limits, *, clock=time.monotonic, adapter=None):
        self.clock = clock
        self.born = self.last = clock()
        self.limits = limits
        self.adapter = adapter or FictionalAdapter()
        self.seq = 0
        self.turn = 1
        self.revision = 0
        self.generation = 0
        self.playable = False
        self.held = False
        self.closed = False
        self.recent = deque(maxlen=1)
    def remaining(self):
        now = self.clock()
        return min(self.born + self.limits.lifetime_seconds - now,
                   self.last + self.limits.idle_seconds - now)
    def close(self):
        self.closed = True
        self.playable = False
        self.recent.clear()
    def advance(self, frame):
        if self.closed:
            raise ProtocolError("stream_closed")
        if self.remaining() <= 0 or self.seq >= self.limits.frames:
            self.close()
            raise ProtocolError("stream_expired")
        if not isinstance(frame, dict) or not valid_int(frame.get("seq")) or frame["seq"] != self.seq + 1:
            raise ProtocolError("unexpected_sequence")
        kind = frame.get("type")
        extra = {
            "partial":{"turn","revision","fixture"}, "final":{"turn","revision","fixture"},
            "interrupt":set(), "playback_done":{"generation"}, "close":set(),
        }
        if not isinstance(kind,str) or kind not in extra or set(frame) != {"seq","type"} | extra[kind]:
            raise ProtocolError("invalid_frame")
        result = {"type":"ack", "seq":frame["seq"], "dispatch_confirmed":False}
        if kind in ("partial","final"):
            t, rev = frame["turn"], frame["revision"]
            if not valid_int(t) or not valid_int(rev) or t != self.turn or rev != self.revision + 1:
                raise ProtocolError("stale_transcript")
            text = self.adapter.decode_fixture(frame["fixture"])
            sig = screen(text, list(self.recent), active=self.held)
            self.revision = rev
            self.generation += 1  # any new utterance supersedes playback immediately
            self.playable = False
            if sig["level"] in {"urgent","crisis"}:
                self.held = True
            if frame["fixture"] in ("wrong_speaker","revoke"):
                action = "stop_private_session"
                self.close()
            elif self.held:
                action = "stop_routine_unconfirmed_handoff"
            elif sig["level"] == "uncertain":
                action = "pause_for_clarification"
            elif kind == "partial":
                action = "listening"
            else:
                action = "synthetic_turn_received"
                self.playable = bool(text)
            if kind == "final" and not self.closed:
                self.recent.append(text)
                self.turn += 1
                self.revision = 0
            result.update(action=action, hold=self.held, level=sig["level"])
        elif kind == "interrupt":
            self.generation += 1
            self.playable = False
            result["action"] = "cancel_playback"
        elif kind == "playback_done":
            gen = frame["generation"]
            if not valid_int(gen) or gen != self.generation or not self.playable:
                raise ProtocolError("stale_playback")
            self.playable = False
            result["action"] = "synthetic_playback_ack"
        else:
            self.close()
            result["action"] = "closed"
        self.seq += 1
        self.last = self.clock()
        result.update(generation=self.generation, next_turn=self.turn, closed=self.closed)
        return result
