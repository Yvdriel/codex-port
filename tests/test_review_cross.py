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
from portkit.verification import save, state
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
        return f, test_port.approving(worker)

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


class InputsDuringCheckTests(Base):
    """A pass counts only for the inputs its check batch started with."""

    def setUp(self):
        f = self.f = self.fixture(test_port.TestProject)
        for name in ("data.txt", "b.txt"):
            (f.root / name).write_text("old")
        f.p.checks["counter"]["inputs"] = ["data.txt", "b.txt"]
        f.p.items["b"]["files"] = ["b.txt"]
        self.calls = 0

    def scheduler(self, *names):
        """Each name is a file somebody edits right after the next passing check."""
        left = list(names)

        async def worker(*args):
            self.calls += 1
            return FIX
        s = Scheduler(self.f.p, self.f.db, test_port.approving(worker))
        real = s.run_check

        async def run_check(*args, **kwargs):
            result = await real(*args, **kwargs)
            if left and (name := left.pop(0)):
                (self.f.root / name).write_text(f"edit {len(left)}")
            return result
        s.run_check = run_check
        return s

    def attempt(self, s, key="a"):
        row = self.f.db.execute("SELECT * FROM jobs WHERE id=?", (key,)).fetchone()
        asyncio.run(s.attempt(self.f.p.items[key], row))
        return self.f.db.execute("SELECT status,note FROM jobs WHERE id=?", (key,)).fetchone()

    def counter(self, value):
        (self.f.root / "counter.txt").write_text(value)

    def test_edit_during_a_passing_check_is_not_verified(self):
        self.counter("1")
        s = self.scheduler("data.txt")
        status, note = self.attempt(s)
        self.assertEqual(status, "pending")
        self.assertIn("data.txt", note)
        self.assertFalse(meta(self.f.db, "fresh:a"))
        self.assertEqual(self.attempt(s)["status"], "verified")
        saved = json.loads(meta(self.f.db, "fresh:a"))["files"]
        self.assertEqual(saved["data.txt"], freshness.file_hash(self.f.root / "data.txt"))
        self.assertEqual(self.calls, 0)

    def test_edit_during_a_trial_keeps_the_repair_and_rechecks(self):
        s = self.scheduler("data.txt")
        self.assertEqual(self.attempt(s)["status"], "pending")
        self.assertEqual((self.f.root / "counter.txt").read_text(), "1")
        self.assertFalse(meta(self.f.db, "fresh:a"))
        self.assertEqual(self.attempt(s)["status"], "verified")
        self.assertEqual(self.calls, 1)

    def test_check_output_is_accepted_the_second_time_despite_other_progress(self):
        self.counter("1")
        s = self.scheduler("data.txt", "data.txt")
        self.assertEqual(self.attempt(s)["status"], "pending")
        with s.db:
            s.progressed("verified:b")
        self.assertEqual(self.attempt(s)["status"], "verified")

    def test_own_retained_repair_starts_a_new_count(self):
        s = self.scheduler("data.txt", "data.txt", "data.txt")
        self.counter("1")
        self.assertEqual(self.attempt(s)["status"], "pending")
        self.counter("0")
        self.assertEqual(self.attempt(s)["status"], "pending")
        self.assertEqual(self.attempt(s)["status"], "verified")

    def test_edited_source_is_never_excused_and_parks_after_three_moves(self):
        self.counter("1")
        s = self.scheduler("b.txt", "b.txt", None)
        for status in ("pending", "pending", "verified"):
            self.assertEqual(self.attempt(s)["status"], status)
        with self.f.db:
            event(self.f.db, "a", "pending", "Again")
            self.f.db.execute("DELETE FROM meta WHERE key='fresh:a'")
        s = self.scheduler("b.txt", "b.txt", "b.txt")
        for status in ("pending", "pending", "blocked"):
            self.assertEqual(self.attempt(s)["status"], status)
        self.assertEqual(json.loads(meta(self.f.db, f"gap:{self.f.p.version}:a"))[0]["kind"], "conflict")
        self.assertFalse(meta(self.f.db, "fresh:a"))

    def test_lent_module_does_not_look_edited_because_its_imports_join_the_stamp(self):
        f = self.f
        (f.root / "lib").mkdir()
        (f.root / "lib/engine.py").write_text("import helper\nVALUE = 0\n")
        (f.root / "lib/helper.py").write_text("")
        (f.root / "test.py").write_text(
            "from pathlib import Path\nif 'VALUE = 1' in Path('lib/engine.py').read_text(): print('ONE PASS')\n")
        f.p.items["b"].update(needs=[], files=["lib/engine.py"])
        s = self.scheduler()
        save(f.p, f.db, "a", dict(borrow=["lib/engine.py"], actions=["Set it"]))
        s.borrowed["a"] = ["lib/engine.py"]

        async def worker(*args):
            return dict(FIX, edits=[dict(path="lib/engine.py", old="VALUE = 0", new="VALUE = 1")])
        s.worker = test_port.approving(worker)
        self.assertEqual(self.attempt(s)["status"], "verified")
        self.assertIn("lib/helper.py", json.loads(meta(f.db, "fresh:a"))["files"])


