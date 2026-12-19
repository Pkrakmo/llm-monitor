"""Claude Code session source for the LLM monitor.

Claude Code does not write to the OpenCode database; it appends JSONL
transcripts under ~/.claude/projects/<project-key>/<session>.jsonl (and
subagent transcripts under <session>/subagents/). This module tails those
files incrementally so large transcripts are parsed once, then only their new
bytes on each poll. Read-only; nothing is written to ~/.claude.
"""

from __future__ import annotations

import glob
import json
import os
import threading
import time
from datetime import datetime
from pathlib import Path

PROJECTS_DIR = Path(
    os.environ.get("CLAUDE_PROJECTS_DIR", str(Path.home() / ".claude/projects"))
)

# How long a session may stay "working" without its transcript changing.
WAITING_MODEL_GRACE_MS = 5 * 60 * 1000   # prompt/tool result sent, waiting for reply
TOOL_RUNNING_GRACE_MS = 20 * 60 * 1000   # long builds/tests, permission prompts
SESSION_WINDOW_MS = 24 * 60 * 60 * 1000

TOOL_DETAIL_KEYS = (
    "description", "command", "file_path", "filePath", "path", "pattern",
    "query", "url", "prompt", "skill",
)


def _clip(value, limit: int) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[: max(0, limit - 1)].rstrip() + "…"


