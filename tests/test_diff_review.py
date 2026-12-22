"""A second thread judges proposed edits before their trial. Offline only."""
import asyncio
import sys
import unittest
from unittest.mock import patch

import test_port
from test_unblocking import Base
import test_verification
from portkit.project import meta, snapshot
from portkit.scheduler import PrerequisiteChanged, Scheduler, execute
from portkit.verification import save, state


def edit(new="1", old="0", path="counter.txt", summary="Increment"):
    return dict(outcome="proposed", summary=summary, handoff=[], edits=[dict(path=path, old=old, new=new)])


def judged(verdict="accept", summary="Fine"):
    return dict(verdict=verdict, summary=summary)


FAKED = judged("reject", "counter.txt edit 1 hardcodes the expected value. " + "Count for real. " * 60 + "End.")


class DiffTests(Base):
    def setUp(self):
        self.f = self.fixture(test_port.TestProject)
        self.calls, self.last, self.reviews = [], [], []

    def worker(self, *answers, during=lambda: None):
        """Answers in order. An exception is raised instead of returned."""
        left = self.left = list(answers)

        async def answer(p, task, failures, last, folder, report):
            role = task.get("assignment", "implementation")
            self.calls.append(role)
            self.last.append(last)
            report(tokens=11, model="stand-in")
            if role == "diff":
                self.reviews.append(task["context"])
                during()
            result = left.pop(0)
            if isinstance(result, BaseException):
                raise result
            return result
        return answer

    def attempt(self, s, key="a"):
        """One attempt, whatever its retry delay."""
        row = self.f.db.execute("SELECT * FROM jobs WHERE id=?", (key,)).fetchone()
        asyncio.run(asyncio.wait_for(s.attempt(self.f.p.items[key], row), 15))
        return next(task for task in snapshot(self.f.p, self.f.db)["tasks"] if task["id"] == key)

    def untouched(self, name="counter.txt", content="0"):
        self.assertEqual((self.f.root / name).read_text(), content)
        self.assertFalse((self.f.p.local / "integration.json").exists())
        self.assertFalse(self.f.db.execute("SELECT 1 FROM events WHERE status='integrating'").fetchone())


