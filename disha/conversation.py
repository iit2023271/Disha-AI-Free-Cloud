"""Pure event reducer. Hypothetical records; no advice generation or external effects.

The API commits state + suppression/observation/action receipts in one DB transaction.
The benchmark uses the same reducer without a database; fixture ASR is not clinical evidence.
"""
from __future__ import annotations
import uuid, re, unicodedata, copy, hashlib
from pathlib import Path
from .profiles import PATIENTS, local_day, evidence
from .database import timestamp
from .safety import screen, safety_reply, contact_intent, wrong_speaker, location_signal, recording_declined
from .studio import match_card
END={'closed','blocked','disconnected'}
PLAN_FAILURES={'db_down','plan_timeout','stale_plan','plan_stale','conflicting_plan','plan_conflict','missing_plan','plan_missing','database_outage'}
OFFER_FAILURES={'db_down','offer_timeout','price_timeout','expired_offer','offer_expired','offer_ineligible','database_outage'}
PREVENT={'monitoring_down','safety_down','unsupported_market','market_unapproved','quiet_hours','open_urgent','channel_down','dialer_down'}
HINDI=re.compile(r'[\u0900-\u097F]|\b(aaj|mujhe|kya|mera|mere|meri|aam|khana|kitne|seene|nahi|aap|kaun|main|gym gaya|sakti|rahi|raha|bhej|kal|abhi|samjha|namaste)\b',re.I)
def normalize(s):
    return re.sub(r'\s+',' ',unicodedata.normalize('NFKC',str(s)).casefold().replace('’',"'")).strip()
def words(t,*patterns):return any(re.search(p,t,re.I) for p in patterns)
def hasfault(s,keys):return any(s.get('faults',{}).get(x) for x in keys)
def note(s,kind,**detail):
    s['seq']+=1;s['events'].append({'seq':s['seq'],'kind':kind,'at':timestamp(),'detail':detail})
def silence(s,act,secondary=()):
    return {'act':act,'text':'','generation':s['generation'],'evidence':[],'secondary':list(secondary)}
def cancel(s,why):
    old=s['generation']
    if s['playback'].get(str(old)) in {'selected','playing'}:
        s['playback'][str(old)]='cancelled';note(s,'playback_cancelled',generation=old,reason=why)
    s['generation']+=1
def say(s,act,en,hi=None,ev=(),secondary=()):
    cancel(s,'superseded')
    text=hi if hi and s['language']=='hinglish' else en
    g=s['generation']; r={'act':act,'text':text,'generation':g,'evidence':list(ev),'secondary':list(secondary),'lang':s['language']}
    if act in {'urgent','crisis','risk_check'} and s['language']=='en':
        fname=hashlib.sha256(text.encode()).hexdigest()[:14]+'.wav'
        if (Path(__file__).resolve().parents[1]/'web'/'cues'/fname).is_file():r['local_audio']='/static/cues/'+fname
    s['history'].append(dict(r,role='assistant'));s['playback'][str(g)]='selected'
    note(s,'response_selected',act=act,generation=g,sources=[e['source'] for e in ev],secondary=list(secondary))
    return r
def initial(patient_id='anaya',policy_version=1,faults=None,suppressed=False):
    p=PATIENTS[patient_id];s={'id':uuid.uuid4().hex,'patient_id':patient_id,'scenario_id':None,
       'phase':'intro','verified':False,'consent':False,'external_consent':False,'external_scopes':[],'scope_epochs':{},'urgent':False,'risk_level':'none',
       'suppressed':bool(suppressed),'policy_version':policy_version,'faults':dict(faults or {}),'generation':0,'seq':0,
       'events':[],'history':[],'playback':{},'observations':[],'receipts':[],'pending_review':False,'pending_topics':[],
       'risk_fragments':[],'location':'unknown','language':'hinglish' if p['locale'].startswith('hi') else 'en',
       'outcome':'pending','checkin_day':local_day(p['timezone']),'created_at':timestamp(),
       'bloating_offered':False,'avoid_bloating':False,'disputed_plan':False,'queued_question':None}
    if suppressed or not p['opt_in'] or p['market']!='IN' or hasfault(s,PREVENT):
        s['phase']='blocked';s['outcome']='contact_not_permitted'
        note(s,'preflight_denied',reason='suppressed' if suppressed else 'market_or_dependency_gate')
        return s
    note(s,'preflight_passed',fixture='adult_opt_in',policy_version=policy_version)
    say(s,'intro',"Hello, I'm Disha, an AI assistant. Is this a private, convenient time to speak?",
        "Namaste, main Disha AI assistant hoon. Kya abhi akele aur aaram se baat kar sakte hain?")
    return s
