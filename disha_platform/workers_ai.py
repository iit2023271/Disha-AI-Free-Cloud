"""Cloudflare Workers AI on the Free plan. No model response is a tool execution."""

import base64
from collections import deque
import json
import os
import re
import threading
import time

import httpx

from . import companion, patient_speech
from .storage import DomainError

CHAT = "@cf/meta/llama-3.3-70b-instruct-fp8-fast"
VOICE = "@cf/openai/whisper-large-v3-turbo"
MODE = "workers-ai-llama-3.3"
SCOPES = {
    "save": ("note:", "profile:", "support:"),
    "preference": ("profile:", "support:"),
    "lookup": ("read:", "support:"),
}


class Gateway:
    """Keep the provider address fixed. No cookies, credentials or caller URLs from requests."""

    def __init__(self, account, token, *, transport=None, clock=time.monotonic):
        if not re.fullmatch(r"[a-fA-F0-9]{32}", account) or not re.fullmatch(
            r"[A-Za-z0-9_.-]{30,256}", token
        ):
            raise RuntimeError("Configure the Cloudflare account ID and a scoped Workers AI token")
        self.url = f"https://api.cloudflare.com/client/v4/accounts/{account}/ai/run/"
        self.client = httpx.Client(
            headers={"Authorization": "Bearer " + token},
            timeout=httpx.Timeout(14, connect=4, pool=1),
            follow_redirects=False,
            trust_env=False,
            transport=transport,
            limits=httpx.Limits(max_connections=3, max_keepalive_connections=2),
        )
        self.clock = clock
        self.guard = threading.Lock()
        self.requests = deque()
        self.paused = {}
        self.slot = threading.BoundedSemaphore(2)
        self.next_check = 0
        self.last_error = {}

    @property
    def status(self):
        return "temporarily unavailable" if self.unavailable(VOICE) else "cloudflare"

    def unavailable(self, model=CHAT):
        with self.guard:
            now = self.clock()
            return self.paused.get(model, 0) > now or (
                len(self.requests) >= 30 and self.requests[0] > now - 60
            )

    def check(self):
        """One explicit operator probe with a fixed, fictional message. No patient context."""
        now = self.clock()
        with self.guard:
            if now < self.next_check:
                raise DomainError("check_later", 429)
            self.next_check = now + 60
        try:
            result = self.run(
                CHAT,
                {
                    "messages": [{"role": "user", "content": "Reply with the word hello."}],
                    "max_tokens": 8,
                    "temperature": 0,
                    "stream": False,
                },
            )
            line = result.get("response")
            return "connected" if isinstance(line, str) and line.strip() else "unexpected_reply"
        except DomainError as error:
            if self.last_error.get(CHAT) in (401, 403):
                return "credentials"
            return "limited" if error.status == 429 else "unavailable"

    def run(self, model, payload):
        now = self.clock()
        with self.guard:
            while self.requests and self.requests[0] <= now - 60:
                self.requests.popleft()
            if len(self.requests) >= 30 or self.paused.get(model, 0) > now:
                raise DomainError("ai_busy", 429)
            self.requests.append(now)
        try:
            # No retries. A request of uncertain outcome may already count toward quota.
            with self.client.stream("POST", self.url + model, json=payload) as r:
                r.raise_for_status()
                body = bytearray()
                for chunk in r.iter_bytes():
                    if len(body) + len(chunk) > 262144:
                        raise ValueError()
                    body.extend(chunk)
            envelope = json.loads(body)
            if envelope.get("success") is not True or not isinstance(envelope.get("result"), dict):
                raise ValueError()
            return envelope["result"]
        except (httpx.HTTPError, AttributeError, ValueError, RecursionError) as exc:
            limited = isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 429
            with self.guard:
                self.last_error[model] = (
                    exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
                )
                self.paused[model] = self.clock() + (60 if limited else 15)
            raise DomainError(
                "ai_busy" if limited else "ai_unavailable", 429 if limited else 503
            ) from None

    def generate(self, item):
        task = item.get("requested_operation")
        system = {
            "save": companion.CLASSIFY_WRITE,
            "preference": companion.CLASSIFY_WRITE,
            "lookup": companion.CLASSIFY_READ,
        }.get(task, companion.SYSTEM)
        allowed = [t for t in companion.TOOLS if not task or t.startswith(SCOPES[task])]
        topics = item.get("reviewed_titles", [])
        if topics:
            system += (
                " For a clear paraphrase of one reviewed general definition, reply topic:0 "
                "for the first title, topic:1 for the next and so on. Never write the answer."
            )
            allowed += [f"topic:{i}" for i in range(len(topics))]
        system += " Allowed labels: abstain, " + ", ".join(allowed) + ". Return only one line."
        result = self.run(
            CHAT,
            {
                "messages": [
                    {"role": "system", "content": system},
                    {
                        "role": "user",
                        "content": json.dumps(item, ensure_ascii=False, separators=(",", ":")),
                    },
                ],
                "max_tokens": 90,
                "temperature": 0,
                "stream": False,
            },
        )
        line = result.get("response")
        if not isinstance(line, str) or len(line) > 256 or len(line.strip().splitlines()) != 1:
            return "abstain"
        line = line.strip()
        if line in allowed or (not task and line.startswith("talk|")):
            return line
        return "abstain"

    def hear(self, data, hint):
        if hint not in ("auto", "en", "hi"):
            raise DomainError("invalid_language", 422)
        try:
            patient_speech._pcm(data)
        except patient_speech.SpeechProblem as exc:
            raise DomainError(exc.code, exc.status) from None
        if not self.slot.acquire(False):
            raise DomainError("speech_busy_try_again", 429)
        try:
            payload = {
                "audio": base64.b64encode(data).decode("ascii"),
                "task": "transcribe",
                "condition_on_previous_text": False,
            }
            if hint != "auto":
                payload["language"] = hint
            if hint == "hi":
                payload["initial_prompt"] = "हम Hindi और English दोनों में बात करते हैं।"
            result = self.run(VOICE, payload)
            text = result.get("text")
            if not isinstance(text, str) or not text.strip() or len(text) > 1800 or "\0" in text:
                raise DomainError("no_speech_detected", 422)
            info = result.get("transcription_info")
            lang = info.get("language") if isinstance(info, dict) else None
            return {
                "text": text.strip(),
                "language": lang if lang in ("hi", "en") else hint,
                "requires_confirmation": True,
                "committed": False,
            }
        finally:
            self.slot.release()


def configure(svc):
    if not (svc.team and svc.store.pg and svc.cloud) or svc.companion or svc.encoder:
        raise RuntimeError("Workers AI requires an isolated cloud team database")
    gateway = Gateway(os.getenv("CLOUDFLARE_ACCOUNT_ID", ""), os.getenv("CLOUDFLARE_AI_TOKEN", ""))
    svc.workers_ai = gateway
    svc.companion = companion.Assistant(gateway.generate, gateway, model=MODE)
