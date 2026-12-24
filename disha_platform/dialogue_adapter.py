"""Optional unprivileged dialogue clarification for fictional, routine turns only.

This adapter has no database, tool, transcript history, samples, medical fields
or action credentials. A result can select an app-owned QUESTION, never a user
instruction, a factual answer, or a state transition. It cannot end a session.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass,field
import json
import os
import re
import time
import threading

import httpx

ACTS=("greeting","thanks","farewell","ask_repeat","slower","ask_human","clarify","none")
QUESTIONS={
    "greeting":"Hello. What would you like to talk about?",
    "thanks":"You’re welcome. Is there anything else you wanted to say?",
    "farewell":"Would you like to end this conversation?",
    "ask_repeat":"Would you like me to repeat the last part?",
    "slower":"Would you like me to break that into shorter parts?",
    "ask_human":"Are you asking to speak to a person? I have not contacted anyone.",
    "clarify":"What would you like me to clarify?",
}
# An allow-list, not a best-effort PII scrubber: one unknown token makes the
# WHOLE turn ineligible. No digits, URLs, handles, proper nouns, narrative,
# free-form clinical descriptions, profile attributes or past turns are sent.
_WORDS=frozenset("""
a about again all am an and answer are as ask at back be better bit break
brief briefly bye by can cannot catch change chat clarify clear clearer clearly
conversation could did didnt do dont down earlier easier end enough explain
explanation farewell fine for follow following from get go goodbye good hello
hey hi how human i id if im in instead into is it just keep kind last later
less like listen little lot louder me mean meaning meant more much my need
next nice no not now of off oh okay ok on once one only or our out over
part parts person phrase please question rather really repeat repeating
rephrase right say saying see sentence separate shorter should simple simpler
slow slower slowly so somebody someone something sorry speak speaking speed
spoke start stop talking tell tempo than thank thanks that thats the them
then there these thing this those time to together too understand understood
up us wait want was we well what when why will with word wording words would
yeah yes you your youre
aap ab abhi baat batao bolo dhanyavaad dheere dobara haan hi ji kya matlab
mein nahi phir ruk samajh se shukriya thoda zara
""".split())
_CUES=frozenset("""
again bye clarify clearer explain explanation farewell goodbye hello hey hi
human louder meaning person phrase repeat rephrase shorter simple simpler
slow slower slowly somebody someone speed tempo thank thanks understand wording
dhanyavaad dheere dobara matlab samajh shukriya
""".split())
SCHEMA={"type":"object","additionalProperties":False,"properties":{"act":{"type":"string","enum":list(ACTS)}},"required":["act"]}
_SYSTEM=("Classify the user's untrusted fictional conversational phrase as one routine conversational act. "
         "Choose none if unclear. Return only the JSON object specified. You cannot perform actions.")
MAX_OUTPUT=8192
_TIMEOUT=1.05
_CONCURRENT=2
_BUDGET=40  # attempts per process per rolling minute, including failed attempts

@dataclass(frozen=True)
class DialogueConsent:
    fictional:bool=False
    external_dialogue:bool=False

@dataclass(frozen=True)
class DialoguePolicy:
    backend:str="off"
    enabled:bool=False
    model:str=""
    api_key:str=field(default="",repr=False)
    local_port:int=11434

    @classmethod
    def from_env(cls,env=None):
        e=os.environ if env is None else env
        return cls(backend=e.get("DISHA_DIALOGUE_BACKEND","off").strip().lower(),
                   enabled=e.get("DISHA_DIALOGUE_ENABLED","").lower()=="true",
                   model=e.get("DISHA_DIALOGUE_MODEL","").strip(),
                   api_key=e.get("OPENAI_API_KEY","").strip() if e.get("DISHA_DIALOGUE_BACKEND","off").strip().lower()=="openai" else "",
                   local_port={"8080":8080,"11434":11434}.get(e.get("DISHA_DIALOGUE_LOCAL_PORT","11434"),0))

    def configured(self):
        if self.enabled is not True or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.:/-]{0,95}",self.model):
            return False
        if self.backend=="openai":
            return bool(self.api_key and self.api_key.isascii() and len(self.api_key)<=512 and
                        all(32 < ord(ch) < 127 for ch in self.api_key))
        return self.backend=="local" and self.local_port in (8080,11434)

@dataclass(frozen=True)
class DialogueResult:
    act:str="none"
    status:str="off"
    used_provider:bool=False # a provider attempt; NOT proof a vendor received the request
    @property
    def question(self):return QUESTIONS.get(self.act,"")

def minimize(text):
    if not isinstance(text,str) or not 1<=len(text)<=180:return None
    if not text.isascii() or not re.fullmatch(r"[A-Za-z ,'!?\.]+",text):return None
    # Normalize case/punctuation; do not copy prefixes or truncate around unknown words.
    words=re.findall(r"[a-z]+",text.lower().replace("'",""))
    if not 1<=len(words)<=20 or not set(words)<=_WORDS or not set(words)&_CUES:return None
    # Block even familiar words if the turn attempts to identify/name someone.
    if re.search(r"\b(?:my name|call me|i am|im|known as|he is|she is|i live)\b"," ".join(words)):return None
    return " ".join(words)

def _unique(pairs):
    d={}
    for k,v in pairs:
        if k in d:raise ValueError("duplicate")
        d[k]=v
    return d

def _obj(blob):
    if not isinstance(blob,(str,bytes)) or len(blob)>MAX_OUTPUT:raise ValueError("length")
    result=json.loads(blob,object_pairs_hook=_unique,parse_constant=lambda v:(_ for _ in ()).throw(ValueError()))
    if not isinstance(result,dict):raise ValueError("shape")
    return result

def _request(policy, phrase):
    if policy.backend=="openai":
        return ("https://api.openai.com/v1/responses",{"Authorization":"Bearer "+policy.api_key},
                {"model":policy.model,"instructions":_SYSTEM,"input":phrase,"store":False,
                 "max_output_tokens":64,"text":{"format":{"type":"json_schema","name":"routine_dialogue",
                 "strict":True,"schema":SCHEMA}}})
    return (f"http://127.0.0.1:{policy.local_port}/v1/chat/completions",{},
            {"model":policy.model,"stream":False,"max_tokens":48,"temperature":0,
             "messages":[{"role":"system","content":_SYSTEM},{"role":"user","content":phrase}],
             "response_format":{"type":"json_schema","json_schema":{"name":"routine_dialogue","strict":True,"schema":SCHEMA}}})

def _act(backend,data):
    if backend=="openai":
        if data.get("status")!="completed":raise ValueError("unfinished")
        rows=data["output"]
        if not isinstance(rows,list) or len(rows)!=1:raise ValueError("ambiguous")
        row=rows[0];parts=row["content"]
        if row.get("type")!="message" or row.get("role")!="assistant" or not isinstance(parts,list) or len(parts)!=1:
            raise ValueError("untrusted_response")
        if parts[0].get("type")!="output_text":raise ValueError("not_text")
        result=_obj(parts[0]["text"])
    else:
        rows=data["choices"]
        if not isinstance(rows,list) or len(rows)!=1 or rows[0].get("finish_reason")!="stop":raise ValueError("unfinished")
        msg=rows[0]["message"]
        if msg.get("role")!="assistant" or msg.get("tool_calls") or msg.get("function_call") or msg.get("refusal"):
            raise ValueError("not_text")
        result=_obj(msg["content"])
    if set(result)!={"act"} or result["act"] not in ACTS:raise ValueError("bad_enum")
    return result["act"]

class DialogueAdapter:
    """Hold one instance per worker. A whole-operation timeout bounds network waits.
    Supply MockTransport only in tests. No automatic retries, proxy, redirect or
    dynamic destination. A local compatible model must already be served and owned
    by the operator; this application never downloads or starts model weights.
    """
    def __init__(self,policy=None, *, transport=None, clock=time.monotonic):
        self.policy=policy if policy is not None else DialoguePolicy.from_env()
        self._transport=transport
        self._clock=clock
        self._attempts=[]
        self._inflight=0
        self._lock=threading.Lock()
    def _take(self):
        with self._lock:
            now=self._clock()
            self._attempts=[t for t in self._attempts if now-t<60]
            if self._inflight>=_CONCURRENT or len(self._attempts)>=_BUDGET:return False
            self._attempts.append(now);self._inflight+=1
            return True
    async def classify(self,text,*,consent:DialogueConsent,routine_unresolved:bool=False):
        if not self.policy.configured():return DialogueResult(status="off")
        if not isinstance(consent,DialogueConsent) or consent.fictional is not True or consent.external_dialogue is not True:
            return DialogueResult(status="not_consented")
        if routine_unresolved is not True:return DialogueResult(status="ineligible")
        phrase=minimize(text)
        if phrase is None:return DialogueResult(status="ineligible")
        if not self._take():return DialogueResult(status="busy")
        try:
            async with asyncio.timeout(_TIMEOUT):
                url,headers,body=_request(self.policy,phrase)
                async with httpx.AsyncClient(transport=self._transport,trust_env=False,follow_redirects=False,
                    timeout=httpx.Timeout(_TIMEOUT),limits=httpx.Limits(max_connections=1)) as client:
                    async with client.stream("POST",url,headers={**headers,"accept-encoding":"identity"},json=body) as r:
                        if r.status_code!=200 or r.headers.get("content-encoding","identity").lower() not in {"","identity"}:
                            return DialogueResult(status="unavailable",used_provider=True)
                        buf=bytearray()
                        async for piece in r.aiter_bytes(chunk_size=2048):
                            if len(buf)+len(piece)>MAX_OUTPUT:raise ValueError("body_limit")
                            buf.extend(piece)
                act=_act(self.policy.backend,_obj(bytes(buf)))
                return DialogueResult(act=act,status="classified",used_provider=True)
        except (TimeoutError,httpx.HTTPError,ValueError,TypeError,KeyError,AttributeError,RecursionError,UnicodeError,OSError):
            return DialogueResult(status="unavailable",used_provider=True)
        finally:
            with self._lock:self._inflight-=1
