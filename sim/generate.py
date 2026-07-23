"""Author a new training scenario with the configured model.

The point of this module is not "call an LLM and save JSON" — that part is easy.
It is to never write a scenario the simulator cannot stand behind. A generated
ticket is a tightly interlocked artifact: the fix has to reference a real action,
the evidence has to actually sit in the consoles the learner will open, and the
documented path has to win. So every candidate goes through the same gate the
hand-authored set passes — `scenarios.validate()` for shape, then
`linter.check()` for internal consistency — and a candidate that fails is handed
back to the model with its specific faults to repair, up to a small retry budget.
A draft that still fails is discarded, not saved.

Output goes to `scenarios/drafts/` on purpose. The live loader globs
`scenarios/*.json` and does not recurse, so a draft is invisible to learners
until an instructor moves it up one directory. Auto-generation keeps the queue
fresh; a human still decides what goes live.

    python -m sim.generate --count 3
    python -m sim.generate --difficulty Advanced --category "Mail flow"
    python -m sim.generate --dry-run            # print, write nothing
"""

import json
import re
from collections import Counter
from pathlib import Path

from . import config, kb, linter, scenarios, tenant

DRAFTS_DIR = config.SCENARIO_DIR / "drafts"

# Generation is a rare, high-value call — spend the capability. This is the
# assessment tier, not the fast chat tier.
_MAX_TOKENS = 16000
_DEFAULT_REPAIRS = 3
# How many existing scenarios to show the model as worked examples. Two is
# enough to convey the shape without burying the instructions in context.
_EXAMPLE_COUNT = 2


# --------------------------------------------------------------------------- #
#  Reference material handed to the model
# --------------------------------------------------------------------------- #
def catalog_text() -> str:
    """The full action vocabulary, rendered so the model can only pick real ids.

    Every id, whether it is read-only or mutating, and the exact fields (and
    field options) a mutating action takes — because an effect's `when` guard
    has to match those field names to fire.
    """
    lines = []
    for console in tenant.CONSOLES:
        lines.append(f"\n{console['name']} — {console['blurb']}")
        for act in console["actions"]:
            kind = "MUTATING" if act.get("mutating") else "read-only"
            line = f"  {act['id']}  [{kind}]  {act['label']}: {act['blurb']}"
            for field in act.get("fields", []):
                opts = field.get("options")
                spec = ("one of " + ", ".join(opts)) if opts else "free text"
                line += f"\n      field '{field['name']}' ({field['label']}): {spec}"
            lines.append(line)
    return "\n".join(lines)


def kb_text() -> str:
    return "\n".join(f"  {a['id']}: {a['title']}" for a in kb.all_articles())


def _example_scenarios(n: int) -> list:
    """Raw JSON of a few existing scenarios, smallest first.

    Smaller files are the clearest teachers of the shape and cost the fewest
    tokens; the model does not need the most elaborate ticket to learn the
    schema, it needs a complete one.
    """
    files = sorted(config.SCENARIO_DIR.glob("*.json"),
                   key=lambda p: p.stat().st_size)
    return [p.read_text(encoding="utf-8") for p in files[:n]]


def _known_ids() -> set:
    """Ids already taken by the live set or an existing draft — a new scenario
    must not collide with either."""
    ids = {s["id"] for s in scenarios.all_scenarios()}
    if DRAFTS_DIR.is_dir():
        for path in DRAFTS_DIR.glob("*.json"):
            try:
                ids.add(json.loads(path.read_text(encoding="utf-8")).get("id", ""))
            except ValueError:
                pass
    ids.discard("")
    return ids


def suggest_coverage() -> tuple:
    """Pick the difficulty and category the live set is thinnest on, so a
    monthly run broadens coverage instead of piling onto whatever is already
    well represented."""
    live = scenarios.all_scenarios()
    diff_counts = Counter(s["difficulty"] for s in live)
    cat_counts = Counter(s["category"] for s in live)
    difficulty = min(scenarios.DIFFICULTIES, key=lambda d: diff_counts.get(d, 0))
    categories = scenarios.categories() or ["Identity & access"]
    category = min(categories, key=lambda c: cat_counts.get(c, 0))
    return difficulty, category


def spread(count: int, difficulty=None, category=None) -> list:
    """Plan a batch of (difficulty, category) pairs.

    A pinned `difficulty` or `category` is used for every scenario. Anything
    left to auto is *cycled*, so a multi-scenario run is a genuine spread rather
    than N copies of the same least-covered slot: difficulty walks
    Beginner → Intermediate → Advanced, and category walks the known categories
    ranked least-covered first. That is what makes a monthly batch of 3 come out
    as one easy, one medium, one hard, across different topics.
    """
    live = scenarios.all_scenarios()
    cat_counts = Counter(s["category"] for s in live)
    ranked_cats = sorted(scenarios.categories() or ["Identity & access"],
                         key=lambda c: (cat_counts.get(c, 0), c))
    plan = []
    for i in range(count):
        plan.append((
            difficulty or scenarios.DIFFICULTIES[i % len(scenarios.DIFFICULTIES)],
            category or ranked_cats[i % len(ranked_cats)],
        ))
    return plan


