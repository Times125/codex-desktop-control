#!/usr/bin/env python3
"""Event-driven (zero-polling) communication bridge between Gemini and Codex Desktop.

Role separation:
- Gemini: review, acceptance, and optimization only (dispatches instructions and evaluates results).
- Codex (GPT) on Codex Desktop: concrete implementation, execution, and verification.

Transport architecture (strictly NO polling, NO sleep loops, sandbox-safe):
- Outbound (Gemini -> Codex Desktop):
    `codex queue --thread <thread_id> --message <envelope> --resume`
- Inbound (Codex Desktop -> Gemini):
    macOS kernel `kqueue` (`KQ_FILTER_VNODE` on `inbox/<thread_id>/`) fed by atomic
    cross-directory `rename(2)` message drops (`tmp/` -> `inbox/<thread_id>/`).
    Why atomic VNODE inbox over AF_UNIX-only:
      1. Pure kernel wakeup (`select.kqueue()`), 0% CPU, zero polling, zero `time.sleep()`.
      2. Pure filesystem I/O in `/tmp` — works inside Codex Desktop's `workspace-write`
         (`network_access: False`, `exclude_slash_tmp: False`) Seatbelt sandbox with ZERO
         network syscalls and ZERO approval popups.
      3. Zero lost messages — replies pushed while Gemini is not actively waiting stay safely
         in the thread's persistent inbox and are delivered immediately on the next `recv`/`send`.
    Supported push producers:
      - Direct structured push (`codex_bridge.py reply`) invoked by Codex inside its sandbox.
      - Automatic Codex Desktop `Stop` hook (`codex_bridge.py hook-stop`), deduplicated by `msg_id`.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import glob
import json
import os
from pathlib import Path
import re
import select
import shutil
import subprocess
import sys
import time
import uuid

SCRIPT_PATH = Path(__file__).resolve()
DEFAULT_STATE_DIR = Path(
    os.environ.get(
        "CODEX_BRIDGE_STATE_DIR",
        os.environ.get("CODEX_BRIDGE_SOCKET_DIR", "/tmp/codex-bridge"),
    )
)
DEFAULT_CODEX_HOME = Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex")))
DEFAULT_TIMEOUT_SEC = 1800
MAX_MESSAGE_BYTES = 4 * 1024 * 1024  # 4 MiB safety cap per message

UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
MSG_ID_TAG_RE = re.compile(r"\[codex-bridge\s+msg_id=([A-Za-z0-9_.-]+)\]")
HOOK_MARKER = "codex_bridge.py"

MACOS_CODEX_CANDIDATES = (
    Path("/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"),
    Path("/Applications/ChatGPT.app/Contents/Resources/codex"),
    Path("/usr/local/bin/codex"),
)

PHASE_TITLES = {
    "task": "IMPLEMENTATION TASK (Gemini Reviewer -> Codex Executor)",
    "review": "REVIEW & FIX REQUEST (Gemini Reviewer -> Codex Executor)",
    "optimize": "OPTIMIZATION REQUEST (Gemini Reviewer -> Codex Executor)",
    "accept": "ACCEPTANCE SIGN-OFF (Gemini Reviewer -> Codex Executor)",
    "raw": "DIRECT MESSAGE",
}


class BridgeError(RuntimeError):
    """Expected operational error with an actionable message."""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def is_uuid(value: str) -> bool:
    return bool(UUID_RE.match(value.strip()))


def generate_msg_id() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"msg_{stamp}_{uuid.uuid4().hex[:8]}"


def shlex_quote(value: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9_@%+=:,./-]+", value):
        return value
    return "'" + value.replace("'", "'\"'\"'") + "'"


def find_codex_binary(explicit: str | None = None) -> str:
    if explicit:
        path = Path(explicit).expanduser()
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
        found = shutil.which(explicit)
        if found:
            return found
        raise BridgeError(f"Specified codex binary is not executable: {explicit}")

    env_bin = os.environ.get("CODEX_BIN")
    if env_bin:
        return find_codex_binary(env_bin)

    for candidate in MACOS_CODEX_CANDIDATES:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)

    found = shutil.which("codex")
    if found:
        return found

    raise BridgeError(
        "Could not locate `codex` binary. Set --codex-bin or CODEX_BIN, "
        "or ensure Codex Desktop (/Applications/ChatGPT.app) or /usr/local/bin/codex is installed."
    )


def ensure_private_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def sanitize_key(value: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", value.strip())
    if not safe:
        raise BridgeError("Invalid thread identifier.")
    return safe


def binding_path(state_dir: Path) -> Path:
    return state_dir / "binding.json"


def inbox_dir_for_thread(thread_id: str, state_dir: Path) -> Path:
    return ensure_private_dir(state_dir / "inbox" / sanitize_key(thread_id))


def processed_dir_for_thread(thread_id: str, state_dir: Path) -> Path:
    return ensure_private_dir(state_dir / "processed" / sanitize_key(thread_id))


def staging_dir(state_dir: Path) -> Path:
    return ensure_private_dir(state_dir / "tmp")


def dedup_dir_for_thread(thread_id: str, state_dir: Path) -> Path:
    return ensure_private_dir(state_dir / "replied" / sanitize_key(thread_id))


def history_path_for_thread(thread_id: str, state_dir: Path) -> Path:
    hdir = ensure_private_dir(state_dir / "history")
    return hdir / f"{sanitize_key(thread_id)}.jsonl"


def append_history(state_dir: Path, thread_id: str, record: dict) -> None:
    try:
        path = history_path_for_thread(thread_id, state_dir)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass


def load_binding(state_dir: Path) -> dict | None:
    path = binding_path(state_dir)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def save_binding(state_dir: Path, data: dict) -> Path:
    ensure_private_dir(state_dir)
    tmp = staging_dir(state_dir) / f".binding-{uuid.uuid4().hex}.json"
    target = binding_path(state_dir)
    raw = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, raw)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(str(tmp), str(target))
    return target


def load_session_index(codex_home: Path = DEFAULT_CODEX_HOME) -> list[dict]:
    index_path = codex_home / "session_index.jsonl"
    if not index_path.is_file():
        return []

    by_id: dict[str, dict] = {}
    with index_path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            session_id = entry.get("id")
            if isinstance(session_id, str) and session_id:
                by_id[session_id] = entry

    sessions = list(by_id.values())
    sessions.sort(key=lambda item: str(item.get("updated_at") or ""), reverse=True)
    return sessions


def inspect_codex_thread(thread_id: str, codex_home: Path = DEFAULT_CODEX_HOME) -> dict:
    """Read-only inspection of a Codex Desktop thread's metadata, rollout path, and live writer lock."""
    info: dict[str, object] = {
        "thread_id": thread_id,
        "thread_name": None,
        "updated_at": None,
        "cwd": None,
        "originator": None,
        "cli_version": None,
        "model": None,
        "approval_policy": None,
        "sandbox_policy": None,
        "rollout_path": None,
        "writer_lock_present": False,
    }
    for entry in load_session_index(codex_home):
        if entry.get("id") == thread_id:
            info["thread_name"] = entry.get("thread_name")
            info["updated_at"] = entry.get("updated_at")
            break

    lock_file = codex_home / "thread-writer-locks" / f"{thread_id}.lock"
    info["writer_lock_present"] = lock_file.is_file()

    sessions_root = codex_home / "sessions"
    if sessions_root.is_dir():
        matches = sorted(glob.glob(str(sessions_root / "**" / f"*{thread_id}*.jsonl"), recursive=True))
        if matches:
            rollout = Path(matches[-1])
            info["rollout_path"] = str(rollout)
            try:
                with rollout.open("r", encoding="utf-8", errors="replace") as fh:
                    for line in fh:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            obj = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        etype = obj.get("type")
                        payload = obj.get("payload")
                        if not isinstance(payload, dict):
                            continue
                        if etype == "session_meta":
                            info["cwd"] = payload.get("cwd") or info["cwd"]
                            info["originator"] = payload.get("originator") or info["originator"]
                            info["cli_version"] = payload.get("cli_version") or info["cli_version"]
                        elif etype == "turn_context":
                            info["cwd"] = payload.get("cwd") or info["cwd"]
                            info["model"] = payload.get("model") or info["model"]
                            info["approval_policy"] = payload.get("approval_policy") or info["approval_policy"]
                            sp = payload.get("sandbox_policy")
                            if sp is not None:
                                info["sandbox_policy"] = sp
                            break
            except OSError:
                pass
    return info


