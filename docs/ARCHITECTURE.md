# Agy Codex 开发者与 AI 架构导航（Architecture Map）

本文档面向参与本仓库开发、排障或审查的开发者与 AI Agent，帮助你 **30 秒定位“改什么功能该进哪个文件、跑哪条测试、守哪些红线”**。

---

## 一、仓库顶层布局

```text
agy-codex/
├── install.py / uninstall.py        # 跨平台安装与安全卸载（纯标准库，带回执校验与原子替换）
├── install.ps1 / install.sh         # 平台一键包装脚本
├── uninstall.ps1 / uninstall.sh
├── profiles/                        # ~/.codex/worker.config.toml 模板（见 profiles/README.md）
├── docs/                            # 架构导航、安装引导与历史归档（见 docs/README.md）
├── tests/                           # 20 个纯标准库 unittest 测试与发布门禁（见 tests/README.md）
└── plugin/agy-codex/                # 插件源码包（见 plugin/agy-codex/README.md）
    ├── rules/AGENTS.md              # 常驻路由桩（严格 < 560 字符）
    ├── skills/*/SKILL.md            # 按需加载的派发/并行/对抗审查技能
    ├── server/                      # 30 个纯 Python 3.11+ 模块（见 server/README.md）
    ├── ui-src/                      # TypeScript + CSS 工作台源码（见 ui-src/README.md）
    ├── assets/                      # esbuild 编译出的单文件 app.html / progress.html（勿手改）
    └── sidecars/workbench/          # Sidecar 启动清单
```

---

## 二、核心数据流与调用分层

```mermaid
flowchart TB
    AGY["Antigravity 宿主"] --> HOOK["routing_hook.py\nSessionStart / PreToolUse / PreInvocation"]
    HOOK --> SCOPE["codex_scope.py\nactive-scope.json + 回环标题解析"]
    AGY -- "MCP stdio (10 模型工具)" --> MCP["mcp_server.py + mcp_schemas.py\nrun_state / run_execution / run_lifecycle"]
    AGY -- "Sidecar HTTP (127.0.0.1)" --> SC["sidecar_server.py\n+ assets/app.html (ui-src)"]
    SC --> MCP
    MCP --> BRK["runtime_broker.py\nbroker_storage + broker_ipc"]
    BRK --> APP["codex_app_server_client.py\n+ codex_broker_telemetry.py"]
    APP --> CLI["codex app-server --stdio"]
    MCP -- "Fallback exec" --> RUN["codex_run.py\ncodex_process + codex_git + codex_doctor"]
    MCP --> CAT["codex_catalog.py + codex_catalog_sync.py\ncodex_storage + codex_workbench_config"]
    MCP --> TEL["codex_telemetry.py\ncodex_local_sessions + codex_retention"]
    MCP --> HO["codex_handoff.py + codex_recovery.py + codex_briefs.py"]
```

---

## 三、“想改 X，去哪个文件？”速查表

| 修改场景 | 首选修改文件 | 必跑快速回归测试 |
| :--- | :--- | :--- |
| 修改自动接管规则 / 拦截名单 / `PreInvocation` | `server/routing_hook.py`、`hooks.json`、`rules/AGENTS.md` | `tests.test_routing_hook`、`tests.test_codex_scope` |
| 修改活跃会话跟随 / 标题获取 / 回环安全 | `server/codex_scope.py`、`ui-src/main.ts` | `tests.test_codex_scope` |
| 增改 MCP 工具 Schema 或简报文案 | `server/mcp_schemas.py`、`server/codex_briefs.py`、`server/mcp_server.py` | `tests.test_mcp_server` |
| 修改任务启动编排 / Worktree / 持久化策略 | `server/mcp_server.py`、`server/codex_git.py`、`server/codex_recovery.py` | `tests.test_mcp_server`、`tests.test_codex_recovery` |
| 修改 Broker 活态插话 / 盘中提问 / 离线自愈 / 临时线程 | `server/runtime_broker.py`、`server/broker_storage.py`、`server/run_execution.py`、`server/codex_app_server_client.py` | `tests.test_runtime_broker`、`tests.test_broker_selfheal`、`tests.test_mcp_security_and_broker` |
| 修改实时 Token / 上下文百分比 / MCP 步骤流 | `server/codex_broker_telemetry.py`、`server/run_execution.py` | `tests.test_codex_broker_telemetry` |
| 修改历史对话 / 归档 / 续聊 / Diff 预览 / 待办提醒 | `server/run_lifecycle.py`、`server/run_state.py` | `tests.test_mcp_lifecycle`、`tests.test_mcp_security_and_broker` |
| 修改模型目录发现 / 白名单隔离 / 预设 / 私有目录回执 | `server/codex_catalog.py`、`server/codex_workbench_config.py`、`server/codex_storage.py` | `tests.test_catalog_and_whitelist` |
| 修改活动 Provider 模型同步与一键模型管理 | `server/codex_catalog_sync.py`、`ui-src/views/model_manager.ts`、`ui-src/controllers/model_manager.ts`、`server/sidecar_server.py` | `tests.test_catalog_sync`、`tests.test_sidecar` |
| 修改 Handoff JSON 容错解码 / Diff 凭据脱敏 | `server/codex_handoff.py`、`server/run_state.py` | `tests.test_codex_handoff` |
| 修改统计报表 / SQLite 扫描 / 24h 自动销毁 | `server/codex_telemetry.py`、`server/codex_local_sessions.py`、`server/codex_retention.py` | `tests.test_telemetry`、`tests.test_codex_recovery` |
| 修改 Doctor 体检 / 图片校验 / 进程强杀 | `server/codex_doctor.py`、`server/codex_process.py` | `tests.test_probe_and_onboarding` |
| 修改 Sidecar HTTP 鉴权 / 快照投影 / 热重载 / 工具白名单 | `server/sidecar_server.py` | `tests.test_sidecar`、`tests.test_broker_selfheal` |
| 修改工作台 UI 样式 / 卡片 / 控制器交互 | `ui-src/styles.css`、`ui-src/views/*.ts`、`ui-src/controllers/*.ts` -> `npm run build` | `tests.test_sidecar` |
| 修改安装 / 升级 / 卸载逻辑 | `install.py`、`uninstall.py` | `tests.test_installer` |

