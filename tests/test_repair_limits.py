"""Repairs that undo each other end, with or without a token budget. Offline only."""
import asyncio
import json
import unittest
from unittest.mock import patch

import test_port
from test_regression_guard import FIX, GuardBase, program
from test_unblocking import Base
import test_verification
from test_verification import plan
from portkit import implementation, scheduler
from portkit.project import Project, event, meta, put, snapshot
from portkit.scheduler import Scheduler, execute
from portkit.verification import save, step_id

UNDO = dict(FIX, edits=[dict(path="counter.txt", old="1", new="0")])


class UndoTests(GuardBase):
    """Two cases need opposite values. Their checks are references, so no trial runs the other one."""

    def setUp(self):
        super().setUp()
        f = self.f
        f.p.config["verification"] = dict(references=["counter", "b"], lookahead=0)
        f.p.config["budget"] = dict(stall_tokens=0)

    def run_both(self, mode="start", tokens=0):
        async def worker(p, task, failures, last, folder, report):
            self.calls.append(task["id"])
            if len(self.calls) > 12:
                p.stop.touch()  # Ends a run without a limit.
            report(tokens=tokens)
            return FIX if task["id"] == "a" else UNDO
        asyncio.run(asyncio.wait_for(execute(self.f.p, self.f.db, mode, test_port.approving(worker)), 20))
        return snapshot(self.f.p, self.f.db)

    def test_repairs_that_undo_each_other_park_as_conflict(self):
        result = self.run_both()
        a, b = result["tasks"]
        self.assertEqual("".join(self.calls), "abab")
        self.assertEqual((result["phase"], a["status"], b["status"]), ("blocked", "blocked", "verified"))
        self.assertEqual(a["gaps"][0]["kind"], "conflict")
        self.assertIn("counter fails again after 2 retained repairs", a["note"])

    def test_resume_opens_new_repairs_only_for_changed_inputs(self):
        self.run_both()
        self.run_both("resume")
        self.assertEqual("".join(self.calls), "abab")
        signal = self.f.p.local / "recheck/a"
        signal.parent.mkdir()
        signal.write_text("b was wrong")
        self.f.p.checks["b"] = program("pass")
        result = self.run_both("resume")
        self.assertEqual(("".join(self.calls), result["phase"]), ("ababa", "complete"))

    def test_repeated_repairs_and_verifications_do_not_reset_the_stall_budget(self):
        self.f.p.config["budget"] = dict(stall_tokens=100)
        result = self.run_both(tokens=60)
        # The first repair of each case starts a new allowance. Their second ones share the last of it.
        self.assertEqual("".join(self.calls), "abab")
        self.assertEqual(result["phase"], "blocked")
        self.assertIn("Stalled", result["events"][0]["note"])
        self.assertEqual(result["tokens_since_progress"], 120)


