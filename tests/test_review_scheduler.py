"""Pausing a trial, retained repairs, loans and transport failures. Offline only."""
import asyncio
import os
import sys
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

import test_port
from test_unblocking import Base
import test_verification
from test_verification import plan, verdict
from portkit import freshness
from portkit.integration import EvidenceUnavailable, Mismatch
from portkit.project import event, meta, put, snapshot
from portkit.scheduler import Outdated, Scheduler, execute
from portkit.verification import Request, save, state, step_id

SLOW = """
import signal, sys, time
from pathlib import Path
def leave(*_):
    time.sleep(1.2)
    sys.exit(1)
if Path("counter.txt").read_text() == "0":
    sys.exit("zero")
signal.signal(signal.SIGTERM, leave)
Path("started").touch()
time.sleep(20)
"""
HANDOFF = dict(outcome="blocked", summary="The fault lies elsewhere", edits=[], handoff=["counter.txt"])
FIX = dict(outcome="proposed", summary="Increment", handoff=[],
           edits=[dict(path="counter.txt", old="0", new="1")])


class PauseTests(Base):
    def setUp(self):
        f = self.f = self.fixture(test_port.TestProject)
        (f.root / "slow.py").write_text(SLOW)
        (f.root / "b.txt").write_text("b")
        f.p.checks["counter"]["argv"][1] = "slow.py"
        f.p.checks["fails"] = {"argv": [sys.executable, "-c", "raise SystemExit(1)"], "pass": "NEVER"}
        f.p.tasks[1].update(needs=[], files=["b.txt"], checks=["fails"])

    def pause(self, before_stop=lambda: None):
        f = self.f

        async def worker(p, task, *args):
            if task["id"] == "a":
                return FIX
            while not (f.root / "started").exists():
                await asyncio.sleep(0.02)
            before_stop()
            p.stop.touch()
            # Finishing this case wakes the loop, so it sees STOP before execute() does.
            return dict(outcome="blocked", summary="Done", edits=[])
        asyncio.run(asyncio.wait_for(execute(f.p, f.db, "start", test_port.approving(worker)), 15))

    def test_pause_waits_for_a_slow_check_and_restores_the_trial(self):
        self.pause()
        f = self.f
        self.assertEqual(meta(f.db, "phase"), "paused")
        self.assertEqual((f.root / "counter.txt").read_text(), "0")
        for name in ("integration.json", "check.json"):
            self.assertFalse((f.p.local / name).exists())

    def test_unresolved_trial_is_not_recorded_as_paused(self):
        f = self.f
        with self.assertRaisesRegex(ValueError, "Concurrent edit during trial"):
            self.pause(lambda: (f.root / "counter.txt").write_text("someone else"))
        self.assertEqual(meta(f.db, "phase"), "blocked")
        self.assertEqual((f.root / "counter.txt").read_text(), "someone else")
        self.assertTrue((f.p.local / "integration.json").exists())


class RetainedRepairTests(Base):
    def test_broken_experiment_reaches_review_after_the_failing_check_passes(self):
        f = self.fixture(test_verification.VerificationTests)
        (f.root / "count").write_text("0")
        f.p.checks["unit"] = {"argv": [sys.executable, "-c",
            "from pathlib import Path; assert Path('count').read_text() == '1'; print('UNIT')"], "pass": "UNIT"}
        f.p.items["demo"]["checks"] = ["unit", "proof"]
        save(f.p, f.db, "demo", dict(plan=plan(test="broken"), round=1))
        result = f.simulate([dict(outcome="proposed", summary="Increment", edits=[
            dict(path="count", old="0", new="1")]), verdict("revise"), plan(), verdict()])
        self.assertEqual(f.calls, ["implementation", "review", "plan", "review"])
        self.assertEqual(result["phase"], "complete")
        self.assertEqual((f.root / "count").read_text(), "1")