class PassingOutputTests(Base):
    """A passing check that keeps writing tracked files must not hold the run."""

    def finish(self, body, files=("counter.txt",)):
        f = self.fixture(test_port.TestProject)
        (f.root / "counter.txt").write_text("1")
        (f.root / "out").mkdir()
        (f.root / "test.py").write_text("import os, time\nfrom pathlib import Path\n" + body + "print('ONE PASS')\n")
        f.p.checks["counter"]["inputs"] = ["build.bin", "out/*.txt"]
        for item in f.p.tasks:
            item["files"] = list(files)
        asyncio.run(asyncio.wait_for(execute(f.p, f.db, "start", None), 15))
        self.assertLessEqual(f.db.execute("SELECT max(attempt) FROM jobs").fetchone()[0], 4)
        return f

    def test_rewritten_and_uniquely_named_output_completes(self):
        for body in ("Path('build.bin').write_text(str(os.getpid()))\n"
                     "Path(f'out/{time.time_ns()}.txt').write_text('x')\n",
                     "for old in Path('out').iterdir(): old.unlink()\n"
                     "Path(f'out/{time.time_ns()}.txt').write_text('x')\n"):
            with self.subTest(body=body):
                f = self.finish(body)
                self.assertEqual(meta(f.db, "phase"), "complete")

    def test_check_that_keeps_moving_inputs_parks_instead_of_looping(self):
        build = "Path('build.bin').write_text(str(os.getpid()))\n"
        fresh = "Path(f'out/{time.time_ns()}.txt').write_text('open')\n"
        clear = "for old in Path('out').iterdir(): old.unlink()\n"
        close = "for old in sorted(Path('out').iterdir())[-1:]: old.write_text('closed')\n"
        both = ("counter.txt", "build.bin")
        for body, files in ((build, both), (build + fresh, both), (build + clear + fresh, both),
                            (close + fresh, ("counter.txt",))):
            with self.subTest(body=body):
                f = self.finish(body, files)
                self.assertEqual(meta(f.db, "phase"), "blocked")
                self.assertEqual(json.loads(meta(f.db, f"gap:{f.p.version}:a"))[0]["kind"], "conflict")

    def test_moving_inputs_hold_a_case_until_a_signal_or_the_next_launch(self):
        f = self.finish("Path('build.bin').write_text(str(os.getpid()))\n", ("counter.txt", "build.bin"))
        (f.root / "test.py").write_text("print('ONE PASS')\n")
        s = Scheduler(f.p, f.db, None)
        with f.db:
            s.hold("a")
        s.moves["a"] = [3, set()]
        self.assertFalse(s.recheck_inputs())
        self.assertIn("a", s.moves)
        signal_file = f.p.local / "recheck/a"
        signal_file.parent.mkdir(exist_ok=True)
        signal_file.write_text("The check no longer rewrites its source")
        self.assertTrue(s.recheck_inputs())
        self.assertNotIn("a", s.moves)
        with f.db:
            event(f.db, "a", "blocked", "Again")
        asyncio.run(asyncio.wait_for(execute(f.p, f.db, "resume", None), 15))
        self.assertEqual(meta(f.db, "phase"), "complete")

    def test_signal_written_during_the_last_check_is_not_lost(self):
        f = self.finish("signal, runs = Path('.port/local/recheck/a'), Path('.port/local/runs.txt')\n"
                        "if not signal.exists(): Path('build.bin').write_text(str(os.getpid()))\n"
                        "with runs.open('a') as out: out.write('x')\n"
                        "if runs.read_text() == 'xxx':\n"
                        "    signal.parent.mkdir(exist_ok=True)\n"
                        "    signal.write_text('Stopped the tool that rewrote it')\n",
                        ("counter.txt", "build.bin"))
        self.assertEqual(meta(f.db, "phase"), "complete")

    def test_moving_source_that_already_reopened_a_case_is_rechecked_at_the_next_launch(self):
        f = self.fixture(test_port.TestProject)
        (f.root / "counter.txt").write_text("1")
        (f.root / "test.py").write_text("import os, sys\nfrom pathlib import Path\n"
            "if Path('writer.on').exists(): Path('build.bin').write_text(str(os.getpid()))\n"
            "if not Path('need.txt').exists(): sys.exit(77)\nprint('ONE PASS')\n")
        f.p.checks["counter"].update(inputs=["need.txt"], unavailable_exit=77)
        for item in f.p.tasks:
            item["files"] = ["counter.txt", "build.bin"]
        for name in ("build.bin", "writer.on"):
            (f.root / name).write_text("old")
        s = Scheduler(f.p, f.db, None)

        def attempt():
            asyncio.run(s.attempt(f.p.items["a"], f.db.execute("SELECT * FROM jobs WHERE id='a'").fetchone()))
            return f.db.execute("SELECT status FROM jobs WHERE id='a'").fetchone()[0]
        self.assertEqual(attempt(), "evidence")
        (f.root / "need.txt").write_text("arrived")
        self.assertTrue(s.recheck_inputs())
        self.assertEqual([attempt() for _ in range(3)], ["pending", "pending", "blocked"])
        self.assertFalse(s.recheck_inputs())
        (f.root / "writer.on").unlink()  # Not a tracked input, so nothing else shows the change.
        asyncio.run(asyncio.wait_for(execute(f.p, f.db, "resume", None), 15))
        self.assertEqual(meta(f.db, "phase"), "complete")

    def test_new_inputs_during_unrelated_checks_all_wake_a_parked_case(self):
        f = self.fixture(test_port.TestProject)
        (f.root / "fix").mkdir()
        (f.root / "need.py").write_text("import sys\nfrom pathlib import Path\n"
            "if len(list(Path('fix').glob('*.json'))) < 2: sys.exit(77)\nprint('ONE PASS')\n")
        f.p.checks["b"] = dict(f.p.checks["counter"], argv=[sys.executable, "need.py"],
                               inputs=["fix/*.json"], unavailable_exit=77)
        f.p.items["b"].update(needs=[], checks=["b"])
        s = Scheduler(f.p, f.db, None)
        row = f.db.execute("SELECT * FROM jobs WHERE id='b'").fetchone()
        asyncio.run(s.attempt(f.p.items["b"], row))

        async def unrelated(name):
            with progress.checking(s, False):
                (f.root / f"fix/{name}.json").write_text(name)
        for name in ("one", "two"):
            asyncio.run(unrelated(name))
            self.assertTrue(s.recheck_inputs(), name)
            asyncio.run(s.attempt(f.p.items["b"], f.db.execute("SELECT * FROM jobs WHERE id='b'").fetchone()))
        self.assertEqual(f.db.execute("SELECT status FROM jobs WHERE id='b'").fetchone()[0], "verified")

    def test_receipts_and_edits_between_rounds_cost_no_extra_check(self):
        f = self.fixture(test_verification.VerificationTests)
        script = f.root / "run.py"
        script.write_text(script.read_text().replace("if key == 'proof':\n", """if key == 'proof':
    folder = Path('.port/local/comparisons/demo')
    folder.mkdir(parents=True, exist_ok=True)
    (folder / 'actual.json').write_text(str(os.getpid()))
"""))
        (f.root / "shared.txt").write_text("old")
        f.p.checks["proof"]["inputs"] = ["shared.txt"]
        answers = [plan(), verdict()]

        async def worker(p, task, *args):
            if task["assignment"] == "plan":
                (f.root / "shared.txt").write_text("repaired by another case")
            return answers.pop(0)
        asyncio.run(asyncio.wait_for(execute(f.p, f.db, "start", worker), 15))
        self.assertEqual(meta(f.db, "phase"), "complete")
        self.assertFalse(f.db.execute("SELECT 1 FROM events WHERE note LIKE 'Inputs changed during%'").fetchone())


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
            s.progressed("verified:a")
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
        asyncio.run(asyncio.wait_for(execute(f.p, f.db, "start", test_port.approving(worker)), 15))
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
        asyncio.run(asyncio.wait_for(execute(f.p, f.db, "start", test_port.approving(worker)), 20))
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
