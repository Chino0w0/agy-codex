---
name: codex-dispatch
description: >-
  Delegate single or sequential bounded coding, debugging, refactoring, or exploration tasks to local
  OpenAI Codex CLI via `agy-codex` MCP tools. Trigger before calling `agy-codex` for single-task delegation.
---

# Codex Dispatch（单任务精准委派与模型路由）

让 **Antigravity** 担任架构规划、任务拆解、Code Review 与最终验收者，将有界执行任务精准派给本机 **Codex CLI** 中指定的模型与推理档位。

## 何时派给 Codex vs Antigravity 亲自/原生处理

- **默认一律派给 Codex**（开关 `enabled=true` 且就绪时）：边界清晰的模块实现、样板/脚本生成、有明确复现步骤的 Bug 修复、独立只读代码调研（含原本走 `research` 的任务）、以及跨模型验证/审查任务。
- **Antigravity 亲自/原生处理**：1–2 行的极小修改、需要 `browser` / `image-generator` 等 Antigravity 专有子代理的交互任务、全局架构决策与最终 `git diff` 审查验收。
- **可随时开关尊重用户**：当用户或工具返回 Codex 子代理已暂停（`enabled=false`）或 `intercept_native_subagents=false` 且用户未指定 Codex 时，立刻改用 Antigravity 原生子 Agent 完成任务，不得强行绕过开关。禁止在终端直接裸跑 `codex exec`。

## 标准派发流程

### 1. 模型与预设发现（合规默认优先沿用）
若 `SessionStart` 钩子或前序对话已告知合规默认模型，可直接派发 `start_codex_task`，无需重复调用 `list_codex_models`；如需筛选可用模型/档位，或有本地候选但未解析出合规默认模型时才调用 `list_codex_models(query=..., provider=...)`（其返回精简的文本调度简报与完整结构化信息）：
- 可见模型（`visibility != "hide"`，含 `custom_models`、`model_catalog_json`、`models_cache.json` 与 `config.toml`）、支持的 `supported_reasoning_levels` 与 `context_window`；
- 已脱敏的 `providers`、`presets`（默认包含 `explore` / `coding` / `frontend` / `review` / `adversarial-review` / `debug` / `fast`，含各自 `when_to_use`）与 `excluded_models`。
- **Orchestrator 与已排除模型禁选**：遵循 `exclude_orchestrator_models=true` 与 `excluded_models`，绝不选择 Orchestrator 编排类模型或已排除模型作为 Codex 子代理目标。
- **合规默认模型优先与身份如实汇报**：解析顺序为「用户当轮指定模型 -> `preset.model` -> 工作台 `defaults.model` -> `~/.codex/worker.config.toml` -> `~/.codex/config.toml` 合规默认模型（`effective_defaults.model` 且未被排除/非 Orchestrator）」。能解析出合规模型时直接派发；若 Hook 确认可用但本地模型目录为空，省略 `model` 直接派发，使用 Codex 账号默认模型（实际身份以运行观测为准）。汇报模型时必须如实区分 `requested` / `effective` / `observed` 身份，缺失即报未知，禁止猜值。

### 2. 单任务粒度、档位纪律与六段式自包含业务上下文

- **单任务粒度**：每个写子任务聚焦 **1 个有界交付物**（预计 2–5 分钟完成）；若需求跨越多个独立模块或阶段，先拆分成多个小任务依次或并行派发。
- **推理档位纪律**：常规编码任务默认使用 `medium` 或 `high`，仅将 `xhigh` 保留给复杂跨模块排障或疑难根因分析，避免无谓耗时与上下文膨胀。
- **严禁转述空洞口号**：禁止将 `"大厂级升级"`、`"全链路优化"` 等缺乏具体 UI/API 规格的模糊口号原样转发给 Codex；主 Agent 必须先消化需求与源码，再写出可执行契约。

在 `start_codex_task` 中结合结构化参数 `context_files`、`acceptance_criteria`、`non_goals`（以及 `title`、`role`、`conversation_id`、`conversation_title`），并在 `prompt` 中交付完整自包含的六段式业务上下文包：

