# `plugin/agy-codex/server/` — 后端模块架构与职责清单

本目录采用**纯 Python 3.11+ 标准库**实现（零第三方依赖），按职责分为 7 个清晰层次。

> [!TIP]
> 打包时 `install.py` 会自动复制本目录下全部 `.py` / `.json` 运行文件，并**自动排除本 `README.md`**，不会污染终端用户的安装目录。

---

## 分层模块清单

### 1. 宿主路由与会话作用域层
| 模块 | 职责 |
| :--- | :--- |
| `routing_hook.py` | Antigravity 生命周期钩子入口（`SessionStart` / `PreToolUse` / `PreInvocation` / `Stop`）：检测 CLI 就绪、输出 `sidecar_ready` 提示、按规则拦截通用原生子代理并同步活跃会话 |
| `codex_scope.py` | 原子维护 `active-scope.json` 与 `scope-title-cache.json`（含进程内+跨进程 `.scope.lock` 锁），通过严格回环校验、无代理直连本机 `ConversationService` 解析 Antigravity 真实会话标题 |

### 2. MCP 协议与任务编排层（原 `mcp_server.py` 拆分）
| 模块 | 职责 |
| :--- | :--- |
| `mcp_server.py` | **MCP Stdio 入口与总门面**：`McpServer`（JSON-RPC 分发）、`RunManager`（组合执行与生命周期 Mixin + `start_run` 编排）、`serve_stdio` / `main()`，并向后兼容重导出下层符号 |
| `codex_version.py` | MCP、Sidecar、Broker、app-server 和私有 OAuth 共用的启动版本 |
| `run_capacity.py` | 按运行 ID 合并管理器、磁盘组头和 Broker 的占用记录，校验全局与单模型并发限制 |
| `run_errors.py`、`cancel_reason.py` | 统一容量拒绝、取消来源和停止原因，供脚本与模块入口复用 |
| `mcp_schemas.py` | 全部 MCP 工具 JSON Schema 定义（**严格保持模型可见工具 = 10 个**，其余均为 `visibility: ["app"]` 管理/UI 工具） |
| `run_state.py` | `RunState` 数据类、运行时环境变量/正则凭据脱敏、控制事件与待决提问清洗、健康度/上下文窗口/Prompt 拆分辅助 |
| `run_execution.py` | `RunExecutionMixin`：Broker 通道桥接（`_execute_broker` / `_broker_merge` / `_reconcile_broker_run` / `_reconcile_offline_broker_run` 离线僵尸对账与回写，含 `ephemeral_broker` fail-closed 保护）与传统 `codex exec` 子进程执行器、3s 节流 rollout 回填与 JSONL 事件流解析 |
| `run_lifecycle.py` | `RunLifecycleMixin`：只读查询汇总（预过滤低延迟 `list_runs` / `get_history` / `summarize_attention_runs` / `summarize_active_sessions` / `get_run_diff_preview` / `get_progress_snapshot`）与生命周期变更（`steer` / `reply` / `turn_origin` 与 `lenient_handoff` / `retry` / `pin` / `close` / `reopen` / `destroy` / 离线兜底 `cancel` / 后台异步 24h 清理） |
| `codex_pulse.py` | Broker 和 exec 共用的运行进展摘要、连续失败计数、循环与静默检测、逐任务异常序号 |
| `codex_live_progress.py` | 限制模型可见的脉搏字段，仅在授权后为独立写任务采样 Git 工作树 |
| `codex_briefs.py` | 面向主 Agent 的精简纯文本 MCP 简报格式化（含活态控制元数据与原生 Review Findings 摘要） |

### 3. 常驻运行时 Broker 层（原 `runtime_broker.py` 拆分）
| 模块 | 职责 |
| :--- | :--- |
| `runtime_broker.py` | **Broker 状态机与常驻进程入口**：`RuntimeBroker` 并发任务池管理、盘中 `steer` / `question_pending` / `interrupt` / `fork`、终态原子回写 `runs/<id>/state.json`、空闲版本热交接与 `start_or_connect_broker` |
| `broker_storage.py` | Windows 仅当前用户 ACL 安全文件写、防符号链接原子替换、`BrokerSingletonLock` 单例锁、死元数据 PID 探测与锁内安全清理、`GroupControlLedger` 控制事件账本与 `codex.log` 追加写 |
| `broker_ipc.py` | 长度前缀二进制帧协议、Win32 Named Pipe（ctypes 安全描述符）与 Unix Domain Socket 双传输 `RuntimeBrokerServer` / `RuntimeBrokerClient` |
| `codex_app_server_client.py` | 插件私有 `codex app-server --stdio` JSON-RPC 客户端与连接池 `AppServerPool`、无密 TOML 配置生成 |
| `codex_broker_telemetry.py` | App-Server 通知归一化：`commandExecution` / `mcpToolCall` / `fileChange` / `agentMessage` / `reasoning`、`live_phase`、`steer_unavailable_reason` 与双格式 Token/上下文用量归一 |

