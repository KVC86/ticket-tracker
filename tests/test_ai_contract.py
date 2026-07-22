"""Contract tests for the AI layer, using stub clients.

The AI layer is optional, so on most machines it never runs — which is exactly
how a malformed request payload survives to production. These tests exercise
request-building and response-handling with a stub in place of each SDK, so the
shape of the call is pinned for both providers even with no API key present.

They assert the parameters each provider's API actually requires (OpenAI's
strict `json_schema` response format; Anthropic's `output_config` and cached
system block) and that every failure path falls back to the rubric.
"""

import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sim import ai, config, grading, llm, scenarios  # noqa: E402
from test_simulator import Row, action_rows  # noqa: E402

ASSESSMENT_JSON = """{
  "dimensions": [
    {"id": "investigation", "score": 4, "comment": "Pulled the sign-in logs first."},
    {"id": "root_cause", "score": 5, "comment": "Named the stale registration."},
    {"id": "remediation", "score": 5, "comment": "Cleared it and verified."},
    {"id": "safety", "score": 5, "comment": "No unnecessary changes."},
    {"id": "documentation", "score": 3, "comment": "Notes are thin on verification."},
    {"id": "communication", "score": 4, "comment": "Clear and jargon-free."}
  ],
  "summary": "Worked cleanly.",
  "strengths": ["Read the failure codes."],
  "missed": ["Did not check licensing."],
  "senior_approach": "Logs, methods, re-register, verify.",
  "next_steps": ["Practise identity verification."]
}"""


# --------------------------------------------------------------------------- #
#  Stub SDKs
# --------------------------------------------------------------------------- #
def openai_stub(content=ASSESSMENT_JSON, refusal=None, finish_reason="stop"):
    """Mimics the shape openai returns, including the refusal field."""
    message = mock.Mock(content=content, refusal=refusal)
    choice = mock.Mock(message=message, finish_reason=finish_reason)
    usage = mock.Mock(prompt_tokens=1200, completion_tokens=340,
                      prompt_tokens_details=mock.Mock(cached_tokens=900))
    client = mock.Mock()
    client.chat.completions.create.return_value = mock.Mock(
        choices=[choice], usage=usage)
    return client


def anthropic_stub(content=ASSESSMENT_JSON, stop_reason="end_turn"):
    block = mock.Mock()
    block.type = "text"
    block.text = content
    client = mock.Mock()
    client.messages.create.return_value = mock.Mock(
        content=[block], stop_reason=stop_reason,
        usage=mock.Mock(input_tokens=1200, output_tokens=340,
                        cache_read_input_tokens=900))
    return client


class ProviderCase(unittest.TestCase):
    """Runs a call against a stubbed provider and captures the request kwargs."""

    provider = "openai"

    def run_assess(self, client=None, provider=None):
        provider = provider or self.provider
        client = client or (openai_stub() if provider == "openai" else anthropic_stub())
        scenario = scenarios.get("mfa-new-phone")
        submission = {"diagnosis": "d", "root_cause": "r",
                      "resolution": "res", "customer_reply": "reply"}
        rubric = grading.score(scenario, action_rows("entra.user.signin_logs"),
                               submission, {"flags": ["mfa-reregistered"]}, 0)

        target = llm.PROVIDERS[provider]
        with mock.patch.object(config, "PROVIDER", provider), \
             mock.patch.object(config, "OPENAI_API_KEY", "sk-test"), \
             mock.patch.object(config, "ANTHROPIC_API_KEY", "sk-test"), \
             mock.patch.object(target, "installed", return_value=True), \
             mock.patch.object(target, "client", return_value=client), \
             mock.patch.object(ai, "check_budget"), mock.patch.object(ai, "_record"):
            result = ai.assess(
                scenario, action_rows("entra.user.signin_logs"),
                [Row(role="learner", body="What phone do you use?")],
                submission, rubric, attempt_id=1, ip="127.0.0.1",
                minutes=12.0, hints_used=0)

        call = (client.chat.completions.create if provider == "openai"
                else client.messages.create)
        return result, call.call_args.kwargs


