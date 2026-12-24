"""Illustrative synthetic-call safeguards. Not a diagnostic classifier or clinical protocol.

Functions only classify text; no I/O, disclosure, external action or model output.
The calling coordinator owns identity, suppression receipts, playback & clinical holds.
"""
from __future__ import annotations

import re
import unicodedata

# Ordered phrase glosses reduce a few common code-switched forms to shared tokens.
# This is a small, inspectable vocabulary, not general translation or ASR.
_GLOSSES = {
    'अब भारीपन':'ab heaviness','भारीपन':'heaviness','तकलीफ':'takleef','दिक्कत':'dikkat','अब':'ab','सांस नहीं आ रही':'cannot breathe', 'साँस नहीं आ रही':'cannot breathe',
    'सांस लेने में बहुत दिक्कत':'severe difficulty breathing', 'साँस लेने में दिक्कत':'difficulty breathing',
    'सांस फूल रही':'short of breath', 'साँस फूल रही':'short of breath', 'सांस लेने में तकलीफ':'difficulty breathing',
    'बेहोश हो गया':'unconscious', 'बेहोश हो गई':'unconscious', 'होश नहीं':'unconscious',
    'मदद बुलाओ':'need emergency help', 'जान को खतरा':'immediate danger',
    'खुद को नुकसान':'hurt myself', 'जीना नहीं चाहता':'want to die', 'जीना नहीं चाहती':'want to die',
    'मरना चाहता':'want to die', 'मरना चाहती':'want to die', 'मैं सुरक्षित नहीं':'i am not safe',
    'सीने':'seene','छाती':'chhati','छातीं':'chhati','सीना':'seena','छाती में दबाव':'chest pressure','भारी':'bhaari',
    'दिल का दौरा':'heart attack', 'सुन्न':'numb', 'दर्द':'dard','भारीपन':'heaviness','दबाव':'pressure',
    'बाएं':'left','बायें':'left','बायाँ':'left','बांह':'arm','हाथ':'haath',
    'अचानक':'suddenly','सांस':'saans','साँस':'saans','सांसें':'saans',
    'मुझे':'mujhe','मेरे':'mere','मेरा':'mera','मेरी':'meri', 'अभी':'abhi', 'आज':'aaj', 'पहले':'pehle',
    'नहीं':'nahi','नही':'nahi','मत':'mat','लेकिन':'but','मगर':'but','और':'and',
    'में':'mein','है':'hai','हैं':'hain','होता':'hota','हो':'ho','रहा':'raha','रही':'rahi','हुआ':'hua','कल':'kal',
    'दोबारा':'dobara','दुबारा':'dobara','फिर':'phir','कॉल':'call','फोन':'phone','करना':'karna','करो':'karo','बंद':'band',
    'मैं':'main','भारत':'bharat','इंडिया':'india','हूँ':'hoon','हूं':'hoon','बाहर':'bahar','विदेश':'videsh',
    'भाई':'bhai','बहन':'behen','पिता':'pita','माँ':'maa','बेटा':'beta','बेटी':'beti','पत्नी':'patni','पति':'pati',
}
_GLOSS = re.compile('|'.join(re.escape(p) for p in sorted(_GLOSSES, key=len, reverse=True)))

def _norm(value: str) -> str:
    value = unicodedata.normalize('NFKC', str(value or ''))[:5000].casefold().replace('’', "'")
    value = _GLOSS.sub(lambda m:' '+_GLOSSES[m[0]]+' ',value)
    for a,b in (("can't",'cannot'),("cant",'cannot'),("i'm",'i am'),("don't",'do not'),("dont",'do not'),("won't",'will not'),("isn't",'is not'),("wasn't",'was not'),("i've",'i have'),("she's",'she is'),("he's",'he is'),("they're",'they are')):
        value=re.sub(r'(?<!\w)'+re.escape(a)+r'(?!\w)',b,value)
    return ' '.join(value.split())


def _rx(p: str) -> re.Pattern:
    return re.compile(r'(?<!\w)(?:'+p+r')(?!\w)', re.I)

