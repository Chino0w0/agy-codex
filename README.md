<div align="center">

<img src="plugin/agy-codex/assets/logo.svg" width="84" height="84" alt="Agy Codex Logo" />

# Agy Codex (`agy-codex`)

**Antigravity 2.0 ↔ OpenAI Codex CLI 原生多模型子 Agent 协同与监控工作台插件（v1.6.1）**

[简体中文](README.md) | [English](README.en.md) | [更新日志](CHANGELOG.md) | [Agent 安装指南](docs/INSTALL_AGENT.md)

[![Platform](https://img.shields.io/badge/Antigravity-2.0%20Native%20Plugin-58A6FF?style=flat-square)](https://antigravity.google)
[![Python](https://img.shields.io/badge/Python-3.11%2B%20Stdlib%20Only-3FB950?style=flat-square)](https://www.python.org/)
[![Node Free](https://img.shields.io/badge/End--User%20Node.js-Not%20Required-A371F7?style=flat-square)](#环境要求)
[![License](https://img.shields.io/badge/License-MIT-F0883E?style=flat-square)](LICENSE)

</div>

> 本项目 Fork 自 [Silhouette-my/codex-in-anti](https://github.com/Silhouette-my/codex-in-anti)（保留 MIT 协议与上游版权声明），在其白名单隔离与 MCP App 架构基础上，升级为**真正开箱即用、跨机安全加固**的 Antigravity 原生插件：安装即自动路由通用子代理、四源模型映射与防嵌套保护、多会话隔离、直连多轮对话、真实统计 v2 与纯标准库在线更新同步。

---

## 工作原理

让 **Antigravity** 专注架构规划、任务拆解、Code Review 与最终验收；把本机 **OpenAI Codex CLI** 变成开箱即接管通用子任务的隔离执行引擎：

```mermaid
flowchart LR
    U["用户对话 / 主 Agent (Antigravity)"] --> H{"hooks.json\nSessionStart + PreToolUse"}
    H -- "专有能力 (browser / image-generator)\n或联动关闭 / 未就绪" --> N["Antigravity 原生子代理"]
    H -- "通用子任务\n(编码 / 重构 / 审查 / 排障 / 并行)" --> M["agy-codex MCP Server\n(并发 stdio + 会话隔离)"]
    M --> W["Codex CLI Isolated Worker\n--ignore-user-config + 精确 Worktree"]
    M --> UI["4 视图交互工作台\n活跃监控 | 历史对话 | 统计 v2 | 模型与更新"]
```

---

## 核心特性一览

| 维度 | 核心能力 |
| :--- | :--- |
| **开箱即用路由** | 安装即激活 `hooks.json`，默认接管通用子任务；顶栏高对比度 **「Codex 联动」** 一键开关实时切回原生；官方 `Subagents` 批量参数自动识别并放行 `browser` / `image-generator` 等专有代理；Codex 未安装/未登录或配置损坏时毫秒级保守放行原生，绝不锁死对话。 |
| **四源模型与防嵌套** | 模型来自自定义条目、模型目录、缓存和本机默认配置；已加载模型目录时，缓存模型可按需开启；原生兼容官方 ChatGPT OAuth 零目录账号默认模型直派；支持 `exclude_orchestrator_models` 双重防嵌套保护、`excluded_models` 硬拦截与全范围推理档位（`none` 至 `ultra`）。 |
| **安全隔离与跨机加固** | `isolated` 白名单模式跳过桌面端重型插件、MCP、Hooks 与 Memories；代理 URL 与敏感头全量脱敏；仅对当前验证工作区注入精确 `safe.directory`；内置 CLI 能力探针（按可执行文件缓存）、Win32/POSIX 进程所有权核验与独立 `cancel.flag` 取消哨兵；安装/卸载引入产品收据（`.agy-codex-install.json` / `.agy-codex-data.json`），绝不误删源码树或用户未知文件。 |
| **并行编排与熔断** | 支持多分支独立 Git Worktree 并行与 `wait_codex_task(wait_mode="any"\|"all", timeout<=120)` 滚动验收；默认 `timeout=0` 不限总时长，由实时静默/循环检测与 stderr 根因提炼护航；内置 `[SINGLE-PASS PRECHECK]` 规则引导 Worker 先通读白名单锚点、一次性编号交全疑点。 |
| **4 视图原生工作台** | 零 CDP 注入，从主对话胶囊直接打开右侧 Sidecar 工作台，也可使用 MCP App：支持多 Antigravity 大会话自动隔离、**「+ 新建对话」** 直连 Codex 多轮对话（暂停自动委派也可用）、真实 **统计面板 v2**（执行可靠率 + 状态四分 + 一次直通谱系）与纯标准库 **GitHub 在线更新同步**。 |

---

## 4 视图交互工作台

| 视图 | 你能看到与操控什么 |
| :--- | :--- |
| **活跃监控 (Active Monitor)** | 按 Codex 线程合并宽屏标签和窄屏胶囊；通过轮次条逐轮查看独立日志。支持「+ 新建对话」直连、原线程回复、原参数重试和编辑后新建，以及本对话/全部对话切换和一键复核（仅 MCP App 支持）。 |
| **历史对话 (History)** | 按 Antigravity 大会话组织，每个 Codex 线程一张卡片；筛选后显示可见轮数与总轮数。可逐轮只读追溯、一键恢复到活跃监控，或从未过期轮次重试和编辑后新建。 |
| **统计面板 v2 (Usage Stats)** | 基于永久紧凑账本 `stats-ledger.jsonl`（逐行坏数据容错，不做费用估算）：透明展示 **执行可靠率**（`done+blocked+partial / 有效终态`）、**任务完成与一次直通分布**（显式谱系 + 分子分母，零分母标「无样本」）、每日缓存命中趋势、模型/角色/Provider/档位分布，并将「最近技术报错」与「需裁决/部分完成」分栏展示。 |
| **模型与配置 (Models & Config)** | 内置纯标准库 **GitHub 在线更新同步**（支持 Releases 资产校验与 `main` Atom 零限流回退、离线 5 分钟退避、「自动检查在线更新」开关与原子热更新）；可视化切换联动开关、模型排除、按需透传 MCP、原生放行白名单、内置角色预设启停、私有或共享存储、**Dry-Run 脱敏命令预览**与 `doctor` 体检。 |

### 多轮操作与工具

「原线程回复」仅在可续聊的最新轮次使用，保留原 Codex 会话。「原参数重试」按冻结参数启动新的 Codex 会话；可写重试会先内联确认并创建独立 Git Worktree，非 Git 工作目录应使用「编辑后新建」。后者加载完整任务指令和冻结参数，可修改后发起独立线程；默认不继承 `add_dir`，只有显式勾选才会传递额外可写目录。

| 工具或参数 | 用途 |
| :--- | :--- |
| `reply_codex_task(run_id, prompt, request_id, images?)` | 从 Antigravity 续接当前大会话下插件拥有的 Agent 线程，指定最新轮次；用户直连线程从工作台回复。 |
| `show_codex_progress(run_ids, conversation_id?)` | 打开轻量的只读 MCP 进度卡，跟踪指定线程的最新轮次。 |
| `preset="adversarial-review"` | 强制只读的反方审查预设，适合查找反证、失败条件和隐藏风险。 |
| `images` | `start_codex_task`、`reply_codex_task` 和工作台直连支持最多 4 张授权工作目录内的本地 PNG/JPEG。路径由执行机读取并发给所选 Provider，不接受上传控件或 URL。 |

委派的只读任务默认以 `--ephemeral` 运行，可写任务默认写入插件私有 `CODEX_HOME` 以支持续接。私有模式不复制、不链接个人 `auth.json`，也不向个人 Codex Desktop 写入会话；默认私有留存不可用时自动降级为临时运行，显式要求 `persist=true` 时则报错。工作台直连默认勾选多轮续聊；仅使用 ChatGPT 账号登录且私有留存不可用时会提示并自动启动临时会话。只有主动将 `mapping.subagent_storage_mode` 设为 `shared`，才使用个人 Codex 目录存储持久会话。

---

## 环境要求

- **Antigravity 2.0**：自动发现 `~/.gemini/config/plugins/` 下的全局插件
- **OpenAI Codex CLI**：已安装并完成 `codex login` 或配置好 `OPENAI_API_KEY` / `CODEX_API_KEY` / 自定义 Provider
- **Python 3.11+**：纯标准库后端（依赖标准库 `tomllib`；终端用户**无需安装 Node.js**，无需管理员权限）

---

## 快速安装

### 方式一：一句话交给 Agent 自动安装（推荐）

直接复制下面这段提示词发给 Antigravity 或其他编码 Agent：

> 请帮我安装 Agy Codex：https://github.com/Chino0w0/agy-codex 。先阅读 README.md 和 docs/INSTALL_AGENT.md，使用项目自带的跨平台安装脚本完成安装并运行环境自检（doctor），保留我现有的其他插件、Codex 配置与聊天记录，不要强制退出当前客户端。安装完成后告诉我自检结果和生效方式。

### 方式二：命令行一键安装

#### Windows（PowerShell）

```powershell
git clone https://github.com/Chino0w0/agy-codex.git
cd agy-codex
powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1
```

#### macOS / Linux

```bash
git clone https://github.com/Chino0w0/agy-codex.git
cd agy-codex
sh ./install.sh
```

默认安装启用主对话中的 **「打开 Agy Codex」** 胶囊。点击后，在支持 Sidecar 的 Antigravity 中直接打开右侧完整交互工作台（活跃监控、历史对话、统计面板、模型与配置），无需再跳转到其他页面。MCP 工作台和进度卡仍可使用。仅需 MCP 时，使用 Python 3.11+ 运行 `python install.py --ui-layout mcp-only`。

> 提示：安装脚本在写盘前会严格校验 Python 3.11+；可通过 `--python <path>` 绑定稳定解释器，后续升级/迁移 Python 环境时追加 `--rebind-python --python <path>` 即可就地重绑而不重装。

<details>
<summary><strong>升级、重绑 Python、CLI 体检命令与安全卸载</strong></summary>

### 升级与热刷新

- **面板在线更新（推荐）**：打开 **Agy Codex -> 模型与配置 -> 插件版本与在线更新同步**，一键检测并原子更新（支持 GitHub Releases 与 `main` 分支）。
- **命令行更新**：
  ```bash
  git pull --ff-only
  # Windows: powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1
  # macOS / Linux: sh ./install.sh
  ```
  未手工改动过的托管 `worker.config.toml` 会自动刷新，手工定制内容与插件配置/历史完整保留。如 Antigravity 正在运行，在设置 **MCP Servers** 中刷新 `agy-codex`（或重启客户端）即可生效。

### CLI 诊断工具

```bash
# 全项体检（Python 3.11+ / Codex CLI 能力探针 / 活动 Provider 认证 / Schema / Git）
python ~/.gemini/config/plugins/agy-codex/server/codex_run.py doctor

# 查看已发现的模型、Provider 与预设
python ~/.gemini/config/plugins/agy-codex/server/codex_run.py models --query gpt --exclude-filtered

# Dry-Run 预览实际生成的脱敏命令行与告警
python ~/.gemini/config/plugins/agy-codex/server/codex_run.py preview --preset debug
```

### 安全卸载

```powershell
# Windows（保留配置与历史统计可加 --keep-data）
powershell -NoProfile -ExecutionPolicy Bypass -File .\uninstall.ps1
```

```bash
# macOS / Linux
sh ./uninstall.sh
```

卸载严格按 `.agy-codex-install.json` 与 `.agy-codex-data.json` 清单清理，自动保护源码目录、保留用户未知文件及非空 `worktrees/`（请先 `git worktree remove` 后重跑卸载），绝不触碰 `~/.codex/config.toml`、Codex 历史会话与其他插件。

</details>

---

## 核心配置速查

可在 **「模型与配置」** 页面可视化编辑，持久化于 `~/.gemini/antigravity/plugin_data/agy-codex/workbench-config.json`（文件损坏时自动安全降级停止接管并保留原文件）：

| 配置项 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `enabled` | `true` | 全局 **Codex 联动** 总开关（关闭即刻 100% 切回 Antigravity 原生子代理） |
| `intercept_native_subagents` | `true` | 联动开启时通过 `PreToolUse` 自动将通用 `invoke_subagent` 导流至 `agy-codex` |
| `exclude_orchestrator_models` | `true` | 双重防嵌套保护：从 Codex 候选中排除 `orchestrator` 类编排模型 |
| `defaults.model` | `null` | 固定默认派发模型（留空自动沿用合规默认模型，OAuth 零目录支持账号默认模型） |
| `mapping.native_passthrough_subagents` | `["browser", "image-generator"]` | 原生专有子代理放行白名单（内置额外放行无障碍审计与诊断专有代理） |
| `mapping.auto_check_updates` | `true` | 打开工作台时是否自动检查 GitHub 更新（离线/受管网络可一键关闭） |
| `mapping.subagent_storage_mode` | `private` | 持久会话默认存入插件私有目录；可显式选 `shared` 使用个人 Codex 目录。 |
| `disabled_presets` | `[]` | 禁用的内置角色预设，可在工作台中重新启用。 |
| `mapping.retention_hours` | `24` | 已关闭任务完整事件时间线留存小时数（支持 `1` 至 `168` 小时） |
| `mapping.forwarded_mcp_servers` | `[]` | 按需白名单透传给隔离 Codex Worker 的 MCP 服务名 |

---

<details>
<summary><strong>常见问题排障 (FAQ)</strong></summary>

- **还没安装或登录 Codex CLI 会不会锁死 Antigravity 原生子代理？**
  不会。`PreToolUse` 钩子纯本地校验 `codex` 可执行文件、活动 Provider 凭据与数据目录可写性；未就绪或配置异常时自动放行原生子代理，绝不阻塞主流程。
- **官方 ChatGPT OAuth 账号没有 `models-catelog.local.json` 能直接用吗？**
  可以。零本地模型目录且无硬排除冲突时，插件允许直接省略 `-m` 沿用 Codex 账号默认模型，并在运行期记录实际观测模型。
- **为什么浏览器操作或生图任务依然走 Antigravity 原生？**
  `browser`、`image-generator` 等宿主专有能力在放行白名单内；批量 `Subagents` 调用中只要包含任意专有子代理也会整批保守放行。
- **如何快速定位跨机环境、认证或 CLI 版本问题？**
  运行 `python ~/.gemini/config/plugins/agy-codex/server/codex_run.py doctor` 检查 Python 3.11+、Codex CLI 必需标志能力探针、活动 Provider 认证来源、Schema 与 Git 状态。

</details>

<details>
<summary><strong>项目目录结构</strong></summary>

```text
agy-codex/
├── .gitattributes                              # 强制 *.sh LF 行尾保护
├── CHANGELOG.md                                # 版本更新日志
├── docs/
│   ├── INSTALL_AGENT.md                        # Agent 自动安装指南
│   └── superpowers/specs/                      # 架构设计文档
├── install.py / install.ps1 / install.sh       # 跨平台事务式安装器 (Python 3.11+)
├── uninstall.py / uninstall.ps1 / uninstall.sh # 清单驱动安全卸载器
├── profiles/
│   └── worker.config.toml                      # Codex CLI Worker 轻量配置模板
├── plugin/
│   └── agy-codex/                              # Antigravity 一体化原生插件
│       ├── plugin.json                         # 插件元数据 (v1.6.1)
│       ├── mcp_config.json                     # MCP Server 配置
│       ├── hooks.json                          # SessionStart / PreToolUse 路由钩子
│       ├── assets/
│       │   ├── app.html                        # 预构建单文件 MCP App 前端 UI
│       │   └── logo.svg                        # 插件图标
│       ├── rules/
│       │   └── AGENTS.md                       # 常驻路由与六段式一次交全契约规范
│       ├── skills/
│       │   ├── codex-dispatch/SKILL.md         # 单任务精准委派与模型路由
│       │   ├── codex-parallel-worktree/SKILL.md# 多分支并行 Worktree 滚动验收
│       │   └── codex-second-opinion/SKILL.md   # 跨模型独立审查与会诊
│       ├── server/
│       │   ├── mcp_server.py                   # 并发 stdio Python MCP App 服务端
│       │   ├── routing_hook.py                 # 生命周期路由与批量放行钩子
│       │   ├── codex_run.py                    # 执行器 + 能力探针 + doctor/models/preview
│       │   ├── codex_catalog.py                # 四源目录、统一认证、脱敏与配置锁引擎
│       │   ├── codex_telemetry.py              # stats v2 持久化与归档清理引擎
│       │   ├── codex_updater.py                # 纯标准库 GitHub 在线更新与同步引擎
│       │   └── handoff_schema.json             # 结构化交付 JSON Schema
│       └── ui-src/                             # 前端 TypeScript 源码（仅二次开发打包用）
└── tests/                                      # Python unittest 自动化测试套件
```

</details>

---

## 致谢与开源协议

- 上游原项目：[Silhouette-my/codex-in-anti](https://github.com/Silhouette-my/codex-in-anti)（首发分享于 [LINUX DO](https://linux.do/) 社区）
- 开源协议：[MIT License](LICENSE)
