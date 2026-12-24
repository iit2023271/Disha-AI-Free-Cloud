"""Fetch pinned inference artifacts during installation. Fail closed on size or digest mismatch."""

import hashlib
import os
from pathlib import Path
import sys
import tempfile
import urllib.request

CHAT = "Qwen3-1.7B-Q4_K_M.gguf"
W = "Systran/faster-whisper-small/resolve/536b0662742c02347bc0e980a01041f333bce120/"
Q = "unsloth/Qwen3-1.7B-GGUF/resolve/d7f544eead698dbd1f15126ef60b45a1e1933222/"
FILES = {
    CHAT: (Q, 1107409472, "b139949c5bd74937ad8ed8c8cf3d9ffb1e99c866c823204dc42c0d91fa181897"),
    "whisper/model.bin": (
        W,
        483546902,
        "3e305921506d8872816023e4c273e75d2419fb89b24da97b4fe7bce14170d671",
    ),
    "whisper/config.json": (
        W,
        2370,
        "b55496ac7940a7ae47d2c01eab40edfd8701feec1229d9cce3b40014383fb828",
    ),
    "whisper/tokenizer.json": (
        W,
        2203239,
        "fb7b63191e9bb045082c79fd742a3106a12c99513ab30df4a0d47fa6cb6fd0ab",
    ),
    "whisper/vocabulary.txt": (
        W,
        459861,
        "34ce3fe1c5041027b3f8d42912270993f986dbc4bb34cf27f951e34a1e453913",
    ),
}


T = "dropbox-dash/faster-whisper-large-v3-turbo/resolve/0a363e9161cbc7ed1431c9597a8ceaf0c4f78fcf/"
TURBO = {
    CHAT: FILES[CHAT],
    "turbo/config.json": (
        T,
        2263,
        "b0253ea6c0d3bea6b1e19e91a02acfd3b53f4467362efcb5a3e6b16c9b3a9b7e",
    ),
    "turbo/preprocessor_config.json": (
        T,
        340,
        "7ccc62c6f2765af1f3b46c00c9b5894426835a05021c8b9c01eecb6dfb542711",
    ),
    "turbo/tokenizer.json": (
        T,
        2710337,
        "297b13372ac43916285644fb9687add3cc62ee2a1adb60da3dc25cc94c1871fd",
    ),
    "turbo/vocabulary.json": (
        T,
        1068114,
        "c69260f2ab26d659b7c398f9a2b2b48ed0df16c3b47d7326782fd9cba71690c1",
    ),
    "turbo/model.bin": (
        T,
        1617884929,
        "e76620f83d5f5b69efd3d87e3dc180c1bd21df9fbebacfd4335e5e1efcc018da",
    ),
}


def speech_folder():
    name = os.getenv("DISHA_SPEECH_MODEL", "small")
    if name not in ("small", "turbo"):
        raise ValueError("Choose small or turbo for DISHA_SPEECH_MODEL")
    return "turbo" if name == "turbo" else "whisper"


def valid(path, name):
    _, size, digest = (TURBO if name.startswith("turbo/") else FILES)[name]
    if not path.is_file() or path.stat().st_size != size:
        return False
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest() == digest


def verify(root, download=False):
    for name, (prefix, size, _) in (TURBO if speech_folder() == "turbo" else FILES).items():
        target = Path(root) / name
        if valid(target, name):
            continue
        if not download:
            raise ValueError("Missing or unverified " + name)
        target.parent.mkdir(parents=True, exist_ok=True)
        print("Fetching", name, flush=True)
        with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
            staged = Path(tmp) / "incoming"
            url = "https://huggingface.co/" + prefix + target.name
            with urllib.request.urlopen(url, timeout=180) as response, staged.open("wb") as dest:
                if not response.url.startswith("https://"):
                    raise ValueError("Insecure redirect")
                while chunk := response.read(1024 * 1024):
                    if dest.tell() + len(chunk) > size:
                        raise ValueError("Model too large")
                    dest.write(chunk)
            if not valid(staged, name):
                raise ValueError("Invalid model file " + name)
            os.replace(staged, target)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("Specify a private model directory")
    verify(sys.argv[1], download=True)
    print("Verified voice and dialogue models.")
