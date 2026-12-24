"""Create a static-only Pages output. Functions remain in the repository root."""

import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FILES = (
    "index.html",
    "patient.css",
    "followups.css",
    "call.css",
    "audio-worklet.js",
    "capture.js",
    "dashboard.js",
    "handsfree.js",
    "call.js",
    "patient.js",
    "passkeys.js",
    "care.html",
    "care.css",
    "care.js",
)


def build(dest):
    if dest.is_symlink():
        raise ValueError("Use a real output directory")
    dest.mkdir(exist_ok=True)
    for p in dest.iterdir():
        if p.is_symlink() or p.name not in (*FILES, "_headers", "_routes.json"):
            raise ValueError("Unrecognized file in the static output directory")
    for name in FILES:
        shutil.copyfile(ROOT / "web" / "patient" / name, dest / name)
    (dest / "_routes.json").write_text(
        '{"version":1,"include":["/api/*","/health/*"],"exclude":[]}', encoding="ascii"
    )
    (dest / "_headers").write_text(
        """/*
  Cache-Control: no-store
  Referrer-Policy: no-referrer
  Permissions-Policy: camera=(), microphone=(self), geolocation=()
  X-Content-Type-Options: nosniff
  X-Frame-Options: DENY
  Content-Security-Policy: default-src 'self'; script-src 'self'; connect-src 'self'; media-src 'self' blob:; img-src 'self' data:; style-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'
""",
        encoding="ascii",
    )
    print("Prepared", len(FILES), "public assets.")


if __name__ == "__main__":
    build(ROOT / "pages-dist")
