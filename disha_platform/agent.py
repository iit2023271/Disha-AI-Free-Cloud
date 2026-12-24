"""Plan the next safe step. An inferred intent is never evidence or consent."""

from . import followups, helpdesk
from .semantic import Match

# The model may choose among capabilities. No SQL, personal data or side effects
# are exposed to it. Requests resolved after confirmation use the live subject.
READS = {
    "goal": ("your saved goal", "aapka saved goal", ("recall", "goal")),
    "routine": ("your routine", "aapka routine", ("recall", "routine")),
    "food": ("your food preference", "aapki food preference", ("recall", "food")),
    "week": (
        "the last seven days of journal activity",
        "pichhle saat din ki entries",
        ("summary", "week"),
    ),
    "latest": ("your last journal note", "aapka aakhri note", ("latest", None)),
    "price": ("your current membership price", "aapki membership ki keemat", None),
    "meal": ("today’s dinner in your plan", "aaj ka dinner plan", None),
}
ARTICLES = {article.key: article for article in helpdesk.ARTICLES}


def pending(previous):
    name = previous.removeprefix("confirm_agent_")
    return name if name != previous and name in READS else None


def note_request(text, tool):
    category, _, kind = tool.partition(":")
    if (
        category == "profile"
        and kind in followups.LABELS
        and not followups.BLOCK.search(text)
        and 5 <= len(text) <= 90
        and not any(ord(x) < 32 for x in text)
    ):
        # Preserve the complete owner wording. The model cannot supply the value.
        return ("profile", (kind, text.strip()))
    if (
        category == "note"
        and kind in followups.JOURNAL
        and not followups.BLOCK.search(text)
        and 5 <= len(text) <= 320
        and not any(ord(x) < 32 for x in text)
    ):
        return ("journal", kind)
    return None


def reply(c, store, a, sub, text, match, lang):
    if not isinstance(match, Match):
        return None
    kind, _, name = match.tool.partition(":")
    hi = lang == "hinglish"

    def say(act, en, hindi, **extra):
        return dict(
            act=act,
            text=hindi if hi else en,
            language=lang,
            evidence=[],
            external_action=False,
            **extra,
        )

    if kind == "read" and name in READS:
        en, hindi, _ = READS[name]
        return say(
            "confirm_agent_" + name,
            f"Should I check {en}?",
            f"Kya main {hindi} check karun?",
            confirm_lookup=True,
        )
    if kind == "help" and name in ARTICLES:
        return helpdesk.render(ARTICLES[name], hi)
    if kind == "support":
        if name in ("distress", "budget"):
            return followups.respond(c, store, a, sub, text, (name, None), hi)
        if name == "risk":
            return say(
                "clarify_urgent",
                "Is anyone in immediate danger? If so, call local emergency services now. I can’t place a call.",
                "Kya abhi koi khatre mein hai? Agar haan, turant local emergency service ko call karein. Main call nahi kar sakti.",
            )
        if name == "clinical":
            return say(
                "human_review",
                "I can’t make treatment decisions. Please ask your care team. Nothing has been sent.",
                "Ilaaj ke baare mein apni care team se poochhein. Maine kuch nahin bheja.",
            )
    request = note_request(text, match.tool)
    if request:
        return followups.respond(c, store, a, sub, text, request, hi)
    return None
