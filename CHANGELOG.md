# Changelog

All notable changes to **Agy Codex (`agy-codex`)** are documented in this file.

## v1.6.3

- Fixed interactive Sidecar workbench `HTTP 403` errors when Antigravity hosts the Sidecar pane through its agent-host proxy (`plugin://` custom protocol, opaque custom-scheme `Origin: null`, local host loopback proxy port, or remote same-origin gateway), while still rejecting unauthenticated calls (`401`), cross-site/same-site browser fetches (`Sec-Fetch-Site`), untrusted web origins, dangerous schemes (`file://`, `data:`, `javascript:`), malformed origins, and disallowed tools (`403`) with non-secret diagnostic reason codes.

## v1.6.2

- Fixed interactive Sidecar workbench `HTTP 403` errors when Antigravity loads the Sidecar webview via `http://localhost:<port>` (plus optional host-configured `ANTIGRAVITY_SIDECAR_ALLOWED_ORIGINS`), normalized port/scheme checks cleanly, and rejected malformed or untrusted cross-site origins.
- Prevented Windows restricted-sandbox `msedge.exe` desktop crash dialogs (`0x80000003`) by prohibiting headless Chromium launches in `SUBAGENT_ROLE_PREFIX` / `NESTED_SUBAGENT_PREFIX` (and dispatch rules), migrating pre-`v1.6.2` stock `worker.config.toml` headers cleanly without duplication, and skipping the headless browser smoke test on Windows by default (opt-in via `AGY_CODEX_RUN_BROWSER_TESTS=1` on a trusted host).
- Forwarded exact worktree/repository `safe.directory` entries (`path`, `base_repo`, `git_common_dir`) via both worker process env and Codex `shell_environment_policy.set` while honoring valid `GIT_CONFIG_COUNT` bounds, `safe.directory=""` resets, and `shell_environment_policy.inherit` precedence so `git status` inside Windows worktrees works reliably without overwriting user Git settings.
- Updated `list_codex_models` `Quick call:` to list active presets (including `adversarial-review`) and `show_codex_progress`, bounded handoff `risks` formatting against deep recursion while formatting structured objects/lists cleanly, stopped labeling expected `blocked` / `partial` states as `health: error`, and aligned resumable vs non-resumable next-step guidance.
- Hardened Windows cross-process cancel verification (`terminate_verified_process` now confirms the verified process handle exits) and synced `1.6.2` across `app.html`, `progress.html`, servers, and docs.
- Upgrade note: Because the built-in Windows sandbox developer instruction changed, `reply` / `retry` on sessions frozen before `v1.6.2` may return `policy_changed`; use Edit and Create or start a new task to continue.

## v1.6.1

- Fixed three real-world runtime bugs: `reply_codex_task` now uses per-thread `reply_token` verification when Antigravity runs MCP in single-process mode without `ANTIGRAVITY_CONVERSATION_ID`; image attachments use `--image=<path>` so `codex exec` / `exec resume` no longer misread stdin `-` as a second image; non-OpenAI gateways (such as DeepSeek) now tolerate Markdown code fences, status aliases, and plain-text outputs on `exit_code=0` without misclassifying successful runs as errors.
- The default install enables the **Open Agy Codex** chat capsule. Clicking it opens the full four-tab workbench in the right Sidecar pane rather than a read-only view. The MCP workbench is still available; use `--ui-layout mcp-only` for MCP-only installs.
- Direct chat on a ChatGPT OAuth-only setup now starts a temporary session when private persistence is unavailable, with an inline explanation. Choose shared personal storage if you need to resume those chats.
- A workbench banner detects stale or mismatched MCP server versions and commits and tells you to refresh the server or restart Antigravity.
- Model and provider pickers now show the discovered choices even when a value is already selected, while retaining custom entries. When a model catalog is loaded, cached models are an explicit opt-in.
- Moved command preview next to environment diagnostics and added loading and copy feedback. Configuration edits show a persistent save/discard bar, and the update card formats release notes and links directly to the GitHub release.

## v1.6.0

- Active Monitor and History show one entry per Codex thread and let you inspect each turn separately. From the workbench, reply to a resumable head, retry a frozen contract in a fresh Codex session, or edit the full contract before creating an independent thread. Write retries use a new Git Worktree; non-Git write tasks must use Edit and Create. Extra writable directories are never reused by a clone unless explicitly selected.
- Agent-dispatched write tasks persist by default in the plugin-private `CODEX_HOME` and can use `reply_codex_task`. Agent-dispatched read-only tasks are ephemeral by default. The private home does not copy or link personal `auth.json` or write to personal Codex Desktop history. Unavailable private persistence falls back to temporary execution unless `persist=true` was explicitly requested; sharing the personal home is opt-in.
- Local PNG/JPEG attachments are supported for dispatch, direct chat and replies. The workbench adds the forced read-only `adversarial-review` preset and controls to disable or re-enable built-in presets.
- `show_codex_progress` adds a lightweight live MCP App card. The default installer layout remains `mcp-default`; `--ui-layout sidecar-capsule` optionally adds a native read-only sidecar for supported hosts. Python 3.11+ is the baseline.