---

## 四、运行数据目录布局（`$AGY_CODEX_DATA_DIR`）

默认位于 `~/.gemini/antigravity/plugin_data/agy-codex/`：
- `.agy-codex-data.json`：数据目录所有权回执（防误删非插件目录）
- `workbench-config.json` + `.workbench-config.lock`：工作台开关、模型预设与隔离白名单配置。`mapping.max_concurrent_runs` 默认是 5，`limits.model_concurrency_limits` 默认是 `{}`。例如设置 `{"axon/gpt-6.3-astra": 1}` 后，这个模型最多同时运行一项任务。键按完整模型名忽略大小写匹配，值为不超过全局上限的正整数，最多 128 项。
- `active-scope.json` + `scope-title-cache.json` + `.scope.lock`：当前活跃 Antigravity 会话与回环标题缓存
- `sidecar-ready.json`：Sidecar 心跳就绪状态（不含任何令牌）
- `runtime-broker.json` + `broker-control/<group>.json`：常驻 Broker 地址与轮内控制事件账本
- `runs/<run_id>/`：`state.json`、`events.jsonl`、`launch-spec.json`、`prompt.txt`、`codex.log`、`artifacts/diff.patch`
- `thread-groups.json` + `.thread-groups.lock`：多轮线程组索引
- `worktrees/<name>/`：隔离 Git Worktree 根目录
- `private_homes/`（含 `.agy-codex-private-home.json` 回执）：插件私有隔离 `CODEX_HOME`
- `stats-ledger.jsonl` + `telemetry-cache.json` + `model-probes.json`：账本统计与探测缓存

---

## 五、不可破坏的全局红线（发版门禁强制检查）

1. **模型可见 MCP 工具严格 = 10 个**；所有 Sidecar/管理专用能力均标记 `visibility: ["app"]`，**不暴露破坏性 worktree 删除工具**。
2. **`rules/AGENTS.md` 严格 `< 560` 字符**，且须保留核心路由桩关键字。
3. **Windows 零黑窗**：服务端所有 `subprocess.Popen` / `subprocess.run` 必须传入 `CREATE_NO_WINDOW`（`test_release_smoke_e2e.py::test_1` 静态 AST 门禁）。
4. **全链路零凭据/零 `reply_token` 泄露**：日志、文本简报、Diff 预览、控制事件与跨会话查询均须脱敏；`ephemeral_broker` 断链后 fail-closed 禁止 reconcile。
5. **零 `U+00B7`（Unicode 中点字符）**：前端源码、CSS 与编译产物 `assets/app.html` / `progress.html` 均不得出现中点字符。
6. **版本同步**：`server/codex_version.py` 提供 MCP、Sidecar、Broker、app-server 客户端和私有 OAuth 握手使用的版本号。发布时同步更新 `plugin.json`、`ui-src/package.json`、`ui-src/version.ts`、README 和 CHANGELOG 的最新版本，并重建 `assets/*.html`。
