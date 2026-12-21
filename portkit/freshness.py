"""Keep a verified verdict only while its declared inputs and prerequisites match."""
import ast
from functools import lru_cache
from hashlib import file_digest
import json
from pathlib import Path

from .project import digest, event, meta, put, target


@lru_cache(maxsize=2048)
def _hash(path, identity):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def _file_hash(path):
    st = path.stat()
    return _hash(path, (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns))


@lru_cache(maxsize=512)
def _imports(path, stamp):
    """Read static import names without importing or executing project code."""
    try:
        tree = ast.parse(path.read_bytes())
    except (SyntaxError, ValueError):
        return ()
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update((0, item.name) for item in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                names.add((node.level, node.module))
            names.update((node.level, ".".join(filter(None, (node.module, item.name))))
                         for item in node.names if item.name != "*")
    return sorted(names)


def _local(root, path):
    try:
        name = path.relative_to(root)
    except ValueError:
        return False
    if any(part.startswith(".") for part in name.parts):
        return False
    try:
        return path.is_file() and path.resolve() == path
    except OSError:
        return False  # A command argument may contain a long inline program.


def sources(project, task, checks=()):
    """Track owned paths, declared data, command files and local Python imports."""
    root = project.root
    todo = set(task["files"]) | set(task.get("inputs", []))
    keys = set(task["checks"]) | set(checks)
    if task.get("evidence_gate"):
        cfg = project.config["verification"]
        if cfg.get("guide"):
            todo.add(cfg["guide"])
        if cfg.get("runner"):
            keys.add(cfg["runner"])
    for key in keys:
        spec = project.checks[key]
        todo.update(spec.get("inputs", []))
        for arg in spec["argv"]:
            if arg.startswith("-") or len(arg) > 1024 or "\x00" in arg:
                continue
            path = root / arg
            if _local(root, path):
                todo.add(path.relative_to(root).as_posix())
    result = {}
    while todo:
        name = todo.pop()
        if name in result:
            continue
        path = target(root, name)
        if not path.exists():
            result[name] = None
            continue
        result[name] = _file_hash(path)
        if path.suffix != ".py":
            continue
        for level, module in _imports(path, result[name]):
            if level > len(path.relative_to(root).parts):
                continue
            parents = (path.parents[level - 1],) if level else (path.parent, root)
            for parent in parents:
                package = parent
                for part in module.split("."):
                    package /= part
                    for item in (package.with_suffix(".py"), package / "__init__.py"):
                        if _local(root, item):
                            todo.add(item.relative_to(root).as_posix())
    return result


def contract(p, task):
    cfg = p.config.get("verification", {}) if task.get("evidence_gate") else {}
    names = set(task["checks"]) | set(task.get("references", ())) | set(cfg.get("controls", ()))
    if cfg.get("runner"):
        names.add(cfg["runner"])
    checks = {name: p.checks[name] for name in names}
    rules = {name: cfg.get(name) for name in ("guide", "runner", "paired_marker")}
    return digest(json.dumps([p.config["game"], task, checks, rules], sort_keys=True).encode())


def _stamp(project, db, key):
    task = project.items[key]
    if db.execute("SELECT evidence FROM jobs WHERE id=?", (key,)).fetchone()[0] == "baseline.json":
        inputs = json.loads(meta(db, f"baseline-inputs:{key}") or "[]")
        task = dict(task, inputs=sorted(set(task.get("inputs", [])) | set(inputs)))
    data = json.loads(meta(db, f"verify:{project.version}:{key}") or "{}")
    extra = {c for step in data.get("plan", {}).get("steps", []) for c in step["checks"]}
    stamp = dict(contract=contract(project, task), files=sources(project, task, extra))
    if task.get("evidence_gate"):
        folder = project.local / "comparisons" / key
        for name in ("input.bin", "expected.json", "repeat.json", "actual.json", "review.json"):
            path = folder / name
            if path.is_file() and path.resolve() == path:
                stamp["files"][path.relative_to(project.root).as_posix()] = _file_hash(path)
    if task.get("evidence_gate") and data.get("plan") and data.get("approved"):
        from .verification import fingerprint
        stamp["review"] = fingerprint(project, task, data["plan"])
    return stamp


def accept(project, db, key):
    """Called in the same transaction as the verified event."""
    put(db, f"fresh:{key}", json.dumps(_stamp(project, db, key), sort_keys=True))


def refresh(project, db, changed=None):
    """Recheck all stamps on launch, or only changed inputs after a write."""
    if changed is None:
        remember_contracts(project, db)
    verified = {row[0] for row in db.execute("SELECT id FROM jobs WHERE status='verified'")}
    stale = {}
    for key in verified:
        prior = json.loads(meta(db, f"fresh:{key}") or "{}")
        if not prior:
            stale[key] = "Missing verification stamp. Recheck required."
        elif changed is None:
            try:
                current = _stamp(project, db, key)
            except (OSError, KeyError, ValueError):
                current = None
            if prior != current:
                stale[key] = "Verification inputs or requirements changed."
        elif any(name in prior["files"] and prior["files"][name] != value
                 for name, value in changed.items()):
            stale[key] = "Verified input edited by another case."
    valid = verified - stale.keys()
    while True:
        invalid = {k for k in valid if not valid.issuperset(project.items[k]["needs"])}
        if not invalid:
            break
        for key in invalid:
            stale[key] = "Prerequisite requires verification."
        valid -= invalid
    for key, reason in sorted(stale.items()):
        db.execute("DELETE FROM meta WHERE key=?", (f"fresh:{key}",))
        name = f"verify:{project.version}:{key}"
        data = json.loads(meta(db, name) or "{}")
        if data.get("approved"):
            data.pop("approved")
            put(db, name, json.dumps(data))
        event(db, key, "pending", reason)
    return set(stale)

def migrate_jobs(project, db, old):
    """Keep task accounting and carry forward only matching case definitions."""
    current = {key: contract(project, task) for key, task in project.items.items()}
    previous = json.loads(meta(db, "contracts") or "{}")
    jobs = {row["id"]: dict(row) for row in db.execute("SELECT * FROM jobs")}
    for key in jobs.keys() - current.keys():
        put(db, f"retired:{key}", json.dumps(jobs[key]))
        db.execute("DELETE FROM jobs WHERE id=?", (key,))
        db.execute("DELETE FROM meta WHERE key=?", (f"fresh:{key}",))
    for key, stamp in current.items():
        if key not in jobs:
            past = json.loads(meta(db, f"retired:{key}") or "{}")
            db.execute("INSERT INTO jobs(id,status,attempt,tokens) VALUES (?,'pending',?,?)",
                       (key, past.get("attempt", 0), past.get("tokens", 0)))
        keep = key in jobs and previous.get(key) == stamp
        for kind in ("verify", "build", "wait"):
            new = f"{kind}:{project.version}:{key}"
            # A user may revert a profile to an older version.
            db.execute("DELETE FROM meta WHERE key=?", (new,))
            if keep and (value := meta(db, f"{kind}:{old}:{key}")):
                put(db, new, value)
        if key in jobs and jobs[key]["status"] != "verified":
            if not keep or jobs[key]["status"] in ("checking", "working", "integrating", "planning", "reviewing"):
                db.execute("UPDATE jobs SET status='pending', failures=0, retry=0 WHERE id=?", (key,))
    if old and old != project.version:
        for kind in ("verify", "build", "wait"):
            db.execute("DELETE FROM meta WHERE key GLOB ? AND key NOT GLOB ?",
                       (f"{kind}:*:*", f"{kind}:{project.version}:*"))
    put(db, "contracts", json.dumps(current))


def remember_contracts(project, db):
    if not meta(db, "contracts"):
        put(db, "contracts", json.dumps({k: contract(project, task) for k, task in project.items.items()}))