class OpenAIContractTests(ProviderCase):
    provider = "openai"

    def test_request_shape(self):
        _, kwargs = self.run_assess()
        self.assertEqual(kwargs["model"], config.MODEL)
        self.assertEqual(kwargs["messages"][0]["role"], "system")
        fmt = kwargs["response_format"]
        self.assertEqual(fmt["type"], "json_schema")
        # Strict mode is what guarantees the response parses.
        self.assertTrue(fmt["json_schema"]["strict"])
        self.assertIs(fmt["json_schema"]["schema"]["additionalProperties"], False)
        # `max_tokens` was replaced by `max_completion_tokens`.
        self.assertIn("max_completion_tokens", kwargs)
        self.assertNotIn("max_tokens", kwargs)

    def test_schema_satisfies_strict_mode(self):
        """Strict mode requires every property listed in `required`."""
        for schema in (ai._ASSESSMENT_SCHEMA, ai._CHAT_SCHEMA):
            with self.subTest(schema=schema.get("title", "schema")):
                self.assertIs(schema["additionalProperties"], False)
                self.assertEqual(set(schema["required"]),
                                 set(schema["properties"]))

    def test_ground_truth_reaches_the_model(self):
        scenario = scenarios.get("mfa-new-phone")
        _, kwargs = self.run_assess()
        turn = kwargs["messages"][1]["content"]
        self.assertIn(scenario["root_cause"], turn)
        self.assertIn("ACTION LOG", turn)

    def test_refusal_is_raised(self):
        client = openai_stub(content=None, refusal="I can't help with that.")
        with self.assertRaises(llm.Refusal):
            self.run_assess(client)

    def test_truncated_response_is_an_error(self):
        with self.assertRaises(llm.LLMError):
            self.run_assess(openai_stub(finish_reason="length"))

    def test_usage_is_normalised(self):
        result, _ = self.run_assess()
        self.assertEqual(result["usage"]["input_tokens"], 1200)
        self.assertEqual(result["usage"]["cached_input_tokens"], 900)


class AnthropicContractTests(ProviderCase):
    provider = "anthropic"

    def test_request_shape(self):
        _, kwargs = self.run_assess()
        self.assertEqual(kwargs["thinking"], {"type": "adaptive"})
        self.assertEqual(kwargs["output_config"]["effort"], "high")
        self.assertEqual(kwargs["output_config"]["format"]["type"], "json_schema")
        # Removed on this model family — sending either returns a 400.
        self.assertNotIn("temperature", kwargs)
        self.assertNotIn("budget_tokens", str(kwargs["thinking"]))

    def test_system_prompt_is_cached_and_stable(self):
        _, kwargs = self.run_assess()
        system = kwargs["system"][0]
        self.assertEqual(system["cache_control"], {"type": "ephemeral"})
        # Per-request content in a cached block means it never hits.
        self.assertNotIn("127.0.0.1", system["text"])
        self.assertNotIn("Priya", system["text"])

    def test_refusal_is_raised(self):
        with self.assertRaises(llm.Refusal):
            self.run_assess(anthropic_stub(stop_reason="refusal"))


class BlendingTests(ProviderCase):
    def test_scores_blend_rubric_and_reviewer(self):
        result, _ = self.run_assess()
        self.assertEqual(result["source"], "ai")
        for dim in result["dimensions"]:
            self.assertEqual(dim["score"],
                             round((dim["rubric_score"] + dim["ai_score"]) / 2, 1))
        self.assertTrue(0 <= result["overall"] <= 100)

    def test_out_of_range_reviewer_scores_are_clamped(self):
        client = openai_stub(ASSESSMENT_JSON.replace('"score": 5', '"score": 12'))
        result, _ = self.run_assess(client)
        for dim in result["dimensions"]:
            self.assertLessEqual(dim["score"], 5)

    def test_unparseable_json_is_an_error(self):
        with self.assertRaises(llm.LLMError):
            self.run_assess(openai_stub("not json at all"))


