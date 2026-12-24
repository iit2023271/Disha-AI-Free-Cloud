"""Transactional outbox with bounded retry and fencing. Delivery is at least once.

Only a trusted, local service process may call claim/finish/fail. Do not expose these
as user-facing endpoints. Consumers must deduplicate external actions by job id.
"""
import json
from .core import DomainError, ident, bound, encoded, checksum, uid


class Jobs:
    def _enqueue(self,c,a,kind,key,payload,max_attempts=5):
        ident(kind);ident(key);bound(max_attempts,1,20)
        content=encoded(payload);digest=checksum(content)
        c.execute("""INSERT INTO ds_jobs(job_id,tenant_id,kind,idem_key,payload,digest,state,due_at,max_attempts)
            VALUES(?,?,?,?,?,?,'ready',?,?) ON CONFLICT(tenant_id,kind,idem_key) DO NOTHING""",
            (uid(),a.tenant_id,kind,key,content,digest,self._job_now(c),max_attempts))
        row=c.one('SELECT job_id,state,digest FROM ds_jobs WHERE tenant_id=? AND kind=? AND idem_key=?',(a.tenant_id,kind,key))
        if row.pop('digest')!=digest:raise DomainError('idempotency_conflict',409)
        return row

    def enqueue(self,a,kind,key,payload,max_attempts=5):
        with self.tx() as c:
            self.guard(c,a,'admin')
            return self._enqueue(c,a,kind,key,payload,max_attempts)

    def get_job(self,a,job_id):
        with self.tx(False) as c:
            self.guard(c,a,'admin','auditor','reviewer','support')
            row=c.one('SELECT job_id,kind,state,attempts,max_attempts,due_at,last_error FROM ds_jobs WHERE tenant_id=? AND job_id=?',(a.tenant_id,ident(job_id)))
            if row is None:raise DomainError('job_not_found',404)
            return row

    def claim(self,worker,lease_seconds=30,kinds=None):
        ident(worker);bound(lease_seconds,1,3600)
        if kinds is not None and (not isinstance(kinds,(list,tuple)) or not 1<=len(kinds)<=20):raise DomainError('invalid_kinds')
        extra='';params=[]
        if kinds:
            params=[ident(k) for k in kinds]
            extra=' AND kind IN ('+','.join('?' for _ in params)+')'
        with self.tx() as c:
            # DB time in production avoids worker clock skew; synthetic tests inject clock.
            now=self._job_now(c)
            # Never re-run a task whose final lease expired. Includes crashed workers.
            # Bound terminal-lease cleanup to avoid making a single worker pause
            # behind an arbitrarily large backlog after a fleet-wide outage.
            cleanup="""SELECT job_id FROM ds_jobs WHERE state='leased' AND lease_until<=?
                AND attempts>=max_attempts ORDER BY lease_until,job_id LIMIT 64"""+(' FOR UPDATE SKIP LOCKED' if self.pg else '')
            c.execute("""UPDATE ds_jobs SET state='dead',lease_owner=NULL,lease_until=NULL,last_error='lease_expired'
                WHERE job_id IN ("""+cleanup+")",(now,))
            row=c.one("""SELECT job_id,tenant_id,kind,payload,fence,attempts FROM ds_jobs WHERE
                ((state='ready' AND due_at<=?) OR (state='leased' AND lease_until<=?))
                AND attempts<max_attempts"""+extra+' ORDER BY due_at,job_id LIMIT 1'+(' FOR UPDATE SKIP LOCKED' if self.pg else ''),(now,now,*params))
            if not row:return None
            row['fence']+=1;row['attempts']+=1
            c.execute("""UPDATE ds_jobs SET state='leased',lease_owner=?,lease_until=?,fence=?,attempts=? WHERE job_id=?""",
                      (worker,now+lease_seconds,row['fence'],row['attempts'],row['job_id']))
            return row|{'worker':worker,'lease_until':now+lease_seconds,'payload':json.loads(row['payload'])}

    def _job_now(self,c):
        return float(c.one('SELECT EXTRACT(EPOCH FROM clock_timestamp()) AS t')['t']) if self.pg else self.clock()

    def _lease(self,c,job):
        now=self._job_now(c)
        row=c.one("""SELECT * FROM ds_jobs WHERE tenant_id=? AND job_id=? AND state='leased'
            AND lease_owner=? AND fence=? AND lease_until>?"""+(' FOR UPDATE' if self.pg else ''),(job['tenant_id'],job['job_id'],job['worker'],job['fence'],now))
        if not row:raise DomainError('lease_lost',409)
        return row,now

    def renew(self,job,lease_seconds=30):
        bound(lease_seconds,1,3600)
        with self.tx() as c:
            _,now=self._lease(c,job);until=now+lease_seconds
            c.execute('UPDATE ds_jobs SET lease_until=? WHERE job_id=?',(until,job['job_id']))
            return until

    def finish(self,job,result=None):
        content=encoded(result or {})
        with self.tx() as c:
            self._lease(c,job)
            c.execute("UPDATE ds_jobs SET state='done',result=?,lease_owner=NULL,lease_until=NULL WHERE job_id=?",(content,job['job_id']))

    def fail(self,job,reason):
        # Only low-cardinality errors enter logs/jobs; never provider exception text.
        reason=reason if reason in ('timeout','unavailable','invalid','cancelled','unsupported','internal') else 'internal'
        with self.tx() as c:
            row,now=self._lease(c,job)
            state='dead' if row['attempts']>=row['max_attempts'] or reason in ('invalid','unsupported','cancelled') else 'ready'
            wait=min(300,2**row['attempts'])
            c.execute('UPDATE ds_jobs SET state=?,last_error=?,due_at=?,lease_owner=NULL,lease_until=NULL WHERE job_id=?',(state,reason,now+wait,job['job_id']))
            return state
