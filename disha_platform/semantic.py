"""On-device retrieval over tool descriptions. Never embeds records or retains user text.

The encoder only nominates capabilities. It cannot supply arguments for a database
query, a factual answer, an authorization decision or a memory write.
"""

from dataclasses import dataclass
import json
import logging
from pathlib import Path
from threading import BoundedSemaphore

CATALOG = Path(__file__).resolve().parents[1] / "fixtures" / "platform" / "tools.json"
log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Match:
    tool: str
    score: float
    margin: float


class Encoder:
    def __init__(self, folder):
        from scripts.setup_language import valid, FILES
        import numpy as np
        import onnxruntime as ort
        from tokenizers import Tokenizer

        folder = Path(folder)
        if not all(valid(folder / Path(name).name, name) for name in FILES):
            raise ValueError("Missing or unverified language files")
        self.np = np
        self.tokenizer = Tokenizer.from_file(str(folder / "tokenizer.json"))
        self.tokenizer.enable_truncation(max_length=128)
        self.tokenizer.enable_padding(pad_id=1, pad_token="<pad>")
        config = ort.SessionOptions()
        config.intra_op_num_threads = 2
        config.inter_op_num_threads = 1
        config.add_session_config_entry("session.intra_op.allow_spinning", "0")
        self.model = ort.InferenceSession(
            str(folder / "model_quantized.onnx"),
            sess_options=config,
            providers=["CPUExecutionProvider"],
        )
        self.gate = BoundedSemaphore(2)
        catalog = json.loads(CATALOG.read_text(encoding="utf8"))
        pairs = [(tool, phrase) for tool, phrases in catalog.items() for phrase in phrases]
        self.tools = [k for k, _ in pairs]
        self.index = np.vstack(
            [self.encode([p for _, p in pairs[i : i + 8]]) for i in range(0, len(pairs), 8)]
        )

    def encode(self, strings):
        np = self.np
        tokens = self.tokenizer.encode_batch(["query: " + s for s in strings])
        ids = np.array([t.ids for t in tokens], dtype=np.int64)
        mask = np.array([t.attention_mask for t in tokens], dtype=np.int64)
        (out,) = self.model.run(
            None, {"input_ids": ids, "attention_mask": mask, "token_type_ids": np.zeros_like(ids)}
        )
        vectors = (out * mask[:, :, None]).sum(axis=1)
        return vectors / np.maximum(np.linalg.norm(vectors, axis=1, keepdims=True), 1e-10)

    def rank(self, text):
        scores = self.index @ self.encode([text])[0]
        grouped = {}
        for key, score in zip(self.tools, scores):
            grouped[key] = max(float(score), grouped.get(key, -1.0))
        return sorted(grouped.items(), key=lambda item: -item[1])

    def propose(self, text, *, recall=False):
        if not 5 <= len(text.strip()) <= 320 or not self.gate.acquire(blocking=False):
            return None
        try:
            ranked = self.rank(text)
            # For an explicit lookup, compare the leading read with other
            # reads, abstention and safety. A nearby help article must not
            # veto a clear read, nor can filtering promote a lower-ranked read.
            if recall and ranked[0][0].startswith("read:"):
                ranked = [
                    entry
                    for entry in ranked
                    if entry[0].startswith(("read:", "support:")) or entry[0] == "other"
                ]
            (tool, score), (_, second) = ranked[:2]
            # Cosine scores are not probabilities. Abstain on out-of-domain
            # queries and near ties. Public help returns no personal facts.
            threshold = 0.91 if tool == "help:identity" else 0.87
            if tool == "other" or score < threshold or score - second < 0.015:
                return None
            return Match(tool, score, score - second)
        except Exception:
            log.warning("Local language inference unavailable")
            return None
        finally:
            self.gate.release()


def load(folder):
    if not folder:
        return None
    try:
        return Encoder(folder)
    except Exception:
        log.warning("Could not verify and initialize the local language model. Using basic mode.")
        return None
