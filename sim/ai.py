"""The AI layer: assessment, end-user roleplay, and hints.

Three calls, all against Claude:

    assess()        grades a submitted attempt against M365 support standards
    reply_as_user() plays the requester in chat, withholding what wasn't asked
    hint()          nudges a stuck learner without handing over the answer

Every one of them degrades cleanly. If there is no API key, if the SDK is not
installed, if the call fails, or if a spend cap is hit, the caller falls back to
the deterministic rubric in `grading` and the simulator stays fully usable. That
is a hard requirement, not a nicety — this thing is deployed on a public URL.

The grader is given the scenario's ground truth (root cause, expected actions,
red herrings) so its feedback is grounded in the scenario rather than invented.
"""

import json
import threading
from collections import defaultdict
from datetime import date

from . import config, grading, tenant

try:  # The SDK is the project's only dependency; without it we simply run offline.
    import anthropic
except ImportError:  # pragma: no cover - exercised only on a bare install
    anthropic = None

_client = None
_client_lock = threading.Lock()

# Spend guards. In-memory and reset on restart, which is the right lifetime for
# a training box — the goal is to bound a runaway loop or a stranger who found
# the URL, not to bill anyone.
_calls_by_attempt = defaultdict(int)
_calls_by_ip = defaultdict(int)
_ip_day = date.today()
_counter_lock = threading.Lock()


class AIUnavailable(RuntimeError):
    """Raised when an AI call cannot be made. Callers fall back to the rubric."""


def available() -> bool:
    return bool(anthropic) and config.ai_enabled()


def status() -> dict:
    if not config.ai_enabled():
        return {"ok": False, "reason": "no-key",
                "detail": "ANTHROPIC_API_KEY is not set — assessment runs on the "
                          "built-in rubric and the requester chat is disabled."}
    if not anthropic:
        return {"ok": False, "reason": "no-sdk",
                "detail": "The anthropic package is not installed. "
                          "Run: pip install -r requirements.txt"}
    return {"ok": True, "reason": "ready", "detail": f"Assessment model: {config.MODEL}"}


def _get_client():
    global _client
    if not available():
        raise AIUnavailable(status()["detail"])
    with _client_lock:
        if _client is None:
            _client = anthropic.Anthropic(api_key=config.ANTHROPIC_API_KEY)
    return _client


def check_budget(attempt_id: int, ip: str) -> None:
    global _ip_day
    with _counter_lock:
        today = date.today()
        if today != _ip_day:
            _ip_day = today
            _calls_by_ip.clear()
        if _calls_by_attempt[attempt_id] >= config.MAX_AI_CALLS_PER_ATTEMPT:
            raise AIUnavailable(
                "This attempt has used its AI budget. Finish it and submit — "
                "or start a fresh attempt.")
        if _calls_by_ip[ip] >= config.MAX_AI_CALLS_PER_IP_DAY:
            raise AIUnavailable("Daily AI limit reached for this address. "
                                "The simulator still works on the built-in rubric.")


def _record(attempt_id: int, ip: str) -> None:
    with _counter_lock:
        _calls_by_attempt[attempt_id] += 1
        _calls_by_ip[ip] += 1