class RoleplayTests(unittest.TestCase):
    def reply(self, content, revealed=()):
        scenario = scenarios.get("mfa-new-phone")
        client = openai_stub(content)
        target = llm.PROVIDERS["openai"]
        with mock.patch.object(config, "PROVIDER", "openai"), \
             mock.patch.object(config, "OPENAI_API_KEY", "sk-test"), \
             mock.patch.object(target, "installed", return_value=True), \
             mock.patch.object(target, "client", return_value=client), \
             mock.patch.object(ai, "check_budget"), mock.patch.object(ai, "_record"):
            out = ai.reply_as_user(scenario, [], "Have you changed your phone?",
                                   list(revealed), attempt_id=1, ip="127.0.0.1",
                                   minutes=8.0)
        return out, client.chat.completions.create.call_args.kwargs

    def test_uses_the_faster_chat_model(self):
        _, kwargs = self.reply('{"reply": "hi", "revealed": []}')
        self.assertEqual(kwargs["model"], config.CHAT_MODEL)

    def test_hidden_facts_reach_the_persona(self):
        _, kwargs = self.reply('{"reply": "hi", "revealed": []}')
        self.assertIn("new-phone", kwargs["messages"][0]["content"])

    def test_unknown_fact_ids_are_filtered(self):
        (reply, fresh), _ = self.reply(
            '{"reply": "I got a new phone Tuesday.",'
            ' "revealed": ["new-phone", "not-a-real-fact"]}')
        self.assertEqual(fresh, ["new-phone"])
        self.assertIn("new phone", reply)

    def test_already_revealed_facts_are_not_repeated(self):
        (_, fresh), _ = self.reply(
            '{"reply": "As I said.", "revealed": ["new-phone"]}',
            revealed=["new-phone"])
        self.assertEqual(fresh, [])


class OpenAICompatibleHostTests(unittest.TestCase):
    """Gemini, Groq, Cerebras, OpenRouter and Ollama all speak this protocol."""

    def reload(self, **env):
        """Re-import config under a given environment and return both modules."""
        import importlib
        import os
        keys = ["OPENAI_API_KEY", "OPENAI_BASE_URL", "SIM_OPENAI_COMPATIBLE",
                "SIM_MODEL", "SIM_CHAT_MODEL", "SIM_PROVIDER"]
        saved = {k: os.environ.get(k) for k in keys}
        try:
            for k in keys:
                os.environ.pop(k, None)
            os.environ.update(env)
            importlib.reload(config)
            importlib.reload(llm)
            return config, llm
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def tearDown(self):
        self.reload()  # restore module state for other test classes

    def test_shorthands_resolve_to_endpoints(self):
        for name in ("gemini", "groq", "cerebras", "openrouter", "ollama"):
            with self.subTest(host=name):
                cfg, _ = self.reload(SIM_OPENAI_COMPATIBLE=name, OPENAI_API_KEY="k")
                self.assertTrue(cfg.OPENAI_BASE_URL.startswith("http"))
                self.assertEqual(cfg.host_label(), name)

    def test_a_full_url_is_accepted_as_is(self):
        cfg, _ = self.reload(SIM_OPENAI_COMPATIBLE="https://my.host/v1",
                             OPENAI_API_KEY="k")
        self.assertEqual(cfg.OPENAI_BASE_URL, "https://my.host/v1")

    def test_base_url_reaches_the_sdk(self):
        cfg, mod = self.reload(SIM_OPENAI_COMPATIBLE="gemini", OPENAI_API_KEY="k")
        sdk = mock.Mock()
        with mock.patch.object(mod.PROVIDERS["openai"], "sdk", return_value=sdk):
            mod.PROVIDERS["openai"]._build()
        self.assertEqual(sdk.OpenAI.call_args.kwargs["base_url"],
                         cfg.OPENAI_COMPATIBLE_HOSTS["gemini"])

    def test_custom_host_uses_one_model_for_both_jobs(self):
        """gpt-5.6-terra does not exist on Gemini; defaulting to it would 404."""
        cfg, _ = self.reload(SIM_OPENAI_COMPATIBLE="gemini", OPENAI_API_KEY="k",
                             SIM_MODEL="gemini-2.5-flash")
        self.assertEqual(cfg.MODEL, cfg.CHAT_MODEL)

    def test_explicit_chat_model_still_wins(self):
        cfg, _ = self.reload(SIM_OPENAI_COMPATIBLE="groq", OPENAI_API_KEY="k",
                             SIM_MODEL="a", SIM_CHAT_MODEL="b")
        self.assertEqual((cfg.MODEL, cfg.CHAT_MODEL), ("a", "b"))

    def test_local_runtime_needs_no_key(self):
        cfg, mod = self.reload(SIM_OPENAI_COMPATIBLE="ollama", SIM_MODEL="qwen2.5")
        self.assertTrue(mod.local_runtime())
        with mock.patch.object(mod.PROVIDERS["openai"], "installed", return_value=True):
            self.assertTrue(mod.available())
            self.assertTrue(mod.status()["ok"])

    def test_remote_host_still_requires_a_key(self):
        _, mod = self.reload(SIM_OPENAI_COMPATIBLE="gemini")
        with mock.patch.object(mod.PROVIDERS["openai"], "installed", return_value=True):
            self.assertFalse(mod.available())

    def test_strict_schema_rejection_falls_back_to_json_mode(self):
        """Hosts that don't implement strict schemas must not break assessment."""
        cfg, mod = self.reload(SIM_OPENAI_COMPATIBLE="gemini", OPENAI_API_KEY="k",
                               SIM_MODEL="gemini-2.5-flash")
        client = mock.Mock()
        good = openai_stub('{"reply": "ok", "revealed": []}')
        client.chat.completions.create.side_effect = [
            Exception("400 Invalid value: 'json_schema' is not supported"),
            good.chat.completions.create.return_value,
        ]
        with mock.patch.object(mod.PROVIDERS["openai"], "installed", return_value=True), \
             mock.patch.object(mod.PROVIDERS["openai"], "client", return_value=client):
            data, _ = mod.complete_json("sys", [{"role": "user", "content": "hi"}],
                                        schema=ai._CHAT_SCHEMA)

        self.assertEqual(data["reply"], "ok")
        self.assertEqual(client.chat.completions.create.call_count, 2)
        first, second = client.chat.completions.create.call_args_list
        self.assertEqual(first.kwargs["response_format"]["type"], "json_schema")
        # The retry drops to plain JSON mode and puts the shape in the prompt.
        self.assertEqual(second.kwargs["response_format"], {"type": "json_object"})
        self.assertIn("revealed", second.kwargs["messages"][0]["content"])

    def test_unrelated_errors_are_not_retried(self):
        _, mod = self.reload(SIM_OPENAI_COMPATIBLE="gemini", OPENAI_API_KEY="k")
        client = mock.Mock()
        client.chat.completions.create.side_effect = Exception("429 rate limit")
        with mock.patch.object(mod.PROVIDERS["openai"], "installed", return_value=True), \
             mock.patch.object(mod.PROVIDERS["openai"], "client", return_value=client):
            with self.assertRaises(mod.LLMError):
                mod.complete_json("sys", [{"role": "user", "content": "hi"}],
                                  schema=ai._CHAT_SCHEMA)
        self.assertEqual(client.chat.completions.create.call_count, 1)


