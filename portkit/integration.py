"""One writer. Keep before/after hashes for interrupted changes."""
import asyncio
import json
import os
import tempfile

from .project import digest, require, target
from .worker import stop_process


def atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
        if path.exists():
            os.fchmod(handle.fileno(), path.stat().st_mode & 0o777)
    os.replace(handle.name, path)


def hashes(project, files):
    result = {}
    for name in files:
        path = target(project.root, name)
        result[name] = digest(path.read_bytes()) if path.exists() else None
    return result


def apply(project, task, before, result, folder):
    require(result["outcome"] == "proposed" and isinstance(result["edits"], list),
            "Expected a proposed change")
    updates = {}
    for edit in result["edits"]:
        name, old, new = (edit[k] for k in ("path", "old", "new"))
        require(name in task["files"] and isinstance(new, str), f"Outside task scope: {name}")
        path = target(project.root, name)
        if name not in updates:
            updates[name] = path.read_bytes().decode() if path.exists() else None
        text = updates[name]
        if text is None:
            require(old == "", f"Missing file: {name}")
            updates[name] = new
        else:
            require(old and text.count(old) == 1, f"Expected unique edit context in {name}")
            updates[name] = text.replace(old, new, 1)
    require(hashes(project, task["files"]) == before, "Files changed during work")
    if not updates:
        return
    after = {name: digest(text.encode()) for name, text in updates.items()}
    for name in updates:
        if before[name] is not None:
            atomic(folder / "before" / name, target(project.root, name).read_bytes())
    journal = project.local / "integration.json"
    require(not journal.exists(), "Outstanding integration")
    atomic(journal, json.dumps({"before": before, "after": after,
                                "attempt": str(folder.relative_to(project.local))}).encode())
    for name, text in updates.items():
        require(hashes(project, [name])[name] == before[name], f"Concurrent edit: {name}")
        atomic(target(project.root, name), text.encode())
    require(hashes(project, updates) == after, "Concurrent modification")
    journal.unlink()


def lease_name(project, key):
    references = project.config.get("verification", {}).get("references", [])
    return "offline-check.json" if references and key not in references else "check.json"


def reconcile(project):
    for name in ("check.json", "offline-check.json"):
        lease = project.local / name
        if not lease.exists():
            continue
        info = json.loads(lease.read_text())
        require("pid" in info, f"Interrupted check launch. Reconcile {name} before resume.")
        try:
            os.killpg(info["pid"], 0)
        except ProcessLookupError:
            lease.unlink()
        else:
            raise ValueError("An earlier check is still running. Wait for it before resuming.")
    journal = project.local / "integration.json"
    if journal.exists():
        data = json.loads(journal.read_text())
        current = hashes(project, data["after"])
        require(current == data["after"] or all(value == data["before"][key]
                for key, value in current.items()),
                "Mixed integration. Inspect integration.json and restore or finish that batch.")
        journal.unlink()


class EvidenceUnavailable(Exception):
    """The check cannot compare this case until a reference is available."""


async def check(project, key, folder, *, spec_path=None):
    spec = project.checks[key]
    log = folder / (digest(key.encode())[:16] + ".log")
    lease = project.local / lease_name(project, key)
    require(not lease.exists(), "Outstanding check. Reconcile before continuing.")
    env = {**os.environ, "CODEX_PORT_CHECK": key, "CODEX_PORT_LEASE": lease.name}
    env.pop("CODEX_PORT_SPEC", None)
    if spec_path is not None:
        env["CODEX_PORT_SPEC"] = str(spec_path)
    with log.open("xb") as out:
        atomic(lease, json.dumps({"check": key}).encode())
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(*spec["argv"], cwd=project.root,
                env=env,
                stdout=out, stderr=out, stdin=asyncio.subprocess.DEVNULL, start_new_session=True)
            atomic(lease, json.dumps({"check": key, "pid": proc.pid}).encode())
            await asyncio.wait_for(proc.wait(), spec.get("timeout", 300))
        finally:
            if proc is not None and proc.returncode is None:
                await stop_process(proc)
            lease.unlink()
    with log.open(errors="replace") as stream:
        matched = any(spec["pass"] in line for line in stream)
    if proc.returncode or not matched:
        with log.open("rb") as stream:
            stream.seek(max(0, log.stat().st_size - 900))
            tail = stream.read().decode(errors="replace")
        relative = log.relative_to(project.root)
        if proc.returncode == spec.get("unavailable_exit"):
            raise EvidenceUnavailable(f"{key} needs evidence ({relative}). {tail}")
        raise ValueError(f"{key} exit={proc.returncode}, expected {spec['pass']!r}. "
                         f"Read {relative} for the first discrepancy. {tail}")
    return log
