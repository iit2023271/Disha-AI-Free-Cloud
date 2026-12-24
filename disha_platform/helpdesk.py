"""Versioned offline help for fictional Disha product controls, never medical retrieval.

Small closed vocabulary intentionally sacrifices recall. Unknown terms,
multi-topic requests, quotation/contrast, or personal-health narratives yield
None. Matching is deterministic and stateless; no DB, network, provider, raw
input logs or mutation. Call only after privacy, safety and fact resolution.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
import unicodedata

REVISION = 1


@dataclass(frozen=True)
class Article:
    key: str
    controls: tuple[str, ...]
    en: str
    hi: str
    cues: tuple[str, ...]


ARTICLES = (
    Article("reminder", ("Check-in reminder", "Save reminder"),
            "On Today’s check-in, open Check-in reminder, choose the local time and time zone, and select Save reminder. With memory on, Disha shows the reminder when you open the dashboard during that window. It does not call, text or send a push notification.",
            "Today’s check-in par Check-in reminder kholiye. Local time aur time zone chun kar Save reminder dabaiye. Memory on ho to us window mein dashboard kholne par reminder dikhega; call, SMS ya push notification nahin jaata.",
            ("reminder", "reminders", "check in window", "checkin window", "time window", "रिमाइंडर", "याद दिलाना")),
    Article("journal", ("My preferences", "Log a check-in", "Save journal entry", "Monthly activity"),
            "On Today’s check-in, enable memory under My preferences if you want to save notes. Open Log a check-in, choose the entry type, write a fictional note, and select Save journal entry. Monthly activity lets you see recorded notes. A journal entry does not notify a clinician.",
            "Today’s check-in mein saved notes ke liye My preferences mein memory on karein. Log a check-in mein entry type aur fictional note likhkar Save journal entry dabaiye. Purane notes Monthly activity mein dikhte hain. Entry se doctor ko alert nahin jaata.",
            ("journal", "diary", "log a check in", "monthly activity","previous entries","past entries","पुराने नोट","डायरी","जर्नल")),
    Article("plan_source", ("Your plan", "Plan source", "Where this came from"),
            "The Your plan card on Today’s check-in has a Plan source control. Open it to see which fictional record and revision support the displayed plan. In a chat reply, open Where this came from. This explanation does not check or change your plan.",
            "Today’s check-in ke Your plan card par Plan source kholiye. Wahan dikhne wale fictional record aur revision se plan ka source samajh aayega. Chat mein Where this came from kholiye. Is jaankari se aapka plan badalta nahin hai.",
            ("plan source", "source of the plan", "source of my plan", "plan come from", "plan comes from",
             "plan ka source", "plan kaha se", "plan kahan se", "प्लान का स्रोत", "प्लान कहां से", "प्लान कहाँ से")),
    Article("memory", ("My preferences", "Save memory choice"),
            "On Today’s check-in, open My preferences. To stop saving notes, uncheck memory and select Save memory choice. Confirming removes the saved fictional preferences, journal entries and reminder. It does not grant or revoke external speech permission. Nothing was changed by this answer.",
            "Today’s check-in par My preferences kholiye. Notes save karna band karne ke liye memory uncheck karke Save memory choice dabaiye. Confirm karne par saved fictional preferences, notes aur reminder hat jaate hain. External speech ki permission alag hai. Maine koi setting nahin badli.",
            ("memory", "मेमोरी", "saved preferences", "saving my notes")),
    Article("sharing", ("Optional sharing", "Start check-in"),
            "Before starting a check-in, open Optional sharing. Leave excerpt sharing unchecked to talk without sharing snippets for staff teaching. Starting with sharing off clears saved review excerpts for this fictional account. Safety incidents never show your wording in the teaching inbox. The local category receipt is separate.",
            "Check-in shuru karne se pehle Optional sharing kholiye. Staff teaching ke snippets share nahin karne hain to checkbox off rakhiye. Sharing off karke start karne se saved review excerpts hat jaate hain. Safety incidents ka text inbox mein nahin dikhta; local category receipt alag hai.",
            ("optional sharing","excerpt", "excerpts", "share snippets","sharing snippets","review sharing","review consent","sharing permission",
             "शेयरिंग","साझा करना","शेयर करना")),
    Article("identity", ("Your conversation",),
            "Disha is software for a fictional check-in, not a human clinician. Staff can review limited items in a separate workspace. A chat reply is not a medical consultation and does not mean a clinician read it.",
            "Disha fictional check-in ka software hai, doctor ya insaan nahin. Staff alag workspace mein limited items dekh sakte hain. Reply ka matlab doctor ne padha ya consultation hui, aisa nahin hai.",
            ("who is disha","what is disha","disha a doctor","disha a clinician","disha human",
             "disha kya hai","disha doctor hai","दिशा क्या है","दिशा डॉक्टर है")),
    Article("billing_support", ("Your conversation",),
            "Disha can explain an available verified account offer, but it cannot take payment, issue a refund, change a subscription or open a billing ticket. Use your organization’s usual billing contact for those actions. Nothing was charged or sent.",
            "Disha verified fictional account offer bata sakti hai, lekin payment, refund, subscription badalna ya billing ticket kholna nahin karti. In kaamon ke liye apni organization ka normal billing contact use karein. Koi charge ya message nahin hua.",
            ("billing support","billing help","billing team","billing desk","billing contact","billing ticket","बिलिंग सपोर्ट","बिलिंग हेल्प")),
    Article("human_help", ("Your conversation",),
            "This application does not connect you to a live clinician or book an appointment. Contact your usual care team directly if you need a person. A staff observation in this demonstration is not a referral, delivery receipt or promise of a response.",
            "Yeh app live clinician se connect ya appointment book nahin karti. Kisi insaan se baat ke liye apni usual care team se seedha sampark karein. Staff observation referral ya response ki guarantee nahin hai.",
            ("live support","live agent","real person","care team","live clinician","human support",
             "insaan se baat","इंसान से बात","डॉक्टर से बात")),
    Article("voice", ("Record a message", "Transcribe clip", "Send message"),
            "If voice is available, choose Record a message, stop, and preview the clip. Choose Transcribe clip; check the words and edit mistakes before Send message. You can type instead. Transcribing a clip is not the same as sending a turn.",
            "Voice available ho to Record a message chun kar boliye, stop karke clip suniye. Transcribe clip ke baad shabd dekhiye aur galti sudhaarkar Send message dabaiye. Aap type bhi kar sakte hain. Transcribe karna send karna nahin hai.",
            ("microphone","transcribe","voice input","voice message","voice clip","mic", "माइक", "आवाज़ रिकॉर्ड")),
)


def _norm(text):
    text = unicodedata.normalize("NFKC", text).casefold().replace("’", "'")
    return " ".join("".join(ch if unicodedata.category(ch)[0] in "LMN" else " " for ch in text).split())


# Restrict contextual padding as well as anchors. A medical noun that is not in
# the vocabulary causes abstention even if the same turn mentions an app menu.
_COMMON = """
a an the is are do does did how what why where when can could would will i my me we us you your
of to from in on with for by as about and or again now this that it its app disha feature help settings
please tell explain show find access see open use set turn switch off enable disable stop withdraw remove
save log add write record entry read view check previous old notes entries meet here today s today todays
works work working available option mean means available during start change edit choose local time zone
get keep keeps saved share sharing shared staff messages permission review clinician public private privacy
patient talk reach contact manage reach directly actually company payments team source know comes come
kind does locate want need understand controls navigation setting dashboard page screen there any which
gives support lets monthly fictional makes send signal before after uses speech says voice synthetic people
ka ki ke kya kaise kaisa kahan kaha kab kabhi hai hain ho ko se mujhe meri mera main mein me batao bataye
bataiye karu karun kare karte karna chahoon sakta sakti band chalu kaun dekh dikhta dekhu likhu likhun
khole kholun hoti hota milta milti mere aap mujhe mujhe purane apne ye yeh uska kar sakte yahan
कैसे क्या कहाँ कहां कब है हैं कौन मैं इसे इस को का की के से मेरी मेरा मुझे मेरे अपने खोलूं खोलूँ
करूं करूँ करना कर सकते सकता सकती दिखेगा दिखता कहाँ मिलेंगे करूँगा बंद चालू देखूं देखूँ बताइए ऐप में पर
क्या पता जानूं लिखूं लिखूँ खोलें मुझे दिखाएं चाहिए करें जाता जाती मिलता रखना हिन्दी हिंदी
"""
_HI = set(_norm("ka ki kya kaise kahan kaha kab batao bataiye meri karun kholun chalu band mujhe likhun dekhu kaun se hai").split())
_REQUEST = set(_norm("how what when where who why can could tell explain show help find want need please kaise kya kab kahan kaha batao bataiye kaun कैसे क्या कहां कहाँ कब कौन बताइए").split())
_PHRASES = {a.key:tuple(_norm(p) for p in a.cues) for a in ARTICLES}
_VOCAB = set(_norm(_COMMON).split()) | {w for phrases in _PHRASES.values() for p in phrases for w in p.split()}
_CONTRA = re.compile(r"(?:\b(?:but|however|except|instead|not|never|without|rather|unless|quote|quoted|hypothetical|lekin|magar|nahi|nahin|mat)\b|लेकिन|मगर|नहीं|नही|मत)")
_QUOTES = re.compile("[\"“”‘’`«»]")  # replace curly apostrophes in contractions before this check


def answer_help(text)->dict|None:
    """An approved product article or None. Never return a patient fact or perform an action."""
    if not isinstance(text,str) or not 2 <= len(text.strip()) <= 240:
        return None
    # Quoted examples, multiple sentences/questions and instructions with a
    # conflicting second request should defer to normal conversation fallback.
    clean=text.strip()
    clean=re.sub(r"(?<=\w)[’'](?=\w)","'",clean)
    if _QUOTES.search(clean) or re.search(r"(?<!\w)'|'(?!\w)|[.;!?।]\s*\S|[\\/@:#=]|\d",clean):
        return None
    s=_norm(clean)
    if not s or _CONTRA.search(s):
        return None
    words=set(s.split())
    if words - _VOCAB or not words.intersection(_REQUEST):
        return None
    # Do not turn a personal request for a new setting into a false receipt.
    # Every answer is static capability guidance, never a confirmation.
    padded=" "+s+" "
    hits=[a for a in ARTICLES if any(" "+p+" " in padded for p in _PHRASES[a.key])]
    if len(hits)!=1:return None
    article=hits[0]
    hi=bool(words & _HI) or any("\u0900"<=ch<="\u097f" for ch in s)
    return render(article,hi)


def render(article,hi):
    return {"act":"product_help","text":article.hi if hi else article.en,"external_action":False,
            "language":"hinglish" if hi else "en","article":article.key,
            "evidence":[{"source":"disha.product","kind":"capability","revision":REVISION,
                         "article":article.key,"controls":list(article.controls),"synthetic":True}]}
