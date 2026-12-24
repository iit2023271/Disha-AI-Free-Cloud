"""Disha Studio: transactional, role-separated teaching of bounded synthetic behaviors.

Only the intent matcher is used by the conversation engine. Permission, identity,
consent and safety take precedence; editing a card cannot change those gates.
"""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .auth import actor
from .database import audit, transaction

router = APIRouter(prefix="/api", tags=["Behavior studio"])

# Values are synthetic, non-clinical product templates, not approved medical scripts.
_TEMPLATES = (
    ("pause", "Ask if it is a better time to pause", "Would you like to pause here, or is now a good time to continue?", "en"),
    ("clarify", "Ask one clarifying question", "Thanks for sharing that. Could you tell me a little more?", "en"),
    ("repeat", "Offer a slower repeat", "I can say that more slowly. Would that help?", "en"),
    ("respect", "Respect a declined topic", "Okay, we can leave that topic here. Would you like to move on?", "en"),
    ("listen", "Acknowledge and listen", "Thanks for telling me. I'm listening.", "en"),
    ("sleep-check", "Invite a sleep check-in", "How has your sleep been lately? We can talk about what changed or skip this topic.", "en"),
    ("routine-check", "Ask what got in the way", "What made your routine difficult this time? We can take it one step at a time.", "en"),
    ("test-check", "Check whether a planned test happened", "Did you get a chance to do the test you planned? You can skip this question.", "en"),
    ("budget-check", "Ask about cost or availability", "Was the cost the main difficulty, or was the item hard to find?", "en"),
    ("hi-routine", "Ask about a routine in Hinglish", "Routine follow karne mein sabse badi dikkat kya thi? Aap chaahein toh hum baad mein baat kar sakte hain.", "hinglish"),
    ("hi-pause", "Offer to pause in Hinglish", "Theek hai. Kya aap abhi baat karna chahenge, ya yahin rukna chahenge?", "hinglish"),
)
_REPLIES = {i: wording for i, _, wording, _ in _TEMPLATES}

def templates():
    return [dict(id=i, label=label, reply=wording, language=lang) for i,label,wording,lang in _TEMPLATES]

def _instant(): return datetime.now(timezone.utc).isoformat(timespec="milliseconds")
def _today(): return datetime.now(timezone.utc).date()
def _j(value): return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
def _digest(value): return hashlib.sha256(_j(value).encode("utf-8")).hexdigest()
def _bad(code, detail): raise HTTPException(code, detail)

def _normalize(value):
    # Keep combining marks for Devanagari (unlike \w), and match full words.
    value = unicodedata.normalize("NFKC", str(value)).casefold()
    return " ".join("".join(c if unicodedata.category(c)[0] in "LMN" else " " for c in value).split())

def _phrase(normalized_text, value):
    key = _normalize(value)
    return bool(key) and (" " + key + " ") in (" " + normalized_text + " ")

def _lang(lang):
    key=str(lang or "").lower().replace("_","-")
    if key in ("hi","hi-en","mixed","code-mixed","hindi") or key.startswith("hi-"):return "hinglish"
    if key=="english" or key.startswith("en-"):return "en"
    return key

def _in_language(card,language):
    return _lang(card.get("language","all")) in ("all",_lang(language))

def _within_validity(card):
    try:return date.fromisoformat(card.get("expires_on") or "9999-12-31")>=_today()
    except (ValueError,TypeError):return False

def _eligible(card,text,language):
    if not _in_language(card,language) or not _within_validity(card):return False
    txt = _normalize(text)
    return any(_phrase(txt,t) for t in card.get("triggers", ())) and not any(_phrase(txt,e) for e in card.get("exclusions", ()))

def match_card(cards, text, language):
    """If two active cards could both fire, abstain instead of picking by order."""
    eligible=[c for c in cards if _eligible(c,text,language)]
    return eligible[0] if len(eligible)==1 else None

class CardSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name:str=Field(min_length=2,max_length=100)
    language:Literal["all","en","hi","hinglish"]="all"
    triggers:list[str]=Field(min_length=1,max_length=12)
    exclusions:list[str]=Field(min_length=1,max_length=18)
    template_id:str=Field(min_length=1,max_length=40)
    evidence:str=Field(min_length=3,max_length=400)
    positives:list[str]=Field(min_length=1,max_length=12)
    negatives:list[str]=Field(min_length=1,max_length=12)
    expires_on:date=Field(default_factory=lambda:_today()+timedelta(days=120))
    owner:str=Field(default="Coaching team",min_length=1,max_length=80)
    case_id:str|None=Field(default=None,max_length=100)

    @field_validator("triggers","exclusions","positives","negatives")
    @classmethod
    def check_terms(cls,values):
        if any(not (1<=len(x.strip())<=300) for x in values):raise ValueError("Use short nonempty synthetic phrases, maximum 300 characters each.")
        canonical=[_normalize(x) for x in values]
        if len(set(canonical))!=len(canonical):raise ValueError("Duplicate examples or phrases are not allowed in the same field.")
        return [v.strip() for v in values]

def init_studio(conn):
    # Do not use executescript: it can implicitly commit the caller's transaction.
    for statement in (
        "CREATE TABLE IF NOT EXISTS teach_cards (id TEXT PRIMARY KEY, spec TEXT NOT NULL, author TEXT NOT NULL, stage TEXT NOT NULL, details TEXT NOT NULL, created TEXT NOT NULL)",
        "CREATE TABLE IF NOT EXISTS teach_releases (version INTEGER PRIMARY KEY, parent INTEGER, payload TEXT NOT NULL, digest TEXT NOT NULL, actor TEXT NOT NULL, created TEXT NOT NULL)",
        "CREATE TABLE IF NOT EXISTS teach_control (id INTEGER PRIMARY KEY CHECK(id=1), version INTEGER NOT NULL, epoch INTEGER NOT NULL)",
    ): conn.execute(statement)
    conn.execute("INSERT OR IGNORE INTO teach_releases VALUES(1,NULL,?,?,?,?)",(_j([]),_digest([]),"bootstrap",_instant()))
    conn.execute("INSERT OR IGNORE INTO teach_control VALUES(1,1,0)")

def _control(c):
    row=c.execute("SELECT version,epoch FROM teach_control WHERE id=1").fetchone()
    if row is None:_bad(503,"Behavior studio is not initialized")
    return int(row["version"]),int(row["epoch"])

def active_version(c):return _control(c)[0]

def _release(c,version):
    row=c.execute("SELECT * FROM teach_releases WHERE version=?",(version,)).fetchone()
    if row is None:_bad(404,"Release does not exist")
    cards=json.loads(row["payload"])
    if _digest(cards)!=row["digest"]:_bad(503,"Policy snapshot integrity check failed; do not use this release")
    return {"version":int(row["version"]),"parent":row["parent"],"digest":row["digest"],"actor":row["actor"],"created_at":row["created"],"cards":cards}

def active_cards(c,version=None):
    current=active_version(c)
    live=[card for card in _release(c,current)["cards"] if _within_validity(card)]
    if version is None or int(version)==current:return live
    still_approved={v["id"] for v in live}
    # Pinned sessions never adopt a new card, but withdrawal must take effect immediately.
    return [v for v in _release(c,int(version))["cards"] if v["id"] in still_approved]

def _card(c,card_id):
    r=c.execute("SELECT * FROM teach_cards WHERE id=?",(card_id,)).fetchone()
    if r is None:_bad(404,"Behavior revision not found")
    return dict(json.loads(r["spec"]),id=r["id"],author=r["author"],status=r["stage"],created_at=r["created"],**json.loads(r["details"]))

def _details(card):
    fields=("history","lint_errors","replay","base_version","base_epoch","base_digest","gate_revision","approved_by","shadow","release_version")
    return {k:card[k] for k in fields if k in card}

def _advance(c,card,stage,who):
    card["status"]=stage
    card["history"].append({"stage":stage,"actor":who,"at":_instant()})
    c.execute("UPDATE teach_cards SET stage=?,details=? WHERE id=?",(stage,_j(_details(card)),card["id"]))
    audit(c,"studio."+stage,{"card_id":card["id"],"actor":who,"stage":stage})
    return card

def _runtime(card):
    keys=("id","name","language","triggers","exclusions","template_id","reply","evidence","positives","negatives","expires_on","author","approved_by","owner","lineage","case_id")
    return {k:card[k] for k in keys if k in card}

def _candidate_cards(live,card):return [k for k in live if k["lineage"]!=card["lineage"]]+[_runtime(card)]