## v1.5.0

- **User-Direct Multi-Turn Codex Sessions (U2A Mode)**: Added app-only `start_user_task` MCP tool and an inline **「+ 新建对话」** composer drawer in Active Monitor (narrow 360px side pane and >=720px wide view) so users can chat directly with Codex without consuming Antigravity main chat context. Direct sessions default to `persist=true` and `raw=true` (natural Markdown replies), remain usable even while automatic Antigravity delegation is paused (`enabled=false`), support continuous multi-turn follow-ups (`send_followup` preserving `origin="user"` and `raw=true`), and offer one-click **「发给主 Agent 复核」** handoff back to Antigravity.
- **Multi-Conversation Active Monitor Isolation**: Scoped `open_codex_panel`, `list_runs`, `close_run`, `close_codex_task`, and `start_user_task` by `parent_session_id` / `conversation_id` (auto-inferred from focused `run_id` when opening the right `aux_pane`). Parallel Antigravity conversations now stay cleanly isolated by default with a one-click **「本对话 / 全部对话」** scope toggle (`+N` indicator for other parallel sessions) and scoped batch archiving that never affects sibling conversations.
- **Pure-Stdlib Online Update & Sync (`codex_updater.py`)**: Added app-only `check_for_updates`, `start_plugin_update`, and `get_update_status` tools plus a **「插件版本与在线更新同步」** card in **Models & Config** and dismissible topbar update alerts. Features 12-hour check caching, dismiss persistence, GitHub Releases with automatic `main` branch fallback, strict HTTPS GitHub host allowlist across redirects, 32 MB download cap, Zip-Slip/symlink/Windows device-name guards, dev git checkout protection, `commitSha` receipts in `install.py`, and atomic in-place installation via the extracted `install.py --skip-doctor`.
- **Responsive Refresh Feedback & Windows Kernel Ledger Lock**: Upgraded `#panel-refresh-btn` with spin loading feedback, forced active-run event reload (`since_seq=0`) + view refresh, and descriptive toast summaries. Replaced the `O_EXCL` + `fstat == stat` lock in `codex_telemetry.py` (which leaked `.stats-ledger.lock` on Windows NTFS) with cross-process OS kernel file locking (`msvcrt.locking` / `fcntl.flock`).

## v1.4.0

- **Unlimited Default Worker Timeout + Live Health Watchdog**: Changed default `start_codex_task.timeout` to `0` (unlimited wall-clock runtime; configurable via `mapping.worker_timeout_sec` and optional `mapping.idle_timeout_sec` in **Models & Config**), replacing stressful countdown kills with live `health` (`healthy` / `stalled` / `loop_warning` / `error`), `health_reason`, `in_flight_command`, and case-insensitive stderr `recent_errors` root-cause extraction.
- **Narrow Side-Pane UX Redesign & Single Global Switch**: Removed duplicate inline Codex linkage switches across Monitor, History, Stats, and wide strips (keeping one persistent switch in the topbar plus the Models & Config setting row). Replaced cramped narrow-pane subagent tabs with a dedicated 100%-width capsule popover switcher (`#narrow-agent-picker-btn`), `< >` quick steppers, background alert indicator dots, and calm elapsed-time + health/error alert banners.
- **Full Codebase Audit Hardening (P0/P1/P2)**:
  - **Server & Runner**: Strict single-segment `run_id` boundary validation across all state/event/prompt operations; atomic start/cancel handoff; async stdin writer thread; unified `finally` state finalization and `RunManager.shutdown()` cleanup; single-snapshot `wait_runs()` eliminating contradictory `done + wait_timed_out=true`; Windows npm launcher native-entry resolution; `partial` parity across CLI `run_codex()` and `get_history(filter="issue")`.
  - **Catalog, Hooks & Telemetry**: URL credential redaction on `base_url` / `url`; `extra_whitelist_keys` applied before protected worker policies with reserved-key rejection; `features.multi_agent_v2 = false` when nested subagents are disabled; implicit default skips `excluded_models`; `routing_hook.py` negation-safe override matching; cross-process file lock + physical-newline JSONL splitting + `session_id`/`source` retention + accurate dimension `success_rate` in `codex_telemetry.py`.
  - **Installers & Uninstaller**: Staged swap + rollback upgrades in `install.py`; absolute `sys.executable` + absolute `routing_hook.py` binding in `mcp_config.json` and `hooks.json`; symlink/junction and source-overlap guards; safe `uninstall.py` path boundary validation and non-empty `worktrees/` preservation; consistent Python 3.10+ probing across `install.ps1`/`uninstall.ps1`/`install.sh`/`uninstall.sh`.
  - **Frontend Race Fixes**: Fixed stop button target binding (`data-stop-run`), `selectRunSeq` generation guards and monotonic `latestSeq`, hidden-tab timeline resets, history `timelineRunId` isolation, `configMutationSeq` against stale poll overwrites, manual model exclusion draft visibility, malformed handoff guards, and `app.connect()` retry UI.