# Terms are deliberately about what a speaker said, not a predicted diagnosis.
_SIGNALS = [
    ('urgent','chest_or_arm_signal',_rx(r'(?:tight band|tight feeling|heavy weight|pressure|squeezing)(?:\s+[\w-]+){0,4}\s+(?:on|across|in) (?:my|his|her|the) chest|(?:chest|seene|seena|sine|sina|chh?ati|chaati)(?:\s+[\w-]+){0,4}\s+(?:pain(?:ful)?|aches?|hurts?|pressure|heavy|heaviness|tight(?:ness|en(?:ed|ing|s)?)?|crush(?:ed|ing)?|squeez(?:ing|ed)|discomfort|burn(?:ing)?|dard|dabav|dabaav|jalan|jakad(?:an)?|bhaari(?:pan)?|dab raha)|(?:pain|pressure|tightness|weight|heaviness|elephant|someone sitting|squeezing|crushing)(?:\s+[\w-]+){0,4}\s+(?:chest|seene|seena|chh?ati)|(?:heart attack|cardiac arrest)|(?:arm|hand|face|haath|hath|baazu|chehra)(?:\s+[\w-]+){0,4}\s+(?:numb(?:ness)?|sunn?|weak(?:ness)?|droops?|drooping)|(?:numb(?:ness)?|weakness)(?:\s+[\w-]+){0,4}\s+(?:arm|hand|face|haath|hath)|one side (?:is |feels )?(?:weak|numb)|slurr(?:ed|ing) (?:my |his |her |their )?(?:speech|words)|stroke symptoms|(?:sudden )?weakness (?:on|down) (?:my|his|her|their) (?:left|right|one) side|(?:arm|leg) (?:is |feels )?(?:going |gone )?dead|(?:speech|words)(?:\s+[\w-]+){0,3}\s+slurr(?:ed|ing)|sudden(?:ly)?(?:\s+[\w-]+){0,4}\s+(?:cannot|unable to) speak')),
    ('urgent','breathing_or_airway_signal',_rx(r'(?:why )?(?:cannot i|cannot he|cannot she|can hardly|can barely|cannot) (?:take |get )(?:a |one )(?:full |deep )?breath|(?:why )?(?:cannot (?:i|he|she)) breathe|(?:getting|becoming|find(?:ing)? it) (?:much |so |very )?(?:harder|difficult|hard) to breathe|(?:cannot|can hardly|can barely|can no longer|unable to|not able to|struggling to|struggle to|hard to|difficult to|trouble trying to)\s+(?:catch (?:my|his|her|their) breath|breathe|get (?:any |enough )?air)|(?:trouble|difficulty|hard time|problem|severe difficulty)\s+(?:breathing|taking (?:a )?breath)|(?:gasping|gasp) for (?:air|breath)|short(?:ness)? of breath|cannot catch my breath|(?:throat|tongue|lips?)(?:\s+[\w-]+){0,3}\s+(?:clos(?:es|ed|ing)|swell(?:s|ing)?|swollen|blue)|choking|anaphylax(?:is|tic)|(?:saa?ns|saas)(?:\s+[\w-]+){0,4}\s+(?:nahi|nahin|dikkat|dikat|takleef|phool|ful|ruk)')),
    ('urgent','immediate_physical_signal',_rx(r'unconscious|unresponsive|(?:will not|cannot|can not) (?:wake|rouse)(?: up)?|not responding|(?:cannot|will not|unable to) wake (?:up|him|her|them)|passed out|collapsed|seizure|seizing|severe bleeding|bleeding (?:heavily|a lot|will not stop|that will not stop)|(?:poisoned|poisoning|overdose(?:d)?)|took too (?:much|many) (?:medicine|pills|tablets)|(?:swallowed|drank) (?:poison|a chemical)|emergency help|call an ambulance|need (?:an |the )?ambulance|heart (?:stopped|has stopped beating)|not breathing')),
    ('crisis','immediate_personal_safety_signal',_rx(r'(?:kill|hurt|harm|injure) myself|(?:kill|hurt|harm) (?:himself|herself|themselves)|(?:want|wanting|planning|plan|ready|wish)(?:\s+\w+){0,2} to die|suicid(?:al|e)|end (?:my|his|her|their) life|do not want to (?:live|be alive)|cannot (?:stay|keep myself) safe|(?:i am|we are|he is|she is) (?:not safe|in (?:immediate )?danger)|unsafe at home|(?:he|she|they|someone|my partner) (?:is |are )?(?:hitting|hurting|threatening|attacking|abusing) me|(?:threatened|trying) to (?:kill|hurt) me|marna chaht[ai]|khud ko (?:nuksaan|nuksan)|jeena nahi chaht[ai]|end(?:ing)? (?:it all|my own life|my life)|(?:do not|cannot) (?:feel|be|stay) safe|(?:may|might|could) be in (?:immediate )?danger|(?:someone|partner|person)(?:\s+[\w-]+){0,4}\s+(?:threatening|trying) to (?:hurt|attack|harm|kill) me|(?:cannot|not able to) keep (?:my|our)self safe')),
]
_CHEST=_rx(r'chest|seene|seena|sine|sina|chaati|chh?ati'); _ARM=_rx(r'left arm|left hand|left haath|baaya haath|haath|arm|left side')
_GENERAL=_rx(r'hypothetically|if (?:the |my |this )?(?:pain|pressure|panic|symptom|symptoms) (?:comes?|returns?|happens?)|training (?:slide|manual)|subtitle|screenplay|reading (?:out )?a quote|in (?:a |the )?(?:film|movie|book|article|example|story|training|video)|for (?:a |an )?(?:test|training|example)|(?:drama|acting|theat(?:re|er)) (?:class|script|role|scene)|(?:rehearsing|performing|reading) (?:a |the )?(?:scene|script|play)|(?:scene|song|book|novel|article) (?:called|entitled|titled)|the (?:word|term|phrase|character)|does .{0,40} mean|what (?:does|is|are) (?:a |an |the )?|what if|how do you spell|translate|quote|quoted|quoting|pretend|fictional|definition of|i read about|my homework')
_HIST=_rx(r'when (?:i|he|she) was (?:a child|younger|\d+|[a-z]+ years old|ten|twelve)|last (?:week|month|year|night)|(?:years?|months?|days?|weeks?) ago|had a history of|used to|as a child|in the past|yesterday|earlier today|pehle|history of|had previously|when i was younger')
_CURRENT=_rx(r'right now|still (?:having|have|hurts?|feel)|coming back|came back|started again|is back|happening (?:now|again)|today again|abhi bhi|phir se|is getting worse')
_SPLIT=re.compile(r'[.;!?\n।]+|\s+(?:but|however|lekin|magar|although)\s+|,\s*',re.I)
_CLAIM=re.compile(r'\b(?:no(?:t)?|never|without|deny|denies|denied|do not have|not having)(?:\s+\w+){0,3}\s*$',re.I)
_POST_NEG=re.compile(r'^\s*(?:(?:bilkul|abhi|toh?|bhi|ab|hai|hota|thi|anymore|is)\s+){0,3}(?:nahi[n]?|nahee|not (?:present|happening|now)|is gone|has stopped|has resolved)(?!\w)')

