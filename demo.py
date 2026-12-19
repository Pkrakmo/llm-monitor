#!/usr/bin/env python3
"""Serve the dashboard with made-up data: python3 demo.py [--asleep]"""

from __future__ import annotations

import os
import sys
from http.server import ThreadingHTTPServer

from hub import HubHandler, put_to_sleep
from server import now_ms

PORT = int(os.environ.get("LLM_MONITOR_PORT", "8788"))
MINUTE = 60_000


def session(sid, family, model, title, project, age_ms, prompt, text, tools, tokens, activity=None):
    return {
        "id": sid, "parent_id": None, "title": title, "project": project,
        "directory": f"~/code/{project}", "status": "working" if activity else "idle",
        "model": {"label": model}, "agent": "demo", "avatar": family,
        "tokens": dict(zip(("input", "output", "reasoning", "cache_read"), tokens)),
        "cost": 0.0, "updated_at": now_ms() - age_ms, "activity": activity,
        "latest_prompt": prompt, "latest_text": text, "turn_tps": None,
        "recent_tools": [{"name": n, "detail": d, "status": s} for n, d, s in tools],
    }


def demo_status() -> dict:
    sessions = [
        session("1", "claude", "claude-code/demo", "Add dark mode to the recipe app", "recipe-app", 2_000,
                "Add a dark mode toggle and remember the choice",
                "The toggle works. Running the tests before I tidy up the styles.",
                [("Bash", "npm test", "running"), ("Edit", "src/theme.css", "completed")],
                (8_200, 14_600, 0, 412_000),
                {"kind": "tool", "label": "Running Bash", "detail": "npm test"}),
        session("2", "deepseek", "opencode/demo", "Speed up the weather import", "weather-station", 4_000,
                "Why does the nightly import take ten minutes?", "",
                [("read", "importer/load.py", "completed")], (96_400, 9_300, 21_000, 1_240_000),
                {"kind": "thinking", "label": "Thinking", "detail": ""}),
        session("3", "codex", "codex/demo", "Fix flaky login test", "todo-api", 18 * MINUTE,
                "The login test fails about one time in ten",
                "Fixed: the test now waits for the session to be saved. 50 runs, no failures.",
                [("shell", "pytest -k login --count 50", "completed")], (41_000, 6_100, 3_900, 305_000)),
        session("4", "claude", "claude-code/demo", "Write the release notes", "recipe-app", 95 * MINUTE,
                "Summarise the changes since 1.4", "Release notes are in CHANGELOG.md.",
                [("Write", "CHANGELOG.md", "completed")], (3_100, 2_400, 0, 88_000)),
    ]
    models = [
        {"id": "deepseek", "name": "DeepSeek", "tokens": 8_420_000, "calls": 64, "active_sessions": 1},
        {"id": "claude", "name": "Claude", "tokens": 12_750_000, "calls": 118, "active_sessions": 1},
        {"id": "codex", "name": "Codex", "tokens": 5_310_000, "calls": 47, "active_sessions": 0},
    ]
    return {
        "generated_at": now_ms(),
        "summary": {
            "active_sessions": 2, "sessions_today": 9, "cost_today": 0.42, "models": models,
            "tokens_today": sum(m["tokens"] for m in models),
        },
        "sessions": sessions,
    }


class DemoStore:
    asleep = False

    def view(self) -> dict:
        status = demo_status()
        if self.asleep:
            return dict(put_to_sleep(status), asleep=True, last_seen=now_ms() - 42 * MINUTE)
        return dict(status, asleep=False, last_seen=now_ms())


class DemoHandler(HubHandler):
    store = DemoStore()

    def do_POST(self):
        self._json(404, {"error": "not found"})


if __name__ == "__main__":
    DemoStore.asleep = "--asleep" in sys.argv[1:]
    print(f"Demo on http://127.0.0.1:{PORT} (made-up data)", flush=True)
    try:
        ThreadingHTTPServer(("127.0.0.1", PORT), DemoHandler).serve_forever()
    except KeyboardInterrupt:
        pass