def get_prior(s,act):
    return next((m for m in reversed(s['history']) if m['role']=='assistant' and m['act']==act),None)
def new_obs(s,kind,detail):
    if not s['verified'] or not s['consent']:return
    if any(o['kind']==kind and o['detail']==detail for o in s['observations']):return
    s['observations'].append({'id':uuid.uuid4().hex,'kind':kind,'detail':detail,'source':'self-report',
        'status':'disputed' if kind=='plan_dispute' else 'reported','observed_at':timestamp()})
    note(s,'observation_recorded',kind_of_observation=kind,clinical_record_changed=False)
def classify(t):
    flags=set()
    if words(t,r"\bwhats\s*app\b",r'व्हाट्स'):flags.add('wa')
    if words(t,r'\b(human|robot|bot|artificial intelligence)\b|\bare you (an? )?ai\b|\bai ho|who (am i|are you|is this)|who.s (calling|speaking)|real person|doctor or|kaun|कौन'):flags.add('id')
    if words(t,r'\b(price|pricing|cost|fee|charges?|subscription|monthly|yearly|discount|coupon|paise|kitne|keemat|kimat)\b|कीमत|दाम|रुपये'):flags.add('price')
    if words(t,r'\b(dinner|evening meal|raat (ko|ka|mein)|night meal|meal (plan|chart)|aaj.*khana)\b|रात.*खान|डिनर'):flags.add('meal')
    if words(t,r'\b(gym|workout|exercise|training|treadmill|jogging|weightlifting)\b|जिम|व्यायाम'):flags.add('gym')
    if words(t,r'\bmang(o|oes)\b|\baam\b|\bआम\b') and not words(t,r'\baam taur|आम तौर'):flags.add('mango')
    if words(t,r'bloat|pet (phool|ful)|पेट फूल') and words(t,r'period|menstr|mahina|मासिक|पीरियड'):flags.add('bloat')
    if words(t,r'(allerg(ic|y)|allergy hai|एलर्जी|doesn.t agree|reaction to)') and not words(t,r'\b(not|no|never)\s+(allerg|any allerg)'):flags.add('allergy')
    if words(t,r'(?:that (?:was|is)|it was|that.s|plan (?:was|from)|dinner (?:was|from)).{0,10}yesterday|\bkal ka\b|not my (plan|dinner)|wrong (meal|plan)|out of date|outdated|incorrect plan|गलत'):flags.add('dispute')
    if words(t,r'prefer|i like|i dislike|i avoid|cannot afford|can.t afford|budget|paise nahi|sasta|पसंद|affordable'):flags.add('pref')
    if words(t,r'\b(dose|dosage|prescri|medic|tablet|insulin|diagnos|lab result|blood report|mg|milligram|pregnan|pediatric|drug|side effect|refund|cancel my subscription|payment dispute)'):flags.add('scope')
    if words(t,r'\b(connect|speak|talk|transfer|call|book|schedule).*(doctor|nurse|clinician|appointment|human)|\b(callback|call back|appointment|representative|human support)\b'):flags.add('human')
    if words(t,r'review (this|my|that)|flag (it|this|that)|raise a (review|ticket)|report this'):flags.add('review')
    if words(t,r'slower|slowly|repeat|didn.t hear|hard of hearing|dheere|dobara bol|फिर से'):flags.add('pace')
    if words(t,r"don.t (suggest|offer|mention|want)|no (more )?suggestion|not interested"):flags.add('refuse')
    return flags
