"""Durable dependency queue. Only the scheduler integrates and checks changes."""
import asyncio
from collections import Counter
import itertools
import json
import time
from random import uniform
from contextlib import asynccontextmanager, nullcontext
from uuid import uuid4

from . import freshness, implementation, progress, verification as v
from .baseline import migrate
from .integration import EvidenceUnavailable, Mismatch, apply, atomic, check, edited, hashes, lease_name, reconcile, restore
from .project import Project, event, meta, put, require
from .worker import run_worker


GUARD_SECONDS = 120  # After this, a trial starts no more checks of other cases. Their cases only reopen.
LOANS = v.LOANS
QUIET = 3600  # Seconds without model turns after the account ran out. Credits can arrive before the reset.
REPAIRS, TOTAL_REPAIRS = 2, 12  # Retained repairs per launch, of one check or experiment and of one case.
REJECTED = 40000  # Characters of undone edits the next attempt may read.


class PrerequisiteChanged(Exception):
    """Another writer invalidated a prerequisite while this proposal waited."""


class Outdated(RuntimeError):
    """A repair that landed meanwhile overlaps this one or already solved its failure."""


class CheckFailure(ValueError):
    def __init__(self, key, exc):
        self.control = key
        self.progress = getattr(exc, "progress", None)
        super().__init__(str(exc))


class Regression(ValueError):
    """An edit fails a check of verified cases that rest on its files."""

    def __init__(self, cases, control, exc):
        self.cases, self.control = cases, control
        super().__init__(f"Edit breaks {', '.join(cases)}. {exc}")


class AlreadyBroken(ValueError):
    """The check of other verified cases also fails without the edit. The edit is not at fault."""

    def __init__(self, broken, exc):
        self.control = broken.control
        super().__init__(f"Edit not kept. The check of {', '.join(broken.cases)} fails without it too. {exc}")


class UnfinishedIntegration(Exception):
    """Only the exclusive writer can leave an unresolved integration."""


class Halted(RuntimeError):
    """The run reached a spending limit. The case keeps its place in the queue."""


class Gate:
    """Check batches share the checkout. A waiting writer goes before new batches."""

    def __init__(self, limit):
        self.limit, self.batches, self.writers, self.busy = limit, 0, 0, False
        self.occupied = 0  # Tasks inside or queued. They hold no Codex session.
        self.waiters = set()

    def _wake(self):
        for future in self.waiters:
            if not future.done():
                future.set_result(None)

    async def _until(self, ready):
        while not ready():
            future = asyncio.get_running_loop().create_future()
            self.waiters.add(future)
            try:
                await future
            finally:
                self.waiters.discard(future)

    async def __aenter__(self):
        self.occupied += 1
        try:
            await self._until(lambda: not self.writers and self.batches < self.limit)
        except BaseException:
            self.occupied -= 1
            raise
        self.batches += 1

    async def __aexit__(self, *_):
        self.batches -= 1
        self.occupied -= 1
        self._wake()

    @asynccontextmanager
    async def exclusive(self):
        self.writers += 1
        self.occupied += 1
        try:
            await self._until(lambda: not self.batches and not self.busy)
            self.busy = True
            try:
                yield
            finally:
                self.busy = False
        finally:
            self.writers -= 1
            self.occupied -= 1
            self._wake()