def resolve_thread_id(
    thread_ref: str | None,
    *,
    codex_home: Path = DEFAULT_CODEX_HOME,
    state_dir: Path = DEFAULT_STATE_DIR,
) -> tuple[str, str | None]:
    """Resolve explicit --thread, CODEX_BRIDGE_THREAD_ID env, or bound thread to (uuid, name)."""
    ref = (thread_ref or "").strip()
    if not ref:
        ref = os.environ.get("CODEX_BRIDGE_THREAD_ID", "").strip()
    if not ref:
        bound = load_binding(state_dir)
        if bound and isinstance(bound.get("thread_id"), str) and bound["thread_id"].strip():
            return bound["thread_id"].strip(), bound.get("thread_name")
        raise BridgeError(
            "No --thread provided and no thread is bound yet. "
            "Run `python3 scripts/codex_bridge.py bind --thread <UUID>` or pass --thread <UUID>."
        )

    sessions = load_session_index(codex_home)
    if is_uuid(ref):
        for entry in sessions:
            if entry.get("id") == ref:
                return ref, entry.get("thread_name")
        bound = load_binding(state_dir)
        if bound and bound.get("thread_id") == ref:
            return ref, bound.get("thread_name")
        return ref, None

    matches = [entry for entry in sessions if entry.get("thread_name") == ref]
    if not matches:
        raise BridgeError(
            f"Thread name {ref!r} not found in {codex_home / 'session_index.jsonl'}. "
            "Run `python3 scripts/codex_bridge.py threads` to list available thread UUIDs and names."
        )
    if len(matches) > 1:
        print(
            f"[codex-bridge] Warning: {len(matches)} sessions share exact name {ref!r}; "
            f"selected most recent UUID {matches[0]['id']} (updated_at={matches[0].get('updated_at')}). "
            "Pass the UUID explicitly to avoid ambiguity.",
            file=sys.stderr,
        )
    return str(matches[0]["id"]), str(matches[0].get("thread_name") or "")


def mark_msg_replied(state_dir: Path, thread_id: str, msg_id: str) -> None:
    if not msg_id:
        return
    try:
        marker = dedup_dir_for_thread(thread_id, state_dir) / sanitize_key(msg_id)
        marker.write_text(utc_now_iso() + "\n", encoding="utf-8")
    except OSError:
        pass


def is_msg_already_replied(state_dir: Path, thread_id: str, msg_id: str) -> bool:
    if not msg_id:
        return False
    marker = state_dir / "replied" / sanitize_key(thread_id) / sanitize_key(msg_id)
    return marker.is_file()


def deliver_inbox_message(state_dir: Path, thread_id: str, payload: dict) -> Path:
    """Atomically deliver a JSON message into inbox/<thread_id>/ via cross-dir rename(2).

    Staging in `state_dir/tmp/` before `os.replace()` into `state_dir/inbox/<thread_id>/`
    guarantees:
    - Readers never observe a partial write.
    - macOS kqueue `KQ_NOTE_WRITE` fires on `inbox/<thread_id>/` ONLY once the full file exists.
    - Pure filesystem syscalls in `/tmp`: works inside Codex `workspace-write` sandbox.
    """
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    if len(raw) > MAX_MESSAGE_BYTES:
        raise BridgeError(f"Message payload too large ({len(raw)} bytes > {MAX_MESSAGE_BYTES}).")

    inbox = inbox_dir_for_thread(thread_id, state_dir)
    stage = staging_dir(state_dir)
    filename = f"{time.time_ns():020d}_{uuid.uuid4().hex[:12]}.json"
    tmp_path = stage / f".{filename}"
    dst_path = inbox / filename

    fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, raw)
        os.fsync(fd)
    finally:
        os.close(fd)

    os.replace(str(tmp_path), str(dst_path))
    return dst_path


def list_inbox_files(inbox: Path) -> list[Path]:
    if not inbox.is_dir():
        return []
    files = [p for p in inbox.iterdir() if p.is_file() and p.name.endswith(".json") and not p.name.startswith(".")]
    files.sort(key=lambda p: p.name)
    return files


def archive_inbox_file(src: Path, thread_id: str, state_dir: Path) -> Path | None:
    dst = processed_dir_for_thread(thread_id, state_dir) / src.name
    try:
        os.replace(str(src), str(dst))
        return dst
    except FileNotFoundError:
        return None


def matches_expected_message(
    event: dict,
    *,
    expected_msg_id: str | None,
    wait_mode: str,
    strict_correlation: bool,
    min_sent_at_ns: int | None = None,
) -> tuple[bool, str]:
    source = str(event.get("source") or "")
    if wait_mode == "reply-only" and source != "reply":
        return False, f"wait_mode=reply-only ignores source={source!r}"
    if wait_mode == "stop-only" and source != "stop_hook":
        return False, f"wait_mode=stop-only ignores source={source!r}"

    if not expected_msg_id:
        if min_sent_at_ns is not None:
            ev_ns = event.get("sent_at_ns")
            if isinstance(ev_ns, int) and ev_ns < min_sent_at_ns:
                return False, "message predates wait start"
        return True, "no expected msg_id filter"

    event_msg_id = event.get("msg_id")
    if isinstance(event_msg_id, str) and event_msg_id:
        if event_msg_id == expected_msg_id:
            return True, "exact msg_id match"
        return False, f"event msg_id={event_msg_id!r} != expected {expected_msg_id!r}"

    if source == "stop_hook":
        if event.get("transcript_inspected") and event.get("turn_has_user_text"):
            return False, (
                f"stop_hook turn_id={event.get('turn_id')!r} did not contain expected "
                f"msg_id={expected_msg_id!r} (likely an earlier queued turn)"
            )
        if strict_correlation:
            return False, "strict_correlation requires verified msg_id match"
        if min_sent_at_ns is not None:
            ev_ns = event.get("sent_at_ns")
            if isinstance(ev_ns, int) and ev_ns < min_sent_at_ns:
                return False, "stop_hook predates dispatch"
        return True, "stop_hook fallback match (no transcript user prompt available)"

    if strict_correlation:
        return False, "strict_correlation requires matching msg_id"
    return True, "untagged event accepted"


