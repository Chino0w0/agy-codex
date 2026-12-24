"""State records, summary helpers, and redaction primitives for Codex runs.

This module owns durable run-state shaping and security-sensitive text handling;
it deliberately contains no process orchestration or MCP request dispatch.
"""

from __future__ import annotations



import copy
import hashlib
import hmac
import http.client
import json
import logging
import math
import ntpath
import os
import posixpath
import queue
import re
import secrets
import shutil
import stat
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from collections.abc import Iterable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import codex_briefs
import codex_oauth
import codex_probe
import codex_recovery
import codex_telemetry
import codex_updater
import runtime_broker
import codex_broker_telemetry
import codex_scope
from codex_app_server_client import (
    AppServerClient, AppServerError, build_secret_free_app_server_config, write_private_app_server_config,
)



def _mcp():
    """Return the facade module when loaded, allowing test monkeypatches to flow through."""
    return sys.modules.get("mcp_server")


class _PatchedModuleProxy:
    def __init__(self, name: str, fallback: Any) -> None:
        self._name = name
        self._fallback = fallback

    def __getattr__(self, attr: str) -> Any:
        module = _mcp()
        target = getattr(module, self._name, None) if module is not None else None
        if target is None:
            target = self._fallback
        return getattr(target, attr)


import codex_catalog as _codex_catalog
import codex_run as _codex_run
codex_catalog = _PatchedModuleProxy("codex_catalog", _codex_catalog)
codex_run = _PatchedModuleProxy("codex_run", _codex_run)


def _startup_commit() -> Any:
    module = _mcp()
    return getattr(module, "STARTUP_COMMIT", None) if module is not None else None


def _plugin_root() -> Path:
    module = _mcp()
    return getattr(module, "PLUGIN_ROOT", Path(__file__).resolve().parent.parent) if module is not None else Path(__file__).resolve().parent.parent



_BROKER_ERRORS = (AppServerError, OSError, ValueError, KeyError, TypeError, http.client.HTTPException)

_SIDECAR_PRIVATE_TOOLS = frozenset({"force_stop_broker", "steer_run", "start_private_oauth_login", "get_private_oauth_status",
                                    "cancel_private_oauth_login", "logout_private_oauth",
                                    "sync_provider_models", "apply_catalog_sync"})

_CONTROL_KINDS = {"steer", "interrupt", "question_pending", "question_answer", "question_expired", "question_disconnected"}

_CONTROL_REASONS = {"delivery_unknown", "question_expired", "question_disconnected", "timeout", "idle_timeout", "transport_lost",
                    "rpc_error", "app_server_error", "turn_already_completed",
                    "user_cancelled", "agent_stopped", "remote_interrupted", "broker_offline"}

_SECRET_HINT = re.compile(
    r"(?is)(?:-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
    r"|\b(?:sk|ghp|github_pat|xox[baprs]|AIza|AKIA)[-_]?[A-Za-z0-9_-]{8,}|\beyJ[A-Za-z0-9_.-]{12,}"
    r"|\bbearer\s+\S+|\bbasic\s+\S+"
    r"|\breply[_-]?token\b(?:\s*[:=]|\s+)[^\s,;]+"
    r"|\b(?:[A-Za-z0-9_]*(?:token|secret|password|passwd|api[_-]?key|private[_-]?key)[A-Za-z0-9_]*|authorization)\s*[:=]\s*[^\s,;]+"
    r"|https?://[^\s<>]+)")

_CREDENTIAL_REDACT_RE = re.compile(
    r"(?is)(?:-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
    r"|\b(?:sk|ghp|github_pat|xox[baprs]|AIza|AKIA)[-_]?[A-Za-z0-9_-]{8,}|\beyJ[A-Za-z0-9_.-]{12,}"
    r"|\bbearer\s+\S+|\bbasic\s+\S+"
    r"|\breply[_-]?token\b(?:\s*[:=]|\s+)[^\s,;]+"
    r"|\b(?:[A-Za-z0-9_]*(?:token|secret|password|passwd|api[_-]?key|private[_-]?key)[A-Za-z0-9_]*|authorization)\s*[:=]\s*[^\s,;]+"
    r"|https?://[^/\s<>]+:[^@\s<>]+@[^\s<>]+)")

_ARTIFACT_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*(?:/[A-Za-z0-9][A-Za-z0-9._-]*)*\Z")

_SENSITIVE_ENV_KEY_RE = re.compile(
    r"(?:^|_)(?:TOKEN|SECRET|PASSWORD|PASSWD|API[_-]?KEY|PRIVATE[_-]?KEY|ACCESS[_-]?KEY|AUTH|CREDENTIAL|COOKIE)(?:$|_)",
    re.I,
)

