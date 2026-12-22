#!/usr/bin/env python3
"""Small local-network dashboard for watching OpenCode/LLM activity.

Serves a mobile-friendly page and a JSON status endpoint backed by local
OpenCode, Claude Code and Codex CLI data. Binds to the LAN address only; no external calls.
"""

from __future__ import annotations

import json
import os
import socket
import sqlite3
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from claude_code import ClaudeCodeTracker
from codex_cli import CodexCLITracker

HERE = Path(__file__).resolve().parent
DB_PATH = os.environ.get(
    "OPENCODE_DB", str(Path.home() / ".local/share/opencode/opencode.db")
)
DISABLED = {name.strip().lower() for name in os.environ.get("LLM_MONITOR_DISABLE", "").split(",")}
PORT = int(os.environ.get("LLM_MONITOR_PORT", "8787"))
BIND = os.environ.get("LLM_MONITOR_BIND", "auto")
HOME_DIR = str(Path.home()).rstrip("/")


def redact_home(value):
    """Replace the user's full home directory with ~ in dashboard payloads."""
    if isinstance(value, str):
        return value.replace(HOME_DIR, "~")
    if isinstance(value, list):
        return [redact_home(item) for item in value]
    if isinstance(value, dict):
        return {key: redact_home(item) for key, item in value.items()}
    return value
CLAUDE_CODE = ClaudeCodeTracker()
CODEX_CLI = CodexCLITracker()


