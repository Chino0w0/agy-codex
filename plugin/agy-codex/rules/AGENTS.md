# Agy Codex 路由桩

1. `enabled=true`、`intercept_native_subagents=true` 且就绪时，通用子任务默认走 `agy-codex` MCP，禁裸跑 `codex exec`；专有子代理（`browser`、`image-generator`、`flutter_a11y_agent` 等）、未知类型、用户要求原生，或 `enabled=false` / 未就绪 /（`intercept_native_subagents=false` 且用户未指定 Codex）时直接走原生 `invoke_subagent`，不得绕过开关。
2. 当前上下文未加载对应 Skill 时，调用任何 `agy-codex` 工具前必须先读 `SKILL.md`（单任务 `codex-dispatch`、并行 `codex-parallel-worktree`、审查/会诊 `codex-second-opinion`）。
3. `reply_token` 为密钥，仅作参数传同线程 `reply_codex_task` / `start_codex_task(session_id=...)`，绝不写入 prompt、文件或用户回复。
