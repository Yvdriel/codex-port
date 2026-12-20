"""Durable dependency queue. Only the scheduler integrates and checks changes."""
import asyncio
import json
import time
from uuid import uuid4

from .baseline import migrate
from .integration import EvidenceUnavailable, apply, atomic, check, hashes, reconcile
from .project import Project, event, meta, require
from .worker import run_worker


class Scheduler:
    def __init__(self, project, db, worker=run_worker):
        self.p, self.db, self.worker = project, db, worker
        self.inputs = self.timestamps()
        self.serial = asyncio.Lock()
        self.active = {}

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
                self.db.execute("""UPDATE jobs SET status='pending', failures=0, retry=0
                                   WHERE status IN ('blocked','retry','evidence')""")
            for row in self.db.execute("SELECT id FROM jobs WHERE status IN ('working','checking')").fetchall():
                event(self.db, row[0], "pending", "Recovered incomplete attempt. Recheck first.")
            event(self.db, "", "running", mode)

    def fail(self, key, error, permanent=False):
        note = str(error) or type(error).__name__
        quota = any(x in note.lower() for x in ("rate limit", "usage limit", "429", "quota"))
        with self.db:
            self.db.execute("UPDATE jobs SET failures=failures+1 WHERE id=?", (key,))
            n = self.db.execute("SELECT failures FROM jobs WHERE id=?", (key,)).fetchone()[0]
            if permanent or (n >= 3 and not quota):
                event(self.db, key, "blocked", note)
            else:
                delay = min(3600, (60 if quota else 2) * 2 ** min(n - 1, 6))
                self.db.execute("UPDATE jobs SET retry=? WHERE id=?", (time.time() + delay, key))
                event(self.db, key, "retry", note)

    async def verify(self, task, folder):
        folder.mkdir(parents=True, exist_ok=False)
        for key in task["checks"]:
            self.guard()
            await check(self.p, key, folder)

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
            async with self.serial:
                try:
                    await self.verify(task, folder / "precheck")
                except ValueError as exc:
                    discrepancy = str(exc)
                else:
                    self.record(key, "verified", "Existing behavior passed all checks")
                    return
            if not task["files"]:
                self.fail(key, discrepancy, permanent=True)
                return
            before = hashes(self.p, task["files"])
            self.record(key, "working", discrepancy)
            prior = (row["note"] + "\n" + discrepancy)[-1800:]
            async with asyncio.timeout(self.p.timeout):
                result = await self.worker(self.p, task, row["failures"], prior, folder, report)
            atomic(folder / "result.json", json.dumps(result).encode())
            if result["outcome"] == "blocked":
                self.fail(key, result["summary"], permanent=True)
                return
            async with self.serial:
                self.guard()
                apply(self.p, task, before, result, folder)
                self.record(key, "checking", result["summary"])
                await self.verify(task, folder / "checks")
                self.record(key, "verified", result["summary"])
        except EvidenceUnavailable as exc:
            self.record(key, "evidence", exc)
        except (PermissionError, FileNotFoundError) as exc:
            self.fail(key, exc, permanent=True)
        except Exception as exc:
            if (self.p.local / "integration.json").exists():
                raise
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
                await check(self.p, key, folder)
            except Exception as exc:
                failed = {k for k, t in self.p.items.items() if key in t["checks"]}
                for k in failed:
                    if isinstance(exc, EvidenceUnavailable):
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
        self.record("", "complete", f"All checks passed. Evidence in runs/{folder.name}")
        return True

    async def loop(self):
        try:
            while True:
                self.guard()
                for key, future in list(self.active.items()):
                    if future.done():
                        del self.active[key]
                        future.result()
                rows = {r["id"]: r for r in self.db.execute("SELECT * FROM jobs")}
                done = {k for k, row in rows.items() if row["status"] == "verified"}
                if not self.active and len(done) == len(rows):
                    if await self.final():
                        return
                    continue
                claimed = {f.casefold() for k in self.active for f in self.p.items[k]["files"]}
                waiting = False
                for item in self.p.tasks:
                    if len(self.active) >= self.p.pool:
                        break
                    key = item["id"]
                    row = rows[key]
                    if key in self.active or row["status"] not in ("pending", "retry"):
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
                if self.active:
                    await asyncio.wait(self.active.values(), timeout=0.5,
                                       return_when=asyncio.FIRST_COMPLETED)
                elif waiting:
                    await asyncio.sleep(0.5)
                else:
                    self.record("", "blocked", "No runnable case. Inspect missing evidence and blocked prerequisites.")
                    return
        finally:
            for task in self.active.values():
                task.cancel()
            await asyncio.gather(*self.active.values(), return_exceptions=True)


async def execute(project, db, mode, worker=run_worker):
    scheduler = Scheduler(project, db, worker)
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
