"""The integrated acceptance run reports every regression in one pass. Offline only."""
import asyncio
import sys
import unittest
from unittest.mock import patch

import test_port
from test_unblocking import Base
import test_verification
from test_verification import plan
from portkit import progress
from portkit.project import event, gaps, meta, snapshot
from portkit.scheduler import Scheduler
from portkit.verification import save

COUNT = """from pathlib import Path
runs = Path("{0}.runs")
runs.write_text((runs.read_text() if runs.exists() else "") + "x")
"""


class FinalBase(Base):
    def add(self, key, code="", *, needs=(), files=(), inputs=()):
        """One verified case with a check of its own that counts its runs."""
        p = self.f.p
        p.checks[key] = dict(argv=[sys.executable, "-c", COUNT.format(key) + code + "\nprint('PASS')"],
                             unavailable_exit=77, **{"pass": "PASS"})
        item = dict(id=key, milestone="1", goal=key, accept=key, needs=list(needs), files=list(files),
                    checks=[key], inputs=list(inputs))
        p.items[key] = item
        p.tasks.append(item)
        self.verify(key)

    def verify(self, *keys):
        with self.f.db as db:
            for key in keys:
                db.execute("INSERT OR IGNORE INTO jobs(id,status) VALUES (?,'pending')", (key,))
                event(db, key, "verified", "Passed")

    def final(self):
        return asyncio.run(asyncio.wait_for(self.s.final(), 20))

    def statuses(self):
        return {t["id"]: t["status"] for t in snapshot(self.f.p, self.f.db)["tasks"]}

    def runs(self, key):
        path = self.f.root / f"{key}.runs"
        return len(path.read_text()) if path.exists() else 0


class FinalTests(FinalBase):
    def setUp(self):
        self.f = self.fixture(test_port.TestProject)
        self.f.p.tasks.clear()
        self.f.p.items.clear()
        with self.f.db as db:
            db.execute("DELETE FROM jobs")

    def scheduler(self):
        self.s = Scheduler(self.f.p, self.f.db)

    def test_final_collects_independent_regressions(self):
        self.add("a", "raise SystemExit(1)")
        self.add("b", "raise SystemExit(1)")
        self.add("c", needs=["a"])
        self.add("d")
        self.scheduler()
        self.assertFalse(self.final())
        self.assertEqual(self.statuses(), dict(a="retry", b="retry", c="pending", d="verified"))
        self.assertEqual([self.runs(key) for key in "abcd"], [1, 1, 0, 1])
        self.assertIn("Reopened a, b after", snapshot(self.f.p, self.f.db)["events"][0]["note"])

    def test_final_records_a_failure_before_it_stops(self):
        self.add("a", "Path('.port/local/STOP').touch()\nraise SystemExit(1)")
        self.add("b")
        self.scheduler()
        with self.assertRaises(asyncio.CancelledError):
            self.final()
        self.assertEqual((self.statuses(), self.runs("b")), (dict(a="retry", b="verified"), 0))

    def test_final_ends_after_a_broken_tool(self):
        self.add("a")
        self.add("b")
        self.f.p.checks["a"]["argv"] = ["./no-such-program"]
        self.scheduler()
        self.assertFalse(self.final())
        self.assertEqual((self.statuses(), self.runs("b")), (dict(a="retry", b="verified"), 0))

    def test_changed_plan_is_no_verdict_on_a_case(self):
        plan = "p = Path('.port/roadmap.json')\np.write_text(p.read_text().replace('Counter', 'Other'))\n"
        for stop in ("", "Path('.port/local/STOP').touch()\n"):
            with self.subTest(stop=bool(stop)):
                self.setUp()
                self.add("a", plan + stop + "raise SystemExit(1)")
                self.scheduler()
                with self.assertRaisesRegex(ValueError, "Plan changed"):
                    self.final()
                self.assertEqual(self.statuses(), dict(a="verified"))

    def test_input_edited_after_its_check_is_checked_again(self):
        (self.f.root / "data").write_text("good")
        self.add("a", "assert Path('data').read_text() == 'good'", inputs=["data"])
        self.add("b", "Path('data').write_text('bad')")
        self.scheduler()
        self.assertFalse(self.final())
        self.assertEqual(self.statuses(), dict(a="verified", b="verified"))
        self.assertEqual(meta(self.f.db, "phase"), "running")
        self.assertIn("data", snapshot(self.f.p, self.f.db)["events"][0]["note"])
        self.assertFalse(self.final())
        self.assertEqual(self.statuses(), dict(a="retry", b="verified"))

    def test_check_output_repeats_the_final_run_once(self):
        self.add("a", inputs=["b.runs"])
        self.add("b")
        self.scheduler()
        self.assertEqual([self.final(), self.final()], [False, True])
        self.assertEqual(meta(self.f.db, "phase"), "complete")

    def test_source_that_keeps_moving_never_completes(self):
        self.add("a", files=["b.runs"])
        self.add("b")
        self.scheduler()
        self.assertFalse(self.final())
        with self.assertRaisesRegex(ValueError, "changed during final checks: b.runs"):
            self.final()
        self.assertEqual(meta(self.f.db, "phase"), "checking")

    def test_check_output_that_breaks_its_reader_does_not_loop(self):
        shared = self.f.root / "shared"
        shared.write_text("0")
        self.add("a", "assert Path('shared').read_text() == '0'", inputs=["shared"])
        self.add("b", "p = Path('shared')\np.write_text('1' if p.read_text() == '0' else '0')")
        self.scheduler()
        self.assertEqual([self.final(), self.final()], [False, False])
        self.assertEqual(self.statuses(), dict(a="retry", b="verified"))
        self.verify("a")
        self.assertTrue(self.final())
        self.assertEqual(meta(self.f.db, "phase"), "complete")

    def restored(self, code):
        """Check b breaks the input of a, and the later check c restores it. Each passes on its own."""
        (self.f.root / "shared").write_text("good")
        self.add("b", "Path('shared').write_text('bad')")
        self.add("a", f"if Path('shared').read_text() != 'good': raise SystemExit({code})", needs=["c"],
                 inputs=["shared"] if code == 77 else [])
        self.add("c", "Path('shared').write_text('good')", needs=["b"])
        self.scheduler()

    def loop(self):
        with patch("portkit.scheduler.uniform", return_value=0):
            asyncio.run(asyncio.wait_for(self.s.loop(), 20))

    def test_case_that_fails_only_in_the_final_run_parks(self):
        for code in (1, 77):
            with self.subTest(code=code):
                self.setUp()
                self.restored(code)
                self.loop()
                self.assertEqual(self.statuses(), dict(a="blocked", b="verified", c="verified"))
                self.assertEqual(self.runs("b"), 3)
                self.assertEqual(meta(self.f.db, "phase"), "blocked")
                gap, = gaps(self.f.p, self.f.db)
                self.assertEqual(gap["gaps"][0]["kind"], "conflict")
                self.assertIn("a failed in 3 final runs", gap["gaps"][0]["detail"])

    def test_output_of_the_failing_check_does_not_wake_its_parked_case(self):
        for code in (1, 77):
            with self.subTest(code=code):
                self.setUp()
                (self.f.root / "shared").write_text("good")
                self.add("c", "Path('shared').write_text('good')")
                self.add("b", "Path('shared').write_text('bad')")
                self.add("a", f"if Path('shared').read_text() != 'good': raise SystemExit({code})", inputs=["a.runs"])
                self.f.p.items["a"]["checks"] = ["c", "a"]
                self.scheduler()
                self.loop()
                self.assertEqual(self.statuses(), dict(a="blocked", b="verified", c="verified"))
                self.assertEqual(self.runs("b"), 3)
                (self.f.root / "a.runs").write_text("supplied")
                self.assertTrue(self.s.recheck_inputs())

    def test_new_evidence_still_wakes_a_case_that_the_final_run_parked(self):
        self.restored(77)
        self.loop()
        self.assertFalse(self.s.recheck_inputs())
        (self.f.root / "shared").write_text("good")
        self.assertTrue(self.s.recheck_inputs())
        self.assertEqual(self.statuses()["a"], "pending")

    def test_retained_repair_restarts_the_count_of_final_failures(self):
        self.add("a", "raise SystemExit(1)", files=["a.txt"])
        self.scheduler()
        for _ in range(2):
            self.assertFalse(self.final())
            self.assertEqual(self.statuses(), dict(a="retry"))
            self.verify("a")

        async def repair():
            result = dict(outcome="proposed", summary="Repair", edits=[dict(path="a.txt", old="", new="fixed")])
            folder = self.f.p.local / "runs" / "repair"
            async with self.s.trial(self.f.p.items["a"], folder, {"a.txt": None}, result, "a"):
                pass

        asyncio.run(repair())
        for status in ("retry", "retry", "blocked"):
            self.verify("a")
            self.assertFalse(self.final())
            self.assertEqual(self.statuses(), dict(a=status))


