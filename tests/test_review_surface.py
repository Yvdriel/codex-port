"""Watchdog, lock handoff, private state and dashboard compatibility."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import Mock, patch

import test_supervisor
from portkit import cli
from portkit.project import event, meta

APP = Path(__file__).resolve().parent.parent / "dashboard/app.js"
DOM = """
const nodes = {};
const node = () => ({dataset: {}, children: [], textContent: "",
  append(...items) { this.children.push(...items); },
  replaceChildren(...items) { this.children = items; }});
globalThis.document = {createElement: node, querySelectorAll: () => [],
  getElementById: id => nodes[id] ??= node()};
globalThis.EventSource = class {};
globalThis.setInterval = () => {};
globalThis.fetch = () => new Promise(() => {});
const text = n => [n.textContent, ...n.children.map(text)].join("\\n");
"""


class SurfaceTests(unittest.TestCase):
    def setUp(self):
        f = test_supervisor.SupervisorTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.root, self.p, self.db = f.root, f.p, f.db

    def command(self, *args, cwd=None):
        return subprocess.run([sys.executable, "-B", cli.ENTRY, *args], cwd=cwd or self.root,
                              text=True, capture_output=True, timeout=12)

    def watch(self, *, healthy):
        """Suspend for 66 seconds at the first poll. Return seconds until a kill, if any."""
        clock, polls, killed = [time.time()], [], []
        pulse = self.p.local / "heartbeat"

        def sleep(seconds):
            polls.append(seconds)
            clock[0] += 66 if len(polls) == 1 else seconds
            if healthy and len(polls) > 1:
                os.utime(pulse, (clock[0], clock[0]))

        def poll():
            if len(polls) < 200:
                return None
            with self.db:
                event(self.db, "", "complete", "fixture")
            return 0

        def kill():
            killed.append(len(polls))
            with self.db:
                event(self.db, "", "complete", "fixture")

        child = Mock(returncode=0, poll=poll, kill=kill)
        with cli.lock(self.p) as handle, patch.object(cli.subprocess, "Popen", return_value=child), \
                patch.object(cli.time, "time", side_effect=lambda: clock[0]), \
                patch.object(cli.time, "sleep", side_effect=sleep):
            cli.watch(self.p, self.db, "resume", handle, [])
        return killed

    def test_suspended_supervisor_spares_a_healthy_scheduler(self):
        self.assertEqual(self.watch(healthy=True), [])

    def test_scheduler_that_stays_silent_after_suspension_is_killed(self):
        killed = self.watch(healthy=False)
        self.assertEqual(len(killed), 1)
        self.assertTrue(60 <= killed[0] <= 65, killed)

    def release_later(self):
        stack = ExitStack()
        stack.enter_context(cli.lock(self.p))
        timer = threading.Timer(1, stack.close)
        self.addCleanup(timer.join)
        timer.start()

    def test_resume_waits_for_a_pausing_supervisor_to_release(self):
        (self.root / "fixed").touch()
        with self.db:
            event(self.db, "", "paused", "Run interrupted")
        self.p.stop.touch()
        self.release_later()
        result = self.command("resume")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(meta(self.db, "phase"), "complete")

    def test_init_waits_for_a_finished_supervisor_to_release(self):
        with self.db:
            event(self.db, "", "paused", "Run interrupted")
        self.release_later()
        result = self.command("init")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_init_tightens_an_existing_state_directory(self):
        root = self.root / "fresh"
        shutil.copytree(self.root / ".port", root / ".port", ignore=shutil.ignore_patterns("local"))
        local = root / ".port/local"
        local.mkdir()
        local.chmod(0o755)
        result = self.command("init", cwd=root)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(local.stat().st_mode & 0o777, 0o700)

    def render(self, data):
        script = DOM + APP.read_text() + f"\nrender({json.dumps(data)});\n" \
            "console.log(text(nodes.stats)); console.log(text(nodes.tasks));"
        result = subprocess.run([shutil.which("node"), "-"], input=script, text=True,
                                capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("undefined", result.stdout)
        self.assertNotIn("NaN", result.stdout)
        return result.stdout

    @unittest.skipUnless(shutil.which("node"), "needs node")
    def test_dashboard_renders_snapshots_from_older_supervisors(self):
        task = dict(id="one", milestone="m", goal="g", accept="a", needs=[], status="checking",
                    attempt=1, tokens=5, model="", note="", evidence="",
                    verification=dict(round=2, report="r", approved=True, actions=["act"], steps=["step"]))
        data = dict(game="G", goal="g", phase="running", events=[], tasks=[task])
        text = self.render(data)
        self.assertIn("Evidence plan 2 · reviewed", text)
        self.assertNotIn("since last progress", text)
        task["verification"].update(credited=["hp"], borrowed=["x.py"], captures=["c"], probed=1)
        text = self.render(dict(data, checks=["one"], ready=0, sessions=0, tokens_since_progress=0))
        for part in ("0 tokens since last progress", "0 prerequisites met", "0 Codex sessions",
                     "1 check lanes occupied", "credited hp", "lent x.py", "1 captures from 1 probes"):
            self.assertIn(part, text)
