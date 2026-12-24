"""Per-data-directory task owner and OS-ACL local IPC control plane.

MCP and Sidecar are clients. Neither a client connection nor UI attachment owns
an AppServerClient, a pool lease, or a run. The on-disk journal is not a retry
queue: an intent without a committed reply is ambiguous, not safe to resend.
"""
from __future__ import annotations

import argparse
import copy
import errno
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import codex_catalog
import codex_broker_telemetry
import codex_handoff
import codex_recovery
import codex_run
import codex_workbench_config
import run_capacity
from codex_process import child_process_env
from codex_pulse import Pulse, STALL_SECONDS
from codex_version import SERVER_VERSION
import codex_telemetry
from cancel_reason import cancel_message, cancel_reason_code, normalize_cancel_actor, sanitize_cancel_reason
from codex_app_server_client import (
    AppServerClient,
    AppServerError,
    AppServerPool,
    _env_secret_values,
    redact_diagnostic_text,
    windows_no_window_popen_kwargs,
)

__all__ = [
    "BrokerSingletonLock", "GroupControlLedger", "RuntimeBroker", "RuntimeBrokerServer", "RuntimeBrokerClient",
    "start_or_connect_broker", "SERVER_VERSION", "STARTUP_COMMIT", "MAX_IPC_REQUEST_BYTES", "MAX_IPC_RESPONSE_BYTES",
    "CONTROL_DIR", "LOCK_FILE", "EPOCH_FILE", "BROKER_INFO_FILE", "TOKEN_FILE", "IPC_SOCKET_FILE",
    "_TOKEN", "_METADATA", "_IPC_SOCKET", "_IPC_TRANSPORT", "_TERMINAL", "_FILE_FLAGS", "_MAX_IPC_BODY",
    "_MAX_IPC_RESPONSE_BODY", "_MAX_WAIT", "_MAX_FINAL_BYTES", "_MAX_HANDOFF_BYTES", "_ACTIVE_REMOTE", "_END_REMOTE",
    "_ID", "_ACTIVITY_NOTIFICATIONS", "PLUGIN_ROOT", "_disk_install_identity", "_sanitize_control_preview",
    "_identifier", "_directory", "_regular", "_verified_fd", "_read", "_windows_private_file", "_atomic_write",
    "_json", "_append_broker_log", "_format_exc_diagnostic", "_configured_max_clients", "_QuestionRPC", "_Run",
    "_OPERATIONS", "_encode_frame", "_read_exact_socket", "_win_ipc_api", "_win_owner_sd", "_win_pipe_read_exact",
    "_win_pipe_write_all", "_win_pipe_call", "_unix_socket_call", "_WinNamedPipeServer", "_UnixSocketIPCServer",
    "_WIN_PIPE_RE", "_not_json",
    "is_broker_pid_alive", "cleanup_stale_broker_metadata", "broker_metadata_status",
]

from broker_storage import (
    CONTROL_DIR, LOCK_FILE, EPOCH_FILE, BROKER_INFO_FILE, TOKEN_FILE, IPC_SOCKET_FILE,
    _TOKEN, _METADATA, _IPC_SOCKET, _IPC_TRANSPORT, _FILE_FLAGS, PLUGIN_ROOT, STARTUP_COMMIT,
    _disk_install_identity, _sanitize_control_preview, _identifier, _directory, _regular, _verified_fd,
    _read, _windows_private_file, _atomic_write, _json, _append_broker_log, _format_exc_diagnostic,
    _ID,
    BrokerSingletonLock, GroupControlLedger,
    is_broker_pid_alive, cleanup_stale_broker_metadata, broker_metadata_status,
)
from broker_ipc import (
    MAX_IPC_REQUEST_BYTES, MAX_IPC_RESPONSE_BYTES, _MAX_IPC_BODY, _MAX_IPC_RESPONSE_BODY,
    _OPERATIONS, _encode_frame, _read_exact_socket, _win_ipc_api, _win_owner_sd, _win_pipe_read_exact,
    _win_pipe_write_all, _win_pipe_call, _unix_socket_call, _WinNamedPipeServer, _UnixSocketIPCServer,
    RuntimeBrokerServer, RuntimeBrokerClient, _WIN_PIPE_RE, _not_json,
)

_TERMINAL = codex_recovery.TERMINAL_RUN_STATUSES
_MAX_WAIT = 300.0
_MAX_FINAL_BYTES = 64 * 1024
_MAX_HANDOFF_BYTES = 20 * 1024 * 1024
_ACTIVE_REMOTE = {"inProgress", "running"}
_END_REMOTE = {"completed": "done", "failed": "error", "interrupted": "cancelled", "cancelled": "cancelled"}
_CONTEXT_NOTIFICATIONS = {"turn/started", "turn/context", "turn_context", "codex/event/turn_context"}
_ACTIVITY_NOTIFICATIONS = frozenset({
    *_CONTEXT_NOTIFICATIONS,
    "turn/completed", "turn/diff/updated", "thread/status/changed", "turn/plan/updated",
    "thread/tokenUsage/updated", "codex/event/token_count", "error.willRetry", "item/started", "item/completed",
    "item/agentMessage/delta", "item/plan/delta", "item/commandExecution/outputDelta", "item/fileChange/outputDelta",
    "item/reasoning/summaryTextDelta", "item/reasoning/textDelta",
})

# A reply token is token_urlsafe(24); its value may be pasted without a field name.
_CONTROL_OPAQUE_TOKEN = re.compile(r"[A-Za-z0-9_-]{32,}")
_CONTROL_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
_CONTROL_PATH_PREFIX = r"(?:file:(?=[\\/])|[a-z]:[\\/]|[\\/]{2}|/|~[\\/]|\\(?=[^\s\\]))"
_CONTROL_ABSOLUTE_PATH = re.compile(
    rf"""
    "{_CONTROL_PATH_PREFIX}[^"\r\n]*" | '{_CONTROL_PATH_PREFIX}[^'\r\n]*'
    | (?:(?<![\w:/\\]){_CONTROL_PATH_PREFIX}|(?<=:)/(?!/))[^\s<>"'`|]*
    """,
    re.IGNORECASE | re.VERBOSE,
)


def _redact_opaque_token(match: re.Match[str]) -> str:
    token = match.group(0)
    if _CONTROL_UUID_RE.fullmatch(token) or token.islower() or token.isupper():
        return token
    if any(ch.isdigit() for ch in token) and any(ch.islower() for ch in token) and any(ch.isupper() for ch in token):
        return "<redacted>"
    return token


def _redact_control_activity_text(text: str, *, secrets: Sequence[str] = (),
                                  paths: Sequence[str] = (), limit: int = 2048) -> str:
    if not isinstance(text, str):
        return ""
    # Remove known references before generic path matching, including unquoted names with spaces.
    text = text.replace("\x00", "")
    variants = {variant for path in paths if path for variant in
                (path, path.replace("\\", "/"), path.replace("/", "\\"))}
    for path in sorted(variants, key=len, reverse=True):
        text = text.replace(path, "<path>")
    # Scrub secrets before removing paths so a secret that contains path separators is not split.
    text = redact_diagnostic_text(text, secrets, limit=len(text) * 10 + 64)
    text = _CONTROL_ABSOLUTE_PATH.sub("<path>", text)
    text = _CONTROL_OPAQUE_TOKEN.sub(_redact_opaque_token, text)
    return text if len(text) <= limit else text[:limit - 3] + "..."


def _control_attachment_labels(paths: Sequence[str], *, secrets: Sequence[str] = ()) -> list[str]:
    labels = []
    for path in paths[:8]:
        if not isinstance(path, str):
            continue
        prefix, _, label = path.rpartition(":")
        if prefix != "artifact" or not re.fullmatch(r"[A-Za-z0-9_.-]+", label):
            prefix = ""
            label = path.replace("\\", "/").rsplit("/", 1)[-1].rsplit(":", 1)[-1]
        # Redact before splitting too: a known secret may contain separators.
        if any(secret and secret in path for secret in secrets):
            label, prefix = "<redacted>", ""
        label = _redact_control_activity_text(label, secrets=secrets, limit=111 if prefix else 120)
        if label and label not in (".", ".."):
            labels.append(f"artifact:{label}" if prefix and re.fullmatch(r"[A-Za-z0-9_.-]+", label) else label)
    return labels


@dataclass
class _QuestionRPC:
    rpc_id: int | str
    questions: dict[str, dict[str, Any]]
    expires: float
    deadline_at: float
    answers: dict[str, str] = field(default_factory=dict)
    state: str = "pending"
    timer: threading.Timer | None = None

@dataclass
class _Run:
    record: dict[str, Any]
    client: AppServerClient | None = None
    pool_key: tuple[Any, ...] | None = None
    cwd: Path | None = None
    run_dir: Path | None = None
    artifact_registry: Mapping[str, Path] | None = None
    transport: str = "lost"
    telemetry: dict[str, Any] = field(default_factory=dict)
    questions: dict[str, _QuestionRPC] = field(default_factory=dict)
    leased: bool = False
    structured: bool = False
    lenient_handoff: bool = False
    worktree: Mapping[str, str] | None = None
    timeout_timer: threading.Timer | None = None
    timeout_sec: int = 0
    idle_timeout_sec: int = 0
    started_monotonic: float = field(default_factory=time.monotonic)
    last_notification: float = field(default_factory=time.monotonic)
    starter_active: bool = False
    interrupt_in_flight: bool = False
    prior_turn_ids: frozenset[str] = field(default_factory=frozenset)
    completing: bool = False
    reconciling: bool = False
    control_inflight: int | None = None
    cancel_requested: bool = False
    last_activity_at: float = field(default_factory=time.time)
    pulse: Pulse = field(default_factory=Pulse)
    completed_commands: int = 0
    in_flight_command: str | None = None
    completed_command_ids: set[str] = field(default_factory=set)
    command_events: list[dict[str, Any]] = field(default_factory=list)
    last_anon_cmd_sig: tuple[str, str] | None = None
    activity_events: list[dict[str, Any]] = field(default_factory=list)
    saw_reasoning: bool = False
    observed: dict[str, str] = field(default_factory=dict)
    env_secrets: tuple[str, ...] = ()

def _configured_max_clients(data_dir: Path, fallback: int = 5) -> int:
    try:
        cfg = codex_catalog.load_workbench_config(data_dir)
        raw = int((cfg.get("mapping") or {}).get("max_concurrent_runs", fallback))
        return max(fallback, min(20, raw))
    except Exception:
        return fallback


def _is_active_writer_conflict(exc: BaseException) -> bool:
    return isinstance(exc, AppServerError) and "already has an active writer" in str(exc).lower()


