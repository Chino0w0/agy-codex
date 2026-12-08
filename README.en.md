<div align="center">

<img src="plugin/agy-codex/assets/logo.svg" width="84" height="84" alt="Agy Codex Logo" />

# Agy Codex

**Let Antigravity (Neon) orchestrate GPT and other models in your local Codex CLI (v1.8.0)**

[简体中文](README.md) | [English](README.en.md) | [Changelog](CHANGELOG.md) | [Architecture Guide](docs/ARCHITECTURE.md) | [Agent Install Guide](docs/INSTALL_AGENT.md)

[![Platform](https://img.shields.io/badge/Antigravity-2.0%20Plugin-0F766E?style=flat-square)](https://antigravity.google)
[![Python](https://img.shields.io/badge/Python-3.11%2B-0891B2?style=flat-square)](https://www.python.org/)
[![License](https://img.shields.io/badge/License-MIT-334155?style=flat-square)](LICENSE)

</div>

---

## Why Agy Codex?

**Antigravity (Neon)** and **GPT models inside Codex CLI** complement each other naturally:

- **Antigravity (Neon)** excels at understanding messy requirements, holding full product context, planning architecture, and iterating naturally with you.
- **Codex / GPT** excels at disciplined implementation, refactoring, and strict code review — yet when used directly on open-ended requests, it can easily become **overly defensive** (hesitating or asking endless clarifying questions) or drift when instructions lack concrete context.

**Agy Codex** bridges the two: you talk to Antigravity as usual; Antigravity digests the codebase, locks down scope and acceptance criteria, and delegates clean, bounded subtasks to GPT (or any model configured in your local Codex CLI), then verifies the diff and reports back to you.

```mermaid
flowchart LR
    U["You (goals & requirements)"] --> A["Antigravity / Neon\nUnderstand context, plan, verify"]
    A -- "Clear self-contained contract\n(context / anchor files / acceptance checks)" --> C["Local Codex CLI\nGPT & custom models in isolated workers"]
    C -- "Structured handoff\n(changes / verification / decision list)" --> A
    A -- "Native-only tasks (browser / image)" --> N["Antigravity Native Subagents"]
```

---

## Highlights

### 1. Purpose-Built A2A Prompting & Structured Task Handoff
- **Less defensiveness, less guesswork**: Built-in agent-to-agent dispatch guidelines ensure the parent agent hands Codex concrete context, key anchor files, explicit boundaries, and verifiable checks instead of vague one-liners.
- **Read first, batch real blockers once**: Worker instructions enforce a single-pass precheck — read the anchor files before editing, and if business rules are genuinely ambiguous or conflict with existing code, stop writing and return one consolidated numbered decision list so the parent can decide once and resume in the same thread.
- **Clean structured handoffs**: Workers report changed files, executed verification commands and outcomes, risks, and next steps — with lenient normalization so non-OpenAI gateways (such as DeepSeek) are not falsely flagged as errors.
- **Focused worker isolation**: Automatically strips unrelated desktop plugins, global skills, and nested-agent triggers so Codex stays focused on the delegated task.

### 2. Out-of-the-Box Routing, Instant Switch
- **Works right after install**: Coding, refactoring, debugging, code review, and codebase research route to Codex automatically, while Antigravity-exclusive capabilities (browser automation, image generation, etc.) stay native.
- **One-click toggle anytime**: Flip the switch in the workbench topbar to pause Codex and fall back 100% to native subagents instantly, or override per turn in chat.
- **Fail-open safety**: If Codex CLI is not installed or signed in yet, the plugin automatically falls back to native subagents without blocking your conversation.

### 3. Parallel Isolation & Multi-Turn Collaboration
- **Parallel Git Worktrees**: Run multiple independent coding subtasks simultaneously in isolated Git worktrees without file collisions, reviewing and merging results as they finish.
- **In-thread replies, retries & screenshots**: Resume a thread with decisions, retry with frozen settings in a fresh worktree, clone and edit a contract into a new thread, and attach local PNG/JPEG images.
- **Cross-model adversarial review**: Includes a strict read-only adversarial review preset to catch counterexamples, race conditions, and hidden bugs before merging.

### 4. Interactive Right-Side Workbench & Zero Personal Codex Pollution
- **Instant chat capsule & automatic active-conversation scope**: Emits the `[Open Agy Codex]` capsule right on every dispatch turn (no waiting until completion), syncs native Antigravity titles from the Sidecar via `ConversationService/ListConversations` and `PreInvocation`, formats main sessions as `<Project> / <Title>` (or `Conversation / <Title>` when no project is attached), and automatically follows your active Antigravity conversation (switch manually in the dropdown anytime you want to inspect another session).
- **Chat-style live Activity stream & two-row composer**: Shows the parent agent's dispatch instruction bubble at the top of the Activity tab and interleaves accepted mid-flight steers and question answers directly into the live step timeline; pairs a two-row rounded bottom composer for comfortable narrow-pane typing with Option C zero-flicker slot patching and 80x faster run-list caching.
- **Parallel Fleet Rail, full Diff stats & structured decision cards**: Decouples live Broker execution from thread persistence so even ephemeral (`persist=false`) runs support live steering, token/context telemetry, and full shell + MCP (`fastctx`) step streams; renders tracked, untracked new-file, and live in-flight diffs with `+added / -deleted` counts (plus an explicit read-only empty state); turns `blocked`/`partial` decision lists into structured cards with one-click reply prefill and review/cleanup copy prompts.
- **Private storage by default**: Persistent subagent sessions live in the plugin's own private directory without copying personal credentials or cluttering your personal Codex Desktop conversation history.

---

## Architecture & Module Map

Agy Codex runs on a zero-dependency Python 3.11+ standard-library backend and a single-file esbuild workbench UI organized into single-responsibility modules (see [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the full "where to edit X" developer guide):

| Layer | Directory / Modules | Responsibility |
| :--- | :--- | :--- |
| **Host Routing & Scope** | `server/routing_hook.py`, `codex_scope.py` | Handles `SessionStart`, `PreToolUse`, and `PreInvocation` routing, `sidecar_ready` hints, and loopback `ConversationService` title sync |
| **MCP Orchestration & State** | `server/mcp_server.py`, `mcp_schemas.py`, `run_state.py`, `run_execution.py`, `run_lifecycle.py`, `codex_briefs.py` | Exposes strictly 10 model-visible tools plus app-only workbench tools, managing state, Broker/CLI execution, lifecycle mutations, and read-only diff previews |
| **Runtime Broker** | `server/runtime_broker.py`, `broker_storage.py`, `broker_ipc.py`, `codex_app_server_client.py`, `codex_broker_telemetry.py` | OS-ACL local IPC daemon managing `codex app-server --stdio` pools, live steering, pending questions, ephemeral threads, and normalized telemetry |
| **CLI, Process, Git & Doctor** | `server/codex_run.py`, `codex_process.py`, `codex_git.py`, `codex_doctor.py` | Command construction, verified process-tree management (Windows silent spawns), Git worktree isolation, image validation, and `doctor` diagnostics |
| **Catalog, Config & Storage** | `server/codex_catalog.py`, `codex_storage.py`, `codex_workbench_config.py`, `codex_oauth.py` | Model discovery, isolated allowlist presets, receipt-backed private `CODEX_HOME` locks, and isolated private OAuth login |
| **Handoff, Recovery & Stats** | `server/codex_handoff.py`, `codex_recovery.py`, `codex_telemetry.py`, `codex_local_sessions.py`, `codex_retention.py`, `codex_probe.py`, `codex_updater.py` | Strict handoff decoding and redaction, persistence policy, SQLite/rollout scanning, ledger metrics, 24h TTL cleanup, probes, and GitHub self-updater |
| **Sidecar HTTP & UI** | `server/sidecar_server.py` + `ui-src/` (`styles.css`, `transport.ts`, `popover.ts`, `controllers/`, `views/`) | Authenticated loopback Sidecar HTTP server and responsive 4-tab UI bundled inline into `assets/app.html` |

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

Restart Antigravity (or refresh MCP servers in settings) after installing. From then on, just talk to Antigravity normally and click the **Open Agy Codex** capsule in chat to open the live workbench.

<details>
<summary><strong>Upgrade, Diagnostics, MCP-Only Layout & Safe Uninstall</strong></summary>

### Upgrade
- **In-workbench update**: Open **Models & Config** in the workbench and click **Check for Updates / Sync**.
- **CLI upgrade**: Run `git pull --ff-only`, then re-run `install.ps1` or `install.sh` (your settings and history are preserved).

### MCP-Only Layout (without the Sidecar capsule)
```bash
python install.py --ui-layout mcp-only
```

### Environment Health Check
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

- **Will installing Agy Codex before setting up Codex CLI break Antigravity?**
  No. The plugin checks local Codex CLI and credential readiness automatically and falls back cleanly to native subagents whenever Codex is unavailable.
- **Can I use it with a standard ChatGPT login and no custom model catalog?**
  Yes. When no custom catalog is configured, it inherits your Codex account's default model directly. When a custom catalog is loaded, stale cached models are hidden by default (and can be opted back in from settings).
- **Will subagent runs clutter my personal Codex Desktop history?**
  No. Persistent subagent threads use a plugin-private directory by default without writing to your personal Codex Desktop history. You can still opt in to shared personal storage in the workbench if you prefer.

---

## Acknowledgements & License

- Forked from [Silhouette-my/codex-in-anti](https://github.com/Silhouette-my/codex-in-anti) (originally shared on [LINUX DO](https://linux.do/)), extended for Antigravity 2.0 with out-of-the-box routing, A2A prompting and handoff refinement, an interactive Sidecar workbench, and cross-platform hardening.
- License: [MIT License](LICENSE)
