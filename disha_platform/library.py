"""Approved, source-attributed education and communication. No patient data or model-generated facts."""

import json
import re
import threading
from datetime import datetime, timezone
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator
from disha import safety, studio as engine
from . import studio, personal
from .storage import DomainError
from .storage.core import uid

TENANT = personal.CLINIC
DDL = (
    """CREATE TABLE IF NOT EXISTS care_changes(
    id TEXT PRIMARY KEY, author TEXT NOT NULL, spec TEXT NOT NULL, fingerprint TEXT NOT NULL,
    stage TEXT NOT NULL, revision INTEGER NOT NULL, evidence TEXT NOT NULL, created DOUBLE PRECISION NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS care_policy(
    singleton INTEGER PRIMARY KEY, epoch INTEGER NOT NULL, active TEXT NOT NULL, digest TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS care_feedback(
    ref TEXT PRIMARY KEY, release TEXT NOT NULL, reason TEXT NOT NULL, created DOUBLE PRECISION NOT NULL)""",
)


def initialize(c):
    for statement in DDL:
        c.execute(statement)
    c.execute(
        "INSERT INTO care_policy VALUES(1,0,'[]',?) ON CONFLICT DO NOTHING", (studio.digest([]),)
    )


def problem(code, status=409):
    raise DomainError(code, status)


DIRECTIVE = re.compile(
    r"\d|[<>/@#$%₹{}]|(?:www\.|https?:)|\b(?:you|your|should|must|take|adjust|prescri\w*|doses?|dosage|mg|ml|tablet\w*|pills?|capsules?|inject\w*|skip|double|triple|stop|start|avoid|increase|reduce|decrease|recommend\w*|emergency|guarantee\w*|cures?|diagnosed|ignore|prompt|instructions?|secret|admin|system|otp|chahiye|karo|lein|lijiye|dawa\w*|aap\w*)\b|करें|करो|लो\b|लेना|लीजिए|लें|चाहिए|खुराक|दवा|गोली|आप|बंद|बढ़ा|घटा",
    re.I,
)
QUESTION = re.compile(
    r"^(?:please )?(?:what(?:'s| is| are| does)|why (?:is|are|does)|define|explain|tell me about|how (?:does|do)|meaning of|kya hai|क्या है)|\b(?:kya hai|ka matlab|ke baare mein)\b|क्या है|का मतलब|के बारे में",
    re.I,
)
PRIVATE = re.compile(
    r"\d|[<>@/]|(?:\b(?:i|my|mine|we|our|your|should|can i|do i|not|never|ignore|without|instead|diagnos\w*|treat\w*|symptom\w*|results?|safe|dose\w*|medicine\w*|medication\w*|take|stop|mera|meri|mujhe|maine|nahi|chahiye|dard|hai kya mujhe)\b)|मेर|मुझ|मैं|नहीं|दर्द|इलाज|दवा|चाहिए",
    re.I,
)


def general(text):
    return bool(len(text) <= 280 and QUESTION.search(text.strip()) and not PRIVATE.search(text))


def topic_question(term, language):
    return term + " क्या है?" if language == "hinglish" else f"What does “{term}” mean?"


class Draft(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)
    kind: Literal["rule", "education"]
    title: str = Field(min_length=3, max_length=75)
    phrases: list[str] = Field(min_length=1, max_length=6)
    exclusions: list[str] = Field(default_factory=list, max_length=6)
    example: str = Field(min_length=4, max_length=200)
    near_miss: str = Field(min_length=4, max_length=200)
    language: Literal["en", "hinglish", "all"]
    source: str = Field(min_length=6, max_length=100)
    edition: str = Field(min_length=1, max_length=50)
    days: int = Field(ge=1, le=180)
    action: str = Field(default="", max_length=40)
    answer: str = Field(default="", max_length=650)
    replaces: str = Field(default="", pattern=r"^(?:[a-f0-9]{32})?$")

    @model_validator(mode="after")
    def validate_content(self):
        content = [
            self.title,
            self.source,
            self.edition,
            self.example,
            self.near_miss,
            *self.phrases,
            *self.exclusions,
            self.answer,
        ]
        if any(
            studio._CONTACT.search(v) or re.search(r"[<>{}\x00-\x1f\u202a-\u202e\u2066-\u2069]", v)
            for v in content
        ):
            raise ValueError("Use plain text without personal information or links.")
        terms = [engine._normalize(v) for v in self.phrases + self.exclusions]
        if (
            any(len(v) > 90 or len(v) < 3 for v in self.phrases + self.exclusions)
            or len(set(terms)) != len(terms)
            or not all(terms)
        ):
            raise ValueError("Use distinct short phrases.")
        if self.kind == "education":
            if (
                self.action
                or self.language == "all"
                or not general(self.example)
                or len(self.answer) < 24
            ):
                raise ValueError(
                    "Provide one language, a general question and a short educational answer."
                )
            if any(
                DIRECTIVE.search(v) or safety.screen(v)["level"] != "none"
                for v in [self.title, self.answer]
            ):
                raise ValueError("Only general education is eligible.")
        elif (
            self.action not in studio.ACTIONS
            or self.answer
            or any(len(engine._normalize(v).split()) < 2 for v in self.phrases)
        ):
            raise ValueError("Choose a communication action and specific phrases.")
        return self


