"""Private coordination for optional model hints. Only deterministic code can act."""
from __future__ import annotations
import asyncio
from contextlib import suppress
from dataclasses import dataclass
import threading
import time

from . import dialogue, dialogue_preflight as preflight
from .dialogue_adapter import ACTS, DialogueAdapter,DialogueConsent
from .local_medgemma import LocalMedGemma,INTENTS

@dataclass(frozen=True)
class Suggestion:
    """Server-side only; epoch + snapshot must be consumed in the commit transaction."""
    provider:str
    epoch:int
    snapshot:str
    intent:str

# Render app-owned questions, never model prose. No confirmation can carry a cached
# plan or price; the next explicit reply must hit the deterministic source resolver.
_MESSAGES={
  "meal_lookup":("confirm_meal_lookup","Do you mean you would like me to check the current dinner entry in your plan?"),
  "price_lookup":("confirm_price_lookup","Would you like me to check your current membership price?"),
  "clinical_question":("clarify_clinical","Could you say more about your question? I cannot diagnose, prescribe or decide what treatment is right for you."),
  "urgent_possible":("clarify_urgent","Is anyone in immediate danger right now? If so, contact local emergency services. I cannot contact them for you."),
  "identity_question":("identity","I am Disha, an AI assistant, not a human clinician."),
  "activity_question":("clarify_activity","Are you asking about the exercise entry in your plan? I cannot decide whether an activity is safe for you."),
  "food_question":("clarify_food","Are you asking about food listed in your plan, or something else?"),
  "coaching_question":("clarify_coaching","Which part of your check-in would you like to discuss?"),
  "contact_request":("clarify_contact","Are you asking to contact someone? I have not placed a call or sent a message."),
  "social_greeting":("greeting","Hi, I’m listening. What would you like to talk about?"),
  "social_positive":("confirm_feeling","Do you mean you’re feeling okay, or did I misunderstand?"),
  "social_negative":("clarify_feeling","Would you like to tell me a little more?"),
  "social_thanks":("thanks","You’re welcome. Is there anything else you wanted to say?"),
  "social_ack":("clarify","What would you like to talk about next?"),
  "social_farewell":("confirm_farewell","Would you like to close this conversation?"),
  "repeat_request":("clarify_repeat","Which part would you like me to repeat?"),
  "help_request":("clarify_help","Which part of using Disha would you like help with?"),
  "slower":("clarify_pace","Would it help if I broke that into shorter parts?"),
  "clarify":("clarify","Could you say that another way so I don’t misunderstand?"),
}
_MAP={"greeting":"social_greeting","thanks":"social_thanks","farewell":"social_farewell",
      "ask_repeat":"repeat_request","slower":"slower","ask_human":"contact_request","clarify":"clarify"}
_CORROBORATE={"social_positive":"welfare_positive","social_thanks":"thanks",
              "social_greeting":"greeting","social_farewell":"farewell","social_negative":"welfare_negative","social_ack":"acknowledge"}

def render(suggestion):
    """Return a fixed (act, text). No API, persistence, receipt, medical fact or action."""
    if not isinstance(suggestion,Suggestion) or suggestion.provider not in preflight.PROVIDERS:return _MESSAGES["clarify"]
    return _MESSAGES.get(suggestion.intent,_MESSAGES["clarify"])

