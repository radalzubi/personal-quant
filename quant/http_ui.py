"""Loopback-only interactive workstation, with a closed set of bounded job actions."""

import hmac, os, secrets, threading, urllib.parse, webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from . import jobs
from .dashboard import html
from .store import now


def ledger_identity(path):
    from .store import digest
    return "PersonalQuant/3/" + digest(str(path.resolve()))


def serve(db, port, launch):
    path = Path(db.execute("PRAGMA database_list").fetchone()[2])
    jobs.schema(db)
    token = secrets.token_urlsafe(32)
    wake = threading.Event()
    done = threading.Event()

    def worker():
        while not done.is_set():
            wake.wait(2)
            wake.clear()
            if not done.is_set():
                jobs.execute(path)

    class Handler(BaseHTTPRequestHandler):
        def local(self):
            return self.headers.get("Host") in (
                "127.0.0.1:" + str(port),
                "localhost:" + str(port),
            )

        def reply(self, payload, ctype="text/plain", status=200):
            data = payload.encode()
            self.send_response(status)
            self.send_header("Content-Type", ctype + "; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if not self.local():
                return self.send_error(403)
            if self.path == "/health":
                return self.reply("ok")
            if self.path == "/identity":
                return self.reply(ledger_identity(path))
            if self.path != "/":
                return self.send_error(404)
            self.reply(html(db, token), "text/html")

        def do_POST(self):
            origins = {
                "http://" + x + ":" + str(port) for x in ("127.0.0.1", "localhost")
            }
            if not self.local() or self.headers.get("Origin") not in origins:
                return self.send_error(403)
            if self.path not in ("/jobs/refresh", "/jobs/research", "/paper/stop"):
                return self.send_error(404)
            if self.headers.get_content_type() != "application/x-www-form-urlencoded":
                return self.send_error(415)
            try:
                size = int(self.headers["Content-Length"])
            except (TypeError, ValueError):
                return self.send_error(400)
            if not 0 < size <= 256:
                return self.send_error(413)
            params = urllib.parse.parse_qs(
                self.rfile.read(size).decode("ascii", errors="replace")
            )
            if (
                set(params) != {"token"}
                or len(params["token"]) != 1
                or not hmac.compare_digest(params["token"][0], token)
            ):
                return self.send_error(403)
            if self.path == "/paper/stop":
                db.execute("UPDATE config SET value='1' WHERE name='stop'")
                tab = "portfolio"
            else:
                kind = self.path.split("/")[-1]
                try:
                    jobs.enqueue(db, kind, "UI/" + kind + "/" + now()[:16])
                except ValueError as e:
                    return self.reply(str(e), status=429)
                wake.set()
                tab = "today" if kind == "refresh" else "research"
            self.send_response(303)
            self.send_header("Location", "/#" + tab)
            self.end_headers()

        def log_message(self, *a):
            pass

    with HTTPServer(("127.0.0.1", port), Handler) as server:
        thread = threading.Thread(
            target=worker, name="personal-quant-jobs", daemon=True
        )
        thread.start()
        try:
            if launch:
                webbrowser.open("http://127.0.0.1:" + str(port))
            server.serve_forever()
        finally:
            done.set()
            wake.set()
            thread.join(timeout=1)
