# Agent 安装指南（Agy Codex）

适用于 Antigravity、Codex 或其他可执行本地命令的编码 Agent。安装过程纯本地执行，不修改 Antigravity 客户端安装包，不改写 `~/.codex/config.toml`，无需管理员权限，也无需安装 Node.js。

## 安装步骤

1. 确认项目根目录包含 `install.py`（Windows 可直接执行 `install.ps1`，macOS / Linux 可执行 `install.sh`）。
2. 检查本地可用 Python（要求 `>= 3.11` 以启用标准库 `tomllib` 白名单隔离；Windows 优先用 `py -3` 或 `python`，macOS / Linux 优先用 `python3`）。
3. 在项目根目录执行统一安装入口：
   - **Windows (PowerShell)**：`powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1`（或 `python install.py`）
   - **macOS / Linux**：`sh ./install.sh`（或 `python3 install.py`）
4. 安装完成后，脚本会自动执行 `doctor` 环境自检并输出 JSON 报告，核对：
   - `~/.gemini/config/plugins/agy-codex/plugin.json`、`mcp_config.json`、`hooks.json` 与 `server/routing_hook.py` 已就位；
   - `python`、`codex_bin`、`config`、`schema` 检查通过（若未登录 Codex 或缺失配置，将 `hint` 清晰告知用户，不要自行捏造凭据；`routing_hook.py` 会在 Codex 未就绪时自动毫秒级降级放行原生子代理）。
5. 开箱即用说明：安装即默认启用通用子代理走 Codex 联动（`enabled=true`, `intercept_native_subagents=true`），并按「对话显式指定 -> 预设 -> 工作台默认模型 -> `~/.codex/worker.config.toml` -> `~/.codex/config.toml` 合规默认模型」自动解析；可在插件顶部栏或四个面板右上角的「Codex 联动」开关随时一键关闭/开启；`browser`、`image-generator` 等原生专有子代理会自动放行。
6. 升级与配置保留：安装器会沿用有效安装收据中的界面布局和自定义目录，显式传入 `--ui-layout`、`--codex-home` 或 `--data-dir` 可以更改对应选择。重复运行安装脚本升级插件时，会自动保留用户所有其他插件、账户设置、聊天记录、`~/.gemini/antigravity/plugin_data/agy-codex/workbench-config.json` 及已有 `~/.codex/worker.config.toml`（仅显式传 `--force` 时才覆盖 `worker.config.toml`）；不要强制关闭正在承载当前对话的 Antigravity 客户端，也不必手动编辑 `~/.gemini/config/config.json`。
7. 若 Antigravity 正在运行，新安装的插件会自动被发现；如覆盖升级了已运行中的插件，MCP Server 可在 **MCP Servers** 设置中刷新 `agy-codex`，右侧 Sidecar 工作台（v1.8.1+）可直接点击顶部版本横幅的 **「立即重载工作台」** 无感热切换新版（首次安装或从旧版升级时重启一次 Antigravity 即可）。
8. Antigravity v2.39+ 将插件全局入口放在左侧可折叠的 **Plugins** 分组，也可从右侧 **Overview -> Plugins** 或聊天胶囊打开。v2.42+ 新装含本地 Hook 的插件若显示 **Needs review** 徽章，请在插件详情页确认启用。

从 v1.8.2 升级后，请确认所有任务已结束，再手动停止一次该插件旧版常驻 `runtime_broker.py` 并刷新 MCP 或重启 Antigravity。

## 卸载步骤

- **Windows (PowerShell)**：`powershell -NoProfile -ExecutionPolicy Bypass -File .\uninstall.ps1`（保留预设与历史数据可加 `--keep-data`）
- **macOS / Linux**：`sh ./uninstall.sh`（或 `python3 uninstall.py --keep-data`）

卸载仅移除 `~/.gemini/config/plugins/agy-codex/`（以及未指定 `--keep-data` 时移除 `~/.gemini/antigravity/plugin_data/agy-codex/`），不会删除 `~/.codex/config.toml`、Codex 历史会话、其他 Antigravity 插件或聊天记录。
