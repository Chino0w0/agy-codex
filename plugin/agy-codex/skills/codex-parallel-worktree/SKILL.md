---
name: codex-parallel-worktree
description: >-
  Orchestrate 2+ independent Codex workers concurrently with Git worktree isolation, slot limits,
  and rolling verification (`wait_mode="any"`). Trigger before parallel multi-module Codex dispatch.
---

# Codex Parallel Worktree（多子 Agent 并行与滚动验收）

当面临 2 个以上互不依赖、可并行推进的模块或调查域时，利用 `agy-codex` 的 `worktree` 隔离与滚动等待能力实现高吞吐并行开发。

## 与 Antigravity 原生子 Agent 的协作边界
- **开箱即默认与开关尊重**：只要「Codex 联动」开关（`enabled=true`）与默认接管（`intercept_native_subagents=true`）开启且本地 Codex CLI 已就绪，2 个以上可并行模块的编码/重构/排障/调研拆分默认通过 `agy-codex` 的 `worktree` 并发派发（仅 `browser`、`image-generator` 等原生专有子代理走原生）。当用户或工具返回 `enabled=false`（或 `intercept_native_subagents=false` 且用户未指定 Codex）时，立刻改用 当前可用的 Antigravity 原生并行工具，不得强行绕过开关。

## 并行编排四步法

### 1. 契约先行、单任务粒度与槽位规划
- **严格契约先行（Contract-First Parallelism）**：派发任何并行写 Worker 前，主 Agent **必须**先通读相关代码以理解完整业务流、锁定跨模块共享接口契约（接口路径、字段类型、状态流转、文案与阈值常量），并将同一份锁定契约与 2–5 个必读锚点文件（`context_files`）分发给每个分支；严禁在业务流和接口契约尚未确定前抢跑派发。
- **单任务粒度与档位纪律**：每个写分支只承担 **1 个有界交付物**（预计 2–5 分钟完成）；常规编码默认 `medium` 或 `high`，将 `xhigh` 留给复杂跨模块排障与根因分析。
- **严禁转述空洞口号**：禁止把 `"大厂级升级"`、`"全链路优化"` 等缺乏具体 UI/API 规格的模糊口号原样传给子分支。每个写分支 `prompt` 都必须包含自包含的六段式业务上下文包：
  1. 业务背景与当前实现（功能服务于哪条业务流、现有代码如何运行、需解决的具体问题）
  2. 必读锚点文件（通过 `context_files` 传入 2–5 个设计文档、共享 Schema 或同风格参考页）
  3. 精确规格与接口契约（接口路径、字段类型、状态流转、文案/阈值常量）
  4. 改动范围与明确不做（白名单文件与 `non_goals`）
  5. 反脑补熔断：[SINGLE-PASS PRECHECK] 首次编辑前通读白名单锚点；业务规则不明、缺少前置条件或源码与契约冲突时立即停写，继续安全只读核查。一次交全编号裁决单，逐项列出文件位置、冲突双方和所需裁决。无交付报 `blocked`，有独立可验收成果报 `partial`，结束本轮待父级统一裁决。
  6. 可机检验收标准（`acceptance_criteria` 与必跑验证命令；Windows 沙箱任务禁止要求 Codex 启动无头 `msedge.exe`/`chrome.exe` 做截图或渲染验证，真机渲染验收交由父级 `browser` 子代理完成）
