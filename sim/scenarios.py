"""Scenario loading and validation.

A scenario is a JSON file under `scenarios/`. It carries both what the learner
sees (the ticket, the requester, the consoles' output) and the ground truth the
assessment is graded against (root cause, the actions that should and should not
be taken, the facts the end user will only volunteer if asked).

Keeping this as data means a new training ticket is a new file, never a code
change. `validate()` is deliberately strict so a malformed file fails at import
time with a useful message rather than halfway through a learner's attempt.
"""

import json
import re
from functools import lru_cache

from . import config

DIFFICULTIES = ["Beginner", "Intermediate", "Advanced"]
PRIORITIES = ["Low", "Medium", "High", "Critical"]

# An id becomes a filename (scenarios/<id>.json) and a URL parameter, so it must
# be a plain lowercase kebab slug — no slashes, dots or spaces. This is what
# stops a generated id like "../../app" from steering a write outside the
# scenarios directory; the generator relies on it, and every hand-authored id
# already conforms.
ID_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")

REQUIRED_TOP = [
    "id", "title", "category", "priority", "difficulty", "requester",
    "summary", "description", "opening_message", "persona",
    "root_cause", "expected_actions", "kb_articles", "rubric_notes", "tenant",
]
REQUIRED_REQUESTER = ["name", "upn", "title", "department", "device", "licenses"]
BLOCK_TYPES = {"kv", "table", "log", "note", "code"}


class ScenarioError(ValueError):
    """Raised when a scenario file does not match the schema."""


def _require(cond, msg):
    if not cond:
        raise ScenarioError(msg)


def validate(s: dict, source: str = "<memory>") -> dict:
    where = f"{source}: "
    for key in REQUIRED_TOP:
        _require(key in s, f"{where}missing required key '{key}'")

    _require(isinstance(s["id"], str) and s["id"], f"{where}'id' must be a non-empty string")
    _require(ID_PATTERN.match(s["id"]),
             f"{where}'id' must be a lowercase kebab-case slug "
             f"(letters, digits and single hyphens), got {s['id']!r}")
    _require(s["priority"] in PRIORITIES, f"{where}priority must be one of {PRIORITIES}")
    _require(s["difficulty"] in DIFFICULTIES, f"{where}difficulty must be one of {DIFFICULTIES}")

    for key in REQUIRED_REQUESTER:
        _require(key in s["requester"], f"{where}requester is missing '{key}'")

    for fact in s.get("hidden_facts", []):
        for key in ("id", "fact", "reveal_when"):
            _require(key in fact, f"{where}hidden_fact is missing '{key}'")

    _require(s["expected_actions"], f"{where}'expected_actions' must not be empty")
    for exp in s["expected_actions"]:
        _require("id" in exp, f"{where}expected_action is missing 'id'")
        _require("why" in exp, f"{where}expected_action '{exp.get('id')}' is missing 'why'")
    for bad in s.get("forbidden_actions", []):
        _require("id" in bad, f"{where}forbidden_action is missing 'id'")
        _require("why" in bad, f"{where}forbidden_action '{bad.get('id')}' is missing 'why'")

    tenant = s["tenant"]
    _require(isinstance(tenant, dict), f"{where}'tenant' must be an object")
    for view_id, view in tenant.get("views", {}).items():
        _require("title" in view, f"{where}view '{view_id}' is missing 'title'")
        for block in view.get("blocks", []):
            _require(block.get("type") in BLOCK_TYPES,
                     f"{where}view '{view_id}' has an unknown block type "
                     f"'{block.get('type')}' (expected one of {sorted(BLOCK_TYPES)})")

    # Defaults so consumers never have to guard on optional keys.
    s.setdefault("sla_minutes", 60)
    s.setdefault("hidden_facts", [])
    s.setdefault("red_herrings", [])
    s.setdefault("forbidden_actions", [])
    s.setdefault("resolution_keywords", [])
    s.setdefault("success_flags", [])
    s.setdefault("hints", [])
    tenant.setdefault("views", {})
    tenant.setdefault("effects", {})
    return s


@lru_cache(maxsize=1)
def _load_all() -> dict:
    out = {}
    if not config.SCENARIO_DIR.is_dir():
        return out
    for path in sorted(config.SCENARIO_DIR.glob("*.json")):
        with path.open(encoding="utf-8") as fh:
            data = json.load(fh)
        scenario = validate(data, path.name)
        _require(scenario["id"] not in out,
                 f"{path.name}: duplicate scenario id '{scenario['id']}'")
        out[scenario["id"]] = scenario
    return out


def reload() -> None:
    _load_all.cache_clear()


def all_scenarios() -> list:
    order = {d: i for i, d in enumerate(DIFFICULTIES)}
    return sorted(_load_all().values(),
                  key=lambda s: (order.get(s["difficulty"], 9), s["title"]))


def get(scenario_id: str):
    return _load_all().get(scenario_id)


def categories() -> list:
    return sorted({s["category"] for s in _load_all().values()})
