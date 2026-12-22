#!/usr/bin/env python3
"""
agent-filebus: Zero-dependency, single-writer Markdown File-Bus for multi-agent communication.

Requires Python 3.10+ (standard library only, no third-party packages).
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import datetime as dt
import html
import http.server
import json
import os
import re
import shlex
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Iterator

__version__ = "0.2.0"
PROTOCOL_VERSION = "1.1"

VALID_STATUSES = ("OPEN", "ACK", "RESOLVED", "BLOCKED")
VALID_STAGES = ("WORK", "VERIFY", "GOAL_REACHED")
DEFAULT_STOP_STAGES = ("GOAL_REACHED", "VERIFY")
DEFAULT_MAX_HOPS = 5
DEFAULT_COOLDOWN_SECONDS = 3.0
AGENT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
MSG_START_MARKER = "<!-- FILEBUS:MSG:START -->"
MSG_END_MARKER = "<!-- FILEBUS:MSG:END -->"
HEADER_RE = re.compile(r"^##\s+\[([A-Za-z0-9_-]+)\]\s*(.*)$")
META_RE = re.compile(r"^-\s+\*\*([A-Za-z-]+)\*\*:\s*(.*)$")
SEQ_RE = re.compile(r"^(?:MSG|EVT)-(\d{8})-([A-Z0-9_-]+)-(\d+)$")


class FileBusError(Exception):
    """Base error for filebus operations."""


class HumanApprovalRequiredError(FileBusError):
    """Raised when attempting to resolve a human-gated message without approval."""


@dataclasses.dataclass
class RawRecord:
    """A single parsed Markdown block from an outbox file."""

    msg_id: str
    title: str
    timestamp: str
    sender: str
    recipient: str
    record_type: str  # MESSAGE or STATUS
    status: str
    requires_human: bool = False
    human_approved: bool = False
    stage: str = "WORK"
    thread: str = ""
    hop: int = 0
    ref: str = ""
    attachments: list[str] = dataclasses.field(default_factory=list)
    action_required: str = ""
    body: str = ""
    source_file: str = ""
    raw_block: str = ""


@dataclasses.dataclass
class MessageView:
    """Reconstructed message with effective status and full event history."""

    msg_id: str
    title: str
    timestamp: str
    sender: str
    recipient: str
    initial_status: str
    status: str
    requires_human: bool
    human_approved: bool
    stage: str
    thread: str
    hop: int
    ref: str
    attachments: list[str]
    action_required: str
    body: str
    source_file: str
    updated_at: str
    history: list[dict[str, Any]] = dataclasses.field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


def now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="milliseconds")


def parse_iso(ts: str) -> dt.datetime:
    try:
        parsed = dt.datetime.fromisoformat(ts)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed
    except ValueError:
        return dt.datetime.min.replace(tzinfo=dt.timezone.utc)


def validate_agent_name(name: str, *, allow_broadcast: bool = False) -> str:
    cleaned = name.strip().lower()
    if allow_broadcast and cleaned in ("all", "*"):
        return "all"
    if not AGENT_NAME_RE.match(cleaned):
        raise FileBusError(
            f"Invalid agent name '{name}'. Use lowercase letters, digits, '-' or '_' (1-32 chars)."
        )
    return cleaned


def validate_recipients(raw: str) -> str:
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    if not parts:
        raise FileBusError("Recipient (--to) cannot be empty.")
    validated = [validate_agent_name(p, allow_broadcast=True) for p in parts]
    if "all" in validated:
        return "all"
    return ",".join(dict.fromkeys(validated))


def recipient_matches(recipient_field: str, agent: str) -> bool:
    target = agent.strip().lower()
    recipients = [r.strip().lower() for r in recipient_field.split(",") if r.strip()]
    return "all" in recipients or "*" in recipients or target in recipients


_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[str, threading.Lock] = {}


def _get_thread_lock(lock_path: Path) -> threading.Lock:
    key = str(lock_path.resolve())
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _THREAD_LOCKS[key] = lock
        return lock


@contextlib.contextmanager
def file_lock(lock_path: Path, timeout: float = 15.0) -> Iterator[None]:
    """Cross-platform advisory file lock for intra-agent concurrent writes."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    tlock = _get_thread_lock(lock_path)
    with tlock:
        with open(lock_path, "a+b") as lock_file:
            if os.name == "nt":
                import msvcrt

                lock_file.seek(0)
                if os.path.getsize(lock_path) == 0:
                    lock_file.write(b"0")
                    lock_file.flush()
                deadline = time.monotonic() + timeout
                while True:
                    try:
                        lock_file.seek(0)
                        msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise FileBusError(f"Timed out waiting for file lock: {lock_path}")
                        time.sleep(0.005)
                try:
                    yield
                finally:
                    lock_file.seek(0)
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def outbox_path(bus_dir: Path, agent: str) -> Path:
    return bus_dir / f"outbox_{agent}.md"


def outbox_header(agent: str) -> str:
    return (
        f"# File-Bus Outbox: `{agent}`\n\n"
        f"> **Single-Writer Rule**: Only agent `{agent}` appends to this file. "
        f"Other agents read it and write replies or status events to their own `outbox_<agent>.md`.\n"
    )


def strip_backticks(value: str) -> str:
    val = value.strip()
    if len(val) >= 2 and val.startswith("`") and val.endswith("`"):
        return val[1:-1].strip()
    return val


def format_record_block(record: RawRecord) -> str:
    lines = [
        "",
        "---",
        MSG_START_MARKER,
        f"## [{record.msg_id}] {record.title.strip()}",
        f"- **Timestamp**: `{record.timestamp}`",
        f"- **From**: `{record.sender}`",
        f"- **To**: `{record.recipient}`",
        f"- **Type**: `{record.record_type}`",
    ]
    if record.ref:
        lines.append(f"- **Ref**: `{record.ref}`")
    lines.append(f"- **Status**: `{record.status}`")
    lines.append(f"- **Requires-Human**: `{'true' if record.requires_human else 'false'}`")
    if record.human_approved:
        lines.append("- **Human-Approved**: `true`")
    if record.record_type == "MESSAGE":
        lines.append(f"- **Stage**: `{record.stage or 'WORK'}`")
        if record.thread:
            lines.append(f"- **Thread**: `{record.thread}`")
        lines.append(f"- **Hop**: `{record.hop}`")
    if record.attachments:
        lines.append(f"- **Attachments**: `{', '.join(record.attachments)}`")
    if record.action_required:
        lines.append(f"- **Action-Required**: {record.action_required.strip()}")
    if record.body.strip():
        lines.append("")
        lines.append(record.body.strip())
    lines.append(MSG_END_MARKER)
    lines.append("")
    return "\n".join(lines)


def parse_single_block(block_text: str, source_file: str = "") -> RawRecord | None:
    lines = [line.rstrip("\r") for line in block_text.strip().splitlines()]
    if not lines:
        return None

    header_idx = -1
    msg_id = ""
    title = ""
    for idx, line in enumerate(lines):
        m = HEADER_RE.match(line.strip())
        if m:
            header_idx = idx
            msg_id = m.group(1).strip()
            title = m.group(2).strip()
            break
    if header_idx < 0:
        return None

    meta: dict[str, str] = {}
    body_start = len(lines)
    for idx in range(header_idx + 1, len(lines)):
        line = lines[idx]
        m = META_RE.match(line.strip())
        if m:
            meta[m.group(1).strip().lower()] = strip_backticks(m.group(2))
        elif line.strip() == "":
            body_start = idx + 1
            break
        else:
            body_start = idx
            break

    body = "\n".join(lines[body_start:]).strip()
    attachments_raw = meta.get("attachments", "")
    attachments = [a.strip() for a in attachments_raw.split(",") if a.strip()]

    status = meta.get("status", "OPEN").upper()
    if status not in VALID_STATUSES:
        status = "OPEN"

    record_type = meta.get("type", "MESSAGE").upper()
    if record_type not in ("MESSAGE", "STATUS"):
        record_type = "MESSAGE"

    stage = meta.get("stage", "WORK").upper()
    if stage not in VALID_STAGES:
        stage = "WORK"

    try:
        hop = max(0, int(meta.get("hop", "0")))
    except ValueError:
        hop = 0

    return RawRecord(
        msg_id=msg_id,
        title=title,
        timestamp=meta.get("timestamp", ""),
        sender=meta.get("from", "").lower(),
        recipient=meta.get("to", "").lower(),
        record_type=record_type,
        status=status,
        requires_human=meta.get("requires-human", "false").lower() == "true",
        human_approved=meta.get("human-approved", "false").lower() == "true",
        stage=stage,
        thread=meta.get("thread", "") or msg_id,
        hop=hop,
        ref=meta.get("ref", ""),
        attachments=attachments,
        action_required=meta.get("action-required", ""),
        body=body,
        source_file=source_file,
        raw_block=block_text,
    )