- 按模块或测试文件划分互不交叉的写入范围；**同一组文件绝不分配给两个并发写任务**，写任务执行期间主 Agent 严禁同时修改同一组文件。
- 先检查 `SessionStart` 或工作台已给出的 `max_concurrent_runs`（默认 5）与当前活跃任务数，保持活跃槽位不超过上限。若 `model_limits` 列出单模型上限，请先通过 `list_codex_models` 查看当前占用，再分批派发。遇到 `model_capacity_exhausted` 时请求未入队，请等待占用该模型的任务释放槽位，或在用户允许时改派其他模型。
- **合规默认模型优先沿用、Orchestrator 排除与身份如实汇报**：遵循 `exclude_orchestrator_models=true`，绝不选择 Orchestrator 编排类模型或已排除模型。模型优先级依次为「用户当轮指定 -> `preset.model` -> 工作台 `defaults.model` -> `~/.codex/worker.config.toml` -> `~/.codex/config.toml` 合规默认模型」；只要其中一层已解析出合规模型即可直接并发派发，若 Hook 确认可用但本地模型目录为空，省略 `model` 直接派发，使用 Codex 账号默认模型（实际身份以运行观测为准）。有本地候选但未绑定合规默认模型时，再调用 `list_codex_models` 确认模型与档位分配。汇报模型时必须如实区分 `requested` / `effective` / `observed` 身份，缺失即报未知，禁止猜值。

### 2. 并发派发（强制写任务启用 `worktree`）
- **写任务**：为每个分支传唯一的 `worktree` 名称（例如 `worktree="auth-fix"`、`worktree="cli-flags"`），每个子 Agent 会在独立 Git worktree（分支 `codex/<name>`）中工作，主工作区保持干净。
- **只读任务与只读分身克隆（`fork_from_run_id`）**：可传 `mode="read-only"`，无需创建 `worktree`。独立找反证时选用 `preset="adversarial-review"`，默认 `high` 且严格只读。若某条只读调研已在干净固定 Git 基线上完成并读熟代码库，后续多视角只读分析可传 `fork_from_run_id` 从该已完成会话克隆分身（严禁对写任务、运行中或脏工作区使用 `fork`）。
- 调用 `start_codex_task`（保持默认 `timeout=0` 不限总时长、只读与可写均保持 `persist="auto"`，切勿为了只读随手传 `persist=false`）时传入可选结构化参数 `title`、`role`、`conversation_id`、`conversation_title`、`context_files`、`acceptance_criteria`、`non_goals`；需要截图或设计稿时通过 `images` 传本地 PNG/JPEG 路径列表。按任务复杂度混搭模型与档位（例如轻量批量脚本用 `preset="fast"`，核心模块用 `preset="coding"`，避免常规编码滥用 `xhigh`）。
- 一批任务发出后，只调用一次 `show_codex_progress(run_ids=[...], conversation_id=...)`，将该批进度汇总为一张紧凑内联卡。滚动等待不刷新进度卡。若 `SessionStart` 或前序工具已确认 `sidecar_ready=true`，仅在最终答复末尾独立一行附一次 `[Open Agy Codex](sidecar://agy-codex/workbench/)`；未就绪时不附链接。

### 3. 发车不干等与滚动验收（Rolling Verification）
1. 主 Agent 先盘点可并行推进的只读工作。沿上下游调用链检查共享契约、边界条件和隐含约束，准备覆盖分支交界处的回归测试和集成验证用例。用 `get_codex_task_status(run_ids=[...], reply_tokens=...)` 对照各已授权运行的最新计划 `latest_commentary`、最近三步 `recent_steps` 以及独立写工作树的文件清单 `live_touched_files`。
   - 若发现分支理解有偏差、遗漏调用方或触碰其他分支负责的文件，就核对该分支的 `run_id`、当前轮次及控制序号。若 `can_steer_live=true`，立即用 `steer_codex_task` 发给对应分支具体的源码位置、约束和验证用例。先完成的分支若发现其他分支需要的证据，也按此方式及时转交。