```text
1. 业务背景与当前实现：<功能服务于哪条业务流、现有代码如何运行、需解决的具体问题>
2. 必读锚点文件：<通过 context_files 传入 2–5 个设计文档、共享 Schema 或同风格参考页>
3. 精确规格与接口契约：<接口路径、字段类型、状态流转、文案/阈值常量>
4. 改动范围与明确不做：<白名单文件/目录；与 non_goals 一致的禁止边界>
5. 反脑补熔断：[SINGLE-PASS PRECHECK] 首次编辑前通读白名单锚点；业务规则不明、缺少前置条件或源码与契约冲突时立即停写，继续安全只读核查。一次交全编号裁决单，逐项列出文件位置、冲突双方和所需裁决。无交付报 `blocked`，有独立可验收成果报 `partial`，结束本轮待父级统一裁决。
6. 可机检验收标准：<与 acceptance_criteria 一致的检查项及必跑测试/构建/静态检查命令；Windows 沙箱任务禁止要求 Codex 启动无头 msedge.exe/chrome.exe 做截图或渲染验证，真机渲染验收交由父级 browser 子代理完成>
```

### 3. 启动、发车不干等、单卡监控与关闭归档
1. 调用 `start_codex_task(prompt=..., cwd=..., preset=..., model=..., provider=..., effort=..., mode=..., persist="auto", title=..., role=..., conversation_id=..., conversation_title=..., context_files=[...], acceptance_criteria=[...], non_goals=[...], images=[...])`（保持默认 `timeout=0` 不限总时长、只读（`read-only`）与可写（`write`）任务均默认保持 `persist="auto"`，切勿为了只读而随手传 `persist=false`；默认走隔离 Broker 通道同时支持盘中实时插话、实时 Token/上下文占用与断网续聊以防断网丢进度）立即拿到 `run_id`、`requested`、`effective`、恢复能力位与可能的 `warnings`。`images` 支持本地 PNG/JPEG（不可变分批暂存）；外部产物通过可信登记 ID 安全只读交接，绝不用 `--add-dir` 放大写权。
2. 派发后调用一次 `show_codex_progress(run_ids=[...], conversation_id=...)`，用一张紧凑内联卡展示当前会话的任务，后续等待无需刷新。若 `SessionStart` 或前序工具已确认 `sidecar_ready=true`，仅在最终答复末尾独立一行附一次 `[Open Agy Codex](sidecar://agy-codex/workbench/)`；未就绪时不附链接。
3. 主 Agent 先盘点可独立推进的只读工作：沿上下游调用链核对共享契约和边界条件，查找调用方隐含的约束，准备回归测试与集成验证用例。独立分支、文档和浏览器核查也可以并行推进。
   - 发现新线索时，用 `get_codex_task_status(run_id=..., reply_token=...)` 对照已授权运行的最新计划 `latest_commentary`、最近三步 `recent_steps` 和独立写工作树的文件清单 `live_touched_files`。例如，若调用方依赖空值回退，但计划只覆盖正常输入，就把调用位置和空值用例发给 Codex。
   - 若发现偏差或漏改且 `can_steer_live=true`，立即调用 `steer_codex_task(run_id, expected_turn_id, request_id, expected_control_seq, prompt=..., images?, context_files?, reply_token?)` 补充证据、澄清或缩小范围。首次派发须写明交付目标、定位入口、可观察的验收条件及读写边界。扩大写权限、更换写入根或模型前必须先 `stop_codex_task`，再另立契约。
