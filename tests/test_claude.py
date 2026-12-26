"""The Claude agent behind the same worker interface as Codex."""
import asyncio
from functools import partial
import json
import os
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import patch

import test_port
import test_verification
from portkit import worker
from portkit.project import Project, snapshot
from portkit.scheduler import Scheduler, execute

COMMAND = [sys.executable, str(Path(__file__).with_name("fake_claude.py"))]


class ClaudeTests(unittest.TestCase):
    def fixture(self, cls=test_port.TestProject):
        case = cls()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.p.config["agent"] = "claude"
        return case

    def turn(self, f, mode="", failures=0):
        folder = f.p.local / f"turn-{mode or 'ok'}-{failures}"
        folder.mkdir()
        reports = {}
        with patch.dict(os.environ, FAKE_CLAUDE=mode, CLAUDECODE="1", CLAUDE_CODE_SESSION_ID="outer"):
            try:
                return asyncio.run(worker.run_worker(f.p, dict(f.p.items["a"]), failures, "", folder,
                                                     lambda **kw: reports.update(kw), COMMAND)), reports
            finally:
                self.assertFalse(f.p.worker_sessions)

    def test_turn_reports_and_carries_project_instructions(self):
        f = self.fixture()
        (f.root / "AGENTS.md").write_text("HOUSE RULES")
        result, reports = self.turn(f)
        self.assertEqual(result["edits"], [{"path": "counter.txt", "old": "0", "new": "1"}])
        self.assertIn("HOUSE RULES", result["summary"])
        self.assertEqual(reports, dict(model="claude-opus-5-6", thread="S", turn="M", tokens=42, effort="medium"))
        self.assertEqual(self.turn(f, failures=2)[1]["effort"], "xhigh")

    def test_failures_are_named(self):
        f = self.fixture()
        for mode, error, text in (("exit", ConnectionError, "without a result"),
                                  ("garbage", ConnectionError, "Unreadable"),
                                  ("leak", PermissionError, "read-only"),
                                  ("empty", ValueError, "no result"),
                                  ("busy", RuntimeError, "rate limit.*429")):
            with self.subTest(mode), self.assertRaisesRegex(error, text):
                self.turn(f, mode)

    def test_account_limit_waits_without_blaming_the_case(self):
        f = self.fixture()
        with self.assertRaisesRegex(RuntimeError, "usage limit.*try again at 2026-12-30.*weekly") as caught:
            self.turn(f, "limit")
        s = Scheduler(f.p, f.db)
        s.fail("a", caught.exception)
        self.assertGreater(s.quiet, time.time() + 3000)
        row = f.db.execute("SELECT status,failures FROM jobs WHERE id='a'").fetchone()
        self.assertEqual(tuple(row), ("retry", 0))

    def test_limit_text_without_an_event_still_waits(self):
        for text in ("You've hit your session limit · resets 11pm", "Claude usage limit reached"):
            note = str(worker.claude_error(dict(result=text, api_error_status=429), {})).lower()
            self.assertTrue("usage limit" in note and "try again" in note, note)

    def test_all_roles_finish_a_case(self):
        f = self.fixture(test_verification.VerificationTests)
        asyncio.run(execute(f.p, f.db, "start", partial(worker.run_worker, command=COMMAND)))
        result = snapshot(f.p, f.db)
        self.assertEqual((result["phase"], result["tasks"][0]["status"]), ("complete", "verified"))

    def test_models_and_efforts(self):
        config = dict(models=dict(plan="gpt-6.3-astra", review="claude-sonnet-5-6"), efforts=dict(plan="max"))
        self.assertEqual(worker.claude_choice(config, "build", False, "plan"), ("claude-opus-5-6", "max"))
        self.assertEqual(worker.claude_choice(config, "lead", False, "review"), ("claude-sonnet-5-6", "medium"))
        self.assertEqual(worker.claude_choice({}, "focus", False, None), ("claude-opus-5-6", "low"))

    def test_profile_rejects_an_unknown_agent(self):
        f = self.fixture()
        profile = f.root / ".port/profile.toml"
        profile.write_text('agent = "other"\n' + profile.read_text())
        with self.assertRaisesRegex(ValueError, "Invalid agent"):
            Project(f.root)


if __name__ == "__main__":
    unittest.main()
