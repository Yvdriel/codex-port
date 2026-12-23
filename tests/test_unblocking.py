"""Queue progress under gaps, partial evidence and shared ownership. Offline only."""
import asyncio
import json
import subprocess
import sys
import unittest
from unittest.mock import patch

import test_freshness
import test_port
import test_verification
from test_verification import plan, verdict
from portkit.cli import ENTRY
from portkit.freshness import accept, forget, refresh, sources
from portkit.integration import EvidenceUnavailable, check
from portkit.progress import reconsider, waiting_inputs
from portkit.project import Project, event, gaps, leases, meta, put, snapshot
from portkit.scheduler import Gate, Scheduler, downstream, execute
from portkit.verification import capture, save, state, validate_plan


def row(field, step, evidence):
    return dict(field=field, step=step, check="experiment", measurement="PORT_MEASUREMENT", evidence=evidence)


class Base(unittest.TestCase):
    def fixture(self, cls):
        case = cls()
        self.addCleanup(case.doCleanups)
        case.setUp()
        return case


class EvidenceTests(Base):
    def setUp(self):
        self.f = self.fixture(test_verification.VerificationTests)

    def two_fields(self):
        f = self.f
        script = f.root / "run.py"
        script.write_text(script.read_text().replace(
            "assert spec['id']=='demo' and spec['test'] in ['one','better']",
            "assert spec['test'] != 'broken', 'fixture does not compile'").replace(
            """print('PORT_MEASUREMENT {"value":1}')""",
            "print('PORT_MEASUREMENT', json.dumps({name: 1 for name in spec['fields']}))"))
        f.task["comparison"]["fields"] = ["value", "time"]
        f.load()

    def test_review_depends_on_stated_gaps_not_on_wording(self):
        f = self.f
        worded = dict(plan(blocker="All measurements captured. Awaiting independent review."), gaps=[])
        result = f.simulate([worded, verdict()])
        self.assertEqual(result["phase"], "complete")
        notes = [r[0] for r in f.db.execute("SELECT note FROM events WHERE task='demo' AND status='checking'")]
        self.assertIn("Waiting for a check lane", notes)

    def test_stated_gap_parks_with_a_kind_and_next_action(self):
        f = self.f
        missing = dict(plan(), gaps=[dict(kind="capture", fields=["value"], detail="No paired recording")])
        result = f.simulate([missing])
        self.assertEqual(f.calls, ["plan"])
        self.assertEqual(result["tasks"][0]["status"], "evidence")
        self.assertEqual(result["tasks"][0]["gaps"][0]["kind"], "capture")
        self.assertIn("1 capture", result["events"][0]["note"])
        listed = gaps(f.p, f.db)
        self.assertEqual((listed[0]["case"], listed[0]["gaps"][0]["fields"]), ("demo", ["value"]))
        self.assertIn("authorized reference", listed[0]["gaps"][0]["next"])
        out = subprocess.run([sys.executable, ENTRY, "gaps"], cwd=f.root, check=True,
                             capture_output=True, text=True, timeout=15).stdout
        self.assertEqual(json.loads(out)[0]["case"], "demo")

    def test_invalid_gap_kind_gets_one_correction(self):
        f = self.f
        bad = dict(plan(), gaps=[dict(kind="vibes", fields=[], detail="unclear")])
        f.simulate([bad, plan(test="better"), verdict()])
        self.assertEqual(f.calls, ["plan", "plan", "review"])

    def test_failed_step_does_not_hide_later_steps_and_reviewed_fields_keep_credit(self):
        self.two_fields()
        f = self.f
        first = dict(summary="Two fields", blocker="", gaps=[], steps=[
            dict(goal="Value", fields=["value"], checks=[], test="broken"),
            dict(goal="Time", fields=["time"], checks=[], test="one")])
        revise = dict(verdict="revise", summary="Step 1 does not compile", gaps=[],
                      coverage=[row("time", 2, "Step two measured elapsed time on the fixture")])
        # The planner drops the reviewed step. Its credit must survive anyway.
        second = dict(summary="Fixed value", blocker="", gaps=[], steps=[
            dict(goal="Value", fields=["value"], checks=[], test="better")])
        accept_rest = dict(verdict="accept", summary="Value measured", gaps=[],
                           coverage=[row("value", 1, "Step one measured the counter value")])
        result = f.simulate([first, revise, second, accept_rest])
        self.assertEqual(f.calls, ["plan", "review", "plan", "review"])
        self.assertEqual(result["phase"], "complete")
        self.assertEqual(result["tasks"][0]["verification"]["credited"], ["time", "value"])
        requests = sorted((f.p.local / "runs").glob("*/review-*/request.json"), key=lambda p: p.stat().st_mtime)
        early, late = (json.loads(path.read_text())["context"] for path in requests[:2])
        self.assertEqual([item["step"] for item in early["failures"]], [1])
        self.assertEqual([log["step"] for log in early["measurement_logs"]], [2])
        self.assertEqual(late["credited"], ["time"])
        saved = state(f.p, f.db, "demo")
        self.assertEqual([step["test"] for step in saved["plan"]["steps"]], ["better", "one"])

    def test_credit_is_dropped_when_the_measurement_changes(self):
        self.two_fields()
        f = self.f
        first = dict(summary="Two fields", blocker="", gaps=[], steps=[
            dict(goal="Value", fields=["value"], checks=[], test="broken"),
            dict(goal="Time", fields=["time"], checks=[], test="one")])
        revise = dict(verdict="revise", summary="Step 1 does not compile", gaps=[],
                      coverage=[row("time", 2, "Step two measured elapsed time on the fixture")])
        f.simulate([first, revise, dict(summary="None", blocker="Cannot fix", steps=[],
                                        gaps=[dict(kind="fixture", fields=["value"], detail="No fixture")])])
        self.assertEqual(sorted(state(f.p, f.db, "demo")["credit"]), ["time"])
        script = f.root / "run.py"
        script.write_text(script.read_text().replace("{name: 1 for", "{name: 2 for"))
        signal = f.p.local / "recheck/demo"
        signal.parent.mkdir()
        signal.write_text("Fixture supplied")
        second = dict(summary="Fixed value", blocker="", gaps=[], steps=[
            dict(goal="Value", fields=["value"], checks=[], test="better")])
        f.simulate([second, dict(verdict="blocked", summary="Stop", gaps=[], coverage=[])], "resume")
        self.assertEqual(state(f.p, f.db, "demo")["credit"], {})

    def test_rejected_experiment_returns_to_its_author_without_a_review_or_a_round(self):
        f = self.f
        script = f.root / "run.py"
        script.write_text(script.read_text().replace(
            "    assert spec['id']=='demo'", "    if spec['test'].startswith('broken'): sys.exit(65)\n    assert spec['id']=='demo'"))
        f.p.checks["experiment"]["invalid_exit"] = 65
        result = f.simulate([plan(test="broken"), plan(), verdict()])
        self.assertEqual(f.calls, ["plan", "plan", "review"])
        self.assertEqual((result["phase"], result["tasks"][0]["verification"]["round"]), ("complete", 1))
        requests = sorted((f.p.local / "runs").glob("*/plan-*/request.json"), key=lambda p: p.stat().st_mtime)
        context = json.loads(requests[1].read_text())["context"]
        self.assertEqual([item["step"] for item in context["invalid"]], [1])
        self.assertIn("rejected its input", context["missing"])

    def test_repeated_rejections_reach_a_reviewer(self):
        f = self.f
        script = f.root / "run.py"
        script.write_text(script.read_text().replace(
            "    assert spec['id']=='demo'", "    if spec['test'].startswith('broken'): sys.exit(65)\n    assert spec['id']=='demo'"))
        f.p.checks["experiment"]["invalid_exit"] = 65
        result = f.simulate([plan(test=f"broken {i}") for i in range(4)] + [verdict("blocked")])
        self.assertEqual(f.calls, ["plan"] * 4 + ["review"])
        self.assertEqual(result["tasks"][0]["status"], "evidence")
        profile = f.base / "profile.toml"
        profile.write_text(profile.read_text().replace('pass="PASS"', 'pass="PASS"\ninvalid_exit=77\nunavailable_exit=77'))
        with self.assertRaisesRegex(ValueError, "invalid_exit"):
            Project(f.root)

    def test_stall_budget_stops_model_work_and_keeps_the_case(self):
        f = self.f
        f.p.config["budget"] = {"stall_tokens": 20}
        result = f.simulate([plan(), verdict("revise")])
        self.assertEqual(f.calls, ["plan", "review"])
        self.assertEqual(result["phase"], "blocked")
        self.assertIn("Stalled", result["events"][0]["note"])
        self.assertEqual(result["tasks"][0]["status"], "pending")
        self.assertEqual(result["tokens_since_progress"], 22)
        result = f.simulate([plan(test="better"), verdict()], "resume")
        self.assertEqual(result["phase"], "complete")
        self.assertEqual(result["tokens_since_progress"], 0)

    def test_supervisor_restart_keeps_the_stall_count(self):
        f = self.f
        f.p.config["budget"] = {"stall_tokens": 20}
        f.simulate([plan(), verdict("revise")])
        result = f.simulate([], "recover")
        self.assertIn("Stalled", result["events"][0]["note"])
        self.assertEqual(f.calls, ["plan", "review"])

    def test_run_budget_and_invalid_budget(self):
        f = self.f
        f.p.config["budget"] = {"tokens": 10, "stall_tokens": 0}
        result = f.simulate([plan()])
        self.assertIn("Token budget reached", result["events"][0]["note"])
        profile = f.base / "profile.toml"
        profile.write_text(profile.read_text().replace("[verification]", "[budget]\ntokens=-1\n[verification]"))
        with self.assertRaisesRegex(ValueError, "budget"):
            Project(f.root)

    def test_superseded_early_edit_allows_another_early_build(self):
        f = self.f
        f.enable_builds()
        f.build("1")
        f.build("1", "resume")
        self.assertEqual(f.calls, ["builder"])
        (f.root / "count").write_text("0")
        f.build("1", "resume")
        self.assertEqual(f.calls, ["builder", "builder"])
        self.assertEqual((f.root / "count").read_text(), "1")

    def test_writable_case_without_gate_builds_ahead_of_prerequisites(self):
        f = self.f
        f.enable_builds()
        (f.root / "count").write_text("1")
        (f.root / "plain.txt").write_text("0")
        f.p.checks["plain"] = {"argv": [sys.executable, "-c",
            "from pathlib import Path; assert Path('plain.txt').read_text() == '1'; print('PLAIN OK')"],
            "pass": "PLAIN OK"}
        extra = dict(id="plain", milestone="one", goal="plain", accept="plain", files=["plain.txt"],
                     checks=["plain"], needs=["prior"])
        f.p.items["plain"] = extra
        f.p.tasks.append(extra)
        with f.db:
            f.db.execute("INSERT INTO jobs(id,status) VALUES ('plain','pending')")
        seen = []

        async def builder(p, task, failures, last, folder, report):
            seen.append((task["id"], last))
            if task["id"] == "demo":
                return dict(outcome="blocked", summary="Nothing to change", edits=[])
            name = task["files"][0]
            return dict(outcome="proposed", summary="Increment", edits=[dict(path=name, old="0", new="1")])
        asyncio.run(asyncio.wait_for(execute(f.p, f.db, "start", test_port.approving(builder), build_check="smoke"), 10))
        result = {task["id"]: task for task in snapshot(f.p, f.db)["tasks"]}
        self.assertEqual((f.root / "plain.txt").read_text(), "1")
        self.assertTrue(result["plain"]["implementation"]["applied"])
        self.assertEqual(result["plain"]["status"], "pending")
        self.assertIn("plain exit", dict(seen)["plain"])

    def test_old_wake_up_pin_upgrades_without_a_new_plan(self):
        f = self.f
        f.task["comparison"]["kind"] = "native"
        f.task["capture_sources"] = ["load"]
        f.load()
        capture = f.p.local / "references/load/one"
        capture.mkdir(parents=True)
        (capture / "hashes.json").write_text("{}")
        (capture / "1.raw").write_text("first")
        s = Scheduler(f.p, f.db)
        s.record("demo", "evidence", "Missing load capture")
        rows = {"demo": {"status": "evidence"}}
        pin = f"wait:{f.p.version}:demo"
        with f.db:
            put(f.db, pin, waiting_inputs(s, "demo", set(), legacy=True))
        self.assertFalse(reconsider(s, rows, set()))
        self.assertTrue(meta(f.db, pin).startswith("2:"))
        # A raw file restored under an unchanged manifest is new evidence too.
        (capture / "1.raw").write_text("second, longer")
        self.assertTrue(reconsider(s, rows, set()))