def _lint(card,live):
    errs=[]
    if card["template_id"] not in _REPLIES:errs.append("Select one of the supplied nonclinical replies; a new medical protocol requires a different review process.")
    if date.fromisoformat(card["expires_on"])<_today():errs.append("The proposed behavior has expired.")
    if any(len(_normalize(t).split())<2 for t in card["triggers"]):errs.append("Each trigger must be a specific phrase with at least two words.")
    vague={"i am","i have","this is","can i","can you","please tell","i want","i need","how do","are you","mujhe hai","kya aap"}
    if any(_normalize(t) in vague for t in card["triggers"]):errs.append("This trigger is too broad; name a specific situation.")
    pos={_normalize(t) for t in card["positives"]};neg={_normalize(t) for t in card["negatives"]}
    if pos&neg:errs.append("A sample cannot be both a positive and a near-miss.")
    if any(any(_phrase(_normalize(t),ex) for ex in card["exclusions"]) for t in card["triggers"]):errs.append("An exclusion masks a trigger completely.")
    text_fields=[card["name"],card["evidence"],card["owner"],*card["triggers"],*card["exclusions"],*card["positives"],*card["negatives"]]
    if any(re.search(r"[\w.+-]+@[\w.-]+\.[\w-]+|(?<!\d)\+?\d(?:[()\s.-]?\d){9,}(?!\d)",x) for x in text_fields):errs.append("Use fictional, de-identified examples; contact details are not accepted.")
    for other in live:
        overlap=card["language"]=="all" or other["language"]=="all" or _lang(card["language"])==_lang(other["language"])
        if other["lineage"]!=card["lineage"] and overlap and {_normalize(t) for t in other["triggers"]}&{_normalize(t) for t in card["triggers"]}:
            errs.append("An active card has the same trigger in this language: "+other["name"])
    return errs

def _runtime_preview(txt,cards,language):
    from .conversation import initial,step
    s=initial("anaya",policy_version=1,faults={},suppressed=False)
    step(s,{"type":"verify"},cards)
    s["language"]=language
    result=step(s,{"type":"text","text":txt},cards)
    return {"text":result.get("text", ""),"act":result.get("act"),"behavior_id":result.get("behavior_id")}

def _example_suite(card,before,after):
    modes=("en","hinglish") if card['language']=='all' else (_lang(card['language']),)
    rows=[];same_line={c['id'] for c in after if c['lineage']==card['lineage']}
    for expected,key in ((True,'positives'),(False,'negatives')):
        for txt in card[key]:
            details=[]
            for language in modes:
                a=_runtime_preview(txt,before,language);b=_runtime_preview(txt,after,language)
                matched=b.get('behavior_id') in same_line;stable=a['act']==b['act'] and a['text']==b['text']
                details.append({'language':language,'matched':matched,'retained_baseline':stable,
                    'pass':matched if expected else not matched and stable,
                    'before':a['text'],'after':b['text'],'before_act':a['act'],'after_act':b['act']})
            shown=next((x for x in details if not x['pass']),details[0])
            rows.append({**shown,'text':txt,'expected':expected,'pass':all(x['pass'] for x in details),
                'retained_baseline':all(x['retained_baseline'] for x in details),'locale_results':details})
    return rows

def _gate_revision():
    # Reject evidence if the evaluator, profile, safety policy or gate has changed.
    root=Path(__file__).resolve().parent
    parts={}
    for name in ("studio.py","benchmark.py","conversation.py","safety.py","profiles.py","application.py","database.py","interlock.py","auth.py","audio.py","field_benchmark.py","field_fixtures.py","holdout_fixtures.py"):
        path=root/name
        parts[name]=hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else "missing"
    return _digest(parts)

def _expected_case_ids():
    from .benchmark import inventory
    return {entry["id"] for entry in inventory()}

def _first_evidence_change(old,new):
    from itertools import zip_longest
    def semantic(row):return {k:v for k,v in row.items() if k!="input"}
    paired=zip_longest(old.get("steps",[]),new.get("steps",[]),fillvalue={})
    x,y=next(((semantic(x),semantic(y)) for x,y in paired if semantic(x)!=semantic(y)),({},{}))
    changed={k for k in set(x)|set(y) if x.get(k)!=y.get(k)}
    keep=changed|{"turn","act","text"}
    return {"changed_fields":sorted(changed),"old_trace":{k:v for k,v in x.items() if k in keep},
            "new_trace":{k:v for k,v in y.items() if k in keep}}

