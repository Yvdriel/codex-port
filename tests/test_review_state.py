"""Input tracking, plan guards and token accounting. Temporary roots only."""
import json
import unittest
from unittest.mock import patch

import test_freshness
from test_freshness import case
from portkit import freshness, progress
from portkit.freshness import accept, forget, refresh, sources
from portkit.project import Project, event, meta, put, snapshot
from portkit.scheduler import Scheduler


class StateTests(unittest.TestCase):
    def setUp(self):
        f = self.f = test_freshness.FreshnessTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        forget()
        self.root = f.root

    def verify(self, *keys):
        with self.f.db:
            for key in keys:
                event(self.f.db, key, "verified", "verified")
                accept(self.f.p, self.f.db, key)

    def count_targets(self):
        seen = []
        real = freshness.target

        def target(root, name):
            seen.append(name)
            return real(root, name)

        patcher = patch("portkit.freshness.target", target)
        patcher.start()
        self.addCleanup(patcher.stop)
        return seen

    def test_refresh_traces_a_shared_file_once_and_sees_later_edits(self):
        f = self.f
        seen = self.count_targets()
        self.assertEqual(refresh(f.p, f.db), set())
        self.assertEqual(seen.count("data.bin"), 1)
        self.assertEqual(seen.count("tools/leaf.py"), 1)
        (self.root / "data.bin").write_bytes(b"other")
        self.assertEqual(refresh(f.p, f.db), {"a", "b", "c"})

    def test_reconsider_traces_a_shared_file_once_and_sees_later_edits(self):
        f = self.f
        f.tasks = [case(key) for key in "abcd"]
        f.initialize()
        s = Scheduler(f.p, f.db, None)
        with f.db:
            for key in "abcd":
                s.park(key, "evidence", "Missing recording")
        rows = {r["id"]: r for r in f.db.execute("SELECT * FROM jobs")}
        seen = self.count_targets()
        self.assertFalse(progress.reconsider(s, rows, set()))
        self.assertEqual(seen.count("data.bin"), 1)
        (self.root / "data.bin").write_bytes(b"other")
        self.assertTrue(progress.reconsider(s, rows, set()))

    def test_nested_helper_import_resolves_beside_the_entry_script(self):
        f = self.f
        (self.root / "tools/lib").mkdir()
        (self.root / "tools/test.py").write_text("from lib import a\n")
        (self.root / "tools/lib/__init__.py").write_text("")
        (self.root / "tools/lib/a.py").write_text("import common\n")
        (self.root / "tools/common.py").write_text("value = 1\n")
        self.verify("a", "b", "c")
        self.assertIn("tools/common.py", sources(f.p, f.p.items["a"]))
        (self.root / "tools/common.py").write_text("value = 2\n")
        self.assertEqual(refresh(f.p, f.db), {"a", "b", "c"})

    def test_existing_file_with_glob_characters_is_an_exact_input(self):
        f = self.f
        (self.root / "data").mkdir()
        level = self.root / "data/level[1].bin"
        level.write_text("one")
        (self.root / "top[1].bin").write_text("top")
        f.profile = f.profile.replace('"data.bin"', '"data/level[1].bin", "top[1].bin"')
        f.initialize()
        self.verify("a", "b", "c")
        self.assertLessEqual({"data/level[1].bin", "top[1].bin"}, set(sources(f.p, f.p.items["a"])))
        level.write_text("two")
        self.assertEqual(refresh(f.p, f.db), {"a", "b", "c"})

    def test_absent_input_with_glob_characters_is_noticed_when_supplied(self):
        f = self.f
        (self.root / "data").mkdir()
        f.profile = f.profile.replace('"data.bin"', '"data/level[1].bin"')
        f.initialize()
        self.verify("a", "b", "c")
        (self.root / "data/level[1].bin").write_text("one")
        self.assertEqual(refresh(f.p, f.db), {"a", "b", "c"})

    def test_check_program_is_guarded_under_any_spelling(self):
        f = self.f
        (self.root / "link.py").symlink_to(self.root / "tools/test.py")
        f.tasks[0]["files"] = ["tools/test.py"]
        for arg in ("tools/test.py", "./tools/test.py", "tools//test.py", "tools/../tools/test.py",
                    "TOOLS/test.py", "link.py", str(self.root / "tools/test.py")):
            for argv in (["python", arg], [arg]):
                with self.subTest(argv=argv), self.assertRaisesRegex(ValueError, "outside editable scope"):
                    self.load(argv)
        f.tasks[0]["files"] = ["tools/helper.py"]
        self.load(["python", "./tools/test.py", "-c", "x" * 5000])

    def load(self, argv):
        f = self.f
        (f.base / "profile.toml").write_text(
            f.profile.replace('["python", "tools/test.py"]', json.dumps(argv)))
        (f.base / "roadmap.json").write_text(json.dumps(f.tasks))
        return Project(self.root)

    def test_plan_change_keeps_tokens_since_progress(self):
        f = self.f
        with f.db:
            put(f.db, "progress", json.dumps(dict(at=1, tokens=1200, launch=1000)))
        self.assertEqual(snapshot(f.p, f.db)["tokens_since_progress"], 84)
        task = f.tasks.pop()
        f.initialize()
        self.assertEqual(snapshot(f.p, f.db)["tokens_since_progress"], 84)
        self.assertEqual(json.loads(meta(f.db, "progress")), dict(at=1, tokens=879, launch=679))
        f.tasks.append(task)
        f.initialize()
        self.assertEqual(snapshot(f.p, f.db)["tokens_since_progress"], 84)
        self.assertEqual(json.loads(meta(f.db, "progress")), dict(at=1, tokens=1200, launch=1000))

    def test_project_instructions_are_reserved_in_any_case(self):
        for name in ("AGENTS.md", "agents.md", "tools/Agents.MD"):
            self.f.tasks[0]["files"] = [name]
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "reserved path"):
                self.load(["python", "tools/test.py"])

    def test_initialize_tightens_an_existing_state_directory(self):
        self.f.p.local.chmod(0o755)
        self.f.p.initialize()
        self.assertEqual(self.f.p.local.stat().st_mode & 0o777, 0o700)


if __name__ == "__main__":
    unittest.main()
