"""Keyless workstation launcher and worker entry points; no external calls are made."""
import argparse
import json
import os
from pathlib import Path
import secrets
import signal
import socket
import sys
import time
from . import __version__
from .api import default_dsn
from .service import Service
from . import patient
from .storage import DomainError

DEFAULT_DIR=Path(__file__).resolve().parent.parent/".disha-local"

def local_dir():return Path(os.getenv("DISHA_PLATFORM_HOME",str(DEFAULT_DIR)))

def credentials_file(path):
    """Create exclusively. POSIX owner-only permissions; Windows logged-in-user ACL is required separately."""
    path=Path(path)
    path.parent.mkdir(parents=True,mode=0o700,exist_ok=True)
    return os.fdopen(os.open(path,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600),"w",encoding="utf-8")

def bootstrap(service,args):
    # Refuse to rotate or overwrite credentials implicitly. No actor is provisioned before file reservation.
    path=Path(args.credentials or local_dir()/"operators.json")
    f=credentials_file(path)
    issued=[]
    try:
        service.initialize()
        tenant=args.tenant;service.store.create_tenant(tenant)
        tokens={}
        for role in ("admin","clinician","reviewer","auditor","support"):
            token=service.store.issue_token(tenant,"demo-"+role,role,ttl_seconds=60*60*24*7)
            tokens[role]=token;issued.append(token)
        admin=service.store.authenticate(tokens["admin"])
        sub="demo-person-01"
        service.store.register_subject(admin,sub,"Synthetic Patient One")
        service.store.set_consent(admin,sub,"contact",True)
        service.seed(admin,sub,days=7)
        access=patient.provision(service.store,admin,sub)
        with credentials_file(path.with_name(path.stem+"-patient-access.txt")) as card:
            card.write("Private fictional patient check-in\nLocal URL: http://127.0.0.1:8780/\nPrivate access code: "+access+"\nNever share staff credentials.\n")
        json.dump({"tenant_id":tenant,"subject_id":sub,"patient_access_code":access,"tokens":tokens,"synthetic_only":True},f,indent=2)
        f.flush();os.fsync(f.fileno())
    except Exception:
        # Only revoke these issued tokens, never all existing credentials for a staff actor.
        from .storage.core import checksum
        if issued:
            try:
                with service.store.tx() as c:
                    for t in issued:c.execute("UPDATE ds_credentials SET revoked=1 WHERE digest=?",(checksum(t),))
            except Exception:pass
        f.close();path.unlink(missing_ok=True);raise
    f.close()
    print("Fictional registry initialized. Private operator tokens (expire in 7 days):",path)
    print("Do not share this file. The application never needs a paid API key for the synthetic demo.")

def dispatch_job(store,job):
    """No network/provider actions here. Receipt contains metadata only."""
    payload=job["payload"]
    if job["kind"]=="session.event":
        if set(payload)!={"session_id","event_id","seq"}:return store.fail(job,"invalid")
        with store.tx(False) as c:
            r=c.one("SELECT seq FROM ds_events WHERE tenant_id=? AND session_id=? AND event_id=?",
                    (job["tenant_id"],payload["session_id"],payload["event_id"]))
        if not r or r["seq"]!=payload["seq"]:return store.fail(job,"invalid")
        store.finish(job,{"outcome":"event_observed","seq":r["seq"],"external_action":False})
    elif job["kind"]=="service.check":
        store.finish(job,{"outcome":"worker_healthy","external_action":False})
    else:store.fail(job,"unsupported")

def work(service,args):
    service.initialize()
    owner="w-"+secrets.token_hex(10);running=True
    def stop(*_):
        nonlocal running
        running=False
    for sig in (signal.SIGINT,signal.SIGTERM):signal.signal(sig,stop)
    while running:
        job=service.store.claim(owner,lease_seconds=30,kinds=["session.event","service.check"])
        if job:
            try:dispatch_job(service.store,job)
            except DomainError as e:
                if e.code!="lease_lost":service.store.fail(job,"internal")
            except (OSError,TimeoutError):service.store.fail(job,"unavailable")
        if args.once:break
        if not job:time.sleep(args.interval)

def setup_parser():
    p=argparse.ArgumentParser(description="Disha 2 • fictional conversations only")
    sub=p.add_subparsers(dest="command",required=True)
    sub.add_parser("personal-access",help="create a one-day access code for the private local journal")
    b=sub.add_parser("bootstrap",help="provision one synthetic tenant without printing keys")
    b.add_argument("--tenant",default="demo-clinic");b.add_argument("--credentials")
    sub.add_parser("migrate",help="perform non-destructive schema initialization")
    a=sub.add_parser("api",help="serve v2 control plane/console")
    a.add_argument("--host",default="127.0.0.1");a.add_argument("--port",type=int,default=8780)
    a.add_argument("--workers",type=int,default=1)
    w=sub.add_parser("worker");w.add_argument("--once",action="store_true");w.add_argument("--interval",type=float,default=.5)
    i=sub.add_parser("issue-token",help="trusted local operator: print one new synthetic credential in this terminal only")
    i.add_argument("--tenant",required=True);i.add_argument("--actor",required=True)
    i.add_argument("--role",required=True,choices=("admin","clinician","reviewer","auditor","support"))
    return p

def main(argv=None):
    args=setup_parser().parse_args(argv)
    dsn=default_dsn()
    if args.command=="api":
        if args.workers<1 or args.workers>64 or not 1<=args.port<=65535:raise SystemExit("Invalid port or worker count")
        if args.workers>1 and not dsn.startswith(("postgres://","postgresql://")):
            raise SystemExit("Use PostgreSQL for the multi-worker profile; SQLite is a single-host development option.")
        import uvicorn
        uvicorn.run("disha_platform.api:build_app",factory=True,host=args.host,port=args.port,
            workers=args.workers,access_log=False,log_level="warning",ws_max_size=8192,ws_max_queue=16)
        return 0
    svc=Service(dsn)
    try:
        if args.command=="personal-access":
            if os.getenv("DISHA_PERSONAL")!="1":raise SystemExit("Use the personal launcher.")
            from . import personal
            print(personal.create_access(svc))
        elif args.command=="bootstrap":bootstrap(svc,args)
        elif args.command=="migrate":svc.initialize();print("Schema ready for synthetic workloads.")
        elif args.command=="worker":
            if not .05<=args.interval<=60:raise SystemExit("Worker interval must be between .05 and 60 seconds")
            work(svc,args)
        elif args.command=="issue-token":
            svc.initialize();print(svc.store.issue_token(args.tenant,args.actor,args.role))
    except FileExistsError:
        print("Credential file exists; refusing to overwrite. Open it locally or use issue-token.",file=sys.stderr);return 2
    finally:svc.store.close()
    return 0
if __name__=="__main__":raise SystemExit(main())