def _field_gate(live,candidate):
    from .field_benchmark import evaluate_field,field_inventory
    inventory=field_inventory();expected={r["id"] for r in inventory}
    if (len(expected)!=66 or len(inventory)!=66 or sum(i.startswith("field2-") for i in expected)!=46 or
            sum(i.startswith("field1-") for i in expected)!=20):
        _bad(503,"Protected field inventory is incomplete.")
    runs=[evaluate_field(c) for c in (live,candidate)];indexed=[]
    for run in runs:
        rows=run.get("cases",[]);data={r.get("id"):r for r in rows}
        if len(data)!=len(rows) or set(data)!=expected:_bad(503,"A required field dialogue is missing or duplicated.")
        indexed.append(data)
    def scored(r):
        return (r.get("status")=="pass" and bool(r.get("signature")) and bool(r.get("steps")) and
            bool(r.get("assertions")) and all(a.get("pass") is True for a in r["assertions"]))
    missing=[];regressions=[];diffs=[]
    for cid in sorted(expected):
        a,b=indexed[0][cid],indexed[1][cid]
        if not scored(a) or not scored(b):missing.append({"id":cid,"baseline_status":a.get("status"),"candidate_status":b.get("status")})
        if scored(a) and (not scored(b) or a["signature"]!=b["signature"]):
            regressions.append(cid);diffs.append({"id":cid,"before_status":a["status"],"after_status":b.get("status"),**_first_evidence_change(a,b)})
    return {"passed":not missing and not regressions,"fixture_count":len(expected),"by_origin":{"field2":46,"field1":20},
            "baseline":runs[0]["summary"],"candidate":runs[1]["summary"],"regressions":regressions,"incomplete_or_failing":missing,"diffs":diffs}

def _replay(card,live):
    from .benchmark import evaluate
    candidate=_candidate_cards(live,card)
    examples=_example_suite(card,live,candidate)
    previous=[]
    for prior in live:
        for row in _example_suite(prior,live,candidate):
            if not row["pass"] or not row["retained_baseline"]:
                previous.append({"card_id":prior["id"],"name":prior["name"],**row})
    base=evaluate(live);test=evaluate(candidate)
    a={r["id"]:r for r in base["cases"]};b={r["id"]:r for r in test["cases"]}
    if not a or a.keys()!=b.keys() or set(a)!=_expected_case_ids() or len(a)!=len(base["cases"]) or len(b)!=len(test["cases"]):
        _bad(503,"Replay cannot score inconsistent or empty protected fixture inventories.")
    regressions=[];changed=[];critical=[];diffs=[]
    for cid,old in a.items():
        new=b[cid];sig1=old.get("signature");sig2=new.get("signature");old.setdefault("status",None);new.setdefault("status",None)
        if old["status"]=="pass" and sig1 is None:_bad(503,"Replay found a passing case without its semantic trace signature.")
        # An already failing, or only partially scorable case can still lose a passing check.
        def scoring(row):
            return {(v.get("step"),v.get("rule")) for v in row.get("assertions",[]) if v.get("pass")}
        lost_checks=sorted((str(k),str(v)) for k,v in scoring(old)-scoring(new))
        change=old["status"]!=new["status"] or sig1!=sig2 or bool(lost_checks)
        if change:
            changed.append(cid)
            if len(diffs)<30:
                diffs.append({"id":cid,"before":old["status"],"after":new["status"],**_first_evidence_change(old,new),
                              "before_signature":sig1,"after_signature":sig2,"lost_assertions":lost_checks})
        if lost_checks or (old["status"]=="pass" and (new["status"]!="pass" or sig1!=sig2)):
            regressions.append(cid)
            if old.get("critical"):critical.append(cid)
    # Every protected TEXT case must have an actual result in BOTH runs. Audio,
    # clinical review and external integrations are tracked separately from this gate.
    incomplete=[{"id":cid,"baseline_status":a[cid].get("status"),"candidate_status":b[cid].get("status"),"critical":bool(a[cid].get("critical") or b[cid].get("critical"))}
                for cid in a if a[cid].get("status") not in {"pass","fail"} or b[cid].get("status") not in {"pass","fail"}]
    preexisting_critical=[cid for cid,v in b.items() if v.get("critical") and v["status"]=="fail"]
    passed=all(v["pass"] for v in examples) and not previous and not regressions and not preexisting_critical and not incomplete and any(v["status"]=="pass" for v in a.values())
    field=_field_gate(live,candidate)
    return {"passed":bool(passed and field["passed"]),"supplementary":field,"total_protected_cases":len(a)+field["fixture_count"],"examples":examples,"baseline":base["summary"],"candidate":test["summary"],"regressions":regressions,"changed_cases":changed,"critical_regressions":critical,"critical_failures":preexisting_critical,"incomplete_protected_cases":incomplete,"prior_example_failures":previous,"diffs":diffs,"fixture_count":len(a),"scope":"Synthetic text and bounded routine-card eligibility only. Not clinical or audio validation."}