class Scheduler:
    def __init__(self, project, db, worker=run_worker, build_check=None, only=()):
        self.build_check = build_check
        self.only = set(only)
        require(self.only <= project.items.keys(), "Unknown case in the selection")
        self.building = set()
        self.p, self.db, self.worker = project, db, worker
        self.inputs = self.timestamps()
        cfg = project.config.get("verification", {})
        lanes = cfg.get("offline_lanes", 1)
        self.lanes = {"check.json": asyncio.Lock()}
        self.offline = asyncio.LifoQueue()  # The first lane goes on top.
        for i in range(lanes, 0, -1):
            self.offline.put_nowait(f"offline-check-{i}.json" if i > 1 else "offline-check.json")
        # Checks run one per lane, so more admitted batches only delay the next write.
        self.readers = Gate(max(4, lanes + 2) if cfg.get("references") else 2)
        self.recording = asyncio.Lock()
        parallel = cfg.get("parallel_probes", {"lanes": 0})
        self.probes = asyncio.LifoQueue()
        for i in range(parallel["lanes"]):
            self.probes.put_nowait(f"probe-{i + 1}.json")
        self.searched = set()  # Comparisons that miss no recording. Any edit ends that.
        self.captured = set()  # Per comparison, the items recorded in this launch.
        self.unrecorded = {}  # The same for a recording that failed just before its comparison runs.
        self.slots = asyncio.Semaphore(project.pool)
        self.active = {}
        self.observed = {}  # Per case, the inputs its current attempt started from.
        self.generated = {}  # Per input, the content a check last wrote.
        self.reopened = {}  # Per case, the check output that reopened it since the last progress.
        self.outages = {}  # Per case, consecutive quota errors. They say nothing about the case itself.
        self.quiet, self.refused = 0, ""  # Until when no turn starts, and what the account said.
        self.refusals = {}  # The same for reviewers. A new proposal does not show that they have quota again.
        self.judged = {}  # Per case, the tracked inputs its current check batch started from.
        self.moves = {}  # Per case, rechecks for moved inputs and their names, until it passes or repairs. "" is final() and lasts.
        self.regressed = Counter()  # Per check, final runs it failed since the last retained repair.
        self.held = {}  # Per case parked for moving inputs, the recheck signal it saw. Only a new one reopens it.
        self.signals = {}  # Per case, the recheck signal at the start of its current check batch.
        self.preparing = set()
        self.prepared = set()
        self.trial_files = ()
        self.ran = set()  # Checks that passed on the files of the current trial.
        self.counted = set()  # Cases whose first retained repair or first verification reset the stall budget.
        self.repaired = {}  # Per case, the retained repairs of each check or experiment in this launch.
        self.limited = {}  # Per case parked at a repair limit, the recheck signal it saw.
        self.excused = set()  # Case and broken check pairs that already cost no failure once.
        self.closing = False
        self.gates = {t["evidence_gate"]: t for t in project.tasks if "evidence_gate" in t}
        self.unlocks = downstream(project)
        self.borrowed = {}
        self.editing = {}  # Per file, the cases that are changing it.
        self.rebasing = False  # A failing check runs again on files that moved, before the edit lands.
        self.queued = {}  # Per case waiting for such files, their names. Longest wait first. They hold no worker.
        prefix = v.state_key(project, "")
        saved = db.execute("SELECT key,value FROM meta WHERE key LIKE ?", (prefix + "%",)).fetchall()
        for name, value in saved:
            key, lent = name[len(prefix):], json.loads(value).get("borrow")
            if not lent or key not in project.items:
                continue
            kept = [path for path in lent if not self.refusal(key, path)]
            if kept != lent:
                with db:
                    self.release(key, kept)
            if kept:
                self.borrowed[key] = kept
        budget = project.config.get("budget", {})
        self.limits = budget.get("tokens", 0), budget.get("stall_tokens", 10_000_000)
        self.launch_tokens = self.progress_tokens = self.spent()
        self.progress_at = None
        self.scan = time.monotonic() + 60
        self.queue = None

    def timestamps(self):
        return tuple((s.st_mtime_ns, s.st_size, s.st_ino)
                     for s in ((self.p.base / f).stat() for f in ("profile.toml", "roadmap.json")))

    def guard(self):
        if self.p.stop.exists():
            raise asyncio.CancelledError
        self.guard_plan()

    def guard_plan(self):
        if self.timestamps() != self.inputs:
            require(Project(self.p.root).version == self.p.version, "Plan changed while running")
            self.inputs = self.timestamps()

    def spent(self):
        return self.db.execute("SELECT COALESCE(SUM(tokens),0) FROM jobs").fetchone()[0]

    def baseline(self, mode):
        """An operator's start or resume opens a new allowance. A supervisor restart does not."""
        saved = json.loads(meta(self.db, "progress") or "{}")
        self.progress_at = saved.get("at")
        if mode == "recover" and "launch" in saved:
            self.launch_tokens, self.progress_tokens = saved["launch"], saved["tokens"]
            self.counted, self.repaired = set(saved.get("counted", ())), saved.get("repaired", {})
        self.mark()

    def mark(self):
        put(self.db, "progress", json.dumps(dict(at=self.progress_at, tokens=self.progress_tokens,
                                                 launch=self.launch_tokens, counted=sorted(self.counted),
                                                 repaired=self.repaired)))

    def progressed(self, step):
        """A verified case or a retained repair. Only the first of each per case resets the stall budget."""
        self.reopened.clear()
        if step not in self.counted:
            self.counted.add(step)
            self.progress_tokens, self.progress_at = self.spent(), time.time()
        self.mark()

    def repair_limit(self, key, control):
        """Why another repair of this check is no use. Cases that undo each other never settle by editing."""
        counts = self.repaired.get(key, {})
        if (n := counts.get(control, 0)) >= REPAIRS:
            return f"fails again after {n} retained repairs"
        if (n := sum(counts.values())) >= TOTAL_REPAIRS:
            return f"fails after {n} retained repairs of this case"
        return ""

    def overspent(self):
        total, stall = self.limits
        now = self.spent()
        if total and now - self.launch_tokens >= total:
            return f"Token budget reached. This launch reported {now - self.launch_tokens:,} tokens " \
                   f"(budget.tokens = {total:,})."
        if stall and now - self.progress_tokens >= stall:
            return f"Stalled. {now - self.progress_tokens:,} tokens reported since a case last reached its " \
                   f"first verification or first retained repair (budget.stall_tokens = {stall:,})."
        return ""

    async def ask(self, task, failures, last, folder, report):
        """One Codex session. Checks and queued batches never hold a session slot."""
        async with self.slots:
            if reason := self.overspent():
                raise Halted(reason)
            if time.time() < self.quiet:
                raise RuntimeError(self.refused)
            async with asyncio.timeout(self.p.timeout):
                answer = await self.worker(self.p, task, failures, last, folder, report)
            reviewed = task.get("assignment") in ("review", "diff")
            (self.refusals if reviewed else self.outages).pop(task["id"], None)
            return answer

    def scope(self, key):
        """Own files plus any lent for one repair."""
        files = self.p.items[key]["files"]
        return files + [name for name in self.borrowed.get(key, ()) if name not in files]

    def lend(self, task, paths):
        """Extend one repair to shared source or source of another case. Never to a file that judges this case."""
        own = self.p.items[task["id"]]
        paths = list(dict.fromkeys(paths))
        require(0 < len(paths) <= LOANS and all(isinstance(name, str) for name in paths),
                f"Expected one to {LOANS} handoff paths")
        for name in paths:
            reason = self.refusal(own["id"], name)
            require(not reason, f"Cannot lend {name}. {reason}")
        self.borrowed[own["id"]] = paths
        return paths

    def extend(self, task, data, wanted, *, anew=False):
        """Lend what a repair still lacks. The limit on lent files ends this.

        Files stay lent after an edit in them is kept. Once per recheck, a new diagnosis
        that no longer fits beside them gets the files it names instead.
        """
        held = data.get("borrow") or []
        if anew and not data.get("relent") and len({*held, *wanted}) > LOANS >= len(set(wanted)):
            held, data["relent"] = [], True
        if not (new := [name for name in wanted if name not in held]):
            return []
        data["borrow"] = self.lend(task, [*held, *new])
        return new

    def refusal(self, key, name):
        """Why a path cannot be lent. Source another case owns is lendable, whatever names it as input."""
        own = self.p.items[key]
        if name in own["files"]:
            return "The case already owns it"
        if not any(name in item["files"] for item in self.p.tasks) and not self.p.shared(name):
            return "No case owns it as editable source and the profile does not share it"
        controls = list(own["checks"])
        if own.get("evidence_gate"):
            cfg = self.p.config["verification"]
            controls += [cfg[tool] for tool in ("runner", "prober") if cfg.get(tool)]
        programs = [arg for control in controls for arg in self.p.checks[control]["argv"]]
        if self.p.root / name in {self.p.root / arg for arg in programs}:
            return "A check of this case runs it as its program"
        return ""

    def release(self, key, kept=()):
        """End a loan together with the diagnosis that asked for it."""
        self.borrowed.pop(key, None)
        data = v.state(self.p, self.db, key)
        if not data.get("borrow"):
            return
        if kept:
            data["borrow"] = list(kept)
        else:
            for field in ("borrow", "located", "actions", "unblock"):
                data.pop(field, None)
        put(self.db, v.state_key(self.p, key), json.dumps(data))

    def park(self, key, status, message, gaps=()):
        progress.parked(self, key)
        gaps = list(gaps) or list(getattr(message, "gaps", ())) or [
            v.gap("evidence" if status == "evidence" else "repair", message)]
        put(self.db, f"gap:{self.p.version}:{key}", json.dumps(gaps))
        event(self.db, key, status, message)
        self.available(key)

    def record(self, key, status, message):
        with self.db:
            if key and status == "verified":
                if not self.ready(self.p.items[key]):
                    event(self.db, key, "pending", "Prerequisite changed during verification")
                    return
                freshness.forget()
                before, stamp = self.judged.pop(key, None), freshness.stamp(self.p, self.db, key)
                if before is not None and (moved := progress.unseen(self, key, before, stamp["files"])):
                    note = f"Inputs changed during verification: {', '.join(sorted(moved)[:4])}"
                    if self.moves[key][0] < 3:
                        event(self.db, key, "pending", f"{note}. Recheck.")
                    else:
                        note = (f"{note}. Repeated {self.moves[key][0]} times. "
                                f"Stop what changes them, then resume or write .port/local/recheck/{key}.")
                        self.park(key, "blocked", note, [v.gap("conflict", note)])
                        self.hold(key)
                    return
                self.moves.pop(key, None)
                self.release(key)
                freshness.accept(self.p, self.db, key, stamp)
                self.db.execute("DELETE FROM meta WHERE key=?", (f"gap:{self.p.version}:{key}",))
                self.available(key)
                self.progressed(f"verified:{key}")
            if key and status in ("evidence", "blocked"):
                self.park(key, status, message)
                return
            event(self.db, key, status, message)

    def available(self, key):
        self.outages.pop(key, None)
        self.refusals.pop(key, None)

    def hold(self, key):
        """Its own check, or another one, would change the inputs again and reopen it for free."""
        self.held[key] = self.signals.get(key)
        # What changes them may be no tracked input. The next launch always checks again.
        put(self.db, f"wait:{self.p.version}:{key}", progress.MOVED)

    def judge(self, key, lent=()):
        """Remember what the next checks read. A pass is saved only while that still holds."""
        freshness.forget()
        self.signals[key] = progress.signal(self.p, key)
        try:
            self.judged[key] = freshness.stamp(self.p, self.db, key, lent)["files"]
        except (OSError, KeyError, ValueError):
            self.judged[key] = {}  # Unreadable now. A pass has to run again.

    def ready(self, task):
        return all(self.db.execute("SELECT status FROM jobs WHERE id=?", (key,)).fetchone()[0]
                   == "verified" for key in task["needs"])

    def recheck_inputs(self, previous=()):
        freshness.forget()
        rows = {r["id"]: r for r in self.db.execute("SELECT * FROM jobs")}
        done = {k for k, row in rows.items() if row["status"] == "verified"}
        with self.db:
            return progress.reconsider(self, rows, done, previous)

    def start(self, mode):
        phase = meta(self.db, "phase")
        require(mode in ("resume", "recover") or phase == "ready", "Use resume for existing runs")
        require(not self.p.stop.exists(), "STOP exists. Explicitly resume when ready.")
        # The supervisor stops a silent scheduler. Scanning a large plan can take a while.
        pulse = self.p.local / "heartbeat"
        pulse.touch()
        reconcile(self.p)
        with self.db:
            migrate(self.p, self.db)
            previous = {r[0] for r in self.db.execute("SELECT id FROM jobs WHERE status='verified'")}
            freshness.refresh(self.p, self.db)
            for row in self.db.execute("SELECT id FROM jobs WHERE status IN ('working','checking','planning','reviewing','integrating')").fetchall():
                event(self.db, row[0], "pending", "Recovered incomplete attempt. Recheck first.")
            if mode == "resume":
                self.db.execute("UPDATE jobs SET retry=0")  # Someone may have added credits.
            put(self.db, "sessions", "0")
            self.baseline(mode)
            event(self.db, "", "running", mode)
        pulse.touch()
        self.recheck_inputs(previous)

    def fail(self, key, error, permanent=False, *, triage=False, kind=""):
        note = str(error) or type(error).__name__
        quota = isinstance(error, RuntimeError) and any(
            x in note.lower() for x in ("rate limit", "usage limit", "429", "quota"))
        if quota and "usage limit" in note.lower() and "try again" in note.lower():
            # The whole account is out, for hours or days. No case is at fault, so none parks.
            if time.time() >= self.quiet:
                self.quiet, self.refused = time.time() + QUIET, note
            with self.db:
                self.db.execute("UPDATE jobs SET retry=? WHERE id=?", (self.quiet + uniform(0, 1), key))
                event(self.db, key, "retry", note)
            return
        with self.db:
            n, stage = self.db.execute("SELECT failures,status FROM jobs WHERE id=?", (key,)).fetchone()
            if quota:
                counts = self.refusals if stage == "reviewing" else self.outages
                n = counts[key] = counts.get(key, 0) + 1
            else:
                self.available(key)
                n += 1
                self.db.execute("UPDATE jobs SET failures=? WHERE id=?", (n, key))
            # A planner or reviewer outage is not an implementation failure.
            if not permanent and not triage and stage not in ("planning", "reviewing") \
                    and n >= 3 and not quota and self.p.config.get("verification") \
                    and self.p.items[key]["files"] and not v.state(self.p, self.db, key).get("actions"):
                event(self.db, key, "replan", note)
            elif permanent or n >= (6 if quota else 3):
                kind = kind or ("exhausted" if quota or stage in ("planning", "reviewing")
                                else "repair" if self.p.items[key]["files"] else "check")
                self.park(key, "blocked", note, [v.gap(kind, note)])
            else:
                delay = (60 if quota else 2) * 2 ** (n - 1)
                self.db.execute("UPDATE jobs SET retry=? WHERE id=?", (time.time() + delay * uniform(0.75, 1), key))
                event(self.db, key, "retry", note)

    @asynccontextmanager
    async def writing(self):
        # Drain complete verification batches before changing their inputs.
        # Only one writer may acquire permits, even on cancellation.
        async with self.readers.exclusive():
            self.guard()
            # A journal is normal while another task is smoke-testing an edit.
            # Only inspect it here, while this task owns the exclusive writer.
            journal = self.p.local / "integration.json"
            if journal.exists():
                raise UnfinishedIntegration("Unfinished integration before write. Inspect integration.json")
            try:
                yield
            finally:
                if journal.exists():
                    raise UnfinishedIntegration("Unfinished integration. Inspect integration.json")

    def rebase(self, task, before, result):
        """What the files hold now, if the exact edits still fit. Repairs of one file may overlap in time."""
        now = hashes(self.p, task["files"])
        if now == before or self.p.sharing == 1:
            return before  # Applying reports a file that moved although nobody shares it.
        try:
            edited(self.p, task, now, result)
        except ValueError as exc:
            raise Outdated(f"Another repair changed these lines. Recheck first. {exc}") from exc
        return now

    async def still_fails(self, task, control, folder):
        """Whether a repair is still needed on files that moved. Returns how far the failing check gets now."""
        key = task["id"]
        folder.mkdir(parents=True)
        self.rebasing = True
        try:
            await self.control(control, folder)
        except EvidenceUnavailable:
            pass
        except v.Request as request:
            data = v.state(self.p, self.db, key)
            steps = data.get("plan", {}).get("steps", ())
            left = [v.step_id(steps[item["step"] - 1]) for item in request.context.get("failures") or ()]
            if 0 < data.get("repair", 0) <= len(steps) and v.step_id(steps[data["repair"] - 1]) in left:
                data["failing"] = left  # What another repair solved is no merit of this one.
                v.save(self.p, self.db, key, data)
                return None
        except ValueError as exc:
            return getattr(exc, "progress", None)
        finally:
            self.rebasing = False
        raise Outdated("Another repair changed what fails here. Recheck first.")

    @asynccontextmanager
    async def trial(self, task, folder, before, result, fixes, *, early=False, failed="", reached=None, moved=False):
        """Keep provisional changes isolated until their required checks finish. Fixes names what failed.

        Yields how far the failed check got without the edits.
        """
        key = task["id"]
        self.record(key, "integrating", "Proposal ready. Waiting for exclusive integration.")
        async with self.writing():
            if not early and not self.ready(task):
                raise PrerequisiteChanged
            freshness.forget()
            before, base = self.rebase(task, before, result), before
            if failed and (moved or before != base):
                reached = await self.still_fails(task, failed, folder / "checks" / "moved")
            self.ran.clear()  # Checks that ran during the wait saw the files before this edit.
            with progress.own(self):
                after = apply(self.p, task, before, result, folder)
            freshness.forget()
            self.searched.clear()
            require(after, "Empty implementation")
            try:
                self.record(key, "checking", result["summary"])
                self.trial_files = tuple(after)
                lent = set(after).intersection(task.get("borrowed", ()))
                if not early:
                    self.judge(key, lent)
                yield reached
                # Nothing measures a change that only makes a measurement possible. Shared source names no case.
                wide = fixes == task.get("evidence_gate") or any(map(self.p.shared, after))
                await self.guard_verified(after, lent, folder / "checks" / "owners", wide)
                self.guard()
                require(hashes(self.p, after) == after, "Concurrent implementation change")
                with self.db:
                    freshness.refresh(self.p, self.db, changed=after)
                    data = v.state(self.p, self.db, key)
                    if lent:
                        data["lent"] = sorted(lent.union(data.get("lent", ())))
                    unblocked = fixes == task.get("evidence_gate") and data.pop("unblock", None)
                    if unblocked:
                        # The old plan could not measure this source. Only a new one can use the change.
                        data["revisit_gap"] = True
                    # The plans before a kept repair did their work. The next one starts with a full allowance.
                    spent = [data.pop(field, 0) for field in ("turns", "asked", "rejected", "round", "corrections")]
                    if any(spent) or lent or unblocked:
                        put(self.db, v.state_key(self.p, key), json.dumps(data))
                    self.moves.pop(key, None)
                    self.regressed.clear()
                    counts = self.repaired.setdefault(key, {})
                    counts[fixes] = counts.get(fixes, 0) + 1
                    self.progressed(f"repair:{key}")
                (self.p.local / "integration.json").unlink()
            except BaseException as exc:
                with progress.own(self):
                    restore(self.p)
                freshness.forget()
                self.searched.clear()
                self.trial_files = ()
                if isinstance(exc, Regression):
                    await self.recheck_restored(exc, folder / "checks" / "restored")
                raise
            finally:
                self.trial_files = ()

    @asynccontextmanager
    async def lane(self, key):
        """Wait for a free lane and name its lease."""
        name = lease_name(self.p, key)
        if name in self.lanes:
            async with self.lanes[name]:
                yield name
            return
        name = await self.offline.get()
        try:
            yield name
        finally:
            self.offline.put_nowait(name)

    async def run_check(self, key, folder, **kwargs):
        await self.recorded(key, folder)
        cfg = self.p.config.get("verification", {})
        async with self.lane(key) as lane:
            self.guard()
            with progress.checking(self, lane == "check.json" or key in cfg.get("references", ())):
                try:
                    log = await check(self.p, key, folder, changed=self.trial_files, lane=lane, **kwargs)
                except EvidenceUnavailable:
                    self.searched.discard(key)  # Someone may have edited the source by hand.
                    self.guard()  # A check that saw the pause is interrupted, not without evidence.
                    raise
        self.ran.add(key)
        return log

    async def probe(self, case, script):
        """Observe the reference outside a check batch, because no observation reads the checkout.

        Scripts with a configured prefix do not depend on time or load, so several run at once.
        """
        cfg = self.p.config["verification"]
        parallel = cfg.get("parallel_probes")
        if not parallel or not script.startswith(tuple(parallel["prefixes"])):
            return await self.run_check(cfg["prober"], case, spec_path=case / "probe.json")
        lane = await self.probes.get()
        try:
            self.guard()
            with progress.checking(self, True):
                return await check(self.p, cfg["prober"], case, spec_path=case / "probe.json", lane=lane)
        finally:
            self.probes.put_nowait(lane)

    async def observe(self, task, folder):
        """Take the observations a plan asked for before the case joins a check batch."""
        data = v.state(self.p, self.db, task["id"])
        if data.get("probes") and self.p.config["verification"].get("prober"):
            await v.capture(self, task, folder, data)

    async def recorder(self, step, key, folder, **details):
        """Run one of the two recorder checks. It writes nothing a case tracks, and its failure is no verdict."""
        name = self.p.config["verification"]["recorder"][step]
        folder = folder / "recorder" / uuid4().hex[:12]
        folder.mkdir(parents=True)
        atomic(folder / "request.json", json.dumps(dict(check=key, **details)).encode())
        async with self.lane(name) as lane:
            self.guard()
            try:
                return await check(self.p, name, folder, spec_path=folder / "request.json", lane=lane)
            except ValueError as exc:
                raise EvidenceUnavailable(f"{key} needs evidence. {exc}", [v.gap("environment", exc)]) from exc

    async def recorded(self, key, folder, *, batch=None, idle=None):
        """Record what a comparison misses, one item at a time. Other cases can use the lane in between.

        Only collecting reads the checkout. With batch=self.readers edits continue during a recording.
        """
        cfg, seen = self.p.config.get("verification", {}), set()
        if not cfg.get("recorder") or key not in cfg["references"]:
            return
        while True:
            if idle:
                await idle()
            async with batch or nullcontext():
                if key in self.searched:
                    return
                log = await self.recorder(0, key, folder)
                with log.open(errors="replace") as stream:
                    item = next((line[12:].strip() for line in stream if line.startswith("PORT_RECORD ")), None)
                if item is None:
                    self.searched.add(key)  # Inside the batch, so no edit came in between.
                    return
            if not batch and (failed := self.unrecorded.pop((key, item), None)):
                raise failed  # It failed moments ago, before this batch.
            if item in seen:
                raise EvidenceUnavailable(f"{key} still misses {item} after recording it",
                                          [v.gap("runner", f"{key} still misses {item} after recording it")])
            seen.add(item)
            if idle:
                await idle()
            async with self.recording:
                if (key, item) in self.captured:
                    continue  # Another case recorded it while this one waited.
                with self.db:
                    put(self.db, "recording", key)
                try:
                    await self.recorder(1, key, folder, item=item)
                    self.captured.add((key, item))
                except EvidenceUnavailable as exc:
                    if batch and not idle:
                        self.unrecorded[key, item] = exc
                    raise
                finally:
                    with self.db:
                        put(self.db, "recording", "")

    async def record_first(self, task, folder):
        """Record for a case before it joins a check batch, because edits wait for every batch."""
        steps = v.state(self.p, self.db, task["id"]).get("plan", {}).get("steps", ())
        for key in dict.fromkeys([*task["checks"], *(name for step in steps for name in step["checks"])]):
            try:
                await self.recorded(key, folder, batch=self.readers)
            except EvidenceUnavailable:
                pass  # The comparison itself reports it, in its own place.

    async def record_ahead(self):
        """Use an idle reference lane for later cases. This never parks a case or keeps a run alive."""
        cfg = self.p.config.get("verification", {})
        if not cfg.get("recorder"):
            return

        async def idle():
            while self.recording.locked() or self.lanes["check.json"].locked():
                await asyncio.sleep(0.5)

        users = {}
        for key, task in self.p.items.items():
            for name in dict.fromkeys([*task["checks"], *task.get("references", ())]):
                if name in cfg["references"] and self.chosen(key):
                    users.setdefault(name, []).append(key)
        folder = self.p.local / "runs" / uuid4().hex
        for name in sorted(users, key=lambda name: -max(self.unlocks[key] for key in users[name])):
            if progress.verified(self).issuperset(users[name]):
                continue
            try:
                await self.recorded(name, folder, batch=self.readers, idle=idle)
            except Exception:
                continue  # Its log is in the run folder. A case that needs it tries again.

    async def control(self, key, folder):
        try:
            await self.run_check(key, folder)
        except EvidenceUnavailable as exc:
            if key not in self.gates:
                raise
            await v.evaluate(self, self.gates[key], folder, exc)

    async def verify(self, task, folder):
        folder.mkdir(parents=True, exist_ok=False)
        for key in task["checks"]:
            self.guard()
            try:
                await self.control(key, folder)
            except ValueError as exc:
                raise CheckFailure(key, exc) from exc

    async def investigate(self, task, folder, request):
        while True:
            try:
                await v.consult(self, task, request, folder)
                return
            except v.Request as followup:
                request = followup

    async def prepare(self, task):
        """Use idle slots to prepare direct successors. Never launch their experiments early."""
        key = task["id"]
        folder = self.p.local / "runs" / uuid4().hex
        folder.mkdir(parents=True)
        try:
            async with self.readers:
                await self.run_check(task["evidence_gate"], folder)
        except EvidenceUnavailable as exc:
            if exc.names(task.get("missing_marker", "")):
                try:
                    await self.investigate(task, folder, v.Request("plan", missing=str(exc)))
                except EvidenceUnavailable as gap:
                    self.record(key, "pending", f"Reassess after prerequisite: {gap}")
                    return
                except (ValueError, KeyError, TypeError, RuntimeError, OSError, TimeoutError) as error:
                    self.record(key, "pending", f"Preparation deferred: {str(error) or type(error).__name__}")
                    return
                data = v.state(self.p, self.db, key)
                if data.get("probes"):
                    # Reference observations don't depend on this checkout. Collect them early.
                    try:
                        await v.capture(self, task, folder, data)
                    except (v.Request, EvidenceUnavailable, ValueError, OSError, TimeoutError) as error:
                        note = getattr(error, "context", {}).get("missing") or error
                        self.record(key, "pending", f"Capture deferred: {str(note) or type(error).__name__}")
                        return
        except (ValueError, OSError, TimeoutError) as error:
            self.record(key, "pending", f"Preparation deferred: {str(error) or type(error).__name__}")
            return
        self.record(key, "pending", "Prepared. Awaiting verified prerequisites.")

    async def guard_verified(self, after, lent, folder, wide=False):
        """An edit has to keep the checks of the verified cases that rest on its files. Wide tries every case."""
        cfg = self.p.config.get("verification", {})
        never = {*self.gates, cfg.get("runner"), cfg.get("prober")}
        references = set(cfg.get("references", ()))
        queue, cases = set(), {}
        for key in progress.verified(self):
            stamp = json.loads(meta(self.db, f"fresh:{key}") or "{}")
            if not stamp or not (wide or freshness.touched(self.p, stamp, after)):
                continue
            item = self.p.items[key]
            owner = bool(lent.intersection(item["files"]))
            steps = v.state(self.p, self.db, key).get("plan", {}).get("steps", ())
            names = {name for step in steps for name in step["checks"]} - references
            names.update(name for name in item["checks"] if owner or name not in references)
            for name in names - never:
                cases.setdefault(name, set()).add(key)
                # A check that already needed a repair in this launch is the likeliest to be undone again.
                extra = not owner and name not in self.repaired.get(key, ())
                queue.add((name in references, extra, -self.unlocks[key], key, name))
        until, tried = time.monotonic() + GUARD_SECONDS, set()
        for _, extra, _, _, name in sorted(queue):
            if name in self.ran or name in tried or extra and time.monotonic() >= until:
                continue
            tried.add(name)
            folder.mkdir(parents=True, exist_ok=True)
            try:
                await self.run_check(name, folder)
            except EvidenceUnavailable:
                pass  # Missing proof of another case is not a regression.
            except (ValueError, FileNotFoundError, PermissionError) as exc:
                self.guard()  # A changed plan is no verdict on the edit.
                raise Regression(sorted(cases[name]), name, exc) from exc

    async def recheck_restored(self, broken, folder):
        """Reopen verified cases whose check fails without the edit too, or they would block every edit."""
        folder.mkdir(parents=True, exist_ok=True)
        try:
            await self.run_check(broken.control, folder)
        except EvidenceUnavailable:
            pass
        except (ValueError, FileNotFoundError, PermissionError) as exc:
            self.guard()
            with self.db:
                freshness.refresh(self.p, self.db, changed={}, broken=dict.fromkeys(
                    broken.cases, f"Its check fails without any new edit. {exc}"))
            raise AlreadyBroken(broken, exc) from exc

    async def claim(self, task):
        """Wait until no other repair holds these files. Checks and plans only read them.

        The longest wait goes first. Otherwise a case that needs many files never finds them all free.
        """
        key, names = task["id"], {name.casefold() for name in task["files"]}
        if all(key in self.editing.get(name, ()) for name in names):
            return  # The next in line waits for this case.

        def holders():
            earlier = itertools.takewhile(lambda other: other != key, self.queued)
            full = [others for name in names if len(others := self.editing.get(name, set()) - {key}) >= self.p.sharing]
            return (set().union(*full)
                    | {other for other in earlier if names & self.queued[other]})

        if found := holders():
            self.record(key, "checking", f"Waiting for the repair of {', '.join(sorted(found))} to these files")
            self.queued[key] = names
            try:
                while holders():
                    self.guard()
                    await asyncio.sleep(0.2)
            finally:
                del self.queued[key]
        self.edit(key, names)

    def edit(self, key, names):
        for name in names:
            self.editing.setdefault(name, set()).add(key)

    async def attempt(self, task, row):
        key = task["id"]
        if lent := [name for name in self.scope(key) if name not in task["files"]]:
            task = dict(task, files=self.scope(key), borrowed=lent)
        folder = self.p.local / "runs" / uuid4().hex
        folder.mkdir(parents=True)
        with self.db:
            self.db.execute("UPDATE jobs SET attempt=attempt+1,evidence=? WHERE id=?",
                            (str(folder.relative_to(self.p.local)), key))
            event(self.db, key, "checking", "Checking current behavior")
        used, result = 0, None
        details = {}

        def report(**data):
            nonlocal used
            details.update(data)
            atomic(folder / "attempt.json", json.dumps(details).encode())
            with self.db:
                if "model" in data:
                    self.db.execute("UPDATE jobs SET model=? WHERE id=?", (data["model"], key))
                if "tokens" in data:
                    self.db.execute("UPDATE jobs SET tokens=tokens+? WHERE id=?",
                                    (max(0, data["tokens"] - used), key))
                    used = max(used, data["tokens"])

        try:
            data = v.state(self.p, self.db, key)
            if row["status"] == "replan":
                # Triage has its own retry budget. Preserve the original discrepancy
                # across transport failures instead of retrying the implementation.
                data["triage"] = dict(failure=row["note"], previous_attempt=row["evidence"])
                with self.db:
                    put(self.db, v.state_key(self.p, key), json.dumps(data))
                    self.db.execute("UPDATE jobs SET failures=0, retry=0 WHERE id=?", (key,))
            if data.get("triage"):
                # Triage judges the attempt that failed. Keep what that attempt saw.
                if key in self.observed:
                    self.observed[key]["owner"] = asyncio.current_task()
                else:
                    async with self.readers:
                        progress.observe(self, key)
                try:
                    await self.investigate(task, folder, v.Request("triage", **data["triage"]))
                except Halted:
                    raise
                except (RuntimeError, TimeoutError) as exc:
                    self.fail(key, exc, triage=True)
                    return
                except (ValueError, KeyError, TypeError) as exc:
                    self.fail(key, exc, permanent=True)
                    return
                with self.db:
                    self.db.execute("UPDATE jobs SET failures=0, retry=0 WHERE id=?", (key,))
                if lent := [name for name in self.scope(key) if name not in task["files"]]:
                    # Their owner may be at work. The queue claims the files before the repair starts.
                    self.record(key, "pending", f"Diagnosis needs {', '.join(lent)}. Lent for one repair.")
                    return
                row = self.db.execute("SELECT * FROM jobs WHERE id=?", (key,)).fetchone()
            number = 0
            while True:
                try:
                    await self.observe(task, folder / f"observe-{number}")
                    await self.record_first(task, folder / f"record-{number}")
                    async with self.readers:
                        self.guard()
                        if not number:
                            progress.observe(self, key)
                        self.judge(key)
                        checked = hashes(self.p, task["files"])
                        await self.verify(task, folder / ("precheck" if not number else f"recheck-{number}"))
                except v.Request as request:
                    number += 1
                    await self.investigate(task, folder, request)
                    if set(self.scope(key)) != set(task["files"]):
                        # The queue claims other files before the repair starts.
                        self.record(key, "pending", f"Repair needs {', '.join(self.borrowed.get(key, ()))}. "
                                    "Lent for one repair.")
                        return
                    # The model is done. Show the case as queued for checks, not as planning.
                    self.record(key, "checking", "Waiting for a check lane")
                    continue
                except CheckFailure as exc:
                    self.guard()
                    failed_control, reached = exc.control, exc.progress
                    discrepancy = str(exc)
                    break
                self.guard()
                self.record(key, "verified", "All required checks passed")
                return
            if not task["files"]:
                data = v.state(self.p, self.db, key)
                if data.get("located") or not self.p.config.get("verification"):
                    self.fail(key, discrepancy, permanent=True, kind="check")
                    return
                # The case judges behavior it does not own. Ask a lead once which
                # source is at fault, then repair it under the owner's checks.
                data.update(located=True, triage=dict(
                    failure=discrepancy[-1800:], previous_attempt=str(folder.relative_to(self.p.local)),
                    locate="This case has no editable files. Name the source at fault in handoff."))
                v.save(self.p, self.db, key, data)
                self.record(key, "pending", f"Check fails and the case owns no source. Locating it. {discrepancy}")
                return
            data = v.state(self.p, self.db, key)
            fixes, steps = failed_control, data.get("plan", {}).get("steps", ())
            if fixes == task.get("evidence_gate") and 0 < data.get("repair", 0) <= len(steps):
                fixes += ":" + v.step_id(steps[data["repair"] - 1])  # Each experiment may need its own repair.
            if limit := self.repair_limit(key, fixes):
                self.limited[key] = self.signals.get(key)
                self.fail(key, f"{failed_control} {limit}. Another case may need the opposite. Settle the conflict, "
                          f"then write a new .port/local/recheck/{key}. {discrepancy}",
                          permanent=True, kind="conflict")
                return
            await self.claim(task)
            before = hashes(self.p, task["files"])
            if before != checked:
                self.record(key, "pending", "Another repair changed these files. Recheck first.")
                return
            self.record(key, "working", discrepancy)
            prior = row["note"] + "\n" + discrepancy[-1800:]
            brief = task
            if data.get("actions"):
                brief = dict(task, repair_steps=data["actions"], role="lead")
            if data.get("repair"):
                prior = f"Independent assessment: {data['note']}\n{prior}"
            if data.get("rejected", {}).get("check") == failed_control:
                brief = dict(brief, rejected=data["rejected"])
            result = await self.ask(brief, row["failures"], prior, folder, report)
            atomic(folder / "result.json", json.dumps(result).encode())
            if result["outcome"] == "blocked":
                wanted = result.get("handoff") or []
                note = result["summary"]
                # The fault lies in source outside this case. Lend it instead of stalling.
                try:
                    new = self.extend(task, data, wanted)
                except ValueError as exc:
                    note, new = f"{note} {exc}", []
                if new:
                    v.save(self.p, self.db, key, data)
                    self.record(key, "pending", f"Repair needs {', '.join(new)}. Lent for one repair. {note}")
                    return
                missing = (result.get("evidence") or "").strip()
                if request := v.observation_request(self, task, data, missing):
                    await self.investigate(task, folder, request)
                    self.record(key, "pending", f"Evidence plan revised for the repair. {missing}")
                    return
                if self.p.config.get("verification") and not data.get("actions"):
                    self.record(key, "replan", f"{note} {missing}".strip())
                else:
                    self.fail(key, f"{note} {missing}".strip(), permanent=True,
                              kind="ownership" if wanted else "capture" if missing else "repair")
                return
            if not self.ready(task):
                self.record(key, "pending", "Prerequisite changed during repair")
                return
            before, base = self.rebase(task, before, result), before
            await v.inspect(self, task, before, result, discrepancy, folder)
            deferred = None
            async with self.trial(task, folder, before, result, fixes, failed=failed_control,
                                  reached=reached, moved=before != base) as reached:
                checks = folder / "checks"
                checks.mkdir(exist_ok=True)
                if self.build_check and self.build_check not in task["checks"]:
                    await self.run_check(self.build_check, checks)
                # A later missing proof is distinct from a failed regression.
                # Retain an edit only after the originally failing check passed.
                failed_at = task["checks"].index(failed_control)
                for index, control in enumerate(task["checks"]):
                    try:
                        await self.control(control, checks)
                    except (EvidenceUnavailable, v.Request) as request:
                        if (control == failed_control and isinstance(request, v.Request)
                                and request.context.get("failure") and not request.context.get("improved")):
                            raise ValueError(request.context["failure"]) from request
                        unavailable = (isinstance(request, EvidenceUnavailable)
                                       and not isinstance(request, v.PartialEvidence))
                        if index < failed_at or (control == failed_control and unavailable):
                            raise
                        deferred = request
                        break
                    except Mismatch as exc:
                        if control != failed_control or None in (reached, exc.progress) or exc.progress <= reached:
                            raise
                        # The first difference moved later. Keep that and repair the next one.
                        deferred = v.Request("review", improved=True)
                        break
            if deferred:
                if getattr(deferred, "context", {}).get("improved"):
                    # Fewer experiments fail and no new one does. The next review names the next cause.
                    data = v.state(self.p, self.db, key)
                    data["repair"] = 0
                    v.save(self.p, self.db, key, data)
                    with self.db:
                        self.db.execute("UPDATE jobs SET failures=0 WHERE id=?", (key,))
                    counts = self.repaired[key]
                    counts[fixes] -= 1
                    counts["improved"] = counts.get("improved", 0) + 1
                raise deferred
            self.record(key, "verified", result["summary"])
        except PrerequisiteChanged:
            self.record(key, "pending", "Prerequisite changed while waiting for integration")
        except v.Request:
            # A change unlocked another stage. Recheck outside the writer lease.
            self.record(key, "pending", "Implementation changed. Reassess coverage.")
        except EvidenceUnavailable as exc:
            self.record(key, "evidence", exc)
        except AlreadyBroken as exc:
            self.guard()
            if (key, exc.control) in self.excused:
                self.fail(key, exc)  # It passes on its own and breaks again here. Do not repeat this for free.
            else:
                self.excused.add((key, exc.control))
                self.record(key, "pending", exc)
        except (Halted, Outdated) as exc:
            self.record(key, "pending", exc)
        except (PermissionError, FileNotFoundError) as exc:
            self.fail(key, exc, permanent=True, kind="environment")
        except UnfinishedIntegration:
            raise
        except Exception as exc:
            self.guard()
            # The files lose these edits, yet they may be right about the first of several causes.
            if result and len(json.dumps(result["edits"])) <= REJECTED:
                data = v.state(self.p, self.db, key)
                data["rejected"] = dict(check=failed_control, edits=result["edits"], failure=str(exc)[-3000:])
                v.save(self.p, self.db, key, data)
            self.fail(key, exc)

    def chosen(self, key):
        """A pilot run works on named cases only. Everything else keeps its state."""
        return not self.only or key in self.only

    def room(self):
        """The worker limit counts Codex sessions. Cases queued for a check lane or a file don't hold one."""
        return (len(self.active) - self.readers.occupied - len(self.queued) < self.p.pool
                and len(self.active) < 4 * self.p.pool)

    def summary(self, rows):
        parked = [key for key, row in rows.items() if row["status"] in ("evidence", "blocked")]
        kinds = Counter(item["kind"] for key in parked for item in
                        json.loads(meta(self.db, f"gap:{self.p.version}:{key}") or "[]"))
        pending = sum(row["status"] == "pending" for row in rows.values())
        detail = ", ".join(f"{count} {kind}" for kind, count in kinds.most_common())
        return f"{len(parked)} parked ({detail or 'see notes'}), {pending} await prerequisites."

    def tracked(self):
        """Every input the verified cases rest on."""
        freshness.forget()
        found = {}
        with freshness.scan():
            for key, task in self.p.items.items():
                stamp = freshness.stamp(self.p, self.db, key)
                found.update(stamp["files"])
                if "review" in stamp:  # The approval also covers captures. List them by name.
                    found.update(v.plan_captures(self.p, task, v.state(self.p, self.db, key)["plan"]))
        return found

    async def final(self):
        """Run every check once and report all regressions together."""
        folder = self.p.local / "runs" / uuid4().hex
        folder.mkdir(parents=True)
        self.record("", "checking", "Integrated acceptance run")
        before = self.tracked()
        keys = dict.fromkeys(k for t in self.p.tasks for k in t["checks"])
        opened, broken = set(), []
        for key in keys:
            self.guard()
            # A reopened case runs all its checks again itself. A gate also reads the logs of its earlier checks.
            cases = {k for k, t in self.p.items.items() if key in t["checks"]} - opened
            if not cases:
                continue
            # A parked case wakes on what it saw. Later checks no longer count as its own.
            self.observed = {k: dict(seen, owner=None) for k, seen in self.observed.items() if k in opened}
            progress.observe(self, *cases)
            try:
                await self.control(key, folder)
            except Exception as exc:
                self.guard_plan()  # A changed plan is no verdict on a case. STOP waits until this one is saved.
                broken.append(key)
                self.regressed[key] += 1
                # Its cases passed on their own after each earlier failure, without a repair.
                stuck = self.regressed[key] >= 3
                with freshness.scan():
                    for k in cases:
                        if stuck:
                            # Output this check wrote just now is no reason to wake the case. Later changes are.
                            self.reopened[k] = set(self.generated)
                            self.fail(k, f"{key} failed in {self.regressed[key]} final runs without a retained repair, "
                                      f"but passes when {k} runs alone. Check whether another check changes what it "
                                      f"reads. Then write .port/local/recheck/{k}. {exc}",
                                      permanent=True, kind="conflict")
                            del self.reopened[k]
                        elif isinstance(exc, v.Request):
                            self.record(k, "pending", "Review integrated results again")
                        elif isinstance(exc, EvidenceUnavailable):
                            self.record(k, "evidence", exc)
                        else:
                            self.fail(k, exc)
                opened |= cases
                while True:
                    children = {k for k, t in self.p.items.items() if opened.intersection(t["needs"])} - opened
                    if not children:
                        break
                    for k in children:
                        self.record(k, "pending", "Prerequisite reopened")
                    opened |= children
                # A broken tool would fail every later check too. A later check could restore what a stuck one
                # reads, which would wake its cases for another round.
                if stuck or not isinstance(exc, (v.Request, EvidenceUnavailable, ValueError)):
                    break
        if broken:
            # Keep the moved names. Output that breaks its own reader would otherwise count as new every round.
            self.record("", "running", f"Reopened {', '.join(broken)} after integration")
            return False
        self.guard()
        if moved := progress.unseen(self, "", before, self.tracked()):
            names = ", ".join(sorted(moved)[:4])
            require(self.moves[""][0] < 2, f"Files changed during final checks: {names}")
            self.record("", "running", f"Inputs changed during final checks: {names}. Run them once more.")
            return False
        require(not self.db.execute("SELECT 1 FROM jobs WHERE status!='verified' LIMIT 1").fetchone(),
                "An integrated case is still open")
        self.record("", "complete", f"All checks passed. Evidence in runs/{folder.name}")
        return True

    async def loop(self):
        recording = asyncio.create_task(self.record_ahead())
        try:
            while True:
                self.guard()
                for key, future in list(self.active.items()):
                    if future.done():
                        del self.active[key]
                        self.preparing.discard(key)
                        self.building.discard(key)
                        self.editing = {name: left for name, keys in self.editing.items() if (left := keys - {key})}
                        future.result()
                if time.monotonic() >= self.scan and not self.readers.writers:
                    # New evidence must not wait for an unrelated queue to drain.
                    # A trial in progress would look like changed inputs.
                    self.scan = time.monotonic() + 60
                    self.recheck_inputs()
                rows = {r["id"]: r for r in self.db.execute("SELECT * FROM jobs")}
                done = {k for k, row in rows.items() if row["status"] == "verified"}
                if not self.active and len(done) == len(rows):
                    if await self.final():
                        return
                    continue
                if halt := self.overspent():
                    if not self.active:
                        self.record("", "blocked", f"{halt} {self.summary(rows)} "
                                    "Resolve the listed gaps or raise the limit, then resume.")
                        return
                    await asyncio.wait(self.active.values(), timeout=0.5,
                                       return_when=asyncio.FIRST_COMPLETED)
                    continue
                # Reserve room for evidence and regular repairs while independent
                # builders use disjoint scopes. Never relax readiness for acceptance.
                quiet = time.time() < self.quiet
                candidates = [t for t in implementation.candidates(self, rows, done)
                              if self.chosen(t["id"]) and not quiet]
                self.delayed_builds = {key for key in self.delayed_builds if self.chosen(key)}
                waiting = bool(self.delayed_builds)
                early = {t["id"] for t in candidates} | self.delayed_builds
                for item in candidates:
                    if not self.room() or len(self.building) >= max(1, self.p.pool * 3 // 4):
                        break
                    key = item["id"]
                    names = {name.casefold() for name in item["files"]}
                    if key in self.active or names & self.editing.keys() or any(
                            names & wanted for wanted in self.queued.values()):
                        continue
                    self.edit(key, names)
                    self.building.add(key)
                    self.active[key] = asyncio.create_task(implementation.build(self, item))
                # Drain ordinary work first. Replan stalled cases before declaring the queue blocked.
                # Among ready cases, start with the one that releases the most later work.
                ready = 0
                for item in sorted(self.p.tasks, key=lambda t: (rows[t["id"]]["status"] == "replan",
                                                                -self.unlocks[t["id"]])):
                    key = item["id"]
                    row = rows[key]
                    if key in self.active or key in early or row["status"] not in ("pending", "retry", "replan"):
                        continue
                    if not done.issuperset(item["needs"]) or not self.chosen(key):
                        continue
                    if time.time() < row["retry"]:
                        waiting = True
                        continue
                    if not self.room():
                        ready += 1
                        continue
                    self.active[key] = asyncio.create_task(self.attempt(item, row))
                queue = dict(ready=ready, early=len(early), active=len(self.active),
                             checking=self.readers.occupied)
                if queue != self.queue:
                    self.queue = queue
                    with self.db:
                        put(self.db, "queue", json.dumps(queue))
                ahead = self.p.config.get("verification", {}).get("lookahead", 0)
                if ahead and self.active and not quiet and not candidates and not self.building:
                    upcoming = set(self.active) - self.preparing
                    for item in self.p.tasks:
                        if not self.room() or len(self.preparing) >= ahead:
                            break
                        key = item["id"]
                        needs = set(item["needs"]) - done
                        if (item.get("evidence_gate") and key not in self.active and self.chosen(key)
                                and rows[key]["status"] == "pending" and needs and needs <= upcoming
                                and key not in self.prepared and not v.state(self.p, self.db, key)):
                            self.prepared.add(key)
                            self.preparing.add(key)
                            self.active[key] = asyncio.create_task(self.prepare(item))
                if self.active:
                    await asyncio.wait(self.active.values(), timeout=0.5,
                                       return_when=asyncio.FIRST_COMPLETED)
                elif waiting:
                    await asyncio.sleep(0.5)
                elif self.recheck_inputs():
                    continue
                else:
                    scope = f"Selection {', '.join(sorted(self.only))} stopped. " if self.only else ""
                    self.record("", "blocked", f"{scope}No runnable case. {self.summary(rows)} "
                                "Run the gaps command for the next action per case.")
                    return
        finally:
            self.closing = True
            tasks = [recording, *self.active.values()]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


def downstream(project):
    """How many later cases each case holds back, through any path."""
    children = {key: set() for key in project.items}
    for task in project.tasks:
        for need in task["needs"]:
            children[need].add(task["id"])
    counts = {}
    for key in project.items:
        seen, todo = set(), [key]
        while todo:
            for child in children[todo.pop()] - seen:
                seen.add(child)
                todo.append(child)
        counts[key] = len(seen)
    return counts


async def execute(project, db, mode, worker=run_worker, *, build_check=None, only=()):
    if build_check is not None:
        require(build_check in project.config.get("verification", {}).get("controls", []),
                "Build ahead requires a configured offline control")
    scheduler = Scheduler(project, db, worker, build_check, only)
    task = None
    try:
        scheduler.start(mode)
        task = asyncio.create_task(scheduler.loop())
        while not task.done():
            (project.local / "heartbeat").touch()
            count = str(len(project.worker_sessions))
            if meta(db, "sessions") != count:
                with db:
                    put(db, "sessions", count)
            if project.stop.exists():
                break
            await asyncio.wait([task], timeout=0.5)
        # The loop may already be stopping its cases. A second cancel would cut
        # off their cleanup, so wait without passing one on.
        if not scheduler.closing:
            task.cancel()
        await asyncio.wait([task])
        task.result()
    except asyncio.CancelledError:
        if task is not None:
            if not scheduler.closing and not task.cancelling():
                task.cancel()
            await asyncio.wait([task])
        if (project.local / "integration.json").exists():
            try:
                reconcile(project)
            except (ValueError, OSError) as error:
                scheduler.record("", "blocked", f"Paused during an unfinished trial. {error}")
                raise
        scheduler.record("", "paused", "Run interrupted")
    except Exception as error:
        # Startup reconciliation and invalid plans require operator input.
        status = "blocked" if task is None or isinstance(error, (ValueError, UnfinishedIntegration)) else "failed"
        scheduler.record("", status, error)
        raise
