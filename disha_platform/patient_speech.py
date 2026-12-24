"""Bounded, offline English speech-to-editable-text. Never commits a turn.

Input is a complete canonical 16-kHz mono PCM16 RIFF/WAV. There is no
vocabulary matching to Disha topics and no approved list of caller sentences.
PocketSphinx decodes against its general English language model and dictionary.
The result may be incorrect even for ordinary words. In particular it is not
a safe source for a drug, number or urgent event without independent checking.
No audio files, subprocesses, network calls, provider keys, or persistent ASR
objects are used here. Install the optional speech package before using this.
"""
from __future__ import annotations
import array
import importlib.util
import math
import struct
import sys
import threading
import time

RATE = 16000
MIN_SAMPLES = RATE // 4
MAX_SECONDS = 12
MAX_SAMPLES = RATE * MAX_SECONDS
MAX_WAV_BYTES = MAX_SAMPLES * 2 + 44
# Bound CPU/RAM consumed by model creation and decode on each service process.
# Horizontally scaled deployments should isolate ASR workers; this local guard
# does not claim fleet-wide admission, a clinical SLO or guaranteed accuracy.
_SLOTS = threading.BoundedSemaphore(1)

class SpeechProblem(Exception):
    """Client-safe reason. No original bytes/decoder output in exceptions."""
    def __init__(self, code, status=422):
        super().__init__(code)
        self.code = code
        self.status = status

def capabilities():
    installed = importlib.util.find_spec("pocketsphinx") is not None
    return {"available":installed, "installed":installed, "mode":"offline_cpu",
            "engine":"PocketSphinx", "language":"en-US", "format":"audio/wav",
            "sample_rate":RATE, "channels":1, "sample_bits":16,
            "max_seconds":MAX_SECONDS, "max_bytes":MAX_WAV_BYTES,
            "network_provider":False, "commits_turn":False,
            "note":"English only. Inspect and edit the transcript before sending. Typed input is always available."}

def _pcm(wav):
    if not isinstance(wav,bytes):raise SpeechProblem("wav_bytes_required")
    if len(wav)>MAX_WAV_BYTES:raise SpeechProblem("audio_too_large",413)
    if len(wav)<44:raise SpeechProblem("invalid_wav")
    # Canonical layout expected from the browser PCM encoder. Do not accept
    # compressed audio, metadata, arbitrary chunks or trailing data.
    if (wav[:4]!=b"RIFF" or wav[8:12]!=b"WAVE" or wav[12:16]!=b"fmt " or
            wav[36:40]!=b"data"):
        raise SpeechProblem("wav_pcm16_mono_16000_required")
    riff_size=struct.unpack_from("<I",wav,4)[0]
    fields=struct.unpack_from("<IHHIIHH",wav,16)
    data_size=struct.unpack_from("<I",wav,40)[0]
    if fields!=(16,1,1,RATE,RATE*2,2,16):
        raise SpeechProblem("wav_pcm16_mono_16000_required")
    if riff_size!=len(wav)-8 or data_size!=len(wav)-44 or data_size%2:
        raise SpeechProblem("invalid_wav_size")
    if data_size//2<MIN_SAMPLES:raise SpeechProblem("audio_too_short")
    raw=wav[44:]
    # Mean-centering makes DC offsets (including a constant nonzero sample) silent.
    # This is a no-signal guard, not a speech detector or an accuracy threshold.
    amps=array.array("h");amps.frombytes(raw)
    if sys.byteorder!="little":amps.byteswap()
    n=len(amps); mean=sum(amps)/n
    if max(amps)-min(amps)<32 or math.sqrt(sum((v-mean)**2 for v in amps)/n)<12:
        raise SpeechProblem("no_speech_detected")
    return raw

def transcribe_local(audio_bytes: bytes) -> dict:
    if not _SLOTS.acquire(blocking=False):
        raise SpeechProblem("speech_busy_try_again",429)
    try:
        raw=_pcm(audio_bytes)
        try:
            from pocketsphinx import Decoder
        except (ImportError,OSError):
            raise SpeechProblem("offline_speech_not_installed",503) from None
        start=time.perf_counter()
        try:
            # A fresh model instance avoids carrying previous callers' utterance
            # state or adaptive history. Assets are resolved locally from wheel.
            decoder=Decoder(samprate=RATE,loglevel="ERROR")
            decoder.start_utt()
            decoder.process_raw(raw,no_search=False,full_utt=True)
            decoder.end_utt()
            hyp=decoder.hyp()
            transcript=(hyp.hypstr or "").strip() if hyp is not None else ""
        except (RuntimeError,ValueError,OSError):
            raise SpeechProblem("offline_decoder_unavailable",503) from None
        if not transcript or transcript in {"<sil>","<s>","</s>"}:
            raise SpeechProblem("no_speech_detected")
        return {"transcript":transcript, "language":"en-US", "engine":"PocketSphinx",
                "committed":False, "confirmation_required":True,"stored_audio":False,
                "audio_ms":len(raw)*1000//(RATE*2),
                "decode_ms":round((time.perf_counter()-start)*1000),
                "notice":"Review the words, including negatives, names and numbers, before sending."}
    finally:
        _SLOTS.release()
