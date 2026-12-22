#!/usr/bin/env python3
"""Deterministic unit & integration tests for agent-filebus (stdlib unittest, pytest-compatible)."""

from __future__ import annotations

import concurrent.futures
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import filebus  # noqa: E402


class TestFileBusCore(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.bus_dir = Path(self._tmp.name) / "bus"
        filebus.init_bus(self.bus_dir, ["agy", "muse", "workbuddy"])

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_init_creates_expected_files_and_protocol(self) -> None:
        self.assertTrue((self.bus_dir / "bus.json").exists())
        self.assertTrue((self.bus_dir / "PROTOCOL.md").exists())
        self.assertTrue((self.bus_dir / "archive").is_dir())
        for agent in ("agy", "muse", "workbuddy", "human"):
            self.assertTrue((self.bus_dir / f"outbox_{agent}.md").exists())

        manifest = json.loads((self.bus_dir / "bus.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["protocol_version"], filebus.PROTOCOL_VERSION)
        self.assertIn("agy", manifest["agents"])
        self.assertIn("human", manifest["agents"])

    def test_agent_name_validation_blocks_path_traversal(self) -> None:
        for bad in ("../evil", "agy/sub", "A G Y", "", "a" * 40, "agy\\x"):
            with self.assertRaises(filebus.FileBusError):
                filebus.validate_agent_name(bad)

    def test_send_and_monotonic_ids_per_agent(self) -> None:
        r1 = filebus.send_message(
            self.bus_dir,
            sender="agy",
            recipient="muse",
            title="Design API",
            body="Please draft OpenAPI schema.",
            action_required="Reply with spec path",
            attachments=["docs/api.md", "src/app.py"],
        )
        r2 = filebus.send_message(
            self.bus_dir,
            sender="agy",
            recipient="workbuddy",
            title="Prep release notes",
            body="Collect PR titles.",
        )
        r3 = filebus.send_message(
            self.bus_dir,
            sender="muse",
            recipient="agy",
            title="Schema draft ready",
            body="Uploaded draft.",
        )

        self.assertTrue(r1.msg_id.endswith("-AGY-0001"))
        self.assertTrue(r2.msg_id.endswith("-AGY-0002"))
        self.assertTrue(r3.msg_id.endswith("-MUSE-0001"))

        views = filebus.build_message_views(self.bus_dir)
        self.assertEqual(len(views), 3)
        v1 = next(v for v in views if v.msg_id == r1.msg_id)
        self.assertEqual(v1.attachments, ["docs/api.md", "src/app.py"])
        self.assertEqual(v1.action_required, "Reply with spec path")
        self.assertEqual(v1.status, "OPEN")

    def test_single_writer_state_machine_transitions(self) -> None:
        msg = filebus.send_message(
            self.bus_dir,
            sender="agy",
            recipient="muse",
            title="Review PR #42",
            body="Check error handling.",
        )
        agy_before = (self.bus_dir / "outbox_agy.md").read_text(encoding="utf-8")

        evt_ack = filebus.transition_message(
            self.bus_dir, msg_id=msg.msg_id, new_status="ACK", by="muse", note="Reviewing now"
        )
        evt_blk = filebus.transition_message(
            self.bus_dir, msg_id=msg.msg_id, new_status="BLOCKED", by="muse", note="Need env var"
        )
        evt_res = filebus.transition_message(
            self.bus_dir, msg_id=msg.msg_id, new_status="RESOLVED", by="muse", note="LGTM"
        )

        # Single-writer invariant: outbox_agy.md was NEVER modified by muse's transitions
        agy_after = (self.bus_dir / "outbox_agy.md").read_text(encoding="utf-8")
        self.assertEqual(agy_before, agy_after)
        self.assertEqual(evt_ack.source_file, "outbox_muse.md")
        self.assertEqual(evt_blk.source_file, "outbox_muse.md")
        self.assertEqual(evt_res.source_file, "outbox_muse.md")

        views = {v.msg_id: v for v in filebus.build_message_views(self.bus_dir)}
        view = views[msg.msg_id]
        self.assertEqual(view.status, "RESOLVED")
        self.assertEqual([h["status"] for h in view.history], ["OPEN", "ACK", "BLOCKED", "RESOLVED"])

    def test_requires_human_redline_enforcement(self) -> None:
        msg = filebus.send_message(
            self.bus_dir,
            sender="agy",
            recipient="workbuddy",
            title="Publish package to PyPI",
            body="Version 0.1.0 ready.",
            requires_human=True,
        )

        # Agent cannot resolve without human approval
        with self.assertRaises(filebus.HumanApprovalRequiredError):
            filebus.transition_message(
                self.bus_dir, msg_id=msg.msg_id, new_status="RESOLVED", by="workbuddy"
            )

        # Agent CAN ack or block
        filebus.transition_message(
            self.bus_dir, msg_id=msg.msg_id, new_status="ACK", by="workbuddy", note="Awaiting human"
        )
        summary = filebus.bus_summary(self.bus_dir)
        self.assertEqual(summary["human_pending"], 1)

        # Resolving with --human-approved succeeds and records approval
        filebus.transition_message(
            self.bus_dir,
            msg_id=msg.msg_id,
            new_status="RESOLVED",
            by="workbuddy",
            note="Approved by maintainer",
            human_approved=True,
        )
        view = filebus.build_message_views(self.bus_dir)[0]
        self.assertEqual(view.status, "RESOLVED")
        self.assertTrue(view.human_approved)
        self.assertEqual(filebus.bus_summary(self.bus_dir)["human_pending"], 0)

    def test_inbox_filtering_and_broadcast(self) -> None:
        m_open = filebus.send_message(
            self.bus_dir, sender="agy", recipient="muse", title="Task A", body="Open"
        )
        m_ack = filebus.send_message(
            self.bus_dir, sender="agy", recipient="muse", title="Task B", body="Acked"
        )
        filebus.transition_message(self.bus_dir, msg_id=m_ack.msg_id, new_status="ACK", by="muse")
        m_all = filebus.send_message(
            self.bus_dir, sender="workbuddy", recipient="all", title="Standup", body="Broadcast"
        )
        filebus.send_message(
            self.bus_dir, sender="muse", recipient="agy", title="Other", body="Not for muse"
        )

        all_for_muse = filebus.query_inbox(self.bus_dir, agent="muse")
        self.assertEqual({m.msg_id for m in all_for_muse}, {m_open.msg_id, m_ack.msg_id, m_all.msg_id})

        only_open = filebus.query_inbox(self.bus_dir, agent="muse", only_open=True)
        self.assertEqual({m.msg_id for m in only_open}, {m_open.msg_id, m_all.msg_id})

        no_broadcast = filebus.query_inbox(self.bus_dir, agent="muse", include_broadcast=False)
        self.assertEqual({m.msg_id for m in no_broadcast}, {m_open.msg_id, m_ack.msg_id})

    def test_archive_moves_resolved_and_preserves_active(self) -> None:
        m_done = filebus.send_message(
            self.bus_dir, sender="agy", recipient="muse", title="Finished task", body="Done body"
        )
        filebus.transition_message(self.bus_dir, msg_id=m_done.msg_id, new_status="ACK", by="muse")
        filebus.transition_message(self.bus_dir, msg_id=m_done.msg_id, new_status="RESOLVED", by="muse")

        m_keep = filebus.send_message(
            self.bus_dir, sender="agy", recipient="muse", title="Active task", body="Still open"
        )

        # Dry run changes nothing
        dry = filebus.archive_resolved(self.bus_dir, dry_run=True)
        self.assertEqual(dry["archived_messages"], 1)
        self.assertEqual(len(filebus.build_message_views(self.bus_dir)), 2)

        # Actual archive
        res = filebus.archive_resolved(self.bus_dir, dry_run=False)
        self.assertEqual(res["archived_messages"], 1)
        self.assertEqual(res["archived_records"], 3)  # 1 MESSAGE + 2 STATUS events

        remaining = filebus.build_message_views(self.bus_dir)
        self.assertEqual([v.msg_id for v in remaining], [m_keep.msg_id])

        # Verify archive files exist and contain archived records
        archive_files = list((self.bus_dir / "archive").glob("*/outbox_*.md"))
        self.assertGreaterEqual(len(archive_files), 2)

        # Idempotent second run
        res2 = filebus.archive_resolved(self.bus_dir)
        self.assertEqual(res2["archived_messages"], 0)

        # Next ID for agy still increments past archived sequence (0001, 0002 -> 0003)
        m_next = filebus.send_message(
            self.bus_dir, sender="agy", recipient="muse", title="Post-archive", body="Check ID"
        )
        self.assertTrue(m_next.msg_id.endswith("-AGY-0003"))

    def test_concurrent_sends_multi_and_same_agent(self) -> None:
        total_per_agent = 12
        agents = ["agy", "muse", "workbuddy"]

        def worker(agent: str, idx: int) -> str:
            rec = filebus.send_message(
                self.bus_dir,
                sender=agent,
                recipient="all",
                title=f"Concurrent {agent} #{idx}",
                body=f"Payload from {agent} index {idx}",
            )
            return rec.msg_id

        ids: list[str] = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=9) as pool:
            futures = [
                pool.submit(worker, agent, i)
                for agent in agents
                for i in range(total_per_agent)
            ]
            for f in concurrent.futures.as_completed(futures):
                ids.append(f.result())

        expected_total = len(agents) * total_per_agent
        self.assertEqual(len(ids), expected_total)
        self.assertEqual(len(set(ids)), expected_total)  # Zero duplicate IDs

        views = filebus.build_message_views(self.bus_dir)
        self.assertEqual(len(views), expected_total)

    def test_fallback_handwritten_markdown_parsing(self) -> None:
        handwritten = (
            "# Manual outbox\n\n"
            "## [MSG-20261221-WEB-0001] Manual note from web agent\n"
            "- **Timestamp**: `2026-12-21T23:50:00+08:00`\n"
            "- **From**: `web`\n"
            "- **To**: `agy`\n"
            "- **Type**: `MESSAGE`\n"
            "- **Status**: `OPEN`\n"
            "- **Requires-Human**: `false`\n\n"
            "Hello without Python CLI!\n"
        )
        (self.bus_dir / "outbox_web.md").write_text(handwritten, encoding="utf-8")
        inbox = filebus.query_inbox(self.bus_dir, agent="agy", only_open=True)
        self.assertEqual(len(inbox), 1)
        self.assertEqual(inbox[0].msg_id, "MSG-20261221-WEB-0001")
        self.assertIn("Hello without Python CLI!", inbox[0].body)


class TestDashboardAndCLI(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.bus_dir = Path(self._tmp.name) / "bus"
        filebus.init_bus(self.bus_dir, ["agy", "muse"])
        self.m1 = filebus.send_message(
            self.bus_dir,
            sender="agy",
            recipient="muse",
            title="Check dashboard",
            body="Live timeline test.",
            requires_human=True,
        )
        self.prev_quiet = os.environ.get("FILEBUS_QUIET_HTTP")
        os.environ["FILEBUS_QUIET_HTTP"] = "1"
        self.server = filebus.create_dashboard_server(self.bus_dir, host="127.0.0.1", port=0)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        if self.prev_quiet is None:
            os.environ.pop("FILEBUS_QUIET_HTTP", None)
        else:
            os.environ["FILEBUS_QUIET_HTTP"] = self.prev_quiet
        self._tmp.cleanup()

    def test_dashboard_endpoints_and_readonly_guard(self) -> None:
        base = f"http://127.0.0.1:{self.port}"

        with urllib.request.urlopen(f"{base}/") as resp:
            self.assertEqual(resp.status, 200)
            html_body = resp.read().decode("utf-8")
            self.assertIn("agent-filebus", html_body)
            self.assertIn("READ-ONLY TIMELINE", html_body)

        with urllib.request.urlopen(f"{base}/api/health") as resp:
            self.assertEqual(resp.status, 200)
            health = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(health["status"], "ok")
            self.assertEqual(health["message_count"], 1)
            self.assertEqual(health["human_pending"], 1)

        with urllib.request.urlopen(f"{base}/api/messages") as resp:
            self.assertEqual(resp.status, 200)
            data = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(len(data["messages"]), 1)
            self.assertEqual(data["messages"][0]["msg_id"], self.m1.msg_id)
            self.assertTrue(data["messages"][0]["requires_human"])

        # POST must be rejected (read-only)
        req = urllib.request.Request(f"{base}/api/messages", data=b"{}", method="POST")
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req)
        self.assertEqual(ctx.exception.code, 405)

    def test_cli_end_to_end_subprocess(self) -> None:
        cli_bus = Path(self._tmp.name) / "cli_bus"
        script = str(ROOT / "filebus.py")

        def run_cli(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [sys.executable, script, *args, "--dir", str(cli_bus)],
                capture_output=True,
                text=True,
                check=check,
            )

        run_cli("init", "--agents", "agy,muse,workbuddy")
        sent = run_cli(
            "send",
            "--from",
            "agy",
            "--to",
            "muse",
            "--title",
            "CLI test",
            "--body",
            "End-to-end check",
            "--requires-human",
            "--json",
        )
        msg_id = json.loads(sent.stdout)["msg_id"]

        inbox = run_cli("inbox", "--for", "muse", "--only-open", "--json")
        items = json.loads(inbox.stdout)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["msg_id"], msg_id)

        run_cli("ack", msg_id, "--by", "muse")

        # Resolve without human approval must exit with code 2
        blocked = run_cli("resolve", msg_id, "--by", "muse", check=False)
        self.assertEqual(blocked.returncode, 2)
        self.assertIn("REDLINE BLOCKED", blocked.stderr)

        # Resolve with --human-approved succeeds
        run_cli("resolve", msg_id, "--by", "muse", "--human-approved")

        arch = run_cli("archive", "--json")
        self.assertEqual(json.loads(arch.stdout)["archived_messages"], 1)


class TestWakeupAndAutoStop(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.bus_dir = Path(self._tmp.name) / "bus"
        filebus.init_bus(self.bus_dir, ["agy", "muse", "workbuddy"])
        self.log_file = Path(self._tmp.name) / "wakeup_log.txt"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _hook_cmd(self) -> str:
        # Cross-platform deterministic hook that appends agent:msg_id:hop:stage to log_file
        py = sys.executable.replace("\\", "/")
        log = str(self.log_file).replace("\\", "/")
        return (
            f'"{py}" -c "import os; open(\'{log}\', \'a\', encoding=\'utf-8\').write('
            f'os.environ[\'FILEBUS_AGENT\'] + \':\' + os.environ[\'FILEBUS_MSG_ID\'] + '
            f'\':\' + os.environ[\'FILEBUS_HOP\'] + \':\' + os.environ[\'FILEBUS_STAGE\'] + \'\\n\')"'
        )

    def test_wakeup_is_disabled_by_default_until_opted_in(self) -> None:
        cfg = filebus.get_wakeup_config(self.bus_dir)
        self.assertFalse(cfg["enabled"])

        filebus.set_wakeup_hook(self.bus_dir, agent="muse", command=self._hook_cmd())
        filebus.send_message(
            self.bus_dir, sender="agy", recipient="muse", title="Should not wake yet", body="Test"
        )
        res = filebus.run_watch_cycle(self.bus_dir)
        self.assertFalse(res["wakeup_enabled"])
        self.assertEqual(res["dispatched"], [])
        self.assertFalse(self.log_file.exists())

    def test_targeted_wakeup_dispatches_once_idempotently(self) -> None:
        filebus.configure_wakeup(self.bus_dir, enabled=True, cooldown_seconds=0.0)
        filebus.set_wakeup_hook(self.bus_dir, agent="muse", command=self._hook_cmd())

        msg = filebus.send_message(
            self.bus_dir, sender="agy", recipient="muse", title="Run analysis", body="Go"
        )
        # Send another message addressed to workbuddy (no hook configured) -> must not wake muse
        filebus.send_message(
            self.bus_dir, sender="agy", recipient="workbuddy", title="Other", body="Ignore"
        )

        res1 = filebus.run_watch_cycle(self.bus_dir)
        self.assertEqual(len(res1["dispatched"]), 1)
        self.assertEqual(res1["dispatched"][0]["target"], "muse")
        self.assertEqual(res1["dispatched"][0]["msg_id"], msg.msg_id)
        self.assertEqual(res1["dispatched"][0]["returncode"], 0)

        # Second cycle is idempotent: same message must NOT trigger again
        res2 = filebus.run_watch_cycle(self.bus_dir)
        self.assertEqual(res2["dispatched"], [])

        lines = self.log_file.read_text(encoding="utf-8").strip().splitlines()
        self.assertEqual(lines, [f"muse:{msg.msg_id}:0:WORK"])

    def test_auto_stop_on_verify_goal_reached_and_requires_human(self) -> None:
        filebus.configure_wakeup(self.bus_dir, enabled=True, cooldown_seconds=0.0)
        filebus.set_wakeup_hook(self.bus_dir, agent="muse", command=self._hook_cmd())

        m_verify = filebus.send_message(
            self.bus_dir,
            sender="agy",
            recipient="muse",
            title="Checkpoint reached",
            stage="VERIFY",
        )
        m_goal = filebus.send_message(
            self.bus_dir,
            sender="agy",
            recipient="muse",
            title="All criteria done",
            stage="GOAL_REACHED",
        )
        m_human = filebus.send_message(
            self.bus_dir,
            sender="agy",
            recipient="muse",
            title="Deploy prod",
            requires_human=True,
        )

        res = filebus.run_watch_cycle(self.bus_dir)
        self.assertEqual(res["dispatched"], [])
        self.assertFalse(self.log_file.exists())

        reasons = {item["msg_id"]: item["reason"] for item in res["stopped"]}
        self.assertEqual(reasons[m_verify.msg_id], "STOPPED_VERIFY")
        self.assertEqual(reasons[m_goal.msg_id], "STOPPED_GOAL_REACHED")
        self.assertEqual(reasons[m_human.msg_id], "SKIPPED_REQUIRES_HUMAN")

    def test_max_hops_anti_loop_circuit_breaker(self) -> None:
        filebus.configure_wakeup(self.bus_dir, enabled=True, max_hops=2, cooldown_seconds=0.0)
        filebus.set_wakeup_hook(self.bus_dir, agent="muse", command=self._hook_cmd())
        filebus.set_wakeup_hook(self.bus_dir, agent="agy", command=self._hook_cmd())

        # Hop 0: agy -> muse (allowed)
        m0 = filebus.send_message(
            self.bus_dir, sender="agy", recipient="muse", title="Ping 0"
        )
        r0 = filebus.run_watch_cycle(self.bus_dir)
        self.assertEqual(len(r0["dispatched"]), 1)
        self.assertEqual(m0.hop, 0)

        # Hop 1: muse -> agy replying to m0 (auto-inherits thread, hop=1, allowed)
        m1 = filebus.send_message(
            self.bus_dir, sender="muse", recipient="agy", title="Pong 1", ref=m0.msg_id
        )
        self.assertEqual(m1.thread, m0.msg_id)
        self.assertEqual(m1.hop, 1)
        r1 = filebus.run_watch_cycle(self.bus_dir)
        self.assertEqual(len(r1["dispatched"]), 1)

        # Hop 2: agy -> muse replying to m1 (hop=2 >= max_hops=2 -> AUTO-STOP!)
        m2 = filebus.send_message(
            self.bus_dir, sender="agy", recipient="muse", title="Ping 2", ref=m1.msg_id
        )
        self.assertEqual(m2.thread, m0.msg_id)
        self.assertEqual(m2.hop, 2)
        r2 = filebus.run_watch_cycle(self.bus_dir)
        self.assertEqual(r2["dispatched"], [])
        self.assertEqual(len(r2["stopped"]), 1)
        self.assertEqual(r2["stopped"][0]["reason"], "STOPPED_MAX_HOPS")

    def test_cli_wakeup_toggle_and_watch_once(self) -> None:
        cli_bus = Path(self._tmp.name) / "cli_wake"
        script = str(ROOT / "filebus.py")

        def run_cli(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [sys.executable, script, *args, "--dir", str(cli_bus)],
                capture_output=True,
                text=True,
                check=True,
            )

        run_cli("init", "--agents", "agy,muse")
        st0 = json.loads(run_cli("wakeup", "status", "--json").stdout)
        self.assertFalse(st0["enabled"])

        run_cli("wakeup", "enable", "--max-hops", "3", "--cooldown", "0")
        run_cli("wakeup", "set", "muse", "--cmd", self._hook_cmd())
        run_cli(
            "send",
            "--from",
            "agy",
            "--to",
            "muse",
            "--title",
            "CLI wake",
            "--stage",
            "WORK",
        )
        run_cli(
            "send",
            "--from",
            "agy",
            "--to",
            "muse",
            "--title",
            "CLI done",
            "--stage",
            "GOAL_REACHED",
        )

        w_out = json.loads(run_cli("watch", "--once", "--json").stdout)
        self.assertTrue(w_out["wakeup_enabled"])
        self.assertEqual(len(w_out["dispatched"]), 1)
        self.assertEqual(len(w_out["stopped"]), 1)
        self.assertEqual(w_out["stopped"][0]["reason"], "STOPPED_GOAL_REACHED")

        # User can disable wake-up again at any time
        run_cli("wakeup", "disable")
        st1 = json.loads(run_cli("wakeup", "status", "--json").stdout)
        self.assertFalse(st1["enabled"])


if __name__ == "__main__":
    unittest.main()
