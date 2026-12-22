"""Inputs that move during an attempt, long logs, lent files and rejected probes. Offline only."""
import asyncio
import json
import os
import signal
import sys
import unittest
from unittest.mock import patch

import test_port
import test_unblocking
from test_unblocking import Base, probing
import test_verification
from test_verification import plan, verdict
from portkit import freshness, progress
from portkit.integration import reconcile
from portkit.project import event, meta, snapshot
from portkit.scheduler import Scheduler, execute
from portkit.verification import state
from portkit.worker import run_worker

BLOCKED = dict(outcome="blocked", summary="The counter must be one", edits=[])
FIX = dict(outcome="proposed", summary="Increment", handoff=[],
           edits=[dict(path="counter.txt", old="0", new="1")])


def missing(kind="capture"):
    return dict(plan(), gaps=[dict(kind=kind, fields=["value"], detail="No paired recording")])


class MovedInputTests(Base):
    def cross(self):
        """Case b needs the counter that independent case a repairs."""
        f = self.fixture(test_port.TestProject)
        (f.root / "b.txt").write_text("b")
        f.p.checks["b"] = dict(argv=[sys.executable, "test.py"], inputs=["counter.txt"], **{"pass": "ONE PASS"})
        f.p.tasks[1].update(needs=[], files=["b.txt"], checks=["b"])
        self.calls = []

        async def worker(p, task, *args):
            self.calls.append((task["id"], task.get("assignment", "implementation")))
            if task["id"] == "a":
                while not any(call[0] == "b" for call in self.calls):
                    await asyncio.sleep(0.02)
                return FIX
            while f.db.execute("SELECT status FROM jobs WHERE id='a'").fetchone()[0] != "verified":
                await asyncio.sleep(0.02)
            return BLOCKED if len(self.calls) < 3 else dict(summary="Nothing to change", actions=[], handoff=[])
        return f, worker

    def test_repair_that_lands_during_a_worker_turn_wakes_the_parked_case(self):
        f, worker = self.cross()
        asyncio.run(asyncio.wait_for(execute(f.p, f.db, "start", worker), 15))
        self.assertEqual(meta(f.db, "phase"), "complete")
        self.assertEqual(self.calls.count(("b", "implementation")), 1)

    def test_triage_keeps_the_inputs_of_the_attempt_it_judges(self):
        f, worker = self.cross()
        f.p.config["verification"] = {"lookahead": 0}
        asyncio.run(asyncio.wait_for(execute(f.p, f.db, "start", worker), 15))
        self.assertIn(("b", "triage"), self.calls)
        self.assertEqual(meta(f.db, "phase"), "complete")

    def test_capture_stored_during_a_planner_turn_wakes_the_case_once(self):
        f = self.fixture(test_verification.VerificationTests)
        f.task["capture_sources"] = ["load"]
        f.load()
        calls = []

        async def worker(p, task, *args):
            calls.append(task["assignment"])
            folder = p.local / "references/load/new"
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "hashes.json").write_text("{}")
            return missing()
        for mode in ("start", "resume"):
            asyncio.run(asyncio.wait_for(execute(f.p, f.db, mode, worker), 15))
            self.assertEqual(snapshot(f.p, f.db)["tasks"][0]["status"], "evidence")
        self.assertEqual(calls, ["plan", "plan"])

    def test_capture_written_by_the_cases_own_reference_does_not_wake_it(self):
        f = self.fixture(test_verification.VerificationTests)
        script = f.root / "run.py"
        script.write_text(script.read_text().replace("if key == 'original':\n", """if key == 'original':
    folder = Path('.port/local/references/original/one')
    folder.mkdir(parents=True, exist_ok=True)
    (folder / 'hashes.json').write_text(str(os.getpid()))
"""))
        f.task["references"] = ["original"]
        f.load()
        partial = dict(missing(), steps=plan(["original"], test="")["steps"])
        result = f.simulate([partial])
        self.assertEqual((f.calls, result["tasks"][0]["status"]), (["plan"], "evidence"))
        self.assertTrue((f.p.local / "references/original/one/hashes.json").exists())

    def test_input_rewritten_by_every_check_gets_one_reassessment(self):
        f = self.fixture(test_port.TestProject)
        (f.root / "test.py").write_text(
            "import os\nfrom pathlib import Path\nPath('build.bin').write_text(str(os.getpid()))\n")
        (f.root / "build.bin").write_text("old")
        f.p.checks["counter"]["inputs"] = ["build.bin"]
        calls = []

        async def worker(p, task, *args):
            calls.append(task["id"])
            return BLOCKED
        asyncio.run(asyncio.wait_for(execute(f.p, f.db, "start", worker), 15))
        self.assertEqual(calls, ["a", "a"])
        self.assertEqual(meta(f.db, "phase"), "blocked")

    def test_own_retained_repair_is_not_a_changed_input(self):
        f = self.fixture(test_verification.VerificationTests)
        (f.root / "count").write_text("0")
        f.p.checks["unit"] = {"argv": [sys.executable, "-c",
            "from pathlib import Path; assert Path('count').read_text() == '1'; print('UNIT')"], "pass": "UNIT"}
        f.p.checks["absent"] = {"argv": [sys.executable, "-c", "raise SystemExit(77)"],
                                "pass": "NEVER", "unavailable_exit": 77}
        f.p.items["demo"]["checks"] = ["unit", "absent", "proof"]
        result = f.simulate([dict(outcome="proposed", summary="Increment", edits=[
            dict(path="count", old="0", new="1")])])
        self.assertEqual((f.root / "count").read_text(), "1")
        self.assertEqual((f.calls, result["tasks"][0]["status"]), (["implementation"], "evidence"))
        checks = f.db.execute("SELECT COUNT(*) FROM events WHERE note='Checking current behavior'").fetchone()[0]
        self.assertEqual(checks, 1)


