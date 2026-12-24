<div align="center">

<img src="plugin/agy-codex/assets/logo.svg" width="84" height="84" alt="Agy Codex Logo" />

# Agy Codex

**Antigravity（Neon）× 本机 Codex CLI 双向实时协同开发插件（v1.8.4）**

[简体中文](README.md) | [English](README.en.md) | [更新日志](CHANGELOG.md) | [架构与目录导航](docs/ARCHITECTURE.md) | [Agent 安装指南](docs/INSTALL_AGENT.md)

[![Platform](https://img.shields.io/badge/Antigravity-2.0%20Plugin-0F766E?style=flat-square)](https://antigravity.google)
[![Release](https://img.shields.io/badge/Release-v1.8.4-0D9488?style=flat-square)](https://github.com/Chino0w0/agy-codex/releases/tag/v1.8.4)
[![Python](https://img.shields.io/badge/Python-3.11%2B-0891B2?style=flat-square)](https://www.python.org/)
[![License](https://img.shields.io/badge/License-MIT-334155?style=flat-square)](LICENSE)

</div>

---

## 为什么做 Agy Codex？

日常复杂开发中，**Antigravity（Neon）** 和 **Codex CLI 中的 GPT / 自定义多模型** 具有天然互补的能力边界：

- **Antigravity（Neon）** 擅长理解模糊需求、吃透全局项目上下文、规划架构、拆解任务并与人自然交互，是天生的**总指挥与把关者**；
- **Codex / GPT 等执行模型** 编码扎实、重构稳健、审查犀利，但直接单独驱动时往往容易**防御性过强**（反复确认不敢下手）或因**指令边界不清**而跑偏。

**Agy Codex** 不是简单的命令行套壳，而是把两者打通成一套**可视、可插话、可隔离并行、可同线程续聊**的双向实时协作工作流：你只需像平时一样与 Antigravity 沟通目标，Antigravity 负责梳理上下文与清晰契约，自动把编码、重构、排障、代码审查与多路调研派发给本机 Codex CLI 执行，全过程在右侧工作台实时透明呈现，人机都能随时盘中纠偏、拍板与续聊，最后由 Antigravity 验收 Diff 并汇总交付。

```mermaid
flowchart LR
    U["你（提出目标 / 随时在侧边栏插话续聊）"] --> A["Antigravity / Neon\n意图理解、架构拆解、滚动验收"]
    A -- "清晰有界任务契约\n(背景 / 锚点文件 / 验收标准)" --> B["RuntimeBroker (OS-ACL IPC)\n+ codex app-server --stdio"]
    B -- "实时步骤流 / Token 遥测 / 盘中提问" --> W["右侧 Sidecar 连续对话工作台\n实时插话 / 悬浮定位 / Diff 统计 / 裁决卡"]
    W -- "盘中插话 / 同线程自由续聊 / 停止" --> B
    B -- "结构化交接 + 实测 Git Diff\n(改动 / 验证 / 待拍板冲突)" --> A
    A -- "浏览器 / 生图等专有能力" --> N["Antigravity 原生子代理"]
```

---

## 联动特点：Antigravity × Codex 到底强在哪里？

| 联动维度 | 传统单 Agent / 裸跑 CLI | Agy Codex 双向联动体验 |
| :--- | :--- | :--- |
| **路由与切换** | 每次手工复制粘贴 Prompt 与文件路径 | 安装即自动接管通用研发子任务，浏览器/生图等专有代理自动放行；顶部开关一键秒切 100% 原生 |
| **执行透明度** | 漫长黑盒等待，只能等跑完才知道跑偏 | `app-server` 实时推送思考阶段、命令/MCP 执行流、上下文占用与 Token 命中率，右侧工作台秒级可见 |
| **盘中纠偏** | 方向歪了只能硬杀重跑、浪费上下文 | 主 Agent 与用户均可在运行中直接发起 **盘中实时插话（Live Steer）**，不打断当前轮次即可补充约束 |
| **冲突拍板** | 反复多轮试探或瞎猜乱改 | 子代理先通读锚点文件，遇规则冲突立刻停写并一次性输出编号裁决单 / 盘中提问，原线程无缝续接 |
| **多路并行** | 多个任务改同一目录互相踩踏 | 多路写任务自动分配独立 **Git Worktree 分支** 并发运行，滚动验收合并互不干扰 |
| **上下文隔离** | 容易把插件测试记录塞满个人桌面历史 | 默认使用插件私有 `CODEX_HOME` 与 24h 自动销毁（可 Pin 永久保留），个人 Codex Desktop 零污染 |

---

## v1.8.4 正式发布亮点（含 v1.8.3 核心升级）

- **主 Agent 主动协同与微型实时进展脉搏（v1.8.4）**：派发后主 Agent 先核查上下游调用链、共享契约与回归用例而非立刻干等 120s；已授权运行中任务通过 `get_codex_task_status` / `wait_codex_task` 输出脱敏单行最新计划（`latest_commentary`）、最近三步（`recent_steps`）、报错与隔离写工作树改动清单（`live_touched_files`，最多 10 个路径、全锁外 5 秒节流采样），跨会话/未授权严格零暴露。
- **`needs_guidance` 异常早唤醒与游标防热循环（v1.8.4）**：运行中任务首次触发 `loop_warning`、180 秒无输出 `stalled` 或连续 3 次非零 shell 命令退出时，`wait_codex_task` 立刻早唤醒返回 `wake_reason="needs_guidance"` 与 `guidance_seq`，支持盘中 `steer_codex_task` 秒纠偏并用 `after_guidance_seq` 续等不自旋。
- **宿主 MCP 未拉起恢复引导与全状态回归（v1.8.4）**：工作台横幅、路由钩子与双语自检指南统一覆盖 `MCP_SERVER_STATUS_DISABLED_BY_ADMIN` 及全部 7 种未连接状态，未就绪时毫秒级回退原生子代理并清晰指引重启 Antigravity 恢复。
- **按模型并发上限、输入法/交互保护与引擎全面加固（v1.8.3）**：支持「模型与配置 -> 按模型设置并发上限」（如全局 5、高价模型限 1，满槽原子拒绝 `model_capacity_exhausted` 并保留原线程与草稿）；后台刷新零打断中文 IME 组字、悬停浮层与滚动位置；二段停止确认与 `delivery_unknown` 强停保护；`Stop` 会话级防漏等提醒；Broker 空闲版本热交接、超时归因（`agent` / `user` / `timeout` / `system`）、私有 OAuth 过期重登与目录同步/Junction 隔离加固。

## 核心功能全景

### 1. 深度打磨的 A2A 协作路由与交接契约
- **安装即自动联动，专有能力智能放行**：通过 Antigravity `SessionStart` / `PreToolUse` / `PreInvocation` 生命周期钩子，自动将编码实现、重构、排障、多文件只读调研、代码审查与并行任务派给 Codex；`browser`、`image-generator` 等 Antigravity 专有子代理自动原样放行。
- **工作台入口**：Sidecar 就绪后，主 Agent 会在最终答复末尾提供一次 `[Open Agy Codex]`。任务运行期间可以从 Plugins 打开工作台。
- **防防御过度 & 一次性预检熔断**：内置角色约束与 Single-Pass Precheck——子代理动手前先读完参考文件，发现需求与源码冲突时停写并一次性列出编号决策项交回拍板，避免无休止拉锯。
- **多模型 & 跨网关友好**：完整支持官方 Codex 账号、本地 `models-catelog.local.json` 自定义模型目录、多 Provider / 推理强度预设与非 OpenAI 网关容错（如 DeepSeek 等），对正常退出仅未附 JSON 块的回复自动温和降噪展示原文，不再满屏标红误报崩溃。

### 2. 盘中实时插话（Live Steer）与常驻 Broker 引擎
- **派发后的协作**：主 Agent 打开一次进度卡后，先查上下游调用、核对接口约束或准备回归用例。通过授权后，`get_codex_task_status` 会显示最新计划、最近三步操作和报错。独立工作树中的写任务还会列出最多十个有改动的文件。比如，调用方要求兼容旧字段，但 Codex 正准备删除该字段，主 Agent 就可以用 `steer_codex_task` 补充调用位置和兼容要求。
- **异常提醒**：当任务陷入循环、连续 180 秒没有活动或命令连续三次以非零状态退出时，正在进行的 `wait_codex_task` 会提前返回 `needs_guidance`。主 Agent 应先核查报错和步骤，必要时补充线索，然后用 `after_guidance_seq` 按任务传回已处理的 `guidance_seq`，继续等待未完成项。进度卡只展示状态，MCP 不会自动唤醒主 Agent。交付前须逐项确认终态并验收结果。
- **解耦实时通道与持久化**：通过 OS-ACL 权限保护的本机常驻 `RuntimeBroker`（Windows 仅当前用户 DACL Named Pipe / POSIX `0o600` Unix Socket）托管 `codex app-server --stdio` 连接池，即使 `persist=false` 的临时无痕只读任务也能享受实时插话、Token 遥测与全量步骤流。
- **盘中双向沟通**：支持主 Agent（`steer_codex_task`）与人类用户在右侧工作台运行中实时插话，带 `expected_turn_id` / `expected_control_seq` / `request_id` 幂等防撞机制，迟到插话自动保留草稿并支持「作为下一轮发送」；Codex 发起 `requestUserInput` 提问时，正在等待的主 Agent 会收到待答提示。
- **重连与停止确认**：工作台会根据 Broker 进程、任务记录和上游回执核实执行状态。遇到“停止未确认”时，请先刷新任务状态。强停 Broker 会影响所有会话，且无法保证所有子进程都已退出。
- **工作台重载**：升级后可通过顶部横幅重载 Sidecar。工作台会检查新实例是否就绪，MCP 需要单独刷新。

### 3. 类对话框连续聊天工作台（v1.8.1 全面升级）
- **同线程连续对话流**：在「动态」标签页中按 Turn 1 -> Turn N 纵向连续展示完整线程对话（取消割裂页面的「第 1 轮 | 第 2 轮」切页栏）；较早已完成轮次自动折叠为紧凑步骤摘要且按 `run_id` 懒加载缓存，历史轮次的指令、Diff、控制审计记录仍可在对应子标签页按需切换查看。
- **左侧极简悬浮 Prompt 定位条**：多轮或含插话线程自动在左侧贴边浮现极窄定位轨（蓝色 = 主 Agent 指令、绿色 = 用户续聊、细短刻度 = 盘中插话）；支持滚动联动高亮（Scroll Spy）、无缝桥接悬停展开磨砂预览卡（带 200ms 离开防抖），点击节点平滑定位到对应气泡并柔和边框高亮。
- **底部统一自然聊天框 & 人类自由续聊**：运行中为「执行中，发送将实时插话...」（带红色「停止」），结束后自然承接为「继续在此线程对话...」，盘中打字期间任务恰好结束时弹出温和内联提示防止误发；用户侧续聊自动标为绿色「用户消息」气泡并允许自由文本自然结单（不强迫输出 JSON），自动对末尾重复回复去重并隐藏纯聊天轮次的空步骤折叠条。
- **零闪烁渲染与 <50ms 会话切换**：采用 Option C 槽位级增量更新（字体不闪、不丢滚动位与输入焦点）；Sidecar 后台异步同步 Antigravity 原生会话标题，统一展示为 `<项目名> / <主会话名>`（无项目时为 `Conversation / <主会话名>`）；默认自动跟随当前活跃主对话，但手动切去查看其他会话或正在输入/留有草稿时坚决不抢焦点。

### 4. 并行隔离、完整 Diff 统计与独立反方审查
- **多路 Git Worktree 并发隔离**：同时派发多个独立写任务时自动创建隔离 Worktree 分支并行推进，滚动验收合并互不冲突，支持基于原配置在新分支重试（`retry`）或只读分叉（`fork`）。
- **全量 Diff 统计与实时预览**：Diff 标签页自动汇总已跟踪改动与安全未跟踪新建文本文件（<=64 KiB，全链路凭据脱敏）的标准 Unified Diff 与 `+新增 / -删除` 行数统计，并支持非 Worktree / 运行中任务的实时 Diff 预览；只读任务无改动时给出清晰说明。
- **独立反方代码审查 & 原生 Git 速审**：内置只读反方审查技能（`codex-second-opinion`）与原生 Git `review_target` 审查，专门用跨模型挑刺视角捕捉并发竞争、边界缺陷与回归风险。

### 5. 隐私安全与个人 Codex 零污染
- **私有隔离存储 & 24h 自动留存**：可续聊子代理会话默认保存在插件私有 `CODEX_HOME`，绝不写入或弄乱你的个人 Codex Desktop 历史；已结束的临时线程默认 24 小时后自动物理清理（统计指标保留在聚合账本中），重要任务可随时「Pin 固定」永久留存或「立即销毁」。
- **独立私有 OAuth & 全链路脱敏**：可选在插件私有目录一键登录官方 OAuth（绝不读取或复制个人 `~/.codex/auth.json`）；日志、简报、Diff、控制事件与跨会话投影全面脱敏，Windows 全链路静默子进程零黑窗。

---

## 项目架构与模块职责

插件采用纯 Python 3.11+ 标准库后端与 esbuild 打包的单文件前端工作台，按单一职责清晰分层（完整“改什么去哪里”速查与目录导航见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)）：

| 层次 | 目录 / 模块 | 核心职责 |
| :--- | :--- | :--- |
| **宿主路由与作用域** | `server/routing_hook.py`、`codex_scope.py` | 处理 `SessionStart` / `PreToolUse` / `PreInvocation` / `Stop` 路由接管、`sidecar_ready` 提示与回环原生会话标题同步 |
| **MCP 编排与实时脉搏** | `server/mcp_server.py`、`mcp_schemas.py`、`run_state.py`、`run_execution.py`、`run_lifecycle.py`、`run_capacity.py`、`run_errors.py`、`cancel_reason.py`、`codex_pulse.py`、`codex_live_progress.py`、`codex_briefs.py`、`codex_version.py` | 严格暴露 10 个模型工具与 app-only 管理工具，编排并发准入、运行中脉搏与 `needs_guidance` 游标、Broker/CLI 执行流、离线自愈、取消归因与只读 Diff 预览 |
| **常驻运行时 Broker** | `server/runtime_broker.py`、`broker_storage.py`、`broker_ipc.py`、`codex_app_server_client.py`、`codex_broker_telemetry.py` | OS-ACL 本机 IPC 常驻管理 `codex app-server --stdio` 进程池、盘中插话/提问、终态回写、临时无痕线程与全量步骤/Token 归一化 |
| **CLI、进程、Git 与体检** | `server/codex_run.py`、`codex_process.py`、`codex_git.py`、`codex_doctor.py` | 命令拼装、跨平台进程树管理（Windows 无黑窗）、Git Worktree 隔离、图片安全校验与 `doctor` 体检 |
| **目录、配置与私有存储** | `server/codex_catalog.py`、`codex_catalog_sync.py`、`codex_storage.py`、`codex_workbench_config.py`、`codex_oauth.py` | 模型发现、隔离白名单预设、数据目录与私有 `CODEX_HOME` 回执锁、隔离私有 OAuth 登录 |
| **交接、恢复、统计与留存** | `server/codex_handoff.py`、`codex_recovery.py`、`codex_telemetry.py`、`codex_local_sessions.py`、`codex_retention.py`、`codex_probe.py`、`codex_updater.py` | 严格 Handoff 解码与脱敏、持久化策略、SQLite/Rollout 扫描、账本统计、24h 自动销毁、连通性探针与 GitHub 更新 |
| **Sidecar HTTP 与前端** | `server/sidecar_server.py` + `ui-src/`（`styles.css`、`transport.ts`、`popover.ts`、`controllers/`、`views/`，含 `views/model_manager.ts` 与 `controllers/model_manager.ts`） | 带确定性会话令牌、Origin 校验与一键热重载的本机工作台服务，以及编译内联为单文件 `assets/app.html` 的四标签连续流 UI |

各子目录均提供面向开发者与 AI 的独立导航指南：[docs/README.md](docs/README.md) | [plugin/agy-codex/README.md](plugin/agy-codex/README.md) | [server/README.md](plugin/agy-codex/server/README.md) | [ui-src/README.md](plugin/agy-codex/ui-src/README.md) | [tests/README.md](tests/README.md) | [profiles/README.md](profiles/README.md)

---

## 环境要求

- **Antigravity 2.0**
- **OpenAI Codex CLI**（本机已安装并完成登录，或已配置好自定义模型 Provider）
- **Python 3.11+**（纯标准库运行，终端用户**无需安装 Node.js**）

---

## 快速安装

### 方式一：一句话交给 Agent 自动安装（推荐）

把下面这段话直接发给 Antigravity 或其他编程 Agent 即可：

> 请帮我安装 Agy Codex：https://github.com/Chino0w0/agy-codex 。先阅读 README.md 和 docs/INSTALL_AGENT.md，使用项目自带的跨平台安装脚本完成安装并运行环境自检（doctor），保留我现有的其他插件、Codex 配置与聊天记录，不要强制退出当前客户端。安装完成后告诉我自检结果和生效方式。

### 方式二：命令行一键安装

**Windows（PowerShell）**

```powershell
git clone https://github.com/Chino0w0/agy-codex.git
cd agy-codex
powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1
```

**macOS / Linux**

```bash
git clone https://github.com/Chino0w0/agy-codex.git
cd agy-codex
sh ./install.sh
```

首次安装完成后重启 Antigravity 即可生效；之后只需像平时一样提需求，点击主对话里的 **「Open Agy Codex」** 胶囊就能在右侧展开完整工作台。
在 Antigravity v2.39 及以上版本，插件全局入口位于左侧可折叠的 **Plugins** 分组，也可从右侧 **Overview -> Plugins** 或聊天胶囊打开。v2.42 及以上版本若新安装含本地 Hook 的插件并显示 **Needs review** 徽章，请进入插件详情页确认启用。

<details>
<summary><strong>升级、一键热重载、体检诊断、仅 MCP 布局与安全卸载</strong></summary>

### 升级与一键热重载
从 v1.8.2 升级后，请先确认所有 Codex 任务都已结束，再手动停止一次旧版常驻 `runtime_broker.py`，然后刷新 MCP 或重启 Antigravity。此后的空闲升级支持自动交接。

- **工作台内一键更新**：打开右侧工作台 -> **模型与配置** -> **检查更新 / 一键在线更新同步**；安装完成后直接点击工作台顶部横幅的 **「立即重载工作台」** 即可加载新版 Sidecar（刷新 MCP 不会重启侧边栏）。
- **命令行更新**：在仓库目录执行 `git pull --ff-only`，然后重新运行 `install.ps1` 或 `install.sh`（自动保留你的配置与历史）。

### 仅安装 MCP 布局（不启用 Sidecar 胶囊）
```bash
python install.py --ui-layout mcp-only
```

### 环境自检

如果工作台提示 `MCP_SERVER_STATUS_DISABLED_BY_ADMIN` 且你没有主动禁用该 MCP，多半是启动时 MCP 未完成加载，重启 Antigravity 即可恢复。

```bash
python ~/.gemini/config/plugins/agy-codex/server/codex_run.py doctor
```

### 安全卸载
```powershell
# Windows（加 --keep-data 可保留配置与统计）
powershell -NoProfile -ExecutionPolicy Bypass -File .\uninstall.ps1
```
```bash
# macOS / Linux
sh ./uninstall.sh
```
卸载仅清理插件自身清单内的文件，绝不触碰 `~/.codex/config.toml`、个人 Codex 会话或其他插件。

</details>

---

## 常见问题

- **提示 `model_capacity_exhausted` 怎么办？**
  `list_codex_models` 会显示已设上限的模型及当前占用。启动中、运行中和正在停止的任务都会占用槽位。达到上限时请求不会排队，请等待提示中的任务结束或改用其他模型。已有线程可在释放槽位后继续。
- **刚装完还没配置 Codex CLI，会影响 Antigravity 原本的使用吗？**
  不会。插件会自动检测本机 Codex CLI 与凭据状态，未就绪时自动回退原生子代理，不会卡死对话。
- **用官方 ChatGPT 账号登录，没有本地自定义模型目录能用吗？**
  可以直接使用。未配置自定义目录时会自动沿用 Codex 账号默认模型；如果自己配置了自定义模型目录，旧缓存里的过期模型默认会被过滤掉（也可以在配置页按需重新打开）。
- **子代理跑完的任务会弄乱我自己的 Codex Desktop 聊天记录吗？**
  不会。默认使用插件私有目录保存可续聊会话，不会往个人 Codex Desktop 里写入历史；如果你希望共享个人 Codex 目录，也可以在工作台「模型与配置」里手动切换。
- **如果我想自己和 Codex 在同一线程里多轮聊天，会影响主 Agent 吗？**
  不会。在右侧工作台直接输入续聊时，该轮自动标记为用户发起的绿色气泡并允许自由文本自然回复，同时保留原线程归属，主 Agent 随时可继续读取或接管。

---

## 致谢与开源协议

- 本项目 Fork 自 [Silhouette-my/codex-in-anti](https://github.com/Silhouette-my/codex-in-anti)（首发于 [LINUX DO](https://linux.do/) 社区），在此基础上面向 Antigravity 2.0 完成了开箱路由、A2A 提示词与交接优化、常驻 Broker 实时插话与自愈、连续对话流 Sidecar 工作台与跨平台安全加固。
- 开源协议：[MIT License](LICENSE)
