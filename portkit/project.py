"""Project boundaries, roadmap validation and durable run state."""
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import time
import tomllib


def digest(data):
    return sha256(data).hexdigest()


def require(value, message):
    if not value:
        raise ValueError(message)


def find_root(start):
    start = start.resolve()
    for path in (start, *start.parents):
        if (path / ".port/profile.toml").is_file():
            return path
        if (path / ".git").exists():
            break
    raise ValueError("No project here. Run $port-init at the project root first.")


def target(root, name):
    require(isinstance(name, str) and name and "\n" not in name, "Invalid path")
    path = root / name
    require(not Path(name).is_absolute() and ".." not in Path(name).parts
            and path.resolve() == path and name == path.relative_to(root).as_posix()
            and all(not x.startswith(".") and x.casefold() != "agents.md" for x in Path(name).parts),
            f"Unsafe or reserved path: {name}")
    require(not path.exists() or (path.is_file() and path.stat().st_nlink == 1),
            f"Expected a regular file: {name}")
    return path


def validate(tasks, checks, root):
    ids, files = set(), {}
    require(isinstance(tasks, list) and tasks, "Expected roadmap tasks")
    for item in tasks:
        key = item["id"]
        require(re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,79}", key) and key not in ids,
                f"Duplicate or invalid id: {key}")
        ids.add(key)
        for field in ("goal", "milestone", "accept"):
            require(isinstance(item[field], str) and item[field].strip(), f"{key}: {field}")
        for field in ("needs", "files", "checks"):
            values = item[field]
            require(isinstance(values, list) and len(values) == len(set(values)),
                    f"{key}: invalid {field}")
        require(item["checks"] and set(item["checks"]) <= checks.keys(), f"{key}: missing check")
        require(item.get("role", "build") in ("focus", "build", "lead"), f"{key}: role")
        for name in item["files"]:
            target(root, name)
            require(files.setdefault(name.casefold(), name) == name, f"Path alias: {name}")
    pending = {t["id"]: set(t["needs"]) for t in tasks}
    while pending:
        ready = {k for k, deps in pending.items() if not deps}
        require(ready, f"Dependency cycle or unknown prerequisite: {pending}")
        pending = {k: deps - ready for k, deps in pending.items() if k not in ready}


def is_pattern(root, name):
    """A name with glob characters is a pattern unless that exact file exists."""
    return isinstance(name, str) and any(mark in name for mark in "*?[") and not (root / name).is_file()


def validate_inputs(spec, root):
    paths = spec.get("inputs", [])
    require(isinstance(paths, list), "Expected an input path list")
    for path in paths:
        if is_pattern(root, path):
            parts = Path(path).parts
            require(not Path(path).is_absolute() and ".." not in parts and "\n" not in path
                    and not any(part.startswith(".") for part in parts)
                    and not any(mark in parts[0] for mark in "*?["),
                    f"Unsafe input pattern: {path}")
        else:
            target(root, path)


