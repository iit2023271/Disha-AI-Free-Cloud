"""Stateless single-process API for a Render Free web service."""

import os
import re
from urllib.parse import urlsplit


def neon_dsn(value):
    # Accept only Neon password URIs. Drop client-specific options, alternate
    # hosts, service files and weaker TLS modes supplied by connection builders.
    try:
        p = urlsplit(value)
        if (
            p.scheme in ("postgresql", "postgres")
            and p.username
            and p.password
            and p.port in (None, 5432)
            and not p.fragment
            and re.fullmatch(r"/[a-zA-Z0-9_-]+", p.path)
            and re.fullmatch(r"ep-[a-z0-9-]+(?:\.[a-z0-9-]+)+\.neon\.tech", p.hostname or "")
            and re.fullmatch(r"[a-zA-Z0-9_%.-]+:[a-zA-Z0-9_%~.-]+@[a-z0-9.-]+(?::5432)?", p.netloc)
        ):
            return p._replace(
                query="sslmode=verify-full&sslrootcert=system&channel_binding=require"
            ).geturl()
    except (ValueError, TypeError):
        pass
    raise RuntimeError("Set DATABASE_URL to the direct Neon PostgreSQL connection string")


def configure():
    host = os.environ.get("RENDER_EXTERNAL_HOSTNAME", "")
    if not re.fullmatch(r"[a-z0-9-]+\.onrender\.com", host):
        raise RuntimeError("Missing Render host")
    os.environ.update(
        DISHA_CLOUD="1",
        DISHA_TEAM="1",
        DISHA_PERSONAL="1",
        DISHA_WORKERS_AI="1",
        DISHA_PATIENT_COOKIE_SECURE="true",
        DISHA_PLATFORM_DSN=neon_dsn(os.environ.get("DATABASE_URL", "")),
        DISHA_PLATFORM_ALLOWED_HOSTS=host,
        DISHA_PG_POOL_SIZE="0",
        DISHA_DIALOGUE_ENABLED="false",
        DISHA_ENABLE_EXTERNAL_PROVIDERS="false",
        DISHA_PATIENT_SARVAM_STT="false",
        DISHA_MEDGEMMA_ENABLED="false",
        DISHA_LIVE_MODELS="",
        DISHA_LOCAL_ENCODER="",
        FASTAPI_TELEMETRY_DISABLED="1",
    )


if __name__ == "__main__":
    import uvicorn

    configure()
    uvicorn.run(
        "disha_platform.api:build_app",
        factory=True,
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "10000")),
        access_log=False,
        workers=1,
        proxy_headers=False,
        ws="none",
        log_level="warning",
    )
