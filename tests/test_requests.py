"""Repairs that need an observation of the original."""
import unittest

from portkit.project import Project
from portkit.verification import state

try:
    from . import test_shared, test_verification
except ImportError:
    import test_shared
    import test_verification
plan, verdict = test_verification.plan, test_verification.verdict
WANT = "RNG state at 3400 ms on scn01"


def blocked(evidence=WANT, handoff=()):
    return dict(outcome="blocked", summary="Cause unknown", edits=[], handoff=list(handoff), evidence=evidence)


class RequestTests(unittest.TestCase):
    def setUp(self):
        base = test_shared.SharedTests("setUp")
        base.setUp()
        self.addCleanup(base.doCleanups)
        self.base, self.root, self.p, self.db = base, base.root, base.p, base.db
        self.p.config["verification"]["prober"] = "experiment"
        (self.root / "count").write_text("0")

    def test_profile_refuses_unknown_settings(self):
        profile = self.root / ".port/profile.toml"
        text = profile.read_text()
        for bad in ('[efforts]\nplanner="high"', '[models]\nplan=3', '[efforts]\nplan=""'):
            profile.write_text(text + "\n" + bad)
            with self.assertRaisesRegex(ValueError, "Invalid (models|efforts)", msg=bad):
                Project(self.root)

    def test_repair_request_reaches_the_planner_and_the_repair_continues(self):
        case = self.base.run_with(
            dict(plan(), gaps=[]), verdict("repair"), blocked(), dict(plan(test="better"), gaps=[]),
            verdict("repair"), test_shared.fix(("count", "0", "1")), verdict())
        self.assertEqual(self.base.calls, ["plan", "review", "implementation", "plan", "review",
                                           "implementation", "review"])
        self.assertIn(WANT, self.base.briefs[3]["context"]["missing"])
        self.assertEqual(case["status"], "verified")
        self.assertNotIn("asked", state(self.p, self.db, "demo"))

    def test_diagnosis_request_reaches_the_planner(self):
        ask = dict(test_shared.triage(actions=()), evidence=WANT)
        case = self.base.run_with(
            dict(plan(), gaps=[]), verdict("repair"), blocked(evidence=""), ask, dict(plan(test="better"), gaps=[]),
            verdict("repair"), test_shared.fix(("count", "0", "1")), verdict())
        self.assertEqual(self.base.calls[2:5], ["implementation", "triage", "plan"])
        self.assertEqual(case["status"], "verified")

    def test_diagnosis_of_a_wrong_step_reaches_its_author(self):
        del self.p.config["verification"]["prober"]
        lead = self.root / ".port/local/recheck/demo"
        lead.parent.mkdir(exist_ok=True)
        lead.write_text("Replay the session")
        wrong = dict(test_shared.triage(actions=()), plan="Step 1 replays without keepers")
        case = self.base.run_with(
            dict(plan(), gaps=[]), verdict("repair"), blocked(evidence=""), wrong, dict(plan(test="better"), gaps=[]),
            verdict("repair"), test_shared.fix(("count", "0", "1")), verdict())
        self.assertEqual(self.base.calls[2:5], ["implementation", "triage", "plan"])
        self.assertEqual(self.base.briefs[3]["context"]["local_evidence"], ".port/local/recheck/demo")
        self.assertIn("Step 1 replays without keepers", self.base.briefs[4]["context"]["missing"])
        self.assertIn("keep every requirement", self.base.briefs[4]["context"]["missing"])
        self.assertEqual(case["status"], "verified")

    def test_a_missing_source_that_needs_an_observation_first_reaches_the_planner(self):
        first = dict(plan(blocker="Needs the engine"), gaps=[test_shared.OWN])
        ask = dict(test_shared.triage(actions=()), evidence=WANT)
        (self.root / "count").write_text("1")
        case = self.base.run_with(first, ask, dict(plan(test="better"), gaps=[]), verdict())
        self.assertEqual(self.base.calls[:3], ["plan", "triage", "plan"])
        self.assertIn(WANT, self.base.briefs[2]["context"]["missing"])
        self.assertEqual(case["status"], "verified")

    def test_a_refused_loan_keeps_the_remark_about_a_wrong_step(self):
        both = dict(test_shared.triage("run.py"), plan="Step 1 is wrong")
        case = self.base.run_with(
            dict(plan(), gaps=[]), verdict("repair"), blocked(evidence=""), both, dict(plan(test="better"), gaps=[]),
            verdict("repair"), test_shared.fix(("count", "0", "1")), verdict())
        self.assertEqual(self.base.calls[3:5], ["triage", "plan"])
        self.assertEqual(case["status"], "verified")

    def test_a_plan_over_the_size_limit_goes_back_with_its_measure(self):
        case = self.base.run_with(
            dict(plan(), gaps=[]), verdict("revise"), dict(plan(test="x" * 32001), gaps=[]),
            dict(plan(test="better"), gaps=[]), verdict("repair"), test_shared.fix(("count", "0", "1")), verdict())
        self.assertEqual(self.base.calls[:4], ["plan", "review", "plan", "plan"])
        text = self.base.briefs[3]["context"]["missing"]
        self.assertIn("The test of step 1 has 32001 characters. The limit is 32000", text)
        self.assertRegex(text, r"refused answer is in \S+/result\.json")
        self.assertEqual(case["status"], "verified")

    def test_a_wrong_step_is_corrected_before_its_diagnosed_repair(self):
        both = dict(test_shared.triage(), plan="Step 1 is wrong")
        case = self.base.run_with(
            dict(plan(), gaps=[]), verdict("repair"), blocked(evidence=""), both, dict(plan(test="better"), gaps=[]),
            verdict("repair"), test_shared.fix(("count", "0", "1")), verdict())
        self.assertEqual(self.base.calls[2:7], ["implementation", "triage", "plan", "review", "implementation"])
        self.assertEqual(self.base.briefs[6]["repair_steps"], ["Expose the counter"])
        self.assertEqual(case["status"], "verified")

    def test_requests_are_bounded(self):
        case = self.base.run_with(
            dict(plan(), gaps=[]), verdict("repair"), blocked(), dict(plan(test="better"), gaps=[]),
            verdict("repair"), blocked(), dict(plan(), gaps=[]), verdict("repair"), blocked(),
            dict(test_shared.triage(), evidence=WANT), blocked())
        self.assertEqual((case["status"], case["gaps"][0]["kind"]), ("blocked", "capture"))
        self.assertIn(WANT, case["note"])

    def test_without_a_prober_the_request_parks_as_a_capture(self):
        del self.p.config["verification"]["prober"]
        case = self.base.run_with(dict(plan(), gaps=[]), verdict("repair"), blocked(), test_shared.triage(), blocked())
        self.assertEqual(self.base.calls.count("plan"), 1)
        self.assertEqual((case["status"], case["gaps"][0]["kind"]), ("blocked", "capture"))


if __name__ == "__main__":
    unittest.main()
