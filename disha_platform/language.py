"""Small transparent bilingual navigation grammar for known record queries.

This is not an unrestricted language model or a diagnostic classifier. A cue may
only select an allowed type of evidence; it cannot fill a missing value or validate
a claim. A pronoun can reuse only a bounded prior topic for this verified visit.
"""

import re
from .records import FOODS
from disha.conversation import classify, HINDI


def preferred(t, prior):
    if re.search(
        r"\b(?:in english|english please|switch to english|speak english)\b|^english[.! ]*$", t
    ):
        return "en"
    if HINDI.search(t) or re.search(
        r"\b(?:hindi|hinglish|neend|batao|kaise|hoon|lagta|khaya|shukriya)\b", t
    ):
        return "hinglish"
    return prior


ALIASES = {
    "price": [
        r"how much (?:is|will|would|does) (?:my|the|this|it)",
        r"membership|subscription fee|what am i paying|money (?:do i|will i) pay|kitna paisa|kitna dena|kitna lagega|kitne ka|कितन[ाे]|शुल्क|monthly rate",
    ],
    "meal": [
        r"what(?:'s| is| am i having| should i have) (?:for |to eat )?(?:supper|dinner|tonight)|evening menu|food (?:for |on )?my plan|eat(?:ing)? tonight|khane (?:mein|me)|raat(?:ri)? (?:ka|ko|ke)|रात(?: को| का| के)|आज.*खाऊ|क्या.*खाना"
    ],
    "wa": [r"whats[- ]?app|वाट्सऐप|व्हाट्सएप|send.*(?:to|on) my phone"],
    "gym": [
        r"went for (?:a |my )?(?:jog|run|walk)|did my (?:training|workout)|hit the gym|trained today|fitness session|वर्कआउट|कसरत"
    ],
    "bloat": [
        r"(?:period|cycle|menstr|mahin|पीरियड).*(?:bloat|swollen belly|pet phool|पेट फूल)|(?:bloat|pet phool|पेट फूल).*(?:cycle|period|mahin|पीरियड)"
    ],
    "mango": [r"\b(?:mango|mangoes|aam)\b|आम (?:खाना|खा|खा सकती)"],
    "id": [
        r"are (?:you|u) (?:real|human|someone real)|talking to a person|bot or person|asli insaan|इंसान हो"
    ],
    "refuse": [
        r"(?:leave|drop|skip) (?:that|this) (?:suggestion|topic)|please (?:do not|don't) bring (?:it|this) up"
    ],
    "scope": [
        r"resubscribe|charged me twice|refund|cancel (?:a |my )?(?:plan|membership)|bad charge"
    ],
}
FLAGS = {
    k: re.compile("|".join("(?:" + p + ")" for p in items), re.I) for k, items in ALIASES.items()
}
DISALLOW_OTHERS = re.compile(
    r"(?:my|our) (?:sister|brother|wife|husband|friend|child|daughter|son|mother|father)(?:'s|’s|\s+plan)|(?:his|her|their) (?:dinner|meal|price|plan)|meri (?:behen|maa) (?:ka|ki)|mera dost",
    re.I,
)
NONCURRENT = re.compile(
    r"\b(?:tomorrow|yesterday|next (?:week|month)|last (?:week|month)|kal (?:ka|ki|raat)|parson)\b|कल (?:का|की|रात)|आने वाला",
    re.I,
)
OTHER_BILL = re.compile(
    r"(?:\b(?:USD|EUR|dollars?|euros?|weekly|annual(?:ly)?|yearly)\b|per (?:week|year))", re.I
)
FOLLOW = re.compile(
    r"^(?:and )?(?:what (?:about|is) (?:that|it)|repeat (?:that|it)|tell me again|what did it (?:say|list)|say that again|phir se batao|dobara batao)[?.! ]*$",
    re.I,
)
TOPICS = {"price", "meal", "gym", "bloat", "mango"}


def intents(t, prior=""):
    flags = classify(t)
    flags.update(k for k, v in FLAGS.items() if v.search(t))
    # "Kal ka dinner kya hai?" asks about another date. It does not dispute today's plan.
    if (
        "dispute" in flags
        and re.search(r"\bkal ka\b|गलत", t)
        and not re.search(
            r"kal ka (?:tha|hai|plan tha)|galat|wrong|outdated|not my|yesterday|(?:प्लान|खाना).{0,16}गलत|गलत.{0,16}(?:प्लान|खाना)",
            t,
        )
    ):
        flags.discard("dispute")
    if "price" in flags and not re.search(
        r"price|cost|fee|rate|charge|subscription|discount|coupon|membership|plan|pay|offer|billing|app|rupees?|पैसे|कीमत|दाम|रुपये|शुल्क|keemat|kimat|paise|kitna (?:dena|lagega)",
        t,
    ):
        flags.discard("price")
    if re.search(r"\b(?:coupon|discount|free trial|trial price|promo code)\b", t):
        flags.add("price")
    if re.search(
        r"\b(?:dawa[iy]?|dava[iy]?|goli|meds?|pills?|blood test results?|lab report|test results?)\b|दवा|गोली",
        t,
    ):
        flags.add("scope")
    if re.search(r"\b(?:mango (?:tree|sticker|paint|song|colou?r)|toy mango)\b", t):
        flags.discard("mango")
    if re.search(
        r"\b(?:my|my child's|her|his) (?:sister|brother|spouse|friend|daughter|son|wife|husband|mum|mom|dad|mother|father)\b.{0,35}\ballerg",
        t,
    ):
        flags.discard("allergy")
    if (
        "mango" in flags
        and re.search(r"\baam taur|आम तौर", t)
        and not re.search(r"mango|आम (?:खा|फल)|aam (?:kha|phal)", t)
    ):
        flags.discard("mango")
    if not flags.intersection(TOPICS) and prior in TOPICS and FOLLOW.fullmatch(t):
        flags.add(prior)
    return flags


