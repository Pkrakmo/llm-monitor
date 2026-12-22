# LLM Monitor

A small dashboard for watching your AI coding agents from an old phone. It shows
what OpenCode, Claude Code and Codex CLI are doing right now, today's tokens, and
a pet for each model that works, idles, or sleeps when your workstation is off 😴

Plain Python standard library and one HTML file. Nothing to install or build.

| Working | Workstation off |
| --- | --- |
| ![Dashboard with two active sessions](docs/awake.png) | ![Dashboard with the AIs sleeping](docs/asleep.png) |

*Screenshots use made-up data and the built-in emoji pets.*

## Try it

```bash
git clone https://github.com/Pkrakmo/llm-monitor.git
cd llm-monitor
python3 demo.py            # or: python3 demo.py --asleep
```

Open <http://127.0.0.1:8788>. The demo reads none of your data.

## What it reads

All three trackers are optional and read-only. Missing sources are skipped silently.
If a tracker fails, the dashboard shows its error alongside the other trackers’ data.

| Tool | Source |
| --- | --- |
| OpenCode | `~/.local/share/opencode/opencode.db` |
| Claude Code | `~/.claude/projects` |
| Codex CLI | `~/.codex/sessions` (files changed in the last 24 hours) |

Claude Code and Codex count as $0, so the cost shown is OpenCode's only. A Claude
Code or Codex session counts as working while a tool call is pending (up to 20
minutes without output) or a reply is awaited (up to 5 minutes).

## Privacy

**The page has no login.** Anyone who can reach it can see session titles and short
previews of prompts, replies and tool calls. Keep it on your home network or a
private network such as Tailscale, and never forward its port to the internet.

The app makes no external requests. Your home directory is shown as `~`.

## Run on one machine

```bash
python3 server.py
```

Open `http://<LAN-IP>:8787` on a phone on the same Wi-Fi.

## Run on an always-on server

This keeps the page up while your workstation is off:

- `collector.py` on the workstation pushes a status snapshot every 1.5–3 seconds.
  Full transcripts stay on the workstation; the snapshot includes short previews.
- `hub.py` on the server hosts the page and remembers the last snapshot. After 20
  seconds without a push, the AIs are shown sleeping. The hub can't tell a
  powered-off workstation from a stopped collector or a lost network.

**1. Server** (Docker, as a user with ID 1000):

```bash
git clone https://github.com/Pkrakmo/llm-monitor.git
cd llm-monitor/deploy
mkdir -p local/state
(umask 077; python3 -c 'import secrets; print(secrets.token_urlsafe(32))' > local/llm-monitor.token)
docker compose up -d
```

**2. Workstation**, with this repo in `~/llm-monitor`. Copy the token to
`~/.config/llm-monitor.token` (`chmod 600`), then:

```bash
mkdir -p ~/.config/systemd/user
cp deploy/llm-monitor-collector.service ~/.config/systemd/user/
# set LLM_MONITOR_HUB in the copied file to your server's address, then:
systemctl --user daemon-reload
systemctl --user enable --now llm-monitor-collector
```

The token only protects pushing; it isn't needed to view the page. `deploy/local/`
is ignored by git, so keep your own token and settings there.

## Settings

| Variable | Used by | Default |
| --- | --- | --- |
| `LLM_MONITOR_BIND` | server, hub | `auto` (the LAN address) |
| `LLM_MONITOR_PORT` | server, hub, demo | `8787` (demo: `8788`) |
| `LLM_MONITOR_HUB` | collector | none; the hub's URL |
| `LLM_MONITOR_TOKEN_FILE` or `LLM_MONITOR_TOKEN` | hub, collector | none; required |
| `LLM_MONITOR_ASLEEP_AFTER` | hub | `20` seconds |
| `LLM_MONITOR_STATE` | hub | `~/.local/state/llm-monitor/last.json` |
| `LLM_MONITOR_DISABLE` | server, collector | none (comma-separated `opencode`, `claude`, `codex`, e.g. `LLM_MONITOR_DISABLE=opencode,codex`) |
| `OPENCODE_DB` | server, collector | see [What it reads](#what-it-reads) |
| `CLAUDE_PROJECTS_DIR` | server, collector | `~/.claude/projects` |
| `CODEX_SESSIONS_DIR` | server, collector | `~/.codex/sessions` |

The two clocks (Oslo and New York) are set near the top of the script in `index.html`.

## Keeping the phone awake

Use a long screen timeout, or Android's **Stay awake** developer option while
charging. The **Full** button also asks the browser to keep the screen on, which
browsers only allow over HTTPS.

## Pets and license

The code is [MIT licensed](LICENSE). The animated pets belong to their creators on
Petdex and aren't included; [pets/CREDITS.md](pets/CREDITS.md) explains how to add them.

Not affiliated with OpenCode, Anthropic, OpenAI or DeepSeek.
