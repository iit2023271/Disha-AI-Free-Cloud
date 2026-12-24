"""Decision context for adjacent turns: retain a prior act, not a patient's words.

Yes/no is meaningful only for the question just asked. It never grants
authorization, enables a provider, sends a message, or mutates a source record.
"""

import re
import unicodedata


def cleaned(text):
    t = unicodedata.normalize("NFKC", text).casefold().strip().replace("’", "'")
    return " ".join(t.split()).strip(" .!?।")


def choice(text):
    t = cleaned(text)
    if re.fullmatch(
        r"(?:yes|yep|yup|yeah|that.s right|correct|sure|please do|haan|ha|avunu)(?:,? (?:please|that.s right|go ahead))?",
        t,
    ):
        return "yes"
    if re.fullmatch(r"(?:no|nope|not that|nah|nahi|kaadu)(?:,? (?:thanks|thank you|not that))?", t):
        return "no"
    return ""


def safety_followup(prev, text):
    if prev not in ("risk_check", "clarify_urgent"):
        return None
    t = cleaned(text)
    pick = choice(t)
    if pick == "yes" or re.fullmatch(
        r"(?:yes[, ]+)?(?:it is |this is |it.s |it's )?(?:happening |happening to me )?(?:now|right now|today|abhi)(?: to me)?",
        t,
    ):
        return "urgent"
    if pick == "no" or re.fullmatch(
        r"(?:no[, ]+)?(?:(?:it was|i meant|it happened|this happened) )?(?:in the past|last (?:month|year|week)|hypothetical|a hypothetical question|not now|a story|a film example)",
        t,
    ):
        return "not_current"
    return "clarify"


# Bounded social grammar: normalization removes social discourse markers at
# the edges, never substrings/whole second clauses with missing context.
_POS = re.compile(
    r"(?:(?:i(?:'m| am)|i have been|i've been|it's been|it has been|my day is|things are|feeling|doing) )?(?:(?:doing|feeling|going) )?(?:(?:pretty|fairly|quite|really|rather|mostly|very|generally|much) )?(?:great|good|well|fine|alright|okay|ok|better|decent|not bad|all right|all good|not too bad)"
)
_NEG = re.compile(
    r"(?:(?:i(?:'m| am)|i have been|i've been|it has been|it's been|feeling|doing) )?(?:(?:doing|feeling|going) )?(?:not (?:really |too |very |so |that |all that )?(?:great|good|well|fine|okay|ok|alright|the best|my best)|(?:a (?:bit|little) )?(?:rough|low|down|flat|off)|having a (?:rough|hard|bad) day|could be (?:a lot )?better)"
)
_BLOCK = re.compile(
    r"\b(?:but|though|except|unless|because|instead|however|chest|medicine|medication|dose|doctor|help|unsafe|die|pain|breathing|breath|worse)\b"
)
_PREFIX = r"^(?:(?:well|honestly|actually|hmm|erm|um|uh|so|you know)[, ]+)"
_SUFFIX = r"(?:[, ]+(?:i guess|i think|i suppose|honestly|actually|today|at the moment|right now|so far|mostly|thanks|thank you|i'd say))$"


def social_core(text):
    t = cleaned(text)
    if len(t) > 125 or _BLOCK.search(t):
        return None
    for _ in range(3):
        before = t
        t = re.sub(_PREFIX, "", t)
        t = re.sub(_SUFFIX, "", t)
        t = t.strip(", ")
        if t == before:
            break
    if _NEG.fullmatch(t):
        return "negative"
    if _POS.fullmatch(t):
        return "positive"
    return None


HUMAN_CONTACT = re.compile(
    r"\b(?:doctor|clinician|nurse|provider|human|care team|person|coach|dietitian|counsell?or)\b.{0,45}\b(?:call|contact|phone|ring|text|message|speak|talk|reach out|reply|respond)\b|\b(?:call|contact|connect|transfer|put me through|reach|talk|speak|get me|ask)\b.{0,50}\b(?:doctor|clinician|nurse|care team|human being|live person|coach|dietitian|counsell?or)\b",
    re.I,
)
REVISIT = re.compile(
    r"(?:could|can|would) you (?:please )?(?:say|read|repeat|go over|tell me) (?:that|it|the last (?:part|bit|answer))(?: (?:one more time|again|once more|for me))?(?: please)?|(?:say|read|repeat|go over) (?:that|it)(?: (?:again|once more|one more time))",
    re.I,
)
DAY = re.compile(
    r"(?:(?:it.s|it has|today.s|today has|this has) (?:just |really )?been |(?:i.ve|i have) (?:just )?had |(?:just )?)(?:a |an )?(?:really |very |pretty )?(?P<mood>long|rough|tough|hard|busy|tiring|exhausting|stressful|hectic|challenging|decent|quiet|ordinary|good|lovely|nice|great) (?:day|week|morning|evening)(?: (?:at work|at school|so far|today))?"
)
