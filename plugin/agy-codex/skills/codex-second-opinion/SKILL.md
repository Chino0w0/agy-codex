---
name: codex-second-opinion
description: >-
  Request a strict read-only cross-model review, adversarial review, or deep root-cause debug second
  opinion from Codex (`review` / `adversarial-review` / `debug`). Trigger before merging or on stubborn bugs.
---

# Codex Second Opinion（跨模型独立审查与会诊）

在完成重要功能、准备合并分支或遇到复杂疑难 Bug 时，请 Codex 中的另一个模型家族以**严格只读（`read-only`）**身份提供独立视角审查，避免单一模型盲区。

## 开关尊重、结构化参数与档位纪律

- **开箱即用与开关尊重**：在 `enabled=true` 且 `intercept_native_subagents=true` 且本地 Codex CLI 已就绪时，独立只读审查与根因会诊子任务默认优先走 `agy-codex` MCP（`preset="review"` / `"adversarial-review"` / `"debug"`）；当用户或工具返回 Codex 子代理已暂停（`enabled=false`，或 `intercept_native_subagents=false` 且用户未指定 Codex）时，立刻改用 Antigravity 原生子 Agent 完成审查，不得强行绕过开关。
- **合规默认模型优先沿用、Orchestrator 排除与身份如实汇报**：模型选择依次遵循「用户当轮指定 -> `preset.model` -> 工作台 `defaults.model` -> `~/.codex/config.toml` 合规默认模型」（符合 `exclude_orchestrator_models=true` 与 `excluded_models`，绝不选择 Orchestrator 编排类模型或已排除模型），有本地候选但未解析出合规默认模型时，先调用 `list_codex_models` 列给用户选定。若 Hook 确认可用但本地模型目录为空，省略 `model` 直接派发，使用 Codex 账号默认模型（实际身份以运行观测为准）。汇报模型时必须如实区分 `requested` / `effective` / `observed` 身份，缺失即报未知，禁止猜值。
- **结构化传参、发车不干等与单卡监控**：调用 `start_codex_task`（保持默认 `timeout=0` 不限总时长、只读（`read-only`）与可写（`write`）任务均默认保持 `persist="auto"`，切勿为了只读而随手传 `persist=false`；默认走隔离 Broker 通道同时支持盘中实时插话、实时 Token/上下文占用与断网续聊；对已完成且基线干净的只读分析可按需使用 `fork_from_run_id` 多视角分身审查）时传入可选参数 `title`、`role`、`conversation_id`、`conversation_title`、`context_files`、`acceptance_criteria`、`non_goals`；需要视觉证据时用 `images` 传本地 PNG/JPEG 路径列表。派发后调用一次 `show_codex_progress(run_ids=[...], conversation_id=...)` 展示单张紧凑内联卡。若 `SessionStart` 或前序工具已确认 `sidecar_ready=true`，仅在最终答复末尾独立一行附一次 `[Open Agy Codex](sidecar://agy-codex/workbench/)`；未就绪时不附链接。
- 进度卡仅展示状态，MCP 不会自动唤醒主 Agent。收尾前必须调用 `wait_codex_task` 收取结果。即使 `wait_timed_out=false`，也要继续等待 `still_running_ids`，按任务续传已处理的 `after_control_seq`，勿回塞已完成的 `run_id`。主 Agent 可先推进不冲突的只读核查，盘中发现补充证据且 `can_steer_live=true` 时可用 `steer_codex_task` 补充（遇 `wake_reason="question_pending"` 时用 `steer_codex_task(run_id, expected_turn_id, request_id, expected_control_seq, answer={question_id, answer_text})` 回答业务问题，绝不代人审批权限）；需要结论时再用 `wait_codex_task(..., timeout=120, after_control_seq=...)` 等待（不刷卡；`wait_timed_out=true` 不等于失败，若返回 `health="stalled"` 或 `"loop_warning"` 则结合 `health_reason` / `recent_errors` 决定继续等待或 `stop_codex_task`，禁止重复派发；若因断网报 `error` 且 `next_action="reply"`，优先用 `reply_codex_task` 原线程续跑）。
- **档位纪律与粒度**：常规合并前代码审查（`review`）使用 `medium` 或 `high`，仅将 `xhigh` 留给复杂疑难根因会诊（`debug`）；单次会诊聚焦 1 个有界问题域（2–5 分钟）。

## 按审查目标选择方式（原生 Git 速审 vs 反方深度审查）