# --------------------------------------------------------------------------- #
#  Prompt
# --------------------------------------------------------------------------- #
_SYSTEM = """\
You are a principal Microsoft 365 support engineer who writes realistic training \
tickets for a service-desk simulator. You are authoring one new scenario as a \
single JSON object, in the exact shape of the worked examples you are given.

The simulator is a fixed engine. It does not invent behaviour — the scenario \
data is the whole world. That puts hard constraints on you:

- Every action id you reference — in expected_actions, forbidden_actions, and \
  as the keys of tenant.views and tenant.effects — MUST be one of the ids in the \
  ACTION CATALOG. You cannot invent an action. If the fix you have in mind has \
  no matching action, choose a different root cause that the catalog can express.
- forbidden_actions may only list MUTATING actions. Gathering evidence is never \
  a mistake, so a read-only lookup can never be forbidden.
- Every kb_articles id MUST be one of the ids in the KNOWLEDGE BASE list.
- The evidence that points to the root cause must actually appear in tenant.views. \
  The learner solves the ticket by reading those consoles; if the decisive detail \
  is only in root_cause and not in a view, the ticket is unsolvable. Put the \
  telling sign-in code, log line, or property where they will find it.
- The fix must fire. A mutating action that resolves the ticket needs an entry \
  in tenant.effects whose sets_flags includes the scenario's success_flags. If \
  the correct fix depends on specific field values, express that with `when` \
  variants AND record those exact values in the matching expected_action's \
  `params`, or the learner following the intended path never trips the flag.
- Mutating actions that are plausible but wrong here belong in forbidden_actions \
  with a penalty and a `why`, and ideally an effect that shows them failing to \
  help — that is how the ticket teaches judgement, not just the answer.
- hidden_facts are what the requester will only reveal when asked a specific, \
  good question; each needs a reveal_when condition. red_herrings are true but \
  misleading. Both are what separate a beginner ticket from an advanced one.

Make it concrete and human: a real person, a real deadline, believable console \
output with real M365 error codes. Reuse the fictional tenant (contoso.com). \
Write in British English to match the existing set.

Return ONLY the JSON object — no prose, no markdown fence."""


def build_messages(difficulty: str, category: str, avoid_ids, examples,
                   repair_issues=None, prior_json=None) -> tuple:
    """Assemble (system, messages). On a repair pass, the model's previous
    attempt and the exact problems with it are appended so it fixes rather than
    starts over."""
    schema_keys = ", ".join(scenarios.REQUIRED_TOP)
    example_block = "\n\n".join(
        f"--- EXAMPLE {i + 1} ---\n{ex}" for i, ex in enumerate(examples))

    avoid = ", ".join(sorted(avoid_ids)) or "(none yet)"
    user = f"""ACTION CATALOG (the only actions that exist):
{catalog_text()}

KNOWLEDGE BASE (the only article ids that exist):
{kb_text()}

Required top-level keys: {schema_keys}. Block types allowed inside a view: \
kv, table, log, note, code.

{example_block}

--- YOUR TASK ---
Write ONE new scenario as a single JSON object.
- difficulty: {difficulty}
- category: {category}
- Choose a fresh, kebab-case, unique id. Do NOT reuse any of these existing \
ids: {avoid}
- Give it a distinct root cause from the examples.
Return only the JSON object."""

    messages = [{"role": "user", "content": user}]
    if repair_issues:
        messages.append({"role": "assistant", "content": prior_json or ""})
        problems = "\n".join(f"- {p}" for p in repair_issues)
        messages.append({"role": "user", "content":
                         "That scenario has problems that make it unusable in the "
                         "simulator:\n" + problems +
                         "\n\nFix every one of them and return the corrected, "
                         "complete JSON object. Return only the JSON."})
    return _SYSTEM, messages


# --------------------------------------------------------------------------- #
#  JSON extraction
# --------------------------------------------------------------------------- #
def extract_json(text: str) -> dict:
    """Parse the model's reply into a dict, tolerating a stray code fence or a
    line of preamble. Generation does not use strict structured output — the
    scenario shape is polymorphic (views hold five different block shapes) and
    the validate-and-repair loop is a stronger guarantee than a schema the
    weaker OpenAI-compatible hosts only half-honour anyway."""
    t = text.strip()
    fence = re.match(r"^```[a-zA-Z]*\n(.*)\n```$", t, re.S)
    if fence:
        t = fence.group(1).strip()
    start, end = t.find("{"), t.rfind("}")
    if start == -1 or end <= start:
        raise ValueError("no JSON object found in the model's reply")
    return json.loads(t[start:end + 1])