def _collect_runtime_secret_values(codex_home: Path | None = None) -> tuple[str, ...]:
    """Collect non-trivial runtime secret values from sensitive environment variables for preview redaction."""
    values: set[str] = set()
    env_keys: set[str] = set()
    for key in os.environ:
        if _SENSITIVE_ENV_KEY_RE.search(key):
            env_keys.add(key)
    if codex_home is not None:
        try:
            cfg, _ = codex_catalog.load_toml_file(codex_home / "config.toml")
            providers = cfg.get("model_providers") if isinstance(cfg, dict) else None
            if isinstance(providers, dict):
                for p_cfg in providers.values():
                    if isinstance(p_cfg, dict):
                        ek = p_cfg.get("env_key")
                        if isinstance(ek, str) and ek.strip():
                            env_keys.add(ek.strip())
        except (OSError, ValueError, TypeError):
            pass
    for key in env_keys:
        raw = os.environ.get(key)
        if isinstance(raw, str):
            val = raw.strip()
            if len(val) >= 8:
                values.add(val)
    return tuple(sorted(values, key=len, reverse=True))

def _redact_credentials_text(value: Any, *, extra_secrets: Sequence[str] = ()) -> str:
    if not isinstance(value, str):
        return ""
    scrubbed = _CREDENTIAL_REDACT_RE.sub("[redacted]", value)
    for secret in extra_secrets:
        if secret and len(secret) >= 8 and secret in scrubbed:
            scrubbed = scrubbed.replace(secret, "[redacted]")
    return scrubbed

def _control_text(value: Any, limit: int = 512) -> str:
    if not isinstance(value, str):
        return ""
    return _SECRET_HINT.sub("[redacted]", "".join(c for c in value if c.isprintable() or c == "\n"))[:limit]

def _control_event(value: Any) -> dict[str, Any] | None:
    if (not isinstance(value, dict) or type(value.get("seq")) is not int or value["seq"] < 0
            or value.get("kind") not in tuple(_CONTROL_KINDS) or value.get("actor") not in ("broker", "agent", "user", "system", "timeout")
            or value.get("disposition") not in ("accepted", "rejected", "unknown")):
        return None
    kind, reason = value["kind"], value.get("reason_code")
    event = {"seq": value["seq"], "kind": kind, "actor": value["actor"], "disposition": value["disposition"],
             "reason_code": reason if isinstance(reason, str) and reason in _CONTROL_REASONS else None,
             "summary": kind.replace("_", " ")}
    for key in ("run_id", "turn_id"):
        cleaned = _control_text(value.get(key), 128)
        if cleaned:
            event[key] = cleaned
    ts = value.get("ts")
    if type(ts) in (int, float) and math.isfinite(ts) and ts > 0:
        event["ts"] = float(ts)
    preview = _control_text(value.get("prompt_preview"), 240)
    if preview:
        preview = " ".join(preview.split())[:240]
        if preview:
            event["prompt_preview"] = preview
    return event

def _pending_question(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict) or not isinstance(value.get("question_id"), str):
        return None
    options = value.get("options")
    deadline = value.get("deadline_at")
    if type(deadline) not in (int, float) or not 0 < deadline < math.inf:
        deadline = None
    return {"deadline_at": deadline, "question_id": value["question_id"][:128], "turn_id": _control_text(value.get("turn_id"), 128),
            "header": _control_text(value.get("header"), 128), "question": _control_text(value.get("question"), 1024),
            "options": [{key: _control_text(item.get(key), 256) for key in ("label", "description")}
                        for item in (options[:8] if isinstance(options, list) else []) if isinstance(item, dict)],
            "is_other": value.get("is_other") is True}

_RUN_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")

_ERROR_LINE_RE = re.compile(
    r"\b(?:401|403|429)\b(?!\s*[:-])|unauthorized|rate limit|connection refused|timed out|"
    r"\b(?:error:|fatal:|invalid\b|denied\b|E_ACCESSDENIED\b|not found\b|traceback\b)", re.IGNORECASE,
)

_ISSUE_STATUSES = frozenset({"error", "blocked", "partial", "cancelled"})

_ERROR_STATUSES = frozenset({"error"})

_HISTORY_FILTERS = ("all", "pinned", "temporary", "closed", "active", "issue")

_CONTEXT_FIELDS = ("context_window", "last_turn_usage", "context_tokens", "context_usage_pct")

