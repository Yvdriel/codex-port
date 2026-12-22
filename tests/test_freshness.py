"""Queue history and verification stamps, using temporary game roots only."""
import json
from pathlib import Path
import tempfile
import unittest

from portkit.freshness import accept, contract, refresh, sources
from portkit.project import Project, digest, event, meta, put


def case(key, *parents):
    return dict(id=key, goal=key, accept=key, needs=list(parents), files=[key + ".txt"],
                checks=["test"], milestone="first")


class FreshnessTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.base = self.root / ".port"
        self.base.mkdir()
        (self.root / "tools").mkdir()
        (self.root / "tools/test.py").write_text("import helper\n")
        (self.root / "tools/helper.py").write_text("from . import leaf\n")
        (self.root / "tools/leaf.py").write_text("import helper\n")
        (self.root / "data.bin").write_bytes(b"fixture")
        self.profile = """schema=1
game="Trial"
goal="Count"
workers=4
[checks.test]
argv=["python", "tools/test.py"]
inputs=["data.bin"]
pass="PASS"
[checks.other]
argv=["python", "other.py"]
pass="OK"
"""
        self.tasks = [case("a"), case("b", "a"), case("c", "b"), case("d")]
        self.tasks[-1]["checks"] = ["other"]
        for t in self.tasks:
            (self.root / t["files"][0]).write_text(t["id"])
        self.initialize()
        self.db = self.p.connect()
        self.addCleanup(self.db.close)
        with self.db:
            for t in self.tasks:
                key = t["id"]
                event(self.db, key, "verified", "verified")
                accept(self.p, self.db, key)
            self.db.execute("UPDATE jobs SET tokens=321,attempt=2,evidence='runs/example'")
            event(self.db, "", "complete", "done")

    def initialize(self):
        (self.base / "profile.toml").write_text(self.profile)
        (self.base / "roadmap.json").write_text(json.dumps(self.tasks))
        self.p = Project(self.root)
        self.p.initialize()

    def statuses(self):
        return dict(self.db.execute("SELECT id,status FROM jobs"))

    def test_import_chain_and_data_change(self):
        tracked = sources(self.p, self.tasks[0])
        self.assertEqual(set(tracked), {"a.txt", "tools/test.py", "tools/helper.py",
                                        "tools/leaf.py", "data.bin"})
        (self.root / "tools/leaf.py").write_text("changed = 1")
        self.assertEqual(refresh(self.p, self.db), {"a", "b", "c"})
        self.assertEqual(self.statuses()["d"], "verified")

    def test_lazy_recheck_and_active_ownership(self):
        event(self.db, "c", "integrating", "active")
        self.assertEqual(refresh(self.p, self.db, {"a.txt": digest(b"a")}), set())
        (self.root / "a.txt").write_text("new")
        self.assertEqual(refresh(self.p, self.db, {"a.txt": digest(b"new")}), {"a", "b"})
        self.assertEqual(self.statuses()["c"], "integrating")
        self.assertEqual(self.statuses()["d"], "verified")

    def test_plan_edit_keeps_history_and_reopens_descendants(self):
        version = self.p.version
        with self.db:
            put(self.db, f"build:{version}:d", '{"applied":true}')
            put(self.db, f"verify:{version}:d", '{"report":"old"}')
            put(self.db, f"build:{version}:b", '{"applied":false}')
            put(self.db, f"wait:{version}:d", "pin")
            put(self.db, "wait:obsolete:d", "stale")
        self.tasks[1]["accept"] = "stricter"
        self.tasks.append(case("added"))
        self.initialize()
        self.assertEqual(self.statuses(), dict(a="verified", b="pending", c="pending",
                                               d="verified", added="pending"))
        self.assertEqual(tuple(self.db.execute(
            "SELECT tokens,attempt,evidence FROM jobs WHERE id='b'").fetchone()),
            (321, 2, "runs/example"))
        self.assertEqual(meta(self.db, f"build:{self.p.version}:d"), '{"applied":true}')
        self.assertEqual(meta(self.db, f"verify:{self.p.version}:d"), '{"report":"old"}')
        self.assertFalse(meta(self.db, f"build:{self.p.version}:b"))
        self.assertEqual(meta(self.db, f"wait:{self.p.version}:d"), "pin")
        self.assertFalse(meta(self.db, "wait:obsolete:d"))
        for kind in ("verify", "build", "wait"):
            self.assertFalse(self.db.execute("SELECT key FROM meta WHERE key GLOB ?",
                                             (f"{kind}:{version}:*",)).fetchall())

    def test_capacity_edit_preserves_verdict_and_check_edit_is_selective(self):
        self.profile = self.profile.replace("workers=4", "workers=8")
        self.initialize()
        self.assertEqual(set(self.statuses().values()), {"verified"})
        self.profile = self.profile.replace('pass="OK"', 'pass="STRONGER"')
        self.initialize()
        self.assertEqual(self.statuses(), dict(a="verified", b="verified", c="verified", d="pending"))

    def test_exact_marker_rule_rechecks_only_when_enabled(self):
        task = self.p.items["a"]
        before = contract(self.p, task)
        self.profile = "exact_markers=false\n" + self.profile
        self.initialize()
        self.assertEqual(contract(self.p, task), before)
        self.assertEqual(set(self.statuses().values()), {"verified"})
        self.profile = self.profile.replace("exact_markers=false", "exact_markers=true")
        self.initialize()
        self.assertEqual(set(self.statuses().values()), {"pending"})

    def test_deleted_case_retains_spend_without_reusing_old_verdict(self):
        task = self.tasks.pop()
        self.initialize()
        self.assertNotIn("d", self.statuses())
        self.tasks.append(task)
        self.initialize()
        self.assertEqual(self.statuses()["d"], "pending")
        self.assertEqual(self.db.execute("SELECT tokens FROM jobs WHERE id='d'").fetchone()[0], 321)

    def test_unstamped_legacy_case_rechecked_once(self):
        self.db.execute("DELETE FROM meta WHERE key='fresh:d'")
        self.assertEqual(refresh(self.p, self.db), {"d"})
        event(self.db, "d", "verified", "passed")
        accept(self.p, self.db, "d")
        self.assertEqual(refresh(self.p, self.db), set())

    def test_auto_plan_inputs_are_covered(self):
        (self.root / "other.py").write_text("print(1)")
        key = f"verify:{self.p.version}:a"
        put(self.db, key, json.dumps(dict(plan=dict(steps=[dict(checks=["other"])]), approved="ok")))
        accept(self.p, self.db, "a")
        (self.root / "other.py").write_text("print(2)")
        # d runs the same executable directly, a through its saved plan.
        self.assertEqual(refresh(self.p, self.db), {"a", "b", "c", "d"})
        self.assertNotIn("approved", json.loads(meta(self.db, key)))

    def test_missing_optional_input_becomes_available(self):
        self.tasks[-1]["inputs"] = ["optional.dat"]
        self.initialize()
        event(self.db, "d", "verified", "passed")
        accept(self.p, self.db, "d")
        (self.root / "optional.dat").write_text("available")
        self.assertEqual(refresh(self.p, self.db), {"d"})

    def test_parked_case_waits_across_unrelated_edit(self):
        with self.db:
            event(self.db, "d", "evidence", "Missing scenario")
            put(self.db, f"wait:{self.p.version}:d", "unchanged")
        self.tasks[0]["goal"] = "New goal"
        self.initialize()
        self.assertEqual(self.statuses()["d"], "evidence")
        self.assertEqual(meta(self.db, f"wait:{self.p.version}:d"), "unchanged")

    def test_new_data_file_invalidates_gate(self):
        self.p.config["verification"] = {}
        self.p.items["d"]["evidence_gate"] = "other"
        accept(self.p, self.db, "d")
        folder = self.p.local / "comparisons/d"
        folder.mkdir(parents=True)
        (folder / "review.json").write_text("{}")
        self.assertEqual(refresh(self.p, self.db), {"d"})
