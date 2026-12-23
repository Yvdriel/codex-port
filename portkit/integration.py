"""One writer. Keep before/after hashes for interrupted changes."""
import asyncio
import json
import os
import re
import time
from uuid import uuid4

from .project import digest, leases, require, target
from .worker import stop_process, uninterrupted


def atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    # Exclusive creation applies the process umask without changing it globally.
    temp = path.parent / (".port-" + uuid4().hex)
    mode = path.stat().st_mode & 0o777 if path.exists() else None
    fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666 if mode is None else mode)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            if mode is not None:
                os.fchmod(handle.fileno(), mode)
            os.fsync(handle.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def hashes(project, files):
    result = {}
    for name in files:
        path = target(project.root, name)
        result[name] = digest(path.read_bytes()) if path.exists() else None
    return result


def edited(project, task, before, result):
    """The new text per file, or an error if the edits cannot apply. Writes nothing."""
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
    require(not updates or any(before[name] != digest(text.encode()) for name, text in updates.items()),
            "No implementation change")
    return updates


def apply(project, task, before, result, folder):
    updates = edited(project, task, before, result)
    if not updates:
        return
    after = {name: digest(text.encode()) for name, text in updates.items()}
    for name in updates:
        if before[name] is not None:
            atomic(folder / "before" / name, target(project.root, name).read_bytes())
    journal = project.local / "integration.json"
    require(not journal.exists(), "Outstanding integration")
    atomic(journal, json.dumps({"before": before, "after": after,
                                "trial": True, "attempt": str(folder.relative_to(project.local))}).encode())
    for name, text in updates.items():
        require(hashes(project, [name])[name] == before[name], f"Concurrent edit: {name}")
        atomic(target(project.root, name), text.encode())
    require(hashes(project, updates) == after, "Concurrent modification")
    return after


def undo_trial(project, data):
    """Restore only our own provisional edits. Preserve concurrent changes."""
    folder = project.local / data["attempt"]
    require(folder.resolve() == folder and folder.parent == project.local / "runs",
            "Invalid trial backup directory")
    current = hashes(project, data["after"])
    backups = {}
    for name, actual in current.items():
        before = data["before"][name]
        if actual == before:
            continue
        require(actual == data["after"][name], f"Concurrent edit during trial: {name}")
        if before is None:
            backups[name] = None
        else:
            backup = folder / "before" / name
            require(backup.resolve() == backup, "Indirect backup")
            backups[name] = backup.read_bytes()
            require(digest(backups[name]) == before, f"Changed backup: {name}")
    for name, content in backups.items():
        require(hashes(project, [name])[name] == current[name], f"Concurrent edit: {name}")
        path = target(project.root, name)
        if content is None:
            path.unlink()
        else:
            atomic(path, content)


def lease_name(project, key):
    cfg = project.config.get("verification", {})
    references = cfg.get("references", [])
    # A prober observes the reference too. It shares that serialized lane.
    live = {cfg.get("prober")}
    # With a recorder the comparisons only replay. Recording holds the lane, one item at a time.
    live.update(cfg["recorder"][1:] if cfg.get("recorder") else references)
    live = key in live
    return "offline-check.json" if references and not live else "check.json"


def group_alive(pid):
    """Probe a check's process group. macOS also refuses a group of exiting processes, which vanish shortly."""
    deadline = time.monotonic() + 2
    while True:
        try:
            os.killpg(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.02)


def reconcile(project):
    for name in leases(project):
        lease = project.local / name
        if not lease.exists():
            continue
        info = json.loads(lease.read_text())
        require("pid" in info, f"Interrupted check launch. Reconcile {name} before resume.")
        require(not group_alive(info["pid"]), "An earlier check is still running. Wait for it before resuming.")
        lease.unlink()
    restore(project)


def restore(project):
    """Undo an unfinished trial. A recording of another case may still hold its own lease."""
    journal = project.local / "integration.json"
    if journal.exists():
        data = json.loads(journal.read_text())
        require(data.get("trial") is True, "Mixed or unsupported integration. Inspect integration.json.")
        undo_trial(project, data)
        journal.unlink()


# What a parked case is waiting for. Each kind has a different next action.
GAP_KINDS = ("capture", "fixture", "permission", "ownership", "runner", "conflict", "environment")


def gap(kind, detail, fields=()):
    return dict(kind=kind, fields=list(fields), detail=" ".join(str(detail).split())[:400])


class EvidenceUnavailable(Exception):
    """The check cannot compare this case until a reference is available."""

    def __init__(self, message="", gaps=(), log=None):
        super().__init__(message)
        self.gaps = list(gaps)
        self.log = log

    def names(self, marker):
        """The message quotes only the end of a log. The marker may come earlier."""
        if marker in str(self):
            return True
        if self.log is None:
            return False
        with self.log.open(errors="replace") as stream:
            return any(marker in line for line in stream)


class InvalidInput(ValueError):
    """The check rejected the experiment it was handed. The game was never measured."""


class Mismatch(ValueError):
    """A check that ran and failed. Progress says how far it got, when it reports that."""

    def __init__(self, message, progress=None):
        super().__init__(message)
        self.progress = progress


def declared_progress(lines):
    """The last PORT_PROGRESS N of a check that compares in order, such as the first differing frame."""
    found = None
    for line in lines:
        if match := re.fullmatch(r"PORT_PROGRESS ([0-9]{1,12})", line):
            found = int(match[1])
    return found


def declared_gaps(lines):
    """A check may classify its own missing input with PORT_GAP {"kind": ..., "detail": ...}."""
    found = []
    for line in lines:
        if not line.startswith("PORT_GAP "):
            continue
        try:
            item = json.loads(line[9:])
            fields = item.get("fields", [])
            if item["kind"] in GAP_KINDS and isinstance(item["detail"], str) and item["detail"].strip() \
                    and isinstance(fields, list) and all(isinstance(f, str) for f in fields):
                found.append(gap(item["kind"], item["detail"], fields))
        except (ValueError, KeyError, TypeError, AttributeError):
            pass  # Untrusted output. An unreadable hint is no hint.
    return found[:8]


async def release(proc, lease):
    if proc is not None:
        await stop_process(proc)
    lease.unlink()


async def check(project, key, folder, *, spec_path=None, changed=(), lane=None):
    spec = project.checks[key]
    log = folder / (digest(key.encode())[:16] + ".log")
    timeout = spec.get("timeout", 300)
    lease = project.local / (lane or lease_name(project, key))
    require(not lease.exists(), "Outstanding check. Reconcile before continuing.")
    env = {**os.environ, "CODEX_PORT_CHECK": key, "CODEX_PORT_LEASE": lease.name}
    env.pop("CODEX_PORT_CHANGED_FILES", None)
    # Claude Code sets this. Wine then no longer finds a program in its working directory.
    env.pop("NoDefaultCurrentDirectoryInExePath", None)
    if changed:
        env["CODEX_PORT_CHANGED_FILES"] = json.dumps(sorted(changed))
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
            try:
                await asyncio.wait_for(proc.wait(), timeout)
            except TimeoutError:
                raise ValueError(f"{key} timed out after {timeout}s. "
                                 f"Read {log.relative_to(project.root)}.") from None
        finally:
            await uninterrupted(release(proc, lease))
    # A substring also matches a diagnostic such as "EXPECTED PASS absent".
    exact = project.config.get("exact_markers", False)
    with log.open(errors="replace") as stream:
        matched = any(line.strip() == spec["pass"].strip() if exact else spec["pass"] in line
                      for line in stream)
    if proc.returncode or not matched:
        with log.open("rb") as stream:
            stream.seek(max(0, log.stat().st_size - 900))
            tail = stream.read().decode(errors="replace")
        relative = log.relative_to(project.root)
        if proc.returncode == spec.get("unavailable_exit"):
            with log.open(errors="replace") as stream:
                gaps = declared_gaps(line.rstrip("\n") for line in stream)
            raise EvidenceUnavailable(f"{key} needs evidence ({relative}). {tail}", gaps, log)
        if proc.returncode == spec.get("invalid_exit"):
            raise InvalidInput(f"{key} rejected its input. Read {relative}. {tail}")
        with log.open(errors="replace") as stream:
            progress = declared_progress(line.rstrip("\n") for line in stream)
        raise Mismatch(f"{key} exit={proc.returncode}, expected {spec['pass']!r}. "
                       f"Read {relative} for the first discrepancy. {tail}", progress)
    return log
