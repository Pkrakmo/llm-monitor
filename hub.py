#!/usr/bin/env python3
"""Always-on half of LLM Monitor: hosts the page and the last pushed status.

collector.py on the workstation POSTs snapshots to /api/push. When they stop
arriving the workstation is assumed to be off and the AIs are reported asleep.
"""

from __future__ import annotations

import hmac
import json
import os
import sys
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from server import BIND, PORT, Handler, load_token, local_ip_for_default_route, now_ms

TOKEN = load_token()
STATE_FILE = Path(
    os.environ.get("LLM_MONITOR_STATE", "~/.local/state/llm-monitor/last.json")
).expanduser()
ASLEEP_AFTER_MS = int(float(os.environ.get("LLM_MONITOR_ASLEEP_AFTER", "20")) * 1000)
SAVE_EVERY_S = 60
MAX_BODY = 2 * 1024 * 1024


def put_to_sleep(status: dict) -> dict:
    """Copy of the last snapshot with nothing marked as working any more."""
    summary = dict(status.get("summary") or {}, active_sessions=0)
    summary["models"] = [dict(m, active_sessions=0) for m in summary.get("models") or []]
    sessions = [
        dict(s, status="idle", activity=None) for s in status.get("sessions") or []
    ]
    return dict(status, summary=summary, sessions=sessions)


class Store:
    def __init__(self, path: Path = STATE_FILE):
        self.path = path
        self.lock = threading.Lock()
        self.status: dict = {}
        self.error = None
        self.last_seen = 0
        self.saved_at = None
        try:
            saved = json.loads(path.read_text())
            self.status, self.last_seen = saved["status"], int(saved["last_seen"])
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError) as exc:
            print(f"ignoring unreadable state file: {exc}", file=sys.stderr, flush=True)

    def push(self, payload: dict) -> None:
        with self.lock:
            self.last_seen = now_ms()
            self.error = payload.get("error")
            if self.error:
                return  # keep the last good snapshot
            self.status = payload
            if self.saved_at is None or time.monotonic() - self.saved_at >= SAVE_EVERY_S:
                self.saved_at = time.monotonic()
                try:
                    self._save()
                except OSError as exc:
                    print(f"could not save state: {exc}", file=sys.stderr, flush=True)

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        # Session previews are private: owner-only.
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
            json.dump({"last_seen": self.last_seen, "status": self.status}, fh)
        os.replace(tmp, self.path)

    def view(self) -> dict:
        with self.lock:
            status, error, last_seen = self.status, self.error, self.last_seen
        asleep = now_ms() - last_seen > ASLEEP_AFTER_MS
        if asleep:
            status = put_to_sleep(status)
        elif error:
            return {"error": f"workstation: {error}"}
        return dict(status, asleep=asleep, last_seen=last_seen or None)


class HubHandler(Handler):
    store: Store
    timeout = 15

    def _json(self, code: int, value: dict):
        body = json.dumps(value, separators=(",", ":")).encode()
        self._send(code, body, "application/json; charset=utf-8")

    def do_GET(self):
        if urlparse(self.path).path == "/api/status":
            view = self.store.view()
            self._json(500 if "error" in view else 200, view)
        else:
            super().do_GET()

    def do_POST(self):
        if urlparse(self.path).path != "/api/push":
            return self._json(404, {"error": "not found"})
        given = self.headers.get("Authorization", "").encode()
        if not hmac.compare_digest(given, f"Bearer {TOKEN}".encode()):
            return self._json(401, {"error": "bad token"})
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            return self._json(411, {"error": "length required"})
        if not 0 < length <= MAX_BODY:
            return self._json(413, {"error": "bad size"})
        try:
            payload = json.loads(self.rfile.read(length))
        except ValueError:
            return self._json(400, {"error": "bad json"})
        if not isinstance(payload, dict) or not ("error" in payload or "summary" in payload):
            return self._json(400, {"error": "bad payload"})
        self.store.push(payload)
        self._json(200, {"ok": True})


def main():
    if not TOKEN:
        print("error: set LLM_MONITOR_TOKEN_FILE or LLM_MONITOR_TOKEN", file=sys.stderr)
        return 1
    bind = BIND
    if bind in ("", "auto"):
        bind = local_ip_for_default_route() or "127.0.0.1"
    HubHandler.store = Store()
    server = ThreadingHTTPServer((bind, PORT), HubHandler)
    server.daemon_threads = True
    print(f"LLM monitor hub listening on http://{bind}:{PORT}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
