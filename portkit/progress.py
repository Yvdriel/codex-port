"""Persist the inputs that justify waking a parked case, separately from approval."""
import asyncio
from contextlib import contextmanager
import json
from hashlib import file_digest

from . import freshness, verification as v
from .integration import hashes
from .project import digest, event, meta, put

LOCAL, MOVED = ".port/local/", "2:moved"


def receipts(p, task, captures):
    """Hash the private files that can settle a case, keyed by their path under .port/local."""
    folder = p.local / "comparisons" / task["id"]
    files = [folder / name for name in ("input.bin", "expected.json", "repeat.json",
                                         "actual.json", "review.json")]
    # Optional per-case signal for prerequisites outside the checkout.
    files.append(p.local / "recheck" / task["id"])
    for pair in captures:
        files.append(p.local / "references" / pair / "hashes.json")
    artifacts = {}
    for path in files:
        if path.is_file() and path.resolve() == path:
            with path.open("rb") as stream:
                artifacts[str(path.relative_to(p.local))] = file_digest(stream, "sha256").hexdigest()
    return artifacts


def recordings(p, entries):
    """Hash every file of the named captures."""
    return {str(path.relative_to(p.root)): freshness.file_hash(path)
            for entry in entries for path in (p.local / "references" / entry).rglob("*")
            if path.resolve() == path and path.is_file()}


def inputs(p, task, done, inventory=None, extra=()):
    # A missing receipt and an actual receipt must never have the same identity.
    captures = v.relevant_inventory(p, task, inventory)
    artifacts = receipts(p, task, captures)
    dependencies = {key: [key in done, freshness.sources(p, p.items[key])] for key in task["needs"]}
    controls = set(extra).union(task.get("references", ()))
    values = [freshness.sources(p, task, controls), dependencies, captures, artifacts]
    return digest(json.dumps(values, sort_keys=True).encode())


def waiting_inputs(s, key, done, inventory=None, *, legacy=False):
    data = v.state(s.p, s.db, key)
    task = s.p.items[key]
    controls = {check for step in data.get("plan", {}).get("steps", ())
                for check in step.get("checks", ()) if check in s.p.checks}
    stamp = inputs(s.p, task, done, inventory, controls)
    if legacy:
        return stamp
    # Wake on everything an approval would hash. A manifest alone misses a replay
    # outside the named inventory and a raw file restored under an unchanged manifest.
    captures = v.plan_captures(s.p, task, data.get("plan", {}))
    captures.update(recordings(s.p, v.relevant_inventory(s.p, task, inventory)))
    return "2:" + digest(json.dumps([stamp, captures], sort_keys=True).encode())


def verified(s):
    return {r[0] for r in s.db.execute("SELECT id FROM jobs WHERE status='verified'")}


def private_facts(s, key, plan):
    """Receipts and captures. These are the inputs a check may write itself."""
    p, task = s.p, s.p.items[key]
    entries = v.relevant_inventory(p, task)
    found = {**v.plan_captures(p, task, plan), **recordings(p, entries)}
    found.update({f"{LOCAL}{name}": value for name, value in receipts(p, task, entries).items()})
    return found


def controls(s, key, plan):
    """The checks a saved plan uses and those a new plan could select."""
    names = {check for step in plan.get("steps", ()) for check in step.get("checks", ())
             if check in s.p.checks}
    return names.union(v.options(s.p, s.p.items[key]) if s.p.items[key].get("evidence_gate") else ())


def facts(s, key, plan):
    """Every input a gap may rest on, including all checks a new plan could select."""
    p, task, done = s.p, s.p.items[key], verified(s)
    found = private_facts(s, key, plan)
    found.update(freshness.sources(p, task, controls(s, key, plan)))
    for need in task["needs"]:
        found["need", need] = need in done
        found.update(freshness.sources(p, p.items[need]))
    return found


def files(cases):
    return {name for seen in cases for name in seen["facts"] if isinstance(name, str)}


def watched(s):
    """The inputs of every observed case. One case's check may write what another reads."""
    return files(s.observed.values()), {
        pattern for key, seen in s.observed.items()
        for task in (s.p.items[key], *(s.p.items[need] for need in s.p.items[key]["needs"]))
        for pattern in freshness.patterns(s.p, task, controls(s, key, seen["plan"]))}


def contents(s, names, globs):
    # Files a check just created are in no case's facts yet. Only a pattern can match them.
    freshness.forget()
    found = {}
    for name in names.union(freshness.expand(s.p.root, globs)):
        try:
            found[name] = freshness.file_hash(s.p.root / name)
        except OSError:
            found[name] = None
    return found


def current(s):
    task = asyncio.current_task()
    return [(key, seen) for key, seen in s.observed.items() if seen["owner"] is task]


def observe(s, *keys):
    """Remember what the next checks and model turns are about to see."""
    with freshness.scan():
        for key in keys:
            plan = v.state(s.p, s.db, key).get("plan", {})
            s.observed[key] = dict(owner=asyncio.current_task(), plan=plan, facts=facts(s, key, plan))


