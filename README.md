# codex-desktop-control

<p align="center">
  <img src="assets/codex-desktop-control-poster.png" alt="Codex Desktop Control 海报：Gemini 审查，Codex 执行，跨平台事件驱动、零轮询" width="440">
</p>

[中文](#中文文档) | [English](#english-documentation)

> Codex 黑话让人脑袋爆炸，只有说人话的 AI 工具才是好工具。本 Skill 的作用就是让 **Gemini 负责规划、审查、验收与优化**，让 **Codex Desktop (GPT) 专注干活执行**，通过 `codex queue` + 跨平台零轮询内核事件推送（支持 **macOS / Windows / Linux**）享受真正的 Vibe Coding。
>
> Tired of deciphering cryptic Codex jargon? Let **Gemini handle planning, code review, acceptance, and optimization** while **Codex Desktop (GPT) does the concrete coding and execution** — orchestrated via `codex queue` with strictly zero-polling, native OS kernel event messaging across **macOS, Windows, and Linux**.

---

## 中文文档

### 核心特性

- **严格角色分工（Gemini 审查官 ⇄ Codex 执行官）**：
  - **Gemini**：需求澄清、任务拆解、代码审查、真实 Git Diff 核验、验收签收与优化建议（不直接改动业务源码）。
  - **Codex Desktop (GPT)**：所有具体代码修改、命令执行、构建编译、单元测试与验证输出。
- **跨平台严格零轮询（纯操作系统内核事件唤醒）**：
  - 下行通过 `codex queue --thread <UUID> --message <envelope> --resume` 派发（Windows 上自动识别 `codex.exe` / `codex.cmd`，对 npm `.cmd` 自动优先直调 `node.exe` 避免 `cmd.exe` 多行转义问题）。
  - 上行按平台原生调用内核目录变更通知（零第三方依赖、零 `sleep()`、含 AST 断言校验）：
    - **macOS / BSD**：`select.kqueue()` + `KQ_FILTER_VNODE`
    - **Windows**：Win32 `FindFirstChangeNotificationW` + `WaitForSingleObject` + `FindNextChangeNotification`
    - **Linux**：`inotify` (`IN_MOVED_TO | IN_CLOSE_WRITE`) + `select.select`
- **沙箱原生穿透，免审批弹窗**：
  - `reply` 仅在本地临时目录（macOS/Linux 为 `/tmp/codex-bridge`，Windows 为 `%TEMP%\codex-bridge`）内通过跨目录原子 `os.replace()` 投递 JSON 消息，无网络/Socket 系统调用，在 Codex Desktop 默认 `workspace-write`（无联网）沙箱下可直接运行，不触发人工审批弹窗。
- **持久化收件箱，零丢消息**：
  - 即使等待超时或使用 `--no-wait`，Codex 推回的消息也会安全保留在收件箱中，随时可用 `recv` / `recv --drain` 零轮询消费。
- **自动附带真实 Git 审查快照（Review Snapshot）**：
  - 派发前记录基线 `HEAD` 与 `git status`，收到回推瞬间自动计算 `Status-Delta-Files` 与 `git diff --stat`，防止口头汇报与真实改动不一致；所有子进程与终端流强制 UTF-8，避免 Windows GBK 乱码报错。
- **可选 `Stop` Hook 自动兜底 + 去重**：
  - 支持 `install-hook --only-bound` 仅对所有已绑定会话启用 Codex Desktop `Stop` Hook，自动适配 macOS/Linux 与 Windows 命令引号格式，并自动去重已通过 `reply` 回推的消息、过滤队列中前一轮旧 turn 的干扰。
- **多会话 / 多仓库并发安全隔离**：
  - 绑定状态按作用域独立存放在 `<STATE_DIR>/bindings/` 下（在 Antigravity 内默认按 `ANTIGRAVITY_CONVERSATION_ID` 逐对话隔离，命令行下默认按 Git 仓库根目录隔离，也支持 `--scope <name>`），多个并行对话/仓库互不覆盖；并支持 `status --all` 查看全部并发绑定与 `unbind` 清理。

### 通信架构

```text
┌───────────────────────────┐   1. codex queue --thread <UUID> --resume   ┌───────────────────────────────┐
│   Gemini (Antigravity)    │ ──────────────────────────────────────────▶ │     Codex Desktop (GPT)       │
│ 规划 / 审查 / 验收 / 优化  │                                             │ 代码实现 / 命令执行 / 测试验证 │
└───────────────────────────┘                                             └───────────────────────────────┘
              ▲                                                                           │
              │ 3. OS Kernel Watcher (零轮询即时唤醒 + Git Diff 快照)                        │ 2. codex_bridge.py reply
              │    macOS: kqueue | Windows: Win32 ChangeNotification | Linux: inotify     │    (或可选 Stop Hook)
              │                                                                           ▼
┌─────────────────────────────────────────────────────────────────────────────────────────────────────────┐
│  <STATE_DIR>/tmp/  ──(atomic os.replace)──▶  <STATE_DIR>/inbox/<thread_id>/<ts>_<id>.json               │
│  (macOS/Linux: /tmp/codex-bridge  |  Windows: %TEMP%\codex-bridge)                                      │
└─────────────────────────────────────────────────────────────────────────────────────────────────────────┘
```

### 环境要求

- **操作系统**：macOS / Windows / Linux
- **Python**：Python 3.10+（仅使用标准库，零第三方依赖）
- **Codex Desktop**：已安装并登录，且内置 `codex` CLI 支持 `codex queue`

### 安装方式

#### macOS / Linux

```bash
# 方式一：安装为全局 Skill（推荐，本机所有项目可用）
mkdir -p ~/.agents/skills
git clone https://github.com/Times125/codex-desktop-control.git ~/.agents/skills/codex-desktop-control

# 方式二：安装到单个仓库（项目级 Skill）
mkdir -p .agents/skills
git clone https://github.com/Times125/codex-desktop-control.git .agents/skills/codex-desktop-control
```

#### Windows (PowerShell)

```powershell
# 方式一：安装为全局 Skill（推荐，本机所有项目可用）
New-Item -ItemType Directory -Force "$env:USERPROFILE\.agents\skills" | Out-Null
git clone https://github.com/Times125/codex-desktop-control.git "$env:USERPROFILE\.agents\skills\codex-desktop-control"

# 方式二：安装到单个仓库（项目级 Skill）
New-Item -ItemType Directory -Force ".agents\skills" | Out-Null
git clone https://github.com/Times125/codex-desktop-control.git ".agents\skills\codex-desktop-control"
```

### 快速开始（推荐操作流程）

#### 第 1 步：在 Codex Desktop 中获取 `thread-id`

1. 打开 **Codex Desktop**，在你的目标项目目录下**新建一个会话**（保持会话打开即可）。
2. 直接在该会话中用自然语言提问：
   ```text
   告诉我当前会话的 thread-id
   ```
3. 复制 Codex 返回的会话 UUID（格式类似 `11111111-1111-4111-8111-111111111111`）。

> 也可以通过 CLI 查看最近的会话列表：
> - macOS / Linux：`python3 ~/.agents/skills/codex-desktop-control/scripts/codex_bridge.py threads --limit 10`
> - Windows (PowerShell)：`python "$env:USERPROFILE\.agents\skills\codex-desktop-control\scripts\codex_bridge.py" threads --limit 10`

#### 第 2 步：在 Antigravity 中启用 Skill 并带上 `thread-id` 提需求

直接在 **Antigravity (Gemini)** 对话中指名使用 `codex-desktop-control`，并把刚才拿到的 `thread-id` 写进你的需求里即可：

```text
使用 codex-desktop-control，thread-id 为 <YOUR_THREAD_UUID>。
请帮我把下面这个需求交给 Codex 实现，你只负责规划、代码审查、验收和优化：
<你的具体需求描述>
```

- **首次使用**：Gemini 会自动完成该 `thread-id` 的绑定与健康检查，随后通过 `codex queue` 向 Codex Desktop 派发任务，并进入操作系统原生内核零轮询等待。
- **自动闭环**：Codex 干完活自动回推后，Gemini 会自动拉取真实 `git diff` 快照进行独立代码审查；若发现问题或可优化点会自动发起 `review` / `optimize` 轮次，全部达标后发送 `accept` 签收并向你汇报。
- **后续对话**：同一会话绑定完成后，后续需求直接说「用 `codex-desktop-control` 继续做 XXX」即可，**无需每次重复填写 `thread-id`**（如需切换会话，直接传入新的 `thread-id` 即可重新绑定）。

#### 第 3 步：（可选）手动 CLI 常用命令

**macOS / Linux：**
```bash
BRIDGE="$HOME/.agents/skills/codex-desktop-control/scripts/codex_bridge.py"

python3 "$BRIDGE" bind --thread <YOUR_THREAD_UUID>
python3 "$BRIDGE" doctor
python3 "$BRIDGE" send --phase task --message "实现 XXX 功能并补充单元测试"
python3 "$BRIDGE" send --phase review --message "发现 2 处边界问题：..."
python3 "$BRIDGE" send --phase optimize --message "请按以下方案优化性能与结构：..."
python3 "$BRIDGE" send --phase accept --no-wait --message "验收通过。"
python3 "$BRIDGE" status
python3 "$BRIDGE" recv --drain
python3 "$BRIDGE" install-hook --only-bound
```

**Windows (PowerShell)：**
```powershell
$BRIDGE = "$env:USERPROFILE\.agents\skills\codex-desktop-control\scripts\codex_bridge.py"

python $BRIDGE bind --thread <YOUR_THREAD_UUID>
python $BRIDGE doctor
python $BRIDGE send --phase task --message "实现 XXX 功能并补充单元测试"
python $BRIDGE send --phase review --message "发现 2 处边界问题：..."
python $BRIDGE send --phase optimize --message "请按以下方案优化性能与结构：..."
python $BRIDGE send --phase accept --no-wait --message "验收通过。"
python $BRIDGE status
python $BRIDGE recv --drain
python $BRIDGE install-hook --only-bound
```

### 运行测试

```bash
# macOS / Linux
python3 -m unittest discover -s scripts -p 'test_*.py' -v

# Windows (PowerShell)
python -m unittest discover -s scripts -p 'test_*.py' -v
```

### 目录结构

```text
codex-desktop-control/
├── README.md                    # 中英文双语说明文档
├── SKILL.md                     # Antigravity Skill 主指令文件
├── references/
│   └── protocol.md              # 详细通信协议、CLI 参数、Stop Hook 与跨平台排障手册
├── scripts/
│   ├── codex_bridge.py          # 跨平台零轮询事件驱动桥接脚本（纯 Python 标准库）
│   └── test_codex_bridge.py     # 离线单元测试与跨平台推送 IPC 回归测试
├── .gitignore
└── LICENSE                      # MIT License
```

---

## English Documentation

### Key Features

- **Strict Role Separation (Gemini Reviewer ⇄ Codex Executor)**:
  - **Gemini**: Requirement scoping, planning, independent code review, ground-truth Git diff inspection, acceptance sign-off, and optimization guidance (does not directly edit implementation files).
  - **Codex Desktop (GPT)**: Concrete code edits, shell commands, builds, test execution, and verification reporting.
- **Cross-Platform Strictly Zero Polling (Native OS Kernel Notifications)**:
  - **Outbound**: Dispatches prompts via `codex queue --thread <UUID> --message <envelope> --resume` (auto-detects `codex.exe` / `codex.cmd` on Windows, bypassing `cmd.exe` via `node.exe` when an npm `codex.cmd` shim is used so multiline UTF-8 messages stay intact).
  - **Inbound**: Zero `sleep()` calls or polling loops (enforced via AST test), Python standard library only:
    - **macOS / BSD**: `select.kqueue()` + `KQ_FILTER_VNODE`
    - **Windows**: Win32 `FindFirstChangeNotificationW` + `WaitForSingleObject` + `FindNextChangeNotification`
    - **Linux**: `inotify` (`IN_MOVED_TO | IN_CLOSE_WRITE`) + `select.select`
- **Sandbox-Safe with Zero Approval Popups**:
  - `reply` delivers messages via atomic cross-directory `os.replace()` inside the local temp directory (`/tmp/codex-bridge` on macOS/Linux, `%TEMP%\codex-bridge` on Windows) — pure filesystem I/O with zero network/socket syscalls, working smoothly inside Codex Desktop's default `workspace-write` (`network_access: false`) sandbox.
- **Persistent Zero-Loss Inbox**:
  - Replies pushed while Gemini is offline or after a timeout are preserved in `inbox/<thread_id>/` and can be consumed immediately via `recv` or `recv --drain`.
- **Automatic Ground-Truth Git Review Snapshot & UTF-8 Safety**:
  - Captures baseline `HEAD` and `git status` before dispatch, then attaches `Status-Delta-Files` and `git diff --stat` upon receiving Codex's reply. Forces UTF-8 on stdio and subprocess pipes to avoid Windows GBK/CP936 decoding errors.
- **Optional Scoped `Stop` Hook Fallback + Deduplication**:
  - `install-hook --only-bound` optionally registers a fail-open Codex Desktop `Stop` hook for all actively bound sessions with platform-appropriate quoting, automatic deduplication against `reply`, and queued-turn race filtering.
- **Multi-Session & Multi-Workspace Concurrency Isolation**:
  - Bindings are stored in isolated scope files under `<STATE_DIR>/bindings/` (automatically scoped per `ANTIGRAVITY_CONVERSATION_ID` inside Antigravity, per Git workspace root in standalone terminals, or via `--scope <name>`), eliminating cross-session overwrites; inspect or clear with `status --all` and `unbind`.

### Architecture

```text
┌─────────────────────────────┐   1. codex queue --thread <UUID> --resume   ┌─────────────────────────────┐
│    Gemini (Antigravity)     │ ──────────────────────────────────────────▶ │     Codex Desktop (GPT)     │
│ Plan / Review / Verify / QA │                                             │ Code / Build / Test / Fix   │
└─────────────────────────────┘                                             └─────────────────────────────┘
               ▲                                                                           │
               │ 3. OS Kernel Watcher (Zero-Polling Wakeup + Git Diff Snapshot)            │ 2. codex_bridge.py reply
               │    macOS: kqueue | Windows: Win32 ChangeNotification | Linux: inotify     │    (or optional Stop Hook)
               │                                                                           ▼
┌─────────────────────────────────────────────────────────────────────────────────────────────────────────┐
│  <STATE_DIR>/tmp/  ──(atomic os.replace)──▶  <STATE_DIR>/inbox/<thread_id>/<ts>_<id>.json               │
│  (macOS/Linux: /tmp/codex-bridge  |  Windows: %TEMP%\codex-bridge)                                      │
└─────────────────────────────────────────────────────────────────────────────────────────────────────────┘
```

### Requirements

- **OS**: macOS, Windows, or Linux
- **Python**: Python 3.10+ (standard library only, zero third-party packages)
- **Codex Desktop**: Installed locally with a `codex` CLI supporting `codex queue`

### Installation

#### macOS / Linux

```bash
# Option 1: Global Skill (Recommended — available in all workspaces)
mkdir -p ~/.agents/skills
git clone https://github.com/Times125/codex-desktop-control.git ~/.agents/skills/codex-desktop-control

# Option 2: Project-Level Skill
mkdir -p .agents/skills
git clone https://github.com/Times125/codex-desktop-control.git .agents/skills/codex-desktop-control
```

#### Windows (PowerShell)

```powershell
# Option 1: Global Skill (Recommended — available in all workspaces)
New-Item -ItemType Directory -Force "$env:USERPROFILE\.agents\skills" | Out-Null
git clone https://github.com/Times125/codex-desktop-control.git "$env:USERPROFILE\.agents\skills\codex-desktop-control"

# Option 2: Project-Level Skill
New-Item -ItemType Directory -Force ".agents\skills" | Out-Null
git clone https://github.com/Times125/codex-desktop-control.git ".agents\skills\codex-desktop-control"
```

### Quick Start (Recommended Workflow)

#### Step 1: Get the `thread-id` from Codex Desktop

1. Open **Codex Desktop** and start a **new session** in your target project directory (keep the session open).
2. Ask Codex directly in that session:
   ```text
   Tell me the thread-id of the current session
   ```
   *(Or in Chinese: `告诉我当前会话的 thread-id`)*
3. Copy the returned session UUID (e.g. `11111111-1111-4111-8111-111111111111`).

> Alternatively, list recent sessions via CLI:
> - macOS / Linux: `python3 ~/.agents/skills/codex-desktop-control/scripts/codex_bridge.py threads --limit 10`
> - Windows (PowerShell): `python "$env:USERPROFILE\.agents\skills\codex-desktop-control\scripts\codex_bridge.py" threads --limit 10`

#### Step 2: Invoke the Skill in Antigravity with Your `thread-id`

In **Antigravity (Gemini)**, invoke `codex-desktop-control` and include the `thread-id` right in your prompt:

```text
Use codex-desktop-control with thread-id <YOUR_THREAD_UUID>.
Delegate the following task to Codex while you handle planning, code review, verification, and optimization:
<Your task description>
```

- **First run**: Gemini automatically binds `<YOUR_THREAD_UUID>`, dispatches the task via `codex queue`, and waits passively via native OS kernel notifications (zero polling).
- **Automated review loop**: Once Codex pushes its reply, Gemini independently inspects the real `git diff` snapshot, sends `review` / `optimize` follow-ups if needed, and closes with `accept` once verified.
- **Subsequent turns**: Once bound, you don't need to repeat the `thread-id` in follow-up prompts — just ask Gemini to continue using `codex-desktop-control` (or pass a new `thread-id` anytime to switch sessions).

#### Step 3: (Optional) Manual CLI Reference

**macOS / Linux:**
```bash
BRIDGE="$HOME/.agents/skills/codex-desktop-control/scripts/codex_bridge.py"

python3 "$BRIDGE" bind --thread <YOUR_THREAD_UUID>
python3 "$BRIDGE" doctor
python3 "$BRIDGE" send --phase task --message "Implement feature X with unit tests"
python3 "$BRIDGE" send --phase review --message "Fix these edge cases: ..."
python3 "$BRIDGE" send --phase optimize --message "Optimize performance and readability: ..."
python3 "$BRIDGE" send --phase accept --no-wait --message "Accepted."
python3 "$BRIDGE" status
python3 "$BRIDGE" recv --drain
python3 "$BRIDGE" install-hook --only-bound
```

**Windows (PowerShell):**
```powershell
$BRIDGE = "$env:USERPROFILE\.agents\skills\codex-desktop-control\scripts\codex_bridge.py"

python $BRIDGE bind --thread <YOUR_THREAD_UUID>
python $BRIDGE doctor
python $BRIDGE send --phase task --message "Implement feature X with unit tests"
python $BRIDGE send --phase review --message "Fix these edge cases: ..."
python $BRIDGE send --phase optimize --message "Optimize performance and readability: ..."
python $BRIDGE send --phase accept --no-wait --message "Accepted."
python $BRIDGE status
python $BRIDGE recv --drain
python $BRIDGE install-hook --only-bound
```

### Running Tests

```bash
# macOS / Linux
python3 -m unittest discover -s scripts -p 'test_*.py' -v

# Windows (PowerShell)
python -m unittest discover -s scripts -p 'test_*.py' -v
```

### Repository Layout

```text
codex-desktop-control/
├── README.md                    # Bilingual documentation (Chinese & English)
├── SKILL.md                     # Antigravity Skill instructions
├── references/
│   └── protocol.md              # Full protocol, CLI options, Stop Hook & cross-platform guide
├── scripts/
│   ├── codex_bridge.py          # Cross-platform zero-polling bridge (Python stdlib only)
│   └── test_codex_bridge.py     # Offline unit & cross-platform push-IPC test suite
├── .gitignore
└── LICENSE                      # MIT License
```

### License

[MIT](./LICENSE)
