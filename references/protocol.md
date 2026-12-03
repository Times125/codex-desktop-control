# Codex Desktop Bridge Protocol & Reference

## Architecture Overview

- **Outbound (Gemini → Codex Desktop)**: Invokes `codex queue --thread <UUID> --message <envelope> [--resume]` with automatic cross-platform CLI detection:
  - **macOS**: `/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex`, `/Applications/ChatGPT.app/Contents/Resources/codex`, `/usr/local/bin/codex`, or `PATH` / `CODEX_BIN`.
  - **Windows**: `codex.exe` / `codex.cmd` on `PATH`, `%LOCALAPPDATA%\Programs\{Codex,ChatGPT}\resources\...`, `%ProgramFiles%\{Codex,ChatGPT}\resources\...`, `%USERPROFILE%\.cargo\bin\codex.exe`, `%APPDATA%\npm\codex.{exe,cmd}`, or `CODEX_BIN`. When an npm `codex.cmd` shim is resolved alongside `node_modules\@openai\codex\bin\codex.js`, the bridge invokes `node.exe` directly to avoid `cmd.exe` multiline-argument escaping bugs.
  - **Linux**: `PATH` (`codex`) or `CODEX_BIN`.
- **Inbound (Codex Desktop → Gemini, Zero Polling)**:
  - Uses each OS's native kernel directory-change notification API (zero `sleep()`, zero polling, Python standard library only):
    - **macOS / BSD**: `select.kqueue()` + `KQ_FILTER_VNODE` (`KQ_NOTE_WRITE | KQ_NOTE_EXTEND | KQ_NOTE_RENAME`).
    - **Windows**: Win32 `kernel32.dll` `FindFirstChangeNotificationW` (`FILE_NOTIFY_CHANGE_FILE_NAME | FILE_NOTIFY_CHANGE_SIZE | FILE_NOTIFY_CHANGE_LAST_WRITE`) + `WaitForSingleObject` + `FindNextChangeNotification` (re-armed before rescanning to eliminate TOCTOU races).
    - **Linux**: `inotify_init1` + `inotify_add_watch` (`IN_MOVED_TO | IN_CLOSE_WRITE`) + `select.select`.
  - Senders stage JSON in `<STATE_DIR>/tmp/` with `fsync`, then atomically `os.replace()` into `<STATE_DIR>/inbox/<thread_id>/`.
  - Pure local temp-dir filesystem I/O requires zero network syscalls, so Codex can run `reply` directly inside its `workspace-write` (`network_access: false`) sandbox without approval popups.
  - Messages pushed while Gemini is not actively waiting persist in `inbox/<thread_id>/` until consumed via `send` or `recv` (zero lost messages).
  - All subprocesses and stdio streams explicitly enforce UTF-8 (`encoding="utf-8", errors="replace"`) to prevent Windows GBK/CP936 decoding crashes on Unicode/Chinese text.

## State Directory Layout

Default `<STATE_DIR>` (override via `--state-dir <path>` or `CODEX_BRIDGE_STATE_DIR`):
- **macOS / Linux**: `/tmp/codex-bridge`
- **Windows**: `%TEMP%\codex-bridge` (e.g. `C:\Users\<user>\AppData\Local\Temp\codex-bridge`)

Layout:
- `bindings/` — Scoped binding files isolated per Antigravity conversation (`conv_<hash>.json`), per git workspace (`ws_<hash>.json`), per custom `--scope` (`custom_<name>_<hash>.json`), or explicit `global.json`. Prevents concurrent sessions/workspaces from overwriting each other (legacy top-level `binding.json` is never reused across mismatched workspaces).
- `inbox/<thread_id>/*.json` — Unread pushed messages waiting for Gemini.
- `processed/<thread_id>/*.json` — Archived consumed messages.
- `replied/<thread_id>/<msg_id>` — Deduplication markers preventing `Stop` Hook from duplicating an already-delivered terminal `reply`.
- `history/<thread_id>.jsonl` — Full outbound/inbound JSONL audit log.
- `tmp/` — Same-volume atomic staging directory.

## Full CLI Subcommands

Global options (before subcommand): `--state-dir`, `--codex-home`, `--codex-bin`, `--scope <auto|conversation|workspace|global|custom-name>`.

