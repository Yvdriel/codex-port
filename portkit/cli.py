"""Foreground CLI and detached supervisor for a single project."""
import argparse
import asyncio
from contextlib import ExitStack, closing, contextmanager
import fcntl
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

from .project import Project, event, find_root, gaps, meta, require, snapshot
from .scheduler import UnfinishedIntegration, execute
from .web import serve

ENTRY = Path(__file__).resolve().parent.parent / "port.py"


@contextmanager
def lock(project, *, handoff=False):
    with (project.local / "lock").open("a") as out:
        # A terminal event may reach the dashboard just before the old
        # scheduler exits. Allow its supervisor one poll cycle to release.
        deadline = time.monotonic() + (2 if handoff else 0)
        while True:
            try:
                fcntl.flock(out, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise ValueError("This checkout already has an active supervisor") from None
                time.sleep(0.05)
        yield out


def wait_for_checks(project, db):
    """A dead scheduler's checks run in separate sessions. Never duplicate them."""
    deadlines = {}
    while not project.stop.exists():
        live = False
        for name in ("check.json", "offline-check.json"):
            path = project.local / name
            if not path.exists():
                continue
            lease = json.loads(path.read_text())
            require(isinstance(lease, dict), f"Invalid check lease. Inspect {name} before resuming.")
            pid, key = lease.get("pid"), lease.get("check")
            require(type(pid) is int and pid > 1 and key in project.checks,
                    f"Interrupted check launch. Inspect {name} before resuming.")
            try:
                os.killpg(pid, 0)
            except ProcessLookupError:
                continue  # Scheduler reconciliation removes the stale lease.
            if name not in deadlines:
                remaining = project.checks[key].get("timeout", 300) - max(0, time.time() - path.stat().st_mtime)
                deadlines[name] = time.monotonic() + max(0, remaining) + 10
                with db:
                    event(db, "", "recovering", f"Waiting for {key} (group {pid}) before recovery")
            require(time.monotonic() < deadlines[name],
                    f"{key} still running after timeout. Inspect {name} and process group {pid}.")
            live = True
        if not live:
            return
        time.sleep(1)


def watch(project, db, mode, handle, options):
    count = 0
    child_env = dict(os.environ, PORT_LOCK_FD=str(handle.fileno()))
    pulse = project.local / "heartbeat"
    while not project.stop.exists():
        try:
            wait_for_checks(project, db)
        except (OSError, ValueError, TypeError) as exc:
            with db:
                event(db, "", "blocked", str(exc))
            return str(exc)
        if project.stop.exists():
            break
        previous = db.execute("SELECT max(seq) FROM events").fetchone()[0] or 0
        pulse.touch()
        started = time.monotonic()
        child = subprocess.Popen([sys.executable, str(ENTRY), "_schedule", mode, *options],
                                 cwd=project.root, env=child_env, pass_fds=(handle.fileno(),))
        polled = awake = time.time()
        while child.poll() is None:
            # A long gap between polls means this process was suspended, usually
            # along with the scheduler. Give the heartbeat time to catch up.
            now = time.time()
            if now - polled > 10:
                awake = now
            polled = now
            if now - max(awake, pulse.stat().st_mtime) > 60:
                child.kill()
                child.wait()
                break
            time.sleep(1)
        # A stale blocked phase from before startup must not suppress recovery.
        terminal = db.execute("""SELECT status,note FROM events WHERE task='' AND seq>?
                                 ORDER BY seq DESC LIMIT 1""", (previous,)).fetchone()
        if terminal and terminal[0] == "blocked" and child.returncode:
            return terminal[1]
        if project.stop.exists() or (terminal and terminal[0] in ("complete", "blocked", "paused")):
            break
        if time.monotonic() - started >= 300 and time.time() - pulse.stat().st_mtime <= 60:
            count = 0
        count += 1
        if count > 3:
            with db:
                event(db, "", "blocked", "Repeated scheduler exits. Inspect supervisor.log")
            return "Repeated scheduler exits. Inspect supervisor.log"
        with db:
            event(db, "", "recovering", f"Scheduler exited {child.returncode}. Restart {count}/3")
        mode = "recover"
        time.sleep(count)
    if project.stop.exists() and meta(db, "phase") not in ("complete", "paused"):
        with db:
            event(db, "", "paused", "Stop requested")


def launch(project, db, mode, background, options, detached=False):
    require(meta(db, "phase") == "ready" or mode == "resume", "Existing run. Use resume.")
    require(not project.stop.exists() or mode == "resume", "Paused. Use resume.")
    if background:
        old_url = meta(db, "dashboard")
        with (project.local / "supervisor.log").open("ab") as log:
            proc = subprocess.Popen([sys.executable, str(ENTRY), mode, "--_detached", *options], cwd=project.root,
                                    stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                    start_new_session=True)
        for _ in range(100):
            if proc.poll() is not None:
                require(proc.returncode == 0, "Launch failed. Inspect .port/local/supervisor.log")
                break
            if (url := meta(db, "dashboard")) and url != old_url:
                break
            time.sleep(0.1)
        url = meta(db, "dashboard")
        require(not url or url != old_url, "Supervisor did not publish a new dashboard. Inspect supervisor.log")
        print(url or meta(db, "phase"))
        return
    with ExitStack() as stack:
        with lock(project, handoff=mode == "resume") as handle:
            if mode == "resume" and project.stop.exists():
                project.stop.unlink()
            url = stack.enter_context(serve(project, db))
            print(url, flush=True)
            with ExitStack() as signals:
                for sig in (signal.SIGTERM, signal.SIGINT):
                    old = signal.signal(sig, lambda *_: project.stop.touch())
                    signals.callback(signal.signal, sig, old)
                failure = watch(project, db, mode, handle, options)
                if failure:
                    if not detached:
                        raise ValueError(failure)
                    print(f"codex-port: {failure}", file=sys.stderr, flush=True)
        # Keep the final reason visible without holding the scheduler lock.
        # A new run publishes its own URL and retires this listener.
        if detached and meta(db, "phase") == "blocked":
            while (not project.stop.exists() and project.db.exists()
                   and meta(db, "dashboard") == url and meta(db, "version") == project.version):
                time.sleep(1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["init", "start", "status", "gaps", "resume", "pause",
                                            "dashboard", "_schedule"])
    parser.add_argument("mode", nargs="?", choices=["start", "resume", "recover"])
    parser.add_argument("--background", action="store_true")
    parser.add_argument("--_detached", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--build-ahead", metavar="OFFLINE_CHECK",
                        help="Allow independent implementation before final evidence")
    parser.add_argument("--only", metavar="CASES", help="Work on these comma-separated cases only")
    args = parser.parse_args()
    command = args.command
    options = []
    if args.build_ahead is not None:
        require(command in ("start", "resume", "_schedule"), "Use --build-ahead on start or resume")
        options = ["--build-ahead", args.build_ahead]
    only = [key for key in (args.only or "").split(",") if key]
    if args.only is not None:
        require(only and command in ("start", "resume", "_schedule"), "Use --only CASE on start or resume")
        options += ["--only", ",".join(only)]
    root = Path.cwd() if command == "init" else find_root(Path.cwd())
    if command == "pause":
        stop = root / ".port/local/STOP"
        require(stop.parent.resolve() == stop.parent and not stop.is_symlink(), "Invalid state path")
        stop.touch()
        print("Pause requested")
        return
    p = Project(root)
    if args.build_ahead is not None:
        require(args.build_ahead in p.config.get("verification", {}).get("controls", []),
                "Build ahead requires a configured offline control")
    require(set(only) <= p.items.keys(), "Unknown case in --only")
    if command == "init":
        p.local.mkdir(mode=0o700, exist_ok=True)
        p.local.chmod(0o700)  # Setup may have created it to hold a baseline.
        with lock(p, handoff=True):
            p.initialize(locked=True)
        with closing(p.connect(readonly=True)) as db:
            count = db.execute("SELECT COUNT(*) FROM jobs WHERE status='verified'").fetchone()[0]
        print(f"{p.config['game']}: {count}/{len(p.tasks)} cases verified")
        return
    with closing(p.connect(readonly=command in ("status", "gaps", "dashboard"))) as db:
        if command == "status":
            print(json.dumps(snapshot(p, db), indent=2))
        elif command == "gaps":
            print(json.dumps(gaps(p, db), indent=2))
        elif command == "dashboard":
            with serve(p, db, publish=False) as url:
                print(url, flush=True)
                try:
                    while True:
                        time.sleep(3600)
                except KeyboardInterrupt:
                    pass
        elif command == "_schedule":
            fd = int(os.environ.pop("PORT_LOCK_FD", "-1"))
            require(fd >= 0 and os.path.samestat(os.fstat(fd), (p.local / "lock").stat()),
                    "Scheduler requires a supervisor")
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                asyncio.run(execute(p, db, args.mode, build_check=args.build_ahead, only=only))
            except (ValueError, KeyError, OSError, UnfinishedIntegration):
                # The supervisor reports the recorded reason once.
                if meta(db, "phase") == "blocked":
                    raise SystemExit(1) from None
                raise
        else:
            launch(p, db, command, args.background, options, args._detached)
