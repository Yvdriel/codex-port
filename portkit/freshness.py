"""Keep a verified verdict only while its declared inputs and prerequisites match."""
import ast
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from hashlib import file_digest
import json
from pathlib import Path

from .project import digest, event, is_pattern, meta, put, target

_seen = ContextVar("seen", default=None)


@contextmanager
def scan():
    """Trace each file once for all cases. Nothing outlives the scan, so later edits are seen."""
    if _seen.get() is not None:
        yield  # An outer scan already shares its traces.
        return
    token = _seen.set({})
    try:
        yield
    finally:
        _seen.reset(token)


@lru_cache(maxsize=16384)
def _hash(path, identity):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def _file_hash(path):
    st = path.stat()
    return _hash(path, (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns))


file_hash = _file_hash


@lru_cache(maxsize=512)
def _matches(root, pattern):
    found = []
    for path in sorted(root.glob(pattern)):
        if _local(root, path):
            try:
                target(root, path.relative_to(root).as_posix())
            except ValueError:
                continue  # Reserved or linked files never count as inputs.
            found.append(path.relative_to(root).as_posix())
    return tuple(found)


def forget():
    """Directory listings are cached between writes and scans. Drop them after either."""
    _matches.cache_clear()


def expand(root, names):
    """Inputs may be patterns such as src/**/*.rs for languages without import tracing."""
    for name in names:
        if is_pattern(root, name):
            yield from _matches(root, name)
        else:
            yield name


def patterns(project, task, checks=()):
    names = set(task.get("inputs", []))
    for key in set(task["checks"]) | set(checks):
        names.update(project.checks[key].get("inputs", []))
    return sorted(name for name in names if is_pattern(project.root, name))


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


def _trace(root, name, entries):
    """Hash one file and name the local modules it imports."""
    path = target(root, name)
    if not path.exists():
        return None, ()
    value = _file_hash(path)
    if path.suffix != ".py":
        return value, ()
    found = set()
    for level, module in _imports(path, value):
        if level > len(path.relative_to(root).parts):
            continue
        # Python searches the directory of the script it was started with.
        parents = (path.parents[level - 1],) if level else {path.parent, root, *entries}
        for parent in parents:
            package = parent
            for part in module.split("."):
                package /= part
                for item in (package.with_suffix(".py"), package / "__init__.py"):
                    if _local(root, item):
                        found.add(item.relative_to(root).as_posix())
    return value, found


def sources(project, task, checks=()):
    """Track owned paths, declared data, command files and local Python imports."""
    root = project.root
    todo = set(task["files"]) | set(expand(root, task.get("inputs", [])))
    keys = set(task["checks"]) | set(checks)
    if task.get("evidence_gate"):
        cfg = project.config["verification"]
        if cfg.get("guide"):
            todo.add(cfg["guide"])
        for tool in ("runner", "prober"):
            if cfg.get(tool):
                keys.add(cfg[tool])
    entries = set()
    for key in keys:
        spec = project.checks[key]
        todo.update(expand(root, spec.get("inputs", [])))
        for arg in spec["argv"]:
            if arg.startswith("-") or len(arg) > 1024 or "\x00" in arg:
                continue
            path = root / arg
            if _local(root, path):
                todo.add(path.relative_to(root).as_posix())
                if path.suffix == ".py":
                    entries.add(path.parent)
    entries = frozenset(entries)
    seen = _seen.get()
    if seen is None:
        seen = {}
    result = {}
    while todo:
        name = todo.pop()
        if name in result:
            continue
        key = (name, entries) if name.endswith(".py") else name
        if key not in seen:
            seen[key] = _trace(root, name, entries)
        result[name], found = seen[key]
        todo.update(found)
    return result


def contract(p, task):
    cfg = p.config.get("verification", {}) if task.get("evidence_gate") else {}
    names = set(task["checks"]) | set(task.get("references", ())) | set(cfg.get("controls", ()))
    if cfg.get("runner"):
        names.add(cfg["runner"])
    checks = {name: p.checks[name] for name in names}
    rules = {name: cfg.get(name) for name in ("guide", "runner", "paired_marker")}
    # The rest only when set, so existing projects keep their verdicts.
    if cfg.get("prober"):
        rules["prober"] = [cfg["prober"], p.checks[cfg["prober"]]]
    if p.config.get("exact_markers"):
        rules["exact_markers"] = True
    return digest(json.dumps([p.config["game"], task, checks, rules], sort_keys=True).encode())


