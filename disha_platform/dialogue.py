"""Small-talk and conversational repair for the synthetic patient interface.

reply returns a public response or abstains. Context contains only closed
vocabulary labels, never patient or assistant text. A lookup is a request
to re-run today's authorized fact resolver, not permission to display an
earlier answer. Call only after the protected routes, and discard context on
identity change, withdrawal or end-of-session.
"""
import re
import unicodedata
from .conversation_context import social_core, choice, DAY, REVISIT


def context_after(act):
    topic = act if act in ("price", "meal") else ""
    prompt = {"opening": "welfare", "greeting": "welfare",
              "welfare_negative": "listen", "topic_change": "topic"}.get(act, "")
    known = {"opening", "greeting", "welfare_positive", "welfare_negative",
             "acknowledge", "thanks", "farewell", "pause_turn", "social_reply",
             "topic_change", "clarify", "meal", "price"}
    return {"act": act if act in known else "", "prompt": prompt, "topic": topic}


def normalize(text):
    if not isinstance(text, str) or len(text) > 160:
        return ""
    # No deletion of internal words or punctuation; mixed/risky clauses abstain.
    s = unicodedata.normalize("NFKC", text).lower().replace("’", "'")
    return " ".join(s.split()).strip(" .!?।")


def reply(text, context=None):
    s = normalize(text)
    s = re.sub(r"^aam taur par (?:toh? )?", "", s)
    if not s:
        return None
    prev = context_after((context or {}).get("act", ""))
    def out(act, message, lookup=None):
        return {"act": act, "text": message, "lookup": lookup,
                "context": context_after(act)}
    def matches(pattern):
        return re.fullmatch(pattern, s) is not None
    if REVISIT.fullmatch(s):
        return out("clarify","",prev["topic"]) if prev["topic"] else out("clarify","Which part would you like me to go over?")
    day=DAY.fullmatch(s)
    if day:
        if day["mood"] in {"quiet","ordinary","decent","nice","great","good","lovely"}:
            return out("welfare_positive","Thanks for telling me. Anything in particular on your mind?")
        return out("welfare_negative","Sounds like it’s taken a lot out of you. Want to talk about what made it that kind of day?")
    if matches(r"(?:ok|okay|alright)(?:,? thanks)?"):
        return out("acknowledge","I’m listening.")
    if matches(r"not really|nahi (?:ji|really)") and prev["act"] not in {"confirm_meal_lookup","confirm_price_lookup"}:
        return out("clarify","Okay. What did you have in mind instead?")
    sentiment=social_core(text)
    if sentiment=="negative":
        return out("welfare_negative","I’m listening." if prev["prompt"]=="listen" else "I’m sorry things feel rough. What’s been going on?")
    if sentiment=="positive":
        return out("welfare_positive", "Good to hear. I’m here if there’s anything you’d like to talk through." if prev["act"]!="welfare_positive" else "Glad to hear it.")
    if matches(r"hey(?:a| there)?(?:,? disha)?|hi(?:ya| there)?(?:,? disha)?|hello(?: there)?(?:,? disha)?|hii+|hai disha"):
        return out("greeting","Hi, I’m listening. How’s today going?")
    if matches(r"(?:okay|ok|sure|right|alright|sounds good|got it|noted|yes|yep|yeah)(?:,? (?:thanks|thank you|that makes sense|i get it|got it))?"):
        return out("acknowledge","Of course." if prev["act"] in {"thanks","acknowledge"} else "I’m listening.")
    if matches(r"(?:nothing|not) much(?: really| today)?|just (?:checking in|saying (?:hi|hello))|same (?:old|as usual)|nothing in particular|just a normal day"):
        return out("acknowledge","That’s fine. We can keep it short today.")
    if matches(r"(?:i (?:do not|don't) know|not (?:really|sure)|i(?:'m| am) not sure)(?: yet)?"):
        return out("pause_turn","That’s okay. Take your time; we don’t need to decide anything just now.")
    if matches(r"(?:chala |chaala )?(?:baagunna(?:nu)?|bagunna(?:nu)?)|nenu (?:bagunnanu|baagunnanu)|బాగున్నాను|బాగున్నా"):
        return out("welfare_positive","బాగుంది. ఈ రోజు ఏదైనా మాట్లాడాలనుకుంటున్నారా?")
    if matches(r"(?:inka )?bagole(?:du)?|baagoledu|బాగోలేదు"):
        return out("welfare_negative","అలా అనిపిస్తోందా. ఏం జరిగిందో చెప్పాలనుకుంటున్నారా?")
    if matches(r"hi|hey|hello|hey there|hiya|good (morning|afternoon|evening)|namaste|namaskar|नमस्ते|हेलो"):
        if prev["prompt"] == "welfare":
            return out("greeting", "Hi, I’m listening.")
        return out("greeting", "Hi! How are you doing today?")
    if matches(r"how are (you|u)( doing)?|how about you|and you|aap kaise (ho|hain)|tum kaise ho|आप कैसे हैं"):
        return out("social_reply", "I’m here and listening. Thanks for asking.")
    if matches(r"(i('m| am) (doing |feeling )?|feeling |doing )?(good|well|pretty good|great|fine|better|alright)|all good|not bad|sab (theek|thik)( hai)?|main (theek|thik) (hu|hoon)|badiya|बढ़िया|मैं ठीक हूँ"):
        return out("welfare_positive", "Good to hear." if prev["act"] != "welfare_positive" else "Got it.")
    if matches(r"(i('m| am) (feeling |doing )?|feeling |doing )?(not (good|great|well|okay|ok)|bad|low|rough)|not so (good|great)|could be better|theek nahi( hai)?|acha nahi( lag raha)?|ठीक नहीं"):
        return out("welfare_negative", "I’m listening." if prev["prompt"] == "listen" else "I’m sorry it’s been rough. What’s been going on?")
    if matches(r"thanks( a lot)?|thank you( so much)?|shukriya|dhanyavaad|शुक्रिया|धन्यवाद"):
        return out("thanks", "You’re welcome.")
    if matches(r"bye( bye)?|goodbye|see you( later)?|that's all( for now)?|bas itna hi|फिर मिलेंगे"):
        return out("farewell", "Take care. You can come back whenever you like.")
    if matches(r"h+m+|um+|uh+|one (sec|second|moment)|just a (sec|second|moment)|hold on|wait( a second)?|ek (minute|second)|रुको"):
        return out("pause_turn", "Take your time.")
    if matches(r"(can we |let's )?(change (the )?(subject|topic)|talk about something else)|something else|ek aur baat|एक और बात"):
        return out("topic_change", "Sure. What’s on your mind?")
    if matches(r"ok(ay)?|got it|understood|sounds good|i see|haan( ji)?|theek hai|ठीक है"):
        return out("acknowledge", "I’m listening." if prev["prompt"] == "listen" else "Okay.")
    if matches(r"(can you )?(repeat that|say that again)|what was (that|it) again|phir se batao|फिर से बताओ"):
        if prev["topic"]:
            return out("clarify", "", prev["topic"])
        return out("clarify", "Which part would you like me to go over?")
    return None