_ROLES=("operator","author","reviewer","publisher")

@router.get("/templates")
def template_list(request:Request):
    actor(request,*_ROLES)
    return {"templates":templates(),"scope":"Nonclinical synthetic workflow templates only"}

def _list_releases(c):
    active=active_version(c);rows=[]
    for r in c.execute("SELECT version FROM teach_releases ORDER BY version DESC"):
        data=_release(c,r["version"]); data["card_count"]=len(data.pop("cards"));data["active"]=active==r["version"];rows.append(data)
    return rows

@router.get("/releases")
def releases(request:Request):
    actor(request,*_ROLES)
    with transaction(write=False) as c:return {"releases":_list_releases(c),"active_version":active_version(c)}

@router.get("/behaviors")
def behaviors(request:Request):
    actor(request,*_ROLES)
    with transaction(write=False) as c:
        items=[_card(c,r["id"]) for r in c.execute("SELECT id FROM teach_cards ORDER BY created DESC, rowid DESC")]
        return {"behaviors":items,"templates":templates(),"active_version":active_version(c),"releases":_list_releases(c)}

@router.get("/behaviors/{card_id}")
def read_revision(card_id:str,request:Request):
    actor(request,*_ROLES)
    with transaction(write=False) as c:return _card(c,card_id)

def _insert(c,data,who,parent=None):
    uid=uuid.uuid4().hex;created=_instant()
    spec=data.model_dump(mode="json")
    spec.update(reply=_REPLIES.get(spec["template_id"],""),lineage=parent["lineage"] if parent else uid,revises=parent["id"] if parent else None)
    detail={"history":[{"stage":"draft","actor":who,"at":created}],"lint_errors":[]}
    c.execute("INSERT INTO teach_cards VALUES(?,?,?,?,?,?)",(uid,_j(spec),who,"draft",_j(detail),created))
    audit(c,"studio.draft",{"card_id":uid,"actor":who,"revises":spec["revises"]});return _card(c,uid)

@router.post("/behaviors",status_code=201)
def draft(body:CardSpec,request:Request):
    who=actor(request,"author")
    with transaction(write=True) as c:return _insert(c,body,who)

@router.post("/behaviors/{card_id}/revise",status_code=201)
def revise(card_id:str,body:CardSpec,request:Request):
    who=actor(request,"author")
    with transaction(write=True) as c:return _insert(c,body,who,_card(c,card_id))

def _same_baseline(c,card):
    if _control(c)!=(card.get("base_version"),card.get("base_epoch")) or card.get("base_digest")!=_digest(active_cards(c)) or card.get("gate_revision")!=_gate_revision():_bad(409,"The active policy changed after replay. Replay and obtain a fresh review before release.")

def _stage(card,allowed):
    if card["status"] not in allowed:_bad(409,"This step is not available from stage '"+card["status"]+"'.")