class RewrittenInputTests(Base):
    """Checks that write other content on every run must not keep a parked case awake."""

    def setUp(self):
        self.f = self.fixture(test_port.TestProject)
        self.calls = []

    def run_blocked(self, delays=None, wait=15):
        f = self.f

        async def worker(p, task, *args):
            self.calls.append(task["id"])
            if len(self.calls) > 12:
                p.stop.touch()
            await asyncio.sleep((delays or {}).get(task["id"], 0))
            return BLOCKED
        asyncio.run(asyncio.wait_for(execute(f.p, f.db, "start", worker), wait))
        return meta(f.db, "phase")

    def test_import_rewritten_by_an_unavailable_check(self):
        f = self.f
        (f.root / "gen.py").write_text("value = 0\n")
        (f.root / "test.py").write_text("import os, sys, gen\nfrom pathlib import Path\n"
            "Path('gen.py').write_text(f'value = {os.getpid()}\\n')\nsys.exit(77)\n")
        f.p.checks["counter"]["unavailable_exit"] = 77
        self.assertEqual(self.run_blocked(), "blocked")
        self.assertLessEqual(f.db.execute("SELECT attempt FROM jobs WHERE id='a'").fetchone()[0], 2)

    def test_binary_built_by_an_earlier_check(self):
        f = self.f
        (f.root / "app.bin").write_text("old")
        f.p.checks["build"] = {"argv": [sys.executable, "-c", "import os; from pathlib import Path; "
                               "Path('app.bin').write_text(str(os.getpid())); print('BUILT')"], "pass": "BUILT"}
        f.p.checks["counter"]["argv"].append("app.bin")
        f.p.tasks[0]["checks"] = ["build", "counter"]
        self.assertEqual(self.run_blocked(), "blocked")
        self.assertLessEqual(len(self.calls), 2)

    def cross(self):
        """Each check writes what the other case reads."""
        f = self.f
        for key, other in ("ab", "ba"):
            (f.root / f"{key}.txt").write_text(key)
            (f.root / f"out_{key}.txt").write_text("old")
            f.p.checks[key] = dict(argv=[sys.executable, "-c", "import time; from pathlib import Path; "
                f"Path('out_{key}.txt').write_text(str(time.time_ns())); raise SystemExit(1)"],
                inputs=[f"out_{other}.txt"], **{"pass": "NEVER"})
            f.p.items[key].update(needs=[], files=[f"{key}.txt"], checks=[key])

    def test_two_cases_do_not_keep_waking_each_other(self):
        for delays in ({}, {"a": 0.6}, {"b": 0.6}):
            with self.subTest(delays=delays):
                self.setUp()
                self.cross()
                self.assertEqual(self.run_blocked(delays), "blocked")
                self.assertLessEqual(max(map(self.calls.count, "ab")), 3)

    def parked(self):
        """Case b is parked. A check of another case keeps writing its input."""
        self.cross()
        s = Scheduler(self.f.p, self.f.db, None)

        async def observe():
            progress.observe(s, "b")
        asyncio.run(observe())
        with s.db:
            s.park("b", "blocked", "Needs another input")
        return s

    def woken(self, s, value, by_check):
        path = self.f.root / "out_a.txt"
        if by_check:
            async def check():
                with progress.checking(s, False):
                    path.write_text(value)
            asyncio.run(check())
        else:
            path.write_text(value)
        s.recheck_inputs()
        if self.f.db.execute("SELECT status FROM jobs WHERE id='b'").fetchone()[0] == "blocked":
            return False

        async def observe():
            progress.observe(s, "b")
        asyncio.run(observe())
        with s.db:
            s.park("b", "blocked", "Needs another input")
        return True

    def test_only_repeated_check_output_is_discounted(self):
        s = self.parked()
        self.assertTrue(self.woken(s, "check one", True))
        self.assertFalse(self.woken(s, "check two", True))
        self.assertTrue(self.woken(s, "edit one", False))
        self.assertTrue(self.woken(s, "edit two", False))
        self.assertFalse(self.woken(s, "check three", True))
        with s.db:
            s.progressed()
        self.assertTrue(self.woken(s, "check four", True))


