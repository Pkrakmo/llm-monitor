#!/usr/bin/env python3
"""Workstation half of LLM Monitor: pushes status snapshots to hub.py."""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.request

from server import build_status, load_token

HUB = os.environ.get("LLM_MONITOR_HUB", "").rstrip("/")
TOKEN = load_token()
# The hub is on the local network: never go through a configured proxy.
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def push(payload: dict) -> None:
    request = urllib.request.Request(
        HUB + "/api/push",
        data=json.dumps(payload, separators=(",", ":")).encode(),
        headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"},
    )
    with OPENER.open(request, timeout=5) as response:
        response.read()


def main():
    if not HUB or not TOKEN:
        print("error: set LLM_MONITOR_HUB and LLM_MONITOR_TOKEN_FILE (or LLM_MONITOR_TOKEN)", file=sys.stderr)
        return 1
    last_problem = None
    while True:
        try:
            payload = build_status()
        except Exception as exc:  # show read errors on the dashboard
            payload = {"error": str(exc) or type(exc).__name__}
        problem = None
        try:
            push(payload)
        except Exception as exc:  # hub down or network not up yet: keep trying
            problem = f"push failed: {exc}"
        if problem != last_problem:
            print(problem or f"connected to {HUB}", flush=True)
            last_problem = problem
        active = (payload.get("summary") or {}).get("active_sessions")
        time.sleep(5 if problem else 1.5 if active else 3)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        pass
