<div align="center">

<img src="plugin/agy-codex/assets/logo.svg" width="84" height="84" alt="Agy Codex Logo" />

# Agy Codex

**让 Antigravity（Neon）来指挥本机 Codex CLI 中的 GPT 等模型协同开发（v1.8.1）**

[简体中文](README.md) | [English](README.en.md) | [更新日志](CHANGELOG.md) | [架构与目录导航](docs/ARCHITECTURE.md) | [Agent 安装指南](docs/INSTALL_AGENT.md)

[![Platform](https://img.shields.io/badge/Antigravity-2.0%20Plugin-0F766E?style=flat-square)](https://antigravity.google)
[![Python](https://img.shields.io/badge/Python-3.11%2B-0891B2?style=flat-square)](https://www.python.org/)
[![License](https://img.shields.io/badge/License-MIT-334155?style=flat-square)](LICENSE)

</div>

---

## 为什么做 Agy Codex？

日常写代码时，**Antigravity（Neon）** 和 **Codex CLI 里的 GPT 系列模型** 各有非常鲜明的强项，但也各有短板：

- **Antigravity（Neon）** 擅长理解模糊需求、吃透项目上下文、拆解任务并与人自然沟通，非常适合做**总指挥和把关者**；
- **Codex / GPT** 执行力强、代码扎实、审查严谨，但单独拿来直接干活时，常常因为**防御性过高**（过度保守、反复确认不敢改）或**指令不够明确**（缺上下文、边界模糊）而停摆或跑偏。

**Agy Codex** 把这两者顺畅地接在了一起：你只管像平时一样和 Antigravity 聊需求，由 Antigravity 先消化背景、锁定目标与边界，再把清晰有界的子任务派给本机 Codex CLI 里的 GPT（或其他自定义模型）去落笔实现、排障或做独立反方代码审查，最后由 Antigravity 统一核验 diff 并汇总给你。

```mermaid
flowchart LR
    U["你（提出想法与需求）"] --> A["Antigravity / Neon\n理解意图、拆解任务、把控验收"]
    A -- "整理好的清晰契约\n(背景 / 锚点文件 / 验收标准)" --> C["本机 Codex CLI\nGPT 等高执行力模型隔离落地"]
    C -- "结构化交接结果\n(改动 / 验证 / 待拍板冲突)" --> A
    A -- "浏览器 / 生图等专有任务" --> N["Antigravity 原生子代理"]
```

---

## 核心亮点

### 1. 针对 A2A 协作深度优化的提示词与任务交接
- **告别「防御过度」与「盲猜乱改」**：内置专为 Agent-to-Agent 协作打磨的派发规则，要求主 Agent 先补全业务背景、必读参考文件、明确边界与验收标准再派单，不再把含糊口号直接甩给 Codex。
- **先通读、遇冲突一次交全**：给子代理内置角色约束与预检熔断机制——动手前先读完锚点文件，发现规则不明或源码与要求冲突时立刻停写，一次性列出编号决策单交回主 Agent 统一拍板，原线程续接继续做，避免反复来回拉扯。
- **规范化任务交接**：要求 Codex 交付清晰的改动文件清单、实跑验证命令与结果、风险及后续步骤；同时也对非 OpenAI 网关模型（如 DeepSeek 等）做了输出容错，不会把正常完成的回答误判为报错。
- **干净的隔离执行**：自动隔离 Codex 桌面端无关插件、全局技能与嵌套派发指令，让子代理专注把当前任务一次做好。

### 2. 开箱即用，随时自由切换
- **安装即自动接管通用子任务**：编码实现、重构、排障、代码审查与只读调研默认走 Codex；浏览器操作、图像生成等 Antigravity 专有能力自动放行给原生子代理。
- **一键暂停与恢复**：右侧工作台顶部常驻总开关，不想走 Codex 时点一下立刻 100% 切回原生，也可以在对话里临时指定。
- **本机没就绪也不卡壳**：如果尚未安装或登录 Codex CLI，插件会自动保守放行原生流程，绝不阻塞正常对话。

### 3. 并行隔离与多轮原线程协作
- **多任务并发 + Git Worktree 隔离**：可以同时派发多个独立写任务，各自跑在独立的 Git Worktree 分支上互不冲突，由主 Agent 滚动验收合并。
- **原线程续聊、重试与图片附件**：支持在原线程补齐决策继续执行、按原参数在新分支重试、编辑后新建独立任务，并支持附带本地 PNG/JPEG 截图。
- **独立反方代码审查**：内置只读反方审查预设，专门让跨模型从挑刺视角找反证、并发竞争和隐藏缺陷。

### 4. 右侧完整交互工作台 & 个人 Codex 零污染
- **派发即出胶囊，默认自动跟随当前主对话**：每次准备派发子 Agent 时当轮即刻输出 `[Open Agy Codex]` 胶囊入口；通过 Sidecar `ListConversations` 与 `PreInvocation` 钩子同步左侧原生会话标题，统一以「`<项目名> / <主会话名>`」（无项目时为 `Conversation / <主会话名>`）展示，并默认自动切到当前活跃 Antigravity 大会话（查看其他会话时手动下拉切换即可）。
- **类对话框实时「动态」流与双行输入盒**：在「动态」页签顶部展示主 Agent 派发指令气泡，盘中插话与回答按真实时间插入步骤流并支持展开；底部采用紧凑双行圆角输入盒，在 420px 窄栏下也能清晰输入盘中插话或同线程续聊并附加图片；底层采用 Option C 零闪烁槽位更新与 80x 提速的状态缓存，切对话与实时刷新流畅无闪烁。
- **并行编队总览、完整 Diff 统计与结构化裁决单**：隔离 Broker 通道解耦实时能力与持久化（含 `persist=false` 临时无痕线程的实时插话、Token / 缓存命中 / 上下文占用百分比及全量命令/MCP 步骤流）；Diff 页签完整呈现新建未跟踪文件、运行中实时 Diff 预览及 `+新增 / -删除` 行数统计（只读模式明确提示无改动原因）；遇到规则冲突自动渲染结构化待裁决卡片，并提供一键复制验收/合并/排障指令。
- **默认私有目录，不弄乱个人记录**：子代理的持久会话默认保存在插件私有目录中，不复制个人登录凭据，也不会污染你的个人 Codex Desktop 历史列表。

---

## 项目架构与模块职责

插件采用纯 Python 3.11+ 标准库后端与 esbuild 打包的单文件前端工作台，按单一职责清晰分层（完整“改什么去哪里”速查与目录导航见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)）：

| 层次 | 目录 / 模块 | 核心职责 |
| :--- | :--- | :--- |
| **宿主路由与作用域** | `server/routing_hook.py`、`codex_scope.py` | 处理 `SessionStart` / `PreToolUse` / `PreInvocation` 路由接管、`sidecar_ready` 提示与回环真实会话标题同步 |
| **MCP 编排与状态机** | `server/mcp_server.py`、`mcp_schemas.py`、`run_state.py`、`run_execution.py`、`run_lifecycle.py`、`codex_briefs.py` | 严格暴露 10 个模型工具与 app-only 管理工具，编排状态模型、Broker/CLI 执行流、生命周期与只读 Diff 预览 |
| **常驻运行时 Broker** | `server/runtime_broker.py`、`broker_storage.py`、`broker_ipc.py`、`codex_app_server_client.py`、`codex_broker_telemetry.py` | OS-ACL 本机 IPC 常驻管理 `codex app-server --stdio` 进程池、盘中插话/提问、临时无痕线程与全量步骤/Token 归一化 |
| **CLI、进程、Git 与体检** | `server/codex_run.py`、`codex_process.py`、`codex_git.py`、`codex_doctor.py` | 命令拼装、跨平台进程树管理（Windows 无黑窗）、Git Worktree 隔离、图片安全校验与 `doctor` 体检 |
| **目录、配置与私有存储** | `server/codex_catalog.py`、`codex_storage.py`、`codex_workbench_config.py`、`codex_oauth.py` | 模型发现、隔离白名单预设、数据目录与私有 `CODEX_HOME` 回执锁、隔离私有 OAuth 登录 |
| **交接、恢复、统计与留存** | `server/codex_handoff.py`、`codex_recovery.py`、`codex_telemetry.py`、`codex_local_sessions.py`、`codex_retention.py`、`codex_probe.py`、`codex_updater.py` | 严格 Handoff 解码与脱敏、持久化策略、SQLite/Rollout 扫描、账本统计、24h 自动销毁、连通性探针与 GitHub 更新 |
| **Sidecar HTTP 与前端** | `server/sidecar_server.py` + `ui-src/`（`styles.css`、`transport.ts`、`popover.ts`、`controllers/`、`views/`） | 带会话令牌与 Origin 校验的本机工作台服务，以及编译内联为单文件 `assets/app.html` 的四标签响应式 UI |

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

安装完成后，如果 Antigravity 正在运行，重启客户端（或在设置中刷新 MCP 服务）即可生效。之后只需像平时一样提需求，点击主对话里的 **「打开 Agy Codex」** 胶囊就能在右侧展开完整工作台。

<details>
<summary><strong>升级、体检诊断、仅 MCP 布局与安全卸载</strong></summary>

### 升级
- **工作台内一键更新**：打开右侧工作台 -> **模型与配置** -> **检查更新 / 一键在线更新同步**。
- **命令行更新**：在仓库目录执行 `git pull --ff-only`，然后重新运行 `install.ps1` 或 `install.sh`（自动保留你的配置与历史）。

### 仅安装 MCP 布局（不启用 Sidecar 胶囊）
```bash
python install.py --ui-layout mcp-only
```

### 环境自检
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

- **刚装完还没配置 Codex CLI，会影响 Antigravity 原本的使用吗？**
  不会。插件会自动检测本机 Codex CLI 与凭据状态，未就绪时自动回退原生子代理，不会卡死对话。
- **用官方 ChatGPT 账号登录，没有本地自定义模型目录能用吗？**
  可以直接使用。未配置自定义目录时会自动沿用 Codex 账号默认模型；如果自己配置了自定义模型目录，旧缓存里的过期模型默认会被过滤掉（也可以在配置页按需重新打开）。
- **子代理跑完的任务会弄乱我自己的 Codex Desktop 聊天记录吗？**
  不会。默认使用插件私有目录保存可续聊会话，不会往个人 Codex Desktop 里写入历史；如果你希望共享个人 Codex 目录，也可以在工作台「模型与配置」里手动切换。

---

## 致谢与开源协议

- 本项目 Fork 自 [Silhouette-my/codex-in-anti](https://github.com/Silhouette-my/codex-in-anti)（首发于 [LINUX DO](https://linux.do/) 社区），在此基础上面向 Antigravity 2.0 完成了开箱路由、A2A 提示词与交接优化、交互式 Sidecar 工作台与跨平台安全加固。
- 开源协议：[MIT License](LICENSE)