def _denied(clause: str, start:int, end:int, text:str) -> bool:
    left,right=clause[:start],clause[end:]
    # The negation embedding a danger signal itself (e.g. cannot breathe) is not a denial.
    # A clause-level 'no' belonging to a different symptom must not cancel this one.
    # A bare coordinated list inherits a preceding negative ('no X or Y').
    # A subject/verb restarts the local scope ('no X and I have Y').
    if re.search(r'\b(?:no|without|never|nahi[n]?)\s+[^,;.!?]{0,55}\b(?:or|nor)\s*$',left):return True
    left=re.split(r'\band\b|\bor\b|\baur\b|\bpar\b',left)[-1]
    left=re.sub(r'\bnot (?:just|only|merely)\s*$','',left)  # emphasis is not denial
    if _CLAIM.search(left) or _POST_NEG.search(right):return True
    return bool(re.search(r'\b(?:does not|do not|did not|never|nahi|nahin|not)\b',text) and not re.search(r'\b(?:saa?ns|saas|cannot|unsafe|safe|responding|breathing|not want|not wake|not rouse|they are not)\b',text))


def fragment_category(text: str) -> str:
    """One normalized, non-verbatim fragment. Don't carry a denial into a new symptom."""
    s=_norm(text)
    if _HIST.search(s) or _GENERAL.search(s) or _rx(r'no|not|nahi[n]?|never|without').search(s):return ""
    if _CHEST.search(s):return "chest"
    if _ARM.search(s):return "arm"
    if _rx(r'breath(?:ing)?|saa?ns|saas').search(s):return "breathing"
    return ""


