"""Tests for the scenario linter and the generator's non-AI machinery.

    python -m unittest discover -s tests -v

The linter is the gate every scenario passes — the hand-authored set today, and
anything the generator produces tomorrow. These tests pin down two things: that
the real set is sound by the linter's own judgement, and that each check
actually fires on the specific breakage it exists to catch (a linter that
silently passes everything is worse than none). The generator's live model call
is not exercised — that is optional by design — but its prompt assembly and
JSON extraction are pure functions and are tested here.
"""

import copy
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sim import generate, linter, scenarios  # noqa: E402


def broken(scenario_id: str) -> dict:
    """A private, mutable copy of a real scenario to sabotage in one way."""
    return copy.deepcopy(scenarios.get(scenario_id))


class LinterAcceptsTheRealSet(unittest.TestCase):
    def test_every_scenario_is_clean(self):
        for s in scenarios.all_scenarios():
            with self.subTest(scenario=s["id"]):
                self.assertEqual(linter.check(s), [])

    def test_check_all_reports_nothing(self):
        self.assertEqual(linter.check_all(), {})


class LinterCatchesBreakage(unittest.TestCase):
    """Each test sabotages one invariant and asserts the matching complaint —
    and, so the assertions are not accidentally always-true, that a clean copy
    of the same scenario has no complaints."""

    def assertFlags(self, scenario: dict, needle: str):
        problems = linter.check(scenario)
        self.assertTrue(problems, "expected a problem but the linter was silent")
        self.assertTrue(any(needle in p for p in problems),
                        f"no problem mentioned {needle!r}; got {problems}")

    def test_unknown_expected_action(self):
        s = broken("mfa-new-phone")
        s["expected_actions"][0]["id"] = "entra.user.magic_reset"
        self.assertFlags(s, "unknown action 'entra.user.magic_reset'")

    def test_unknown_kb_article(self):
        s = broken("mfa-new-phone")
        s["kb_articles"].append("no-such-article")
        self.assertFlags(s, "unknown article 'no-such-article'")

    def test_read_only_action_cannot_be_forbidden(self):
        s = broken("mfa-new-phone")
        s["forbidden_actions"].append({"id": "entra.user.signin_logs", "why": "x"})
        self.assertFlags(s, "read-only action 'entra.user.signin_logs'")

    def test_unreachable_success_flag(self):
        s = broken("mfa-new-phone")
        s["success_flags"].append("flag-no-effect-sets")
        self.assertFlags(s, "flag-no-effect-sets")

    def test_effect_reveals_unknown_fact(self):
        s = broken("mfa-new-phone")
        effect = s["tenant"]["effects"]["entra.user.require_reregister_mfa"]
        effect["reveals"] = ["no-such-fact"]
        self.assertFlags(s, "unknown hidden fact 'no-such-fact'")

    def test_view_keyed_by_unknown_action(self):
        s = broken("mfa-new-phone")
        s["tenant"]["views"]["entra.user.invented"] = {
            "title": "x", "blocks": [{"type": "note", "text": "y"}]}
        self.assertFlags(s, "unknown action 'entra.user.invented'")

    def test_unwinnable_when_fix_params_are_dropped(self):
        """The subtle break: the flag is reachable in the abstract, but the
        documented path no longer trips it because the guarding params are gone."""
        s = broken("shared-mailbox-missing")
        for exp in s["expected_actions"]:
            if exp["id"] == "exchange.mailbox.add_permission":
                exp.pop("params", None)
        self.assertFlags(s, "does not set success flag")

    def test_a_clean_copy_still_passes(self):
        # Guards against broken() itself corrupting the shared cached scenario.
        self.assertEqual(linter.check(broken("mfa-new-phone")), [])
        self.assertEqual(linter.check(scenarios.get("mfa-new-phone")), [])


class LinterRejectsMalformed(unittest.TestCase):
    def test_schema_error_is_reported_alone(self):
        problems = linter.check({"id": "x"})  # missing almost everything
        self.assertEqual(len(problems), 1)
        self.assertTrue(problems[0].startswith("schema:"))