class LimitTests(GuardBase):
    def save(self, **fields):
        with self.f.db as db:
            put(db, "progress", json.dumps(dict(at=1, tokens=0, launch=0, **fields)))

    def test_total_of_a_case_parks_before_a_builder_is_asked(self):
        for counts, status, calls in (({"x": 1, "y": 10}, "verified", ["a"]), ({"x": 2, "y": 10}, "blocked", [])):
            with self.subTest(counts=counts):
                self.setUp()
                s = self.scheduler()
                s.repaired["a"] = counts
                task = self.attempt(s)
                self.assertEqual((task["status"], self.calls), (status, calls))
        self.assertEqual(task["gaps"][0]["kind"], "conflict")
        self.assertIn("after 12 retained repairs of this case", task["note"])

    def test_new_recheck_signal_allows_new_repairs_in_the_same_launch(self):
        s = self.scheduler()
        s.repaired["a"] = {"counter": 2}
        self.assertEqual(self.attempt(s)["status"], "blocked")
        self.assertFalse(s.recheck_inputs())
        (self.f.root / "counter.txt").write_text("0 ")
        self.assertTrue(s.recheck_inputs())
        self.assertEqual((self.attempt(s)["status"], self.calls), ("blocked", []))
        (self.f.root / "counter.txt").write_text("0")
        signal = self.f.p.local / "recheck/a"
        signal.parent.mkdir()
        signal.write_text("settled")
        self.assertTrue(s.recheck_inputs())
        self.assertEqual((self.attempt(s)["status"], self.calls), ("verified", ["a"]))

    def test_only_a_supervisor_restart_keeps_the_counts(self):
        for mode in ("start", "resume", "recover"):
            self.save(counted=["repair:a"], repaired={"a": {"counter": 2}})
            s = self.scheduler()
            s.start(mode)
            kept = (["repair:a"], {"a": {"counter": 2}}) if mode == "recover" else ([], {})
            self.assertEqual((sorted(s.counted), s.repaired), kept)
            saved = json.loads(meta(self.f.db, "progress"))
            self.assertEqual((saved["counted"], saved["repaired"]), kept)
        self.save()  # Written before the counts existed.
        s = self.scheduler()
        s.start("recover")
        self.assertEqual((s.counted, s.repaired), (set(), {}))

    def test_retained_repair_is_saved_for_a_restart(self):
        self.attempt(self.scheduler())
        saved = json.loads(meta(self.f.db, "progress"))
        self.assertEqual((saved["counted"], saved["repaired"]), (["repair:a", "verified:a"], {"a": {"counter": 1}}))

    def test_changed_plan_drops_counts_of_removed_and_changed_cases(self):
        f = self.f
        roadmap = f.base / "roadmap.json"
        tasks = [test_port.case(key, f"{key}.txt") for key in "abc"]
        roadmap.write_text(json.dumps(tasks))
        Project(f.root).initialize()
        self.save(counted=[f"{kind}:{key}" for kind in ("repair", "verified") for key in "abc"],
                  repaired={key: {"counter": 2} for key in "abc"})
        tasks[1]["accept"] = "Counter reaches two"
        roadmap.write_text(json.dumps(tasks[:2]))
        Project(f.root).initialize()
        saved = json.loads(meta(f.db, "progress"))
        self.assertEqual((saved["counted"], saved["repaired"]), (["repair:a", "verified:a"], {"a": {"counter": 2}}))

    def test_check_that_was_repaired_before_ignores_the_time_limit_of_a_trial(self):
        self.verify("b")
        s = self.scheduler()
        s.repaired["b"] = {"b": 1}
        with patch.object(scheduler, "GUARD_SECONDS", 0):
            task = self.attempt(s)
        self.assertEqual((self.counter(), task["status"], self.jobs()["b"]["status"]), ("0", "retry", "verified"))


class ExperimentLimitTests(Base):
    def setUp(self):
        self.f = self.fixture(test_verification.VerificationTests)
        self.calls = []

    def worker(self):
        async def worker(p, task, *args):
            self.calls.append(task.get("assignment", "implementation"))
            return dict(outcome="blocked", summary="No idea", edits=[])
        return worker

    def test_each_experiment_has_its_own_limit(self):
        f = self.f
        (f.root / "count").write_text("0")
        step, = plan()["steps"]
        for name, calls in (("other", ["implementation"]), (step_id(step), [])):
            with self.subTest(name=name):
                self.calls.clear()
                with f.db as db:
                    event(db, "demo", "pending", "")
                save(f.p, f.db, "demo", dict(plan=plan(), round=1, repair=1, note="Measured zero"))
                s = Scheduler(f.p, f.db, self.worker())
                s.repaired["demo"] = {f"proof:{name}": 2}
                asyncio.run(asyncio.wait_for(s.attempt(f.p.items["demo"], dict(f.db.execute(
                    "SELECT * FROM jobs WHERE id='demo'").fetchone())), 15))
                self.assertEqual(self.calls, calls)
        task, = snapshot(f.p, f.db)["tasks"]
        self.assertEqual((task["status"], task["gaps"][0]["kind"]), ("blocked", "conflict"))

    def test_early_builds_stop_at_the_same_limit(self):
        f = self.f
        f.enable_builds()
        rows = {row["id"]: row for row in f.db.execute("SELECT * FROM jobs")}
        s = Scheduler(f.p, f.db, self.worker(), build_check="smoke")
        self.assertEqual([task["id"] for task in implementation.candidates(s, rows, set())], ["demo"])
        s.repaired["demo"] = {"smoke": 2}
        self.assertEqual(implementation.candidates(s, rows, set()), [])

    def test_early_repair_is_counted(self):
        f = self.f
        f.enable_builds()
        f.build("1")
        self.assertEqual(json.loads(meta(f.db, "progress"))["repaired"], {"demo": {"smoke": 1}})


if __name__ == "__main__":
    unittest.main()
