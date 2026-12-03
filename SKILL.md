---
name: codex-desktop-control
description: >-
  Orchestrate Codex Desktop (GPT) from Gemini via `codex queue` with strictly zero-polling
  event-driven push messaging (`kqueue` EVFILT_VNODE atomic inbox). Enforces strict role
  separation: Gemini only plans, reviews, verifies, accepts, and optimizes; Codex Desktop
  executes all concrete code edits, shell commands, and tests. Use when the user asks to
  control or command Codex Desktop, delegate implementation to Codex/GPT, run a
  Gemini-reviews-Codex-implements workflow, bind a Codex thread-id, or communicate with
  Codex Desktop without polling.
---

# Codex Desktop Control (Gemini Reviewer ⇄ Codex Executor)

Use this skill to command a live **Codex Desktop** session from Gemini via `codex queue` with **strictly zero-polling, event-driven push messaging**.

## Non-Negotiable Rules

1. **Strict Role Separation**:
   - **Gemini (You)**: Requirement clarification, task scoping, architecture/code review, ground-truth diff verification, acceptance sign-off, and optimization proposals. **Do NOT directly edit project implementation files** while operating in this workflow.
   - **Codex Desktop (GPT)**: All concrete code implementation, refactoring, command execution, build/test runs, and verification evidence generation.
2. **Strictly Zero Polling**:
   - **NEVER** poll with `sleep`, timers, repeated `status` checks, `manage_task` loops, or SQLite/file polling.
   - Dispatch with `codex_bridge.py send` via `run_command` (`BypassSandbox: true`, `WaitMsBeforeAsync: 5000`, `NotificationTimeoutSeconds: 600` or `1800`), then **stop calling tools** and let Antigravity's reactive wakeup resume you automatically when Codex pushes back.
3. **Sandbox Awareness**:
   - `send`, `bind`, `status`, `threads`, `doctor`, and `install-hook` access `~/.codex` and `codex queue`; run them with `BypassSandbox: true`.
   - Codex executes `reply` inside its `workspace-write` (`network_access: false`, `exclude_slash_tmp: false`) sandbox via atomic `/tmp/codex-bridge` file rename — zero network syscalls and zero approval popups.

## Script Location

All commands use the bundled, self-contained script [scripts/codex_bridge.py](./scripts/codex_bridge.py) located inside this skill directory (`<SKILL_DIR>`, typically `~/.agents/skills/codex-desktop-control` or `<repo>/.agents/skills/codex-desktop-control`). Resolve `<SKILL_DIR>` from the path of this `SKILL.md`:

```bash
BRIDGE="<SKILL_DIR>/scripts/codex_bridge.py"
```

## Standard Workflow

### Step 0: Check or Bind Target Codex Desktop `thread-id`

1. Check current binding and live status:
   ```bash
   python3 "<SKILL_DIR>/scripts/codex_bridge.py" status
   ```
2. If not bound, or if the user specifies a different `thread-id` / workspace:
   - If the user did not supply a `thread-id`, ask them for it — tell them they can open a new session in Codex Desktop for this project and simply ask `"告诉我当前会话的 thread-id"` (or `"Tell me the thread-id of the current session"`), or list recent candidates with `threads --limit 10` and confirm which one to use.
   - Bind it once:
     ```bash
     python3 "<SKILL_DIR>/scripts/codex_bridge.py" bind --thread <THREAD_UUID>
     ```
   - Confirm `writer_lock_present: true` (session is open in Codex Desktop) and `cwd` matches the target repository.

### Step 1: Dispatch Implementation Task (`--phase task`)

Formulate a clear, unambiguous specification (goal, target files/boundaries, constraints, verification commands, acceptance criteria). For multi-line instructions, write a temp file or pass `--message-file` to avoid shell quoting issues.

```bash
python3 "<SKILL_DIR>/scripts/codex_bridge.py" send \
  --phase task \
  --timeout 1800 \
  --message "<concrete task specification for Codex>"
```

- Run with `BypassSandbox: true`, `WaitMsBeforeAsync: 5000`, `NotificationTimeoutSeconds: 1800`.
- Once backgrounded, **stop calling tools** and briefly tell the user the `msg_id` has been queued. Wait passively for Antigravity to wake you when the command exits.

### Step 2: Independent Review & Ground-Truth Verification

When woken up by Codex's push reply:

1. Inspect **both** Codex's summary AND the automatically attached `Review Snapshot (Ground-Truth Git State)` (`HEAD`, `Status-Delta-Files`, `Diff-Stat`).
2. Directly read the modified files and `git diff` yourself (read-only) to verify:
   - Requirement alignment & edge cases
   - Logic correctness, error handling, concurrency, and security
   - Real test coverage and execution results (never rely on unverified claims)
   - Code structure, maintainability, and optimization opportunities

### Step 3: Iterate (`review` / `optimize`) or Close (`accept`)

- **Defects or missing tests found** → send actionable fix list (`--phase review`) and wait passively:
  ```bash
  python3 "<SKILL_DIR>/scripts/codex_bridge.py" send \
    --phase review \
    --timeout 1800 \
    --message "<specific issues with file paths, line numbers, and expected fixes>"
  ```
- **Correct, but worth optimizing** → send targeted optimization instructions (`--phase optimize`) and wait passively:
  ```bash
  python3 "<SKILL_DIR>/scripts/codex_bridge.py" send \
    --phase optimize \
    --timeout 1800 \
    --message "<specific performance/readability/architecture improvements>"
  ```
- **All acceptance criteria verified** → send non-blocking sign-off (`--phase accept --no-wait`):
  ```bash
  python3 "<SKILL_DIR>/scripts/codex_bridge.py" send \
    --phase accept \
    --no-wait \
    --message "<acceptance confirmation summary>"
  ```
  Then report the verified outcome, review findings, and checks to the user.

## Recovery & Diagnostics

- **Timed out before Codex finished?** Do **not** re-queue blindly. Because the inbox is persistent, retrieve pending/upcoming replies with zero polling:
  ```bash
  python3 "<SKILL_DIR>/scripts/codex_bridge.py" recv --msg-id <MSG_ID> --timeout 1800
  ```
  Or drain already-arrived unread messages without blocking:
  ```bash
  python3 "<SKILL_DIR>/scripts/codex_bridge.py" recv --drain
  ```
- **Environment health check**:
  ```bash
  python3 "<SKILL_DIR>/scripts/codex_bridge.py" doctor
  ```

## Detailed Protocol & Troubleshooting

See [references/protocol.md](./references/protocol.md) for:
- Full CLI options (`--no-resume`, `--wait-mode`, `--cd`, `--remote`, `--json`, `--no-git-snapshot`)
- Optional Codex Desktop `Stop` Hook fallback (`install-hook --only-bound` / `uninstall-hook`)
- Message deduplication, queued-turn race protection, and audit logs
- Common warnings and troubleshooting
