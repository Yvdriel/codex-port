"""Disposable supervisors only. No Codex or game processes."""
import http.client
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from portkit import cli, worker
from portkit.project import Project, event, meta, put
from portkit.web import serve


def until(test):
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        if result := test():
            return result
        time.sleep(0.05)
    raise AssertionError("timed out waiting for fixture")


class SupervisorTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        base = self.root / ".port"
        base.mkdir()
        (self.root / "offline.py").write_text(
            "from pathlib import Path\nif Path('fixed').exists(): print('PASS')\n")
        (base / "profile.toml").write_text(f"""
schema = 1
game = "Fixture"
goal = "Offline"
[checks.one]
argv = [{json.dumps(sys.executable)}, "offline.py"]
inputs = ["fixed"]
pass = "PASS"
timeout = 30
""")
        (base / "roadmap.json").write_text(json.dumps([
            dict(id="one", milestone="one", goal="test", accept="test",
                 needs=[], files=[], checks=["one"])]))
        self.p = Project(self.root)
        self.p.initialize()
        self.db = self.p.connect()
        self.addCleanup(self.db.close)

    def test_detached_blocker_stays_visible_and_resume_replaces_url(self):
        command = [sys.executable, "-B", cli.ENTRY]
        with subprocess.Popen([*command, "start", "--_detached"], cwd=self.root,
                              stdout=subprocess.DEVNULL) as proc:
            try:
                until(lambda: meta(self.db, "phase") == "blocked")
                old = meta(self.db, "dashboard")
                self.assertTrue(old)
                client = http.client.HTTPConnection(urlsplit(old).netloc, timeout=3)
                try:
                    client.request("GET", "/api/progress")
                    data = json.load(client.getresponse())
                finally:
                    client.close()
                self.assertEqual(data["phase"], "blocked")
                self.assertEqual((data["sessions"], data["checks"], data["ready"]), (0, [], 0))
                self.assertIsNotNone(data["heartbeat"])
                self.assertEqual(data["events"][0]["status"], "blocked")
                (self.root / "fixed").touch()
                result = subprocess.run([*command, "resume", "--background"], cwd=self.root,
                                        capture_output=True, timeout=10, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotEqual(result.stdout.strip(), old)
                until(lambda: meta(self.db, "phase") == "complete" and not meta(self.db, "dashboard"))
                self.assertEqual(proc.wait(timeout=4), 0)
            finally:
                self.p.stop.touch()
                if proc.poll() is None:
                    proc.terminate()

    def test_readonly_dashboard_does_not_own_run_lock_or_url(self):
        with self.db:
            put(self.db, "dashboard", "current")
        reader = self.p.connect(readonly=True)
        try:
            with serve(self.p, reader, publish=False), cli.lock(self.p):
                self.assertEqual(meta(self.db, "dashboard"), "current")
            self.assertEqual(meta(self.db, "dashboard"), "current")
        finally:
            reader.close()

    def test_recovery_waits_for_live_check_in_either_lane(self):
        for name in ("check.json", "offline-check.json"):
            with self.subTest(name=name):
                path = self.p.local / name
                path.write_text(json.dumps({"check": "one", "pid": 55555}))
                with patch.object(cli.os, "killpg", side_effect=[None, None, ProcessLookupError]) as probe, \
                        patch.object(cli.time, "sleep") as pause:
                    cli.wait_for_checks(self.p, self.db)
                self.assertEqual(meta(self.db, "phase"), "recovering")
                self.assertEqual(pause.call_count, 2)
                self.assertTrue(all(c.args == (55555, 0) for c in probe.call_args_list))
                self.assertTrue(path.exists())
                path.unlink()

    def test_recovery_tolerates_a_check_group_that_is_exiting(self):
        for name in ("check.json", "offline-check.json"):
            with self.subTest(name=name):
                path = self.p.local / name
                path.write_text(json.dumps({"check": "one", "pid": 55555}))
                with patch.object(cli.os, "killpg", side_effect=[PermissionError, ProcessLookupError]):
                    cli.wait_for_checks(self.p, self.db)
                self.assertTrue(path.exists())  # The scheduler reconciles the stale lease.
                path.unlink()

    def test_recovery_still_refuses_a_group_it_may_not_signal(self):
        (self.p.local / "check.json").write_text(json.dumps({"check": "one", "pid": 55555}))
        clock = iter(range(100))
        with patch.object(cli.os, "killpg", side_effect=PermissionError), \
                patch.object(cli.time, "sleep"), \
                patch.object(cli.time, "monotonic", side_effect=lambda: next(clock)):
            with self.assertRaises(PermissionError):
                cli.wait_for_checks(self.p, self.db)

    def test_pidless_lease_requires_reconciliation(self):
        (self.p.local / "check.json").write_text('{"check":"one"}')
        with self.assertRaisesRegex(ValueError, "Interrupted check launch"):
            cli.wait_for_checks(self.p, self.db)

    def test_retry_technical_exit_but_stop_on_explicit_blocker(self):
        with self.db:
            event(self.db, "", "blocked", "previous run")
        modes = []

        def start(args, **kwargs):
            modes.append(args[3])
            if len(modes) > 1:
                with self.db:
                    event(self.db, "", "failed" if len(modes) == 2 else "blocked", "fixture")
            return subprocess.CompletedProcess(args, 1)

        with patch.object(cli.subprocess, "Popen", side_effect=start), \
                patch.object(cli.time, "sleep"), \
                patch.object(subprocess.CompletedProcess, "poll", return_value=1, create=True), \
                cli.lock(self.p) as handle:
            cli.watch(self.p, self.db, "resume", handle, [])
        self.assertEqual(modes, ["resume", "recover", "recover"])
        self.assertEqual(meta(self.db, "phase"), "blocked")

    def test_orphaned_worker_session_terminates_its_own_child(self):
        parent = self.root / "parent.py"
        parent.write_text("""import os, subprocess, sys, time
from pathlib import Path
child = 'import pathlib,time;pathlib.Path("ready").touch();time.sleep(30)'
worker = subprocess.Popen([sys.executable, "-I", "-S", sys.argv[1], str(os.getpid()),
                           sys.executable, "-c", child], start_new_session=True)
Path("group").write_text(str(worker.pid))
time.sleep(30)
""")
        with subprocess.Popen([sys.executable, parent, worker.__file__], cwd=self.root) as proc:
            try:
                until((self.root / "ready").exists)
                group = int((self.root / "group").read_text())
                self.assertNotEqual(group, os.getpgrp())
            finally:
                proc.kill()
                proc.wait(timeout=3)

        def exited():
            try:
                os.killpg(group, 0)
            except PermissionError:
                return False  # macOS refuses a group that is just exiting.
            except ProcessLookupError:
                return True
            return False

        until(exited)
