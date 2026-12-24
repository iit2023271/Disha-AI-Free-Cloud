"""Fictional subject registry and deny-by-default consent. No clinical parser."""
import json
from .core import ALL_ROLES, SCOPES, DomainError, ident, uid, checksum, encoded


class Patients:
    def _subject(self,c,a,sid,lock=False):
        row=c.one('SELECT subject_id,display_name,created_at FROM ds_subjects WHERE tenant_id=? AND subject_id=?'+(' FOR UPDATE' if self.pg and lock else ''),(a.tenant_id,ident(sid)))
        if not row:raise DomainError('subject_not_found',404)
        return row

    def _register(self,c,a,sid,name):
        ident(sid)
        if not isinstance(name,str) or not name.startswith(('Demo ','Synthetic ')) or not 6<=len(name)<=64 or not all(x.isalnum() or x in ' -' for x in name):
            raise DomainError('synthetic_display_name_required')
        n=c.execute('INSERT INTO ds_subjects VALUES(?,?,?,?) ON CONFLICT DO NOTHING',(a.tenant_id,sid,name,self.clock())).rowcount
        row=self._subject(c,a,sid)
        if row['display_name']!=name:raise DomainError('subject_conflict',409)
        if n:self.audit(c,a,'subject_registered',sid)
        return row

    def register_subject(self,a,subject_id,display_name):
        with self.tx() as c:
            self.guard(c,a,'admin','clinician')
            return self._register(c,a,subject_id,display_name)

    def list_subjects(self,a,limit=100,after=''):
        with self.tx(False) as c:
            from .core import bound
            self.guard(c,a,'admin','clinician','support')
            if after:ident(after)
            return c.all('SELECT subject_id,display_name,created_at FROM ds_subjects WHERE tenant_id=? AND subject_id>? ORDER BY subject_id LIMIT ?',(a.tenant_id,after,bound(limit,1,500)))

    def import_fhir(self,a,bundle):
        # STRICT projection: read only fictional Patient IDs, never names/notes/resources.
        # Tags are a caller attestation, not de-identification. Do not supply actual records.
        if not isinstance(bundle,dict) or bundle.get('resourceType')!='Bundle':raise DomainError('invalid_bundle')
        encoded(bundle,256000)
        meta=bundle.get('meta',{})
        if not isinstance(meta,dict) or not isinstance(meta.get('tag'),list) or not any(isinstance(t,dict) and t.get('code')=='synthetic' for t in meta['tag']):raise DomainError('synthetic_bundle_required')
        entries=bundle.get('entry')
        if not isinstance(entries,list) or not 1<=len(entries)<=250:raise DomainError('invalid_entries')
        ids=[]
        for entry in entries:
            if not isinstance(entry,dict) or not isinstance(entry.get('resource'),dict):raise DomainError('invalid_entry')
            r=entry['resource']
            if r.get('resourceType')!='Patient':continue
            sid=ident(r.get('id'))
            if not sid.startswith(('demo-','synthetic-')):raise DomainError('synthetic_subject_id_required')
            if sid not in ids:ids.append(sid)
        if not ids:raise DomainError('no_synthetic_patients')
        with self.tx() as c:
            self.guard(c,a,'admin','clinician')
            for sid in sorted(ids):
                self._register(c,a,sid,'Synthetic '+checksum(sid)[:8])
            self.audit(c,a,'synthetic_bundle_projected',str(len(ids)))
        return {'subject_ids':ids,'patient_count':len(ids),'ignored_entries':sum(e['resource'].get('resourceType')!='Patient' for e in entries)}

    def _allowed(self,c,a,sid,scope):
        if scope not in SCOPES:raise DomainError('invalid_scope')
        r=c.one('SELECT allowed FROM ds_consents WHERE tenant_id=? AND subject_id=? AND scope=?',(a.tenant_id,sid,scope))
        return bool(r and r['allowed'])

    def effective_consent(self,a,subject_id,scope):
        with self.tx(False) as c:
            self.guard(c,a,'admin','clinician','support')
            self._subject(c,a,subject_id)
            return self._allowed(c,a,subject_id,scope)

    def on_withdrawal(self,c,a,subject_id,scope):
        """Run inside the subject-locked transaction for any direct consent writer."""
        def table(name):
            # Internal names only. Parameterized so optional paths can coexist with bare Store.
            return (c.one('SELECT to_regclass(?) AS name',(name,))['name'] is not None if self.pg
                    else c.one("SELECT name FROM sqlite_master WHERE type='table' AND name=?",(name,)) is not None)
        if scope=='review':
            if table('dr_observations'):
                from ..review import forget_observed_text
                forget_observed_text(c,a.tenant_id,subject_id)
            if table('dg_sessions'):
                c.execute("""UPDATE dg_sessions SET review_optin=0 WHERE tenant_id=? AND session_id IN
                    (SELECT session_id FROM ds_sessions WHERE tenant_id=? AND subject_id=?)""",(a.tenant_id,a.tenant_id,subject_id))
        if scope=='memory' and table('dp_self_profile'):
            from ..checkins import forget
            forget(c,a.tenant_id,subject_id)
            from .. import memory
            memory.count(c,self,a.tenant_id,"withdrawn")
        if scope=='contact':
            if table('dp_daily_windows'):
                from ..checkins import disable_schedule
                disable_schedule(c,a.tenant_id,subject_id)
            c.execute("UPDATE ds_sessions SET state='closed' WHERE tenant_id=? AND subject_id=? AND state='open'",(a.tenant_id,subject_id))

    def set_consent(self,a,subject_id,scope,allowed):
        if type(allowed) is not bool or scope not in SCOPES:raise DomainError('invalid_consent')
        with self.tx() as c:
            self.guard(c,a,'admin','clinician')
            self._subject(c,a,subject_id,True)
            c.execute("""INSERT INTO ds_consents(tenant_id,subject_id,scope,allowed,updated_at) VALUES(?,?,?,?,?)
                ON CONFLICT(tenant_id,subject_id,scope) DO UPDATE SET allowed=excluded.allowed,updated_at=excluded.updated_at""",
                      (a.tenant_id,subject_id,scope,int(allowed),self.clock()))
            if not allowed:self.on_withdrawal(c,a,subject_id,scope)
            self.audit(c,a,'consent_'+scope+('_on' if allowed else '_off'),subject_id)
            return {'subject_id':subject_id,'scope':scope,'allowed':allowed}
