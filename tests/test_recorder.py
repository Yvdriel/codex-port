"""Recording a reference one item at a time. Never calls Codex, a game or an external reference."""
import asyncio
from contextlib import closing
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from portkit import scheduler
from portkit.integration import EvidenceUnavailable, gap, lease_name
from portkit.project import Project, snapshot


class RecorderTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        (self.root / ".port").mkdir()
        self.missing = {}  # Per comparison, the items without a recording.
        self.broken = set()
        self.log, self.during = [], {}
        self.workers, self.turn = [], None

    def project(self, *tasks, recorder='recorder=["collect","record"]'):
        names = ["collect", "record", "plain", "blocked", *(c for t in tasks for c in t[1] if c.startswith("ref."))]
        refs = json.dumps([name for name in dict.fromkeys(names) if name.startswith("ref.")])
        (self.root / ".port/profile.toml").write_text(
            f'schema=1\ngame="Trial"\ngoal="Count"\n[verification]\nreferences={refs}\n{recorder}\n' + "".join(
                f'[checks."{name}"]\nargv=["true"]\npass="PASS"\n' for name in dict.fromkeys(names)))
        items = []
        for key, checks, needs in tasks:
            (self.root / key).write_text("0")
            items.append(dict(id=key, goal=key, milestone="one", accept=key, needs=needs, files=[key], checks=checks))
        (self.root / ".port/roadmap.json").write_text(json.dumps(items))
        self.p = Project(self.root)
        self.p.initialize()

    async def check(self, p, key, folder, *, spec_path=None, changed=(), lane=None):
        spec = json.loads(Path(spec_path).read_text()) if spec_path else {}
        self.log.append((key, spec.get("check"), spec.get("item")))
        folder.mkdir(parents=True, exist_ok=True)
        log = folder / f"{len(self.log)}.log"
        log.write_text("PASS\n")
        if key in self.during:
            await self.during[key]()
        else:
            await asyncio.sleep(0)
        left = self.missing.get(spec.get("check") or key)
        if key == "collect" and left:
            log.write_text(f"PORT_RECORD {left[0]}\nPASS\n")
        elif key == "record":
            if spec["item"] in self.broken:
                raise EvidenceUnavailable("No agreeing pair", [gap("capture", "No agreeing pair")], log)
            left.remove(spec["item"])
        elif key == "blocked":
            raise EvidenceUnavailable("No fixture", [gap("fixture", "No fixture")], log)
        elif key.startswith("ref."):
            self.assertFalse(left, "a comparison started before its recordings were complete")
        return log

    def run_port(self):
        async def worker(p, task, *_):
            if self.turn:
                return await self.turn(task)
            self.workers.append(task["id"])
            raise PermissionError("Unexpected call")

        made = scheduler.Scheduler.__init__

        def remember(this, *args, **kwargs):
            made(this, *args, **kwargs)
            self.s = this

        async def limited():
            with closing(self.p.connect()) as db:
                await asyncio.wait_for(scheduler.execute(self.p, db, "start", worker), 15)
                return snapshot(self.p, db)
        with patch.object(scheduler, "check", self.check), patch.object(scheduler.Scheduler, "__init__", remember):
            result = asyncio.run(limited())
        self.assertEqual(self.workers, [])
        return {t["id"]: t for t in result["tasks"]}, result

    def only_cases(self):
        """Keep the idle lane out of a test about the cases themselves."""
        quiet = patch.object(scheduler.Scheduler, "record_ahead", lambda s: asyncio.sleep(0))
        quiet.start()
        self.addCleanup(quiet.stop)

    def recorded(self):
        return [item for key, _, item in self.log if key == "record"]

    def test_a_case_records_item_by_item_and_then_replays(self):
        self.project(("one", ["ref.a"], []))
        self.missing["ref.a"] = ["x", "y", "z"]
        self.only_cases()

        async def recording():
            self.assertEqual((self.s.readers.batches, self.s.lanes["check.json"].locked()), (0, True))
            self.assertEqual(snapshot(self.p, self.s.db)["recording"], "ref.a")
        self.during["record"] = recording
        tasks, result = self.run_port()
        self.assertEqual((tasks["one"]["status"], result["phase"]), ("verified", "complete"))
        self.assertEqual(self.recorded(), ["x", "y", "z"])
        self.assertEqual(result["recording"], "")

    def searches(self):
        return [name for key, name, _ in self.log if key == "collect"]

    def test_cases_search_a_complete_comparison_once(self):
        self.project(("one", ["ref.a"], []), ("two", ["ref.a"], ["one"]))
        self.missing["ref.a"] = ["x"]
        self.only_cases()
        tasks, _ = self.run_port()
        self.assertEqual({t["status"] for t in tasks.values()}, {"verified"})
        self.assertEqual((self.recorded(), self.searches()), (["x"], ["ref.a"] * 2))

    def test_an_edit_searches_again(self):
        self.project(("one", ["plain", "ref.a"], []))
        self.only_cases()

        async def failing():
            raise ValueError("counter differs")

        async def turn(task):
            if task.get("assignment") == "diff":
                return dict(verdict="accept", summary="Fine")
            self.assertEqual(self.searches(), ["ref.a"])
            del self.during["plain"]
            self.missing["ref.a"] = ["new"]
            return dict(outcome="proposed", summary="Count", edits=[dict(path="one", old="0", new="1")])
        self.during["plain"], self.turn = failing, turn
        tasks, _ = self.run_port()
        self.assertEqual((tasks["one"]["status"], self.recorded()), ("verified", ["new"]))

    def test_a_saved_comparison_does_not_wait_for_another_recording(self):
        self.project(("one", ["ref.a"], []), ("two", ["ref.b"], []))
        self.missing["ref.a"] = ["x"]
        done = asyncio.Event()

        async def recording():
            await asyncio.wait_for(done.wait(), 5)

        async def replay():
            done.set()
        self.during.update({"record": recording, "ref.b": replay})
        tasks, _ = self.run_port()
        self.assertEqual({t["status"] for t in tasks.values()}, {"verified"})

    def test_cases_sharing_a_comparison_record_it_once(self):
        self.project(("one", ["ref.a"], []), ("two", ["ref.a"], []), ("three", ["ref.a"], []))
        self.missing["ref.a"] = ["x", "y"]
        tasks, _ = self.run_port()
        self.assertEqual({t["status"] for t in tasks.values()}, {"verified"})
        self.assertEqual(self.recorded(), ["x", "y"])

    def test_a_failed_recording_parks_without_a_repair_or_a_second_try(self):
        self.project(("one", ["plain", "ref.a"], []))
        self.missing["ref.a"], self.broken = ["x"], {"x"}
        self.only_cases()
        tasks, result = self.run_port()
        self.assertEqual((tasks["one"]["status"], tasks["one"]["gaps"][0]["kind"]), ("evidence", "capture"))
        self.assertEqual(self.recorded(), ["x"])
        self.assertEqual(result["phase"], "blocked")

    def test_a_crashed_recorder_blames_no_source(self):
        self.project(("one", ["ref.a"], []))
        self.missing["ref.a"] = ["x"]

        async def crash():
            raise ValueError("record timed out after 1800s")
        self.during["record"] = crash
        tasks, _ = self.run_port()
        self.assertEqual((tasks["one"]["status"], tasks["one"]["gaps"][0]["kind"]), ("evidence", "environment"))

    def test_an_item_that_stays_missing_ends_the_loop(self):
        self.project(("one", ["ref.a"], []))
        self.missing["ref.a"] = ["x"]
        plain = self.check

        async def forgetful(p, key, folder, **kwargs):
            log = await plain(p, key, folder, **kwargs)
            if key == "record":
                self.missing["ref.a"].append("x")
            return log
        self.check = forgetful
        tasks, _ = self.run_port()
        self.assertEqual((tasks["one"]["status"], tasks["one"]["gaps"][0]["kind"]), ("evidence", "runner"))
        self.assertEqual(self.recorded(), ["x"])

    def test_an_idle_lane_records_for_later_cases_and_never_parks_them(self):
        self.project(("first", ["plain"], []), ("later", ["ref.a", "ref.b"], ["first"]))
        self.missing.update({"ref.a": ["x"], "ref.b": ["y"]})
        self.broken = {"x"}

        async def failing():
            raise ValueError("counter differs")

        async def slow(task):
            if task.get("assignment") == "diff":
                return dict(verdict="accept", summary="Fine")
            while "y" not in self.recorded():
                await asyncio.sleep(0.05)
            self.broken.clear()
            del self.during["plain"]
            return dict(outcome="proposed", summary="Count", edits=[dict(path="first", old="0", new="1")])
        self.during["plain"], self.turn = failing, slow
        tasks, result = self.run_port()
        self.assertEqual({t["status"] for t in tasks.values()}, {"verified"})
        self.assertEqual(self.recorded(), ["x", "y", "x"])

    def test_recording_ahead_does_not_keep_a_run_alive(self):
        self.project(("first", ["blocked"], []), ("later", ["ref.a"], ["first"]))
        self.missing["ref.a"] = ["x"]

        async def forever():
            await asyncio.sleep(60)
        self.during["record"] = forever
        tasks, result = self.run_port()
        self.assertEqual((tasks["first"]["status"], tasks["later"]["status"]), ("evidence", "pending"))
        self.assertEqual(result["phase"], "blocked")

    def test_without_a_recorder_the_comparison_keeps_the_live_lane(self):
        self.project(("one", ["ref.a"], []), recorder="")
        self.assertEqual(lease_name(self.p, "ref.a"), "check.json")
        tasks, _ = self.run_port()
        self.assertEqual(tasks["one"]["status"], "verified")
        self.assertEqual({key for key, *_ in self.log}, {"ref.a"})

    def test_lanes_and_validation(self):
        self.project(("one", ["ref.a", "plain"], []))
        self.assertEqual({k: lease_name(self.p, k) for k in ("collect", "record", "ref.a", "plain")},
                         {"collect": "offline-check.json", "record": "check.json",
                          "ref.a": "offline-check.json", "plain": "offline-check.json"})
        for bad in ('"record"', '["record"]', '["record","record"]', '["plain","record"]', '["collect","ref.a"]',
                    '["collect","absent"]'):
            with self.assertRaisesRegex(ValueError, "A recorder needs"):
                self.project(("one", ["ref.a", "plain"], []), recorder=f"recorder={bad}")


if __name__ == "__main__":
    unittest.main()