class OrdinaryRepairTests(DiffTests):
    def test_rejected_edit_never_reaches_the_checkout(self):
        f = self.f
        # A long log must not push the start of the rejection out of the next request.
        (f.root / "test.py").write_text("print('detail ' * 200)\n" + (f.root / "test.py").read_text())
        s = Scheduler(f.p, f.db, self.worker(edit(summary="Reads the counter"), FAKED, edit("1"), judged(),
                                             during=lambda: self.during(s)))
        first = self.attempt(s)
        self.untouched()
        self.assertEqual((first["status"], first["failures"]), ("retry", 1))
        self.assertIn("Edits rejected. counter.txt edit 1", first["note"])
        self.assertEqual(self.attempt(s)["status"], "verified")
        self.assertEqual(self.calls, ["implementation", "diff"] * 2)
        self.assertTrue(self.last[2].startswith("Edits rejected. counter.txt edit 1"))
        self.assertIn("detail", self.last[2])
        self.assertEqual((f.root / "counter.txt").read_text(), "1")
        request = self.reviews[0]
        self.assertEqual((request["edits"], request["explanation"]), (edit()["edits"], "Reads the counter"))
        self.assertEqual(list(request["checks"]), ["counter"])
        self.assertIn("Read .port/local/runs/", request["failure"])
        self.assertIn("hardcodes", self.reviews[1]["previous"])

    def during(self, s):
        """The review holds no check lane and no writer, and the edits are not applied."""
        self.assertFalse((self.f.p.local / "integration.json").exists())
        self.assertEqual((s.readers.writers, s.readers.occupied, s.trial_files), (0, 0, ()))
        self.assertEqual((self.f.root / "counter.txt").read_text(), "0")
        self.assertEqual(self.f.state()["tasks"][0]["status"], "reviewing")

    def test_rejections_and_reviewer_outages_use_different_exits(self):
        for config, answer, status, kind in (({"lookahead": 0}, FAKED, "replan", None),
                                             ({"lookahead": 0}, TimeoutError(), "blocked", "exhausted"),
                                             ({"lookahead": 0}, judged("maybe"), "blocked", "exhausted"),
                                             (None, FAKED, "blocked", "repair")):
            with self.subTest(config=config, answer=answer):
                self.setUp()
                f = self.f
                if config:
                    f.p.config["verification"] = config
                with f.db:
                    f.db.execute("UPDATE jobs SET failures=2 WHERE id='a'")
                task = self.attempt(Scheduler(f.p, f.db, self.worker(edit(), answer)))
                self.assertEqual(self.calls, ["implementation", "diff"])
                self.assertEqual(task["status"], status)
                self.assertEqual([gap["kind"] for gap in task.get("gaps", [])], [kind] if kind else [])
                self.untouched()

    def test_reviewer_quota_parks_although_every_proposal_completes(self):
        s = Scheduler(self.f.p, self.f.db, self.worker(*[edit(), RuntimeError("429 usage limit")] * 6))
        with patch("portkit.scheduler.uniform", return_value=1), \
                patch("portkit.scheduler.time.time", return_value=100):
            for delay in (60, 120, 240, 480, 960):
                task = self.attempt(s)
                self.assertEqual((task["status"], task["failures"], task["retry"]), ("retry", 0, 100 + delay))
            self.assertEqual(self.attempt(s)["status"], "blocked")
        self.assertEqual((s.outages, s.refusals), ({}, {}))

    def test_completed_review_ends_the_reviewer_quota_count(self):
        refused = RuntimeError("429")
        s = Scheduler(self.f.p, self.f.db, self.worker(edit(), refused, edit(), judged(), edit(), refused))
        with patch("portkit.scheduler.uniform", return_value=1), \
                patch("portkit.scheduler.time.time", return_value=100):
            self.assertEqual(self.attempt(s)["retry"], 160)
            # A failure, parking or verification would clear the count too. End the attempt without one.
            with patch.object(s, "trial", side_effect=PrerequisiteChanged):
                self.assertEqual(self.attempt(s)["status"], "pending")
            self.assertEqual(self.attempt(s)["retry"], 160)

    def test_approval_covers_only_the_reviewed_base(self):
        f = self.f
        task = self.attempt(Scheduler(f.p, f.db, self.worker(
            edit(), judged(), during=lambda: (f.root / "counter.txt").write_text("0 from someone else"))))
        self.assertEqual(self.calls, ["implementation", "diff"])
        self.assertEqual(task["status"], "retry")
        self.assertIn("Files changed during work", task["note"])
        self.assertEqual((f.root / "counter.txt").read_text(), "0 from someone else")
        self.assertFalse((f.p.local / "integration.json").exists())

    def test_edit_that_cannot_apply_costs_no_review(self):
        for proposal in (edit(old="absent"), edit(new="0"), edit(path="test.py"), dict(edit(), edits=[])):
            with self.subTest(proposal=proposal):
                self.setUp()
                task = self.attempt(Scheduler(self.f.p, self.f.db, self.worker(proposal)))
                self.assertEqual((self.calls, task["status"], task["failures"]), (["implementation"], "retry", 1))
                self.assertEqual((self.f.root / "counter.txt").read_text(), "0")

    def test_budget_stop_before_the_review_keeps_the_case(self):
        f = self.f
        f.p.config["budget"] = {"tokens": 10}
        task = self.attempt(Scheduler(f.p, f.db, self.worker(edit())))
        self.assertEqual((self.calls, task["status"], task["failures"]), (["implementation"], "pending", 0))
        self.assertIn("Token budget reached", task["note"])
        self.untouched()

    def test_stop_during_the_review_applies_nothing_and_resumes(self):
        f = self.f
        worker = self.worker(edit(), judged(), edit(), judged(),
                             during=lambda: f.p.stop.touch() if len(self.reviews) == 1 else None)
        asyncio.run(asyncio.wait_for(execute(f.p, f.db, "start", worker), 15))
        self.assertEqual(meta(f.db, "phase"), "paused")
        self.untouched()
        f.p.stop.unlink()
        asyncio.run(asyncio.wait_for(execute(f.p, f.db, "resume", worker), 15))
        self.assertEqual(meta(f.db, "phase"), "complete")
        self.assertEqual(self.left, [])