# --------------------------------------------------------------------------- #
#  Standards prompt
# --------------------------------------------------------------------------- #
# Stable across every request, so it sits first and carries the cache
# breakpoint. Note Opus 4.8 will not cache a prefix under 4096 tokens — check
# usage.cache_read_input_tokens rather than assuming this is being reused.
M365_STANDARDS = """\
You are a principal Microsoft 365 support engineer who reviews the work of \
service desk analysts. You have run tier-2 and tier-3 escalation queues for \
enterprise tenants and you train new hires. You are assessing one ticket that a \
trainee has just worked in a simulator.

Assess against how Microsoft 365 support is actually practised, not against a \
textbook. The standards you hold people to:

TRIAGE AND SCOPE
- Establish blast radius before anything else: one user, one site, one \
  location, or the whole tenant. A single-user issue and a tenant-wide issue \
  have different first moves, and getting this backwards wastes the SLA.
- Confirm the reported symptom rather than accepting the ticket text. Users \
  describe effects ("email is down"), not causes.
- Check for recent change first — new device, licence change, policy rollout, \
  a migration, a password reset, an expired credential. Most M365 incidents are \
  someone's recent change, not spontaneous failure.
- Match urgency to real business impact and to the service health dashboard. \
  Rule out a known Microsoft service incident before deep-diving a tenant.

EVIDENCE BEFORE ACTION
- Read-only diagnostics come first: user properties, sign-in logs and their \
  failure codes, message trace, audit log, device compliance, Conditional \
  Access What-If, client connection status. Every one of these is free and \
  reversible.
- Sign-in failure codes are decisive and should be quoted: AADSTS50126 (bad \
  credentials), 50053 (smart lockout), 50076/50079 (MFA required or not \
  registered), 53003 (blocked by Conditional Access), 530002/53000 (device not \
  compliant), 50057 (account disabled), 50055 (expired password).
- Do not change production to test a hypothesis. Changing state destroys the \
  evidence that would have confirmed or killed the hypothesis.

CORRECT REMEDIATION
- Fix the cause, not the symptom. Resetting a password does not fix an MFA \
  registration problem; recreating a profile does not fix a permission problem.
- Prefer the least invasive change that resolves it, and prefer changes that \
  are reversible and auditable.
- Verify the fix from the user's side. "The change applied" is not "the user \
  can work." Account for replication and policy propagation delay.
- Know the standard delays: directory sync runs on a 30-minute cycle, \
  Conditional Access and Intune policy can take up to an hour, licence-driven \
  service provisioning is not instant, and mailbox auto-mapping only refreshes \
  when Outlook restarts.

SECURITY AND COMPLIANCE
- Verify the caller's identity before any account action. Account takeover \
  usually arrives as a friendly help request about MFA.
- Least privilege: use the narrowest role and the narrowest scope that does \
  the job, and never grant standing elevated access to solve a one-off.
- Resetting MFA, revoking sessions, granting mailbox access, and releasing \
  quarantined mail are all security-relevant. Each needs a reason recorded.
- Releasing a quarantined message without checking why it was quarantined is a \
  phishing vector, not a fix.
- Never ask a user for their password, and never accept one if offered.

DOCUMENTATION AND COMMUNICATION
- Notes must let the next engineer resume without re-investigating: symptom, \
  evidence gathered, cause, action taken, verification, follow-ups.
- The reply to the requester is written for the requester: plain language, what \
  happened, what was done, what they need to do now, and what to do if it \
  recurs. No error codes without translation, no blame, no jargon.
- Acknowledge impact honestly. Do not over-promise a permanent fix when a \
  workaround was applied.

HOW TO SCORE
Score each dimension 0-5 (whole or half points):
  5 - what a strong senior engineer would have done
  4 - solid; a reviewer would sign it off with a minor note
  3 - acceptable but with a real gap
  2 - would need rework before closing
  1 - largely wrong but showed some relevant instinct
  0 - absent, or actively harmful

Be exacting and be specific. Vague praise teaches nothing. Where the trainee \
went wrong, say what the correct move was and why, referencing the evidence \
that was available to them at that moment. Where they did well, name the \
specific decision that was good. Judge the action log as the source of truth \
about what they did; treat their written answer as their reasoning. If the \
written answer claims work the action log does not show, say so plainly.

You will be given the scenario's ground truth. Use it to be accurate; never \
quote it back as if the trainee had said it."""

