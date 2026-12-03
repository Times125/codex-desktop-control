# codex-desktop-control

[中文](#中文文档) | [English](#english-documentation)

> Codex 黑话让人脑袋爆炸，只有说人话的 AI 工具才是好工具。本 Skill 的作用就是让 **Gemini 负责规划、审查、验收与优化**，让 **Codex Desktop (GPT) 专注干活执行**，通过 `codex queue` + 零轮询事件推送享受真正的 Vibe Coding。
>
> Tired of deciphering cryptic Codex jargon? Let **Gemini handle planning, code review, acceptance, and optimization** while **Codex Desktop (GPT) does the concrete coding and execution** — orchestrated via `codex queue` with strictly zero-polling, kernel event-driven messaging.

---

## 中文文档

### 核心特性

- **严格角色分工（Gemini 审查官 ⇄ Codex 执行官）**：
  - **Gemini**：需求澄清、任务拆解、代码审查、真实 Git Diff 核验、验收签收与优化建议（不直接改动业务源码）。
  - **Codex Desktop (GPT)**：所有具体代码修改、命令执行、构建编译、单元测试与验证输出。
- **严格零轮询（macOS 内核 `kqueue` 事件唤醒）**：
  - 下行通过 `codex queue --thread <UUID> --message <envelope> --resume` 派发。
  - 上行基于 macOS 内核 `select.kqueue()` + `KQ_FILTER_VNODE` 监听 `/tmp/codex-bridge/inbox/<thread_id>/`，源码无任何 `sleep()` 或轮询循环（含 AST 自动化断言）。
- **沙箱原生穿透，免审批弹窗**：
  - `reply` 仅在 `/tmp/codex-bridge/` 内通过跨目录原子 `rename(2)` 投递 JSON 消息，无网络/Socket 系统调用，在 Codex Desktop 默认 `workspace-write`（无联网）沙箱下可直接运行，不触发人工审批弹窗。
- **持久化收件箱，零丢消息**：
  - 即使等待超时或使用 `--no-wait`，Codex 推回的消息也会安全保留在收件箱中，随时可用 `recv` / `recv --drain` 零轮询消费。
- **自动附带真实 Git 审查快照（Review Snapshot）**：
  - 派发前记录基线 `HEAD` 与 `git status`，收到回推瞬间自动计算 `Status-Delta-Files` 与 `git diff --stat`，防止口头汇报与真实改动不一致。
- **可选 `Stop` Hook 自动兜底 + 去重**：
  - 支持 `install-hook --only-bound` 仅对绑定会话启用 Codex Desktop `Stop` Hook，并自动去重已通过 `reply` 回推的消息、过滤队列中前一轮旧 turn 的干扰。

### 通信架构

```text
┌───────────────────────────┐   1. codex queue --thread <UUID> --resume   ┌───────────────────────────────┐
│   Gemini (Antigravity)    │ ──────────────────────────────────────────▶ │     Codex Desktop (GPT)       │
│ 规划 / 审查 / 验收 / 优化  │                                             │ 代码实现 / 命令执行 / 测试验证 │
└───────────────────────────┘                                             └───────────────────────────────┘
              ▲                                                                           │
              │ 3. kqueue(EVFILT_VNODE)                                                   │ 2. codex_bridge.py reply
              │    内核即时唤醒 + 自动附带 Git Diff 快照                                     │    (或可选 Stop Hook)
              │                                                                           ▼
┌─────────────────────────────────────────────────────────────────────────────────────────────────────────┐
│  /tmp/codex-bridge/tmp/  ──(atomic os.replace)──▶  /tmp/codex-bridge/inbox/<thread_id>/<ts>_<id>.json   │
└─────────────────────────────────────────────────────────────────────────────────────────────────────────┘
```

### 环境要求

- **操作系统**：macOS（依赖 `select.kqueue()` `KQ_FILTER_VNODE`）
- **Python**：Python 3.10+（仅使用标准库，零第三方依赖）
- **Codex Desktop**：已安装并登录，且内置 `codex` CLI 支持 `codex queue`

### 安装方式

#### 方式一：安装为全局 Skill（推荐，本机所有项目可用）

```bash
mkdir -p ~/.agents/skills
git clone https://github.com/Times125/codex-desktop-control.git ~/.agents/skills/codex-desktop-control
```

#### 方式二：安装到单个仓库（项目级 Skill）

```bash
mkdir -p .agents/skills
git clone https://github.com/Times125/codex-desktop-control.git .agents/skills/codex-desktop-control
```

### 快速开始

1. **绑定目标 Codex Desktop 会话 `thread-id`**（只需绑定一次，后续命令无需再传 `--thread`）：
   ```bash
   # 查看最近的 Codex Desktop 会话列表
   python3 ~/.agents/skills/codex-desktop-control/scripts/codex_bridge.py threads --limit 10

   # 绑定目标会话 UUID
   python3 ~/.agents/skills/codex-desktop-control/scripts/codex_bridge.py bind --thread <YOUR_THREAD_UUID>

   # 环境自检（检查 codex CLI、绑定状态、kqueue 推送回环）
   python3 ~/.agents/skills/codex-desktop-control/scripts/codex_bridge.py doctor
   ```
2. **在 Gemini (Antigravity) 对话中直接触发使用**：
   - 直接说：「用 `codex-desktop-control` 把这个需求交给 Codex 实现，你负责审查、验收和优化。」
   - Gemini 会自动加载 `SKILL.md`，按 `task → 审查真实 diff → review/optimize → accept` 闭环指挥 Codex Desktop。
3. **手动 CLI 常用命令**：
   ```bash
   BRIDGE="$HOME/.agents/skills/codex-desktop-control/scripts/codex_bridge.py"

   # 派发实现任务并零轮询等待回推
   python3 "$BRIDGE" send --phase task --message "实现 XXX 功能并补充单元测试"

   # 审查退回修改 / 提出优化要求
   python3 "$BRIDGE" send --phase review --message "发现 2 处边界问题：..."
   python3 "$BRIDGE" send --phase optimize --message "请按以下方案优化性能与结构：..."

   # 验收通过（非阻塞通知）
   python3 "$BRIDGE" send --phase accept --no-wait --message "验收通过。"

   # 查看绑定状态 / 消费离线未读消息
   python3 "$BRIDGE" status
   python3 "$BRIDGE" recv --drain

   # （可选）注册仅针对绑定会话生效的 Codex Stop Hook 兜底
   python3 "$BRIDGE" install-hook --only-bound
   ```

### 运行测试

```bash
python3 -m unittest discover -s scripts -p 'test_*.py' -v
```

### 目录结构

```text
codex-desktop-control/
├── README.md                    # 中英文双语说明文档
├── SKILL.md                     # Antigravity Skill 主指令文件
├── references/
│   └── protocol.md              # 详细通信协议、CLI 参数、Stop Hook 与排障手册
├── scripts/
│   ├── codex_bridge.py          # 零轮询事件驱动桥接脚本（纯 Python 标准库）
│   └── test_codex_bridge.py     # 离线单元测试与 kqueue 推送 IPC 回归测试
├── .gitignore
└── LICENSE                      # MIT License
```

---

## English Documentation

### Key Features

- **Strict Role Separation (Gemini Reviewer ⇄ Codex Executor)**:
  - **Gemini**: Requirement scoping, planning, independent code review, ground-truth Git diff inspection, acceptance sign-off, and optimization guidance (does not directly edit implementation files).
  - **Codex Desktop (GPT)**: Concrete code edits, shell commands, builds, test execution, and verification reporting.
- **Strictly Zero Polling (macOS Kernel `kqueue`)**:
  - **Outbound**: Dispatches prompts via `codex queue --thread <UUID> --message <envelope> --resume`.
  - **Inbound**: Blocks on macOS `select.kqueue()` (`KQ_FILTER_VNODE`) watching `/tmp/codex-bridge/inbox/<thread_id>/`. Zero `sleep()` calls or polling loops (enforced via AST test).
- **Sandbox-Safe with Zero Approval Popups**:
  - `reply` delivers messages via atomic cross-directory `rename(2)` inside `/tmp/codex-bridge/` — pure filesystem I/O with zero network/socket syscalls, working smoothly inside Codex Desktop's default `workspace-write` (`network_access: false`) sandbox.
- **Persistent Zero-Loss Inbox**:
  - Replies pushed while Gemini is offline or after a timeout are preserved in `inbox/<thread_id>/` and can be consumed immediately via `recv` or `recv --drain`.
- **Automatic Ground-Truth Git Review Snapshot**:
  - Captures baseline `HEAD` and `git status` before dispatch, then attaches `Status-Delta-Files` and `git diff --stat` upon receiving Codex's reply so Gemini reviews actual workspace changes rather than unverified summaries.
- **Optional Scoped `Stop` Hook Fallback + Deduplication**:
  - `install-hook --only-bound` optionally registers a fail-open Codex Desktop `Stop` hook scoped exclusively to the bound thread, with automatic deduplication against `reply` and queued-turn race filtering.

### Architecture

```text
┌─────────────────────────────┐   1. codex queue --thread <UUID> --resume   ┌─────────────────────────────┐
│    Gemini (Antigravity)     │ ──────────────────────────────────────────▶ │     Codex Desktop (GPT)     │
│ Plan / Review / Verify / QA │                                             │ Code / Build / Test / Fix   │
└─────────────────────────────┘                                             └─────────────────────────────┘
               ▲                                                                           │
               │ 3. kqueue(EVFILT_VNODE)                                                   │ 2. codex_bridge.py reply
               │    Instant kernel wakeup + Git Diff Review Snapshot                       │    (or optional Stop Hook)
               │                                                                           ▼
┌─────────────────────────────────────────────────────────────────────────────────────────────────────────┐
│  /tmp/codex-bridge/tmp/  ──(atomic os.replace)──▶  /tmp/codex-bridge/inbox/<thread_id>/<ts>_<id>.json   │
└─────────────────────────────────────────────────────────────────────────────────────────────────────────┘
```

### Requirements

- **OS**: macOS (uses `select.kqueue()` with `KQ_FILTER_VNODE`)
- **Python**: Python 3.10+ (standard library only, zero third-party packages)
- **Codex Desktop**: Installed locally with a `codex` CLI supporting `codex queue`

### Installation

#### Option 1: Global Skill (Recommended — available in all workspaces)

```bash
mkdir -p ~/.agents/skills
git clone https://github.com/Times125/codex-desktop-control.git ~/.agents/skills/codex-desktop-control
```

#### Option 2: Project-Level Skill

```bash
mkdir -p .agents/skills
git clone https://github.com/Times125/codex-desktop-control.git .agents/skills/codex-desktop-control
```

### Quick Start

1. **Bind your target Codex Desktop `thread-id`** (one-time setup; subsequent commands default to the bound thread):
   ```bash
   # List recent Codex Desktop threads
   python3 ~/.agents/skills/codex-desktop-control/scripts/codex_bridge.py threads --limit 10

   # Bind a thread UUID
   python3 ~/.agents/skills/codex-desktop-control/scripts/codex_bridge.py bind --thread <YOUR_THREAD_UUID>

   # Run environment & kqueue loopback self-check
   python3 ~/.agents/skills/codex-desktop-control/scripts/codex_bridge.py doctor
   ```
2. **Invoke from Gemini (Antigravity)**:
   - Prompt Gemini: *"Use `codex-desktop-control` to have Codex implement feature X while you review, verify, and optimize."*
   - Gemini loads `SKILL.md` and orchestrates the `task → review/optimize → accept` loop automatically without polling.
3. **Common CLI Commands**:
   ```bash
   BRIDGE="$HOME/.agents/skills/codex-desktop-control/scripts/codex_bridge.py"

   # Dispatch a concrete implementation task and wait via kqueue
   python3 "$BRIDGE" send --phase task --message "Implement feature X with unit tests"

   # Send review feedback or optimization instructions
   python3 "$BRIDGE" send --phase review --message "Fix these edge cases: ..."
   python3 "$BRIDGE" send --phase optimize --message "Optimize performance and readability: ..."

   # Non-blocking acceptance sign-off
   python3 "$BRIDGE" send --phase accept --no-wait --message "Accepted."

   # Inspect status or drain unread messages
   python3 "$BRIDGE" status
   python3 "$BRIDGE" recv --drain

   # (Optional) Register Stop Hook fallback scoped to the bound thread only
   python3 "$BRIDGE" install-hook --only-bound
   ```

### Running Tests

```bash
python3 -m unittest discover -s scripts -p 'test_*.py' -v
```

### Repository Layout

```text
codex-desktop-control/
├── README.md                    # Bilingual documentation (Chinese & English)
├── SKILL.md                     # Antigravity Skill instructions
├── references/
│   └── protocol.md              # Full protocol, CLI options, Stop Hook & troubleshooting
├── scripts/
│   ├── codex_bridge.py          # Zero-polling event-driven bridge (Python stdlib only)
│   └── test_codex_bridge.py     # Offline unit & kqueue push-IPC test suite
├── .gitignore
└── LICENSE                      # MIT License
```

### License

[MIT](./LICENSE)
