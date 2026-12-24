"""DB boundary. Parameters never interpolate identifiers or tenant-provided SQL."""
from __future__ import annotations
import hashlib
import json
import os
import re
import secrets
import sqlite3
import time
import uuid
from contextlib import contextmanager
from dataclasses import InitVar, dataclass
from .schema import MIGRATIONS
from .pooling import BoundedPool,PoolUnavailable


class DomainError(Exception):
    def __init__(self,code,status=400):
        self.code,self.status=code,status
        super().__init__(code)


@dataclass(frozen=True)
class Actor:
    tenant_id:str
    actor_id:str
    role:str
    credential:InitVar[str|None]=None

    def __post_init__(self,credential):
        # Hidden from repr/equality/dataclasses.asdict; never emit a credential hash.
        object.__setattr__(self,'_credential',credential)


ROLES={'admin','clinician','reviewer','support','auditor'}
ALL_ROLES=tuple(ROLES)
SCOPES={'contact','memory','voice','external','review'}
def ident(value):
    if not isinstance(value,str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,95}',value):
        raise DomainError('invalid_identifier')
    return value


def encoded(value,limit=12000):
    if not isinstance(value,dict):
        raise DomainError('object_required')
    try:
        s=json.dumps(value,sort_keys=True,ensure_ascii=False,separators=(',',':'),allow_nan=False)
    except (ValueError,TypeError,RecursionError):
        raise DomainError('invalid_json') from None
    if len(s.encode())>limit:
        raise DomainError('payload_too_large',413)
    return s


def checksum(s): return hashlib.sha256(s.encode()).hexdigest()
def uid(): return uuid.uuid4().hex
def bound(n,lo,hi):
    if type(n) is not int or not lo<=n<=hi:raise DomainError('invalid_limit')
    return n


class Connection:
    def __init__(self,raw,pg):self.raw,self.pg,self.pid=raw,pg,os.getpid()
    def execute(self,q,p=()):
        if self.pg and self.pid!=os.getpid():raise DomainError('pool_recreate_after_fork',503)
        return self.raw.execute(q.replace('?','%s') if self.pg else q,p)
    def one(self,q,p=()):
        row=self.execute(q,p).fetchone()
        return dict(row) if row is not None else None
    def all(self,q,p=()):return [dict(r) for r in self.execute(q,p).fetchall()]