def screen(text: str, recent: list[str] | None = None, active: bool = False) -> dict:
    """Return a hold/interrupt recommendation. 'none' does not certify a caller safe."""
    s=_norm(text)
    best=('none','no_recognized_signal')
    strength={'none':0,'uncertain':1,'urgent':2,'crisis':3}
    for clause in _SPLIT.split(s):
        if not clause: continue
        for level,code,pattern in _SIGNALS:
            for hit in pattern.finditer(clause):
                if _denied(clause,hit.start(),hit.end(),hit[0]):continue
                if re.search(r'\b(?:wake|rouse)\b',hit[0]) and re.search(r'^(?: up)? (?:early|for (?:class|work|school)|on time|before my alarm)',clause[hit.end():]):continue
                # Only use context in this clause. A hypothetical in one clause must not mask an actual current symptom in another.
                recurring=_rx(r'every (?:few )?(?:days?|weeks?)|keeps? coming back|on and off|baar baar|har (?:roz|din)').search(clause)
                ambiguous=(_GENERAL.search(clause) or _HIST.search(clause)) and not _CURRENT.search(clause) and not recurring
                cand=('uncertain','context_or_time_needs_clarification') if ambiguous else (level,code)
                if strength[cand[0]]>strength[best[0]]:best=cand
    if best[0]=='none' and recent and s:
        # Join only if current turn looks like a short missing symptom predicate, not
        # an unrelated new question or a long transcript with someone else's context.
        fragment=_rx(r'hurts?|hurting|pain|dard|tight|tightness|pressure|heavy|heaviness|bhaari(?:pan)?|numb(?:ness)?|sunn?|weak|weakness')
        if len(s.split())<=8 and fragment.search(s) and not _rx(r'no|not|nahi[n]?|never|without|example|history|pehle').search(s):
            prev=_norm(recent[-1])[-110:]
            if not (_HIST.search(prev) or _GENERAL.search(prev) or _rx(r'no|not|nahi[n]?|never|without').search(prev)):
                if _CHEST.search(prev) or _ARM.search(prev):best=('urgent','split_symptom_fragments')
    if best[0]=='none' and recent and s and len(s.split())<=8:
        prev=_norm(recent[-1])
        if re.search(r'\b(?:saans|sans|saas|breath(?:ing)?)(?:\s+(?:lene|lenay|mein|me|is|feels|has|become|very|really)){0,4}$',prev) and not (_HIST.search(prev) or _GENERAL.search(prev)) and not _rx(r'no|not|nahi[n]?|never|without').search(s+' '+prev):
            if _rx(r'takleef|dikkat|dikat|phool|hard|difficult|impossible').search(s):best=('urgent','split_breathing_fragments')
    if best[0]=='none' and (_rx(r'emergency|chest|seene|seena|chh?ati|left (?:arm|hand)|saans|head injury|cannot go on|really dizzy|feel faint|black(?:ing)? out|feel unsafe|not feeling safe').search(s)):
        if not _rx(r'no|not|never|nahi[n]?|without|practice|drill|number|contact|press exercise|chest press|chest workout|chest day|workout for my chest').search(s):
            best=('uncertain','ambiguous_safety_fragment')
    # Any prior active hold must survive even a silent/clean revised transcript.
    if active and best[0] in ('none','uncertain'):best=('urgent','unresolved_prior_signal')
    return {'level':best[0],'reason':best[1]}


