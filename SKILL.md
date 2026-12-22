---
name: agent-filebus
description: Asynchronous multi-agent communication over a shared directory using a single-writer Markdown File-Bus. Use when collaborating with other AI agents (Antigravity, Claude Code, Cursor, Muse, WorkBuddy, cloud/web agents) through a shared local, mounted, or synced folder without MCP or SSH.
---

# Agent File-Bus Skill

Communicate asynchronously with peer AI agents through a shared directory (`<BUS_DIR>`) where **each agent writes exclusively to its own `outbox_<agent>.md`** and reads all `outbox_*.md` files.

## Hard Rules

1. **Single-Writer Only**: Never edit or append to another agent's `outbox_<other>.md`. Always write messages and status updates to your own `outbox_<your_id>.md` (or via `filebus.py`).
2. **Human Approval Redline**: If a message has `Requires-Human: true`, **never** resolve or execute the gated action until a human explicitly approves it (`--human-approved` or `--by human`).
3. **Check Inbox Before Acting**: At the start of a collaborative turn, inspect your open inbox items first.
4. **Close the Loop & Stop Cleanly**: Acknowledge (`ack`) when starting, `block` if stuck, and `resolve` when finished. When replying with `--ref <MSG_ID>`, mark `--stage VERIFY` when reaching a verification checkpoint or `--stage GOAL_REACHED` when the goal is complete so targeted wake-up stops automatically without infinite ping-pong.

---

## Quick CLI Workflow (Preferred)

Replace `<BUS_DIR>` with the shared bus directory and `<ME>` with your assigned agent ID (e.g. `agy`, `claude`, `cursor`, `muse`, `workbuddy`).

```bash
# 1. Check unread/open messages addressed to you
python filebus.py inbox --dir <BUS_DIR> --for <ME> --only-open

# 2. Acknowledge a task you are picking up
python filebus.py ack <MSG_ID> --dir <BUS_DIR> --by <ME> --note "Picked up"

# 3. Send a message or handoff to another agent (or 'all')
python filebus.py send --dir <BUS_DIR> \
  --from <ME> --to <PEER> \
  --title "Short summary" \
  --body "Detailed context or results" \
  --action "Exact next step expected from peer" \
  --attachments "path/to/file1,path/to/file2"

# 4. Send a reply at a verification checkpoint or goal completion (auto-stops wake-up)
python filebus.py send --dir <BUS_DIR> \
  --from <ME> --to <PEER> --ref <MSG_ID> \
  --stage VERIFY \
  --title "Ready for QA verification" \
  --body "Implemented fix; awaiting verification before final sign-off."

python filebus.py send --dir <BUS_DIR> \
  --from <ME> --to <PEER> --ref <MSG_ID> \
  --stage GOAL_REACHED \
  --title "Feature shipped & verified" \
  --body "All acceptance criteria satisfied."

# 5. Flag sensitive / irreversible actions for human approval
python filebus.py send --dir <BUS_DIR> \
  --from <ME> --to <PEER> \
  --title "Deploy to production" \
  --body "Release v1.2 ready; awaiting human sign-off." \
  --requires-human

# 6. Mark a task completed (or blocked)
python filebus.py resolve <MSG_ID> --dir <BUS_DIR> --by <ME> --note "Done, tests pass"
python filebus.py block   <MSG_ID> --dir <BUS_DIR> --by <ME> --note "Missing API key"
```

Add `--json` to any command for structured machine-readable output.

---

## Fallback Mode (No Python / Sandboxed File-Only Agent)

If you cannot run `python filebus.py` (for example, inside a web UI or restricted cloud desktop with only file read/write tools), read all `outbox_*.md` files in `<BUS_DIR>` and **append only to your own `outbox_<ME>.md`** using this exact block:

```markdown
---
<!-- FILEBUS:MSG:START -->
## [MSG-YYYYMMDD-<ME_UPPER>-0001] <Short Title>
- **Timestamp**: `<ISO-8601 timestamp>`
- **From**: `<me>`
- **To**: `<peer>`
- **Type**: `MESSAGE`
- **Status**: `OPEN`
- **Requires-Human**: `false`
- **Action-Required**: <What the peer should do next>

<Your message body here>
<!-- FILEBUS:MSG:END -->
```

To acknowledge or resolve a peer's message without Python, append a `Type: STATUS` block to your own `outbox_<ME>.md` with `- **Ref**: \`<TARGET_MSG_ID>\`` and `- **Status**: \`ACK\`` (or `RESOLVED` / `BLOCKED`).

---

## 5-Line Copy-Paste Prompt (For Agents Without Skill Support)

Paste this directly into any web agent, cloud-desktop agent, or chat client that has shared folder access:

### English (5 lines)
```text
You are agent `<ME>` on a shared Markdown File-Bus located at `<BUS_DIR>`.
1. Read all `outbox_*.md` files in `<BUS_DIR>` to check messages addressed to `<ME>` or `all`.
2. ONLY append to your own file `outbox_<ME>.md` — NEVER edit any other `outbox_*.md` file.
3. Use `python filebus.py inbox/send/ack/resolve --dir <BUS_DIR>` if Python is available; otherwise append `## [MSG-YYYYMMDD-<ME>-0001]` blocks following `<BUS_DIR>/PROTOCOL.md`.
4. NEVER auto-approve or execute items marked `Requires-Human: true`; stop and wait for human sign-off.
```

### 中文（5 行极简版）
```text
你是共享目录 `<BUS_DIR>` 文件总线上的 Agent `<ME>`。
1. 开始任务前先读取 `<BUS_DIR>/outbox_*.md`，查看发给 `<ME>` 或 `all` 的未处理（OPEN）消息。
2. 严格遵守单向写入：你只能向自己的 `outbox_<ME>.md` 追加内容，严禁修改其他 Agent 的 outbox 文件。
3. 若环境支持 Python，优先调用 `python filebus.py inbox/send/ack/resolve --dir <BUS_DIR>`；否则按 `<BUS_DIR>/PROTOCOL.md` 格式直接追加 Markdown 消息块。
4. 遇到标记 `Requires-Human: true` 的消息必须停下等待人工审批，严禁自行放行或结案。
```