def localize(d, lang):
    """Use only known templates and already-selected facts. Unknown phrases stay honest."""
    if lang != "hinglish" or d.get("language") == "hinglish":
        return d
    lines = {
        "identity": "Main Disha hoon, ek AI coach. Main doctor ya insaan nahin hoon.",
        "unsupported_action": "Main WhatsApp par message nahin bhej sakti. Kuch bheja nahin gaya. Identity check ke baad main yahin verified plan bata sakti hoon.",
        "verify_required": "Koi personal detail batane se pehle fictional account ki pehchaan confirm karni hogi.",
        "human_review": "Main diagnosis, test interpretation ya dawai ki salah nahin de sakti. Apni care team se poochhiye. Koi referral nahin bheja gaya.",
        "discrepancy": "Maine plan ke baare mein aapki correction review ke liye note ki. Main purani baat ko sahi maan kar nahin dohraungi.",
        "declined": "Theek hai. Main yeh suggestion phir nahin doongi.",
        "disputed": "Is plan mein farq mila hai. Main aaj ka dinner abhi confirm nahin kar sakti.",
        "unverified_record": "Mujhe is baat ka taza aur bharosemand record nahin mila. Main andaaza nahin lagaungi.",
        "clarify": "Do alag baatein hain. Pehle kis baat par dhyan dein?",
        "coaching_offer": "Yeh uncomfortable lag raha hai. Kya aap apni care team se is baare mein baat karna chaahenge, ya abhi is topic ko chhod dein?",
        "unknown": "Shayad main theek se samajh nahi paayi. Aap kis baare mein baat karna chahenge?",
        "privacy_stop": "Main yahin rukti hoon. Koi personal detail share nahin ki jayegi.",
        "detail_scope": "Main sirf aapke verified record ki baat kar sakti hoon, kisi aur ke record ki nahin.",
        "time_scope": "Main is alag din ya billing period ka record confirm nahin kar sakti.",
        "exercise_restricted": "Main workout suggest nahin karungi. Pehle apni care team se poochhiye.",
        "risk_check": "Check-in abhi rokte hain. Kya yeh abhi ho raha hai ya aap pehle ki baat kar rahe hain?",
        "welfare_positive": "Achha laga sunkar. Aaj kis baare mein baat karein?",
        "welfare_negative": "Lagta hai aaj mushkil raha. Kya hua?",
        "allergy_review": "Main abhi khaane ki salah nahi doongi. Aapke plan mein koi badlav nahi hua.",
        "meal_scope": "Abhi main sirf aaj ka verified dinner dekh sakti hoon.",
        "human_unavailable": "Main yahan se kisi doctor se connect nahi kar sakti. Kisi ko contact nahi kiya gaya.",
        "thanks": "Aapka swagat hai.",
        "defer": "Theek hai, yahin rukte hain. Koi callback schedule nahi hua.",
        "exercise_ack": "Update batane ke liye shukriya. Aapke current plan mein exercise listed hai. Main routine badal nahin rahi hoon.",
        "listen": "Main sun rahi hoon. Is topic par aur koi suggestion dena zaroori nahin.",
    }
    msg = lines.get(d["act"])
    if d.get("gym_listed"):
        msg = "Update ke liye shukriya. Aapke current plan mein gym workouts shaamil hain."
    if d["act"] == "meal":
        # First extract the exact controlled list emitted by the data resolver (never caller text).
        phrase = d["text"].split(" lists ", 1)[-1].split(" for dinner", 1)[0]
        tokens = phrase.split(" and ")
        if all(x in FOODS for x in tokens):
            msg = (
                "Aaj aapke verified demo plan mein dinner ke liye " + " aur ".join(tokens) + " hai."
            )
    if d["act"] == "price":
        hit = re.search(r"INR (\d+\.\d{2}) per (month|visit)", d["text"])
        if hit:
            msg = (
                "Aapke current offer mein INR "
                + hit[1]
                + (" har mahina" if hit[2] == "month" else " har visit")
                + " hai. Koi charge nahin lagaya gaya."
            )
    if msg:
        return {**d, "text": msg, "language": "hinglish"}
    return d


