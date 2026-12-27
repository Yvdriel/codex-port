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
from portkit.project import Project, event, find_root, leases, meta, snapshot, validate
from portkit.scheduler import execute
from portkit.web import serve
from portkit.worker import run_worker


def case(key, path="counter.txt", needs=None):
    return dict(id=key, milestone="1", goal="Counter", accept="Counter reaches one",
                files=[path], checks=["counter"], needs=needs or [])


def approving(worker):
    """Accept every proposed edit. The wrapped worker answers all other turns."""
    async def answer(project, task, *args):
        if task.get("assignment") == "diff":
            return dict(verdict="accept", summary="Fine")
        return await worker(project, task, *args)
    return answer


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
        self.assertEqual((a["tokens"], a["model"], b["tokens"]), (84, "fake", 0))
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

    def test_wait_for_evidence_without_worker_or_false_completion(self):
        missing = self.root / "missing.py"
        missing.write_text("import sys\nprint('missing capture')\nsys.exit(77)\n")
        self.p.checks["capture"] = {"argv": [sys.executable, "missing.py"],
                                    "pass": "TRACE OK", "unavailable_exit": 77}
        self.p.items["a"]["checks"].append("capture")
        self.p.checks["other"] = {"argv": [sys.executable, "-c", "print('OTHER')"], "pass": "OTHER"}
        self.p.items["b"].update(needs=[], files=[], checks=["other"])
        calls = []

        async def change(project, task, *args):
            calls.append(task["id"])
            return {"outcome": "proposed", "summary": "fix counter",
                    "edits": [{"path": "counter.txt", "old": "0", "new": "1"}]}

        asyncio.run(execute(self.p, self.db, "start", approving(change)))
        a, b = self.state()["tasks"]
        self.assertEqual((a["status"], b["status"]), ("evidence", "verified"))
        self.assertIn("missing capture", a["note"])
        self.assertEqual(a["failures"], 0)
        self.assertEqual(self.state()["phase"], "blocked")
        asyncio.run(execute(self.p, self.db, "resume", approving(change)))
        self.assertEqual(self.state()["tasks"][0]["status"], "evidence")
        missing.write_text("print('TRACE OK')\n")
        asyncio.run(execute(self.p, self.db, "resume", approving(change)))
        self.assertEqual(calls, ["a"])
        self.assertEqual(self.state()["phase"], "complete")

    def test_integrated_run_loses_evidence(self):
        (self.root / "counter.txt").write_text("1")
        self.p.checks["counter"]["unavailable_exit"] = 77
        (self.root / "test.py").write_text(
            "from pathlib import Path\nimport os\n"
            "assert os.environ['CODEX_PORT_CHECK'] == 'counter'\n"
            "p=Path('calls')\nn=int(p.read_text()) if p.exists() else 0\n"
            "p.write_text(str(n+1))\nprint('ONE PASS')\nif n>=2: raise SystemExit(77)\n")
        asyncio.run(execute(self.p, self.db, "start"))
        self.assertEqual(self.state()["phase"], "blocked")
        self.assertEqual([t["status"] for t in self.state()["tasks"]], ["evidence", "evidence"])

    def test_verify_only_failure_skips_model(self):
        self.p.items["a"]["files"] = []
        asyncio.run(execute(self.p, self.db, "start", None))
        a, b = self.state()["tasks"]
        self.assertEqual((a["status"], a["failures"], b["status"]), ("blocked", 1, "pending"))
        self.assertIn("exit=0", a["note"])

    def test_invalid_evidence_exit(self):
        path = self.base / "profile.toml"
        original = path.read_text()
        for code in ("0", "true", "-1", "126"):
            path.write_text(original + f"unavailable_exit = {code}\n")
            with self.assertRaisesRegex(ValueError, "unavailable_exit"):
                Project(self.root)

    def test_pause(self):
        async def pause(*args):
            self.p.stop.touch()
            await asyncio.sleep(10)
        asyncio.run(execute(self.p, self.db, "start", pause))
        self.assertEqual(self.state()["phase"], "paused")
        with self.assertRaisesRegex(ValueError, "STOP"):
            asyncio.run(execute(self.p, self.db, "recover", pause))

    def test_check_that_stops_at_a_pause_does_not_park_its_case(self):
        code = "import pathlib, sys; pathlib.Path(sys.argv[1]).touch(); sys.exit(77)"
        self.p.checks["counter"].update(argv=[sys.executable, "-c", code, str(self.p.stop)], unavailable_exit=77)
        asyncio.run(execute(self.p, self.db, "start", None))
        state = self.state()
        self.assertEqual(state["phase"], "paused")
        self.assertNotIn("evidence", [task["status"] for task in state["tasks"]])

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

    def test_offline_checks_overlap_up_to_the_configured_lanes(self):
        from portkit.scheduler import Scheduler
        self.p.config["verification"] = {"references": ["live"], "offline_lanes": 2}
        code = """import os, time
from pathlib import Path
local, lease = Path(".port/local"), os.environ["CODEX_PORT_LEASE"]
assert (local / lease).exists()
others = {p.name for p in local.glob("offline-check*.json")}
(local / ("used-" + os.environ["CODEX_PORT_CHECK"])).write_text(lease)
end = time.time() + 10
while len(list(local.glob("used-*"))) < 2:
    assert time.time() < end, "ran alone"
    time.sleep(.02)
assert len(others) < 3, others
time.sleep(.05)
print("PASS")
"""
        for key in ("a", "b", "c"):
            self.p.checks[key] = {"argv": [sys.executable, "-c", code], "pass": "PASS"}
        s = Scheduler(self.p, self.db)
        folder = self.p.local / "runs/overlap"
        folder.mkdir(parents=True)

        async def run():
            await asyncio.gather(*(s.run_check(key, folder) for key in ("a", "b", "c")))
        asyncio.run(run())
        used = {(self.p.local / f"used-{key}").read_text() for key in ("a", "b", "c")}
        self.assertEqual(used, {"offline-check.json", "offline-check-2.json"})
        self.assertEqual(leases(self.p), ["check.json", "offline-check.json"])

    def test_reference_and_offline_overlap_but_writes_wait(self):
        from portkit.scheduler import Scheduler
        self.p.config["verification"] = {"references": ["live"]}
        code = """import os, time
from pathlib import Path
key = os.environ["CODEX_PORT_CHECK"]
lease = os.environ["CODEX_PORT_LEASE"]
assert lease == ("check.json" if key == "live" else "offline-check.json")
assert (Path(".port/local") / lease).exists()
Path(key).touch()
for _ in range(150):
    if Path("live").exists() and Path("offline").exists():
        break
    time.sleep(.02)
else:
    raise RuntimeError("no concurrent check")
time.sleep(.05)
print("PASS")
"""
        for key in ("live", "offline"):
            self.p.checks[key] = dict(argv=[sys.executable, "-c", code], **{"pass": "PASS"})

        async def run():
            s = Scheduler(self.p, self.db)
            async def batch(key, folder):
                async with s.readers:
                    await s.verify(dict(checks=[key]), self.p.local / folder)
            a = asyncio.create_task(batch("live", "a"))
            b = asyncio.create_task(batch("offline", "b"))
            await asyncio.sleep(0)
            async with s.writing():
                self.assertTrue(a.done() and b.done())
                self.assertFalse(list(self.p.local.glob("*check.json")))
            await asyncio.gather(a, b)
            await asyncio.gather(batch("live", "c"), batch("live", "d"))
        asyncio.run(asyncio.wait_for(run(), 8))

    def test_offline_lease_must_be_reconciled(self):
        import os
        (self.p.local / "offline-check.json").write_text(json.dumps({"pid": os.getpgrp()}))
        with self.assertRaisesRegex(ValueError, "still running"):
            reconcile(self.p)

    def test_local_worker_limit_preserves_queue(self):
        with self.db:
            event(self.db, "a", "verified", "Already passed")
        path = self.p.local / "workers"
        path.write_text("32\n")
        updated = Project(self.root)
        self.assertEqual(updated.version, self.p.version)
        self.assertEqual(updated.pool, 32)
        status = snapshot(updated, self.db)
        self.assertEqual(status["workers"], 32)
        self.assertEqual(status["tasks"][0]["status"], "verified")
        for value in ("0", "33", "invalid"):
            path.write_text(value)
            with self.assertRaises(ValueError):
                Project(self.root)
        path.unlink()
        self.assertEqual(Project(self.root).pool, 2)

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

    def baseline(self, entries):
        self.p.local.mkdir(exist_ok=True)
        (self.p.local / "baseline.json").write_text(json.dumps(entries))
        (self.root / "evidence.txt").write_text("Recorded exactly one step\n")
        (self.root / "counter.txt").write_text("1")
        tasks = [case("a"), case("b", needs=["a"])]
        (self.base / "roadmap.json").write_text(json.dumps(tasks, indent=2))
        self.p = Project(self.root)
        self.p.initialize()

    def receipt(self):
        return {"inputs": ["test.py"], "proofs": {"counter": {
            "kind": "replay", "source": "evidence.txt", "quote": "Recorded exactly one step"}}}

    def test_import_skips_dispatch_but_keeps_final_check(self):
        self.baseline({"a": self.receipt(), "b": self.receipt()})
        self.assertEqual([t["status"] for t in self.state()["tasks"]], ["verified", "verified"])
        self.assertFalse((self.p.local / "runs").exists())
        self.p.initialize()
        asyncio.run(execute(self.p, self.db, "start"))
        self.assertEqual(self.state()["phase"], "complete")
        self.assertTrue(all(t["attempt"] == 0 for t in self.state()["tasks"]))
        self.assertEqual(len(list((self.p.local / "runs").glob("*/*.log"))), 1)

    def test_incomplete_or_wrong_evidence_is_pending(self):
        receipt = self.receipt()
        receipt["proofs"]["counter"]["quote"] = "Unproven"
        self.baseline({"a": receipt, "b": self.receipt()})
        a, b = self.state()["tasks"]
        self.assertEqual([a["status"], b["status"]], ["pending", "pending"])
        self.assertIn("Missing evidence", a["note"])
        self.assertIn("prerequisite", b["note"])

    def test_no_import_from_checkbox_or_missing_proof(self):
        self.baseline({"a": True, "b": {"inputs": [], "proofs": {}}})
        self.assertTrue(all(t["status"] == "pending" for t in self.state()["tasks"]))

    def test_changed_inputs_reopen_before_launch(self):
        self.baseline({"a": self.receipt(), "b": self.receipt()})
        (self.root / "test.py").write_text("print('ONE PASS')\n")
        asyncio.run(execute(self.p, self.db, "start"))
        self.assertEqual([t["attempt"] for t in self.state()["tasks"]], [1, 1])

    def test_edited_criterion_reopens_only_affected_cases(self):
        self.baseline({"a": self.receipt(), "b": self.receipt()})
        self.p.tasks[1]["accept"] = "One extra requirement"
        (self.base / "roadmap.json").write_text(json.dumps(self.p.tasks))
        self.p = Project(self.root)
        self.p.initialize()
        a, b = self.state()["tasks"]
        self.assertEqual([a["status"], b["status"]], ["verified", "pending"])

    def test_import_cannot_hide_regression(self):
        async def missing(*args):
            return {"outcome": "blocked", "summary": "Mismatch", "edits": []}
        self.baseline({"a": self.receipt()})
        (self.root / "counter.txt").write_text("0")
        asyncio.run(execute(self.p, self.db, "start", missing))
        self.assertEqual(self.state()["phase"], "blocked")
        a, b = self.state()["tasks"]
        self.assertEqual([a["status"], b["status"]], ["blocked", "pending"])

    def test_missing_proof_file_reopens_imports(self):
        self.baseline({"a": self.receipt(), "b": self.receipt()})
        (self.root / "evidence.txt").rename(self.root / "moved.txt")
        self.p.initialize()
        self.assertEqual([t["status"] for t in self.state()["tasks"]], ["pending", "pending"])

    def test_unrelated_plan_extension_keeps_reviewed_baseline(self):
        self.baseline({"a": self.receipt(), "b": self.receipt()})
        self.p.tasks.append(case("c", needs=["b"]))
        (self.base / "roadmap.json").write_text(json.dumps(self.p.tasks))
        self.p = Project(self.root)
        self.p.initialize()
        self.assertEqual([t["status"] for t in self.state()["tasks"]],
                         ["verified", "verified", "pending"])