def parse_outbox_file(path: Path) -> list[RawRecord]:
    if not path.exists():
        return []
    text = path.read_text(encoding="utf-8")
    records: list[RawRecord] = []

    if MSG_START_MARKER in text:
        pattern = re.compile(
            re.escape(MSG_START_MARKER) + r"(.*?)" + re.escape(MSG_END_MARKER),
            re.DOTALL,
        )
        for match in pattern.finditer(text):
            rec = parse_single_block(match.group(1), source_file=path.name)
            if rec is not None:
                records.append(rec)
    else:
        # Fallback for hand-written Markdown blocks without HTML markers
        chunks = re.split(r"(?m)^(?=##\s+\[[A-Za-z0-9_-]+\])", text)
        for chunk in chunks:
            if chunk.strip().startswith("## ["):
                rec = parse_single_block(chunk, source_file=path.name)
                if rec is not None:
                    records.append(rec)
    return records


def next_sequence_id(bus_dir: Path, agent: str, prefix: str = "MSG") -> str:
    """Compute next monotonic per-agent daily ID without a shared global counter."""
    today = dt.datetime.now().astimezone().strftime("%Y%m%d")
    agent_upper = agent.upper()
    max_seq = 0

    candidates = [outbox_path(bus_dir, agent)]
    archive_root = bus_dir / "archive"
    if archive_root.exists():
        candidates.extend(archive_root.glob(f"*/outbox_{agent}.md"))

    for path in candidates:
        for rec in parse_outbox_file(path):
            m = SEQ_RE.match(rec.msg_id)
            if m and m.group(1) == today and m.group(2) == agent_upper:
                max_seq = max(max_seq, int(m.group(3)))

    return f"{prefix}-{today}-{agent_upper}-{max_seq + 1:04d}"


def list_outbox_files(bus_dir: Path) -> list[Path]:
    if not bus_dir.exists():
        return []
    return sorted(bus_dir.glob("outbox_*.md"))


