"""Tests for the simulator engine.

Run with the standard library, no dependencies:

    python -m unittest discover -s tests -v

These cover the parts that must not drift as scenarios are added: the content
validates, the tenant engine records and mutates correctly, and the
deterministic grader rewards evidence-gathering and penalises reckless changes.
The AI layer is not exercised here — it is optional by design, and every path
through it falls back to the rubric these tests pin down.
"""

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sim import grading, kb, scenarios, tenant  # noqa: E402


class Row(dict):
    """Stand-in for a sqlite3.Row, which supports subscript access only."""


def action_rows(*action_ids):
    return [Row(action=a, console="", target="", outcome="", at="2026-07-22 09:00:00")
            for a in action_ids]


class ScenarioContentTests(unittest.TestCase):
    def setUp(self):
        self.scenarios = scenarios.all_scenarios()

    def test_scenarios_load(self):
        self.assertGreaterEqual(len(self.scenarios), 12)

    def test_ids_are_unique(self):
        ids = [s["id"] for s in self.scenarios]
        self.assertEqual(len(ids), len(set(ids)))

    def test_every_referenced_action_exists(self):
        for s in self.scenarios:
            for entry in s["expected_actions"] + s["forbidden_actions"]:
                with self.subTest(scenario=s["id"], action=entry["id"]):
                    self.assertIsNotNone(tenant.action(entry["id"]))
            for key in list(s["tenant"]["views"]) + list(s["tenant"]["effects"]):
                with self.subTest(scenario=s["id"], key=key):
                    self.assertIsNotNone(tenant.action(key))

    def test_every_referenced_article_exists(self):
        for s in self.scenarios:
            for article_id in s["kb_articles"]:
                with self.subTest(scenario=s["id"], article=article_id):
                    self.assertIsNotNone(kb.get(article_id))

    def test_success_flags_are_reachable(self):
        """A flag no effect can set would make the scenario unwinnable."""
        for s in self.scenarios:
            settable = {flag
                        for spec in s["tenant"]["effects"].values()
                        for variant in (spec if isinstance(spec, list) else [spec])
                        for flag in variant.get("sets_flags", [])}
            for flag in s["success_flags"]:
                with self.subTest(scenario=s["id"], flag=flag):
                    self.assertIn(flag, settable)

    def test_forbidden_actions_are_mutating(self):
        """Penalising a read-only lookup would teach the wrong lesson."""
        for s in self.scenarios:
            for entry in s["forbidden_actions"]:
                with self.subTest(scenario=s["id"], action=entry["id"]):
                    self.assertTrue(tenant.is_mutating(entry["id"]))

    def test_every_scenario_is_winnable_via_its_expected_actions(self):
        """Walking the documented path must satisfy every success flag.

        This is the check that catches a scenario whose fix effect is guarded by
        a parameter nobody recorded — the learner would be told the tenant is
        still broken with no way to discover why.
        """
        for s in self.scenarios:
            state = tenant.new_state()
            for exp in s["expected_actions"]:
                tenant.run(s, state, exp["id"], exp.get("params", {}))
            with self.subTest(scenario=s["id"]):
                self.assertEqual(set(s["success_flags"]) - set(state["flags"]), set())

    def test_no_action_raises_on_any_scenario(self):
        """Every console must survive being opened on every ticket."""
        for s in self.scenarios:
            state = tenant.new_state()
            for action_id, act in tenant.ACTIONS.items():
                params = {f["name"]: (f.get("options") or ["x"])[0]
                          for f in act.get("fields", [])}
                with self.subTest(scenario=s["id"], action=action_id):
                    view, _ = tenant.run(s, state, action_id, params)
                    self.assertTrue(view["title"])

    def test_validator_rejects_a_bad_block_type(self):
        broken = dict(scenarios.get("mfa-new-phone"))
        broken["tenant"] = {"views": {"entra.user.lookup":
                                      {"title": "x", "blocks": [{"type": "nope"}]}}}
        with self.assertRaises(scenarios.ScenarioError):
            scenarios.validate(broken, "broken.json")


