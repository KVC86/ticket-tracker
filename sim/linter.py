"""Semantic validation for a scenario.

`scenarios.validate()` proves a file is *well-formed* — the right keys, valid
block types. This module proves it is *internally consistent*: that every action
it references exists, that its fix actually fires, that the ticket is winnable by
the path it documents. A scenario can pass `validate()` and still be unsolvable
or teach the wrong lesson; those are exactly the failures that do not crash, so
nothing catches them at load time unless something like this looks.

The checks here are the invariants the test suite has always asserted over the
hand-authored set, lifted out of unittest so anything can run them on one
scenario — most importantly the generator, which must not write a ticket it
cannot vouch for. `check()` returns a list of human-readable problems; an empty
list means the scenario is sound. Keep it that way: no side effects, no I/O, so
it is safe to call inside a generate-and-repair loop.
"""

from . import kb, scenarios, tenant


def check(scenario: dict) -> list:
    """Return every semantic problem with a scenario, most-structural first.

    An empty list means the scenario is internally consistent and winnable.
    The scenario is validated structurally first; if that fails there is no
    point checking references, so the schema error is returned alone.
    """
    try:
        s = scenarios.validate(scenario)
    except scenarios.ScenarioError as exc:
        return [f"schema: {exc}"]

    issues = []
    issues += _action_references_exist(s)
    issues += _articles_exist(s)
    issues += _forbidden_actions_are_mutating(s)
    issues += _revealed_facts_exist(s)
    issues += _success_flags_are_reachable(s)
    issues += _winnable_via_expected_actions(s)
    issues += _every_console_survives(s)
    return issues


# --------------------------------------------------------------------------- #
#  Individual checks
# --------------------------------------------------------------------------- #
def _action_references_exist(s: dict) -> list:
    """Every action id the scenario names must be one the tenant can perform.

    An invented id does not error — the engine falls through to a bland default
    view — so a fix pointing at `entra.user.magic_reset` silently does nothing.
    Views and effects are keyed by action id too, and the same trap applies.
    """
    issues = []
    for entry in s["expected_actions"]:
        if tenant.action(entry["id"]) is None:
            issues.append(f"expected_actions references unknown action "
                          f"'{entry['id']}'")
    for entry in s["forbidden_actions"]:
        if tenant.action(entry["id"]) is None:
            issues.append(f"forbidden_actions references unknown action "
                          f"'{entry['id']}'")
    for key in s["tenant"]["views"]:
        if tenant.action(key) is None:
            issues.append(f"tenant.views has an entry for unknown action '{key}'")
    for key in s["tenant"]["effects"]:
        if tenant.action(key) is None:
            issues.append(f"tenant.effects has an entry for unknown action '{key}'")
    return issues


def _articles_exist(s: dict) -> list:
    return [f"kb_articles references unknown article '{article_id}'"
            for article_id in s["kb_articles"] if kb.get(article_id) is None]


def _forbidden_actions_are_mutating(s: dict) -> list:
    """Penalising a read-only lookup would teach the wrong lesson: gathering
    evidence is never the mistake. Only state-changing actions can be forbidden.
    Unknown ids are reported elsewhere, so skip them here."""
    issues = []
    for entry in s["forbidden_actions"]:
        if tenant.action(entry["id"]) is None:
            continue
        if not tenant.is_mutating(entry["id"]):
            issues.append(f"forbidden_actions lists read-only action "
                          f"'{entry['id']}' — only mutating actions can be wrong")
    return issues


def _revealed_facts_exist(s: dict) -> list:
    """An effect can disclose a hidden fact by id; a typo there means the fact
    is never surfaced and the grader is told about a disclosure that did not
    reach the learner."""
    known = {f["id"] for f in s["hidden_facts"]}
    issues = []
    for action_id, spec in s["tenant"]["effects"].items():
        for variant in _variants(spec):
            for fact_id in variant.get("reveals", []):
                if fact_id not in known:
                    issues.append(f"effect '{action_id}' reveals unknown hidden "
                                  f"fact '{fact_id}'")
    return issues


