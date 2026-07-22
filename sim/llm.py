"""Provider-agnostic access to a chat model.

The simulator only ever needs one thing from a model: send a system prompt and
a conversation, optionally demand a JSON shape back, get text and a token
count. Everything provider-specific lives behind that one call, so switching
between OpenAI and Anthropic is an environment variable rather than a rewrite,
and the same scenario can be scored by both for comparison.

Neither SDK is required to run the simulator. If the selected provider's
package is missing, or the key is unset, `available()` returns False and the
caller falls back to the deterministic rubric.
"""

import json
import threading

from . import config


class LLMError(RuntimeError):
    """Any reason a completion could not be produced."""


class Refusal(LLMError):
    """The model declined the request. Not retryable with the same input."""


# Hosts that don't implement strict structured outputs reject the request in
# their own words. Match on what they all mention rather than on a status code,
# so a 400 about something genuinely wrong still surfaces.
_STRICT_SCHEMA_HINTS = (
    "json_schema", "response_format", "strict", "structured output",
    "not supported", "unsupported", "unrecognized",
)


def _rejects_strict_schema(exc: Exception) -> bool:
    message = str(exc).lower()
    return ("json_schema" in message or "response_format" in message
            or ("schema" in message
                and any(h in message for h in _STRICT_SCHEMA_HINTS)))


# --------------------------------------------------------------------------- #
#  Providers
# --------------------------------------------------------------------------- #
class _Provider:
    name = "none"
    package = None

    def __init__(self):
        self._client = None
        self._lock = threading.Lock()

    def sdk(self):
        raise NotImplementedError

    def installed(self) -> bool:
        return self.sdk() is not None

    def client(self):
        with self._lock:
            if self._client is None:
                self._client = self._build()
        return self._client

    def _build(self):
        raise NotImplementedError

    def complete(self, system, messages, schema=None, effort="medium",
                 max_tokens=4096, model=None):
        raise NotImplementedError


class _OpenAI(_Provider):
    name = "openai"
    package = "openai"

    def sdk(self):
        try:
            import openai
            return openai
        except ImportError:
            return None

    def _build(self):
        # A local runtime needs no credential, but the SDK insists on a
        # non-empty string, so send a placeholder.
        kwargs = {"api_key": config.OPENAI_API_KEY or "local"}
        if config.OPENAI_BASE_URL:
            kwargs["base_url"] = config.OPENAI_BASE_URL
        return self.sdk().OpenAI(**kwargs)

    def complete(self, system, messages, schema=None, effort="medium",
                 max_tokens=4096, model=None):
        payload = {
            "model": model or config.MODEL,
            "messages": [{"role": "system", "content": system}] + messages,
            "max_completion_tokens": max_tokens,
        }
        if schema is not None:
            # Strict structured outputs: the model is constrained to the schema
            # rather than merely asked for JSON, so parsing cannot fail on a
            # stray sentence before the object.
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "result", "schema": schema, "strict": True},
            }

        try:
            response = self.client().chat.completions.create(**payload)
        except Exception as exc:
            if schema is None or not _rejects_strict_schema(exc):
                raise
            # OpenAI-compatible hosts vary in how much of the structured-output
            # spec they implement. Fall back to plain JSON mode and describe the
            # shape in the prompt instead; callers read fields defensively, so a
            # near-miss degrades rather than breaks.
            payload["response_format"] = {"type": "json_object"}
            payload["messages"][0]["content"] = (
                system + "\n\nReply with a single JSON object matching this "
                "schema exactly, and nothing else:\n" + json.dumps(schema))
            response = self.client().chat.completions.create(**payload)

        choice = response.choices[0]

        # A refusal arrives as a populated `refusal` field, not an exception.
        refusal = getattr(choice.message, "refusal", None)
        if refusal:
            raise Refusal(refusal)
        if choice.finish_reason == "length":
            raise LLMError("The model hit the output limit before finishing.")

        usage = getattr(response, "usage", None)
        cached = 0
        details = getattr(usage, "prompt_tokens_details", None) if usage else None
        if details is not None:
            cached = getattr(details, "cached_tokens", 0) or 0

        return choice.message.content or "", {
            "input_tokens": getattr(usage, "prompt_tokens", 0) if usage else 0,
            "output_tokens": getattr(usage, "completion_tokens", 0) if usage else 0,
            "cached_input_tokens": cached,
        }