1. **原生 Git 速审（`start_codex_task(..., review_target={kind:"uncommitted"|"base"|"commit", ...})`）**：
   - 适合快速判断 **“这批 Git 差异引入了什么回归”**。直接传互斥参数 `review_target`（不混传自定义 `prompt`/`preset`/`mode="write"`/`session_id`），返回 `{kind:"review", target, verdict:"findings"|"no_findings"|"inconclusive", findings, summary, target_changed}`。
2. **合并前代码审查（`preset="review"`，默认 `read-only` + `medium`）**：
   - 通过 `context_files` 传入 2–5 个待审核心文件/设计契约，`non_goals` 明确只读与不修改代码，`acceptance_criteria` 列出重点核查项（正确性、边界条件、安全与并发、测试覆盖），禁止只传 `"大厂级升级"` 或 `"全链路优化"` 这类空洞口号而不给具体验收规格。
3. **反方对抗式审查（`preset="adversarial-review"`，严格 `read-only`，默认 `high`）**：
   - 适合判断 **“即使 diff 没碰，跨文件调用链、系统约束与并发边界是否仍成立”**。独立寻找反证、隐藏缺陷、竞争条件和契约不符。要求区分已核实事实与假设，并给出每项发现的影响与具体核验方法。没有发现时列明所查范围与覆盖缺口；有发现但审查已完成时仍返回 `status="done"`。此预设不能与 `mode="write"` 同用，也不与原生 `review_target` 自动串跑。
4. **疑难根因会诊（`preset="debug"`，默认 `read-only` + `xhigh`）**：
   - 当主线排查陷入僵局或存在多个竞争假设时，把完整现象、复现命令、已排除假设、接口契约与 2–5 个关键锚点文件（`context_files`）交给推理强度更高的 Codex 模型做独立根因推演；若线索不足，应用编号裁决流程，不臆测结论。

## 分级、上下文交接与输出要求

在 `prompt` 中要求 Codex 按以下规范报告：
- 每条发现按 **`Critical` / `Important` / `Minor`** 分级；
- 必须附带精确的 **`file:line`** 位置、触发条件与最小可验证证据；
- 严禁修改任何文件（由 `mode="read-only"` 强制保证）。
- 若后续要把审查发现转交给写 Worker 修复，主 Agent 必须补齐完整的六段式自包含业务上下文包（1. 业务背景与当前实现、2. 2–5 个必读锚点 `context_files`、3. 精确规格与接口契约、4. 改动范围与 `non_goals`、5. 编号裁决的反脑补熔断、6. `acceptance_criteria` 与必跑验证命令；Windows 沙箱任务禁止要求 Codex 启动无头 `msedge.exe`/`chrome.exe` 做截图或渲染验证，真机渲染验收交由父级 `browser` 子代理完成）。

[SINGLE-PASS PRECHECK] 首次编辑前通读白名单锚点；业务规则不明、缺少前置条件或源码与契约冲突时立即停写，继续安全只读核查。一次交全编号裁决单，逐项列出文件位置、冲突双方和所需裁决。无交付报 `blocked`，有独立可验收成果报 `partial`，结束本轮待父级统一裁决。

## 主 Agent 甄别与归档原则（禁止审查套审查）

1. **技术甄别而非盲从**：逐条核实 Codex 指出的 `file:line` 与复现逻辑，有道理则采纳修复，误报则明确说明原因并忽略；若返回 `status="partial"`，视为未完成审查，需先补齐剩余范围复核而不能当作 `done`。若 `blocked` 或 `partial` 回传编号裁决单，主 Agent 一次裁决所有编号，再通过 `reply_codex_task(run_id, prompt, request_id, reply_token=..., images?)` 在原线程续接，不销毁重起。同一问题没有新证据或无进展则由主 Agent 接管，禁止盲目 R3。
2. **禁止无限套娃审查**：一般只对真正新发现的高风险改动追加单点复核，避免对已确认通过的代码循环互相审查消耗时间和上下文。
3. **关闭与归档**：甄别结论并验证 diff 与测试通过后，调用 `close_codex_task(run_id)` 退出活跃列表（批量清理时附带 `conversation_id`，避免影响其他会话），默认保留 24 小时日志供「历史对话」按 Antigravity 会话追溯。
4. **最终责任在主 Agent**：采纳修改后必须亲自验证 diff 与测试通过再结束任务。

Use the per-thread `reply_token` from the initial `start_codex_task` for every reply. The same token applies to `start_codex_task(session_id=...)` and is required when host conversation isolation is unavailable. Treat it as a secret: do not put it in prompts, files, or user-facing replies.