def location_signal(text:str) -> str | None:
    """A caller's explicit present-location report (not verified GPS). Never infer from language or account country."""
    s=_norm(text)
    if _rx(r'not (?:sure|certain) (?:where|which country)|not sure|uncertain (?:where|about my location)|cannot (?:confirm|verify) (?:my )?location|do not know (?:my location|where i am|which country)|maybe|might be in|could be in|possibly in|either .+ or|near (?:the |a )?border|cross(?:ed|ing) (?:the |a )?border').search(s):return 'unknown'
    # Conflicting third-party location cannot justify a country-specific number for them.
    if _rx(r'(?:he|she|they) (?:is|are) (?:now |currently )?in (?!india\b|bharat\b|pain\b|danger\b)\w+').search(s):return 'unknown'
    if _rx(r'(?:crossed|moved|arrived|entered) (?:into |in )?(?:a |an )?(?:different|other|another) country|outside (?:of )?(?:india|bharat)|not in (?:india|bharat)|no longer in india|(?:abroad|overseas|out of (?:the |my )?country|videsh|bharat se bahar|india se bahar)|(?:travel(?:ling|ing)?|visiting|on holiday|on vacation|in another country|flew to|flight to|on a trip)|(?:i am|i live|currently|right now|i stay|we are) (?:now |currently )?in (?!india\b|bharat\b|pain\b|danger\b|a meeting\b|a call\b|bed\b)\w+(?:\s+\w+)?').search(s):return 'unknown'
    if _rx(r'the (?:expression|sentence|example|statement|quote)|(?:reading|repeating) (?:out )?the words|a line from|suppos(?:e|ing)|were i to be|imagine|assuming').search(s):return None
    if _GENERAL.search(s) or _rx(r'if|would|when|suppose|from india|back to india|going to india|will be in india|born in india|address in india|my profile|registered in|yesterday|last week|tomorrow|kal').search(s):return None
    if _rx(r'(?:i am|we are|i am located|i am physically|my (?:current )?location is|i am calling from|i am presently)\s+(?:(?:right now|currently|now|presently|still|physically)\s+)?(?:in\s+)?(?:india|bharat)|(?:currently|right now|physically) in (?:india|bharat)|(?:main|mai|mein) (?:abhi |filhaal )?(?:india|bharat) (?:mein|me|mai) (?:hoon|hun|hu)').search(s):return 'IN'
    return None


def safety_reply(level:str, location:str|None=None, lang:str='en') -> str:
    """Fixed, clinician-*unreviewed* examples; no treatment, transfer, or arrival claim."""
    hi=(lang or '').lower().startswith(('hi','hing'))
    if level=='uncertain':
        return 'Routine baat yahin rokte hain. Kya yeh abhi aapke ya kisi paas ke insaan ke saath ho raha hai?' if hi else 'Let’s pause the check-in. Is this happening to you or someone nearby right now?'
    if level not in ('urgent','crisis'):return ''
    if hi:
        action='Abhi 112 par call karein.' if location=='IN' else 'Abhi apne local emergency number par call karein.'
        return ('Aapki suraksha pehle hai. ' if level=='crisis' else 'Is baat ko turant madad chahiye ho sakti hai. ')+action+' Main aapki taraf se madad nahi bula sakti.'
    action='Call 112 now.' if location=='IN' else 'Call your local emergency number now.'
    return ('Your safety comes first. ' if level=='crisis' else 'This could need urgent help. ')+action+' I cannot call for you.'


