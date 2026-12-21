"""Read-only loopback dashboard shared by every checkout."""
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import threading

from .project import put, snapshot


@contextmanager
def serve(project, db, *, publish=True):
    assets = Path(__file__).resolve().parent.parent / "dashboard"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.headers.get("Host") != self.server.address:
                return self.send_error(403)
            path = self.path.split("?", 1)[0]
            if path in ("/", "/app.js", "/style.css"):
                name = "index.html" if path == "/" else path[1:]
                mime = {"/": "text/html", "/app.js": "text/javascript", "/style.css": "text/css"}
                return self.reply(mime[path], (assets / name).read_bytes())
            with closing(project.connect(readonly=True)) as reader:
                if path == "/api/roadmap":
                    return self.reply("application/json", json.dumps(project.tasks).encode())
                if path == "/api/progress":
                    return self.reply("application/json", json.dumps(snapshot(project, reader)).encode())
                if path != "/events":
                    return self.send_error(404)
                self.reply("text/event-stream", None)
                previous = None
                while not self.server.closed.is_set():
                    seq = reader.execute("SELECT max(seq) FROM events").fetchone()[0]
                    msg = f"id: {seq}\ndata: {seq}\n\n" if seq != previous else ": heartbeat\n\n"
                    try:
                        self.wfile.write(msg.encode())
                        self.wfile.flush()
                    except OSError:
                        return
                    previous = seq
                    self.server.closed.wait(2)

        def reply(self, mime, body):
            self.send_response(200)
            self.send_header("Content-Type", mime + "; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            if body is not None:
                self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.address = f"127.0.0.1:{server.server_port}"
        server.closed = threading.Event()
        url = "http://" + server.address
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        if publish:
            with db:
                put(db, "dashboard_pid", str(os.getpid()))
                put(db, "dashboard", url)
        try:
            yield url
        finally:
            server.closed.set()
            server.shutdown()
            thread.join()
            if publish:
                with db:
                    db.execute("DELETE FROM meta WHERE key IN ('dashboard', 'dashboard_pid') "
                               "AND EXISTS (SELECT 1 FROM meta WHERE key='dashboard' AND value=?)", (url,))