class RuntimeBroker:
    """Manage one active head per group, with independent transports between groups."""

    def __init__(self, data_dir: Path | str, *, client_factory: Callable[..., AppServerClient] = AppServerClient,
                 pool: AppServerPool | None = None, question_timeout: float = 120.0,
                 max_clients: int | None = None) -> None:
        if not 0 < question_timeout < math.inf:
            raise ValueError("invalid question timeout")
        self.owner = BrokerSingletonLock(data_dir)
        if not self.owner.acquire():
            raise RuntimeError("broker already owned")
        self.data_dir = self.owner.data_dir
        self._pool_owned = pool is None and max_clients is None
        resolved_max = max_clients if max_clients is not None else _configured_max_clients(self.data_dir)
        self.pool = pool if pool is not None else AppServerPool(max_clients=resolved_max, client_factory=client_factory)
        self._require_private_home = self.pool.client_factory is AppServerClient
        self.question_timeout = question_timeout
        self.ui_attached = False
        self._publish_ui: Callable[[bool], None] | None = None
        self._table_lock = threading.RLock()
        self._changed = threading.Condition()
        self._generation = 0
        self._closing = False
        self._groups: dict[str, GroupControlLedger] = {}
        self._runs: dict[str, _Run] = {}
        self._forgetting: set[str] = set()
        self._key_owners: dict[tuple[Any, ...], str] = {}
        try:
            folder = _directory(self.data_dir / "broker-control", create=True, private=True)
            for path in folder.glob("*.json"):
                try:
                    self._restore_group(path.stem)
                except (OSError, ValueError, TypeError, KeyError, RecursionError, OverflowError):
                    # 一个坏账本不能阻塞无关组启动，也不能把坏文件当作空组覆盖。
                    continue
        except BaseException:
            self.owner.release()
            raise

    def _restore_group(self, group_id: str) -> None:
        if group_id.casefold() in self._groups:
            raise ValueError("aliased broker group identifier")
        group = GroupControlLedger(self.data_dir, group_id)
        restored: dict[str, _Run] = {}
        history: dict[str, set[str]] = {}
        for key, record in group._state["runs"].items():
            if (not isinstance(record, dict) or record.get("group_id") != group_id or record.get("run_id") != key
                    or record.get("status") not in (*_TERMINAL, "starting", "running", "interrupting")
                    or any(record.get(k) is not None and not isinstance(record[k], str) for k in ("thread_id", "turn_id"))
                    or (record["status"] in ("running", "interrupting")
                        and not all((record.get(k) or "").strip() for k in ("thread_id", "turn_id")))
                    or any(type(record.get(k, 0)) is not int or record.get(k, 0) < 0
                           for k in ("batch_seq", "staged_bytes", "completed_commands", "guidance_seq"))):
                raise ValueError("invalid journaled run")
            run_key = _identifier(key).casefold()
            if run_key in self._runs or run_key in restored:
                raise ValueError("duplicate journaled run identifier")
            prior = record.get("prior_turn_ids", [])
            if not isinstance(prior, list) or not all(isinstance(t, str) and t.strip() for t in prior):
                raise ValueError("invalid historical turns")
            actor = record.get("cancel_actor")
            if actor is not None:
                normalize_cancel_actor(actor)
            raw_cwd, raw_dir, raw_wt = record.get("cwd"), record.get("run_dir"), record.get("worktree")
            run = _Run(dict(record), prior_turn_ids=frozenset(prior),
                       cancel_requested=record["status"] == "starting" and actor is not None,
                       cwd=Path(raw_cwd) if isinstance(raw_cwd, str) and raw_cwd else None,
                       run_dir=Path(raw_dir) if isinstance(raw_dir, str) and raw_dir else None,
                       worktree=dict(raw_wt) if isinstance(raw_wt, Mapping) else None,
                       structured=bool(record.get("structured")), lenient_handoff=bool(record.get("lenient_handoff")))
            run.pulse.guidance_seq = record.get("guidance_seq", 0)
            if isinstance(record.get("pulse"), dict) and record["status"] not in _TERMINAL:
                run.pulse.restore(record["pulse"])
                run.last_activity_at = run.pulse.last_activity_at or run.last_activity_at
                run.record["pulse"] = run.pulse.snapshot()
            self._observe(run, record.get("observed"))
            restored[run_key] = run
            if record.get("thread_id") and record.get("turn_id"):
                history.setdefault(record["thread_id"], set()).add(record["turn_id"])
        for run in restored.values():
            if run.record["status"] != "starting":
                continue
            # 旧账本未保存 thread/resume 返回的历史列表，至少排除本组已记账的轮次。
            if not run.record.get("turn_id"):
                run.prior_turn_ids = run.prior_turn_ids.union(history.get(run.record.get("thread_id"), ()))
            # 已经取得独占锁，旧进程不可能再交付无 thread_id 的启动请求。
            if not (run.record.get("thread_id") or "").strip() or run.cancel_requested:
                self._save_run(group, run, status="cancelled" if run.cancel_requested else "error",
                               reason_code=cancel_reason_code(run.record["cancel_actor"]) if run.cancel_requested else "delivery_unknown",
                               finished_at=time.time())
        self._groups[group_id.casefold()] = group
        self._runs.update(restored)

    @staticmethod
    def _observe(run: _Run, *sources: Any) -> None:
        # 只采信服务端回包或本轮上下文；不能把请求配置冒充为实测结果。
        for source in sources:
            if not isinstance(source, Mapping):
                continue
            for key, names in (("model", ("model",)),
                               ("effort", ("effort", "reasoningEffort", "reasoning_effort", "model_reasoning_effort"))):
                for name in names:
                    value = source.get(name)
                    if isinstance(value, str) and value.strip():
                        run.observed[key] = redact_diagnostic_text(value.strip(), run.env_secrets, limit=160)
                        break

    @staticmethod
    def _fresh_turn(run: _Run, turn_id: Any) -> bool:
        return isinstance(turn_id, str) and bool(turn_id.strip()) and turn_id not in run.prior_turn_ids

    def _group(self, group_id: str) -> GroupControlLedger:
        key = _identifier(group_id).casefold()
        with self._table_lock:
            group = self._groups.get(key)
            if group is None:
                group = self._groups[key] = GroupControlLedger(self.data_dir, group_id)
            elif group.group_id != group_id:
                raise ValueError("aliased broker group identifier")
            return group

    @contextmanager
    def _locked_start_group(self, group_id: str) -> Iterator[GroupControlLedger]:
        key = group_id.casefold()
        while True:
            group = self._group(group_id)
            with group.lock:
                # 同组前一个请求被拒后，等待者必须重新取得当前组锁。
                if not group._state["runs"]:
                    with self._table_lock:
                        if self._groups.get(key) is not group:
                            continue
                try:
                    yield group
                finally:
                    if not group._state["runs"]:
                        with self._table_lock:
                            self._groups.pop(key, None)
                return

    def _run(self, run_id: str) -> _Run | None:
        if not isinstance(run_id, str):
            return None
        with self._table_lock:
            run = self._runs.get(run_id.casefold())
            return run if run and run.record["run_id"] == run_id else None

    def _notify(self) -> None:
        with self._changed:
            self._generation += 1
            self._changed.notify_all()

    def _refresh_pulse(self, group: GroupControlLedger, run: _Run, *, previous_failures: int = 0) -> None:
        """Under group.lock, sample time as well as events; no per-run polling thread."""
        pulse = run.pulse
        status = run.record["status"]
        previous_health = pulse.health
        advanced = pulse.refresh(status, run.last_activity_at, time.time())
        if status != "running" or not pulse.guidance_seq or self._closing or run.completing:
            return
        # 仅在升级或解除时保存有界快照。流式增量不写账本，控制游标也不因脉搏前进。
        recovered = previous_health != pulse.health or previous_failures >= 3 > pulse.consecutive_command_failures
        if not advanced and not recovered:
            return
        if self._run(run.record["run_id"]) is not run:
            return
        try:
            self._save_run(group, run, pulse=pulse.snapshot(),
                           completed_commands=max(run.completed_commands, run.record.get("completed_commands", 0)))
        except (OSError, ValueError):
            # 只读等待不依赖磁盘可写。即使快照无法保存，也要唤醒已入睡的等待者。
            self._notify()

    def active_models(self) -> dict[str, str | None]:
        # 准入只认启动时的有效模型，不能用服务端回报或遥测覆盖它。
        with self._table_lock:
            return {
                run.record["run_id"]: codex_catalog._clean_optional_str(run.record.get("effective_model"))
                for run in self._runs.values()
                if run.record.get("status") in run_capacity.ACTIVE or run.completing
            }

    def active_run_count(self) -> int:
        return len(self.active_models())

    def slot_counts(self) -> dict[str, Any]:
        # 仅做轻量观测，不在表锁中获取组锁或触发对账。断连和启动/中断计数可重叠。
        now = time.time()
        starting = lost = interrupting = oldest = 0
        with self._table_lock:
            active = self.active_models()
            for run_id in active:
                run = self._runs[run_id.casefold()]
                record = run.record
                status = record.get("status")
                starting += status == "starting"
                interrupting += status == "interrupting"
                # 启动 RPC 在途时还未绑定 transport，并非失联。
                lost += run.transport == "lost" and not run.starter_active
                started = record.get("started_at")
                if type(started) in (int, float) and 0 < started <= now:
                    oldest = max(oldest, int(now - started))
        return {"active_runs": len(active), "active_models": active,
                "starting": starting, "lost": lost, "interrupting": interrupting,
                "oldest_active_age_sec": oldest, "lease_count": self.pool.lease_count()}

    def has_pending_control_intent(self) -> bool:
        with self._table_lock:
            groups = list(self._groups.values())
        for group in groups:
            with group.lock:
                if any(entry.get("pending_intent") is True for entry in group._state.get("receipts", {}).values()):
                    return True
        return False

    def _sync_terminal_state_file(self, run: _Run) -> None:
        """Best-effort atomic writeback of terminal broker fields to runs/<id>/state.json."""
        record = run.record
        status = record.get("status")
        run_id = record.get("run_id")
        if status not in _TERMINAL or not isinstance(run_id, str) or not run_id:
            return
        try:
            runs_dir = self.data_dir / "runs"
            verified_dir = codex_telemetry.verified_run_directory(runs_dir, run_id)
            if verified_dir is None:
                return
            state_path = verified_dir / "state.json"
            if not codex_telemetry._regular_path(state_path, stat.S_ISREG):
                return
            with codex_run.run_state_lock(state_path):
                raw = codex_catalog._read_json_object(state_path, reject_symlink=True)
                if not raw or raw.get("backend") != "broker":
                    return
                if raw.get("status") in _TERMINAL and raw.get("finished_at") is not None:
                    return
                now = time.time()
                finished_at = record.get("finished_at")
                if type(finished_at) not in (int, float) or not math.isfinite(finished_at) or finished_at <= 0:
                    finished_at = now
                result = record.get("result")
                diag = codex_catalog._clean_optional_str(record.get("diagnostic_output"))
                handoff_reason = record.get("handoff_failure_reason")
                raw_last_msg = record.get("last_agent_message")
                exit_code = 0 if status in ("done", "partial", "blocked") else raw.get("exit_code")
                if status == "error":
                    err_text = (
                        codex_run.truncate_text(diag, 400) if diag
                        else (record.get("reason_code") or "Codex turn failed.")
                    )
                elif status == "cancelled":
                    err_text = record.get("error") or cancel_message(record.get("reason_code"), record.get("cancel_reason"))
                else:
                    err_text = None
                raw.update(
                    status=status,
                    ok=(status == "done"),
                    finished_at=finished_at,
                    updated_at=now,
                    in_flight_command=None,
                    remaining_timeout_sec=None,
                    result=result,
                    reverse_handoff=record.get("reverse_handoff"),
                    handoff_failure_reason=handoff_reason,
                    diagnostic_output=diag or raw.get("diagnostic_output"),
                    exit_code=exit_code,
                    error=err_text,
                    reason_code=record.get("reason_code"),
                )
                if run.observed:
                    raw["observed"] = {**(raw.get("observed") or {}), **run.observed}
                if status == "cancelled":
                    raw.update(cancel_actor=record.get("cancel_actor"), cancel_reason=record.get("cancel_reason"))
                if status == "done":
                    raw["live_phase"] = "completed"
                if record.get("thread_id") and not raw.get("session_id"):
                    raw["session_id"] = record["thread_id"]
                broker_cmds = record.get("completed_commands")
                if type(broker_cmds) is int and broker_cmds >= 0:
                    raw["completed_commands"] = max(int(raw.get("completed_commands") or 0), broker_cmds)
                started_at = raw.get("started_at")
                if type(started_at) in (int, float) and math.isfinite(started_at) and 0 < started_at <= finished_at:
                    dur = round(max(0.0, float(finished_at) - float(started_at)), 2)
                    raw["duration_sec"] = dur
                    raw["elapsed_sec"] = dur
                if isinstance(result, dict) and result.get("summary"):
                    raw["work_digest"] = codex_run.truncate_text(str(result["summary"]), 120)
                if (handoff_reason in ("missing_structured_handoff", "incomplete_structured_handoff",
                                       "malformed_structured_handoff", "invalid_structured_handoff")
                        and result is None and exit_code in (0, None)
                        and isinstance(raw_last_msg, str) and raw_last_msg.strip()):
                    raw["last_agent_message"] = redact_diagnostic_text(raw_last_msg, run.env_secrets, limit=16000)
                codex_catalog.atomic_write_text(state_path, json.dumps(raw, ensure_ascii=False, indent=2) + "\n")
        except (OSError, ValueError, TypeError):
            pass

    def _save_run(self, group: GroupControlLedger, run: _Run, *, head: bool = False, **changes: Any) -> None:
        next_record = {**run.record, **changes}
        if next_record.get("status") in _TERMINAL:
            # 历史集合只用于启动歧义消除，终态不重复存储每一轮的完整历史。
            next_record.pop("prior_turn_ids", None)
            next_record.pop("pulse", None)
            if run.pulse.guidance_seq:
                next_record["guidance_seq"] = run.pulse.guidance_seq
        if run.observed:
            next_record["observed"] = dict(run.observed)
        if changes.get("status") == "cancelled":
            actor = next_record.get("cancel_actor") or "system"
            code = changes.get("reason_code") or cancel_reason_code(actor)
            detail = next_record.get("cancel_reason")
            # 启动前终止、断连收敛和远端主动中断没有本地 RPC 回执，需要在这里记审计。
            if run.cancel_requested or not next_record.get("cancel_actor") or code == "transport_lost":
                group.append_event(actor, "interrupt", "accepted", code, run_id=next_record["run_id"],
                                   turn_id=next_record.get("turn_id"), prompt_preview=(detail or "")[:240])
                run.cancel_requested = False
            next_record.update(cancel_actor=actor, reason_code=code, error=cancel_message(code, detail))
        elif changes.get("status") in _TERMINAL and next_record.get("cancel_actor"):
            # 若自然完成先于中断，应保留事件审计，但不能给成功结果挂上取消归因。
            next_record.pop("cancel_actor", None)
            next_record.pop("cancel_reason", None)
            run.cancel_requested = False
        group.save_run(next_record, head=head)
        with self._table_lock:
            run.record = next_record
        if next_record.get("status") in _TERMINAL:
            self._sync_terminal_state_file(run)
            # 终态日志和持久化已完成，长寿命 Broker 不再需要保留明文。
            run.env_secrets = ()
            run.telemetry.pop("_agent_message", None)
            run.completed_command_ids.clear()
            run.last_anon_cmd_sig = None
            run.pulse.refresh(next_record["status"], run.last_activity_at, time.time())
            key = (next_record.get("thread_id"), next_record.get("turn_id"))
            getattr(run.client, "turn_diff_snapshots", {}).pop(key, None)
            snapshots = getattr(run.client, "notification_snapshots", {})
            diff = snapshots.get("turn/diff/updated")
            if diff and (diff.get("threadId"), diff.get("turnId")) == key:
                snapshots.pop("turn/diff/updated", None)
            # 中断 RPC 可能晚于终态返回；保留身份直到核对其回执，不能误报 delivery_unknown。
            if not run.interrupt_in_flight:
                run.client = None
        self._notify()

    def _release(self, run: _Run) -> None:
        if run.timeout_timer:
            run.timeout_timer.cancel()
            run.timeout_timer = None
        if run.leased:
            self.pool.release_lease(run.pool_key)
            run.leased = False

    def _view(self, group: GroupControlLedger, run: _Run) -> dict[str, Any]:
        self._refresh_pulse(group, run)
        record = run.record
        recovery = codex_recovery.compute_recovery_state(
            {**record, "session_id": record.get("thread_id")}, {"head_run_id": group.head_run_id}, None,
            authorized=True, worktree_intact=False, policy_matches=False,
            live_broker_attached=run.transport == "attached", active_turn_id=record.get("turn_id"),
            needs_reconcile=run.transport != "attached",
        )
        fields = ("run_id", "group_id", "thread_id", "turn_id", "status", "started_at", "finished_at", "reason_code")
        fields += ("result", "reverse_handoff", "handoff_failure_reason", "last_agent_message",
                   "diagnostic_output", "batch_seq", "staged_bytes", "error", "cancel_actor", "cancel_reason")
        return {**{key: copy.deepcopy(record.get(key)) for key in fields}, "transport": run.transport,
                "control_seq": group.control_seq, "recovery": recovery, "pending_questions": self._pending(run),
                **run.pulse.snapshot(),
                "ephemeral": bool(record.get("ephemeral", False)),
                "live_phase": codex_broker_telemetry.compute_live_phase(
                    record.get("status", ""), in_flight_command=run.in_flight_command,
                    completed_commands=run.completed_commands, saw_reasoning=run.saw_reasoning,
                    saw_any_event=bool(run.pulse.latest_event or run.activity_events or run.command_events)),
                "observed": {"model": None, "effort": None, **run.observed},
                "completed_commands": max(run.completed_commands, int(record.get("completed_commands") or 0)),
                "in_flight_command": run.in_flight_command}

    def get_run(self, run_id: str) -> dict[str, Any]:
        run = self._run(run_id)
        if run is None:
            return {"run_id": run_id, "reason_code": "run_not_found"}
        group = self._group(run.record["group_id"])
        with group.lock:
            telemetry = {name: value for name, value in run.telemetry.items() if not name.startswith("_")}
            return {**self._view(group, run), "telemetry": copy.deepcopy(telemetry)}

    def start_managed_turn(self, group_id: str, *, run_id: str, cwd: Path | str, prompt: str = "",
                           cmd: Sequence[str] = (), env: Mapping[str, str] | None = None,
                           pool_key: Sequence[Any] | None = None, thread_id: str | None = None,
                           input_items: list[dict[str, Any]] | None = None,
                           thread_options: Mapping[str, Any] | None = None, turn_options: Mapping[str, Any] | None = None,
                           run_dir: Path | str | None = None,
                           fork_from_thread_id: str | None = None, fork_last_turn_id: str | None = None,
                           initial_handoff_batch_seq: int = 0, initial_handoff_bytes: int = 0,
                           worktree: Mapping[str, str] | None = None, timeout_sec: int = 0,
                           idle_timeout_sec: int = 0, artifact_registry: Mapping[str, Path] | None = None,
                           lenient_handoff: bool = False) -> dict[str, Any]:
        """Start a turn once, never holding the group lock across app-server RPCs."""
        if (type(initial_handoff_batch_seq) is not int or initial_handoff_batch_seq < 0
                or type(initial_handoff_bytes) is not int or not 0 <= initial_handoff_bytes <= _MAX_HANDOFF_BYTES
                or (initial_handoff_bytes and not initial_handoff_batch_seq)):
            raise ValueError("invalid initial handoff counters")
        if (fork_from_thread_id is not None and (thread_id is not None or not isinstance(fork_from_thread_id, str)
                                                or not fork_from_thread_id.strip())
                or fork_last_turn_id is not None and (fork_from_thread_id is None or not isinstance(fork_last_turn_id, str)
                                                     or not fork_last_turn_id.strip())):
            raise ValueError("invalid fork source")
        if any(type(value) is not int or not 0 <= value <= sys.maxsize for value in (timeout_sec, idle_timeout_sec)):
            raise ValueError("invalid turn timeout")
        run_key = _identifier(run_id).casefold()
        _identifier(group_id)
        workdir = _directory(Path(cwd))
        if not workdir.is_dir():
            raise ValueError("invalid working directory")
        staged = _directory(Path(run_dir) if run_dir is not None else self.data_dir / "runs" / run_id)
        launch_env = child_process_env(env)
        env_secrets = _env_secret_values(launch_env)
        if pool_key is None:
            generation = hashlib.sha256(_json(launch_env).encode()).hexdigest()
            policy = hashlib.sha256(_json([list(cmd), str(workdir)]).encode()).hexdigest()
            key = ("default", generation, policy, "unknown", group_id)
        else:
            key = tuple(pool_key)
        if len(key) != 5:
            raise ValueError("invalid app-server pool key")
        thread_params, turn_params = dict(thread_options or {}), dict(turn_options or {})
        ephemeral = bool(thread_params.get("ephemeral", False))
        if ephemeral and (fork_from_thread_id or thread_id):
            raise ValueError("ephemeral threads cannot fork or resume an existing thread")
        inputs = input_items if input_items is not None else AppServerClient.build_user_inputs(prompt)
        model = (codex_catalog._clean_optional_str(turn_params.get("model"))
                 or codex_catalog._clean_optional_str(thread_params.get("model")))
        cfg = codex_catalog.load_workbench_config(self.data_dir)
        limited = model is not None and any(
            run_capacity.model_key(slug) == model.casefold()
            for slug in codex_workbench_config.model_concurrency_limits(cfg)
        )
        with ExitStack() as admission:
            if limited:
                # 与管理器登记 exec 使用同一把文件锁。先锁文件再读磁盘，之后才取组锁和表锁；
                # 不让双方都在对方登记前看到空槽，也不在等待文件锁时阻塞管理器的 ping。
                admission.enter_context(codex_run.run_state_lock(
                    self.data_dir / "thread-groups.json", lock_name=".thread-groups.lock",
                ))
                # 等待登记锁时，其他窗口可能已经调整了该模型的上限。
                cfg = codex_catalog.load_workbench_config(self.data_dir)
                external = run_capacity.disk_active_models(self.data_dir, broker_known=True)
                external.pop(run_id, None)  # 管理器已经为本次启动写入 pending_launch。
            group = admission.enter_context(self._locked_start_group(group_id))
            if self._closing:
                return {"run_id": run_id, "reason_code": "broker_closing"}
            existing = self._run(run_id)
            if existing is not None:
                if existing.record["group_id"] != group_id:
                    return {"run_id": run_id, "reason_code": "run_id_conflict"}
                return self._view(group, existing)
            previous = self._run(group.head_run_id) if group.head_run_id else None
            if previous and previous.record["status"] not in _TERMINAL:
                return {"run_id": run_id, "reason_code": "group_active"}
            if self._require_private_home:
                try:
                    home = _directory(Path(launch_env["CODEX_HOME"]))
                    expected = _directory(codex_catalog.get_private_codex_home_by_id(self.data_dir, key[0]))
                    if home != expected:
                        raise ValueError("not the managed private home")
                    codex_catalog._read_private_home_receipt(home, key[0])
                except (KeyError, ValueError, OSError):
                    return {"run_id": run_id, "reason_code": "private_home_required"}
                if not cmd or isinstance(cmd, (str, bytes)):
                    return {"run_id": run_id, "reason_code": "invalid_launch"}
            run = _Run({"group_id": group_id, "run_id": run_id, "status": "starting", "thread_id": None,
                        "turn_id": None, "effective_model": model, "started_at": time.time(),
                        "batch_seq": initial_handoff_batch_seq,
                        "staged_bytes": initial_handoff_bytes, "cwd": str(workdir), "run_dir": str(staged),
                        "worktree": dict(worktree) if worktree else None,
                        "structured": turn_params.get("output_schema") is not None,
                        "lenient_handoff": bool(lenient_handoff), "ephemeral": ephemeral},
                       pool_key=key, cwd=workdir, run_dir=staged,
                       worktree=dict(worktree) if worktree else None,
                       artifact_registry=dict(artifact_registry or {}), structured=turn_params.get("output_schema") is not None,
                       lenient_handoff=bool(lenient_handoff), timeout_sec=timeout_sec,
                       idle_timeout_sec=idle_timeout_sec, starter_active=True, env_secrets=env_secrets)
            run.last_activity_at = run.record["started_at"]
            run.pulse.last_activity_at = run.last_activity_at
            with self._table_lock:
                if self._closing:
                    return {"run_id": run_id, "reason_code": "broker_closing"}
                if group_id.casefold() in self._forgetting or self._groups.get(group_id.casefold()) is not group:
                    return {"run_id": run_id, "reason_code": "group_active"}
                if run_key in self._runs:
                    return {"run_id": run_id, "reason_code": "run_id_conflict"}
                if self._key_owners.get(key, group_id) != group_id:
                    return {"run_id": run_id, "reason_code": "pool_key_conflict"}
                if limited:
                    # 本机账本优先，包括快照后已经终态的轮次。检查和登记共享同一临界区。
                    active = {rid: slug for rid, slug in external.items() if rid.casefold() not in self._runs}
                    active.update(self.active_models())
                    run_capacity.enforce_capacity(cfg, model, active, check_global=False)
                group.save_run(run.record, head=True)
                self._key_owners[key] = group_id
                self._runs[run_key] = run
        self._notify()

        def owns_start() -> bool:
            return (run.starter_active and not self._closing and self._run(run_id) is run
                    and group.head_run_id == run_id and run.record["status"] == "starting" and not run.completing)

        def bound(target: AppServerClient | None) -> bool:
            return target is not None and run.client is target and self.pool._client_alive(target)

        def acquire_client() -> AppServerClient:
            binding: dict[str, AppServerClient] = {}
            client = self.pool.get_or_create(
                key, cmd=cmd, cwd=workdir, env=launch_env, lease=True,
                on_notification=lambda method, params: self._on_notification(group, binding, method, params),
                on_question_pending=lambda rpc_id, params: self._on_question(group, binding, rpc_id, params),
                on_disconnect=lambda reason: self._on_disconnect(group, binding),
            )
            with group.lock:
                binding["client"] = client
                if not owns_start():
                    self.pool.release_lease(key)
                    raise AppServerError("run was cancelled during startup", reason_code="transport_lost")
                run.client = client
                run.leased = True
            return client

        def evict_idle_group_clients(*, exclude_key: tuple[Any, ...] | None = None) -> None:
            evict = getattr(self.pool, "evict_idle_for_group", None)
            if callable(evict):
                evicted = evict(group_id) if exclude_key is None else evict(group_id, exclude_key=exclude_key)
                with self._table_lock:
                    for old_key in evicted or ():
                        if old_key != key and self._key_owners.get(old_key) == group_id:
                            self._key_owners.pop(old_key, None)

        def cancel_before_turn() -> bool:
            if not owns_start():
                return True
            if run.cancel_requested:
                run.transport = "lost"
                self._save_run(group, run, status="cancelled", finished_at=time.time())
                self._release(run)
                run.client = None
                return True
            if not bound(client):
                raise AppServerError("client disconnected during startup", reason_code="transport_lost")
            return False

        sent_start = False
        pending_interrupt = None
        pending_complete: dict[str, Any] | None = None
        try:
            if self._pool_owned:
                self.pool.max_clients = max(self.pool.max_clients, run_capacity.global_limit(cfg))
            evict_idle_group_clients(exclude_key=key)
            client = acquire_client()
            if not getattr(client, "_broker_initialized", False):
                client.initialize()
                client._broker_initialized = True
            with group.lock:
                if cancel_before_turn():
                    return self._view(group, run)
            if fork_from_thread_id:
                if thread_params.get("sandbox") != "read-only":
                    raise ValueError("a fork requires the read-only sandbox")
                reply = client.thread_fork(fork_from_thread_id, last_turn_id=fork_last_turn_id,
                                           cwd=str(workdir), sandbox="read-only")
            elif thread_id:
                try:
                    reply = client.thread_resume(thread_id, cwd=str(workdir), **thread_params)
                except AppServerError as exc:
                    if not _is_active_writer_conflict(exc):
                        raise
                    with group.lock:
                        if cancel_before_turn():
                            return self._view(group, run)
                        self._release(run)
                        run.client = None
                    evict_key = getattr(self.pool, "evict_key", None)
                    if callable(evict_key):
                        evict_key(key, force=False)
                    evict_idle_group_clients()
                    time.sleep(0.05)
                    replacement = acquire_client()
                    if replacement is client:
                        raise AppServerError("active writer client could not be replaced", reason_code="pool_exhausted")
                    if not getattr(replacement, "_broker_initialized", False):
                        replacement.initialize()
                        replacement._broker_initialized = True
                    client = replacement
                    with group.lock:
                        if cancel_before_turn():
                            return self._view(group, run)
                    reply = client.thread_resume(thread_id, cwd=str(workdir), **thread_params)
            else:
                reply = client.thread_start(cwd=str(workdir), **thread_params)
            thread = reply.get("thread") if isinstance(reply, dict) else None
            actual_thread = thread.get("id") if isinstance(thread, dict) else None
            if (not isinstance(actual_thread, str) or not actual_thread.strip() or (thread_id and thread_id != actual_thread)
                    or actual_thread == fork_from_thread_id):
                raise AppServerError("thread identity unavailable", reason_code="thread_mismatch")
            with group.lock:
                if cancel_before_turn():
                    return self._view(group, run)
                self._observe(run, thread, reply)
                prior_ids = {
                    rec["turn_id"] for rec in group.runs()
                    if rec.get("thread_id") == actual_thread and isinstance(rec.get("turn_id"), str) and rec["turn_id"].strip()
                }
                for hist in thread.get("turns") or ():
                    if isinstance(hist, dict) and isinstance(hist.get("id"), str) and hist["id"].strip():
                        prior_ids.add(hist["id"])
                run.prior_turn_ids = frozenset(prior_ids)
                self._save_run(group, run, thread_id=actual_thread, prior_turn_ids=sorted(prior_ids))
                sent_start = True
            reply = client.turn_start(actual_thread, inputs, **turn_params)
            turn = reply.get("turn") if isinstance(reply, dict) else None
            with group.lock:
                if not owns_start():
                    return self._view(group, run)
                if not bound(client):
                    raise AppServerError("turn client disconnected", reason_code="transport_lost")
                if not isinstance(turn, dict) or not self._fresh_turn(run, turn.get("id")):
                    raise AppServerError("turn identity unavailable", reason_code="delivery_unknown")
                self._observe(run, reply)
                pending_complete, pending_interrupt = self._commit_started_turn(group, run, turn)

        except (AppServerError, OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
            reason = self._app_reason(exc)
            diag = _format_exc_diagnostic(exc, reason=reason, secrets=env_secrets)
            stderr_lines: list[str] = []
            with group.lock:
                diagnostic_client = run.client
            if diagnostic_client is not None and callable(getattr(diagnostic_client, "stderr_tail", None)):
                stderr_lines = diagnostic_client.stderr_tail(16)
                if not stderr_lines:
                    time.sleep(0.03)
                    stderr_lines = diagnostic_client.stderr_tail(16)
            _append_broker_log(
                run.run_dir,
                [f"[broker] start_managed_turn failed run={run_id}: {diag}",
                 *(f"[app-server stderr] {line}" for line in stderr_lines)],
                secrets=env_secrets,
            )
            with group.lock:
                if not owns_start():
                    return self._view(group, run)
                ambiguous = sent_start and reason in ("delivery_unknown", "transport_lost", "timeout")
                probe_client = client if ambiguous and bound(client) else None
            recovered = None
            if probe_client is not None:
                with suppress(AppServerError, OSError, ValueError, TypeError, KeyError):
                    recovered = self._read_latest_turn(run, client=probe_client)
            with group.lock:
                if not owns_start():
                    return self._view(group, run)
                if ambiguous:
                    if (bound(probe_client) and recovered and self._fresh_turn(run, recovered.get("id"))
                            and recovered.get("status") in (*_END_REMOTE, *_ACTIVE_REMOTE)):
                        pending_complete, pending_interrupt = self._commit_started_turn(group, run, recovered)
                    else:
                        run.transport = "lost"
                        if not bound(client):
                            self._release(run)
                            if getattr(run.client, "notifications_drained", True):
                                run.client = None
                        if run.cancel_requested and run.client is None:
                            self._save_run(group, run, status="cancelled", finished_at=time.time(),
                                           reason_code=run.record.get("reason_code"), diagnostic_output=diag)
                        else:
                            self._save_run(group, run, reason_code="delivery_unknown", diagnostic_output=diag)
                            if run.client is not None:
                                delay = min(15, timeout_sec) if timeout_sec else 15
                                run.timeout_timer = threading.Timer(delay, self._reconcile_ambiguous_start, args=(run_id,))
                                run.timeout_timer.daemon = True
                                run.timeout_timer.start()
                else:
                    status = "cancelled" if run.cancel_requested else "error"
                    self._save_run(group, run, status=status, reason_code=(None if run.cancel_requested else reason),
                                   diagnostic_output=diag, finished_at=time.time())
                    self._release(run)
                    run.client = None
        finally:
            with group.lock:
                run.starter_active = False
        if pending_interrupt is not None:
            return self.interrupt_turn(run_id, **pending_interrupt)
        if pending_complete is None:
            with group.lock:
                return self._view(group, run)
        reverse = self._resolve_completion(pending_complete)
        with group.lock:
            if run.record["status"] in _TERMINAL:
                return self._view(group, run)
            self._finish_complete(group, run, pending_complete, reverse)
            return self._view(group, run)

    def _commit_started_turn(self, group: GroupControlLedger, run: _Run, turn: dict[str, Any]
                             ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        # 直接回包和超时后读回必须在同一锁内提交，并保留启动期间的中断意图。
        run.transport = "attached"
        self._observe(run, turn)
        self._save_run(group, run, turn_id=turn["id"], status="running", reason_code=None)
        if turn.get("status") in _END_REMOTE:
            run.completing = True
            return self._prepare_complete(group, run, turn), None
        return None, self._after_turn_start(run)

    def _after_turn_start(self, run: _Run) -> dict[str, Any] | None:
        # 启动响应和对账找回的轮次走同一条路径：只在锁内取意图，锁外再发中断。
        if run.cancel_requested:
            return {"actor": run.record["cancel_actor"], "reason": run.record.get("cancel_reason")}
        self._arm_timeout(run)
        return None

    @staticmethod
    def _next_timeout(run: _Run) -> tuple[float, str]:
        hard = run.started_monotonic + run.timeout_sec if run.timeout_sec else math.inf
        idle = run.last_notification + run.idle_timeout_sec if run.idle_timeout_sec else math.inf
        return (idle, "idle_timeout") if idle < hard else (hard, "timeout")

    def _arm_timeout(self, run: _Run) -> None:
        if run.timeout_timer is not None:
            run.timeout_timer.cancel()
            run.timeout_timer = None
        deadline, _ = self._next_timeout(run)
        if not math.isfinite(deadline):
            return
        # 通知只更新单调时钟，不为每个流式增量创建线程；唤醒时再持锁校验期限和归属。
        delay = min(max(0.01, deadline - time.monotonic()), threading.TIMEOUT_MAX)
        run.timeout_timer = threading.Timer(delay, self._interrupt_turn, args=(run, "timeout", None),
                                            kwargs={"timer": True})
        run.timeout_timer.daemon = True
        run.timeout_timer.start()

    def _reconcile_ambiguous_start(self, run_id: str) -> None:
        run = self._run(run_id)
        if run is None:
            return
        group = self._group(run.record["group_id"])
        with group.lock:
            if (self._closing or run.completing or run.reconciling or group.head_run_id != run_id
                    or not run.record.get("thread_id") or run.record["status"] != "starting"
                    or run.record.get("turn_id") is not None):
                return
            client, thread_id, seq = run.client, run.record.get("thread_id"), group.control_seq
            snapshot = _Run(dict(run.record), client=client, prior_turn_ids=run.prior_turn_ids)
            run.reconciling = True

        def current(target: AppServerClient | None) -> bool:
            return self._matches_target(group, run, run_id=run_id, thread_id=thread_id, turn_id=None,
                                        client=target, status="starting", seq=seq)

        pending_complete = pending_interrupt = None
        turn = None
        try:
            if client is not None and self.pool._client_alive(client):
                with suppress(AppServerError, OSError):
                    turn = self._read_latest_turn(snapshot)
            with group.lock:
                if not current(client):
                    return
                if client is not None and not self.pool._client_alive(client):
                    if getattr(client, "notifications_drained", True) is False:
                        return
                    turn = None
                if turn and turn.get("status") in (*_END_REMOTE, *_ACTIVE_REMOTE):
                    pending_complete, pending_interrupt = self._commit_started_turn(group, run, turn)
                else:
                    turn = None
            if turn is None:
                # 关闭也会等待通知线程；保留原绑定直至队尾，让已到达的完成通知优先。
                if client is not None:
                    with suppress(Exception):
                        client.close()
                with group.lock:
                    # 本次 close 的断连回调可能已将原绑定清空，绝不能接管替换连接。
                    if (run.client is not None and run.client is not client) or not current(run.client):
                        return
                    if getattr(client, "notifications_drained", True) is False:
                        return
                    self._finalize_lost_run(group, run, reason_code="delivery_unknown")
        finally:
            with group.lock:
                run.reconciling = False
        if pending_interrupt is not None:
            self.interrupt_turn(run_id, **pending_interrupt)
        elif pending_complete is not None:
            reverse = self._resolve_completion(pending_complete)
            with group.lock:
                self._finish_complete(group, run, pending_complete, reverse)

    def _finalize_lost_run(self, group: GroupControlLedger, run: _Run, *, reason_code: str = "transport_lost",
                           cancel_actor: str | None = None, cancel_reason: str | None = None) -> None:
        run.in_flight_command = None
        run.last_activity_at = time.time()
        run.transport = "lost"
        self._close_questions(group, run, "question_disconnected")
        if run.record["status"] not in _TERMINAL:
            if run.cancel_requested:
                cancel_actor, cancel_reason = run.record["cancel_actor"], run.record.get("cancel_reason")
                reason_code = cancel_reason_code(cancel_actor)
            self._save_run(group, run, status="cancelled" if cancel_actor else "error", reason_code=reason_code,
                           cancel_actor=cancel_actor, cancel_reason=cancel_reason, finished_at=time.time())
        self._release(run)

    @staticmethod
    def _app_reason(exc: Exception) -> str:
        reason = exc.reason_code if isinstance(exc, AppServerError) else None
        known = {"delivery_unknown", "transport_lost", "timeout", "rpc_error", "spawn_failed", "thread_mismatch",
                 "turn_already_completed", "turn_mismatch", "no_active_turn", "pool_capacity", "pool_exhausted"}
        if reason in known:
            return "turn_already_completed" if reason == "no_active_turn" else reason
        return "transport_lost" if isinstance(exc, OSError) else "app_server_error"

    def _head_from(self, group: GroupControlLedger, binding: Mapping[str, AppServerClient]) -> _Run | None:
        run = self._run(group.head_run_id) if group.head_run_id else None
        return run if run and run.client is not None and run.client is binding.get("client") else None

    @staticmethod
    def _final_text(value: Any) -> str:
        return value[:_MAX_FINAL_BYTES + 1] if isinstance(value, str) else ""

    def _prepare_complete(self, group: GroupControlLedger, run: _Run, turn: dict[str, Any]) -> dict[str, Any]:
        self._observe(run, turn)
        status = _END_REMOTE.get(turn.get("status"), "error")
        reason = None
        final = None
        last = run.telemetry.get("_agent_message", "")
        snapshot = getattr(run.client, "notification_snapshots", {}).get("item/completed", {})
        if (snapshot.get("threadId") == run.record["thread_id"] and snapshot.get("turnId") == run.record["turn_id"]
                and snapshot.get("item", {}).get("type") == "agentMessage"):
            last = self._final_text(snapshot["item"].get("text"))
        for item in turn.get("items") or ():
            if isinstance(item, dict) and item.get("type") == "agentMessage":
                last = self._final_text(item.get("text"))
        encoded = last.encode("utf-8", errors="replace")
        if status == "done" and run.structured:
            if len(encoded) > _MAX_FINAL_BYTES:
                status, reason = "error", "handoff_too_large"
            else:
                try:
                    final, _, reason = codex_handoff.decode_structured_handoff(
                        "", last, exit_code=0, timed_out=False, cancelled=False,
                    )
                except (ValueError, TypeError, RecursionError):
                    reason = "invalid_structured_handoff"
                status = final["status"] if final else "error"
        elif status == "done":
            text = encoded[:_MAX_FINAL_BYTES].decode("utf-8", errors="ignore")
            decoded = None
            if run.lenient_handoff and len(encoded) <= _MAX_FINAL_BYTES and "{" in text:
                try:
                    candidate, _, decode_err = codex_handoff.decode_structured_handoff(
                        "", text, exit_code=0, timed_out=False, cancelled=False,
                    )
                    if candidate is not None and decode_err is None:
                        decoded = candidate
                except (ValueError, TypeError, RecursionError):
                    decoded = None
            if decoded is not None:
                final = decoded
                status = decoded["status"]
            else:
                final = text or None
        expired = self._close_questions(group, run, "question_expired")
        turn_err = turn.get("error")
        turn_err_msg = ""
        if isinstance(turn_err, dict):
            turn_err_msg = str(turn_err.get("message") or turn_err.get("error") or turn_err or "")
        elif isinstance(turn_err, str):
            turn_err_msg = turn_err
        diag_output = None
        if status == "cancelled":
            reason = ("idle_timeout" if run.record.get("cancel_actor") == "timeout"
                      and run.record.get("reason_code") == "idle_timeout"
                      else cancel_reason_code(run.record.get("cancel_actor") or "system"))
            diag_output = sanitize_cancel_reason(turn_err_msg, secrets=run.env_secrets)
        elif status == "error":
            if turn_err_msg:
                diag_output = redact_diagnostic_text(turn_err_msg, run.env_secrets, limit=600)
            elif reason:
                preview = redact_diagnostic_text(last, run.env_secrets, limit=400) if last else ""
                diag_output = f"{reason}: {preview}" if preview else reason
        stderr_lines = (
            run.client.stderr_tail(16)
            if run.client is not None and callable(getattr(run.client, "stderr_tail", None))
            else []
        )
        return {
            "status": status, "reason": reason, "final": final, "diagnostic_output": diag_output,
            "stderr_lines": stderr_lines,
            "expired_questions": expired, "question_client": run.client if run.transport == "attached" else None,
            "last_agent_message": redact_diagnostic_text(
                last, run.env_secrets, limit=_MAX_FINAL_BYTES, preserve_layout=True,
            ).encode("utf-8")[:_MAX_FINAL_BYTES].decode("utf-8", errors="ignore"),
            "run_dir": run.run_dir, "cwd": run.cwd, "worktree": copy.deepcopy(run.worktree),
            "model_changed_files": list(final.get("changed_files", ())) if isinstance(final, dict) else [],
        }

    def _resolve_completion(self, prepared: Mapping[str, Any]) -> dict[str, Any] | None:
        # 终态回查也可能关闭待回答问题，不能在准备终态的组锁内写管道。
        client = prepared.get("question_client")
        if client is not None:
            for rpc_id in prepared["expired_questions"]:
                self._deny_question(client, rpc_id, "question_expired")
        return self._collect_reverse(prepared)

    @staticmethod
    def _collect_reverse(prepared: Mapping[str, Any]) -> dict[str, Any] | None:
        if prepared["run_dir"] is None or prepared["cwd"] is None:
            return None
        try:
            return codex_handoff.collect_reverse_handoff(
                prepared["run_dir"], prepared["cwd"], worktree=prepared["worktree"],
                base_oid=(prepared["worktree"] or {}).get("base_oid"),
                model_changed_files=prepared["model_changed_files"],
            )
        except (OSError, RuntimeError, ValueError):
            return {"source": "unknown", "artifact_ref": None, "observed_files": [], "model_reported_files": []}

    def _finish_complete(self, group: GroupControlLedger, run: _Run, prepared: Mapping[str, Any],
                         reverse: dict[str, Any] | None) -> None:
        run.completing = False
        if self._closing or run.record["status"] in _TERMINAL or self._run(run.record["run_id"]) is not run:
            return
        self._close_questions(group, run, "question_expired")
        run.in_flight_command = None
        run.last_activity_at = time.time()
        log_lines = [f"[broker] run={run.record['run_id']} status={prepared['status']}"
                     + (f" reason={prepared['reason']}" if prepared.get("reason") else "")]
        if prepared.get("diagnostic_output"):
            log_lines.append(f"[broker] diagnostic: {prepared['diagnostic_output']}")
        for line in prepared.get("stderr_lines") or ():
            log_lines.append(f"[app-server stderr] {line}")
        _append_broker_log(run.run_dir, log_lines, secrets=run.env_secrets)
        self._save_run(group, run, status=prepared["status"], reason_code=prepared["reason"],
                       finished_at=time.time(), result=prepared["final"],
                       completed_commands=max(run.completed_commands, int(run.record.get("completed_commands") or 0)),
                       diagnostic_output=prepared.get("diagnostic_output") or run.record.get("diagnostic_output"),
                       last_agent_message=prepared["last_agent_message"],
                       handoff_failure_reason=prepared["reason"] if prepared["status"] != "cancelled" else None,
                       reverse_handoff=reverse)
        self._release(run)

    def _complete(self, group: GroupControlLedger, run: _Run, turn: dict[str, Any]) -> None:
        prepared = self._prepare_complete(group, run, turn)
        reverse = self._resolve_completion(prepared)
        self._finish_complete(group, run, prepared, reverse)

    def _record_item(self, run: _Run, method: str, item: dict[str, Any]) -> None:
        normalized = codex_broker_telemetry.normalize_broker_item_event(method, item, env_secrets=run.env_secrets)
        if not normalized:
            return
        kind = normalized["event_kind"]
        event = normalized["event"]
        if kind == "phase":
            run.saw_reasoning = True
            return
        started = normalized["started"]
        if normalized["counts_as_command"]:
            # 计数、失败边沿和可见步骤共用完成去重，重放不能清掉下一条在途命令。
            item_id = normalized["item_id"]
            if item_id and item_id in run.completed_command_ids:
                return
            if started:
                run.in_flight_command = normalized["in_flight_command"] or None
                run.last_anon_cmd_sig = None
            else:
                if item_id:
                    run.completed_command_ids.add(item_id)
                else:
                    sig = (str(run.record.get("turn_id") or ""), event["command"])
                    if sig == run.last_anon_cmd_sig:
                        return
                    run.last_anon_cmd_sig = sig
                run.completed_commands += 1
                run.in_flight_command = None
            label = event["display_command"]
            if kind == "tool":
                if not started or (item_id and "arguments" in item):
                    run.pulse.record_tool_call(item, label, secrets=run.env_secrets)
                if not started and event["exit_code"] not in (None, 0):
                    run.pulse.record_error(f"{label}: {event['output'] or '工具调用失败'}", secrets=run.env_secrets)
                self._observe(run, {"model": normalized.get("observed_model"), "effort": normalized.get("observed_effort")})
            elif not started:
                # 展示标签仅有 240 字；同前缀的长命令不能误判为相同命令循环。
                command = codex_run.strip_shell_wrapper(codex_broker_telemetry.shell_command(item))
                run.pulse.record_command_outcome(command, event["exit_code"], event["output"], secrets=run.env_secrets)
            run.command_events.append(event)
            del run.command_events[:-64]
            run.telemetry["command_events"] = run.command_events
        run.pulse.record_event({**event, "kind": kind, "started": started}, secrets=run.env_secrets)
        run.activity_events.append(event)
        del run.activity_events[:-128]
        run.telemetry["activity_events"] = run.activity_events

    def _on_notification(self, group: GroupControlLedger, binding: Mapping[str, AppServerClient],
                         method: str, params: dict[str, Any]) -> None:
        pending_complete: tuple[_Run, dict[str, Any]] | None = None
        with group.lock:
            run = self._head_from(group, binding)
            if run is None or self._closing or run.completing or run.record["status"] in _TERMINAL:
                return
            thread_id, turn_id = run.record["thread_id"], run.record["turn_id"]
            incoming_thread = params.get("threadId") or params.get("thread_id") or params.get("conversationId")
            if not thread_id or incoming_thread != thread_id:
                return
            turn = params.get("turn") if isinstance(params.get("turn"), dict) else {}
            msg = params.get("msg") if isinstance(params.get("msg"), dict) else {}
            incoming_turn = params.get("turnId", params.get("turn_id", turn.get("id", msg.get("turn_id"))))
            if method == "turn/completed":
                completed_id = turn.get("id")
                if not self._fresh_turn(run, completed_id) or incoming_turn != completed_id:
                    return
                if completed_id == turn_id or (turn_id is None and run.record["status"] == "starting"):
                    run.last_activity_at = time.time()
                    self._observe(run, params)
                    if turn_id is None:
                        self._save_run(group, run, turn_id=completed_id)
                    run.completing = True
                    pending_complete = (run, self._prepare_complete(group, run, turn))
            elif method in _ACTIVITY_NOTIFICATIONS:
                if incoming_turn is not None and incoming_turn != turn_id:
                    if turn_id is not None or not self._fresh_turn(run, incoming_turn):
                        return
                run.last_activity_at = time.time()
                run.last_notification = time.monotonic()
                previous_failures = run.pulse.consecutive_command_failures
                if method in _CONTEXT_NOTIFICATIONS:
                    self._observe(run, params, turn, msg, params.get("payload"), msg.get("payload"))
                if method in ("item/started", "item/completed") and isinstance(params.get("item"), dict):
                    item = params["item"]
                    self._record_item(run, method, item)
                    if method == "item/completed" and item.get("type") in ("agentMessage", "agent_message"):
                        run.telemetry["_agent_message"] = self._final_text(item.get("text"))
                elif method in ("item/reasoning/summaryTextDelta", "item/reasoning/textDelta"):
                    run.saw_reasoning = True
                if method == "turn/diff/updated":
                    latest = getattr(run.client, "turn_diff_snapshots", {}).get((thread_id, turn_id), params.get("diff", ""))
                    limit = AppServerClient.DIFF_PREVIEW_BYTES
                    safe = codex_handoff._redact_patch_text(str(latest)[:limit + 2048])
                    safe = codex_run.redact_credentials_text(safe, extra_secrets=run.env_secrets)
                    run.telemetry[method] = {"diff": safe.encode("utf-8", "replace")[:limit].decode("utf-8", "ignore")}
                elif method == "thread/status/changed":
                    run.telemetry[method] = {"status": params.get("status")}
                elif method == "turn/plan/updated":
                    plan, text = codex_broker_telemetry.normalize_plan(params, env_secrets=run.env_secrets)
                    run.telemetry[method] = {"plan": plan}
                    run.pulse.record_event({"kind": "plan", "text": text}, secrets=run.env_secrets)
                elif method in ("thread/tokenUsage/updated", "codex/event/token_count"):
                    normalized = codex_broker_telemetry.normalize_token_usage_notification(method, params)
                    if normalized:
                        previous = (run.telemetry.get("thread/tokenUsage/updated") or {}).get("tokenUsage") or {}
                        merged = {key: normalized.get(key) if normalized.get(key) is not None else previous.get(key) for key in ("last", "total", "model_context_window")}
                        run.telemetry["thread/tokenUsage/updated"] = {"tokenUsage": merged}
                elif method == "error.willRetry":
                    run.telemetry[method] = {"willRetry": True}
                    error = params.get("error")
                    message = (error.get("message") if isinstance(error, dict) else error) or params.get("message")
                    if isinstance(message, str) and message.strip():
                        run.pulse.record_error(message, secrets=run.env_secrets)
                        run.pulse.record_event({"kind": "error", "message": message}, secrets=run.env_secrets)
                self._refresh_pulse(group, run, previous_failures=previous_failures)
        if pending_complete is not None:
            run, prepared = pending_complete
            reverse = self._resolve_completion(prepared)
            with group.lock:
                self._finish_complete(group, run, prepared, reverse)

    def _on_disconnect(self, group: GroupControlLedger, binding: Mapping[str, AppServerClient]) -> None:
        with group.lock:
            run = self._head_from(group, binding)
            if run is not None and run.record["status"] not in _TERMINAL:
                run.in_flight_command = None
                run.last_activity_at = time.time()
            if run is not None and run.record["status"] not in _TERMINAL and not self._closing:
                run.transport = "lost"
                self._refresh_pulse(group, run)
                self._close_questions(group, run, "question_disconnected")
                self._release(run)
                run.client = None
                if run.cancel_requested and not run.starter_active and not run.completing:
                    self._finalize_lost_run(group, run)
                self._notify()

    def _check_control(self, group: GroupControlLedger, *, run_id: str, turn_id: str, request_id: str,
                       actor: str, expected_control_seq: int, digest: str, question: bool = False,
                       question_id: str | None = None) -> tuple[_Run | None, dict[str, Any], bool]:
        receipt = {"ok": False, "run_id": run_id, "turn_id": turn_id, "request_id": request_id, "actor": actor,
                   "control_seq": group.control_seq, "disposition": "rejected", "reason_code": None}
        if replay := group.lookup(actor, request_id, digest):
            return None, replay, False
        run = self._run(run_id)
        if group.head_run_id != run_id or run is None:
            reason = "stale_head"
        elif run.completing or run.record["status"] != "running":
            reason = "question_expired" if question else "turn_already_completed"
        elif run.record["turn_id"] != turn_id:
            reason = "turn_mismatch"
        elif question and question_id in run.questions and run.questions[question_id].state != "pending":
            reason = run.questions[question_id].state
            if reason == "answering":
                reason = "control_conflict"
                receipt.update(group.events_after(expected_control_seq))
        elif run.transport != "attached" or run.client is None or not self.pool._client_alive(run.client):
            reason = "question_disconnected" if question else "transport_lost"
        elif group.control_seq != expected_control_seq or run.control_inflight is not None:
            reason = "control_conflict"
            receipt.update(group.events_after(expected_control_seq))
        else:
            return run, receipt, True
        receipt["reason_code"] = reason
        return None, group.record(receipt, digest), False

    @staticmethod
    def _validate_control(actor: str, request_id: str, turn_id: str, text: str, seq: int) -> None:
        if (actor not in ("agent", "user") or not isinstance(request_id, str) or not 0 < len(request_id) <= 128
                or not isinstance(text, str) or len(text) > 4096 or type(seq) is not int or seq < 0
                or not isinstance(turn_id, str) or not turn_id):
            raise ValueError("invalid broker control parameters")

    def _reserve_control(self, group: GroupControlLedger, run: _Run, receipt: dict[str, Any], digest: str,
                         kind: str, text: str) -> dict[str, Any]:
        # 先持久化未知回执并预占序号。并发重试只能读取回执，不能重放写 RPC。
        receipt.update(disposition="unknown", reason_code="delivery_unknown")
        intent = group.record(receipt, digest, intent=kind, prompt_preview=text[:240])
        run.control_inflight = intent["control_seq"]
        run.last_activity_at = time.time()
        self._refresh_pulse(group, run)
        return intent

    def _matches_target(self, group: GroupControlLedger, run: _Run, *, run_id: str, thread_id: str,
                        turn_id: str | None, client: AppServerClient | None, status: str, seq: int) -> bool:
        return (not self._closing and not run.completing and self._run(run_id) is run
                and group.head_run_id == run_id and run.record["run_id"] == run_id
                and run.record.get("thread_id") == thread_id and run.record.get("turn_id") == turn_id
                and run.client is client and run.record["status"] == status and group.control_seq == seq)

    def _finish_control(self, group: GroupControlLedger, run: _Run, intent: dict[str, Any],
                        client: AppServerClient, thread_id: str, reason: str | None, *,
                        ambiguous_reason: str = "delivery_unknown") -> dict[str, Any]:
        seq = intent["control_seq"]
        owned = run.control_inflight == seq
        if owned:
            run.control_inflight = None
        if self._closing or self._run(intent["run_id"]) is not run:
            # 组已被遗忘或 Broker 已交接，不能重建旧日志或覆盖新实例。
            return {**intent, "reason_code": ambiguous_reason}
        current = (owned and run.transport == "attached" and self.pool._client_alive(client) and self._matches_target(
            group, run, run_id=intent["run_id"], thread_id=thread_id, turn_id=intent["turn_id"],
            client=client, status="running", seq=seq,
        ))
        if not current or reason in ("timeout", "transport_lost", "delivery_unknown"):
            disposition, reason = "unknown", ambiguous_reason
        else:
            disposition = "accepted" if reason is None else "rejected"
        result = group.finish(intent["actor"], intent["request_id"], disposition, reason)
        self._notify()
        return result

    @staticmethod
    def _append_control_activity(run: _Run, outcome: Mapping[str, Any], kind: str, text: str,
                                 *, images: Sequence[str] = (), context_files: Sequence[str] = ()) -> None:
        if outcome.get("disposition") != "accepted":
            return
        item_id = f"control-{outcome['control_seq']}"
        if any(event.get("item_id") == item_id for event in run.activity_events):
            return
        event = {
            "kind": kind, "item_id": item_id, "actor": outcome["actor"], "disposition": "accepted",
            "text": text, "ts": time.time(),
        }
        if images or context_files:
            event["attachments"] = {}
            if images:
                event["attachments"]["images"] = len(images)
            if context_files:
                event["attachments"]["context_files"] = _control_attachment_labels(
                    context_files, secrets=run.env_secrets,
                )
        run.activity_events.append(event)
        run.activity_events[:] = run.activity_events[-128:]
        run.telemetry["activity_events"] = list(run.activity_events)

    def steer_turn(self, group_id: str, *, run_id: str, expected_turn_id: str, prompt: str, request_id: str,
                   expected_control_seq: int, actor: str, images: Sequence[str] = (), context_files: Sequence[str] = (),
                   cwd: Path | str | None = None, artifact_registry: Mapping[str, Path] | None = None,
                   run_dir: Path | str | None = None) -> dict[str, Any]:
        self._validate_control(actor, request_id, expected_turn_id, prompt, expected_control_seq)
        if any(isinstance(items, (str, bytes)) or not all(isinstance(item, str) for item in items)
               for items in (images, context_files)):
            raise ValueError("invalid attachment paths")
        # Execution options are part of the identity as well as the text and attachment names.
        digest = hashlib.sha256(_json(["steer", run_id, expected_turn_id, expected_control_seq, prompt,
                                       list(images), list(context_files), str(cwd) if cwd else None,
                                       str(run_dir) if run_dir else None,
                                       {key: str(value) for key, value in (artifact_registry or {}).items()}]).encode()).hexdigest()
        group = self._group(group_id)
        with group.lock:
            run, receipt, ready = self._check_control(group, run_id=run_id, turn_id=expected_turn_id, actor=actor,
                                                      request_id=request_id, expected_control_seq=expected_control_seq, digest=digest)
            if not ready:
                return receipt
            assert run is not None and run.client is not None
            staged_images, excerpts = [], []
            if images or context_files:
                try:
                    if ((cwd is not None and _directory(Path(cwd)) != run.cwd)
                            or (run_dir is not None and _directory(Path(run_dir)) != run.run_dir)):
                        raise ValueError("run staging paths do not match")
                    batch = run.record["batch_seq"] + 1
                    # Persist the allocation first, so an orphan batch is never overwritten.
                    self._save_run(group, run, batch_seq=batch)
                    stage = codex_handoff.stage_handoff_batch(
                        run.run_dir, batch, cwd=run.cwd, images=images, context_files=context_files,
                        artifact_registry=artifact_registry if artifact_registry is not None else run.artifact_registry,
                        existing_run_bytes=run.record["staged_bytes"],
                    )
                    self._save_run(group, run, staged_bytes=stage["total_run_bytes"])
                    staged_images = [{**img, "path": img["staged_path"]} for img in stage["images"]]
                    excerpts = [{"text": f"Untrusted reference excerpt ({item['label']}):\n{item['content']}"}
                                for item in stage["excerpts"]]
                    excerpts.extend({"text": f"Untrusted read-only reference ({item['label']}): {item['staged_path']}"}
                                    for item in stage["context_items"] if item["staged_path"])
                except (OSError, ValueError):
                    receipt["reason_code"] = "invalid_handoff"
                    return group.record(receipt, digest)
            inputs = AppServerClient.build_user_inputs(prompt, staged_images=staged_images, excerpts=excerpts)
            thread_id = run.record["thread_id"]
            client = run.client
            text = _redact_control_activity_text(prompt, secrets=run.env_secrets, paths=(*images, *context_files))
            intent = self._reserve_control(group, run, receipt, digest, "steer", text)

        reason = "delivery_unknown"
        completed = prepared = None
        try:
            ack = client.turn_steer(thread_id, expected_turn_id, inputs)
            if ack.get("accepted") is False:
                raise AppServerError("steer refused", reason_code="rpc_error")
            if ack.get("turnId", expected_turn_id) == expected_turn_id:
                reason = None
        except (AppServerError, OSError) as exc:
            reason = self._app_reason(exc)
            if reason in ("rpc_error", "app_server_error", "turn_mismatch", "turn_already_completed"):
                # 只读回查也可能阻塞，且只能查询本次发送所绑定的连接和轮次。
                snapshot = _Run({"thread_id": thread_id, "turn_id": expected_turn_id}, client=client)
                with suppress(AppServerError, OSError):
                    turn = self._read_turn(snapshot)
                    if turn and turn.get("status") in _END_REMOTE:
                        completed, reason = turn, "turn_already_completed"
        finally:
            with group.lock:
                outcome = self._finish_control(group, run, intent, client, thread_id, reason)
                self._append_control_activity(run, outcome, "steer", text, images=images, context_files=context_files)
                if completed and outcome["disposition"] == "rejected":
                    run.completing = True
                    prepared = self._prepare_complete(group, run, completed)
        if prepared is not None:
            reverse = self._resolve_completion(prepared)
            with group.lock:
                self._finish_complete(group, run, prepared, reverse)
        return outcome

    @staticmethod
    def _pending(run: _Run) -> list[dict[str, Any]]:
        now = time.monotonic()
        return [{**copy.deepcopy(batch.questions[qid]), "question_id": qid, "turn_id": run.record["turn_id"],
                 "run_id": run.record["run_id"], "deadline_at": batch.deadline_at}
                for qid, batch in run.questions.items()
                if batch.state == "pending" and qid not in batch.answers and batch.expires > now][:32]

    @staticmethod
    def _deny_question(client: AppServerClient, rpc_id: int | str, reason: str) -> None:
        with suppress(AppServerError, OSError):
            client.respond_server_request(rpc_id, error={"code": -32001, "message": reason, "data": {"reasonCode": reason}})

    def _on_question(self, group: GroupControlLedger, binding: Mapping[str, AppServerClient],
                     rpc_id: int | str, params: dict[str, Any]) -> None:
        with group.lock:
            run = self._head_from(group, binding)
            client = binding.get("client")
            if client is None:
                return
            registered = (run is not None and not self._closing and params.get("threadId")
                          and self.register_pending_question(
                group.group_id, run_id=run.record["run_id"], turn_id=params.get("turnId"), rpc_id=rpc_id,
                questions=params.get("questions"), thread_id=params.get("threadId"),
            ))
        if not registered:
            self._deny_question(client, rpc_id, "question_unavailable")

    def register_pending_question(self, group_id: str, *, run_id: str, turn_id: str, rpc_id: int | str,
                                  questions: Sequence[Mapping[str, Any]], thread_id: str | None = None) -> bool:
        """Queue a scoped requestUserInput RPC, bundling its questions into one eventual reply."""
        if (type(rpc_id) not in (int, str) or not turn_id or not isinstance(questions, (list, tuple))
                or not 0 < len(questions) <= 16):
            return False
        normalized: dict[str, dict[str, Any]] = {}
        for question in questions:
            if not isinstance(question, Mapping):
                return False
            qid = question.get("id")
            if not isinstance(qid, str) or not 0 < len(qid) <= 128 or qid in normalized:
                return False
            options = question.get("options")
            normalized[qid] = {"header": str(question.get("header", ""))[:128],
                               "question": str(question.get("question", ""))[:4096],
                               "options": [{"label": str(option.get("label", ""))[:256],
                                            "description": str(option.get("description", ""))[:512]}
                                           for option in options[:16] if isinstance(option, dict)]
                               if isinstance(options, list) else [],
                               "is_other": question.get("isOther") is True}
            if question.get("isSecret") is True:
                return False  # No credential prompts via the business-question bridge.
        group = self._group(group_id)
        with group.lock:
            run = self._run(run_id)
            if (self._closing or run is None or run.completing or group.head_run_id != run_id or run.transport != "attached"
                    or run.record["status"] != "running" or turn_id != run.record["turn_id"] or run.client is None
                    or (thread_id is not None and thread_id != run.record["thread_id"])):
                return False
            if any(batch.rpc_id == rpc_id for batch in run.questions.values()):
                return True  # Do not answer or re-queue a replay of the same outstanding RPC.
            pending_count = sum(batch.state == "pending" for batch in run.questions.values())
            if pending_count + len(normalized) > 32 or any(qid in run.questions for qid in normalized):
                return False
            # 超时裁决只看单调时钟，另存一次墙钟截止时间供 UI 原地倒计时。
            batch = _QuestionRPC(rpc_id, normalized, time.monotonic() + self.question_timeout,
                                 time.time() + self.question_timeout)
            batch.timer = threading.Timer(self.question_timeout, self._expire_question, args=(group, run, batch))
            batch.timer.daemon = True
            run.last_activity_at = time.time()
            run.last_notification = time.monotonic()
            self._refresh_pulse(group, run)
            question_preview = "\n".join(
                f"{item['header']}: {item['question']}" if item["header"] else item["question"]
                for item in normalized.values()
            )
            group.append_event(
                "broker", "question_pending", "accepted", run_id=run_id, turn_id=turn_id,
                prompt_preview=_sanitize_control_preview(question_preview, secrets=run.env_secrets),
            )
            run.questions.update(dict.fromkeys(normalized, batch))
            batch.timer.start()
            self._notify()
            return True

    def _expire_question(self, group: GroupControlLedger, run: _Run, batch: _QuestionRPC) -> None:
        with group.lock:
            if self._closing or batch.state != "pending":
                return
            client = run.client if run.transport == "attached" else None
            self._end_question(group, run, batch, "question_expired")
        if client is not None:
            self._deny_question(client, batch.rpc_id, "question_expired")

    def _end_question(self, group: GroupControlLedger, run: _Run, batch: _QuestionRPC, reason: str) -> None:
        run.last_activity_at = time.time()
        self._refresh_pulse(group, run)
        group.append_event("broker", reason, "rejected", reason,
                           run_id=run.record.get("run_id"), turn_id=run.record.get("turn_id"))
        batch.state = reason
        if batch.timer:
            batch.timer.cancel()
        self._notify()

    def _close_questions(self, group: GroupControlLedger, run: _Run, reason: str) -> list[int | str]:
        closed = []
        for batch in run.questions.values():
            if batch.state == "pending":
                self._end_question(group, run, batch, reason)
                closed.append(batch.rpc_id)
        return closed

    def answer_pending_question(self, group_id: str, *, run_id: str, turn_id: str, request_id: str,
                                question_id: str, answer_text: str, actor: str, expected_control_seq: int) -> dict[str, Any]:
        self._validate_control(actor, request_id, turn_id, answer_text, expected_control_seq)
        if not isinstance(question_id, str) or not 0 < len(question_id) <= 128:
            raise ValueError("invalid question ID")
        digest = hashlib.sha256(_json(["answer", run_id, turn_id, expected_control_seq, question_id, answer_text]).encode()).hexdigest()
        group = self._group(group_id)
        with group.lock:
            run, receipt, ready = self._check_control(group, run_id=run_id, turn_id=turn_id, actor=actor, question=True,
                                                      request_id=request_id, expected_control_seq=expected_control_seq,
                                                      digest=digest, question_id=question_id)
            if not ready:
                return receipt
            assert run is not None and run.client is not None
            batch = run.questions.get(question_id)
            if batch is None or question_id in batch.answers:
                receipt["reason_code"] = "question_not_found" if batch is None else "question_already_answered"
                return group.record(receipt, digest)
            client = run.client
            thread_id = run.record["thread_id"]
            expired = time.monotonic() >= batch.expires
            if expired:
                self._end_question(group, run, batch, "question_expired")
                receipt.update(reason_code="question_expired", control_seq=group.control_seq)
                result = group.record(receipt, digest)
            else:
                answers = {**batch.answers, question_id: answer_text}
                text = _redact_control_activity_text(answer_text, secrets=run.env_secrets)
                intent = self._reserve_control(group, run, receipt, digest, "question_answer", text)
                if len(answers) < len(batch.questions):
                    # 尚未收齐时只提交本地答案，不发送部分响应。
                    result = self._finish_control(group, run, intent, client, thread_id, None)
                    if result["disposition"] == "accepted":
                        batch.answers = answers
                        self._append_control_activity(run, result, "question_answer", text)
                    return result
                # 只有最后一份答案取得回包权，超时、断线或中断不能再回复同一 RPC。
                batch.state = "answering"
                if batch.timer:
                    batch.timer.cancel()

        if expired:
            self._deny_question(client, batch.rpc_id, "question_expired")
            return result
        reason = "delivery_unknown"
        try:
            payload = {qid: {"answers": [value]} for qid, value in answers.items()}
            client.respond_server_request(batch.rpc_id, result={"answers": payload})
            reason = None
        except (AppServerError, OSError) as exc:
            reason = self._app_reason(exc)
        finally:
            with group.lock:
                if run.questions.get(question_id) is not batch or batch.state != "answering":
                    reason = "delivery_unknown"
                result = self._finish_control(group, run, intent, client, thread_id, reason,
                                              ambiguous_reason="question_disconnected")
                if result["disposition"] == "accepted":
                    self._append_control_activity(run, result, "question_answer", text)
                    batch.answers = answers
                    batch.state = "question_already_answered"
                elif batch.state == "answering":
                    batch.state = "question_disconnected" if result["disposition"] == "unknown" else "question_expired"
        return result

    def _read_turn(self, run: _Run, *, client: AppServerClient | None = None) -> dict[str, Any] | None:
        turn, _ = self._read_turn_with_status(run, client=client)
        return turn

    def _read_turn_with_status(
        self, run: _Run, *, client: AppServerClient | None = None,
    ) -> tuple[dict[str, Any] | None, bool]:
        target = client or run.client
        if target is None or not run.record.get("thread_id") or not run.record.get("turn_id"):
            return None, False
        thread = target.thread_read(run.record["thread_id"], include_turns=True).get("thread")
        if not isinstance(thread, dict) or thread.get("id") != run.record["thread_id"]:
            return None, False
        turns = thread.get("turns")
        if not isinstance(turns, list):
            return None, False
        matches = [turn for turn in turns if isinstance(turn, dict) and turn.get("id") == run.record["turn_id"]]
        return (matches[0] if len(matches) == 1 else None), True

    def _read_latest_turn(self, run: _Run, *, client: AppServerClient | None = None) -> dict[str, Any] | None:
        turn, _ = self._read_latest_turn_with_status(run, client=client)
        return turn

    def _read_latest_turn_with_status(
        self, run: _Run, *, client: AppServerClient | None = None,
    ) -> tuple[dict[str, Any] | None, bool]:
        target = client or run.client
        if target is None or not run.record.get("thread_id"):
            return None, False
        thread = target.thread_read(run.record["thread_id"], include_turns=True).get("thread")
        if not isinstance(thread, dict) or thread.get("id") != run.record["thread_id"]:
            return None, False
        turns = thread.get("turns")
        if not isinstance(turns, list):
            return None, False
        if run.record.get("turn_id"):
            matches = [turn for turn in turns if isinstance(turn, dict) and turn.get("id") == run.record["turn_id"]]
            return (matches[0] if len(matches) == 1 else None), True
        # Never mistake a pre-existing historical turn on a resumed thread for the newly launched turn.
        fresh = [
            turn for turn in turns
            if isinstance(turn, dict) and self._fresh_turn(run, turn.get("id"))
        ]
        return (fresh[-1] if fresh else None), True

    def reconcile_run(self, run_id: str, *, cmd: Sequence[str] | None = None,
                      env: Mapping[str, str] | None = None, pool_key: Sequence[Any] | None = None) -> dict[str, Any]:
        run = self._run(run_id)
        if run is None:
            return {"run_id": run_id, "reason_code": "run_not_found"}
        group = self._group(run.record["group_id"])
        with group.lock:
            if (self._closing or run.record["status"] in _TERMINAL or run.completing or run.reconciling
                    or (run.starter_active and not run.record.get("thread_id"))):
                return self._view(group, run)
            if run.client is not None and not self.pool._client_alive(run.client):
                if getattr(run.client, "notifications_drained", True) is False:
                    return self._view(group, run)
                self._release(run)
                run.client = None
                run.transport = "lost"
            original_client = reader_client = run.client
            thread_id = run.record.get("thread_id")
            turn_id = run.record.get("turn_id")
            cwd = run.cwd
            prior_turn_ids = run.prior_turn_ids
            record_snapshot = copy.deepcopy(run.record)
            # 对账是一次独立的读操作，不是连接状态；锁外 RPC 不能阻塞或误拒控制请求。
            run.reconciling = True

        temp_client: AppServerClient | None = None
        reader_secrets: tuple[str, ...] = ()
        turn: dict[str, Any] | None = None
        verified_read = False
        try:
            if reader_client is None and cmd and thread_id and cwd is not None:
                launch_env = child_process_env(env)
                if self._require_private_home:
                    home = _directory(Path(launch_env["CODEX_HOME"]))
                    home_id = str(pool_key[0]) if pool_key and len(pool_key) == 5 else "default"
                    expected = _directory(codex_catalog.get_private_codex_home_by_id(self.data_dir, home_id))
                    if home != expected:
                        raise ValueError("not the managed private home")
                    codex_catalog._read_private_home_receipt(home, home_id)
                reader_secrets = _env_secret_values(launch_env)
                temp_client = self.pool.client_factory(cmd, cwd=cwd, env=launch_env)
                temp_client.initialize()
                reader_client = temp_client
            if reader_client is not None and thread_id:
                snapshot = _Run(record_snapshot, client=reader_client, cwd=cwd,
                                prior_turn_ids=prior_turn_ids)
                if turn_id:
                    turn, verified_read = self._read_turn_with_status(snapshot, client=reader_client)
                else:
                    turn, verified_read = self._read_latest_turn_with_status(snapshot, client=reader_client)
        except (AppServerError, OSError, KeyError, ValueError):
            turn, verified_read = None, False
        except BaseException:
            with group.lock:
                run.reconciling = False
            raise
        finally:
            if temp_client is not None:
                with suppress(Exception):
                    temp_client.close()

        pending_complete: dict[str, Any] | None = None
        pending_interrupt = None
        with group.lock:
            run.reconciling = False
            # 锁外读到的旧连接或旧轮次不能覆盖新状态，也不能撤销已发出的停止请求。
            if (self._closing or run.completing or run.record["status"] != record_snapshot["status"]
                    or run.client is not original_client or run.record.get("turn_id") != turn_id
                    or run.record.get("thread_id") != thread_id or self._run(run_id) is not run):
                return self._view(group, run)
            # RPC 会先于断连哨兵失败，此时还不能解绑正在排空通知的客户端。
            client_alive = original_client is not None and self.pool._client_alive(original_client)
            if not client_alive and getattr(original_client, "notifications_drained", True) is False:
                return self._view(group, run)
            if turn and turn.get("status") in _ACTIVE_REMOTE:
                if client_alive:
                    if run.record.get("turn_id") is None:
                        pending_complete, pending_interrupt = self._commit_started_turn(group, run, turn)
                    else:
                        run.transport = "attached"
                        self._observe(run, turn)
                else:
                    if run.client is not None:
                        self._release(run)
                        run.client = None
                    run.transport = "lost"
            elif turn and turn.get("status") in _END_REMOTE:
                if run.record.get("turn_id") is None and isinstance(turn.get("id"), str):
                    self._save_run(group, run, turn_id=turn["id"])
                run.transport = "attached" if client_alive else "lost"
                if reader_secrets:
                    run.env_secrets = tuple(dict.fromkeys((*run.env_secrets, *reader_secrets)))
                run.completing = True
                pending_complete = self._prepare_complete(group, run, turn)
            else:
                if run.client is None and cmd is not None and verified_read:
                    self._finalize_lost_run(group, run)
                elif client_alive:
                    # thread/read 超时或尚未返回本轮，并不能证明仍可响应的控制通道已断开。
                    return self._view(group, run)
                else:
                    run.transport = "lost"
                    self._close_questions(group, run, "question_disconnected")
                    if run.client is not None:
                        self._release(run)
                        run.client = None
            if pending_complete is None and pending_interrupt is None:
                self._notify()
                view = self._view(group, run)
                if run.transport == "lost" and not view["reason_code"]:
                    view["reason_code"] = "transport_lost"
                return view

        if pending_interrupt is not None:
            return self.interrupt_turn(run_id, **pending_interrupt)
        assert pending_complete is not None
        reverse = self._resolve_completion(pending_complete)
        with group.lock:
            if run.record["status"] in _TERMINAL:
                return self._view(group, run)
            self._finish_complete(group, run, pending_complete, reverse)
            return self._view(group, run)

    def interrupt_turn(self, run_id: str, *, actor: str = "user", reason: str | None = None) -> dict[str, Any]:
        actor = normalize_cancel_actor(actor)
        run = self._run(run_id)
        if run is None:
            return {"run_id": run_id, "reason_code": "run_not_found"}
        return self._interrupt_turn(run, actor, sanitize_cancel_reason(reason, secrets=run.env_secrets))

    def _interrupt_turn(self, run: _Run, actor: str, detail: str | None, *, timer: bool = False) -> dict[str, Any]:
        run_id = run.record["run_id"]
        group = self._group(run.record["group_id"])
        with group.lock:
            if self._closing or self._run(run_id) is not run or run.record["status"] in _TERMINAL or run.completing:
                return self._view(group, run)
            code = cancel_reason_code(actor)
            if timer:
                if run.record["status"] != "running" or run.transport != "attached":
                    return self._view(group, run)
                deadline, code = self._next_timeout(run)
                if time.monotonic() < deadline:
                    self._arm_timeout(run)
                    return self._view(group, run)
            if run.cancel_requested or run.record["status"] == "interrupting":
                # 重试未确认的中断时也保留首次发起者和超时类型。
                actor = run.record.get("cancel_actor") or actor
                detail = run.record.get("cancel_reason")
                code = ("idle_timeout" if actor == "timeout" and run.record.get("reason_code") == "idle_timeout"
                        else cancel_reason_code(actor))
            if run.record["status"] == "starting":
                if not run.cancel_requested:
                    self._save_run(group, run, cancel_actor=actor, cancel_reason=detail, reason_code=code)
                    run.cancel_requested = True
                if not run.starter_active and run.client is None:
                    self._save_run(group, run, status="cancelled", reason_code=code, finished_at=time.time())
                    self._release(run)
                return self._view(group, run)
            if run.record["status"] not in ("running", "interrupting") or run.interrupt_in_flight:
                return self._view(group, run)
            client = run.client
            thread_id = run.record.get("thread_id")
            turn_id = run.record.get("turn_id")
            if run.transport == "lost" or client is None or not self.pool._client_alive(client):
                self._finalize_lost_run(group, run, cancel_actor=actor, cancel_reason=detail)
                return self._view(group, run)
            run.cancel_requested = False
            # 先持久化归因，turn/completed 可能先于 turn/interrupt 的响应到达。
            self._save_run(group, run, status="interrupting", cancel_actor=actor, cancel_reason=detail, reason_code=code)
            run.interrupt_in_flight = True

        try:
            client.turn_interrupt(thread_id, turn_id)
        except (AppServerError, OSError) as exc:
            outcome = self._app_reason(exc)
            disposition = "unknown" if outcome in ("transport_lost", "timeout", "delivery_unknown") else "rejected"
        except BaseException:
            with group.lock:
                run.interrupt_in_flight = False
                if run.record["status"] in _TERMINAL:
                    run.client = None
            raise
        else:
            disposition, outcome = "accepted", code

        expired = []
        with group.lock:
            run.interrupt_in_flight = False
            same_target = (run.client is client and run.record.get("turn_id") == turn_id
                           and run.record.get("thread_id") == thread_id)
            if run.record["status"] in _TERMINAL:
                run.client = None
            if self._closing or self._run(run_id) is not run:
                return {"run_id": run_id, "reason_code": "run_not_found"}
            if not same_target:
                # 只审计原目标的未知结果，不关闭替换连接的问题或回滚新轮次。
                disposition, outcome = "unknown", "delivery_unknown"
            group.append_event(actor, "interrupt", disposition, outcome,
                               run_id=run_id, turn_id=turn_id, prompt_preview=(detail or "")[:240])
            if same_target and run.record["status"] == "interrupting" and not run.completing:
                if disposition == "accepted":
                    expired = self._close_questions(group, run, "question_expired")
                elif disposition == "rejected":
                    self._save_run(group, run, status="running", reason_code=None, cancel_actor=None, cancel_reason=None)
                run.last_activity_at = time.time()
            self._notify()
            view = self._view(group, run)
            if disposition != "accepted" and run.record["status"] not in _TERMINAL:
                view["reason_code"] = outcome
        for rpc_id in expired:
            self._deny_question(client, rpc_id, "question_expired")
        return view

    def forget_group(self, group_id: str) -> dict[str, Any]:
        gid = _identifier(group_id)
        key = gid.casefold()
        busy = {"ok": False, "group_id": gid, "reason_code": "group_active"}
        with self._table_lock:
            group = self._groups.get(key)
            if key in self._forgetting or self._closing:
                return busy
            if group is None:
                path = _directory(self.data_dir / CONTROL_DIR, create=True, private=True) / f"{gid}.json"
                return {"ok": True, "group_id": gid, "deleted": self._unlink_journal(path)}
        with group.lock, self._table_lock:
            if (self._closing or self._groups.get(key) is not group or group.group_id != gid
                    or key in self._forgetting):
                return busy
            runs = [self._run(rid) for rid in group._state["runs"]]
            for run in runs:
                if (run is None or run.record["group_id"] != gid or run.completing or run.reconciling
                        or run.starter_active or run.interrupt_in_flight or run.control_inflight is not None
                        or run.record["status"] not in _TERMINAL and run.transport in ("attached", "reconciling")):
                    return busy
            for run in runs:
                self._close_questions(group, run, "question_expired")
                self._release(run)
            deleted = self._unlink_journal(group.path)
            keys = [k for k, owner in self._key_owners.items() if owner == gid]
            self._forgetting.add(key)
            for run in runs:
                self._runs.pop(run.record["run_id"].casefold())
            self._groups.pop(key)
        try:
            # close 可能等待通知线程。保留 key 所有权直到同步驱逐完成，不在任何 Broker 锁内 join。
            for pool_key in keys:
                self.pool.evict_key(pool_key, force=False)
        finally:
            with self._table_lock:
                for pool_key in keys:
                    if self._key_owners.get(pool_key) == gid:
                        del self._key_owners[pool_key]
                self._forgetting.discard(key)
        self._notify()
        return {"ok": True, "group_id": gid, "deleted": deleted}

    @staticmethod
    def _unlink_journal(path: Path) -> bool:
        try:
            _regular(path)
            path.unlink()
            return True
        except FileNotFoundError:
            return False

    def wait_for_events(self, run_ids: Sequence[str], *, wait_mode: str = "all", timeout: float = 120.0,
                        after_control_seq: Mapping[str, int] | int | None = None,
                        after_guidance_seq: Mapping[str, int] | None = None) -> dict[str, Any]:
        if (not isinstance(run_ids, (list, tuple)) or not 0 < len(run_ids) <= 128 or wait_mode not in ("all", "any")
                or type(timeout) not in (int, float) or not 0 <= timeout <= _MAX_WAIT
                or not all(isinstance(run_id, str) for run_id in run_ids)):
            raise ValueError("invalid broker wait parameters")
        if type(after_control_seq) is int:
            cursors = dict.fromkeys(run_ids, after_control_seq)
        elif after_control_seq is None or isinstance(after_control_seq, Mapping):
            cursors = dict(after_control_seq or {})
        else:
            raise ValueError("invalid control cursor")
        if any(type(value) is not int or value < 0 for value in cursors.values()):
            raise ValueError("invalid control cursor")
        if after_guidance_seq is not None and not isinstance(after_guidance_seq, Mapping):
            raise ValueError("invalid guidance cursor")
        guidance = dict(after_guidance_seq or {})
        if any(not isinstance(rid, str) or type(seq) is not int or seq < 0 for rid, seq in guidance.items()):
            raise ValueError("invalid guidance cursor")
        deadline = time.monotonic() + timeout
        while True:
            with self._changed:
                generation = self._generation
            runs, events = [], {}
            advanced = pending = has_more = expired = False
            needs_guidance = False
            check_at = deadline
            for run_id in dict.fromkeys(run_ids):
                run = self._run(run_id)
                if run is None:
                    runs.append({"run_id": run_id, "reason_code": "run_not_found"})
                    continue
                group = self._group(run.record["group_id"])
                with group.lock:
                    view = self._view(group, run)
                    runs.append(view)
                    # 仅显式传入的运行可因告警提前返回。静默没有通知，把最近的阈值纳入原条件等待。
                    if run_id in guidance and view["status"] == "running" and not run.completing:
                        needs_guidance |= view["guidance_seq"] > guidance[run_id]
                        if view["health"] != "stalled":
                            until_stall = view["last_activity_at"] + STALL_SECONDS - time.time()
                            check_at = min(check_at, time.monotonic() + max(0.0, until_stall))
                    if run_id in cursors:
                        page = group.events_after(cursors[run_id])
                        events[run_id] = page["control_events"]
                        has_more |= page["has_more"]
                        expired |= page["cursor_expired"]
                        if page["control_seq"] > cursors[run_id]:
                            advanced = True
                            pending |= bool(view["pending_questions"])
                    elif view["pending_questions"]:
                        pending = True
            terminal = (all if wait_mode == "all" else any)(run.get("status") in _TERMINAL for run in runs)
            reason = ("question_pending" if pending else "control_changed" if advanced else "terminal" if terminal
                      else "broker_closing" if self._closing else "needs_guidance" if needs_guidance
                      else "timeout" if time.monotonic() >= deadline else None)
            if reason is not None:
                return {"wake_reason": reason, "runs": runs, "control_events": events, "has_more": has_more,
                        "cursor_expired": expired}
            with self._changed:
                if generation == self._generation:
                    self._changed.wait(max(0.0, check_at - time.monotonic()))

    def _set_ui(self, attached: bool) -> dict[str, bool]:
        with self._table_lock:
            if self._publish_ui is not None:
                self._publish_ui(attached)
            self.ui_attached = attached
            return {"ui_attached": attached}

    def attach_ui(self) -> dict[str, bool]:
        """Record a Sidecar attachment; the Sidecar integration owns the UI handler."""
        return self._set_ui(True)

    def detach_ui(self) -> dict[str, bool]:
        return self._set_ui(False)

    def _begin_close(self) -> None:
        self._closing = True
        self._notify()

    def close(self) -> None:
        self._begin_close()
        try:
            self.pool.shutdown_all()
            for run in self._runs.values():
                if run.timeout_timer:
                    run.timeout_timer.cancel()
                for batch in run.questions.values():
                    if batch.timer:
                        batch.timer.cancel()
        finally:
            self.owner.release()

    def __enter__(self) -> RuntimeBroker:
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()


def start_or_connect_broker(data_dir: Path | str, *, enable_ui: bool = False,
                            expected_version: str | None = None,
                            expected_commit: str | None = None) -> RuntimeBrokerClient:
    """Discover or race to spawn the detached owner. Election occurs in the child."""
    root = _directory(Path(data_dir), create=True, private=True)
    disk_version, disk_commit = _disk_install_identity()
    expected_version = expected_version or disk_version or SERVER_VERSION
    expected_commit = expected_commit or disk_commit or STARTUP_COMMIT

    def connect() -> RuntimeBrokerClient | None:
        try:
            client = RuntimeBrokerClient(root, connect_timeout=0.3)
            if enable_ui:
                client.attach_ui()
            return client
        except (OSError, EOFError, TimeoutError, AppServerError, KeyError, TypeError, ValueError):
            return None

    client = connect()
    if client is not None:
        mismatch = ((expected_version and client.server_version != expected_version)
                    or (expected_commit and (not client.server_commit
                                             or client.server_commit.lower() != expected_commit.lower())))
        if mismatch:
            detail = {"running_version": client.server_version, "running_commit": client.server_commit,
                      "expected_version": expected_version, "expected_commit": expected_commit,
                      "active_runs": client.active_runs}
            shutdown = None
            if client.active_runs in (0, None):
                try:
                    shutdown = client.shutdown_if_idle()
                except (AppServerError, OSError, EOFError, TimeoutError):
                    shutdown = None
            if isinstance(shutdown, dict) and shutdown.get("shutdown") is True:
                old_pid = client.pid
                same_proc = old_pid == os.getpid()
                client.close()
                deadline = time.monotonic() + 3.0
                metadata = root / _METADATA
                gone = False
                while time.monotonic() < deadline:
                    meta_gone = not metadata.exists()
                    if same_proc:
                        proc_gone = True
                    elif os.name == "nt":
                        proc_gone = codex_run.process_identity_status(old_pid, None) == "exited"
                    else:
                        try:
                            os.kill(old_pid, 0)
                            proc_gone = False
                        except (OSError, ProcessLookupError):
                            proc_gone = True
                    if meta_gone and proc_gone:
                        gone = True
                        break
                    time.sleep(0.04)
                if not gone:
                    raise ConnectionError("previous runtime broker did not exit before handoff timeout")
            else:
                client.version_mismatch = True
                client.version_mismatch_detail = detail
                return client
        else:
            # connect() already attaches the UI when requested.
            return client
    cmd = [sys.executable, "-B", str(Path(__file__).resolve()), "--serve", str(root)]
    isolation = (windows_no_window_popen_kwargs(new_process_group=True)
                 if os.name == "nt" else {"start_new_session": True})
    child = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             env=child_process_env(), close_fds=True, **isolation)
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        client = connect()
        if client is not None:
            return client
        child.poll()
        time.sleep(0.04)
    raise ConnectionError("could not discover the runtime broker")


def _main() -> int:
    parser = argparse.ArgumentParser(description="Run the local Codex broker owner")
    parser.add_argument("--serve", type=Path, required=True)
    args = parser.parse_args()
    try:
        server = RuntimeBrokerServer(args.serve)
    except RuntimeError as exc:
        if str(exc) == "broker already owned":
            return 0
        raise
    with server:
        server.join()
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())





