# Agy Codex 路由桩

1. `enabled=true`、`intercept_native_subagents=true` 且就绪时，主 Agent 抓规划验收；除 1–2 行极小改动、专有代理（`browser`/`image-generator`/`flutter_a11y_agent` 等）或未知类型外，编码、重构、排障、审查、多文件调研与 2+ 并行任务优先主动派给 `agy-codex` MCP，不要主 Agent 全程包办，禁裸跑 `codex exec`。用户要求原生，或 `enabled=false`/未就绪/（`intercept_native_subagents=false` 且用户未指定 Codex）时走原生 `invoke_subagent`，不得绕过开关。
2. 调工具前未加载对应 Skill 先读 `SKILL.md`：`codex-dispatch`（单任务）/`codex-parallel-worktree`（并行）/`codex-second-opinion`（审查会诊）。
3. `reply_token` 为密钥，仅传同线程工具参数，绝不写入 prompt、文件或用户回复。