class FinalEvidenceTests(FinalBase):
    def setUp(self):
        f = self.f = self.fixture(test_verification.VerificationTests)
        save(f.p, f.db, "demo", dict(plan=plan(), round=1))
        self.verify("demo")

    def test_final_skips_a_gate_after_its_earlier_check_failed(self):
        f = self.f
        f.p.checks["unit"] = dict(argv=[sys.executable, "-c", "raise SystemExit(1)"], **{"pass": "PASS"})
        f.p.items["demo"]["checks"] = ["unit", "proof"]
        self.s = Scheduler(f.p, f.db)
        self.assertFalse(self.final())
        case = snapshot(f.p, f.db)["tasks"][0]
        self.assertEqual((case["status"], case["failures"]), ("retry", 1))
        self.assertFalse((f.root / "runs").exists())

    def test_capture_edited_after_its_gate_is_checked_again(self):
        f = self.f
        name = ".port/local/references/original/abc/raw.bin"
        raw = f.root / name
        raw.parent.mkdir(parents=True)
        (raw.parent / "hashes.json").write_text("{}")
        raw.write_text("one")
        (f.root / "manual").touch()
        save(f.p, f.db, "demo", dict(plan=plan(checks=["original"], test=""), round=1, approved="stamp"))
        self.add("b", f"Path({name!r}).write_text('two')")
        self.s = Scheduler(f.p, f.db)
        self.assertFalse(self.final())
        self.assertIn(name, snapshot(f.p, f.db)["events"][0]["note"])
        self.assertTrue(self.final())

    def test_final_keeps_failure_kinds_apart(self):
        f = self.f
        self.add("missing", "raise SystemExit(77)")
        self.add("bad", "raise SystemExit(1)")
        self.s = Scheduler(f.p, f.db)
        self.assertFalse(self.final())
        self.assertEqual(self.statuses(), dict(demo="pending", missing="evidence", bad="retry"))
        pin = meta(f.db, f"wait:{f.p.version}:missing")
        self.assertTrue(pin and pin != progress.MOVED)
        self.assertIn("missing", self.s.observed)
        self.assertFalse(self.s.recheck_inputs())


if __name__ == "__main__":
    unittest.main()
