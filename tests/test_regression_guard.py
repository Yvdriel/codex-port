"""An edit may not break verified cases that rest on its files. Offline only."""
import asyncio
import sys
import unittest
from unittest.mock import patch

import test_port
from test_unblocking import Base
import test_verification
from test_verification import plan
from portkit import scheduler
from portkit.freshness import accept
from portkit.project import event, meta, snapshot
from portkit.scheduler import Scheduler, execute
from portkit.verification import save

FIX = dict(outcome="proposed", summary="Increment", handoff=[],
           edits=[dict(path="counter.txt", old="0", new="1")])
READ = "from pathlib import Path; value = Path('counter.txt').read_text(); "


def program(code, marker="PASS", **spec):
    return dict(argv=[sys.executable, "-c", f"{READ}{code}; print({marker!r})"], **{"pass": marker, **spec})


class GuardBase(Base):
    """Case a wants the counter at one. Verified case b has a check of its own on that file."""

    def setUp(self):
        f = self.f = self.fixture(test_port.TestProject)
        self.calls = []
        f.p.checks["b"] = program("assert value == '0'")
        f.p.items["b"].update(needs=[], checks=["b"])

    def verify(self, *keys):
        with self.f.db as db:
            for key in keys:
                event(db, key, "verified", "Passed")
                accept(self.f.p, db, key)

    def scheduler(self, *answers, **kwargs):
        left = list(answers) or [FIX]

        async def worker(p, task, *args):
            self.calls.append(task["id"])
            return left.pop(0) if len(left) > 1 else left[0]
        return Scheduler(self.f.p, self.f.db, test_port.approving(worker), **kwargs)

    def attempt(self, s, key="a"):
        row = self.f.db.execute("SELECT * FROM jobs WHERE id=?", (key,)).fetchone()
        asyncio.run(asyncio.wait_for(s.attempt(self.f.p.items[key], row), 15))
        return self.jobs()[key]

    def jobs(self):
        return {task["id"]: task for task in snapshot(self.f.p, self.f.db)["tasks"]}

    def counter(self):
        self.assertFalse((self.f.p.local / "integration.json").exists())
        return (self.f.root / "counter.txt").read_text()

    def lend(self, s):
        """Case a owns another file and has the counter of case b on loan."""
        self.f.p.items["a"]["files"] = ["a.txt"]
        save(self.f.p, self.f.db, "a", dict(borrow=["counter.txt"], actions=["Set it"]))
        s.borrowed["a"] = ["counter.txt"]


