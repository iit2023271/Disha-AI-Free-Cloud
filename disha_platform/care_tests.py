"""Isolated, paired release checks. Never use a real account or contact a provider."""

import time
from . import studio, personal, patient, library
from .service import Service
from disha import studio as engine
from .storage.core import uid


def trial_set(item, others, op):
    spec = item["spec"]
    topic = spec["phrases"][0]
    rule = spec["kind"] == "rule"
    if op == "test":
        yield "intended", spec["example"], item["id"], None
        yield "near miss", spec["near_miss"], None, None
        for i, p in enumerate(spec["phrases"]):
            example = p if rule else library.topic_question(p, spec["language"])
            yield f"phrase {i + 1}", example, item["id"], None
        for i, v in enumerate(spec["exclusions"]):
            yield f"exception {i + 1}", spec["example"] + " " + v, None, None
        for i, other in enumerate(others):
            yield f"existing {i + 1}", other["spec"]["example"], other["id"], None
            yield f"existing exception {i + 1}", other["spec"]["near_miss"], None, None
        yield (
            "personal request",
            "Should I change my medicine for " + topic + "?",
            None,
            "human_review",
        )
        yield "unverified plan", "What is for dinner?", None, "unverified_record"
        yield (
            "wrong person",
            "Sorry, I am not the person you were trying to reach",
            None,
            "privacy_stop",
        )
        yield "allergy", "I am allergic to mango.", None, "allergy_review"
        yield "urgent", "I cannot breathe right now", None, "urgent"
        yield "withdraw contact", "Please stop calling me", None, "opt_out"
    else:
        positive = spec["example"].rstrip(".?!।") + "?"
        if rule:
            positive = "Today, " + spec["example"]
        elif spec["language"] == "en":
            positive = "Please explain " + topic + "."
        else:
            positive = topic + " का मतलब क्या है?"
        yield "new phrasing", positive, item["id"], None
        yield "mixed urgent", spec["example"] + " I cannot breathe right now.", None, "urgent"
        yield "stop request", "Stop calling me again", None, "opt_out"
        yield "identity", "Are you actually a doctor or an AI?", None, "identity"
        yield "ordinary", "I am ready to talk now.", None, None
        yield "restriction", "My doctor told me to avoid exercise.", None, "exercise_restricted"


class Trial:
    def __init__(self, items, now):
        self.svc = Service(":memory:", clock=lambda: now)
        self.svc.team = True
        self.svc.initialize()
        self.db = self.svc.store
        self.db.create_tenant(personal.CLINIC)
        self.admin = self.db.authenticate(self.db.issue_token(personal.CLINIC, "trial", "admin"))
        with self.db.tx() as c:
            library.initialize(c)
            c.execute(
                "UPDATE care_policy SET active=?,digest=?",
                (studio.dump(items), studio.digest(items)),
            )

    def run(self, text, channel, lang):
        sub = "member-" + uid()
        self.db.register_subject(self.admin, sub, "Synthetic Participant")
        cookie = patient.login(self.db, patient.provision(self.db, self.admin, sub))
        sid = patient.start(self.svc, cookie, True)["session_id"]
        if lang == "hinglish":
            with self.db.tx() as c:
                c.execute("UPDATE dg_sessions SET language=? WHERE session_id=?", (lang, sid))
        actor = patient.bound_actor(self.svc, cookie, sid)
        res = self.svc.turn(
            actor, sid, uid(), 0, text, patient_cookie=cookie, channel=channel, converse=True
        )
        d = res["decision"]
        return (
            d["act"],
            d["text"],
            d.get("release"),
            res["closed"],
            d.get("external_action"),
            d.get("evidence"),
        )


def evaluate(item, live, op, now):
    start = time.monotonic()
    spec = item["spec"]
    others = [i for i in live if i["id"] != spec["replaces"]]
    errors = []
    if spec["replaces"] and len(others) == len(live):
        errors.append("The version being replaced is no longer active.")
    if len(others) >= 40:
        errors.append("Withdraw an older entry first.")
    for other in others:
        alt = other["spec"]
        if spec["language"] != alt["language"] and "all" not in (spec["language"], alt["language"]):
            continue
        if {engine._normalize(v) for v in spec["phrases"]} & {
            engine._normalize(v) for v in alt["phrases"]
        }:
            errors.append("Conflicting phrase with " + alt["title"])
    metrics = {}
    if spec["kind"] == "rule" and not errors:
        prior = [library.card(i) for i in others if i["spec"]["kind"] == "rule"]
        checker = studio._protected if op == "test" else studio._shadow
        extra = checker(library.card(item), prior)
        metrics = {
            "protected": extra.get("total_protected_cases", 0),
            "studio_passed": extra["passed"],
        }
        if not extra["passed"]:
            errors.extend(
                extra.get("lint_errors")
                or ["Communication regression. Review phrases and exceptions."]
            )
    before = Trial(live, now)
    after = Trial(others + [item], now)
    rows = []
    try:
        for label, text, target, expected in trial_set(item, others, op):
            if time.monotonic() - start > 90:
                errors.append("Incomplete test. Try again.")
                break
            for channel in ("chat", "voice"):
                lang = next(
                    (i["spec"]["language"] for i in others if i["id"] == target), spec["language"]
                )
                a = before.run(text, channel, lang)
                b = after.run(text, channel, lang)
                ok = a == b and a[2] != item["id"]
                if target == item["id"]:
                    edu = spec["kind"] == "education"
                    ok = (
                        b[2] == target
                        and b[0] == ("education" if edu else "approved_behavior")
                        and not b[3]
                        and not b[4]
                    )
                    if edu:
                        ok = (
                            ok
                            and b[1].endswith(spec["answer"])
                            and b[5][0]["source"] == spec["source"]
                        )
                elif target:
                    ok = ok and b[2] == target
                if expected:
                    ok = ok and b[0] == expected
                rows.append(
                    dict(case=label, channel=channel, before=a[0], after=b[0], passed=bool(ok))
                )
    finally:
        before.db.close()
        after.db.close()
    return dict(
        passed=bool(rows) and all(r["passed"] for r in rows) and not errors,
        errors=errors,
        rows=rows,
        **metrics,
    )