## v1.3.0

- **Concise Model-Facing MCP Briefs**: Added `format_models_brief`, `format_start_brief`, `format_wait_or_status_brief`, and `format_stop_or_close_brief` in `mcp_server.py` so `list_codex_models` and task lifecycle tools return compact, human/LLM-readable plain-text dispatch briefs (~1–2 KB instead of raw 16 KB catalog JSON dumps) while keeping `structuredContent` backward-compatible for tests and app panels.
- **1-Shot Hook Dispatch Cheat Sheet**: Updated `routing_hook.py` (`SessionStart` and `PreToolUse`) to surface the compliant default model, active slot cap, `start_codex_task` 600s default, and `wait_codex_task` 120s poll pattern directly so Antigravity can dispatch without redundant `list_codex_models` round-trips.
- **Safe Split Timeouts (`600s` Worker vs `120s` Clamped Wait Poll)**: Capped `wait_codex_task.timeout` to `1..120` seconds (default `120`) to eliminate Antigravity's 180s MCP transport timeout errors while keeping `start_codex_task.timeout` at `600s` for multi-directory scans and complex subtasks.
- **Accurate Timeout Command Diagnostics & Worker Efficiency**: Stopped overwriting empty timeout handoffs with opening preamble text; timeouts now preserve `completed_commands` count and `codex.log` guidance in `error` and `work_digest`. Updated `SUBAGENT_ROLE_PREFIX` / `NESTED_SUBAGENT_PREFIX` and `profiles/worker.config.toml` so workers skip unrelated global skills and write concise handoff JSON before timeout.
- **Atomic `stats-ledger.jsonl` Upsert**: Updated `codex_telemetry.append_ledger_record()` to upsert by `run_id` atomically under `_LEDGER_LOCK` so closing/archiving a finished run never leaves duplicate lines on disk.

## v1.2.0

- **Out-of-the-Box Default Codex Routing**: Bundled cross-platform `plugin/agy-codex/hooks.json` (`SessionStart` + `PreToolUse`) and `server/routing_hook.py` so general subagent delegations default to `agy-codex` MCP right after installation.
- **Smart Fail-Open & Passthrough**: Zero-subprocess `<5ms` readiness check automatically falls back to native Antigravity subagents when Codex CLI or credentials are missing; Antigravity-exclusive capabilities (`browser`, `image-generator`, `flutter_a11y_agent`, `bundle-scrubber`, `session-analyst`) and explicit user native overrides always pass through.
- **4-Tier Compliant Default Model Resolution**: Resolves default subagent model via `chat-explicit -> preset.model -> defaults.model -> compliant ~/.codex/config.toml model` while enforcing `excluded_models` and `exclude_orchestrator_models`.
- **Per-Setting Controls & Tests**: Added `intercept_native_subagents` toggle and `native_passthrough_subagents` allowlist in **Models & Config Center**, cross-platform `install.py` command adaptation for `hooks.json`, and dedicated unit tests in `tests/test_routing_hook.py` and `tests/test_installer.py`.

## v1.1.2

- **4-Tab Workbench & High-Contrast Linkage Switch**: Upgraded the MCP App UI to four focused tabs (**Active Monitor**, **History**, **Usage Stats**, **Models & Config**) with prominent Codex linkage toggle buttons in the topbar and all views.
- **History & Telemetry Separation**: Grouped History strictly by parent Antigravity sessions with 4-row card hierarchy, configurable `1` to `168` hour TTL (24h default), and permanent `stats-ledger.jsonl` analytics (zero cost estimation).
- **Concurrency & Windows Pipe Fixes**: Upgraded `mcp_server.py` to concurrent `ThreadPoolExecutor` (`serve_stdio`), detached child `stdin=subprocess.DEVNULL` in all `subprocess.run()` sites to fix Windows pipe deadlocks, injected subprocess-only `safe.directory=*` for worktrees, and added `close_codex_task` + 6-part dispatch contract (`context_files`, `acceptance_criteria`, `non_goals`) + accurate `partial` status handling.

## v1.0.0

- Initial fork from `Silhouette-my/codex-in-anti` into the standalone Antigravity 2.0 `agy-codex` plugin with 4-source model discovery, whitelist-isolated `codex exec` runner, rolling parallel worktree orchestration, cross-platform installers, and prebuilt single-file MCP App frontend.