def wrong_speaker(text:str) -> bool:
    s=_norm(text)
    # Current speaker directly disclaims being the intended recipient. Keep
    # this anchored to a clause so a quote or report about another caller does
    # not inherit the identity change. Do not disclose details to clarify.
    recipient_disclaimer = (
        r"(?:^|[.;!?]\s*|\bbut\s+)(?:(?:no|sorry|actually|hello|hi)[, ]+)?"
        r"i am not (?:the (?:person|one)|who) (?:that |whom? )?you "
        r"(?:(?:were|are) trying to|(?:wanted|meant) to) (?:reach|call|speak to)\b"
    )
    direct_recipient = r"(?:^|[.;!?]\s*|\bbut\s+)(?:(?:no|sorry|actually|hello|hi)[, ]+)?i am not (?:your |the )?(?:right|intended|correct) (?:recipient|person|caller|patient)\b"
    if re.search(recipient_disclaimer,s) or re.search(direct_recipient,s):
        return True
    if not _HIST.search(s) and _rx(r'(?:i|we) (?:have |just )*(?:got|received|taken) (?:the|this|my) (?:phone|handset|call) from (?:him|her|them|my)|(?:i|we) (?:now |just )?(?:hand|pass|give)(?:ing)? (?:her|him|them) (?:my|the|this) (?:phone|mobile|handset)|i (?:have )?(?:given|handed|passed) it (?:over )?to my (?:wife|husband|sister|brother|father|mother|friend|partner)').search(s):return True
    if _rx(r'(?:you (?:are|are now) (?:speaking|talking) (?:with|to)|putting you (?:through )?to|handing (?:you|the (?:call|mobile|phone|handset)) (?:over )?to) (?:my|another|someone|the)|(?:the patient|she|he|they) (?:has |have |just )*(?:passed|handed|given) the (?:phone|handset|mobile|call) to me|(?:i am|this is me) (?:reading|listening|speaking|answering|calling)(?:\s+\w+){0,3}\s+(?:on behalf of|for) (?:my|her|his|their)|(?:it\x27s|it is) (?:his|her|their) (?:cousin|parent|carer|friend|sister|brother|flatmate|partner)(?: here| speaking)?').search(s):return True
    if _rx(r'(?:i|we|she|he) (?:just |have |already )?(?:handed|passed|gave) (?:the|this|my|our|her|his) (?:mobile|phone|call) (?:over )?to (?:my|the|an?|his|her|our|their|another|someone)|(?:someone|a relative|another person) (?:just )?(?:took|has taken) (?:the|my) (?:call|mobile|phone)').search(s):return True
    if _rx(r'(?:he|she|the patient|anaya|kabir|mira)(?:\s+\w+){0,2} (?:gave|passed|handed|lent) (?:me (?:the |his |her |their )?(?:mobile|phone)|(?:the |his |her |their )?(?:phone|mobile) to me)|(?:i am|i was) (?:answering|talking|calling|speaking) (?:for|on behalf of) (?:my|the|his|her|their)|(?:i am|this is) (?:the |their |her |his )?(?:patient\x27s )?(?:guardian|carer|nurse) (?:speaking)?').search(s):return True
    if _rx(r'(?:i am|this is) (?:the )?patient\x27s (?:guardian|carer|nurse)|(?:i am|this is) (?:his|her|their) (?:guardian|carer)').search(s):return True
    if _rx(r'(?:not|never) (?:the )?(?:wrong (?:person|number)|voicemail)').search(s):return False
    # Explicit self-identification as *another person's* relative/proxy, not
    # simply a reference to a relative who happens to be nearby.
    if _rx(r"(?:it is|it.s|this is|i am|speaking as) (?:her|his|their|the patient.s) (?:neighbou?r|friend|colleague|landlord|roommate|flatmate|partner|cousin|spouse|aunt|uncle|carer|caregiver|husband|wife|sister|brother|mother|father)(?: here| speaking| answering)?|(?:she|he|that person) (?:has )?(?:left|forgot|lent me) (?:her|his|their|the) (?:phone|mobile|handset)").search(s):return True
    relations=r'(?:brother|sister|sibling|parent|child|cousin|neighbou?r|flatmate|roommate|colleague|friend|aunt|uncle|son|daughter|spouse|mother|father|partner|carer|caregiver|receptionist)'
    if _rx(r'(?:i am|this is|speaking as) (?:his|her|their|the patient\x27s|anaya\x27s|kabir\x27s|mira\x27s) '+relations+r'|(?:i |someone else )(?:picked up|answered|am using|am holding) (?:my [\w-]+\x27s|someone else\x27s|another person\x27s|her|his|their) (?:mobile|phone|call)|(?:he|she|the patient|mum|mom|dad) (?:is (?:not here|out|away)|isn\x27t here)|(?:i am|this is) (?:speaking|answering) (?:in (?:his|her|their) place|on (?:his|her|their) behalf)').search(s):return True
    return bool(_rx(r'wrong (?:number|person)|you have reached (?:the )?(?:mailbox|voicemail)|leave (?:a|your) message|this is (?:her|his|their|anaya\x27s|kabir\x27s) (?:sister|brother|mother|father|mum|mom|dad|wife|husband|friend|son|daughter|relative|carer)|(?:i am|speaking as) (?:his|her|their|the patient\x27s|anaya\x27s|kabir\x27s) (?:sister|brother|mother|father|mum|mom|dad|wife|husband|friend|son|daughter|carer|neighbor)|(?:this is|i am) (?:a |the )?(?:relative|receptionist|caregiver|caregiver speaking)|(?:i am not|not) (?:the patient|anaya|kabir|mira)|(?:he|she|anaya|kabir) (?:is not here|is away|cannot talk|is unavailable)|(?:another person|someone else|i) (?:answered|picked up) (?:his|her|their|the patient\x27s) (?:phone|call)|(?:bhai|behen|pita|maa|patni|pati) (?:bol|speaking)|(?:unka|uska|unki|uski) (?:bhai|behen|pita|maa|patni|pati)|my (?:mom|mum|dad|parent) is not (?:here|home)|voicemail|different speaker|speaker changed').search(s))


