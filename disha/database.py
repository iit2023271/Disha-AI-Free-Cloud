"""Atomic SQLite unit of work. Persist synthetic sessions, observations, consent and policies."""
from __future__ import annotations
import os, sqlite3, json, uuid, threading, time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from contextlib import contextmanager, closing
from fastapi import HTTPException
ROOT=Path(__file__).resolve().parents[1]

def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds')
def jsontext(value):
    return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'))
def _path():
    return Path(os.environ.get('DISHA_DB_PATH') or ROOT/'var'/'disha.sqlite3')
# A fair, per-process single-writer queue; SQLite retains durable transactions.
class _WriterQueue:
    def __init__(self):
        self.cv=threading.Condition(); self.priority=deque(); self.normal=deque(); self.busy=False
    @contextmanager
    def slot(self,end,priority):
        token=object(); queue=self.priority if priority else self.normal
        with self.cv:
            queue.append(token)
            try:
                while self.busy or (self.priority or self.normal)[0] is not token:
                    remaining=end-time.monotonic()
                    if remaining<=0:raise sqlite3.OperationalError('Local writer deadline exceeded')
                    self.cv.wait(remaining)
                queue.popleft();self.busy=True
            except BaseException:
                if token in queue:queue.remove(token)
                self.cv.notify_all();raise
        try:yield
        finally:
            with self.cv:self.busy=False;self.cv.notify_all()
_QUEUE=_WriterQueue()
@contextmanager
def transaction(write=True,wait_ms=10000):
    from contextlib import nullcontext
    path=_path();path.parent.mkdir(parents=True,exist_ok=True);end=time.monotonic()+wait_ms/1000
    with (_QUEUE.slot(end,wait_ms<1000) if write else nullcontext()):
        c=sqlite3.connect(str(path),timeout=max(0.,end-time.monotonic()),isolation_level=None)
        c.row_factory=sqlite3.Row
        try:
            c.execute('PRAGMA busy_timeout='+str(max(0,int(1000*(end-time.monotonic())))))
            c.execute('PRAGMA foreign_keys=ON');c.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
            yield c;c.commit()
        except BaseException:
            c.rollback();raise
        finally:c.close()
@contextmanager
def keep_wal_attached():
    c=sqlite3.connect(str(_path()),isolation_level=None)
    try:c.execute('SELECT count(*) FROM sqlite_schema').fetchone();yield
    finally:c.close()

def init():
    path=_path()
    path.parent.mkdir(parents=True,exist_ok=True)
    with closing(sqlite3.connect(path)) as c:c.execute('PRAGMA journal_mode=WAL').fetchone()
    from .studio import init_studio
    with transaction() as c:
        for q in (
            "CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, subject TEXT NOT NULL, record TEXT NOT NULL, touched TEXT NOT NULL)",
            "CREATE TABLE IF NOT EXISTS session_stats (id TEXT PRIMARY KEY,user_turns INTEGER NOT NULL,urgent INTEGER NOT NULL,unresolved INTEGER NOT NULL,blocked INTEGER NOT NULL)",
            "CREATE INDEX IF NOT EXISTS ix_sessions_recent ON sessions(touched DESC)",
            "CREATE INDEX IF NOT EXISTS ix_sessions_subject ON sessions(subject)",
            "CREATE TABLE IF NOT EXISTS routine_contact_holds (subject TEXT PRIMARY KEY, source TEXT NOT NULL, recorded TEXT NOT NULL)",
            "CREATE TABLE IF NOT EXISTS blocklist (subject TEXT PRIMARY KEY, source TEXT NOT NULL, recorded TEXT NOT NULL)",
            "CREATE TABLE IF NOT EXISTS blocklist_guard (subject TEXT PRIMARY KEY, source TEXT NOT NULL, recorded TEXT NOT NULL)",
            "CREATE TABLE IF NOT EXISTS observations (id TEXT PRIMARY KEY, subject TEXT NOT NULL, record TEXT NOT NULL)",
            "CREATE INDEX IF NOT EXISTS ix_memory_subject ON observations(subject)",
            "CREATE TABLE IF NOT EXISTS event_replies (session_id TEXT NOT NULL, key TEXT NOT NULL, event_sig TEXT NOT NULL, result TEXT NOT NULL, PRIMARY KEY(session_id,key))",
            "CREATE TABLE IF NOT EXISTS evaluations (id INTEGER PRIMARY KEY AUTOINCREMENT, record TEXT NOT NULL, recorded TEXT NOT NULL)",
            "CREATE TABLE IF NOT EXISTS actions (id TEXT PRIMARY KEY,session_id TEXT,subject TEXT,kind TEXT,status TEXT,created TEXT)",
            "CREATE TABLE IF NOT EXISTS audit_events (id INTEGER PRIMARY KEY AUTOINCREMENT,kind TEXT NOT NULL,record TEXT NOT NULL,ts TEXT NOT NULL)",
        ):c.execute(q)
        if 'catalog' not in {r[1] for r in c.execute('PRAGMA table_info(evaluations)')}:c.execute('ALTER TABLE evaluations ADD COLUMN catalog TEXT')
        for row in c.execute('SELECT record FROM sessions WHERE id NOT IN (SELECT id FROM session_stats)').fetchall():_stats(c,json.loads(row[0]))
        # Backfill existing synthetic databases as well as a restored lab. Only
        # a fictional contact identifier is held; this is not a diagnosis or
        # identity attribution. There is deliberately no clearance endpoint.
        c.execute("INSERT OR IGNORE INTO routine_contact_holds(subject,source,recorded) SELECT subject,id,touched FROM sessions WHERE json_extract(record,'$.urgent')=1 ORDER BY touched,id")
        for row in c.execute("SELECT subject,source FROM routine_contact_holds").fetchall():
            stop_other_routine(c,row['subject'],row['source'])
        init_studio(c)