def wait_for_inbox_message(
    *,
    state_dir: Path,
    thread_id: str,
    expected_msg_id: str | None = None,
    timeout: float | None = DEFAULT_TIMEOUT_SEC,
    wait_mode: str = "auto",
    strict_correlation: bool = False,
    continuous: bool = False,
    min_sent_at_ns: int | None = None,
    on_event=None,
) -> dict | None:
    """Wait for a pushed message in `inbox/<thread_id>/` using macOS kernel `kqueue` EVFILT_VNODE.

    Strictly ZERO polling and ZERO sleep loops:
    1. Opens `inbox/<thread_id>/` and arms `KQ_FILTER_VNODE` BEFORE scanning (no TOCTOU race).
    2. Consumes any already-present matching messages (zero lost messages).
    3. Sleeps in kernel `kq.control()` until a new message is atomically renamed into the directory.
    """
    if not hasattr(select, "kqueue"):
        raise BridgeError("This script requires macOS/BSD kqueue (`select.kqueue`) for zero-polling event wait.")

    inbox = inbox_dir_for_thread(thread_id, state_dir)
    dir_fd = os.open(str(inbox), os.O_RDONLY)
    kq = select.kqueue()
    seen_ignored: set[str] = set()
    deadline = None if (timeout is None or timeout <= 0) else (time.monotonic() + timeout)

    try:
        kev = select.kevent(
            dir_fd,
            filter=select.KQ_FILTER_VNODE,
            flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
            fflags=select.KQ_NOTE_WRITE | select.KQ_NOTE_EXTEND | select.KQ_NOTE_RENAME,
        )
        kq.control([kev], 0, 0)

        while True:
            for msg_file in list_inbox_files(inbox):
                if msg_file.name in seen_ignored:
                    continue
                try:
                    raw = msg_file.read_text(encoding="utf-8")
                    event = json.loads(raw)
                except FileNotFoundError:
                    continue
                except (OSError, json.JSONDecodeError) as exc:
                    seen_ignored.add(msg_file.name)
                    print(
                        f"[codex-bridge] Skipping unreadable inbox file {msg_file.name}: {exc}",
                        file=sys.stderr,
                        flush=True,
                    )
                    continue

                if not isinstance(event, dict):
                    seen_ignored.add(msg_file.name)
                    continue

                matched, reason = matches_expected_message(
                    event,
                    expected_msg_id=expected_msg_id,
                    wait_mode=wait_mode,
                    strict_correlation=strict_correlation,
                    min_sent_at_ns=min_sent_at_ns,
                )
                if not matched:
                    seen_ignored.add(msg_file.name)
                    # Clean up confirmed earlier-turn stop_hook noise so inbox stays tidy.
                    if (
                        expected_msg_id
                        and event.get("source") == "stop_hook"
                        and event.get("transcript_inspected")
                        and event.get("turn_has_user_text")
                        and not event.get("msg_id")
                    ):
                        archive_inbox_file(msg_file, thread_id, state_dir)
                    print(
                        f"[codex-bridge] Ignored inbox event {msg_file.name} ({reason}); still waiting...",
                        file=sys.stderr,
                        flush=True,
                    )
                    continue

                archive_inbox_file(msg_file, thread_id, state_dir)
                is_progress = event.get("status") == "progress"
                if is_progress and not continuous:
                    print(
                        f"[codex-bridge] Progress ({event.get('msg_id') or thread_id}): "
                        f"{event.get('summary') or ''}",
                        file=sys.stderr,
                        flush=True,
                    )
                    if on_event is not None:
                        on_event(event)
                    continue

                if on_event is not None:
                    on_event(event)
                if not continuous:
                    return event

            remaining = None
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(
                        f"Timed out after {timeout}s waiting for push message from Codex Desktop."
                    )

            events = kq.control(None, 16, remaining)
            if not events:
                raise TimeoutError(
                    f"Timed out after {timeout}s waiting for push message from Codex Desktop."
                )
    finally:
        kq.close()
        os.close(dir_fd)


def capture_git_snapshot(cwd: Path) -> dict | None:
    """Capture lightweight git state (HEAD + porcelain status) for Gemini's before/after review."""
    try:
        top = subprocess.run(
            ["git", "-C", str(cwd), "rev-parse", "--show-toplevel"],
            text=True,
            capture_output=True,
            check=False,
        )
        if top.returncode != 0:
            return None
        repo_root = top.stdout.strip()
        head = subprocess.run(
            ["git", "-C", repo_root, "rev-parse", "HEAD"],
            text=True,
            capture_output=True,
            check=False,
        )
        status = subprocess.run(
            ["git", "-C", repo_root, "status", "--porcelain=v1"],
            text=True,
            capture_output=True,
            check=False,
        )
        status_map: dict[str, str] = {}
        for line in status.stdout.splitlines():
            if len(line) >= 4:
                code = line[:2]
                path_part = line[3:]
                status_map[path_part] = code
        return {
            "repo_root": repo_root,
            "head": head.stdout.strip() if head.returncode == 0 else "",
            "status_map": status_map,
        }
    except OSError:
        return None


def build_review_diff_snapshot(before: dict | None, cwd: Path) -> dict | None:
    if before is None:
        return None
    after = capture_git_snapshot(cwd)
    if after is None:
        return None

    repo_root = after["repo_root"]
    before_map: dict[str, str] = before.get("status_map", {})
    after_map: dict[str, str] = after.get("status_map", {})

    changed_paths = sorted(
        path
        for path in set(before_map) | set(after_map)
        if before_map.get(path) != after_map.get(path)
    )
    all_dirty = sorted(after_map.keys())

    diff_stat = ""
    if before.get("head") and after.get("head") and before["head"] != after["head"]:
        stat_proc = subprocess.run(
            ["git", "-C", repo_root, "diff", "--stat", f"{before['head']}..{after['head']}"],
            text=True,
            capture_output=True,
            check=False,
        )
        diff_stat = stat_proc.stdout.strip()
    else:
        stat_proc = subprocess.run(
            ["git", "-C", repo_root, "diff", "--stat"],
            text=True,
            capture_output=True,
            check=False,
        )
        diff_stat = stat_proc.stdout.strip()

    return {
        "repo_root": repo_root,
        "head_before": before.get("head", ""),
        "head_after": after.get("head", ""),
        "head_changed": before.get("head", "") != after.get("head", ""),
        "status_delta_files": changed_paths,
        "dirty_files_count": len(all_dirty),
        "diff_stat": diff_stat,
    }


