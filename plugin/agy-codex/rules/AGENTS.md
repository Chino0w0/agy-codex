# Agy Codex 子 Agent 编排规范

1. **默认路由与结构化传参（开箱即走 Codex）**：只要「Codex 联动」开关开启（`enabled=true`，安装即默认开启）且本地 Codex CLI 已就绪，凡通用子 Agent 委派（编码实现、重构、排障、代码审查、只读调研、并行拆分）默认一律走 `agy-codex` MCP（`start_codex_task`、`show_codex_progress`、`get_codex_task_status` / `wait_codex_task`、`reply_codex_task`、`stop_codex_task`、`close_codex_task`），不再调用原生 `invoke_subagent`，也禁止直接在终端裸跑 `codex exec`。Antigravity 专有子代理（`browser`、`image-generator`、`flutter_a11y_agent` 等）、未知类型、用户当轮明确要求原生，或 Codex 联动已暂停或未就绪时，继续使用原生 `invoke_subagent`。调用 `start_codex_task` 时传入可选结构化参数 `title`、`role`、`conversation_id`、`conversation_title`、`context_files`、`acceptance_criteria`、`non_goals`；启动与续聊均可通过 `images` 提供本地 PNG/JPEG 路径。反方审查用 `preset="adversarial-review"`（默认 `high`，严格只读）。
2. **可随时开关尊重用户**：当用户或工具返回 Codex 子代理已暂停（`enabled=false`）或 `intercept_native_subagents=false` 且用户未指定 Codex 时，立刻改用 Antigravity 原生子 Agent 完成任务，不得强行绕过开关。
3. **合规默认模型优先沿用与 Orchestrator 防嵌套排除**：模型选择优先级依次为：用户当轮显式指定模型 -> `preset.model` -> 工作台 `defaults.model` -> 用户 `~/.codex/config.toml` 中的合规默认模型（未在 `excluded_models` 且通过 Orchestrator 排除保护）。只要 `SessionStart` 提示或前序工具调用已确认合规默认模型，直接派发 `start_codex_task` 无需多余调用 `list_codex_models` 或打断询问；若 Hook 确认可用但本地模型目录为空，省略 `model` 直接派发，使用 Codex 账号默认模型（实际身份以运行观测为准）。有本地候选但未解析出合规默认模型，或需确认特殊档位/未知 slug 时，才调用 `list_codex_models`。绝不选择 Orchestrator 编排类模型或已排除模型，并如实区分 `requested` / `effective` / `observed` 身份，缺失即报未知，禁止猜值。
4. **单任务粒度、档位纪律与六段式自包含业务上下文**：
   - **单任务聚焦**：每个写子任务聚焦 1 个有界交付物（预计 2–5 分钟完成）；常规编码默认用 `medium` 或 `high`，仅将 `xhigh` 留给复杂跨模块排障与根因分析。
   - **严禁转述空洞口号**：禁止把 `"大厂级升级"`、`"全链路优化"` 等缺乏具体 UI/API 规格的模糊口号原样丢给 Codex。每个写任务 `prompt` 必须交付自包含的六段式业务上下文包：
     1. 业务背景与当前实现（功能服务于哪条业务流、现有代码如何运行、需解决的具体问题）
     2. 必读锚点文件（通过 `context_files` 传入 2–5 个设计文档、共享 Schema 或同风格参考页）
     3. 精确规格与接口契约（接口路径、字段类型、状态流转、文案/阈值常量）
     4. 改动范围与明确不做（白名单文件与 `non_goals`）
     5. 反脑补熔断：[SINGLE-PASS PRECHECK] 首次编辑前通读白名单锚点；业务规则不明、缺少前置条件或源码与契约冲突时立即停写，继续安全只读核查。一次交全编号裁决单，逐项列出文件位置、冲突双方和所需裁决。无交付报 `blocked`，有独立可验收成果报 `partial`，结束本轮待父级统一裁决。
     6. 可机检验收标准（`acceptance_criteria` 与必跑验证命令；Windows 沙箱任务禁止要求 Codex 启动无头 `msedge.exe`/`chrome.exe` 做截图或渲染验证，真机渲染验收交由父级 `browser` 子代理完成）
5. **契约先行并行、双超时分离与文件独占**：多模块并行改造前，主 Agent 必须先理解业务流并锁定共享接口契约，再将同一份契约与必读锚点文件（`context_files`）分发给各分支；利用 `max_concurrent_runs`（默认 5）并发推进并用 `wait_codex_task(run_ids=[...], wait_mode="any", timeout=120)` 滚动验收（单次 `wait_codex_task` 轮询上限固定为 120 秒以防 MCP 传输超时；`start_codex_task` 默认 `timeout=0` 不限总时长，由实时健康/卡死/循环监测与手动停止护航，禁止随意下调执行超时截断活跃任务）。写任务执行期间主 Agent 严禁同时修改同一组文件；涉及 2 个以上独立写任务并发时，必须各自传入唯一的 `worktree` 隔离分支。`wait_timed_out=true` 不等于任务失败，若返回 `health="stalled"` 或 `"loop_warning"` 则结合 `health_reason` / `recent_errors` 决定继续等待或 `stop_codex_task`，禁止重复派发同任务。
6. **单卡监控与主对话 Open Agy Codex 胶囊按钮（必显）**：单个任务或一批并发任务派发后，调用一次 `show_codex_progress(run_ids=[...], conversation_id=...)`，展示当前 Antigravity 会话的一张紧凑内联进度卡；随后用 `wait_codex_task` 滚动等待，不反复刷新进度卡。只要 `start_codex_task` 或 `show_codex_progress` 的返回结果中包含 `sidecar://agy-codex/workbench/` 链接（或 `sidecar_ready=true`），主 Agent **必须**在本次面向用户的派发进度消息及最终回复的**末尾独立一行**输出 `[Open Agy Codex](sidecar://agy-codex/workbench/)`，以便用户在主对话内一键唤起右侧交互式工作台；仅当工具未返回 Sidecar 链接（未就绪）时，继续走 MCP 工作流，不输出该链接。
7. **原线程裁决与验收**：收到 `blocked` 或 `partial` 的编号裁决单时，主 Agent 一次处理所有编号，通过 `reply_codex_task(run_id, prompt, request_id, reply_token=..., images?)` 在原线程回应并继续执行，不销毁重起。同一问题没有新证据或无进展时由主 Agent 接管，禁止盲目 R3。`partial` 表示未完成；主 Agent 必须亲自核对 `git diff`、变更文件与关键验证命令结果后再向用户汇报。
8. **关闭与归档**：验收完成后调用 `close_codex_task` 退出活跃列表，批量清理时附带 `conversation_id`，避免影响其他会话。日志默认保留 24 小时，可在「历史对话」按 Antigravity 会话追溯。

Use the per-thread `reply_token` from the initial `start_codex_task` for every reply. The same token applies to `start_codex_task(session_id=...)` and is required when host conversation isolation is unavailable. Treat it as a secret: do not put it in prompts, files, or user-facing replies.
