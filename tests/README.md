# `tests/` — 测试矩阵与发布门禁指南

全套测试基于 Python 标准库 `unittest`，无需额外第三方测试依赖。

## 常用测试命令

```powershell
# 1. 全量离线单测（默认，零网络依赖，约 2 分钟）
python -m unittest discover -s tests

# 2. 发布前离线 E2E 门禁（快速校验 Windows 无黑窗、沙箱、Broker 生命周期、路由钩子、版本同步）
python -m unittest -v tests.test_release_smoke_e2e

# 3. 真实中转站 Live E2E Smoke（会实际调用本机 codex-cli 与模型，隔离在临时目录）
$env:AGY_CODEX_LIVE_SMOKE='1'
python -m unittest -v tests.test_release_smoke_e2e

# 4. 改单个模块时只跑对应测试（秒级反馈）
python -m unittest -v tests.test_codex_scope tests.test_routing_hook
```

## “改哪个模块跑哪个测试”速查表

| 测试文件 | 覆盖的源码模块与重点 |
| :--- | :--- |
| `_mcp_test_base.py` | 共享 MCP 测试夹具 `McpServerTestBase`（假 Codex CLI、JSON-RPC 调用辅助；不含 `test_*` 用例） |
| `test_mcp_server.py` | `mcp_server.py` / `mcp_schemas.py` / `codex_run.py`：核心协议、10 工具上限、`start/wait/status` 与命令拼装 |
| `test_mcp_lifecycle.py` | `run_lifecycle.py`：并发准入、失败回滚、`reply` / `retry` / `fork` / `pin` / `close` / `reopen` / `destroy` / `history` / 24h 留存 |
| `test_mcp_security_and_broker.py` | `run_state.py` / `run_execution.py`：跨会话脱敏、附件安全、`ephemeral_broker`、盘中 `steer`、`attention_runs`、`get_run_diff_preview` |
| `test_runtime_broker.py` | `runtime_broker.py` / `broker_storage.py` / `broker_ipc.py`：OS-ACL IPC、并发池、锁粒度、断链重连、空闲热交接与盘中控制 |
| `test_broker_selfheal.py` | `broker_storage.py` / `runtime_broker.py` / `run_execution.py` / `run_lifecycle.py` / `sidecar_server.py`：死元数据清理、Broker 写读双向离线僵尸自愈、离线 `cancel_run` 兜底、Sidecar `restart_sidecar` 与非 Broker 通道提示 |
| `test_proactive_collab.py`、`test_collab_briefs.py` | 真实 MCP 授权、跨会话隔离、运行中简报、异常游标、独立工作树 Git 采样与锁序 |
| `test_broker_pulse.py`、`test_exec_pulse.py` | Broker 和 exec 的事件去重、脉搏脱敏、失败计数、静默计时与唤醒 |
| `test_codex_broker_telemetry.py` | `codex_broker_telemetry.py`：命令/MCP/文件变更/思考阶段与双格式 Token 用量归一化 |
| `test_app_server_client.py` | `codex_app_server_client.py`：`codex app-server --stdio` JSON-RPC 客户端、连接池、无密 TOML 生成与 Windows 后代进程清理 |
| `test_catalog_and_whitelist.py` | `codex_catalog.py` / `codex_storage.py` / `codex_workbench_config.py`：数据目录回执、白名单隔离、预设与脱敏 |
| `test_telemetry.py` | `codex_telemetry.py` / `codex_local_sessions.py` / `codex_retention.py`：SQLite/Rollout 扫描、账本锁、统计报表 |
| `test_codex_recovery.py` | `codex_recovery.py` / `codex_retention.py`：持久化策略矩阵、24h TTL 销毁与句柄安全校验 |
| `test_codex_handoff.py` | `codex_handoff.py`：严格 Handoff 解码、非 OpenAI 网关容错、前/反向文件交接与 Diff 脱敏 |
| `test_codex_scope.py` | `codex_scope.py` / `routing_hook.py`：`active-scope.json` 并发锁、防 DNS/hosts 投毒回环标题解析、`PreInvocation` |
| `test_routing_hook.py` | `routing_hook.py`：`SessionStart` / `PreToolUse` 子进程矩阵与开关尊重 |
| `test_probe_and_onboarding.py` | `codex_probe.py` / `codex_doctor.py`：隔离连通性探测、CLI 安装器、Git `safe.directory` 恢复 |
| `test_codex_oauth.py` | `codex_oauth.py`：隔离私有目录 OAuth 登录全流程（离线无外网） |
| `test_updater.py` | `codex_updater.py`：GitHub 更新检查、下载校验与安全安装编排 |
| `test_catalog_sync.py` | `codex_catalog_sync.py`：活动 Provider `/models` 解析、查询参数与重定向安全、无损目录合并、备份、`workbench_only` 与模型管理更新 |
| `test_sidecar.py` | `sidecar_server.py` + `ui-src/` + `assets/app.html`：鉴权/Origin/快照投影/低延迟 `/api/tool` + 连续对话流、左侧悬浮定位条、自由文本去重、隐藏横幅与无 `U+00B7` 守卫 |
| `test_installer.py` | `install.py` / `uninstall.py`：跨平台安装、就地原子覆盖、回执安全校验与卸载保留规则 |
| `test_release_smoke_e2e.py` | 全链路离线门禁（`test_1`–`test_7`）+ 可选真实中转站 Live Smoke（`AGY_CODEX_LIVE_SMOKE=1`） |

## 平台注意事项

- **Windows Headless Chromium 跳过**：`test_sidecar.py` 默认在 Windows 上跳过无头浏览器测试（避免受限沙箱触发 Crashpad 弹窗）；仅在受信任非沙箱宿主设置 `AGY_CODEX_RUN_BROWSER_TESTS=1` 时启用。
- **Windows 沙箱 `tempfile`**：在 Codex 受限写沙箱内运行 Python 3.14 的 `tempfile.TemporaryDirectory` 可能遇到 ACL 权限限制，完整 `unittest` 验收应始终在宿主环境运行。
