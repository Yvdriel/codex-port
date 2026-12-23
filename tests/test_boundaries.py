"""Integration, dashboard and app-server protocol regressions."""
import asyncio
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

import test_port
import test_verification
from portkit import cli, verification, worker
from portkit.integration import apply, atomic, check, hashes, reconcile
from portkit.project import meta


class Boundaries(unittest.TestCase):
    def fixture(self, cls=test_port.TestProject):
        f = cls()
        self.addCleanup(f.doCleanups)
        f.setUp()
        return f

    def test_completed_check_terminates_remaining_group(self):
        f = self.fixture()
        child = ("import os, signal, time; from pathlib import Path; "
                 "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                 "Path('child.pid').write_text(str(os.getpid())); time.sleep(20)")
        (f.root / "test.py").write_text(
            "import subprocess, sys, time\nfrom pathlib import Path\n"
            f"subprocess.Popen([sys.executable, '-c', {child!r}])\n"
            "while not Path('child.pid').exists(): time.sleep(0.01)\n"
            "print('ONE PASS')\n")
        f.p.checks["counter"]["timeout"] = 5
        asyncio.run(check(f.p, "counter", f.p.local))
        pid = int((f.root / "child.pid").read_text())
        for _ in range(100):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.02)
        os.kill(pid, signal.SIGKILL)
        self.fail("Background child outlived its successful check")

    def test_check_finds_programs_in_its_working_directory(self):
        f = self.fixture()
        (f.root / "test.py").write_text(
            "import os\nassert 'NoDefaultCurrentDirectoryInExePath' not in os.environ\nprint('ONE PASS')\n")
        with patch.dict(os.environ, {"NoDefaultCurrentDirectoryInExePath": "1"}):
            asyncio.run(check(f.p, "counter", f.p.local))

    def test_status_omits_dashboard_after_publisher_killed(self):
        f = self.fixture()
        code = ("from pathlib import Path\nimport time\n"
                "from portkit.project import Project\nfrom portkit.web import serve\n"
                "p = Project(Path.cwd())\n"
                "with serve(p, p.connect()) as url:\n"
                " print(url, flush=True)\n time.sleep(20)\n")
        with subprocess.Popen([sys.executable, "-B", "-c", code], cwd=f.root,
                              env={**os.environ, "PYTHONPATH": str(cli.ENTRY.parent)},
                              text=True, stdout=subprocess.PIPE) as publisher:
            try:
                url = publisher.stdout.readline().strip()
                self.assertTrue(url)
                self.assertEqual(f.state()["dashboard"], url)
            finally:
                publisher.kill()
        self.assertEqual(meta(f.db, "dashboard"), url)
        result = subprocess.check_output([sys.executable, "-B", cli.ENTRY, "status"], cwd=f.root)
        self.assertFalse(json.loads(result)["dashboard"])

    def test_atomic_creation_obeys_umask_and_preserves_existing_mode(self):
        f = self.fixture()
        path = f.root / "new"
        old = os.umask(0o027)
        try:
            atomic(path, b"before")
            self.assertEqual(path.stat().st_mode & 0o777, 0o640)
            path.chmod(0o751)
            atomic(path, b"after")
            self.assertEqual(path.stat().st_mode & 0o777, 0o751)
        finally:
            os.umask(old)

    def test_apply_always_journals_and_reconciles(self):
        f = self.fixture()
        folder = f.p.local / "runs" / "test"
        task = f.p.items["a"]
        apply(f.p, task, hashes(f.p, task["files"]),
              dict(outcome="proposed", edits=[dict(path="counter.txt", old="0", new="1")]), folder)
        journal = f.p.local / "integration.json"
        self.assertTrue(journal.exists())
        reconcile(f.p)
        self.assertEqual((f.root / "counter.txt").read_text(), "0")
        self.assertFalse(journal.exists())

    def test_capture_prefix_alias_and_replay_fingerprint(self):
        f = self.fixture(test_verification.VerificationTests)
        task = f.p.items["demo"]
        cfg = f.p.config["verification"]
        cfg["references"] = task["references"] = ["ref.load"]
        f.p.checks["ref.load"] = f.p.checks["original"]
        root = f.p.local / "references"
        digest = "a" * 64
        for name in ("load", "ref.load", "other", "noise"):
            path = root / name / digest
            path.mkdir(parents=True)
            (path / "hashes.json").write_text("{}")
        self.assertEqual(verification.relevant_inventory(f.p, task),
                         ["load/" + digest, "ref.load/" + digest])
        plan = test_verification.plan(["ref.load"], "// replay other " + digest + " {}")
        def stamp():
            return verification.fingerprint(f.p, task, plan)
        before = stamp()
        (root / "noise" / digest / "data").write_text("noise")
        self.assertEqual(stamp(), before)
        for name in ("load", "ref.load", "other"):
            (root / name / digest / "data").write_text("new")
            self.assertNotEqual(stamp(), before)
            before = stamp()

    def test_thread_config_replaces_deprecated_cli_flag(self):
        f = self.fixture()
        spawn = asyncio.create_subprocess_exec
        fake = str(Path(__file__).with_name("fake.py"))

        async def substitute(*argv, **kwargs):
            self.assertEqual(argv[5:], ("codex", "app-server"))
            return await spawn(*argv[:5], sys.executable, fake, **kwargs)

        with patch.object(asyncio, "create_subprocess_exec", side_effect=substitute):
            result = asyncio.run(worker.run_worker(f.p, f.p.items["a"], 0, "", f.p.local, lambda **kw: None))
        self.assertEqual(result["outcome"], "proposed")

    def test_mcp_leak_on_second_page_aborts_before_turn(self):
        f = self.fixture()
        reports = []
        cmd = [sys.executable, str(Path(__file__).with_name("fake.py"))]
        with patch.dict(os.environ, FAKE_MCP_LEAK="1"), self.assertRaisesRegex(PermissionError, "MCP"):
            asyncio.run(worker.run_worker(f.p, f.p.items["a"], 0, "", f.p.local,
                                          lambda **kw: reports.append(kw), command=cmd))
        self.assertFalse(any("turn" in r for r in reports))
