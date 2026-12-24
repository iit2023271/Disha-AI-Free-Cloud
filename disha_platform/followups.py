"""Purpose-limited personal context for typed and confirmed speech turns.

Only the patient route may return the person's own notes. Raw notes are display
data, never prompt instructions, generated speech, or a source of clinical truth.
"""

from datetime import datetime, timedelta
import json
import re
from zoneinfo import ZoneInfo

from disha import safety
from disha.conversation import normalize
from .storage import DomainError
from . import memory
from .storage.core import checksum, encoded

ZONE = "Asia/Kolkata"
FOCUS = {
    "sleep": "How did you sleep last night?",
    "meal": "How did your meals go today?",
    "activity": "How did your activity go today?",
    "test": "Did you get a chance to do your planned test?",
    "symptom": "What would you like to note about how you’re feeling?",
}
LABELS = {"goal": "goal", "routine": "routine", "food": "food preference"}
PROFILE = re.compile(
    r"(?:(?:actually|correction|instead|please)[, ]+)?(?:remember (?:that )?)?"
    r"(?P<field>my (?:new |current )?goal is|change my goal to|i want to work on|"
    r"mera (?:naya )?goal hai|my routine is|my schedule is|i usually|"
    r"my food preference is|i prefer eating|i prefer to eat) (?P<value>[^?!;\n]{2,100})[.!]?",
    re.I,
)
RECALL = re.compile(
    r"(?:(?:show|tell|remind) me (?:of )?|what(?:'s| is| was) |(?:do you )?remember |"
    r"can you (?:recall|show me|tell me) )?(?:my |mera |meri )?(?:saved |current |new )?"
    r"(?P<field>goal|routine|food preferences?|food choice|schedule)(?: kya hai)?",
    re.I,
)
SUMMARY = re.compile(
    r"(?:how many (?:days|times|entries|check.ins|meals|workouts|notes)(?: (?:have i|did i|have been|are there))?"
    r"(?: (?:logged?|log|recorded|record|saved|save|checked in|check in|in my journal))?|"
    r"(?:show me |what(?:'s| is) |tell me about )?(?:my )?(?:weekly |journal )?(?:summary|progress|check.ins|journal entries)|"
    r"what (?:have i|did i) (?:log|logged|record|save)|(?:mera |meri )?progress(?: dikhao| kya hai)?)"
    r"(?: (?:this week|in the last (?:7|seven) days|today|is hafte))?",
    re.I,
)
JOURNAL = {
    "sleep": r"\b(?:i (?:slept|couldn't sleep|could not sleep|didn't sleep|woke up|had trouble sleeping)|my sleep (?:was|has been)|neend (?:nahi|nahin|achhi|acchi|kam|bahut)|नींद (?:नहीं|कम|अच्छी))",
    "test": r"\b(?:(?:i |i've )?(?:got|had|did|finished|completed|skipped|missed|postponed) (?:my |the )?(?:blood (?:work|tests?)|lab tests?)|(?:my )?blood tests? (?:done|completed|karwa|ho gay)|(?:maine )?(?:blood )?test karwa)",
    "meal": r"\b(?:i (?:ate|had (?:lunch|dinner|breakfast)|finished (?:lunch|dinner|breakfast)|skipped (?:lunch|dinner|breakfast))|maine (?:khana|lunch|dinner) khaya|मैंने खाना खाया)\b",
    "activity": r"\b(?:i (?:walked|cycled|exercised|went for a walk|ran for)|maine walk ki|मैंने सैर की)\b",
    "symptom": r"\b(?:i (?:feel|felt) (?:bloated|tired|nauseous|dizzy)|i had a headache)\b",
}
BLOCK = re.compile(
    r"(?:\?|\b(?:should|can i|what if|could i|do not save|don't save|did not|didn't|"
    r"forget|delete|do not remember|don't remember|not sure|stop saving|password|otp|pin|"
    r"dose|pills?|medicin\w*|medication|mg|insulin|diagnos\w*|prescri\w*|doctor|"
    r"her|his|their|sister|brother|mother|father|child)\b|https?://|@|\d{7,})",
    re.I,
)
BARRIER = re.compile(
    r"\b(?:can't afford|cannot afford|can't pay for|too expensive|out of (?:my )?budget|"
    r"on a (?:tight|small) budget|paise nahi|bahut meh[ae]ng|sasta|affordable)\w*",
    re.I,
)
DISTRESS = re.compile(
    r"\b(?:i(?:'m| am| feel| have been feeling) (?:so |very |really )?(?:lonely|overwhelmed|"
    r"anxious|stressed|sad|exhausted|upset)|feeling overwhelmed|bahut tension|udaas hoon)\b"
)
SCOPE = re.compile(r"\b(?:breakfast|lunch|snacks?|nashta|नाश्ता|दोपहर)\b")
TRAVEL = re.compile(
    r"\b(?:i(?:'m| am) (?:currently )?(?:overseas|abroad|travell?ing|in another (?:country|time ?zone))|"
    r"(?:moved|travelled|traveled|flew) (?:out of india|abroad|overseas)|main videsh|india se bahar)\b"
)
LANGUAGE = re.compile(
    r"(?:please )?(?:speak |talk |switch |reply |baat )?(?:to |in )?(?:hindi|hinglish|english)(?: please| mein| mein bolo| mein baat karo)?"
)
LATEST = re.compile(
    r"(?:(?:show|read|tell) me |what (?:was|is) |what's )?(?:my )?(?:latest|last|most recent) "
    r"(?:(sleep|meal|activity|symptom|test|journal|diary) )?(?:entry|note|log|check.in)"
    r"|what did i (?:log|save|record|write) last(?: time)?"
)