def local_ip_for_default_route() -> str | None:
    """Return the primary LAN IPv4 address (without sending any packets)."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("192.0.2.1", 80))  # documentation-only address
            return s.getsockname()[0]
        finally:
            s.close()
    except OSError:
        return None


def load_token() -> str:
    """Shared push token for hub.py/collector.py, from a file or the environment."""
    path = os.environ.get("LLM_MONITOR_TOKEN_FILE")
    if path:
        return Path(path).expanduser().read_text().strip()
    return os.environ.get("LLM_MONITOR_TOKEN", "")


def now_ms() -> int:
    return int(time.time() * 1000)


def parse_json(raw: str | None, default):
    if not raw:
        return default
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


def clip(value, limit: int) -> str:
    text = " ".join(str(value or "").split())
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"


def load_model(raw) -> dict | None:
    data = parse_json(raw, None)
    if not isinstance(data, dict):
        return None
    model_id = data.get("id") or data.get("modelID")
    provider = data.get("providerID") or data.get("provider")
    if not model_id:
        return None
    return {"id": model_id, "provider": provider, "label": f"{provider}/{model_id}" if provider else model_id}


def open_db() -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=2.0)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA query_only = ON")
    con.execute("PRAGMA busy_timeout = 1500")
    return con


def model_family(provider, model_id, agent=None) -> str:
    text = f"{provider or ''}/{model_id or ''}/{agent or ''}".lower()
    if "claude" in text or "anthropic" in text:
        return "claude"
    if "deepseek" in text:
        return "deepseek"
    if "codex" in text or "openai" in text or "gpt-" in text or text.startswith("/gpt") or "/o1" in text or "/o3" in text or "/o4" in text:
        return "codex"
    return "default"


def tool_summary(data: dict) -> dict:
    state = data.get("state") if isinstance(data.get("state"), dict) else {}
    tool_input = state.get("input") if isinstance(state.get("input"), dict) else {}
    name = data.get("name") or "tool"
    detail = ""
    for key in (
        "description",
        "command",
        "filePath",
        "file_path",
        "path",
        "pattern",
        "query",
        "url",
        "prompt",
    ):
        value = tool_input.get(key)
        if isinstance(value, str) and value.strip():
            detail = clip(value, 180)
            break
    return {
        "name": name,
        "status": state.get("status") or ("running" if not state.get("executed") else "completed"),
        "detail": detail,
    }


def empty_snapshot():
    today = {
        "input": 0,
        "output": 0,
        "reasoning": 0,
        "cache_read": 0,
        "cache_write": 0,
        "cost": 0.0,
    }
    today_sessions: set[str] = set()
    model_stats = {
        key: {"id": key, "calls": 0, "input": 0, "output": 0, "reasoning": 0, "cache_read": 0, "cache_write": 0, "cost": 0.0}
        for key in ("deepseek", "claude", "codex")
    }
    return today, today_sessions, model_stats, []


def opencode_snapshot(now, today_start):
    today, today_sessions, model_stats, sessions = empty_snapshot()
    con = open_db()
    try:
        for row in con.execute(
            "SELECT session_id, data FROM session_message "
            "WHERE type = 'assistant' AND time_created >= ?",
            (today_start,),
        ):
            msg = parse_json(row["data"], {})
            tokens = msg.get("tokens") if isinstance(msg.get("tokens"), dict) else {}
            cache = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else {}
            today_sessions.add(row["session_id"])
            msg_model = msg.get("model") if isinstance(msg.get("model"), dict) else {}
            family = model_family(msg_model.get("providerID"), msg_model.get("id"), msg.get("agent"))
            if family not in model_stats:
                family = "deepseek"
            bucket = model_stats[family]
            bucket["calls"] += 1
            bucket["input"] += int(tokens.get("input") or 0)
            bucket["output"] += int(tokens.get("output") or 0)
            bucket["reasoning"] += int(tokens.get("reasoning") or 0)
            bucket["cache_read"] += int(cache.get("read") or 0)
            bucket["cache_write"] += int(cache.get("write") or 0)
            today["input"] += int(tokens.get("input") or 0)
            today["output"] += int(tokens.get("output") or 0)
            today["reasoning"] += int(tokens.get("reasoning") or 0)
            today["cache_read"] += int(cache.get("read") or 0)
            today["cache_write"] += int(cache.get("write") or 0)
            try:
                cost = float(msg.get("cost") or 0)
            except (TypeError, ValueError):
                cost = 0.0
            today["cost"] += cost
            bucket["cost"] += cost

        session_rows = con.execute(
            """
            SELECT id, parent_id, title, directory, cost, tokens_input, tokens_output,
                   tokens_reasoning, tokens_cache_read, tokens_cache_write, model, agent,
                   time_created, time_updated, time_busy, time_idle, time_compacting,
                   time_archived, time_suspended
            FROM session_v2
            WHERE time_archived IS NULL
              AND (time_updated >= ? OR (time_idle IS NULL AND time_updated >= ?))
            ORDER BY time_updated DESC
            LIMIT 10
            """,
            (now - 24 * 60 * 60 * 1000, now - 10 * 60 * 1000),
        ).fetchall()

        for s in session_rows:
            sid = s["id"]
            updated = int(s["time_updated"] or 0)
            recently_updated = now - updated < 10 * 60 * 1000
            busy_at = int(s["time_busy"] or 0)
            idle_at = int(s["time_idle"] or 0)
            # OpenCode keeps the previous idle timestamp when a new turn starts;
            # the session is active when busy time is newer than idle time.
            is_busy = s["time_idle"] is None or busy_at > idle_at
            working = is_busy and recently_updated

            # Latest message in the session (for streaming/completion state).
            latest_msg_row = con.execute(
                "SELECT id, type, seq, time_created, data FROM session_message "
                "WHERE session_id = ? ORDER BY seq DESC LIMIT 1",
                (sid,),
            ).fetchone()
            latest_msg = parse_json(latest_msg_row["data"], {}) if latest_msg_row else {}

            # Parts from the most recent few messages, newest first.
            parts = con.execute(
                """
                SELECT p.type, p.data, p.time_created, p.time_updated
                FROM session_part p
                WHERE p.session_id = ?
                  AND p.message_id IN (
                    SELECT id FROM session_message WHERE session_id = ? ORDER BY seq DESC LIMIT 6
                  )
                ORDER BY p.time_updated DESC, p.ordinal DESC
                LIMIT 24
                """,
                (sid, sid),
            ).fetchall()

            latest_text = ""
            recent_tools = []
            latest_part = None
            for p in parts:
                pdata = parse_json(p["data"], {})
                if latest_part is None:
                    latest_part = (p["type"], pdata, p["time_updated"])
                if not latest_text and p["type"] == "text":
                    latest_text = clip(pdata.get("text"), 320)
                if p["type"] == "tool" and len(recent_tools) < 3:
                    info = tool_summary(pdata)
                    info["at"] = p["time_updated"]
                    recent_tools.append(info)

            # Latest user prompt in this session.
            prompt_row = con.execute(
                "SELECT data FROM session_message WHERE session_id = ? AND type = 'user' "
                "ORDER BY seq DESC LIMIT 1",
                (sid,),
            ).fetchone()
            prompt_data = parse_json(prompt_row["data"], {}) if prompt_row else {}
            latest_prompt = clip(prompt_data.get("text"), 220)

            model = load_model(s["model"])
            if not model and isinstance(latest_msg.get("model"), dict):
                model = load_model(json.dumps(latest_msg["model"]))
            agent = latest_msg.get("agent") or s["agent"]
            avatar = model_family(model.get("provider") if model else None, model.get("id") if model else None, agent)

            activity = None
            if working:
                msg_time = latest_msg.get("time") if isinstance(latest_msg.get("time"), dict) else {}
                if s["time_compacting"] is not None:
                    activity = {"kind": "compacting", "label": "Compacting context", "detail": ""}
                elif latest_part:
                    ptype, pdata, ptime = latest_part
                    if ptype == "tool":
                        info = tool_summary(pdata)
                        if info["status"] == "running":
                            activity = {
                                "kind": "tool",
                                "label": f"Running {info['name']}",
                                "detail": info["detail"],
                            }
                        else:
                            activity = {
                                "kind": "thinking",
                                "label": "Processing tool result",
                                "detail": info["detail"],
                            }
                    elif ptype == "text":
                        activity = {"kind": "writing", "label": "Writing response", "detail": latest_text}
                    elif ptype == "reasoning":
                        activity = {"kind": "thinking", "label": "Thinking", "detail": ""}
                    else:
                        activity = {"kind": "working", "label": "Working", "detail": ""}
                elif msg_time and not msg_time.get("completed"):
                    activity = {"kind": "waiting", "label": "Waiting for model", "detail": ""}
                else:
                    activity = {"kind": "working", "label": "Working", "detail": ""}

            # Throughput of the most recent completed turn, when available.
            turn_tps = None
            if latest_msg_row and latest_msg_row["type"] == "assistant":
                msg_time = latest_msg.get("time") if isinstance(latest_msg.get("time"), dict) else {}
                tokens = latest_msg.get("tokens") if isinstance(latest_msg.get("tokens"), dict) else {}
                started = msg_time.get("firstToken") or msg_time.get("created")
                ended = msg_time.get("streamed") or msg_time.get("completed")
                produced = int(tokens.get("output") or 0) + int(tokens.get("reasoning") or 0)
                if started and ended and ended > started and produced > 0:
                    turn_tps = round(produced / ((ended - started) / 1000.0), 1)

            tokens = {
                "input": int(s["tokens_input"] or 0),
                "output": int(s["tokens_output"] or 0),
                "reasoning": int(s["tokens_reasoning"] or 0),
                "cache_read": int(s["tokens_cache_read"] or 0),
                "cache_write": int(s["tokens_cache_write"] or 0),
            }
            tokens["total"] = sum(tokens.values())

            sessions.append(
                {
                    "id": sid,
                    "parent_id": s["parent_id"],
                    "title": clip(s["title"] or "Untitled session", 90),
                    "directory": s["directory"],
                    "project": Path(s["directory"] or "").name or s["directory"],
                    "status": "working" if working else "idle",
                    "model": model,
                    "agent": agent,
                    "avatar": avatar,
                    "tokens": tokens,
                    "cost": float(s["cost"] or 0.0),
                    "updated_at": updated,
                    "activity": activity,
                    "latest_prompt": latest_prompt,
                    "latest_text": latest_text,
                    "recent_tools": recent_tools,
                    "turn_tps": turn_tps,
                }
            )

        return today, today_sessions, model_stats, sessions
    finally:
        con.close()


def build_status() -> dict:
    now = now_ms()
    today_start = int(
        datetime.now()
        .replace(hour=0, minute=0, second=0, microsecond=0)
        .timestamp()
        * 1000
    )
    tracker_errors = {}
    snapshot = None
    if "opencode" not in DISABLED:
        try:
            Path(DB_PATH).stat()
            snapshot = opencode_snapshot(now, today_start)
        except FileNotFoundError:
            pass
        except Exception as exc:
            tracker_errors["opencode"] = str(exc) or type(exc).__name__
    today, today_sessions, model_stats, sessions = snapshot or empty_snapshot()

    for family, tracker in (("claude", CLAUDE_CODE), ("codex", CODEX_CLI)):
        if family in DISABLED:
            continue
        try:
            snapshot = tracker.snapshot(now, today_start)
        except Exception as exc:
            tracker_errors[family] = str(exc) or type(exc).__name__
            continue
        for key, value in snapshot["stats"].items():
            model_stats[family][key] += value
            if key != "calls":
                today[key] += value
        today_sessions |= snapshot["today_sessions"]
        sessions.extend(snapshot["sessions"])

    total_today = sum(today[k] for k in ("input", "output", "reasoning", "cache_read", "cache_write"))
    model_cards = []
    for key, label in (("deepseek", "DeepSeek"), ("claude", "Claude"), ("codex", "Codex")):
        stat = model_stats[key]
        stat["name"] = label
        stat["tokens"] = sum(stat[k] for k in ("input", "output", "reasoning", "cache_read", "cache_write"))
        stat["cost"] = round(stat["cost"], 4)
        model_cards.append(stat)

    sessions.sort(key=lambda x: (x["status"] == "working", x["updated_at"]), reverse=True)
    sessions = sessions[:12]
    active_count = sum(1 for x in sessions if x["status"] == "working")

    active_by_family = {}
    for session in sessions:
        if session["status"] == "working":
            fam = session.get("avatar", "default")
            active_by_family[fam] = active_by_family.get(fam, 0) + 1
    for card in model_cards:
        card["active_sessions"] = active_by_family.get(card["id"], 0)

    payload = {
        "generated_at": now,
        "summary": {
            "active_sessions": active_count,
            "sessions_today": len(today_sessions),
            "tokens_today": total_today,
            "input_today": today["input"],
            "output_today": today["output"] + today["reasoning"],
            "reasoning_today": today["reasoning"],
            "cache_read_today": today["cache_read"],
            "cache_write_today": today["cache_write"],
            "cost_today": round(today["cost"], 4),
            "models": model_cards,
        },
        "sessions": sessions,
    }
    if tracker_errors:
        payload["tracker_errors"] = tracker_errors
    return redact_home(payload)


class Handler(BaseHTTPRequestHandler):
    server_version = "LLMMonitor/1.0"

    def log_message(self, fmt, *args):  # keep console quiet during polling
        pass

    def _send(self, code: int, body: bytes, content_type: str):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/api/status":
            try:
                payload = json.dumps(build_status(), separators=(",", ":")).encode()
                self._send(200, payload, "application/json; charset=utf-8")
            except Exception as exc:  # report status errors as JSON for the UI
                payload = json.dumps({"error": str(exc)}).encode()
                self._send(500, payload, "application/json; charset=utf-8")
            return
        if path in ("/", "/index.html"):
            try:
                self._send(200, (HERE / "index.html").read_bytes(), "text/html; charset=utf-8")
            except OSError as exc:
                self._send(500, str(exc).encode(), "text/plain; charset=utf-8")
            return
        if path.startswith("/avatars/"):
            name = path[len("/avatars/"):]
            allowed = {
                "mini-deepseek.png",
                "mini-clawd.png",
                "mini-oiioi.png",
                "default.svg",
            }
            if name in allowed:
                try:
                    content_type = "image/png" if name.endswith(".png") else "image/svg+xml; charset=utf-8"
                    self._send(200, (HERE / "avatars" / name).read_bytes(), content_type)
                except OSError:  # optional artwork: the page has fallbacks
                    self._send(404, b"not found", "text/plain; charset=utf-8")
                return
        if path.startswith("/pets/"):
            name = path[len("/pets/"):]
            allowed = {
                "deepseek.webp",
                "clawd.webp",
                "oiioi.webp",
            }
            if name in allowed:
                try:
                    self._send(200, (HERE / "pets" / name).read_bytes(), "image/webp")
                except OSError:  # optional artwork: the page has fallbacks
                    self._send(404, b"not found", "text/plain; charset=utf-8")
                return
        if path == "/favicon.ico":
            self._send(204, b"", "image/x-icon")
            return
        self._send(404, b"not found", "text/plain; charset=utf-8")


def main():
    bind = BIND
    if bind in ("", "auto"):
        bind = local_ip_for_default_route() or "127.0.0.1"
    server = ThreadingHTTPServer((bind, PORT), Handler)
    server.daemon_threads = True
    print(f"LLM monitor listening on http://{bind}:{PORT} (db: {DB_PATH})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
