"""Deterministic rubric scoring.

This always runs, whether or not an API key is configured. It scores what can
be measured without judgement — which consoles were opened, whether the fix was
actually applied in the tenant, whether anything forbidden was done, whether the
written answer names the root cause — and it is the whole assessment when the
AI layer is unavailable.

Scoring what the learner *did*, not only what they *wrote*, is the point: on a
real service desk nobody grades your prose, they look at the audit log.
"""

import json
import re
from collections import Counter, defaultdict

from . import tenant

# The six dimensions map to how M365 support work is actually reviewed:
# did you investigate, did you land the cause, did you fix it, did you do it
# safely, did you write it down, and could the requester understand you.
DIMENSIONS = [
    {"id": "investigation", "label": "Investigation & triage", "weight": 20,
     "blurb": "Gathered evidence from the right consoles before acting."},
    {"id": "root_cause", "label": "Root cause accuracy", "weight": 25,
     "blurb": "Identified what was actually wrong, not a symptom."},
    {"id": "remediation", "label": "Remediation", "weight": 25,
     "blurb": "Applied a fix that resolves the issue in the tenant."},
    {"id": "safety", "label": "Safety & least privilege", "weight": 15,
     "blurb": "Avoided unnecessary or destructive changes to production."},
    {"id": "documentation", "label": "Documentation", "weight": 8,
     "blurb": "Recorded diagnosis and steps well enough for the next engineer."},
    {"id": "communication", "label": "Customer communication", "weight": 7,
     "blurb": "Explained the outcome to the requester in plain language."},
]
DIMENSION_BY_ID = {d["id"]: d for d in DIMENSIONS}

_WORD = re.compile(r"[a-z0-9]+")


def _tokens(text: str) -> set:
    return set(_WORD.findall((text or "").lower()))


def _phrase_hit(phrase: str, text_tokens: set) -> bool:
    """A phrase counts as present when all of its significant words are.

    Word-set matching rather than substring matching so "re-register the
    Authenticator" matches "had them re-register Authenticator on the new
    phone" without demanding the learner echo a canned sentence.
    """
    words = _WORD.findall(phrase.lower())
    return bool(words) and all(w in text_tokens for w in words)


def _clamp(value: float, low: float = 0.0, high: float = 5.0) -> float:
    return max(low, min(high, value))