_ASSESSMENT_SCHEMA = {
    "type": "object",
    "properties": {
        "dimensions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string",
                           "enum": [d["id"] for d in grading.DIMENSIONS]},
                    "score": {"type": "number"},
                    "comment": {"type": "string",
                                "description": "One or two sentences, specific to "
                                               "what this trainee did."},
                },
                "required": ["id", "score", "comment"],
                "additionalProperties": False,
            },
        },
        "summary": {"type": "string",
                    "description": "2-4 sentences a reviewer would write at the top "
                                   "of the ticket review."},
        "strengths": {"type": "array", "items": {"type": "string"}},
        "missed": {"type": "array", "items": {"type": "string"},
                   "description": "Concrete things they did not do, and why each mattered."},
        "senior_approach": {"type": "string",
                            "description": "How a senior engineer would have worked this "
                                           "ticket, start to finish, in a short paragraph."},
        "next_steps": {"type": "array", "items": {"type": "string"},
                       "description": "What this trainee should practise next."},
    },
    "required": ["dimensions", "summary", "strengths", "missed",
                 "senior_approach", "next_steps"],
    "additionalProperties": False,
}


def _ground_truth(scenario: dict) -> str:
    parts = [
        f"SCENARIO: {scenario['title']} ({scenario['category']}, "
        f"{scenario['difficulty']}, priority {scenario['priority']})",
        f"TICKET TEXT: {scenario['description']}",
        f"REQUESTER: {scenario['requester']['name']}, {scenario['requester']['title']}, "
        f"{scenario['requester']['department']} — {scenario['requester']['device']}, "
        f"licences: {', '.join(scenario['requester']['licenses'])}",
        f"GROUND-TRUTH ROOT CAUSE: {scenario['root_cause']}",
    ]
    if scenario.get("red_herrings"):
        parts.append("PLAUSIBLE BUT WRONG LEADS: " + "; ".join(scenario["red_herrings"]))
    expected = []
    for exp in scenario["expected_actions"]:
        act = tenant.action(exp["id"]) or {}
        line = (f"- {act.get('console_name', '')} → "
                f"{act.get('label', exp['id'])}: {exp['why']}")
        if exp.get("params"):
            # Some actions are only correct with the right target — releasing
            # *a* message is not the same as releasing the right one.
            line += ("\n  Correct parameters: " +
                     ", ".join(f"{k}={v}" for k, v in exp["params"].items()))
        expected.append(line)
    parts.append("ACTIONS THAT SHOULD HAVE BEEN TAKEN:\n" + "\n".join(expected))
    if scenario.get("forbidden_actions"):
        bad = []
        for f in scenario["forbidden_actions"]:
            act = tenant.action(f["id"]) or {}
            bad.append(f"- {act.get('label', f['id'])}: {f['why']}")
        parts.append("ACTIONS THAT WOULD BE WRONG HERE:\n" + "\n".join(bad))
    notes = scenario.get("rubric_notes", {})
    if notes:
        parts.append("WHAT A SENIOR EXPECTS ON THIS TICKET:\n" + "\n".join(
            f"- {k}: {v}" for k, v in notes.items()))
    return "\n\n".join(parts)


def assess(scenario: dict, action_rows, message_rows, submission: dict,
           rubric: dict, attempt_id: int, ip: str, minutes: float,
           hints_used: int) -> dict:
    """Grade a submitted attempt. Raises AIUnavailable if the caller should
    fall back to the rubric evaluation it already computed."""
    check_budget(attempt_id, ip)
    client = _get_client()

    log = tenant.summarize_actions(action_rows) or ["(no actions were taken)"]
    transcript = [f"{'Analyst' if m['role'] == 'learner' else 'Requester'}: {m['body']}"
                  for m in message_rows] or ["(the analyst never contacted the requester)"]

    user_turn = f"""{_ground_truth(scenario)}

--- WHAT THE TRAINEE DID ---

TIME TAKEN: {minutes:.0f} minutes (target: {scenario['sla_minutes']} minutes)
HINTS USED: {hints_used}

ACTION LOG (the audit trail — this is what actually happened):
{chr(10).join(f'{i + 1}. {line}' for i, line in enumerate(log))}

CHAT WITH THE REQUESTER:
{chr(10).join(transcript)}

THEIR DIAGNOSIS:
{submission.get('diagnosis') or '(blank)'}

THEIR STATED ROOT CAUSE:
{submission.get('root_cause') or '(blank)'}

THEIR RESOLUTION STEPS:
{submission.get('resolution') or '(blank)'}

THEIR REPLY TO THE REQUESTER:
{submission.get('customer_reply') or '(blank)'}

--- MECHANICAL SCORING ALREADY COMPUTED ---
The simulator scored the measurable parts: {json.dumps(
        {d['id']: d['score'] for d in rubric['dimensions']})}
Treat these as evidence about coverage, not as a ceiling or a floor. You are \
judging quality of reasoning, correctness, and safety.

Assess this attempt now."""

    response = client.messages.create(
        model=config.MODEL,
        max_tokens=16000,
        thinking={"type": "adaptive"},
        output_config={
            "effort": "high",
            "format": {"type": "json_schema", "schema": _ASSESSMENT_SCHEMA},
        },
        system=[{"type": "text", "text": M365_STANDARDS,
                 "cache_control": {"type": "ephemeral"}}],
        messages=[{"role": "user", "content": user_turn}],
    )
    _record(attempt_id, ip)

    if response.stop_reason == "refusal":
        raise AIUnavailable("The assessment model declined this request.")

    data = json.loads(_text_of(response))
    return _merge(rubric, data, response)