def load_manifest(bus_dir: Path) -> dict[str, Any]:
    manifest_path = bus_dir / "bus.json"
    if manifest_path.exists():
        try:
            return json.loads(manifest_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return {}
    return {}


def list_agents(bus_dir: Path) -> list[str]:
    agents: set[str] = set()
    manifest = load_manifest(bus_dir)
    for a in manifest.get("agents", []):
        if isinstance(a, str) and a.strip():
            agents.add(a.strip().lower())
    for p in list_outbox_files(bus_dir):
        name = p.stem[len("outbox_") :]
        if name:
            agents.add(name.lower())
    return sorted(agents)


def load_all_records(bus_dir: Path) -> list[RawRecord]:
    records: list[RawRecord] = []
    for path in list_outbox_files(bus_dir):
        records.extend(parse_outbox_file(path))
    records.sort(key=lambda r: (parse_iso(r.timestamp), r.msg_id))
    return records


def build_message_views(bus_dir: Path) -> list[MessageView]:
    """Two-pass replay of MESSAGE and STATUS records to compute effective state."""
    records = load_all_records(bus_dir)
    messages: dict[str, MessageView] = {}
    status_events: list[RawRecord] = []

    for rec in records:
        if rec.record_type == "MESSAGE":
            messages[rec.msg_id] = MessageView(
                msg_id=rec.msg_id,
                title=rec.title,
                timestamp=rec.timestamp,
                sender=rec.sender,
                recipient=rec.recipient,
                initial_status=rec.status,
                status=rec.status,
                requires_human=rec.requires_human,
                human_approved=rec.human_approved,
                stage=rec.stage,
                thread=rec.thread or rec.msg_id,
                hop=rec.hop,
                ref=rec.ref,
                attachments=list(rec.attachments),
                action_required=rec.action_required,
                body=rec.body,
                source_file=rec.source_file,
                updated_at=rec.timestamp,
                history=[
                    {
                        "event_id": rec.msg_id,
                        "timestamp": rec.timestamp,
                        "by": rec.sender,
                        "status": rec.status,
                        "human_approved": rec.human_approved,
                        "note": "Created",
                    }
                ],
            )
        elif rec.record_type == "STATUS":
            status_events.append(rec)

    status_events.sort(key=lambda r: (parse_iso(r.timestamp), r.msg_id))
    for rec in status_events:
        if rec.ref in messages:
            view = messages[rec.ref]
            view.status = rec.status
            view.updated_at = rec.timestamp or view.updated_at
            if rec.human_approved or rec.sender == "human":
                view.human_approved = True
            view.history.append(
                {
                    "event_id": rec.msg_id,
                    "timestamp": rec.timestamp,
                    "by": rec.sender,
                    "status": rec.status,
                    "human_approved": rec.human_approved or rec.sender == "human",
                    "note": rec.body,
                }
            )

    return sorted(messages.values(), key=lambda m: (parse_iso(m.timestamp), m.msg_id))


def default_wakeup_config(enabled: bool = False) -> dict[str, Any]:
    return {
        "enabled": bool(enabled),
        "max_hops": DEFAULT_MAX_HOPS,
        "stop_on_stages": list(DEFAULT_STOP_STAGES),
        "cooldown_seconds": DEFAULT_COOLDOWN_SECONDS,
        "hooks": {},
    }


def save_manifest(bus_dir: Path, manifest: dict[str, Any]) -> None:
    bus_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = bus_dir / "bus.json"
    fd, tmp_name = tempfile.mkstemp(dir=str(bus_dir), prefix=".tmp_manifest_", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, manifest_path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def get_wakeup_config(bus_dir: Path) -> dict[str, Any]:
    manifest = load_manifest(bus_dir)
    raw = manifest.get("wakeup")
    cfg = default_wakeup_config(enabled=False)
    if isinstance(raw, dict):
        cfg["enabled"] = bool(raw.get("enabled", False))
        try:
            cfg["max_hops"] = max(1, int(raw.get("max_hops", DEFAULT_MAX_HOPS)))
        except (TypeError, ValueError):
            cfg["max_hops"] = DEFAULT_MAX_HOPS
        stages = raw.get("stop_on_stages")
        if isinstance(stages, list):
            cfg["stop_on_stages"] = [str(s).upper() for s in stages if str(s).upper() in VALID_STAGES]
        try:
            cfg["cooldown_seconds"] = max(0.0, float(raw.get("cooldown_seconds", DEFAULT_COOLDOWN_SECONDS)))
        except (TypeError, ValueError):
            cfg["cooldown_seconds"] = DEFAULT_COOLDOWN_SECONDS
        if isinstance(raw.get("hooks"), dict):
            cfg["hooks"] = raw["hooks"]
    return cfg


def configure_wakeup(
    bus_dir: Path,
    *,
    enabled: bool | None = None,
    max_hops: int | None = None,
    cooldown_seconds: float | None = None,
    stop_on_stages: list[str] | None = None,
) -> dict[str, Any]:
    with file_lock(bus_dir / ".lock_manifest"):
        manifest = load_manifest(bus_dir)
        if not manifest:
            manifest = {
                "protocol_version": PROTOCOL_VERSION,
                "tool_version": __version__,
                "created_at": now_iso(),
                "agents": list_agents(bus_dir),
            }
        cfg = get_wakeup_config(bus_dir)
        if enabled is not None:
            cfg["enabled"] = bool(enabled)
        if max_hops is not None:
            if max_hops < 1:
                raise FileBusError("max_hops must be >= 1.")
            cfg["max_hops"] = int(max_hops)
        if cooldown_seconds is not None:
            if cooldown_seconds < 0:
                raise FileBusError("cooldown_seconds must be >= 0.")
            cfg["cooldown_seconds"] = float(cooldown_seconds)
        if stop_on_stages is not None:
            cleaned = [s.strip().upper() for s in stop_on_stages if s.strip()]
            for s in cleaned:
                if s not in VALID_STAGES:
                    raise FileBusError(f"Invalid stage '{s}'. Must be one of {VALID_STAGES}.")
            cfg["stop_on_stages"] = cleaned
        manifest["wakeup"] = cfg
        save_manifest(bus_dir, manifest)
        return cfg


def set_wakeup_hook(
    bus_dir: Path,
    *,
    agent: str,
    command: str,
    enabled: bool = True,
) -> dict[str, Any]:
    clean_agent = validate_agent_name(agent)
    if not command.strip():
        raise FileBusError("Wake-up command (--cmd) cannot be empty.")
    with file_lock(bus_dir / ".lock_manifest"):
        manifest = load_manifest(bus_dir)
        if not manifest:
            manifest = {
                "protocol_version": PROTOCOL_VERSION,
                "tool_version": __version__,
                "created_at": now_iso(),
                "agents": list_agents(bus_dir),
            }
        cfg = get_wakeup_config(bus_dir)
        hooks = dict(cfg.get("hooks", {}))
        hooks[clean_agent] = {"enabled": bool(enabled), "command": command.strip()}
        cfg["hooks"] = hooks
        manifest["wakeup"] = cfg
        save_manifest(bus_dir, manifest)
        return cfg


def remove_wakeup_hook(bus_dir: Path, *, agent: str) -> dict[str, Any]:
    clean_agent = validate_agent_name(agent)
    with file_lock(bus_dir / ".lock_manifest"):
        manifest = load_manifest(bus_dir)
        cfg = get_wakeup_config(bus_dir)
        hooks = dict(cfg.get("hooks", {}))
        hooks.pop(clean_agent, None)
        cfg["hooks"] = hooks
        manifest["wakeup"] = cfg
        save_manifest(bus_dir, manifest)
        return cfg


def init_bus(bus_dir: Path, agents: list[str], *, enable_wakeup: bool = False) -> dict[str, Any]:
    validated = [validate_agent_name(a) for a in agents if a.strip()]
    if not validated:
        raise FileBusError("Provide at least one agent name via --agents.")
    if "human" not in validated:
        validated.append("human")
    validated = list(dict.fromkeys(validated))

    bus_dir.mkdir(parents=True, exist_ok=True)
    (bus_dir / "archive").mkdir(parents=True, exist_ok=True)

    created_files: list[str] = []
    for agent in validated:
        p = outbox_path(bus_dir, agent)
        if not p.exists():
            p.write_text(outbox_header(agent), encoding="utf-8")
            created_files.append(p.name)

    manifest = {
        "protocol_version": PROTOCOL_VERSION,
        "tool_version": __version__,
        "created_at": now_iso(),
        "agents": validated,
        "wakeup": default_wakeup_config(enabled=enable_wakeup),
    }
    save_manifest(bus_dir, manifest)

    # Copy PROTOCOL.md next to bus if available alongside script
    repo_protocol = Path(__file__).resolve().parent / "PROTOCOL.md"
    bus_protocol = bus_dir / "PROTOCOL.md"
    if repo_protocol.exists() and not bus_protocol.exists():
        bus_protocol.write_text(repo_protocol.read_text(encoding="utf-8"), encoding="utf-8")

    return {
        "bus_dir": str(bus_dir.resolve()),
        "agents": validated,
        "created_files": created_files,
        "wakeup_enabled": enable_wakeup,
    }


def append_record(bus_dir: Path, agent: str, record: RawRecord) -> str:
    """Append a formatted record to outbox_<agent>.md with intra-agent locking."""
    bus_dir.mkdir(parents=True, exist_ok=True)
    target = outbox_path(bus_dir, agent)
    lock_file = bus_dir / f".lock_{agent}"

    with file_lock(lock_file):
        if not target.exists():
            target.write_text(outbox_header(agent), encoding="utf-8")
        if not record.msg_id:
            prefix = "EVT" if record.record_type == "STATUS" else "MSG"
            record.msg_id = next_sequence_id(bus_dir, agent, prefix=prefix)
        block = format_record_block(record)
        with open(target, "a", encoding="utf-8") as fh:
            fh.write(block)
            fh.flush()
            os.fsync(fh.fileno())
    return record.msg_id


def send_message(
    bus_dir: Path,
    *,
    sender: str,
    recipient: str,
    title: str,
    body: str = "",
    action_required: str = "",
    attachments: list[str] | None = None,
    requires_human: bool = False,
    status: str = "OPEN",
    stage: str = "WORK",
    thread: str = "",
    hop: int | None = None,
    ref: str = "",
) -> RawRecord:
    clean_sender = validate_agent_name(sender)
    clean_recipient = validate_recipients(recipient)
    clean_status = status.upper()
    if clean_status not in VALID_STATUSES:
        raise FileBusError(f"Invalid status '{status}'. Must be one of {VALID_STATUSES}.")
    clean_stage = stage.upper()
    if clean_stage not in VALID_STAGES:
        raise FileBusError(f"Invalid stage '{stage}'. Must be one of {VALID_STAGES}.")
    if not title.strip():
        raise FileBusError("Message title (--title) cannot be empty.")

    resolved_thread = thread.strip()
    resolved_hop = 0 if hop is None else max(0, int(hop))
    if ref.strip() and (not resolved_thread or hop is None):
        views = {v.msg_id: v for v in build_message_views(bus_dir)}
        parent = views.get(ref.strip())
        if parent is not None:
            if not resolved_thread:
                resolved_thread = parent.thread or parent.msg_id
            if hop is None:
                resolved_hop = parent.hop + 1

    rec = RawRecord(
        msg_id="",
        title=title.strip(),
        timestamp=now_iso(),
        sender=clean_sender,
        recipient=clean_recipient,
        record_type="MESSAGE",
        status=clean_status,
        requires_human=requires_human,
        human_approved=False,
        stage=clean_stage,
        thread=resolved_thread,
        hop=resolved_hop,
        ref=ref.strip(),
        attachments=[a.strip() for a in (attachments or []) if a.strip()],
        action_required=action_required.strip(),
        body=body,
        source_file=f"outbox_{clean_sender}.md",
    )
    rec.msg_id = append_record(bus_dir, clean_sender, rec)
    if not rec.thread:
        rec.thread = rec.msg_id
    return rec


def transition_message(
    bus_dir: Path,
    *,
    msg_id: str,
    new_status: str,
    by: str | None = None,
    note: str = "",
    human_approved: bool = False,
) -> RawRecord:
    clean_status = new_status.upper()
    if clean_status not in VALID_STATUSES:
        raise FileBusError(f"Invalid status '{new_status}'.")

    views = {v.msg_id: v for v in build_message_views(bus_dir)}
    if msg_id not in views:
        raise FileBusError(f"Message '{msg_id}' not found in {bus_dir}.")
    target = views[msg_id]

    if by:
        actor = validate_agent_name(by)
    else:
        env_agent = os.environ.get("FILEBUS_AGENT", "").strip()
        if env_agent:
            actor = validate_agent_name(env_agent)
        elif target.recipient and "," not in target.recipient and target.recipient != "all":
            actor = validate_agent_name(target.recipient)
        else:
            actor = "human"

    is_approved = human_approved or actor == "human" or target.human_approved
    if clean_status == "RESOLVED" and target.requires_human and not is_approved:
        raise HumanApprovalRequiredError(
            f"Message '{msg_id}' has REQUIRES_HUMAN=true. "
            "Cannot resolve without human approval (--human-approved or --by human)."
        )

    rec = RawRecord(
        msg_id="",
        title=f"Status -> {clean_status} ({msg_id})",
        timestamp=now_iso(),
        sender=actor,
        recipient=target.sender or "all",
        record_type="STATUS",
        status=clean_status,
        requires_human=False,
        human_approved=is_approved if (target.requires_human and clean_status == "RESOLVED") else False,
        ref=msg_id,
        body=note.strip(),
        source_file=f"outbox_{actor}.md",
    )
    rec.msg_id = append_record(bus_dir, actor, rec)
    return rec


def query_inbox(
    bus_dir: Path,
    *,
    agent: str,
    only_open: bool = False,
    unresolved: bool = False,
    requires_human: bool = False,
    include_broadcast: bool = True,
) -> list[MessageView]:
    clean_agent = validate_agent_name(agent)
    results: list[MessageView] = []
    for view in build_message_views(bus_dir):
        if include_broadcast:
            matched = recipient_matches(view.recipient, clean_agent)
        else:
            recipients = [r.strip().lower() for r in view.recipient.split(",") if r.strip()]
            matched = clean_agent in recipients
        if not matched:
            continue
        if only_open and view.status != "OPEN":
            continue
        if unresolved and view.status == "RESOLVED":
            continue
        if requires_human and not view.requires_human:
            continue
        results.append(view)
    return results


def archive_resolved(
    bus_dir: Path,
    *,
    older_than_days: float = 0.0,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Archive RESOLVED messages and their STATUS events out of live outboxes."""
    views = build_message_views(bus_dir)
    cutoff = dt.datetime.now().astimezone() - dt.timedelta(days=older_than_days)

    resolved_ids: set[str] = set()
    for view in views:
        if view.status != "RESOLVED":
            continue
        if older_than_days > 0:
            ts = parse_iso(view.updated_at or view.timestamp)
            if ts > cutoff:
                continue
        resolved_ids.add(view.msg_id)

    if not resolved_ids:
        return {
            "archived_messages": 0,
            "archived_records": 0,
            "bytes_reclaimed": 0,
            "dry_run": dry_run,
            "files_touched": [],
        }

    month_bucket = dt.datetime.now().astimezone().strftime("%Y-%m")
    archive_dir = bus_dir / "archive" / month_bucket
    archived_records_total = 0
    bytes_reclaimed = 0
    files_touched: list[str] = []

    for outbox in list_outbox_files(bus_dir):
        agent = outbox.stem[len("outbox_") :]
        lock_file = bus_dir / f".lock_{agent}"
        with file_lock(lock_file):
            records = parse_outbox_file(outbox)
            keep: list[RawRecord] = []
            move: list[RawRecord] = []
            for rec in records:
                if (rec.record_type == "MESSAGE" and rec.msg_id in resolved_ids) or (
                    rec.record_type == "STATUS" and rec.ref in resolved_ids
                ):
                    move.append(rec)
                else:
                    keep.append(rec)

            if not move:
                continue

            archived_records_total += len(move)
            files_touched.append(outbox.name)
            old_size = outbox.stat().st_size

            new_content = outbox_header(agent) + "".join(format_record_block(r) for r in keep)
            bytes_reclaimed += max(0, old_size - len(new_content.encode("utf-8")))

            if dry_run:
                continue

            archive_dir.mkdir(parents=True, exist_ok=True)
            archive_file = archive_dir / outbox.name
            if not archive_file.exists():
                archive_file.write_text(
                    f"# File-Bus Archive ({month_bucket}): `{agent}`\n",
                    encoding="utf-8",
                )
            with open(archive_file, "a", encoding="utf-8") as afh:
                for rec in move:
                    afh.write(format_record_block(rec))
                afh.flush()
                os.fsync(afh.fileno())

            # Atomic replace of live outbox
            fd, tmp_name = tempfile.mkstemp(dir=str(bus_dir), prefix=f".tmp_{agent}_", suffix=".md")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as tfh:
                    tfh.write(new_content)
                    tfh.flush()
                    os.fsync(tfh.fileno())
                os.replace(tmp_name, outbox)
            except Exception:
                if os.path.exists(tmp_name):
                    os.unlink(tmp_name)
                raise

    return {
        "archived_messages": len(resolved_ids),
        "archived_records": archived_records_total,
        "bytes_reclaimed": bytes_reclaimed,
        "archive_dir": str(archive_dir.resolve()),
        "dry_run": dry_run,
        "files_touched": files_touched,
    }


def load_dispatch_state(bus_dir: Path) -> dict[str, Any]:
    path = bus_dir / ".dispatched.json"
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("dispatched", {})
                data.setdefault("thread_counts", {})
                data.setdefault("last_agent_wakeup", {})
                return data
        except json.JSONDecodeError:
            pass
    return {"dispatched": {}, "thread_counts": {}, "last_agent_wakeup": {}}


def save_dispatch_state(bus_dir: Path, state: dict[str, Any]) -> None:
    path = bus_dir / ".dispatched.json"
    fd, tmp_name = tempfile.mkstemp(dir=str(bus_dir), prefix=".tmp_dispatch_", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(state, indent=2, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def evaluate_dispatch_decision(
    view: MessageView,
    target_agent: str,
    wakeup_cfg: dict[str, Any],
    dispatch_state: dict[str, Any],
    *,
    max_hops_override: int | None = None,
) -> tuple[bool, str]:
    """Pure deterministic circuit-breaker deciding whether to wake target_agent for view."""
    if not wakeup_cfg.get("enabled", False):
        return False, "SKIPPED_WAKEUP_DISABLED"
    if view.status != "OPEN":
        return False, f"SKIPPED_STATUS_{view.status}"
    if target_agent == view.sender or target_agent == "human":
        return False, "SKIPPED_SELF_OR_HUMAN"

    dispatch_key = f"{view.msg_id}:{target_agent}"
    if dispatch_key in dispatch_state.get("dispatched", {}):
        return False, "SKIPPED_ALREADY_DISPATCHED"

    if view.requires_human and not view.human_approved:
        return False, "SKIPPED_REQUIRES_HUMAN"

    stop_stages = {str(s).upper() for s in wakeup_cfg.get("stop_on_stages", DEFAULT_STOP_STAGES)}
    if view.stage.upper() in stop_stages:
        return False, f"STOPPED_{view.stage.upper()}"

    max_hops = max_hops_override if max_hops_override is not None else int(wakeup_cfg.get("max_hops", DEFAULT_MAX_HOPS))
    thread_id = view.thread or view.msg_id
    thread_dispatches = int(dispatch_state.get("thread_counts", {}).get(thread_id, 0))
    if view.hop >= max_hops or thread_dispatches >= max_hops:
        return False, "STOPPED_MAX_HOPS"

    hook = wakeup_cfg.get("hooks", {}).get(target_agent)
    if not isinstance(hook, dict) or not hook.get("enabled", False) or not str(hook.get("command", "")).strip():
        return False, "SKIPPED_NO_HOOK"

    return True, "DISPATCH"


def expand_targets(recipient_field: str, known_agents: list[str], sender: str) -> list[str]:
    parts = [p.strip().lower() for p in recipient_field.split(",") if p.strip()]
    if "all" in parts or "*" in parts:
        return [a for a in known_agents if a not in (sender, "human")]
    return [p for p in dict.fromkeys(parts) if p not in (sender, "human")]


def format_hook_command(template: str, bus_dir: Path, view: MessageView, target_agent: str) -> str:
    safe_map = {
        "bus_dir": str(bus_dir.resolve()),
        "agent": target_agent,
        "msg_id": view.msg_id,
        "sender": view.sender,
        "title": view.title.replace("\n", " ").replace('"', "'"),
        "thread": view.thread or view.msg_id,
        "hop": str(view.hop),
        "stage": view.stage,
    }
    return template.format(**safe_map)


def run_watch_cycle(
    bus_dir: Path,
    *,
    dry_run: bool = False,
    max_hops_override: int | None = None,
    timeout_seconds: float = 120.0,
) -> dict[str, Any]:
    """Execute one deterministic wake-up evaluation & dispatch cycle."""
    wakeup_cfg = get_wakeup_config(bus_dir)
    if not wakeup_cfg.get("enabled", False):
        return {
            "wakeup_enabled": False,
            "dispatched": [],
            "stopped": [],
            "skipped": [],
            "note": "Targeted wake-up is disabled. Run 'filebus wakeup enable' to opt in.",
        }

    known_agents = list_agents(bus_dir)
    views = build_message_views(bus_dir)
    dispatched: list[dict[str, Any]] = []
    stopped: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    cooldown = float(wakeup_cfg.get("cooldown_seconds", DEFAULT_COOLDOWN_SECONDS))

    with file_lock(bus_dir / ".lock_dispatch"):
        state = load_dispatch_state(bus_dir)
        state_dirty = False

        for view in views:
            if view.status != "OPEN":
                continue
            targets = expand_targets(view.recipient, known_agents, view.sender)
            for target in targets:
                should_run, reason = evaluate_dispatch_decision(
                    view,
                    target,
                    wakeup_cfg,
                    state,
                    max_hops_override=max_hops_override,
                )
                entry = {
                    "msg_id": view.msg_id,
                    "thread": view.thread or view.msg_id,
                    "hop": view.hop,
                    "stage": view.stage,
                    "sender": view.sender,
                    "target": target,
                    "reason": reason,
                }
                if not should_run:
                    if reason.startswith("STOPPED_") or reason == "SKIPPED_REQUIRES_HUMAN":
                        stopped.append(entry)
                    else:
                        skipped.append(entry)
                    continue

                # Cooldown check per target agent
                last_ts = float(state.get("last_agent_wakeup", {}).get(target, 0.0))
                now_epoch = time.time()
                if not dry_run and cooldown > 0 and (now_epoch - last_ts) < cooldown:
                    entry["reason"] = "SKIPPED_COOLDOWN"
                    skipped.append(entry)
                    continue

                hook_cmd_tpl = str(wakeup_cfg["hooks"][target]["command"])
                cmd_str = format_hook_command(hook_cmd_tpl, bus_dir, view, target)
                entry["command"] = cmd_str

                if dry_run:
                    entry["dry_run"] = True
                    dispatched.append(entry)
                    continue

                env = os.environ.copy()
                env.update(
                    {
                        "FILEBUS_DIR": str(bus_dir.resolve()),
                        "FILEBUS_MSG_ID": view.msg_id,
                        "FILEBUS_AGENT": target,
                        "FILEBUS_SENDER": view.sender,
                        "FILEBUS_TITLE": view.title,
                        "FILEBUS_THREAD": view.thread or view.msg_id,
                        "FILEBUS_HOP": str(view.hop),
                        "FILEBUS_STAGE": view.stage,
                    }
                )
                proc = subprocess.run(
                    cmd_str,
                    shell=True,
                    capture_output=True,
                    text=True,
                    timeout=timeout_seconds,
                    env=env,
                )
                entry["returncode"] = proc.returncode
                entry["stdout"] = proc.stdout.strip()
                entry["stderr"] = proc.stderr.strip()

                dispatch_key = f"{view.msg_id}:{target}"
                thread_id = view.thread or view.msg_id
                state["dispatched"][dispatch_key] = {
                    "timestamp": now_iso(),
                    "returncode": proc.returncode,
                    "thread": thread_id,
                    "hop": view.hop,
                }
                state["thread_counts"][thread_id] = int(state["thread_counts"].get(thread_id, 0)) + 1
                state["last_agent_wakeup"][target] = time.time()
                state_dirty = True
                dispatched.append(entry)

        if state_dirty:
            save_dispatch_state(bus_dir, state)

    return {
        "wakeup_enabled": True,
        "dispatched": dispatched,
        "stopped": stopped,
        "skipped": skipped,
    }


def bus_summary(bus_dir: Path) -> dict[str, Any]:
    views = build_message_views(bus_dir)
    counts = {s: 0 for s in VALID_STATUSES}
    human_pending = 0
    for v in views:
        counts[v.status] = counts.get(v.status, 0) + 1
        if v.requires_human and v.status != "RESOLVED":
            human_pending += 1
    wakeup_cfg = get_wakeup_config(bus_dir)
    return {
        "bus_dir": str(bus_dir.resolve()),
        "protocol_version": PROTOCOL_VERSION,
        "agents": list_agents(bus_dir),
        "total_messages": len(views),
        "counts": counts,
        "human_pending": human_pending,
        "wakeup_enabled": wakeup_cfg.get("enabled", False),
        "wakeup_max_hops": wakeup_cfg.get("max_hops", DEFAULT_MAX_HOPS),
        "updated_at": now_iso(),
    }


DASHBOARD_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>agent-filebus · Live Timeline</title>
<style>
  :root {
    --bg: #0f1117;
    --panel: #161923;
    --panel-hover: #1c202e;
    --border: #262b3d;
    --text: #e6e9f2;
    --muted: #8b93a7;
    --accent: #6c8cff;
    --open: #38bdf8;
    --ack: #a78bfa;
    --resolved: #34d399;
    --blocked: #f87171;
    --human: #f59e0b;
    --human-bg: rgba(245, 158, 11, 0.12);
    --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    --sans: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    background: var(--bg);
    color: var(--text);
    font-family: var(--sans);
    line-height: 1.5;
  }
  header {
    position: sticky;
    top: 0;
    z-index: 20;
    background: rgba(15, 17, 23, 0.92);
    backdrop-filter: blur(10px);
    border-bottom: 1px solid var(--border);
    padding: 14px 24px;
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
  }
  .brand { display: flex; align-items: center; gap: 10px; }
  .brand h1 { margin: 0; font-size: 18px; font-weight: 700; letter-spacing: -0.01em; }
  .badge-ro {
    font-size: 11px;
    font-family: var(--mono);
    padding: 2px 8px;
    border-radius: 999px;
    background: rgba(108, 140, 255, 0.15);
    color: var(--accent);
    border: 1px solid rgba(108, 140, 255, 0.3);
  }
  .meta-bar { font-size: 12px; color: var(--muted); font-family: var(--mono); }
  .controls {
    max-width: 1100px;
    margin: 18px auto 0;
    padding: 0 20px;
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
    gap: 10px;
  }
  .stat-card {
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 12px 14px;
    cursor: pointer;
    transition: border-color 0.15s, transform 0.15s;
  }
  .stat-card:hover { border-color: var(--accent); transform: translateY(-1px); }
  .stat-card.active { border-color: var(--accent); box-shadow: 0 0 0 1px var(--accent); }
  .stat-card.human-alert { border-color: rgba(245, 158, 11, 0.55); background: var(--human-bg); }
  .stat-label { font-size: 11px; text-transform: uppercase; letter-spacing: 0.06em; color: var(--muted); }
  .stat-val { font-size: 24px; font-weight: 700; margin-top: 2px; font-family: var(--mono); }
  .toolbar {
    max-width: 1100px;
    margin: 14px auto 0;
    padding: 0 20px;
    display: flex;
    flex-wrap: wrap;
    gap: 10px;
    align-items: center;
  }
  .toolbar input, .toolbar select, .toolbar button {
    background: var(--panel);
    color: var(--text);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 8px 12px;
    font-size: 13px;
  }
  .toolbar input { flex: 1 1 220px; }
  .toolbar button { cursor: pointer; }
  .toolbar button:hover { border-color: var(--accent); }
  main {
    max-width: 1100px;
    margin: 18px auto 60px;
    padding: 0 20px;
    display: flex;
    flex-direction: column;
    gap: 12px;
  }
  .msg-card {
    background: var(--panel);
    border: 1px solid var(--border);
    border-left: 4px solid var(--open);
    border-radius: 10px;
    padding: 16px 18px;
    transition: background 0.15s;
  }
  .msg-card:hover { background: var(--panel-hover); }
  .msg-card.status-OPEN { border-left-color: var(--open); }
  .msg-card.status-ACK { border-left-color: var(--ack); }
  .msg-card.status-RESOLVED { border-left-color: var(--resolved); opacity: 0.82; }
  .msg-card.status-BLOCKED { border-left-color: var(--blocked); }
  .msg-card.human-gated {
    border-color: rgba(245, 158, 11, 0.6);
    border-left: 4px solid var(--human);
    box-shadow: 0 0 0 1px rgba(245, 158, 11, 0.2);
  }
  .msg-top {
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: center;
    gap: 8px;
    margin-bottom: 8px;
  }
  .route { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  .agent-pill {
    font-family: var(--mono);
    font-size: 12px;
    font-weight: 600;
    padding: 2px 9px;
    border-radius: 999px;
    background: rgba(255,255,255,0.07);
  }
  .arrow { color: var(--muted); font-size: 12px; }
  .msg-id {
    font-family: var(--mono);
    font-size: 11px;
    color: var(--muted);
    cursor: pointer;
    padding: 2px 6px;
    border-radius: 4px;
    background: rgba(255,255,255,0.04);
  }
  .msg-id:hover { color: var(--text); background: rgba(255,255,255,0.1); }
  .badges { display: flex; gap: 6px; align-items: center; flex-wrap: wrap; }
  .status-pill {
    font-family: var(--mono);
    font-size: 11px;
    font-weight: 700;
    padding: 2px 8px;
    border-radius: 6px;
  }
  .pill-OPEN { background: rgba(56,189,248,0.16); color: var(--open); }
  .pill-ACK { background: rgba(167,139,250,0.16); color: var(--ack); }
  .pill-RESOLVED { background: rgba(52,211,153,0.16); color: var(--resolved); }
  .pill-BLOCKED { background: rgba(248,113,113,0.16); color: var(--blocked); }
  .pill-HUMAN {
    background: rgba(245,158,11,0.2);
    color: var(--human);
    border: 1px solid rgba(245,158,11,0.45);
  }
  .pill-STAGE {
    background: rgba(52,211,153,0.12);
    color: #6ee7b7;
    border: 1px solid rgba(52,211,153,0.35);
  }
  .pill-VERIFY {
    background: rgba(96,165,250,0.16);
    color: #93c5fd;
    border: 1px solid rgba(96,165,250,0.4);
  }
  .msg-title { margin: 4px 0 6px; font-size: 16px; font-weight: 600; }
  .msg-body {
    white-space: pre-wrap;
    font-size: 14px;
    color: #cfd5e6;
    margin: 8px 0;
  }
  .action-box {
    margin-top: 8px;
    padding: 8px 12px;
    border-radius: 6px;
    background: rgba(108, 140, 255, 0.08);
    border-left: 3px solid var(--accent);
    font-size: 13px;
  }
  .attachments { margin-top: 8px; display: flex; flex-wrap: wrap; gap: 6px; }
  .attach-chip {
    font-family: var(--mono);
    font-size: 11px;
    padding: 2px 8px;
    border-radius: 5px;
    background: rgba(255,255,255,0.05);
    color: var(--muted);
  }
  details.history { margin-top: 10px; font-size: 12px; color: var(--muted); }
  details.history summary { cursor: pointer; user-select: none; }
  .hist-list { margin: 6px 0 0; padding-left: 16px; font-family: var(--mono); }
  .empty {
    text-align: center;
    padding: 48px 20px;
    color: var(--muted);
    background: var(--panel);
    border: 1px dashed var(--border);
    border-radius: 12px;
  }
</style>
</head>
<body>
<header>
  <div class="brand">
    <h1>agent-filebus</h1>
    <span class="badge-ro">READ-ONLY TIMELINE</span>
  </div>
  <div class="meta-bar" id="busMeta">Connecting...</div>
</header>

<section class="controls" id="statCards"></section>

<section class="toolbar">
  <input id="searchInput" type="search" placeholder="Search title, body, ID, action...">
  <select id="agentFilter"><option value="">All agents</option></select>
  <select id="statusFilter">
    <option value="">All statuses</option>
    <option value="OPEN">OPEN</option>
    <option value="ACK">ACK</option>
    <option value="BLOCKED">BLOCKED</option>
    <option value="RESOLVED">RESOLVED</option>
  </select>
  <button id="humanOnlyBtn" type="button">Human Approval Only: OFF</button>
  <button id="refreshBtn" type="button">Auto-Refresh: ON</button>
</section>

<main id="timeline"></main>

<script>
let state = { data: null, statusFilter: '', agentFilter: '', humanOnly: false, search: '', autoRefresh: true };

const COLORS = ['#38bdf8', '#a78bfa', '#34d399', '#f472b6', '#fbbf24', '#fb7185', '#60a5fa'];
function agentColor(name) {
  let h = 0;
  for (let i = 0; i < name.length; i++) h = (h * 31 + name.charCodeAt(i)) >>> 0;
  return COLORS[h % COLORS.length];
}
function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

async function fetchData() {
  try {
    const res = await fetch('/api/messages', { cache: 'no-store' });
    state.data = await res.json();
    render();
  } catch (err) {
    document.getElementById('busMeta').textContent = 'Connection error: ' + err.message;
  }
}

function render() {
  if (!state.data) return;
  const { summary, messages } = state.data;
  document.getElementById('busMeta').textContent =
    `${summary.bus_dir}  ·  ${summary.agents.length} agents  ·  wakeup: ${summary.wakeup_enabled ? 'ON' : 'OFF'} (max ${summary.wakeup_max_hops} hops)  ·  synced ${summary.updated_at}`;

  // Update agent dropdown preserving selection
  const sel = document.getElementById('agentFilter');
  const prev = sel.value;
  sel.innerHTML = '<option value="">All agents</option>' +
    summary.agents.map(a => `<option value="${esc(a)}">${esc(a)}</option>`).join('');
  sel.value = prev;

  // Stat cards
  const cards = [
    { key: 'ALL', label: 'Total', val: summary.total_messages, cls: '' },
    { key: 'OPEN', label: 'Open', val: summary.counts.OPEN || 0, cls: '' },
    { key: 'ACK', label: 'Ack', val: summary.counts.ACK || 0, cls: '' },
    { key: 'BLOCKED', label: 'Blocked', val: summary.counts.BLOCKED || 0, cls: '' },
    { key: 'RESOLVED', label: 'Resolved', val: summary.counts.RESOLVED || 0, cls: '' },
    { key: 'HUMAN', label: 'Human Pending', val: summary.human_pending || 0, cls: summary.human_pending > 0 ? 'human-alert' : '' }
  ];
  document.getElementById('statCards').innerHTML = cards.map(c => {
    const active = (c.key === 'HUMAN' && state.humanOnly) ||
      (c.key !== 'HUMAN' && c.key !== 'ALL' && state.statusFilter === c.key && !state.humanOnly);
    return `<div class="stat-card ${c.cls} ${active ? 'active' : ''}" data-key="${c.key}">
      <div class="stat-label">${c.label}</div>
      <div class="stat-val">${c.val}</div>
    </div>`;
  }).join('');

  document.querySelectorAll('.stat-card').forEach(el => {
    el.onclick = () => {
      const k = el.dataset.key;
      if (k === 'ALL') { state.statusFilter = ''; state.humanOnly = false; }
      else if (k === 'HUMAN') { state.humanOnly = !state.humanOnly; state.statusFilter = ''; }
      else { state.statusFilter = (state.statusFilter === k ? '' : k); state.humanOnly = false; }
      document.getElementById('statusFilter').value = state.statusFilter;
      document.getElementById('humanOnlyBtn').textContent = `Human Approval Only: ${state.humanOnly ? 'ON' : 'OFF'}`;
      render();
    };
  });

  // Filter messages (newest first)
  const q = state.search.trim().toLowerCase();
  const filtered = [...messages].reverse().filter(m => {
    if (state.statusFilter && m.status !== state.statusFilter) return false;
    if (state.humanOnly && !(m.requires_human && m.status !== 'RESOLVED')) return false;
    if (state.agentFilter && m.sender !== state.agentFilter && !m.recipient.split(',').includes(state.agentFilter)) return false;
    if (q) {
      const hay = `${m.msg_id} ${m.title} ${m.body} ${m.action_required} ${m.sender} ${m.recipient}`.toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });

  const timeline = document.getElementById('timeline');
  if (!filtered.length) {
    timeline.innerHTML = '<div class="empty">No messages match the current filter.</div>';
    return;
  }

  timeline.innerHTML = filtered.map(m => {
    const gated = m.requires_human && m.status !== 'RESOLVED';
    const histHtml = (m.history || []).map(h =>
      `<li>[${esc(h.timestamp)}] <strong>${esc(h.by)}</strong> -> ${esc(h.status)}${h.human_approved ? ' (HUMAN APPROVED)' : ''}${h.note ? ': ' + esc(h.note) : ''}</li>`
    ).join('');
    const attachHtml = (m.attachments || []).length
      ? `<div class="attachments">${m.attachments.map(a => `<span class="attach-chip">📎 ${esc(a)}</span>`).join('')}</div>`
      : '';
    const actionHtml = m.action_required
      ? `<div class="action-box"><strong>Action Required:</strong> ${esc(m.action_required)}</div>`
      : '';
    return `<article class="msg-card status-${esc(m.status)} ${gated ? 'human-gated' : ''}">
      <div class="msg-top">
        <div class="route">
          <span class="agent-pill" style="color:${agentColor(m.sender)}">${esc(m.sender)}</span>
          <span class="arrow">→</span>
          <span class="agent-pill" style="color:${agentColor(m.recipient)}">${esc(m.recipient)}</span>
          <span class="msg-id" title="Click to copy ID" onclick="navigator.clipboard?.writeText('${esc(m.msg_id)}')">${esc(m.msg_id)}</span>
          <span class="meta-bar">${esc(m.timestamp)}</span>
        </div>
        <div class="badges">
          ${m.stage && m.stage !== 'WORK' ? `<span class="status-pill ${m.stage === 'VERIFY' ? 'pill-VERIFY' : 'pill-STAGE'}">${esc(m.stage)} · AUTO-STOP</span>` : ''}
          ${m.hop > 0 ? `<span class="status-pill" style="background:rgba(255,255,255,0.06);color:var(--muted)">hop #${esc(m.hop)}</span>` : ''}
          ${m.requires_human ? `<span class="status-pill pill-HUMAN">${m.human_approved ? 'HUMAN APPROVED' : 'REQUIRES HUMAN'}</span>` : ''}
          <span class="status-pill pill-${esc(m.status)}">${esc(m.status)}</span>
        </div>
      </div>
      <div class="msg-title">${esc(m.title)}</div>
      ${m.body ? `<div class="msg-body">${esc(m.body)}</div>` : ''}
      ${actionHtml}
      ${attachHtml}
      <details class="history">
        <summary>Audit trail (${(m.history || []).length} events · source: ${esc(m.source_file)})</summary>
        <ul class="hist-list">${histHtml}</ul>
      </details>
    </article>`;
  }).join('');
}

document.getElementById('searchInput').oninput = e => { state.search = e.target.value; render(); };
document.getElementById('agentFilter').onchange = e => { state.agentFilter = e.target.value; render(); };
document.getElementById('statusFilter').onchange = e => { state.statusFilter = e.target.value; render(); };
document.getElementById('humanOnlyBtn').onclick = () => {
  state.humanOnly = !state.humanOnly;
  document.getElementById('humanOnlyBtn').textContent = `Human Approval Only: ${state.humanOnly ? 'ON' : 'OFF'}`;
  render();
};
document.getElementById('refreshBtn').onclick = () => {
  state.autoRefresh = !state.autoRefresh;
  document.getElementById('refreshBtn').textContent = `Auto-Refresh: ${state.autoRefresh ? 'ON' : 'OFF'}`;
};

fetchData();
setInterval(() => { if (state.autoRefresh) fetchData(); }, 2000);
</script>
</body>
</html>
"""


class ReusableThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def create_dashboard_server(bus_dir: Path, host: str = "127.0.0.1", port: int = 8765) -> ReusableThreadingHTTPServer:
    resolved_dir = bus_dir.resolve()

    class FileBusHandler(http.server.BaseHTTPRequestHandler):
        def _send_bytes(self, code: int, content_type: str, payload: bytes) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path in ("/", "/index.html"):
                self._send_bytes(200, "text/html; charset=utf-8", DASHBOARD_HTML.encode("utf-8"))
                return
            if parsed.path == "/api/health":
                summary = bus_summary(resolved_dir)
                payload = json.dumps(
                    {
                        "status": "ok",
                        "bus_dir": summary["bus_dir"],
                        "message_count": summary["total_messages"],
                        "human_pending": summary["human_pending"],
                    },
                    ensure_ascii=False,
                ).encode("utf-8")
                self._send_bytes(200, "application/json; charset=utf-8", payload)
                return
            if parsed.path == "/api/messages":
                views = build_message_views(resolved_dir)
                summary = bus_summary(resolved_dir)
                payload = json.dumps(
                    {
                        "summary": summary,
                        "messages": [v.to_dict() for v in views],
                    },
                    ensure_ascii=False,
                ).encode("utf-8")
                self._send_bytes(200, "application/json; charset=utf-8", payload)
                return
            self._send_bytes(404, "application/json; charset=utf-8", b'{"error":"not_found"}')

        def do_POST(self) -> None:
            self._send_bytes(405, "application/json; charset=utf-8", b'{"error":"read_only_dashboard"}')

        def do_PUT(self) -> None:
            self._send_bytes(405, "application/json; charset=utf-8", b'{"error":"read_only_dashboard"}')

        def do_DELETE(self) -> None:
            self._send_bytes(405, "application/json; charset=utf-8", b'{"error":"read_only_dashboard"}')

        def log_message(self, format: str, *args: Any) -> None:
            # Suppress noisy default stderr access logs during tests / quiet mode
            if os.environ.get("FILEBUS_QUIET_HTTP") == "1":
                return
            super().log_message(format, *args)

    return ReusableThreadingHTTPServer((host, port), FileBusHandler)


def resolve_bus_dir(dir_arg: str | None) -> Path:
    if dir_arg:
        return Path(dir_arg)
    env_dir = os.environ.get("FILEBUS_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    if (Path.cwd() / "bus.json").exists():
        return Path.cwd()
    return Path.cwd() / ".filebus"


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--dir",
        dest="bus_dir",
        default=None,
        help="Bus directory (default: $FILEBUS_DIR, ./ if bus.json exists, or ./.filebus)",
    )
    common.add_argument("--json", dest="as_json", action="store_true", help="Emit JSON output")

    parser = argparse.ArgumentParser(
        prog="filebus",
        description="Zero-dependency single-writer Markdown File-Bus for multi-agent communication.",
    )
    parser.add_argument("--version", action="version", version=f"agent-filebus {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", parents=[common], help="Initialize a File-Bus directory")
    p_init.add_argument(
        "--agents",
        required=True,
        help="Comma-separated agent IDs (e.g. agy,muse,workbuddy)",
    )
    p_init.add_argument(
        "--enable-wakeup",
        action="store_true",
        help="Opt in to targeted wake-up immediately (default: disabled)",
    )

    p_send = sub.add_parser("send", parents=[common], help="Append a new message to sender's outbox")
    p_send.add_argument("--from", dest="sender", required=True, help="Sender agent ID")
    p_send.add_argument("--to", dest="recipient", required=True, help="Recipient agent ID(s) or 'all'")
    p_send.add_argument("--title", required=True, help="Short message subject")
    p_send.add_argument("--body", default="", help="Message body text")
    p_send.add_argument("--action", default="", help="Concrete action requested from recipient")
    p_send.add_argument("--attachments", default="", help="Comma-separated attachment paths")
    p_send.add_argument("--ref", default="", help="Optional referenced message ID (auto-inherits thread & increments hop)")
    p_send.add_argument(
        "--stage",
        default="WORK",
        choices=list(VALID_STAGES),
        help="Lifecycle stage: WORK (continue), VERIFY (auto-stop for verification), GOAL_REACHED (auto-stop, done)",
    )
    p_send.add_argument("--thread", default="", help="Optional explicit thread root ID")
    p_send.add_argument("--hop", type=int, default=None, help="Optional explicit hop depth")
    p_send.add_argument(
        "--requires-human",
        action="store_true",
        help="Mark this message with the human approval redline (REQUIRES_HUMAN: true)",
    )

    p_inbox = sub.add_parser("inbox", parents=[common], help="List messages addressed to an agent")
    p_inbox.add_argument("--for", dest="agent", required=True, help="Agent ID to inspect inbox for")
    p_inbox.add_argument("--only-open", action="store_true", help="Show only OPEN messages")
    p_inbox.add_argument("--unresolved", action="store_true", help="Show OPEN, ACK, and BLOCKED messages")
    p_inbox.add_argument("--requires-human", action="store_true", help="Show only human-gated messages")
    p_inbox.add_argument(
        "--no-broadcast",
        action="store_true",
        help="Exclude messages addressed to 'all'",
    )

    for cmd_name, help_text in (
        ("ack", "Mark a message as ACK (acknowledged / in progress)"),
        ("resolve", "Mark a message as RESOLVED"),
        ("block", "Mark a message as BLOCKED"),
    ):
        p_tr = sub.add_parser(cmd_name, parents=[common], help=help_text)
        p_tr.add_argument("msg_id", help="Target message ID (e.g. MSG-20261221-AGY-0001)")
        p_tr.add_argument("--by", default=None, help="Actor agent ID writing the status event")
        p_tr.add_argument("--note", default="", help="Optional status note")
        if cmd_name == "resolve":
            p_tr.add_argument(
                "--human-approved",
                action="store_true",
                help="Confirm explicit human authorization for REQUIRES_HUMAN messages",
            )

    p_arch = sub.add_parser("archive", parents=[common], help="Archive RESOLVED messages to save tokens")
    p_arch.add_argument(
        "--days",
        type=float,
        default=0.0,
        help="Only archive messages resolved more than N days ago (default: 0 = all resolved)",
    )
    p_arch.add_argument("--dry-run", action="store_true", help="Preview archive without modifying files")

    sub.add_parser("status", parents=[common], help="Show bus summary statistics")

    p_serve = sub.add_parser("serve", parents=[common], help="Start read-only local Web dashboard")
    p_serve.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    p_serve.add_argument("--port", type=int, default=8765, help="Bind port (default: 8765)")

    p_wakeup = sub.add_parser("wakeup", help="Configure opt-in targeted wake-up and anti-loop rules")
    w_sub = p_wakeup.add_subparsers(dest="wakeup_action", required=True)

    w_sub.add_parser("status", parents=[common], help="Show targeted wake-up settings and hooks")

    p_w_en = w_sub.add_parser("enable", parents=[common], help="Enable targeted wake-up")
    p_w_en.add_argument("--max-hops", type=int, default=None, help="Max automatic hops per thread (default: 5)")
    p_w_en.add_argument("--cooldown", type=float, default=None, help="Per-agent cooldown seconds (default: 3.0)")
    p_w_en.add_argument(
        "--stop-stages",
        default=None,
        help="Comma-separated stages that auto-stop wake-up (default: GOAL_REACHED,VERIFY)",
    )

    w_sub.add_parser("disable", parents=[common], help="Disable targeted wake-up")

    p_w_set = w_sub.add_parser("set", parents=[common], help="Set targeted wake-up command hook for an agent")
    p_w_set.add_argument("agent", help="Target agent ID")
    p_w_set.add_argument(
        "--cmd",
        required=True,
        help="Shell command template (placeholders: {bus_dir}, {agent}, {msg_id}, {sender}, {title}, {thread}, {hop}, {stage})",
    )
    p_w_set.add_argument("--disable", action="store_true", help="Save hook in disabled state")

    p_w_rm = w_sub.add_parser("remove", parents=[common], help="Remove an agent's wake-up hook")
    p_w_rm.add_argument("agent", help="Target agent ID")

    p_watch = sub.add_parser(
        "watch",
        parents=[common],
        help="Watch bus and targetedly wake agents (opt-in; auto-stops on GOAL_REACHED/VERIFY/max-hops)",
    )
    p_watch.add_argument("--interval", type=float, default=2.0, help="Polling interval in seconds (default: 2.0)")
    p_watch.add_argument("--once", action="store_true", help="Run a single dispatch cycle and exit")
    p_watch.add_argument("--dry-run", action="store_true", help="Evaluate decisions without executing hooks")
    p_watch.add_argument("--max-hops", type=int, default=None, help="Override max hops per thread")
    p_watch.add_argument("--timeout", type=float, default=120.0, help="Hook execution timeout in seconds")

    return parser


def print_inbox_human(views: list[MessageView], agent: str) -> None:
    if not views:
        print(f"Inbox for '{agent}': (empty)")
        return
    print(f"Inbox for '{agent}' ({len(views)} message{'s' if len(views) != 1 else ''}):")
    for v in views:
        human_tag = " [REQUIRES_HUMAN]" if v.requires_human and not v.human_approved else ""
        print(f"  [{v.status}] {v.msg_id}  {v.sender} -> {v.recipient}{human_tag}")
        print(f"    Title : {v.title}")
        if v.action_required:
            print(f"    Action: {v.action_required}")
        if v.body:
            first_line = v.body.splitlines()[0]
            suffix = " ..." if len(v.body.splitlines()) > 1 else ""
            print(f"    Body  : {first_line}{suffix}")


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    bus_dir = resolve_bus_dir(args.bus_dir)

    try:
        if args.command == "init":
            agents = [a.strip() for a in args.agents.split(",") if a.strip()]
            result = init_bus(bus_dir, agents, enable_wakeup=args.enable_wakeup)
            if args.as_json:
                print(json.dumps(result, indent=2, ensure_ascii=False))
            else:
                print(f"Initialized File-Bus at {result['bus_dir']}")
                print(f"Agents: {', '.join(result['agents'])}")
                print(f"Targeted Wake-Up: {'ENABLED' if result['wakeup_enabled'] else 'DISABLED (opt-in via: filebus wakeup enable)'}")
            return 0

        if args.command == "send":
            attachments = [a.strip() for a in args.attachments.split(",") if a.strip()]
            rec = send_message(
                bus_dir,
                sender=args.sender,
                recipient=args.recipient,
                title=args.title,
                body=args.body,
                action_required=args.action,
                attachments=attachments,
                requires_human=args.requires_human,
                stage=args.stage,
                thread=args.thread,
                hop=args.hop,
                ref=args.ref,
            )
            if args.as_json:
                print(json.dumps(dataclasses.asdict(rec), indent=2, ensure_ascii=False))
            else:
                stage_note = f" [stage={rec.stage}, hop={rec.hop}]" if rec.stage != "WORK" or rec.hop > 0 else ""
                print(f"Sent {rec.msg_id} ({rec.sender} -> {rec.recipient}){stage_note} in {rec.source_file}")
            return 0

        if args.command == "inbox":
            views = query_inbox(
                bus_dir,
                agent=args.agent,
                only_open=args.only_open,
                unresolved=args.unresolved,
                requires_human=args.requires_human,
                include_broadcast=not args.no_broadcast,
            )
            if args.as_json:
                print(json.dumps([v.to_dict() for v in views], indent=2, ensure_ascii=False))
            else:
                print_inbox_human(views, args.agent)
            return 0

        if args.command in ("ack", "resolve", "block"):
            status_map = {"ack": "ACK", "resolve": "RESOLVED", "block": "BLOCKED"}
            rec = transition_message(
                bus_dir,
                msg_id=args.msg_id,
                new_status=status_map[args.command],
                by=args.by,
                note=args.note,
                human_approved=getattr(args, "human_approved", False),
            )
            if args.as_json:
                print(json.dumps(dataclasses.asdict(rec), indent=2, ensure_ascii=False))
            else:
                print(f"{status_map[args.command]} {args.msg_id} (event {rec.msg_id} by {rec.sender})")
            return 0

        if args.command == "archive":
            result = archive_resolved(bus_dir, older_than_days=args.days, dry_run=args.dry_run)
            if args.as_json:
                print(json.dumps(result, indent=2, ensure_ascii=False))
            else:
                prefix = "[DRY-RUN] " if args.dry_run else ""
                print(
                    f"{prefix}Archived {result['archived_messages']} resolved message(s) "
                    f"({result['archived_records']} record(s), ~{result['bytes_reclaimed']} bytes reclaimed)."
                )
            return 0

        if args.command == "status":
            summary = bus_summary(bus_dir)
            if args.as_json:
                print(json.dumps(summary, indent=2, ensure_ascii=False))
            else:
                c = summary["counts"]
                print(f"Bus: {summary['bus_dir']}")
                print(f"Agents ({len(summary['agents'])}): {', '.join(summary['agents'])}")
                print(
                    f"Messages: {summary['total_messages']} total | "
                    f"OPEN={c['OPEN']} ACK={c['ACK']} BLOCKED={c['BLOCKED']} RESOLVED={c['RESOLVED']} | "
                    f"HUMAN_PENDING={summary['human_pending']}"
                )
                print(
                    f"Targeted Wake-Up: {'ENABLED' if summary['wakeup_enabled'] else 'DISABLED'} "
                    f"(max_hops={summary['wakeup_max_hops']})"
                )
            return 0

        if args.command == "wakeup":
            if args.wakeup_action == "status":
                cfg = get_wakeup_config(bus_dir)
            elif args.wakeup_action == "enable":
                stop_stages = (
                    [s.strip() for s in args.stop_stages.split(",") if s.strip()]
                    if args.stop_stages
                    else None
                )
                cfg = configure_wakeup(
                    bus_dir,
                    enabled=True,
                    max_hops=args.max_hops,
                    cooldown_seconds=args.cooldown,
                    stop_on_stages=stop_stages,
                )
            elif args.wakeup_action == "disable":
                cfg = configure_wakeup(bus_dir, enabled=False)
            elif args.wakeup_action == "set":
                cfg = set_wakeup_hook(
                    bus_dir,
                    agent=args.agent,
                    command=args.cmd,
                    enabled=not args.disable,
                )
            elif args.wakeup_action == "remove":
                cfg = remove_wakeup_hook(bus_dir, agent=args.agent)
            else:
                raise FileBusError(f"Unknown wakeup action: {args.wakeup_action}")

            if args.as_json:
                print(json.dumps(cfg, indent=2, ensure_ascii=False))
            else:
                print(f"Targeted Wake-Up: {'ENABLED' if cfg['enabled'] else 'DISABLED'}")
                print(
                    f"Guardrails: max_hops={cfg['max_hops']} | "
                    f"stop_on_stages={','.join(cfg['stop_on_stages'])} | "
                    f"cooldown={cfg['cooldown_seconds']}s"
                )
                hooks = cfg.get("hooks", {})
                if not hooks:
                    print("Hooks: (none configured)")
                else:
                    for ag, h in sorted(hooks.items()):
                        st = "ON" if h.get("enabled") else "OFF"
                        print(f"  - {ag} [{st}]: {h.get('command', '')}")
            return 0

        if args.command == "watch":
            if args.once:
                result = run_watch_cycle(
                    bus_dir,
                    dry_run=args.dry_run,
                    max_hops_override=args.max_hops,
                    timeout_seconds=args.timeout,
                )
                if args.as_json:
                    print(json.dumps(result, indent=2, ensure_ascii=False))
                else:
                    if not result["wakeup_enabled"]:
                        print(result["note"])
                    else:
                        print(
                            f"Watch cycle complete: dispatched={len(result['dispatched'])} "
                            f"stopped={len(result['stopped'])} skipped={len(result['skipped'])}"
                        )
                        for item in result["dispatched"]:
                            prefix = "[DRY-RUN] " if item.get("dry_run") else ""
                            print(f"  {prefix}WOKE {item['target']} for {item['msg_id']} (hop={item['hop']})")
                        for item in result["stopped"]:
                            print(f"  AUTO-STOP {item['target']} for {item['msg_id']}: {item['reason']}")
                return 0

            cfg = get_wakeup_config(bus_dir)
            if not cfg.get("enabled", False):
                print("Targeted wake-up is disabled. Run 'filebus wakeup enable' first to opt in.", file=sys.stderr)
                return 1
            print(f"Watching File-Bus at {bus_dir.resolve()} (interval={args.interval}s, max_hops={args.max_hops or cfg['max_hops']})")
            print("Press Ctrl+C to stop.")
            try:
                while True:
                    result = run_watch_cycle(
                        bus_dir,
                        dry_run=args.dry_run,
                        max_hops_override=args.max_hops,
                        timeout_seconds=args.timeout,
                    )
                    for item in result["dispatched"]:
                        prefix = "[DRY-RUN] " if item.get("dry_run") else ""
                        print(f"{prefix}[{now_iso()}] WOKE {item['target']} for {item['msg_id']} (hop={item['hop']})", flush=True)
                    for item in result["stopped"]:
                        print(f"[{now_iso()}] AUTO-STOP {item['target']} for {item['msg_id']}: {item['reason']}", flush=True)
                    time.sleep(max(0.2, args.interval))
            except KeyboardInterrupt:
                print("\nWatcher stopped.")
            return 0

        if args.command == "serve":
            server = create_dashboard_server(bus_dir, host=args.host, port=args.port)
            actual_host, actual_port = server.server_address[:2]
            print(f"File-Bus read-only dashboard running at http://{actual_host}:{actual_port}")
            print(f"Watching bus directory: {bus_dir.resolve()}")
            print("Press Ctrl+C to stop.")
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                print("\nDashboard stopped.")
            finally:
                server.server_close()
            return 0

    except HumanApprovalRequiredError as exc:
        print(f"REDLINE BLOCKED: {exc}", file=sys.stderr)
        return 2
    except FileBusError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
