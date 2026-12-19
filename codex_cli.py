"""Read-only incremental Codex CLI rollout tracker."""

import json
import os
import threading
from pathlib import Path

from claude_code import (
    SESSION_WINDOW_MS, TOOL_RUNNING_GRACE_MS, WAITING_MODEL_GRACE_MS,
    _clip, _local_day, _new_bucket, _ts_ms,
)

SESSIONS_DIR = Path(os.environ.get("CODEX_SESSIONS_DIR", "~/.codex/sessions")).expanduser()


class _Rollout:
    def __init__(self, path):
        self.offset = 0
        self.partial = b""
        self.sid = path.stem
        self.cwd = None
        self.model = "codex"
        self.title = self.prompt = self.text = ""
        self.kind = None
        self.pending = {}
        self.tools = []
        self.days = {}
        self.tokens = dict.fromkeys(("input", "output", "reasoning", "cache_read", "cache_write"), 0)
        self.previous = {}
        self.is_subagent = False

    def refresh(self, path, size):
        if size == self.offset:
            return
        with path.open("rb") as stream:
            stream.seek(self.offset)
            lines = (self.partial + stream.read(size - self.offset)).split(b"\n")
            self.offset = stream.tell()
        self.partial = lines.pop()
        for line in lines:
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if isinstance(entry, dict) and isinstance(entry.get("payload"), dict):
                self.apply(entry)

    def usage(self, info, at):
        # token_usage_record and last_token_usage describe the same calls.
        total = info.get("total_token_usage")
        if not total or not at or total == self.previous:
            return
        previous = self.previous
        self.previous = total
        if total.get("total_tokens", 0) < previous.get("total_tokens", 0):
            previous = {}

        def delta(key):
            return max(0, total.get(key, 0) - previous.get(key, 0))

        # Codex includes cached input and reasoning in input and output.
        cached = delta("cached_input_tokens")
        reasoning = delta("reasoning_output_tokens")
        amounts = {
            "input": max(0, delta("input_tokens") - cached),
            "cache_read": cached,
            "output": max(0, delta("output_tokens") - reasoning),
            "reasoning": reasoning,
        }
        if any(amounts.values()):
            day = self.days.setdefault(_local_day(at), _new_bucket())
            day["calls"] += 1
            for key, value in amounts.items():
                day[key] += value
                self.tokens[key] += value

    def apply(self, entry):
        record = entry.get("type")
        p = entry["payload"]
        kind = p.get("type")
        if record in ("session_meta", "turn_context"):
            if record == "session_meta":
                self.sid = p.get("id") or self.sid
                # Guardian/approval reviewers and other subagents: count tokens, don't list.
                self.is_subagent = bool(p.get("parent_thread_id")) or isinstance(p.get("source"), dict)
            self.cwd = p.get("cwd") or self.cwd
            self.model = p.get("model") or self.model
            return
        if record == "event_msg":
            if kind == "token_count":
                self.usage(p.get("info") or {}, _ts_ms(entry.get("timestamp")))
            elif kind in ("task_complete", "turn_complete", "turn_aborted"):
                self.pending.clear()
                self.kind = "end"
            elif kind in ("task_started", "turn_started"):
                self.pending.clear()
                self.kind = "waiting"
            elif kind == "user_message":
                self.user_message(p.get("message"))
            elif kind == "agent_message" and self.kind != "end":
                self.text = _clip(p.get("message"), 320)
                self.kind = "writing"
            elif kind == "agent_reasoning" and self.kind != "end":
                self.kind = "thinking"
            return
        if record != "response_item":
            return
        if kind == "message":
            text = " ".join(str(b.get("text") or "") for b in p.get("content") or []
                            if isinstance(b, dict)).strip()
            if p.get("role") == "user" and text and not text.startswith(
                ("<environment_context>", "<turn_aborted>", "<permissions instructions>", "# AGENTS.md")
            ):
                self.user_message(text)
            elif p.get("role") == "assistant" and self.kind != "end":
                self.text = _clip(text, 320)
                self.kind = "writing"
        elif self.kind == "end":
            return  # A late result must not reopen an aborted turn.
        elif kind == "reasoning":
            self.kind = "thinking"
        elif kind in ("function_call", "custom_tool_call"):
            tool = {"name": p.get("name") or "tool", "id": p.get("call_id"),
                    "at": _ts_ms(entry.get("timestamp")) or 0, "detail": ""}
            self.pending[tool["id"]] = tool
            self.tools.append(tool)
            del self.tools[:-3]
        elif kind in ("function_call_output", "custom_tool_call_output"):
            self.pending.pop(p.get("call_id"), None)
            self.kind = "waiting"

    def user_message(self, text):
        self.prompt = _clip(text, 220)
        self.title = self.title or _clip(text, 90)
        self.kind = "waiting"

    def view(self, mtime, now):
        age = now - mtime
        activity = None
        if self.pending and age < TOOL_RUNNING_GRACE_MS:
            tool = next(reversed(self.pending.values()))
            activity = {"kind": "tool", "label": f"Running {tool['name']}", "detail": ""}
        elif not self.pending and age < WAITING_MODEL_GRACE_MS:
            labels = {"waiting": "Waiting for model", "thinking": "Thinking",
                      "writing": "Writing response"}
            if self.kind in labels:
                activity = {"kind": self.kind, "label": labels[self.kind],
                            "detail": self.text if self.kind == "writing" else ""}
        return {
            "id": self.sid, "parent_id": None, "title": self.title or "Codex CLI session",
            "directory": self.cwd, "project": Path(self.cwd or "").name or (self.cwd or ""),
            "status": "working" if activity else "idle",
            "model": {"id": self.model, "provider": "codex-cli", "label": f"codex-cli/{self.model}"},
            "agent": "codex-cli", "avatar": "codex",
            "tokens": {**self.tokens, "total": sum(self.tokens.values())},
            "cost": 0.0, "updated_at": mtime, "activity": activity,
            "latest_prompt": self.prompt, "latest_text": self.text,
            "recent_tools": [
                {"name": t["name"], "detail": t["detail"], "at": t["at"],
                 "status": "running" if t["id"] in self.pending else "completed"}
                for t in reversed(self.tools)
            ],
            "turn_tps": None,
        }


class CodexCLITracker:
    def __init__(self, sessions_dir=SESSIONS_DIR):
        self.sessions_dir = Path(sessions_dir)
        self.files = {}
        self.lock = threading.Lock()

    def snapshot(self, now, today_start):
        stats = _new_bucket()
        today = _local_day(today_start)
        sessions = []
        today_sessions = set()
        live = {}
        with self.lock:
            for path in self.sessions_dir.glob("*/*/*/rollout-*.jsonl"):
                try:
                    stat = path.stat()
                    mtime = int(stat.st_mtime * 1000)
                    if mtime < now - SESSION_WINDOW_MS:
                        continue
                    state = self.files.get(path)
                    if state is None or stat.st_size < state.offset:
                        state = _Rollout(path)
                    state.refresh(path, stat.st_size)
                except OSError:
                    continue
                live[path] = state
                if not state.is_subagent:
                    sessions.append(state.view(mtime, now))
                if today in state.days:
                    today_sessions.add(state.sid)
                    for key, value in state.days[today].items():
                        stats[key] += value
            self.files = live
        return {"stats": stats, "sessions": sessions, "today_sessions": today_sessions}
