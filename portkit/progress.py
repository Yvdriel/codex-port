"""Persist the inputs that justify waking a parked case, separately from approval."""
import json
from hashlib import file_digest

from . import freshness, verification as v
from .project import digest, event, meta, put


def inputs(p, task, done, inventory=None, extra=()):
    # A missing receipt and an actual receipt must never have the same identity.
    folder = p.local / "comparisons" / task["id"]
    files = [folder / name for name in ("input.bin", "expected.json", "repeat.json",
                                         "actual.json", "review.json")]
    # Optional per-case signal for prerequisites outside the checkout.
    files.append(p.local / "recheck" / task["id"])
    captures = v.relevant_inventory(p, task, inventory)
    for pair in captures:
        files.append(p.local / "references" / pair / "hashes.json")
    artifacts = {}
    for path in files:
        if path.is_file() and path.resolve() == path:
            with path.open("rb") as stream:
                artifacts[str(path.relative_to(p.local))] = file_digest(stream, "sha256").hexdigest()
    dependencies = {key: [key in done, freshness.sources(p, p.items[key])] for key in task["needs"]}
    controls = set(extra).union(task.get("references", ()))
    values = [freshness.sources(p, task, controls), dependencies, captures, artifacts]
    return digest(json.dumps(values, sort_keys=True).encode())


def waiting_inputs(s, key, done, inventory=None):
    data = v.state(s.p, s.db, key)
    controls = {check for step in data.get("plan", {}).get("steps", ())
                for check in step.get("checks", ()) if check in s.p.checks}
    return inputs(s.p, s.p.items[key], done, inventory, controls)


def parked(s, key):
    done = {r[0] for r in s.db.execute("SELECT id FROM jobs WHERE status='verified'")}
    put(s.db, f"wait:{s.p.version}:{key}", waiting_inputs(s, key, done))


def reconsider(s, rows, done, previous=()):
    """Only revisit changed gaps. Never reset every budget on explicit resume."""
    p, db = s.p, s.db
    inventory = v.inventory(p)
    opened = False
    for key, row in rows.items():
        if key in s.active or row["status"] not in ("evidence", "blocked", "pending"):
            continue
        task = p.items[key]
        build = f"build:{p.version}:{key}"
        mark = json.loads(meta(db, build) or "{}") if s.build_check else {}
        retry = False
        if mark and not mark["applied"]:
            # A temporary loss of verification is not a new opportunity to build.
            # Remember already available prerequisites across the initial stamp migration.
            if "inputs" not in mark:
                mark["available"] = sorted(set(previous).intersection(task["needs"]))
            available = done.union(mark.get("available", ()))
            stamp = inputs(p, task, available, inventory, [s.build_check])
            if "inputs" not in mark and not mark["summary"].startswith("Implementation deferred"):
                # Legacy refusals have no input snapshot. Do not spend one worker per refusal.
                mark["inputs"] = stamp
                put(db, build, json.dumps(mark))
            elif mark.get("inputs") != stamp:
                db.execute("DELETE FROM meta WHERE key=?", (build,))
                retry = True
        if row["status"] == "pending":
            opened |= retry
            continue
        if not done.issuperset(task["needs"]):
            continue
        pin = f"wait:{p.version}:{key}"
        now = waiting_inputs(s, key, done, inventory)
        if not retry and meta(db, pin) == now:
            continue
        data = v.state(p, db, key)
        if data:
            # Keep completed measurements, the old plan and report for rechecking.
            # An updated planner can then ask only for what is still missing.
            for field in ("actions", "triage", "reconsidered", "approved", "repair", "reviews"):
                data.pop(field, None)
            data["round"] = 0
            data["revisit_gap"] = bool(meta(db, pin)) and v.has_gap(data.get("plan", {}))
            data["inventory"] = v.relevant_inventory(p, task, inventory)
            put(db, v.state_key(p, key), json.dumps(data))
        db.execute("UPDATE jobs SET failures=0, retry=0 WHERE id=?", (key,))
        event(db, key, "pending", "Recheck changed inputs" if meta(db, pin)
              else "Reassess previous result under current verification rules")
        opened = True
    return opened
