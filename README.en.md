<div align="center">

<img src="plugin/agy-codex/assets/logo.svg" width="84" height="84" alt="Agy Codex Logo" />

# Agy Codex

**Bidirectional Real-Time Collaboration Between Antigravity (Neon) and Local Codex CLI (v1.8.4)**

[简体中文](README.md) | [English](README.en.md) | [Changelog](CHANGELOG.md) | [Architecture Guide](docs/ARCHITECTURE.md) | [Agent Install Guide](docs/INSTALL_AGENT.md)

[![Platform](https://img.shields.io/badge/Antigravity-2.0%20Plugin-0F766E?style=flat-square)](https://antigravity.google)
[![Release](https://img.shields.io/badge/Release-v1.8.4-0D9488?style=flat-square)](https://github.com/Chino0w0/agy-codex/releases/tag/v1.8.4)
[![Python](https://img.shields.io/badge/Python-3.11%2B-0891B2?style=flat-square)](https://www.python.org/)
[![License](https://img.shields.io/badge/License-MIT-334155?style=flat-square)](LICENSE)

</div>

---

## Why Agy Codex?

In real-world engineering workflows, **Antigravity (Neon)** and **GPT / custom models inside Codex CLI** have highly complementary strengths:

- **Antigravity (Neon)** excels at digesting ambiguous requirements, holding whole-project context, planning architecture, coordinating parallel work, and communicating naturally with you.
- **Codex / GPT workers** excel at disciplined implementation, large refactors, root-cause debugging, and adversarial code review — yet when invoked directly with vague prompts, they can become **overly defensive** (stalling on confirmations) or drift off scope.

**Agy Codex** connects them into a **live, steerable, worktree-isolated, continuous-chat collaboration system**: you talk to Antigravity as usual; Antigravity locks down scope, anchor files, and acceptance checks, delegates clean subtasks to your local Codex CLI models, lets both you and the parent agent observe and steer execution live in the right-side workbench, and verifies the final diffs before reporting back.

```mermaid
flowchart LR
    U["You (goals + live steer / follow-up in workbench)"] --> A["Antigravity / Neon\nUnderstand context, plan, verify diffs"]
    A -- "Clear bounded contract\n(context / anchor files / acceptance checks)" --> B["RuntimeBroker (OS-ACL IPC)\n+ codex app-server --stdio"]
    B -- "Live steps / Token telemetry / Pending questions" --> W["Right-Side Sidecar Workbench\nContinuous chat / Jump rail / Diff stats / Decisions"]
    W -- "Mid-flight steer / Free-text follow-up / Stop" --> B
    B -- "Structured handoff + Observed Git Diff\n(changes / verification / decision list)" --> A
    A -- "Native-only tasks (browser / image)" --> N["Antigravity Native Subagents"]
```

---

## Collaboration Highlights: What Makes Antigravity x Codex Click

| Dimension | Standalone CLI / Single Agent | Agy Codex Bidirectional Collaboration |
| :--- | :--- | :--- |
| **Routing & Fallback** | Manual copy-pasting of prompts and file lists | Auto-routes coding, refactoring, debugging, review, and research to Codex right after install; browser/image tasks stay native; 1-click toggle back to 100% native anytime |
| **Live Visibility** | Opaque waiting until completion | Streams reasoning phases, shell + MCP (`fastctx`) commands, context occupancy %, and cached token telemetry live over `codex app-server --stdio` |
| **Mid-Flight Steering** | Cancel and restart from scratch when direction drifts | Both parent agent and human user can send **live mid-flight steers** without killing the active turn |
| **Blocker Resolution** | Endless back-and-forth guessing | Single-pass precheck reads anchor files first, stops writing on real conflicts, and batches one numbered decision list or pending question for instant same-thread continuation |
| **Parallel Execution** | Concurrent tasks collide in the same checkout | Independent write workers run in isolated **Git Worktree branches** and merge cleanly on rolling review |
| **Personal Isolation** | Pollutes personal Codex Desktop history | Plugin-private `CODEX_HOME` with 24h auto-TTL (plus Pin to keep forever) leaves personal Codex Desktop completely clean |

---

## v1.8.4 Release Highlights (Includes v1.8.3 Hardening)

- **Active Parent Orchestration & Live Progress Pulse (v1.8.4)**: Dispatch and wait-timeout briefs prompt the parent to trace callers, verify contracts, and prepare tests instead of immediately blocking for 120s. Authorized `get_codex_task_status` and `wait_codex_task` calls project bounded, redacted single-line `latest_commentary`, last 3 `recent_steps`, `recent_errors`, and lock-free 5s-throttled `live_touched_files` (up to 10 relative paths for isolated write worktrees), with strict zero exposure to unauthorized/cross-session callers.
- **Early Intervention (`needs_guidance`) & Cursor Anti-Hot-Loop (v1.8.4)**: `wait_codex_task` wakes early with `wake_reason="needs_guidance"` and monotonic `guidance_seq` upon `loop_warning`, 180s `stalled`, or 3 consecutive nonzero shell command exits. Pass `after_guidance_seq` per run when resuming waits to eliminate repeat-wake hot loops while keeping `question_pending` and `control_changed` top priority.
- **Unstarted Host MCP Recovery Copy (v1.8.4)**: Unified recovery messaging across the Sidecar banner, `routing_hook.py` fail-open path, and bilingual diagnostics docs for `MCP_SERVER_STATUS_DISABLED_BY_ADMIN` and all seven known host MCP failure statuses.
- **Per-Model Concurrency Caps, IME/UI Protection & Engine Hardening (v1.8.3)**: Optional per-model concurrency caps under Models & Config (e.g., global 5 with cap 1 on expensive models, returning `model_capacity_exhausted` while preserving threads and drafts); IME composition, draft, and popover preservation across background polls; two-step stop confirmation with `delivery_unknown` force-stop guidance; session-scoped `Stop` guard; idle Broker hot handoff, cancel attribution, private OAuth re-login, and catalog/junction isolation.

## Feature Overview

### 1. Purpose-Built A2A Routing & Structured Task Handoff
- **Out-of-the-box lifecycle hooks**: `SessionStart`, `PreToolUse`, and `PreInvocation` automatically delegate general engineering subtasks to Codex while failing open to native Antigravity subagents when Codex CLI is unconfigured or for native-only tools (`browser`, `image-generator`).
- **Workbench shortcut**: When the Sidecar is ready, the parent includes `[Open Agy Codex]` once at the end of its final reply. You can also open the workbench from Plugins while tasks are running.
- **Single-pass precheck & multi-gateway tolerance**: Workers read anchor files before editing, halt on ambiguous business conflicts with a structured decision card, and gracefully normalize outputs from non-OpenAI gateways (such as DeepSeek) — displaying calm amber `未附 JSON` status with the full reply rather than noisy red crash banners when a turn exits cleanly without a JSON block.

### 2. Live Mid-Flight Steer & Self-Healing Runtime Broker
- **After dispatch**: The parent shows the progress card once, then checks callers, verifies contracts or prepares regression tests. For authorized runs, `get_codex_task_status` reports the latest plan, the last three steps and recent errors. Isolated write tasks also list up to ten changed paths. If a caller still depends on a field that Codex plans to remove, the parent can point out that caller and the compatibility requirement with `steer_codex_task`.
- **Early intervention**: An active `wait_codex_task` returns `needs_guidance` when a run starts looping, shows no activity for 180 seconds, or records three consecutive nonzero command exits. Inspect the errors and steps, steer if needed, then map each unfinished run ID to its last handled `guidance_seq` in `after_guidance_seq` when resuming the wait. The card only displays progress. MCP does not wake the parent outside a tool call, so the parent must wait for each run to finish and verify its result before delivery.
- **Decoupled live transport and persistence**: Managed `RuntimeBroker` over OS-ACL local IPC (Windows owner-only DACL Named Pipe / POSIX `0o600` Unix socket) powers live steering, token telemetry, and full step streams even for ephemeral (`persist=false`) read-only runs.
- **Idempotent steering & pending-question bridge**: Enforces `expected_turn_id`, `expected_control_seq`, and `request_id` idempotency, preserves drafts with a 1-click "send as next turn" option on late rejections, and bridges `requestUserInput` questions directly into chat briefs and the workbench.
- **Reconnection and stop confirmation**: The workbench checks Broker ownership, task records and upstream responses before reporting a task as stopped. Refresh the task if the stop is unconfirmed. Forcing the Broker to stop affects all conversations and may leave child processes running.
- **Workbench reload**: After upgrading, use the banner to reload the Sidecar. The workbench verifies that a new instance is ready. Refresh MCP separately.

### 3. Continuous Thread Chat Workbench (New in v1.8.1)
- **Continuous multi-turn conversation stream**: Renders all turns (Turn 1 -> Turn N) chronologically inside the Activity tab (replacing the fragmented `Turn 1 | Turn 2` tab strip); older completed turns collapse into compact summaries with lazy per-run event caching while Prompt, Diff, and Control tabs retain turn switching.
- **Left floating Prompt Jump Rail**: Threads with 2+ prompts/steers reveal a sleek left-edge navigation rail color-coded by actor (blue = parent agent, green = user follow-up, short tick = mid-flight steer), featuring Scroll Spy active tracking, a seamless hovercard bridge into a frosted preview card with a 200ms close grace period, and smooth jump-to-bubble highlight.
- **Unified bottom composer & natural human follow-ups**: Seamlessly transitions from running live steer (with red Stop button) to post-turn follow-up with an inline transition notice if a turn ends mid-typing; user follow-ups render as green user bubbles, accept free-text replies (`lenient_handoff`), deduplicate matching trailing commentary, hide empty step bars, and omit stiff handoff headings.
- **Zero-flicker patching & <50ms session switching**: Option C slot-based DOM updates keep scroll position and input focus rock solid; Sidecar syncs native Antigravity conversation titles in the background (`<Project> / <Title>` or `Conversation / <Title>`), follows the active conversation by default, and never steals focus when you manually inspect another session, focus an input, or hold a draft.

### 4. Parallel Git Worktrees, Full Diff Stats & Adversarial Review
- **Isolated parallel branches**: Run 2+ concurrent write workers in separate Git worktrees, retry with frozen settings in fresh branches, or fork read-only branches from any turn.
- **Complete Diff visibility**: Combines tracked diffs, safe untracked new text files (<=64 KiB, secret-redacted), and live in-flight `turn/diff/updated` previews with `+added / -deleted` line counts and clear read-only empty states.
- **Cross-model adversarial review**: Built-in `codex-second-opinion` skill and native Git `review_target` verification surface concrete `path:line` findings before merge.

### 5. Privacy & Zero Personal Codex Pollution
- **Private storage & 24h TTL**: Persistent subagent threads default to a plugin-private `CODEX_HOME` with automatic 24h cleanup (keeping aggregate stats in `stats-ledger.jsonl`) and explicit Pin / Destroy controls.
- **Isolated private OAuth & strict redaction**: Optional 1-click private OAuth never reads or copies personal `~/.codex/auth.json`; credentials and `reply_token` values are scrubbed across logs, briefs, diffs, and snapshots; Windows child spawns always run silently (`CREATE_NO_WINDOW`).

---

## Architecture & Module Map

Agy Codex runs on a zero-dependency Python 3.11+ standard-library backend and a single-file esbuild workbench UI organized into single-responsibility modules (see [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the full "where to edit X" developer guide):

| Layer | Directory / Modules | Responsibility |
| :--- | :--- | :--- |
| **Host Routing & Scope** | `server/routing_hook.py`, `codex_scope.py` | Handles `SessionStart`, `PreToolUse`, `PreInvocation`, and `Stop` routing, `sidecar_ready` hints, and loopback `ConversationService` title sync |
| **MCP Orchestration & Pulse** | `server/mcp_server.py`, `mcp_schemas.py`, `run_state.py`, `run_execution.py`, `run_lifecycle.py`, `run_capacity.py`, `run_errors.py`, `cancel_reason.py`, `codex_pulse.py`, `codex_live_progress.py`, `codex_briefs.py`, `codex_version.py` | Exposes strictly 10 model-visible tools plus app-only workbench tools, managing concurrency admission, live pulses & `needs_guidance` cursors, Broker/CLI execution, offline self-heal, cancel attribution, and read-only diff previews |
| **Runtime Broker** | `server/runtime_broker.py`, `broker_storage.py`, `broker_ipc.py`, `codex_app_server_client.py`, `codex_broker_telemetry.py` | OS-ACL local IPC daemon managing `codex app-server --stdio` pools, live steering, pending questions, terminal writeback, ephemeral threads, and normalized telemetry |
| **CLI, Process, Git & Doctor** | `server/codex_run.py`, `codex_process.py`, `codex_git.py`, `codex_doctor.py` | Command construction, verified process-tree management (Windows silent spawns), Git worktree isolation, image validation, and `doctor` diagnostics |
| **Catalog, Config & Storage** | `server/codex_catalog.py`, `codex_catalog_sync.py`, `codex_storage.py`, `codex_workbench_config.py`, `codex_oauth.py` | Model discovery, isolated allowlist presets, receipt-backed private `CODEX_HOME` locks, and isolated private OAuth login |
| **Handoff, Recovery & Stats** | `server/codex_handoff.py`, `codex_recovery.py`, `codex_telemetry.py`, `codex_local_sessions.py`, `codex_retention.py`, `codex_probe.py`, `codex_updater.py` | Strict handoff decoding and redaction, persistence policy, SQLite/rollout scanning, ledger metrics, 24h TTL cleanup, probes, and GitHub self-updater |
| **Sidecar HTTP & UI** | `server/sidecar_server.py` + `ui-src/` (`styles.css`, `transport.ts`, `popover.ts`, `controllers/`, `views/`, including `views/model_manager.ts` and `controllers/model_manager.ts`) | Authenticated loopback Sidecar HTTP server with one-click hot reload and continuous-chat 4-tab UI bundled inline into `assets/app.html` |

Per-directory developer & AI guides: [docs/README.md](docs/README.md) | [plugin/agy-codex/README.md](plugin/agy-codex/README.md) | [server/README.md](plugin/agy-codex/server/README.md) | [ui-src/README.md](plugin/agy-codex/ui-src/README.md) | [tests/README.md](tests/README.md) | [profiles/README.md](profiles/README.md)

---

## Prerequisites

- **Antigravity 2.0**
- **OpenAI Codex CLI** installed and signed in (or configured with your custom provider)
- **Python 3.11+** (pure standard library — **no Node.js required** for end users)

---

## Quick Install

### Option 1: Ask Your Agent to Install It (Recommended)

Paste this prompt into Antigravity or another coding agent:

> Please install Agy Codex from https://github.com/Chino0w0/agy-codex . Read README.en.md and docs/INSTALL_AGENT.md first, run the cross-platform installer and `doctor` health check, keep my existing plugins, Codex config, and chat history untouched, and do not force-close the client. Report the doctor results and how to activate it when done.

### Option 2: CLI Install

**Windows (PowerShell)**

```powershell
git clone https://github.com/Chino0w0/agy-codex.git
cd agy-codex
powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1
```

**macOS / Linux**

```bash
git clone https://github.com/Chino0w0/agy-codex.git
cd agy-codex
sh ./install.sh
```

Restart Antigravity once after initial installation. From then on, just talk to Antigravity normally and click the **Open Agy Codex** capsule in chat to open the live workbench.
On Antigravity v2.39 and later, the plugin global entry is under the collapsible **Plugins** group in the left sidebar, and is also available from **Overview -> Plugins** or the chat capsule. On v2.42 and later, a newly installed plugin with local hooks may show a **Needs review** badge; open the plugin details and confirm enablement.

<details>
<summary><strong>Upgrade, One-Click Hot Reload, Diagnostics, MCP-Only Layout & Safe Uninstall</strong></summary>

### Upgrade & One-Click Hot Reload
When upgrading from v1.8.2, wait for all Codex tasks to finish, stop the old resident `runtime_broker.py` once, then refresh MCP or restart Antigravity. Future upgrades can hand off automatically when the Broker is idle.

- **In-workbench update**: Open **Models & Config** in the workbench and click **Check for Updates / Sync**, then click the top banner's **Reload Workbench** button to hot-swap the Sidecar (refreshing MCP servers alone does not restart the Sidecar pane).
- **CLI upgrade**: Run `git pull --ff-only`, then re-run `install.ps1` or `install.sh` (your settings and history are preserved).

### MCP-Only Layout (without the Sidecar capsule)
```bash
python install.py --ui-layout mcp-only
```

### Environment Health Check

If the workbench shows `MCP_SERVER_STATUS_DISABLED_BY_ADMIN` and you did not disable MCP, the server likely failed to load at startup; restart Antigravity to reload it.

```bash
python ~/.gemini/config/plugins/agy-codex/server/codex_run.py doctor
```

### Safe Uninstall
```powershell
# Windows (pass --keep-data to keep settings and stats)
powershell -NoProfile -ExecutionPolicy Bypass -File .\uninstall.ps1
```
```bash
# macOS / Linux
sh ./uninstall.sh
```
Uninstalling removes only files tracked in the plugin manifest and never touches `~/.codex/config.toml`, personal Codex sessions, or other plugins.

</details>

---

## FAQ

- **How do I handle `model_capacity_exhausted`?**
  Check the current count and cap in `list_codex_models`. Starting, running and interrupting tasks occupy slots. Requests are not queued. Wait for one of the listed runs to finish or select another model. You can resume the original thread once a slot is free.
- **Will installing Agy Codex before setting up Codex CLI break Antigravity?**
  No. The plugin checks local Codex CLI and credential readiness automatically and falls back cleanly to native subagents whenever Codex is unavailable.
- **Can I use it with a standard ChatGPT login and no custom model catalog?**
  Yes. When no custom catalog is configured, it inherits your Codex account's default model directly. When a custom catalog is loaded, stale cached models are hidden by default (and can be opted back in from settings).
- **Will subagent runs clutter my personal Codex Desktop history?**
  No. Persistent subagent threads use a plugin-private directory by default without writing to your personal Codex Desktop history. You can still opt in to shared personal storage in the workbench if you prefer.
- **Can I follow up directly with Codex in the workbench without breaking parent-agent control?**
  Yes. Human follow-ups sent from the workbench render as green user bubbles and accept natural-language replies (`lenient_handoff`) while preserving thread ownership so the parent agent can inspect or resume at any time.

---

## Acknowledgements & License

- Forked from [Silhouette-my/codex-in-anti](https://github.com/Silhouette-my/codex-in-anti) (originally shared on [LINUX DO](https://linux.do/)), extended for Antigravity 2.0 with out-of-the-box routing, A2A prompting and handoff refinement, a self-healing live Broker, a continuous-chat Sidecar workbench, and cross-platform hardening.
- License: [MIT License](LICENSE)
