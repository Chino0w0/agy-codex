# Agy Codex 路由桩

1. `enabled=true`、`intercept_native_subagents=true` 且就绪时，主 Agent 抓规划验收；除极小改动、专有代理（`browser`/`image-generator` 等）或未知类型外，编码、重构、排障、审查、调研与并行优先主动派给 `agy-codex` MCP，不要主 Agent 全程包办，禁裸跑 `codex exec`。用户指定原生，或 `enabled=false`/未就绪/（`intercept_native_subagents=false` 且用户未指定 Codex）时走 `invoke_subagent`。
2. 调用前读 Skill：`codex-dispatch`/`codex-parallel-worktree`/`codex-second-opinion`。
3. MCP 不会自动唤醒，收尾前须 `wait_codex_task`。`sidecar_ready=true` 时仅在最终答复末尾附一次 `[Open Agy Codex](sidecar://agy-codex/workbench/)`。
4. `reply_token` 仅传同线程参数，绝不写入 prompt、文件或用户回复。