def _ts_ms(raw) -> int | None:
    if not isinstance(raw, str):
        return None
    try:
        return int(datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError:
        return None


def _local_day(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d")


class _FileState:
    __slots__ = (
        "offset", "partial", "seen_ids", "usage_by_day", "title", "first_prompt",
        "latest_prompt", "latest_text", "tools", "pending_tool_ids", "last_kind",
        "last_at", "model", "cwd", "totals", "last_tps",
    )

    def __init__(self):
        self.offset = 0
        self.partial = b""
        self.seen_ids: set[str] = set()
        self.usage_by_day: dict[str, dict] = {}
        self.title = ""
        self.first_prompt = ""
        self.latest_prompt = ""
        self.latest_text = ""
        self.tools: list[dict] = []          # newest last, capped
        self.pending_tool_ids: set[str] = set()
        self.last_kind = None                # prompt | tool_result | tool_use | text | end | interrupted
        self.last_at = 0
        self.model = None
        self.cwd = None
        self.totals = {"input": 0, "output": 0, "reasoning": 0, "cache_read": 0, "cache_write": 0}
        self.last_tps = None


def _new_bucket() -> dict:
    return {"calls": 0, "input": 0, "output": 0, "reasoning": 0,
            "cache_read": 0, "cache_write": 0}


class ClaudeCodeTracker:
    def __init__(self, projects_dir: Path = PROJECTS_DIR):
        self.projects_dir = projects_dir
        self.files: dict[str, _FileState] = {}
        self.lock = threading.Lock()

    # ---------- parsing ----------
    def _apply(self, st: _FileState, entry: dict) -> None:
        etype = entry.get("type")
        if etype in ("ai-title", "custom-title"):
            title = entry.get("customTitle") or entry.get("aiTitle")
            if title and (etype == "custom-title" or not st.title.startswith("\x00")):
                st.title = ("\x00" if etype == "custom-title" else "") + str(title)
            return
        if etype not in ("user", "assistant"):
            return
        msg = entry.get("message") if isinstance(entry.get("message"), dict) else {}
        at = _ts_ms(entry.get("timestamp")) or 0
        if entry.get("cwd"):
            st.cwd = entry["cwd"]
        content = msg.get("content")
        blocks = content if isinstance(content, list) else (
            [{"type": "text", "text": content}] if isinstance(content, str) else []
        )

        if etype == "user":
            if entry.get("isMeta"):
                return
            for b in blocks:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "tool_result":
                    st.pending_tool_ids.discard(b.get("tool_use_id"))
                    st.last_kind, st.last_at = "tool_result", at
                elif b.get("type") == "text":
                    text = str(b.get("text") or "")
                    if text.startswith("[Request interrupted"):
                        st.pending_tool_ids.clear()
                        st.last_kind, st.last_at = "interrupted", at
                    elif text.strip() and not text.lstrip().startswith("<"):
                        st.latest_prompt = _clip(text, 220)
                        if not st.first_prompt:
                            st.first_prompt = _clip(text, 90)
                        st.last_kind, st.last_at = "prompt", at
            return

        # assistant
        if entry.get("isApiErrorMessage"):
            st.last_kind, st.last_at = "end", at
            return
        model = msg.get("model")
        if model and model != "<synthetic>":
            st.model = model
        mid = msg.get("id") or entry.get("requestId")
        usage = msg.get("usage") if isinstance(msg.get("usage"), dict) else None
        if usage and mid and mid not in st.seen_ids:
            st.seen_ids.add(mid)
            inp = int(usage.get("input_tokens") or 0)
            out = int(usage.get("output_tokens") or 0)
            cr = int(usage.get("cache_read_input_tokens") or 0)
            cw = int(usage.get("cache_creation_input_tokens") or 0)
            day = _local_day(at or int(time.time() * 1000))
            b = st.usage_by_day.setdefault(day, _new_bucket())
            b["calls"] += 1
            b["input"] += inp
            b["output"] += out
            b["cache_read"] += cr
            b["cache_write"] += cw
            for k, v in (("input", inp), ("output", out), ("cache_read", cr), ("cache_write", cw)):
                st.totals[k] += v
        for b in blocks:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "text" and str(b.get("text") or "").strip():
                st.latest_text = _clip(b.get("text"), 320)
                st.last_kind, st.last_at = "text", at
            elif b.get("type") == "thinking":
                st.last_kind, st.last_at = "thinking", at
            elif b.get("type") == "tool_use":
                tool_input = b.get("input") if isinstance(b.get("input"), dict) else {}
                detail = ""
                for key in TOOL_DETAIL_KEYS:
                    value = tool_input.get(key)
                    if isinstance(value, str) and value.strip():
                        detail = _clip(value, 180)
                        break
                st.tools.append({"id": b.get("id"), "name": b.get("name") or "tool",
                                 "detail": detail, "at": at})
                del st.tools[:-6]
                if b.get("id"):
                    st.pending_tool_ids.add(b["id"])
                st.last_kind, st.last_at = "tool_use", at
        if msg.get("stop_reason") in ("end_turn", "stop_sequence", "max_tokens", "refusal") \
                and not st.pending_tool_ids:
            st.last_kind, st.last_at = "end", at

    def _refresh_file(self, path: str, size: int) -> _FileState:
        st = self.files.get(path)
        if st is None or size < st.offset:
            st = _FileState()
            self.files[path] = st
        if size == st.offset:
            return st
        with open(path, "rb") as fh:
            fh.seek(st.offset)
            data = st.partial + fh.read(size - st.offset)
        st.offset = size
        lines = data.split(b"\n")
        st.partial = lines.pop()  # incomplete trailing line, finished next poll
        for line in lines:
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if isinstance(entry, dict):
                self._apply(st, entry)
        return st

    # ---------- public ----------
    def snapshot(self, now: int, today_start: int) -> dict:
        """Return {'stats': bucket for today, 'sessions': [...], 'today_sessions': set}."""
        stats = _new_bucket()
        today_key = _local_day(today_start)
        sessions = []
        today_sessions: set[str] = set()
        patterns = (
            str(self.projects_dir / "*" / "*.jsonl"),
            str(self.projects_dir / "*" / "*" / "subagents" / "*.jsonl"),
        )
        live = set()
        with self.lock:
            for pattern in patterns:
                for path in glob.glob(pattern):
                    try:
                        stat = os.stat(path)
                    except OSError:
                        continue
                    mtime = int(stat.st_mtime * 1000)
                    if mtime < now - SESSION_WINDOW_MS and path not in self.files:
                        continue
                    live.add(path)
                    try:
                        st = self._refresh_file(path, stat.st_size)
                    except OSError:
                        continue
                    day = st.usage_by_day.get(today_key)
                    is_sub = "/subagents/" in path
                    sid = Path(path).stem
                    if day:
                        for k in stats:
                            stats[k] += day[k]
                        today_sessions.add(Path(path).parent.parent.name if is_sub else sid)
                    if is_sub or mtime < now - SESSION_WINDOW_MS:
                        continue
                    sessions.append(self._session_view(sid, st, mtime, now))
            for path in list(self.files):
                if path not in live:
                    del self.files[path]
        return {"stats": stats, "sessions": sessions, "today_sessions": today_sessions}

    def _session_view(self, sid: str, st: _FileState, mtime: int, now: int) -> dict:
        age = now - mtime
        kind = st.last_kind
        if kind == "tool_use" or st.pending_tool_ids:
            working = age < TOOL_RUNNING_GRACE_MS
        elif kind in ("prompt", "tool_result", "thinking", "text"):
            working = age < WAITING_MODEL_GRACE_MS
        else:
            working = False

        activity = None
        if working:
            running = [t for t in st.tools if t["id"] in st.pending_tool_ids]
            if running:
                t = running[-1]
                activity = {"kind": "tool", "label": f"Running {t['name']}", "detail": t["detail"]}
            elif kind == "tool_result":
                last = st.tools[-1] if st.tools else {"detail": ""}
                activity = {"kind": "thinking", "label": "Processing tool result", "detail": last["detail"]}
            elif kind == "thinking":
                activity = {"kind": "thinking", "label": "Thinking", "detail": ""}
            elif kind == "text":
                activity = {"kind": "writing", "label": "Writing response", "detail": st.latest_text}
            else:
                activity = {"kind": "waiting", "label": "Waiting for model", "detail": ""}

        tokens = dict(st.totals)
        tokens["total"] = sum(tokens.values())
        title = st.title.lstrip("\x00") or st.first_prompt or "Claude Code session"
        model = {"id": st.model, "provider": "claude-code",
                 "label": f"claude-code/{st.model}"} if st.model else \
                {"id": "claude", "provider": "claude-code", "label": "claude-code"}
        recent = [
            {"name": t["name"], "detail": t["detail"], "at": t["at"],
             "status": "running" if t["id"] in st.pending_tool_ids else "completed"}
            for t in reversed(st.tools[-3:])
        ]
        return {
            "id": sid,
            "parent_id": None,
            "title": _clip(title, 90),
            "directory": st.cwd,
            "project": Path(st.cwd or "").name or (st.cwd or ""),
            "status": "working" if working else "idle",
            "model": model,
            "agent": "claude-code",
            "avatar": "claude",
            "tokens": tokens,
            "cost": 0.0,
            "updated_at": max(mtime, st.last_at),
            "activity": activity,
            "latest_prompt": st.latest_prompt,
            "latest_text": st.latest_text,
            "recent_tools": recent,
            "turn_tps": None,
        }