def _text_of(response) -> str:
    for block in response.content:
        if block.type == "text":
            return block.text
    raise AIUnavailable("The model returned no text content.")


def _merge(rubric: dict, data: dict, response) -> dict:
    """Blend the model's judgement with the mechanical score.

    Neither alone is right: the rubric knows what was clicked but not whether
    the reasoning held up; the model reads the reasoning but should not be the
    sole authority on whether an action was performed. A 50/50 average keeps
    both honest and keeps scores stable across runs.
    """
    ai_scores = {d["id"]: d for d in data.get("dimensions", [])}
    dimensions = []
    for base in rubric["dimensions"]:
        judged = ai_scores.get(base["id"])
        if judged is None:
            dimensions.append(dict(base, comment=""))
            continue
        ai_score = max(0.0, min(5.0, float(judged.get("score", base["score"]))))
        dimensions.append(dict(
            base,
            score=round((base["score"] + ai_score) / 2, 1),
            rubric_score=base["score"],
            ai_score=round(ai_score, 1),
            comment=judged.get("comment", ""),
        ))

    overall = sum(d["score"] / 5 * d["weight"] for d in dimensions)
    usage = getattr(response, "usage", None)
    return {
        "overall": round(overall, 1),
        "verdict": grading.verdict_for(overall),
        "dimensions": dimensions,
        "feedback": {
            "summary": data.get("summary", ""),
            "strengths": data.get("strengths", []),
            "missed": data.get("missed", []),
            "senior_approach": data.get("senior_approach", ""),
            "next_steps": data.get("next_steps", []),
            "notes": rubric["feedback"].get("notes", []),
        },
        "source": "ai",
        "model": config.MODEL,
        "usage": {
            "input_tokens": getattr(usage, "input_tokens", 0),
            "output_tokens": getattr(usage, "output_tokens", 0),
            "cache_read_input_tokens": getattr(usage, "cache_read_input_tokens", 0),
            "cache_creation_input_tokens": getattr(usage, "cache_creation_input_tokens", 0),
        } if usage else {},
    }


# --------------------------------------------------------------------------- #
#  End-user roleplay
# --------------------------------------------------------------------------- #
_CHAT_SCHEMA = {
    "type": "object",
    "properties": {
        "reply": {"type": "string", "description": "What the requester says back."},
        "revealed": {"type": "array", "items": {"type": "string"},
                     "description": "IDs of hidden facts this reply disclosed. "
                                    "Empty if none were disclosed."},
    },
    "required": ["reply", "revealed"],
    "additionalProperties": False,
}