def journal_kind(text):
    t = normalize(text)
    if (
        len(text) > 320
        or BLOCK.search(t)
        or safety.screen(text)["level"] != "none"
        or safety.wrong_speaker(text)
    ):
        return None
    kinds = [kind for kind, pattern in JOURNAL.items() if re.search(pattern, t)]
    return kinds[0] if len(kinds) == 1 else None


def intent(text):
    t = normalize(text).strip(" .!?,।")
    if LANGUAGE.fullmatch(t):
        return ("language", "en" if "english" in t else "hinglish")
    if BARRIER.search(t):
        return ("budget", None)
    recent = LATEST.fullmatch(t)
    if recent:
        return ("latest", recent[1] if recent[1] in JOURNAL else None)
    match = RECALL.fullmatch(t)
    if match:
        f = match["field"]
        return ("recall", "food" if f.startswith("food") else "routine" if f == "schedule" else f)
    if SUMMARY.fullmatch(t):
        return ("summary", t)
    if not BLOCK.search(text):
        match = PROFILE.fullmatch(text.strip())
        if match:
            field = match["field"].casefold()
            value = match["value"].strip(" .")
            if len(value) >= 2 and not any(ord(x) < 32 for x in value):
                return (
                    "profile",
                    (
                        "goal"
                        if "goal" in field or "work on" in field
                        else "food"
                        if "prefer" in field
                        else "routine",
                        value,
                    ),
                )
    kind = journal_kind(text)
    if kind:
        return ("journal", kind)
    if DISTRESS.search(t):
        return ("distress", None)
    return ("", None)


def fields(c, key):
    row = c.one(
        "SELECT profile_json,timezone FROM dp_self_profile WHERE tenant_id=? AND subject_id=?", key
    )
    return (json.loads(row["profile_json"]), row["timezone"]) if row else ({}, ZONE)


def week(c, key, zone, timestamp, days=7, kind=None):
    end = datetime.fromtimestamp(timestamp, ZoneInfo(zone)).date()
    start = end - timedelta(days=days - 1)
    params = (*key, start.isoformat(), end.isoformat(), timestamp)
    rows = c.all(
        """SELECT local_date,kind,COUNT(*) AS n FROM dp_self_entries
        WHERE tenant_id=? AND subject_id=? AND local_date BETWEEN ? AND ? AND created_at<=?"""
        + (" AND kind=?" if kind else "")
        + " GROUP BY local_date,kind ORDER BY local_date",
        (*params, kind) if kind else params,
    )
    dates = sorted({r["local_date"] for r in rows})
    return {
        "from": start.isoformat(),
        "until": end.isoformat(),
        "days": len(dates),
        "dates": dates,
        "total": sum(r["n"] for r in rows),
        "timezone": zone,
    }


def opening(c, store, a, sub):
    from . import records

    key = (a.tenant_id, sub)
    if records.flagged(c, *key, "urgent"):
        return (
            "I'm Disha, an AI health coach. Routine check-ins are paused. "
            + safety.safety_reply("urgent")
        )
    intro = "Hi, I'm Disha, your AI health coach. "
    if store._allowed(c, a, sub, "memory"):
        from .checkins import reminder

        ctx = memory.assemble(c, key, store.clock(), allowed=True)
        zone = ctx.timezone
        window = reminder(c, key, zone, store.clock(), True)
        if window["due_now"] and window["topic"] in FOCUS:
            return (
                intro + FOCUS[window["topic"]] + " You can skip this and ask about something else."
            )
        stats = week(c, key, zone, store.clock())
        if stats["until"] in stats["dates"]:
            return (
                intro
                + "You’ve already logged something today. Would you like to look at your week or talk about something else?"
            )
        if ctx.active("goal"):
            return intro + "How’s your saved goal going today? You can also ask me to show it."
        if stats["total"]:
            return intro + "Welcome back. What’s changed since your last journal entry?"
    return intro + "What's on your mind today?"