_USAGE_KEYS = ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens")

_CODEX_DEFAULT_FALLBACK_WINDOWS = frozenset({258400, 272000})

def _positive_int(value: Any) -> int | None:
    return value if type(value) is int and value > 0 else None

def _merge_context_window(
    existing: int | None, incoming: int | None, *, allow_fallback_override: bool = False,
) -> int | None:
    existing = _positive_int(existing)
    incoming = _positive_int(incoming)
    if incoming is None:
        return existing
    if not allow_fallback_override and existing is not None and incoming in _CODEX_DEFAULT_FALLBACK_WINDOWS and existing > incoming:
        return existing
    return incoming

def _split_task_prompt(raw_prompt: str | None) -> str:
    if not isinstance(raw_prompt, str):
        return ""
    marker = "\n\n[TASK]\n"
    if (raw_prompt.startswith("[READ-FIRST CONTEXT FILES]")
            or raw_prompt.startswith("[ACCEPTANCE CRITERIA]")
            or raw_prompt.startswith("[NON-GOALS & BOUNDARIES]")) and marker in raw_prompt:
        return raw_prompt.split(marker, 1)[1]
    return raw_prompt

def _safe_task_prompt(raw_prompt: Any) -> str:
    if not isinstance(raw_prompt, str):
        return ""
    cleaned = _SECRET_HINT.sub(
        "[redacted]", "".join(char for char in raw_prompt if char.isprintable() or char == "\n")
    )
    return _split_task_prompt(cleaned)

def _normalize_context_file_labels(raw_items: Any) -> list[str]:
    if not isinstance(raw_items, (list, tuple)):
        return []
    labels: list[str] = []
    for item in raw_items:
        value = item.get("label") or item.get("source") if isinstance(item, dict) else item
        if not isinstance(value, str):
            continue
        value = "".join(char for char in value.strip() if char.isprintable())
        if not value:
            continue
        if value.startswith("artifact:"):
            suffix = value.removeprefix("artifact:").strip()
            if (not suffix or "\\" in suffix or ":" in suffix or ".." in suffix.split("/")
                    or not _ARTIFACT_REF_RE.fullmatch(suffix)):
                continue
            label = "artifact:" + suffix
        else:
            normalized = value.replace("\\", "/")
            if normalized.startswith("/") or ntpath.splitdrive(value)[0]:
                normalized = normalized.rstrip("/").rsplit("/", 1)[-1]
            label = posixpath.normpath(normalized)
            if label in ("", "."):
                continue
        label = label[:160]
        if label and label not in labels:
            labels.append(label)
        if len(labels) == 16:
            break
    return labels

def _pin_fields(data: dict[str, Any]) -> dict[str, Any]:
    pinned = data.get("pinned") is True
    pinned_at = data.get("pinned_at")
    return {"pinned": pinned, "pinned_at": float(pinned_at)
            if pinned and type(pinned_at) in (int, float) and math.isfinite(pinned_at) else None}

def _expiry_fields(status: str, pinned: bool, ref_ts: float | None, retention_hours: int, now: float) -> dict[str, Any]:
    expires_at = None if status == "running" or pinned or ref_ts is None else ref_ts + retention_hours * 3600
    return {"expires_at": expires_at, "ttl_remaining_sec": max(0, int(round(expires_at - now))) if expires_at is not None else None}

def _apply_recovery(
    summary: dict[str, Any], group: Mapping[str, Any] | None = None,
    spec: Mapping[str, Any] | None = None, *, authorized: bool = True,
    worktree_intact: bool = False, policy_matches: bool = False, retention_hours: int = 24,
) -> dict[str, Any]:
    recovery = codex_recovery.compute_recovery_state(
        summary, group, spec, authorized=authorized, worktree_intact=worktree_intact,
        policy_matches=policy_matches, retention_hours=retention_hours,
    )
    expires_at = recovery["expires_at"]
    summary.update(recovery, resumable=recovery["can_resume_next_turn"],
                   ttl_remaining_sec=max(0, int(round(expires_at - time.time()))) if expires_at is not None else None)
    if not authorized:
        for key in ("resume_session_id", "codex_home_path", "reply_token", "reply_token_hash"):
            summary.pop(key, None)
        summary.update(session_id=None, persist=False, home_id=None)
    return summary

