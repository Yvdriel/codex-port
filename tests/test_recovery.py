"""Regression cases for scheduler decisions and foreground recovery."""
import asyncio
import json
import subprocess
import sys
import unittest
from unittest.mock import patch

import test_port
import test_verification
from portkit import cli
from portkit.project import event, meta
from portkit.scheduler import Scheduler, execute


class Recovery(unittest.TestCase):
    def fixture(self, cls=test_port.TestProject):
        f = cls()
        self.addCleanup(f.doCleanups)
        f.setUp()
        return f

    def command(self, f, mode):
        return subprocess.run([sys.executable, "-B", cli.ENTRY, mode], cwd=f.root,
                              text=True, capture_output=True, timeout=12)

    def test_check_diagnostics_never_select_quota(self):
        for text in ("frame rate limit exceeded", "Read runs/af429cb.log", "quota", "usage limit"):
            f = self.fixture(test_verification.VerificationTests)
            s = Scheduler(f.p, f.db)
            with patch("portkit.scheduler.time.time", return_value=100):
                for _ in range(3):
                    s.fail("demo", ValueError(text))
            row = f.db.execute("SELECT status,retry FROM jobs").fetchone()
            self.assertEqual(row["status"], "replan")
            self.assertLessEqual(row["retry"], 104)

    def test_quota_delay_ceilings_and_sixth_failure(self):
        f = self.fixture()
        s = Scheduler(f.p, f.db)
        with patch("portkit.scheduler.time.time", return_value=100), \
                patch("portkit.scheduler.uniform", return_value=1):
            for delay in (60, 120, 240, 480, 960):
                s.fail("a", RuntimeError("429 usage limit"))
                self.assertEqual(f.state()["tasks"][0]["retry"], 100 + delay)
            s.fail("a", RuntimeError("429"))
            self.assertEqual(f.state()["tasks"][0]["status"], "blocked")

    def test_an_account_without_credits_waits_and_parks_nothing(self):
        f, asked, now = self.fixture(), [], [100.0]
        refused = "{'message': 'You’ve hit your usage limit. Buy credits or try again at Dec 27th, 2026 5:36 AM.'}"

        async def worker(p, task, *args):
            asked.append((now[0], task["id"]))
            if now[0] < 8000:
                raise RuntimeError(refused)
            return dict(outcome="proposed", summary="Right",
                        edits=[dict(path="counter.txt", old="0", new="1")])

        async def attempt(s):
            await s.attempt(f.p.items["a"], f.db.execute("SELECT * FROM jobs WHERE id='a'").fetchone())
            return f.db.execute("SELECT status,failures,retry FROM jobs WHERE id='a'").fetchone()

        s = Scheduler(f.p, f.db, test_port.approving(worker))
        with patch("portkit.scheduler.time.time", side_effect=lambda: now[0]), \
                patch("portkit.scheduler.uniform", return_value=0):
            for start in range(100, 100 + 7 * 3600, 3600):
                now[0] = start
                if start >= 8000:
                    break
                self.assertEqual(tuple(asyncio.run(attempt(s))), ("retry", 0, start + 3600))
                now[0] += 10  # Inside the hour nothing asks again and the hour does not move.
                self.assertEqual(tuple(asyncio.run(attempt(s))), ("retry", 0, start + 3600))
            self.assertEqual([at for at, _ in asked], [100, 3700, 7300])
            self.assertEqual(s.outages, {})
            self.assertEqual(asyncio.run(attempt(s))["status"], "verified")

    def test_resume_asks_a_waiting_account_at_once(self):
        f = self.fixture()
        f.db.execute("UPDATE jobs SET status='retry', retry=9e9")
        f.db.commit()
        Scheduler(f.p, f.db).start("resume")
        self.assertEqual([tuple(row) for row in f.db.execute("SELECT DISTINCT retry FROM jobs")], [(0,)])

    def test_quota_errors_do_not_use_up_repairs(self):
        f = self.fixture()
        f.p.config["verification"] = {"lookahead": 0}
        seen = []

        async def worker(p, task, failures, *args):
            seen.append(failures)
            if len(seen) < 4:
                raise RuntimeError("429 usage limit")
            return dict(outcome="proposed", summary="Wrong",
                        edits=[dict(path="counter.txt", old="0", new="2")])
        s = Scheduler(f.p, f.db, test_port.approving(worker))
        for n in range(1, 5):
            asyncio.run(s.attempt(f.p.items["a"], f.db.execute("SELECT * FROM jobs WHERE id='a'").fetchone()))
            row = f.state()["tasks"][0]
            self.assertEqual((row["status"], row["failures"]), ("retry", n // 4))
        self.assertEqual(seen, [0, 0, 0, 0])

    def test_quota_count_ends_with_a_turn_a_failure_parking_or_a_pass(self):
        f = self.fixture()

        async def worker(*args):
            return {}
        s = Scheduler(f.p, f.db, worker)

        def finish(how):
            if how == "turn":
                asyncio.run(s.ask(f.p.items["a"], 0, "", f.p.local, None))
            elif how == "failure":
                s.fail("a", ValueError("counter"))
                # Parking also clears the count, so check that the case is not parked here.
                row = f.state()["tasks"][0]
                self.assertEqual((row["status"], row["failures"]), ("retry", 1))
            else:
                s.record("a", how, "Done")
        with patch("portkit.scheduler.time.time", return_value=100), \
                patch("portkit.scheduler.uniform", return_value=1):
            for how in ("turn", "failure", "blocked", "evidence", "verified"):
                with self.subTest(how=how):
                    for _ in range(5):
                        s.fail("a", RuntimeError("429"))
                    finish(how)
                    s.fail("a", RuntimeError("429"))
                    row = f.state()["tasks"][0]
                    self.assertEqual((row["status"], row["retry"]), ("retry", 160))
                    s.outages.clear()

    def test_locked_init_repairs_stale_phase_after_plan_edit(self):
        for phase in ("running", "checking"):
            f = self.fixture()
            with f.db:
                event(f.db, "", phase, "interrupted")
            plan = f.base / "roadmap.json"
            plan.write_text(plan.read_text().replace("Counter reaches one", "Updated"))
            with cli.lock(f.p):
                self.assertIn("active supervisor", self.command(f, "init").stderr)
            result = self.command(f, "init")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(meta(f.db, "phase"), "ready")
            self.assertEqual(self.command(f, "status").returncode, 0)

    def test_transient_triage_retries_original_request_and_stays_bounded(self):
        for error, attempts in ((RuntimeError("usage limit"), 6), (TimeoutError(), 3)):
            f = self.fixture(test_verification.VerificationTests)
            calls = []

            async def fail(p, task, *args):
                calls.append((task["assignment"], task["context"]["failure"]))
                raise error

            s = Scheduler(f.p, f.db, fail)
            with f.db:
                f.db.execute("UPDATE jobs SET failures=3")
                event(f.db, "demo", "replan", "mismatch")
            for n in range(1, attempts + 1):
                row = f.db.execute("SELECT * FROM jobs").fetchone()
                asyncio.run(s.attempt(f.task, row))
                row = f.db.execute("SELECT * FROM jobs").fetchone()
                quota = isinstance(error, RuntimeError)
                self.assertEqual(row["failures"], 0 if quota else n)
                self.assertEqual(s.outages.get("demo", 0), n if quota and n < attempts else 0)
                self.assertEqual(row["status"], "retry" if n < attempts else "blocked")
            self.assertEqual(calls, [("triage", "mismatch")] * attempts)

    def test_failed_reconciliation_stops_foreground_resume(self):
        f = self.fixture()
        (f.p.local / "integration.json").write_text(json.dumps(dict(
            trial=True, attempt="runs/example", before={"counter.txt": "x"}, after={"counter.txt": "y"})))
        result = self.command(f, "resume")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stderr.count("Concurrent edit during trial: counter.txt"), 1)
        self.assertEqual(meta(f.db, "phase"), "blocked")
        events = f.db.execute("SELECT status,note FROM events WHERE status IN ('recovering','blocked')").fetchall()
        self.assertEqual([tuple(row) for row in events], [("blocked", "Concurrent edit during trial: counter.txt")])

    def test_plan_guard_records_blocked_reason(self):
        f = self.fixture()

        async def change(*args):
            with (f.base / "profile.toml").open("a") as out:
                out.write("\n# changed during repair\n")
            return dict(outcome="proposed", summary="One",
                        edits=[dict(path="counter.txt", old="0", new="1")])

        with self.assertRaisesRegex(ValueError, "Plan changed while running"):
            asyncio.run(execute(f.p, f.db, "start", change))
        self.assertEqual(meta(f.db, "phase"), "blocked")
        self.assertIn("Plan changed while running", f.state()["events"][0]["note"])

    def test_verified_clears_backoff_on_reopened_job(self):
        f = self.fixture()
        s = Scheduler(f.p, f.db)
        for _ in range(2):
            s.fail("a", ValueError("counter"))
        s.record("a", "verified", "OK")
        row = f.state()["tasks"][0]
        self.assertEqual((row["failures"], row["retry"]), (0, 0))
        s.record("a", "pending", "Input changed")
        s.fail("a", ValueError("again"))
        row = f.state()["tasks"][0]
        self.assertEqual((row["failures"], row["status"]), (1, "retry"))

    def test_lookahead_failure_preserves_first_attempt(self):
        f = self.fixture(test_verification.VerificationTests)
        f.enable_builds()

        async def fail(*args):
            raise TimeoutError("author timed out")

        s = Scheduler(f.p, f.db, fail)
        self.assertFalse(s.ready(f.p.items['demo']))
        asyncio.run(s.prepare(f.p.items["demo"]))
        row = f.db.execute("SELECT * FROM jobs WHERE id='demo'").fetchone()
        self.assertEqual((row["status"], row["attempt"], row["failures"], row["retry"]),
                         ("pending", 0, 0, 0))
        self.assertIn("author timed out", row["note"])

    def test_lookahead_gate_error_is_a_pending_note(self):
        f = self.fixture(test_verification.VerificationTests)
        f.enable_builds()
        s = Scheduler(f.p, f.db)
        with patch.object(s, "run_check", side_effect=ValueError("broken gate")):
            asyncio.run(s.prepare(f.p.items["demo"]))
        row = f.db.execute("SELECT * FROM jobs WHERE id='demo'").fetchone()
        self.assertEqual((row["status"], row["failures"]), ("pending", 0))
        self.assertIn("broken gate", row["note"])

    def test_bad_profile_numbers_are_cli_errors(self):
        f = self.fixture()
        path = f.base / "profile.toml"
        initial = path.read_text()
        for setting in ('workers = "2"', 'timeout = "60"', 'workers = true', 'timeout = false'):
            path.write_text(initial.replace("workers = 2", setting))
            result = self.command(f, "init")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("codex-port:", result.stderr)
            self.assertNotIn("Traceback", result.stderr)

    def test_restart_budget_resets_after_healthy_interval(self):
        f = self.fixture()
        clock = [0]
        durations = iter([1, 1, 1, 301, 1])
        calls = []

        def start(*args, **kwargs):
            calls.append(1)
            clock[0] += next(durations)
            if len(calls) == 5:
                with f.db:
                    event(f.db, "", "complete", "done")
            return unittest.mock.Mock(returncode=1)

        with cli.lock(f.p) as lock, patch.object(cli.subprocess, "Popen", side_effect=start), \
                patch.object(cli.time, "monotonic", side_effect=lambda: clock[0]), patch.object(cli.time, "sleep"):
            cli.watch(f.p, f.db, "resume", lock, [])
        self.assertEqual(meta(f.db, "phase"), "complete")
        self.assertEqual(len(calls), 5)

    def test_supervisor_does_not_duplicate_scheduler_pause(self):
        f = self.fixture()

        def pause(*args, **kwargs):
            f.p.stop.touch()
            with f.db:
                event(f.db, "", "paused", "Run interrupted")
            return unittest.mock.Mock(returncode=0)

        with cli.lock(f.p) as lock, patch.object(cli.subprocess, "Popen", side_effect=pause):
            cli.watch(f.p, f.db, "resume", lock, [])
        self.assertEqual(f.db.execute("SELECT count(*) FROM events WHERE status='paused'").fetchone()[0], 1)