class _Anthropic(_Provider):
    name = "anthropic"
    package = "anthropic"

    def sdk(self):
        try:
            import anthropic
            return anthropic
        except ImportError:
            return None

    def _build(self):
        return self.sdk().Anthropic(api_key=config.ANTHROPIC_API_KEY)

    def complete(self, system, messages, schema=None, effort="medium",
                 max_tokens=4096, model=None):
        output_config = {"effort": effort}
        if schema is not None:
            output_config["format"] = {"type": "json_schema", "schema": schema}

        response = self.client().messages.create(
            model=model or config.MODEL,
            max_tokens=max_tokens,
            thinking={"type": "adaptive"},
            output_config=output_config,
            # The system prompt is identical on every call, so mark it for
            # caching. Short prompts fall below the minimum and simply will not
            # cache - check cached_input_tokens rather than assuming.
            system=[{"type": "text", "text": system,
                     "cache_control": {"type": "ephemeral"}}],
            messages=messages,
        )

        if response.stop_reason == "refusal":
            raise Refusal("The model declined this request.")

        text = ""
        for block in response.content:
            if block.type == "text":
                text = block.text
                break

        usage = getattr(response, "usage", None)
        return text, {
            "input_tokens": getattr(usage, "input_tokens", 0) if usage else 0,
            "output_tokens": getattr(usage, "output_tokens", 0) if usage else 0,
            "cached_input_tokens": getattr(usage, "cache_read_input_tokens", 0) if usage else 0,
        }


PROVIDERS = {p.name: p for p in (_OpenAI(), _Anthropic())}


def current() -> _Provider:
    provider = PROVIDERS.get(config.PROVIDER)
    if provider is None:
        raise LLMError(
            f"Unknown SIM_PROVIDER '{config.PROVIDER}'. "
            f"Choose one of: {', '.join(sorted(PROVIDERS))}.")
    return provider


# --------------------------------------------------------------------------- #
#  Public surface
# --------------------------------------------------------------------------- #
def local_runtime() -> bool:
    """A model served from this machine — no key required."""
    return (config.PROVIDER == "openai"
            and config.OPENAI_BASE_URL.startswith(("http://localhost",
                                                   "http://127.0.0.1")))


def available() -> bool:
    try:
        provider = current()
    except LLMError:
        return False
    if not provider.installed():
        return False
    return bool(config.api_key()) or local_runtime()


def status() -> dict:
    """Why the AI layer is or is not usable, phrased for a person to act on."""
    try:
        provider = current()
    except LLMError as exc:
        return {"ok": False, "reason": "bad-provider", "detail": str(exc)}

    key_var = "OPENAI_API_KEY" if provider.name == "openai" else "ANTHROPIC_API_KEY"
    if not config.api_key() and not local_runtime():
        return {"ok": False, "reason": "no-key",
                "detail": f"{key_var} is not set — assessment runs on the built-in "
                          "rubric and the requester chat is disabled."}
    if not provider.installed():
        return {"ok": False, "reason": "no-sdk",
                "detail": f"The {provider.package} package is not installed. "
                          f"Run: pip install -r requirements.txt"}
    return {"ok": True, "reason": "ready",
            "detail": f"{config.host_label()} — {config.MODEL} for assessment, "
                      f"{config.CHAT_MODEL} for the requester chat"}


def complete(system, messages, schema=None, effort="medium",
             max_tokens=4096, model=None):
    """Send one request. Returns (text, usage). Raises LLMError on failure."""
    if not available():
        raise LLMError(status()["detail"])
    try:
        return current().complete(system, messages, schema=schema, effort=effort,
                                  max_tokens=max_tokens, model=model)
    except Refusal:
        raise
    except LLMError:
        raise
    except Exception as exc:  # SDK-specific errors differ per provider
        raise LLMError(f"{config.PROVIDER} request failed: {exc}") from exc


def complete_json(system, messages, schema, effort="medium",
                  max_tokens=4096, model=None):
    """As `complete`, but parses the response against the requested schema."""
    text, usage = complete(system, messages, schema=schema, effort=effort,
                           max_tokens=max_tokens, model=model)
    try:
        return json.loads(text), usage
    except ValueError as exc:
        raise LLMError(f"Model returned unparseable JSON: {exc}") from exc