def format_dispatch_message(
    *,
    body: str,
    thread_id: str,
    msg_id: str,
    phase: str,
    state_dir: Path,
    script_path: Path = SCRIPT_PATH,
    no_envelope: bool = False,
) -> str:
    if no_envelope:
        return body

    title = PHASE_TITLES.get(phase, PHASE_TITLES["task"])
    state_dir_arg = (
        ""
        if state_dir == DEFAULT_STATE_DIR
        else f" --state-dir {shlex_quote(str(state_dir))}"
    )
    reply_cmd = (
        f"python3 {shlex_quote(str(script_path))} reply"
        f"{state_dir_arg}"
        f" --thread {thread_id}"
        f" --msg-id {msg_id}"
        f" --status done"
        f' --summary "<简明汇报：改动文件、核心修改、验证命令与结果、剩余风险>"'
    )

    if phase == "raw":
        return f"[codex-bridge msg_id={msg_id}]\n\n{body}\n"

    if phase == "accept":
        return (
            f"[codex-bridge msg_id={msg_id}]\n"
            f"### {title}\n"
            f"- 协作分工：Gemini 负责审查/验收/优化，Codex (GPT) 负责具体实现与执行。\n"
            f"- 本条为验收结论通知：\n\n"
            f"{body}\n"
        )

    return (
        f"[codex-bridge msg_id={msg_id}]\n"
        f"### {title}\n"
        f"- 协作分工：Gemini 仅负责审查、验收与优化建议；你（Codex / GPT）负责所有具体代码实现、命令执行与验证。\n"
        f"- 指令内容：\n\n"
        f"{body}\n\n"
        f"### 完成后回复协议（纯事件推送，沙箱内直接可执行，禁止轮询）\n"
        f"1. 请在最终回复中列出：改动文件清单、关键改动说明、实际运行的验证命令与结果、是否存在剩余风险或待澄清点。\n"
        f"2. 完成后执行以下单行命令推送结果给等待中的 Gemini（仅写 `/tmp` 原子消息文件，不触发联网权限审批）：\n"
        f"```bash\n"
        f"{reply_cmd}\n"
        f"```\n"
        f"（中间进展可用 `--status progress`；若阻塞或需澄清，改为 `--status blocked` 或 `--status need_clarification`；可附加 `--files a,b` 与 `--verification \"...\"`。）\n"
    )


def run_codex_queue(
    *,
    codex_bin: str,
    thread_id: str,
    message: str,
    resume: bool = True,
    cd: str | None = None,
    remote: str | None = None,
    remote_auth_token_env: str | None = None,
    extra_config: list[str] | None = None,
) -> subprocess.CompletedProcess[str]:
    cmd = [codex_bin, "queue", "--thread", thread_id, "--message", message]
    if resume:
        cmd.append("--resume")
    if cd:
        cmd.extend(["--cd", cd])
    if remote:
        cmd.extend(["--remote", remote])
    if remote_auth_token_env:
        cmd.extend(["--remote-auth-token-env", remote_auth_token_env])
    for cfg in extra_config or []:
        cmd.extend(["-c", cfg])
    return subprocess.run(cmd, text=True, capture_output=True, check=False)


def extract_text_from_content(content: object) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for item in content:
        if isinstance(item, str):
            parts.append(item)
        elif isinstance(item, dict):
            text = item.get("text")
            if isinstance(text, str) and text:
                parts.append(text)
    return "\n".join(parts).strip()


def extract_msg_id_from_text(text: str) -> str | None:
    if not text:
        return None
    matches = MSG_ID_TAG_RE.findall(text)
    return matches[-1] if matches else None


def inspect_transcript_turn(transcript_path: str, turn_id: str | None = None) -> dict:
    """Extract user prompt, matched msg_id, and final assistant message for a turn."""
    result: dict[str, object] = {
        "turn_id": turn_id or "",
        "user_text": "",
        "matched_msg_id": None,
        "assistant_final_text": "",
    }
    if not transcript_path:
        return result
    path = Path(transcript_path).expanduser()
    if not path.is_file():
        return result

    turns: dict[str, dict[str, list[str]]] = {}
    turn_order: list[str] = []
    current_turn = ""

    def ensure_turn(tid: str) -> dict[str, list[str]]:
        if tid not in turns:
            turns[tid] = {"user": [], "assistant": [], "final": []}
            turn_order.append(tid)
        return turns[tid]

    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(event, dict):
                    continue
                etype = event.get("type")
                payload = event.get("payload")
                if not isinstance(payload, dict):
                    payload = {}

                if etype == "turn_context":
                    tid = payload.get("turn_id")
                    if isinstance(tid, str) and tid:
                        current_turn = tid
                        ensure_turn(tid)
                elif etype == "event_msg" and payload.get("type") in ("task_started", "task_complete"):
                    tid = payload.get("turn_id")
                    if isinstance(tid, str) and tid:
                        current_turn = tid
                        ensure_turn(tid)
                    if payload.get("type") == "task_complete":
                        last_msg = payload.get("last_agent_message")
                        if isinstance(last_msg, str) and last_msg.strip():
                            ensure_turn(current_turn or "__last__")["final"].append(last_msg.strip())
                elif etype == "response_item" and payload.get("type") == "message":
                    role = payload.get("role")
                    text = extract_text_from_content(payload.get("content"))
                    if not text:
                        continue
                    bucket = ensure_turn(current_turn or "__last__")
                    if role == "user":
                        bucket["user"].append(text)
                    elif role == "assistant":
                        bucket["assistant"].append(text)
                        if payload.get("phase") == "final_answer":
                            bucket["final"].append(text)
    except OSError:
        return result

    selected_id = ""
    if turn_id and turn_id in turns:
        selected_id = turn_id
    elif turn_order:
        selected_id = turn_order[-1]

    if not selected_id:
        return result

    bucket = turns[selected_id]
    user_text = "\n\n".join(bucket["user"]).strip()
    final_text = (
        bucket["final"][-1]
        if bucket["final"]
        else (bucket["assistant"][-1] if bucket["assistant"] else "")
    )
    result["turn_id"] = selected_id if selected_id != "__last__" else (turn_id or "")
    result["user_text"] = user_text
    result["matched_msg_id"] = extract_msg_id_from_text(user_text)
    result["assistant_final_text"] = final_text
    return result


def read_text_arg(value: str | None, file_path: str | None, label: str) -> str:
    if value is not None and file_path is not None:
        raise BridgeError(f"Specify either --{label} or --{label}-file, not both.")
    if file_path is not None:
        return Path(file_path).expanduser().read_text(encoding="utf-8")
    if value == "-":
        return sys.stdin.read()
    if value is not None:
        return value
    raise BridgeError(f"Missing required --{label} (or --{label}-file).")


def format_event_output(event: dict, as_json: bool) -> str:
    if as_json:
        return json.dumps(event, ensure_ascii=False, indent=2)

    lines = [
        "=== Codex Desktop Push Reply ===",
        f"Source: {event.get('source', 'unknown')}",
        f"Thread: {event.get('thread_id', '')}",
    ]
    if event.get("msg_id"):
        lines.append(f"Msg-ID: {event['msg_id']}")
    if event.get("turn_id"):
        lines.append(f"Turn-ID: {event['turn_id']}")
    if event.get("status"):
        lines.append(f"Status: {event['status']}")
    if event.get("sent_at"):
        lines.append(f"Sent-At: {event['sent_at']}")
    if event.get("cwd"):
        lines.append(f"CWD: {event['cwd']}")
    files = event.get("files")
    if files:
        lines.append("Files: " + ", ".join(str(item) for item in files))
    if event.get("verification"):
        lines.append(f"Verification: {event['verification']}")

    lines.append("")
    summary = event.get("summary") or event.get("last_assistant_message") or "(empty message)"
    lines.append(str(summary).rstrip())

    snap = event.get("review_snapshot")
    if isinstance(snap, dict):
        lines.append("")
        lines.append("=== Review Snapshot (Ground-Truth Git State) ===")
        lines.append(f"HEAD: {snap.get('head_before', '')[:12]} -> {snap.get('head_after', '')[:12]}")
        delta = snap.get("status_delta_files") or []
        lines.append("Status-Delta-Files: " + (", ".join(delta) if delta else "(none)"))
        lines.append(f"Dirty-Files-Total: {snap.get('dirty_files_count', 0)}")
        if snap.get("diff_stat"):
            lines.append("Diff-Stat:")
            lines.append(str(snap["diff_stat"]))

    return "\n".join(lines)