def _context_fields(window: Any, last_usage: Any) -> dict[str, Any]:
    window = _positive_int(window)
    last = dict(last_usage) if isinstance(last_usage, dict) else None
    tokens = None
    if last is not None:
        tokens = _positive_int(last.get("input_tokens"))
        if tokens is None and last.get("input_tokens", 0) == 0:
            tokens = _positive_int(last.get("total_tokens"))
    return {
        "context_window": window, "last_turn_usage": last, "context_tokens": tokens,
        "context_usage_pct": min(100.0, round(tokens / window * 100.0, 1)) if window and tokens else None,
    }

_UTF16_BOM_NUL_RE = re.compile(r"\ufffd+(?=[\x09\x0a\x0d\x20-\x7e]\x00)")

def _clean_error_text(text: str) -> str:
    """Clean WSL/Windows UTF-16LE NUL-interleaved stderr/output text before storing or formatting."""
    if not isinstance(text, str):
        return ""
    if "\x00" not in text:
        return text
    cleaned = _UTF16_BOM_NUL_RE.sub("", text)
    return cleaned.replace("\x00", "")

def _usage_snapshot(usage: dict[str, Any]) -> dict[str, int]:
    return {key: _positive_int(usage.get(key)) or 0 for key in _USAGE_KEYS}

def _normalize_broker_usage_dict(obj: Any) -> dict[str, int] | None:
    parsed = codex_broker_telemetry.normalize_usage_dict(obj)
    if not parsed:
        return None
    out = {key: parsed.get(key, 0) for key in _USAGE_KEYS}
    out["total_tokens"] = parsed["total_tokens"] if "total_tokens" in parsed else (out["input_tokens"] + out["output_tokens"])
    return out

_SESSION_UUID_RE = re.compile(r"^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$", re.IGNORECASE)

def _find_private_rollout(runtime_codex_home: Path | None, session_id: str | None) -> Path | None:
    """Locate a session rollout JSONL under a plugin-owned private CODEX_HOME without following links."""
    if runtime_codex_home is None or not isinstance(session_id, str) or not _SESSION_UUID_RE.fullmatch(session_id.strip()):
        return None
    home = Path(runtime_codex_home)
    sessions = home / "sessions"
    if _data_path_is_link(home) or _data_path_is_link(sessions) or not sessions.is_dir():
        return None
    suffix = f"-{session_id.strip().lower()}.jsonl"

    def scan_dir(folder: Path) -> Path | None:
        if _data_path_is_link(folder) or not folder.is_dir():
            return None
        matches: list[Path] = []
        try:
            for entry in folder.iterdir():
                name = entry.name.lower()
                if not name.startswith("rollout-") or not name.endswith(suffix):
                    continue
                if _data_path_is_link(entry) or not entry.is_file():
                    continue
                matches.append(entry)
        except OSError:
            return None
        if not matches:
            return None
        return max(matches, key=lambda p: p.stat().st_mtime_ns) if len(matches) > 1 else matches[0]

    # Fast path: check today and yesterday UTC/local YYYY/MM/DD directories first.
    now = time.time()
    checked: set[tuple[int, int, int]] = set()
    for offset in (0, -86400):
        for tm in (time.gmtime(now + offset), time.localtime(now + offset)):
            ymd = (tm.tm_year, tm.tm_mon, tm.tm_mday)
            if ymd in checked:
                continue
            checked.add(ymd)
            day_dir = sessions / f"{ymd[0]:04d}" / f"{ymd[1]:02d}" / f"{ymd[2]:02d}"
            if found := scan_dir(day_dir):
                return found

    # Bounded fallback walk across sessions/ (max depth 4, never following symlinks/reparse points).
    stack: list[tuple[Path, int]] = [(sessions, 0)]
    best: tuple[int, Path] | None = None
    while stack:
        current, depth = stack.pop()
        if found := scan_dir(current):
            try:
                mtime = found.stat().st_mtime_ns
            except OSError:
                mtime = 0
            if best is None or mtime > best[0]:
                best = (mtime, found)
        if depth >= 4:
            continue
        try:
            for child in current.iterdir():
                if not _data_path_is_link(child) and child.is_dir():
                    stack.append((child, depth + 1))
        except OSError:
            continue
    return best[1] if best is not None else None

def _run_health(status: str, last_activity_at: float, loop_reason: str | None,
                now: float) -> tuple[str, str | None, float | None]:
    if status != "running":
        return ("error" if status in _ERROR_STATUSES else "healthy", None, None)
    idle = max(0.0, now - last_activity_at)
    if idle >= 180:
        return "stalled", "已较长时间无新输出", round(idle, 1)
    if loop_reason:
        return "loop_warning", loop_reason, round(idle, 1)
    return "healthy", None, round(idle, 1)