### 4. CLI 执行、进程、Git 与体检层（原 `codex_run.py` 拆分）
| 模块 | 职责 |
| :--- | :--- |
| `codex_run.py` | **CLI 执行总门面**：`build_codex_command` 命令构建、Handoff 容错解析、`PanelStateSyncer`、独立执行器 `run_codex` 与 CLI `main()` |
| `codex_process.py` | `codex` / `npm` / `git` 路径探测、CLI 能力与 `app-server` 探针、Windows/POSIX 进程存活/创建时间校验、进程树强杀与 Windows `CREATE_NO_WINDOW` 静默参数 |
| `codex_git.py` | 安全 Git 执行（`run_git_limited`）、隔离 Worktree 创建/回滚、`safe.directory` 注入、Worker 环境变量构建与原生 `review_target` 指纹校验 |
| `codex_doctor.py` | 本地图片附件防 UNC/重解析点安全校验、`preview_command_report` 命令预览、`doctor_report` / `run_doctor` 环境体检 |

### 5. 模型目录、隔离白名单与存储回执层（原 `codex_catalog.py` 拆分）
| 模块 | 职责 |
| :--- | :--- |
| `codex_catalog.py` | **目录发现与白名单总门面**：`discover_models_and_config`、`resolve_effective_run_config`、Orchestrator/排除模型守卫、Provider 认证检查与 `collect_isolated_overrides` |
| `codex_catalog_sync.py` | 活动 Provider `/models` 拉取与安全解析、OpenAI/Magpie/LiteLLM 兼容、`model_catalog_json` 无损合并、备份与 `workbench_only` 变更应用 |
| `codex_storage.py` | 插件数据目录与私有 `CODEX_HOME` 路径/回执校验、配置跨进程锁、防符号链接检查、Windows 重试原子写、同步备份与 `check_sidecar_ready`、`read_install_receipt` |
| `codex_workbench_config.py` | TOML 读写与字面量编码、敏感键/URL 脱敏校验、`DEFAULT_WORKBENCH_CONFIG` 与 `DEFAULT_PRESETS` 定义、`workbench-config.json` 规范化与持久化 |

### 6. 交接、恢复、统计与留存层（原 `codex_telemetry.py` 拆分）
| 模块 | 职责 |
| :--- | :--- |
| `codex_handoff.py` | 严格终态 Handoff 解码器（含非 OpenAI 网关 JSON 围栏容错）、前向分批只读附件暂存、反向 Git Worktree Diff 收集与凭据脱敏（`handoff_schema.json`） |
| `codex_recovery.py` | 持久化策略矩阵（`persist="auto"/true/false`）、恢复能力位计算（`can_resume_next_turn` / `next_action`）与未授权跨会话脱敏投影 |
| `codex_telemetry.py` | **统计与账本总门面**：`stats-ledger.jsonl` 加锁读写与 `compute_stats` 双源统计报表聚合 |
| `codex_local_sessions.py` | 只读扫描 Codex Desktop `state_*.sqlite`、解析 `rollout-*.jsonl` 尾部 Token 与对话片段、`telemetry-cache.json` 缓存 |
| `codex_retention.py` | Windows 句柄校验防符号链接的私有 rollout 物理删除、24h TTL 过期清理（`prune_expired_runs`）与归档指标 |

### 7. Sidecar HTTP、OAuth、探针与在线更新层
| 模块 | 职责 |
| :--- | :--- |
| `sidecar_server.py` | 仅绑定 `127.0.0.1` 的本机工作台 HTTP 服务：基于 `(port, token)` 的确定性会话令牌与严格 Origin 校验、`/api/snapshot` 单次分组投影、后台非阻塞标题同步、`/api/tool` 白名单转发（含 `sync_provider_models`、`apply_catalog_sync` 与 `restart_sidecar`）与 `sidecar-ready.json` 心跳 |
| `codex_oauth.py` | 在带回执的插件私有 `CODEX_HOME` 中运行官方 Codex 独立登录/状态轮询/登出，绝不读取或复制个人 `auth.json` |
| `codex_probe.py` | 隔离模型连通性探测（`model-probes.json` 并发锁缓存）与需用户显式确认的 Codex CLI 安装器（`CliInstaller`） |
| `codex_updater.py` | 基于标准库的 GitHub Releases 更新检查、安全下载校验与安装器编排 |

---

## 不可破坏的后端红线

1. **Windows 零黑窗**：本目录所有 `subprocess.Popen` / `subprocess.run` 必须传入 `creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)`（由 `tests/test_release_smoke_e2e.py::test_1_windows_silent_subprocess_audit` 静态 AST 门禁强制检查）。
2. **模型可见工具严格 = 10 个**：`mcp_schemas.py` 中未标注 `visibility: ["app"]` 的工具数必须恒为 10；绝不暴露破坏性 worktree 删除工具。
3. **凭据与 `reply_token` 零泄露**：所有日志、简报、Diff 预览、控制事件预览与跨会话查询均须脱敏；`reply_token` 仅作同线程鉴权参数。
4. **门面兼容与 `runpy` 安全**：五大门面模块（`mcp_server` / `codex_run` / `runtime_broker` / `codex_catalog` / `codex_telemetry`）持续重导出子模块公开与测试引用的符号；`install.py` 通过 `runpy.run_path` 加载零同级依赖的 `codex_storage.py`。