4. 进度卡仅展示状态，MCP 不会自动唤醒主 Agent。没有独立工作可推进时再等待。收尾前必须调用 `wait_codex_task` 收取结果，最终答复前必须逐项等到终态并验收。单次等待上限为 120 秒，例如 `wait_codex_task(run_id=..., reply_token=..., timeout=120)`。
   - 收到 `wake_reason="needs_guidance"` 时，先核对 `recent_errors` 和 `recent_steps`，沿调用链定位连续失败、循环或停滞的原因。若缺少线索且支持实时插话，立即用 `steer_codex_task` 补充具体位置和复现条件。处理后续等时，按本次返回的 `run_id` 和 `guidance_seq` 传入 `after_guidance_seq={run_id: guidance_seq}`，避免同一异常立即再次唤醒。
   - `wait_timed_out=true` 时先检查进展和报错。若返回 `health="stalled"` 或 `"loop_warning"`，结合 `health_reason` / `recent_errors` 决定继续核查还是调用 `stop_codex_task(run_id=..., reply_token=...)`。确认推进正常且没有其他独立工作后再续等，禁止重复派发同一任务。
   - 收到 `wake_reason="control_changed"` 时先读 `control_events`。遇到 `wake_reason="question_pending"` 时，只能用 `steer_codex_task(run_id, expected_turn_id, request_id, expected_control_seq, answer={question_id, answer_text}, reply_token=...)` 回答业务问题，绝不代人审批权限。若返回 `turn_already_completed`、`control_conflict` 或 `delivery_unknown`，先查最新状态，再判断是否需要 `reply_codex_task`，不要盲目重发。
   - 即使 `wait_timed_out=false`，也要跟踪 `still_running_ids`，勿回塞已完成的 `run_id`。续等时按任务分别传回已处理的控制事件游标 `after_control_seq` 和异常游标 `after_guidance_seq`。若终态为 `error` / `cancelled` 且 `can_resume_next_turn=true`（`next_action="reply"`），先核对上轮副作用，再用 `reply_codex_task` 在原线程续跑。
5. 待验收完成后，先查看反向交接的 `artifact_ref` 与真实观测变更清单，再调用 `close_codex_task(run_id)` 退出活跃列表；批量清理时附带 `conversation_id`，避免影响其他会话。日志默认保留 24 小时，可在「历史对话」按 Antigravity 会话追溯。

`workbench-config.json` 顶层的 `stop_guard` 默认开启。主 Agent 未调用工具便结束时，若宿主确认空闲且本会话仍有未完成的任务，`Stop` 钩子可针对同一用户输入和任务集合提醒一次。设为 `false` 可关闭提醒；无论开关状态如何，都须主动等待并验收。

`read-only` 与 `write` 模式默认均以插件数据目录下的私有 `CODEX_HOME` 走隔离 Broker 并自动持久化（支持盘中实时插话、实时 Token/上下文占用与原线程续聊），不复制或链接个人 `auth.json`；切勿为了只读而随手传 `persist=false`。若活动 Provider 只依赖个人 `auth.json` 或无法验证的 keyring，会回退临时通道；需要共享个人 Codex 环境时，可在设置中显式切换 `mapping.subagent_storage_mode="shared"`。

## 失败归因与控制纪律（防死循环）

1. 若 `ok=false`、`status="partial"`、`status="blocked"` 或测试未通过，先读取 `error` 与 `log_file` 定位根因（范围不清 / 缺上下文 / 沙箱限制 / 模型能力不足）：
   - `partial` 表示未完成。审查现有 diff 与剩余项；若 `blocked` 或 `partial` 回传编号裁决单，一次裁决全部编号，用 `reply_codex_task(run_id, prompt, request_id, reply_token=..., images?)` 在原线程补齐契约并继续执行。续聊可选传本地 PNG/JPEG 路径，不销毁重起。
   - 同一问题没有新证据或无进展，或临时模式不支持续聊时，由主 Agent 接管，禁止盲目 R3。能确认是执行能力不足且需要更换执行者时，先确保原任务已停止，避免写冲突。
2. **零盲信验收门禁**：无论 Codex 自报 `status: "done"` 与否，主 Agent 返回前必须核对 `changed_files`、`git diff` 与关键测试输出，由主 Agent 统一整合答复用户。

## 线程凭据

宿主无法确认会话归属时，请使用首次 `start_codex_task` 返回的线程凭据。Treat it as a secret: do not put it in prompts, files, or user-facing replies.

- 在 `reply_codex_task`、`start_codex_task(session_id=...)`、`start_codex_task(fork_from_run_id=..., reply_token=...)`、`steer_codex_task` 和 `stop_codex_task` 中传入原线程的 `reply_token`。分叉成功后请使用新线程返回的凭据。
- `wait_codex_task` 和 `get_codex_task_status` 单条查询可传 `reply_token`，批量查询用 `reply_tokens` 按 `run_id` 分别提供凭据。缺少授权时只能看到受限状态，无法验收任务正文。