class Base:
    def __init__(self,dsn,*,clock=time.time,pool_size=None,pool_wait_ms=None):
        self.clock=clock
        self.pg=dsn.startswith(('postgresql://','postgres://'))
        self.anchor=None
        self.pool=None
        if self.pg:
            self.dsn=dsn
            try:
                size=int(os.getenv('DISHA_PG_POOL_SIZE','0')) if pool_size is None else pool_size
                wait=int(os.getenv('DISHA_PG_POOL_WAIT_MS','250')) if pool_wait_ms is None else pool_wait_ms
            except (ValueError,TypeError):raise DomainError('invalid_pool_configuration',503) from None
            if type(size) is not int or not 0<=size<=32 or type(wait) is not int or not 1<=wait<=5000:
                raise DomainError('invalid_pool_configuration',503)
            if size:self.pool=BoundedPool(self.connect,size,wait/1000)

        else:
            if dsn.startswith('sqlite:///'):dsn=dsn[len('sqlite:///'):]
            if '://' in dsn:raise DomainError('unsupported_database')
            if dsn==':memory:':
                self.dsn='file:disha-'+uid()+'?mode=memory&cache=shared'
                # Lifespan teardown may run on the ASGI thread. This idle
                # connection keeps the memory database alive and runs no transactions.
                self.anchor=sqlite3.connect(self.dsn,uri=True,check_same_thread=False)
            else:self.dsn=dsn

    def connect(self):
        if self.pg:
            import psycopg
            from psycopg.rows import dict_row
            return psycopg.connect(self.dsn,row_factory=dict_row,connect_timeout=4,**({'prepare_threshold':None} if self.pool else {}))
        c=sqlite3.connect(self.dsn,uri=self.dsn.startswith('file:'),timeout=5,isolation_level=None)
        c.row_factory=sqlite3.Row
        c.execute('PRAGMA foreign_keys=ON')
        return c

    @contextmanager
    def tx(self,write=True):
        pid=os.getpid()
        try:c=self.pool.acquire() if self.pool else self.connect()
        except PoolUnavailable as e:raise DomainError(e.code,503) from None
        try:
            if not self.pg:c.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
            yield Connection(c,self.pg)
            if self.pg and pid!=os.getpid():raise DomainError('pool_recreate_after_fork',503)
            c.commit()
        except BaseException:
            if pid==os.getpid():
                try:c.rollback()
                except Exception:pass  # preserve initial database/application exception
            raise
        finally:
            if pid==os.getpid():
                if self.pool:self.pool.release(c)
                else:c.close()

    def initialize(self):
        if not self.pg:
            c=self.connect()
            try:c.execute('PRAGMA journal_mode=WAL')
            finally:c.close()
        with self.tx() as c:
            if self.pg:c.execute('SELECT pg_advisory_xact_lock(537822143)')
            c.execute('CREATE TABLE IF NOT EXISTS ds_versions(v INTEGER PRIMARY KEY)')
            found={r['v'] for r in c.all('SELECT v FROM ds_versions')}
            known={v for v,_ in MIGRATIONS}
            if found-known:raise DomainError('schema_too_new',503)
            if sorted(found)!=list(range(1,len(found)+1)):raise DomainError('schema_gap',503)
            for v,stmts in MIGRATIONS:
                if v not in found:
                    for q in stmts:c.execute(q)
                    c.execute('INSERT INTO ds_versions VALUES(?)',(v,))

    def close(self):
        if self.pool:self.pool.close()
        if self.anchor:self.anchor.close();self.anchor=None

    def guard(self,c,a,*roles):
        if not isinstance(a,Actor) or a.role not in roles:raise DomainError('forbidden',403)
        row=c.one('''SELECT a.role FROM ds_actors a JOIN ds_credentials k
            ON k.tenant_id=a.tenant_id AND k.actor_id=a.actor_id
            WHERE a.tenant_id=? AND a.actor_id=? AND k.digest=? AND k.revoked=0 AND k.expires_at>?'''
            +(' FOR SHARE OF k' if self.pg else ''),(a.tenant_id,a.actor_id,a._credential,self.clock()))
        if not row or row['role']!=a.role:raise DomainError('forbidden',403)

    def audit(self,c,a,action,ref):
        c.execute('INSERT INTO ds_audit VALUES(?,?,?,?,?,?)',(uid(),a.tenant_id,a.actor_id,action,ref,self.clock()))

    def create_tenant(self,tenant_id):
        with self.tx() as c:c.execute('INSERT INTO ds_tenants VALUES(?,?) ON CONFLICT DO NOTHING',(ident(tenant_id),self.clock()))

    def issue_token(self,tenant_id,actor_id,role,ttl_seconds=86400):
        """Trusted provisioning only. Does not silently change an existing actor's role."""
        ident(tenant_id);ident(actor_id);bound(ttl_seconds,1,2592000)
        if role not in ROLES:raise DomainError('invalid_role')
        token='ds2_'+secrets.token_urlsafe(32)
        with self.tx() as c:
            if not c.one('SELECT tenant_id FROM ds_tenants WHERE tenant_id=?',(tenant_id,)):raise DomainError('tenant_not_found',404)
            c.execute('INSERT INTO ds_actors VALUES(?,?,?) ON CONFLICT DO NOTHING',(tenant_id,actor_id,role))
            existing=c.one('SELECT role FROM ds_actors WHERE tenant_id=? AND actor_id=?',(tenant_id,actor_id))
            if existing['role']!=role:raise DomainError('forbidden',403)
            c.execute('INSERT INTO ds_credentials(digest,tenant_id,actor_id,expires_at) VALUES(?,?,?,?)',(checksum(token),tenant_id,actor_id,self.clock()+ttl_seconds))
            self.audit(c,Actor(tenant_id,actor_id,role),'credential_issued',actor_id)
        return token

    def authenticate(self,token):
        if not isinstance(token,str) or not token.startswith('ds2_') or len(token)>100:raise DomainError('unauthenticated',401)
        with self.tx(False) as c:
            row=c.one('SELECT a.tenant_id,a.actor_id,a.role FROM ds_credentials k JOIN ds_actors a ON a.tenant_id=k.tenant_id AND a.actor_id=k.actor_id WHERE k.digest=? AND k.revoked=0 AND k.expires_at>?',(checksum(token),self.clock()))
            if not row:raise DomainError('unauthenticated',401)
            return Actor(**row,credential=checksum(token))

    def revoke_actor(self,a,actor_id):
        with self.tx() as c:
            self.guard(c,a,'admin')
            n=c.execute('UPDATE ds_credentials SET revoked=1 WHERE tenant_id=? AND actor_id=? AND revoked=0',(a.tenant_id,ident(actor_id))).rowcount
            self.audit(c,a,'credentials_revoked',actor_id)
            return n

    def audit_log(self,a,limit=100):
        with self.tx(False) as c:
            self.guard(c,a,'admin','auditor','reviewer')
            return c.all('SELECT aid,actor_id,action,ref,at FROM ds_audit WHERE tenant_id=? ORDER BY at DESC, aid DESC LIMIT ?',(a.tenant_id,bound(limit,1,500)))

    def metrics(self,a):
        with self.tx(False) as c:
            self.guard(c,a,'admin','auditor','reviewer','support','clinician')
            return {k:c.one('SELECT COUNT(*) AS n FROM '+table+' WHERE tenant_id=?',(a.tenant_id,))['n'] for k,table in (
              ('subjects','ds_subjects'),('sessions','ds_sessions'),('events','ds_events'),('jobs','ds_jobs'))} | {'job_states':{r['state']:r['n'] for r in c.all('SELECT state,COUNT(*) AS n FROM ds_jobs WHERE tenant_id=? GROUP BY state',(a.tenant_id,))}}
