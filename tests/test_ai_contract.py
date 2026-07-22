"""Contract tests for the AI layer, using a stub client.

The AI layer is optional, so on most machines it never runs — which is exactly
how a malformed request payload survives to production. These tests exercise the
request-building and response-merging code with a stub in place of the SDK, so
the shape of the call is pinned even when no API key is present.

They assert the parameters the Messages API actually requires for this model
(adaptive thinking, effort and structured output under `output_config`, a cached
system block) and that every failure path falls back to the rubric.
"""

import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sim import ai, grading, scenarios  # noqa: E402
from test_simulator import Row, action_rows  # noqa: E402


class StubResponse:
    def __init__(self, text, stop_reason="end_turn"):
        block = mock.Mock()
        block.type = "text"
        block.text = text
        self.content = [block]
        self.stop_reason = stop_reason
        self.usage = mock.Mock(input_tokens=1200, output_tokens=340,
                               cache_read_input_tokens=0,
                               cache_creation_input_tokens=1100)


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


class AssessmentContractTests(unittest.TestCase):
    def setUp(self):
        self.scenario = scenarios.get("mfa-new-phone")
        self.submission = {"diagnosis": "d", "root_cause": "r",
                           "resolution": "res", "customer_reply": "reply"}
        self.rubric = grading.score(
            self.scenario, action_rows("entra.user.signin_logs"),
            self.submission, {"flags": ["mfa-reregistered"]}, 0)

    def call(self, response=None):
        client = mock.Mock()
        client.messages.create.return_value = response or StubResponse(ASSESSMENT_JSON)
        with mock.patch.object(ai, "_get_client", return_value=client), \
             mock.patch.object(ai, "check_budget"), mock.patch.object(ai, "_record"):
            result = ai.assess(
                self.scenario, action_rows("entra.user.signin_logs"),
                [Row(role="learner", body="What phone do you use?")],
                self.submission, self.rubric, attempt_id=1, ip="127.0.0.1",
                minutes=12.0, hints_used=0)
        return result, client.messages.create.call_args.kwargs

    def test_request_uses_the_documented_parameters(self):
        _, kwargs = self.call()
        self.assertEqual(kwargs["model"], "claude-opus-4-8")
        self.assertEqual(kwargs["thinking"], {"type": "adaptive"})
        self.assertEqual(kwargs["output_config"]["effort"], "high")
        self.assertEqual(kwargs["output_config"]["format"]["type"], "json_schema")
        # Removed on this model family — sending either returns a 400.
        self.assertNotIn("temperature", kwargs)
        self.assertNotIn("budget_tokens", str(kwargs["thinking"]))

    def test_system_prompt_is_cached_and_stable(self):
        _, kwargs = self.call()
        system = kwargs["system"][0]
        self.assertEqual(system["cache_control"], {"type": "ephemeral"})
        # The cached block must not carry per-request content, or it never hits.
        self.assertNotIn("127.0.0.1", system["text"])
        self.assertNotIn("Priya", system["text"])

    def test_ground_truth_reaches_the_model(self):
        _, kwargs = self.call()
        turn = kwargs["messages"][0]["content"]
        self.assertIn(self.scenario["root_cause"], turn)
        self.assertIn("ACTION LOG", turn)
        self.assertIn("Sign-in logs", turn)

    def test_scores_blend_rubric_and_reviewer(self):
        result, _ = self.call()
        self.assertEqual(result["source"], "ai")
        for dim in result["dimensions"]:
            self.assertEqual(dim["score"],
                             round((dim["rubric_score"] + dim["ai_score"]) / 2, 1))
        self.assertTrue(0 <= result["overall"] <= 100)
        self.assertEqual(result["usage"]["cache_creation_input_tokens"], 1100)

    def test_out_of_range_reviewer_scores_are_clamped(self):
        response = StubResponse(ASSESSMENT_JSON.replace('"score": 5', '"score": 12'))
        result, _ = self.call(response)
        for dim in result["dimensions"]:
            self.assertLessEqual(dim["score"], 5)

    def test_refusal_is_raised_as_unavailable(self):
        with self.assertRaises(ai.AIUnavailable):
            self.call(StubResponse("", stop_reason="refusal"))

    def test_budget_cap_blocks_further_calls(self):
        ai._calls_by_attempt.clear()
        ai._calls_by_ip.clear()
        ai._calls_by_attempt[99] = ai.config.MAX_AI_CALLS_PER_ATTEMPT
        with self.assertRaises(ai.AIUnavailable):
            ai.check_budget(99, "127.0.0.1")
        ai._calls_by_attempt.clear()


class RoleplayContractTests(unittest.TestCase):
    def test_reply_uses_low_effort_and_filters_unknown_facts(self):
        scenario = scenarios.get("mfa-new-phone")
        client = mock.Mock()
        client.messages.create.return_value = StubResponse(
            '{"reply": "I did get a new phone on Tuesday.",'
            ' "revealed": ["new-phone", "not-a-real-fact"]}')
        with mock.patch.object(ai, "_get_client", return_value=client), \
             mock.patch.object(ai, "check_budget"), mock.patch.object(ai, "_record"):
            reply, fresh = ai.reply_as_user(
                scenario, [], "Have you changed your phone recently?", [],
                attempt_id=1, ip="127.0.0.1", minutes=8.0)

        kwargs = client.messages.create.call_args.kwargs
        self.assertEqual(kwargs["output_config"]["effort"], "low")
        self.assertIn("new-phone", kwargs["system"][0]["text"])
        self.assertIn("I did get a new phone", reply)
        # A fact the scenario does not define must never be marked revealed.
        self.assertEqual(fresh, ["new-phone"])

    def test_already_revealed_facts_are_not_repeated(self):
        scenario = scenarios.get("mfa-new-phone")
        client = mock.Mock()
        client.messages.create.return_value = StubResponse(
            '{"reply": "Yes, as I said.", "revealed": ["new-phone"]}')
        with mock.patch.object(ai, "_get_client", return_value=client), \
             mock.patch.object(ai, "check_budget"), mock.patch.object(ai, "_record"):
            _, fresh = ai.reply_as_user(scenario, [], "And the phone?", ["new-phone"],
                                        attempt_id=1, ip="127.0.0.1", minutes=9.0)
        self.assertEqual(fresh, [])


class OfflineBehaviourTests(unittest.TestCase):
    def test_status_explains_a_missing_key(self):
        with mock.patch.object(ai.config, "ANTHROPIC_API_KEY", ""):
            status = ai.status()
        self.assertFalse(status["ok"])
        self.assertIn("rubric", status["detail"])

    def test_static_hints_cover_every_scenario(self):
        for scenario in scenarios.all_scenarios():
            with self.subTest(scenario=scenario["id"]):
                self.assertTrue(ai.static_hint(scenario, 0))
                # Asking past the end must clamp rather than raise.
                self.assertTrue(ai.static_hint(scenario, 99))


if __name__ == "__main__":
    unittest.main()