class SharedInputTests(Base):
    def test_final_check_hashes_a_shared_input_once_for_all_cases(self):
        f = self.fixture(test_port.TestProject)
        (f.root / "data.bin").write_text("data")
        f.p.checks["counter"]["inputs"] = ["data.bin"]
        for key in "cdef":
            item = test_port.case(key)
            f.p.tasks.append(item)
            f.p.items[key] = item
        s = Scheduler(f.p, f.db, None)
        seen, real = [], freshness.file_hash

        def count(path):
            seen.append(path.name)
            return real(path)

        async def check():
            progress.observe(s, *f.p.items)
            with patch("portkit.freshness.file_hash", count), progress.checking(s, False):
                pass
        asyncio.run(check())
        self.assertLessEqual(seen.count("data.bin"), 2)


class LongLogTests(Base):
    def setUp(self):
        f = self.f = self.fixture(test_verification.VerificationTests)
        script = f.root / "run.py"
        script.write_text(script.read_text().replace(
            'print("missing")\n', 'print("No signed receipt")\n    print("detail\\n" * 500)\n'))

    def test_marker_far_from_the_end_of_the_log_starts_the_planner(self):
        f = self.f
        f.p.items["demo"]["missing_marker"] = "No signed receipt"
        result = f.simulate([plan(), verdict()])
        self.assertEqual((f.calls, result["phase"]), (["plan", "review"], "complete"))

    def test_marker_far_from_the_end_of_the_log_allows_an_early_build(self):
        f = self.f
        f.enable_builds()
        f.p.items["demo"]["missing_marker"] = "No signed receipt"
        f.build("1")
        self.assertEqual(f.calls, ["builder"])

    def test_absent_marker_still_parks_without_a_planner(self):
        f = self.f
        f.p.items["demo"]["missing_marker"] = "Something else"
        result = f.simulate([])
        self.assertEqual((f.calls, result["tasks"][0]["status"]), ([], "evidence"))


class LentStampTests(Base):
    def test_borrower_is_reopened_when_the_lent_file_changes(self):
        f = self.fixture(test_port.TestProject)
        (f.root / "a.txt").write_text("a")
        f.p.checks["owner"] = {"argv": [sys.executable, "-c", "print('OWNER OK')"], "pass": "OWNER OK"}
        f.p.tasks[0]["files"] = ["a.txt"]
        f.p.tasks[1].update(needs=[], checks=["owner"])
        answers = [dict(BLOCKED, handoff=["counter.txt"]), FIX]

        async def worker(*args):
            return answers.pop(0)
        asyncio.run(asyncio.wait_for(execute(f.p, f.db, "start", worker), 15))
        self.assertEqual(meta(f.db, "phase"), "complete")
        with f.db:
            self.assertEqual(freshness.refresh(f.p, f.db), set())
        (f.root / "counter.txt").write_text("0")
        with f.db:
            self.assertEqual(freshness.refresh(f.p, f.db, changed={"counter.txt": "other"}), {"a", "b"})
            for key in "ab":
                event(f.db, key, "verified", "again")
                freshness.accept(f.p, f.db, key)
        (f.root / "counter.txt").write_text("1")
        with f.db:
            self.assertEqual(freshness.refresh(f.p, f.db), {"a", "b"})