class ModelRouter:
    def __init__(self,local=None,remote=None,*,clock=time.monotonic):
        self.local=local if local is not None else LocalMedGemma.from_env()
        self.remote=remote if remote is not None else DialogueAdapter()
        self.clock=clock
        self._smoke_lock=threading.Lock()
        self._next_smoke=-float("inf")
        self._verified_until=-float("inf")
        self._failed_until=-float("inf")

    def caps(self):
        lc=self.local.capabilities()
        if lc["enabled"]:
            state={"ready":"verified","smoke_required":"configured"}.get(lc["state"],"unavailable")
            return {"enabled":True,"provider":"local-medgemma","state":state,"detail":lc["detail"]}
        p=self.remote.policy
        if not p.enabled:
            return {"enabled":False,"provider":"none","state":"disabled","detail":"No optional model is enabled. Built-in conversation still works."}
        name={"openai":"openai","local":"local-compatible"}.get(p.backend,"none")
        now=self.clock()
        state=("unavailable" if not p.configured() or now<self._failed_until else
               "verified" if now<self._verified_until else "configured")
        return {"enabled":True,"provider":name,"state":state,"detail":{
            "verified":"A fixed fictional probe returned the expected social label in this worker.",
            "configured":"Configured but not yet verified. Run the optional fictional smoke check.",
            "unavailable":"Model configuration or connectivity is unavailable. Built-in conversation still works."}[state]}

    async def smoke(self):
        info=self.caps()
        if not info["enabled"]:return {**info,"passed":False}
        if not self._smoke_lock.acquire(False):return {**info,"passed":False,"reason":"smoke_busy"}
        try:
            if self.clock()<self._next_smoke:return {**self.caps(),"passed":False,"reason":"smoke_cooldown"}
            self._next_smoke=self.clock()+30
            if info["provider"]=="local-medgemma":
                result=await self.local.smoke()
                return {**self.caps(),"passed":result.get("passed") is True}
            if not self.remote.policy.configured():return {**self.caps(),"passed":False}
            self._verified_until=-float("inf")
            result=await self.remote.classify("Could you say that again please?",consent=DialogueConsent(True,True),routine_unresolved=True)
            ok=result.status=="classified" and result.act=="ask_repeat"
            self._verified_until=self.clock()+900 if ok else -float("inf")
            self._failed_until=-float("inf") if ok else self.clock()+30
            return {**self.caps(),"passed":ok}
        except Exception:
            self._verified_until=-float("inf");self._failed_until=self.clock()+30
            return {**self.caps(),"passed":False}
        finally:
            self._smoke_lock.release()

    async def suggest(self,svc,cookie,sid,event,version,text,epoch):
        info=self.caps()
        if info["state"]!="verified" or type(epoch) is not int or epoch<1:return None
        provider=info["provider"];local=provider=="local-medgemma"
        args=(svc,cookie,sid,event,version,text)
        worker=None
        try:
            # No SQL connection or row lock survives any model/HTTP await.
            view=await asyncio.to_thread(preflight.inspect,*args)
            if not view or not view["local_eligible" if local else "external_eligible"]:return None
            if not await asyncio.to_thread(preflight.claim,*args,epoch,view["snapshot"],provider):return None
            def still_current():
                return preflight.current_eligible(svc,cookie,sid,epoch,provider)
            if not await asyncio.to_thread(still_current):return None
            operation=(self.local.classify(text,context=view["context"],consent=True) if local else
                       self.remote.classify(text,consent=DialogueConsent(True,True),routine_unresolved=True))
            # Set a second outer bound; providers also enforce their own wall timeout.
            call_budget=min(8.25,self.local.settings.timeout+.2) if local else 1.3
            async with asyncio.timeout(call_budget):
                worker=asyncio.create_task(operation)
                while True:
                    completed,_=await asyncio.wait({worker},timeout=.12)
                    if not await asyncio.to_thread(still_current):return None
                    if completed:break
                val=worker.result()
            if local:
                if not isinstance(val,dict) or set(val)!={"intent"} or val["intent"] not in INTENTS:return None
                label=val["intent"]
            else:
                if val.status!="classified" or val.act not in ACTS or val.act=="none":
                    if val.status=="unavailable":
                        self._verified_until=-float("inf");self._failed_until=self.clock()+30
                    return None
                label=_MAP.get(val.act)
            if not label or label=="no_match":return None
            if label in _CORROBORATE and (dialogue.reply(text) or {}).get("act")!=_CORROBORATE[label]:
                label="clarify"
            return Suggestion(provider,epoch,view["snapshot"],label)
        except asyncio.CancelledError:raise
        except Exception:return None
        finally:
            if worker is not None and not worker.done():
                worker.cancel()
                with suppress(asyncio.CancelledError,Exception):
                    await worker