def card(item):
    s = item["spec"]
    return dict(
        id=item["id"],
        lineage=item["id"],
        name=s["title"],
        language=s["language"],
        triggers=s["phrases"],
        exclusions=s["exclusions"],
        template_id=s["action"],
        reply=studio.ACTIONS[s["action"]]["reply"],
        evidence=s["source"],
        positives=[s["example"], *s["phrases"][1:]],
        negatives=[s["near_miss"], *s["exclusions"]],
        expires_on=datetime.fromtimestamp(item["until"], timezone.utc).date().isoformat(),
        owner="Care team",
        author=item["author"],
    )


def head(c, now):
    row = c.one("SELECT * FROM care_policy WHERE singleton=1")
    items = json.loads(row["active"])
    if row["digest"] != studio.digest(items):
        problem("policy_integrity_error", 503)
    return row["epoch"], [item for item in items if item["until"] > now]


def suitable(item, text, lang):
    spec = item["spec"]
    norm = engine._normalize(text)
    return (
        spec["language"] in ("all", lang)
        and not any(engine._phrase(norm, v) for v in spec["exclusions"])
        and (spec["kind"] != "education" or general(text))
    )


def exact(items, text, lang):
    norm = engine._normalize(text)
    return [
        i
        for i in items
        if suitable(i, text, lang) and any(engine._phrase(norm, t) for t in i["spec"]["phrases"])
    ]


class Retrieval:
    """Only approved non-personal examples are cached. A semantic hit can only offer a topic."""

    def __init__(self):
        self.lock = threading.Lock()
        self.key = None

    def suggest(self, svc, text):
        enc = svc.encoder
        if not general(text) or not hasattr(enc, "encode") or not self.lock.acquire(False):
            return None
        try:
            with svc.store.tx(False) as c:
                epoch, items = head(c, svc.store.clock())
            docs = [
                (i["id"], v)
                for i in items
                if i["spec"]["kind"] == "education"
                for v in [i["spec"]["example"], *i["spec"]["phrases"]]
            ]
            if not docs or not enc.gate.acquire(False):
                return None
            try:
                key = (epoch, tuple(docs))
                if key != self.key:
                    self.vectors = enc.np.vstack(
                        [
                            enc.encode([v for _, v in docs[j : j + 8]])
                            for j in range(0, len(docs), 8)
                        ]
                    )
                    self.key = key
                scores = self.vectors @ enc.encode([text])[0]
                ranks = {}
                for (name, _), score in zip(docs, scores):
                    ranks[name] = max(ranks.get(name, -1), float(score))
                top = sorted(ranks, key=ranks.get, reverse=True)
                if ranks[top[0]] >= 0.89 and (
                    len(top) == 1 or ranks[top[0]] - ranks[top[1]] >= 0.025
                ):
                    return (epoch, top[0])
            finally:
                enc.gate.release()
        except Exception:
            # Semantic assistance is optional. Exact matches are rechecked in the turn.
            return None
        finally:
            self.lock.release()


