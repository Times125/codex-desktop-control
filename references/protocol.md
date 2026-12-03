# Codex Desktop Bridge Protocol & Reference

## Architecture Overview

- **Outbound (Gemini → Codex Desktop)**: Invokes `codex queue --thread <UUID> --message <envelope> [--resume]` (auto-detecting `/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex` or `PATH` / `CODEX_BIN`).
- **Inbound (Codex Desktop → Gemini, Zero Polling)**:
  - Uses macOS kernel `select.kqueue()` + `KQ_FILTER_VNODE` (`KQ_NOTE_WRITE | KQ_NOTE_EXTEND | KQ_NOTE_RENAME`) on `/tmp/codex-bridge/inbox/<thread_id>/`.
  - Senders stage JSON in `/tmp/codex-bridge/tmp/` with `fsync`, then atomically `os.replace()` into `inbox/<thread_id>/`.
  - Pure `/tmp` filesystem I/O requires zero network syscalls, so Codex can run `reply` directly inside its `workspace-write` (`network_access: false`, `exclude_slash_tmp: false`) Seatbelt sandbox without approval popups.
  - Messages pushed while Gemini is not actively waiting persist in `inbox/<thread_id>/` until consumed via `send` or `recv` (zero lost messages).

## State Directory Layout (`/tmp/codex-bridge`)

Override via `--state-dir <path>` or `CODEX_BRIDGE_STATE_DIR`:

- `binding.json` — Default bound Codex Desktop `thread_id` and inspected metadata (`cwd`, `model`, `sandbox_policy`).
- `inbox/<thread_id>/*.json` — Unread pushed messages waiting for Gemini.
- `processed/<thread_id>/*.json` — Archived consumed messages.
- `replied/<thread_id>/<msg_id>` — Deduplication markers preventing `Stop` Hook from duplicating an already-delivered terminal `reply`.
- `history/<thread_id>.jsonl` — Full outbound/inbound JSONL audit log.
- `tmp/` — Same-filesystem atomic staging directory.

## Full CLI Subcommands

| Subcommand | Purpose | Key Options |
| --- | --- | --- |
| `bind` | Bind default Codex Desktop thread | `--thread <UUID\|name>`, `--json` |
| `status` | Inspect bound thread, live writer lock, unread count, hook state | `--thread`, `--json` |
| `threads` | List recent sessions from `~/.codex/session_index.jsonl` | `--limit N`, `--filter STR`, `--json` |
| `send` | Queue task/review/optimize/accept message and wait via `kqueue` | `--phase {task,review,optimize,accept,raw}`, `--message` / `--message-file`, `--no-wait`, `--no-resume`, `--no-git-snapshot`, `--cd`, `--wait-mode {auto,reply-only,stop-only}`, `--timeout SEC`, `--json` |
| `recv` (`listen`) | Consume unread inbox message or wait via `kqueue` | `--msg-id`, `--drain`, `--continuous`, `--timeout SEC`, `--json` |
| `reply` | Push structured reply from Codex into inbox | `--thread`, `--msg-id`, `--status {done,blocked,need_clarification,progress}`, `--summary` / `--summary-file`, `--files`, `--verification` |
| `hook-stop` | Codex Desktop `Stop` Hook entrypoint (fail-open `{}`) | `--only-bound` |
| `install-hook` | Register `Stop` Hook in `~/.codex/hooks.json` (with backup) | `--only-bound` |
| `uninstall-hook` | Remove `codex_bridge.py` entry from `~/.codex/hooks.json` | — |
| `doctor` | Check Codex CLI, bound thread, hook status, and `kqueue` push self-test | `--json` |

## Optional `Stop` Hook Fallback

Codex actively calling `reply` works out of the box with zero global config changes. If you also want automatic fallback wakeup whenever Codex ends a turn without running `reply` (for example, when it pauses to ask a clarifying question):

```bash
python3 "<SKILL_DIR>/scripts/codex_bridge.py" install-hook --only-bound
```

1. A timestamped backup of `~/.codex/hooks.json` is created automatically; existing hooks are preserved.
2. In Codex Desktop (`Settings -> Hooks`), trust/enable the newly registered `Stop` hook if prompted.
3. Deduplication & queued-turn race protection:
   - If Codex already pushed a terminal `reply` for `msg_id`, `hook-stop` skips dropping a duplicate.
   - If an earlier queued turn finishes before the target `msg_id` turn, `hook-stop` parses `transcript_path` for `turn_id` and the waiter ignores unrelated earlier turns automatically.

## Troubleshooting

- **`Warning: message was queued, but could not resume thread ... start a local daemon`**: Harmless when Codex Desktop already has the thread open in its built-in app-server; the message is queued and processed automatically by Codex Desktop. Pass `--no-resume` if you want to suppress the warning.
- **Switching projects or sessions**: Run `bind --thread <NEW_UUID>` (or override per-command with `--thread <UUID>` or `CODEX_BRIDGE_THREAD_ID`).
- **Verifying after a reboot**: `/tmp/codex-bridge` is cleared across macOS reboots; simply run `bind --thread <UUID>` once after rebooting (or set `CODEX_BRIDGE_STATE_DIR` to a persistent path).