def audit(conn,kind,details_dict):
    conn.execute("INSERT INTO audit_events(kind,record,ts) VALUES(?,?,?)",(kind,jsontext(details_dict),timestamp()))
def session_get(conn,sid):
    row=conn.execute('SELECT record FROM sessions WHERE id=?',(sid,)).fetchone()
    if not row:raise HTTPException(404,'Unknown synthetic session')
    return json.loads(row['record'])
def _stats(conn,s):
    conn.execute('INSERT OR REPLACE INTO session_stats VALUES(?,?,?,?,?)',(s['id'],sum(m['role']=='user' for m in s['history']),int(bool(s['urgent'])),int(bool(s['urgent'] or s.get('disputed_plan') or s['phase']=='risk_check')),int(s['phase']=='blocked')))
def session_save(conn,s):
    _stats(conn,s)
    conn.execute('INSERT INTO sessions(id,subject,record,touched) VALUES(?,?,?,?) ON CONFLICT(id) DO UPDATE SET record=excluded.record,touched=excluded.touched',(s['id'],s['patient_id'],jsontext(s),timestamp()))
def is_suppressed(conn,pid):
    return bool(conn.execute('SELECT subject FROM blocklist WHERE subject=? UNION SELECT subject FROM blocklist_guard WHERE subject=?',(pid,pid)).fetchone())
def load_memory(conn,pid):
    return [json.loads(r[0]) for r in conn.execute('SELECT record FROM observations WHERE subject=? ORDER BY rowid',(pid,))]
def remember(conn,pid,entry):
    conn.execute('INSERT OR IGNORE INTO observations(id,subject,record) VALUES(?,?,?)',(entry['id'],pid,jsontext(entry)))

HOLD_MESSAGE = "Routine check-ins are paused for this synthetic contact because an earlier safety signal remains unresolved. No new call or referral was made."

def contact_hold(conn,subject):
    row=conn.execute("SELECT source FROM routine_contact_holds WHERE subject=?",(subject,)).fetchone()
    return row[0] if row else None

def pause_routine(s):
    """Internal contact gate only. Never add a spoken message or a medical fact."""
    from .conversation import END,cancel,note
    if s.get('urgent') or s['phase'] in END:return
    cancel(s,'routine_contact_hold')
    s.update(phase='blocked',outcome='routine_contact_paused',contact_hold=True,
             contact_hold_reason=HOLD_MESSAGE,external_consent=False,consent=False,pending_review=False)
    note(s,'routine_contact_paused',reason='unresolved_synthetic_signal',new_contact=False,dispatch=False)

def stop_other_routine(conn,subject,source):
    from .conversation import END
    for row in conn.execute("SELECT record FROM sessions WHERE subject=? AND id<>?",(subject,source)).fetchall():
        other=json.loads(row[0])
        if other['phase'] in END or other.get('urgent'):continue
        pause_routine(other);session_save(conn,other)

def latch_contact_hold(conn,s):
    # The caller holds BEGIN IMMEDIATE. No simultaneous opener can slip between
    # latching the hold and cancelling selected/playing sibling generations.
    ins=conn.execute("INSERT OR IGNORE INTO routine_contact_holds(subject,source,recorded) VALUES(?,?,?)",(s['patient_id'],s['id'],timestamp()))
    if ins.rowcount:
        audit(conn,'routine_contact_hold_set',{'subject':s['patient_id'],'source':s['id'],'scope':'synthetic contact, not a clinical record'})
    stop_other_routine(conn,s['patient_id'],s['id'])

def disconnect_abandoned_transports():
    from .conversation import cancel,note
    with transaction() as c:
        for row in c.execute("SELECT record FROM sessions WHERE json_extract(record,'$.phase') NOT IN ('blocked','closed','disconnected')").fetchall():
            s=json.loads(row[0]);cancel(s,'server_restarted_without_transport')
            s.update(phase='disconnected',external_consent=False,external_scopes=[],consent=False,pending_review=False,outcome='urgent_delivery_unknown' if s['urgent'] else 'connection_lost')
            note(s,'disconnected',reason='server_restart',delivery='unknown',redial=False,dispatch=False);session_save(c,s)
