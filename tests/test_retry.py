"""Run scheduler recovery against temporary projects, without model or game processes."""
import asyncio
import json
import os
import unittest
from unittest.mock import patch

import test_port
import test_verification
from portkit.scheduler import Scheduler, execute
from portkit.verification import state


class RecoveryTests(unittest.TestCase):
    def fixture(self, cls):
        case = cls()
        self.addCleanup(case.doCleanups)
        case.setUp()
        return case

    def repair(self, interrupted, recording=False):
        f = self.fixture(test_port.TestProject)
        lease = f.p.local / "offline-check.json"

        async def edit(*args):
            return dict(outcome="proposed", summary="Invalid increment",
                        edits=[dict(path="counter.txt", old="0", new="2")])

        s = Scheduler(f.p, f.db, test_port.approving(edit))
        s.start("start")
        row = f.db.execute("SELECT * FROM jobs WHERE id='a'").fetchone()
        check = s.run_check

        async def run(*args, **kwargs):
            if s.trial_files:
                self.assertEqual((f.root / "counter.txt").read_text(), "2")
                if recording:
                    # Another case records the original meanwhile, in the other lane.
                    lease.write_text(json.dumps(dict(check="record", pid=os.getpgrp())))
                if interrupted:
                    raise asyncio.CancelledError
            return await check(*args, **kwargs)

        s.run_check = run
        work = s.attempt(f.p.items["a"], row)
        if interrupted:
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(work)
        else:
            asyncio.run(work)
            self.assertEqual(f.state()["tasks"][0]["status"], "retry")
        self.assertEqual((f.root / "counter.txt").read_text(), "0")
        self.assertFalse((f.p.local / "integration.json").exists())
        self.assertTrue(list((f.p.local / "runs").glob("*/result.json")))
        self.assertEqual(lease.exists(), recording)

    def test_failed_ordinary_edit_restores_only_owned_changes(self):
        self.repair(False)

    def test_failed_edit_is_undone_during_a_recording(self):
        self.repair(False, recording=True)

    def test_next_attempt_reads_the_undone_edits(self):
        f = self.fixture(test_port.TestProject)
        seen = []

        async def edit(p, task, *args):
            if task.get("assignment"):
                return dict(verdict="accept", summary="Fine")
            seen.append(task.get("rejected"))
            return dict(outcome="proposed", summary="Try", edits=[
                dict(path="counter.txt", old="0", new="2" if len(seen) == 1 else "1")])

        s = Scheduler(f.p, f.db, edit)
        s.start("start")
        for status in ("retry", "verified"):
            row = f.db.execute("SELECT * FROM jobs WHERE id='a'").fetchone()
            asyncio.run(s.attempt(f.p.items["a"], row))
            self.assertEqual(f.state()["tasks"][0]["status"], status)
        self.assertIsNone(seen[0])
        self.assertEqual((seen[1]["check"], seen[1]["edits"][0]["new"]), (f.p.items["a"]["checks"][0], "2"))
        self.assertTrue(seen[1]["failure"])
        self.assertNotIn("rejected", state(f.p, f.db, "a"))

    def test_interrupted_ordinary_edit_restores_only_owned_changes(self):
        self.repair(True)

    def test_repaired_input_reopens_failed_build_once(self):
        f = self.fixture(test_verification.VerificationTests)
        f.enable_builds()
        f.build("bad")
        f.build("1", "resume")
        self.assertEqual(f.calls, ["builder"])
        with (f.root / "run.py").open("a") as out:
            out.write("\n# corrected runner\n")
        result = f.build("1", "resume")
        self.assertTrue(result["tasks"][1]["implementation"]["applied"])
        self.assertEqual(f.calls, ["builder", "builder"])

    def test_review_creates_receipt_releases_child_and_survives_resume(self):
        f = self.fixture(test_verification.VerificationTests)
        child = dict(id="child", milestone="one", goal="Use measurement", accept="Pass",
                     needs=["demo"], files=[], checks=["original"])
        f.p.items["child"] = child
        f.p.tasks.append(child)
        with f.db:
            f.db.execute("INSERT INTO jobs(id,status) VALUES ('child','pending')")
        plan = test_verification.plan(blocker="Missing integrator-reviewed evidence")
        result = f.simulate([plan, test_verification.verdict()])
        self.assertEqual([r["status"] for r in result["tasks"]], ["verified", "verified"])
        self.assertTrue(list((f.p.local / "runs").rglob("receipt.json")))
        self.assertEqual(f.simulate([], "resume")["phase"], "complete")
        self.assertEqual(f.calls, ["plan", "review"])

    def test_build_retries_transport_failure_with_a_limit(self):
        f = self.fixture(test_verification.VerificationTests)
        f.enable_builds()

        async def timeout(*args):
            f.calls.append("timeout")
            raise TimeoutError

        with patch("portkit.implementation.uniform", return_value=0):
            for mode in ("start", "resume"):
                asyncio.run(asyncio.wait_for(execute(f.p, f.db, mode, timeout, build_check="smoke"), 10))
                self.assertEqual(f.calls, ["timeout"] * 3)

    def test_upgrading_a_legacy_queue_does_not_repeat_declined_work(self):
        from portkit.implementation import marker
        from portkit.project import meta, put

        f = self.fixture(test_verification.VerificationTests)
        f.enable_builds()
        s = Scheduler(f.p, f.db, build_check="smoke")
        with f.db:
            f.db.execute("UPDATE jobs SET status='verified' WHERE id='prior'")
            put(f.db, marker(s, "demo"), '{"applied":false,"summary":"Insufficient proof"}')
        s.start("resume")
        self.assertFalse(s.ready(f.p.items["demo"]))
        s.record("prior", "verified", "Verified after upgrade")
        self.assertFalse(s.recheck_inputs())
        self.assertTrue(meta(f.db, marker(s, "demo")))

    def test_explicit_external_signal_reopens_only_once(self):
        f = self.fixture(test_port.TestProject)
        s = Scheduler(f.p, f.db)
        s.start("start")
        s.record("a", "evidence", "Missing device")
        s.start("resume")
        self.assertFalse(s.recheck_inputs())
        signal = f.p.local / "recheck" / "a"
        signal.parent.mkdir()
        signal.write_text("Connected device")
        self.assertTrue(s.recheck_inputs())
        s.record("a", "evidence", "Still unavailable")
        self.assertFalse(s.recheck_inputs())
