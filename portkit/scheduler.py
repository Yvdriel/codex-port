"""Durable dependency queue. Only the scheduler integrates and checks changes."""
import asyncio
import json
import time
from contextlib import AsyncExitStack, asynccontextmanager
from uuid import uuid4

from . import implementation, verification as v
from .baseline import migrate
from .integration import EvidenceUnavailable, apply, atomic, check, hashes, lease_name, reconcile
from .project import Project, event, meta, put, require
from .worker import run_worker


class UnfinishedIntegration(Exception):
    """Only the exclusive writer can leave an unresolved integration."""


class Scheduler:
    def __init__(self, project, db, worker=run_worker, build_check=None):
        self.build_check = build_check
        self.building = set()
        self.p, self.db, self.worker = project, db, worker
        self.inputs = self.timestamps()
        self.serial = asyncio.Lock()
        self.readers = asyncio.Semaphore(project.pool)
        self.lanes = {name: asyncio.Lock() for name in ("offline-check.json", "check.json")}
        self.active = {}
        self.preparing = set()
        self.prepared = set()
        self.gates = {t["evidence_gate"]: t for t in project.tasks if "evidence_gate" in t}

    def timestamps(self):
        return tuple((s.st_mtime_ns, s.st_size, s.st_ino)
                     for s in ((self.p.base / f).stat() for f in ("profile.toml", "roadmap.json")))

    def guard(self):
        if self.p.stop.exists():
            raise asyncio.CancelledError
        if self.timestamps() != self.inputs:
            require(Project(self.p.root).version == self.p.version, "Plan changed while running")
            self.inputs = self.timestamps()

    def record(self, key, status, message):
        with self.db:
            event(self.db, key, status, message)

    def start(self, mode):
        phase = meta(self.db, "phase")
        require(mode in ("resume", "recover") or phase == "ready", "Use resume for existing runs")
        require(not self.p.stop.exists(), "STOP exists. Explicitly resume when ready.")
        reconcile(self.p)
        with self.db:
            migrate(self.p, self.db)
            if mode == "resume":
                paused = self.db.execute("""SELECT id FROM jobs
                                            WHERE status IN ('blocked','retry','evidence','replan')""")
                for key, in paused.fetchall():
                    data = v.state(self.p, self.db, key)
                    if data:
                        data.pop("actions", None)
                        data.pop("reconsidered", None)
                        data["round"] = 0
                        if data.get("plan", {}).get("blocker"):
                            data.pop("plan")
                        put(self.db, v.state_key(self.p, key), json.dumps(data))
                self.db.execute("""UPDATE jobs SET status='pending', failures=0, retry=0
                                   WHERE status IN ('blocked','retry','evidence','replan')""")
            for row in self.db.execute("SELECT id FROM jobs WHERE status IN ('working','checking','planning','reviewing')").fetchall():
                event(self.db, row[0], "pending", "Recovered incomplete attempt. Recheck first.")
            event(self.db, "", "running", mode)

    def fail(self, key, error, permanent=False):
        note = str(error) or type(error).__name__
        quota = any(x in note.lower() for x in ("rate limit", "usage limit", "429", "quota"))
        with self.db:
            self.db.execute("UPDATE jobs SET failures=failures+1 WHERE id=?", (key,))
            n = self.db.execute("SELECT failures FROM jobs WHERE id=?", (key,)).fetchone()[0]
            if not permanent and n >= 3 and not quota and self.p.config.get("verification") \
                    and self.p.items[key]["files"] and not v.state(self.p, self.db, key).get("actions"):
                event(self.db, key, "replan", note)
            elif permanent or (n >= 3 and not quota):
                event(self.db, key, "blocked", note)
            else:
                delay = min(3600, (60 if quota else 2) * 2 ** min(n - 1, 6))
                self.db.execute("UPDATE jobs SET retry=? WHERE id=?", (time.time() + delay, key))
                event(self.db, key, "retry", note)

    @asynccontextmanager
    async def writing(self):
        # Drain complete verification batches before changing their inputs.
        # Only one writer may acquire permits, even on cancellation.
        async with self.serial, AsyncExitStack() as stack:
            for _ in range(self.p.pool):
                await stack.enter_async_context(self.readers)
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

    async def run_check(self, key, folder, **kwargs):
        async with self.lanes[lease_name(self.p, key)]:
            self.guard()
            return await check(self.p, key, folder, **kwargs)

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
            await self.control(key, folder)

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
            if task.get("missing_marker", "") in str(exc):
                try:
                    await self.investigate(task, folder, v.Request("plan", missing=str(exc)))
                except EvidenceUnavailable as gap:
                    self.record(key, "pending", f"Reassess after prerequisite: {gap}")
                    return
                except (ValueError, KeyError, TypeError, RuntimeError, OSError, TimeoutError) as error:
                    self.fail(key, error, permanent=isinstance(error, PermissionError))
                    return
        except (ValueError, OSError, TimeoutError):
            pass  # The normal attempt owns the verdict.
        self.record(key, "pending", "Prepared. Awaiting verified prerequisites.")

    async def attempt(self, task, row):
        key = task["id"]
        folder = self.p.local / "runs" / uuid4().hex
        folder.mkdir(parents=True)
        with self.db:
            self.db.execute("UPDATE jobs SET attempt=attempt+1,evidence=? WHERE id=?",
                            (str(folder.relative_to(self.p.local)), key))
            event(self.db, key, "checking", "Checking current behavior")
        used = 0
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
            if row["status"] == "replan":
                request = v.Request("triage", failure=row["note"], previous_attempt=row["evidence"])
                try:
                    await self.investigate(task, folder, request)
                except (ValueError, KeyError, TypeError, RuntimeError, TimeoutError) as exc:
                    self.fail(key, exc, permanent=True)
                    return
                with self.db:
                    self.db.execute("UPDATE jobs SET failures=0, retry=0 WHERE id=?", (key,))
            number = 0
            while True:
                try:
                    async with self.readers:
                        self.guard()
                        await self.verify(task, folder / ("precheck" if not number else f"recheck-{number}"))
                except v.Request as request:
                    number += 1
                    await self.investigate(task, folder, request)
                    continue
                except ValueError as exc:
                    self.guard()
                    discrepancy = str(exc)
                    break
                self.guard()
                self.record(key, "verified", "All required checks passed")
                return
            if not task["files"]:
                self.fail(key, discrepancy, permanent=True)
                return
            before = hashes(self.p, task["files"])
            self.record(key, "working", discrepancy)
            prior = (row["note"] + "\n" + discrepancy)[-1800:]
            data = v.state(self.p, self.db, key)
            brief = task
            if data.get("actions"):
                brief = dict(task, repair_steps=data["actions"], role="lead")
            if data.get("repair"):
                prior = f"Independent assessment: {data['note']}\n{prior}"
            async with asyncio.timeout(self.p.timeout):
                result = await self.worker(self.p, brief, row["failures"], prior, folder, report)
            atomic(folder / "result.json", json.dumps(result).encode())
            if result["outcome"] == "blocked":
                if self.p.config.get("verification") and not data.get("actions"):
                    self.record(key, "replan", result["summary"])
                else:
                    self.fail(key, result["summary"], permanent=True)
                return
            async with self.writing():
                apply(self.p, task, before, result, folder)
                self.record(key, "checking", result["summary"])
                await self.verify(task, folder / "checks")
                self.guard()
                self.record(key, "verified", result["summary"])
        except v.Request:
            # A change unlocked another stage. Recheck outside the writer lease.
            self.record(key, "pending", "Implementation changed. Reassess coverage.")
        except EvidenceUnavailable as exc:
            self.record(key, "evidence", exc)
        except (PermissionError, FileNotFoundError) as exc:
            self.fail(key, exc, permanent=True)
        except UnfinishedIntegration:
            raise
        except Exception as exc:
            self.guard()
            self.fail(key, exc)

    async def final(self):
        folder = self.p.local / "runs" / uuid4().hex
        folder.mkdir(parents=True)
        self.record("", "checking", "Integrated acceptance run")
        files = {f for t in self.p.tasks for f in t["files"]}
        before = hashes(self.p, files)
        keys = dict.fromkeys(k for t in self.p.tasks for k in t["checks"])
        for key in keys:
            self.guard()
            try:
                await self.control(key, folder)
            except Exception as exc:
                failed = {k for k, t in self.p.items.items() if key in t["checks"]}
                for k in failed:
                    if isinstance(exc, v.Request):
                        self.record(k, "pending", "Review integrated results again")
                    elif isinstance(exc, EvidenceUnavailable):
                        self.record(k, "evidence", exc)
                    else:
                        self.fail(k, exc)
                while True:
                    children = {k for k, t in self.p.items.items() if failed.intersection(t["needs"])} - failed
                    if not children:
                        break
                    for k in children:
                        self.record(k, "pending", "Prerequisite reopened")
                    failed.update(children)
                self.record("", "running", f"Reopened {key} after integration")
                return False
        self.guard()
        require(hashes(self.p, files) == before, "Files changed during final checks")
        require(not self.db.execute("SELECT 1 FROM jobs WHERE status!='verified' LIMIT 1").fetchone(),
                "An integrated case is still open")
        self.record("", "complete", f"All checks passed. Evidence in runs/{folder.name}")
        return True

    async def loop(self):
        try:
            while True:
                self.guard()
                for key, future in list(self.active.items()):
                    if future.done():
                        del self.active[key]
                        self.preparing.discard(key)
                        self.building.discard(key)
                        future.result()
                rows = {r["id"]: r for r in self.db.execute("SELECT * FROM jobs")}
                done = {k for k, row in rows.items() if row["status"] == "verified"}
                if not self.active and len(done) == len(rows):
                    if await self.final():
                        return
                    continue
                claimed = {f.casefold() for k in self.active for f in self.p.items[k]["files"]}
                waiting = False
                # Reserve room for evidence and regular repairs while independent
                # builders use disjoint scopes. Never relax readiness for acceptance.
                candidates = implementation.candidates(self, rows, done)
                early = {t["id"] for t in candidates}
                for item in candidates:
                    if len(self.active) >= self.p.pool or len(self.building) >= max(1, self.p.pool * 3 // 4):
                        break
                    key = item["id"]
                    names = {name.casefold() for name in item["files"]}
                    if key in self.active or claimed & names:
                        continue
                    claimed.update(names)
                    self.building.add(key)
                    self.active[key] = asyncio.create_task(implementation.build(self, item))
                # Drain ordinary work first. Replan stalled cases before declaring the queue blocked.
                for item in sorted(self.p.tasks, key=lambda t: rows[t["id"]]["status"] == "replan"):
                    if len(self.active) >= self.p.pool:
                        break
                    key = item["id"]
                    row = rows[key]
                    if key in self.active or key in early or row["status"] not in ("pending", "retry", "replan"):
                        continue
                    if not done.issuperset(item["needs"]):
                        continue
                    if time.time() < row["retry"]:
                        waiting = True
                        continue
                    names = {f.casefold() for f in item["files"]}
                    if claimed & names:
                        continue
                    claimed.update(names)
                    self.active[key] = asyncio.create_task(self.attempt(item, row))
                ahead = self.p.config.get("verification", {}).get("lookahead", 0)
                if ahead and self.active and not candidates and not self.building:
                    upcoming = set(self.active) - self.preparing
                    for item in self.p.tasks:
                        if len(self.active) >= self.p.pool or len(self.preparing) >= ahead:
                            break
                        key = item["id"]
                        needs = set(item["needs"]) - done
                        if (item.get("evidence_gate") and key not in self.active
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
                elif v.reconsider(self, rows, done):
                    continue
                else:
                    self.record("", "blocked", "No runnable case. Inspect missing evidence and blocked prerequisites.")
                    return
        finally:
            for task in self.active.values():
                task.cancel()
            await asyncio.gather(*self.active.values(), return_exceptions=True)


async def execute(project, db, mode, worker=run_worker, *, build_check=None):
    if build_check is not None:
        require(build_check in project.config.get("verification", {}).get("controls", []),
                "Build ahead requires a configured offline control")
    scheduler = Scheduler(project, db, worker, build_check)
    scheduler.start(mode)
    task = asyncio.create_task(scheduler.loop())
    try:
        while not task.done():
            (project.local / "heartbeat").touch()
            if project.stop.exists():
                task.cancel()
                break
            await asyncio.wait([task], timeout=0.5)
        await task
    except asyncio.CancelledError:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        scheduler.record("", "paused", "Run interrupted")
    except Exception as error:
        scheduler.record("", "blocked", error)
        raise