PROBER = """
import hashlib, json, os, sys
from pathlib import Path
spec = json.loads(Path(os.environ["CODEX_PORT_SPEC"]).read_text())
assert Path(".port/local/check.json").exists(), "probes share the reference lane"
assert "CODEX_PORT_WORKER" not in os.environ
if spec["script"] == "bad":
    sys.exit("Syntax error")
if spec["script"] == "absent":
    print("reference volume is not mounted")
    sys.exit(77)
key = hashlib.sha256((spec["input"] + spec["script"]).encode()).hexdigest()
folder = Path(".port/local/references") / spec["capture"] / key
folder.mkdir(parents=True, exist_ok=True)
(folder / "1.raw").write_text(Path(spec["input"]).read_text())
(folder / "hashes.json").write_text("{}")
print("CAPTURED")
"""


def probing(script="print", **extra):
    return dict(summary="Needs a native observation", blocker="", gaps=[], steps=[],
                probes=[dict(goal="Loaded state", fields=["value"], input="count", script=script)], **extra)


class CaptureTests(Base):
    def setUp(self):
        f = self.f = self.fixture(test_verification.VerificationTests)
        (f.root / "probe.py").write_text(PROBER)
        f.p.checks["probe"] = {"argv": [sys.executable, "probe.py"], "pass": "CAPTURED", "unavailable_exit": 77}
        f.p.config["verification"]["prober"] = "probe"

    def requests(self):
        paths = sorted((self.f.p.local / "runs").glob("*/plan-*/request.json"), key=lambda p: p.stat().st_mtime)
        return [json.loads(path.read_text())["context"] for path in paths]

    def test_planner_requests_a_probe_and_the_next_plan_gets_the_capture(self):
        f = self.f
        result = f.simulate([probing(), dict(plan(), gaps=[], probes=[]), verdict()])
        self.assertEqual(f.calls, ["plan", "plan", "review"])
        self.assertEqual(result["phase"], "complete")
        saved = result["tasks"][0]["verification"]
        self.assertEqual((saved["probed"], saved["round"], len(saved["captures"])), (1, 1, 1))
        self.assertTrue(saved["captures"][0].startswith("probe.demo/"))
        first, second = self.requests()
        self.assertEqual((first["prober"], first["capture"], first["probes_left"]), ("probe", "probe.demo", 16))
        self.assertEqual((second["captures"], second["saved_pairs"], second["probes_left"]),
                         (saved["captures"], saved["captures"], 15))
        spec = json.loads(next((f.p.local / "runs").rglob("probe.json")).read_text())
        self.assertEqual((spec["id"], spec["capture"], spec["input"]), ("demo", "probe.demo", "count"))

    def test_probes_with_the_parallel_prefix_overlap_and_leave_edits_alone(self):
        f = self.f
        (f.root / "probe.py").write_text("""
import json, os, sys, time
from pathlib import Path
local, name = Path(".port/local"), os.environ["CODEX_PORT_LEASE"]
assert json.loads((local / name).read_text())["check"] == "probe"
spec = json.loads(Path(os.environ["CODEX_PORT_SPEC"]).read_text())
mark = local / ("seen-" + spec["goal"])
mark.write_text(name)
if spec["script"].startswith("# clicks"):
    end = time.time() + 10
    while len(list(local.glob("seen-*"))) < 2:
        if time.time() > end:
            sys.exit("ran alone")
        time.sleep(0.01)
print("CAPTURED")
""")
        f.p.config["verification"]["parallel_probes"] = {"prefixes": ["# clicks "], "lanes": 2}
        s = Scheduler(f.p, f.db)

        async def probe(goal, script):
            case = f.p.local / "runs" / goal
            case.mkdir(parents=True)
            (case / "probe.json").write_text(json.dumps(dict(goal=goal, script=script)))
            await s.probe(case, script)

        async def both():
            await asyncio.gather(probe("a", "# clicks 1"), probe("b", "# clicks 2"))
            await probe("c", "break")

        asyncio.run(both())
        used = [(f.p.local / f"seen-{goal}").read_text() for goal in "abc"]
        self.assertEqual((sorted(used[:2]), used[2]), (["probe-1.json", "probe-2.json"], "check.json"))
        self.assertEqual(leases(f.p), ["check.json", "offline-check.json"])
        # A launch that died leaves its lease. Recovery has to see it.
        (f.p.local / "probe-2.json").write_text('{"check": "probe"}')
        self.assertEqual(leases(f.p)[-1], "probe-2.json")

    def test_a_probe_may_read_a_saved_capture_but_nothing_else_under_local(self):
        f = self.f
        folder = f.p.local / "references/load/one"
        folder.mkdir(parents=True)
        (folder / "save.zoo").write_bytes(b"fixture")
        (folder / "link").symlink_to(f.p.local / "state.sqlite")

        def request(name):
            wanted = probing()
            wanted["probes"][0]["input"] = name
            return validate_plan(f.p, f.p.items["demo"], wanted)
        request(".port/local/references/load/one/save.zoo")
        for name in (".port/local/state.sqlite", ".port/local/references/load/one/link",
                     ".port/local/references/../state.sqlite", ".port/profile.toml"):
            with self.assertRaises(ValueError):
                request(name)

    def test_a_missing_recording_named_by_the_reviewer_goes_to_the_planner(self):
        f = self.f
        def stop(kind):
            return dict(verdict="blocked", summary="Backdrops lack a recording", coverage=[],
                        gaps=[dict(kind=kind, fields=["value"], detail="Record the backdrop sale")])
        result = f.simulate([dict(plan(), gaps=[], probes=[]), stop("capture"), probing(),
                             dict(plan(test="better"), gaps=[], probes=[]), stop("capture"),
                             dict(plan(test="better"), gaps=[], probes=[])])
        self.assertEqual(f.calls, ["plan", "review", "plan", "plan", "review", "plan"])
        self.assertIn("Record the backdrop sale", self.requests()[1]["missing"])
        # A planner that has nothing to add ends it.
        self.assertEqual(result["tasks"][0]["status"], "evidence")
        self.assertIn("Record the backdrop sale", result["tasks"][0]["gaps"][0]["detail"])

    def test_a_reviewer_gap_no_probe_can_fill_still_parks(self):
        f = self.f
        result = f.simulate([dict(plan(), gaps=[], probes=[]), dict(
            verdict="blocked", summary="Needs a signature", coverage=[],
            gaps=[dict(kind="permission", fields=["value"], detail="Owner must sign")])])
        self.assertEqual((f.calls, result["tasks"][0]["status"]), (["plan", "review"], "evidence"))

    def test_a_chosen_check_without_a_result_goes_back_to_the_planner(self):
        f = self.f
        f.p.checks["original"] = {"argv": [sys.executable, "-c", "import sys; print('runs differ'); sys.exit(77)"],
                                  "pass": "PAIRED", "unavailable_exit": 77}
        f.p.items["demo"]["references"] = ["original"]
        chosen = plan()
        chosen["steps"][0]["checks"] = ["original"]
        result = f.simulate([dict(chosen, gaps=[], probes=[]), dict(plan(), gaps=[], probes=[]), verdict()])
        self.assertEqual((result["phase"], f.calls), ("complete", ["plan", "plan", "review"]))
        self.assertIn("Step 1 chose original, which has no usable result", self.requests()[1]["missing"])

    def test_a_requested_probe_runs_outside_the_check_batch(self):
        f, seen = self.f, []
        real = Scheduler.probe

        async def probe(s, case, script):
            seen.append(s.readers.batches)
            return await real(s, case, script)

        with patch.object(Scheduler, "probe", probe):
            result = f.simulate([probing(), dict(plan(), gaps=[], probes=[]), verdict()])
        self.assertEqual((result["phase"], seen), ("complete", [0]))

    def test_failed_probe_gets_a_correction_and_an_unavailable_reference_parks(self):
        f = self.f
        result = f.simulate([probing("bad"), probing("absent")])
        self.assertEqual(f.calls, ["plan", "plan"])
        self.assertIn("Syntax error", self.requests()[1]["missing"])
        task = result["tasks"][0]
        self.assertEqual((task["status"], task["gaps"][0]["kind"]), ("evidence", "environment"))
        self.assertEqual((task["verification"]["probed"], task["verification"]["captures"]), (2, []))

    def test_an_interrupted_probe_runs_again_and_counts_twice(self):
        f = self.f
        first = probing()["probes"][0]
        s, ran = Scheduler(f.p, f.db), []

        def data():
            return state(f.p, f.db, "demo")

        async def probe(case, script):
            ran.append(script)
            if ran == ["one"]:
                folder = f.p.local / "references/probe.demo" / ("a" * 64)
                folder.mkdir(parents=True)
                (folder / "hashes.json").write_text("{}")
            elif len(ran) == 2:
                raise asyncio.CancelledError

        save(f.p, f.db, "demo", dict(plan=dict(plan(), probes=[]), round=2,
                                     probes=[dict(first, script="one"), dict(first, script="two")]))
        with patch.object(s, "probe", probe):
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(capture(s, f.task, f.p.local / "runs/a", data()))
            self.assertEqual([p["script"] for p in data()["probes"]], ["two"])
            asyncio.run(capture(s, f.task, f.p.local / "runs/b", data()))
        self.assertEqual(ran, ["one", "two", "two"])
        saved = data()
        self.assertEqual((saved["probed"], saved["round"], "probes" in saved), (3, 1, False))
        self.assertEqual(saved["fresh_captures"], ["probe.demo/" + "a" * 64])

    def test_probes_are_ignored_without_a_prober_and_bounded_with_one(self):
        f = self.f
        many = probing()["probes"] * 5
        with self.assertRaisesRegex(ValueError, "at most 4 probes"):
            validate_plan(f.p, f.task, dict(plan(), probes=many))
        with self.assertRaisesRegex(ValueError, "Missing probe input"):
            validate_plan(f.p, f.task, dict(plan(), probes=[dict(many[0], input="absent.zoo")]))
        with self.assertRaisesRegex(ValueError, "reserved path"):
            validate_plan(f.p, f.task, dict(plan(), probes=[dict(many[0], input=".port/profile.toml")]))
        del f.p.config["verification"]["prober"]
        result = f.simulate([dict(plan(), gaps=[], probes=many), verdict()])
        self.assertEqual(result["phase"], "complete")
        self.assertEqual(result["tasks"][0]["verification"]["probed"], 0)
        self.assertFalse(list((f.p.local / "runs").rglob("probe.json")))

    def test_capture_runs_before_the_prerequisite_finishes(self):
        f = self.f
        f.p.config["verification"]["lookahead"] = 1
        f.p.items["demo"]["missing_marker"] = "missing"
        (f.root / "prior.txt").write_text("0")
        f.p.checks["prior"] = {"argv": [sys.executable, "-c",
            "from pathlib import Path; assert Path('prior.txt').read_text() == '1'; print('PRIOR OK')"],
            "pass": "PRIOR OK"}
        prior = dict(id="prior", milestone="one", goal="prior", accept="prior", files=["prior.txt"],
                     checks=["prior"], needs=[])
        f.p.items["prior"] = prior
        f.p.tasks.insert(0, prior)
        f.p.items["demo"]["needs"] = ["prior"]
        with f.db:
            f.db.execute("INSERT INTO jobs(id,status) VALUES ('prior','pending')")
        answers = [probing(), dict(plan(), gaps=[], probes=[]), verdict()]

        async def worker(p, task, failures, last, folder, report):
            if "assignment" in task:
                return answers.pop(0)
            await asyncio.sleep(1.5)  # The prerequisite's repair is still running.
            return dict(outcome="proposed", summary="Set", edits=[dict(path="prior.txt", old="0", new="1")])
        asyncio.run(asyncio.wait_for(execute(f.p, f.db, "start", test_port.approving(worker)), 20))
        self.assertEqual(snapshot(f.p, f.db)["phase"], "complete")
        seq = dict(f.db.execute("SELECT task || ':' || status, MIN(seq) FROM events GROUP BY 1"))
        captured = f.db.execute("SELECT MIN(seq) FROM events WHERE note LIKE 'Capture 1/1%'").fetchone()[0]
        self.assertLess(captured, seq["prior:verified"])


