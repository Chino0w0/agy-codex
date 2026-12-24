"""MCP protocol constants and the complete tool-schema catalog.

The list intentionally keeps app-only tools out of the model-visible surface
through the existing MCP visibility metadata.
"""

from __future__ import annotations



from typing import Any



APP_URI = "ui://agy-codex/app.html"
PROGRESS_URI = "ui://agy-codex/progress.html"
_APP_URI = APP_URI
_PROGRESS_URI = PROGRESS_URI

from codex_briefs import _SIDECAR_CAPSULE_HINT, _start_progress_note
from codex_workbench_config import MAX_MODEL_CONCURRENCY_LIMITS
from run_state import _HISTORY_FILTERS

_IMAGES_SCHEMA = {"type": "array", "items": {"type": "string"}, "maxItems": 4}
_PROGRESS_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["run_ids"],
    "properties": {"run_ids": {"type": "array", "items": {"type": "string"}, "minItems": 1},
                   "conversation_id": {"type": ["string", "null"]}},
}
_NO_AUTO_WAKE = "MCP does not wake you automatically."
_REPLY_TOKEN_SCHEMA = {
    "type": "string",
    "description": "Unscoped thread secret.",
}
_REPLY_TOKENS_SCHEMA = {
    "type": "object", "additionalProperties": {"type": "string"},
    "description": "run_id to thread secret; overrides reply_token per run.",
}
_REPLY_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["run_id", "prompt", "request_id"],
    "properties": {"run_id": {"type": "string"}, "prompt": {"type": "string"},
                   "request_id": {"type": "string"}, "images": _IMAGES_SCHEMA, "reply_token": _REPLY_TOKEN_SCHEMA,
                   "context_files": {"type": "array", "items": {"type": "string"}}},
}

_CURSOR_SCHEMA = {"type": "object", "additionalProperties": {"type": "integer", "minimum": 0}}
_STEER_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["run_id", "expected_turn_id", "request_id", "expected_control_seq"],
    "oneOf": [{"required": ["prompt"], "not": {"required": ["answer"]}}, {"required": ["answer"],
               "not": {"anyOf": [{"required": [key]} for key in ("images", "context_files")]}}],
    "properties": {
        "run_id": {"type": "string", "minLength": 1}, "expected_turn_id": {"type": "string", "minLength": 1},
        "request_id": {"type": "string", "minLength": 1, "maxLength": 128},
        "expected_control_seq": {"type": "integer", "minimum": 0},
        "prompt": {"type": "string", "minLength": 1, "maxLength": 4096},
        "images": {"type": "array", "items": {"type": "string"}},
        "context_files": {"type": "array", "items": {"type": "string"}},
        "answer": {"type": "object", "additionalProperties": False, "required": ["question_id", "answer_text"],
                   "properties": {"question_id": {"type": "string"}, "answer_text": {"type": "string"}}},
        "reply_token": {"type": "string"},
    },
}
_OAUTH_DEVICE_SCHEMA = {"type": "object", "additionalProperties": False, "properties": {"device_auth": {"type": "boolean"}}}
_WORKBENCH_LIMITS_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "model_concurrency_limits": {
            "type": "object", "maxProperties": MAX_MODEL_CONCURRENCY_LIMITS,
            "propertyNames": {"type": "string", "pattern": r"\S", "maxLength": 256},
            "additionalProperties": {"type": "integer", "minimum": 1},
            "description": "Replace per-model caps (case-insensitive slugs); {} clears. No cap above mapping.max_concurrent_runs.",
        },
    },
}
_WORKBENCH_CONFIG_OUTPUT = {
    "type": "object", "properties": {"limits": _WORKBENCH_LIMITS_SCHEMA}, "required": ["limits"],
}
_SYNC_PROVIDER_MODELS_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "provider": {"type": ["string", "null"]},
        "timeout": {"type": "number", "minimum": 1, "maximum": 10},
    },
}
_APPLY_CATALOG_SYNC_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["target"],
    "properties": {
        "target": {"type": "string", "enum": ["codex_catalog", "workbench_only"]},
        "provider": {"type": ["string", "null"]},
        "add": {
            "type": "array",
            "maxItems": 500,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["slug"],
                "properties": {
                    "slug": {"type": "string", "minLength": 1, "maxLength": 256},
                    "display_name": {"type": ["string", "null"]},
                    "context_window": {"type": ["integer", "null"], "minimum": 1024, "maximum": 10000000},
                    "default_reasoning_level": {"type": ["string", "null"]},
                    "supported_reasoning_levels": {"type": "array", "items": {"type": "string"}},
                },
            },
        },
        "unhide": {"type": "array", "maxItems": 500, "items": {"type": "string", "minLength": 1, "maxLength": 256}},
        "hide": {"type": "array", "maxItems": 500, "items": {"type": "string", "minLength": 1, "maxLength": 256}},
        "update": {
            "type": "array", "maxItems": 500,
            "items": {
                "type": "object", "additionalProperties": False, "required": ["slug"],
                "properties": {
                    "slug": {"type": "string", "minLength": 1, "maxLength": 256},
                    "display_name": {"type": "string", "maxLength": 256},
                    "context_window": {"type": "integer", "minimum": 1024, "maximum": 10000000},
                    "default_reasoning_level": {"type": "string", "pattern": "^[A-Za-z0-9_-]{1,32}$"},
                    "supported_reasoning_levels": {"type": "array", "items": {"type": "string"}},
                },
            },
        },
        "remove_custom": {
            "type": "array", "maxItems": 500,
            "items": {"type": "string", "minLength": 1, "maxLength": 256},
        },
    },
}

