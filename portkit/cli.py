"""Foreground CLI and detached supervisor for a single project."""
import argparse
import asyncio
from contextlib import closing, contextmanager
import fcntl
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

from .project import Project, event, find_root, meta, require, snapshot
from .scheduler import execute
from .web import serve

ENTRY = Path(__file__).resolve().parent.parent / "port.py"


@contextmanager
def lock(project):
    with (project.local / "lock").open("a") as out:
        try:
            fcntl.flock(out, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("This checkout already has an active supervisor") from None
        yield out


def watch(project, db, mode, handle, options):
    count = 0
    child_env = dict(os.environ, PORT_LOCK_FD=str(handle.fileno()))
    pulse = project.local / "heartbeat"
    with serve(project, db) as url:
        print(url, flush=True)
        while not project.stop.exists():
            pulse.touch()
            child = subprocess.Popen([sys.executable, str(ENTRY), "_schedule", mode, *options],
                                     cwd=project.root, env=child_env, pass_fds=(handle.fileno(),))
            while child.poll() is None:
                if time.time() - pulse.stat().st_mtime > 60:
                    child.kill()
                    child.wait()
                    break
                time.sleep(1)
            if child.returncode == 0 or project.stop.exists() or meta(db, "phase") in ("complete", "blocked"):
                break
            count += 1
            if count > 3:
                with db:
                    event(db, "", "blocked", "Repeated scheduler exits. Inspect supervisor.log")
                break
            mode = "recover"
            time.sleep(count)
        if project.stop.exists() and meta(db, "phase") != "complete":
            with db:
                event(db, "", "paused", "Stop requested")


def launch(project, db, mode, background, options):
    require(meta(db, "phase") == "ready" or mode == "resume", "Existing run. Use resume.")
    require(not project.stop.exists() or mode == "resume", "Paused. Use resume.")
    if background:
        with (project.local / "supervisor.log").open("ab") as log:
            proc = subprocess.Popen([sys.executable, str(ENTRY), mode, *options], cwd=project.root,
                                    stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                    start_new_session=True)
        for _ in range(100):
            if proc.poll() is not None:
                require(proc.returncode == 0, "Launch failed. Inspect .port/local/supervisor.log")
                break
            if meta(db, "dashboard"):
                break
            time.sleep(0.1)
        print(meta(db, "dashboard") or meta(db, "phase"))
        return
    with lock(project) as handle:
        if mode == "resume" and project.stop.exists():
            project.stop.unlink()
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: project.stop.touch())
        watch(project, db, mode, handle, options)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["init", "start", "status", "resume", "pause", "dashboard",
                                            "_schedule"])
    parser.add_argument("mode", nargs="?", choices=["start", "resume", "recover"])
    parser.add_argument("--background", action="store_true")
    parser.add_argument("--build-ahead", metavar="OFFLINE_CHECK",
                        help="Allow independent implementation before final evidence")
    args = parser.parse_args()
    command = args.command
    options = []
    if args.build_ahead is not None:
        require(command in ("start", "resume", "_schedule"), "Use --build-ahead on start or resume")
        options = ["--build-ahead", args.build_ahead]
    root = Path.cwd() if command == "init" else find_root(Path.cwd())
    if command == "pause":
        stop = root / ".port/local/STOP"
        require(stop.parent.resolve() == stop.parent and not stop.is_symlink(), "Invalid state path")
        stop.touch()
        print("Pause requested")
        return
    p = Project(root)
    if options:
        require(args.build_ahead in p.config.get("verification", {}).get("controls", []),
                "Build ahead requires a configured offline control")
    if command == "init":
        p.local.mkdir(mode=0o700, exist_ok=True)
        with lock(p):
            p.initialize()
        with closing(p.connect(readonly=True)) as db:
            count = db.execute("SELECT COUNT(*) FROM jobs WHERE status='verified'").fetchone()[0]
        print(f"{p.config['game']}: {count}/{len(p.tasks)} cases verified")
        return
    with closing(p.connect(readonly=command == "status")) as db:
        if command == "status":
            print(json.dumps(snapshot(p, db), indent=2))
        elif command == "dashboard":
            with lock(p), serve(p, db) as url:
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
            asyncio.run(execute(p, db, args.mode, build_check=args.build_ahead))
        else:
            launch(p, db, command, args.background, options)