def _success_flags_are_reachable(s: dict) -> list:
    """A success flag that no effect can set makes the ticket unwinnable — the
    learner is told the tenant is still broken with no action that fixes it."""
    settable = {flag
                for spec in s["tenant"]["effects"].values()
                for variant in _variants(spec)
                for flag in variant.get("sets_flags", [])}
    return [f"success flag '{flag}' is set by no effect — the ticket cannot be "
            f"completed" for flag in s["success_flags"] if flag not in settable]


def _winnable_via_expected_actions(s: dict) -> list:
    """Walking the documented happy path must satisfy every success flag.

    This catches the subtle break: a fix effect gated by a parameter the
    expected action never records. The flag exists and some effect sets it, so
    the reachability check passes — but the learner following the intended path
    still cannot trip it.
    """
    state = tenant.new_state()
    for exp in s["expected_actions"]:
        if tenant.action(exp["id"]) is None:
            return []  # unknown-action noise; reported by the reference check
        try:
            tenant.run(s, state, exp["id"], exp.get("params", {}))
        except Exception as exc:  # a malformed effect blows up mid-walk
            return [f"expected action '{exp['id']}' raised while running: {exc}"]
    missing = set(s["success_flags"]) - set(state["flags"])
    return [f"following the expected actions does not set success flag(s) "
            f"{sorted(missing)} — check the fix effect's parameters"] if missing else []


def _every_console_survives(s: dict) -> list:
    """Every action must return a usable view on this scenario, even the ones it
    says nothing about. A learner chasing the wrong console should waste time,
    not hit a broken result — and a malformed view or effect result surfaces
    here rather than in front of a learner mid-attempt."""
    issues = []
    state = tenant.new_state()
    for action_id, act in tenant.ACTIONS.items():
        params = {f["name"]: (f.get("options") or ["x"])[0]
                  for f in act.get("fields", [])}
        try:
            view, _ = tenant.run(s, state, action_id, params)
        except Exception as exc:
            issues.append(f"action '{action_id}' raised on this scenario: {exc}")
            continue
        if not view.get("title"):
            issues.append(f"action '{action_id}' returned a view with no title")
    return issues


# --------------------------------------------------------------------------- #
#  Helpers
# --------------------------------------------------------------------------- #
def _variants(spec):
    """Effects are either a single object or a list of parameter-guarded
    variants; normalise to a list so callers iterate one shape."""
    if spec is None:
        return []
    return spec if isinstance(spec, list) else [spec]


def check_all() -> dict:
    """Lint every loaded scenario. Returns {scenario_id: [issues]} for the ones
    that have problems; an empty dict means the whole set is sound."""
    return {s["id"]: problems
            for s in scenarios.all_scenarios()
            if (problems := check(s))}


# --------------------------------------------------------------------------- #
#  Command line: lint the live set, or specific files (e.g. drafts)
# --------------------------------------------------------------------------- #
def _main(argv) -> int:
    import json
    from pathlib import Path

    if argv:
        results = {}
        for arg in argv:
            path = Path(arg)
            try:
                with path.open(encoding="utf-8") as fh:
                    results[path.name] = check(json.load(fh))
            except (OSError, ValueError) as exc:
                results[path.name] = [f"could not read as JSON: {exc}"]
    else:
        results = {s["id"]: check(s) for s in scenarios.all_scenarios()}

    clean = [name for name, problems in results.items() if not problems]
    broken = {name: problems for name, problems in results.items() if problems}

    for name, problems in broken.items():
        print(f"\n{name}:")
        for problem in problems:
            print(f"  - {problem}")

    print(f"\n{len(clean)} clean, {len(broken)} with problems.")
    return 1 if broken else 0


if __name__ == "__main__":
    import sys
    raise SystemExit(_main(sys.argv[1:]))
