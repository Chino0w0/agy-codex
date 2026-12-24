"""Broker/CLI execution, event parsing, and completion plumbing.

This mixin is mounted by :mod:`mcp_server`; facade lookups below preserve
legacy monkeypatch seams while keeping the implementation split by concern.
"""

from __future__ import annotations



import copy
import hashlib
import hmac
import http.client
import json
import locale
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
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from cancel_reason import cancel_message, sanitize_cancel_reason
import codex_briefs
import codex_handoff
import codex_oauth
import codex_probe
from codex_process import child_process_env
from codex_pulse import Pulse, _brief as _pulse_brief
import codex_recovery
import codex_telemetry
import codex_updater
import runtime_broker
import codex_broker_telemetry
import codex_scope
from run_errors import CapacityExhaustedError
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


def _server_version() -> str:
    module = _mcp()
    return str(getattr(module, "SERVER_VERSION", None) or runtime_broker.SERVER_VERSION)


_LOG = logging.getLogger("mcp_server")

import run_state as _run_state
import mcp_schemas as _mcp_schemas
globals().update({name: getattr(_run_state, name) for name in dir(_run_state) if (name.startswith("_") and not name.startswith("__")) or name in {"RunState"}})
globals().update({name: getattr(_mcp_schemas, name) for name in dir(_mcp_schemas) if (name.startswith("_") and not name.startswith("__")) or name in {"TOOLS_DEF", "APP_URI", "PROGRESS_URI"}})

_BROKER_ACTIVITY_KINDS = ("command", "file_change", "commentary", "steer", "question_answer")
_PRE_START_REJECTION_CODES = frozenset({
    "model_capacity_exhausted", "capacity_exhausted", "pool_exhausted", "pool_capacity", "spawn_failed", "private_home_required",
    "invalid_launch", "broker_unavailable", "broker_closing", "group_active", "run_id_conflict", "pool_key_conflict",
})

def _decode_worker_line(raw: bytes, *, is_stderr: bool) -> str:
    if not is_stderr:
        return raw.decode("utf-8", errors="replace")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        for encoding in (locale.getpreferredencoding(False), "mbcs"):
            if encoding.lower() == "utf-8":
                continue
            try:
                return raw.decode(encoding)
            except (LookupError, UnicodeDecodeError):
                continue
        return raw.decode("utf-8", errors="replace")


def _plan_step(item: Mapping[str, Any]) -> str:
    """Prefer the current todo/plan step, ignoring internal reasoning and unknown payloads."""
    steps = item.get("items")
    if isinstance(steps, list):
        steps = [{"step": row.get("text") or row.get("step"),
                  "status": "completed" if row.get("completed") else row.get("status")}
                 for row in steps[:20] if isinstance(row, Mapping)]
    else:
        steps = item.get("plan") or item.get("text") or item.get("step")
    return codex_broker_telemetry.normalize_plan({"plan": steps, "explanation": item.get("explanation")})[1]


