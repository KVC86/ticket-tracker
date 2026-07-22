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

# How long a learner stays signed in on one device. Sessions are stored in the
# database, so this survives a service restart — the access code is a door, not
# a turnstile, and asking for it on every visit only trains people to ignore it.
SESSION_DAYS = int(os.environ.get("SIM_SESSION_DAYS", "30"))

# --- AI ---------------------------------------------------------------------
# Without a key the simulator still runs end to end on the deterministic
# rubric scorer; the AI layer only adds narrative coaching and the roleplay.
#
# The provider is pluggable so the same scenarios can be run against different
# models and compared. Set SIM_PROVIDER to "openai" or "anthropic".
PROVIDER = os.environ.get("SIM_PROVIDER", "openai").strip().lower()

OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "").strip()
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "").strip()

# Point the OpenAI client at a different host. Google Gemini, Groq, Cerebras,
# OpenRouter and a local Ollama all speak the OpenAI protocol, so this one
# setting reaches every one of them without a new adapter.
OPENAI_BASE_URL = os.environ.get("OPENAI_BASE_URL", "").strip()

# Shorthands so nobody has to remember an endpoint URL. SIM_OPENAI_COMPATIBLE
# accepts a key from this table or a full URL.
OPENAI_COMPATIBLE_HOSTS = {
    "openai": "",  # the default host
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai/",
    "groq": "https://api.groq.com/openai/v1",
    "cerebras": "https://api.cerebras.ai/v1",
    "openrouter": "https://openrouter.ai/api/v1",
    "ollama": "http://localhost:11434/v1",
}

_shorthand = os.environ.get("SIM_OPENAI_COMPATIBLE", "").strip().lower()
if _shorthand and not OPENAI_BASE_URL:
    OPENAI_BASE_URL = OPENAI_COMPATIBLE_HOSTS.get(_shorthand, _shorthand)

# Two models per provider. Assessment runs once per attempt and rewards
# capability; the requester chat runs on every message, where latency is what
# the learner actually feels, so it defaults to a faster tier.
_DEFAULT_MODELS = {
    "openai": {"assess": "gpt-5.6", "chat": "gpt-5.6-terra"},
    "anthropic": {"assess": "claude-opus-4-8", "chat": "claude-opus-4-8"},
}

# Suggested models per OpenAI-compatible host, used when SIM_MODEL is unset.
# Aliases are preferred over pinned versions: a pinned Gemini model was retired
# out from under this deployment within days of being configured.
_COMPATIBLE_DEFAULTS = {
    "gemini": "gemini-flash-latest",
    "groq": "llama-3.3-70b-versatile",
    "cerebras": "llama-3.3-70b",
    "openrouter": "google/gemini-flash-1.5",
}


def _default_model(kind: str) -> str:
    return _DEFAULT_MODELS.get(PROVIDER, _DEFAULT_MODELS["openai"])[kind]


MODEL = (os.environ.get("SIM_MODEL", "").strip()
         or _COMPATIBLE_DEFAULTS.get(_shorthand, "")
         or _default_model("assess"))

# On a non-OpenAI host the two-tier default is meaningless — "gpt-5.6-terra"
# does not exist on Gemini or a local Ollama — so fall back to one model for
# both jobs unless a chat model was named explicitly.
_chat = os.environ.get("SIM_CHAT_MODEL", "").strip()
if _chat:
    CHAT_MODEL = _chat
elif OPENAI_BASE_URL:
    CHAT_MODEL = MODEL
else:
    CHAT_MODEL = _default_model("chat")


def api_key() -> str:
    return OPENAI_API_KEY if PROVIDER == "openai" else ANTHROPIC_API_KEY


def host_label() -> str:
    """Which service is actually being called, for the startup banner."""
    if PROVIDER != "openai" or not OPENAI_BASE_URL:
        return PROVIDER
    for name, url in OPENAI_COMPATIBLE_HOSTS.items():
        if url and OPENAI_BASE_URL.rstrip("/") == url.rstrip("/"):
            return name
    return OPENAI_BASE_URL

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
