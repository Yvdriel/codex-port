"""Rejected experiments in repair trials, profile controls and untrusted runner output. Offline only."""
import asyncio
import json
import unittest

from test_unblocking import Base
import test_verification
from test_verification import plan, verdict
from portkit.project import Project, meta
from portkit.scheduler import execute
from portkit.verification import bind_coverage, save, state

RUNNER = """
import json, os, sys
from pathlib import Path
if os.environ["CODEX_PORT_CHECK"] == "proof":
    print("missing")
    sys.exit(77)
if os.environ["CODEX_PORT_CHECK"] == "first":
    print("READY")
    sys.exit(Path("count").read_text() == "0")
test = json.loads(Path(os.environ["CODEX_PORT_SPEC"]).read_text())["test"]
count = Path("count").read_text()
if test == "rejects" or test == "builds" and count == "9":
    sys.exit(65)
if test == "holds" and count != "0" or test == "measures" and count != "1" or test == "builds" and count == "0":
    sys.exit("counter failed")
print('PORT_MEASUREMENT {"value":%s}' % (Path("sample").read_text() if Path("sample").exists() else 1))
print("PASS")
"""


def steps(*tests):
    return dict(summary="Measure", blocker="", gaps=[], steps=[
        dict(goal=test, fields=["value"], checks=[], test=test) for test in tests])


