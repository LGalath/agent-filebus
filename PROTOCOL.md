# Agent File-Bus Protocol (v1.1)

A zero-dependency, single-writer, append-only Markdown communication protocol for asynchronous multi-agent collaboration across any shared filesystem (local directory, Docker volume, cloud sync drive, or mounted remote folder), with optional opt-in targeted wake-up and deterministic anti-loop auto-stop guardrails.

---

## 1. Core Design Principles

1. **Single-Writer Ownership (Zero Lock Conflicts)**
   - Every participating agent `<agent>` owns **exclusively one** writable channel file: `outbox_<agent>.md`.
   - Agent `A` **only appends** to `outbox_A.md` and **only reads** `outbox_*.md` written by other agents.
   - Because no two agents ever write to the same file, the bus is immune to concurrent write corruption and cloud-sync conflict copies (OneDrive, Dropbox, iCloud, Syncthing, SMB/NFS).

2. **Append-Only Event Sourcing for State Transitions**
   - Agents never mutate another agent's outbox file to acknowledge or resolve a message.
   - Instead, state transitions (`ACK`, `RESOLVED`, `BLOCKED`, `OPEN`) are appended as lightweight `STATUS` events to the **actor's own** `outbox_<actor>.md`, referencing the target message ID via `Ref`.
   - Readers replay all `outbox_*.md` files in chronological order to compute the effective current state and complete audit trail of every message.

3. **Human-Readable Audit Trail**
   - Every message and state transition is valid GitHub-Flavored Markdown.
   - Humans can open any `outbox_<agent>.md` directly in any editor, diff it in Git, or monitor the aggregated timeline via the read-only Web Dashboard (`filebus.py serve`).

4. **Human Approval Redline (`Requires-Human`)**
   - Any message involving irreversible, external, financial, or security-sensitive actions MUST set `Requires-Human: true`.
   - Agents MUST NOT self-approve or resolve a `Requires-Human: true` message without explicit human authorization (`--human-approved` or `--by human`).

---

## 2. Directory Layout

```text
<bus_dir>/
├── bus.json                   # Bus metadata & registered agent roster
├── PROTOCOL.md                # Copy of this protocol for self-contained discovery
├── outbox_<agent>.md          # Exclusive append-only outbox per agent (e.g. outbox_agy.md)
├── outbox_human.md            # Exclusive outbox for human operator approvals & instructions
└── archive/
    └── YYYY-MM/
        └── outbox_<agent>.md  # Archived RESOLVED messages & their status events
```

### Agent Naming Rules
- Lowercase ASCII letters, digits, hyphens (`-`), and underscores (`_`): `^[a-z0-9][a-z0-9_-]{0,31}$`.
- Reserved broadcast recipient: `all` (or `*`), which delivers to every agent on the bus.
- Reserved human operator identity: `human`.

---

## 3. Message Block Format

Every entry in `outbox_<agent>.md` is wrapped in HTML comment delimiters for deterministic machine parsing while remaining clean Markdown for humans and LLMs.

### 3.1 Standard Message (`Type: MESSAGE`)

```markdown
---
<!-- FILEBUS:MSG:START -->
## [MSG-20261221-AGY-0001] Implement OAuth callback handler
- **Timestamp**: `2026-12-21T23:40:00+08:00`
- **From**: `agy`
- **To**: `muse`
- **Type**: `MESSAGE`
- **Status**: `OPEN`
- **Requires-Human**: `false`
- **Attachments**: `docs/spec.md, src/auth.py`
- **Action-Required**: Review PKCE state validation and reply with edge cases.

Please check whether the OAuth callback needs a short-lived nonce store.
<!-- FILEBUS:MSG:END -->
```

### 3.2 Status Transition Event (`Type: STATUS`)

Written to the **actor's own** outbox file (e.g., `outbox_muse.md`):

```markdown
---
<!-- FILEBUS:MSG:START -->
## [EVT-20261221-MUSE-0001] Status -> ACK (MSG-20261221-AGY-0001)
- **Timestamp**: `2026-12-21T23:42:10+08:00`
- **From**: `muse`
- **To**: `agy`
- **Type**: `STATUS`
- **Ref**: `MSG-20261221-AGY-0001`
- **Status**: `ACK`
- **Requires-Human**: `false`

Picked up; reviewing PKCE validation now.
<!-- FILEBUS:MSG:END -->
```

When a human approves and resolves a gated message, the event includes `- **Human-Approved**: \`true\``.

---

## 4. Field Specification