| Subcommand | Purpose | Key Options |
| --- | --- | --- |
| `bind` | Bind default Codex Desktop thread for the current scope | `--thread <UUID\|name>`, `--json` |
| `unbind` | Remove the current scope's binding (or all bindings) | `--all`, `--json` |
| `status` | Inspect bound thread, live writer lock, unread count, hook state | `--thread`, `--all`, `--json` |
| `threads` | List recent sessions from `~/.codex/session_index.jsonl` (`%USERPROFILE%\.codex\session_index.jsonl`) | `--limit N`, `--filter STR`, `--json` |
| `send` | Queue task/review/optimize/accept message and wait via OS kernel watcher | `--phase {task,review,optimize,accept,raw}`, `--message` / `--message-file`, `--no-wait`, `--no-resume`, `--no-git-snapshot`, `--cd`, `--wait-mode {auto,reply-only,stop-only}`, `--timeout SEC`, `--json` |
| `recv` (`listen`) | Consume unread inbox message or wait via OS kernel watcher | `--msg-id`, `--drain`, `--continuous`, `--timeout SEC`, `--json` |
| `reply` | Push structured reply from Codex into inbox | `--thread`, `--msg-id`, `--status {done,blocked,need_clarification,progress}`, `--summary` / `--summary-file`, `--files`, `--verification` |
| `hook-stop` | Codex Desktop `Stop` Hook entrypoint (fail-open `{}`) | `--only-bound` |
| `install-hook` | Register `Stop` Hook in `~/.codex/hooks.json` (`%USERPROFILE%\.codex\hooks.json`) with backup | `--only-bound` |
| `uninstall-hook` | Remove `codex_bridge.py` entry from `hooks.json` | — |
| `doctor` | Check Codex CLI, bound thread, hook status, and kernel push self-test | `--json` |

## Optional `Stop` Hook Fallback

Codex actively calling `reply` works out of the box with zero global config changes. If you also want automatic fallback wakeup whenever Codex ends a turn without running `reply` (for example, when it pauses to ask a clarifying question):

```bash
# macOS / Linux
python3 "<SKILL_DIR>/scripts/codex_bridge.py" install-hook --only-bound
```

```powershell
# Windows (PowerShell)
python "<SKILL_DIR>\scripts\codex_bridge.py" install-hook --only-bound
```

1. A timestamped backup of `hooks.json` is created automatically; existing hooks are preserved.
2. On Windows, the generated hook command uses native Windows double-quoting (`"C:\...\python.exe" "C:\...\codex_bridge.py" hook-stop --only-bound`).
3. In Codex Desktop (`Settings -> Hooks`), trust/enable the newly registered `Stop` hook if prompted.
4. Deduplication & queued-turn race protection:
   - If Codex already pushed a terminal `reply` for `msg_id`, `hook-stop` skips dropping a duplicate.
   - If an earlier queued turn finishes before the target `msg_id` turn, `hook-stop` parses `transcript_path` for `turn_id` and the waiter ignores unrelated earlier turns automatically.

## Troubleshooting

- **`Warning: message was queued, but could not resume thread ... start a local daemon`**: Harmless when Codex Desktop already has the thread open in its built-in app-server; the message is queued and processed automatically by Codex Desktop. Pass `--no-resume` if you want to suppress the warning.
- **Windows `codex` binary not found**: Ensure `codex.exe` or `codex.cmd` is on `PATH`, or pass `--codex-bin "C:\path\to\codex.exe"` / set `CODEX_BIN`.
- **Windows multi-line messages**: Prefer `--message-file <path>` when passing long Markdown specifications from PowerShell/CMD to avoid shell quoting surprises.
- **Switching projects or sessions**: Run `bind --thread <NEW_UUID>` (or override per-command with `--thread <UUID>` or `CODEX_BRIDGE_THREAD_ID`).
- **Verifying after a reboot**: Temporary directories (`/tmp/codex-bridge` or cleaned `%TEMP%`) may be cleared across reboots; run `bind --thread <UUID>` once after rebooting (or set `CODEX_BRIDGE_STATE_DIR` to a persistent path).