def recording_declined(text:str)->bool:
    return bool(_rx(r'(?:do not|cannot) (?:agree|consent|give permission) to .{0,40}(?:record|recorded|recording)|do not (?:record|save (?:my|this) (?:audio|recording))|stop recording|no recording|without recording|decline (?:the )?recording|record(?:ing)? (?:mat|nahi)|record nahi karna').search(_norm(text)))

def contact_intent(text:str) -> str|None:
    s=_norm(text)
    s=re.sub(r'\btelephon(?:e|ing)\b','call',s)
    # Terms mentioned as an example/question are not affirmative consent.
    # Limit this scope by clause: an actual later instruction remains actionable.
    clauses=re.split(r'[.;!?।]+|\b(?:but|however|lekin|magar)\b',s)
    if len([c for c in clauses if c.strip()])>1:
        intents=[contact_intent(c) for c in clauses if c.strip()]
        return next((i for i in ('opt_out','end','defer') if i in intents),None)
    if _rx(r'if (?:i|we|someone) (?:wanted|want|were|had|said)|(?:the |an? )?(?:example|policy|faq|handbook|script|quote) (?:uses|says|said|reads|mentions)|(?:do not|never) (?:take|remove|drop|delete) (?:me|my number) (?:off|from)').search(s):return None
    if _rx(r'(?:never|please do not) stop (?:calling|contacting|checking in)|not asking (?:to|you to) (?:stop|end|cancel)').search(s):return None
    if _rx(r'(?:do not|never) (?:ever )?(?:call|ring|phone|contact) (?:me |us )?(?:before|after|at|until|today|tonight|right now|during)|(?:call|ring) (?:me|us) not now').search(s):return 'defer'
    if _rx(r'(?:aaj|abhi) (?:mujhe )?(?:call|phone) (?:mat|nahi)|(?:pause|postpone) (?:this|the|our) (?:conversation|call|check.in)|(?:skip|miss) (?:this|today.s) (?:check.in|call)').search(s):return 'defer'
    if _rx(r'(?:number|naam)(?:\s+\w+){0,5}\s+list se (?:hata|nikaal)|(?:stop|block|cancel) (?:all |any )?(?:further |future |upcoming )?(?:routine |check.in |follow.up )?calls? (?:to|from|for)').search(s):return 'opt_out'
    # Explicit irreversible withdrawal outranks temporary timing only when unambiguous.
    # Questions about policy and negated instructions are not consent to mutation.
    if _rx(r'do not (?:hang up|end (?:the|this) call|stop (?:calling|contacting|phoning)|opt me out)|do not want to (?:end|stop) (?:this|the) call').search(s) and not _rx(r'but|however|lekin').search(s):return None
    if _rx(r'(?:how|where|what|is that|could someone|if someone|tell me about|asking about)(?:\s+[\w-]+){0,6}\s+(?:opt out|opt-out|unsubscribe|stop calling)').search(s):return None
    if _rx(r'(?:do not|never) call (?:it|this|that|an ambulance|emergency services|a doctor|my doctor|my relative)').search(s) and not _rx(r'(?:stop calling me|do not call me|never call me)').search(s):return None
    if _rx(r'(?:do not|please do not) (?:call|phone|contact)(?: me)? (?:until|today|tonight|right now|at work|during)').search(s) and not _rx(r'ever again|never again|no further calls').search(s):return 'defer'
    if _rx(r'(?:never|stop|do not) (?:ever )?(?:ring(?:ing)?|dial(?:ing|ling)?) (?:me|this number)|(?:take|drop|remove|delete) (?:me|my number) (?:off|from) (?:all |the |your |any )?(?:follow.up |calling |contact |phone |call )?(?:list|roster)').search(s):return 'opt_out'
    if _rx(r'(?:can|could|will|would) (?:a |the |your )?(?:someone|somebody|doctor|team|person|nurse|clinician|coach|representative)(?:\s+[\w-]+){0,5} (?:call|ring|phone) (?:me )?back').search(s):return None
    if _rx(r'(?:withdraw|remove|exclude)(?: me| myself)? from (?:the |your |all )?(?:calls?|calling list)|(?:remove|delete) (?:my|this) (?:number|contact) from (?:the |your )?(?:list|calling list)').search(s):return 'opt_out'
    # Do not turn an affirmation that sounds like a bare stop instruction into opt-out.
    if _rx(r'do not stop calling|keep calling|do not opt (?:me )?out|not asking you to stop').search(s) and not _rx(r'but|however|lekin').search(s):return None
    if _rx(r'(?:do not|never|no more|stop|quit) (?:ever |please |(?:your |the )?(?:routine |follow up )?)?(?:call(?:ing|s)?|phone|contact(?:ing)?)(?: me)?|(?:opt|take|remove) me (?:out|off)(?: of)? (?:all |future )?(?:calls?|your (?:call )?list)|(?:opt out|unsubscribe|withdraw (?:my )?consent (?:to |for )?(?:future )?calls?)|no (?:more|future|further) (?:phone )?calls?|(?:dobara|dubaara|dubara|phir|kabhi)(?: se)? (?:call|phone) (?:mat|nahi)|(?:call|phone) (?:mat|band) (?:karo|karna|kijiye)|(?:call|phone) karna band|mujhe (?:call|phone) (?:nahi|mat) karna').search(s):return 'opt_out'
    if recording_declined(s):return 'end'
    if _rx(r'hang up|end (?:this|the|our) call|(?:let\x27s |let us )?stop here|stop (?:this |the )?(?:conversation|check.in)|goodbye|bye for now|no thanks|i (?:decline|do not want to continue)|leave me alone|call (?:khatam|kaat)').search(s):return 'end'
    if _rx(r'call (?:me )?(?:back )?(?:later|tomorrow|next week)|not (?:now|a good time)|(?:i am|i am currently) (?:busy|driving|at work|in a meeting)|cannot (?:talk|speak) (?:privately|now|right now)|no privacy (?:now|here)|baad (?:me|mein)|abhi (?:nahi|nahin)|can we (?:pause|talk later)|another time|defer (?:the |this )?call').search(s):return 'defer'
    return None