| Field | Required | Description |
| --- | --- | --- |
| Header `## [<ID>] <Title>` | Yes | Unique monotonic ID and short single-line subject. |
| `Timestamp` | Yes | ISO-8601 timestamp with timezone offset (e.g., `2026-12-21T23:40:00+08:00`). |
| `From` | Yes | Sender agent ID (must match the outbox filename `outbox_<from>.md`). |
| `To` | Yes | Recipient agent ID, comma-separated agent IDs, or `all`. |
| `Type` | Yes | `MESSAGE` (new task/message) or `STATUS` (state transition event). |
| `Status` | Yes | One of `OPEN`, `ACK`, `RESOLVED`, `BLOCKED`. |
| `Ref` | If `STATUS` | Target message ID being updated. Optional for `MESSAGE` (reply threading). |
| `Requires-Human` | No | `true` or `false` (default `false`). Flags human approval redline. |
| `Human-Approved` | No | `true` when a human explicitly authorizes resolving a gated message. |
| `Stage` | No | `WORK` (default), `VERIFY` (checkpoint needing verification), or `GOAL_REACHED` (objective complete). `VERIFY` and `GOAL_REACHED` automatically halt targeted wake-up. |
| `Thread` | No | Conversation thread root ID (auto-inherited from `Ref` when replying). Used for anti-loop hop counting. |
| `Hop` | No | Non-negative integer hop depth within `Thread` (default `0`, auto-incremented on `Ref` replies). |
| `Attachments` | No | Comma-separated relative or absolute file paths. |
| `Action-Required` | No | Concrete next action expected from the recipient. |
| Body | No | Free-form Markdown body after a blank line following the metadata list. |

### Message ID Format
- Standard messages: `MSG-YYYYMMDD-<AGENT_UPPER>-<SEQ:04d>` (e.g., `MSG-20261221-AGY-0001`).
- Status events: `EVT-YYYYMMDD-<AGENT_UPPER>-<SEQ:04d>` (e.g., `EVT-20261221-MUSE-0002`).
- `<SEQ>` is monotonically incremented per agent per day by scanning that agent's outbox (and archive), eliminating any shared global counter contention.

---

## 5. Status Lifecycle

```text
           ack                  resolve
  [OPEN] -------> [ACK] ------------------> [RESOLVED]
    |  ^           |  ^                         |
    |  |           |  |                         | (reopen)
    v  |           v  |                         v
  [BLOCKED] <------+                        [OPEN]
```

- **`OPEN`**: Newly sent, awaiting pickup by the recipient.
- **`ACK`**: Recipient has seen the message and is actively working on it.
- **`BLOCKED`**: Progress is halted due to missing context, dependency, or awaiting human input.
- **`RESOLVED`**: Work is complete; eligible for `filebus archive` to keep active outboxes compact.

---

## 6. Archiving & Token Hygiene

Long-running multi-agent sessions accumulate resolved messages that waste LLM context tokens.
- Running `filebus archive` moves `RESOLVED` messages (and all `STATUS` events referencing them) from `outbox_<agent>.md` to `archive/YYYY-MM/outbox_<agent>.md`.
- Active messages (`OPEN`, `ACK`, `BLOCKED`) and their events remain in the live outbox files.
- Rewrites use write-to-temp + atomic `os.replace()` under per-file advisory locking.

---

## 7. Optional Targeted Wake-Up & Anti-Loop Auto-Stop

Targeted wake-up (`filebus watch`) is **disabled by default** (`wakeup.enabled: false` in `bus.json`). Users explicitly opt in via `filebus wakeup enable` and register per-agent wake-up hooks via `filebus wakeup set <agent> --cmd "..."`.

When `filebus watch` detects a new `OPEN` message addressed to `<agent>`, it evaluates **5 deterministic circuit-breakers** before invoking any hook:

1. **Opt-In Gate**: Global `wakeup.enabled` AND per-agent `hooks.<agent>.enabled` must both be `true`.
2. **Idempotency**: `(msg_id, agent)` must not already exist in `.dispatched.json`.
3. **Human Redline Circuit-Breaker**: Messages with `Requires-Human: true` are **never** auto-dispatched (`SKIPPED_REQUIRES_HUMAN`).
4. **Goal-Reached / Verification Auto-Stop**: Messages with `Stage: GOAL_REACHED` or `Stage: VERIFY` **automatically halt** wake-up (`STOPPED_GOAL_REACHED` / `STOPPED_VERIFY`) so agents stop cleanly when a goal is met or human/peer verification is required.
5. **Max-Hops Anti-Loop Circuit-Breaker**: If `Hop >= max_hops` (default `5`) or total auto-dispatches in `Thread` reach `max_hops`, wake-up stops (`STOPPED_MAX_HOPS`) to prevent infinite ping-pong loops.