class RunExecutionMixin:
    """Single-responsibility methods mixed into ``mcp_server.RunManager``."""

    def _broker_client(self, *, start: bool = False) -> Any:
        notify = False
        with self._broker_guard:
            if self.storage_error is None:
                try:
                    if start and (self.broker is None or (
                        isinstance(self.broker, runtime_broker.RuntimeBrokerClient)
                        and not getattr(self, "_broker_version_verified", False)
                    )):
                        self.broker = runtime_broker.start_or_connect_broker(self.data_dir, enable_ui=False)
                        self._broker_version_verified = True
                        notify = self._ui_attached
                    elif self.broker is None and (self.data_dir / "runtime-broker.json").is_file():
                        meta_status, _ = runtime_broker.broker_metadata_status(self.data_dir)
                        if meta_status != "dead":
                            self.broker = runtime_broker.RuntimeBrokerClient(self.data_dir)
                            self._broker_version_verified = False
                            notify = self._ui_attached
                except _BROKER_ERRORS:
                    self.broker = None
                    self._broker_version_verified = False
            client = self.broker
        # UI 附着是尽力通知；不能持发现锁等通知，失败也不能丢弃已连通的客户端。
        if notify and client is not None:
            self._notify_ui_attach(client)
        return client

    @staticmethod
    def _notify_ui_attach(client):
        try:
            client.attach_ui()
        except _BROKER_ERRORS:
            _LOG.debug("Broker UI attachment unavailable")

    def broker_version_mismatch_info(self) -> dict[str, Any] | None:
        if self.broker is None or not getattr(self.broker, "version_mismatch", False):
            return None
        detail = getattr(self.broker, "version_mismatch_detail", None)
        if isinstance(detail, dict):
            return dict(detail)
        return {
            "running_version": getattr(self.broker, "server_version", None),
            "expected_version": _server_version(),
        }

    def _broker_call(self, method: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        client = self._broker_client(start=method == "start_managed_turn")
        if client is None:
            return {"reason_code": "broker_unavailable"}
        try:
            return getattr(client, method)(*args, **kwargs)
        except _BROKER_ERRORS:
            # Never replay an ambiguous mutation; rediscover on the next call.
            if isinstance(client, runtime_broker.RuntimeBrokerClient):
                with self._broker_guard:
                    if self.broker is client:
                        self.broker = None
                        self._broker_version_verified = False
        return {"reason_code": "transport_lost"}

    def attach_ui(self) -> None:
        with self._broker_guard:
            self._ui_attached = True
            client = self.broker
        if client is not None:
            self._notify_ui_attach(client)
        else:
            self._broker_client()

    def detach_ui(self) -> None:
        self._ui_attached = False
        if self.broker is not None:
            self._broker_call("detach_ui")

    @staticmethod
    def _strip_sidecar_env(env: dict[str, str]) -> None:
        filtered = child_process_env(env)
        env.clear()
        env.update(filtered)

    def _managed_launch_context(self, resolved, *, home_id, home, cwd, mode, worktree, group_id,
                                codex_bin, profile_env=None, raw=False):
        """启动和断线恢复必须使用同一份配置隔离策略和进程池身份。"""
        source_home = codex_run.get_codex_home(self.codex_home)
        oauth = home_id == codex_oauth.OAUTH_PRIVATE_HOME_ID
        config = copy.deepcopy(resolved)
        if oauth:
            # 官方授权不能由任意层的自定义 provider 接管。
            for source in (config, config.get("base_cfg"), config.get("worker_cfg")):
                if isinstance(source, dict):
                    for key in ("model_providers", "provider_config", "base_url"):
                        source.pop(key, None)
        else:
            config.setdefault("environment", os.environ)
        instructions = codex_catalog.build_worker_developer_instructions(
            config.get("worker_cfg") or {}, allow_nested=False, extra_instructions=config.get("preset_instructions"),
        )
        if raw:
            instructions = codex_catalog.raw_output_instructions(instructions)
        sandbox = "read-only" if mode == "read-only" else "workspace-write"
        toml, credential_env, policy_hash = build_secret_free_app_server_config(
            config, sandbox_mode=sandbox, extra_instructions=instructions,
        )
        if oauth:
            toml = 'cli_auth_credentials_store = "file"' + chr(10) + toml
            env = codex_oauth.private_oauth_env(home)
        else:
            env = codex_run.build_worker_env(source_home, self.data_dir, cwd, runtime_codex_home=home, worktree=worktree)
            if profile_env is None:
                _, profile_env = codex_run.extract_shell_env_policy(resolved, config_mode="isolated")
            env.update(profile_env or {})
            env.update(credential_env)
        self._strip_sidecar_env(env)
        env["CODEX_HOME"] = str(home)
        launcher = codex_run._codex_launcher(codex_bin)
        cli = codex_run.probe_cli_capabilities(codex_bin, env=env)
        generation = self._hash_payload(env)
        with codex_catalog._workbench_config_lock(self.data_dir):
            codex_catalog._read_private_home_receipt(home, home_id)
            if oauth:
                if not codex_oauth.get_private_oauth_status(self.data_dir, source_home).get("ready"):
                    raise ValueError("Private OAuth authorization is no longer ready.")
                info = (home / "auth.json").stat()
                generation = self._hash_payload([generation, info.st_mtime_ns, info.st_ino])
            write_private_app_server_config(home, toml)
        return sandbox, {
            "cmd": [*launcher, "app-server", "--stdio"], "env": env,
            "pool_key": (home_id, generation, policy_hash, cli.get("version", ""), group_id),
        }

    def _reconcile_broker_run(self, run_id: str) -> dict[str, Any]:
        """Reconcile a detached broker run by supplying fresh secret-free app-server launch context."""
        spec = self._read_launch_spec(run_id)
        in_mem = self._runs.get(run_id)
        if bool((spec or {}).get("ephemeral_broker")) or (in_mem is not None and bool(in_mem.ephemeral_broker)):
            return {
                "ok": False,
                "reason_code": "ephemeral_not_reconcilable",
                "status": "error",
                "transport": "lost",
                "ephemeral": True,
                "diagnostic_output": "临时实时通道已断开（未持久化，不可恢复），请重新发起任务。",
                "finished_at": time.time(),
                "recovery": {"can_steer_live": False, "next_action": "none"},
            }
        if not spec or spec.get("backend") != "broker":
            return self._broker_call("reconcile_run", run_id)
        try:
            codex_home = codex_run.get_codex_home(self.codex_home)
            home_id = str(spec.get("home_id") or "default")
            home = codex_catalog.get_private_codex_home_by_id(self.data_dir, home_id)
            codex_catalog._read_private_home_receipt(home, home_id)
            cwd = Path(spec["cwd"])
            resolved = codex_catalog.resolve_effective_run_config(
                codex_home, self.data_dir,
                cli_model=(spec.get("effective") or {}).get("model"),
                cli_provider=(spec.get("effective") or {}).get("provider"),
                cli_effort=(spec.get("effective") or {}).get("effort"),
                preset=spec.get("preset"),
                cli_mode=spec.get("mode"),
                cli_config_mode="isolated",
                enforce_orchestrator_guard=False,
            )
            gid = spec.get("thread_group_id") or (self._load_persisted_state(run_id) or {}).get("thread_group_id") or run_id
            _, context = self._managed_launch_context(
                resolved, home_id=home_id, home=home, cwd=cwd, mode=spec.get("mode"),
                worktree=spec.get("worktree"), group_id=gid, codex_bin=codex_run.find_codex_bin(),
                raw=bool(spec.get("turn_raw", spec.get("raw"))),
            )
        except (OSError, ValueError, RuntimeError, TypeError, KeyError):
            return self._broker_call("reconcile_run", run_id)
        return self._broker_call("reconcile_run", run_id, **context)

    def _is_broker_offline(self) -> bool:
        """Return True when no live local runtime broker process is available."""
        with self._broker_guard:
            client = self.broker
            if client is not None and not isinstance(client, runtime_broker.RuntimeBrokerClient):
                return False
        try:
            status, _ = runtime_broker.broker_metadata_status(self.data_dir)
        except (OSError, ValueError, TypeError):
            return False  # 无法核实不等于离线。
        if status not in ("dead", "missing"):
            return False
        with self._broker_guard:
            if self.broker is not client:
                return False
            self.broker = None
            self._broker_version_verified = False
        return True

    def _read_broker_control_run(
        self, run_id: str, group_id: str | None = None,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        gid = group_id or run_id
        if not isinstance(gid, str) or not _RUN_ID_RE.fullmatch(gid):
            return None, None
        path = self.data_dir / "broker-control" / f"{gid}.json"
        try:
            info = path.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_size > 16 * 1024 * 1024
                    or getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)):
                return None, None
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
            with os.fdopen(os.open(path, flags), "rb") as stream:
                if not os.path.samestat(info, os.fstat(stream.fileno())):
                    return None, None
                raw = stream.read(16 * 1024 * 1024 + 1)
            if len(raw) > 16 * 1024 * 1024:
                return None, None
            journal = json.loads(raw.decode("utf-8-sig"), parse_constant=codex_catalog._reject_json_constant)
        except (OSError, ValueError, UnicodeError, RecursionError):
            return None, None
        if not isinstance(journal, dict):
            return None, None
        runs = journal.get("runs")
        rec = runs.get(run_id) if isinstance(runs, dict) else None
        return journal, (dict(rec) if isinstance(rec, dict) else None)

    def _persist_broker_terminal_sync(
        self,
        run_id: str,
        group_id: str,
        updates: dict[str, Any],
        *,
        groups: dict[str, Any] | None = None,
        ledger_updates: dict[str, Any] | None = None,
        ledger_event: tuple[str, str, str, str | None] | None = None,
        cancel_reason: str | None = None,
    ) -> None:
        """Persist reconciled terminal broker state across broker-control, state.json, and thread-groups.json."""
        now = time.time()
        finished_at = updates.get("finished_at")
        if type(finished_at) not in (int, float) or not math.isfinite(finished_at) or finished_at <= 0:
            finished_at = now
        if self.storage_error is None:
            # 终态归并先串行化组索引，防止迟到的离线快照逆序覆盖。
            if not getattr(groups, "locked", False):
                try:
                    with self._locked_groups() as locked:
                        self._persist_broker_terminal_sync(
                            run_id, group_id, updates, groups=locked, ledger_updates=ledger_updates,
                            ledger_event=ledger_event, cancel_reason=cancel_reason,
                        )
                except (OSError, ValueError, TypeError) as exc:
                    _LOG.warning("Group reconciliation failed for %s (%s, errno=%s)",
                                 run_id, type(exc).__name__, getattr(exc, "errno", None))
                return
            # 取消凭据与状态在同一把文件锁内提交，不覆盖先完成的任务。
            try:
                with self._locked_run_storage(groups):
                    if codex_telemetry.verified_run_directory(self.runs_dir, run_id) is None:
                        return
                    state_path = self._state_path(run_id)
                    if not codex_telemetry._regular_path(state_path, stat.S_ISREG):
                        return
                    with codex_run.run_state_lock(state_path):
                        raw = codex_catalog._read_json_object(state_path, reject_symlink=True)
                        if (raw and raw.get("status") in codex_recovery.TERMINAL_RUN_STATUSES
                                and raw.get("finished_at") is not None and raw.get("status") != updates.get("status")):
                            return
                        if raw and (raw.get("status") not in codex_recovery.TERMINAL_RUN_STATUSES or raw.get("finished_at") is None):
                            if cancel_reason:
                                self._write_cancel_flag(
                                    run_id, cancel_reason, float(finished_at),
                                    actor=ledger_event[0] if ledger_event else "system",
                                    reason_code=updates.get("reason_code"), cancel_reason=updates.get("cancel_reason"),
                                )
                            raw.update(updates)
                            raw["finished_at"] = finished_at
                            raw["updated_at"] = now
                            raw["in_flight_command"] = None
                            raw["remaining_timeout_sec"] = None
                            if updates.get("status") == "done":
                                raw["live_phase"] = "completed"
                            started_at = raw.get("started_at")
                            if type(started_at) in (int, float) and math.isfinite(started_at) and 0 < started_at <= finished_at:
                                dur = round(max(0.0, float(finished_at) - float(started_at)), 2)
                                raw["duration_sec"] = dur
                                raw["elapsed_sec"] = dur
                            codex_catalog.atomic_write_text(
                                state_path, json.dumps(raw, ensure_ascii=False, indent=2) + "\n",
                            )
                            self._invalidate_summary(run_id)
            except (OSError, ValueError, TypeError) as exc:
                _LOG.warning("Failed to persist broker state for %s (%s)", run_id, type(exc).__name__)
                if cancel_reason:
                    raise
            # 状态提交后再更新离线账本。
            if (ledger_updates or ledger_event) and isinstance(group_id, str) and _RUN_ID_RE.fullmatch(group_id):
                ctrl_path = self.data_dir / "broker-control" / f"{group_id}.json"
                try:
                    if ctrl_path.exists():
                        runtime_broker._regular(ctrl_path)
                        journal = json.loads(runtime_broker._read(ctrl_path), parse_constant=codex_catalog._reject_json_constant)
                        if isinstance(journal, dict):
                            runs_map = journal.setdefault("runs", {})
                            if not isinstance(runs_map, dict):
                                raise ValueError("Invalid broker history.")
                            rec = runs_map.get(run_id)
                            if not isinstance(rec, dict):
                                rec = {"run_id": run_id, "group_id": group_id}
                            if ledger_updates:
                                rec.update(ledger_updates)
                            runs_map[run_id] = rec
                            if ledger_event is not None:
                                actor, kind, disposition, reason = ledger_event
                                seq = (_positive_int(journal.get("control_seq")) or 0) + 1
                                journal["control_seq"] = seq
                                events = journal.setdefault("events", [])
                                if isinstance(events, list):
                                    events.append({
                                        "seq": seq, "run_id": run_id, "turn_id": (runs_map.get(run_id) or {}).get("turn_id"),
                                        "ts": now, "actor": actor, "kind": kind, "disposition": disposition,
                                        "reason_code": reason, "summary": kind.replace("_", " "),
                                    })
                                    journal["events"] = events[-100:]
                            runtime_broker._atomic_write(ctrl_path, runtime_broker._json(journal))
                            with self._cache_lock:
                                cache = getattr(self, "_control_journal_cache", None)
                                if cache is not None:
                                    cache.pop(group_id, None)
                except (OSError, ValueError, TypeError, RecursionError):
                    pass
            # 更新持锁读取的线程组，不再二次取锁。
            try:
                def _apply_to_groups(target_groups: dict[str, Any]) -> bool:
                    gid_found, group = self._group_for_run(target_groups, run_id)
                    if group is None and isinstance(group_id, str):
                        group = target_groups.get(group_id)
                    if not isinstance(group, dict) or group.get("head_run_id") != run_id:
                        return False
                    changed = False
                    if group.get("status") != updates.get("status"):
                        group["status"] = updates.get("status")
                        changed = True
                    if group.get("finished_at") != finished_at:
                        group["finished_at"] = finished_at
                        changed = True
                    sid = updates.get("session_id")
                    if sid and not group.get("session_id") and group.get("persist", True):
                        try:
                            group["session_id"] = codex_run.normalize_session_uuid(sid)
                            changed = True
                        except ValueError:
                            pass
                    if changed:
                        self._write_groups(target_groups)
                    return changed

                _apply_to_groups(groups)
            except (OSError, ValueError, TypeError) as exc:
                _LOG.warning("Group reconciliation failed for %s (%s, errno=%s)",
                             run_id, type(exc).__name__, getattr(exc, "errno", None))
        # 同步内存终态后再通知等待者。
        with self._lock:
            state = self._runs.get(run_id)
        if state is not None:
            with state.lock:
                if state.status not in codex_recovery.TERMINAL_RUN_STATUSES:
                    for key in ("status", "finished_at", "error", "diagnostic_output", "handoff_failure_reason",
                                "result", "reverse_handoff", "exit_code", "session_id", "reason_code",
                                "cancel_actor", "cancel_reason"):
                        if key in updates:
                            setattr(state, key, updates[key])
                    if isinstance(updates.get("last_agent_message"), str) and updates["last_agent_message"].strip():
                        state.last_agent_message = updates["last_agent_message"]
                    state.in_flight_command = None
                    if updates.get("status") == "done":
                        state.live_phase = "completed"
                    state.updated_at = now
                    if state.finished_at is not None:
                        state.duration_sec = round(max(0.0, float(state.finished_at) - float(state.started_at)), 2)
            self._notify_done(state)

    def _reconcile_offline_broker_run(
        self,
        data: dict[str, Any],
        *,
        groups: dict[str, Any] | None = None,
        force_settle: bool = False,
    ) -> dict[str, Any] | None:
        """Self-heal a running broker run from broker-control ledger or confirmed broker death."""
        run_id = data.get("run_id")
        if not isinstance(run_id, str) or not run_id or data.get("backend") != "broker":
            return None
        if data.get("status") in codex_recovery.TERMINAL_RUN_STATUSES and data.get("finished_at") is not None:
            return None
        group_id = str(data.get("thread_group_id") or run_id)
        journal, rec = self._read_broker_control_run(run_id, group_id)
        now = time.time()
        control_seq = _positive_int((journal or {}).get("control_seq")) or _positive_int(data.get("control_seq")) or 0

        # Branch 1: Broker ledger already recorded a terminal status (e.g. cancelled/done before MCP exited).
        if isinstance(rec, dict) and rec.get("status") in codex_recovery.TERMINAL_RUN_STATUSES:
            status = str(rec["status"])
            finished_at = rec.get("finished_at")
            if type(finished_at) not in (int, float) or not math.isfinite(finished_at) or finished_at <= 0:
                finished_at = now
            diag = codex_catalog._clean_optional_str(rec.get("diagnostic_output"))
            result = rec.get("result")
            handoff_reason = rec.get("handoff_failure_reason")
            exit_code = 0 if status in ("done", "partial", "blocked") else data.get("exit_code")
            err_text = (
                (codex_run.truncate_text(diag, 400) if diag else (rec.get("reason_code") or "Codex turn failed."))
                if status == "error"
                else (self._cancelled_error(rec) if status == "cancelled" else None)
            )
            updates: dict[str, Any] = {
                "status": status,
                "ok": status == "done",
                "finished_at": float(finished_at),
                "result": result,
                "reverse_handoff": rec.get("reverse_handoff"),
                "handoff_failure_reason": handoff_reason,
                "diagnostic_output": diag or data.get("diagnostic_output"),
                "exit_code": exit_code,
                "error": err_text, "reason_code": rec.get("reason_code"),
                "cancel_actor": rec.get("cancel_actor"), "cancel_reason": rec.get("cancel_reason"),
                "transport_state": "lost",
                "control_seq": control_seq,
            }
            if rec.get("thread_id"):
                updates["session_id"] = rec["thread_id"]
            if type(rec.get("completed_commands")) is int and rec["completed_commands"] >= 0:
                updates["completed_commands"] = max((_positive_int(data.get("completed_commands")) or 0), rec["completed_commands"])
            if isinstance(result, dict) and result.get("summary"):
                updates["work_digest"] = codex_run.truncate_text(str(result["summary"]), 120)
            raw_last_msg = rec.get("last_agent_message")
            if (handoff_reason in ("missing_structured_handoff", "incomplete_structured_handoff",
                                   "malformed_structured_handoff", "invalid_structured_handoff")
                    and result is None and exit_code in (0, None)
                    and isinstance(raw_last_msg, str) and raw_last_msg.strip()):
                updates["last_agent_message"] = _redact_credentials_text(raw_last_msg)[:16000]
            self._persist_broker_terminal_sync(run_id, group_id, updates, groups=groups)
            return {
                "run_id": run_id,
                "group_id": group_id,
                "status": status,
                "live_phase": "completed" if status == "done" else data.get("live_phase"),
                "thread_id": rec.get("thread_id") or data.get("session_id"),
                "turn_id": None,
                "finished_at": float(finished_at),
                "result": result,
                "reverse_handoff": rec.get("reverse_handoff"),
                "handoff_failure_reason": handoff_reason,
                "diagnostic_output": diag or data.get("diagnostic_output"),
                "last_agent_message": updates.get("last_agent_message"),
                "reason_code": rec.get("reason_code"), "error": err_text,
                "cancel_actor": rec.get("cancel_actor"), "cancel_reason": rec.get("cancel_reason"),
                "transport": "lost",
                "control_seq": control_seq,
                "completed_commands": updates.get("completed_commands", data.get("completed_commands", 0)),
                "ephemeral": bool(data.get("ephemeral_broker") or rec.get("ephemeral")),
                "recovery": {"can_steer_live": False, "next_action": "none"},
                "telemetry": {},
                "pending_questions": [],
            }

        # Branch 2: Broker is confirmed offline and ledger is still running (or missing).
        if not self._is_broker_offline():
            with self._cache_lock:
                self._first_offline_monotonic.pop(run_id, None)
            return None
        with self._lock:
            in_mem = self._runs.get(run_id)
        still_launching = bool(in_mem is not None and not in_mem.launch_confirmed)
        if still_launching:
            return None
        is_ephemeral = bool(data.get("ephemeral_broker") or (isinstance(rec, dict) and rec.get("ephemeral")))
        # 只计算连续观察到 Broker 离线的时间；镜像心跳不能延长宽限期。
        if not is_ephemeral and not force_settle:
            now_mono = time.monotonic()
            with self._cache_lock:
                first = self._first_offline_monotonic.setdefault(run_id, now_mono)
            if now_mono - first < 15.0:
                return None
        timestamps = [
            float(val)
            for src in (data, rec if isinstance(rec, dict) else {})
            for key in ("last_activity_at", "started_at")
            if type(val := src.get(key)) in (int, float) and math.isfinite(val) and 0 < float(val) <= now + 5.0
        ]
        last_act = min(now, max(timestamps)) if timestamps else now
        with self._cache_lock:
            self._first_offline_monotonic.pop(run_id, None)
            self._reconcile_attempts.pop(run_id, None)

        err_msg = (
            "临时实时通道已断开（未持久化，不可恢复），请重新发起任务。"
            if is_ephemeral
            else "托管 Broker 进程已离线，任务已中断；若上下文已保存可直接继续对话。"
        )
        reason_code = "ephemeral_transport_lost" if is_ephemeral else "broker_offline"
        session_id = (rec.get("thread_id") if isinstance(rec, dict) else None) or data.get("session_id")
        updates = {
            "status": "error",
            "ok": False,
            "finished_at": float(last_act),
            "error": err_msg,
            "reason_code": reason_code,
            "diagnostic_output": err_msg,
            "transport_state": "lost",
            "control_seq": control_seq,
        }
        if session_id:
            updates["session_id"] = session_id
        ledger_updates = {
            "status": "error",
            "finished_at": float(last_act),
            "reason_code": reason_code,
            "diagnostic_output": err_msg,
        }
        self._persist_broker_terminal_sync(
            run_id, group_id, updates, groups=groups, ledger_updates=ledger_updates,
        )
        return {
            "run_id": run_id,
            "group_id": group_id,
            "status": "error",
            "live_phase": data.get("live_phase"),
            "thread_id": session_id,
            "turn_id": None,
            "finished_at": float(last_act),
            "result": None,
            "reverse_handoff": data.get("reverse_handoff"),
            "handoff_failure_reason": None,
            "diagnostic_output": err_msg,
            "reason_code": reason_code,
            "transport": "lost",
            "control_seq": control_seq,
            "completed_commands": (_positive_int(data.get("completed_commands")) or 0),
            "ephemeral": is_ephemeral,
            "recovery": {"can_steer_live": False, "next_action": "none"},
            "telemetry": {},
            "pending_questions": [],
        }

    def _broker_summary_view(self, data, *, groups=None):
        """Fetch the live snapshot once, preserving the terminal fast path and reconciliation."""
        if data.get("backend") != "broker" or (
            data.get("status") in codex_recovery.TERMINAL_RUN_STATUSES and data.get("finished_at") is not None
        ):
            return None
        return self._refresh_transport(data, self._broker_call("get_run", data["run_id"]), groups=groups)

    def _refresh_transport(self, data, view, *, groups=None):
        """查询和后台镜像共用断线计时与对账，不重试有副作用的控制请求。"""
        rid = data["run_id"]
        status = view.get("status")
        if status is None:
            return self._reconcile_offline_broker_run(data, groups=groups) or view
        lost = view.get("transport") == "lost" and status not in codex_recovery.TERMINAL_RUN_STATUSES
        with self._cache_lock:
            self._first_offline_monotonic.pop(rid, None)
            if not lost:
                self._reconcile_attempts.pop(rid, None)
                return view
        if data.get("ephemeral_broker") or view.get("ephemeral"):
            return {
                **view, "status": "error", "ephemeral": True,
                "reason_code": view.get("reason_code") or "ephemeral_transport_lost",
                "diagnostic_output": view.get("diagnostic_output") or "临时实时通道已断开（未持久化，不可恢复），请重新发起任务。",
                "finished_at": view.get("finished_at") or time.time(),
                "recovery": {"can_steer_live": False, "next_action": "none"},
            }
        if not view.get("thread_id"):
            return view
        with self._cache_lock:
            next_try, delay = self._reconcile_attempts.get(rid, (0.0, 5.0))
            if time.monotonic() < next_try:
                return view
            # 长 RPC 期间也只允许一个读者发起对账；不能持锁等新客户端启动。
            ticket = (math.inf, delay)
            self._reconcile_attempts[rid] = ticket
        try:
            recovered = self._reconcile_broker_run(rid)
            if recovered.get("status") is not None:
                view = recovered
            return view
        finally:
            with self._cache_lock:
                if self._reconcile_attempts.get(rid) is ticket:
                    if view.get("transport") == "lost" and view.get("status") not in codex_recovery.TERMINAL_RUN_STATUSES:
                        self._reconcile_attempts[rid] = (time.monotonic() + delay, min(30.0, 2 * delay))
                    else:
                        self._reconcile_attempts.pop(rid, None)

    @staticmethod
    def _cancelled_error(view):
        detail = view.get("error")
        if isinstance(detail, str) and detail.strip():
            return sanitize_cancel_reason(detail)
        return cancel_message(view.get("reason_code"), view.get("cancel_reason"))

    def _broker_usage_baseline(self, data):
        """只读取直接父轮的快照，不递归合并 Broker 视图，也不按组扫描历史。"""
        fork = data.get("forked_from_run_id")
        parent_id = fork or data.get("parent_run_id")
        if not parent_id or parent_id == data.get("run_id"):
            return None
        try:
            parent = self._load_persisted_state(parent_id)
        except (OSError, TypeError, ValueError, RecursionError):
            return None
        if not parent:
            return None
        if not fork and (not data.get("thread_group_id")
                         or parent.get("thread_group_id") != data["thread_group_id"]
                         or (parent.get("session_id") and data.get("session_id")
                             and parent["session_id"] != data["session_id"])):
            return None
        total = _normalize_broker_usage_dict(parent.get("thread_total"))
        if total is not None:
            return total
        # 旧版 Broker 把线程累计值放在 usage/tokens_used；不能将新版增量当基线。
        first = not (parent.get("parent_run_id") or parent.get("forked_from_run_id"))
        if (parent.get("usage_source") not in (None, "thread/tokenUsage/updated")
                and not (first and parent.get("usage_source") in ("none", "private_rollout"))):
            return None
        tokens = parent.get("tokens_used")
        usage = _normalize_broker_usage_dict(parent.get("usage"))
        if type(tokens) is int and tokens >= 0 and (not usage or usage["total_tokens"] != tokens):
            return {"total_tokens": tokens}
        return usage

    def _broker_run_usage(self, data, total, last, *, source="thread/tokenUsage/updated"):
        """线程累计量留作下一轮基线；本轮只计增量，缺少可靠基线时不猜。"""
        inherited = data.get("forked_from_run_id") or (not data.get("retry_of_run_id") and (
            data.get("parent_run_id") or (type(data.get("turn_index")) is int and data["turn_index"] > 1)
        ))
        # 同一快照已结算时直接复用，父轮稍后过期不应改变历史增量。
        if (total is not None and data.get("thread_total") == total
                and data.get("usage_source") == source + ":delta" and type(data.get("tokens_used")) is int):
            return
        usage = total
        if total is not None:
            data["thread_total"] = total
        if inherited and total is not None:
            base = self._broker_usage_baseline(data)
            usage = None
            if base and total["total_tokens"] >= base["total_tokens"]:
                delta = total["total_tokens"] - base["total_tokens"]
                if (base.get("input_tokens", 0) + base.get("output_tokens", 0) != base["total_tokens"]
                        or total["input_tokens"] + total["output_tokens"] != total["total_tokens"]):
                    # 只有累计总数时，不能把父轮的分项算给子轮。
                    usage = {"total_tokens": delta}
                elif all(total[k] >= base.get(k, 0) for k in _USAGE_KEYS):
                    usage = {k: total[k] - base.get(k, 0) for k in (*_USAGE_KEYS, "total_tokens")}
                source += ":delta"
        if usage is None:
            usage, source = last, "last_token_usage" if last else "unknown"
        data["usage_source"] = source
        data["tokens_used"] = usage["total_tokens"] if usage else None
        data["usage"] = ({k: usage[k] for k in _USAGE_KEYS}
                         if usage and "input_tokens" in usage
                         and usage["input_tokens"] + usage["output_tokens"] == usage["total_tokens"] else None)

    def _broker_merge(self, data, *, view=None, groups=None):
        if data.get("backend") != "broker":
            return data
        if view is None:
            view = self._broker_summary_view(data, groups=groups)
        if view is None:
            view = {
                "status": data.get("status"), "thread_id": data.get("session_id"),
                "live_phase": data.get("live_phase"), "ephemeral": data.get("ephemeral_broker"),
                "observed": data.get("observed"), "transport": data.get("transport_state"),
                "control_seq": data.get("control_seq", 0), "recovery": {
                    "can_steer_live": False, "next_action": data.get("next_action", "none"),
                }, "telemetry": {}, "turn_id": None, "pending_questions": [],
                "in_flight_command": None, "completed_commands": data.get("completed_commands", 0),
                "result": data.get("result"), "finished_at": data.get("finished_at"),
                "reverse_handoff": data.get("reverse_handoff"),
                "diagnostic_output": data.get("diagnostic_output"),
                "reason_code": data.get("reason_code"), "error": data.get("error"),
                "cancel_actor": data.get("cancel_actor"), "cancel_reason": data.get("cancel_reason"),
                "handoff_failure_reason": data.get("handoff_failure_reason"),
            }
        broker_activity = view.get("last_activity_at")
        if type(broker_activity) in (int, float) and math.isfinite(broker_activity) and broker_activity > 0:
            data["last_activity_at"] = max(float(data.get("last_activity_at") or 0), float(broker_activity))
        status = view.get("status")
        seq = view.get("guidance_seq")
        broker_pulse = type(seq) is int and seq >= 0
        if not broker_pulse and status not in codex_recovery.TERMINAL_RUN_STATUSES:
            # 旧版 Broker 不认识 after_guidance_seq。不能让本地默认值伪装成它支持该参数。
            data.pop("guidance_seq", None)
        if status is None:
            data.update(can_steer_live=False, active_turn_id=None, transport_state="lost", pending_question=None)
            if data.get("status") not in codex_recovery.TERMINAL_RUN_STATUSES:
                in_mem = self._runs.get(data.get("run_id") or "")
                still_launching = bool(in_mem is not None and not in_mem.launch_confirmed)
                if bool(data.get("ephemeral_broker")) and not still_launching:
                    data.update(
                        status="error",
                        ok=False,
                        error=data.get("error") or "临时实时通道已断开（未持久化，不可恢复），请重新发起任务。",
                        finished_at=data.get("finished_at") or time.time(),
                        next_action="none",
                        can_resume_next_turn=False,
                    )
                elif still_launching:
                    data["next_action"] = "wait"
                    data["transport_state"] = None
                else:
                    data["next_action"] = "reconcile"
            loop_reason = data.get("health_reason") if data.get("health") == "loop_warning" else None
            data.update(dict(zip(("health", "health_reason", "idle_sec"),
                                 _run_health(data.get("status", ""), data.get("last_activity_at") or 0,
                                             loop_reason, time.time()))))
            data["steer_unavailable_reason"] = codex_broker_telemetry.format_steer_unavailable_reason(data)
            return data
        active = status not in codex_recovery.TERMINAL_RUN_STATUSES
        telemetry = view.get("telemetry") or {}
        recovery = view.get("recovery") or {}
        pending = view.get("pending_questions") or []
        plan = (telemetry.get("turn/plan/updated") or {}).get("plan")
        data.update(status=status, ok=status == "done", session_id=view.get("thread_id") or data.get("session_id"),
                    live_phase=view.get("live_phase") or codex_broker_telemetry.compute_live_phase(
                        status, in_flight_command=view.get("in_flight_command"),
                        completed_commands=view.get("completed_commands") or 0,
                        saw_any_event=bool((telemetry.get("activity_events") or telemetry.get("command_events")))),
                    ephemeral_broker=bool(data.get("ephemeral_broker") or view.get("ephemeral")),
                    observed=view.get("observed") if isinstance(view.get("observed"), dict) else data.get("observed"),
                    active_turn_id=view.get("turn_id") if active else None, transport_state=view.get("transport"),
                    control_seq=view.get("control_seq", 0), pending_question=_pending_question(pending[0]) if pending else None,
                    can_steer_live=recovery.get("can_steer_live", False),
                    live_diff_preview=(
                        _control_text((telemetry.get("turn/diff/updated") or {}).get("diff"), 8192)
                        or _control_text(data.get("live_diff_preview"), 8192)
                    ),
                    live_plan_preview=[{"step": _control_text(x.get("step"), 256), "status": _control_text(x.get("status"), 32)}
                                       for x in (plan[:20] if isinstance(plan, list) else []) if isinstance(x, dict)])
        broker_commands = view.get("completed_commands")
        if type(broker_commands) is int and broker_commands >= 0:
            data["completed_commands"] = max((_positive_int(data.get("completed_commands")) or 0), broker_commands)
        inflight = _pulse_brief(view.get("in_flight_command"), 240) if active else ""
        data["in_flight_command"] = _control_text(inflight, 240) or None
        if broker_pulse and seq >= (_positive_int(data.get("guidance_seq")) or 0):
            pulse = Pulse()
            pulse.restore(view)
            # 仅接受脱敏、限长的公开字段；活动时间沿用上方对迟到快照的单调合并。
            pulse.last_activity_at = data.get("last_activity_at") or 0
            data.update(pulse.snapshot())
        if not broker_pulse or not active or not view.get("health"):
            loop_reason = data.get("health_reason") if data.get("health") == "loop_warning" else None
            data.update(dict(zip(("health", "health_reason", "idle_sec"),
                                 _run_health(status, data.get("last_activity_at") or 0, loop_reason, time.time()))))
        data["steer_unavailable_reason"] = codex_broker_telemetry.format_steer_unavailable_reason(data)
        for field in ("cancel_actor", "cancel_reason", "reason_code"):
            if view.get(field):
                data[field] = view[field]
        if active:
            data["next_action"] = recovery.get("next_action", "wait")
        else:
            result = view.get("result")
            diag = codex_catalog._clean_optional_str(view.get("diagnostic_output"))
            handoff_reason = view.get("handoff_failure_reason")
            raw_last_msg = view.get("last_agent_message")
            finished_at = view.get("finished_at")
            data.update(finished_at=finished_at, result=result, reverse_handoff=view.get("reverse_handoff"),
                        reason_code=view.get("reason_code") or data.get("reason_code"),
                        exit_code=0 if status in ("done", "partial", "blocked") else None,
                        error=((codex_run.truncate_text(diag, 400) if diag else (view.get("error") or view.get("reason_code") or "Codex turn failed."))
                               if status == "error"
                               else (self._cancelled_error(view) if status == "cancelled" else None)),
                        diagnostic_output=diag or data.get("diagnostic_output"),
                        handoff_failure_reason=handoff_reason)
            started_at = data.get("started_at")
            if (type(finished_at) in (int, float) and math.isfinite(finished_at)
                    and type(started_at) in (int, float) and math.isfinite(started_at) and 0 < started_at <= finished_at):
                dur = round(max(0.0, float(finished_at) - float(started_at)), 2)
                data["duration_sec"] = dur
                data["elapsed_sec"] = dur
            if (handoff_reason in ("missing_structured_handoff", "incomplete_structured_handoff",
                                   "malformed_structured_handoff", "invalid_structured_handoff")
                    and result is None and isinstance(raw_last_msg, str) and raw_last_msg.strip()):
                data["last_agent_message"] = _redact_credentials_text(raw_last_msg)[:16000]
            if isinstance(result, dict) and result.get("summary"):
                data["work_digest"] = codex_run.truncate_text(str(result["summary"]), 120)
            if data.get("ephemeral_broker"):
                data["next_action"] = "none"
                data["can_resume_next_turn"] = False
        notice = telemetry.get("thread/tokenUsage/updated")
        token_usage = notice.get("tokenUsage") if isinstance(notice, dict) else None
        obs_model = (data.get("observed") or {}).get("model") if isinstance(data.get("observed"), dict) else None
        eff_model = (data.get("effective") or {}).get("model") if isinstance(data.get("effective"), dict) else data.get("model")
        model_changed = bool(obs_model and eff_model and obs_model != eff_model)
        if isinstance(token_usage, dict):
            cw = _positive_int(token_usage.get("modelContextWindow")) or _positive_int(token_usage.get("model_context_window"))
            data["context_window"] = _merge_context_window(
                data.get("context_window"), cw, allow_fallback_override=model_changed,
            )
            last_u = _normalize_broker_usage_dict(token_usage.get("last") or token_usage.get("last_token_usage"))
            if last_u and (last_u.get("input_tokens", 0) > 0 or last_u.get("total_tokens", 0) > 0):
                data["last_turn_usage"] = last_u
                data["last_turn_usage_source"] = "last_token_usage"
                data.update(_context_fields(data.get("context_window"), last_u))
            tot_u = _normalize_broker_usage_dict(token_usage.get("total") or token_usage.get("total_token_usage"))
            if tot_u or last_u:
                self._broker_run_usage(data, tot_u, last_u)
        # 历史轮次查询也会经过这里，不能用最新 rollout 的线程总数覆盖已结束轮次。
        if data.get("last_turn_usage") is None and data.get("codex_home_mode") == "private" and data.get("session_id"):
            home_id = data.get("home_id") or "default"
            try:
                private_home = self._managed_rollout_home(home_id)
                rollout = self._probe_private_rollout(private_home, str(data["session_id"])) if private_home else None
                if self._rollout_cache_valid(rollout, private_home, str(data["session_id"])):
                    with self._cache_lock:
                        if len(self._rollout_usage_cache) > 256:
                            self._rollout_usage_cache.clear()
                        rdata, _ = codex_telemetry.parse_rollout_tail(rollout, self._rollout_usage_cache)
                    data["context_window"] = _merge_context_window(
                        data.get("context_window"), rdata.get("model_context_window")
                    )
                    last_u = _normalize_broker_usage_dict(rdata.get("last_token_usage"))
                    if last_u and (last_u.get("input_tokens", 0) > 0 or last_u.get("total_tokens", 0) > 0):
                        data["last_turn_usage"] = last_u
                        data["last_turn_usage_source"] = "last_token_usage"
                        data.update(_context_fields(data.get("context_window"), last_u))
            except (OSError, ValueError):
                pass
        last_usage = data.get("last_turn_usage") if isinstance(data.get("last_turn_usage"), dict) else None
        data.update(_context_fields(data.get("context_window"), last_usage))
        return data

    @staticmethod
    def _rollout_cache_valid(rollout, home, sid):
        try:
            return (rollout is not None and isinstance(sid, str) and rollout.is_relative_to(home / "sessions")
                    and rollout.name.lower().endswith(f"-{sid.lower()}.jsonl")
                    and not any(_data_path_is_link(p) for p in (rollout, *rollout.parents) if p.is_relative_to(home))
                    and rollout.is_file())
        except (OSError, ValueError):
            return False

    def _probe_private_rollout(self, home, sid):
        key = (home, sid)
        now = time.monotonic()
        # 查询侧也缓存未找到的结果。先登记探测，避免多个 HTTP 线程同时遍历目录。
        with self._cache_lock:
            previous = self._rollout_probes.get(key)
            if previous and now - previous[0] < 3.0:
                return previous[1]
            if len(self._rollout_probes) >= 256:
                self._rollout_probes.pop(next(iter(self._rollout_probes)))
            self._rollout_probes[key] = (now, None)
        found = _find_private_rollout(home, sid)
        with self._cache_lock:
            if self._rollout_probes.get(key) == (now, None):
                self._rollout_probes[key] = (now, found)
        return found

    @staticmethod
    def _broker_activity_key(event):
        kind = event.get("kind")
        item_id = str(event.get("item_id") or "")
        if kind in ("commentary", "steer", "question_answer"):
            detail = _control_text(_clean_error_text(event.get("text")), 120)
        else:
            detail = codex_broker_telemetry.normalize_item_status(event.get("status"), started=False)
        return kind, item_id, detail

    @staticmethod
    def _broker_activity_events(view, *, started_at=None):
        """Use the same payload and IDs for live overlays and the durable mirror."""
        telemetry = view.get("telemetry") if isinstance(view, Mapping) else None
        if not isinstance(telemetry, Mapping):
            return
        events = telemetry.get("activity_events")
        if not isinstance(events, list) or not events:
            events = telemetry.get("command_events")
        if not isinstance(events, list):
            return
        for raw in events:
            if not isinstance(raw, Mapping):
                continue
            kind = raw.get("kind") or "command"
            item_id = str(raw.get("item_id") or "")
            status = codex_broker_telemetry.normalize_item_status(raw.get("status"), started=False)
            event = {"kind": kind, "item_id": item_id}
            if kind == "command":
                command = _control_text(_pulse_brief(raw.get("command"), 4096), 4096)
                label = raw.get("display_command") or codex_run.strip_shell_wrapper(command)
                display = _control_text(_pulse_brief(label, 240), 240)
                output = _control_text(_clean_error_text(raw.get("output")), 12000)
                exit_code = raw.get("exit_code")
                event.update(command=command, display_command=display, status=status,
                             exit_code=exit_code if status != "in_progress" and type(exit_code) is int else None,
                             output=output)
            elif kind == "file_change":
                changes = raw.get("changes")
                event.update(status=status, changes=[
                    {"path": _control_text(change.get("path"), 240),
                     "kind": _control_text(str(change.get("kind") or "modify"), 120)}
                    for change in (changes if isinstance(changes, list) else []) if isinstance(change, Mapping)
                ])
            elif kind == "commentary":
                event["text"] = _control_text(_clean_error_text(raw.get("text")), 2000)
            elif kind in ("steer", "question_answer"):
                if raw.get("disposition", "accepted") != "accepted":
                    continue
                event.update(actor=_control_text(raw.get("actor"), 32), disposition="accepted",
                             text=_control_text(runtime_broker._redact_control_activity_text(
                                 _clean_error_text(raw.get("text"))), 2048))
                attachments = raw.get("attachments")
                if isinstance(attachments, Mapping):
                    safe_attachments = {}
                    images = attachments.get("images")
                    if type(images) is int and images >= 0:
                        safe_attachments["images"] = images
                    labels = attachments.get("context_files")
                    if isinstance(labels, list):
                        safe_attachments["context_files"] = runtime_broker._control_attachment_labels(labels)
                    if safe_attachments:
                        event["attachments"] = safe_attachments
            else:
                continue
            stamp = raw.get("ts")
            if not item_id:
                # The broker buffer can slide between polls, so its list index is not an identity.
                sig = json.dumps([stamp, event], sort_keys=True, ensure_ascii=True, separators=(",", ":"))
                event["item_id"] = "broker-live-" + hashlib.sha256(sig.encode("ascii")).hexdigest()[:24]
            if type(stamp) in (int, float) and math.isfinite(stamp):
                if type(started_at) in (int, float) and math.isfinite(started_at):
                    event["ts"] = round(max(0, stamp - started_at), 2)
                if kind in ("steer", "question_answer"):
                    event["wall_ts"] = float(stamp)
            yield event

    def _append_event(self, state: RunState, event_payload: dict[str, Any], *, pulse_kind: str | None = None) -> None:
        with state.lock:
            if not state._broker_pulse:
                state.pulse.record_event({**event_payload, "kind": pulse_kind} if pulse_kind else event_payload)
            state.seq += 1
            state.updated_at = time.time()
            event_payload["seq"] = state.seq
            event_payload.setdefault("ts", round(state.updated_at - state.started_at, 2))
            state.events.append(event_payload)
        ev_path = self._events_path(state.run_id)
        try:
            if not state._last_state_write:
                ev_path.parent.mkdir(parents=True, exist_ok=True)
            with ev_path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(event_payload, ensure_ascii=False) + "\n")
        except OSError:
            if not state.events_persistence_degraded:
                state.events_persistence_degraded = True
                warning = "events_persistence_degraded: failed to persist run events to events.jsonl"
                if warning not in state.warnings:
                    state.warnings.append(warning)

    def _notify_guidance(self) -> None:
        # 与 wait_runs 的检查和入睡共用代数，通知时绝不能持有 state.lock。
        with self._any_done_cond:
            self._guidance_generation += 1
            self._any_done_cond.notify_all()

    def _publish_exec_progress(self, state: RunState, *, force: bool = False, idle: bool = False) -> None:
        with state.lock:
            previous = state.pulse.health
            state.pulse.refresh(state.status, state.last_activity_at, time.time())
            notify = state.take_guidance_notification()
            force = force or notify or previous != state.pulse.health
            # _persist_state 仅在通过节流、取得快照后递增序号。后续任一快照都能消掉
            # 待写标记，只有被节流且再无输出的最后一次进展需要空闲轮询补刷。
            if idle and not force and state._pending_progress_snapshot != state._snapshot_seq:
                return
            state._pending_progress_snapshot = state._snapshot_seq
        if notify:
            self._notify_guidance()
        self._persist_state(state, force=force)

    def _notify_done(self, state: RunState) -> None:
        state.done_event.set()
        with self._any_done_cond:
            self._any_done_cond.notify_all()

    def _execute_broker(self, state, codex_bin, resolved, home, batch, fork_session, fork_turn, profile_env):
        """始终释放启动等待者；镜像异常也必须有可查询的终态。"""
        try:
            self._mirror_broker(state, codex_bin, resolved, home, batch, fork_session, fork_turn, profile_env)
        except Exception as exc:
            with state.lock:
                if state.launch_rolled_back:
                    return
                if state.status not in codex_recovery.TERMINAL_RUN_STATUSES:
                    state.launch_failed = not state.launch_confirmed
                    state.status = "error"
                    state.reason_code = "invalid_launch" if state.launch_failed else "broker_mirror_failed"
                    state.error = f"Managed task synchronization failed ({type(exc).__name__})."
                    state.finished_at = state.updated_at = time.time()
            with suppress(OSError, ValueError, TypeError):
                self._persist_state(state, force=True)
            self._notify_done(state)
            if state.launch_confirmed:
                self._record_group_session(state)
        finally:
            state.launch_event.set()

    def _mirror_broker(self, state, codex_bin, resolved, home, batch, fork_session, fork_turn, profile_env):
        """Mirror durable broker state for legacy history; never own the transport."""
        run_dir = self._state_path(state.run_id).parent
        submitting = False
        try:
            cwd = Path(state.cwd)
            sandbox, context = self._managed_launch_context(
                resolved, home_id=state.home_id, home=home, cwd=cwd, mode=state.mode, worktree=state.worktree,
                group_id=state.thread_group_id, codex_bin=codex_bin, profile_env=profile_env, raw=state.raw,
            )
            images = [{**item, "path": item["staged_path"]} for item in (batch or {}).get("images", ())]
            launch_args = dict(
                run_id=state.run_id, cwd=cwd, run_dir=run_dir, **context,
                thread_id=state.resume_session_id, fork_from_thread_id=fork_session, fork_last_turn_id=fork_turn,
                input_items=AppServerClient.build_user_inputs(state.prompt, staged_images=images),
                thread_options={"sandbox": sandbox, "model": state.model, "approval_policy": "never", "ephemeral": bool(state.ephemeral_broker)},
                turn_options={"output_schema": None if state.raw else json.loads(codex_run.DEFAULT_SCHEMA.read_text(encoding="utf-8")),
                              "effort": state.effort, "model": state.model},
                artifact_registry=self.artifact_registry, initial_handoff_batch_seq=state.handoff_batch_seq,
                initial_handoff_bytes=state.handoff_run_bytes, worktree=state.worktree, timeout_sec=state.timeout_sec,
                idle_timeout_sec=state.idle_timeout_sec,
                **({"lenient_handoff": True} if state.lenient_handoff else {}),
            )
            submitting = True
            try:
                view = self._broker_call("start_managed_turn", state.thread_group_id, **launch_args)
            except CapacityExhaustedError as exc:
                view = exc.payload()  # 嵌入式 Broker 与 IPC 统一走明确的投递前拒绝路径。
            with state.lock:
                abandoned = state.launch_rolled_back
                if not abandoned:
                    reason = view.get("reason_code")
                    # 只有明确的投递前拒绝才允许删除启动资产。回包丢失时仍通过 get_run 对账。
                    pre_start_rejection = not view.get("turn_id") and reason in _PRE_START_REJECTION_CODES
                    state.launch_confirmed = not pre_start_rejection
                    state.launch_failed = pre_start_rejection
                    if state.launch_failed:
                        if reason in ("model_capacity_exhausted", "capacity_exhausted"):
                            state.capacity_error = CapacityExhaustedError(
                                view.get("active_runs", 0), view.get("max_concurrent_runs", 5),
                                model=view.get("model"), model_limit=view.get("model_limit"),
                                active_run_ids=view.get("active_run_ids", ()),
                            )
                        detail = view.get("error") or view.get("diagnostic_output") or reason or (
                            "The runtime broker rejected the managed launch."
                        )
                        detail = str(detail)
                        state.reason_code = str(reason) if reason else None
                        state.error = f"{reason}: {detail}" if reason and str(reason) not in detail else detail
                        state.diagnostic_output = view.get("diagnostic_output") or state.diagnostic_output
                        state.status = "error"
                        state.finished_at = time.time()
            if abandoned:
                if view.get("status") not in codex_recovery.TERMINAL_RUN_STATUSES:
                    self._broker_call("interrupt_turn", state.run_id, actor="system", reason="Launch timed out.")
                return
            if not state.launch_failed:
                self._persist_state(state, force=True)
        except (OSError, ValueError, RuntimeError, KeyError, TypeError, AttributeError):
            with state.lock:
                if state.launch_rolled_back:
                    return
                if submitting:
                    state.launch_confirmed = True
                    state.launch_failed = False
                else:
                    state.launch_failed = True
                    state.reason_code = "invalid_launch"
                    state.status, state.error = "error", "Could not prepare the managed launch."
                    state.finished_at = time.time()
            view = {"reason_code": "delivery_unknown"}
        if state.launch_failed:
            # start_run 负责撤销占位和已知文件，唤醒后不得再创建这些文件。
            self._notify_done(state)
            return
        state.launch_event.set()
        prev_sig = None
        seen_broker_events = {self._broker_activity_key(event) for event in state.events
                              if event.get("kind") in _BROKER_ACTIVITY_KINDS}
        last_write = time.monotonic()
        while not self._broker_stop.is_set():
            snapshot = state.to_summary_dict()
            view = self._refresh_transport(snapshot, view)
            restored = self._broker_merge(snapshot, view=view)
            with state.lock:
                if state.status in codex_recovery.TERMINAL_RUN_STATUSES and state.status != restored.get("status"):
                    break  # 迟到的 RPC 不能覆盖离线取消或已提交的终态。
                for field in ("cancel_actor", "cancel_reason", "status", "session_id", "result", "exit_code", "error", "finished_at", "reverse_handoff", "handoff_failure_reason", "diagnostic_output", "live_phase", "ephemeral_broker"):
                    setattr(state, field, restored.get(field))
                if restored.get("reason_code"):
                    state.reason_code = str(restored["reason_code"])
                if isinstance(restored.get("last_agent_message"), str) and restored["last_agent_message"].strip():
                    state.last_agent_message = restored["last_agent_message"]
                if restored.get("live_diff_preview"):
                    state.live_diff_preview = str(restored["live_diff_preview"])
                if isinstance(restored.get("observed"), dict):
                    state.observed.update({k: restored["observed"].get(k) for k in ("model", "effort") if restored["observed"].get(k)})
                if restored.get("context_window"):
                    state.context_window = restored["context_window"]
                if isinstance(restored.get("last_turn_usage"), dict):
                    state.last_turn_usage = dict(restored["last_turn_usage"])
                self._restore_broker_usage(state, restored)
                restored_activity = restored.get("last_activity_at")
                if type(restored_activity) in (int, float) and math.isfinite(restored_activity) and restored_activity > 0:
                    state.last_activity_at = max(state.last_activity_at, float(restored_activity))
                # 新 Broker 已对真实事件计数。镜像只补时间线，不把轮询缓冲重放为新的脉搏。
                state._broker_pulse = "guidance_seq" in restored
                if state._broker_pulse:
                    state.pulse.restore(restored)
                before_seq = state.seq
                for event in self._broker_activity_events(view, started_at=state.started_at):
                    event_key = self._broker_activity_key(event)
                    if event_key in seen_broker_events:
                        continue
                    seen_broker_events.add(event_key)
                    self._append_event(state, event)
                    if (not state._broker_pulse and event["kind"] == "command" and event["status"] != "in_progress"
                            and state.record_command_completion(event["item_id"])):
                        state.record_command_outcome(event["display_command"], event["exit_code"], event["output"])
                broker_commands = restored.get("completed_commands")
                if type(broker_commands) is int and broker_commands >= 0:
                    # start 回包可能只有计数；get_run 稍后才提供对应 ID，不能再次累加。
                    state._anonymous_commands = max(0, broker_commands - len(state._completed_ids))
                state.in_flight_command = (
                    restored.get("in_flight_command")
                    if state.status not in codex_recovery.TERMINAL_RUN_STATUSES else None
                )
                plan = restored.get("live_plan_preview")
                plan_sig = json.dumps(plan if isinstance(plan, list) else [], sort_keys=True, ensure_ascii=False)
                cur_sig = (
                    restored.get("tokens_used"), restored.get("completed_commands"),
                    restored.get("in_flight_command"), restored.get("control_seq"),
                    restored.get("live_diff_preview"), plan_sig, state.status, state.session_id,
                    state.live_phase, state.reason_code, restored.get("transport_state"),
                    restored.get("active_turn_id"), restored.get("pending_question"),
                    state.guidance_seq, state.pulse.latest_event, state.pulse.latest_commentary, state.pulse.health,
                )
                changed = cur_sig != prev_sig or state.seq != before_seq
                if changed and prev_sig is not None and not state._broker_pulse:
                    state.last_activity_at = max(state.last_activity_at, time.time())
                prev_sig = cur_sig
                if state.finished_at is not None:
                    state.duration_sec = round(max(0, state.finished_at - state.started_at), 2)
                terminal = state.status in codex_recovery.TERMINAL_RUN_STATUSES
                persist = changed or terminal or time.monotonic() - last_write >= 10.0
                if persist:
                    state.updated_at = time.time()
                if terminal and (not state.saw_usage or state.last_turn_usage is None):
                    self._backfill_usage_from_private_rollout(state, force=True)
                notify = state._broker_pulse and state.take_guidance_notification()
            if notify:
                self._notify_guidance()
            if persist:
                try:
                    self._persist_state(state, force=True)
                    last_write = time.monotonic()
                except (OSError, ValueError):
                    pass
            if terminal:
                break
            if not self._broker_stop.wait(0.5):
                view = self._broker_call("get_run", state.run_id)
        if state.status in codex_recovery.TERMINAL_RUN_STATUSES:
            self._notify_done(state)
            self._record_group_session(state)
            try:
                self._append_ledger(state.to_summary_dict(), state.raw_image_paths)
            except (OSError, ValueError):
                pass

    def _execute_worker(
        self,
        state: RunState,
        cmd: list[str],
        log_file: Path,
        output_file: Path,
        timeout: int,
        stdin_prompt: str | None = None,
        secret_env: Mapping[str, str] | None = None,
    ) -> None:
        proc: subprocess.Popen[str] | None = None
        timer: threading.Timer | None = None
        finishing = timed_out = False
        idle_timeout_error: str | None = None
        idle_timeout = state.idle_timeout_sec
        stop_readers = threading.Event()
        active_pipes = set()
        lines: queue.Queue[tuple[bool, str | None]] = queue.Queue(maxsize=256)
        stderr_tail: deque[str] = deque(maxlen=12)
        extra_secrets = tuple((secret_env or {}).values())
        log_head: list[str] = []
        log_tail: deque[str] = deque(maxlen=128)
        raw_output = ""
        review_stdout: deque[str] = deque(maxlen=256)
        review_response: deque[str] = deque(maxlen=256)
        in_response = False
        pipes_stuck = False
        fallback: dict[str, Any] = {}

        def enqueue(stderr: bool, line: str | None) -> None:
            while not stop_readers.is_set():
                try:
                    lines.put((stderr, line), timeout=0.1)
                    return
                except queue.Full:
                    continue

        def drain(pipe: Any, stderr: bool) -> None:
            try:
                with pipe:
                    for raw_line in pipe:
                        if stop_readers.is_set():
                            break
                        with state.lock:
                            state.record_activity(time.time())
                        enqueue(stderr, _decode_worker_line(raw_line, is_stderr=stderr))
            except (OSError, ValueError):
                pass
            finally:
                enqueue(stderr, None)

        def on_timeout(*, idle: bool = False) -> None:
            nonlocal timed_out, idle_timeout_error
            with state.lock:
                if (proc is None or finishing or timed_out or state.status != "running"
                        or proc.poll() is not None):
                    return
                if idle and time.time() - state.last_activity_at < idle_timeout:
                    return
                timed_out = True
                if idle:
                    idle_timeout_error = f"连续无输出卡死超时 ({idle_timeout}s)"
                    state.error = idle_timeout_error
            codex_run.terminate_process_tree(proc)

        try:
            with state.lock:
                if state.status == "cancelled":
                    return
            worker_env = codex_run.build_worker_env(
                codex_run.get_codex_home(self.codex_home), self.data_dir, Path(state.cwd),
                runtime_codex_home=state.runtime_codex_home,
                worktree=state.worktree,
            )
            if secret_env:
                worker_env.update(secret_env)
            popen_kwargs: dict[str, Any] = {
                "stdin": subprocess.PIPE if stdin_prompt is not None else subprocess.DEVNULL,
                "stdout": subprocess.PIPE,
                "stderr": subprocess.PIPE,
                "env": child_process_env(worker_env),
            }
            if os.name == "nt":
                popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            else:
                popen_kwargs["start_new_session"] = True
            proc = subprocess.Popen(cmd, **popen_kwargs)
            with state.lock:
                if state.status == "cancelled" or state.launch_rolled_back:
                    return  # finally 负责回收 Popen 交接期间被取消的进程。
                state.process = proc
                state.pid = proc.pid
                state.process_create_time = codex_run.get_process_create_time(proc.pid)
                state.owner_instance_id = self.owner_instance_id
                state.owner_pid = self.owner_pid
                state.owner_process_create_time = self.owner_process_create_time
                state.launch_confirmed = True
                state.updated_at = time.time()
            self._persist_state(state, force=True)
            state.launch_event.set()

            if timeout > 0:
                timer = threading.Timer(timeout, on_timeout)
                timer.daemon = True
                timer.start()
            for stderr, pipe in ((False, proc.stdout), (True, proc.stderr)):
                threading.Thread(target=drain, args=(pipe, stderr), daemon=True).start()
                active_pipes.add(pipe)
            if stdin_prompt is not None:
                def write_stdin_prompt() -> None:
                    if proc is None or proc.stdin is None:
                        return
                    try:
                        proc.stdin.write(stdin_prompt.encode("utf-8"))
                        proc.stdin.flush()
                    except OSError:
                        pass
                    finally:
                        try:
                            proc.stdin.close()
                        except OSError:
                            pass
                threading.Thread(target=write_stdin_prompt, daemon=True).start()
                active_pipes.add(proc.stdin)

            open_pipes = 2
            next_cancel_poll = 0.0
            state_path = self._state_path(state.run_id)
            abort_at: float | None = None
            piped_exit_at: float | None = None
            log_file = self._run_file(state.run_id, log_file.name)
            with log_file.open("w", encoding="utf-8", newline='\n', buffering=1) as log:
                while open_pipes or proc.poll() is None:
                    now = time.monotonic()
                    if proc.poll() is not None and open_pipes:
                        piped_exit_at = piped_exit_at or now
                        if now - piped_exit_at >= 1:
                            pipes_stuck = True
                            break
                    if now >= next_cancel_poll and proc.poll() is None:
                        next_cancel_poll = now + 0.15
                        if flag := codex_run.read_run_cancellation(state_path):
                            with state.lock:
                                state.status = "cancelled"
                                state.error = flag.get("reason") or "Cancelled by user."
                                state.finished_at = flag.get("cancelled_at") or time.time()
                            break  # The owner reaps its own Popen in finally.
                    with state.lock:
                        aborting = timed_out or state.status == "cancelled"
                    if aborting:
                        abort_at = abort_at or now
                        if now - abort_at >= 1:
                            break
                    try:
                        stderr, raw_line = lines.get(timeout=0.1)
                    except queue.Empty:
                        if proc.poll() is None:
                            with state.lock:
                                backfilled = (not state._stdout_last_turn_usage and state.session_id
                                              and state.codex_home_mode == "private"
                                              and self._backfill_usage_from_private_rollout(state, force=False))
                            # 复用现有管道轮询检测静默，无需额外线程或依赖状态查询。
                            self._publish_exec_progress(state, idle=not backfilled)
                            if idle_timeout:
                                on_timeout(idle=True)
                        continue
                    if raw_line is None:
                        open_pipes -= 1
                        continue
                    raw_line = codex_run.redact_secret_values(raw_line, extra_secrets)
                    safe_line = _redact_credentials_text(raw_line)
                    log.write(safe_line)
                    if len(log_head) < 128:
                        log_head.append(safe_line[:8192])
                    else:
                        log_tail.append(safe_line[:8192])
                    if state.review_target is not None:
                        if not stderr:
                            review_stdout.append(safe_line[:8192])
                        else:
                            role = raw_line.strip().lower()
                            if role in ("codex", "exec", "user", "thinking"):
                                in_response = role == "codex"
                                review_response.clear()
                            elif in_response:
                                review_response.append(safe_line[:8192])
                    self._handle_worker_line(state, raw_line, stderr, stderr_tail)
                with state.lock:
                    finishing = True

            if state.status != "cancelled":
                output_file = self._run_file(state.run_id, output_file.name)
                raw_output = output_file.read_text(encoding="utf-8", errors="replace").strip() if output_file.is_file() else ""
                if state.review_target is not None and not raw_output:
                    raw_output = "".join(review_stdout).strip() or "".join(review_response).strip()
                fallback = codex_run.parse_telemetry("".join([*log_head, *log_tail]))
                if state.review_target is not None:
                    fallback.pop("session_id", None)  # 只认 CLI 头，不能从被审源码反推会话。
        except Exception as exc:
            with state.lock:
                if state.status == "running" and not timed_out:
                    message = f"Failed to launch codex CLI: {exc}" if proc is None else str(exc)
                    state.status = "error"
                    state.error = message
                    state.record_error(message)
        finally:
            try:
                with state.lock:
                    finishing = True
                if timer is not None:
                    timer.cancel()
                stop_readers.set()
                if proc is None and state.owns_new_worktree and state.worktree is not None:
                    if codex_run.rollback_new_worktree(state.worktree):
                        state.worktree = None
                    else:
                        state.warnings.append(f"Could not roll back the new worktree: {state.worktree['path']}")
                if proc is not None:
                    if pipes_stuck and os.name == "nt":
                        # Windows 的 Popen 句柄仍在，PID 没有复用。按 PID 尝试回收继承管道的子树。
                        codex_run.terminate_process_tree(proc.pid, force=True)
                        for pipe in active_pipes:
                            if not pipe.closed:
                                with suppress(OSError, ValueError):
                                    getattr(pipe, "raw", pipe).close()
                    elif proc.poll() is None or (os.name != "nt" and any(not p.closed for p in active_pipes)):
                        codex_run.terminate_process_tree(proc, force=True)
                    try:
                        proc.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        with suppress(OSError):
                            proc.kill()
                        with suppress(subprocess.TimeoutExpired, OSError):
                            proc.wait(timeout=1)
                    for pipe in (proc.stdin, proc.stdout, proc.stderr):
                        if pipe is not None and pipe not in active_pipes:
                            pipe.close()
            finally:
                with state.lock:
                    state.launch_failed = state.launch_failed or proc is None
                    state.launch_rolled_back |= state.launch_failed and state.turn_index > 1
                try:
                    self._finish_worker(
                        state, proc, timeout, timed_out, idle_timeout_error, raw_output, fallback, stderr_tail
                    )
                finally:
                    state.launch_event.set()
                    self._notify_done(state)

    def _handle_worker_line(
        self, state: RunState, raw_line: str, stderr: bool, stderr_tail: deque[str]
    ) -> None:
        stripped = _clean_error_text(raw_line).strip()
        review = state.review_target is not None
        if not review and stripped.startswith("{"):
            try:
                event = json.loads(stripped, parse_constant=codex_catalog._reject_json_constant)
            except (ValueError, RecursionError):
                event = None
            if isinstance(event, dict):
                self._handle_json_event(state, event)
                return
        with state.lock:
            if state.status != "running":
                return
            state.record_activity(time.time())
            if review and stripped.lower() in ("user", "exec", "thinking", "codex"):
                state._review_header = False
            match = re.fullmatch(r"session id:\s*([0-9a-f-]{36})", stripped, re.I)
            if not state.session_id and match and _SESSION_UUID_RE.fullmatch(match[1]) and (not review or state._review_header):
                state.session_id = match[1].lower()
            stripped = _redact_credentials_text(stripped)
            if stderr and stripped:
                stderr_tail.append(codex_run.truncate_text(stripped, 300))
                cli_error = re.match(r"^(?:ERROR\b|fatal:|Error:|Authentication failed\b|Network error:)", raw_line)
                issue = cli_error if review else _ERROR_LINE_RE.search(stripped)
                if issue:
                    state.record_error(stripped)
                    self._append_event(state, {"kind": "log", "text": stripped})
            elif not review and ("ERROR" in stripped or "fatal" in stripped.lower() or "warning:" in stripped.lower()):
                self._append_event(state, {"kind": "log", "text": stripped})
        self._publish_exec_progress(state)

    @staticmethod
    def _restore_broker_usage(state, restored):
        if isinstance(restored.get("thread_total"), dict):
            state.thread_total = dict(restored["thread_total"])
        usage = restored.get("usage")
        if usage is not None or restored.get("tokens_used") is not None or restored.get("usage_source") == "unknown":
            state.saw_usage = isinstance(usage, dict)
            state.usage = _usage_snapshot(usage if state.saw_usage else {})
            state._snapshot_usage = None
            state.usage_source = str(restored.get("usage_source") or "thread/tokenUsage/updated")
            state.tokens_used = restored.get("tokens_used")

    def _managed_rollout_home(self, home_id):
        home = codex_catalog.get_private_codex_home_by_id(self.data_dir, home_id or "default")
        if any(_data_path_is_link(path) for path in (self.data_dir, home.parent, home)):
            return None
        return home

    def _backfill_usage_from_private_rollout(self, state: RunState, *, force: bool = False) -> bool:
        """Backfill last_turn_usage and context_window from a plugin-owned private rollout JSONL."""
        if state.codex_home_mode != "private" or not state.session_id or state.runtime_codex_home is None:
            return False
        now_mono = time.monotonic()
        if not force and (now_mono - state._last_rollout_probe_at) < 3.0:
            return False
        try:
            runtime_home = self._managed_rollout_home(state.home_id)
            if runtime_home is None or Path(state.runtime_codex_home).absolute() != runtime_home.absolute():
                return False
        except (OSError, ValueError):
            return False
        state._last_rollout_probe_at = now_mono
        rollout = state._rollout_path_cache
        if not self._rollout_cache_valid(rollout, runtime_home, state.session_id):
            rollout = _find_private_rollout(runtime_home, state.session_id)
            if rollout is None:
                return False
            state._rollout_path_cache = rollout
        with self._cache_lock:
            if len(self._rollout_usage_cache) > 256:
                self._rollout_usage_cache.clear()
            rdata, _ = codex_telemetry.parse_rollout_tail(rollout, self._rollout_usage_cache)
        updated = False
        cw = _merge_context_window(state.context_window, rdata.get("model_context_window"))
        if cw != state.context_window:
            state.context_window = cw
            updated = True
        last = rdata.get("last_token_usage")
        if isinstance(last, dict) and any(
            type(last.get(k)) is int and last.get(k) > 0
            for k in ("input_tokens", "output_tokens", "total_tokens")
        ):
            snap = _usage_snapshot(last)
            if type(total := last.get("total_tokens")) is int and total >= 0:
                snap["total_tokens"] = total
            if snap != state.last_turn_usage:
                state.last_turn_usage = snap
                updated = True
        if state.backend == "broker":
            if state.thread_total is None and state.tokens_used is None:
                total = _normalize_broker_usage_dict(rdata.get("total_token_usage"))
                if total or state.last_turn_usage:
                    data = state.to_summary_dict()
                    self._broker_run_usage(data, total, _normalize_broker_usage_dict(state.last_turn_usage),
                                           source="private_rollout")
                    self._restore_broker_usage(state, data)
                    updated = True
        elif not state.saw_usage:
            cumulative = rdata.get("total_token_usage")
            chosen = last if state.resume_session_id else (cumulative or last)
            if isinstance(chosen, dict) and any(
                type(chosen.get(k)) is int and chosen.get(k) > 0
                for k in ("input_tokens", "output_tokens", "total_tokens")
            ):
                # rollout 仅用于实时展示；不置 saw_usage，也不参与 turn.completed 的累加。
                usage = _usage_snapshot(chosen)
                tokens = (usage["input_tokens"] + usage["output_tokens"]) or _positive_int(chosen.get("total_tokens"))
                updated |= usage != state._snapshot_usage or tokens != state.tokens_used
                state.usage = state._snapshot_usage = usage
                state.usage_source = "private_rollout"
                state.tokens_used = tokens
        return updated

    def _finish_worker(
        self, state: RunState, proc: subprocess.Popen[str] | None, timeout: int, timed_out: bool,
        idle_timeout_error: str | None, raw_output: str | None, fallback: dict[str, Any],
        stderr_tail: deque[str],
    ) -> None:
        target_changed = fingerprint_failed = review_failed = False
        if state.review_target is not None and state.review_target["kind"] == "uncommitted":
            try:
                target_changed = (codex_run.compute_uncommitted_fingerprint(Path(state.cwd))
                                  != state.review_target["initial_fingerprint"])
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                target_changed = fingerprint_failed = True
        with state.lock:
            state.process = None
            state.pid = None
            state.in_flight_command = None
            state.finished_at = state.finished_at or time.time()
            state.updated_at = state.finished_at
            state.duration_sec = round(max(0.0, state.finished_at - state.started_at), 2)
            state.exit_code = 124 if timed_out else (proc.returncode if proc and proc.returncode is not None else 1)
            for key in ("model", "effort"):
                if fallback.get(key) and not state.observed.get(key):
                    state.observed[key] = fallback[key]
            if state.observed.get("model"):
                state.model = state.observed["model"]
            if not state.session_id and fallback.get("session_id"):
                state.session_id = fallback["session_id"]
            if not state.saw_usage or state.last_turn_usage is None or not state._stdout_last_turn_usage:
                self._backfill_usage_from_private_rollout(state, force=True)
            if state.saw_usage:
                usage_total = state.usage["input_tokens"] + state.usage["output_tokens"]
                if usage_total:
                    state.tokens_used = usage_total
            elif state.tokens_used is None and not state.resume_session_id and fallback.get("tokens_used"):
                state.tokens_used = fallback["tokens_used"]

            external_cancel = codex_run.read_run_cancellation(self._state_path(state.run_id))
            cancelled = state.status == "cancelled" or external_cancel is not None
            if state.review_target is not None:
                if fingerprint_failed:
                    state.warnings.append("Could not verify the uncommitted review target after execution.")
                state.result = state.review_result = codex_handoff.decode_native_review(
                    raw_output or "", state.last_agent_message, target=state.review_target,
                    exit_code=state.exit_code, timed_out=timed_out, cancelled=cancelled, target_changed=target_changed,
                )
                review_failed = state.review_result.pop("failed", False)
                if not state.last_agent_message:
                    state.last_agent_message = state.review_result["summary"]
            elif not state.saw_turn_failed:
                try:
                    resolve_kwargs: dict[str, Any] = {
                        "raw": state.raw, "exit_code": state.exit_code,
                        "timed_out": timed_out, "cancelled": cancelled,
                    }
                    if state.lenient_handoff:
                        resolve_kwargs["allow_structured_fallback"] = True
                    state.result, warnings, state.handoff_failure_reason = codex_run.resolve_handoff_output_detailed(
                        raw_output or "", state.last_agent_message, **resolve_kwargs,
                    )
                    state.warnings.extend(warnings)
                except (ValueError, TypeError, RecursionError) as exc:
                    state.handoff_failure_reason = "invalid_structured_handoff"
                    state.warnings.append(f"Failed to parse handoff output: {exc}")
                if state.handoff_failure_reason and not cancelled:
                    state.diagnostic_output = codex_run.truncate_text(state.last_agent_message or raw_output or "", 600) or None
                    # Keep the full natural-language reply in the summary path; the
                    # durable state layer redacts and caps it for authorized UI use.
                    if (state.result is None and state.exit_code in (0, None)
                            and isinstance(state.last_agent_message, str)
                            and state.last_agent_message.strip()):
                        state.last_agent_message = _redact_credentials_text(state.last_agent_message)[:16000]

            reported = state.result.get("changed_files", []) if isinstance(state.result, dict) else []
        # Git 调用在锁外执行，但完成态必须与反向交接一起发布，避免 wait 读到半成品。
        handoff = handoff_warning = None
        if proc is not None:
            try:
                handoff = codex_handoff.collect_reverse_handoff(
                    self._state_path(state.run_id).parent, Path(state.cwd), worktree=state.worktree,
                    base_oid=(state.worktree or {}).get("base_oid"), model_changed_files=reported,
                )
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                handoff_warning = f"Could not write the reverse handoff artifact: {exc}"
        with state.lock:
            state.reverse_handoff = handoff
            if handoff_warning:
                state.warnings.append(handoff_warning)
            external_cancel = external_cancel or codex_run.read_run_cancellation(self._state_path(state.run_id))
            if cancelled or state.status == "cancelled" or external_cancel:
                state.status = "cancelled"
                state.reason_code = (external_cancel or {}).get("reason_code") or state.reason_code
                state.cancel_actor = (external_cancel or {}).get("actor") or state.cancel_actor
                state.cancel_reason = (external_cancel or {}).get("cancel_reason") or state.cancel_reason
                state.error = (external_cancel or {}).get("reason") or state.error or cancel_message(state.reason_code)
            elif state.status == "running":
                if timed_out:
                    state.reason_code = "idle_timeout" if idle_timeout_error else "timeout"
                    state.cancel_actor = "timeout"
                    count = state.completed_commands
                    error = idle_timeout_error or (
                        f"执行超时 ({timeout}s)，中止前已完成 {count} 条命令"
                        "（完整过程日志已保存在 codex.log，可展开步骤查看）"
                        if count else f"Timed out after {timeout}s"
                    )
                else:
                    error = state.error or (
                        (state.recent_errors[-1] if state.recent_errors else None) or
                        (stderr_tail[-1] if stderr_tail else None) if state.exit_code != 0 else None
                    )
                if state.saw_turn_failed and not timed_out:
                    state.status, state.error = "error", error or "Codex turn failed."
                elif state.review_result is not None and review_failed:
                    state.status, state.error = "error", error or state.review_result["summary"]
                else:
                    classify_raw = (
                        (state.raw and not (state.lenient_handoff and isinstance(state.result, dict)))
                        or state.review_result is not None
                    )
                    state.status, state.error = codex_run.classify_terminal_result(
                        raw=classify_raw, exit_code=state.exit_code, timed_out=timed_out,
                        cancelled=False, parsed_result=state.result, error=error,
                    )
            error_event = state.error if state.status == "error" else None
        if error_event:
            self._append_event(state, {"kind": "error", "message": error_event})
        try:
            self._persist_state(state, force=True)
        except (OSError, ValueError):
            pass
        summary = state.to_summary_dict()
        try:
            with self._locked_run_storage():
                if not state.launch_rolled_back and self._state_path(state.run_id).is_file():
                    self._append_ledger(summary, state.raw_image_paths)
        except (OSError, ValueError):
            pass
        if not state.launch_rolled_back:
            self._record_group_session(state)

    def _record_exec_command(self, state: RunState, item: dict[str, Any], *, started: bool) -> None:
        # 完成重放与迟到的开始事件都不能覆盖下一条在途命令。
        item_id = str(item.get("id") or "")
        if started:
            if item_id in state._completed_ids:
                return
        elif not state.record_command_completion(item_id):
            return
        if item["type"] == "mcp_tool_call":
            method = "item/started" if started else "item/completed"
            normalized = codex_broker_telemetry.normalize_broker_item_event(method, item)
            event = normalized["event"]
            label = event["display_command"]
            if not started or (item_id and "arguments" in item):
                state.record_tool_call(item, label)
            if event["exit_code"] not in (None, 0):
                state.record_error(f"{label}: {event['output'] or '工具调用失败'}")
            for key in ("model", "effort"):
                if value := normalized.get(f"observed_{key}"):
                    state.observed[key] = value
            event.pop("ts", None)  # exec 时间线使用相对时间。
            self._append_event(state, event, pulse_kind="tool")
            return
        command = codex_broker_telemetry.shell_command(item)
        label = codex_run.strip_shell_wrapper(command)
        display = _pulse_brief(label, 240)
        state.in_flight_command = display if started else None
        output = "" if started else _redact_credentials_text(str(item.get("aggregated_output") or ""))[:12000]
        code = item.get("exit_code")
        exit_code = code if not started and type(code) is int else None
        if not started:
            # 相同前缀不能被展示截断误判为循环。完整命令只用于内存中的摘要匹配。
            state.record_command_outcome(label, exit_code, output)
        self._append_event(state, {
            "kind": "command", "item_id": item_id,
            "command": _pulse_brief(command, 4096), "display_command": display,
            "status": "in_progress" if started else str(item.get("status") or ""),
            "exit_code": exit_code, "output": output,
        })

    def _handle_json_event(self, state: RunState, evt: dict[str, Any]) -> None:
        etype = evt.get("type")
        force_write = False
        with state.lock:
            if state.status != "running":
                return
            state.updated_at = time.time()
            state.record_activity(state.updated_at)
            payload_obj = evt.get("payload")
            info = payload_obj.get("info") if isinstance(payload_obj, dict) else None
            for source in (evt, info):
                if isinstance(source, dict):
                    window = _positive_int(source.get("model_context_window")) or _positive_int(source.get("context_window"))
                    merged_window = _merge_context_window(state.context_window, window)
                    if merged_window != state.context_window:
                        state.context_window = merged_window
                        force_write = True
            if isinstance(info, dict):
                last = info.get("last_token_usage")
                if isinstance(last, dict) and any(
                    type(last.get(key)) is int and last.get(key) >= 0
                    for key in ("input_tokens", "total_tokens")
                ):
                    state.last_turn_usage = _usage_snapshot(last)
                    if type(total := last.get("total_tokens")) is int and total >= 0:
                        state.last_turn_usage["total_tokens"] = total
                    state._stdout_last_turn_usage = True
                    force_write = True
            if not state._stdout_last_turn_usage and state.session_id and state.codex_home_mode == "private":
                if self._backfill_usage_from_private_rollout(state, force=False):
                    force_write = True
            if isinstance(evt.get("model"), str) and evt["model"].strip():
                state.observed["model"] = evt["model"].strip()
            if isinstance(evt.get("reasoning_effort"), str) and evt["reasoning_effort"].strip():
                state.observed["effort"] = evt["reasoning_effort"].strip()
            if etype == "thread.started":
                tid = evt.get("thread_id")
                if isinstance(tid, str) and tid:
                    state.session_id = tid
                    self._append_event(state, {"kind": "session", "session_id": tid})
                    force_write = True
            elif etype in ("turn.plan.updated", "turn/plan/updated"):
                if text := _plan_step(evt):
                    self._append_event(state, {"kind": "plan", "text": text})
            elif etype in ("item.started", "item.updated", "item.completed"):
                item = evt.get("item")
                state.live_phase = codex_broker_telemetry.compute_live_phase(
                    state.status, in_flight_command=state.in_flight_command,
                    completed_commands=state.completed_commands, saw_any_event=True)
                if not isinstance(item, dict):
                    item = {}
                item_id = str(item.get("id") or "")
                itype = str(item.get("type") or "")
                if itype in ("todo_list", "plan"):
                    if text := _plan_step(item):
                        self._append_event(state, {"kind": "plan", "item_id": item_id, "text": text})
                elif etype == "item.updated":
                    pass  # 其他增量不代表命令完成，也不应记录推理内容。
                elif itype in ("command_execution", "mcp_tool_call"):
                    self._record_exec_command(state, item, started=etype == "item.started")
                    state.live_phase = codex_broker_telemetry.compute_live_phase(
                        state.status, in_flight_command=state.in_flight_command,
                        completed_commands=state.completed_commands, saw_any_event=True)
                elif itype == "file_change":
                    changes = item.get("changes") or []
                    norm_changes = [
                        {
                            "path": str(c.get("path") or ""),
                            "kind": str(c.get("kind") or "modify"),
                        }
                        for c in changes
                        if isinstance(c, dict)
                    ]
                    self._append_event(
                        state,
                        {
                            "kind": "file_change",
                            "item_id": item_id,
                            "status": str(item.get("status") or ""),
                            "changes": norm_changes,
                        },
                    )
                elif itype in ("agent_message", "commentary"):
                    if itype == "agent_message":
                        state.last_agent_message = str(item.get("text") or "")
                    normalized = codex_broker_telemetry.normalize_broker_item_event("item/completed", item)
                    if normalized:
                        event = normalized["event"]
                        event.pop("ts", None)
                        self._append_event(state, event)
            elif etype == "turn.completed":
                u = evt.get("usage")
                if isinstance(u, dict):
                    turn_usage = _usage_snapshot(u)
                    if not state.saw_usage:
                        state.usage = dict(turn_usage)
                        state._snapshot_usage = None
                    else:
                        for key, value in turn_usage.items():
                            state.usage[key] += value
                    state.saw_usage = True
                    state.usage_source = "turn.completed"
                    state.tokens_used = state.usage["input_tokens"] + state.usage["output_tokens"]
                    self._append_event(state, {"kind": "turn_done", "usage": turn_usage})
                    force_write = True
            elif etype in ("error", "turn.failed"):
                if etype == "turn.failed":
                    state.saw_turn_failed = True
                err_obj = evt.get("error")
                msg = (
                    evt.get("message")
                    or (err_obj.get("message") if isinstance(err_obj, dict) else err_obj)
                    or json.dumps(evt, ensure_ascii=False)
                )
                state.error = _redact_credentials_text(str(msg))
                state.record_error(state.error)
                self._append_event(state, {"kind": "error", "message": state.error})
                force_write = True

            if etype != "turn.completed" and not state.saw_usage:
                info_obj = info
                snap_u = evt.get("usage")
                source = "last_token_usage"
                if isinstance(info_obj, dict) and "last_token_usage" in info_obj:
                    snap_u = info_obj["last_token_usage"]
                elif not isinstance(snap_u, dict):
                    if (not state.resume_session_id and state.usage_source != "last_token_usage"
                            and isinstance(info_obj, dict)):
                        snap_u = info_obj.get("total_token_usage")
                        source = "total_token_usage"
                if isinstance(snap_u, dict) and snap_u:
                    snap = _usage_snapshot(snap_u)
                    state._snapshot_usage = snap
                    state.usage_source = source
                    state.tokens_used = (snap["input_tokens"] + snap["output_tokens"]
                                         or _positive_int(snap_u.get("total_tokens")) or 0)

        self._publish_exec_progress(state, force=force_write)