class LoanTests(Base):
    def setUp(self):
        f = self.f = self.fixture(test_port.TestProject)
        (f.root / "a.txt").write_text("a")
        f.p.checks["owner"] = {"argv": [sys.executable, "-c", "print('OWNER OK')"], "pass": "OWNER OK"}
        f.p.tasks[0]["files"] = ["a.txt"]
        f.p.tasks[1].update(needs=[], checks=["owner"])
        self.briefs = []

    def run_with(self, *answers):
        left = list(answers)

        async def worker(p, task, *args):
            self.briefs.append(task)
            return left.pop(0)
        asyncio.run(asyncio.wait_for(execute(self.f.p, self.f.db, "start", test_port.approving(worker)), 15))
        self.assertFalse(left)
        return {task["id"]: task for task in snapshot(self.f.p, self.f.db)["tasks"]}

    def test_traced_import_of_another_case_is_lent(self):
        f = self.f
        (f.root / "src").mkdir()
        (f.root / "src/engine.py").write_text("VALUE = 0\n")
        (f.root / "test.py").write_text("from src import engine\nif engine.VALUE == 1: print('ONE PASS')\n")
        f.p.tasks[1]["files"] = ["src/engine.py"]
        self.assertIn("src/engine.py", freshness.sources(f.p, f.p.items["a"]))
        self.run_with(dict(HANDOFF, handoff=["src/engine.py"]), dict(FIX, edits=[
            dict(path="src/engine.py", old="VALUE = 0", new="VALUE = 0 + 1")]))
        self.assertEqual(meta(f.db, "phase"), "complete")

    def test_a_repair_gets_no_merit_for_experiments_another_one_solved(self):
        f = self.fixture(test_verification.VerificationTests)
        s, steps = Scheduler(f.p, f.db), [plan(test=name)["steps"][0] for name in ("one", "two", "three")]
        ids = [step_id(step) for step in steps]

        def failing(*numbers):
            return Request("review", failure="x", failures=[dict(step=n, error="x") for n in numbers])

        def run(error):
            save(f.p, f.db, "demo", dict(plan=dict(plan(), steps=steps), repair=2, failing=ids))
            with patch.object(s, "control", side_effect=error):
                got = asyncio.run(s.still_fails(f.task, "proof", f.p.local / "runs" / uuid4().hex))
            self.assertFalse(s.rebasing)
            return got, state(f.p, f.db, "demo")["failing"]

        self.assertEqual(run(failing(2, 3)), (None, ids[1:]))
        self.assertEqual(run(Mismatch("later", 7)), (7, ids))
        for solved in (None, failing(1, 3), Request("review", failure=""), EvidenceUnavailable("gone")):
            with self.assertRaisesRegex(Outdated, "changed what fails here"):
                run(solved)

    def test_a_gate_that_runs_alone_makes_the_logs_it_reads(self):
        f = self.fixture(test_verification.VerificationTests)
        f.p.checks["unit"] = {"argv": [sys.executable, "-c", "print('UNIT')"], "pass": "UNIT"}
        f.p.items["demo"]["checks"] = ["unit", "proof"]
        (f.root / "count").write_text("0")
        s, folder, rows = Scheduler(f.p, f.db), f.p.local / "runs" / uuid4().hex, []
        steps = [plan(checks=["unit"], test="")["steps"][0], plan()["steps"][0]]
        save(f.p, f.db, "demo", dict(plan=dict(plan(), steps=steps), repair=2, failing=["x", step_id(steps[1])]))

        def credit(p, task, data, logs):
            rows.extend((r["check"], (p.root / r["log"]).is_file()) for r in logs)
            return {}, []
        with patch("portkit.verification.live_credit", credit):
            asyncio.run(s.still_fails(f.p.items["demo"], "proof", folder))
        self.assertEqual(rows, [("unit", True)])

    def test_the_longest_wait_for_files_goes_first(self):
        s, got = Scheduler(self.f.p, self.f.db), []
        s.editing = {"x": {"a"}}

        async def claim(key, *names):
            await s.claim({"id": key, "files": names})
            got.append(key)

        async def scenario():
            wide = asyncio.create_task(claim("wide", "x", "y"))
            await asyncio.sleep(0)
            late = asyncio.create_task(claim("late", "y"))
            await claim("other", "z")
            # A holder may claim its own files again, or both would wait for each other.
            await claim("a", "x")
            await asyncio.sleep(0.5)
            self.assertEqual(got, ["other", "a"])
            del s.editing["x"]
            await wide
            self.assertFalse(late.done())
            s.editing = {}
            await late

        with patch.object(s, "record"):
            asyncio.run(asyncio.wait_for(scenario(), 5))
        self.assertEqual(got, ["other", "a", "wide", "late"])
        self.assertEqual(s.queued, {})

    def share(self, start, *fixes):
        """Two cases need their own line of one file. Both ask a worker before either lands."""
        f = self.f
        f.p.sharing, turns, both = 2, [], asyncio.Event()
        (f.root / "counter.txt").write_text(start)
        for task, name, line in zip(f.p.tasks, ("one", "two"), ("a=1", "b=1")):
            code = f"import sys; sys.exit({line!r} not in open('counter.txt').read().split() or print('MET'))"
            f.p.checks[name] = {"argv": [sys.executable, "-c", code], "pass": "MET"}
            task.update(files=["counter.txt"], checks=[name], needs=[])
        left = {"a": list(fixes[0]), "b": list(fixes[1])}

        async def worker(p, task, *args):
            turns.append(task["id"])
            if len(turns) == 2:
                both.set()
            await both.wait()
            if len(turns) == 2 and task["id"] == "b":
                await asyncio.sleep(0.5)  # The first case lands in between.
            old, new = left[task["id"]].pop(0)
            return dict(FIX, edits=[dict(path="counter.txt", old=old, new=new)])

        asyncio.run(asyncio.wait_for(execute(f.p, f.db, "start", test_port.approving(worker)), 20))
        self.assertEqual(meta(f.db, "phase"), "complete", [tuple(r) for r in f.db.execute("SELECT task,status,note FROM events")])
        return turns, (f.root / "counter.txt").read_text()

    def test_repairs_of_different_lines_share_a_file(self):
        self.assertEqual(self.share("a=0 b=0", [("a=0", "a=1")], [("b=0", "b=1")]), (["a", "b"], "a=1 b=1"))
        self.assertFalse(self.f.db.execute("SELECT 1 FROM events WHERE note LIKE 'Another repair%'").fetchone())

    def test_overlapping_repairs_recheck_without_a_failure(self):
        turns, text = self.share("a=0 b=0", [("a=0 b=0", "a=1 b=0")], [("a=0 b=0", "a=0 b=1"), ("b=0", "b=1")])
        self.assertEqual((turns, text), (["a", "b", "b"], "a=1 b=1"))
        self.assertTrue(self.f.db.execute("SELECT 1 FROM events WHERE note LIKE 'Another repair changed these lines%'").fetchone())
        self.assertFalse(self.f.db.execute("SELECT 1 FROM events WHERE status IN ('retry','replan')").fetchone())

    def test_a_repair_nobody_needs_anymore_is_dropped(self):
        turns, text = self.share("a=0 b=0 c=0", [("a=0 b=0", "a=1 b=1")], [("c=0", "c=0 b=1")])
        self.assertEqual((turns, text), (["a", "b"], "a=1 b=1 c=0"))
        self.assertTrue(self.f.db.execute("SELECT 1 FROM events WHERE note LIKE 'Another repair changed what fails%'").fetchone())

    def test_cases_check_a_shared_file_together_but_repair_it_in_turn(self):
        f = self.f
        first, second = f.p.tasks
        first["files"], second["files"], second["needs"] = ["counter.txt"], ["counter.txt"], []
        (f.root / "meet.py").write_text("""
import os, sys, time
from pathlib import Path
Path("seen-" + os.environ["CODEX_PORT_CHECK"]).touch()
if Path("counter.txt").read_text() == "0":
    sys.exit("zero")
print("MET")
""")
        for task, name in ((first, "one"), (second, "two")):
            f.p.checks[name] = {"argv": [sys.executable, "meet.py"], "pass": "MET"}
            task["checks"] = [name]
        workers = []

        async def worker(p, task, *args):
            workers.append(task["id"])
            # The other case checks while this repair holds the file. Its own repair has to wait.
            while not all((f.root / f"seen-{name}").exists() for name in ("one", "two")):
                await asyncio.sleep(0.02)
            await asyncio.sleep(0.5)
            self.assertEqual(len(workers), 1)
            waits = f.db.execute("SELECT note FROM events WHERE note LIKE 'Waiting for the repair of%'").fetchall()
            self.assertEqual([row[0] for row in waits], [f"Waiting for the repair of {workers[0]} to these files"])
            return FIX
        asyncio.run(asyncio.wait_for(execute(f.p, f.db, "start", test_port.approving(worker)), 15))
        self.assertEqual((meta(f.db, "phase"), len(workers)), ("complete", 1))
        note = f.db.execute("SELECT count(*) FROM events WHERE note LIKE 'Another repair changed%'").fetchone()[0]
        self.assertEqual(note, 1)

    def ordered(self, *answers):
        """Case a compares in order and says how far it got. It passes at 3."""
        f = self.f
        f.p.tasks[0]["files"], f.p.tasks[1]["files"] = ["counter.txt"], ["a.txt"]
        f.p.checks["counter"]["argv"] = [sys.executable, "-c", """
import sys
from pathlib import Path
n = int(Path("counter.txt").read_text())
print("ONE PASS" if n == 3 else f"PORT_PROGRESS {n}")
sys.exit(n != 3)
"""]
        return self.run_with(*answers)

    def step(self, old, new):
        return dict(FIX, edits=[dict(path="counter.txt", old=old, new=new)])

    def test_a_repair_that_moves_the_first_difference_later_is_kept(self):
        result = self.ordered(self.step("0", "1"), self.step("1", "2"), self.step("2", "3"))
        self.assertEqual((meta(self.f.db, "phase"), result["a"]["failures"]), ("complete", 0))
        self.assertNotIn("rejected", self.briefs[2])

    def test_a_repair_without_progress_is_undone(self):
        (self.f.root / "counter.txt").write_text("2")
        self.ordered(self.step("2", "1"), self.step("2", "3"))
        self.assertEqual(meta(self.f.db, "phase"), "complete")
        self.assertEqual(self.briefs[1]["rejected"]["edits"][0]["new"], "1")

    def test_pattern_match_and_named_input_are_lent_and_a_check_program_is_not(self):
        f = self.f
        s = Scheduler(f.p, f.db)
        for inputs in (["*.txt"], ["counter.txt"]):
            f.p.checks["counter"]["inputs"] = inputs
            self.assertEqual(s.lend(f.p.items["a"], ["counter.txt"]), ["counter.txt"])
        f.p.tasks[0]["inputs"] = ["counter.txt"]
        self.assertEqual(s.lend(f.p.items["a"], ["counter.txt"]), ["counter.txt"])
        f.p.tasks[1]["files"] = ["counter.txt", "test.py"]
        with self.assertRaisesRegex(ValueError, "Cannot lend test.py. A check of this case runs it"):
            s.lend(f.p.items["a"], ["test.py"])

    def test_refused_handoff_gets_a_lead_assessment_first(self):
        f = self.f
        f.p.config["verification"] = {"lookahead": 0}
        (f.root / "b.txt").write_text("b")
        f.p.tasks[1]["files"] = ["b.txt"]
        self.run_with(HANDOFF, dict(summary="Nothing to change", actions=[], handoff=[]))
        self.assertEqual(self.briefs[1]["assignment"], "triage")
        self.assertIn("Cannot lend counter.txt", self.briefs[1]["context"]["failure"])

    def test_loan_ends_with_its_repair_and_leaves_a_record(self):
        f = self.f
        self.run_with(HANDOFF, FIX)
        self.assertEqual(meta(f.db, "phase"), "complete")
        saved = state(f.p, f.db, "a")
        self.assertNotIn("borrow", saved)
        self.assertEqual(saved["lent"], ["counter.txt"])
        self.assertEqual(Scheduler(f.p, f.db).scope("a"), ["a.txt"])

    def test_file_lent_by_a_diagnosis_waits_for_its_active_owner(self):
        f = self.f
        f.p.config["verification"] = {"lookahead": 0}
        f.p.tasks[0]["files"] = []
        f.p.checks["owner"] = f.p.checks["counter"]
        editing, overlap, roles = set(), [], []

        def granted():
            return f.db.execute("SELECT 1 FROM events WHERE task='a' AND note LIKE '%Lent for one repair%'").fetchone()

        async def worker(p, task, *args):
            roles.append((task["id"], task.get("assignment", "implementation")))
            if "assignment" in task:
                return dict(summary="The counter lives in b", actions=["Set it"], handoff=["counter.txt"])
            overlap.extend(editing)
            editing.add(task["id"])
            while task["id"] == "b" and not granted() and "a" not in editing:
                await asyncio.sleep(0.02)
            editing.remove(task["id"])
            return FIX
        asyncio.run(asyncio.wait_for(execute(f.p, f.db, "start", test_port.approving(worker)), 15))
        self.assertEqual(overlap, [])
        self.assertEqual(meta(f.db, "phase"), "complete")
        self.assertEqual(sorted(roles), [("a", "triage"), ("b", "implementation")])

    def test_later_repair_of_a_case_without_files_locates_its_source_again(self):
        f = self.f
        f.p.config["verification"] = {"lookahead": 0}
        f.p.tasks[0]["files"] = []
        located = dict(summary="The counter lives in b", actions=["Set it"], handoff=["counter.txt"])
        self.run_with(located, FIX)
        self.assertEqual(meta(f.db, "phase"), "complete")
        (f.root / "counter.txt").write_text("0")
        with f.db:
            put(f.db, "phase", "ready")
        self.run_with(located, FIX)
        self.assertEqual(meta(f.db, "phase"), "complete")

    def test_saved_loan_is_dropped_once_no_case_may_edit_the_file(self):
        f = self.f
        save(f.p, f.db, "a", dict(borrow=["counter.txt", "b.txt"], actions=["Change both"]))
        f.p.tasks[1]["files"] = ["b.txt"]
        self.assertEqual(Scheduler(f.p, f.db).scope("a"), ["a.txt", "b.txt"])
        self.assertEqual(state(f.p, f.db, "a"), dict(borrow=["b.txt"], actions=["Change both"]))
        f.p.tasks[1]["files"] = ["other.txt"]
        self.assertEqual(Scheduler(f.p, f.db).scope("a"), ["a.txt"])
        self.assertEqual(state(f.p, f.db, "a"), {})