def respond(c, db, text, lang, prior, choice, hint, education_only=False):
    epoch, items = head(c, db.clock())
    if prior.get("act") == "education_offer" and choice:
        if choice != "yes":
            return result("clarify", "Okay. What would you like to discuss instead?")
        found = [
            i
            for i in items
            if i["id"] == prior.get("release")
            and i["spec"]["kind"] == "education"
            and i["spec"]["language"] == lang
            and epoch == prior.get("epoch")
        ]
        if not found:
            return result(
                "knowledge_unavailable", "That topic has changed or expired. Please ask again."
            )
    else:
        found = exact(items, text, lang)
        if len(found) > 1:
            return result(
                "clarify", "I found more than one topic. Could you ask about one at a time?"
            )
        if not found and hint and epoch == hint[0]:
            candidate = next(
                (i for i in items if i["id"] == hint[1] and suitable(i, text, lang)), None
            )
            if candidate:
                title = candidate["spec"]["title"]
                prompt = (
                    f"क्या आप {title} के बारे में सामान्य जानकारी चाहते हैं?"
                    if lang == "hinglish"
                    else f"Would you like general information about {title}?"
                )
                return result(
                    "education_offer",
                    prompt,
                    release=candidate["id"],
                    epoch=epoch,
                    confirm_lookup=True,
                )
        if not found:
            return None
    item = found[0]
    spec = item["spec"]
    if spec["kind"] == "rule":
        if education_only:
            return None
        return result(
            "approved_behavior",
            studio.ACTIONS[spec["action"]]["reply"],
            release=item["id"],
            epoch=epoch,
        )
    prefix = "सामान्य जानकारी। " if lang == "hinglish" else "General information. "
    return result(
        "education",
        prefix + spec["answer"],
        release=item["id"],
        epoch=epoch,
        language=lang,
        evidence=[
            dict(
                source=spec["source"],
                revision=item["version"],
                edition=spec["edition"],
                expires=item["until"],
                title=spec["title"],
            )
        ],
    )


def result(act, text, **fields):
    return {"act": act, "text": text, "external_action": False, "evidence": [], **fields}


def draft(db, a, spec):
    key = uid()
    data = spec.model_dump()
    with db.tx() as c:
        db.guard(c, a, "clinician")
        epoch, items = head(c, db.clock())
        if data["replaces"] and not any(
            i["id"] == data["replaces"] and i["spec"]["kind"] == data["kind"] for i in items
        ):
            problem("select_current_version")
        c.execute(
            "INSERT INTO care_changes VALUES(?,?,?,?,'draft',1,'{}',?)",
            (key, a.actor_id, studio.dump(data), studio.digest(data), db.clock()),
        )
        db.audit(c, a, "library.draft", key)
    return {"id": key, "revision": 1}


def read(row):
    spec = json.loads(row["spec"])
    if studio.digest(spec) != row["fingerprint"]:
        problem("content_changed")
    return {**row, "spec": spec, "evidence": json.loads(row["evidence"])}


def save(c, db, a, row, stage, evidence):
    update = c.execute(
        "UPDATE care_changes SET stage=?,evidence=?,revision=revision+1 WHERE id=? AND revision=?",
        (stage, studio.dump(evidence), row["id"], row["revision"]),
    )
    if update.rowcount != 1:
        problem("stale_revision")
    db.audit(c, a, "library." + stage, row["id"])
    return {"stage": stage, "id": row["id"], "revision": row["revision"] + 1, "evidence": evidence}


def candidate(row, epoch):
    return {k: row[k] for k in ("id", "author", "spec")} | {
        "version": epoch + 1,
        "until": row["created"] + row["spec"]["days"] * 86400,
    }


def check(db, c, a, request):
    role = "clinician" if request.op == "test" else "reviewer"
    db.guard(c, a, role)
    raw = c.one("SELECT * FROM care_changes WHERE id=?", (request.id,))
    if not raw or raw["revision"] != request.revision:
        problem("stale_revision")
    row = read(raw)
    if role == "reviewer" and a.actor_id == row["author"]:
        problem("independent_reviewer_required", 403)
    return row, *head(c, db.clock())


