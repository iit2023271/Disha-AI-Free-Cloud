"""Tenant/owner-bound, versioned event stream with an atomic notification outbox."""
import json
from .core import DomainError, ident, encoded, checksum, bound, SCOPES


class Sessions:
    def _session(self,c,a,sid):
        row=c.one('SELECT session_id,subject_id,owner_id,version,state,created_at FROM ds_sessions WHERE tenant_id=? AND session_id=?',(a.tenant_id,ident(sid)))
        if not row or (a.role!='admin' and row['owner_id']!=a.actor_id):
            raise DomainError('session_not_found',404)
        return row

    def open_session(self,a,subject_id,session_id):
        with self.tx() as c:
            self.guard(c,a,'admin','clinician')
            self._subject(c,a,subject_id,True)
            if not self._allowed(c,a,subject_id,'contact'):raise DomainError('contact_not_permitted',403)
            n=c.execute("INSERT INTO ds_sessions VALUES(?,?,?,?,0,'open',?) ON CONFLICT DO NOTHING",(a.tenant_id,ident(session_id),subject_id,a.actor_id,self.clock())).rowcount
            row=self._session(c,a,session_id)
            if row['subject_id']!=subject_id or row['owner_id']!=a.actor_id:raise DomainError('session_conflict',409)
            if n:self.audit(c,a,'session_opened',session_id)
            return row

    def get_session(self,a,session_id):
        with self.tx(False) as c:
            self.guard(c,a,'admin','clinician')
            return self._session(c,a,session_id)

    def list_events(self,a,session_id,after=0,limit=100):
        with self.tx(False) as c:
            self.guard(c,a,'admin','clinician')
            self._session(c,a,session_id)
            rows=c.all('SELECT event_id,seq,kind,payload,created_at FROM ds_events WHERE tenant_id=? AND session_id=? AND seq>? ORDER BY seq LIMIT ?',(a.tenant_id,session_id,bound(after,0,2147483647),bound(limit,1,500)))
            for r in rows:r['payload']=json.loads(r['payload'])
            return rows

    def append_event(self,a,session_id,event_id,expected_version,kind,payload,required_scope=None):
        ident(kind);ident(event_id);bound(expected_version,0,2147483646)
        data=encoded(payload)
        if required_scope is not None and required_scope not in SCOPES:raise DomainError('invalid_scope')
        digest=checksum(encoded({'v':expected_version,'kind':kind,'payload':payload,'scope':required_scope},16000))
        with self.tx() as c:
            self.guard(c,a,'admin','clinician')
            s=self._session(c,a,session_id)
            # Same lock order as consent mutation: subject first, then session.
            # Serializes event writes with revocation across processes.
            self._subject(c,a,s['subject_id'],True)
            s=self._session(c,a,session_id)
            if not self._allowed(c,a,s['subject_id'],'contact') or (required_scope and not self._allowed(c,a,s['subject_id'],required_scope)):
                raise DomainError('consent_required',403)
            r=c.one('SELECT seq,digest FROM ds_events WHERE tenant_id=? AND session_id=? AND event_id=?',(a.tenant_id,session_id,event_id))
            reply={'session_id':session_id,'event_id':event_id,'kind':kind}
            if r:
                if r['digest']!=digest:raise DomainError('idempotency_conflict',409)
                return reply|{'seq':r['seq'],'replayed':True}
            if s['state']!='open':raise DomainError('session_closed',409)
            if s['version']!=expected_version:raise DomainError('version_conflict',409)
            seq=expected_version+1
            c.execute('INSERT INTO ds_events VALUES(?,?,?,?,?,?,?,?)',(a.tenant_id,session_id,event_id,seq,kind,data,digest,self.clock()))
            state='closed' if kind=='close' else 'open'
            c.execute('UPDATE ds_sessions SET version=?,state=? WHERE tenant_id=? AND session_id=?',(seq,state,a.tenant_id,session_id))
            self._enqueue(c,a,'session.event',checksum(session_id+'|'+event_id),{'session_id':session_id,'event_id':event_id,'seq':seq})
            self.audit(c,a,'session_event',session_id)
            return reply|{'seq':seq,'replayed':False}