class SelectionTests(Base):
    def test_only_the_selected_cases_run(self):
        f = self.fixture(test_port.TestProject)
        (f.root / "counter.txt").write_text("1")
        f.p.tasks[1]["needs"] = []
        with self.assertRaisesRegex(ValueError, "Unknown case"):
            Scheduler(f.p, f.db, only=["nope"])
        asyncio.run(asyncio.wait_for(execute(f.p, f.db, "start", only=["b"]), 10))
        result = snapshot(f.p, f.db)
        self.assertEqual([task["status"] for task in result["tasks"]], ["pending", "verified"])
        self.assertIn("Selection b stopped", result["events"][0]["note"])
        asyncio.run(asyncio.wait_for(execute(f.p, f.db, "resume"), 10))
        self.assertEqual(snapshot(f.p, f.db)["phase"], "complete")


class OwnershipTests(Base):
    def setUp(self):
        f = self.f = self.fixture(test_port.TestProject)
        (f.root / "a.txt").write_text("a")
        f.p.checks["owner"] = dict(argv=[sys.executable, "-c",
            "from pathlib import Path; assert Path('counter.txt').read_text() in '01'; print('OWNER OK')"],
            **{"pass": "OWNER OK"})
        f.p.tasks[0]["files"] = ["a.txt"]
        f.p.tasks[1].update(needs=[], checks=["owner"])
        self.briefs = []

    def run_with(self, answers):
        async def worker(p, task, failures, last, folder, report):
            self.briefs.append(task)
            return answers.pop(0)
        asyncio.run(asyncio.wait_for(execute(self.f.p, self.f.db, "start", test_port.approving(worker)), 15))
        return {task["id"]: task for task in snapshot(self.f.p, self.f.db)["tasks"]}

    def test_repair_borrows_the_owners_file_once_and_rechecks_the_owner(self):
        f = self.f
        handoff = dict(outcome="blocked", summary="The counter lives elsewhere", edits=[],
                       handoff=["counter.txt"])
        fix = dict(outcome="proposed", summary="Increment", handoff=[],
                   edits=[dict(path="counter.txt", old="0", new="1")])
        result = self.run_with([handoff, fix])
        self.assertEqual(snapshot(f.p, f.db)["phase"], "complete")
        self.assertEqual((f.root / "counter.txt").read_text(), "1")
        self.assertEqual(self.briefs[1]["borrowed"], ["counter.txt"])
        self.assertEqual(self.briefs[1]["files"], ["a.txt", "counter.txt"])
        self.assertEqual(result["a"]["status"], "verified")
        owner_checks = list((f.p.local / "runs").glob("*/checks/owners/*.log"))
        self.assertEqual(len(owner_checks), 1)

    def test_lent_edit_that_breaks_its_owner_is_rolled_back(self):
        f = self.f
        f.p.checks["owner"]["argv"][2] = f.p.checks["owner"]["argv"][2].replace("in '01'", "== '0'")
        with f.db:
            f.db.execute("UPDATE jobs SET failures=2 WHERE id='a'")
        handoff = dict(outcome="blocked", summary="Elsewhere", edits=[], handoff=["counter.txt"])
        fix = dict(outcome="proposed", summary="Increment", handoff=[],
                   edits=[dict(path="counter.txt", old="0", new="1")])
        result = self.run_with([handoff, fix])
        self.assertEqual((f.root / "counter.txt").read_text(), "0")
        self.assertEqual((result["a"]["status"], result["b"]["status"]), ("blocked", "verified"))
        self.assertIn("breaks b", result["a"]["note"])

    def test_never_lends_a_judge_or_unowned_file(self):
        f = self.f
        s = Scheduler(f.p, f.db)
        for name in ("test.py", "missing.rs", "a.txt"):
            with self.assertRaisesRegex(ValueError, "Cannot lend"):
                s.lend(f.p.items["a"], [name])
        refused = dict(outcome="blocked", summary="Needs the check", edits=[], handoff=["test.py"])
        result = self.run_with([refused])
        self.assertEqual(result["a"]["status"], "blocked")
        self.assertEqual(result["a"]["gaps"][0]["kind"], "ownership")

    def judge_only(self):
        f = self.f
        f.p.config["verification"] = {"lookahead": 0}
        f.p.tasks[0]["files"] = []
        self.roles = []

        async def worker(p, task, failures, last, folder, report):
            self.roles.append(task.get("assignment", "implementation"))
            self.briefs.append(task)
            return self.answers.pop(0)
        asyncio.run(asyncio.wait_for(execute(f.p, f.db, "start", test_port.approving(worker)), 15))
        return {task["id"]: task for task in snapshot(f.p, f.db)["tasks"]}

    def test_case_without_files_locates_the_source_and_repairs_it(self):
        f = self.f
        self.answers = [dict(summary="The counter lives in b", actions=["Set the counter to one"],
                             handoff=["counter.txt"]),
                        dict(outcome="proposed", summary="Increment", handoff=[],
                             edits=[dict(path="counter.txt", old="0", new="1")])]
        result = self.judge_only()
        self.assertEqual(self.roles, ["triage", "implementation"])
        self.assertIn("no editable files", self.briefs[0]["context"]["locate"])
        self.assertEqual((self.briefs[1]["files"], self.briefs[1]["borrowed"]), (["counter.txt"], ["counter.txt"]))
        self.assertEqual((f.root / "counter.txt").read_text(), "1")
        self.assertEqual((result["a"]["status"], result["b"]["status"]), ("verified", "verified"))
        self.assertTrue(list((f.p.local / "runs").glob("*/checks/owners/*.log")))

    def test_case_without_files_parks_when_no_source_is_located(self):
        self.answers = [dict(summary="Cannot tell which source is wrong", actions=["Look again"], handoff=[])]
        result = self.judge_only()
        self.assertEqual(self.roles, ["triage"])
        self.assertEqual((result["a"]["status"], result["a"]["gaps"][0]["kind"]), ("evidence", "ownership"))
        self.assertEqual((self.f.root / "counter.txt").read_text(), "0")

    def test_most_blocking_ready_case_starts_first(self):
        f = self.f
        (f.root / "counter.txt").write_text("1")
        f.p.checks["owner"]["argv"][2] = "print('OWNER OK')"
        last = dict(test_port.case("c", "c.txt", needs=["b"]), checks=["owner"])
        f.p.items["c"] = last
        f.p.tasks.append(last)
        with f.db:
            f.db.execute("INSERT INTO jobs(id,status) VALUES ('c','pending')")
        self.assertEqual(downstream(f.p), dict(a=0, b=1, c=0))
        self.run_with([])
        first = f.db.execute("SELECT task FROM events WHERE status='checking' AND task!='' "
                             "ORDER BY seq LIMIT 1").fetchone()[0]
        self.assertEqual(first, "b")