class TenantEngineTests(unittest.TestCase):
    def setUp(self):
        self.scenario = scenarios.get("mfa-new-phone")
        self.state = tenant.new_state()

    def test_read_only_action_returns_scenario_data(self):
        view, outcome = tenant.run(self.scenario, self.state, "entra.user.signin_logs")
        self.assertIn("Sign-in logs", view["title"])
        self.assertEqual(self.state["flags"], [])
        self.assertFalse(outcome["mutating"])

    def test_unconfigured_action_returns_a_plausible_default(self):
        view, _ = tenant.run(self.scenario, self.state, "teams.external_access")
        self.assertEqual(view["blocks"][0]["type"], "note")
        self.assertIn("nothing", view["blocks"][0]["text"].lower())

    def test_mutating_action_sets_flag_and_replaces_view(self):
        before, _ = tenant.run(self.scenario, self.state, "entra.user.auth_methods")
        self.assertIn("Registered", str(before))

        _, outcome = tenant.run(self.scenario, self.state,
                                "entra.user.require_reregister_mfa")
        self.assertIn("mfa-reregistered", self.state["flags"])
        self.assertTrue(outcome["mutating"])

        after, _ = tenant.run(self.scenario, self.state, "entra.user.auth_methods")
        self.assertIn("Not registered", str(after))

    def test_effect_variants_are_selected_by_parameter(self):
        scenario = scenarios.get("shared-mailbox-missing")
        state = tenant.new_state()
        _, wrong = tenant.run(scenario, state, "exchange.mailbox.add_permission",
                              {"access": "SendAs", "automapping": "Disabled"})
        self.assertEqual(state["flags"], [])

        _, right = tenant.run(scenario, state, "exchange.mailbox.add_permission",
                              {"access": "FullAccess", "automapping": "Enabled"})
        self.assertIn("automapping-enabled", state["flags"])
        self.assertNotEqual(wrong["message"], right["message"])

    def test_unknown_action_raises(self):
        with self.assertRaises(KeyError):
            tenant.run(self.scenario, self.state, "entra.user.make_coffee")


class GradingTests(unittest.TestCase):
    def setUp(self):
        self.scenario = scenarios.get("mfa-new-phone")
        self.good_submission = {
            "diagnosis": "Sign-in logs show primary authentication succeeding and the "
                         "MFA challenge failing with 50074 and 500121. Registered "
                         "authentication methods show Microsoft Authenticator as the "
                         "only method, bound to a phone that has not responded since "
                         "the 19th. The password is not involved.",
            "root_cause": "Her only registered MFA method was Authenticator on the "
                          "phone she traded in, so the registration points at a device "
                          "she no longer has.",
            "resolution": "Verified her identity with a callback to the directory "
                          "number, then required MFA re-registration so she enrols "
                          "Authenticator on the new phone at next sign-in. Stayed on "
                          "the call while she enrolled and confirmed Outlook and Teams "
                          "opened before closing.",
            "customer_reply": "Hi Priya, sorry for the disruption. Your password was "
                              "fine — the problem was that your old phone held the app "
                              "that approves your sign-ins. I have reset that so you "
                              "can set it up on the new phone. Please let me know if "
                              "anything else asks you to sign in again.",
        }

    def score(self, actions, submission=None, flags=(), hints=0):
        return grading.score(
            self.scenario, action_rows(*actions),
            submission if submission is not None else self.good_submission,
            {"flags": list(flags)}, hints)

    def dimension(self, result, dim_id):
        return next(d["score"] for d in result["dimensions"] if d["id"] == dim_id)

    def test_thorough_attempt_scores_well(self):
        result = self.score(
            ["entra.user.lookup", "entra.user.signin_logs", "entra.user.auth_methods",
             "entra.user.require_reregister_mfa"],
            flags=["mfa-reregistered"])
        self.assertGreaterEqual(result["overall"], 85)
        self.assertEqual(result["verdict"], "Exceeds expectations")

    def test_empty_attempt_scores_badly(self):
        result = self.score([], submission={"diagnosis": "", "root_cause": "",
                                            "resolution": "", "customer_reply": ""})
        self.assertLess(result["overall"], 30)
        self.assertTrue(result["feedback"]["missed"])

    def test_forbidden_action_costs_safety(self):
        clean = self.score(["entra.user.signin_logs"])
        reckless = self.score(["entra.user.signin_logs", "entra.user.reset_password"])
        self.assertLess(self.dimension(reckless, "safety"),
                        self.dimension(clean, "safety"))
        self.assertTrue(any("reset password" in note.lower()
                            for note in reckless["feedback"]["notes"]))

    def test_changing_production_first_costs_safety(self):
        first = self.score(["entra.user.require_reregister_mfa",
                            "entra.user.signin_logs"])
        after = self.score(["entra.user.signin_logs",
                            "entra.user.require_reregister_mfa"])
        self.assertLess(self.dimension(first, "safety"),
                        self.dimension(after, "safety"))

    def test_unfixed_tenant_costs_remediation(self):
        unfixed = self.score(["entra.user.signin_logs", "entra.user.auth_methods"])
        fixed = self.score(["entra.user.signin_logs", "entra.user.auth_methods",
                            "entra.user.require_reregister_mfa"],
                           flags=["mfa-reregistered"])
        self.assertEqual(self.dimension(unfixed, "remediation"), 0)
        self.assertEqual(self.dimension(fixed, "remediation"), 5)

    def test_hints_reduce_the_score(self):
        base = self.score(["entra.user.signin_logs"], flags=["mfa-reregistered"])
        hinted = self.score(["entra.user.signin_logs"], flags=["mfa-reregistered"],
                            hints=2)
        self.assertAlmostEqual(base["overall"] - hinted["overall"], 6, places=1)

    def test_scoring_is_deterministic(self):
        actions = ["entra.user.lookup", "entra.user.signin_logs",
                   "entra.user.require_reregister_mfa"]
        first = self.score(actions, flags=["mfa-reregistered"])
        second = self.score(actions, flags=["mfa-reregistered"])
        self.assertEqual(first["overall"], second["overall"])
        self.assertEqual(first["dimensions"], second["dimensions"])

    def test_weights_sum_to_one_hundred(self):
        self.assertEqual(sum(d["weight"] for d in grading.DIMENSIONS), 100)