class ProbeReasonTests(Base):
    def setUp(self):
        case = self.case = self.fixture(test_unblocking.CaptureTests)
        f = self.f = case.f
        f.p.config["verification"]["lookahead"] = 1
        f.p.items["demo"].update(missing_marker="missing", needs=["prior"])
        (f.root / "prior.txt").write_text("0")
        f.p.checks["prior"] = {"argv": [sys.executable, "-c",
            "from pathlib import Path; assert Path('prior.txt').read_text() == '1'; print('PRIOR OK')"],
            "pass": "PRIOR OK"}
        prior = dict(id="prior", milestone="one", goal="prior", accept="prior", files=["prior.txt"],
                     checks=["prior"], needs=[])
        f.p.items["prior"] = prior
        f.p.tasks.insert(0, prior)
        with f.db:
            f.db.execute("INSERT INTO jobs(id,status) VALUES ('prior','pending')")

    def prepared(self, *answers):
        f, left = self.f, list(answers)

        async def worker(p, task, *args):
            if "assignment" in task:
                return left.pop(0)
            while not f.db.execute("SELECT 1 FROM events WHERE note LIKE 'Capture deferred%'").fetchone():
                await asyncio.sleep(0.02)
            return dict(outcome="proposed", summary="Set", edits=[dict(path="prior.txt", old="0", new="1")])
        asyncio.run(asyncio.wait_for(execute(f.p, f.db, "start", worker), 20))
        self.assertFalse(left)
        return self.case.requests()

    def test_rejected_early_probe_reaches_the_next_planner_once(self):
        f = self.f
        requests = self.prepared(probing("bad"), probing("print"), dict(plan(), gaps=[], probes=[]), verdict())
        self.assertEqual(meta(f.db, "phase"), "complete")
        self.assertIn("Syntax error", requests[1]["missing"])
        self.assertIn("Syntax error", requests[1]["probe_failures"][0])
        self.assertNotIn("probe_failures", requests[2])
        self.assertNotIn("probe_failures", state(f.p, f.db, "demo"))

    def test_unavailable_early_reference_reaches_the_next_planner(self):
        script = self.f.root / "run.py"
        script.write_text(script.read_text().replace(
            'print("missing")\n', 'print("missing")\n    print("detail\\n" * 500)\n'))
        requests = self.prepared(probing("absent"), dict(plan(), gaps=[], probes=[]), verdict())
        self.assertIn("not mounted", requests[1]["missing"])


class CleanupTests(Base):
    def setUp(self):
        self.f = self.fixture(test_port.TestProject)

    def test_second_cancellation_still_kills_a_stubborn_worker(self):
        p = self.f.p
        folder = p.local / "runs/one"
        folder.mkdir(parents=True)
        stubborn = [sys.executable, "-c", "import signal, time; from pathlib import Path; "
                    "signal.signal(signal.SIGTERM, signal.SIG_IGN); Path('up').touch(); time.sleep(30)"]

        async def run():
            task = asyncio.create_task(run_worker(p, dict(p.items["a"]), 0, "", folder, lambda **_: None, stubborn))
            while not (self.f.root / "up").exists():
                await asyncio.sleep(0.02)
            pid, = p.worker_sessions
            task.cancel()
            await asyncio.sleep(0.3)
            task.cancel()
            await asyncio.wait([task])
            self.assertTrue(task.cancelled())
            return pid
        pid = asyncio.run(run())
        try:
            os.killpg(pid, 0)
        except (ProcessLookupError, PermissionError):
            return
        os.killpg(pid, signal.SIGKILL)
        self.fail("The worker group is still running")

    def test_resume_waits_for_a_check_group_that_is_exiting(self):
        p = self.f.p
        lease = p.local / "check.json"
        lease.write_text(json.dumps(dict(check="counter", pid=1)))
        with patch("os.killpg", side_effect=[PermissionError, ProcessLookupError]):
            reconcile(p)
        self.assertFalse(lease.exists())


if __name__ == "__main__":
    unittest.main()
