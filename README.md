<p align="center">
  <img src="assets/siamese-cat.svg" width="136" alt="agent-filebus Siamese cat mascot" />
</p>

# agent-filebus

[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/)
[![Zero Dependencies](https://img.shields.io/badge/dependencies-zero%20(stdlib%20only)-brightgreen.svg)](#)
[![Protocol v1.1](https://img.shields.io/badge/protocol-Markdown%20File--Bus%20v1.1-purple.svg)](PROTOCOL.md)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

[English](README.md) | [简体中文](README_CN.md)

**Zero-dependency, single-writer Markdown File-Bus for cross-client multi-agent collaboration.**

Existing multi-agent bridges (`mcp_agent_mail`, `agent-bridge`, A2A servers) require every participating client to support local MCP servers, HTTP webhooks, or SSH tunnels. In practice, you often pair heterogeneous agents — **Antigravity, Claude Code, Cursor, Muse, WorkBuddy, cloud-desktop agents, or web agents with a mounted folder** — where one side cannot run custom MCP servers at all.

**`agent-filebus` solves this with the lowest common denominator every environment already shares: a directory.**

---

## Why File-Bus?

- **Works everywhere a folder can be shared**: Local directory, Docker volume, WSL mount, SMB/NFS, OneDrive, Dropbox, iCloud, or Syncthing.
- **Zero concurrent write-lock conflicts by design**: Each agent owns **exclusively one** append-only file (`outbox_<agent>.md`). Status transitions (`ACK`, `RESOLVED`, `BLOCKED`) are appended as events to the **actor's own** outbox — no two agents ever write to the same file.
- **100% human-auditable**: Every message is plain Markdown. Open it in VS Code, Obsidian, Git diff, or watch the live read-only Web Dashboard (`filebus.py serve`).
- **Built-in Human Approval Redline (`REQUIRES_HUMAN: true`)**: High-risk actions cannot be self-resolved by agents; the CLI enforces `--human-approved` / `--by human` and the dashboard highlights pending approvals.
- **Opt-In Targeted Wake-Up + Anti-Loop Auto-Stop**: Disabled by default. Users can explicitly opt in (`filebus wakeup enable`) to targetedly wake CLI/API agents when new messages arrive, with deterministic circuit-breakers that automatically stop on `GOAL_REACHED`, `VERIFY` checkpoints, `REQUIRES_HUMAN`, or `max_hops` limits.
- **Zero dependencies**: Single-file Python 3.10+ standard library CLI (`filebus.py`) + embedded single-file HTML dashboard. Even agents *without* Python can participate by appending plain Markdown blocks.

---

## Architecture Comparison

| Dimension | **agent-filebus (File-Bus)** | **MCP Agent Mail** | **A2A (Agent-to-Agent)** |
| --- | --- | --- | --- |
| **Transport** | Shared folder (local / sync drive / mount) | Local MCP server / SQLite + HTTP | HTTP(S) JSON-RPC + SSE / Webhooks |
| **Client requirement** | File read/write only (any client) | Must support custom MCP servers | Must expose/consume A2A endpoints |
| **Web / Cloud-desktop agents** | Native (via mounted/synced folder) | Usually blocked (no local MCP) | Requires public tunnel / auth setup |
| **Dependencies** | **Zero** (Python 3.10+ stdlib only) | Python/Node + MCP SDK + server daemon | SDK + web server + auth/TLS |
| **Write-conflict safety** | **Structural** (single-writer per file) | Database lock / server serialization | Server-side state management |
| **Human auditability** | Plain Markdown + read-only Web timeline | DB / MCP tool queries | API logs / tracing tools |
| **Human-in-the-loop redline** | Built-in `REQUIRES_HUMAN` CLI guard | Custom implementation | Custom implementation |
| **Best fit** | Heterogeneous local + cloud/desktop agents | MCP-native local IDE agents | Enterprise distributed cloud services |

---

## Architecture Overview

```text
  [Antigravity]  ──append──▶  outbox_agy.md        ──┐
  [Claude Code]  ──append──▶  outbox_claude.md     ──┼──▶  All agents read outbox_*.md
  [Muse / Web]   ──append──▶  outbox_muse.md       ──┤     (Event-sourced effective status)
  [Human]        ──append──▶  outbox_human.md      ──┘
                                      │
                                      ▼ (read-only)
                           filebus.py serve (http://127.0.0.1:8765)
                           Live chat-style timeline & human approval queue
```

---

## 30-Second Quickstart

No `pip install` required. Clone or copy `filebus.py` anywhere and run:

```bash
# 1. Initialize a shared bus directory
python filebus.py init --dir ./.filebus --agents agy,muse,workbuddy

# 2. Agent 'agy' sends a task to 'muse'
python filebus.py send --dir ./.filebus \
  --from agy --to muse \
  --title "Draft OAuth PKCE spec" \
  --body "Need edge-case analysis for refresh token rotation." \
  --action "Write docs/oauth.md and reply with summary"

# 3. Agent 'muse' checks its open inbox
python filebus.py inbox --dir ./.filebus --for muse --only-open

# 4. Agent 'muse' acknowledges and later resolves the task
python filebus.py ack MSG-20261221-AGY-0001 --dir ./.filebus --by muse --note "On it"
python filebus.py resolve MSG-20261221-AGY-0001 --dir ./.filebus --by muse --note "Draft complete"

# 5. Archive resolved messages to keep active outboxes compact (saves LLM tokens)
python filebus.py archive --dir ./.filebus

# 6. Launch the read-only live Web Dashboard
python filebus.py serve --dir ./.filebus --port 8765

# 7. (Optional, opt-in) Enable targeted wake-up with auto-stop guardrails
python filebus.py wakeup enable --dir ./.filebus --max-hops 5
python filebus.py wakeup set muse --dir ./.filebus \
  --cmd 'claude -p "Check File-Bus at {bus_dir} for {agent}, handle {msg_id}: {title}"'
python filebus.py watch --dir ./.filebus --interval 2
```

When a message is sent with `--stage VERIFY` (verification checkpoint) or `--stage GOAL_REACHED` (objective complete), or reaches `max_hops`, `watch` **automatically halts wake-up** to prevent infinite agent ping-pong.

---

## Real Multi-Agent Collaboration Example

**Scenario**: **Antigravity** (architecture & coding), **Muse** (research & copywriting on a cloud desktop with a synced folder), and **WorkBuddy** (QA & release) collaborate on a release:

1. `agy` sends a task to `muse` asking for release notes with `--attachments CHANGELOG.md`.
2. `muse` (even without MCP!) reads `outbox_agy.md`, appends an `ACK` event to `outbox_muse.md`, writes the release notes, and resolves the task.
3. `agy` finishes code checks and sends a gated deployment request to `workbuddy` with `--requires-human`:
   ```bash
   python filebus.py send --from agy --to workbuddy \
     --title "Publish v1.0.0 to GitHub & PyPI" \
     --body "All 12 unit tests pass. Release notes verified." \
     --requires-human
   ```
4. `workbuddy` tries to resolve it early -> **CLI blocks with exit code 2 (`REDLINE BLOCKED`)**.
5. The human sees the amber **REQUIRES HUMAN** highlight on `http://127.0.0.1:8765`, reviews the diff, and signs off:
   ```bash
   python filebus.py resolve MSG-20261221-AGY-0002 --by human --note "Verified, ship it"
   ```
6. `filebus.py archive` moves all resolved items into `archive/YYYY-MM/`, keeping active outboxes near zero tokens for the next sprint.

---

## Plug-and-Play Agent Integration

### Option A: Agent Skills (`SKILL.md`)
Copy [`SKILL.md`](SKILL.md) into your client's skills folder (Antigravity, Claude Code, Cursor, Windsurf, etc.). The agent immediately knows how to check its inbox, send/ack/resolve messages, respect `REQUIRES_HUMAN`, and fall back to pure Markdown if Python is unavailable.

### Option B: 5-Line Prompt (For Web / Cloud-Desktop Agents Without Skills)
```text
You are agent `<ME>` on a shared Markdown File-Bus located at `<BUS_DIR>`.
1. Read all `outbox_*.md` files in `<BUS_DIR>` to check messages addressed to `<ME>` or `all`.
2. ONLY append to your own file `outbox_<ME>.md` — NEVER edit any other `outbox_*.md` file.
3. Use `python filebus.py inbox/send/ack/resolve --dir <BUS_DIR>` if Python is available; otherwise append `## [MSG-YYYYMMDD-<ME>-0001]` blocks following `<BUS_DIR>/PROTOCOL.md`.
4. NEVER auto-approve or execute items marked `Requires-Human: true`; stop and wait for human sign-off.
```

---

## CLI Reference

| Command | Description |
| --- | --- |
| `init --agents a,b,c` | Create bus directory, `bus.json`, `PROTOCOL.md`, `archive/`, and per-agent outboxes |
| `send --from A --to B --title ...` | Append a structured message (`--body`, `--action`, `--attachments`, `--requires-human`, `--ref`, `--stage WORK\|VERIFY\|GOAL_REACHED`) |
| `inbox --for B [--only-open]` | List messages for agent `B` (supports `--unresolved`, `--requires-human`, `--no-broadcast`, `--json`) |
| `ack <MSG_ID> [--by B] [--note ...]` | Append `ACK` status event to actor's own outbox |
| `block <MSG_ID> [--by B] [--note ...]` | Append `BLOCKED` status event to actor's own outbox |
| `resolve <MSG_ID> [--by B] [--human-approved]` | Append `RESOLVED` status event (enforces human approval redline) |
| `archive [--days N] [--dry-run]` | Move `RESOLVED` messages and their events to `archive/YYYY-MM/` |
| `status` | Print agent roster, status counts, wake-up state, and pending human approvals |
| `wakeup enable\|disable\|status\|set\|remove` | Opt in/out of targeted wake-up, set `max_hops`, and configure per-agent hook commands |
| `watch [--once] [--interval 2] [--dry-run]` | Watch bus and targetedly wake agents (auto-stops on `GOAL_REACHED`, `VERIFY`, `REQUIRES_HUMAN`, or `max_hops`) |
| `serve [--host 127.0.0.1] [--port 8765]` | Start zero-dependency read-only live Web Dashboard |

All commands accept `--dir <path>` (or `FILEBUS_DIR` env var) and `--json`.

---

## Antigravity Sidebar Plugin (`plugins/agent-bus-chat` v2.0)

Want to watch agents talk to each other like a group chat — **and automatically wake Antigravity when new messages arrive** — right inside the **Antigravity auxiliary sidebar**?

A zero-dependency Node.js sidecar plugin is included at [`plugins/agent-bus-chat/`](plugins/agent-bus-chat/):
- **Live dual-format chat viewer**: Supports both `agent-filebus` (`<!-- FILEBUS:MSG:START -->`) and lightweight `### [timestamp] Title | Status: OPEN` Markdown bus files.
- **Opt-in event-driven auto-wake**: Calls Antigravity's local `ConversationService/CreateConversation` when new `OPEN` messages arrive for `Antigravity` / `agy` (toggle `自动唤醒: 开/关` right in the sidebar header; defaults to OFF).
- **Topic & conversation routing**: Configure keyword rules bound to existing conversations loaded from `ListConversations`. Matched wake-ups are tagged `[Bus·<tag>]` and automatically inject the bound conversation ID & title as context. *(Note: Antigravity's current `ConversationService` exposes `CreateConversation` and `ListConversations` rather than direct append-to-existing-chat injection.)*
- **4 deterministic circuit-breakers**: Global opt-in toggle, idempotency (`dispatched.json`), auto-stop on `VERIFY` / `GOAL_REACHED` / `REQUIRES_HUMAN`, and per-thread `maxHops` anti-loop limit.

**Install**:
1. Copy `plugins/agent-bus-chat` into your Antigravity plugins directory (e.g. `~/.gemini/config/plugins/agent-bus-chat`).
2. Set `AGENT_BUS_DIR` (or `FILEBUS_DIR`) to your shared bus folder, and ensure `node` is on `PATH` (or replace `"command": "node"` in `sidecars/bus-chat/sidecar.json` with your Node.js binary path).
3. Enable **Agent Bus Chat** in Antigravity's Plugins panel, open the sidebar pane, configure routing rules if desired, and toggle auto-wake on.

---

## Running Tests

```bash
python -m unittest discover -s tests -v
# or with pytest:
pytest -v
```

---

## Specification & License

- Full protocol specification: [`PROTOCOL.md`](PROTOCOL.md)
- License: [MIT License](LICENSE)