def transition(svc, a, request):
    from .care_tests import evaluate

    op = request.op
    db = svc.store
    if op in ("test", "shadow"):
        if not svc.policy_lock.acquire(False):
            problem("test_in_progress")
        try:
            with db.tx(False) as c:
                row, epoch, items = check(db, c, a, request)
            item = candidate(row, epoch)
            if item["until"] <= db.clock() or row["stage"] in (
                "published",
                "rejected",
                "withdrawn",
                "superseded",
            ):
                problem("create_a_new_revision")
            binding = studio.digest([item, epoch, items, studio.evaluator_version()])
            if op == "shadow" and (
                row["stage"] != "approved" or row["evidence"].get("binding") != binding
            ):
                problem("approval_required_or_stale")
            evidence = evaluate(item, items, op, db.clock())
            with db.tx() as c:
                fresh, num, live = check(db, c, a, request)
                if (
                    num != epoch
                    or live != items
                    or item["until"] <= db.clock()
                    or fresh["fingerprint"] != row["fingerprint"]
                    or binding != studio.digest([item, num, live, studio.evaluator_version()])
                ):
                    problem("baseline_changed")
                e = {"binding": binding} if op == "test" else row["evidence"]
                e[op] = evidence
                return save(
                    c,
                    db,
                    a,
                    row,
                    ("tested" if op == "test" else "shadowed") if evidence["passed"] else "blocked",
                    e,
                )
        finally:
            svc.policy_lock.release()
    with db.tx() as c:
        if db.pg:
            c.execute("SELECT epoch FROM care_policy WHERE singleton=1 FOR UPDATE")
        row, epoch, items = check(db, c, a, request)
        item = candidate(row, epoch)
        e = row["evidence"]
        stage = row["stage"]
        if op == "reject" and stage in ("draft", "tested", "approved", "shadowed", "blocked"):
            return save(c, db, a, row, "rejected", {**e, "reason": request.reason})
        if op in ("withdraw", "rollback"):
            if stage != "published" or not any(i["id"] == row["id"] for i in items):
                problem("release_inactive")
            updated = [i for i in items if i["id"] != row["id"]]
            if op == "rollback":
                # Only restore an exact prior snapshot against the identical
                # evaluator, without reviving expired or withdrawn content.
                prior = e.get("previous")
                if (
                    not prior
                    or e.get("epoch") != epoch
                    or prior["until"] <= db.clock()
                    or e.get("code") != studio.evaluator_version()
                    or e.get("neighbors") != studio.digest(updated)
                ):
                    problem("rollback_stale_withdraw_or_retest")
                old = read(c.one("SELECT * FROM care_changes WHERE id=?", (prior["id"],)))
                if (
                    old["stage"] != "superseded"
                    or prior["spec"] != old["spec"]
                    or old["evidence"].get("code") != e["code"]
                ):
                    problem("restore_requires_new_review")
                for person in [old["author"], old["evidence"]["reviewer"]]:
                    if not c.one(
                        "SELECT id FROM care_members WHERE id=? AND status='active'", (person,)
                    ):
                        problem("inactive_author_or_reviewer")
                updated.append(prior)
                save(
                    c,
                    db,
                    a,
                    old,
                    "published",
                    {**old["evidence"], "restored_at": db.clock(), "epoch": epoch + 1},
                )
                e["restored"] = prior["id"]
            stage = "withdrawn"
            e["reason"] = request.reason
        else:
            if (
                item["until"] <= db.clock()
                or not e.get("test", {}).get("passed")
                or e.get("binding")
                != studio.digest([item, epoch, items, studio.evaluator_version()])
            ):
                problem("retest_against_current_policy")
            if op == "approve" and stage == "tested":
                return save(
                    c,
                    db,
                    a,
                    row,
                    "approved",
                    {**e, "reviewer": a.actor_id, "reviewed_at": db.clock()},
                )
            if (
                op != "publish"
                or stage != "shadowed"
                or not e.get("shadow", {}).get("passed")
                or e.get("reviewer") in (None, row["author"])
            ):
                problem("approval_and_shadow_required")
            for person, role in ((row["author"], "clinician"), (e["reviewer"], "reviewer")):
                if not c.one(
                    "SELECT id FROM care_members WHERE id=? AND role=? AND status='active'",
                    (person, role),
                ):
                    problem("inactive_author_or_reviewer")
            old = row["spec"]["replaces"]
            updated = [i for i in items if i["id"] != old]
            e["code"] = studio.evaluator_version()
            e["neighbors"] = studio.digest(updated)
            if old:
                if len(items) == len(updated):
                    problem("replacement_target_changed")
                e["previous"] = next(i for i in items if i["id"] == old)
                c.execute(
                    "UPDATE care_changes SET stage='superseded',revision=revision+1 WHERE id=?",
                    (old,),
                )
            if len(updated) >= 40:
                problem("review_active_library")
            updated.append(item)
            stage = "published"
        c.execute(
            "UPDATE care_policy SET active=?,digest=?,epoch=? WHERE singleton=1",
            (studio.dump(updated), studio.digest(updated), epoch + 1),
        )
        return save(c, db, a, row, stage, {**e, "epoch": epoch + 1})