def _image_path_variants(paths):
    variants = set()
    for path in paths:
        if not path:
            continue
        slash = path.replace(chr(92), "/")
        normalized = posixpath.normpath(slash)
        variants.update((path, slash, normalized, slash.replace("/", chr(92)), normalized.replace("/", chr(92))))
    variants.update(json.dumps(path, ensure_ascii=False)[1:-1] for path in tuple(variants))
    if variants:
        return re.compile("|".join(map(re.escape, sorted(variants, key=len, reverse=True))), re.IGNORECASE)
    return None

@dataclass
class RunState:
    run_id: str
    cwd: str
    mode: str
    config_mode: str
    model: str | None
    provider: str | None
    effort: str | None
    preset: str | None
    prompt: str
    prompt_preview: str = ""
    task_prompt: str = ""
    context_files: list[str] = field(default_factory=list)
    persist: bool = False
    persist_requested: bool | str | None = None
    home_id: str | None = None
    origin: str = "agent"
    turn_origin: str | None = None
    raw: bool = False
    lenient_handoff: bool = False
    resume_session_id: str | None = None
    title: str = ""
    role: str = ""
    parent_session_id: str = "default"
    parent_session_title: str = ""
    closed: bool = False
    closed_at: float | None = None
    closed_by: str | None = None
    expired: bool = False
    pinned: bool = False
    pinned_at: float | None = None
    retention_hours: int = 24
    worktree: dict[str, str] | None = None
    owns_new_worktree: bool = False
    handoff_batch_seq: int = 0
    handoff_bytes_added: int = 0
    handoff_run_bytes: int = 0
    reverse_handoff: dict[str, Any] | None = None
    review_target: dict[str, Any] | None = None
    review_result: dict[str, Any] | None = None
    handoff_failure_reason: str | None = None
    diagnostic_output: str | None = None
    images: list[dict[str, Any]] = field(default_factory=list)
    raw_image_paths: list[str] = field(default_factory=list, repr=False)
    thread_group_id: str | None = None
    parent_run_id: str | None = None
    turn_index: int = 1
    retry_of_run_id: str | None = None
    cloned_from_run_id: str | None = None
    scope_unknown: bool = False
    persist_fallback_reason: str | None = None
    codex_home_mode: str = "temporary"
    runtime_codex_home: Path | None = field(default=None, repr=False)
    launch_event: threading.Event = field(default_factory=threading.Event, repr=False)
    backend: str = "exec"
    ephemeral_broker: bool = False
    live_phase: str | None = None
    live_diff_preview: str = ""
    search: bool = False
    add_dir: list[str] = field(default_factory=list)
    forked_from_run_id: str | None = None
    launch_confirmed: bool = False
    launch_failed: bool = False
    launch_rolled_back: bool = False
    reason_code: str | None = None
    cancel_actor: str | None = None
    cancel_reason: str | None = None
    requested: dict[str, Any] = field(default_factory=dict)
    effective: dict[str, Any] = field(default_factory=dict)
    observed: dict[str, Any] = field(default_factory=lambda: {"model": None, "effort": None})
    warnings: list[str] = field(default_factory=list)
    status: str = "running"  # running | done | partial | blocked | error | cancelled
    pid: int | None = None
    process_create_time: int | str | None = None
    owner_instance_id: str | None = None
    owner_pid: int | None = None
    owner_process_create_time: int | str | None = None
    started_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    duration_sec: float | None = None
    timeout_sec: int = 0
    idle_timeout_sec: int = 0
    last_activity_at: float = field(init=False)
    in_flight_command: str | None = None
    recent_errors: list[str] = field(default_factory=list)
    _loop_reason: str | None = field(default=None, repr=False)
    _completed_ids: set[str] = field(default_factory=set, repr=False)
    _anonymous_commands: int = field(default=0, repr=False)
    _tool_ids: set[str] = field(default_factory=set, repr=False)
    _failure_command: str = field(default="", repr=False)
    _failure_fingerprint: str = field(default="", repr=False)
    _failure_count: int = field(default=0, repr=False)
    _fingerprint_count: int = field(default=0, repr=False)
    _tool_key: str = field(default="", repr=False)
    _tool_count: int = field(default=0, repr=False)
    worker: threading.Thread | None = field(default=None, repr=False)
    exit_code: int | None = None
    session_id: str | None = None
    tokens_used: int | None = None
    thread_total: dict[str, int] | None = None
    context_window: int | None = None
    last_turn_usage: dict[str, int] | None = None
    _stdout_last_turn_usage: bool = field(default=False, repr=False)
    _last_rollout_probe_at: float = field(default=0.0, repr=False)
    _rollout_path_cache: Path | None = field(default=None, repr=False)
    usage: dict[str, int] = field(
        default_factory=lambda: {
            "input_tokens": 0,
            "cached_input_tokens": 0,
            "output_tokens": 0,
            "reasoning_output_tokens": 0,
        }
    )
    saw_usage: bool = False
    saw_turn_failed: bool = False
    usage_source: str = "none"
    _snapshot_usage: dict[str, int] | None = field(default=None, repr=False)
    result: Any = None
    error: str | None = None
    log_file: str = ""
    output_file: str = ""
    events: list[dict[str, Any]] = field(default_factory=list)
    events_persistence_degraded: bool = False
    seq: int = 0
    last_agent_message: str = ""
    _last_state_write: float = field(default=0.0, repr=False)
    _review_header: bool = field(default=True, repr=False)
    _snapshot_seq: int = field(default=0, repr=False)
    _written_seq: int = field(default=0, repr=False)
    process: subprocess.Popen[str] | None = field(default=None, repr=False)
    done_event: threading.Event = field(default_factory=threading.Event, repr=False)
    lock: threading.RLock = field(default_factory=threading.RLock, repr=False)

    def __post_init__(self) -> None:
        self.last_activity_at = self.started_at

    @property
    def completed_commands(self) -> int:
        return len(self._completed_ids) + self._anonymous_commands

    def record_command_completion(self, item_id: str) -> bool:
        if not item_id:
            self._anonymous_commands += 1
        elif item_id in self._completed_ids:
            return False
        else:
            self._completed_ids.add(item_id)
        return True

    def record_error(self, message: str) -> None:
        compact = codex_run.truncate_text(_clean_error_text(message), 300)
        if compact:
            if compact in self.recent_errors:
                self.recent_errors.remove(compact)
            self.recent_errors.append(compact)
            del self.recent_errors[:-5]

    def record_command_outcome(self, command: str, exit_code: Any, output: str) -> None:
        self._tool_key, self._tool_count = "", 0
        self._loop_reason = None
        normalized = " ".join(command.split())
        if exit_code in (0, None) or not normalized:
            self._failure_command, self._failure_fingerprint = "", ""
            self._failure_count = self._fingerprint_count = 0
            return
        clean_output = _clean_error_text(output)
        fingerprint = hashlib.sha256(" ".join(clean_output.split()).encode("utf-8")).hexdigest()
        same_command = normalized == self._failure_command
        self._failure_count = self._failure_count + 1 if same_command else 1
        self._fingerprint_count = (
            self._fingerprint_count + 1 if same_command and fingerprint == self._failure_fingerprint else 1
        )
        self._failure_command, self._failure_fingerprint = normalized, fingerprint
        label = codex_run.truncate_text(normalized, 80)
        excerpt = codex_run.truncate_text(clean_output, 180)
        self.record_error(f"命令 {label!r} 退出码 {exit_code}" + (f": {excerpt}" if excerpt else ""))
        if self._fingerprint_count >= 4:
            self._loop_reason = f"检测到命令 {label!r} 连续 {self._fingerprint_count} 次相同报错循环"
        elif self._failure_count >= 4:
            self._loop_reason = f"检测到命令 {label!r} 连续 {self._failure_count} 次失败"

    def record_tool_call(self, item: dict[str, Any], label: str) -> None:
        item_id = str(item.get("id") or "")
        if item_id in self._tool_ids:
            return
        if item_id:
            self._tool_ids.add(item_id)
        args = item.get("arguments")
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except json.JSONDecodeError:
                pass
        key = json.dumps([label, args], sort_keys=True, ensure_ascii=False)
        self._tool_count = self._tool_count + 1 if key == self._tool_key else 1
        self._tool_key = key
        self._failure_command, self._failure_fingerprint = "", ""
        self._failure_count = self._fingerprint_count = 0
        self._loop_reason = (
            f"检测到工具 {label!r} 连续 {self._tool_count} 次使用相同参数调用"
            if self._tool_count >= 6 else None
        )

    def _context_metrics(self) -> dict[str, Any]:
        return _context_fields(self.context_window, self.last_turn_usage)

    @property
    def context_tokens(self) -> int | None:
        with self.lock:
            return self._context_metrics()["context_tokens"]

    @property
    def context_usage_pct(self) -> float | None:
        with self.lock:
            return self._context_metrics()["context_usage_pct"]

    def to_summary_dict(self) -> dict[str, Any]:
        with self.lock:
            return self._summary_locked()

    def _summary_locked(self) -> dict[str, Any]:
        now = time.time()
        health, health_reason, idle_sec = _run_health(self.status, self.last_activity_at, self._loop_reason, now)
        elapsed = (
            self.duration_sec
            if self.duration_sec is not None
            else round(max(0.0, now - self.started_at), 2)
        )
        remaining_timeout = (
            max(0, int(round(self.timeout_sec - elapsed)))
            if (self.status == "running" and self.timeout_sec > 0)
            else None
        )
        preview = _redact_credentials_text(self.prompt_preview or self.prompt[:180])
        digest_src = ""
        if isinstance(self.result, dict):
            digest_src = str(self.result.get("summary") or "")
        if not digest_src and self.error:
            digest_src = str(self.error)
        if not digest_src:
            digest_src = preview or _redact_credentials_text(self.prompt)
        if pattern := _image_path_variants([*self.raw_image_paths, *(image["path"] for image in self.images)]):
            digest_src = pattern.sub("<image>", digest_src)
        work_digest = codex_run.truncate_text(_redact_credentials_text(digest_src), 120)
        usage = self.usage if self.saw_usage else self._snapshot_usage

        handoff_reply = ""
        structured_handoff_failures = {
            "missing_structured_handoff", "incomplete_structured_handoff",
            "malformed_structured_handoff", "invalid_structured_handoff",
        }
        if ((self.review_result is not None or (self.handoff_failure_reason in structured_handoff_failures and self.result is None))
                and self.exit_code in (0, None) and isinstance(self.last_agent_message, str)
                and self.last_agent_message.strip()):
            handoff_reply = _redact_credentials_text(self.last_agent_message)[:16000]

        summary = {
            "run_id": self.run_id,
            "source": "mcp",
            "pid": self.pid,
            "process_create_time": self.process_create_time,
            "owner_instance_id": self.owner_instance_id,
            "owner_pid": self.owner_pid,
            "owner_process_create_time": self.owner_process_create_time,
            "ok": self.status == "done" and (self.exit_code == 0 or self.exit_code is None),
            "status": self.status,
            "title": _redact_credentials_text(self.title) or codex_run.derive_short_title(preview or _redact_credentials_text(self.prompt), 16),
            "role": self.role or ("只读探索" if self.mode == "read-only" else "代码实现"),
            "work_digest": work_digest,
            "completed_commands": self.completed_commands,
            "parent_session_id": self.parent_session_id or "default",
            "parent_session_title": self.parent_session_title or Path(self.cwd).name,
            "closed": self.closed,
            "closed_at": self.closed_at,
            "closed_by": self.closed_by,
            "expired": self.expired,
            "pinned": self.pinned,
            "pinned_at": self.pinned_at,
            **_expiry_fields(self.status, self.pinned, self.closed_at or self.finished_at or self.started_at,
                             self.retention_hours, now),
            "cwd": self.cwd,
            "mode": self.mode,
            "config_mode": self.config_mode,
            "model": self.model,
            "provider": self.provider,
            "effort": self.effort,
            "preset": self.preset,
            "persist": self.persist,
            "persist_requested": self.persist_requested,
            "persist_effective": self.persist,
            "home_id": self.home_id,
            "handoff_batch_seq": self.handoff_batch_seq,
            "handoff_bytes_added": self.handoff_bytes_added,
            "handoff_run_bytes": self.handoff_run_bytes,
            "reverse_handoff": copy.deepcopy(self.reverse_handoff),
            "review_target": copy.deepcopy(self.review_target),
            "review_result": copy.deepcopy(self.review_result),
            "handoff_failure_reason": self.handoff_failure_reason,
            "diagnostic_output": self.diagnostic_output,
            **({"last_agent_message": handoff_reply} if handoff_reply else {}),
            "images": copy.deepcopy(self.images),
            "thread_group_id": self.thread_group_id,
            "parent_run_id": self.parent_run_id,
            "turn_index": self.turn_index,
            "retry_of_run_id": self.retry_of_run_id,
            "cloned_from_run_id": self.cloned_from_run_id,
            "scope_unknown": self.scope_unknown,
            "persist_fallback_reason": self.persist_fallback_reason,
            "codex_home_mode": self.codex_home_mode,
            "backend": self.backend,
            "ephemeral_broker": self.ephemeral_broker,
            "live_phase": self.live_phase or codex_broker_telemetry.compute_live_phase(
                self.status, in_flight_command=self.in_flight_command,
                completed_commands=self.completed_commands, saw_any_event=bool(self.events)),
            **({"live_diff_preview": _control_text(self.live_diff_preview, 8192)} if self.live_diff_preview else {}),
            **({"forked_from_run_id": self.forked_from_run_id} if self.forked_from_run_id else {}),
            "launch_confirmed": self.launch_confirmed,
            "launch_failed": self.launch_failed,
            "launch_rolled_back": self.launch_rolled_back,
            **({"reason_code": self.reason_code} if self.reason_code else {}),
            **({"cancel_actor": self.cancel_actor} if self.cancel_actor else {}),
            **({"cancel_reason": self.cancel_reason} if self.cancel_reason else {}),
            "origin": self.origin,
            "turn_origin": self.turn_origin or self.origin,
            "raw": self.raw,
            "requested": copy.deepcopy(self.requested),
            "effective": copy.deepcopy(self.effective),
            "observed": copy.deepcopy(self.observed),
            "warnings": copy.deepcopy(self.warnings),
            "task_prompt": _safe_task_prompt(self.task_prompt or self.prompt),
            "context_files": list(self.context_files),
            "prompt_preview": preview,
            "started_at": self.started_at,
            "updated_at": self.updated_at,
            "last_activity_at": self.last_activity_at,
            "in_flight_command": self.in_flight_command,
            "recent_errors": list(self.recent_errors),
            "health": health,
            "health_reason": health_reason,
            "idle_sec": idle_sec,
            "finished_at": self.finished_at,
            "elapsed_sec": elapsed,
            "duration_sec": self.duration_sec,
            "timeout_sec": self.timeout_sec,
            "remaining_timeout_sec": remaining_timeout,
            "exit_code": self.exit_code,
            "session_id": self.session_id,
            "tokens_used": self.tokens_used,
            **({"thread_total": dict(self.thread_total)} if self.thread_total is not None else {}),
            "usage": dict(usage) if usage is not None else None,
            "usage_source": self.usage_source,
            "last_turn_usage_source": "last_token_usage" if self.last_turn_usage is not None else None,
            **self._context_metrics(),
            "worktree": copy.deepcopy(self.worktree),
            "result": copy.deepcopy(self.result),
            "error": self.error,
            "log_file": self.log_file,
            "output_file": self.output_file,
            **({"events_persistence_degraded": True} if self.events_persistence_degraded else {}),
        }
        summary["steer_unavailable_reason"] = codex_broker_telemetry.format_steer_unavailable_reason(
            {**summary, "add_dir": bool(self.add_dir), "search": bool(self.search)}
        )
        return _apply_recovery(summary, retention_hours=self.retention_hours)