def cmd_bind(args: argparse.Namespace) -> int:
    codex_home = Path(args.codex_home).expanduser()
    state_dir = Path(args.state_dir).expanduser()
    thread_id, _ = resolve_thread_id(args.thread, codex_home=codex_home, state_dir=state_dir)
    meta = inspect_codex_thread(thread_id, codex_home)
    meta["bound_at"] = utc_now_iso()
    inbox_dir_for_thread(thread_id, state_dir)
    saved = save_binding(state_dir, meta)
    if args.json:
        print(json.dumps({"ok": True, "binding_file": str(saved), "binding": meta}, ensure_ascii=False, indent=2))
    else:
        print(f"Bound Codex Desktop thread: {thread_id}")
        print(f"  Name:    {meta.get('thread_name') or '(unnamed)'}")
        print(f"  CWD:     {meta.get('cwd') or '(unknown)'}")
        print(f"  Model:   {meta.get('model') or '(unknown)'}")
        print(f"  Sandbox: {meta.get('sandbox_policy') or '(unknown)'}")
        print(f"  Live:    {meta.get('writer_lock_present')}")
        print(f"  Config:  {saved}")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    codex_home = Path(args.codex_home).expanduser()
    state_dir = Path(args.state_dir).expanduser()
    bound = load_binding(state_dir)
    thread_ref = args.thread or (bound.get("thread_id") if bound else None)

    result: dict[str, object] = {
        "state_dir": str(state_dir),
        "binding_file": str(binding_path(state_dir)),
        "bound": bool(bound),
        "thread": None,
        "unread_inbox_count": 0,
        "stop_hook_installed": _is_bridge_hook_installed(codex_home),
    }

    if thread_ref:
        tid, _ = resolve_thread_id(thread_ref, codex_home=codex_home, state_dir=state_dir)
        meta = inspect_codex_thread(tid, codex_home)
        inbox = inbox_dir_for_thread(tid, state_dir)
        unread = list_inbox_files(inbox)
        result["thread"] = meta
        result["unread_inbox_count"] = len(unread)
        result["inbox_dir"] = str(inbox)

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_threads(args: argparse.Namespace) -> int:
    codex_home = Path(args.codex_home).expanduser()
    sessions = load_session_index(codex_home)
    if args.filter:
        needle = args.filter.lower()
        sessions = [
            s
            for s in sessions
            if needle in str(s.get("thread_name") or "").lower()
            or needle in str(s.get("id") or "").lower()
        ]
    sessions = sessions[: args.limit]
    if args.json:
        print(json.dumps(sessions, ensure_ascii=False, indent=2))
        return 0
    if not sessions:
        print("No Codex sessions found.")
        return 0
    for s in sessions:
        print(f"{s.get('id', '')}\t{s.get('updated_at', '')}\t{s.get('thread_name', '')}")
    return 0


def cmd_send(args: argparse.Namespace) -> int:
    codex_home = Path(args.codex_home).expanduser()
    state_dir = Path(args.state_dir).expanduser()
    codex_bin = find_codex_binary(args.codex_bin)
    thread_id, thread_name = resolve_thread_id(args.thread, codex_home=codex_home, state_dir=state_dir)
    body = read_text_arg(args.message, args.message_file, "message")
    msg_id = args.msg_id or generate_msg_id()

    formatted = format_dispatch_message(
        body=body,
        thread_id=thread_id,
        msg_id=msg_id,
        phase=args.phase,
        state_dir=state_dir,
        script_path=SCRIPT_PATH,
        no_envelope=args.no_envelope,
    )

    # Ensure inbox exists BEFORE calling `codex queue` so fast replies never race.
    inbox = inbox_dir_for_thread(thread_id, state_dir)
    dispatch_ns = time.time_ns()

    snapshot_cwd = Path(args.cd).expanduser() if args.cd else Path.cwd()
    take_snapshot = (not args.no_git_snapshot) and (args.phase in ("task", "review", "optimize"))
    git_before = capture_git_snapshot(snapshot_cwd) if take_snapshot else None

    proc = run_codex_queue(
        codex_bin=codex_bin,
        thread_id=thread_id,
        message=formatted,
        resume=not args.no_resume,
        cd=args.cd,
        remote=args.remote,
        remote_auth_token_env=args.remote_auth_token_env,
        extra_config=args.config,
    )
    if proc.returncode != 0:
        raise BridgeError(
            f"`codex queue` failed (exit={proc.returncode}).\n"
            f"stdout: {proc.stdout.strip()}\n"
            f"stderr: {proc.stderr.strip()}"
        )

    append_history(
        state_dir,
        thread_id,
        {
            "direction": "outbound",
            "sent_at": utc_now_iso(),
            "thread_id": thread_id,
            "thread_name": thread_name,
            "msg_id": msg_id,
            "phase": args.phase,
            "body": body,
            "codex_queue_stdout": proc.stdout.strip(),
            "codex_queue_stderr": proc.stderr.strip(),
        },
    )

    if args.no_wait:
        result = {
            "ok": True,
            "queued": True,
            "thread_id": thread_id,
            "thread_name": thread_name,
            "msg_id": msg_id,
            "phase": args.phase,
            "inbox_dir": str(inbox),
            "stdout": proc.stdout.strip(),
            "stderr": proc.stderr.strip(),
        }
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            print(f"Queued {msg_id} -> thread {thread_id} ({thread_name or 'unnamed'})")
            if proc.stderr.strip():
                print(proc.stderr.strip(), file=sys.stderr)
        return 0

    print(
        f"[codex-bridge] Queued {msg_id} (phase={args.phase}) to thread {thread_id}"
        f"{f' ({thread_name})' if thread_name else ''}; "
        f"waiting via kqueue(EVFILT_VNODE) on {inbox} (zero polling)...",
        file=sys.stderr,
        flush=True,
    )

    def record_progress(ev: dict) -> None:
        if ev.get("status") == "progress":
            append_history(
                state_dir,
                thread_id,
                {"direction": "inbound_progress", "received_at": utc_now_iso(), "event": ev},
            )

    event = wait_for_inbox_message(
        state_dir=state_dir,
        thread_id=thread_id,
        expected_msg_id=None if args.accept_any_stop else msg_id,
        timeout=args.timeout,
        wait_mode=args.wait_mode,
        strict_correlation=args.strict_correlation,
        min_sent_at_ns=dispatch_ns,
        on_event=record_progress,
    )
    assert event is not None

    if take_snapshot:
        review_snap = build_review_diff_snapshot(git_before, snapshot_cwd)
        if review_snap is not None:
            event["review_snapshot"] = review_snap

    append_history(
        state_dir,
        thread_id,
        {
            "direction": "inbound",
            "received_at": utc_now_iso(),
            "thread_id": thread_id,
            "expected_msg_id": msg_id,
            "event": event,
        },
    )
    print(format_event_output(event, as_json=args.json))
    return 0


