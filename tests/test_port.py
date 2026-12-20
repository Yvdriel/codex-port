import asyncio
from functools import partial
import http.client
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from urllib.parse import urlsplit

from portkit.cli import ENTRY, lock
from portkit.integration import apply, check, hashes, reconcile
from portkit.project import Project, event, find_root, meta, snapshot, validate
from portkit.scheduler import execute
from portkit.web import serve
from portkit.worker import run_worker


def case(key, path="counter.txt", needs=None):
    return dict(id=key, milestone="1", goal="Counter", accept="Counter reaches one",
                files=[path], checks=["counter"], needs=needs or [])


class TestProject(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.base = self.root / ".port"
        self.base.mkdir()
        (self.root / "counter.txt").write_text("0")
        (self.root / "test.py").write_text(
            "from pathlib import Path\nif Path('counter.txt').read_text()=='1': print('ONE PASS')\n")
        (self.base / "profile.toml").write_text(f"""
schema = 1
game = "Test"
goal = "Counter"
workers = 2
[checks.counter]
argv = [{json.dumps(sys.executable)}, "test.py"]
pass = "ONE PASS"
""")
        (self.base / "roadmap.json").write_text(json.dumps([case("a"), case("b", needs=["a"])]))
        self.p = Project(self.root)
        self.p.initialize()
        self.db = self.p.connect()
        self.addCleanup(self.db.close)

    def state(self):
        return snapshot(self.p, self.db)

    def test_stdio_and_restart(self):
        worker = partial(run_worker, command=[sys.executable, str(Path(__file__).with_name("fake.py"))])
        with self.db:
            event(self.db, "a", "working", "interrupted")
        asyncio.run(execute(self.p, self.db, "recover", worker))
        a, b = self.state()["tasks"]
        self.assertEqual(self.state()["phase"], "complete")
        self.assertEqual((a["tokens"], a["model"], b["tokens"]), (42, "fake", 0))
        self.assertEqual((self.root / "counter.txt").read_text(), "1")
        self.p.initialize()
        self.assertEqual(self.state()["phase"], "complete")
        self.assertTrue(any("Recovered" in e["note"] for e in self.state()["events"]))

    def test_bad_plans(self):
        for tasks in ([case("a"), case("a")], [case("a", needs=["a"])],
                      [case("c", needs=["x"])], [case("a", "../outside")],
                      [case("a", ".git/config")], [case("a", "X"), case("b", "x")]):
            with self.assertRaises(ValueError):
                validate(tasks, self.p.checks, self.root)

    def test_scope_and_stale_edits(self):
        before = hashes(self.p, ["counter.txt"])
        folder = self.p.local / "attempt"
        for name in ("test.py", "counter.txt"):
            (self.root / "counter.txt").write_text("2")
            proposal = {"outcome": "proposed", "edits": [{"path": name, "old": "2", "new": "3"}]}
            with self.assertRaises(ValueError):
                apply(self.p, case("a"), before, proposal, folder)
        self.assertEqual((self.root / "counter.txt").read_text(), "2")

    def test_partial_integration(self):
        file = self.p.local / "integration.json"
        file.write_text(json.dumps({"before": {"counter.txt": None}, "after": {"counter.txt": "bad"}}))
        with self.assertRaisesRegex(ValueError, "Mixed"):
            reconcile(self.p)
        self.assertTrue(file.exists())

    def test_zero_tests(self):
        with self.assertRaisesRegex(ValueError, "exit=0"):
            asyncio.run(check(self.p, "counter", self.p.local))

    def test_timeout_and_resume(self):
        async def stall(*args):
            await asyncio.sleep(10)
        self.p.timeout = 0.05
        with self.db:
            self.db.execute("UPDATE jobs SET failures=2 WHERE id='a'")
        asyncio.run(execute(self.p, self.db, "start", stall))
        self.assertEqual(self.state()["tasks"][0]["status"], "blocked")
        self.assertEqual(self.state()["phase"], "blocked")
        (self.root / "counter.txt").write_text("1")
        asyncio.run(execute(self.p, self.db, "resume", stall))
        self.assertEqual(self.state()["phase"], "complete")

    def test_pause(self):
        async def pause(*args):
            self.p.stop.touch()
            await asyncio.sleep(10)
        asyncio.run(execute(self.p, self.db, "start", pause))
        self.assertEqual(self.state()["phase"], "paused")
        with self.assertRaisesRegex(ValueError, "STOP"):
            asyncio.run(execute(self.p, self.db, "recover", pause))

    def test_nested_lookup_and_lock(self):
        inner = self.root / "src"
        inner.mkdir()
        self.assertEqual(find_root(inner), self.root)
        (inner / ".git").mkdir()
        with self.assertRaises(ValueError):
            find_root(inner)
        with lock(self.p), self.assertRaises(ValueError):
            with lock(self.p):
                pass

    def test_dashboard(self):
        with serve(self.p, self.db) as url:
            def get(path):
                client = http.client.HTTPConnection(urlsplit(url).netloc, timeout=3)
                self.addCleanup(client.close)
                client.request("GET", path)
                return client.getresponse()
            self.assertEqual(get("/").status, 200)
            self.assertEqual(json.load(get("/api/progress"))["game"], "Test")
            self.assertEqual(get("/.port/profile.toml").status, 404)
            self.assertTrue(get("/events").readline().startswith(b"id:"))
        self.assertFalse(meta(self.db, "dashboard"))

    def test_cli_no_inference(self):
        (self.root / "counter.txt").write_text("1")
        subprocess.run([sys.executable, ENTRY, "start"], cwd=self.root, timeout=15, check=True)
        self.assertEqual(self.state()["phase"], "complete")

    def test_outstanding_check_is_not_replayed(self):
        import os
        (self.p.local / "check.json").write_text(json.dumps({"pid": os.getpgrp()}))
        with self.assertRaisesRegex(ValueError, "still running"):
            reconcile(self.p)

    def test_parallelism_and_ownership(self):
        cases = [case("first", "a.txt"), case("second", "a.txt"),
                 case("third", "b.txt"), case("fourth", "c.txt")]
        (self.base / "roadmap.json").write_text(json.dumps(cases))
        project = Project(self.root)
        project.initialize()
        active = set()
        sizes = []
        conflicts = []

        async def sample(p, task, *args):
            name = task["files"][0]
            if name in active:
                conflicts.append(name)
            active.add(name)
            sizes.append(len(active))
            await asyncio.sleep(0.35)
            active.remove(name)
            return {"outcome": "blocked", "summary": "Missing reference", "edits": []}

        asyncio.run(execute(project, self.db, "start", sample))
        self.assertEqual(len(sizes), 4)
        self.assertEqual(conflicts, [])
        self.assertEqual(max(sizes), 2)
        self.assertEqual(meta(self.db, "phase"), "blocked")
