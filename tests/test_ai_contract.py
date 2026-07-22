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