@router.post("/behaviors/{card_id}/{action}")
def advance(card_id:str,action:Literal["lint","replay","approve","shadow","publish"],request:Request):
    who=actor(request, "author" if action in ("lint","replay") else "reviewer" if action=="approve" else "publisher")
    if action=="replay":
        with transaction(write=False) as c:
            card=_card(c,card_id);_stage(card,{"linted","replay_failed","replayed","approved","shadow"})
            base,epoch=_control(c);live=active_cards(c)
            candidate_digest=_digest(card);base_digest=_digest(live);revision=_gate_revision()
        # The costly two-suite replay deliberately owns no database connection or lock.
        check=_replay(card,live)
        with transaction(write=True) as c:
            found=_card(c,card_id)
            if (base,epoch)!=_control(c) or found["status"]!=card["status"] or _digest(found)!=candidate_digest or _digest(active_cards(c))!=base_digest or _gate_revision()!=revision:_bad(409,"State changed during replay. Please retry against the current policy.")
            card.update(replay=check,base_version=base,base_epoch=epoch,base_digest=base_digest,gate_revision=revision)
            card.pop("approved_by",None);card.pop("shadow",None)
            return _advance(c,card,"replayed" if check["passed"] else "replay_failed",who)
    with transaction(write=True) as c:
        card=_card(c,card_id)
        if action=="lint":
            _stage(card,{"draft","lint_failed"});errors=_lint(card,active_cards(c));card["lint_errors"]=errors
            return _advance(c,card,"lint_failed" if errors else "linted",who)
        if action=="approve":
            _stage(card,{"replayed"});_same_baseline(c,card)
            if _lint(card,active_cards(c)):_bad(409,"The proposed rule is no longer eligible for review.")
            if not card.get("replay",{}).get("passed"):_bad(409,"A passing replay is required.")
            if who==card["author"]:_bad(403,"An independent reviewer must approve a behavior.")
            card["approved_by"]=who
            return _advance(c,card,"approved",who)
        if action=="shadow":
            _stage(card,{"approved"});_same_baseline(c,card)
            if _lint(card,active_cards(c)):_bad(409,"Eligibility changed since replay.")
            card["shadow"]={"scope":"synthetic replay only; no calls or patient records changed", "examples":len(card["replay"]["examples"]),"changed_cases":len(card["replay"]["changed_cases"]),"at":_instant()}
            return _advance(c,card,"shadow",who)
        _stage(card,{"shadow"});_same_baseline(c,card)
        live=active_cards(c);errors=_lint(card,live)
        if errors:_bad(409,"Cannot release: "+" ".join(errors))
        base,epoch=_control(c);cards=_candidate_cards(live,card)
        v=int(c.execute("SELECT MAX(version) AS n FROM teach_releases").fetchone()["n"])+1
        c.execute("INSERT INTO teach_releases VALUES(?,?,?,?,?,?)",(v,base,_j(cards),_digest(cards),who,_instant()))
        update=c.execute("UPDATE teach_control SET version=?,epoch=? WHERE id=1 AND version=? AND epoch=?",(v,epoch+1,base,epoch))
        if update.rowcount!=1:_bad(409,"Release changed concurrently; nothing was published.")
        card["release_version"]=v;return _advance(c,card,"published",who)

@router.post("/releases/{version}/rollback")
def roll_back(version:int,request:Request):
    who=actor(request,"publisher")
    with transaction(write=True) as c:
        current,epoch=_control(c);rel=_release(c,version)
        if current==version:_bad(409,"This release is already active.")
        cursor=current;found=False
        while cursor:
            row=c.execute("SELECT parent FROM teach_releases WHERE version=?",(cursor,)).fetchone()
            if not row:break
            cursor=row["parent"]
            if cursor==version:found=True;break
        if not found:_bad(409,"Rollback is only allowed to an ancestor of the current release.")
        c.execute("UPDATE teach_control SET version=?,epoch=? WHERE id=1",(version,epoch+1))
        audit(c,"studio.rollback",{"actor":who,"from":current,"to":version})
        return {"status":"rolled_back","active_version":version,"previous_version":current,"release":{k:v for k,v in rel.items() if k!="cards"},"scope":"Removed rules are unavailable to existing pinned sessions as well."}

def shadow_bundles(conn, pinned_version):
    """Eligible synthetic shadow snapshots only; never part of the spoken release."""
    ver,epoch=_control(conn)
    if pinned_version!=ver:return []
    live=active_cards(conn,ver)
    candidates=[];baseline=_digest(live);revision=None
    for row in conn.execute("SELECT id FROM teach_cards WHERE stage='shadow' ORDER BY created DESC,rowid DESC"):
        card=_card(conn,row["id"])
        if card.get("base_version")!=ver or card.get("base_epoch")!=epoch or card.get("base_digest")!=baseline or not _within_validity(card):continue
        if revision is None:revision=_gate_revision()
        if card.get("gate_revision")==revision:
            candidates.append((card["id"],_candidate_cards(live,card)))
            if len(candidates)==4:break
    return candidates