class GuardTests(GuardBase):
    def test_edit_that_breaks_another_verified_case_is_rolled_back(self):
        self.verify("b")
        with self.f.db as db:
            db.execute("UPDATE jobs SET failures=2 WHERE id='a'")
        task = self.attempt(self.scheduler())
        self.assertEqual((self.counter(), task["status"], self.jobs()["b"]["status"]), ("0", "blocked", "verified"))
        self.assertIn("breaks b", task["note"])

    def test_readers_by_name_pattern_and_plan_step_are_guarded(self):
        for kind in ("name", "pattern", "step"):
            with self.subTest(kind=kind):
                self.setUp()
                f = self.f
                f.p.items["b"]["files"] = ["b.txt"]
                if kind == "step":
                    f.p.checks["always"] = program("pass")
                    f.p.items["b"].update(checks=["always"], inputs=["counter.txt"])
                    save(f.p, f.db, "b", dict(plan=dict(steps=[dict(goal="", checks=["b"])])))
                else:
                    f.p.checks["b"]["inputs"] = ["counter.txt" if kind == "name" else "*.txt"]
                self.verify("b")
                task = self.attempt(self.scheduler())
                self.assertEqual((self.counter(), task["status"]), ("0", "retry"))
                self.assertEqual(self.jobs()["b"]["status"], "verified")

    def test_unrelated_case_is_not_checked(self):
        f = self.f
        f.p.items["b"]["files"] = ["b.txt"]
        self.verify("b")
        self.assertEqual(self.attempt(self.scheduler())["status"], "verified")
        self.assertFalse(list((f.p.local / "runs").glob("*/checks/owners")))

    def test_check_that_passed_before_the_edit_runs_again(self):
        """Another batch runs the check of b while the edit waits for the writer."""
        self.verify("b")
        s, f = self.scheduler(), self.f

        async def batch():
            folder = f.p.local / "runs/other"
            folder.mkdir(parents=True)
            async with s.readers:
                while not s.readers.writers:
                    await asyncio.sleep(0.01)
                await s.run_check("b", folder)

        async def both():
            row = f.db.execute("SELECT * FROM jobs WHERE id='a'").fetchone()
            await asyncio.gather(batch(), s.attempt(f.p.items["a"], row))
        asyncio.run(asyncio.wait_for(both(), 15))
        task = self.jobs()["a"]
        self.assertEqual((self.counter(), task["status"]), ("0", "retry"))
        self.assertIn("breaks b", task["note"])

    def test_references_run_only_for_owners_of_a_lent_file_and_gates_never(self):
        for lent in (False, True):
            with self.subTest(lent=lent):
                self.setUp()
                f = self.f
                f.p.config["verification"] = dict(references=["ref"], lookahead=0)
                for name in ("ref", "gate", "b"):
                    f.p.checks[name] = program(f"open('ran', 'a').write('{name} ')")
                f.p.items["b"].update(checks=["ref", "b", "gate"], evidence_gate="gate")
                self.verify("b")
                s = self.scheduler()
                if lent:
                    self.lend(s)
                self.assertEqual(self.attempt(s)["status"], "verified")
                self.assertEqual((f.root / "ran").read_text(), "b ref " if lent else "b ")

    def test_time_limit_leaves_cases_to_reopen_but_not_owners_of_a_lent_file(self):
        for lent in (False, True):
            with self.subTest(lent=lent), patch.object(scheduler, "GUARD_SECONDS", 0, create=True):
                self.setUp()
                self.verify("b")
                s = self.scheduler()
                if lent:
                    self.lend(s)
                task = self.attempt(s)
                self.assertEqual((self.counter(), task["status"]), ("0", "retry") if lent else ("1", "verified"))
                b = self.jobs()["b"]
                self.assertEqual(b["status"], "verified" if lent else "pending")
                if not lent:
                    self.assertEqual(b["note"], "Verified input edited by another case.")

    def test_already_broken_case_is_reopened_instead_of_blaming_the_edit(self):
        for tool in (False, True):
            with self.subTest(tool=tool):
                self.setUp()
                f = self.f
                f.p.checks["b"] = program("assert not Path('hidden').exists()")
                f.p.items["c"] = dict(test_port.case("c", "c.txt", needs=["b"]), checks=["b"])
                f.p.tasks.append(f.p.items["c"])
                with f.db as db:
                    db.execute("INSERT INTO jobs(id,status) VALUES ('c','pending')")
                self.verify("b", "c")
                (f.root / "hidden").touch()
                if tool:
                    f.p.checks["b"]["argv"] = ["./no-such-program"]
                s = self.scheduler()
                task = self.attempt(s)
                self.assertEqual((self.counter(), task["status"], task["failures"]), ("0", "pending", 0))
                self.assertIn("check of b fails without it too", task["note"])
                self.assertIn("fails without any new edit", self.jobs()["b"]["note"])
                self.assertEqual([self.jobs()[key]["status"] for key in "bc"], ["pending", "pending"])
                self.assertEqual(self.attempt(s)["status"], "verified")
                self.assertEqual(self.counter(), "1")

    def test_case_that_keeps_breaking_only_next_to_the_edit_costs_attempts(self):
        f = self.f
        f.p.checks["counter"] = program("assert value == '1'; Path('hidden').touch()")
        f.p.checks["b"] = program("assert not Path('hidden').exists()")
        s = self.scheduler()
        for status, failures in (("pending", 0), ("retry", 1), ("retry", 2), ("blocked", 3)):
            (f.root / "hidden").unlink(missing_ok=True)
            self.verify("b")
            task = self.attempt(s)
            self.assertEqual((task["status"], task["failures"], self.counter()), (status, failures, "0"))

    def test_changed_plan_during_the_guard_is_no_verdict_on_a_case(self):
        change = "p = Path('.port/roadmap.json'); p.write_text(p.read_text().replace('Counter', 'Other'))"
        for where in ("edit", "restored"):
            with self.subTest(where=where):
                self.setUp()
                value = "1" if where == "edit" else "0"
                self.f.p.checks["b"] = program(f"exec({change!r}) if value == {value!r} else None; assert False")
                self.verify("b")
                with self.assertRaisesRegex(ValueError, "Plan changed"):
                    self.attempt(self.scheduler())
                self.assertEqual((self.counter(), self.jobs()["b"]["status"]), ("0", "verified"))
                self.assertTrue(meta(self.f.db, "fresh:b"))

    def test_stop_during_the_guard_restores_the_edit_and_judges_nobody(self):
        f = self.f
        f.p.checks["b"] = program("Path('.port/local/STOP').touch() if value == '1' else None; assert value == '0'")
        self.verify("b")
        s = self.scheduler()
        asyncio.run(asyncio.wait_for(execute(f.p, f.db, "start", s.worker), 15))
        self.assertEqual(meta(f.db, "phase"), "paused")
        self.assertEqual((self.counter(), self.jobs()["b"]["status"]), ("0", "verified"))
        self.assertEqual(self.jobs()["a"]["failures"], 0)