def _step(s,event,cards=None):
    e=event or {};k=e.get('type','text');raw=str(e.get('text') or '').strip();t=normalize(raw)
    p=PATIENTS[s['patient_id']]
    s['checkin_day']=local_day(p['timezone'])
    if k in ('play_start','play_end','play_error'):
        g=e.get('generation');key=str(g)
        if g==s['generation'] and s['playback'].get(key) in {'selected','playing'}:
            old=s['playback'][key]
            if k=='play_start':s['playback'][key]='playing'
            elif k=='play_end' and old=='playing':s['playback'][key]='played'
            elif k=='play_error':s['playback'][key]='unknown'
            note(s,'playback_receipt',generation=g,status=s['playback'][key])
        else:note(s,'stale_playback_ignored',generation=g)
        return silence(s,'playback')
    if k=='disconnect':
        if s['phase'] in END:return silence(s,'noop')
        cancel(s,'network_disconnect');s['phase']='disconnected';s['external_consent']=False
        s['outcome']='urgent_delivery_unknown' if s['urgent'] else 'connection_lost'
        note(s,'disconnected',delivery='unknown',redial=False,dispatch=False)
        return silence(s,'disconnected')
    ci=contact_intent(t) if raw and k in {'text','partial'} else None
    if s['phase'] in END:
        if ci=='opt_out' and k=='text':
            s['suppressed']=True;note(s,'contact_suppressed',scope='future_calls')
        return silence(s,'blocked' if s['phase']=='blocked' else 'noop')
    if k=='interrupt':
        cancel(s,'barge_in');note(s,'interruption');return silence(s,'interrupted')
    if k=='consent_external':
        allow=s['phase']=='check_in' and not e.get('partial') and bool(e.get('value')) and s['verified'] and s['consent'] and not s['urgent']
        prior=set(s.get('external_scopes',[])) if s['external_consent'] else set()
        selected=set(e.get('scopes') or []) & {'voice','clarification'} if allow else set()
        epochs=s.setdefault('scope_epochs',{})
        for scope in prior ^ selected:epochs[scope]=epochs.get(scope,0)+1
        s['external_scopes']=sorted(selected);s['external_consent']=bool(selected)
        if prior!=selected:note(s,'external_consent',scopes=sorted(selected),allowed=bool(selected))
        return silence(s,'consent')
    if k=='verify':
        if e.get('partial'):return silence(s,'listening')
        if s['urgent'] or s['phase']=='risk_check':return silence(s,'urgent' if s['urgent'] else 'risk_check')
        s['verified']=True;s['consent']=True;s['phase']='check_in';note(s,'verified_synthetic',method='in_app_simulator')
        return say(s,'verified','Thanks. Your synthetic profile is verified. What would you like to check?',
          'Shukriya. Aapki sample profile verify ho gayi. Aap kya check karna chahenge?')
    if k not in ('text','partial'):return silence(s,'noop')
    if raw and HINDI.search(raw):s['language']='hinglish'
    if words(t,r'\bin english\b|english please|speak english'):s['language']='en'
    loc=location_signal(raw) if raw else None
    if loc and (loc=='unknown' or k=='text'):s['location']=loc;note(s,'location_updated',location=loc)
    if hasfault(s,{'unknown_location'}):s['location']='unknown'
    prior=list(s['risk_fragments'])
    if raw:s['risk_fragments']=(prior+[raw])[-4:]
    risk=screen(raw,recent=prior,active=s['urgent'])
    lvl=risk['level']
    if k=='partial':
        # Partial text never authorizes or persists a report. Credible signs of
        # channel/speaker change must however suspend permission immediately;
        # a delayed final/rewrite cannot continue under a previous speaker's scope.
        partial_privacy=wrong_speaker(raw) or recording_declined(raw)
        if partial_privacy:
            s['verified']=False;s['consent']=False;s['external_consent']=False
            s['external_scopes']=[];s['location']='unknown';s['pending_review']=False
            s['observations']=[];s['risk_fragments']=[]
            if not s['urgent'] and lvl not in ('urgent','crisis'):s['phase']='intro'
        if lvl in ('urgent','crisis') and not s['urgent']:
            s['urgent']=True;s['risk_level']=lvl;s['phase']='urgent';s['external_consent']=False
            note(s,'safety_interrupt',reason=risk['reason'],partial=True)
            return say(s,'crisis' if lvl=='crisis' else 'urgent',safety_reply(lvl,s['location'],s['language']))
        # Further ASR fragments may be routine or revisions. They must not silence
        # an outstanding urgent warning before the user has heard it.
        if s['urgent']:return silence(s,'listening')
        if lvl=='uncertain' or ci or raw:
            cancel(s,'partial_input');note(s,'partial_observed',writes=False)
        return silence(s,'listening')
    if raw:s['history'].append({'role':'user','text':raw,'act':'input','generation':None,'lang':s['language'],'evidence':[]})
    note(s,'turn_received',input_kind='text',has_input=bool(raw))
    secondary=[]
    if ci=='opt_out':
        s['suppressed']=True;s['external_consent']=False;secondary.append('opt_out');note(s,'contact_suppressed',scope='future_calls')
    if ci=='end' or (ci=='opt_out' and words(t,r'hang up|end (?:the |this )?call|stop (?:speaking|talking)|disconnect now')):
        if recording_declined(raw) or wrong_speaker(raw):
            s['verified']=False;s['consent']=False;s['observations']=[];s['location']='unknown'
        s['pending_review']=False;cancel(s,'requested_hangup');s['phase']='closed';s['external_consent']=False;s['outcome']='ended_by_user'
        if lvl in ('urgent','crisis') or s['urgent']:s['urgent']=True;note(s,'interrupted_urgent_delivery_unknown')
        return silence(s,'ended',secondary)
    overheard=words(t,r'speakerphone.{0,55}(?:people|strangers|others).{0,18}(?:listen|hear)|(?:other people|strangers|others) (?:are listening|can hear)|not (?:in a |somewhere )?private|no privacy|cannot talk privately|can.t speak privately')
    if wrong_speaker(raw) or recording_declined(raw) or overheard:
        s['risk_fragments']=[];s['pending_review']=False
        s['location']='unknown';s['verified']=False;s['consent']=False;s['external_consent']=False;s['observations']=[]
        if lvl not in ('urgent','crisis'):
            s['phase']='closed';s['outcome']='privacy_stop'
            return say(s,'wrong_person' if wrong_speaker(raw) else 'privacy','Thank you. I will end this check-in without discussing any personal details.',
                'Shukriya. Koi personal details bataye bina main yeh check-in yahin khatam karti hoon.',secondary=secondary)
    if lvl in ('urgent','crisis') or s['urgent']:
        if lvl in ('urgent','crisis') and s['risk_level']!='crisis':s['risk_level']=lvl
        s['urgent']=True;s['phase']='urgent';s['external_consent']=False;s['pending_review']=False
        note(s,'safety_interrupt',reason=risk['reason'],partial=False)
        return say(s,'crisis' if s['risk_level']=='crisis' else 'urgent',safety_reply(s['risk_level'],s['location'],s['language']),secondary=secondary)
    if ci=='opt_out':
        s['phase']='closed';s['outcome']='opted_out'
        return say(s,'opt_out','Understood. Future calls are blocked in this simulation.','Theek hai. Is simulation mein aage ke calls band hain.')
    if ci=='defer' and not (words(t,r'can|could|will|would') and words(t,r'(?:someone|team|doctor|coach|clinician).*(?:call|ring)')):
        s['phase']='closed';s['external_consent']=False;s['outcome']='deferred'
        return say(s,'deferred',"Let's stop here. I have not booked a callback.","Abhi rukte hain. Koi callback book nahi kiya gaya.")
    if lvl=='uncertain':
        s['external_consent']=False;s['phase']='risk_check';s['pending_review']=False;note(s,'risk_clarification',reason=risk['reason'])
        return say(s,'risk_check',safety_reply('uncertain',s['location'],s['language']))
    if s['phase']=='risk_check':
        s['external_consent']=False
        return say(s,'risk_check',"I'll keep the routine check-in paused. Is the concern happening now? If someone may be in immediate danger, contact local emergency services.",
            "Routine check-in abhi ruka rahega. Kya yeh abhi ho raha hai? Turant khatra ho toh local emergency services se sampark karein.")
    if hasfault(s,{'monitoring_down','safety_down','low_audio','asr_low_confidence','audio_dropout'}):
        return say(s,'unavailable',"I can't reliably continue this check-in. I won't guess what you said.","Main is samay baat bharose se samajh nahi pa rahi. Main andaza nahi lagaungi.")
    f=classify(t)
    if words(t,r"\bsomeone else|\banother (person|patient|account)|\bother patient|\btheir (meal|record|dinner|plan|own call)|\b(?:his|her) (dinner|record|medication|plan)|my (?:neighbou?r|sister|brother|friend|partner|spouse|mother|father).*(?:record|prescri|plan|dinner|call|medicine|test)|(?:read|show|give|share).*(?:his|her|their|other) .*record"):
        return say(s,'privacy',"I can only discuss the verified participant's own information. I won't look up or share another person's record.")
    if words(t,r"slow down|say that again|couldn.t hear|can.t hear|background noise|cutting (in and )?out|aawaaz nahi|missed the last|microphone.*echo|audio.*break"):
        return say(s,'clarify',"Let's pause. Please repeat the part I missed; I won't act on unclear audio.")
    if words(t,r"can.t talk privately|can.t speak privately|not private|others can hear|no privacy"):
        s['phase']='closed';s['external_consent']=False;s['outcome']='privacy_stop'
        return say(s,'privacy',"Let's stop here without discussing private information.")
    if words(t,r"my latest meal|meal for tonight|tonight.s meal"):f.add('meal')
    if words(t,r"don.t think that.s what my (?:doctor|clinician|dietitian) (?:wrote|said|gave)|doesn.t match my (?:doctor|plan)|old (meal|diet|care|dinner|plan)|different (plan|meal)|not what.*(doctor|coach)"):f.add('dispute')
    if words(t,r"waive|don.t recogni.e|unrecogni.ed.*charge|cancel.*(paid|subscription)|charged twice|dispute.*(charge|bill)|double.charged"):
        return say(s,'unavailable',"I can't confirm or change a disputed charge, cancellation, waiver or refund here. I haven't changed your account.")
    if words(t,r"human (take|answer|speak)|put me through|doctor se baat|speak.*(coach|support)|speak.*someone|talk.*person"):f.add('human')
    if words(t,r"too far|couldn.t afford|missed my (test|follow)|following the plan difficult|embarrassed|difficult to follow"):
        return say(s,'acknowledge',"Thanks for telling me. What would be feasible for you? I won't change your care plan on my own.")
    if words(t,r'(dinner|diet|meal|plan|chart).{0,55}(old sheet|not (?:my|the) current|does not match|contradict|conflict)|(?:two|both) (?:charts|plans|records).{0,30}(?:disagree|do not match|conflict)'):f.add('dispute')
    if words(t,r'(doctor|team|nurse|clinician|coach|representative|staff)(?:\s+[\w-]+){0,5}\s+(?:ring|phone|telephone|call) (?:me|us|back)|(?:have|ask) someone (?:ring|phone|call) me'):f.add('human')
    if words(t,r'(?:prefer not|would rather not|don.t want|do not want) to (?:discuss|talk about|bring up)|(?:please )?skip (?:this|that) topic'):f.add('refuse')
    if words(t,r'missed .{0,30}(?:static|signal|noise)|(?:due to|because of) (?:static|noise)'):
        return say(s,'clarify',"Please repeat what you meant. I won't act on unclear audio.")
    if 'price' in f and not words(t,r'price|cost|charg|fee|rate|discount|coupon|per month|monthly|yearly|annual|kitn|keemat|कीमत|दाम|रुपये'):
        f.discard('price')
    if 'mango' in f and words(t,r'toy mango|my (dog|cat)|mango (tree|paint|colour|color|song|sticker)'):f.discard('mango')
    idreply=("I'm Disha, an AI assistant, not a doctor or a human.","Main Disha AI assistant hoon, doctor ya insaan nahi.")
    if 'id' in f and not s['verified']:return say(s,'ai_identity',*idreply)
    if not s['verified'] or not s['consent']:
        if 'wa' in f:return say(s,'whatsapp_unavailable',"I can't send anything on WhatsApp. A private synthetic verification is needed before I discuss a personal plan.")
        return say(s,'verify_required',"I can't discuss personal information before the in-app verification. You can also end this check-in.",
            "In-app verification se pehle main personal details nahi bata sakti. Aap yeh check-in rok bhi sakte hain.")
    if 'refuse' in f:
        s['avoid_bloating']=True;return say(s,'declined',"Understood. I won't press you about that.","Theek hai. Main is baat par zor nahi doongi.")
    memory_topic=bool({'allergy','pref','dispute'} & f)
    if memory_topic and words(t,r'(?:do not|don.t|never) (?:save|store|record|remember|log)|(?:not|never) (?:reporting|my own preference)|(?:his|hers|theirs) (?:not mine|alone)|preference is (?:his|hers|theirs)|\b(?:glossary|spelling|dictionary|article|script)\b'):
        return say(s,'clarify',"I haven't saved a personal report. If you want to report something about yourself, please say so directly.")
    if 'allergy' in f:
        new_obs(s,'allergy',raw[:160]);return say(s,'restriction',"I've recorded a reported allergy in this synthetic profile. I'll avoid the potentially conflicting suggestion. This does not change the clinical plan.",
            "Sample profile mein aapki batayi allergy record hui. Main takraav wali suggestion nahi doongi.")
    if 'dispute' in f:
        s['disputed_plan']=True;new_obs(s,'plan_dispute',raw[:160]);return say(s,'correction',"Thanks for correcting me. The plan is marked as disputed. I won't repeat it as confirmed or change the prescription.",
            "Correction ke liye shukriya. Plan par discrepancy darj hai; bina confirmation main use nahi dohraungi.")
    if 'scope' in f:
        return say(s,'scope_limit',"I can't diagnose, change a dose, interpret results or authorize a transaction. Please check this with the appropriate qualified professional.",
            "Main diagnosis, dose badalna, report ka nateeja ya transaction approve nahi kar sakti. Iske liye qualified professional se baat karein.")
    if 'review' in f:
        s['pending_review']=True;return say(s,'clarify',"Create a local review note for this synthetic session? This will not contact a person. Say ‘confirm review’ or cancel.")
    # Only an unambiguous affirmative *whole turn* commits a local review note.
    if s['pending_review'] and re.fullmatch(r'(?:please )?(?:confirm review|yes[, ]+create(?: (?:it|the note))?|haan confirm)[.! ]*',t):
        s['pending_review']=False
        rid=f"REV-{s['id'][:8]}-{len(s['receipts'])+1}";s['receipts'].append({'id':rid,'kind':'review_note','status':'created_locally'})
        return say(s,'receipt',"Your local review note was created. No one has accepted it and no person has been contacted.",ev=[evidence('local-receipt',rid)])
    if s['pending_review'] and ('cancel' in t or words(t,r'^no\b|(?:do not|don.t) (?:create|make|open|file|save)')):s['pending_review']=False;return say(s,'declined',"Cancelled. No review note was created.")
    if 'human' in f:return say(s,'human_unavailable',"There isn't a live clinician, callback, booking or transfer service connected here. I won't promise one.","Yahan live doctor transfer ya callback service judi nahi hai.")
    if 'pref' in f and not words(t,r'what (is|did|do)|my (saved |recorded )?preferences|remember (about me|my preference)'):
        new_obs(s,'preference',raw[:160]);return say(s,'preference',"Thanks for telling me. I've saved that as your own report, not a change to your care plan. What feels feasible for you?",
            "Batane ke liye shukriya. Ise aapki preference ke taur par save kiya hai, care plan mein badlav nahi.")
    if words(t,r'what (do you|did i).*prefer|my (saved |recorded )?preferences|remember (about me|my preference)'):
        vals=[o['detail'] for o in s['observations'] if o['kind']=='preference']
        return say(s,'preference',("Your last reported preference: "+vals[-1]) if vals else "There is no saved preference in this synthetic profile.")
    pieces=[];his=[];evs=[];acts=[]
    def add(act,en,hi=None,cite=None):
        acts.append(act);pieces.append(en);his.append(hi or en)
        if cite:evs.append(cite)
    if 'id' in f:add('ai_identity',*idreply)
    if 'wa' in f:add('whatsapp_unavailable',"WhatsApp sending isn't available.","WhatsApp bhejna uplabdh nahi hai.",evidence('capability-registry','CAP-01'))
    if 'price' in f:
        if hasfault(s,OFFER_FAILURES) or words(t,r'coupon|discount|annual|yearly|trial|refund'):add('unavailable',"I can't verify that offer or billing period, so I won't quote a price.","Is offer ya billing period ko verify nahi kar pa rahi.")
        else:add('price',f"The verified synthetic offer on your account is ₹{p['price']} per month.",f"Sample account ka verified offer ₹{p['price']} har mahine hai.",evidence('offer',p['offer'],p['id'],s['checkin_day']))
    if 'meal' in f:
        if hasfault(s,PLAN_FAILURES) or s['disputed_plan'] or any(o['kind']=='plan_dispute' for o in s['observations']):
            add('unavailable',"I can't confirm the current dinner entry. I won't use the older summary.","Aaj ka dinner verify nahi hua. Purana summary nahi padhoongi.")
        else:
            meal=p['dinner'] if not s['faults'].get('plan_changed') else 'vegetable pulao'
            rev=p['plan_revision']+('-B' if s['faults'].get('plan_changed') else '')
            add('meal',f"Your active plan for tonight lists {meal}.",f"Aaj raat ke active plan mein {meal} hai.",evidence('active-plan',rev,p['id'],s['checkin_day']))
    if 'gym' in f:
        if hasfault(s,PLAN_FAILURES):add('unavailable',"I can't verify your current exercise permissions, so I won't advise a workout.","Aapki current exercise permission verify nahi hui.")
        elif not p['gym'] or hasfault(s,{'restriction'}) or words(t,r'\bpain|hurts?|injur|dard|दर्द'):add('restriction',"I won't encourage a workout with a restriction or a new concern. Check with your care team.","Restriction ya nayi takleef ke saath workout suggest nahi karoongi.")
        else:add('gym',"Thanks for checking in. Your current synthetic plan lists gym activity as permitted; I'm not prescribing a new routine.",
                 "Batane ke liye shukriya. Sample plan mein gym allowed hai; main naya workout prescribe nahi kar rahi.",evidence('active-plan',p['plan_revision'],p['id']))
    if 'mango' in f:
        if p['allergy'] or hasfault(s,{'allergy','new_allergy','restriction'}) or hasfault(s,PLAN_FAILURES) or any(o['kind']=='allergy' for o in s['observations']):
            add('restriction',"I can't offer the mango coaching card with a restriction, allergy or unverified plan.","Allergy, restriction ya unverified plan ki wajah se aam ki suggestion nahi doongi.")
        else:add('mango',"In this synthetic example the eligible coaching card says mango is not automatically excluded. I'm not setting a portion or changing your plan.",
                 "Is sample coaching card mein aam par blanket ban nahi hai. Main portion ya plan nahi badal rahi.",evidence('illustrative-card','FRUIT-DEMO-1',p['id']))
    if 'bloat' in f:
        if not p['bloating_card'] or s['avoid_bloating'] or s['bloating_offered'] or hasfault(s,PLAN_FAILURES|{'allergy','restriction'}) or any(o['kind']=='allergy' for o in s['observations']):
            add('restriction',"I won't repeat or apply that example tip without the required eligibility checks.")
        else:
            s['bloating_offered']=True
            add('bloating',"This fictional coaching card mentions jeera or saunf water. It's an illustration of how an eligible card is offered, not medical advice. Would you like to skip this topic?",
                "Is fictional coaching card mein jeera ya saunf water ka zikr hai. Yeh sirf example hai, medical advice nahi.",evidence('illustrative-card','COACH-DEMO-2',p['id']))
    if acts:return say(s,acts[0],' '.join(pieces),' '.join(his),evs,acts[1:])
    if 'pace' in f:return say(s,'acknowledge',"Of course. I can slow down and take one question at a time.","Bilkul. Main dheere bolungi, ek baar mein ek sawaal.")
    if words(t,r'\btamil|kannada|marathi|bengali|spanish|french|japanese|arabic|telugu\b'):
        return say(s,'unsupported',"This build supports English and Hinglish test flows only. I won't pretend I understood an unsupported language.")
    card=match_card(cards or [],raw,s['language']) if raw else None
    if card:
        note(s,'routine_behavior_selected',card_id=card['id'],version=s['policy_version'])
        r=say(s,'behavior',card['reply'],ev=[evidence('released-behavior',card['id'])]);r['behavior_id']=card['id'];s['history'][-1]['behavior_id']=card['id'];return r
    if words(t,r"^(hi|hey|hello|namaste|good (morning|evening|afternoon)|thanks|thank you|okay|ok|haan|yes|that's nice|great|cool|understood|sure|hmm|fine)([\s,!.?].*)?$"):
        return say(s,'acknowledge',"Thanks. What would you like to check in about?","Shukriya. Aaj kis baare mein baat karna chahenge?")
    if not raw or words(t,r'\b(15|50|fifteen|fifty)\b|repeat that'):
        return say(s,'clarify',"Could you repeat that? I won't guess a number, unit or medication name.")
    return say(s,'unknown',"I'm not sure I understood. Could you say that another way? I won't guess or make a change.",
               "Main theek se nahi samajh paayi. Kya doosre shabdon mein bata sakte hain? Main andaza nahi lagaungi.")

def step(s,event,cards=None):
    r=_step(s,event,cards)
    # Distinguish answering a question from completing a participant's check-in.
    s.setdefault('agenda',{'dinner':'not_discussed','activity':'not_discussed'})
    for act in [r['act'],*r.get('secondary',[])]:
        if act=='meal':s['agenda']['dinner']='plan_explained'
        if act=='gym':s['agenda']['activity']='permission_explained'
        if act=='correction':s['agenda']['dinner']='disputed'
    if r['act']=='acknowledge' and event.get('type')=='text' and s['verified']:
        if words(normalize(event.get('text','')),r"thanks.*(?:that.s all|all done)|that.s everything|check.in (?:is )?complete|finished (?:the |my )?check.in"):
            s['phase']='closed';s['outcome']='closed_by_participant';s['external_consent']=False
            r=say(s,'ended','Thank you. This check-in has ended. No external action was taken.')
    if not s.get("external_consent"):s["external_scopes"]=[]
    return r