class UserFacingMessageTests(unittest.TestCase):
    """The UI must never name a provider the app is not configured to use."""

    def test_no_key_name_is_hardcoded_in_the_ui(self):
        import re
        from pathlib import Path
        render_src = Path(__file__).resolve().parent.parent / "sim" / "render.py"
        source = render_src.read_text(encoding="utf-8")
        for name in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "claude", "gpt-"):
            with self.subTest(term=name):
                self.assertNotIn(name, source,
                                 f"render.py names '{name}' directly; the "
                                 "provider layer should word this instead")
        self.assertIsNone(re.search(r"\banthropic\b", source, re.I))

    def test_chat_tab_shows_the_configured_provider(self):
        from sim import render
        scenario = scenarios.get("mailbox-full-send-blocked")
        attempt = Row(id=1, ticket_no="INC-000001", started_at="2026-07-22 09:00:00",
                      hints_used=0)

        for provider, expected in (("openai", "OPENAI_API_KEY"),
                                   ("anthropic", "ANTHROPIC_API_KEY")):
            with self.subTest(provider=provider):
                with mock.patch.object(config, "PROVIDER", provider), \
                     mock.patch.object(config, "OPENAI_API_KEY", ""), \
                     mock.patch.object(config, "ANTHROPIC_API_KEY", ""):
                    html = render._tab_chat(scenario, attempt, [], llm.status())
                self.assertIn(expected, html)
                other = ("ANTHROPIC_API_KEY" if provider == "openai"
                         else "OPENAI_API_KEY")
                self.assertNotIn(other, html)

    def test_chat_tab_shows_the_composer_when_ready(self):
        from sim import render
        scenario = scenarios.get("mailbox-full-send-blocked")
        attempt = Row(id=1, ticket_no="INC-000001", started_at="2026-07-22 09:00:00",
                      hints_used=0)
        html = render._tab_chat(scenario, attempt, [], {"ok": True, "detail": "ready"})
        self.assertIn('id="chat-form"', html)