class Project:
    def __init__(self, root):
        self.root = root.resolve()
        self.worker_sessions = set()
        self.base = self.root / ".port"
        self.local = self.base / "local"
        self.db = self.local / "state.sqlite"
        self.stop = self.local / "STOP"
        for path in (self.base, self.local, self.db, self.stop, self.base / "profile.toml",
                     self.base / "roadmap.json"):
            require(not path.is_symlink(), f"Symlink not supported: {path}")
        config = (self.base / "profile.toml").read_bytes()
        roadmap = (self.base / "roadmap.json").read_bytes()
        self.version = digest(config + b"\0" + roadmap)
        self.config = tomllib.loads(config.decode())
        require(self.config["schema"] == 1 and self.config["game"].strip()
                and self.config["goal"].strip(), "Invalid profile")
        self.pool = self.config.get("workers", 8)
        require(type(self.pool) is int, "Expected integer workers")
        # Capacity belongs to this machine. It must not invalidate saved proofs.
        capacity = self.local / "workers"
        require(not capacity.is_symlink(), "Invalid worker override")
        if capacity.exists():
            require(capacity.is_file(), "Expected a worker count in .port/local/workers")
            self.pool = int(capacity.read_text().strip())
        self.timeout = self.config.get("timeout", 600)
        require(type(self.timeout) is int and 1 <= self.pool <= 32 and 1 <= self.timeout <= 7200,
                "Invalid workers or timeout")
        self.sharing = self.config.get("repairs_per_file", 1)
        require(type(self.sharing) is int and 1 <= self.sharing <= 8, "Expected one to eight repairs_per_file")
        budget = self.config.get("budget", {})
        require(isinstance(budget, dict) and set(budget) <= {"tokens", "stall_tokens"}
                and all(type(value) is int and value >= 0 for value in budget.values()),
                "Invalid budget. Use non-negative integers for tokens and stall_tokens")
        require(type(self.config.get("exact_markers", False)) is bool, "Expected a boolean exact_markers")
        require(self.config.get("agent", "codex") in ("codex", "claude"), "Invalid agent. Use codex or claude")
        from .worker import DEFAULTS, JOBS
        for name in ("models", "efforts"):
            table = self.config.get(name, {})
            require(isinstance(table, dict) and set(table) <= {*DEFAULTS, *JOBS}
                    and all(isinstance(value, str) and value for value in table.values()),
                    f"Invalid {name}. Use {', '.join((*DEFAULTS, *JOBS))}")
        self.checks = self.config["checks"]
        for key, check in self.checks.items():
            if "unavailable_exit" in check:
                code = check["unavailable_exit"]
                require(type(code) is int and 1 <= code <= 125, f"Invalid unavailable_exit for {key}")
            if "invalid_exit" in check:
                code = check["invalid_exit"]
                require(type(code) is int and 1 <= code <= 125 and code != check.get("unavailable_exit"),
                        f"Invalid invalid_exit for {key}")
            validate_inputs(check, self.root)
            argv = check["argv"]
            require(isinstance(argv, list) and argv and all(isinstance(s, str) for s in argv)
                    and isinstance(check["pass"], str) and check["pass"].strip()
                    and type(check.get("timeout", 300)) is int
                    and 1 <= check.get("timeout", 300) <= 7200, f"Invalid check {key}")
        self.tasks = json.loads(roadmap)
        validate(self.tasks, self.checks, self.root)
        self.items = {t["id"]: t for t in self.tasks}
        from .verification import validate as validate_verification
        validate_verification(self)
        programs = {str((self.root / arg).resolve()).casefold() for check in self.checks.values()
                    for arg in check["argv"] if len(arg) <= 1024 and "\x00" not in arg}
        for item in self.tasks:
            validate_inputs(item, self.root)
            for name in item["files"]:
                require(str(self.root / name).casefold() not in programs,
                        f"Check program must remain outside editable scope: {name}")
        shared = self.config.get("shared", [])
        require(isinstance(shared, list) and all(isinstance(name, str) and name.strip("!") for name in shared),
                "Expected shared source patterns")
        for name in shared:
            validate_inputs({"inputs": [name.removeprefix("!")]}, self.root)
        guide = self.config.get("verification", {}).get("guide")
        self.locked = programs | {str(self.root / name).casefold() for name in (guide,) if name}

    def shared(self, name):
        """Source no case owns that a repair may still borrow. Checks and the guide never qualify."""
        from .freshness import expand

        names = self.config.get("shared", [])
        try:
            if str(target(self.root, name)).casefold() in self.locked:
                return False
        except ValueError:
            return False
        return (name in expand(self.root, [n for n in names if not n.startswith("!")])
                and name not in expand(self.root, [n[1:] for n in names if n.startswith("!")])
                and not any(name in item["files"] for item in self.tasks))

    def initialize(self, *, locked=False):
        from .baseline import migrate
        from .freshness import migrate_jobs, refresh

        self.local.mkdir(mode=0o700, exist_ok=True)
        self.local.chmod(0o700)
        ignore = self.base / ".gitignore"
        require(not ignore.is_symlink(), "Invalid ignore file")
        if not ignore.exists() or "/local/" not in ignore.read_text().splitlines():
            with ignore.open("a") as out:
                out.write("\n/local/\n")
        with closing(self.connect(create=True)) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
                CREATE TABLE IF NOT EXISTS jobs(
                  id TEXT PRIMARY KEY, status TEXT, attempt INTEGER DEFAULT 0,
                  failures INTEGER DEFAULT 0, note TEXT DEFAULT '', retry REAL DEFAULT 0,
                  tokens INTEGER DEFAULT 0, model TEXT DEFAULT '', evidence TEXT DEFAULT '');
                CREATE TABLE IF NOT EXISTS events(
                  seq INTEGER PRIMARY KEY, at REAL, task TEXT, status TEXT, note TEXT);
            """)
            old = meta(db, "version")
            if old == self.version:
                if meta(db, "phase") == "ready":
                    migrate(self, db)
                    refresh(self, db)
                return
            require(locked or not old or meta(db, "phase") in ("ready", "complete", "blocked", "paused", "failed"),
                    "Pause and reconcile the existing run before changing the plan")
            require(not (self.local / "integration.json").exists(), "Unresolved integration")
            migrate_jobs(self, db, old)
            put(db, "version", self.version)
            migrate(self, db, setup=True)
            refresh(self, db)
            count = db.execute("SELECT COUNT(*) FROM jobs WHERE status='verified'").fetchone()[0]
            event(db, "", "ready", f"Retained {count} of {len(self.tasks)} verified cases.")

    def connect(self, create=False, readonly=False):
        if not create:
            require(self.db.is_file(), "Missing run state. Initialize and verify the project first.")
        db = sqlite3.connect(self.db.as_uri() + ("?mode=ro" if readonly else ""), uri=True,
                             timeout=10)
        db.row_factory = sqlite3.Row
        if not readonly:
            db.execute("PRAGMA journal_mode=WAL")
        if not create and meta(db, "version") != self.version:
            db.close()
            raise ValueError("Plan changed. Run $port-init to reconcile.")
        return db


def meta(db, key):
    row = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else ""


def put(db, key, value):
    db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (key, value))


def event(db, task, status, note):
    message = str(note)[:1200]
    db.execute("INSERT INTO events(at, task, status, note) VALUES (?,?,?,?)",
               (time.time(), task, status, message))
    if task:
        if status == "verified":
            db.execute("UPDATE jobs SET failures=0, retry=0 WHERE id=?", (task,))
        db.execute("UPDATE jobs SET status=?, note=? WHERE id=?", (status, message, task))
    else:
        put(db, "phase", status)


def dashboard_url(db):
    url = meta(db, "dashboard")
    if url:
        try:
            pid = int(meta(db, "dashboard_pid") or 0)
            if pid <= 1:
                return ""
            os.kill(pid, 0)
        except (ProcessLookupError, ValueError, OverflowError):
            return ""
        except PermissionError:
            pass  # The publisher exists, but this process cannot signal it.
    return url


# What an operator or setup agent does next for each kind of parked case.
NEXT = {
    "capture": "Record the named observation with an authorized reference into .port/local/references, then resume. "
               "With verification.prober set, a planner can request it as a probe.",
    "fixture": "Add the named input or fixture to the checkout or .port/local, then resume.",
    "permission": "Grant or refuse the named permission in the profile or project instructions.",
    "ownership": "Add the named source to this case's files or to shared in profile.toml, or move the repair to its owner.",
    "runner": "Extend the experiment runner for this measurement or supply the comparison by hand.",
    "conflict": "Decide which observation or requirement is correct and record the decision.",
    "environment": "Repair the local tool or installation the check reported.",
    "signoff": "Supply the external signoff this case requires.",
    "exhausted": "Planning or review ran out. Read the saved report, fix the cause, then write .port/local/recheck/<case>.",
    "repair": "Implementation attempts failed. Read the last attempt before retrying.",
    "check": "The check fails and the case owns no editable files. Fix the input or assign files.",
    "evidence": "Supply the evidence named in the note.",
}


def gaps(project, db):
    """Parked cases with a structured reason, most blocking first."""
    from .scheduler import downstream

    rows = {r["id"]: r for r in db.execute("SELECT * FROM jobs")}
    held = downstream(project)
    prefix = f"gap:{project.version}:"
    saved = {name[len(prefix):]: json.loads(value) for name, value in
             db.execute("SELECT key,value FROM meta WHERE key LIKE ?", (prefix + "%",))}
    result = []
    for task in project.tasks:
        key = task["id"]
        if rows[key]["status"] not in ("evidence", "blocked"):
            continue
        reasons = saved.get(key) or [dict(kind="evidence", fields=[], detail=rows[key]["note"][:400])]
        direct = sum(key in other["needs"] and rows[other["id"]]["status"] != "verified" and all(
            need == key or rows[need]["status"] == "verified" for need in other["needs"])
            for other in project.tasks)
        result.append(dict(case=key, status=rows[key]["status"], direct=direct, downstream=held[key],
                           gaps=[dict(item, next=NEXT.get(item["kind"], NEXT["evidence"])) for item in reasons]))
    return sorted(result, key=lambda item: (-item["downstream"], -item["direct"]))


def leases(project):
    """Every check lane. Checks and probes that may run in parallel have their own."""
    return ["check.json", "offline-check.json", *sorted(
        path.name for pattern in ("offline-check-*.json", "probe-*.json") for path in project.local.glob(pattern))]


def snapshot(project, db):
    rows = {r["id"]: dict(r) for r in db.execute("SELECT * FROM jobs")}
    prefix = f"gap:{project.version}:"
    for name, value in db.execute("SELECT key,value FROM meta WHERE key LIKE ?", (prefix + "%",)):
        task = rows.get(name[len(prefix):])
        if task is not None and task["status"] in ("evidence", "blocked"):
            task["gaps"] = json.loads(value)
    events = [dict(r) for r in db.execute("SELECT * FROM events ORDER BY seq DESC LIMIT 40")]
    prefix = f"build:{project.version}:"
    for name, value in db.execute("SELECT key,value FROM meta WHERE key LIKE ?", (prefix + "%",)):
        rows[name[len(prefix):]]["implementation"] = json.loads(value)
    prefix = f"verify:{project.version}:"
    for name, value in db.execute("SELECT key,value FROM meta WHERE key LIKE ?", (prefix + "%",)):
        task = rows.get(name[len(prefix):])
        if task is not None:
            data = json.loads(value)
            task["verification"] = dict(round=data.get("round", 0), report=data.get("report", ""),
                approved=bool(data.get("approved")), actions=data.get("actions", []),
                credited=sorted(data.get("credit", {})), borrowed=data.get("borrow", []),
                captures=data.get("captures", []), probed=data.get("probed", 0),
                steps=[step["goal"] for step in data.get("plan", {}).get("steps", [])])
    phase = meta(db, "phase")
    active = phase in ("running", "checking")
    checks = []
    for name in leases(project):
        try:
            lease = json.loads((project.local / name).read_text())
            if lease.get("pid"):
                checks.append(lease["check"])
        except (OSError, ValueError, KeyError, AttributeError):
            pass  # The scheduler can acquire or release a lane during this read.
    try:
        heartbeat = (project.local / "heartbeat").stat().st_mtime
    except FileNotFoundError:
        heartbeat = None
    last = db.execute("SELECT at FROM events WHERE status='verified' ORDER BY seq DESC LIMIT 1").fetchone()
    ready = sum(rows[t["id"]]["status"] == "pending" and
                all(rows[k]["status"] == "verified" for k in t["needs"]) for t in project.tasks)
    # While a scheduler runs, its own queue is the truth. It knows about file
    # claims, delays and early builds that the stored statuses cannot show.
    queue = json.loads(meta(db, "queue") or "{}") if active else {}
    moved = json.loads(meta(db, "progress") or "{}")
    spent = sum(row["tokens"] for row in rows.values())
    return {"game": project.config["game"], "goal": project.config["goal"],
            "heartbeat": heartbeat, "last_verified": last[0] if last else None,
            "ready": queue.get("ready", ready), "queue": queue,
            "last_progress": moved.get("at"), "tokens_since_progress": spent - moved.get("tokens", spent),
            "sessions": int(meta(db, "sessions") or 0) if active else 0, "checks": checks,
            "recording": meta(db, "recording") or "" if active else "",
            "phase": phase, "dashboard": dashboard_url(db), "workers": project.pool,
            "tasks": [dict(t, **{k: v for k, v in rows[t["id"]].items() if k != "id"})
                      for t in project.tasks], "events": events}