def respond(c, store, a, sub, text, request, hi=False):
    """Return a decision with a display-only preview. The turn never writes a diary or goal."""
    what, value = request

    def out(act, en, hinglish, **extra):
        return dict(
            act=act,
            text=hinglish if hi else en,
            language="hinglish" if hi else "en",
            evidence=[],
            external_action=False,
            **extra,
        )

    if what == "language":
        return out(
            "language_change",
            "I’ll use English for this check-in.",
            "Theek hai, main Hinglish mein baat karungi.",
        )
    if what == "budget":
        return out(
            "budget_support",
            "That sounds hard to fit into your budget. Which item costs too much? I can help you note a question for your care team. I can’t change your plan.",
            "Budget mein fit karna mushkil hai. Kaunsi cheez mehngi lag rahi hai? Main aapka plan badal nahi sakti.",
        )
    if what == "distress":
        return out(
            "welfare_negative",
            "That sounds like a lot to carry. What’s been the hardest part today?",
            "Lagta hai aaj kaafi mushkil raha. Sabse zyada pareshani kis baat se hui?",
        )
    if not store._allowed(c, a, sub, "memory"):
        if what == "journal":
            return out(
                "memory_off",
                "Thanks for telling me. Memory is off, so this won’t go into a journal. What stood out to you about it?",
                "Batane ke liye shukriya. Memory off hai, journal mein save nahi hoga. Aap aur kuch batana chaahenge?",
            )
        return out(
            "memory_off",
            "Memory is off. I haven’t saved a note. You can continue here or enable memory in My preferences on Today.",
            "Memory off hai. Koi note save nahi hua. Today mein My preferences se memory on kar sakte hain.",
        )
    key = (a.tenant_id, sub)
    ctx = memory.assemble(c, key, store.clock(), allowed=True)
    prefs, zone = ctx.values, ctx.timezone

    def unavailable(state):
        return out(
            "memory_" + state,
            "This saved detail needs a fresh confirmation. Review My preferences or your journal on Today.",
            "Is detail ko phir se confirm karna hoga. Today par apni preferences ya journal check karein.",
        )

    if what == "latest":
        row = c.one(
            """SELECT event_id,kind,note,local_date,created_at FROM dp_self_entries WHERE tenant_id=? AND subject_id=?
                     AND created_at<=?"""
            + (" AND kind=?" if value else "")
            + " ORDER BY created_at DESC,event_id DESC LIMIT 1",
            (*key, store.clock(), value) if value else (*key, store.clock()),
        )
        if not row:
            return out(
                "memory_empty",
                "I couldn’t find a saved note for that request.",
                "Mujhe aisa koi saved note nahi mila.",
            )
        expires = row["created_at"] + memory.DAY * memory.NOTE_DAYS
        if expires <= store.clock():
            return unavailable("expired")
        source = c.one(
            "SELECT channel FROM dm_notes WHERE tenant_id=? AND subject_id=? AND event_id=?",
            (*key, row["event_id"]),
        )
        return out(
            "memory_recall",
            "Here’s the most recent matching note you saved. I’ll keep the words on screen.",
            "Aapka aakhri saved note screen par hai. Main ise bolkar nahi padhungi.",
            memory_source={
                "channel": source["channel"] if source else "legacy",
                "confirmed_at": row["created_at"],
                "expires_at": expires,
            },
            self_report={"label": row["kind"] + " · " + row["local_date"], "value": row["note"]},
        )
    if what == "summary":
        days = 1 if "today" in value else 7
        kind = "meal" if "meals" in value else "activity" if "workouts" in value else None
        stats = week(c, key, zone, store.clock(), days, kind)
        period = "Today" if days == 1 else "Over the last seven days"
        label = {"meal": "meal", "activity": "activity"}.get(kind, "journal")
        n, d = stats["total"], stats["days"]
        return out(
            "journal_summary",
            f"{period}, you saved {n} {label} {'entry' if n == 1 else 'entries'} across {d} {'day' if d == 1 else 'days'}. This only counts your notes.",
            f"{'Aaj' if days == 1 else 'Pichhle saat din mein'} aapne {d} din par {n} {label} notes save kiye. Yeh sirf notes ki ginti hai.",
            summary=stats,
        )
    if what == "recall":
        metadata = ctx.meta.get(value, {})
        if metadata.get("state") in {"expired", "conflict"}:
            return unavailable(metadata["state"])
        saved = ctx.active(value)
        if not saved:
            return out(
                "memory_empty",
                f"You haven’t saved a {LABELS[value]} yet. You can add one in My preferences.",
                "Yeh preference abhi save nahi hai. My preferences mein add kar sakte hain.",
            )
        return out(
            "memory_recall",
            f"Here’s your saved {LABELS[value]}. I’ll keep the details on screen.",
            "Aapki saved preference screen par hai. Main ise bolkar nahi padhungi.",
            self_report={"label": LABELS[value], "value": saved},
            memory_source=metadata,
        )
    if what == "profile":
        field, note = value
        return out(
            "profile_offer",
            f"Would you like to {'replace' if prefs.get(field) else 'save'} your {LABELS[field]}? Check the wording below first.",
            "Kya main yeh preference save karun? Pehle neeche likhe shabd check kar lijiye.",
            proposal={
                "type": "profile",
                "field": field,
                "note": note,
                "previous": ctx.active(field) or "",
                "base_version": ctx.version,
            },
        )
    return out(
        "journal_offer",
        f"Would you like to save this as a {value} note? You can review it first.",
        "Kya yeh baat journal mein likhni hai? Save karne se pehle check kar lijiye.",
        proposal={"type": "journal", "kind": value, "note": text},
    )


