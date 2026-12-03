"""Self-contained offline unit and macOS kqueue(EVFILT_VNODE) push-IPC tests for codex_bridge.py."""

from __future__ import annotations

import ast
import contextlib
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

SCRIPT_DIR = Path(__file__).resolve().parent
BRIDGE_SCRIPT = SCRIPT_DIR / "codex_bridge.py"
sys.path.insert(0, str(SCRIPT_DIR))
import codex_bridge as bridge  # noqa: E402


class CodexBridgeTests(unittest.TestCase):
    def setUp(self):
        tmp_base = None if os.name == "nt" else "/tmp"
        self.temp = tempfile.TemporaryDirectory(prefix="cbv2_", dir=tmp_base)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.codex_home = self.root / "codex"
        self.codex_home.mkdir()
        self.state_dir = self.root / "state"
        self.thread_uuid = "11111111-1111-4111-8111-111111111111"

        index_entries = [
            {
                "id": "22222222-2222-4222-8222-222222222222",
                "thread_name": "Duplicate Name",
                "updated_at": "2026-01-01T01:00:00Z",
            },
            {
                "id": self.thread_uuid,
                "thread_name": "Duplicate Name",
                "updated_at": "2026-01-01T09:29:39Z",
            },
            {
                "id": "33333333-3333-4333-8333-333333333333",
                "thread_name": "Other Thread",
                "updated_at": "2026-01-01T07:22:33Z",
            },
        ]
        (self.codex_home / "session_index.jsonl").write_text(
            "\n".join(json.dumps(e) for e in index_entries) + "\n",
            encoding="utf-8",
        )

        session_dir = self.codex_home / "sessions" / "2026" / "01" / "01"
        session_dir.mkdir(parents=True)
        rollout = session_dir / f"rollout-2026-01-01T09-29-34-{self.thread_uuid}.jsonl"
        rollout.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "session_meta",
                            "payload": {
                                "id": self.thread_uuid,
                                "cwd": str(self.root),
                                "originator": "Codex Desktop",
                                "cli_version": "0.171.0",
                            },
                        }
                    ),
                    json.dumps(
                        {
                            "type": "turn_context",
                            "payload": {
                                "turn_id": "turn_init",
                                "cwd": str(self.root),
                                "model": "gpt-5.4",
                                "approval_policy": "on-request",
                                "sandbox_policy": {"type": "workspace-write", "network_access": False},
                            },
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        lock_dir = self.codex_home / "thread-writer-locks"
        lock_dir.mkdir()
        (lock_dir / f"{self.thread_uuid}.lock").write_text("", encoding="utf-8")

    def _make_fake_codex(self, body: str) -> Path:
        script = self.root / "fake_codex.py"
        script.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
        if os.name == "nt":
            shim = self.root / "fake_codex.cmd"
            shim.write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
            return shim
        script.chmod(script.stat().st_mode | stat.S_IXUSR)
        return script

    def _init_temp_git_repo(self) -> Path:
        repo = self.root / "repo"
        repo.mkdir()
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
        (repo / "app.txt").write_text("v1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "app.txt"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)
        return repo

    def test_zero_polling_invariant_no_sleep_in_bridge(self):
        source = BRIDGE_SCRIPT.read_text(encoding="utf-8")
        tree = ast.parse(source)
        sleep_calls = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                if isinstance(func, ast.Name) and func.id == "sleep":
                    sleep_calls.append(node.lineno)
                elif isinstance(func, ast.Attribute) and func.attr == "sleep":
                    sleep_calls.append(node.lineno)
        self.assertEqual(sleep_calls, [], msg=f"Found forbidden sleep() calls at lines: {sleep_calls}")

    def test_bind_and_default_thread_resolution(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = bridge.main(
                [
                    "--state-dir",
                    str(self.state_dir),
                    "--codex-home",
                    str(self.codex_home),
                    "bind",
                    "--thread",
                    self.thread_uuid,
                    "--json",
                ]
            )
        self.assertEqual(rc, 0)
        data = json.loads(out.getvalue())
        self.assertTrue(data["ok"])
        self.assertEqual(data["binding"]["model"], "gpt-5.4")
        self.assertTrue(data["binding"]["writer_lock_present"])

        tid, name = bridge.resolve_thread_id(None, codex_home=self.codex_home, state_dir=self.state_dir)
        self.assertEqual(tid, self.thread_uuid)
        self.assertEqual(name, "Duplicate Name")

        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            tid2, _ = bridge.resolve_thread_id("Duplicate Name", codex_home=self.codex_home, state_dir=self.state_dir)
        self.assertEqual(tid2, self.thread_uuid)
        self.assertIn("Warning: 2 sessions share exact name", stderr.getvalue())

    def test_format_dispatch_message_enforces_role_split(self):
        msg = bridge.format_dispatch_message(
            body="Implement retry backoff",
            thread_id=self.thread_uuid,
            msg_id="msg_test_01",
            phase="review",
            state_dir=self.state_dir,
        )
        self.assertIn("[codex-bridge msg_id=msg_test_01]", msg)
        self.assertIn("REVIEW & FIX REQUEST", msg)
        self.assertIn("Gemini 仅负责审查、验收与优化建议", msg)
        self.assertIn("Codex / GPT", msg)
        self.assertIn(str(BRIDGE_SCRIPT), msg)
        self.assertIn(f"--thread {self.thread_uuid}", msg)
        self.assertIn("--msg-id msg_test_01", msg)

    def test_send_with_kqueue_push_progress_and_git_review_snapshot(self):
        repo = self._init_temp_git_repo()
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(
                bridge.main(
                    [
                        "--state-dir",
                        str(self.state_dir),
                        "--codex-home",
                        str(self.codex_home),
                        "--scope",
                        "test-send-scope",
                        "bind",
                        "--thread",
                        self.thread_uuid,
                    ]
                ),
                0,
            )

        captured_args_path = self.root / "captured.json"
        worker_script = self.root / "fake_worker.py"
        worker_script.write_text(
            "\n".join(
                [
                    "import pathlib, subprocess, sys",
                    "thread_id, msg_id = sys.argv[1], sys.argv[2]",
                    f"pathlib.Path({str(repo / 'app.txt')!r}).write_text('v1\\nv2\\n', encoding='utf-8')",
                    f"base = [sys.executable, {str(BRIDGE_SCRIPT)!r}, '--state-dir', {str(self.state_dir)!r}, '--codex-home', {str(self.codex_home)!r}, 'reply', '--thread', thread_id, '--msg-id', msg_id]",
                    "subprocess.run(base + ['--status', 'progress', '--summary', 'editing app.txt'], check=True)",
                    "subprocess.run(base + ['--status', 'done', '--files', 'app.txt', '--verification', 'unit test PASS', '--summary', 'updated app.txt'], check=True)",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        fake_codex = self._make_fake_codex(
            f"""
import json, pathlib, re, subprocess, sys
argv = sys.argv[1:]
pathlib.Path({str(captured_args_path)!r}).write_text(json.dumps(argv), encoding="utf-8")
msg = argv[argv.index("--message") + 1]
m = re.search(r"\\[codex-bridge\\s+msg_id=([^\\]]+)\\]", msg)
msg_id = m.group(1)
thread_id = argv[argv.index("--thread") + 1]
subprocess.Popen(
    [sys.executable, {str(worker_script)!r}, thread_id, msg_id],
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
    close_fds=True,
)
print("queued ok")
"""
        )

        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            rc = bridge.main(
                [
                    "--state-dir",
                    str(self.state_dir),
                    "--codex-home",
                    str(self.codex_home),
                    "--codex-bin",
                    str(fake_codex),
                    "--scope",
                    "test-send-scope",
                    "send",
                    "--cd",
                    str(repo),
                    "--phase",
                    "task",
                    "--msg-id",
                    "msg_round_1",
                    "--message",
                    "Update app.txt",
                    "--timeout",
                    "10",
                    "--json",
                ]
            )
        self.assertEqual(rc, 0, msg=stderr.getvalue())

        captured = json.loads(captured_args_path.read_text(encoding="utf-8"))
        self.assertEqual(captured[0], "queue")
        self.assertIn("--resume", captured)
        self.assertEqual(captured[captured.index("--thread") + 1], self.thread_uuid)

        event = json.loads(stdout.getvalue())
        self.assertEqual(event["source"], "reply")
        self.assertEqual(event["msg_id"], "msg_round_1")
        self.assertEqual(event["status"], "done")
        self.assertEqual(event["summary"], "updated app.txt")
        self.assertEqual(event["files"], ["app.txt"])
        self.assertIn("Progress (msg_round_1): editing app.txt", stderr.getvalue())

        snap = event["review_snapshot"]
        self.assertEqual(snap["status_delta_files"], ["app.txt"])
        self.assertIn("app.txt", snap["diff_stat"])
        self.assertEqual(bridge.list_inbox_files(bridge.inbox_dir_for_thread(self.thread_uuid, self.state_dir)), [])

    def test_zero_lost_messages_when_reply_arrives_before_recv(self):
        with contextlib.redirect_stdout(io.StringIO()):
            rc = bridge.main(
                [
                    "--state-dir",
                    str(self.state_dir),
                    "--codex-home",
                    str(self.codex_home),
                    "reply",
                    "--thread",
                    self.thread_uuid,
                    "--msg-id",
                    "msg_async_1",
                    "--status",
                    "done",
                    "--summary",
                    "delivered while offline",
                ]
            )
        self.assertEqual(rc, 0)

        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(io.StringIO()):
            rc = bridge.main(
                [
                    "--state-dir",
                    str(self.state_dir),
                    "--codex-home",
                    str(self.codex_home),
                    "recv",
                    "--thread",
                    self.thread_uuid,
                    "--msg-id",
                    "msg_async_1",
                    "--timeout",
                    "2",
                    "--json",
                ]
            )
        self.assertEqual(rc, 0)
        ev = json.loads(stdout.getvalue())
        self.assertEqual(ev["summary"], "delivered while offline")

    def test_stop_hook_ignores_earlier_turn_and_deduplicates_after_reply(self):
        transcript = self.root / "rollout.jsonl"
        lines = [
            {"type": "turn_context", "payload": {"turn_id": "turn_1"}},
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "Unrelated earlier turn"}],
                },
            },
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "phase": "final_answer",
                    "content": [{"type": "output_text", "text": "Earlier turn finished"}],
                },
            },
            {"type": "turn_context", "payload": {"turn_id": "turn_2"}},
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "[codex-bridge msg_id=msg_target_2]\nFix bug"}],
                },
            },
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "phase": "final_answer",
                    "content": [{"type": "output_text", "text": "Bug fixed and tests passed"}],
                },
            },
        ]
        transcript.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")

        bridge.inbox_dir_for_thread(self.thread_uuid, self.state_dir)

        def fire_hooks():
            for payload in (
                {
                    "hook_event_name": "Stop",
                    "session_id": self.thread_uuid,
                    "turn_id": "turn_1",
                    "transcript_path": str(transcript),
                    "last_assistant_message": "Earlier turn finished",
                },
                {
                    "hook_event_name": "Stop",
                    "session_id": self.thread_uuid,
                    "turn_id": "turn_2",
                    "transcript_path": str(transcript),
                },
            ):
                subprocess.run(
                    [sys.executable, str(BRIDGE_SCRIPT), "--state-dir", str(self.state_dir), "hook-stop"],
                    input=json.dumps(payload),
                    text=True,
                    capture_output=True,
                    check=True,
                )

        t = threading.Thread(target=fire_hooks, daemon=True)
        t.start()
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            event = bridge.wait_for_inbox_message(
                state_dir=self.state_dir,
                thread_id=self.thread_uuid,
                expected_msg_id="msg_target_2",
                timeout=5.0,
            )
        t.join(timeout=5.0)

        self.assertIsNotNone(event)
        assert event is not None
        self.assertEqual(event["source"], "stop_hook")
        self.assertEqual(event["turn_id"], "turn_2")
        self.assertEqual(event["msg_id"], "msg_target_2")
        self.assertEqual(event["last_assistant_message"], "Bug fixed and tests passed")

        bridge.mark_msg_replied(self.state_dir, self.thread_uuid, "msg_target_2")
        proc = subprocess.run(
            [sys.executable, str(BRIDGE_SCRIPT), "--state-dir", str(self.state_dir), "hook-stop"],
            input=json.dumps(
                {
                    "hook_event_name": "Stop",
                    "session_id": self.thread_uuid,
                    "turn_id": "turn_2",
                    "transcript_path": str(transcript),
                }
            ),
            text=True,
            capture_output=True,
            check=True,
        )
        self.assertEqual(proc.stdout.strip(), "{}")
        self.assertEqual(bridge.list_inbox_files(bridge.inbox_dir_for_thread(self.thread_uuid, self.state_dir)), [])

    def test_hook_stop_only_bound_and_fail_open(self):
        with contextlib.redirect_stdout(io.StringIO()):
            bridge.main(
                [
                    "--state-dir",
                    str(self.state_dir),
                    "--codex-home",
                    str(self.codex_home),
                    "bind",
                    "--thread",
                    self.thread_uuid,
                ]
            )
        other_tid = "33333333-3333-4333-8333-333333333333"
        proc = subprocess.run(
            [
                sys.executable,
                str(BRIDGE_SCRIPT),
                "--state-dir",
                str(self.state_dir),
                "hook-stop",
                "--only-bound",
            ],
            input=json.dumps({"session_id": other_tid, "last_assistant_message": "ignore me"}),
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout.strip(), "{}")
        self.assertFalse((self.state_dir / "inbox" / other_tid).exists())

        proc2 = subprocess.run(
            [sys.executable, str(BRIDGE_SCRIPT), "--state-dir", str(self.state_dir), "hook-stop"],
            input="not-json",
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(proc2.returncode, 0)
        self.assertEqual(proc2.stdout.strip(), "{}")

    def test_send_returns_error_on_codex_queue_failure(self):
        failing_codex = self._make_fake_codex("import sys\nprint('boom', file=sys.stderr)\nsys.exit(1)\n")
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            rc = bridge.main(
                [
                    "--state-dir",
                    str(self.state_dir),
                    "--codex-home",
                    str(self.codex_home),
                    "--codex-bin",
                    str(failing_codex),
                    "send",
                    "--thread",
                    self.thread_uuid,
                    "--message",
                    "hello",
                ]
            )
        self.assertEqual(rc, 2)
        self.assertIn("boom", stderr.getvalue())

    def test_install_and_uninstall_hook_preserves_existing_hooks(self):
        hooks_file = self.codex_home / "hooks.json"
        original = {
            "hooks": {
                "Stop": [{"hooks": [{"type": "command", "command": "/bin/echo keep-me"}]}],
                "SessionStart": [],
            }
        }
        hooks_file.write_text(json.dumps(original), encoding="utf-8")

        for _ in range(2):
            with contextlib.redirect_stdout(io.StringIO()):
                rc = bridge.main(
                    [
                        "--codex-home",
                        str(self.codex_home),
                        "--state-dir",
                        str(self.state_dir),
                        "install-hook",
                        "--only-bound",
                    ]
                )
            self.assertEqual(rc, 0)

        after_install = json.loads(hooks_file.read_text(encoding="utf-8"))
        self.assertEqual(len(after_install["hooks"]["Stop"]), 2)
        cmd = after_install["hooks"]["Stop"][1]["hooks"][0]["command"]
        self.assertIn("codex_bridge.py", cmd)
        self.assertIn("--only-bound", cmd)

        with contextlib.redirect_stdout(io.StringIO()):
            rc = bridge.main(["--codex-home", str(self.codex_home), "uninstall-hook"])
        self.assertEqual(rc, 0)

        after_uninstall = json.loads(hooks_file.read_text(encoding="utf-8"))
        self.assertEqual(len(after_uninstall["hooks"]["Stop"]), 1)
        self.assertEqual(after_uninstall["hooks"]["Stop"][0]["hooks"][0]["command"], "/bin/echo keep-me")

    def test_default_state_dir_platform_aware(self):
        self.assertEqual(bridge.default_state_dir(is_windows=False, env={}), Path("/tmp/codex-bridge"))
        win_dir = bridge.default_state_dir(is_windows=True, env={})
        self.assertEqual(win_dir.name, "codex-bridge")
        self.assertEqual(win_dir.parent, Path(tempfile.gettempdir()))
        custom = bridge.default_state_dir(is_windows=True, env={"CODEX_BRIDGE_STATE_DIR": "/custom/bridge"})
        self.assertEqual(custom, Path("/custom/bridge"))

    def test_windows_quoting_and_dispatch_envelope(self):
        quoted = bridge.quote_cli_arg(r"C:\Users\demo\My Skills\codex_bridge.py", is_windows=True)
        self.assertEqual(quoted, r'"C:\Users\demo\My Skills\codex_bridge.py"')
        posix_quoted = bridge.quote_cli_arg("/tmp/my skills/codex_bridge.py", is_windows=False)
        self.assertEqual(posix_quoted, "'/tmp/my skills/codex_bridge.py'")

        msg = bridge.format_dispatch_message(
            body="Add unit tests",
            thread_id=self.thread_uuid,
            msg_id="msg_win_1",
            phase="task",
            state_dir=bridge.default_state_dir(is_windows=True, env={}),
            script_path=Path(r"C:\Users\demo\My Skills\codex_bridge.py"),
            is_windows=True,
        )
        self.assertIn("```powershell\n", msg)
        self.assertIn('python "C:\\Users\\demo\\My Skills\\codex_bridge.py" reply', msg)
        self.assertNotIn("python3 ", msg)

        hook_cmd = bridge.build_hook_command(
            Path(r"C:\Users\demo\My Skills\codex_bridge.py"),
            bridge.default_state_dir(is_windows=True, env={}),
            only_bound=True,
            is_windows=True,
            python_executable=r"C:\Program Files\Python312\python.exe",
        )
        self.assertEqual(
            hook_cmd,
            r'"C:\Program Files\Python312\python.exe" "C:\Users\demo\My Skills\codex_bridge.py" hook-stop --only-bound',
        )

    def test_windows_codex_cmd_shim_prefers_node_entrypoint(self):
        npm_dir = self.root / "npm"
        js_bin = npm_dir / "node_modules" / "@openai" / "codex" / "bin"
        js_bin.mkdir(parents=True)
        codex_cmd = npm_dir / "codex.cmd"
        codex_cmd.write_text("@echo off\r\n", encoding="utf-8")
        codex_js = js_bin / "codex.js"
        codex_js.write_text("// entrypoint\n", encoding="utf-8")

        argv = bridge.build_codex_argv(
            str(codex_cmd),
            ["queue", "--thread", self.thread_uuid, "--message", "line1\nline2"],
            is_windows=True,
            node_bin=r"C:\Program Files\nodejs\node.exe",
        )
        self.assertEqual(
            argv,
            [
                r"C:\Program Files\nodejs\node.exe",
                str(codex_js),
                "queue",
                "--thread",
                self.thread_uuid,
                "--message",
                "line1\nline2",
            ],
        )

        # Without sibling JS entrypoint, falls back to cmd.exe /d /c
        bare_cmd = self.root / "bare.cmd"
        bare_cmd.write_text("@echo off\r\n", encoding="utf-8")
        fallback_argv = bridge.build_codex_argv(str(bare_cmd), ["--version"], is_windows=True)
        self.assertEqual(fallback_argv[1:4], ["/d", "/c", str(bare_cmd)])
        self.assertEqual(fallback_argv[4], "--version")

    def test_win32_inbox_watcher_kernel_lifecycle_mocked(self):
        k32 = MagicMock()
        k32.FindFirstChangeNotificationW.return_value = 42
        k32.WaitForSingleObject.side_effect = [
            bridge.WIN32_WAIT_OBJECT_0,
            bridge.WIN32_WAIT_TIMEOUT,
        ]
        k32.FindNextChangeNotification.return_value = 1
        k32.FindCloseChangeNotification.return_value = 1

        inbox = bridge.inbox_dir_for_thread(self.thread_uuid, self.state_dir)
        with bridge.Win32InboxWatcher(inbox, kernel32=k32) as watcher:
            self.assertTrue(watcher.wait(2.5))
            self.assertFalse(watcher.wait(None))

        k32.FindFirstChangeNotificationW.assert_called_once_with(
            str(inbox), False, bridge.WIN32_NOTIFY_FILTER
        )
        self.assertEqual(
            k32.WaitForSingleObject.call_args_list[0].args,
            (42, 2500),
        )
        self.assertEqual(
            k32.WaitForSingleObject.call_args_list[1].args,
            (42, bridge.WIN32_INFINITE),
        )
        k32.FindNextChangeNotification.assert_called_once_with(42)
        k32.FindCloseChangeNotification.assert_called_once_with(42)

    def test_concurrent_conversations_isolated_in_same_workspace(self):
        t_a = self.thread_uuid
        t_b = "33333333-3333-4333-8333-333333333333"
        env_a = {"ANTIGRAVITY_CONVERSATION_ID": "conv-aaaa-1111"}
        env_b = {"ANTIGRAVITY_CONVERSATION_ID": "conv-bbbb-2222"}
        env_c = {"ANTIGRAVITY_CONVERSATION_ID": "conv-cccc-3333"}

        bridge.save_binding(self.state_dir, {"thread_id": t_a, "cwd": str(self.root)}, env=env_a)
        bridge.save_binding(self.state_dir, {"thread_id": t_b, "cwd": str(self.root)}, env=env_b)

        # Neither overwrote the other
        tid_a, _ = bridge.resolve_thread_id(
            None, codex_home=self.codex_home, state_dir=self.state_dir, cwd=self.root, env=env_a
        )
        tid_b, _ = bridge.resolve_thread_id(
            None, codex_home=self.codex_home, state_dir=self.state_dir, cwd=self.root, env=env_b
        )
        self.assertEqual(tid_a, t_a)
        self.assertEqual(tid_b, t_b)

        # Unbound conversation C in the same workspace must NOT silently hijack A or B
        with self.assertRaises(bridge.BridgeError):
            bridge.resolve_thread_id(
                None, codex_home=self.codex_home, state_dir=self.state_dir, cwd=self.root, env=env_c
            )

        # Legacy global binding.json was never created
        self.assertFalse(bridge.legacy_binding_path(self.state_dir).exists())

    def test_concurrent_workspaces_and_legacy_cross_repo_guard(self):
        repo_a = self.root / "repo_a"
        repo_b = self.root / "repo_b"
        repo_a.mkdir()
        repo_b.mkdir()
        t_a = self.thread_uuid
        t_b = "33333333-3333-4333-8333-333333333333"

        # Outside Antigravity (empty env), bindings isolate per workspace
        bridge.save_binding(self.state_dir, {"thread_id": t_a, "cwd": str(repo_a)}, cwd=repo_a, env={})
        bridge.save_binding(self.state_dir, {"thread_id": t_b, "cwd": str(repo_b)}, cwd=repo_b, env={})

        self.assertEqual(
            bridge.resolve_thread_id(None, codex_home=self.codex_home, state_dir=self.state_dir, cwd=repo_a, env={})[0],
            t_a,
        )
        self.assertEqual(
            bridge.resolve_thread_id(None, codex_home=self.codex_home, state_dir=self.state_dir, cwd=repo_b, env={})[0],
            t_b,
        )

        # Legacy global binding.json belonging to repo_a must NOT hijack an unbound repo_c
        repo_c = self.root / "repo_c"
        repo_c.mkdir()
        legacy_dir = self.root / "legacy_state"
        legacy_dir.mkdir()
        bridge.legacy_binding_path(legacy_dir).write_text(
            json.dumps({"thread_id": t_a, "cwd": str(repo_a)}),
            encoding="utf-8",
        )
        self.assertEqual(
            bridge.resolve_thread_id(None, codex_home=self.codex_home, state_dir=legacy_dir, cwd=repo_a, env={})[0],
            t_a,
        )
        with self.assertRaises(bridge.BridgeError):
            bridge.resolve_thread_id(None, codex_home=self.codex_home, state_dir=legacy_dir, cwd=repo_c, env={})

    def test_hook_stop_only_bound_supports_multiple_concurrent_bound_threads(self):
        t_a = self.thread_uuid
        t_b = "22222222-2222-4222-8222-222222222222"
        t_unbound = "33333333-3333-4333-8333-333333333333"

        bridge.save_binding(self.state_dir, {"thread_id": t_a}, env={"ANTIGRAVITY_CONVERSATION_ID": "conv-a"})
        bridge.save_binding(self.state_dir, {"thread_id": t_b}, env={"ANTIGRAVITY_CONVERSATION_ID": "conv-b"})

        for tid in (t_a, t_b, t_unbound):
            proc = subprocess.run(
                [
                    sys.executable,
                    str(BRIDGE_SCRIPT),
                    "--state-dir",
                    str(self.state_dir),
                    "hook-stop",
                    "--only-bound",
                ],
                input=json.dumps({"session_id": tid, "last_assistant_message": f"done {tid}"}),
                text=True,
                capture_output=True,
                check=True,
            )
            self.assertEqual(proc.stdout.strip(), "{}")

        self.assertEqual(len(bridge.list_inbox_files(bridge.inbox_dir_for_thread(t_a, self.state_dir))), 1)
        self.assertEqual(len(bridge.list_inbox_files(bridge.inbox_dir_for_thread(t_b, self.state_dir))), 1)
        self.assertFalse((self.state_dir / "inbox" / t_unbound).exists())

    def test_status_all_and_unbind(self):
        t_a = self.thread_uuid
        t_b = "22222222-2222-4222-8222-222222222222"
        bridge.save_binding(self.state_dir, {"thread_id": t_a}, scope="alpha")
        bridge.save_binding(self.state_dir, {"thread_id": t_b}, scope="beta")

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = bridge.main(
                [
                    "--state-dir",
                    str(self.state_dir),
                    "--codex-home",
                    str(self.codex_home),
                    "--scope",
                    "alpha",
                    "status",
                    "--all",
                ]
            )
        self.assertEqual(rc, 0)
        status = json.loads(out.getvalue())
        self.assertEqual(status["scope_kind"], "custom")
        self.assertEqual(status["scope_id"], "alpha")
        self.assertEqual(len(status["all_bindings"]), 2)

        # Unbind alpha only -> beta remains intact
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(
                bridge.main(["--state-dir", str(self.state_dir), "--scope", "alpha", "unbind"]),
                0,
            )
        self.assertIsNone(bridge.load_binding(self.state_dir, scope="alpha"))
        self.assertEqual(bridge.load_binding(self.state_dir, scope="beta")["thread_id"], t_b)

    def test_concurrent_waiters_on_same_thread_separate_by_msg_id(self):
        bridge.inbox_dir_for_thread(self.thread_uuid, self.state_dir)
        results: dict[str, dict | None] = {}
        errors: list[BaseException] = []

        def run_waiter(mid: str):
            try:
                results[mid] = bridge.wait_for_inbox_message(
                    state_dir=self.state_dir,
                    thread_id=self.thread_uuid,
                    expected_msg_id=mid,
                    timeout=5.0,
                )
            except BaseException as exc:
                errors.append(exc)

        w1 = threading.Thread(target=run_waiter, args=("msg_c1",), daemon=True)
        w2 = threading.Thread(target=run_waiter, args=("msg_c2",), daemon=True)
        w1.start()
        w2.start()

        bridge.deliver_inbox_message(
            self.state_dir,
            self.thread_uuid,
            {"source": "reply", "thread_id": self.thread_uuid, "msg_id": "msg_c2", "status": "done", "summary": "r2"},
        )
        bridge.deliver_inbox_message(
            self.state_dir,
            self.thread_uuid,
            {"source": "reply", "thread_id": self.thread_uuid, "msg_id": "msg_c1", "status": "done", "summary": "r1"},
        )
        w1.join(timeout=5.0)
        w2.join(timeout=5.0)

        self.assertEqual(errors, [])
        self.assertEqual(results["msg_c1"]["summary"], "r1")
        self.assertEqual(results["msg_c2"]["summary"], "r2")


if __name__ == "__main__":
    unittest.main()
