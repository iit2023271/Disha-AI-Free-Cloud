"""Shared memory for confirmed chat, voice and form input.

One value per field is held in the private profile. The ledger stores only
up to 50 preference change markers, without old values. Never copy private content into events,
actor logs, embeddings or a language-model prompt.
"""

from dataclasses import dataclass
import json
from .storage.core import checksum, uid, DomainError

DAY = 86400
# Product freshness defaults. Safety restrictions never expire automatically.
DAYS = {"goal": 30, "routine": 30, "food": 90, "activity_constraint": None}
NOTE_DAYS = 30
CHANNELS = ("chat", "voice", "form")
DDL = (
    """CREATE TABLE IF NOT EXISTS dm_changes (
 tenant_id TEXT NOT NULL, subject_id TEXT NOT NULL, sequence BIGINT NOT NULL, field TEXT NOT NULL,
 change_kind TEXT NOT NULL, revision BIGINT NOT NULL, channel TEXT NOT NULL,
 changed_at DOUBLE PRECISION NOT NULL, PRIMARY KEY(tenant_id,subject_id,sequence),
 FOREIGN KEY(tenant_id,subject_id) REFERENCES ds_subjects(tenant_id,subject_id))""",
    """CREATE TABLE IF NOT EXISTS dm_removed_notes (
 tenant_id TEXT NOT NULL, subject_id TEXT NOT NULL, request_hash TEXT NOT NULL,
 PRIMARY KEY(tenant_id,subject_id,request_hash),
 FOREIGN KEY(tenant_id,subject_id) REFERENCES ds_subjects(tenant_id,subject_id))""",
    """CREATE TABLE IF NOT EXISTS dm_heads (
 tenant_id TEXT NOT NULL, subject_id TEXT NOT NULL, version TEXT NOT NULL,
 PRIMARY KEY(tenant_id,subject_id),
 FOREIGN KEY(tenant_id,subject_id) REFERENCES ds_subjects(tenant_id,subject_id))""",
    """CREATE TABLE IF NOT EXISTS dm_fields (
 tenant_id TEXT NOT NULL, subject_id TEXT NOT NULL, field TEXT NOT NULL,
 revision BIGINT NOT NULL, channel TEXT NOT NULL, confirmed_at DOUBLE PRECISION NOT NULL,
 expires_at DOUBLE PRECISION, digest TEXT NOT NULL,
 PRIMARY KEY(tenant_id,subject_id,field),
 FOREIGN KEY(tenant_id,subject_id) REFERENCES ds_subjects(tenant_id,subject_id))""",
    """CREATE TABLE IF NOT EXISTS dm_notes (
 tenant_id TEXT NOT NULL, subject_id TEXT NOT NULL, event_id TEXT NOT NULL, channel TEXT NOT NULL,
 PRIMARY KEY(tenant_id,subject_id,event_id),
 FOREIGN KEY(tenant_id,subject_id,event_id) REFERENCES dp_self_entries(tenant_id,subject_id,event_id) ON DELETE CASCADE)""",
    """CREATE TABLE IF NOT EXISTS dm_stats (
 tenant_id TEXT NOT NULL, day_number INTEGER NOT NULL, outcome TEXT NOT NULL, hits BIGINT NOT NULL,
 PRIMARY KEY(tenant_id,day_number,outcome))""",
)
OUTCOMES = (
    "confirmed",
    "corrected",
    "retrieved",
    "cross_channel",
    "expired",
    "conflict",
    "empty",
    "blocked",
    "withdrawn",
)