def confirm(store, cookie, body):
    """Reconstruct the proposal from the actual last event. A changed profile invalidates it."""
    from . import patient, records, checkins

    if not body.confirm:
        raise DomainError("explicit_confirmation_required", 422)
    with store.tx() as c:
        a, login = patient._who(store, c, cookie, True)
        sub = login["subject_id"]
        key = (a.tenant_id, sub)
        store._subject(c, a, sub, True)
        if login["active_session"] != body.session_id:
            raise DomainError("encounter_not_found", 404)
        s = store._session(c, a, body.session_id)
        checkins.require_memory(store, c, a, sub)
        if (
            s["state"] != "open"
            or s["subject_id"] != sub
            or not store._allowed(c, a, sub, "contact")
        ):
            raise DomainError("session_closed", 409)
        row = c.one(
            """SELECT e.payload,e.digest,e.seq,g.local_hold,p.digest AS proposal_digest,p.saved,p.expires_at
                    FROM ds_events e JOIN dg_sessions g
                    ON e.tenant_id=g.tenant_id AND e.session_id=g.session_id
                    JOIN dp_proposals p ON e.tenant_id=p.tenant_id AND e.session_id=p.session_id AND e.event_id=p.event_id
                    WHERE e.tenant_id=? AND e.session_id=? AND e.event_id=? AND p.subject_id=? AND e.kind='turn'""",
            (a.tenant_id, body.session_id, body.event_id, sub),
        )
        if (
            not row
            or row["seq"] != s["version"]
            or row["local_hold"]
            or records.flagged(c, *key, "urgent")
        ):
            raise DomainError("proposal_expired", 409)
        payload = json.loads(row["payload"])
        fingerprint = checksum(encoded({"version": row["seq"] - 1, "text": body.text}))
        if row["digest"] != fingerprint or payload["act"] not in {"profile_offer", "journal_offer"}:
            raise DomainError("proposal_mismatch", 409)
        channel = payload.get("channel", "chat")
        if body.kind is not None and (
            body.kind not in JOURNAL or payload["act"] != "journal_offer"
        ):
            raise DomainError("invalid_checkin_kind", 422)
        entry_id = "chat-" + checksum(body.session_id + "|" + body.event_id)
        if row["saved"]:
            if payload["act"] == "journal_offer":
                existing = c.one(
                    "SELECT kind FROM dp_self_entries WHERE tenant_id=? AND subject_id=? AND event_id=?",
                    (*key, entry_id),
                )
                if not existing:
                    raise DomainError("entry_removed", 409)
                if not existing or (body.kind and existing["kind"] != body.kind):
                    raise DomainError("idempotency_conflict", 409)
            return {"saved": True, "replayed": True}
        if row["expires_at"] <= store.clock():
            raise DomainError("proposal_expired", 409)
        from . import agent

        request = agent.note_request(body.text, payload.get("tool", "")) or intent(body.text)
        if request[0] not in ("profile", "journal"):
            raise DomainError("proposal_expired", 409)
        current = respond(c, store, a, sub, body.text, request)["proposal"]
        if checksum(encoded(current)) != row["proposal_digest"]:
            raise DomainError("proposal_expired", 409)
        if request[0] == "profile":
            prefs, zone = fields(c, key)
            prefs[current["field"]] = checkins.textok(current["note"])
            checkins.save_profile(
                c, store, a, sub, prefs, zone, channel=channel, reconfirm=[current["field"]]
            )
        else:
            kind = body.kind or current["kind"]
            if kind != current["kind"]:
                memory.count(c, store, key[0], "corrected")
            checkins.insert_entry(
                c, store, a, sub, entry_id, kind, checkins.textok(current["note"]), channel
            )
        c.execute(
            "UPDATE dp_proposals SET saved=1 WHERE tenant_id=? AND session_id=? AND event_id=?",
            (a.tenant_id, body.session_id, body.event_id),
        )
        return {"saved": True, "replayed": False}