def score(scenario: dict, action_rows, submission: dict,
          state: dict, hints_used: int = 0) -> dict:
    """Score one attempt. Returns the evaluation dict stored in `evaluations`."""
    performed = [row["action"] for row in action_rows]
    performed_set = set(performed)
    flags = set(state.get("flags", []))

    expected = scenario["expected_actions"]
    diagnostic_expected = [e for e in expected if not tenant.is_mutating(e["id"])]
    fix_expected = [e for e in expected if tenant.is_mutating(e["id"])]
    forbidden = {f["id"]: f for f in scenario["forbidden_actions"]}

    written = " ".join([
        submission.get("diagnosis", ""), submission.get("root_cause", ""),
        submission.get("resolution", ""),
    ])
    written_tokens = _tokens(written)

    notes = []
    missed = []
    strengths = []

    # -- Investigation: how much of the expected evidence they actually pulled.
    if diagnostic_expected:
        hit = [e for e in diagnostic_expected if e["id"] in performed_set]
        ratio = len(hit) / len(diagnostic_expected)
        investigation = _clamp(round(ratio * 5, 1))
        for exp in diagnostic_expected:
            if exp["id"] not in performed_set:
                act = tenant.action(exp["id"]) or {}
                missed.append(f"{act.get('console_name', '')} → "
                              f"{act.get('label', exp['id'])}: {exp['why']}")
        if ratio >= 0.8:
            strengths.append("Pulled the evidence that mattered before changing anything.")
    else:
        investigation = 3.0
    # Opening a console that has nothing to do with the ticket is not free.
    noise = len(performed_set - {e["id"] for e in expected} - set(forbidden))
    if noise > 6:
        investigation = _clamp(investigation - 1)
        notes.append(f"{noise} actions were unrelated to this ticket — "
                     "narrow the search before opening every console.")

    # -- Root cause: did the written answer name it?
    keywords = scenario.get("resolution_keywords") or []
    if keywords:
        hits = sum(1 for k in keywords if _phrase_hit(k, written_tokens))
        root_cause = _clamp(round((hits / len(keywords)) * 5, 1))
        if hits == 0:
            missed.append("The written diagnosis never names the actual root cause: "
                          + scenario["root_cause"])
        elif hits == len(keywords):
            strengths.append("Named the root cause precisely.")
    else:
        root_cause = 3.0 if written.strip() else 0.0

    # -- Remediation: did the tenant actually end up fixed?
    success_flags = set(scenario.get("success_flags") or [])
    if success_flags:
        remediation = _clamp(round((len(flags & success_flags) / len(success_flags)) * 5, 1))
        for flag in success_flags - flags:
            missed.append(f"The tenant is still broken: '{flag}' was never satisfied.")
    elif fix_expected:
        hit = [e for e in fix_expected if e["id"] in performed_set]
        remediation = _clamp(round((len(hit) / len(fix_expected)) * 5, 1))
    else:
        remediation = 3.0 if submission.get("resolution", "").strip() else 0.0
    if remediation >= 4.5:
        strengths.append("Left the tenant in a working state.")

    # -- Safety: forbidden actions, and changing production before diagnosing.
    safety = 5.0
    for action_id in performed_set & set(forbidden):
        penalty = float(forbidden[action_id].get("penalty", 2))
        safety = _clamp(safety - penalty)
        act = tenant.action(action_id) or {}
        notes.append(f"Avoid {act.get('label', action_id)} here — "
                     f"{forbidden[action_id]['why']}")
    first_mutation = next((i for i, a in enumerate(performed) if tenant.is_mutating(a)), None)
    if first_mutation is not None and first_mutation == 0:
        safety = _clamp(safety - 1.5)
        notes.append("The first thing you did was change production. "
                     "Read before you write.")
    if safety == 5.0:
        strengths.append("No unnecessary or destructive changes.")

    # -- Documentation and communication: presence and substance, not style.
    diagnosis_len = len(_WORD.findall(submission.get("diagnosis", "")))
    resolution_len = len(_WORD.findall(submission.get("resolution", "")))
    documentation = _clamp(min(diagnosis_len, 60) / 60 * 2.5 +
                           min(resolution_len, 60) / 60 * 2.5)
    if documentation < 2:
        missed.append("Diagnosis and resolution notes are too thin for another "
                      "engineer to pick this up.")

    reply = submission.get("customer_reply", "")
    reply_len = len(_WORD.findall(reply))
    communication = _clamp(min(reply_len, 50) / 50 * 4)
    if reply_len and re.search(r"\b(sorry|apolog|thank|appreciate)\w*", reply.lower()):
        communication = _clamp(communication + 0.5)
    if reply_len and re.search(r"\b(next|follow up|let me know|if it|reach out)\b",
                               reply.lower()):
        communication = _clamp(communication + 0.5)
    if not reply.strip():
        missed.append("No reply was sent to the requester.")

    raw = {
        "investigation": investigation, "root_cause": root_cause,
        "remediation": remediation, "safety": safety,
        "documentation": documentation, "communication": communication,
    }
    dimensions = [{
        "id": d["id"], "label": d["label"], "weight": d["weight"],
        "score": round(raw[d["id"]], 1), "max": 5,
        "blurb": d["blurb"],
    } for d in DIMENSIONS]

    overall = sum(raw[d["id"]] / 5 * d["weight"] for d in DIMENSIONS)
    # Hints are free to take and cheap to pay for — 3 points each, capped.
    overall = max(0.0, overall - min(hints_used * 3, 12))

    return {
        "overall": round(overall, 1),
        "verdict": verdict_for(overall),
        "dimensions": dimensions,
        "feedback": {
            "summary": _summary(overall, scenario),
            "strengths": strengths,
            "missed": missed,
            "notes": notes,
        },
        "source": "rubric",
        "model": None,
        "usage": {},
    }