def count(c, store, tenant, outcome):
    if outcome not in OUTCOMES:
        return
    c.execute(
        """INSERT INTO dm_stats VALUES(?,?,?,1)
        ON CONFLICT(tenant_id,day_number,outcome) DO UPDATE SET hits=dm_stats.hits+1""",
        (tenant, int(store.clock() // DAY), outcome),
    )


def summary(c, store, tenant):
    day = int(store.clock() // DAY)
    rows = c.all(
        """SELECT outcome,SUM(hits) AS hits FROM dm_stats WHERE tenant_id=?
                  AND day_number BETWEEN ? AND ? GROUP BY outcome""",
        (tenant, day - 6, day),
    )
    return {
        **dict.fromkeys(OUTCOMES, 0),
        **{r["outcome"]: int(r["hits"]) for r in rows if r["outcome"] in OUTCOMES},
    }


@dataclass(frozen=True)
class Context:
    values: dict
    meta: dict
    version: str
    timezone: str

    def active(self, field):
        if self.meta.get(field, {}).get("state") == "current":
            return self.values.get(field)
        return None


def assemble(c, key, now, *, allowed):
    if not allowed:
        return Context({}, {}, "", "Asia/Kolkata")
    profile = c.one(
        "SELECT profile_json,timezone FROM dp_self_profile WHERE tenant_id=? AND subject_id=?", key
    )
    if not profile:
        return Context({}, {}, "new", "Asia/Kolkata")
    fields = json.loads(profile["profile_json"])
    head = c.one("SELECT version FROM dm_heads WHERE tenant_id=? AND subject_id=?", key)
    version = head["version"] if head else "legacy"
    rows = c.all("SELECT * FROM dm_fields WHERE tenant_id=? AND subject_id=?", key)
    stored = {r["field"]: r for r in rows}
    meta = {}
    for field, value in fields.items():
        if not value:
            continue
        r = stored.get(field)
        if not r:
            # Untimed legacy records are visible only in the review form.
            meta[field] = {"state": "expired", "revision": 0, "channel": "legacy"}
            continue
        if (
            r["digest"] != checksum(value)
            or r["channel"] not in CHANNELS
            or r["confirmed_at"] > now
            or not head
            or (DAYS.get(field) and r["expires_at"] is None)
        ):
            state = "conflict"
        elif r["expires_at"] is not None and now >= r["expires_at"]:
            state = "expired"
        else:
            state = "current"
        meta[field] = {k: r[k] for k in ("revision", "channel", "confirmed_at", "expires_at")} | {
            "state": state
        }
    return Context(fields, meta, version, profile["timezone"])


def change_history(c, key, *, allowed):
    if not allowed:
        return []
    return c.all(
        """SELECT field,change_kind,revision,channel,changed_at FROM dm_changes
       WHERE tenant_id=? AND subject_id=? ORDER BY sequence DESC LIMIT 50""",
        key,
    )


def record_change(c, key, field, action, channel, now):
    # Caller holds the subject row. No prior or current value belongs in this ledger.
    previous = c.one(
        "SELECT MAX(sequence) AS seq FROM dm_changes WHERE tenant_id=? AND subject_id=?", key
    )
    seq = (previous["seq"] or 0) + 1
    current = c.one(
        "SELECT revision FROM dm_fields WHERE tenant_id=? AND subject_id=? AND field=?",
        (*key, field),
    )
    if action == "removed":
        c.execute(
            "DELETE FROM dm_changes WHERE tenant_id=? AND subject_id=? AND field=?", (*key, field)
        )
        c.execute(
            "DELETE FROM dm_fields WHERE tenant_id=? AND subject_id=? AND field=?", (*key, field)
        )
        return
    c.execute(
        "INSERT INTO dm_changes VALUES(?,?,?,?,?,?,?,?)",
        (*key, seq, field, action, current["revision"], channel, now),
    )
    c.execute(
        "DELETE FROM dm_changes WHERE tenant_id=? AND subject_id=? AND sequence<=?",
        (*key, seq - 50),
    )


def revise(c, store, key, fields, channel, *, reconfirm=()):
    if channel not in CHANNELS:
        raise DomainError("invalid_channel")
    now = store.clock()
    before = assemble(c, key, now, allowed=True)
    for field, days in DAYS.items():
        value = fields.get(field, "")
        if before.values.get(field, "") == value and field not in reconfirm:
            continue
        expires = now + days * DAY if days else None
        c.execute(
            """INSERT INTO dm_fields VALUES(?,?,?,1,?,?,?,?)
            ON CONFLICT(tenant_id,subject_id,field) DO UPDATE SET revision=dm_fields.revision+1,
            channel=excluded.channel,confirmed_at=excluded.confirmed_at,expires_at=excluded.expires_at,
            digest=excluded.digest""",
            (*key, field, channel, now, expires, checksum(value)),
        )
        action = (
            "removed"
            if not value
            else "reconfirmed"
            if before.values.get(field) == value
            else "corrected"
            if before.values.get(field)
            else "confirmed"
        )
        record_change(c, key, field, action, channel, now)
        count(c, store, key[0], "corrected" if before.values.get(field) else "confirmed")
    token = uid()
    c.execute(
        """INSERT INTO dm_heads VALUES(?,?,?) ON CONFLICT(tenant_id,subject_id)
                DO UPDATE SET version=excluded.version""",
        (*key, token),
    )
    return token


def observe(c, store, tenant, channel, d):
    event = {
        "memory_recall": "retrieved",
        "memory_empty": "empty",
        "memory_off": "blocked",
        "memory_expired": "expired",
        "memory_conflict": "conflict",
    }.get(d["act"])
    if event:
        count(c, store, tenant, event)
    if event == "retrieved" and {d.get("memory_source", {}).get("channel"), channel} == {
        "chat",
        "voice",
    }:
        count(c, store, tenant, "cross_channel")
