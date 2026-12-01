# Agy Codex (`agy-codex`)

[简体中文](README.md) | [English](README.en.md)

**A native Antigravity 2.0 ↔ OpenAI Codex CLI multi-model subagent workbench plugin (v1.6.3).**

> Forked from [Silhouette-my/codex-in-anti](https://github.com/Silhouette-my/codex-in-anti) under the MIT License. **Agy Codex** upgrades the whitelist-isolated MCP App architecture into a **true out-of-the-box** Antigravity plugin: default Codex subagent routing on install, 4-source model discovery, instant Codex/native switching, and a clean 4-tab native workbench.

---

## Features

Let **Antigravity** act as orchestrator, code reviewer, and final verifier while your local **Codex CLI** handles general subagent delegations out of the box:

- **True Out-of-the-Box Default Codex Routing (Switchable Anytime)**:
  - Bundled **`hooks.json` (`SessionStart` + `PreToolUse`)** works immediately after install: whenever the **Codex Linkage** switch is ON (enabled by default), general subagent delegations (coding, refactoring, debugging, review, research, parallel tasks) route to `agy-codex` MCP automatically without requiring you to mention "Codex" manually in chat;
  - A high-contrast **Codex Linkage** toggle sits in the persistent topbar, restoring native Antigravity subagents immediately when turned OFF;
  - Smart passthrough & fail-open safety: Antigravity-exclusive subagents (`browser`, `image-generator`, etc.) and explicit user overrides always pass through natively, and if Codex CLI is not installed or logged in yet, the hook checks readiness in `<5ms` and fails open to native subagents without blocking new users;
  - **Compliant Default Model Inheritance**: automatically resolves `chat-explicit -> preset.model -> workbench defaults.model -> compliant ~/.codex/config.toml default model` (filtered by Orchestrator guard and exclusion list) so new users can run tasks immediately with zero UI setup.
- **4-Source Flexible Model Mapping & Orchestrator Guard**:
  - Discovers models from custom entries, the model catalog, the local cache, and `config.toml`. When a catalog is loaded, you can opt in to including cached models;
  - Whitelist-isolated (`--ignore-user-config`) execution skips heavy desktop plugins, MCP servers, hooks, and memories while forwarding model, provider, proxy, Windows sandbox settings, exact validated-workspace `safe.directory`, and opted-in MCP namespaces;
  - Dual Orchestrator protection (`exclude_orchestrator_models`), extended reasoning efforts (`none / minimal / low / medium / high / xhigh / max / ultra` and custom catalog levels), and configurable **`catalog_mode`**, **`effort_policy`**, **`context_window_policy`**, **`native_passthrough_subagents`**, and **`excluded_models`**.
- **Concurrent Subagent Orchestration, Conversation Isolation & Health Watchdog**:
  - Model-visible MCP tools: `list_codex_models`, `start_codex_task` (with `context_files`, `acceptance_criteria`, `non_goals`, default `timeout=0` unlimited runtime backed by live stall/doom-loop health monitoring and stderr root-cause extraction), `get_codex_task_status`, `wait_codex_task` (`run_ids` + `wait_mode="any"|"all"`, safely capped at 120s per poll to avoid MCP transport timeouts), `stop_codex_task`, `close_codex_task`, and `open_codex_panel`;
  - **Multi-Conversation Isolation**: When running multiple Antigravity conversations in parallel, the right `aux_pane` automatically scopes Active Monitor and batch archiving to the current conversation (`conversation_id` / `parent_session_id`), with a one-click toggle to inspect all parallel conversations when needed;
  - Concise model-facing dispatch briefs cut MCP text payload size by ~90%, hardened `run_id` path boundaries, cross-process OS kernel-locked `stats-ledger.jsonl` upserts, and staged rollback-safe cross-platform installers;
  - Concurrent non-blocking `serve_stdio` JSON-RPC server, cross-process `pid` liveness checks, support for ephemeral execution, Windows stdio pipe deadlock fixes, and accurate `partial` handoff detection;
  - Ships a concise always-on `rules/AGENTS.md`, three progressive-disclosure skills (`codex-dispatch`, `codex-parallel-worktree`, `codex-second-opinion`), and seven customizable built-in role presets with enable/disable controls.
- **Native 4-Tab Workbench (Direct Chat + Online Updates)**:
  - The chat capsule opens the full workbench in the right-side **Sidecar** pane, without Electron CDP injection. The **MCP App** remains available;
  - **Active Monitor**: One wide tab or narrow capsule option per Codex thread, with a turn selector and separate logs for each turn. **+ New Chat** opens a direct conversation with Codex even when automatic delegation is paused, and you can send the result to Antigravity for review from the MCP App.
  - **History**: One card per Codex thread within each parent Antigravity session, with a visible/total turn badge when filtered. Inspect individual turns in read-only mode, reopen a thread, or retry or clone an unexpired turn. Log retention defaults to 24 hours and is configurable from 1 to 168 hours.
  - **Usage Stats**: Tracks Antigravity-dispatched runs via permanent compact `stats-ledger.jsonl` (tokens, cache hit rate, daily trend, model/role/provider/effort breakdowns, copyable error snippets, no cost estimation);
  - **Models & Config + Online Update Sync**: Built-in pure-stdlib **GitHub Online Update & Sync** card (GitHub Releases + `main` fallback, 12h cache, strict host/size/Zip-Slip verification, and atomic in-place sync via `install.py`, plus topbar badge dot and dismissible banner); selective `?` help tooltips, instant toggles, forwarded MCP checkboxes, preset enable/disable controls, private or shared session storage, **Dry-Run Redacted Command Preview**, and `doctor` diagnostics.
- **Zero-Bloat Packaging**: 100% Python stdlib backend + pre-bundled single-file `assets/app.html` (no Node.js required for end users), with one-step CLI or Agent-driven install and clean uninstall.

### Turn actions and tools

**Reply in Thread** continues the original Codex session from its latest resumable turn. **Retry Original Parameters** starts a fresh Codex session with the frozen contract; a write retry requires inline confirmation and creates a separate Git Worktree. Use **Edit and Create** for a non-Git write task, or whenever you need to change the contract. This opens the full prompt and settings in a new composer; extra writable directories (`add_dir`) are carried over only if you opt in.

| Tool or input | Purpose |
| :--- | :--- |
| `reply_codex_task(run_id, prompt, request_id, images?)` | Continue the head of a plugin-owned agent thread in the current Antigravity conversation. Continue user-direct threads in the workbench. |
| `show_codex_progress(run_ids, conversation_id?)` | Open a lightweight read-only MCP progress card that follows the latest turn of each requested thread. |
| `preset="adversarial-review"` | Force a read-only adversarial review focused on counterexamples, failure conditions, and hidden risks. |
| `images` | Attach up to four local PNG/JPEG files in authorized working directories to dispatches, direct chats, or replies. The execution host reads the paths and sends the images to the selected provider; URLs and uploads are not accepted. |

Delegated read-only tasks use `--ephemeral` by default. Write tasks persist in the plugin-private `CODEX_HOME` by default so they can be resumed. Private mode does not copy or link personal `auth.json` or write to personal Codex Desktop history. If private persistence is unavailable, default persistence falls back to temporary execution; an explicit `persist=true` returns an error. Direct chat selects multi-turn chat by default. On ChatGPT OAuth-only setups where private persistence is unavailable, the composer explains that it will start a temporary session instead. To store persistent sessions in your personal Codex directory, explicitly set `mapping.subagent_storage_mode` to `shared`.

---

## Prerequisites

- **Antigravity 2.0** (discovers global plugins under `~/.gemini/config/plugins/`)
- **OpenAI Codex CLI** installed and configured (official login or custom provider)
- **Python 3.11+** (for stdlib `tomllib`; end users do not need Node.js)

---

## Installation & Uninstall

### Option 1: Copy-Paste Prompt for Your Agent (Recommended)

> Please install Agy Codex from https://github.com/Chino0w0/agy-codex . Read README.en.md and docs/INSTALL_AGENT.md first, run the cross-platform installer and `doctor` health check, keep my existing plugins, Codex config, and chat history untouched, and do not force-close the client. Report the doctor results and how to activate it when done.

See [docs/INSTALL_AGENT.md](docs/INSTALL_AGENT.md).

### Option 2: Manual CLI Install

```powershell
# Windows (PowerShell)
git clone https://github.com/Chino0w0/agy-codex.git
cd agy-codex
powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1
```

```bash
# macOS / Linux
git clone https://github.com/Chino0w0/agy-codex.git
cd agy-codex
sh ./install.sh
```

The default install enables the **Open Agy Codex** chat capsule. Click it to open the full interactive workbench in the right-hand Sidecar pane on supported Antigravity hosts: Active Monitor, History, Usage Stats, and Models & Config. The MCP workbench and progress card remain available. For an MCP-only install, run `python install.py --ui-layout mcp-only` with Python 3.11 or later.

### CLI Helpers

```bash
python ~/.gemini/config/plugins/agy-codex/server/codex_run.py doctor
python ~/.gemini/config/plugins/agy-codex/server/codex_run.py models --query gpt --exclude-filtered
python ~/.gemini/config/plugins/agy-codex/server/codex_run.py preview --preset debug
```

### Upgrade & Reload

```bash
git pull --ff-only
```

- **Windows**: `powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1`
- **macOS / Linux**: `sh ./install.sh`
- Existing `~/.codex/worker.config.toml` and `workbench-config.json` settings are preserved. Refresh `agy-codex` in **MCP Servers** settings (or reopen Antigravity) after upgrading an active session.

### Uninstall

```powershell
# Windows (pass --keep-data to retain presets and telemetry cache)
powershell -NoProfile -ExecutionPolicy Bypass -File .\uninstall.ps1
```

```bash
# macOS / Linux
sh ./uninstall.sh
```

---

## Quick Start (Out-of-the-Box Usage)

1. **Zero-Config Default Routing**: With **Codex Linkage** ON by default (`enabled=true`), just ask Antigravity to split modules, implement features, fix bugs, review diffs, or investigate code. Built-in `hooks.json` routes general subagent tasks to Codex CLI automatically; click the **Open Agy Codex** capsule to open the live workbench.
2. **Switch Between Codex & Native Anytime**: Use the high-contrast **Codex Linkage** button in the persistent topbar to pause or resume Codex dispatch immediately, or type "without Codex / use native subagent" in chat for a single-turn bypass.
3. **Compliant Default Model Resolution**: Resolves in order `chat-explicit -> preset.model -> workbench defaults.model -> compliant ~/.codex/config.toml default`. When `exclude_orchestrator_models=true` leaves no compliant default, Antigravity calls `list_codex_models` and lets you pick first.
4. **Session-Grouped History & Usage Stats**: Closed task tabs are organized cleanly under their parent Antigravity conversation in **History** (default 24h TTL, configurable 1 to 168h), while **Usage Stats** reads the permanent `stats-ledger.jsonl` for call counts, success rates, and token cache hit trends (zero cost estimation).

---

## Key Settings Reference

Editable in **Models & Config Center** and persisted at `~/.gemini/antigravity/plugin_data/agy-codex/workbench-config.json`:

| Setting | Default | Purpose |
| :--- | :--- | :--- |
| `enabled` | `true` | Master **Codex Linkage** switch (turn off to revert to native Antigravity subagents anytime) |
| `intercept_native_subagents` | `true` | Automatically redirect general `invoke_subagent` calls to `agy-codex` while `enabled=true` |
| `exclude_orchestrator_models` | `true` | Dual anti-nesting guard excluding `orchestrator` models from Codex subagent selection |
| `defaults.model` | `null` | Pinned default Codex model (`null` inherits compliant `~/.codex/config.toml` default) |
| `mapping.native_passthrough_subagents` | `["browser", "image-generator"]` | Native-only subagents always allowed natively |
| `mapping.subagent_storage_mode` | `private` | Store persistent sessions in the plugin-private home, or explicitly select `shared` to use the personal Codex home. |
| `disabled_presets` | `[]` | Built-in role presets disabled in the workbench; they can be re-enabled there. |
| `mapping.retention_hours` | `24` | Hours to retain full archived run event logs (`1` to `168`) |
| `mapping.forwarded_mcp_servers` | `[]` | Opt-in allowlist of Codex MCP servers to forward into isolated worker runs |

---

## Troubleshooting (FAQ)

- **What if I install Agy Codex before installing or logging into Codex CLI?**
  The `PreToolUse` hook runs a `<5ms` local readiness check (CLI binary + `auth.json` or configured custom provider). If Codex CLI is not ready yet, it automatically fails open to native Antigravity subagents and prints a quick setup notice on session start.
- **Why do browser or image tasks still use Antigravity native subagents?**
  Capabilities unique to Antigravity such as `browser` and `image-generator` (plus accessibility/diagnostic built-ins) are allowed through automatically and configurable via `mapping.native_passthrough_subagents`.
- **How do I inspect environment health?**
  Run `python ~/.gemini/config/plugins/agy-codex/server/codex_run.py doctor` to verify `python`, `codex_bin`, `config`, `auth`, `schema`, and `git`.

---

## Project Structure

```text
agy-codex/
├── CHANGELOG.md                                # Release changelog
├── docs/
│   ├── INSTALL_AGENT.md                        # Agent auto-install guide
│   └── superpowers/specs/                      # Design docs
├── install.py / install.ps1 / install.sh       # Cross-platform installer
├── uninstall.py / uninstall.ps1 / uninstall.sh # Cross-platform uninstaller
├── profiles/
│   └── worker.config.toml                      # Lightweight Codex worker config template
├── plugin/
│   └── agy-codex/                              # Native Antigravity plugin bundle
│       ├── plugin.json                         # Plugin manifest (v1.6.3)
│       ├── mcp_config.json                     # MCP server entrypoint
│       ├── hooks.json                          # SessionStart / PreToolUse default routing hooks
│       ├── assets/
│       │   ├── app.html                        # Prebuilt single-file MCP App UI
│       │   └── logo.svg                        # Plugin icon
│       ├── rules/
│       │   └── AGENTS.md                       # Default Codex routing & 6-part contract rules
│       ├── skills/
│       │   ├── codex-dispatch/SKILL.md         # Bounded single-task dispatch skill
│       │   ├── codex-parallel-worktree/SKILL.md# Parallel worktree & rolling verification skill
│       │   └── codex-second-opinion/SKILL.md   # Cross-model review & root-cause skill
│       ├── server/
│       │   ├── mcp_server.py                   # Concurrent stdio MCP App server
│       │   ├── routing_hook.py                 # Lifecycle routing & fail-open readiness hook
│       │   ├── codex_run.py                    # Runner wrapper + doctor/models/preview CLI
│       │   ├── codex_catalog.py                # 4-source catalog, presets & whitelist engine
│       │   ├── codex_telemetry.py              # stats-ledger v2 persistence & archive pruning
│       │   ├── codex_updater.py                # Pure-stdlib GitHub online update & sync engine
│       │   └── handoff_schema.json             # Structured handoff JSON Schema
│       └── ui-src/                             # Frontend TypeScript sources
└── tests/                                      # Python unittest suite (including hooks & installer)
```

---

## Acknowledgements & License

- Upstream project: [Silhouette-my/codex-in-anti](https://github.com/Silhouette-my/codex-in-anti)
- License: [MIT License](LICENSE)