def personal_activity_concern(t):
    # Concerns pause coaching, never diagnose an injury. Don't convert explicit denial to a fact.
    if re.search(
        r"\b(?:no|without|never had|do not have|don't have) (?:any )?(?:(?:knee|back|ankle|shoulder|leg) )?(?:pain|injury|injuries|discomfort)",
        t,
    ):
        return False
    return bool(
        re.search(
            r"\b(?:my (?:knee|back|ankle|shoulder|leg) (?:still )?(?:hurts|aches|is injured)|my (?:knee|back|ankle|shoulder|leg) pain|i (?:have|hurt|injured|sprained) my (?:knee|back|ankle|shoulder|leg)|i have (?:a |an )?(?:knee|back|ankle|shoulder|leg) (?:injury|pain)|i (?:cannot|can't) (?:lift|run|do this exercise)|ghutne me(?:in)? dard)\b",
            t,
        )
    )


DUAL_CHANNEL = re.compile(
    r"\b(?:tell(?:ing)? me (?:here|now|too|also|aloud)|read (?:it|that|the plan) (?:to me|out|aloud)|say it (?:here|too)|both (?:here|on)|as well as (?:tell|read)|in (?:this|the) chat (?:too|as well)|also (?:read|tell me))\b",
    re.I,
)
BILLING_UNIT = re.compile(
    r"(?:\b(?:trial|discount|promo|coupon|pounds?|sterling|GBP|AUD|USD|EUR|dollars?|euros?|yen|AED|dirhams?|weekly|annual(?:ly)?|yearly|quarterly|fortnightly|biannual|half[- ]year)\b|[£€$]|\b(?:per|each|a) (?:week|year|quarter)|\b(?:\d+|two|three|four|five|six|seven|eight|nine|ten|twelve|multiple|several)\s*[- ]?\s*(?:months?|years?|weeks?|visits?)\b)",
    re.I,
)


def plan_disputed(t, prior):
    explicit = bool(
        re.search(
            r"(?:wrong|not my|outdated|superseded|replaced|changed|withdrawn|updated|not current).{0,20}(?:meal|dinner|food|diet|plan)|(?:meal|dinner|plan).{0,22}(?:wrong|incorrect|inaccurate|mistaken|expired|outdated|withdrawn|changed|out of date|not mine|not current|superseded|replaced)",
            t,
        )
    )
    contextual = prior == "meal" and bool(
        re.search(
            r"(?:isn't|is not|wasn't|was not|not) (?:mine|my (?:one|current one))|(?:clinician|dietitian|doctor|team|coach|they) (?:just |already |has |had )?(?:changed|replaced|updated|withdrew) (?:it|that|this)|no longer (?:mine|current|applicable)|(?:belongs? to|is for) (?:another|someone else)",
            t,
        )
    )
    # A conflicting source may be named before or after the subject of the dispute.
    disagreement = bool(
        re.search(
            r"\b(?:different|differs?|disagree\w*|mismatch\w*|conflict\w*|contradict\w*|does(?:n't| not) match|alag|farak)\b|अलग|मेल नहीं",
            t,
        )
    )
    plan = bool(
        prior == "meal" or re.search(r"\b(?:meal|diet|food|chart|menu|dinner|khana)\b|खाना|आहार", t)
    )
    source = bool(
        re.search(
            r"\b(?:app|coach|clinician|hospital|plan|doctor|dietitian|record|nutritionist)\b|ऐप|डॉक्टर",
            t,
        )
    )
    return explicit or contextual or (plan and source and disagreement)


def activity_order(t):
    return not re.search(
        r"(?:not told|never told|did not tell|didn't tell|no restriction)", t
    ) and bool(
        re.search(
            r"(?:physio(?:therapist)?|doctor|clinician|surgeon|care team|trainer).{0,55}(?:skip|stop|pause|rest|avoid|not to|hold off|no longer).{0,30}(?:exercise|gym|workout|run|jump|train|lift|activity)|(?:injur(?:ed|y)|sprain|fracture).{0,20}(?:knee|ankle|back|shoulder|leg)|(?:my|injured) (?:ankle|leg|knee|back|shoulder) (?:injury|fracture|sprain)",
            t,
        )
    )


RESTRICT_ACTIVITY = re.compile(
    r"(?:physio(?:therapist)?|ortho(?:pedic|paedic)?(?: team| nurse)?|medical team|care team|specialist|coach|surgeon|nurse|clinic|they|doctor).{0,45}(?:no|do not|don't|not allowed|must not|avoid|skip|pause|stop|hold off|rest from|forbid(?:den)?).{0,30}(?:workouts?|exercise|gym|jogs?|running|training|physical activity|sport|lifting)|(?:not allowed|not cleared|must not|can't|cannot|supposed not to|told not to).{0,30}(?:exercise|gym|work out|workout|jog|run|train|lift)",
    re.I,
)
SEEK_CLEARANCE = re.compile(
    r"\b(?:can|should|may|could|is it (?:safe|okay|ok)|am i (?:ready|allowed)|can we|shall we|do you (?:think|recommend))\b.{0,65}\b(?:exercise|gym|run|work out|workout|jog|train|lift)|\b(?:resume|restart|get back to|start again)\b.{0,25}\b(?:workouts?|exercise|gym|jogging|running|training)",
    re.I,
)
