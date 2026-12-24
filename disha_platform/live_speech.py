"""One authenticated utterance at a time. No transcript is a memory write."""

from pathlib import Path
import re
import threading
import time
from disha import safety
from . import conversation_context, followups, language, patient, patient_speech, records
from .storage import DomainError


def eligible(svc, cookie, sid, version):
    db = svc.store
    with db.tx(False) as c:
        a, r = patient._who(db, c, cookie)
        if not sid or r["active_session"] != sid:
            raise DomainError("open_checkin_required", 403)
        s = db._session(c, a, sid)
        if s["state"] != "open" or str(s["version"]) != str(version):
            raise DomainError("recording_no_longer_current", 409)
        if not db._allowed(c, a, r["subject_id"], "contact"):
            raise DomainError("contact_preference_off", 403)
        meta = c.one(
            "SELECT last_fragment,local_hold,verified,ai_optin FROM dg_sessions WHERE tenant_id=? AND session_id=?",
            (a.tenant_id, sid),
        )
        if (
            not meta["verified"]
            or meta["local_hold"]
            or records.flagged(c, a.tenant_id, r["subject_id"], "urgent")
        ):
            raise DomainError("voice_paused", 409)
        base = (sid, s["version"], meta["last_fragment"])
        return (*base, meta["ai_optin"]) if getattr(svc, "workers_ai", None) else base


def needs_review(text):
    # Never treat an unreviewed yes, consent, clinical number or memory update as permission.
    return bool(
        not text
        or re.search(
            r"\d|[%₹$]|\b(?:yes|no|okay|haan|nahi|save|remember|forget|delete|send|agree|stop|cancel|share|doctor|mg|dose|pill|medicine|insulin)\b|दवा|हाँ|नहीं|बंद",
            text,
            re.I,
        )
        or conversation_context.choice(text)
        or safety.contact_intent(text)
        or safety.wrong_speaker(text)
        or safety.recording_declined(text)
        or language.intents(text.lower())
        or followups.intent(text)[0] in ("profile", "journal", "recall", "latest", "summary")
    )


class Recognizer:
    def __init__(self, root, threads):
        from faster_whisper import WhisperModel
        from scripts.setup_live import speech_folder

        self.turbo = speech_folder() == "turbo"

        self.engine = WhisperModel(
            str(Path(root) / speech_folder()),
            device="cpu",
            compute_type="int8",
            cpu_threads=threads,
            local_files_only=True,
        )
        self.slot = threading.Lock()

    def decode(self, samples, language_hint=None):
        # Show code-switching orthography without biasing towards patient facts,
        # symptoms, names, or medication. Never use another speaker's transcript.
        mixed = self.turbo and language_hint == "hi"
        segments, info = self.engine.transcribe(
            samples,
            language=language_hint,
            initial_prompt="हम Hindi और English दोनों में बात करते हैं। आज का topic क्या है?"
            if mixed
            else None,
            beam_size=3,
            temperature=0.0,
            condition_on_previous_text=False,
            without_timestamps=True,
        )
        parts = list(segments)
        text = " ".join(x.text.strip() for x in parts).strip()
        uncertain = (
            not parts
            or info.language not in ("en", "hi")
            or any(
                x.avg_logprob < -0.55 or x.no_speech_prob > 0.35 or x.compression_ratio > 2.1
                for x in parts
            )
        )
        return text, info.language, uncertain

    def hear(self, data, hint):
        import numpy as np

        if hint not in ("auto", "en", "hi"):
            raise DomainError("invalid_language", 422)
        try:
            raw = patient_speech._pcm(data)
        except patient_speech.SpeechProblem as exc:
            raise DomainError(exc.code, exc.status) from None
        if not self.slot.acquire(False):
            raise DomainError("speech_busy_try_again", 429)
        try:
            try:
                text, lang, uncertain = self.decode(
                    np.frombuffer(raw, dtype="<i2").astype("float32") / 32768,
                    None if hint == "auto" else hint,
                )
            except Exception:
                raise DomainError("speech_unavailable", 503) from None
            if not text or len(text) > 1800:
                raise DomainError("no_speech_detected", 422)
            return {
                "text": text,
                "language": lang,
                "requires_confirmation": hint != "en"
                or lang != "en"
                or bool(re.search(r"[\u0900-\u097f]", text))
                or uncertain
                or needs_review(text),
                "committed": False,
            }
        finally:
            self.slot.release()


class OnDemandSpeech:
    """Reserve the recognizer only when needed. An ASR outage must not take chat down."""

    def __init__(self, root, threads, factory=Recognizer):
        self.root = root
        self.threads = threads
        self.factory = factory
        self.engine = None
        self.lock = threading.Lock()
        self.retry_at = 0.0

    @property
    def status(self):
        if self.engine is not None:
            return "loaded"
        if self.retry_at > time.monotonic():
            return "temporarily unavailable"
        return "on demand"

    def hear(self, data, hint):
        if hint not in ("auto", "en", "hi"):
            raise DomainError("invalid_language", 422)
        # Reject malformed or silent clips before allocating resources.
        if self.engine is None:
            try:
                patient_speech._pcm(data)
            except patient_speech.SpeechProblem as exc:
                raise DomainError(exc.code, exc.status) from None
        if not self.lock.acquire(False):
            raise DomainError("speech_busy_try_again", 429)
        try:
            if time.monotonic() < self.retry_at:
                raise DomainError("speech_unavailable", 503)
            try:
                if self.engine is None:
                    self.engine = self.factory(self.root, self.threads)
                return self.engine.hear(data, hint)
            except DomainError as exc:
                if exc.status < 500:
                    raise
            except (MemoryError, OSError, RuntimeError, ValueError, ImportError):
                pass
            self.engine = None
            self.retry_at = time.monotonic() + 60
            raise DomainError("speech_unavailable", 503)
        finally:
            self.lock.release()