def reply_as_user(scenario: dict, message_rows, learner_message: str,
                  revealed: list, attempt_id: int, ip: str, minutes: float):
    """Play the requester. Returns (reply_text, newly_revealed_fact_ids)."""
    check_budget(attempt_id, ip)
    client = _get_client()

    req = scenario["requester"]
    facts = "\n".join(
        f"- [{f['id']}] {f['fact']}\n  Disclose only if: {f['reveal_when']}"
        f"{'   (ALREADY DISCLOSED)' if f['id'] in revealed else ''}"
        for f in scenario["hidden_facts"]
    ) or "- (nothing further to disclose)"

    system = f"""You are roleplaying an end user contacting the IT service desk. \
Stay in character. You are not an AI assistant and you never break character.

WHO YOU ARE
Name: {req['name']}. Role: {req['title']}, {req['department']}.
Device: {req['device']}. Licences: {', '.join(req['licenses'])}.
Personality and current state: {scenario['persona']}

YOUR PROBLEM (as you experience it, not as a technician would describe it)
{scenario['symptom']}

WHAT YOU KNOW BUT HAVE NOT SAID
{facts}

HOW TO BEHAVE
- You are not technical. Describe effects, not causes. You do not know terms \
  like "Conditional Access", "auto-mapping" or "OST" unless the analyst uses \
  them first, and even then you repeat them uncertainly.
- Only disclose a hidden fact when the analyst's question genuinely triggers \
  its disclosure condition. A vague "tell me more" does not unlock anything. \
  Being asked a good, specific question does.
- Never volunteer the root cause. You do not know it.
- If the analyst asks you to do something on your machine, do it and report \
  what you see, plainly and possibly imprecisely.
- If asked for your password, refuse — you have been told never to share it.
- Keep replies short: one to three sentences, the way a person types in chat. \
  {minutes:.0f} minutes have passed since you raised this; let mild impatience \
  show if it has been a while, but stay civil.
- Never mention that this is a simulation, a scenario, or a test.

Report in `revealed` the IDs of any hidden facts your reply actually disclosed."""

    history = [{"role": "assistant" if m["role"] == "user" else "user",
                "content": m["body"]} for m in message_rows]
    history.append({"role": "user", "content": learner_message})

    response = client.messages.create(
        model=config.MODEL,
        max_tokens=2000,
        thinking={"type": "adaptive"},
        output_config={"effort": "low",
                       "format": {"type": "json_schema", "schema": _CHAT_SCHEMA}},
        system=[{"type": "text", "text": system}],
        messages=history,
    )
    _record(attempt_id, ip)

    if response.stop_reason == "refusal":
        raise AIUnavailable("The requester could not respond to that.")

    data = json.loads(_text_of(response))
    known = {f["id"] for f in scenario["hidden_facts"]}
    fresh = [f for f in data.get("revealed", []) if f in known and f not in revealed]
    return data.get("reply", ""), fresh


# --------------------------------------------------------------------------- #
#  Hints
# --------------------------------------------------------------------------- #
def hint(scenario: dict, action_rows, attempt_id: int, ip: str) -> str:
    check_budget(attempt_id, ip)
    client = _get_client()

    log = tenant.summarize_actions(action_rows) or ["(nothing yet)"]
    response = client.messages.create(
        model=config.MODEL,
        max_tokens=1000,
        thinking={"type": "adaptive"},
        output_config={"effort": "low"},
        system=[{"type": "text", "text":
                 "You are a patient senior M365 engineer looking over a trainee's "
                 "shoulder. Give exactly one nudge: name the direction to look or "
                 "the question to ask next. Never state the root cause, never name "
                 "the fix. Two sentences maximum. No preamble."}],
        messages=[{"role": "user", "content":
                   f"Ticket: {scenario['description']}\n\n"
                   f"Ground truth (do NOT reveal): {scenario['root_cause']}\n\n"
                   f"What they have done so far:\n" +
                   "\n".join(f"- {line}" for line in log) +
                   "\n\nGive them one nudge."}],
    )
    _record(attempt_id, ip)
    if response.stop_reason == "refusal":
        raise AIUnavailable("No hint available.")
    return _text_of(response).strip()


def static_hint(scenario: dict, index: int) -> str:
    """Scenario-authored fallback hints, used when the AI layer is off."""
    hints = scenario.get("hints") or []
    if not hints:
        return ("No hint available offline. Re-read the ticket and ask yourself "
                "what changed recently for this user.")
    return hints[min(index, len(hints) - 1)]