class CheckTests(Base):
    def setUp(self):
        self.f = self.fixture(test_port.TestProject)

    def run_check(self, code, **spec):
        f = self.f
        f.p.checks["probe"] = dict(argv=[sys.executable, "-c", code], **{"pass": "PASS"}, **spec)
        folder = f.p.local / "runs" / str(len(list(f.p.local.glob("runs/*"))))
        folder.mkdir(parents=True)
        return asyncio.run(check(f.p, "probe", folder))

    def test_exact_marker_rejects_a_diagnostic_that_contains_it(self):
        self.run_check("print('EXPECTED PASS absent')")
        self.f.p.config["exact_markers"] = True
        with self.assertRaisesRegex(ValueError, "expected 'PASS'"):
            self.run_check("print('EXPECTED PASS absent')")
        self.run_check("print('  PASS  ')")

    def test_check_can_classify_its_missing_input(self):
        code = """import sys
print('PORT_GAP {"kind": "runner", "detail": "No desktop session", "fields": ["zoom"]}')
print('PORT_GAP {"kind": "made up", "detail": "ignored"}')
print('PORT_GAP not json')
sys.exit(77)"""
        with self.assertRaises(EvidenceUnavailable) as caught:
            self.run_check(code, unavailable_exit=77)
        self.assertEqual(caught.exception.gaps, [dict(kind="runner", fields=["zoom"], detail="No desktop session")])

    def test_waiting_writer_goes_before_new_batches(self):
        order = []

        async def run():
            gate = Gate(1)

            async def batch(name):
                async with gate:
                    order.append(name)
                    await asyncio.sleep(0.01)

            async def writer():
                async with gate.exclusive():
                    order.append("write")

            first = asyncio.create_task(batch("first"))
            await asyncio.sleep(0)
            write = asyncio.create_task(writer())
            await asyncio.sleep(0)
            late = [asyncio.create_task(batch(f"late{i}")) for i in range(3)]
            await asyncio.sleep(0)
            self.assertEqual(gate.occupied, 5)
            await asyncio.gather(first, write, *late)
            self.assertEqual((gate.occupied, gate.batches, gate.writers), (0, 0, 0))
        asyncio.run(run())
        self.assertEqual(order[:2], ["first", "write"])

    def test_queued_checks_do_not_use_worker_slots(self):
        f = self.f
        s = Scheduler(f.p, f.db)
        s.active = dict.fromkeys("abcd")
        self.assertFalse(s.room())
        s.readers.occupied = 3
        self.assertTrue(s.room())
        s.active = dict.fromkeys(range(8))
        self.assertFalse(s.room())