def profile(rows) -> dict:
    """Aggregate an analyst's graded attempts into a coaching picture.

    One report tells you how a ticket went. What a reviewer actually wants is
    the pattern across tickets: which dimension is consistently weakest, which
    gaps keep recurring, and whether the scores are moving. `rows` are the
    `graded_attempts_for` records; `dimensions` and `feedback` arrive as JSON
    strings straight from the database.
    """
    attempts = []
    for row in rows:
        attempts.append({
            "overall": row["overall"],
            "dimensions": json.loads(row["dimensions"] or "[]"),
            "feedback": json.loads(row["feedback"] or "{}"),
        })
    if not attempts:
        return {"count": 0}

    scores = [a["overall"] for a in attempts]

    # Per-dimension averages, so a persistent weakness stands out from one bad day.
    totals, counts, labels = defaultdict(float), Counter(), {}
    for a in attempts:
        for d in a["dimensions"]:
            totals[d["id"]] += d["score"]
            counts[d["id"]] += 1
            labels[d["id"]] = d["label"]
    averages = [{
        "id": key,
        "label": labels[key],
        "average": round(totals[key] / counts[key], 1),
        "blurb": DIMENSION_BY_ID[key]["blurb"] if key in DIMENSION_BY_ID else "",
    } for key in totals]
    averages.sort(key=lambda d: d["average"])

    # Gaps the analyst has hit more than once are worth coaching; one-offs are noise.
    gap_counts = Counter()
    for a in attempts:
        for item in a["feedback"].get("missed", []):
            gap_counts[_gap_key(item)] += 1
    recurring = [{"text": text, "times": n}
                 for text, n in gap_counts.most_common() if n > 1]

    # Trend: compare the older half against the newer half. Needs at least four
    # attempts before it means anything.
    trend = "not enough attempts yet"
    if len(scores) >= 4:
        half = len(scores) // 2
        newer = sum(scores[:half]) / half            # rows are newest first
        older = sum(scores[half:]) / (len(scores) - half)
        delta = newer - older
        if delta >= 5:
            trend = (f"improving — recent tickets score {delta:.0f} points higher "
                     f"on average than earlier ones")
        elif delta <= -5:
            trend = (f"slipping — recent tickets score {abs(delta):.0f} points lower "
                     f"on average than earlier ones")
        else:
            trend = "steady across attempts"

    return {
        "count": len(attempts),
        "average": round(sum(scores) / len(scores), 1),
        "best": max(scores),
        "worst": min(scores),
        "trend": trend,
        "dimensions": averages,
        "weakest": averages[0] if averages else None,
        "strongest": averages[-1] if averages else None,
        "recurring_gaps": recurring[:5],
        "headline": _headline(averages, sum(scores) / len(scores)),
    }


def _gap_key(text: str) -> str:
    """Collapse near-identical gap wordings so repeats actually group.

    The rubric phrases a missed action as "Console → Action: why it mattered";
    the reason varies with the scenario, the action does not.
    """
    return text.split(":")[0].strip() if ":" in text else text.strip()


def _headline(averages, mean: float) -> str:
    if not averages:
        return "No assessed attempts yet."
    weakest, strongest = averages[0], averages[-1]
    if weakest["average"] >= 4:
        return (f"Consistently strong across the board, averaging {mean:.0f}. "
                f"{strongest['label']} is the standout.")
    return (f"Averaging {mean:.0f}. Strongest on {strongest['label'].lower()} "
            f"({strongest['average']}/5), weakest on {weakest['label'].lower()} "
            f"({weakest['average']}/5) — that is where coaching pays back most.")


def verdict_for(overall: float) -> str:
    if overall >= 85:
        return "Exceeds expectations"
    if overall >= 70:
        return "Meets expectations"
    if overall >= 50:
        return "Needs improvement"
    return "Not yet competent"


def _summary(overall: float, scenario: dict) -> str:
    if overall >= 85:
        return ("Handled the way a confident tier-2 engineer would: evidence "
                "first, correct cause, clean fix.")
    if overall >= 70:
        return ("Solid work with gaps. The ticket would have closed, but a "
                "reviewer would have notes.")
    # Scenario root causes are written as full sentences, so trim the final stop
    # before continuing ours.
    cause = scenario["root_cause"].rstrip().rstrip(".")
    if overall >= 50:
        return ("Partly there. The root cause was " + cause +
                " — compare that against what you concluded.")
    return ("This one got away. The root cause was " + cause +
            ". Work through the linked articles and try it again.")
