"""Import reviewed evidence without trusting a checklist or running a test."""
from hashlib import file_digest
import json

from .freshness import accept
from .project import digest, event, meta, put, require, target


def fingerprint(project, task, entry, cache):
    proofs = entry["proofs"]
    inputs = entry["inputs"]
    require(isinstance(inputs, list) and (inputs or task["files"]), "Missing input paths")
    require(isinstance(proofs, dict) and set(proofs) == set(task["checks"]),
            "Evidence must cover every check")
    paths = set(inputs + task["files"])
    sources = []
    for key in task["checks"]:
        proof = proofs[key]
        source, quote = proof["source"], proof["quote"]
        require(proof["kind"] in ("local", "replay", "live", "interaction"),
                "Unknown evidence kind")
        require(isinstance(quote, str) and quote.strip(), "Missing evidence excerpt")
        path = target(project.root, source)
        require(not any(source in t["files"] for t in project.tasks), "Editable proof")
        require(len(quote) <= 2000, "Use a short evidence excerpt")
        with path.open("rb") as stream:
            needle = quote.encode()
            overlap = b""
            for chunk in iter(lambda: stream.read(65536), b""):
                block = overlap + chunk
                if needle in block:
                    break
                overlap = block[-len(needle):]
            else:
                raise ValueError(f"Missing evidence in {source}")
        sources.append(f"{proof['kind']} {source}")
        paths.add(source)
    hashes = {}
    for name in sorted(paths):
        if name not in cache:
            with target(project.root, name).open("rb") as stream:
                cache[name] = file_digest(stream, "sha256").hexdigest()
        hashes[name] = cache[name]
    checks = {key: project.checks[key] for key in task["checks"]}
    record = [project.config["game"], task, checks, entry, hashes]
    return digest(json.dumps(record, sort_keys=True).encode()), ", ".join(sources)


def migrate(project, db, *, setup=False):
    path = project.local / "baseline.json"
    imported = {row[0] for row in db.execute(
        "SELECT id FROM jobs WHERE status='verified' AND evidence='baseline.json'")}
    if not setup and not imported:
        return
    require(not path.is_symlink(), "Invalid baseline path")
    data = json.loads(path.read_text()) if path.exists() else {}
    require(isinstance(data, dict), "Expected baseline evidence keyed by task ID")
    # A prior run supersedes historical evidence. Never overwrite its live results.
    candidates = imported.copy()
    if setup:
        candidates.update(key for key, in db.execute(
            "SELECT id FROM jobs WHERE status='pending' AND attempt=0") if key in data)
    ordinary = {key for key, in db.execute(
        "SELECT id FROM jobs WHERE status='verified' AND evidence!='baseline.json'")}
    valid, rejected, cache = {}, {}, {}
    for key in sorted(candidates):
        try:
            stamp, summary = fingerprint(project, project.items[key], data[key], cache)
            pin = f"baseline:{key}"
            if setup and not meta(db, pin):
                put(db, pin, stamp)
            require(meta(db, pin) == stamp, "Evidence, inputs or acceptance criteria changed")
            put(db, f"baseline-inputs:{key}", json.dumps(data[key]["inputs"]))
            valid[key] = summary
        except (OSError, ValueError, KeyError, TypeError) as exc:
            rejected[key] = f"Baseline requires verification: {exc}"

    # An unverified prerequisite must not be bypassed by its imported children.
    while True:
        invalid = [k for k in valid if not set(project.items[k]["needs"]) <= (valid.keys() | ordinary)]
        if not invalid:
            break
        for key in invalid:
            del valid[key]
            rejected[key] = "Baseline prerequisite requires verification"

    for key, reason in rejected.items():
        db.execute("UPDATE jobs SET evidence='' WHERE id=?", (key,))
        event(db, key, "pending", reason)
    for key, summary in valid.items():
        if setup:
            db.execute("UPDATE jobs SET evidence='baseline.json' WHERE id=?", (key,))
            event(db, key, "verified", f"Imported evidence: {summary}")
        if not meta(db, f"fresh:{key}"):
            accept(project, db, key)
    return len(valid)