def _stamp(project, db, key, lent=()):
    task = project.items[key]
    if db.execute("SELECT evidence FROM jobs WHERE id=?", (key,)).fetchone()[0] == "baseline.json":
        inputs = json.loads(meta(db, f"baseline-inputs:{key}") or "[]")
        task = dict(task, inputs=sorted(set(task.get("inputs", [])) | set(inputs)))
    data = json.loads(meta(db, f"verify:{project.version}:{key}") or "{}")
    extra = {c for step in data.get("plan", {}).get("steps", []) for c in step["checks"]}
    # A repair in borrowed source holds only while that source stays the same.
    judged = dict(task, files=[*task["files"], *data.get("lent", ()), *lent])
    stamp = dict(contract=contract(project, task), files=sources(project, judged, extra))
    if globs := patterns(project, task, extra):
        stamp["patterns"] = globs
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


stamp = _stamp


def accept(project, db, key, value=None):
    """Called in the same transaction as the verified event."""
    put(db, f"fresh:{key}", json.dumps(value or _stamp(project, db, key), sort_keys=True))


def touched(project, stamp, changed):
    """Whether a verdict rests on a changed file, by name or by pattern."""
    return any(stamp["files"][name] != value if name in stamp["files"] else
               name in expand(project.root, stamp.get("patterns", ()))
               for name, value in changed.items())


@scan()
def refresh(project, db, changed=None, broken=None):
    """Recheck all stamps on launch, or only changed inputs after a write. Broken maps cases to a reason."""
    if changed is None:
        remember_contracts(project, db)
    verified = {row[0] for row in db.execute("SELECT id FROM jobs WHERE status='verified'")}
    stale = dict(broken or {})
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
        elif touched(project, prior, changed):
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
        # An approval settled the plans before it. The next one starts with a full allowance.
        if any([data.pop(field, None) for field in ("approved", "turns", "round", "corrections")]):
            put(db, name, json.dumps(data))
        event(db, key, "pending", reason)
    return set(stale)

def migrate_jobs(project, db, old):
    """Keep task accounting and carry forward only matching case definitions."""
    current = {key: contract(project, task) for key, task in project.items.items()}
    previous = json.loads(meta(db, "contracts") or "{}")
    jobs = {row["id"]: dict(row) for row in db.execute("SELECT * FROM jobs")}
    moved, kept = 0, set()
    for key in jobs.keys() - current.keys():
        put(db, f"retired:{key}", json.dumps(jobs[key]))
        moved -= jobs[key]["tokens"]
        db.execute("DELETE FROM jobs WHERE id=?", (key,))
        db.execute("DELETE FROM meta WHERE key=?", (f"fresh:{key}",))
    for key, stamp in current.items():
        if key not in jobs:
            past = json.loads(meta(db, f"retired:{key}") or "{}")
            db.execute("INSERT INTO jobs(id,status,attempt,tokens) VALUES (?,'pending',?,?)",
                       (key, past.get("attempt", 0), past.get("tokens", 0)))
            moved += past.get("tokens", 0)
        keep = key in jobs and previous.get(key) == stamp
        if keep:
            kept.add(key)
        for kind in ("verify", "build", "wait", "gap"):
            new = f"{kind}:{project.version}:{key}"
            # A user may revert a profile to an older version.
            db.execute("DELETE FROM meta WHERE key=?", (new,))
            if keep and (value := meta(db, f"{kind}:{old}:{key}")):
                put(db, new, value)
        if key in jobs and jobs[key]["status"] != "verified":
            if not keep or jobs[key]["status"] in ("checking", "working", "integrating", "planning", "reviewing"):
                db.execute("UPDATE jobs SET status='pending', failures=0, retry=0 WHERE id=?", (key,))
    if old and old != project.version:
        for kind in ("verify", "build", "wait", "gap"):
            db.execute("DELETE FROM meta WHERE key GLOB ? AND key NOT GLOB ?",
                       (f"{kind}:*:*", f"{kind}:{project.version}:*"))
    if saved := json.loads(meta(db, "progress") or "{}"):
        # Retired and restored cases change the total without spending anything.
        for name in {"tokens", "launch"} & saved.keys():
            saved[name] += moved
        # A new or changed case starts its repairs and its stall budget afresh.
        if "counted" in saved:
            saved["counted"] = [step for step in saved["counted"] if step.partition(":")[2] in kept]
        if "repaired" in saved:
            saved["repaired"] = {key: counts for key, counts in saved["repaired"].items() if key in kept}
        put(db, "progress", json.dumps(saved))
    put(db, "contracts", json.dumps(current))


def remember_contracts(project, db):
    if not meta(db, "contracts"):
        put(db, "contracts", json.dumps({k: contract(project, task) for k, task in project.items.items()}))