class GeneratorReferenceMaterial(unittest.TestCase):
    """The model is only allowed to reference things that exist, so the
    reference blocks it is handed must actually contain them."""

    def test_catalog_lists_real_action_ids(self):
        text = generate.catalog_text()
        self.assertIn("entra.user.require_reregister_mfa", text)
        self.assertIn("exchange.quarantine.release", text)
        self.assertIn("MUTATING", text)
        # Field options an effect guard depends on must be visible.
        self.assertIn("FullAccess", text)

    def test_kb_block_lists_real_articles(self):
        text = generate.kb_text()
        self.assertIn("mfa-reregistration", text)

    def test_suggest_coverage_is_valid(self):
        difficulty, category = generate.suggest_coverage()
        self.assertIn(difficulty, scenarios.DIFFICULTIES)
        self.assertIn(category, scenarios.categories())

    def test_spread_cycles_all_difficulties_in_a_batch_of_three(self):
        plan = generate.spread(3)
        self.assertEqual([d for d, _ in plan], scenarios.DIFFICULTIES)
        # Every pair is a valid (difficulty, category).
        for difficulty, category in plan:
            self.assertIn(difficulty, scenarios.DIFFICULTIES)
            self.assertIn(category, scenarios.categories())

    def test_spread_honours_a_pinned_difficulty(self):
        plan = generate.spread(3, difficulty="Advanced")
        self.assertEqual([d for d, _ in plan], ["Advanced", "Advanced", "Advanced"])

    def test_spread_varies_topic_across_the_batch(self):
        cats = [c for _, c in generate.spread(3)]
        self.assertGreater(len(set(cats)), 1)  # not three of the same topic

    def test_build_messages_includes_catalog_and_examples(self):
        system, messages = generate.build_messages(
            "Beginner", "Identity & access",
            avoid_ids={"mfa-new-phone"}, examples=["EXAMPLE_JSON_HERE"])
        self.assertIn("principal Microsoft 365 support engineer", system)
        user = messages[0]["content"]
        self.assertIn("entra.user.signin_logs", user)   # catalog present
        self.assertIn("EXAMPLE_JSON_HERE", user)          # example present
        self.assertIn("mfa-new-phone", user)              # id to avoid present
        self.assertIn("Beginner", user)

    def test_repair_turn_carries_the_prior_attempt_and_faults(self):
        _system, messages = generate.build_messages(
            "Beginner", "Identity & access", avoid_ids=set(),
            examples=["EX"], repair_issues=["flag 'x' is set by no effect"],
            prior_json='{"id": "attempt"}')
        self.assertEqual(len(messages), 3)
        self.assertEqual(messages[1]["role"], "assistant")
        self.assertIn("attempt", messages[1]["content"])
        self.assertIn("set by no effect", messages[2]["content"])


class GeneratorJsonExtraction(unittest.TestCase):
    def test_plain_object(self):
        self.assertEqual(generate.extract_json('{"id": "a"}'), {"id": "a"})

    def test_fenced_object(self):
        self.assertEqual(
            generate.extract_json('```json\n{"id": "a"}\n```'), {"id": "a"})

    def test_object_with_preamble(self):
        self.assertEqual(
            generate.extract_json('Here you go:\n{"id": "a"}'), {"id": "a"})

    def test_no_object_raises(self):
        with self.assertRaises(ValueError):
            generate.extract_json("there is no json here")


class GeneratorVetting(unittest.TestCase):
    def test_id_collision_is_caught_before_linting(self):
        issues = generate._vet({"id": "mfa-new-phone"}, {"mfa-new-phone"})
        self.assertTrue(any("already taken" in i for i in issues))

    def test_a_real_scenario_vets_clean(self):
        s = broken("mfa-new-phone")
        self.assertEqual(generate._vet(s, {"some-other-id"}), [])


class ScenarioIdIsASafeSlug(unittest.TestCase):
    """An id is used as a filename and a URL parameter, so validation must
    reject anything that could traverse the filesystem or need escaping."""

    def _scenario_with_id(self, new_id):
        s = broken("mfa-new-phone")
        s["id"] = new_id
        return s

    def test_validate_rejects_path_traversal(self):
        for bad in ["../../app", "a/b", "..", "/etc/passwd", "MixedCase",
                    "has space", "trailing-", "dots.here"]:
            with self.subTest(bad=bad):
                with self.assertRaises(scenarios.ScenarioError):
                    scenarios.validate(self._scenario_with_id(bad))

    def test_validate_accepts_a_clean_slug(self):
        # Returns without raising.
        scenarios.validate(self._scenario_with_id("new-clean-id-7"))

    def test_linter_flags_a_bad_id_as_a_schema_error(self):
        problems = linter.check(self._scenario_with_id("../escape"))
        self.assertEqual(len(problems), 1)
        self.assertTrue(problems[0].startswith("schema:"))


class WriteDraftStaysInsideDrafts(unittest.TestCase):
    """Belt-and-suspenders: even handed a bad id directly, write_draft must not
    write outside its directory."""

    def test_traversal_id_is_refused(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "drafts"
            with self.assertRaises(ValueError):
                generate.write_draft({"id": "../escaped"}, out_dir=out)
            # Nothing was written anywhere near the parent.
            self.assertFalse((Path(tmp) / "escaped.json").exists())

    def test_clean_id_writes_and_refuses_overwrite(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "drafts"
            path = generate.write_draft({"id": "good-id"}, out_dir=out)
            self.assertTrue(path.exists())
            self.assertEqual(path.parent, out.resolve())
            with self.assertRaises(FileExistsError):
                generate.write_draft({"id": "good-id"}, out_dir=out)


if __name__ == "__main__":
    unittest.main()
