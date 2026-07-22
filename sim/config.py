"""Paths and environment configuration.

Everything the simulator reads from the environment is resolved here so the rest
of the package never touches os.environ directly.
"""

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent

DB_PATH = BASE_DIR / "simulator.db"
ASSETS_DIR = BASE_DIR / "assets"
SCENARIO_DIR = BASE_DIR / "scenarios"
KB_DIR = BASE_DIR / "kb"

# --- Server -----------------------------------------------------------------
# Loopback by default: behind nginx the app must not be reachable directly.
# Set TICKET_HOST=0.0.0.0 to serve the whole local network.
HOST = os.environ.get("TICKET_HOST", "127.0.0.1")
DEFAULT_PORT = 8000

# --- Roles ------------------------------------------------------------------
# Learners just enter a display name. The instructor password gates the
# leaderboard, attempt review, and reset actions.
INSTRUCTOR_PASSWORD = os.environ.get("TICKET_ADMIN_PASSWORD", "admin")
COOKIE_NAME = "sim_session"

# --- AI ---------------------------------------------------------------------
# Without a key the simulator still runs end to end on the deterministic
# rubric scorer; the AI layer only adds narrative coaching and the roleplay.
#
# The provider is pluggable so the same scenarios can be run against different
# models and compared. Set SIM_PROVIDER to "openai" or "anthropic".
PROVIDER = os.environ.get("SIM_PROVIDER", "openai").strip().lower()

OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "").strip()
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "").strip()

# Two models per provider. Assessment runs once per attempt and rewards
# capability; the requester chat runs on every message, where latency is what
# the learner actually feels, so it defaults to a faster tier.
_DEFAULT_MODELS = {
    "openai": {"assess": "gpt-5.6", "chat": "gpt-5.6-terra"},
    "anthropic": {"assess": "claude-opus-4-8", "chat": "claude-opus-4-8"},
}


def _default_model(kind: str) -> str:
    return _DEFAULT_MODELS.get(PROVIDER, _DEFAULT_MODELS["openai"])[kind]


MODEL = os.environ.get("SIM_MODEL", "").strip() or _default_model("assess")
CHAT_MODEL = os.environ.get("SIM_CHAT_MODEL", "").strip() or _default_model("chat")


def api_key() -> str:
    return OPENAI_API_KEY if PROVIDER == "openai" else ANTHROPIC_API_KEY

# Optional shared code that gates the AI features. Set this on any deployment
# reachable from the internet, or strangers spend your API credit.
ACCESS_CODE = os.environ.get("SIM_ACCESS_CODE", "").strip()

# Spend guards. Both are per-UTC-day and reset on restart along with the
# in-memory counters that track them.
MAX_AI_CALLS_PER_ATTEMPT = int(os.environ.get("SIM_MAX_AI_CALLS_PER_ATTEMPT", "40"))
MAX_AI_CALLS_PER_IP_DAY = int(os.environ.get("SIM_MAX_AI_CALLS_PER_IP_DAY", "300"))


# --- Visibility -------------------------------------------------------------
# Analyst profiles show detailed feedback — including what someone missed and
# where they need to improve. That is the point in a cohort, where comparing
# notes is how people learn. Set SIM_PRIVATE_FEEDBACK=1 to restrict each
# profile's detail to the analyst themselves; scores and rankings stay public
# either way.
PRIVATE_FEEDBACK = os.environ.get("SIM_PRIVATE_FEEDBACK", "").strip().lower() \
    in ("1", "true", "yes")


def ai_enabled() -> bool:
    return bool(api_key())