# --------------------------------------------------------------------------- #
#  Generation
# --------------------------------------------------------------------------- #
def generate_one(difficulty=None, category=None, max_repairs=_DEFAULT_REPAIRS,
                 model=None):
    """Generate one validated, linted scenario dict.

    Returns (scenario, issues): on success issues is empty; if the model could
    not produce a sound scenario within the repair budget, scenario is the last
    attempt and issues lists what was still wrong, so the caller can log it and
    move on rather than write a broken ticket.
    """
    from . import llm  # deferred: importing must not require the SDK be present

    if difficulty is None or category is None:
        suggested_diff, suggested_cat = suggest_coverage()
        difficulty = difficulty or suggested_diff
        category = category or suggested_cat

    examples = _example_scenarios(_EXAMPLE_COUNT)
    avoid = _known_ids()

    issues, prior_json = None, None
    scenario = None
    for _ in range(max_repairs + 1):
        system, messages = build_messages(
            difficulty, category, avoid, examples,
            repair_issues=issues, prior_json=prior_json)
        text, _usage = llm.complete(
            system, messages, effort="high", max_tokens=_MAX_TOKENS,
            model=model or config.MODEL)
        prior_json = text

        try:
            candidate = extract_json(text)
        except ValueError as exc:
            issues = [f"the reply was not usable JSON: {exc}"]
            continue

        issues = _vet(candidate, avoid)
        if not issues:
            return candidate, []
        scenario = candidate

    return scenario, issues


def _vet(candidate: dict, avoid_ids: set) -> list:
    """Structural validation, id-collision, then the full semantic lint."""
    cand_id = candidate.get("id")
    if isinstance(cand_id, str) and cand_id in avoid_ids:
        return [f"id '{cand_id}' is already taken — choose a different one"]
    return linter.check(candidate)


def write_draft(scenario: dict, out_dir: Path = DRAFTS_DIR) -> Path:
    """Write a vetted scenario to the drafts directory. Refuses to overwrite —
    a collision means the id was not actually unique.

    The id is validated as a kebab slug upstream, but this function does not
    trust that: it confirms the resolved path really lands inside `out_dir`
    before writing, so a malformed id can never steer a write elsewhere.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    out_dir = out_dir.resolve()
    path = (out_dir / f"{scenario['id']}.json").resolve()
    if path.parent != out_dir:
        raise ValueError(f"refusing to write scenario id {scenario['id']!r} "
                         f"outside {out_dir}")
    if path.exists():
        raise FileExistsError(f"{path} already exists")
    path.write_text(json.dumps(scenario, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8")
    return path


# --------------------------------------------------------------------------- #
#  Command line
# --------------------------------------------------------------------------- #
def _main(argv) -> int:
    import argparse
    from . import llm

    parser = argparse.ArgumentParser(
        description="Generate new training scenarios into scenarios/drafts/.")
    parser.add_argument("--count", type=int, default=1,
                        help="how many scenarios to generate (default 1)")
    parser.add_argument("--difficulty", choices=scenarios.DIFFICULTIES,
                        help="fix the difficulty (default: least-covered)")
    parser.add_argument("--category",
                        help="fix the category (default: least-covered)")
    parser.add_argument("--repairs", type=int, default=_DEFAULT_REPAIRS,
                        help="repair attempts per scenario before giving up")
    parser.add_argument("--out", type=Path, default=DRAFTS_DIR,
                        help="output directory (default scenarios/drafts/)")
    parser.add_argument("--dry-run", action="store_true",
                        help="print each scenario instead of writing it")
    args = parser.parse_args(argv)

    if not llm.available():
        print("AI is not configured: " + llm.status()["detail"])
        return 2

    plan = spread(args.count, args.difficulty, args.category)
    written, failed = 0, 0
    for n, (difficulty, category) in enumerate(plan):
        print(f"\n[{n + 1}/{len(plan)}] generating ({difficulty} / {category})…")
        scenario, issues = generate_one(
            difficulty=difficulty, category=category,
            max_repairs=args.repairs)

        if issues:
            failed += 1
            print("  discarded — could not make it sound:")
            for issue in issues:
                print(f"    - {issue}")
            continue

        if args.dry_run:
            print(json.dumps(scenario, indent=2, ensure_ascii=False))
            written += 1
            continue

        try:
            path = write_draft(scenario, args.out)
        except FileExistsError as exc:
            failed += 1
            print(f"  skipped — {exc}")
            continue
        print(f"  wrote {path}  ({scenario['difficulty']} · {scenario['title']})")
        written += 1

    print(f"\n{written} written, {failed} discarded.")
    print("Review drafts, then move the good ones up into scenarios/ to go live.")
    return 0 if written else 1


if __name__ == "__main__":
    import sys
    raise SystemExit(_main(sys.argv[1:]))