_LEGACY_DATA_DIRS = frozenset({"runs", "worktrees", "update-jobs"})

_LEGACY_DATA_FILES = frozenset({
    codex_catalog.DATA_RECEIPT_FILENAME, "workbench-config.json", "stats-ledger.jsonl",
    "telemetry-cache.json", "update-state.json", "update-check.json", "update.lock", "update-lock.guard",
    ".stats-ledger.lock", ".workbench-config.lock", "model-probes.json", ".model-probes.lock",
    "cli-install-state.json", ".cli-install.lock", "active-scope.json",
})

def _data_path_is_link(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )

def _can_claim_data_dir(data_dir: Path) -> bool:
    if _data_path_is_link(data_dir):
        return False
    if not data_dir.exists():
        return True
    entries = list(data_dir.iterdir())
    if not entries:
        return True
    receipt = data_dir / codex_catalog.DATA_RECEIPT_FILENAME
    if _data_path_is_link(receipt):
        return False
    if codex_catalog._valid_data_receipt(codex_catalog._read_json_object(receipt, reject_symlink=True)):
        return True
    # 只允许默认目录迁移没有收据的旧版插件数据，自定义路径即使文件同名也不能自动认领。
    default_dir = Path.home() / ".gemini" / "antigravity" / "plugin_data" / "agy-codex"
    return data_dir.resolve() == default_dir.resolve() and all(
        not _data_path_is_link(entry) and (
            (entry.name in _LEGACY_DATA_DIRS and entry.is_dir())
            or (entry.name in _LEGACY_DATA_FILES and entry.is_file())
        ) for entry in entries
    )


# Route calls through the facade when tests patch its helper.
_local_data_path_is_link = _data_path_is_link
def _data_path_is_link(path: Path) -> bool:
    module = _mcp()
    patched = getattr(module, "_data_path_is_link", None) if module is not None else None
    if patched is not None and patched is not _data_path_is_link:
        return bool(patched(path))
    return _local_data_path_is_link(path)
