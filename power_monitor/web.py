"""A small phone page for marking when appliances start and stop.

It has no login, so only run it on a home network.
"""
import json
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import marks, store

PAGE = Path(__file__).with_name("mark.html")


def make_server(config, host="0.0.0.0"):
    class Handler(BaseHTTPRequestHandler):
        def reply(self, status, body, kind="application/json"):
            data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", f"{kind}; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def with_database(self, work):
            db = store.connect(config["database"])
            try:
                work(db)
                now = round(time.time() * 1000)
                self.reply(200, {"appliances": config["appliances"],
                                 "marks": marks.recent(db, config, now)})
            finally:
                db.close()

        def do_GET(self):
            if self.path == "/":
                self.reply(200, PAGE.read_bytes(), "text/html")
            elif self.path == "/marks":
                self.with_database(lambda db: None)
            else:
                self.reply(404, {"error": "not found"})

        def do_POST(self):
            try:
                length = int(self.headers.get("Content-Length", 0))
            except ValueError:
                length = 0
            if not 0 < length <= 1000:
                return self.reply(400, {"error": "bad length"})
            # Read before replying, or a refusal can reset the connection.
            data = self.rfile.read(length)
            # Requiring JSON stops other web sites from posting here through a browser.
            if self.headers.get("Content-Type") != "application/json":
                return self.reply(415, {"error": "send JSON"})
            try:
                body = json.loads(data)
                if self.path == "/marks":
                    self.with_database(lambda db: marks.add(
                        db, config, body["appliance"], body["action"], round(time.time() * 1000)))
                elif self.path == "/remove":
                    self.with_database(lambda db: marks.remove(db, int(body["id"])))
                else:
                    self.reply(404, {"error": "not found"})
            except (ValueError, KeyError, TypeError) as error:
                self.reply(400, {"error": str(error)})
            except sqlite3.Error as error:
                self.reply(503, {"error": str(error)})

        def log_message(self, *args):
            pass

    return ThreadingHTTPServer((host, config["web_port"]), Handler)


def start(config):
    """Serve the page in the background while the collector runs."""
    server = make_server(config)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server