2. 进度卡仅展示状态，MCP 不会自动唤醒主 Agent。没有独立工作可推进时，用 `wait_codex_task(run_ids=[id1, id2], wait_mode="any", reply_tokens=..., timeout=120)` 等待首个结果，单次最多 120 秒。收尾前必须调用 `wait_codex_task` 收取结果，最终答复前必须逐项等到终态并验收。
   - 收到 `wake_reason="needs_guidance"` 时，按 `guidance_run_ids` 找到 `runs` 中的对应项，先结合 `recent_errors`、`recent_steps` 和源码定位根因。需要纠偏且支持插话时，立即用 `steer_codex_task` 补充线索。每个分支有自己的 `guidance_seq`，处理后按 `run_id` 续传，例如 `after_guidance_seq={id1: 2, id2: 1}`，避免同一异常立即再次唤醒。
   - 若 `wait_timed_out=true`，先检查各分支的进展。遇到 `health="stalled"` 或 `"loop_warning"` 时，结合 `health_reason` / `recent_errors` 决定继续核查还是调用 `stop_codex_task(run_id=..., reply_token=...)`。确认进展正常且没有独立工作后再续等。禁止重复派发同一任务，更换执行者前必须先停止原任务。
   - 若 `wake_reason="control_changed"`，先核对 `control_events` 中的用户插话。若 `wake_reason="question_pending"`，可用 `steer_codex_task(run_id, expected_turn_id, request_id, expected_control_seq, answer={question_id, answer_text}, reply_token=...)` 回答业务问题，绝不代人审批权限。
   - 即使 `wait_timed_out=false`，也要继续跟踪 `still_running_ids`。续等只传这些 ID 及对应的 `reply_tokens`，按任务保留已处理的 `after_control_seq` 和 `after_guidance_seq`。勿回塞已完成的 `run_id`，否则 `wait_mode="any"` 会立即返回。
3. 对已完成的 `codex/<name>` 分支立即做增量审查（优先结合反向交接的 `artifact_ref` 与真实观测变更，再核对 `git diff HEAD...codex/<name>`）：
   - `partial` 表示未完成，不直接合入。若 `blocked` / `partial` 回传编号裁决单，或 `error` / `cancelled` 返回 `can_resume_next_turn=true`（`next_action="reply"`），主 Agent 先核对已有改动，一次裁决全部编号，用 `reply_codex_task(run_id, prompt, request_id, reply_token=..., images?)` 在原线程续接，不销毁重起。同一问题没有新证据或无进展则主 Agent 接管，禁止盲目 R3；
   - 若有新需求或可利用空出槽位，在契约明确的前提下派发下一批待办任务，保持流水线满载。

### 4. 合并集成、关闭归档与清理
1. 按依赖顺序合并或 cherry-pick 各个通过审查的 `codex/<name>` 分支到主工作区。
2. **主 Agent 亲自在合并后的工作区运行全量测试/构建**，确认跨分支无语义冲突或回归。
3. 使用返回结果中的 `worktree.cleanup_command` 清理临时 worktree 目录与临时分支，并对已完结子任务调用 `close_codex_task(run_id=...)` 退出活跃列表（批量清理时附带 `conversation_id`，避免影响其他会话；日志默认保留 24 小时，可在「历史对话」按 Antigravity 会话追溯），最后统一向用户汇报集成结论。

`read-only` 与 `write` 模式默认均使用插件数据目录下的私有 `CODEX_HOME` 走隔离 Broker 并自动持久化（支持盘中实时插话、实时 Token/上下文占用与原线程续聊），不复制或链接个人 `auth.json`；认证不支持时回退临时通道。

## 线程凭据

宿主无法确认会话归属时，请使用首次 `start_codex_task` 返回的线程凭据。Treat it as a secret: do not put it in prompts, files, or user-facing replies.

- 在 `reply_codex_task`、`start_codex_task(session_id=...)`、`start_codex_task(fork_from_run_id=..., reply_token=...)`、`steer_codex_task` 和 `stop_codex_task` 中传入原线程的 `reply_token`。分叉成功后请使用新线程返回的凭据。
- `wait_codex_task` 和 `get_codex_task_status` 单条查询可传 `reply_token`，批量查询用 `reply_tokens` 按 `run_id` 分别提供凭据。缺少授权时只能看到受限状态，无法验收任务正文。
