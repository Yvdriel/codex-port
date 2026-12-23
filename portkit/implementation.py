"""An optional, bounded implementation pass. Never records verification."""
import json
from random import uniform
import time
from uuid import uuid4

from .integration import EvidenceUnavailable, atomic, hashes
from .progress import inputs
from .project import event, meta, put
from .verification import inspect, state


def marker(s, key):
    return f"build:{s.p.version}:{key}"


def candidates(s, rows, done):
    s.delayed_builds = set()
    if not s.build_check:
        return []
    ready = []
    for task in s.p.tasks:
        key = task["id"]
        if (key in s.active or rows[key]["status"] != "pending" or not task["files"]
                or task.get("external_evidence") or s.repair_limit(key, s.build_check)):
            continue
        if task.get("evidence_gate"):
            if not task.get("missing_marker", "").strip():
                continue
        elif done.issuperset(task["needs"]):
            continue  # A ready case without a gate takes the ordinary path.
        saved = json.loads(meta(s.db, marker(s, key)) or "{}")
        if saved and saved.get("outcome") != "retry":
            continue
        if saved.get("retry_at", 0) > time.time():
            s.delayed_builds.add(key)
            continue
        ready.append(task)
    return sorted(ready, key=lambda t: (len(set(t["needs"]) - done), -s.unlocks[t["id"]]))


async def integrate(s, task, folder, before, result):
    async with s.trial(task, folder, before, result, s.build_check, early=True):
        if task.get("evidence_gate"):
            for key in dict.fromkeys([s.build_check, *task["checks"][:-1]]):
                if key in s.p.config["verification"]["controls"]:
                    await s.run_check(key, folder)
            return
        # Without a proof gate the case's own checks are the whole acceptance.
        trial = folder / "trial"
        trial.mkdir()
        for key in dict.fromkeys([s.build_check, *task["checks"]]):
            await s.run_check(key, trial)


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

    from .scheduler import AlreadyBroken, Halted

    saved = json.loads(meta(s.db, marker(s, key)) or "{}")
    attempts = saved.get("attempts", 0) + 1
    done = {r[0] for r in s.db.execute("SELECT id FROM jobs WHERE status='verified'")}
    stamp = inputs(s.p, task, done, extra=[s.build_check])

    def finish(note, outcome="deferred"):
        retry_at = 0
        if outcome == "retry":
            if attempts >= 3:
                outcome = "exhausted"
            else:
                retry_at = time.time() + uniform(1.5, 2) * 2 ** (attempts - 1)
        with s.db:
            put(s.db, marker(s, key), json.dumps(dict(path=str(folder.relative_to(s.p.local)),
                applied=outcome == "applied", summary=note[:1200], inputs=stamp,
                files=hashes(s.p, task["files"]) if outcome == "applied" else None,
                available=sorted(done.intersection(task["needs"])),
                outcome=outcome, attempts=attempts, retry_at=retry_at)))
            event(s.db, key, "pending", note)

    s.record(key, "checking", "Checking for existing proof before implementation")
    try:
        prior = state(s.p, s.db, key).get("note", "")
        try:
            async with s.readers:
                if gate := task.get("evidence_gate"):
                    await s.run_check(gate, folder)
                else:
                    for control in task["checks"]:
                        await s.run_check(control, folder)
        except EvidenceUnavailable as gap:
            if not task.get("evidence_gate") or not gap.names(task["missing_marker"]):
                finish(str(gap))
                return
        except ValueError as failure:
            if task.get("evidence_gate"):
                raise
            prior = str(failure)
        else:
            finish("Existing proof. Awaiting normal checks.", "proof")
            return
        before = hashes(s.p, task["files"])
        s.record(key, "working", "Independent implementation · final verification pending")
        brief = dict(task, build_ahead=True)
        result = await s.ask(brief, 0, prior[-1200:], folder, report)
        s.guard()
        atomic(folder / "result.json", json.dumps(result).encode())
        if result["outcome"] == "blocked" or not result["edits"]:
            finish(result["summary"], "declined")
            return
        before = s.rebase(task, before, result)
        await inspect(s, task, before, result, prior, folder)
        await integrate(s, task, folder, before, result)
        finish("Offline checks passed. Awaiting verification. " + result["summary"], "applied")
    except Halted as limit:
        # A spending limit is no verdict on this case. Keep its attempts.
        s.record(key, "pending", limit)
    except (ValueError, KeyError, TypeError, OSError, RuntimeError, TimeoutError, EvidenceUnavailable) as exc:
        transient = isinstance(exc, (TimeoutError, RuntimeError, ConnectionError, AlreadyBroken))
        finish(f"Implementation deferred: {str(exc) or type(exc).__name__}", "retry" if transient else "failed")