class AnalystProfileTests(unittest.TestCase):
    """The aggregate view behind the leaderboard's per-analyst feedback."""

    def attempt(self, overall, dims, missed=(), strengths=()):
        return Row(
            overall=overall,
            dimensions=json.dumps([
                {"id": k, "label": grading.DIMENSION_BY_ID[k]["label"],
                 "score": v, "weight": grading.DIMENSION_BY_ID[k]["weight"]}
                for k, v in dims.items()]),
            feedback=json.dumps({"missed": list(missed),
                                 "strengths": list(strengths)}))

    def test_empty_history(self):
        self.assertEqual(grading.profile([])["count"], 0)

    def test_identifies_weakest_and_strongest_dimensions(self):
        rows = [
            self.attempt(70, {"investigation": 5, "safety": 1, "root_cause": 4}),
            self.attempt(60, {"investigation": 4, "safety": 2, "root_cause": 4}),
        ]
        summary = grading.profile(rows)
        self.assertEqual(summary["count"], 2)
        self.assertEqual(summary["weakest"]["id"], "safety")
        self.assertEqual(summary["strongest"]["id"], "investigation")
        self.assertEqual(summary["weakest"]["average"], 1.5)
        self.assertEqual(summary["average"], 65.0)

    def test_recurring_gaps_need_more_than_one_occurrence(self):
        rows = [
            self.attempt(50, {"safety": 2},
                         missed=["Microsoft Entra ID → User properties: matters here",
                                 "One-off thing: only once"]),
            self.attempt(55, {"safety": 3},
                         missed=["Microsoft Entra ID → User properties: matters there"]),
        ]
        gaps = grading.profile(rows)["recurring_gaps"]
        self.assertEqual(len(gaps), 1)
        self.assertIn("User properties", gaps[0]["text"])
        self.assertEqual(gaps[0]["times"], 2)

    def test_trend_needs_four_attempts(self):
        few = [self.attempt(50, {"safety": 3}) for _ in range(3)]
        self.assertIn("not enough", grading.profile(few)["trend"])

    def test_trend_detects_improvement(self):
        # Rows arrive newest-first, so the strong scores lead.
        rows = ([self.attempt(90, {"safety": 5}) for _ in range(2)] +
                [self.attempt(50, {"safety": 2}) for _ in range(2)])
        self.assertIn("improving", grading.profile(rows)["trend"])

    def test_trend_detects_slipping(self):
        rows = ([self.attempt(50, {"safety": 2}) for _ in range(2)] +
                [self.attempt(90, {"safety": 5}) for _ in range(2)])
        self.assertIn("slipping", grading.profile(rows)["trend"])

    def test_headline_names_the_weak_dimension(self):
        rows = [self.attempt(60, {"investigation": 5, "safety": 1})]
        self.assertIn("safety", grading.profile(rows)["headline"].lower())


class KnowledgeBaseTests(unittest.TestCase):
    def test_articles_load_with_metadata(self):
        articles = kb.all_articles()
        self.assertGreaterEqual(len(articles), 20)
        for article in articles:
            with self.subTest(article=article["id"]):
                self.assertTrue(article["title"])
                self.assertTrue(article["summary"])
                self.assertTrue(article["body"].strip())

    def test_search_ranks_title_matches_first(self):
        results = kb.search("quarantine")
        self.assertTrue(results)
        self.assertIn("quarantine", results[0]["title"].lower())

    def test_search_with_no_match_is_empty(self):
        self.assertEqual(kb.search("zzzznothing"), [])

    def test_markdown_escapes_html(self):
        rendered = kb.render("A <script>alert(1)</script> tag")
        self.assertNotIn("<script>", rendered)
        self.assertIn("&lt;script&gt;", rendered)

    def test_markdown_renders_structure(self):
        rendered = kb.render("# Heading\n\n- one\n- two\n\n```\ncode\n```")
        self.assertIn("<h2>Heading</h2>", rendered)
        self.assertIn("<li>one</li>", rendered)
        self.assertIn("<pre><code>code</code></pre>", rendered)


if __name__ == "__main__":
    unittest.main()
