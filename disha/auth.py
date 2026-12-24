"""Server-owned role mapping; anonymous mode is a loopback synthetic role simulator."""
import os, hmac
from fastapi import HTTPException
DEMO_ROLES={'operator-a':'operator','coach-a':'author','reviewer-b':'reviewer','release-c':'publisher','admin-local':'admin'}
TERMINAL={'closed','blocked','disconnected'}
def auth_mode():
    value=os.getenv('DISHA_REQUIRE_AUTH','false').strip().lower()
    return {'true':'token','false':'local_demo'}.get(value,'misconfigured')
def actor(req,*roles):
    mode=auth_mode()
    if mode=='misconfigured':raise HTTPException(503,'Invalid authentication settings. No role can act until the server configuration is corrected.')
    if mode=='token':
        kind,sep,provided=(req.headers.get('Authorization') or '').partition(' ')
        if kind.lower()!='bearer' or not sep or not provided:raise HTTPException(401,'Bearer credential required')
        ident=None
        for name,role in DEMO_ROLES.items():
            secret=os.getenv('DISHA_'+role.upper()+'_TOKEN','')
            if secret and hmac.compare_digest(provided.encode(),secret.encode()):
                if ident:raise HTTPException(503,'Role credentials must be distinct')
                ident=name
        if not ident:raise HTTPException(403,'Credential not recognized')
    else:
        ident=req.headers.get('X-Demo-Actor','operator-a')
        if ident not in DEMO_ROLES:raise HTTPException(403,'Unknown local demo identity')
    role=DEMO_ROLES[ident]
    if roles and role not in roles and role!='admin':raise HTTPException(403,'This role cannot perform that action')
    return ident