class EarlyEditTests(DiffTests):
    def setUp(self):
        self.f = self.fixture(test_verification.VerificationTests)
        self.f.enable_builds()
        self.calls, self.last, self.reviews = [], [], []

    def plain(self, body, **spec):
        """A case without a proof gate that also waits for the unavailable prerequisite."""
        f = self.f
        f.p.checks["plain"] = {"argv": [sys.executable, "-c", f"from pathlib import Path; {body}; print('PLAIN OK')"],
                               "pass": "PLAIN OK", **spec}
        extra = dict(id="plain", milestone="one", goal="plain", accept="plain", files=["plain.txt"],
                     checks=["plain"], needs=["prior"])
        (f.root / "plain.txt").write_text("0")
        f.p.items["plain"] = extra
        f.p.tasks.append(extra)
        with f.db:
            f.db.execute("INSERT INTO jobs(id,status) VALUES ('plain','pending')")

    def build(self, key, *answers, mode="start", **kwargs):
        """Early work on one case. The others wait."""
        f = self.f
        asyncio.run(asyncio.wait_for(execute(f.p, f.db, mode, self.worker(*answers, **kwargs),
                                             build_check="smoke", only=[key]), 15))
        self.assertEqual(self.left, [])
        return next(task for task in snapshot(f.p, f.db)["tasks"] if task["id"] == key)

    def test_early_edit_without_a_gate_is_reviewed(self):
        (self.f.root / "count").write_text("1")
        self.plain("assert Path('plain.txt').read_text() == '1'")
        task = self.build("plain", edit(path="plain.txt"), FAKED)
        self.untouched("plain.txt")
        self.assertEqual((task["status"], task["implementation"]["outcome"]), ("pending", "failed"))
        self.assertIn("hardcodes", task["note"])

    def test_gated_edit_is_reviewed_only_if_another_case_can_pass_on_it(self):
        for inputs, calls in ((["count"], ["implementation", "diff"]), ([], ["implementation"])):
            with self.subTest(inputs=inputs):
                self.setUp()
                self.plain("assert Path('count').read_text() == '1'", inputs=inputs)
                saved = dict(note="Measured zero", report="runs/review.json")
                save(self.f.p, self.f.db, "demo", saved)
                task = self.build("demo", edit(path="count"), *([FAKED] if inputs else []))
                self.assertEqual(self.calls, calls)
                self.assertEqual((self.f.root / "count").read_text(), "0" if inputs else "1")
                self.assertEqual(task["implementation"]["applied"], not inputs)
                # The evidence planner and the receipt still need the last evidence review.
                self.assertEqual(state(self.f.p, self.f.db, "demo"), saved)
        self.assertEqual(self.reviews, [])

    def test_review_names_the_cases_that_rest_on_a_gated_edit(self):
        self.plain("assert Path('count').read_text() == '1'", inputs=["count"])
        self.build("demo", edit(path="count"), judged())
        self.assertEqual(self.reviews[0]["readers"], ["plain"])
        self.assertEqual((self.f.root / "count").read_text(), "1")

    def test_gated_edit_to_a_file_lent_to_an_ungated_case_is_reviewed(self):
        self.plain("assert Path('count').read_text() == '1'")
        save(self.f.p, self.f.db, "plain", dict(borrow=["count"]))
        self.build("demo", edit(path="count"), FAKED)
        self.assertEqual(self.calls, ["implementation", "diff"])
        self.assertEqual(self.reviews[0]["readers"], ["plain"])
        self.untouched("count")

    def test_new_file_from_a_gated_case_is_reviewed(self):
        f = self.f
        f.p.items["demo"]["files"].append("src/new.txt")
        self.plain("pass", inputs=["src/*.txt"])
        self.build("demo", dict(edit(path="count"), edits=[
            dict(path="count", old="0", new="1"), dict(path="src/new.txt", old="", new="1")]), FAKED)
        self.assertFalse((f.root / "src/new.txt").exists())
        self.assertEqual((f.root / "count").read_text(), "0")

    def test_turn_limit_does_not_count_or_stop_a_diff_review(self):
        self.plain("assert Path('count').read_text() == '1'", inputs=["count"])
        save(self.f.p, self.f.db, "demo", dict(turns=12))
        self.build("demo", edit(path="count"), FAKED)
        self.assertEqual(self.calls, ["implementation", "diff"])
        self.assertEqual(state(self.f.p, self.f.db, "demo"), dict(turns=12))

    def test_budget_stop_before_the_review_leaves_no_marker(self):
        self.f.p.config["budget"] = {"tokens": 10}
        (self.f.root / "count").write_text("1")
        self.plain("assert Path('plain.txt').read_text() == '1'")
        task = self.build("plain", edit(path="plain.txt"))
        self.assertEqual((self.calls, task["status"], task["failures"]), (["implementation"], "pending", 0))
        self.assertNotIn("implementation", task)
        self.untouched("plain.txt")


if __name__ == "__main__":
    unittest.main()
