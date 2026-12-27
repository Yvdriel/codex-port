"""Offline scheduler tests. Never call Codex, a game or an external reference."""
import asyncio
import json
from pathlib import Path
import sys
import tempfile
import unittest

from portkit.project import Project, snapshot
from portkit.scheduler import execute
from portkit.verification import state, validate_plan


def plan(checks=(), test="one", fields=("value",), blocker=""):
    return dict(summary="Read current counter", blocker=blocker, steps=[
        dict(goal="Counter advances", fields=list(fields), checks=list(checks), test=test)])


def verdict(value="accept", check="experiment", measurement="PORT_MEASUREMENT"):
    return dict(verdict=value, summary="Independent measurement", coverage=[
        dict(field="value", step=1, check=check, measurement=measurement,
             evidence="The counter assertion measured one in the saved fixture")])


class VerificationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.base = self.root / ".port"
        self.base.mkdir()
        (self.root / "count").write_text("1")
        (self.root / "run.py").write_text("""
import json, os, sys
from pathlib import Path
key = os.environ["CODEX_PORT_CHECK"]
if key == 'proof':
    if Path('manual').exists():
        print('SIGNED')
        sys.exit(0)
    print("missing")
    sys.exit(77)
if key == 'original':
    assert 'CODEX_PORT_SPEC' not in os.environ
    print('test measured_counter ... ok')
    print('PAIRED')
else:
    spec = json.loads(Path(os.environ["CODEX_PORT_SPEC"]).read_text())
    assert spec['id']=='demo' and spec['test'] in ['one','better']
    path=Path('runs')
    path.write_text((path.read_text() if path.exists() else '')+'x')
    if Path("count").read_text()=='1' and not (Path("late").exists() and len(path.read_text())>=3):
        print('PORT_MEASUREMENT {"value":1}')
        print('PASS')
    else:
        sys.exit('counter failed')
""")
        (self.base / "profile.toml").write_text(f"""
schema=1
game="Trial"
goal="Count"
[verification]
runner="experiment"
references=["original"]
[checks.experiment]
argv=[{json.dumps(sys.executable)},"run.py"]
pass="PASS"
[checks.original]
argv=[{json.dumps(sys.executable)},"run.py"]
pass="PAIRED"
[checks.proof]
argv=[{json.dumps(sys.executable)},"run.py"]
pass="SIGNED"
unavailable_exit=77
""")
        self.task = dict(id="demo", goal="Count", milestone="one", accept="Counter reaches one",
                         needs=[], files=["count"], checks=["proof"], evidence_gate="proof",
                         comparison=dict(fields=["value"], kind="interaction"))
        self.calls = []
        self.load()

    def load(self):
        (self.base / "roadmap.json").write_text(json.dumps([self.task]))
        self.p = Project(self.root)
        self.p.initialize()
        self.db = self.p.connect()
        self.addCleanup(self.db.close)

    def simulate(self, answers, mode="start"):
        calls = self.calls

        async def worker(p, task, failures, last, folder, report):
            role = task.get("assignment", "implementation")
            calls.append(role)
            report(tokens=11, model="stand-in")
            if role != "implementation":
                self.assertEqual(task["files"], [])
            if not answers:
                raise PermissionError("Unexpected call")
            return answers.pop(0)
        asyncio.run(asyncio.wait_for(execute(self.p, self.db, mode, worker), 20))
        self.assertFalse(answers)
        return snapshot(self.p, self.db)

    def enable_builds(self, *, blocked=True):
        self.p.config["verification"]["controls"] = ["smoke"]
        self.p.checks["smoke"] = {"argv": [sys.executable, "-c",
            "from pathlib import Path; assert Path('count').read_text() == '1'; print('OK')"],
            "pass": "OK"}
        self.p.items["demo"]["missing_marker"] = "missing"
        if blocked:
            self.p.checks["capture"] = dict(argv=[sys.executable, "-c", "import sys;sys.exit(77)"],
                                            unavailable_exit=77, **{"pass": "TRACE"})
            prior = dict(id="prior", milestone="one", goal="prior", accept="prior", files=[],
                         checks=["capture"], needs=[])
            self.p.items["prior"] = prior
            self.p.tasks.insert(0, prior)
            self.p.items["demo"]["needs"] = ["prior"]
            with self.db:
                self.db.execute("INSERT INTO jobs(id,status) VALUES ('prior','pending')")
        (self.root / "count").write_text("0")

    def build(self, value, mode="start"):
        async def change(p, task, failures, last, folder, report):
            if task.get("build_ahead"):
                self.calls.append("builder")
                report(model="trial", tokens=3)
                return dict(outcome="proposed", summary="Increment",
                            edits=[dict(path="count", old="0", new=value)])
            self.calls.append(task["assignment"])
            return plan() if task["assignment"] == "plan" else verdict()
        asyncio.run(asyncio.wait_for(execute(self.p, self.db, mode, change, build_check="smoke"), 10))
        return snapshot(self.p, self.db)

    def test_build_ahead_does_not_skip_prerequisites_or_repeat(self):
        self.enable_builds()
        result = self.build("1")
        prior, demo = result["tasks"]
        self.assertEqual((prior["status"], demo["status"]), ("evidence", "pending"))
        self.assertEqual(result["phase"], "blocked")
        self.assertTrue(demo["implementation"]["applied"])
        self.assertEqual(demo["tokens"], 3)
        self.assertEqual((self.root / "count").read_text(), "1")
        self.build("1", "resume")
        self.assertEqual(self.calls, ["builder"])

    def test_build_ahead_keeps_full_approval_and_integrated_checks(self):
        self.enable_builds(blocked=False)
        result = self.build("1")
        self.assertEqual(result["phase"], "complete")
        self.assertEqual(self.calls, ["builder", "plan", "review"])
        self.assertTrue(result["tasks"][0]["verification"]["approved"])
        self.assertGreaterEqual(len((self.root / "runs").read_text()), 3)

    def test_failed_build_restores_before_image(self):
        self.enable_builds()
        result = self.build("bad")
        self.assertFalse(result["tasks"][1]["implementation"]["applied"])
        self.assertIn("smoke exit", result["tasks"][1]["implementation"]["summary"])
        self.assertEqual((self.root / "count").read_text(), "0")
        self.assertFalse((self.p.local / "integration.json").exists())

    def test_interrupted_trial_restores_only_owned_changes(self):
        from portkit.integration import apply, hashes, reconcile
        folder = self.p.local / "runs" / "test"
        folder.mkdir(parents=True)
        scope = ["count", "new"]
        edits = [dict(path="count", old="1", new="2"), dict(path="new", old="", new="test")]
        apply(self.p, dict(files=scope), hashes(self.p, scope),
              dict(outcome="proposed", edits=edits), folder)
        (self.root / "new").write_text("someone else")
        with self.assertRaisesRegex(ValueError, "Concurrent edit"):
            reconcile(self.p)
        self.assertEqual((self.root / "new").read_text(), "someone else")
        (self.root / "new").write_text("test")
        reconcile(self.p)
        self.assertFalse((self.root / "new").exists())
        self.assertEqual((self.root / "count").read_text(), "1")

    def test_reject_reference_as_build_control(self):
        with self.assertRaisesRegex(ValueError, "offline control"):
            asyncio.run(execute(self.p, self.db, "start", build_check="original"))

    def test_build_ahead_skips_existing_proof(self):
        self.enable_builds(blocked=False)
        (self.root / "manual").touch()
        self.assertEqual(self.build("1")["phase"], "complete")
        self.assertEqual(self.calls, [])

    def test_build_ahead_skips_stale_proof(self):
        self.enable_builds()
        self.p.items["demo"]["missing_marker"] = "different"
        self.build("1")
        self.assertEqual(self.calls, [])
        self.assertEqual((self.root / "count").read_text(), "0")

    def test_read_only_stdio_roles(self):
        from functools import partial
        from portkit.worker import run_worker
        cmd = [sys.executable, str(Path(__file__).with_name("fake.py"))]
        asyncio.run(execute(self.p, self.db, "start", partial(run_worker, command=cmd)))
        result = snapshot(self.p, self.db)
        self.assertEqual(result["phase"], "complete")
        self.assertEqual(result["tasks"][0]["status"], "verified")
        self.assertEqual(result["tasks"][0]["tokens"], 84)
        self.assertTrue(list((self.p.local / "runs").glob("*/demo/receipt.json")))

    def test_detached_launch_preserves_completed_case(self):
        import os
        import subprocess
        import time

        profile = self.base / "profile.toml"
        profile.write_text(profile.read_text().replace("[verification]", '[verification]\ncontrols=["smoke"]')
                           + '\n[checks.smoke]\nargv=[' + json.dumps(sys.executable)
                           + ',"-c","print(1)"]\npass="1"\n')
        self.task.update(missing_marker="missing", files=["counter.txt"])
        (self.root / "counter.txt").write_text("0")
        self.load()
        fake = Path(__file__).with_name("fake.py").resolve()
        codex = self.root / "codex"
        codex.write_text(f'#!/bin/sh\nexec "{sys.executable}" -B "{fake}"\n')
        codex.chmod(0o700)
        launch = fake.parents[1] / "skills/port-start/run"
        env = {**os.environ, "PATH": f"{self.root}:{os.environ['PATH']}"}
        subprocess.run([launch, "start", "--background", "--build-ahead", "smoke"], cwd=self.root, env=env,
                       check=True, timeout=15, capture_output=True)
        for _ in range(120):
            result = snapshot(self.p, self.db)
            if result["phase"] in ("complete", "blocked") and not result["dashboard"]:
                break
            time.sleep(0.1)
        self.assertEqual(result["phase"], "complete")
        self.assertEqual(result["tasks"][0]["status"], "verified")
        self.assertEqual(result["tasks"][0]["model"], "fake")
        self.assertTrue(result["tasks"][0]["implementation"]["applied"])
        self.assertEqual((self.root / "counter.txt").read_text(), "1")
        self.assertTrue(result["tasks"][0]["verification"]["approved"])

    def test_nonmissing_gate_error_stays_blocked(self):
        self.task["missing_marker"] = "not in output"
        self.load()
        state = self.simulate([])
        self.assertEqual(state["tasks"][0]["status"], "evidence")
        self.assertEqual(self.calls, [])

    def test_empty_plan_with_missing_input_stops_after_one_call(self):
        empty = dict(summary="Need trace", steps=[], blocker="Missing input")
        result = self.simulate([empty])
        self.assertEqual(self.calls, ["plan"])
        self.assertEqual(result["tasks"][0]["status"], "evidence")

    def test_empty_plan_without_reason_gets_one_correction(self):
        empty = dict(summary="No test", steps=[], blocker="")
        self.simulate([empty, plan(), verdict()])
        self.assertEqual(self.calls, ["plan", "plan", "review"])

    def test_changed_evidence_revisits_real_gap_once_and_sends_path(self):
        first = plan(blocker="Missing original input")
        self.simulate([first])
        self.assertEqual((self.root / "runs").read_text(), "x")
        self.simulate([], "resume")
        signal = self.p.local / "recheck/demo"
        signal.parent.mkdir()
        signal.write_text("Partial fixture available")
        second = plan(test="better", blocker="Missing repeat")
        result = self.simulate([second], "resume")
        self.assertEqual(result["tasks"][0]["status"], "evidence")
        report = self.root / result["tasks"][0]["verification"]["report"]
        self.assertEqual(json.loads(report.with_name("request.json").read_text())
                         ["context"]["local_evidence"], ".port/local/recheck/demo")
        self.simulate([], "resume")
        self.assertEqual(self.calls, ["plan", "plan"])
        signal.write_text("Repeat available")
        result = self.simulate([plan(test="better"), verdict()], "resume")
        self.assertEqual(result["phase"], "complete")
        self.assertEqual(self.calls, ["plan", "plan", "plan", "review"])

    def test_partial_plan_still_exposes_measured_repair(self):
        (self.root / "count").write_text("0")
        fix = dict(outcome="proposed", summary="Increment", edits=[dict(path="count", old="0", new="1")])
        gap = plan(blocker="Missing additional fixture")
        result = self.simulate([gap, verdict("repair"), fix, gap])
        self.assertEqual(self.calls, ["plan", "review", "implementation", "plan"])
        self.assertEqual((self.root / "count").read_text(), "1")
        self.assertEqual(result["tasks"][0]["status"], "evidence")
        self.assertFalse(list(self.p.local.rglob("receipt.json")))
        self.simulate([], "resume")
        self.assertEqual(len(self.calls), 4)

    def test_a_repair_settles_what_was_only_asked_to_find_the_fault(self):
        (self.root / "count").write_text("0")
        fix = dict(outcome="proposed", summary="Increment", edits=[dict(path="count", old="0", new="1")])
        result = self.simulate([plan(blocker="Missing samples before the fault"), verdict("repair"), fix,
                                plan(), verdict()])
        self.assertEqual(self.calls, ["plan", "review", "implementation", "plan", "review"])
        self.assertEqual(result["phase"], "complete")

    def test_planner_timeout_never_assigns_implementation_triage(self):
        from portkit.scheduler import Scheduler
        s = Scheduler(self.p, self.db)
        for stage in ("planning", "reviewing"):
            with self.db:
                self.db.execute("UPDATE jobs SET status=?, failures=2 WHERE id='demo'", (stage,))
            s.fail("demo", TimeoutError())
            self.assertEqual(snapshot(self.p, self.db)["tasks"][0]["status"], "blocked")

    def test_no_automatic_release_signoff(self):
        self.task["external_evidence"] = "Needs external signoff"
        self.load()
        result = self.simulate([plan()])
        self.assertEqual(result["phase"], "blocked")
        self.assertIn("external signoff", result["tasks"][0]["note"])

    def test_prepares_successor_without_verifying_early(self):
        profile = self.base / "profile.toml"
        profile.write_text(profile.read_text().replace("[verification]", "[verification]\nlookahead=1")
                           + '\n[checks.prior]\nargv=[' + json.dumps(sys.executable)
                           + ',"-c","import sys;sys.exit(1)"]\npass="PRIOR"\n')
        predecessor = dict(id="prior", goal="prior", milestone="one", accept="prior",
                           needs=[], files=[], checks=["prior"])
        self.task["needs"] = ["prior"]
        (self.base / "roadmap.json").write_text(json.dumps([predecessor, self.task]))
        self.p = Project(self.root)
        self.p.initialize()
        result = self.simulate([plan()])
        self.assertEqual(result["phase"], "blocked")
        self.assertEqual(result["tasks"][1]["status"], "pending")
        self.assertFalse((self.root / "runs").exists())

    def test_new_pairs_reopen_missing_native_plan_once(self):
        from portkit.scheduler import Scheduler
        from portkit.progress import reconsider
        self.task["comparison"]["kind"] = "native"
        self.task["capture_sources"] = ["load"]
        self.load()
        scheduler = Scheduler(self.p, self.db)
        scheduler.record("demo", "evidence", "Missing load capture")
        rows = {"demo": {"status": "evidence"}}
        self.assertFalse(reconsider(scheduler, rows, set()))
        unrelated = self.p.local / "references/unrelated/new"
        unrelated.mkdir(parents=True)
        (unrelated / "hashes.json").write_text("{}")
        self.assertFalse(reconsider(scheduler, rows, set()))
        directory = self.p.local / "references/load/new"
        directory.mkdir(parents=True)
        (directory / "hashes.json").write_text("{}")
        self.assertTrue(reconsider(scheduler, rows, set()))
        rows["demo"]["status"] = "pending"
        self.assertFalse(reconsider(scheduler, rows, set()))
        self.assertEqual(snapshot(self.p, self.db)["tasks"][0]["status"], "pending")

    def test_existing_proof_skips_all_models(self):
        (self.root / "manual").touch()
        self.assertEqual(self.simulate([])["phase"], "complete")
        self.assertEqual(self.calls, [])

    def test_test_first_repair_review_and_final(self):
        (self.root / "count").write_text("0")
        fix = dict(outcome="proposed", summary="Increment", edits=[dict(path="count", old="0", new="1")])
        result = self.simulate([plan(), verdict("repair"), fix, verdict()])
        self.assertEqual(result["phase"], "complete")
        self.assertEqual(self.calls, ["plan", "review", "implementation", "review"])
        self.assertEqual(result["tasks"][0]["tokens"], 44)
        self.assertTrue(result["tasks"][0]["verification"]["approved"])
        self.assertGreaterEqual(len((self.root / "runs").read_text()), 4)
        self.assertTrue((self.root / state(self.p, self.db, "demo")["report"]).is_file())

    def test_partial_coverage_cannot_close_a_case(self):
        self.task["comparison"]["fields"].append("time")
        self.load()
        result = self.simulate([plan(), plan()])
        self.assertEqual(result["phase"], "blocked")
        self.assertIn("time", result["tasks"][0]["note"])
        self.assertEqual(self.calls, ["plan", "plan"])

    def test_native_requires_named_reference_and_approval(self):
        self.task.update(references=["original"], comparison=dict(kind="native", fields=["value"]))
        self.load()
        native = verdict(check="original", measurement="test measured_counter ... ok")
        result = self.simulate([plan(), plan(["original"]), native])
        self.assertEqual(self.calls, ["plan", "plan", "review"])
        self.assertEqual(result["phase"], "complete")

    def test_reject_untrusted_or_empty_steps(self):
        for proposal in (plan(["original"]), plan(["proof"]), plan(["experiment"]),
                         plan(["run shell"]), plan(test=""), plan(fields=["wrong"])):
            with self.assertRaises(ValueError):
                validate_plan(self.p, self.task, proposal)

    def test_measurement_that_never_repeats_goes_to_the_planner(self):
        script = self.root / "run.py"
        script.write_text(script.read_text().replace(
            """print('PORT_MEASUREMENT {"value":1}')""",
            """print('PORT_MEASUREMENT {"value":%d}' % (1 if spec['test'] == 'better' else len(path.read_text())))"""))
        result = self.simulate([plan(), verdict(), verdict(), plan(test="better"), verdict()])
        self.assertEqual(self.calls, ["plan", "review", "review", "plan", "review"])
        self.assertEqual(result["tasks"][0]["status"], "verified")
        self.assertTrue(self.db.execute("SELECT 1 FROM events WHERE status='planning' AND note LIKE "
                                        "'%differ between two runs of the same build: value.%'").fetchone())

    def test_measurements_must_match_each_native_field(self):
        from portkit.verification import bind_coverage
        task = self.p.items["demo"]
        task.update(comparison=dict(kind="native", fields=["value", "time"]))
        source = self.root / "sample.log"
        logs = [dict(step=1, check="original", log=source.name, fields=["value", "time"])]
        source.write_text("test one ... ok\ntest two ... ok\nPAIRED\n")
        rows = [dict(step=1, field="value", check="original", measurement="test one ... ok",
                     evidence="first fixture checks actual value"),
                dict(step=1, field="time", check="original", measurement="test two ... ok",
                     evidence="second fixture checks elapsed time")]
        with self.assertRaisesRegex(ValueError, "repeated measurement"):
            bind_coverage(self.p, task, rows, logs)
        rows[1]["measurement"] = "PAIRED"
        with self.assertRaisesRegex(ValueError, "marker"):
            bind_coverage(self.p, task, rows, logs)
        self.p.config["verification"]["paired_marker"] = "MATCHED"
        logs[0]["check"] = "experiment"
        for row in rows:
            row.update(check="experiment", measurement="PORT_OBSERVATIONS")
        source.write_text('PORT_OBSERVATIONS {"value":[0],"time":[12]}\nMATCHED\n')
        first = bind_coverage(self.p, task, rows, logs)
        source.write_text('PORT_OBSERVATIONS {"value":[0],"time":[13]}\nMATCHED\n')
        second = bind_coverage(self.p, task, rows, logs)
        self.assertEqual(first["value"], second["value"])
        self.assertNotEqual(first["time"], second["time"])
        for bad in [dict(step=2), dict(check="unknown"), dict(measurement="MATCHED"),
                    dict(evidence=rows[0]["evidence"]), dict(field="value")]:
            with self.assertRaises(ValueError):
                bind_coverage(self.p, task, [rows[0], dict(rows[1], **bad)], logs)
        for bad in ['PORT_OBSERVATIONS {"value":1}\nMATCHED\n', 'MATCHED\n',
                    'PORT_OBSERVATIONS {"value":1,"time":12}\n']:
            source.write_text(bad)
            with self.assertRaises(ValueError):
                bind_coverage(self.p, task, rows, logs)

    def test_diagnosis_names_the_limit_it_is_held_to(self):
        from portkit.verification import ACTIONS, LOANS, ROLES
        schema, text = ROLES["triage"]
        self.assertEqual(schema["properties"]["actions"]["maxItems"], ACTIONS)
        self.assertIn(f"at most {ACTIONS}.", text)
        self.assertEqual(schema["properties"]["handoff"]["maxItems"], LOANS)
        self.assertIn(f"no more than {LOANS}.", text)

    def test_reviewer_cannot_accept_a_marker_alone(self):
        bad = verdict(measurement="PASS")
        result = self.simulate([plan(), bad, bad])
        self.assertEqual(result["tasks"][0]["status"], "evidence")
        self.assertFalse(result["tasks"][0]["verification"]["approved"])
        self.assertFalse(list((self.p.local / "runs").glob("*/demo/receipt.json")))

    def test_recheck_requires_fresh_review_for_changed_measurement(self):
        control = self.root / "run.py"
        control.write_text(control.read_text().replace(
            """print('PORT_MEASUREMENT {"value":1}')""",
            """print('PORT_MEASUREMENT', json.dumps({"value":int(len(path.read_text()) > 1)}))"""))
        result = self.simulate([plan(), verdict(), verdict()])
        self.assertEqual(self.calls, ["plan", "review", "review"])
        self.assertEqual(result["phase"], "complete")

    def test_admin_review_is_available_but_real_blockers_remain(self):
        result = self.simulate([plan(blocker="Missing integrator-reviewed evidence"), verdict()])
        self.assertEqual(result["phase"], "complete")

    def test_unavailable_source_stays_open(self):
        unmet = plan(blocker="Missing integrator-reviewed evidence and independent fixture")
        result = self.simulate([unmet])
        self.assertEqual(self.calls, ["plan"])
        self.assertEqual(result["tasks"][0]["status"], "evidence")
        self.assertNotIn("review", self.calls)

    def test_fingerprint_covers_imports_inputs_and_selected_capture(self):
        from portkit.verification import fingerprint
        task = self.p.items["demo"]
        helper = self.root / "helper.py"
        helper.write_text("answer = 0")
        adapter = self.root / "run.py"
        adapter.write_text("import helper\n" + adapter.read_text())
        fixture = self.root / "fixture.dat"
        fixture.write_text("A")
        task["inputs"] = ["fixture.dat"]
        for name in ("selected", "other"):
            pair = self.p.local / "references" / name / "one"
            pair.mkdir(parents=True)
            (pair / "hashes.json").write_text("{}")
            (pair / "1.raw").write_text("1")
        def stamp():
            return fingerprint(self.p, task, plan(test="// replay selected one {}"))
        original = stamp()
        (pair / "1.raw").write_text("2")
        self.assertEqual(stamp(), original)
        for path in (fixture, helper, self.p.local / "references/selected/one/1.raw"):
            before = stamp()
            path.write_text("new")
            self.assertNotEqual(stamp(), before)

    def test_plan_limits_are_visible_to_author(self):
        from portkit.verification import PLAN
        proposal = plan()
        proposal["steps"] *= 13
        self.assertEqual(PLAN["properties"]["steps"]["maxItems"], 12)
        with self.assertRaisesRegex(ValueError, "1 to 12"):
            validate_plan(self.p, self.task, proposal)

    def test_invalid_cached_plan_requests_replacement_instead_of_a_code_fix(self):
        from portkit.verification import save
        save(self.p, self.db, "demo", {"plan": plan(test=""), "approved": "legacy"})
        result = self.simulate([plan(), verdict()])
        self.assertEqual(self.calls, ["plan", "review"])
        self.assertEqual(result["phase"], "complete")

    def test_inventory_prioritizes_eligible_sources(self):
        from portkit.verification import relevant_inventory
        task = self.p.items["demo"]
        task["needs"] = ["parent"]
        self.p.items["parent"] = dict(id="parent", needs=[], checks=["original"])
        task["capture_sources"] = ["related"]
        inventory = ["noise/" + str(i) for i in range(50)] + ["original/capture", "related/capture"]
        self.assertEqual(relevant_inventory(self.p, task, inventory),
                         ["original/capture", "related/capture"])
        with self.assertRaisesRegex(ValueError, "Unapproved check"):
            validate_plan(self.p, task, plan(["original"]))

    def test_planner_failure_during_another_tasks_trial(self):
        from portkit.integration import apply, hashes, reconcile
        from portkit.scheduler import Scheduler

        async def run(failure):
            planning, writing = asyncio.Event(), asyncio.Event()

            async def worker(p, task, failures, last, folder, report):
                self.assertEqual(task["assignment"], "plan")
                planning.set()
                await writing.wait()
                if failure:
                    raise RuntimeError("planner disconnected")
                return plan(test="")

            scheduler = Scheduler(self.p, self.db, worker)
            scheduler.start("resume")
            row = self.db.execute("SELECT * FROM jobs WHERE id='demo'").fetchone()
            attempt = asyncio.create_task(scheduler.attempt(self.task, row))
            await planning.wait()
            async with scheduler.writing():
                folder = self.p.local / "runs" / "other"
                folder.mkdir(exist_ok=True)
                result = dict(outcome="proposed", edits=[dict(path="other", old="", new="test")])
                apply(self.p, dict(files=["other"]), hashes(self.p, ["other"]), result, folder)
                writing.set()
                try:
                    await attempt
                    self.assertTrue((self.p.local / "integration.json").exists())
                    self.assertEqual((self.root / "other").read_text(), "test")
                finally:
                    reconcile(self.p)
            status = snapshot(self.p, self.db)
            self.assertEqual(status["phase"], "running")
            self.assertEqual(status["tasks"][0]["status"], "retry" if failure else "evidence")

        for failure in (True, False):
            with self.subTest(disconnected=failure):
                asyncio.run(asyncio.wait_for(run(failure), 5))

    def test_partial_write_still_stops_scheduler(self):
        from unittest.mock import patch
        from portkit.scheduler import UnfinishedIntegration

        def interrupted(*args, **kwargs):
            (self.p.local / "integration.json").write_text("{}")
            raise PermissionError("write interrupted")

        (self.root / "count").write_text("0")
        with patch("portkit.scheduler.apply", interrupted):
            with self.assertRaisesRegex(UnfinishedIntegration, "Unfinished integration"):
                self.simulate([plan(), verdict("repair"), dict(outcome="proposed", edits=[])])
        self.assertEqual(snapshot(self.p, self.db)["phase"], "blocked")

    def test_plan_correction_requires_executable_steps(self):
        result = self.simulate([plan(test=""), plan(), verdict()])
        self.assertEqual(result["phase"], "complete")
        self.assertEqual(self.calls, ["plan", "plan", "review"])

    def test_reviewer_reopens_weak_fixture(self):
        result = self.simulate([plan(), verdict("revise"), plan(test="better"), verdict()])
        self.assertEqual(result["phase"], "complete")
        self.assertEqual(self.calls, ["plan", "review", "plan", "review"])

    def test_resume_reuses_plan(self):
        result = self.simulate([plan(), verdict("blocked")])
        self.assertEqual(result["tasks"][0]["status"], "evidence")
        unchanged = self.simulate([], "resume")
        self.assertEqual(unchanged["tasks"][0]["status"], "evidence")
        proof = self.p.local / "comparisons/demo/actual.json"
        proof.parent.mkdir(parents=True)
        proof.write_text("{}")
        result = self.simulate([verdict()], "resume")
        self.assertEqual(self.calls, ["plan", "review", "review"])
        self.assertEqual(result["phase"], "complete")

    def test_final_regression_reopens_case(self):
        (self.root / "late").touch()
        result = self.simulate([plan(), verdict(), verdict("blocked")])
        self.assertEqual(result["phase"], "blocked")
        self.assertEqual(result["tasks"][0]["status"], "evidence")

    def test_one_replan_when_implementation_is_blocked(self):
        (self.root / "count").write_text("0")
        blocked = dict(outcome="blocked", summary="Complex repair", edits=[])
        result = self.simulate([plan(), verdict("repair"), blocked,
                                dict(summary="Split", actions=["Adjust increment", "Check value"]), blocked])
        self.assertEqual(self.calls, ["plan", "review", "implementation", "triage", "implementation"])
        self.assertEqual(result["tasks"][0]["status"], "blocked")
        self.assertEqual(result["tasks"][0]["verification"]["actions"][0], "Adjust increment")
