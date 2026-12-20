"""An optional, bounded implementation pass. Never records verification."""
import asyncio
import json
from uuid import uuid4

from .integration import EvidenceUnavailable, apply, atomic, hashes, reconcile
from .project import event, meta, put, require
from .verification import state


def marker(s, key):
    return f"build:{s.p.version}:{key}"


def candidates(s, rows, done):
    if not s.build_check:
        return []
    ready = [t for t in s.p.tasks if rows[t["id"]]["status"] == "pending"
             and t["files"] and t.get("evidence_gate") and t.get("missing_marker", "").strip()
             and not t.get("external_evidence") and not meta(s.db, marker(s, t["id"]))]
    return sorted(ready, key=lambda t: len(set(t["needs"]) - done))


async def integrate(s, task, folder, before, result):
    async with s.writing():
        after = apply(s.p, task, before, result, folder, trial=True)
        require(after, "Empty implementation")
        journal = s.p.local / "integration.json"
        try:
            s.record(task["id"], "checking", f"Testing implementation · {s.build_check}")
            for key in dict.fromkeys([s.build_check, *task["checks"][:-1]]):
                if key in s.p.config["verification"]["controls"]:
                    await s.run_check(key, folder)
            s.guard()
            require(hashes(s.p, after) == after, "Concurrent implementation change")
        except BaseException:
            reconcile(s.p)
            raise
        journal.unlink()


async def build(s, task):
    key = task["id"]
    folder = s.p.local / "runs" / uuid4().hex
    folder.mkdir(parents=True)
    used, details = 0, {}

    def report(**data):
        nonlocal used
        details.update(data)
        atomic(folder / "attempt.json", json.dumps(details).encode())
        total = max(used, data.get("tokens", 0))
        with s.db:
            s.db.execute("UPDATE jobs SET tokens=tokens+?,model=COALESCE(?,model) WHERE id=?",
                         (total-used, data.get("model"), key))
        used = total

    def finish(note, applied=False):
        with s.db:
            put(s.db, marker(s, key), json.dumps(dict(path=str(folder.relative_to(s.p.local)),
                                                     applied=applied, summary=note[:1200])))
            event(s.db, key, "pending", note)

    s.record(key, "checking", "Checking for existing proof before implementation")
    try:
        try:
            async with s.readers:
                await s.run_check(task["evidence_gate"], folder)
        except EvidenceUnavailable as gap:
            if task["missing_marker"] not in str(gap):
                finish(str(gap))
                return
        else:
            finish("Existing proof. Awaiting normal checks.")
            return
        before = hashes(s.p, task["files"])
        prior = state(s.p, s.db, key).get("note", "")
        s.record(key, "working", "Independent implementation · final verification pending")
        brief = dict(task, build_ahead=True)
        async with asyncio.timeout(s.p.timeout):
            result = await s.worker(s.p, brief, 0, prior[-1200:], folder, report)
        s.guard()
        atomic(folder / "result.json", json.dumps(result).encode())
        if result["outcome"] == "blocked" or not result["edits"]:
            finish(result["summary"])
            return
        await integrate(s, task, folder, before, result)
        finish("Offline checks passed. Awaiting verification. " + result["summary"], True)
    except (ValueError, KeyError, TypeError, OSError, RuntimeError, TimeoutError, EvidenceUnavailable) as exc:
        if (s.p.local / "integration.json").exists() and not s.serial.locked():
            raise
        finish(f"Implementation deferred: {exc or type(exc).__name__}")
