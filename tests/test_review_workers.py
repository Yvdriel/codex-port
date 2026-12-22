"""Process cleanup and transport failures of checks and Codex sessions."""
import asyncio
from functools import partial
import json
import os
from pathlib import Path
import signal
import sys
import unittest
from unittest.mock import patch

import test_port
import test_verification
from portkit import worker
from portkit.implementation import marker
from portkit.integration import check
from portkit.project import meta
from portkit.scheduler import Scheduler, execute

FAKE = str(Path(__file__).with_name("fake.py"))
KILLPG = os.killpg


class WorkerTests(unittest.TestCase):
    def fixture(self, cls=test_port.TestProject):
        case = cls()
        self.addCleanup(case.doCleanups)
        case.setUp()
        return case

    def script(self, f, code, **spec):
        (f.root / "test.py").write_text(code)
        f.p.checks["counter"].update(spec)

    def alive(self, pid):
        try:
            KILLPG(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            pass
        return True

    async def gone(self, pid):
        for _ in range(100):
            if not self.alive(pid):
                return True
            await asyncio.sleep(0.02)
        return False

    def test_exiting_group_does_not_fail_a_passing_check(self):
        for refused in (signal.SIGTERM, signal.SIGKILL):
            with self.subTest(signal=refused):
                f = self.fixture()
                self.script(f, "print('ONE PASS')\n")
                refusals = []

                def killpg(pid, sig):
                    if sig == refused and len(refusals) < 3:
                        refusals.append(pid)
                        raise PermissionError(1, "Operation not permitted")
                    KILLPG(pid, sig)

                with patch("portkit.worker.os.killpg", killpg):
                    asyncio.run(check(f.p, "counter", f.p.local))
                self.assertEqual(len(refusals), 3)
                self.assertFalse((f.p.local / "check.json").exists())

    @unittest.skipUnless(sys.platform == "darwin", "Only macOS refuses to signal an exiting group")
    def test_background_python_helper_does_not_fail_a_passing_check(self):
        helper = "from pathlib import Path; import time; Path('up').touch(); time.sleep(20)"
        for _ in range(8):
            f = self.fixture()
            self.script(f, "import subprocess, sys, time\nfrom pathlib import Path\n"
                           f"subprocess.Popen([sys.executable, '-c', {helper!r}])\n"
                           "while not Path('up').exists(): time.sleep(0.01)\nprint('ONE PASS')\n")
            asyncio.run(check(f.p, "counter", f.p.local))
            self.assertFalse((f.p.local / "check.json").exists())

    def test_live_foreign_group_still_reports_a_permission_problem(self):
        f = self.fixture()
        self.script(f, "print('ONE PASS')\n")

        def killpg(pid, sig):
            raise PermissionError(1, "Operation not permitted")

        with patch("portkit.worker.os.killpg", killpg), self.assertRaises(PermissionError):
            asyncio.run(check(f.p, "counter", f.p.local))
        self.assertTrue((f.p.local / "check.json").exists())

    def test_cancelled_cleanup_finishes_and_removes_the_lease(self):
        f = self.fixture()
        self.script(f, "import signal, time\nfrom pathlib import Path\n"
                       "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                       "Path('up').touch()\ntime.sleep(20)\n")
        lease = f.p.local / "check.json"

        async def run():
            stopping = asyncio.Event()

            def killpg(pid, sig):
                stopping.set()
                KILLPG(pid, sig)

            with patch("portkit.worker.os.killpg", killpg):
                task = asyncio.create_task(check(f.p, "counter", f.p.local))
                while not (f.root / "up").exists():
                    await asyncio.sleep(0.01)
                pid = json.loads(lease.read_text())["pid"]
                task.cancel()
                await stopping.wait()
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            stopped = await self.gone(pid)
            if not stopped:
                KILLPG(pid, signal.SIGKILL)
            self.assertTrue(stopped)

        asyncio.run(asyncio.wait_for(run(), 15))
        self.assertFalse(lease.exists())

    def test_check_timeout_is_a_failed_check(self):
        f = self.fixture()
        self.script(f, "import os, time\nfrom pathlib import Path\n"
                       "Path('pid').write_text(str(os.getpid()))\n"
                       "print('ONE PASS', flush=True)\ntime.sleep(20)\n", timeout=1)
        with self.assertRaises(ValueError) as caught:
            asyncio.run(check(f.p, "counter", f.p.local))
        log = next(f.p.local.glob("*.log")).relative_to(f.root)
        for part in ("counter", "1s", str(log)):
            self.assertIn(part, str(caught.exception))
        self.assertFalse((f.p.local / "check.json").exists())
        self.assertTrue(asyncio.run(self.gone(int((f.root / "pid").read_text()))))

    def test_hanging_check_is_offered_to_a_worker(self):
        f = self.fixture()
        self.script(f, "import time\nfrom pathlib import Path\n"
                       "if Path('counter.txt').read_text() != '1': time.sleep(20)\n"
                       "print('ONE PASS')\n", timeout=1)
        seen = []

        async def repair(p, task, failures, last, folder, report):
            seen.append(last)
            return dict(outcome="proposed", summary="Stop the loop",
                        edits=[dict(path="counter.txt", old="0", new="1")])

        asyncio.run(asyncio.wait_for(execute(f.p, f.db, "start", test_port.approving(repair)), 20))
        self.assertEqual(f.state()["phase"], "complete")
        self.assertEqual(len(seen), 1)
        self.assertIn("timed out", seen[0])

    def server(self, f, reply, name="server.py"):
        """The protocol stand-in, except for its answer to turn/start."""
        path = f.root / name
        path.write_text(f"import json, sys\nsource = open({FAKE!r}).read()\n"
                        "class Lines:\n"
                        "    def __iter__(self):\n"
                        "        for line in sys.__stdin__:\n"
                        "            if json.loads(line)['method'] == 'turn/start':\n"
                        f"                {reply}\n"
                        "                sys.stdout.flush()\n"
                        "                return\n"
                        "            yield line\n"
                        "sys.stdin = Lines()\n"
                        "exec(compile(source, 'fake.py', 'exec'))\n")
        return [sys.executable, str(path)]

    def test_lost_codex_session_is_a_connection_error(self):
        f = self.fixture()
        task = dict(f.p.items["a"])
        for name, command in (("exit", self.server(f, "pass")),
                              ("garbage", self.server(f, "print('{not json')", "garbage.py")),
                              ("missing", [str(f.root / "no-such-codex")])):
            with self.subTest(name):
                folder = f.p.local / name
                folder.mkdir()
                with self.assertRaises(ConnectionError):
                    asyncio.run(worker.run_worker(f.p, task, 0, "", folder,
                                                  lambda **_: None, command))
                self.assertFalse(f.p.worker_sessions)

    def test_build_retries_a_lost_codex_session(self):
        f = self.fixture(test_verification.VerificationTests)
        f.enable_builds()
        lost = partial(worker.run_worker, command=self.server(f, "pass"))
        with patch("portkit.implementation.uniform", return_value=0):
            asyncio.run(asyncio.wait_for(execute(f.p, f.db, "start", lost, build_check="smoke"), 20))
        saved = json.loads(meta(f.db, marker(Scheduler(f.p, f.db), "demo")))
        self.assertEqual((saved["outcome"], saved["attempts"]), ("exhausted", 3))

    def test_build_note_names_an_error_without_a_message(self):
        f = self.fixture(test_verification.VerificationTests)
        f.enable_builds()

        async def timeout(*args):
            raise TimeoutError

        with patch("portkit.implementation.uniform", return_value=0):
            asyncio.run(asyncio.wait_for(execute(f.p, f.db, "start", timeout, build_check="smoke"), 10))
        saved = json.loads(meta(f.db, marker(Scheduler(f.p, f.db), "demo")))
        self.assertEqual(saved["summary"], "Implementation deferred: TimeoutError")


if __name__ == "__main__":
    unittest.main()