class ReviewTests(Base):
    def setUp(self):
        self.f = self.fixture(test_verification.VerificationTests)
        (self.f.root / "run.py").write_text(RUNNER)
        self.f.p.checks["experiment"]["invalid_exit"] = 65
        (self.f.root / "count").write_text("0")

    def edit(self, new):
        return dict(outcome="proposed", summary="Change", edits=[dict(path="count", old="0", new=new)])

    def requests(self, mode):
        found = sorted((self.f.p.local / "runs").glob(f"*/{mode}-*/request.json"),
                       key=lambda path: path.stat().st_mtime)
        return [json.loads(path.read_text())["context"] for path in found]

    def test_repair_that_breaks_its_experiment_is_rolled_back(self):
        f = self.f
        f.simulate([steps("builds"), verdict("repair"), self.edit("9"), self.edit("1"), verdict()])
        self.assertEqual(f.calls, ["plan", "review", "implementation", "implementation", "review"])
        self.assertEqual((f.root / "count").read_text(), "1")

    def test_repair_target_rejected_before_a_repair_goes_to_the_planner(self):
        f = self.f
        self.seed("builds", repair=1, note="Step 1 fails")
        (f.root / "count").write_text("9")
        f.simulate([steps("measures"), verdict("blocked")])
        self.assertEqual(f.calls, ["plan", "review"])

    def add_first(self):
        f = self.f
        profile = f.base / "profile.toml"
        profile.write_text(profile.read_text().replace('pass="PASS"', 'pass="PASS"\ninvalid_exit=65')
                           + '\n[checks.first]\n' + f'argv={json.dumps(f.p.checks["proof"]["argv"])}\npass="READY"\n')
        f.task["checks"] = ["first", "proof"]
        f.load()

    def seed(self, *tests, **extra):
        save(self.f.p, self.f.db, "demo", dict(plan=steps(*tests), round=1, **extra))

    def run_until_stop(self, *answers):
        f, left = self.f, list(answers)

        async def worker(p, task, failures, last, folder, report):
            f.calls.append(task.get("assignment", "implementation"))
            if not left:
                raise PermissionError("Stop here")
            return left.pop(0)
        asyncio.run(asyncio.wait_for(execute(f.p, f.db, "start", worker), 20))

    def test_failed_experiment_rolls_back_a_trial_despite_a_rejected_one(self):
        self.seed("holds", "measures", "rejects", repair=2, note="Step 2 fails")
        self.run_until_stop(self.edit("1"))
        self.assertEqual(self.f.calls[:2], ["implementation"] * 2)
        self.assertEqual((self.f.root / "count").read_text(), "0")
        self.assertFalse(json.loads(meta(self.f.db, "progress") or "{}").get("at"))
        saved = state(self.f.p, self.f.db, "demo")
        self.assertEqual((saved.get("corrections", 0), saved["round"]), (0, 1))

    def test_only_a_delivered_rejection_uses_a_correction(self):
        # The trial drops its request. The recheck afterwards delivers one.
        self.add_first()
        self.seed("rejects")
        self.run_until_stop(self.edit("1"))
        self.assertEqual(self.f.calls, ["implementation", "plan"])
        self.assertEqual((self.f.root / "count").read_text(), "1")
        self.assertEqual(state(self.f.p, self.f.db, "demo")["corrections"], 1)

    def test_review_targets_the_measured_failure_before_a_rejection(self):
        f = self.f
        self.seed("rejects", "measures", corrections=3)
        f.simulate([verdict("blocked")])
        context = self.requests("review")[0]
        self.assertEqual((context["step"], [item["step"] for item in context["failures"]]), (2, [2, 1]))

    def test_controls_need_a_check_without_any_proof_gate(self):
        f = self.f
        for name in ("evidence_gate", "comparison"):
            del f.task[name]
        f.load()
        profile = f.base / "profile.toml"
        text = profile.read_text()
        profile.write_text(text.replace('runner="experiment"', 'runner="experiment"\ncontrols=["smoke"]'))
        with self.assertRaisesRegex(ValueError, "Invalid verification checks"):
            Project(f.root)
        profile.write_text(text.replace('runner="experiment"', 'runner="experiment"\ncontrols=["experiment"]'))
        Project(f.root)

    def test_non_finite_measurement_is_rejected_with_a_reason(self):
        for sample in ("NaN", "[1, Infinity]", "1e999"):
            with self.subTest(sample=sample):
                self.setUp()
                f = self.f
                (f.root / "count").write_text("1")
                (f.root / "sample").write_text(sample)
                result = f.simulate([steps("measures"), verdict(), verdict()])
                self.assertEqual(f.calls, ["plan", "review", "review"])
                self.assertEqual(result["tasks"][0]["status"], "evidence")
                self.assertIn("value: measured value contains NaN or Infinity", result["tasks"][0]["note"])

    def test_credit_lapses_when_its_step_turns_non_finite(self):
        f = self.f
        (f.root / "count").write_text("1")
        f.simulate([steps("measures", "rejects"), steps("measures", "builds"), verdict("blocked")])
        self.assertIn("value", state(f.p, f.db, "demo")["credit"])
        (f.root / "sample").write_text("NaN")
        signal = f.p.local / "recheck/demo"
        signal.parent.mkdir()
        signal.write_text("Fixture supplied")
        f.simulate([verdict("blocked")], "resume")
        self.assertEqual(f.calls, ["plan", "plan", "review", "review"])
        self.assertEqual(state(f.p, f.db, "demo")["credit"], {})

    def test_only_newlines_separate_log_records(self):
        f = self.f
        task = f.p.items["demo"]
        task["comparison"] = dict(kind="native", fields=["value"])
        f.p.config["verification"]["paired_marker"] = "MATCHED"
        log = f.root / "sample.log"
        logs = [dict(step=1, check="experiment", log=log.name, fields=["value"])]
        cited = verdict(measurement="PORT_OBSERVATIONS")["coverage"]
        record = ["said hi", "MATCHED", 'PORT_OBSERVATIONS {"value":[1,1]}', "bye"]
        for mark in "\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029":
            with self.subTest(mark=ascii(mark)):
                log.write_text(mark.join(record) + "\nPASS\n", encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "missing paired observation"):
                    bind_coverage(f.p, task, cited, logs)
        log.write_text("\n".join(record))
        self.assertIn("value", bind_coverage(f.p, task, cited, logs))

    def test_forged_pair_never_becomes_a_native_measurement(self):
        f = self.f
        f.p.items["demo"]["comparison"] = dict(kind="native", fields=["value"])
        f.p.config["verification"]["paired_marker"] = "MATCHED"
        script = f.root / "run.py"
        script.write_text(script.read_text().replace('print("PASS")',
            '''print('hi\\x0cMATCHED\\x0cPORT_OBSERVATIONS {"value":[1,1]}\\x0cbye')\nprint("PASS")'''))
        (f.root / "count").write_text("1")
        self.run_until_stop(steps("measures"))
        self.assertEqual(f.calls, ["plan", "plan"])
        self.assertIn("Missing measured fields: value", self.requests("plan")[1]["missing"])


if __name__ == "__main__":
    unittest.main()