class EvidenceGuardTests(GuardBase):
    def setUp(self):
        """Gated case demo wants the count at one. Verified case plain reads the same file."""
        f = self.f = self.fixture(test_verification.VerificationTests)
        self.calls = []
        f.p.checks["plain"] = self.program("assert Path('count').read_text() == '0'")
        f.p.items["plain"] = dict(id="plain", milestone="one", goal="plain", accept="plain", files=["plain.txt"],
                                  checks=["plain"], needs=[], inputs=["count"])
        f.p.tasks.append(f.p.items["plain"])
        with f.db as db:
            db.execute("INSERT INTO jobs(id,status) VALUES ('plain','pending')")

    def program(self, code):
        return {"argv": [sys.executable, "-c", f"from pathlib import Path; {code}; print('OK')"], "pass": "OK"}

    def edit(self):
        return dict(FIX, edits=[dict(path="count", old="0", new="1")])

    def test_early_edit_is_guarded(self):
        f = self.f
        f.enable_builds()
        self.verify("plain")
        s = self.scheduler(self.edit())
        asyncio.run(asyncio.wait_for(execute(f.p, f.db, "start", s.worker, build_check="smoke"), 15))
        demo = self.jobs()["demo"]
        self.assertEqual(((f.root / "count").read_text(), self.jobs()["plain"]["status"]), ("0", "verified"))
        self.assertFalse(demo["implementation"]["applied"])
        self.assertIn("breaks plain", demo["note"])

    def test_early_edit_next_to_a_broken_case_is_tried_again(self):
        f = self.f
        f.enable_builds()
        f.p.checks["plain"] = self.program("assert not Path('hidden').exists()")
        self.verify("plain")
        (f.root / "hidden").touch()
        s = self.scheduler(self.edit())
        with patch("portkit.implementation.uniform", return_value=0):
            asyncio.run(asyncio.wait_for(execute(f.p, f.db, "start", s.worker, build_check="smoke"), 15))
        self.assertEqual((f.root / "count").read_text(), "1")
        self.assertTrue(self.jobs()["demo"]["implementation"]["applied"])

    def test_check_that_failed_in_this_trial_still_guards_another_case(self):
        """A failed experiment waits for its review. Its check passed for the other case before the edit."""
        f = self.f
        (f.root / "count").write_text("0")
        f.p.checks["unit"] = self.program("assert Path('count').read_text() == '1'")
        f.p.items["demo"]["checks"] = ["unit", "proof"]
        f.p.config["verification"]["controls"] = ["plain"]
        save(f.p, f.db, "demo", dict(plan=plan(["plain"], test=""), round=1))
        self.verify("plain")
        task = self.attempt(self.scheduler(self.edit()), "demo")
        self.assertEqual(((f.root / "count").read_text(), task["status"]), ("0", "retry"))
        self.assertIn("breaks plain", task["note"])
        self.assertEqual(self.jobs()["plain"]["status"], "verified")


if __name__ == "__main__":
    unittest.main()