@contextmanager
def own(s, read=facts, mine=lambda key, name: True):
    """A case's own writes are no news to it. Everything else that changed stays news."""
    cases = current(s)
    before = [read(s, key, seen["plan"]) for key, seen in cases]
    try:
        yield
    finally:
        for (key, seen), old in zip(cases, before):
            new = read(s, key, seen["plan"])
            for name in old.keys() | new.keys():
                if old.get(name) == new.get(name) or not mine(key, name):
                    continue
                if name in new:
                    seen["facts"][name] = new[name]
                else:
                    seen["facts"].pop(name, None)


@contextmanager
def checking(s, live):
    """A check may write its case's receipts, and captures if it holds the reference lane."""
    def mine(key, name):
        if name.startswith(LOCAL + "comparisons/"):
            return not name.endswith("/review.json")  # A signature comes from outside.
        return live and not name.startswith(LOCAL + "recheck/")
    # Other cases may start during the check. What they read is not new because of that.
    cases, (names, globs) = current(s), watched(s)
    before = contents(s, names, globs)
    try:
        with own(s, private_facts, mine):
            yield
    finally:
        # own() just added the captures this check recorded to the facts of its case.
        after = contents(s, names | files(seen for _, seen in cases), globs)
        for name in before.keys() | after.keys():
            if before.get(name) != after.get(name):
                s.generated[name] = after.get(name)


def slot(name, before, now):
    """A check may name its output differently on every run. Files that come and go count as one."""
    return name if name in before and name in now else ""


def news(s, key, now):
    """Inputs that changed since the case saw them. Check output reopens a case only once.

    Checks may write different content on every run. Without a limit such a case would
    reopen itself, or two cases each other, until a budget ends the run.
    """
    old, spent = s.observed[key]["facts"], s.reopened.setdefault(key, set())
    moved = {name for name in now.keys() | old.keys() if now.get(name) != old.get(name)}
    made = {name: slot(name, old, now) for name in moved
            if name in s.generated and s.generated[name] == now.get(name)}
    fresh = {name for name in moved if name not in made or made[name] not in spent}
    spent.update(made.values())
    return fresh


def unseen(s, key, before, now):
    """Tracked inputs that moved while the case's checks ran, so a pass may not cover them.

    A check may write its receipts. Other output may differ on every run, so the same name
    counts only once. Source that a case owns is never check output.
    """
    receipt = LOCAL + "comparisons/"
    moved = {name for name in before.keys() | now.keys() if before.get(name) != now.get(name)
             and (not name.startswith(receipt) or name.endswith("/review.json"))}
    source = moved.intersection(name for task in s.p.tasks for name in task["files"])
    output = {slot(name, before, now) for name in moved - source}
    seen = s.moves.setdefault(key, [0, set()])
    if not source and output <= seen[1]:
        return set()
    seen[0] += 1
    seen[1].update(output)
    return moved


@freshness.scan()
def parked(s, key):
    moved = set()
    if seen := s.observed.get(key):
        now = facts(s, key, seen["plan"])
        moved = news(s, key, now)
        plan = v.state(s.p, s.db, key).get("plan", {})
        seen.update(plan=plan, facts=now if plan == seen["plan"] else facts(s, key, plan))
    # A change since the first check of this attempt may have missed the result.
    # That pin matches no tree, so the case is reconsidered.
    put(s.db, f"wait:{s.p.version}:{key}", MOVED if moved else waiting_inputs(s, key, verified(s)))


def settled(s, key, done, inventory):
    """A parked case stays parked when only check output that already reopened it changed."""
    pin, seen = f"wait:{s.p.version}:{key}", s.observed.get(key)
    if not seen or meta(s.db, pin) in (None, MOVED):
        return False
    now = facts(s, key, seen["plan"])
    if now == seen["facts"] or news(s, key, now):
        return False
    seen["facts"] = now
    put(s.db, pin, waiting_inputs(s, key, done, inventory))
    return True


def unchanged(s, key, done, inventory):
    """Compare in the format the pin was written in. Upgrade old pins without a wake-up."""
    pin = f"wait:{s.p.version}:{key}"
    saved = meta(s.db, pin)
    now = waiting_inputs(s, key, done, inventory)
    if saved and not saved.startswith("2:") and saved == waiting_inputs(s, key, done, inventory, legacy=True):
        put(s.db, pin, now)
        return True
    return saved == now


@freshness.scan()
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
        if mark and mark["applied"]:
            # A later edit replaced the early one. Until the ordinary path is open,
            # the old marker must not keep further early work away.
            if (mark.get("files") and not done.issuperset(task["needs"])
                    and hashes(p, task["files"]) != mark["files"]):
                db.execute("DELETE FROM meta WHERE key=?", (build,))
                retry = True
        elif mark:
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
        if not retry and (unchanged(s, key, done, inventory) or settled(s, key, done, inventory)):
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
