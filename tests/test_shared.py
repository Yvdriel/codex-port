"""Shared source, growing loans and repairs that make a measurement possible."""
import asyncio
import json
from pathlib import Path
import sys
import unittest

from portkit.project import Project, snapshot
from portkit.scheduler import Scheduler, execute
from portkit.verification import state

try:
    from . import test_verification
except ImportError:
    import test_verification
plan, verdict = test_verification.plan, test_verification.verdict

OWN = dict(kind="ownership", fields=["value"], detail="src/engine.py must expose the counter")


def fix(*edits, summary="Expose it"):
    return dict(outcome="proposed", summary=summary, handoff=[],
                edits=[dict(path=path, old=old, new=new) for path, old, new in edits])


def triage(*handoff, actions=("Expose the counter",)):
    return dict(summary="The engine hides it", actions=list(actions), handoff=list(handoff))


class SharedTests(unittest.TestCase):
    def setUp(self):
        base = test_verification.VerificationTests("setUp")
        base.setUp()
        self.addCleanup(base.doCleanups)
        self.root, self.base, self.f = base.root, base.base, base
        (self.root / "src").mkdir()
        for name in ("engine.py", "extra.py", "driver.py"):
            (self.root / "src" / name).write_text("0")
        profile = self.base / "profile.toml"
        profile.write_text(profile.read_text().replace('schema=1', 'schema=1\nshared=["src/*.py","!src/driver.py"]'))
        base.task["missing_marker"] = "missing"
        base.db.close()
        base.load()
        self.p, self.db, self.calls, self.briefs = base.p, base.db, [], []

    def run_with(self, *answers, mode="start"):
        answers = list(answers)

        async def worker(p, task, failures, last, folder, report):
            self.calls.append(task.get("assignment", "implementation"))
            self.briefs.append(task)
            if not answers:
                raise PermissionError(f"Unexpected call {self.calls}")
            return answers.pop(0)
        asyncio.run(asyncio.wait_for(execute(self.p, self.db, mode, worker), 20))
        self.assertFalse(answers, self.calls)
        return next(t for t in snapshot(self.p, self.db)["tasks"] if t["id"] == "demo")

    def test_only_listed_source_is_shared(self):
        s = Scheduler(self.p, self.db)
        self.assertEqual(s.lend(self.p.items["demo"], ["src/engine.py"]), ["src/engine.py"])
        for name in ("src/driver.py", "run.py", "src/missing.py", "../x", ".port/profile.toml"):
            with self.assertRaisesRegex(ValueError, "Cannot lend", msg=name):
                s.lend(self.p.items["demo"], [name])
        self.p.config["shared"] = ["run.py", "count"]
        self.assertEqual([self.p.shared(name) for name in ("run.py", "count")], [False, False])

    def test_invalid_patterns_are_refused(self):
        profile = self.base / "profile.toml"
        text = profile.read_text()
        for bad in ('"../*.py"', '"*"', '"!"', "3", '".port/*"'):
            profile.write_text(text.replace('"src/*.py"', bad))
            with self.assertRaises(ValueError, msg=bad):
                Project(self.root)

    def test_missing_source_is_repaired_and_measured(self):
        first = dict(plan(blocker="Needs the engine"), gaps=[OWN])
        case = self.run_with(first, triage("src/engine.py"), fix(("src/engine.py", "0", "1")),
                             dict(verdict="accept", summary="Fine"),
                             dict(plan(test="better"), gaps=[]), verdict())
        self.assertEqual(self.calls, ["plan", "triage", "implementation", "diff", "plan", "review"])
        self.assertEqual(case["status"], "verified")
        self.assertEqual((self.root / "src/engine.py").read_text(), "1")
        self.assertEqual(self.briefs[2]["borrowed"], ["src/engine.py"])
        self.assertIn("src/engine.py must expose", self.briefs[1]["context"]["failure"])
        self.assertNotIn("unblock", state(self.p, self.db, "demo"))

    def test_a_plan_without_steps_also_gets_the_repair(self):
        first = dict(summary="Nothing to run", blocker="Needs the engine", steps=[], gaps=[OWN])
        case = self.run_with(first, triage("src/engine.py"), fix(("src/engine.py", "0", "1")),
                             dict(verdict="accept", summary="Fine"), dict(plan(), gaps=[]), verdict())
        self.assertEqual(case["status"], "verified")

    def test_blocked_review_names_the_missing_source(self):
        blocked = dict(verdict="blocked", summary="No counter", coverage=[], gaps=[OWN])
        case = self.run_with(dict(plan(), gaps=[]), blocked, triage("src/engine.py"),
                             fix(("src/engine.py", "0", "1")), dict(verdict="accept", summary="Fine"),
                             dict(plan(test="better"), gaps=[]), verdict())
        self.assertEqual((case["status"], self.calls[1:4]), ("verified", ["review", "triage", "implementation"]))

    def test_the_repair_that_measures_nothing_parks_after_two_rounds(self):
        first = dict(plan(blocker="Needs the engine"), gaps=[OWN])
        accept = dict(verdict="accept", summary="Fine")
        case = self.run_with(first, triage("src/engine.py"), fix(("src/engine.py", "0", "1")), accept,
                             dict(plan(test="better", blocker="Still hidden"), gaps=[OWN]),
                             triage("src/engine.py"), fix(("src/engine.py", "1", "2")), accept,
                             dict(plan(blocker="Hidden"), gaps=[OWN]))
        self.assertEqual((case["status"], case["gaps"][0]["kind"]), ("evidence", "ownership"))

    def test_a_runner_gap_in_named_source_is_repaired_too(self):
        for name, answers in (("src/engine.py:3 drops it", [triage("src/engine.py"), fix(("src/engine.py", "0", "1")),
                                                            dict(verdict="accept", summary="Fine"),
                                                            dict(plan(test="better"), gaps=[]), verdict()]),
                              ("the runner cannot click", [])):
            with self.subTest(name):
                gap = dict(kind="runner", fields=["value"], detail=name)
                case = self.run_with(dict(plan(blocker="Hidden"), gaps=[gap]), *answers)
                self.assertEqual(case["status"], "verified" if answers else "evidence")
                self.doCleanups()
                self.setUp()

    def several(self):
        """Three experiments that look for a 1, a 2 and a 0 in the file. The first two fail."""
        runner = self.root / "run.py"
        text = runner.read_text()
        old = """if Path("count").read_text()=='1' and not (Path("late").exists() and len(path.read_text())>=3):"""
        self.assertIn(old, text)
        runner.write_text(text.replace(old, "if spec['test'][0] in Path('count').read_text():")
                          .replace(" and spec['test'] in ['one','better']", ""))
        (self.root / "count").write_text("0")
        steps = [dict(plan(test=test)["steps"][0], goal=test) for test in ("1", "2", "0")]
        return dict(plan(), steps=steps, gaps=[])

    def test_an_edit_that_fixes_one_of_two_failures_is_kept(self):
        first, repair = self.several(), dict(verdict="repair", summary="Wrong", coverage=[], gaps=[])
        case = self.run_with(first, repair, fix(("count", "0", "01")), repair, fix(("count", "01", "012")), verdict())
        self.assertEqual((case["status"], (self.root / "count").read_text()), ("verified", "012"))
        self.assertEqual(self.calls, ["plan", "review", "implementation", "review", "implementation", "review"])

    def test_an_edit_that_breaks_another_experiment_is_undone(self):
        first, repair = self.several(), dict(verdict="repair", summary="Wrong", coverage=[], gaps=[])
        with self.db:
            self.db.execute("UPDATE jobs SET failures=2 WHERE id='demo'")
        case = self.run_with(first, repair, fix(("count", "0", "1")), triage(actions=()))
        self.assertEqual((case["status"], (self.root / "count").read_text()), ("evidence", "0"))
        self.assertEqual(state(self.p, self.db, "demo")["rejected"]["edits"][0]["new"], "1")

    def test_refused_source_parks_with_the_reason(self):
        case = self.run_with(dict(plan(blocker="Needs the driver"), gaps=[OWN]), triage("src/driver.py"))
        self.assertEqual((case["status"], case["gaps"][0]["kind"]), ("evidence", "ownership"))
        self.assertIn("does not share it", case["note"])

    def test_other_gaps_still_park_without_a_repair(self):
        case = self.run_with(dict(plan(blocker="No save"), gaps=[dict(OWN, kind="fixture")]))
        self.assertEqual((case["status"], self.calls), ("evidence", ["plan"]))

    def test_a_loan_grows_until_the_limit(self):
        s, data = Scheduler(self.p, self.db), {}
        task = self.p.items["demo"]
        self.assertEqual(s.extend(task, data, ["src/engine.py"]), ["src/engine.py"])
        self.assertEqual(s.extend(task, data, ["src/engine.py"]), [])
        self.assertEqual(s.extend(task, data, ["src/extra.py", "src/engine.py"]), ["src/extra.py"])
        self.assertEqual(s.scope("demo"), ["count", "src/engine.py", "src/extra.py"])
        for name in "abcdefghijk":
            (self.root / f"src/{name}.py").write_text("0")
        with self.assertRaisesRegex(ValueError, "one to 12"):
            s.extend(task, data, [f"src/{name}.py" for name in "abcdefghijk"])
        self.assertEqual(data["borrow"], ["src/engine.py", "src/extra.py"])

    def test_a_new_diagnosis_replaces_a_full_loan_once(self):
        s, task = Scheduler(self.p, self.db), self.p.items["demo"]
        full = [f"src/old{i}.py" for i in range(12)]
        data = {"borrow": full}
        with self.assertRaisesRegex(ValueError, "one to 12"):
            s.extend(task, data, ["src/engine.py"])
        self.assertEqual(s.extend(task, data, ["src/engine.py"], anew=True), ["src/engine.py"])
        self.assertEqual(data["borrow"], ["src/engine.py"])
        data["borrow"] = full
        with self.assertRaisesRegex(ValueError, "one to 12"):
            s.extend(task, data, ["src/extra.py"], anew=True)

    def test_shared_edit_keeps_every_verified_case(self):
        """Shared source is in no stamp, so the trial has to try cases that never named it."""
        code = "from pathlib import Path; assert Path('src/engine.py').read_text() == '0'; print('OK')"
        self.p.checks["owner"] = {"argv": [sys.executable, "-c", code], "pass": "OK"}
        other = dict(id="other", milestone="one", goal="other", accept="other", files=[], checks=["owner"], needs=[])
        self.p.items["other"] = other
        self.p.tasks.insert(0, other)
        self.p.items["demo"]["needs"] = ["other"]
        with self.db:
            self.db.execute("INSERT INTO jobs(id,status) VALUES ('other','pending')")
            self.db.execute("UPDATE jobs SET failures=2 WHERE id='demo'")
        case = self.run_with(dict(plan(blocker="Needs the engine"), gaps=[OWN]), triage("src/engine.py"),
                             fix(("src/engine.py", "0", "1")), dict(verdict="accept", summary="Fine"))
        self.assertEqual((self.root / "src/engine.py").read_text(), "0")
        self.assertEqual(case["status"], "blocked")
        self.assertIn("breaks other", case["note"])


if __name__ == "__main__":
    unittest.main()
