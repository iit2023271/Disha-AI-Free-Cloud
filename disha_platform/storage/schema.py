"""Portable, append-only, transactional migrations. No resets or data deletion."""
MIGRATIONS = ((1, (
"""CREATE TABLE ds_tenants (
 tenant_id TEXT PRIMARY KEY, created_at DOUBLE PRECISION NOT NULL)""",
"""CREATE TABLE ds_actors (
 tenant_id TEXT NOT NULL REFERENCES ds_tenants(tenant_id), actor_id TEXT NOT NULL,
 role TEXT NOT NULL, PRIMARY KEY(tenant_id,actor_id))""",
"""CREATE TABLE ds_credentials (
 digest TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, actor_id TEXT NOT NULL,
 expires_at DOUBLE PRECISION NOT NULL, revoked INTEGER NOT NULL DEFAULT 0,
 FOREIGN KEY(tenant_id,actor_id) REFERENCES ds_actors(tenant_id,actor_id))""",
"""CREATE TABLE ds_subjects (
 tenant_id TEXT NOT NULL REFERENCES ds_tenants(tenant_id), subject_id TEXT NOT NULL,
 display_name TEXT NOT NULL, created_at DOUBLE PRECISION NOT NULL,
 PRIMARY KEY(tenant_id,subject_id))""",
"""CREATE TABLE ds_consents (
 tenant_id TEXT NOT NULL, subject_id TEXT NOT NULL, scope TEXT NOT NULL,
 allowed INTEGER NOT NULL CHECK(allowed IN (0,1)), updated_at DOUBLE PRECISION NOT NULL,
 PRIMARY KEY(tenant_id,subject_id,scope),
 FOREIGN KEY(tenant_id,subject_id) REFERENCES ds_subjects(tenant_id,subject_id))""",
"""CREATE TABLE ds_sessions (
 tenant_id TEXT NOT NULL, session_id TEXT NOT NULL, subject_id TEXT NOT NULL,
 owner_id TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 0, state TEXT NOT NULL,
 created_at DOUBLE PRECISION NOT NULL, PRIMARY KEY(tenant_id,session_id),
 FOREIGN KEY(tenant_id,subject_id) REFERENCES ds_subjects(tenant_id,subject_id),
 FOREIGN KEY(tenant_id,owner_id) REFERENCES ds_actors(tenant_id,actor_id))""",
"""CREATE TABLE ds_events (
 tenant_id TEXT NOT NULL, session_id TEXT NOT NULL, event_id TEXT NOT NULL,
 seq INTEGER NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL, digest TEXT NOT NULL,
 created_at DOUBLE PRECISION NOT NULL, PRIMARY KEY(tenant_id,session_id,event_id),
 UNIQUE(tenant_id,session_id,seq),
 FOREIGN KEY(tenant_id,session_id) REFERENCES ds_sessions(tenant_id,session_id))""",
"""CREATE TABLE ds_audit (
 aid TEXT PRIMARY KEY, tenant_id TEXT NOT NULL REFERENCES ds_tenants(tenant_id),
 actor_id TEXT NOT NULL, action TEXT NOT NULL, ref TEXT NOT NULL, at DOUBLE PRECISION NOT NULL)""",
"""CREATE TABLE ds_jobs (
 job_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL REFERENCES ds_tenants(tenant_id),
 kind TEXT NOT NULL, idem_key TEXT NOT NULL, payload TEXT NOT NULL, digest TEXT NOT NULL,
 state TEXT NOT NULL, due_at DOUBLE PRECISION NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
 max_attempts INTEGER NOT NULL, lease_owner TEXT, lease_until DOUBLE PRECISION, fence INTEGER NOT NULL DEFAULT 0,
 last_error TEXT, result TEXT, UNIQUE(tenant_id,kind,idem_key))""",
"""CREATE INDEX ds_available_jobs ON ds_jobs(kind,state,due_at,lease_until)""",
"""CREATE INDEX ds_audit_tenant ON ds_audit(tenant_id,at,aid)""",
"""CREATE INDEX ds_session_subject ON ds_sessions(tenant_id,subject_id,state)""",
)),)

# Don't scan completed/history rows on every worker poll. The unfiltered indexes also
# cover pools licensed to process multiple job kinds without choosing a preferred kind.
MIGRATIONS += ((2, (
"CREATE INDEX ds_ready_by_due ON ds_jobs(due_at,job_id) WHERE state='ready'",
"CREATE INDEX ds_leased_by_expiry ON ds_jobs(lease_until,job_id) WHERE state='leased'",
"CREATE INDEX ds_tenant_job_state ON ds_jobs(tenant_id,state)",
"CREATE INDEX ds_active_credentials ON ds_credentials(tenant_id,actor_id) WHERE revoked=0",
)),)