def cmd_recv(args: argparse.Namespace) -> int:
    """Consume unread pushed messages or block in kqueue(EVFILT_VNODE) until one arrives."""
    codex_home = Path(args.codex_home).expanduser()
    state_dir = Path(args.state_dir).expanduser()
    thread_id, _ = resolve_thread_id(args.thread, codex_home=codex_home, state_dir=state_dir)
    inbox = inbox_dir_for_thread(thread_id, state_dir)

    if args.drain:
        drained: list[dict] = []
        for msg_file in list_inbox_files(inbox):
            try:
                ev = json.loads(msg_file.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(ev, dict):
                continue
            matched, _ = matches_expected_message(
                ev,
                expected_msg_id=args.msg_id,
                wait_mode=args.wait_mode,
                strict_correlation=args.strict_correlation,
            )
            if matched:
                archive_inbox_file(msg_file, thread_id, state_dir)
                append_history(
                    state_dir,
                    thread_id,
                    {"direction": "inbound", "received_at": utc_now_iso(), "event": ev},
                )
                drained.append(ev)
        if args.json:
            print(json.dumps(drained, ensure_ascii=False, indent=2))
        else:
            if not drained:
                print("No unread messages in inbox.")
            for ev in drained:
                print(format_event_output(ev, as_json=False))
                print("")
        return 0

    print(
        f"[codex-bridge] Listening via kqueue(EVFILT_VNODE) on {inbox} (zero polling)...",
        file=sys.stderr,
        flush=True,
    )

    def emit(ev: dict) -> None:
        append_history(
            state_dir,
            thread_id,
            {"direction": "inbound", "received_at": utc_now_iso(), "event": ev},
        )
        print(format_event_output(ev, as_json=args.json), flush=True)

    wait_for_inbox_message(
        state_dir=state_dir,
        thread_id=thread_id,
        expected_msg_id=args.msg_id,
        timeout=args.timeout,
        wait_mode=args.wait_mode,
        strict_correlation=args.strict_correlation,
        continuous=args.continuous,
        on_event=emit,
    )
    return 0


def cmd_reply(args: argparse.Namespace) -> int:
    codex_home = Path(args.codex_home).expanduser()
    state_dir = Path(args.state_dir).expanduser()
    thread_id, _ = resolve_thread_id(args.thread, codex_home=codex_home, state_dir=state_dir)
    summary = read_text_arg(args.summary, args.summary_file, "summary")

    files: list[str] = []
    if args.files:
        for item in args.files:
            for part in item.split(","):
                part = part.strip()
                if part:
                    files.append(part)

    payload = {
        "source": "reply",
        "thread_id": thread_id,
        "msg_id": args.msg_id or "",
        "status": args.status,
        "summary": summary,
        "files": files,
        "verification": args.verification or "",
        "cwd": os.getcwd(),
        "sent_at": utc_now_iso(),
        "sent_at_ns": time.time_ns(),
    }

    delivered = deliver_inbox_message(state_dir, thread_id, payload)
    if args.status != "progress" and args.msg_id:
        mark_msg_replied(state_dir, thread_id, args.msg_id)

    if args.json:
        print(
            json.dumps(
                {"ok": True, "thread_id": thread_id, "msg_id": args.msg_id or "", "delivered": str(delivered)},
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        print(f"Delivered push reply -> {delivered}")
    return 0


def cmd_hook_stop(args: argparse.Namespace) -> int:
    """Codex Desktop Stop hook entrypoint.

    Always fails open: outputs `{}` and exits 0 so it never blocks Codex from stopping.
    """
    state_dir = Path(args.state_dir).expanduser()
    try:
        raw_stdin = "" if sys.stdin.isatty() else sys.stdin.read()
        hook_input = json.loads(raw_stdin) if raw_stdin.strip() else {}
        if not isinstance(hook_input, dict):
            hook_input = {}

        session_id = str(hook_input.get("session_id") or hook_input.get("thread_id") or "").strip()
        if not session_id:
            print("{}")
            return 0

        if args.only_bound:
            bound = load_binding(state_dir)
            if not bound or bound.get("thread_id") != session_id:
                print("{}")
                return 0
        else:
            # Fast-skip threads that have never used this bridge (no inbox dir created yet).
            candidate_inbox = state_dir / "inbox" / sanitize_key(session_id)
            bound = load_binding(state_dir)
            if not candidate_inbox.is_dir() and (not bound or bound.get("thread_id") != session_id):
                print("{}")
                return 0

        turn_id = str(hook_input.get("turn_id") or "")
        transcript_path = str(hook_input.get("transcript_path") or "")
        transcript_info = inspect_transcript_turn(transcript_path, turn_id=turn_id or None)
        matched_msg_id = str(transcript_info.get("matched_msg_id") or "")

        # Avoid duplicate inbox delivery when Codex already pushed a terminal `reply` for this msg_id.
        if matched_msg_id and is_msg_already_replied(state_dir, session_id, matched_msg_id):
            print("{}")
            return 0

        last_message = str(hook_input.get("last_assistant_message") or "").strip()
        if not last_message:
            last_message = str(transcript_info.get("assistant_final_text") or "").strip()

        payload = {
            "source": "stop_hook",
            "hook_event_name": str(hook_input.get("hook_event_name") or "Stop"),
            "thread_id": session_id,
            "turn_id": str(transcript_info.get("turn_id") or turn_id),
            "msg_id": matched_msg_id,
            "transcript_inspected": bool(transcript_path and Path(transcript_path).expanduser().is_file()),
            "turn_has_user_text": bool(transcript_info.get("user_text")),
            "status": "turn_stopped",
            "last_assistant_message": last_message,
            "summary": last_message,
            "cwd": str(hook_input.get("cwd") or ""),
            "transcript_path": transcript_path,
            "sent_at": utc_now_iso(),
            "sent_at_ns": time.time_ns(),
        }
        deliver_inbox_message(state_dir, session_id, payload)
    except Exception:
        pass

    print("{}")
    return 0


def build_hook_command(script_path: Path, state_dir: Path, only_bound: bool = False) -> str:
    python_bin = shlex_quote(sys.executable or "python3")
    base = f"{python_bin} {shlex_quote(str(script_path))} hook-stop"
    if state_dir != DEFAULT_STATE_DIR:
        base += f" --state-dir {shlex_quote(str(state_dir))}"
    if only_bound:
        base += " --only-bound"
    return base


def _entry_is_bridge_hook(entry: object) -> bool:
    if not isinstance(entry, dict):
        return False
    hooks = entry.get("hooks")
    if not isinstance(hooks, list):
        return False
    return any(
        isinstance(h, dict)
        and HOOK_MARKER in str(h.get("command") or "")
        and "hook-stop" in str(h.get("command") or "")
        for h in hooks
    )


def _is_bridge_hook_installed(codex_home: Path) -> bool:
    hooks_file = codex_home / "hooks.json"
    if not hooks_file.is_file():
        return False
    try:
        data = json.loads(hooks_file.read_text(encoding="utf-8"))
        stop_hooks = data.get("hooks", {}).get("Stop", [])
        return any(_entry_is_bridge_hook(e) for e in stop_hooks)
    except Exception:
        return False


def cmd_install_hook(args: argparse.Namespace) -> int:
    codex_home = Path(args.codex_home).expanduser()
    state_dir = Path(args.state_dir).expanduser()
    hooks_file = codex_home / "hooks.json"

    if hooks_file.is_file():
        data = json.loads(hooks_file.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise BridgeError(f"Unexpected JSON root in {hooks_file}")
    else:
        data = {"hooks": {}}

    hooks = data.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise BridgeError(f"Unexpected `hooks` field in {hooks_file}")

    stop_hooks = hooks.setdefault("Stop", [])
    if not isinstance(stop_hooks, list):
        raise BridgeError(f"Unexpected `hooks.Stop` field in {hooks_file}")

    command = build_hook_command(SCRIPT_PATH, state_dir, only_bound=args.only_bound)
    new_entry = {
        "matcher": "*",
        "hooks": [
            {
                "type": "command",
                "command": command,
                "timeout_ms": 3000,
            }
        ],
    }

    updated = False
    for idx, entry in enumerate(stop_hooks):
        if _entry_is_bridge_hook(entry):
            stop_hooks[idx] = new_entry
            updated = True
            break
    if not updated:
        stop_hooks.append(new_entry)

    if hooks_file.is_file():
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        backup = hooks_file.with_name(f"hooks.json.bak-codex-bridge-{stamp}")
        shutil.copy2(hooks_file, backup)
        print(f"Backed up existing hooks.json to {backup}")

    codex_home.mkdir(parents=True, exist_ok=True)
    hooks_file.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Installed Stop hook in {hooks_file}:")
    print(f"  {command}")
    print(
        "Note: Codex Desktop may prompt once to trust/enable the new Stop hook in Settings -> Hooks. "
        "Even before enabling the Stop hook, `codex_bridge.py reply` works immediately inside Codex's workspace-write sandbox."
    )
    return 0


def cmd_uninstall_hook(args: argparse.Namespace) -> int:
    codex_home = Path(args.codex_home).expanduser()
    hooks_file = codex_home / "hooks.json"
    if not hooks_file.is_file():
        print(f"No hooks.json found at {hooks_file}")
        return 0

    data = json.loads(hooks_file.read_text(encoding="utf-8"))
    stop_hooks = data.get("hooks", {}).get("Stop", [])
    if not isinstance(stop_hooks, list):
        print("No hooks.Stop array found.")
        return 0

    filtered = [entry for entry in stop_hooks if not _entry_is_bridge_hook(entry)]
    removed = len(stop_hooks) - len(filtered)
    if removed == 0:
        print("No codex_bridge Stop hook entry was present.")
        return 0

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup = hooks_file.with_name(f"hooks.json.bak-codex-bridge-{stamp}")
    shutil.copy2(hooks_file, backup)
    data["hooks"]["Stop"] = filtered
    hooks_file.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Removed {removed} codex_bridge Stop hook entry from {hooks_file} (backup: {backup})")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    codex_home = Path(args.codex_home).expanduser()
    state_dir = Path(args.state_dir).expanduser()
    report: dict[str, object] = {
        "script_path": str(SCRIPT_PATH),
        "state_dir": str(state_dir),
        "codex_home": str(codex_home),
        "checks": {},
    }
    checks: dict[str, object] = report["checks"]  # type: ignore[assignment]

    # 1. codex binary + queue support
    try:
        codex_bin = find_codex_binary(args.codex_bin)
        ver = subprocess.run([codex_bin, "--version"], text=True, capture_output=True, check=False)
        qhelp = subprocess.run([codex_bin, "queue", "--help"], text=True, capture_output=True, check=False)
        checks["codex_cli"] = {
            "ok": ver.returncode == 0 and qhelp.returncode == 0,
            "binary": codex_bin,
            "version": ver.stdout.strip(),
            "queue_supported": qhelp.returncode == 0,
        }
    except Exception as exc:
        checks["codex_cli"] = {"ok": False, "error": str(exc)}

    # 2. session_index.jsonl & bound thread
    sessions = load_session_index(codex_home)
    bound = load_binding(state_dir)
    bound_info = inspect_codex_thread(bound["thread_id"], codex_home) if (bound and bound.get("thread_id")) else None
    checks["session_index"] = {
        "ok": (codex_home / "session_index.jsonl").is_file(),
        "path": str(codex_home / "session_index.jsonl"),
        "session_count": len(sessions),
    }
    checks["bound_thread"] = {
        "bound": bool(bound_info),
        "thread_id": bound_info.get("thread_id") if bound_info else None,
        "thread_name": bound_info.get("thread_name") if bound_info else None,
        "cwd": bound_info.get("cwd") if bound_info else None,
        "model": bound_info.get("model") if bound_info else None,
        "writer_lock_present": bound_info.get("writer_lock_present") if bound_info else False,
    }

    # 3. Stop hook registration
    checks["stop_hook"] = {
        "installed": _is_bridge_hook_installed(codex_home),
        "hooks_file": str(codex_home / "hooks.json"),
    }

    # 4. Zero-polling kqueue(EVFILT_VNODE) atomic-inbox self-test
    self_test_id = f"doctor-{uuid.uuid4().hex[:8]}"
    try:
        import threading

        inbox_dir_for_thread(self_test_id, state_dir)
        started = threading.Event()
        result_box: list[dict | None] = []
        err_box: list[BaseException] = []

        def waiter():
            try:
                started.set()
                result_box.append(
                    wait_for_inbox_message(
                        state_dir=state_dir,
                        thread_id=self_test_id,
                        expected_msg_id="doctor_ping",
                        timeout=3.0,
                    )
                )
            except BaseException as exc:
                err_box.append(exc)

        t = threading.Thread(target=waiter, daemon=True)
        t.start()
        started.wait(timeout=1.0)
        deliver_inbox_message(
            state_dir,
            self_test_id,
            {
                "source": "reply",
                "thread_id": self_test_id,
                "msg_id": "doctor_ping",
                "status": "done",
                "summary": "pong",
                "sent_at": utc_now_iso(),
                "sent_at_ns": time.time_ns(),
            },
        )
        t.join(timeout=3.0)
        ok = (not err_box) and bool(result_box and result_box[0] and result_box[0].get("summary") == "pong")
        checks["kqueue_vnode_push"] = {
            "ok": ok,
            "mechanism": "select.kqueue + KQ_FILTER_VNODE (atomic cross-dir rename)",
            "state_dir": str(state_dir),
            **({"error": str(err_box[0])} if err_box else {}),
        }
    except Exception as exc:
        checks["kqueue_vnode_push"] = {"ok": False, "error": str(exc)}
    finally:
        shutil.rmtree(state_dir / "inbox" / self_test_id, ignore_errors=True)
        shutil.rmtree(state_dir / "processed" / self_test_id, ignore_errors=True)

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        for name, info in checks.items():
            print(f"[{name}] {json.dumps(info, ensure_ascii=False)}")

    all_critical_ok = bool(
        checks.get("codex_cli", {}).get("ok") and checks.get("kqueue_vnode_push", {}).get("ok")
    )
    return 0 if all_critical_ok else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="codex_bridge.py",
        description=(
            "Event-driven (zero-polling, sandbox-safe) bridge for commanding Codex Desktop via "
            "`codex queue` and receiving push replies via macOS kqueue(EVFILT_VNODE) atomic inbox."
        ),
    )
    parser.add_argument(
        "--state-dir",
        "--socket-dir",
        dest="state_dir",
        default=str(DEFAULT_STATE_DIR),
        help=f"Directory for inbox/binding/history state (default: {DEFAULT_STATE_DIR})",
    )
    parser.add_argument(
        "--codex-home",
        default=str(DEFAULT_CODEX_HOME),
        help=f"Codex home directory (default: {DEFAULT_CODEX_HOME})",
    )
    parser.add_argument(
        "--codex-bin",
        default=None,
        help="Path to codex binary (auto-detected from Codex Desktop / PATH if omitted)",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    # bind
    p_bind = sub.add_parser("bind", help="Bind default Codex Desktop thread-id (makes --thread optional)")
    p_bind.add_argument("--thread", required=True, help="Target Codex Desktop session UUID or exact name")
    p_bind.add_argument("--json", action="store_true", help="Output JSON")
    p_bind.set_defaults(func=cmd_bind)

    # status
    p_status = sub.add_parser("status", help="Show bound Codex Desktop thread, live lock, and inbox status")
    p_status.add_argument("--thread", default=None, help="Optional thread override")
    p_status.add_argument("--json", action="store_true", help="Output JSON")
    p_status.set_defaults(func=cmd_status)

    # threads
    p_threads = sub.add_parser("threads", help="List recent Codex Desktop threads")
    p_threads.add_argument("--limit", type=int, default=20, help="Max sessions to display")
    p_threads.add_argument("--filter", default="", help="Substring filter on thread name or UUID")
    p_threads.add_argument("--json", action="store_true", help="Output JSON")
    p_threads.set_defaults(func=cmd_threads)

    # send
    p_send = sub.add_parser(
        "send",
        help="Queue a message to Codex Desktop via `codex queue` and wait via kqueue push (zero polling)",
    )
    p_send.add_argument("--thread", default=None, help="Target Codex UUID or name (defaults to bound thread)")
    p_send.add_argument("--message", default=None, help="Message text (use '-' to read from stdin)")
    p_send.add_argument("--message-file", default=None, help="Read message text from file")
    p_send.add_argument(
        "--phase",
        choices=("task", "review", "optimize", "accept", "raw"),
        default="task",
        help="Collaboration phase in the Gemini(Reviewer) <-> Codex(Executor) loop",
    )
    p_send.add_argument("--msg-id", default=None, help="Optional explicit correlation ID")
    p_send.add_argument("--no-envelope", action="store_true", help="Send message text verbatim without protocol wrapper")
    p_send.add_argument("--no-wait", action="store_true", help="Queue message and return immediately without waiting")
    p_send.add_argument("--no-resume", action="store_true", help="Omit --resume when invoking `codex queue`")
    p_send.add_argument("--no-git-snapshot", action="store_true", help="Skip before/after git diff review snapshot")
    p_send.add_argument("--cd", default=None, help="Working directory passed to `codex queue --cd`")
    p_send.add_argument("--remote", default=None, help="Optional `codex queue --remote` app-server endpoint")
    p_send.add_argument("--remote-auth-token-env", default=None, help="Optional `--remote-auth-token-env`")
    p_send.add_argument("-c", "--config", action="append", default=[], help="Extra `-c key=value` for `codex queue`")
    p_send.add_argument(
        "--wait-mode",
        choices=("auto", "reply-only", "stop-only"),
        default="auto",
        help="Which push sources satisfy the wait (default: auto = matching reply or Stop hook)",
    )
    p_send.add_argument(
        "--strict-correlation",
        action="store_true",
        help="Require verified msg_id match even if Stop hook has no transcript_path",
    )
    p_send.add_argument(
        "--accept-any-stop",
        action="store_true",
        help="Accept the next Stop/reply event on this thread without filtering by msg_id",
    )
    p_send.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_SEC,
        help=f"Max seconds to wait for push reply; <=0 waits indefinitely (default: {DEFAULT_TIMEOUT_SEC})",
    )
    p_send.add_argument("--json", action="store_true", help="Output JSON")
    p_send.set_defaults(func=cmd_send)

    # recv / listen (alias)
    p_recv = sub.add_parser(
        "recv",
        aliases=["listen"],
        help="Consume unread inbox message or wait via kqueue(EVFILT_VNODE) (zero polling)",
    )
    p_recv.add_argument("--thread", default=None, help="Target Codex UUID or name (defaults to bound thread)")
    p_recv.add_argument("--msg-id", default=None, help="Optional msg_id filter")
    p_recv.add_argument("--drain", action="store_true", help="Immediately drain all currently unread matching messages without waiting")
    p_recv.add_argument(
        "--wait-mode",
        choices=("auto", "reply-only", "stop-only"),
        default="auto",
        help="Accepted push source filter",
    )
    p_recv.add_argument("--strict-correlation", action="store_true", help="Require exact msg_id match")
    p_recv.add_argument("--continuous", action="store_true", help="Keep printing events instead of exiting on first")
    p_recv.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_SEC, help="Timeout seconds (<=0 infinite)")
    p_recv.add_argument("--json", action="store_true", help="Output JSON")
    p_recv.set_defaults(func=cmd_recv)

    # reply
    p_reply = sub.add_parser("reply", help="Push a structured reply into the thread inbox (sandbox-safe)")
    p_reply.add_argument("--thread", default=None, help="Target Codex UUID or name (defaults to bound thread)")
    p_reply.add_argument("--msg-id", default="", help="Correlation ID from the dispatched message")
    p_reply.add_argument(
        "--status",
        choices=("done", "blocked", "need_clarification", "progress"),
        default="done",
        help="Execution status",
    )
    p_reply.add_argument("--summary", default=None, help="Summary text (use '-' for stdin)")
    p_reply.add_argument("--summary-file", default=None, help="Read summary from file")
    p_reply.add_argument("--files", action="append", default=[], help="Modified files (repeatable or comma-separated)")
    p_reply.add_argument("--verification", default="", help="Verification commands and results")
    p_reply.add_argument("--json", action="store_true", help="Output JSON")
    p_reply.set_defaults(func=cmd_reply)

    # hook-stop
    p_hook = sub.add_parser("hook-stop", help="Codex Desktop Stop hook entrypoint (reads JSON from stdin)")
    p_hook.add_argument("--only-bound", action="store_true", help="Only deliver events for the currently bound thread-id")
    p_hook.set_defaults(func=cmd_hook_stop)

    # install-hook / uninstall-hook
    p_install = sub.add_parser("install-hook", help="Register the fail-open Stop hook in ~/.codex/hooks.json")
    p_install.add_argument(
        "--only-bound",
        action="store_true",
        help="Restrict the installed Stop hook to only forward events for the bound thread-id",
    )
    p_install.set_defaults(func=cmd_install_hook)

    p_uninstall = sub.add_parser("uninstall-hook", help="Remove the codex_bridge Stop hook from ~/.codex/hooks.json")
    p_uninstall.set_defaults(func=cmd_uninstall_hook)

    # doctor
    p_doctor = sub.add_parser("doctor", help="Verify Codex CLI, bound thread, hook state, and kqueue push IPC")
    p_doctor.add_argument("--json", action="store_true", help="Output JSON")
    p_doctor.set_defaults(func=cmd_doctor)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except BridgeError as exc:
        print(f"[codex-bridge] Error: {exc}", file=sys.stderr)
        return 2
    except TimeoutError as exc:
        print(f"[codex-bridge] Timeout: {exc}", file=sys.stderr)
        return 124


if __name__ == "__main__":
    raise SystemExit(main())