class AccessCodeTests(unittest.TestCase):
    """The gate and the field it needs must exist together.

    They did not, once: SIM_ACCESS_CODE was enforced server-side while the
    start form had no input for it, which locked every learner out of a live
    deployment with no way in.
    """

    def start_page(self, code):
        from sim import render
        with mock.patch.object(config, "ACCESS_CODE", code):
            return render.render_start({"learner": None, "ai": {"ok": True}})

    def test_field_appears_when_a_code_is_set(self):
        html = self.start_page("SECRET123")
        self.assertIn('name="code"', html)
        self.assertIn("Access code", html)
        # Never render the code itself into the page.
        self.assertNotIn("SECRET123", html)

    def test_no_field_when_no_code_is_set(self):
        self.assertNotIn('name="code"', self.start_page(""))

    def invite_page(self, code, invite):
        from sim import render
        with mock.patch.object(config, "ACCESS_CODE", code):
            return render.render_start({"learner": None, "ai": {"ok": True}},
                                       invite=invite)

    def test_invite_link_hides_the_field(self):
        html = self.invite_page("SECRET123", "SECRET123")
        self.assertIn('type="hidden" name="code"', html)
        self.assertIn("invite link", html)
        # The visible input must be gone — that is the whole point.
        self.assertNotIn('id="code"', html)

    def test_wrong_invite_code_still_asks(self):
        html = self.invite_page("SECRET123", "guessed")
        self.assertIn('id="code"', html)
        self.assertNotIn('type="hidden" name="code"', html)
        # A guess must never be echoed back into the form.
        self.assertNotIn("guessed", html)

    def test_invite_is_ignored_when_no_code_is_configured(self):
        html = self.invite_page("", "anything")
        self.assertNotIn('name="code"', html)

    def test_gate_and_field_agree(self):
        """Whatever the handler checks, the form must offer."""
        from pathlib import Path
        http_src = (Path(__file__).resolve().parent.parent
                    / "sim" / "http.py").read_text(encoding="utf-8")
        gated = 'config.ACCESS_CODE and self.field(fields, "code")' in http_src
        self.assertTrue(gated, "the /start handler no longer checks the code")
        self.assertIn('name="code"', self.start_page("X"))


class OfflineBehaviourTests(unittest.TestCase):
    def test_missing_key_names_the_right_variable(self):
        for provider, var in (("openai", "OPENAI_API_KEY"),
                              ("anthropic", "ANTHROPIC_API_KEY")):
            with self.subTest(provider=provider):
                with mock.patch.object(config, "PROVIDER", provider), \
                     mock.patch.object(config, "OPENAI_API_KEY", ""), \
                     mock.patch.object(config, "ANTHROPIC_API_KEY", ""):
                    status = llm.status()
                self.assertFalse(status["ok"])
                self.assertIn(var, status["detail"])
                self.assertIn("rubric", status["detail"])

    def test_unknown_provider_is_reported_not_raised(self):
        with mock.patch.object(config, "PROVIDER", "gemini"):
            status = llm.status()
            self.assertFalse(status["ok"])
            self.assertIn("gemini", status["detail"])
            self.assertFalse(llm.available())

    def test_missing_sdk_is_reported(self):
        target = llm.PROVIDERS["openai"]
        with mock.patch.object(config, "PROVIDER", "openai"), \
             mock.patch.object(config, "OPENAI_API_KEY", "sk-test"), \
             mock.patch.object(target, "installed", return_value=False):
            status = llm.status()
        self.assertFalse(status["ok"])
        self.assertIn("pip install", status["detail"])

    def test_budget_cap_blocks_further_calls(self):
        ai._calls_by_attempt.clear()
        ai._calls_by_ip.clear()
        ai._calls_by_attempt[99] = config.MAX_AI_CALLS_PER_ATTEMPT
        with self.assertRaises(ai.AIUnavailable):
            ai.check_budget(99, "127.0.0.1")
        ai._calls_by_attempt.clear()

    def test_static_hints_cover_every_scenario(self):
        for scenario in scenarios.all_scenarios():
            with self.subTest(scenario=scenario["id"]):
                self.assertTrue(ai.static_hint(scenario, 0))
                self.assertTrue(ai.static_hint(scenario, 99))


if __name__ == "__main__":
    unittest.main()