class RecoveryTests(Base):
    def setUp(self):
        self.f = self.fixture(test_port.TestProject)
        self.s = Scheduler(self.f.p, self.f.db)

    def test_deferred_preparation_names_an_error_without_a_message(self):
        f, s = self.f, self.s
        task = dict(f.p.items["a"], evidence_gate="counter")

        async def fails(*args, **kwargs):
            raise TimeoutError

        async def missing(*args, **kwargs):
            raise EvidenceUnavailable("missing")

        async def planned(*args):
            save(f.p, f.db, "a", dict(probes=[{}]))
        for check, investigate, note in ((fails, None, "Preparation deferred: TimeoutError"),
                                         (missing, fails, "Preparation deferred: TimeoutError"),
                                         (missing, planned, "Capture deferred: TimeoutError")):
            s.run_check, s.investigate = check, investigate
            with patch("portkit.verification.capture", fails):
                asyncio.run(s.prepare(task))
            self.assertEqual(f.state()["tasks"][0]["note"], note)

    def test_heartbeat_is_fresh_before_the_startup_scan(self):
        pulse = self.f.p.local / "heartbeat"
        pulse.touch()
        os.utime(pulse, (0, 0))
        ages = []

        def scan(*args, **kwargs):
            ages.append(time.time() - pulse.stat().st_mtime)
            os.utime(pulse, (0, 0))
            return set()
        with patch("portkit.freshness.refresh", scan), patch.object(self.s, "recheck_inputs", scan):
            self.s.start("start")
        self.assertEqual(len(ages), 2)
        self.assertLess(max(ages), 30)

    def test_disconnect_during_triage_is_retried(self):
        f = self.f
        f.p.config["verification"] = {"lookahead": 0}

        async def disconnect(*args):
            raise ConnectionError("Codex disconnected")
        self.s.worker = disconnect
        with f.db:
            event(f.db, "a", "replan", "Counter stays zero")
        asyncio.run(self.s.attempt(f.p.items["a"], f.db.execute("SELECT * FROM jobs WHERE id='a'").fetchone()))
        task = f.state()["tasks"][0]
        self.assertEqual((task["status"], task["failures"], task["note"]), ("retry", 1, "Codex disconnected"))
        self.assertEqual(state(f.p, f.db, "a")["triage"]["failure"], "Counter stays zero")


if __name__ == "__main__":
    unittest.main()