class PatternTests(Base):
    def setUp(self):
        f = self.f = self.fixture(test_freshness.FreshnessTests)
        (f.root / "src/deep").mkdir(parents=True)
        (f.root / "src/a.rs").write_text("a")
        (f.root / "src/deep/b.rs").write_text("b")
        (f.root / "src/.hidden.rs").write_text("no")
        f.profile = f.profile.replace('inputs=["data.bin"]', 'inputs=["data.bin", "src/**/*.rs"]')
        forget()
        f.initialize()
        with f.db:
            for key in "abcd":
                event(f.db, key, "verified", "verified")
                accept(f.p, f.db, key)

    def test_pattern_inputs_track_existing_and_new_sources(self):
        f = self.f
        found = sources(f.p, f.p.items["a"])
        self.assertEqual({name for name in found if name.startswith("src/")}, {"src/a.rs", "src/deep/b.rs"})
        self.assertEqual(refresh(f.p, f.db), set())
        (f.root / "src/new.rs").write_text("new")
        forget()
        with f.db:
            self.assertEqual(refresh(f.p, f.db, changed={"src/new.rs": "hash"}), {"a", "b", "c"})
        self.assertEqual(f.statuses()["d"], "verified")

    def test_unsafe_patterns_are_rejected(self):
        f = self.f
        for bad in ("../*.rs", "**/*.rs", "/abs/*.rs", "src/.git/*"):
            f.profile = f.profile.replace('"src/**/*.rs"', json.dumps(bad))
            with self.assertRaisesRegex(ValueError, "Unsafe input pattern"):
                f.initialize()
            f.profile = f.profile.replace(json.dumps(bad), '"src/**/*.rs"')


if __name__ == "__main__":
    unittest.main()