TOOLS_DEF: list[dict[str, Any]] = [
    {"name": "steer_codex_task", "description": "Steer the active turn or answer its pending question.", "inputSchema": _STEER_SCHEMA},
    {"name": "steer_run", "description": "Supplement a live turn as the user.", "inputSchema": _STEER_SCHEMA,
     "_meta": {"ui": {"visibility": ["app"]}}},
    {"name": "sync_provider_models", "description": "Sidecar-only: fetch /models from the active provider and preview 4-state catalog diff.",
     "inputSchema": _SYNC_PROVIDER_MODELS_SCHEMA, "_meta": {"ui": {"visibility": ["app"]}}},
    {"name": "apply_catalog_sync", "description": "Sidecar-only: losslessly apply confirmed model catalog sync changes.",
     "inputSchema": _APPLY_CATALOG_SYNC_SCHEMA, "_meta": {"ui": {"visibility": ["app"]}}},
    *[{"name": name, "description": description,
       "inputSchema": _OAUTH_DEVICE_SCHEMA if name == "start_private_oauth_login" else
       {"type": "object", "additionalProperties": False, "properties": {}}, "_meta": {"ui": {"visibility": ["app"]}}}
      for name, description in (
          ("start_private_oauth_login", "Start official Codex login in isolated plugin storage."),
          ("get_private_oauth_status", "Get isolated login progress and verification status."),
          ("cancel_private_oauth_login", "Cancel the isolated login attempt."),
          ("logout_private_oauth", "Remove only plugin-owned OAuth credentials."),
      )],
    {
        "name": "reply_codex_task", "title": "Reply to Codex Worker",
        "description": "Resume the current turn of a plugin-owned agent thread without changing its launch policy.",
        "inputSchema": _REPLY_SCHEMA,
    },
    {
        "name": "show_codex_progress", "title": "Show Codex Progress",
        "description": f"Display only. {_NO_AUTO_WAKE} Do independent work before wait_codex_task.",
        "inputSchema": _PROGRESS_SCHEMA,
        "_meta": {"ui": {"resourceUri": PROGRESS_URI}},
    },
    {
        "name": "get_progress_snapshot", "title": "Get Codex Progress Snapshot",
        "description": "App-only: follow the latest turn of each requested thread group.",
        "inputSchema": _PROGRESS_SCHEMA, "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "retry_run", "title": "Retry Codex Run",
        "description": "App-only: start a new Codex thread using the frozen run contract.",
        "inputSchema": {"type": "object", "additionalProperties": False, "required": ["run_id", "request_id"],
                        "properties": {"run_id": {"type": "string"}, "request_id": {"type": "string"},
                                       "worktree": {"type": "string"}, "allow_in_place": {"type": "boolean"}}},
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "get_clone_draft", "title": "Get Codex Clone Draft",
        "description": "App-only: read the original editable run contract before starting a new run.",
        "inputSchema": {"type": "object", "additionalProperties": False, "required": ["run_id"],
                        "properties": {"run_id": {"type": "string"}}},
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "list_codex_models",
        "title": "List Codex Models & Presets",
        "description": "List visible models, redacted providers, presets, and defaults before selecting a model.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "query": {"type": "string", "description": "Substring of slug or display_name."},
                "provider": {"type": "string"},
                "include_excluded": {"type": "boolean", "default": True},
            },
        },
    },
    {
        "name": "start_codex_task",
        "title": "Start Codex Worker",
        "description": (
            "Start an isolated worker with context, acceptance criteria and boundaries. "
            f"{_NO_AUTO_WAKE} "
            "Check callers and steer before waiting; retain run_id and reply_token for wait_codex_task."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "oneOf": [{"required": ["prompt"]}, {"required": ["review_target"]}],
            "properties": {
                "reply_token": _REPLY_TOKEN_SCHEMA,
                "fork_from_run_id": {"type": "string", "description": "Fork an owned completed read-only run at a clean Git baseline."},
                "review_target": {"type": "object", "additionalProperties": False, "required": ["kind"],
                                  "properties": {"kind": {"enum": ["uncommitted", "base", "commit"]},
                                                 "ref": {"type": "string"}, "sha": {"type": "string"}},
                                  "description": "Read-only Git review; no prompt, preset, add_dir or session_id."},
                "prompt": {"type": "string", "description": "Self-contained, bounded task contract."},
                "cwd": {"type": "string", "description": "Absolute working directory."},
                "context_files": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Read-only workspace files or registered artifact IDs.",
                },
                "acceptance_criteria": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Concrete verifiable acceptance criteria.",
                },
                "non_goals": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Explicit scope boundaries.",
                },
                "mode": {"type": "string", "enum": ["write", "read-only"], "description": "Sandbox policy."},
                "config_mode": {"type": "string", "enum": ["isolated", "profile", "inherit"]},
                "model": {"type": "string", "description": "Model slug override."},
                "provider": {"type": "string", "description": "Provider override."},
                "effort": {"type": "string", "description": "Reasoning effort (none/minimal/low/medium/high/xhigh/max/ultra or catalog level)."},
                "preset": {"type": "string", "description": "Built-in or custom role preset."},
                "worktree": {"type": "string", "description": "Git worktree name for branch isolation."},
                "persist": {"anyOf": [{"type": "boolean"}, {"const": "auto"}], "default": "auto",
                            "description": "Auto uses eligible private storage or a temporary session, never shared."},
                "images": _IMAGES_SCHEMA,
                "session_id": {"type": "string", "description": "Resume a plugin-owned agent session with its frozen launch settings only."},
                "search": {"type": "boolean", "default": False, "description": "Enable live web search."},
                "add_dir": {"type": "array", "items": {"type": "string"}, "description": "Additional writable directories."},
                "raw": {"type": "boolean", "default": False, "description": "Disable JSON output schema."},
                "timeout": {
                    "type": "integer",
                    "default": 0,
                    "minimum": 0,
                    "description": "Wall-clock seconds; 0 is unlimited. Omitted uses workbench setting.",
                },
                "title": {"type": "string", "description": "Short panel/history title."},
                "role": {"type": "string"},
                "conversation_id": {"type": "string", "description": "Parent Antigravity conversation ID for grouping."},
                "conversation_title": {"type": "string", "description": "Parent conversation title."},
            },
        },
    },
    {
        "name": "wait_codex_task",
        "title": "Wait for Codex Worker(s)",
        "description": (
            f"Wait for all/any, control changes or needs_guidance. {_NO_AUTO_WAKE} "
            "Inspect the pulse, steer if needed, then resume unfinished IDs with reply_tokens and after_guidance_seq (run_id to guidance_seq). Never re-spawn on timeout."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "reply_token": _REPLY_TOKEN_SCHEMA,
                "reply_tokens": _REPLY_TOKENS_SCHEMA,
                "after_control_seq": _CURSOR_SCHEMA,
                "after_guidance_seq": _CURSOR_SCHEMA,
                "run_id": {"type": "string"},
                "run_ids": {"type": "array", "items": {"type": "string"}},
                "wait_mode": {"type": "string", "enum": ["all", "any"], "default": "all"},
                "timeout": {
                    "type": "integer",
                    "default": 120,
                    "minimum": 1,
                    "maximum": 120,
                    "description": "Seconds; timeout is not failure.",
                },
            },
        },
    },
    {
        "name": "get_codex_task_status",
        "title": "Get Codex Task Status",
        "description": "Read authorized live pulses, status, usage and slots without waiting.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "reply_token": _REPLY_TOKEN_SCHEMA,
                "reply_tokens": _REPLY_TOKENS_SCHEMA,
                "after_control_seq": _CURSOR_SCHEMA,
                "run_id": {"type": "string"},
                "run_ids": {"type": "array", "items": {"type": "string"}},
            },
        },
    },
    {
        "name": "stop_codex_task",
        "title": "Stop Codex Task",
        "description": "Interrupt a live turn or terminate an exec worker tree.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["run_id"],
            "properties": {
                "run_id": {"type": "string"}, "reply_token": _REPLY_TOKEN_SCHEMA,
                "reason": {"type": "string", "description": "Stop reason; omit secrets."},
            },
        },
    },
    {
        "name": "close_codex_task",
        "title": "Close Codex Task(s)",
        "description": "Archive finished tasks. Stop active tasks first.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "run_id": {"type": "string"},
                "run_ids": {"type": "array", "items": {"type": "string"}},
                "close_all_finished": {"type": "boolean", "default": False, "description": "Close all finished unclosed runs."},
                "conversation_id": {"type": "string", "description": "Optional parent conversation ID to scope close_all_finished."},
            },
        },
    },
    {
        "name": "open_codex_panel",
        "title": "Agy Codex",
        "description": "Open the scoped workbench in the right pane; pass the run_id to focus it.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "reply_token": _REPLY_TOKEN_SCHEMA,
                "tab": {"type": "string", "enum": ["subagents", "history", "stats", "models"], "default": "subagents"},
                "run_id": {"type": "string"},
                "conversation_id": {"type": "string", "description": "Scope Active Monitor to this conversation."},
            },
        },
        "_meta": {
            "ui": {"resourceUri": APP_URI},
            "com.google.antigravity/ui": {
                "entrypoints": [
                    {"type": "aux_pane", "title": "Agy Codex", "hideFloatingComposer": True},
                    {"type": "global", "title": "Agy Codex"},
                ]
            },
        },
    },
    # --- App-only tools (zero model token overhead) ---
    {
        "name": "start_user_task",
        "title": "Start a Direct Codex Conversation",
        "description": "App-only: send a message directly to Codex from the workbench.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["prompt", "cwd"],
            "properties": {
                "prompt": {"type": "string"},
                "cwd": {"type": "string"},
                "model": {"type": "string"},
                "provider": {"type": "string"},
                "effort": {"type": "string"},
                "mode": {"type": "string", "enum": ["write", "read-only"]},
                "config_mode": {"type": "string", "enum": ["isolated", "profile", "inherit"]},
                "preset": {"type": "string"},
                "worktree": {"type": "string"},
                "title": {"type": "string"},
                "conversation_id": {"type": "string"},
                "conversation_title": {"type": "string"},
                "persist": {"anyOf": [{"type": "boolean"}, {"const": "auto"}], "default": "auto"},
                "raw": {"type": "boolean", "default": True},
                "search": {"type": "boolean", "default": False},
                "images": _IMAGES_SCHEMA,
                "cloned_from_run_id": {"type": "string"},
                "add_dir": {"type": "array", "items": {"type": "string"}},
                "context_files": {"type": "array", "items": {"type": "string"}},
                "acceptance_criteria": {"type": "array", "items": {"type": "string"}},
                "non_goals": {"type": "array", "items": {"type": "string"}},
                "timeout": {"type": "integer", "minimum": 0},
                "role": {"type": "string"},
            },
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "check_for_updates",
        "title": "Check for Plugin Updates",
        "description": "App-only: check GitHub for an update or dismiss a specific version.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "force": {"type": "boolean", "default": False},
                "respect_auto_check": {"type": "boolean"},
                "channel": {"type": "string", "enum": ["auto", "release", "main"], "default": "auto"},
                "dismiss_version": {"type": "string"},
            },
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "start_plugin_update",
        "title": "Install Plugin Update",
        "description": "App-only: download and install the selected plugin update in the background.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "channel": {"type": "string", "enum": ["auto", "release", "main"], "default": "auto"},
                "expected_version": {"type": "string"},
            },
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "get_update_status",
        "title": "Get Plugin Update Status",
        "description": "App-only: poll the current plugin update and its latest check result.",
        "inputSchema": {"type": "object", "additionalProperties": False, "properties": {}},
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "get_run_diff_preview", "title": "Get Run Diff Preview",
        "description": "App-only: read a bounded, secret-redacted preview of artifacts/diff.patch for a run.",
        "inputSchema": {"type": "object", "additionalProperties": False, "required": ["run_id"], "properties": {"run_id": {"type": "string"}}},
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "get_run_events",
        "title": "Get Run Events",
        "description": "App-only: fetch incremental timeline events for a Codex run.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["run_id"],
            "properties": {"run_id": {"type": "string"}, "since_seq": {"type": "integer", "default": 0}},
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "list_runs",
        "title": "List Codex Runs",
        "description": "App-only: list recent and active Antigravity Codex runs.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "status": {"type": "string", "default": "all"},
                "limit": {"type": "integer", "default": 40},
                "include_closed": {"type": "boolean", "default": False},
                "parent_session_id": {"type": "string", "description": "Optional parent Antigravity conversation ID filter."},
            },
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "get_history",
        "title": "Get Codex Run History",
        "description": "App-only: fetch retained Antigravity Codex runs grouped by parent session.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "query": {"type": "string", "default": ""},
                "filter": {"type": "string", "enum": list(_HISTORY_FILTERS), "default": "all"},
                "limit": {"type": "integer", "default": 80},
            },
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "pin_run",
        "title": "Pin or Unpin Codex Thread",
        "description": "App-only: keep a thread group beyond its retention window, or restore automatic expiry.",
        "inputSchema": {
            "type": "object", "additionalProperties": False, "required": ["run_id"],
            "properties": {"run_id": {"type": "string"}, "pinned": {"type": "boolean", "default": True}},
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "destroy_run",
        "title": "Permanently Destroy Codex Thread",
        "description": "App-only: destroy a stopped thread and any private rollouts while retaining statistics.",
        "inputSchema": {
            "type": "object", "additionalProperties": False, "required": ["run_id"],
            "properties": {
                "run_id": {"type": "string"},
                "parent_session_id": {"type": "string", "description": "Optional parent conversation ID to scope the refreshed monitor list."},
            },
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "close_run",
        "title": "Close Codex Run(s)",
        "description": "App-only: archive finished run(s) from the active monitor.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "run_id": {"type": "string"},
                "run_ids": {"type": "array", "items": {"type": "string"}},
                "close_all_finished": {"type": "boolean", "default": False},
                "parent_session_id": {"type": "string", "description": "Optional parent conversation ID to scope batch archiving and refreshed list."},
            },
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "reopen_run",
        "title": "Reopen Closed Codex Run",
        "description": "App-only: restore a non-expired closed run back to the active monitor.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["run_id"],
            "properties": {"run_id": {"type": "string"}},
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "send_followup",
        "title": "Send Follow-up to Persisted Run",
        "description": "App-only: resume a finished persist=true Codex run with a follow-up prompt.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["run_id", "prompt"],
            "properties": {
                "run_id": {"type": "string"},
                "prompt": {"type": "string"},
                "images": _IMAGES_SCHEMA,
                "request_id": {"type": "string"},
            },
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "toggle_codex_enabled",
        "title": "Toggle Codex Subagent Dispatch",
        "description": "App-only: pause or enable Codex subagent dispatch in workbench settings.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["enabled"],
            "properties": {"enabled": {"type": "boolean"}},
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "toggle_exclude_orchestrator",
        "title": "Toggle Exclude Orchestrator Models",
        "description": "App-only: toggle excluding orchestrator models in workbench settings.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["enabled"],
            "properties": {"enabled": {"type": "boolean"}},
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "toggle_intercept_native_subagents",
        "title": "Toggle Default Native Subagent Takeover",
        "description": "App-only: toggle whether Agy Codex hooks redirect general native subagent calls by default when enabled.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["enabled"],
            "properties": {"enabled": {"type": "boolean"}},
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "get_stats",
        "title": "Get Unified Usage Stats",
        "description": "App-only: aggregate token, cache hit, duration, and breakdown stats across plugin runs.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "scope": {"type": "string", "enum": ["all", "antigravity", "codex_local"], "default": "antigravity"},
                "range": {"type": "string", "enum": ["today", "7d", "30d", "all"], "default": "7d"},
                "model": {"type": "string", "default": ""},
                "provider": {"type": "string", "default": ""},
            },
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "get_workbench_config",
        "title": "Get Workbench Config",
        "description": "App-only: fetch model discovery, workbench defaults, mapping policies, limits, presets, and doctor summary.",
        "outputSchema": {
            "type": "object", "required": ["workbench_config"],
            "properties": {"workbench_config": _WORKBENCH_CONFIG_OUTPUT},
        },
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "include_hidden": {"type": "boolean", "default": False},
                "parent_session_id": {"type": "string"},
            },
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "save_workbench_config",
        "title": "Save Workbench Config",
        "description": "App-only: persist enabled, exclude_orchestrator_models, defaults, mapping, limits, custom_models, excluded_models, and presets.",
        "outputSchema": {
            "type": "object", "required": ["workbench_config", "saved"],
            "properties": {"workbench_config": _WORKBENCH_CONFIG_OUTPUT, "saved": _WORKBENCH_CONFIG_OUTPUT},
        },
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "enabled": {"type": "boolean"},
                "intercept_native_subagents": {"type": "boolean"},
                "stop_guard": {"type": "boolean"},
                "exclude_orchestrator_models": {"type": "boolean"},
                "defaults": {"type": "object"},
                "mapping": {"type": "object"},
                "limits": _WORKBENCH_LIMITS_SCHEMA,
                "custom_models": {"type": "array"},
                "excluded_models": {"type": "array"},
                "presets": {"type": "object"},
                "disabled_presets": {"type": "array", "items": {"type": "string"}},
            },
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "preview_resolved_command",
        "title": "Preview Resolved Command",
        "description": "App-only: dry-run preview of redacted Codex CLI command and warnings.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "model": {"type": "string"},
                "provider": {"type": "string"},
                "effort": {"type": "string"},
                "preset": {"type": "string"},
                "config_mode": {"type": "string"},
                "mode": {"type": "string"},
            },
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "run_doctor",
        "title": "Run Environment Doctor",
        "description": "App-only: run local Codex/SQLite/catalog/git health checks.",
        "inputSchema": {"type": "object", "additionalProperties": False, "properties": {}},
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "probe_model_connectivity",
        "title": "Probe Model Connectivity",
        "description": "App-only: run a minimal isolated read-only ephemeral probe for a model and cache the verified/failed result.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["model"],
            "properties": {
                "model": {"type": "string"},
                "provider": {"type": ["string", "null"]},
                "timeout": {"type": "integer", "minimum": 5, "maximum": 60, "default": 25},
            },
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "start_cli_install",
        "title": "Install Codex CLI via npm",
        "description": "App-only: start a user-confirmed global install of @openai/codex via local npm.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["confirm"],
            "properties": {
                "confirm": {"type": "boolean"},
            },
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "get_cli_install_status",
        "title": "Get Codex CLI Install Status",
        "description": "App-only: poll the live log tail and completion status of a user-confirmed Codex CLI install.",
        "inputSchema": {"type": "object", "additionalProperties": False, "properties": {}},
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "cancel_run",
        "title": "Cancel Codex Run",
        "description": "App-only: terminate an active Codex run and its process tree.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["run_id"],
            "properties": {"run_id": {"type": "string"}},
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
]



