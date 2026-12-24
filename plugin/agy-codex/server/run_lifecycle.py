"""Run lifecycle transitions, persistence cleanup, queries, and replies.

This mixin is mounted by :mod:`mcp_server`; facade lookups below preserve
legacy monkeypatch seams while keeping the implementation split by concern.
"""

from __future__ import annotations



import codecs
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
import codex_retention
import stat
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from collections.abc import Iterable, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import broker_ipc
import broker_storage
import codex_briefs
import codex_handoff
import codex_live_progress
import codex_pulse
import codex_oauth
import codex_probe
import codex_recovery
import codex_telemetry
import codex_updater
import runtime_broker
import codex_broker_telemetry
import codex_scope
from run_errors import CapacityExhaustedError
from cancel_reason import cancel_message, cancel_reason_code, normalize_cancel_actor, sanitize_cancel_reason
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


_LOG = logging.getLogger("mcp_server")

_CONTROL_ERRORS = {
    "control_conflict": "任务控制状态已变化，请刷新后核对最新操作再试。",
    "turn_mismatch": "当前轮次已切换，请刷新后选择最新轮次。",
    "stale_head": "目标已不是会话的最新任务，请刷新后重试。",
    "turn_already_completed": "本轮已结束，无法再插话。请在下一轮继续。",
    "steer_unavailable": "此任务不支持实时插话。",
    "closed": "会话已关闭，请重新打开后再试。",
    "user_thread_forbidden": "不能由代理控制用户发起的会话。",
    "session_scope_mismatch": "当前会话无权控制此任务，请核对所属会话和回复凭据。",
    "disabled": "插件已停用，无法发送操作。",
    "invalid_handoff": "附件或上下文文件无效，请检查路径和大小。",
    "transport_lost": "实时连接已断开，请刷新并核对任务状态。",
    "delivery_unknown": "无法确认操作是否送达，请先刷新核对，避免重复发送。",
    "rpc_error": "Codex 拒绝了本次操作，请刷新并核对任务状态。",
}


def _patch_path(value: str, prefix: str) -> str:
    # Git 把非 ASCII 字节写成八进制转义，含空格的未引用路径可带制表符分隔符。
    value = value.partition("\t")[0]
    if value.startswith('"') and value.endswith('"'):
        try:
            value = codecs.escape_decode(value[1:-1].encode("utf-8"))[0].decode("utf-8", errors="replace")
        except ValueError:
            return ""
    return value[len(prefix):] if value.startswith(prefix) else ""


def _patch_summary(patch: str) -> tuple[dict[str, int], list[str]]:
    counts = {"files": 0, "additions": 0, "deletions": 0}
    paths: dict[str, None] = {}
    before = ""
    in_hunk = False
    for line in patch.split("\n"):
        line = line.removesuffix("\r")
        if line.startswith(("diff --git a/", 'diff --git "a/')):
            counts["files"] += 1
            before, in_hunk = "", False
        elif line.startswith("@@"):
            in_hunk = True
        elif not in_hunk and line.startswith("--- "):
            before = _patch_path(line[4:], "a/")
        elif not in_hunk and line.startswith("+++ "):
            path = before if line[4:] == "/dev/null" else _patch_path(line[4:], "b/")
            if path and len(paths) < 128:
                paths[path] = None
        elif line.startswith("+"):
            counts["additions"] += 1
        elif line.startswith("-"):
            counts["deletions"] += 1
    return counts, list(paths)


def _diff_summary(reverse: Any, patch: str) -> tuple[dict[str, int], list[str]]:
    if not isinstance(reverse, dict) or reverse.get("source", "observed_git") != "observed_git":
        return _patch_summary(patch)
    counts = {"files": reverse.get("file_count"), "additions": reverse.get("added_lines"),
              "deletions": reverse.get("deleted_lines")}
    paths = reverse.get("observed_files")
    if (any(type(value) is not int or value < 0 for value in counts.values())
            or not isinstance(paths, list) or not all(isinstance(path, str) for path in paths)):
        return _patch_summary(patch)
    return counts, paths[:128]

import run_state as _run_state
import mcp_schemas as _mcp_schemas
globals().update({name: getattr(_run_state, name) for name in dir(_run_state) if (name.startswith("_") and not name.startswith("__")) or name in {"RunState"}})
globals().update({name: getattr(_mcp_schemas, name) for name in dir(_mcp_schemas) if (name.startswith("_") and not name.startswith("__")) or name in {"TOOLS_DEF", "APP_URI", "PROGRESS_URI"}})

from run_execution import _BROKER_ACTIVITY_KINDS

_PRUNE_STATE_LOCK = threading.Lock()
_LAST_PRUNE_BY_DIR: dict[str, float] = {}
_ACTIVE_PRUNE_BY_DIR: dict[str, threading.Thread] = {}


def _prune_dir_key(data_dir: Path) -> str:
    try:
        return os.path.normcase(str(Path(data_dir).expanduser().resolve()))
    except OSError:
        return os.path.normcase(str(data_dir))


def _filter_control_events(events, run_id, group_id, *, turn_index=1):
    """Include scoped events and attribute legacy unscoped events only to the first turn."""
    result = []
    for event in events:
        if not isinstance(event, dict):
            continue
        raw_run_id = event.get("run_id")
        if isinstance(raw_run_id, str) and raw_run_id.strip():
            if raw_run_id != run_id:
                continue
        elif raw_run_id or (turn_index != 1 and run_id != group_id):
            continue
        result.append(dict(event))
    return result


@dataclass
class _OverlayCursor:
    # 展示序号仅在本进程内使用，不写入运行状态或镜像日志。
    latest: int
    mirrored: int
    remapped: dict[int, int] = field(default_factory=dict)
    pending: dict[tuple[str, str], tuple[str, int]] = field(default_factory=dict)


class _LockedGroups(dict):
    """仅持组锁的上下文可以把此索引写回，普通查询拿到的是只读快照。"""
    locked = True


class RunLifecycleMixin:
    """Single-responsibility methods mixed into ``mcp_server.RunManager``."""

    def _reconcile_dead_persisted_run(self, rid: str, *, groups: dict[str, Any] | None = None) -> dict[str, Any] | None:
        """Caller holds the lifecycle lock. Never acquire a live worker's lock here."""
        if codex_telemetry.verified_run_directory(self.runs_dir, rid) is None:
            return None
        path = self._state_path(rid)
        if not codex_telemetry._regular_path(path, stat.S_ISREG):
            return None
        data = self._load_persisted_state(rid)
        if not data or data.get("status") != "running":
            return data
        if data.get("backend") == "broker":
            view = self._reconcile_offline_broker_run(data, groups=groups)
            if view is not None:
                merged = self._broker_merge(dict(data), view=view, groups=groups)
                return self._load_persisted_state(rid) or merged
            return data
        with self._lock:
            local = self._runs.get(rid)
            if local is not None and local.worker is not None and local.worker.is_alive():
                return data
        with codex_run.run_state_lock(path):
            self._invalidate_summary(rid)
            raw = codex_catalog._read_json_object(path, reject_symlink=True)
            if not raw:
                return None
            if raw.get("status") != "running":
                return self._load_persisted_state(rid)
            if self._owner_process_may_be_alive(raw) or self._persisted_process_identity(raw) not in ("exited", "reused"):
                return self._load_persisted_state(rid)
            if not self._apply_cancellation(raw, rid):
                # The actual exit time is unknown. Use the last observed activity for retention.
                now = time.time()
                finished_at = max((float(value) for key in ("started_at", "updated_at", "last_activity_at")
                                   if type(value := raw.get(key)) in (int, float) and 0 < value <= now),
                                  default=min(now, path.stat().st_mtime))
                raw.update(status="error", ok=False, pid=None, process_verified=False, finished_at=finished_at,
                           updated_at=now, remaining_timeout_sec=None, in_flight_command=None,
                           error="Process exited unexpectedly.")
                if type(started_at := raw.get("started_at")) in (int, float) and 0 < started_at <= finished_at:
                    raw["duration_sec"] = raw["elapsed_sec"] = round(finished_at - started_at, 2)
            # Write the full raw snapshot back intact so legacy embedded events and seq are preserved.
            codex_catalog.atomic_write_text(path, json.dumps(raw, ensure_ascii=False, indent=2) + "\n")
            self._evict_runs([rid])
            summary = {key: value for key, value in raw.items() if key != "events"}
            summary["run_id"] = rid
            return summary

    def _has_running_worker(self, rid: str) -> bool:
        # Takes no RunState lock; the worker may hold that lock while waiting on lifecycle storage.
        state = self._runs.get(rid)
        return bool(state and state.backend != "broker" and state.status == "running" and state.worker and state.worker.is_alive())

    def _maybe_prune_expired(self, *, force: bool = False) -> None:
        now = time.time()
        if self.storage_error is not None or self._shutting_down:
            return
        dir_key = _prune_dir_key(self.data_dir)
        if not force:
            if (now - self._last_prune_ts) < 900.0 or not self.runs_dir.is_dir():
                return
            with _PRUNE_STATE_LOCK:
                last_dir_ts = _LAST_PRUNE_BY_DIR.get(dir_key, 0.0)
                active_thread = _ACTIVE_PRUNE_BY_DIR.get(dir_key)
                if (active_thread is not None and active_thread.is_alive()) or (now - last_dir_ts) < 900.0:
                    self._last_prune_ts = max(self._last_prune_ts, last_dir_ts)
                    return
                if self._shutting_down:
                    return
                self._last_prune_ts = now
                _LAST_PRUNE_BY_DIR[dir_key] = now
                if len(_LAST_PRUNE_BY_DIR) > 128:
                    _LAST_PRUNE_BY_DIR.pop(next(iter(_LAST_PRUNE_BY_DIR)))

                def _background_prune() -> None:
                    try:
                        if not self._shutting_down and self.runs_dir.is_dir():
                            self._maybe_prune_expired(force=True)
                    finally:
                        with _PRUNE_STATE_LOCK:
                            if _ACTIVE_PRUNE_BY_DIR.get(dir_key) is threading.current_thread():
                                _ACTIVE_PRUNE_BY_DIR.pop(dir_key, None)

                thread = threading.Thread(target=_background_prune, name="agy-codex-prune", daemon=True)
                self._prune_thread = thread
                _ACTIVE_PRUNE_BY_DIR[dir_key] = thread
                thread.start()
            return
        with self._prune_lock:
            now = time.time()
            self._last_prune_ts = now
            with _PRUNE_STATE_LOCK:
                _LAST_PRUNE_BY_DIR[dir_key] = now
            if self._shutting_down or not self.runs_dir.is_dir():
                return
            try:
                retention_hours = self._retention_hours()
                with self._locked_groups() as groups:
                    with self._lock:
                        active_ids = {rid for rid, run in self._runs.items() if run.worker and run.worker.is_alive()}
                    snapshots = {}
                    with self._locked_run_storage(groups):
                        for child in self.runs_dir.iterdir():
                            try:
                                data = (self._load_persisted_state(child.name) if child.name in active_ids
                                        else self._reconcile_dead_persisted_run(child.name, groups=groups))
                                if data and not data.get("launch_rolled_back"):
                                    snapshots[child.name] = data
                            except (OSError, ValueError):
                                continue  # Unverifiable group members are protected by the pruner.

                    protected_ids = set()
                    cutoff = now - retention_hours * 3600
                    private_refs = copy.deepcopy(groups)
                    grouped_ids = set()
                    active_home_ids = set()
                    for gid, group in list(private_refs.items()):
                        turns = group["turns"]
                        grouped_ids.update(turns)
                        if head := snapshots.get(group.get("head_run_id")):
                            group.update(status=head.get("status"), finished_at=head.get("finished_at"))
                            if not group.get("session_id") and head.get("persist"):
                                group["session_id"] = head.get("session_id")
                        if any(rid not in snapshots for rid in turns):
                            group["status"] = "starting"  # A missing or unverifiable turn is not cleanup evidence.
                        pairs = {(group.get("home_id") or "default", group.get("session_id"))}
                        for rid in turns:
                            data = snapshots.get(rid, {})
                            if data.get("codex_home_mode") != "private" or not isinstance(data.get("session_id"), str):
                                continue
                            pair = (data.get("home_id") or "default", data["session_id"])
                            if pair not in pairs:
                                pairs.add(pair)
                                # A fresh-thread retry can leave previous private sessions in the same group.
                                private_refs[f"turn:{gid}:{rid}"] = {**group, "codex_home_mode": "private",
                                                                     "home_id": pair[0], "session_id": pair[1]}
                        if (group.get("pinned") is True or active_ids.intersection(turns)
                                or any(not (data := snapshots.get(rid)) or data.get("pinned") is True
                                       or data.get("status") not in codex_recovery.TERMINAL_RUN_STATUSES
                                       or (codex_telemetry.retention_reference(data) or now) >= cutoff
                                       for rid in turns if os.path.lexists(self.runs_dir / rid))):
                            protected_ids.update(turns)
                    for rid, data in snapshots.items():
                        if data.get("codex_home_mode") == "private" and (rid in active_ids or
                            data.get("status") not in codex_recovery.TERMINAL_RUN_STATUSES):
                            active_home_ids.add(data.get("home_id") or "default")
                        if rid not in grouped_ids and data.get("session_id"):
                            # Preserve independent legacy references as well as indexed threads.
                            ref_key = f"legacy:{rid}"
                            private_refs[ref_key] = {**data, "turns": [rid]}

                    # Do not hold the lifecycle lock while consulting live turn summaries.
                    report = codex_recovery.prune_expired_private_homes(
                        self.data_dir, private_refs, retention_hours=retention_hours, now=now,
                        active_home_ids=active_home_ids, source_codex_home=codex_run.get_codex_home(self.codex_home),
                        load_turn_summary=lambda rid: snapshots.get(rid) or self._summary_if_present(rid, groups=groups),
                    )
                    self.last_private_home_prune = report
                    retry_pairs = {(entry["home_id"], entry["session_id"]) for entry in report["errors"]}
                    retry_pairs.update((entry["home_id"], entry["session_id"]) for entry in report["skipped_active"]
                                       if entry["reason"] == "active_home")
                    for group in private_refs.values():
                        sid = group.get("session_id")
                        if isinstance(sid, str) and (group.get("home_id") or "default", sid.lower()) in retry_pairs:
                            protected_ids.update(group["turns"])
                    if report["errors"]:
                        _LOG.warning("Private Codex rollout cleanup reported %d retryable errors", len(report["errors"]))
                    _LOG.debug("Private rollout cleanup: %d pruned, %d protected", len(report["pruned_sessions"]),
                               len(report["skipped_active"]))
                    with self._locked_run_storage(groups):
                        res = codex_telemetry.prune_expired_runs(
                            self.runs_dir, self.data_dir, retention_hours=retention_hours,
                            active_run_ids=active_ids, protected_run_ids=protected_ids,
                        )
                        gone = set(res["pruned_run_ids"])
                        removed_group_ids: list[str] = []
                        for group_id, group in list(groups.items()):
                            if not active_ids.intersection(group["turns"]) and not any(
                                os.path.lexists(self.runs_dir / rid) for rid in group["turns"]
                            ):
                                if not self._delete_broker_group_journal(group_id, strict=False):
                                    continue
                                gone.update(group["turns"])
                                del groups[group_id]
                                removed_group_ids.append(group_id)
                        self._evict_runs(gone)
                        if removed_group_ids:
                            self._write_groups(groups)
            except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
                self.last_private_home_prune = {"pruned_sessions": [], "skipped_active": [], "errors": [{"error": str(exc)}]}
                if not (isinstance(exc, FileNotFoundError) and (self._shutting_down or not self.runs_dir.is_dir())):
                    _LOG.warning("Codex retention cleanup failed", exc_info=True)

    def _delete_broker_group_journal(self, group_id: str | None, *, strict: bool = False) -> bool:
        if not isinstance(group_id, str) or not group_id:
            return True
        res = (self._broker_call("forget_group", group_id) if self._broker_client() is not None
               else {"reason_code": "transport_lost"})
        reason = res.get("reason_code")
        if res.get("ok") is not True and not (reason == "transport_lost" and self._is_broker_offline()):
            if strict:
                if reason == "group_active":
                    raise ValueError("Cannot destroy a running task; stop it first.")
                raise RuntimeError(f"Broker refused journal cleanup for {group_id}: {reason or 'unknown'}")
            return False
        try:
            gid = runtime_broker._identifier(group_id)
            path = self.data_dir / "broker-control" / f"{gid}.json"
            with self._cache_lock:
                cache = getattr(self, "_control_journal_cache", None)
                if cache is not None:
                    cache.pop(gid, None)
            if path.exists():
                runtime_broker._regular(path)
                path.unlink()
            return True
        except (OSError, ValueError):
            if strict:
                raise
            return False

    @staticmethod
    def _collect_private_session(run_or_group: dict[str, Any], ids: set[tuple[str, str]]) -> None:
        sid = run_or_group.get("session_id")
        if (not run_or_group.get("launch_rolled_back") and run_or_group.get("codex_home_mode") == "private"
                and isinstance(sid, str)):
            home_id = run_or_group.get("home_id")
            hid = home_id if isinstance(home_id, str) and home_id.strip() else "default"
            ids.add((hid, sid.lower()))

    def _active_session_ids(self, groups: dict[str, dict[str, Any]]) -> set[str]:
        """Collect all surviving references with groups and lifecycle locks held."""
        refs = {sid.lower() for group in groups.values() if isinstance(sid := group.get("session_id"), str)}
        for child in self.runs_dir.iterdir():
            path = child / "state.json"
            try:
                info = path.lstat()
            except (FileNotFoundError, NotADirectoryError):
                continue
            if (codex_telemetry.verified_run_directory(self.runs_dir, child.name) is None
                    or not codex_telemetry._path_identity(info, stat.S_ISREG)):
                raise ValueError(f"Cannot verify surviving run state: {child.name!r}")
            # Read the disk state, not an mtime-keyed cache, before irreversible cleanup.
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError(f"Invalid surviving run state: {child.name!r}")
            if not data.get("launch_rolled_back") and isinstance(sid := data.get("session_id"), str):
                refs.add(sid.lower())
        return refs

    def _delete_private_sessions(self, ids: set[Any], groups: dict[str, dict[str, Any]]) -> int:
        if not ids:
            return 0
        by_home: dict[str, set[str]] = {}
        for item in ids:
            if isinstance(item, tuple) and len(item) == 2:
                hid, sid = item
                by_home.setdefault(str(hid), set()).add(str(sid).lower())
            elif isinstance(item, str):
                by_home.setdefault("default", set()).add(item.lower())
        try:
            active = self._active_session_ids(groups)
        except (OSError, ValueError, RuntimeError):
            return 0
        source_home = codex_run.get_codex_home(self.codex_home)
        total = 0
        for hid, sids in by_home.items():
            remaining = sids - active
            if not remaining:
                continue
            try:
                private_home = codex_catalog.get_private_codex_home_by_id(self.data_dir, hid)
                if codex_catalog._private_home_overlaps(private_home, source_home):
                    continue
                total += codex_telemetry.delete_private_codex_sessions(self.data_dir, remaining, home_id=hid)
            except (OSError, ValueError, RuntimeError):
                continue
        return total

    def _evict_run_locked(self, rid: str) -> None:
        # 调用方已经按 _lock -> _cache_lock 的顺序持锁。
        self._runs.pop(rid, None)
        self._summary_cache.pop(rid, None)
        self._control_journal_cache.pop(rid, None)
        self._first_offline_monotonic.pop(rid, None)
        self._reconcile_attempts.pop(rid, None)
        getattr(self, "_event_overlay_cache", {}).pop(rid, None)

    def _evict_runs(self, run_ids) -> None:
        with self._lock, self._cache_lock:
            for rid in run_ids:
                self._evict_run_locked(rid)

    def _evict_if_destroyed_on_disk(self, rid: str) -> bool:
        with self._lock, self._cache_lock:
            state = self._runs.get(rid)
            if state is not None and not (state._last_state_write or state.status != "running"
                                          or (state.launch_confirmed and not state.launch_failed)):
                return False  # A launch that has not been persisted cannot have been destroyed.
            if state is None and rid not in self._summary_cache:
                return False
            path = self._state_path(rid)
            try:
                if path.is_file():
                    return False
                path.lstat()
            except (FileNotFoundError, NotADirectoryError):
                pass
            except OSError:
                return False
            else:
                return False
            self._evict_run_locked(rid)
            return True

    def active_count(self) -> int:
        with self._lock:
            return sum(1 for s in self._runs.values() if s.status == "running")

    @staticmethod
    def _clean_scope_title(value: Any, limit: int = 120) -> str | None:
        return codex_scope.clean_scope_title(value, limit)

    @staticmethod
    def _cached_scope_titles(data_dir: Path) -> dict[str, str]:
        fn = getattr(codex_scope, "read_cached_titles", None)
        return fn(data_dir) if callable(fn) else {}

    def record_active_scope(
        self, conversation_id: str | None, conversation_title: str | None = None,
        *, resolve_remote_title: bool = False, fallback_workspace: str | None = None,
    ) -> dict[str, Any] | None:
        cid = codex_scope._valid_conversation_id(conversation_id)
        if self.storage_error is not None or not cid:
            return None
        try:
            if _data_path_is_link(self.data_dir) or _data_path_is_link(self.data_dir / codex_scope.ACTIVE_SCOPE_FILENAME):
                return None
        except (OSError, ValueError):
            return None
        return codex_scope.record_active_scope(
            self.data_dir, cid, conversation_title, resolve_remote_title=resolve_remote_title,
            fallback_workspace=fallback_workspace,
        )

    def read_active_scope_meta(self) -> dict[str, Any]:
        empty: dict[str, Any] = {
            "conversation_id": None,
            "conversation_title": None,
            "workspace": None,
            "seq": None,
        }
        if getattr(self, "storage_error", None) is not None:
            return empty
        path = self.data_dir / codex_scope.ACTIVE_SCOPE_FILENAME
        try:
            if _data_path_is_link(self.data_dir) or _data_path_is_link(path):
                return empty
        except (OSError, ValueError):
            return empty
        return codex_scope.read_active_scope_meta(self.data_dir)

    def read_active_scope(self) -> tuple[str | None, str | None]:
        meta = self.read_active_scope_meta()
        return meta["conversation_id"], meta["conversation_title"]

    @classmethod
    def _project_name_from_path(cls, raw: Any, *, reject_worktree_dir: bool = False) -> str | None:
        if not isinstance(raw, str):
            return None
        cleaned = raw.strip()
        if not cleaned:
            return None
        normalized = cleaned.replace("\\", "/").rstrip("/")
        if not normalized:
            return None
        if reject_worktree_dir:
            lowered = normalized.lower()
            if "/plugin_data/agy-codex/worktrees/" in lowered or "/.agy-codex/worktrees/" in lowered:
                return None
        parts = [part for part in normalized.split("/") if part]
        if not parts:
            return None
        leaf = parts[-1]
        if leaf in {".", ".."} or leaf.endswith(":"):
            return None
        return cls._clean_scope_title(leaf)

    @classmethod
    def _run_project_name(cls, run: Mapping[str, Any]) -> str | None:
        worktree = run.get("worktree")
        if isinstance(worktree, Mapping):
            if name := cls._project_name_from_path(worktree.get("base_repo")):
                return name
            git_common = worktree.get("git_common_dir")
            if isinstance(git_common, str) and git_common.strip():
                normalized = git_common.strip().replace("\\", "/").rstrip("/")
                parts = [part for part in normalized.split("/") if part]
                if parts and parts[-1].lower() == ".git":
                    parts = parts[:-1]
                if parts:
                    if name := cls._project_name_from_path("/".join(parts)):
                        return name
        return cls._project_name_from_path(run.get("cwd"), reject_worktree_dir=True)

    @staticmethod
    def _activity_sort_key(run: Mapping[str, Any]) -> tuple[float, float, str]:
        # 心跳只更新 updated_at，不代表有新的任务活动。
        def timestamp(value: Any) -> float:
            return float(value) if type(value) in (int, float) and math.isfinite(value) and value > 0 else 0.0

        started = timestamp(run.get("started_at"))
        return timestamp(run.get("last_activity_at")) or started, started, str(run.get("run_id") or "")

    @classmethod
    def _attention_kind(cls, run: dict[str, Any]) -> str | None:
        if run.get("pending_question") or run.get("has_pending_question") is True:
            return "question_pending"
        if run.get("status") == "error":
            return "error"
        if run.get("status") == "blocked":
            return "blocked"
        if run.get("transport_state") == "lost" and run.get("status") not in codex_recovery.TERMINAL_RUN_STATUSES:
            return "transport_lost"
        if run.get("health") in ("stalled", "loop_warning"):
            return run["health"]
        return None

    @classmethod
    def summarize_attention_runs(cls, all_unclosed: list[dict[str, Any]], *, limit: int = 12) -> list[dict[str, Any]]:
        labels = {
            "question_pending": "需要回答",
            "error": "执行失败",
            "blocked": "待裁决",
            "transport_lost": "连接中断",
            "stalled": "长时间无进展",
            "loop_warning": "可能循环",
        }
        out: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        by_kind = {kind: [] for kind in labels}
        for run in all_unclosed:
            if kind := cls._attention_kind(run):
                by_kind[kind].append(run)
        for kind, runs in by_kind.items():
            for run in sorted(runs, key=cls._activity_sort_key, reverse=True):
                rid = str(run.get("run_id") or "").strip()
                if not rid or rid in seen_ids:
                    continue
                seen_ids.add(rid)
                def clean(v: Any, n: int = 256) -> str:
                    return _redact_credentials_text(str(v or "")).replace("\u00b7", " ").strip()[:n]
                if kind == "question_pending":
                    pq = run.get("pending_question")
                    detail_raw = (
                        pq.get("question") or pq.get("prompt") or pq.get("header") or ""
                        if isinstance(pq, dict) else pq
                    )
                else:
                    detail_raw = run.get("health_reason") or run.get("error") or run.get("steer_unavailable_reason") or ""
                activity = cls._activity_sort_key(run)[0]
                out.append({
                    "run_id": clean(rid, 128),
                    "thread_group_id": clean(run.get("thread_group_id") or rid, 128),
                    "parent_session_id": clean(run.get("parent_session_id") or "default", 128),
                    "parent_session_title": clean(run.get("parent_session_title"), 140),
                    "project_name": cls._run_project_name(run),
                    "title": clean(run.get("title") or rid, 140),
                    "role": clean(run.get("role"), 140),
                    "kind": kind,
                    "label": labels[kind],
                    "detail": clean(detail_raw, 256) or None,
                    "last_activity_at": activity,
                    "updated_at": activity,  # 工作台现有队列签名与排序字段。
                })
                if len(out) >= limit:
                    return out
        return out

    def get_run_diff_preview(self, run_id: str, *, max_bytes: int = 32768) -> dict[str, Any]:
        rid = self._validate_run_id(str(run_id or "").strip())
        max_bytes = max(1, min(int(max_bytes), 262144))
        run_dir = self._state_path(rid).parent
        artifacts = run_dir / "artifacts"
        patch = artifacts / "diff.patch"
        available = False
        text, truncated, byte_length = "", False, 0
        stat_counts: dict[str, int] = {"files": 0, "additions": 0, "deletions": 0}
        observed_files: list[str] = []
        try:
            if _data_path_is_link(run_dir) or _data_path_is_link(artifacts) or _data_path_is_link(patch):
                raise OSError("linked artifact")
            info = patch.lstat()
            if not stat.S_ISREG(info.st_mode):
                raise OSError("not regular")
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
            with os.fdopen(os.open(patch, flags), "rb") as fh:
                if not os.path.samestat(info, os.fstat(fh.fileno())):
                    raise OSError("artifact changed")
                # 老版本可能没有统计数据。读取完整的有界产物，额外超读后再脱敏、裁剪展示内容。
                raw = fh.read(codex_handoff._PATCH_LIMIT + 2048)
            if b"\x00" in raw:
                raise ValueError("binary patch omitted")
            available = True
            byte_length = info.st_size
            extra_secrets = _collect_runtime_secret_values(codex_run.get_codex_home(self.codex_home))
            decoded = raw.decode("utf-8", "replace")
            reverse = (self._load_persisted_state(rid) or {}).get("reverse_handoff")
            stat_counts, paths = _diff_summary(reverse, decoded)
            observed_files = [_redact_credentials_text(codex_handoff._redact_patch_text(path),
                                                       extra_secrets=extra_secrets)[:240] for path in paths]
            safe = _redact_credentials_text(codex_handoff._redact_patch_text(decoded), extra_secrets=extra_secrets)
            encoded = safe.encode("utf-8")
            truncated = len(raw) > max_bytes or len(encoded) > max_bytes or (
                isinstance(reverse, dict) and reverse.get("truncated") is True
            )
            text = encoded[:max_bytes].decode("utf-8", errors="ignore")
        except (OSError, ValueError):
            pass
        stats_text = (
            f"{stat_counts['files']} files, +{stat_counts['additions']}/-{stat_counts['deletions']}"
            if available else None
        )
        return {
            "ok": True, "run_id": rid, "available": available, "diff": text, "truncated": truncated,
            "stats": stats_text, "stat_counts": stat_counts, "observed_files": observed_files,
            "byte_length": int(byte_length),
        }

    @staticmethod
    def _run_parent_session_id(run: Mapping[str, Any]) -> str:
        return codex_catalog._clean_optional_str(run.get("parent_session_id")) or "default"

    def _apply_cached_session_titles(
        self, runs: Iterable[dict[str, Any]], cached_titles: Mapping[str, str] | None = None,
    ) -> dict[str, str]:
        data_dir = getattr(self, "data_dir", None)
        titles = dict(cached_titles) if cached_titles is not None else (
            self._cached_scope_titles(data_dir) if data_dir is not None else {}
        )
        if titles:
            for run in runs:
                if title := titles.get(self._run_parent_session_id(run)):
                    run["parent_session_title"] = title
        return titles

    @classmethod
    def summarize_active_sessions(
        cls,
        all_unclosed: list[dict[str, Any]],
        *,
        extra_sessions: Iterable[tuple[Any, ...]] = (),
        cached_titles: Mapping[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        buckets: dict[str, dict[str, Any]] = {}
        for run in all_unclosed:
            sid = cls._run_parent_session_id(run)
            title = cls._clean_scope_title(run.get("parent_session_title"))
            project_name = cls._run_project_name(run)
            gid = str(run.get("thread_group_id") or run.get("run_id") or "")
            activity = cls._activity_sort_key(run)
            entry = buckets.get(sid)
            if entry is None:
                entry = {
                    "session_id": sid,
                    "title": title or ("默认会话" if sid == "default" else sid),
                    "project_name": project_name,
                    "_project_key": (),
                    "_title_key": (),
                    "_attention": False,
                    "running_count": 0,
                    "total_count": 0,
                    "_latest": activity,
                    "_groups": set(),
                }
                buckets[sid] = entry
            if title and activity > entry["_title_key"]:
                entry["title"] = title
                entry["_title_key"] = activity
            if project_name and activity > entry["_project_key"]:
                entry["project_name"] = project_name
                entry["_project_key"] = activity
            entry["_attention"] |= cls._attention_kind(run) is not None
            entry["_latest"] = max(entry["_latest"], activity)
            entry["total_count"] += 1
            if run.get("status") == "running":
                entry["running_count"] += 1
            if gid:
                entry["_groups"].add(gid)
        for extra in extra_sessions:
            raw_sid = extra[0] if len(extra) > 0 else None
            raw_title = extra[1] if len(extra) > 1 else None
            raw_project = extra[2] if len(extra) > 2 else None
            extra_sid = codex_catalog._clean_optional_str(raw_sid)
            if not extra_sid or extra_sid == "default":
                continue
            extra_title = cls._clean_scope_title(raw_title)
            extra_project = cls._clean_scope_title(raw_project)
            if extra_sid not in buckets:
                buckets[extra_sid] = {
                    "session_id": extra_sid,
                    "title": extra_title or extra_sid,
                    "project_name": extra_project,
                    "_attention": False,
                    "running_count": 0,
                    "total_count": 0,
                    "_latest": (0.0, 0.0, ""),
                    "_groups": set(),
                }
            else:
                if extra_title and buckets[extra_sid]["title"] == extra_sid:
                    buckets[extra_sid]["title"] = extra_title
                if extra_project and not buckets[extra_sid]["project_name"]:
                    buckets[extra_sid]["project_name"] = extra_project
        if cached_titles:
            for sid, entry in buckets.items():
                if title := cls._clean_scope_title(cached_titles.get(sid)):
                    entry["title"] = title
        ordered = sorted(
            buckets.values(),
            key=lambda item: (item["_attention"], *item["_latest"][:2], item["session_id"]),
            reverse=True,
        )
        return [
            {
                "session_id": item["session_id"],
                "title": item["title"],
                "project_name": item["project_name"],
                "running_count": item["running_count"],
                "total_count": item["total_count"],
                "group_count": len(item["_groups"]) or item["total_count"],
                "latest_ts": item["_latest"][0],
            }
            for item in ordered
        ]

    def infer_default_cwd(
        self, parent_session_id: str | None = None, *, runs: Iterable[Mapping[str, Any]] | None = None,
    ) -> str:
        worktrees_root = codex_run.get_worktree_root(self.data_dir)

        def validated_cwd(raw_cwd: Any, *, from_history: bool = False) -> str | None:
            if not isinstance(raw_cwd, str) or not raw_cwd.strip():
                return None
            try:
                path = Path(raw_cwd.strip())
                if path.is_absolute():
                    resolved = path.resolve()
                    if resolved.is_dir() and not (from_history and resolved.is_relative_to(worktrees_root)):
                        return str(resolved)
            except (OSError, RuntimeError, ValueError):
                pass
            return None

        for key in ("ANTIGRAVITY_WORKSPACE_ROOT", "WORKSPACE_FOLDER"):
            if cwd := validated_cwd(os.environ.get(key)):
                return cwd
        session = codex_catalog._clean_optional_str(parent_session_id) or codex_catalog._clean_optional_str(
            os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
        )
        # ws: 分组由目录名推断，不是会话身份，同名项目可能碰撞。
        if session and session != "default" and not session.startswith("ws:"):
            candidates = (
                list(runs) if runs is not None
                else self.list_runs(limit=10, include_closed=True, parent_session_id=session)
            )
            if runs is not None:
                candidates = [item for item in candidates if self._run_parent_session_id(item) == session][:10]
            for item in candidates:
                if item.get("expired"):
                    continue
                worktree = item.get("worktree")
                if isinstance(worktree, dict) and (cwd := validated_cwd(worktree.get("base_repo"), from_history=True)):
                    return cwd
                if cwd := validated_cwd(item.get("cwd"), from_history=True):
                    return cwd
        return ""

    @property
    def _groups_path(self) -> Path:
        return self.data_dir / "thread-groups.json"

    def _read_groups(self, *, recover=True) -> dict[str, dict[str, Any]]:
        path = self._groups_path
        if not recover:
            with self._cache_lock:
                self._groups_cache = None
        if _data_path_is_link(path):
            raise ValueError("Thread groups must not be stored in a linked file.")
        try:
            info = path.lstat()
        except FileNotFoundError:
            with self._cache_lock:
                self._groups_cache = None
            return {}
        signature = (info.st_mtime_ns, info.st_size, info.st_ino)
        if recover:
            with self._cache_lock:
                cached = getattr(self, "_groups_cache", None)
                if cached is not None and cached[:3] == signature:
                    return copy.deepcopy(cached[3])
        raw_text: str | None = None
        for attempt in range(5):
            try:
                raw_text = path.read_text(encoding="utf-8")
                break
            except FileNotFoundError:
                with self._cache_lock:
                    self._groups_cache = None
                return {}
            except UnicodeError:
                if recover:
                    return {}
                raise ValueError("Invalid thread-groups.json.") from None
            except PermissionError:
                if os.name != "nt" or attempt == 4:
                    raise
                time.sleep(0.01 * (attempt + 1))
                try:
                    info = path.lstat()
                    signature = (info.st_mtime_ns, info.st_size, info.st_ino)
                except FileNotFoundError:
                    with self._cache_lock:
                        self._groups_cache = None
                    return {}
        assert raw_text is not None
        try:
            raw = json.loads(raw_text, parse_constant=codex_catalog._reject_json_constant)
            if not isinstance(raw, dict):
                raise ValueError("Invalid thread-groups.json.")
        except (ValueError, RecursionError):
            if recover:
                return {}  # 损坏的索引不妨碍只读历史；写操作不能用空索引覆盖它。
            raise ValueError("Invalid thread-groups.json.") from None

        def valid(group):
            if not isinstance(group, dict) or not isinstance(group.get("turns"), list):
                return False
            turns = group["turns"]
            return (bool(turns) and all(isinstance(t, str) and _RUN_ID_RE.fullmatch(t) and ".." not in t for t in turns)
                    and group.get("head_run_id") in turns)

        groups = {gid: group for gid, group in raw.items() if valid(group)
                  and (group.get("pending_launch") is None or valid(group["pending_launch"]))}
        if recover:
            self._recover_pending_groups(groups)
        if recover and all("pending_launch" not in value for value in groups.values()):
            with self._cache_lock:
                self._groups_cache = (signature[0], signature[1], signature[2], copy.deepcopy(groups))
        return groups

    def _recover_pending_groups(self, groups):
        recovered = False
        for group_id, group in list(groups.items()):
            if "pending_launch" not in group:
                continue
            state = self._load_persisted_state(group["head_run_id"])
            if state and not state.get("launch_rolled_back") and not state.get("launch_confirmed"):
                # 启动中的占位对其他进程可见，不能把活着的启动者当作崩溃。
                with self._lock:
                    local = self._runs.get(group["head_run_id"])
                if (local is not None and not local.launch_rolled_back) or self._owner_process_may_be_alive(state):
                    continue
            previous = group.pop("pending_launch")
            if not state or state.get("launch_rolled_back") or not state.get("launch_confirmed"):
                if previous is None:
                    groups.pop(group_id)
                else:
                    groups[group_id] = previous
            recovered = True
        return recovered

    @contextmanager
    def _locked_groups(self):
        self._require_writable_storage()
        with codex_run.run_state_lock(self._groups_path, lock_name=".thread-groups.lock"):
            groups = _LockedGroups(self._read_groups(recover=False))
            if self._recover_pending_groups(groups):
                self._write_groups(groups)
            try:
                yield groups
            finally:
                groups.locked = False

    def _write_groups(self, groups: dict[str, dict[str, Any]]) -> None:
        with self._cache_lock:
            self._groups_cache = None
        codex_catalog.atomic_write_text(self._groups_path, json.dumps(groups, ensure_ascii=False) + "\n")

    @staticmethod
    def _group_for_run(groups: dict[str, dict[str, Any]], run_id: str):
        for group_id, group in groups.items():
            if run_id in group["turns"]:
                return group_id, group
        return None, None

    @staticmethod
    def _redact_attachment_paths(summary, raw_paths=()):
        candidates = [*raw_paths, *(image["path"] for image in summary.get("images") or ())]
        cwd_raw = summary.get("cwd")
        if isinstance(cwd_raw, str) and cwd_raw.strip():
            cwd_slash = posixpath.normpath(cwd_raw.strip().replace(chr(92), "/")).rstrip("/")
            cwd_lower = cwd_slash.lower() if os.name == "nt" else cwd_slash
            for p in tuple(candidates):
                if not isinstance(p, str) or not p.strip():
                    continue
                p_slash = posixpath.normpath(p.strip().replace(chr(92), "/"))
                p_cmp = p_slash.lower() if os.name == "nt" else p_slash
                if p_cmp.startswith(cwd_lower + "/"):
                    rel = p_slash[len(cwd_slash) + 1:]
                    if rel:
                        candidates.append(rel)
        pattern = _image_path_variants(candidates)
        if not pattern:
            return summary
        summary = dict(summary)
        for key in ("work_digest", "error", "title", "role", "prompt_preview", "last_agent_message"):
            if isinstance(summary.get(key), str):
                summary[key] = pattern.sub("<image>", summary[key])
        return summary

    def _append_ledger(self, summary, raw_paths=()):
        if not summary.get("launch_rolled_back"):
            codex_telemetry.append_ledger_record(self.data_dir, self._redact_attachment_paths(summary, raw_paths))

    def _read_launch_spec(self, run_id: str) -> dict[str, Any] | None:
        path = self._run_file(run_id, "launch-spec.json")
        return codex_catalog._read_json_object(path, reject_symlink=True) or None

    def _persistence(self, params, resolved, source_home, origin, *, home_id="default", allow_oauth=False):
        config_mode = codex_run.resolve_config_mode(resolved["effective"]["config_mode"], False, True)
        oauth_id = codex_oauth.OAUTH_PRIVATE_HOME_ID
        requested = params.get("persist")
        requested = "auto" if requested is None else requested
        shared = requested is True and (resolved["wb_cfg"].get("mapping") or {}).get("subagent_storage_mode") == "shared"
        if ((allow_oauth or home_id == oauth_id) and home_id in ("default", oauth_id) and config_mode == "isolated"
                and (requested == "auto" or requested is True) and not shared
                and resolved["effective"].get("provider") == "openai"
                and codex_oauth.get_private_oauth_status(self.data_dir, source_home).get("ready")):
            eligible, _ = codex_catalog.can_use_private_codex_home(source_home, self.data_dir, cfg=resolved)
            if home_id == oauth_id or not eligible:
                return {"persist_requested": requested, "persist_effective": True, "codex_home_mode": "private",
                        "runtime_home": codex_catalog.get_private_codex_home_by_id(self.data_dir, oauth_id),
                        "home_id": oauth_id, "persist_fallback_reason": None}
        return codex_recovery.resolve_persistence_policy(
            params.get("persist"), {**resolved, "config_mode": config_mode}, source_home, self.data_dir,
            origin, home_id=home_id, env=os.environ,
        )

    def persistence_meta(self, source_home: Path, wb_cfg: dict[str, Any]) -> dict[str, Any]:
        mapping = wb_cfg.get("mapping") or {}
        def file_sig(path: Path):
            try:
                info = path.stat()
                return (info.st_mtime_ns, info.st_size)
            except OSError:
                return None
        env_sig = tuple(
            (k, bool(v.strip()))
            for k, v in sorted(os.environ.items())
            if _SENSITIVE_ENV_KEY_RE.search(k) or k in ("CODEX_HOME", "AGY_CODEX_DATA_DIR")
        )
        key = (
            Path(source_home), file_sig(Path(source_home) / "config.toml"),
            file_sig(Path(source_home) / "auth.json"),
            file_sig(codex_catalog.get_private_codex_home_by_id(self.data_dir, "oauth-private") / "auth.json"),
            self._hash_payload(wb_cfg), env_sig,
        )
        with self._cache_lock:
            cache = getattr(self, "_persistence_meta_cache", None)
            if cache is None:
                cache = self._persistence_meta_cache = {}
            if key in cache:
                return dict(cache[key])
        try:
            if wb_cfg.get("_config_error"):
                raise ValueError(wb_cfg["_config_error"])
            resolved = codex_catalog.resolve_effective_run_config(
                source_home, self.data_dir, workbench_config=wb_cfg, enforce_orchestrator_guard=False,
            )
            if codex_run.resolve_config_mode(resolved["effective"]["config_mode"], False, True) != "isolated":
                eligible, reason = False, "Private CODEX_HOME persistence requires config_mode='isolated'"
            else:
                eligible, reason = codex_catalog.can_use_private_codex_home(
                    source_home, self.data_dir, cfg=resolved, env=os.environ,
                )
        except (OSError, ValueError, RuntimeError) as exc:
            eligible, reason = False, str(exc)
        result = {"subagent_storage_mode": mapping.get("subagent_storage_mode", "private"),
                  "private_persist_eligible": eligible, "private_persist_reason": reason}
        with self._cache_lock:
            cache = getattr(self, "_persistence_meta_cache", None)
            if cache is None:
                cache = self._persistence_meta_cache = {}
            cache[key] = dict(result)
            if len(cache) > 32:
                cache.pop(next(iter(cache)))
        return result

    @staticmethod
    def _hash_payload(payload: Any) -> str:
        return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")).hexdigest()

    @classmethod
    def _policy_fingerprint(cls, resolved, meta, *, cwd, search, add_dir, home_mode, home):
        effective = {key: val for key, val in meta["effective"].items() if key != "original_effort"}
        # 非隔离模式会加载源配置；对未知策略变化保守拒绝，不记录配置原文或凭据。
        inherited = None
        if effective["config_mode"] != "isolated":
            inherited = [cls._hash_payload(resolved[key]) for key in ("base_cfg", "worker_cfg")]
        return cls._hash_payload({
            "effective": effective, "cwd": str(cwd), "search": search, "add_dir": add_dir,
            "home_mode": home_mode, "home": str(home), "overrides": meta["raw_overrides_digest"],
            "inherited": inherited,
            "allow_nested": (resolved["wb_cfg"].get("mapping") or {}).get("allow_nested_subagents", False),
        })

    @staticmethod
    def _validate_review_arguments(params: Mapping[str, Any]) -> None:
        if not isinstance(params.get("review_target"), Mapping):
            raise ValueError("review_target must be an object.")
        if params.get("search"):
            raise ValueError("review_target cannot be combined with search.")
        forbidden = ("prompt", "preset", "add_dir", "session_id")
        if any(key in params for key in forbidden) or params.get("mode") == "write":
            raise ValueError("review_target is mutually exclusive with prompt, preset, mode='write', add_dir and session_id.")
        if any(params.get(key) for key in ("images", "context_files", "acceptance_criteria", "non_goals")):
            raise ValueError("Native review does not accept attachments or custom instructions.")

    @staticmethod
    def _git_head(cwd: Path) -> str | None:
        try:
            result = codex_run.run_git(cwd, ["rev-parse", "--verify", "HEAD"])
        except (OSError, subprocess.SubprocessError):
            return None
        oid = result.stdout.strip()
        return oid if result.returncode == 0 and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", oid) else None

    def _fork_source(self, groups, run_id, *, reply_token, cwd, home_mode, runtime_home):
        _, group = self._group_for_run(groups, run_id)
        if not self._reply_authorized(group, reply_token):
            raise ValueError("fork_scope_mismatch: Cannot verify ownership of the source run.")
        source = self._get_summary(run_id, groups=groups)
        spec = self._read_launch_spec(run_id) or {}
        broker = spec.get("backend") == "broker"
        if (source.get("status") not in codex_recovery.TERMINAL_RUN_STATUSES or source.get("expired")
                or source.get("status") == "expired" or source.get("mode") != "read-only"
                or not source.get("persist_effective") or self._has_running_worker(run_id)):
            raise ValueError("fork_invalid_source: Requires a completed persistent read-only source.")
        if not broker and group.get("head_run_id") != run_id:
            raise ValueError("fork_stale_head: exec can only fork the current thread head.")
        if home_mode != spec.get("codex_home_mode") or str(runtime_home.resolve()) != spec.get("codex_home_path"):
            raise ValueError("fork_trust_mismatch: Source and target must use the same Codex home.")
        if not isinstance(spec.get("cwd"), str) or Path(spec["cwd"]).resolve() != cwd.resolve():
            raise ValueError("fork_workspace_mismatch: Source and target must use the same working directory.")
        expected = spec.get("git_head_oid") or (spec.get("worktree") or {}).get("base_oid")
        try:
            clean = codex_run.run_git(cwd, ["status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none"])
        except (OSError, subprocess.SubprocessError):
            raise ValueError("fork_dirty_baseline: Cannot verify a clean Git baseline.") from None
        if not expected or self._git_head(cwd) != expected or clean.returncode or clean.stdout.strip():
            raise ValueError("fork_dirty_baseline: Requires a clean worktree at the recorded source HEAD.")
        sid = codex_run.normalize_session_uuid(source.get("session_id"))
        turn_id = None
        if broker:
            view = self._broker_call("get_run", run_id)
            turn_id = view.get("turn_id")
            if not turn_id or view.get("thread_id") != sid or view.get("status") not in codex_recovery.TERMINAL_RUN_STATUSES:
                raise ValueError("fork_unavailable: Cannot verify the completed broker turn.")
        return sid, turn_id, broker

    def _normalize_persisted_state(
        self, data: dict[str, Any], run_id: str | None = None, *, retention_hours: int | None = None,
    ) -> dict[str, Any]:
        if run_id is not None:
            self._apply_cancellation(data, run_id)
        data.setdefault("turn_origin", data.get("origin") or "agent")
        turn_index = data.get("turn_index")
        if type(turn_index) is not int or turn_index < 1:
            data["turn_index"] = 1
        if data.get("status") == "running":
            now = time.time()
            # Broker 任务没有独立的 exec 进程，由 Broker 快照和离线宽限期判断存活。
            identity = "unverified" if data.get("backend") == "broker" else self._persisted_process_identity(data)
            data["process_verified"] = identity == "verified"
            if identity in ("verified", "unverified") or self._owner_process_may_be_alive(data):
                started_at = data.get("started_at")
                elapsed = data.get("elapsed_sec")
                if isinstance(started_at, (int, float)):
                    elapsed = round(max(0.0, now - float(started_at)), 2)
                    data["elapsed_sec"] = elapsed
                raw_timeout = data.get("timeout_sec")
                if (
                    isinstance(raw_timeout, (int, float))
                    and not isinstance(raw_timeout, bool)
                    and raw_timeout > 0
                    and isinstance(elapsed, (int, float))
                ):
                    data["remaining_timeout_sec"] = max(
                        0, int(round(float(raw_timeout) - float(elapsed)))
                    )
                else:
                    data["remaining_timeout_sec"] = None
            else:
                data["status"] = "error"
                data["ok"] = False
                data["pid"] = None
                data["remaining_timeout_sec"] = None
                data["error"] = ("Original CLI process exited." if identity == "exited"
                                 else "Original CLI process identity changed (PID reused).")
        now = time.time()
        last_activity = data.get("last_activity_at")
        if not last_activity and data.get("backend") == "broker":
            last_activity = data.get("started_at")
        last_activity = last_activity or data.get("updated_at") or data.get("started_at")
        if not isinstance(last_activity, (int, float)):
            last_activity = now
        loop_reason = data.get("health_reason") if data.get("health") == "loop_warning" else None
        health, reason, idle = _run_health(data.get("status", ""), last_activity, loop_reason, now)
        if data.get("backend") != "broker" and health == "stalled" and data.get("health") != "stalled":
            # 跨进程只读的 exec 快照没有新事件写盘。按同一磁盘版本推导一次边沿，不在查询中改写状态。
            seq = data.get("guidance_seq")
            data["guidance_seq"] = (seq if type(seq) is int and seq >= 0 else 0) + 1
        data.update(last_activity_at=last_activity, health=health, health_reason=reason, idle_sec=idle)
        data.setdefault("in_flight_command", None)
        data.setdefault("recent_errors", [])
        pre_normalized = data.pop("_pre_normalized_prompt", False) is True
        if not pre_normalized:
            task_source = data.get("task_prompt") or data.get("prompt") or data.get("prompt_preview")
            data["task_prompt"] = _safe_task_prompt(task_source)
            data["context_files"] = _normalize_context_file_labels(data.get("context_files"))
        if data.get("status") != "running":
            data["in_flight_command"] = None
        data.update(_pin_fields(data))
        ref = codex_telemetry.retention_reference(data)
        if retention_hours is None:
            retention_hours = self._retention_hours() if ref is not None and data.get("status") != "running" else 24
        _apply_recovery(data, retention_hours=retention_hours)
        if data.get("status") == "running" and not data.get("steer_unavailable_reason"):
            data["steer_unavailable_reason"] = codex_broker_telemetry.format_steer_unavailable_reason(data)
        # Older versions also wrote cumulative turn usage to last_turn_usage; discard ambiguous snapshots.
        last_usage = data.get("last_turn_usage") if data.get("last_turn_usage_source") == "last_token_usage" else None
        data.update(_context_fields(data.get("context_window"), last_usage))
        return data

    def _get_summary(
        self, run_id: str, *, groups: dict[str, Any] | None = None,
        retention_hours: int | None = None, use_cache: bool = True,
    ) -> dict[str, Any]:
        run_id = self._validate_run_id(run_id)
        if self._evict_if_destroyed_on_disk(run_id):
            raise ValueError(f"Unknown run_id: {run_id}")
        with self._lock:
            state = self._runs.get(run_id)
        if state is not None:
            return self._live_summary(state, groups=groups, retention_hours=retention_hours, use_cache=use_cache)
        persisted = self._load_persisted_state(run_id)
        if persisted is None:
            raise ValueError(f"Unknown run_id: {run_id}")
        persisted.pop("events", None)
        persisted.pop("seq", None)
        return self._summary_recovery(
            self._normalize_persisted_state(persisted, run_id, retention_hours=retention_hours),
            groups=groups, retention_hours=retention_hours, use_cache=use_cache,
        )

    @staticmethod
    def _control_cursors(value):
        if not isinstance(value, dict) or any(not isinstance(key, str) or type(seq) is not int or seq < 0
                                              for key, seq in value.items()):
            raise ValueError("after_control_seq must map run identifiers to non-negative integers.")
        return value

    @staticmethod
    def _guidance_cursors(value):
        if not isinstance(value, dict) or any(
            not isinstance(key, str) or not _RUN_ID_RE.fullmatch(key) or type(seq) is not int or seq < 0
            for key, seq in value.items()
        ):
            raise ValueError("after_guidance_seq must map run identifiers to non-negative integers.")
        return value

    def _wait_offsets(self, run_ids, after_guidance_seq):
        # 同时睡眠的调用各自保存起始游标。其他等待者先收到提醒，不能吞掉本次调用的通知。
        supplied = self._guidance_cursors(after_guidance_seq) if after_guidance_seq is not None else {}
        with self._cache_lock:
            return {rid: supplied.get(rid, self._guidance_delivered.get(rid, 0)) for rid in run_ids}

    def _remember_guidance(self, advanced):
        with self._cache_lock:
            for rid, seq in advanced.items():
                self._guidance_delivered[rid] = max(seq, self._guidance_delivered.pop(rid, 0))
            while len(self._guidance_delivered) > 512:
                self._guidance_delivered.pop(next(iter(self._guidance_delivered)))

    def _control_events_for_run(
        self, run_id: str, group_id: str | None, *, turn_index: int = 1,
    ) -> tuple[list[dict[str, Any]], int, int]:
        gid = group_id or run_id
        if not isinstance(gid, str) or not _RUN_ID_RE.fullmatch(gid):
            return [], 0, 0
        path = self.data_dir / "broker-control" / f"{gid}.json"
        def drop_cached() -> None:
            with self._cache_lock:
                cache = getattr(self, "_control_journal_cache", None)
                if cache is not None:
                    cache.pop(gid, None)
        try:
            info = path.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_size > 16 * 1024 * 1024
                    or getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)):
                drop_cached()
                return [], 0, 0
        except FileNotFoundError:
            drop_cached()
            return [], 0, 0
        except OSError:
            drop_cached()
            return [], 0, 0
        signature = (info.st_mtime_ns, info.st_size, info.st_ino)
        with self._cache_lock:
            cache = getattr(self, "_control_journal_cache", None)
            if cache is None:
                cache = self._control_journal_cache = {}
            cached = cache.get(gid)
        if cached is not None and cached[:3] == signature:
            control_seq, events = cached[3], cached[4]
        else:
            try:
                flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
                with os.fdopen(os.open(path, flags), "rb") as stream:
                    if not os.path.samestat(info, os.fstat(stream.fileno())):
                        drop_cached()
                        return [], 0, 0
                    raw = stream.read(16 * 1024 * 1024 + 1)
                if len(raw) > 16 * 1024 * 1024:
                    drop_cached()
                    return [], 0, 0
                journal = json.loads(raw.decode("utf-8-sig"))
            except (OSError, ValueError, UnicodeError, RecursionError):
                drop_cached()
                return [], 0, 0
            if not isinstance(journal, dict):
                drop_cached()
                return [], 0, 0
            control_seq = journal.get("control_seq")
            control_seq = control_seq if type(control_seq) is int and control_seq >= 0 else 0
            normalized = []
            for raw_event in journal.get("events") if isinstance(journal.get("events"), list) else []:
                event = _control_event(raw_event)
                if event is not None:
                    normalized.append(event)
            events = tuple(normalized)
            with self._cache_lock:
                cache = getattr(self, "_control_journal_cache", None)
                if cache is None:
                    cache = self._control_journal_cache = {}
                cache[gid] = (signature[0], signature[1], signature[2], control_seq, events)
                if len(cache) > 512:
                    cache.pop(next(iter(cache)))
        filtered = _filter_control_events(events, run_id, gid, turn_index=turn_index)
        steer_count = sum(
            1 for event in filtered if event.get("kind") == "steer" and event.get("disposition") == "accepted"
        )
        return filtered[-32:], steer_count, control_seq

    def _attach_control_summary(self, summary: dict[str, Any]) -> dict[str, Any]:
        events, steer_count, control_seq = self._control_events_for_run(
            str(summary.get("run_id") or ""), summary.get("thread_group_id"),
            turn_index=summary.get("turn_index") if type(summary.get("turn_index")) is int else 1,
        )
        summary["control_events"] = events
        summary["steer_count"] = max(0, int(steer_count))
        if type(summary.get("control_seq")) is not int or control_seq > summary["control_seq"]:
            summary["control_seq"] = control_seq
        return summary

    def _control_page(self, summaries, cursors, *, timeout=0, wait_mode="all", guidance=None):
        ids = list(dict.fromkeys(s["run_id"] for s in summaries if s.get("backend") == "broker"))[:128]
        if not ids:
            return {}
        # 旧 Broker 不认识新增参数。缺少序号的视图继续使用原本的长轮询协议。
        offsets = {rid: guidance[rid] for rid in ids if guidance and rid in guidance}
        view = self._broker_call("wait_for_events", ids, timeout=timeout, wait_mode=wait_mode,
                                 after_control_seq=cursors, **({"after_guidance_seq": offsets} if offsets else {}))
        pages = view.get("control_events") or {}
        summary_by_id = {item.get("run_id"): item for item in summaries}
        filtered_pages = {}
        for rid, events in pages.items():
            summary = summary_by_id.get(rid)
            if rid not in cursors or not isinstance(events, list) or not summary:
                continue
            gid = summary.get("thread_group_id") or rid
            turn_index = summary.get("turn_index") if type(summary.get("turn_index")) is int else 1
            filtered_pages[rid] = [
                item for raw in _filter_control_events(events[:32], rid, gid, turn_index=turn_index)
                if (item := _control_event(raw))
            ]
        return {"wake_reason": view.get("wake_reason"),
                "control_events": filtered_pages,
                "has_more": view.get("has_more") is True, "cursor_expired": view.get("cursor_expired") is True}

    @staticmethod
    def _scoped_cursors(authorized_runs, cursors):
        return {r["run_id"]: cursors[r["run_id"]] for r in authorized_runs if r["run_id"] in cursors}

    def _control_run(self, run_id, expected_turn_id, request_id, expected_control_seq, *, actor, reply_token, **payload):
        run_id = self._validate_run_id(run_id)
        self._request_id(request_id)
        if (not isinstance(expected_turn_id, str) or not expected_turn_id.strip()
                or type(expected_control_seq) is not int or expected_control_seq < 0):
            raise ValueError("Provide expected_turn_id and a non-negative expected_control_seq.")
        gid, group = self._group_for_run(self._read_groups(), run_id)
        def reject(reason):
            return {"ok": False, "run_id": run_id, "disposition": "rejected", "reason_code": reason,
                    "error": _CONTROL_ERRORS[reason]}
        if actor == "agent" and not self._reply_authorized(group, reply_token):
            if group and group.get("origin") != "agent":
                return reject("user_thread_forbidden")
            return reject("session_scope_mismatch")
        if not group or (self._read_launch_spec(run_id) or {}).get("backend") != "broker":
            return reject("steer_unavailable")
        if group.get("closed"):
            return reject("closed")
        if actor == "agent" and not codex_catalog.load_workbench_config(self.data_dir).get("enabled", True):
            return reject("disabled")
        method = "answer_pending_question" if "question_id" in payload else "steer_turn"
        turn_key = "turn_id" if method == "answer_pending_question" else "expected_turn_id"
        reply = self._broker_call(method, gid, run_id=run_id, request_id=request_id,
                                  expected_control_seq=expected_control_seq, actor=actor,
                                  **{turn_key: expected_turn_id}, **payload)
        if "disposition" not in reply:
            return {"ok": False, "run_id": run_id, "disposition": "unknown", "reason_code": "delivery_unknown",
                    "error": _CONTROL_ERRORS["delivery_unknown"]}
        if isinstance(reply.get("control_events"), list):
            turn_index = (self._load_persisted_state(run_id) or {}).get("turn_index")
            if type(turn_index) is not int or turn_index < 1:
                turn_index = group["turns"].index(run_id) + 1
            reply["control_events"] = [
                item for raw in _filter_control_events(reply["control_events"][:32], run_id, gid, turn_index=turn_index)
                if (item := _control_event(raw))
            ]
        reply["ok"] = reply.get("disposition") == "accepted"
        if not reply["ok"] and not reply.get("error"):
            reply["error"] = _CONTROL_ERRORS.get(reply.get("reason_code"), "无法执行本次操作，请刷新并核对任务状态。")
        return reply

    def steer_run(self, run_id, expected_turn_id, request_id, expected_control_seq, *, prompt, images=(),
                  context_files=(), actor="agent", reply_token=None):
        if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 4096:
            raise ValueError("prompt must be a non-empty string up to 4096 characters.")
        if any(not isinstance(refs, (list, tuple)) or any(not isinstance(x, str) for x in refs)
               for refs in (images, context_files)):
            raise ValueError("images and context_files must be arrays of strings.")
        return self._control_run(run_id, expected_turn_id, request_id, expected_control_seq, actor=actor,
                                 reply_token=reply_token, prompt=prompt, images=images, context_files=context_files)

    def answer_question(self, run_id, expected_turn_id, request_id, expected_control_seq, *, answer, actor="agent",
                        reply_token=None):
        if (not isinstance(answer, dict) or set(answer) != {"question_id", "answer_text"}
                or not isinstance(answer["question_id"], str) or not 0 < len(answer["question_id"]) <= 128
                or not isinstance(answer["answer_text"], str) or len(answer["answer_text"]) > 4096):
            raise ValueError("answer requires question_id and answer_text.")
        return self._control_run(run_id, expected_turn_id, request_id, expected_control_seq,
                                 actor=actor, reply_token=reply_token, **answer)

    def _wait_control_page(self, runs, cursors, timeout, wait_mode, *, guidance=None):
        # IPC 的长轮询可能等待 120 秒。只把只读等待交给 daemon，stdio 关闭不必等 Broker 响应。
        wake = threading.Event()
        result = {}
        failure = []

        def poll():
            try:
                result.update(self._control_page(runs, cursors, timeout=timeout, wait_mode=wait_mode, guidance=guidance))
            except Exception as exc:
                failure.append(exc)
            finally:
                wake.set()

        with self._lock:
            if self._shutting_down:
                raise ValueError("The run manager is shutting down.")
            self._broker_waiters.add(wake)
        try:
            threading.Thread(target=poll, name="agy-broker-wait", daemon=True).start()
            wake.wait()
            if self._shutting_down:
                raise ValueError("The run manager is shutting down.")
            if failure:
                raise failure[0]
            return result
        finally:
            with self._lock:
                self._broker_waiters.discard(wake)

    def wait_runs(
        self,
        run_ids: list[str],
        *,
        wait_mode: str = "all",
        timeout: int = 120, after_control_seq: dict[str, int] | None = None,
        after_guidance_seq: dict[str, int] | None = None,
        reply_token: str | None = None, reply_tokens: dict[str, str] | None = None, model_visible: bool = False,
    ) -> dict[str, Any]:
        """Wait for one or multiple runs (`all` or `any`), treating wait timeout as non-fatal."""
        if not run_ids:
            raise ValueError("Provide 'run_id' or non-empty 'run_ids'.")
        if wait_mode not in ("all", "any"):
            raise ValueError("'wait_mode' must be 'all' or 'any'.")

        deadline = None if timeout <= 0 else (time.monotonic() + timeout)
        cursors = self._control_cursors(after_control_seq) if after_control_seq is not None else {}
        guidance_cursors = self._wait_offsets(run_ids, after_guidance_seq)
        page = {}
        guided = {}
        terminal = codex_recovery.TERMINAL_RUN_STATUSES
        while True:
            if self._shutting_down:
                raise ValueError("The run manager is shutting down.")
            with self._any_done_cond:
                generation = self._guidance_generation
            summaries = [self._get_summary(rid) for rid in run_ids]
            groups = self._read_groups() if model_visible else {}
            authorized = [s for s in summaries if not model_visible or (
                s.get("authorized") is not False and self._status_access(s, groups, reply_token, reply_tokens) == "authorized"
            )]
            authorized_broker = [s for s in authorized if s.get("backend") == "broker"]
            scoped = self._scoped_cursors(authorized_broker, cursors)
            if scoped and page.get("wake_reason") not in ("control_changed", "question_pending"):
                page = self._control_page(authorized_broker, scoped)
            elif after_control_seq is None and page.get("wake_reason") != "question_pending":
                if any(s.get("pending_question") for s in authorized_broker):
                    page = {"wake_reason": "question_pending"}
            finished_ids = [s["run_id"] for s in summaries if s.get("status") in terminal]
            still_running_ids = [s["run_id"] for s in summaries if s.get("status") not in terminal]

            if page.get("wake_reason") in ("control_changed", "question_pending"):
                timed_out = False
                break
            if not still_running_ids:
                timed_out = False
                break
            if wait_mode == "any" and finished_ids:
                timed_out = False
                break
            live = {r["run_id"]: r["guidance_seq"] for r in authorized
                    if r.get("status") == "running" and type(r.get("guidance_seq")) is int}
            guided = {rid: seq for rid, seq in live.items() if seq > guidance_cursors[rid]}
            if guided:
                timed_out = False
                break
            if deadline is not None:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    timed_out = True
                    break
                wait_slice = min(rem, 0.5)
            else:
                wait_slice = 0.5

            # 静默没有新事件。让本地等待在下一个 180s 边沿重查，Broker 自身按同一阈值计时。
            now = time.time()
            until_stall = min((
                max(0.001, r["last_activity_at"] + codex_pulse.STALL_SECONDS - now)
                for r in authorized if r.get("backend") != "broker" and r.get("status") == "running"
                and r.get("health") != "stalled" and type(r.get("last_activity_at")) in (int, float)
            ), default=0.5)
            wait_slice = min(wait_slice, until_stall)
            active_broker = [r for r in authorized_broker if r.get("status") not in terminal]
            if active_broker:
                if len(active_broker) == len(still_running_ids) and len(active_broker) <= 128:
                    wait_slice = min(120, rem) if deadline is not None else 120
                # starting 可以在本次长轮询内转为 running；先登记游标，实际交付仍只认 running。
                offsets = {r["run_id"]: guidance_cursors[r["run_id"]] for r in active_broker
                           if type(r.get("guidance_seq")) is int}
                next_page = self._wait_control_page(active_broker, scoped, wait_slice,
                                                    wait_mode if after_control_seq is None else "any", guidance=offsets)
                if next_page.get("wake_reason") in ("control_changed", "question_pending"):
                    page = next_page
                    continue
                if next_page.get("wake_reason") not in (None, "broker_closing"):
                    continue
            with self._any_done_cond:
                if self._shutting_down:
                    raise ValueError("The run manager is shutting down.")
                if generation != self._guidance_generation:
                    continue  # 读取快照至进入 Condition 之间已有新的脉搏边沿。
                in_mem_done = False
                for rid in still_running_ids:
                    st = self._runs.get(rid)
                    if st is not None and st.done_event.is_set():
                        in_mem_done = True
                        break
                if not in_mem_done:
                    # 长轮询失败或 Broker 关闭时可能已经耗尽预算，不能再等同样的时长。
                    remaining = 0.5 if deadline is None else min(0.5, deadline - time.monotonic())
                    if remaining > 0:
                        self._any_done_cond.wait(timeout=min(remaining, until_stall))

        if model_visible:
            summaries = self._project_status(summaries, groups, reply_token, reply_tokens)
        if after_control_seq is not None:
            # 长轮询返回后，上一轮取到的控制页也只能按本轮仍有权限的游标交付。
            control = {
                "control_events": {rid: events for rid, events in page.get("control_events", {}).items() if rid in scoped},
                "has_more": page.get("has_more", False),
                "cursor_expired": page.get("cursor_expired", False),
                "wake_reason": page.get("wake_reason") if page.get("wake_reason") in ("control_changed", "question_pending")
                else ("timeout" if timed_out else "terminal"),
            }
        elif page.get("wake_reason") == "question_pending":
            control = {"wake_reason": "question_pending"}
        else:
            control = {}
        if guided:
            self._remember_guidance(guided)
            control.update(wake_reason="needs_guidance", guidance_run_ids=list(guided))
        elif after_guidance_seq is not None:
            control.setdefault("wake_reason", "timeout" if timed_out else "terminal")
        if len(run_ids) == 1:
            single = {**summaries[0], **control}
            if guided:
                single.update(wait_timed_out=False, still_running_ids=still_running_ids)
            if timed_out:
                single["wait_timed_out"] = True
                single["still_running_ids"] = still_running_ids
                single["note"] = (
                    "Wait timed out while task is still running. Timeout is NOT a task failure; "
                    "inspect progress and errors before steering or waiting again. Do not re-spawn."
                )
            return single

        return {
            "wait_mode": wait_mode,
            "wait_timed_out": timed_out,
            "finished_ids": finished_ids,
            "still_running_ids": still_running_ids,
            "runs": summaries,
            **control,
            **(
                {
                    "note": (
                        "Wait timed out while task(s) are still running. Timeout is NOT a task failure; "
                        "inspect progress and errors before steering or waiting again. Do not re-spawn."
                    )
                }
                if timed_out
                else {}
            ),
        }

    def _project_status(self, items, groups, reply_token, reply_tokens):
        # 仅 status/wait 的最终出口做采样，绝不能移入 _live_summary、组投影或等待循环。
        projected = self.redact_model_recovery(items, groups=groups, reply_token=reply_token, reply_tokens=reply_tokens)
        secrets = None
        for run in projected:
            if run.get("authorized") is not True or run.get("status") != "running":
                continue
            if secrets is None:
                home = codex_run.get_codex_home(self.codex_home)
                supplied = [reply_token, *((reply_tokens or {}).values())]
                secrets = (*_collect_runtime_secret_values(home), *(v for v in supplied if isinstance(v, str)))
            codex_live_progress.project_pulse(run, secrets)
            self._live_files.attach(run, secrets)
        return projected

    def get_status(
        self, run_ids: list[str], *, after_control_seq=None, reply_token: str | None = None,
        reply_tokens: dict[str, str] | None = None, model_visible: bool = False,
    ) -> dict[str, Any]:
        """Non-blocking status check for one or more runs."""
        groups = self._read_groups() if model_visible else {}
        items: list[dict[str, Any]] = []
        for rid in run_ids:
            if model_visible:
                summary = self._get_summary(rid)
                if self._status_access(summary, groups, reply_token, reply_tokens) == "foreign":
                    # 跨会话只需要状态，不读取完整提示词和事件日志。
                    items.append(summary)
                    continue
                if summary.get("status") == "running":
                    # 以实时快照为准，不为找最后一步重放全量日志，也不以空镜像覆盖 Broker 事件。
                    self._attach_control_summary(summary)
                    with self._lock:
                        state = self._runs.get(rid)
                    if state is not None:
                        with state.lock:
                            seq = state.seq
                    else:
                        seq = (self._load_persisted_state(rid) or {}).get("seq")
                    if type(seq) is int and seq >= 0:
                        summary.update(event_count=seq, latest_seq=seq)
                    items.append(summary)
                    continue
            ev_data = self.get_run_events(rid, since_seq=0)
            events = ev_data.get("events") or []
            latest_event = events[-1] if events else None
            ev_data.pop("events", None)
            if ev_data.get("status") != "running" or not ev_data.get("latest_event"):
                ev_data["latest_event"] = latest_event
            ev_data["event_count"] = len(events)
            items.append(ev_data)

        if model_visible:
            items = self._project_status(items, groups, reply_token, reply_tokens)
        wb_cfg = codex_catalog.load_workbench_config(self.data_dir)
        max_conc = int((wb_cfg.get("mapping") or {}).get("max_concurrent_runs", 5))
        extra = {}
        if after_control_seq is not None:
            authorized = [r for r in items if not model_visible or r.get("authorized") is True]
            scoped = self._scoped_cursors(authorized, self._control_cursors(after_control_seq))
            page = self._control_page(authorized, scoped) if scoped else {}
            reason = page.get("wake_reason")
            extra = {"control_events": page.get("control_events", {}), "has_more": page.get("has_more", False),
                     "cursor_expired": page.get("cursor_expired", False),
                     "wake_reason": reason if reason in ("control_changed", "question_pending") else
                     ("terminal" if items and all(r["status"] in codex_recovery.TERMINAL_RUN_STATUSES for r in items) else "timeout")}
        return {"active_runs": self.active_count(), "max_concurrent_runs": max_conc, "runs": items, **extra}

    def _read_persisted_events(self, run_id: str) -> list[dict[str, Any]]:
        events_path = self._events_path(run_id)
        all_events: list[dict[str, Any]] = []
        if events_path.is_file():
            try:
                for raw_line in events_path.read_text(encoding="utf-8").split('\n'):
                    s = raw_line.strip()
                    if not s:
                        continue
                    try:
                        ev = json.loads(s)
                        if isinstance(ev, dict):
                            all_events.append(ev)
                    except json.JSONDecodeError:
                        continue
                return all_events
            except OSError:
                pass
        # Legacy v1.0 fallback: embedded "events" array in state.json
        state_path = self._state_path(run_id)
        if state_path.is_file():
            try:
                raw_state = json.loads(state_path.read_text(encoding="utf-8"))
                if isinstance(raw_state, dict) and isinstance(raw_state.get("events"), list):
                    return [ev for ev in raw_state["events"] if isinstance(ev, dict)]
            except Exception:
                pass
        return []

    @classmethod
    def _overlay_signature(cls, event):
        # 时间戳和本地镜像序号不属于内容；同一命令的输出可在状态不变时继续增长。
        return cls._hash_payload({k: event[k] for k in (
            "status", "command", "display_command", "exit_code", "output", "changes",
            "text", "actor", "disposition", "attachments",
        ) if event.get(k) is not None})

    def _run_event_overlay(self, run_id, all_events, broker_view, *, started_at, since_seq, latest_seq):
        live = {}
        for event in self._broker_activity_events(broker_view, started_at=started_at):
            key = (event["kind"], event["item_id"])
            if event.get("status") == "in_progress" and key in live and live[key].get("status") != "in_progress":
                continue
            live[key] = event
        with self._cache_lock:
            cache = getattr(self, "_event_overlay_cache", None)
            if cache is None:
                cache = self._event_overlay_cache = {}
            cursor = cache.pop(run_id, None)
            if not live and cursor is None:
                return [ev for ev in all_events if int(ev.get("seq", 0)) > since_seq], latest_seq
            if cursor is None:
                cursor = _OverlayCursor(latest_seq, latest_seq)
            cache[run_id] = cursor
            if len(cache) > 128:
                cache.pop(next(iter(cache)))

            events = []
            mirrored = {}
            for event in all_events:
                seq = int(event.get("seq", 0))
                key = (event.get("kind"), event.get("item_id"))
                if key in live:
                    mirrored[key] = event
                # 真实日志追上时，复用已投递的同内容序号；其他新事件不能被虚拟游标吞掉。
                if seq > cursor.mirrored:
                    pending = cursor.pending.get(key)
                    if pending and pending[0] == self._overlay_signature(event):
                        display = pending[1]
                        del cursor.pending[key]
                    else:
                        display = max(cursor.latest + 1, seq)
                        cursor.latest = display
                    if display != seq:
                        cursor.remapped[seq] = display
                display = cursor.remapped.get(seq, seq)
                if display > since_seq:
                    events.append({**event, "seq": display})
            cursor.mirrored = max(cursor.mirrored, latest_seq)
            cursor.latest = max(cursor.latest, latest_seq)
            for key, event in live.items():
                signature = self._overlay_signature(event)
                disk = mirrored.get(key)
                if disk is not None and (self._overlay_signature(disk) == signature or (
                    event.get("status") == "in_progress" and disk.get("status") != "in_progress"
                )):
                    cursor.pending.pop(key, None)
                    continue
                previous = cursor.pending.get(key)
                if previous is None or previous[0] != signature:
                    cursor.latest += 1
                    cursor.pending[key] = signature, cursor.latest
                display = cursor.pending[key][1]
                if display > since_seq:
                    events.append({**event, "seq": display})
            # Broker 只保留最近 128 项，额外留一页以容纳跨进程镜像延迟。
            while len(cursor.pending) > 256:
                cursor.pending.pop(next(iter(cursor.pending)))
            events.sort(key=lambda event: event["seq"])
            return events, cursor.latest

    def get_run_events(self, run_id: str, since_seq: int = 0) -> dict[str, Any]:
        run_id = self._validate_run_id(run_id)
        if self._evict_if_destroyed_on_disk(run_id):
            raise ValueError(f"Unknown run_id: {run_id}")
        with self._lock:
            state = self._runs.get(run_id)
        if state is not None:
            summary, broker_view = self._live_summary_with_broker(state)
            self._attach_control_summary(summary)
            with state.lock:
                summary["prompt"] = state.prompt
                latest_seq = state.seq
                all_events = list(state.events)
            summary["events"], summary["latest_seq"] = self._run_event_overlay(
                run_id, all_events, broker_view, started_at=state.started_at, since_seq=since_seq, latest_seq=latest_seq,
            )
            self._apply_cached_session_titles((summary,))
            return summary

        persisted = self._load_persisted_state(run_id)
        if persisted is None:
            raise ValueError(f"Unknown run_id: {run_id}")
        persisted = self._normalize_persisted_state(persisted, run_id)
        broker_view = self._broker_summary_view(persisted)
        persisted = self._summary_recovery(persisted, broker_view=broker_view)
        prompt_path = self._prompt_path(run_id)
        full_prompt: str | None = None
        if prompt_path.is_file():
            try:
                full_prompt = prompt_path.read_text(encoding="utf-8")
            except OSError:
                full_prompt = None
        persisted["prompt"] = (
            full_prompt if full_prompt is not None else persisted.get("prompt_preview")
        )
        if not persisted.get("context_files"):
            spec = self._read_launch_spec(run_id) or {}
            contract = spec.get("contract") if isinstance(spec, dict) else None
            persisted["context_files"] = _normalize_context_file_labels(
                contract.get("context_files") if isinstance(contract, dict) else None
            )
        task_source = full_prompt if full_prompt is not None else persisted.get("task_prompt") or persisted.get("prompt_preview")
        persisted["task_prompt"] = _safe_task_prompt(task_source)
        self._attach_control_summary(persisted)
        all_events = self._read_persisted_events(run_id)
        max_event_seq = max((int(ev.get("seq", i)) for i, ev in enumerate(all_events, 1)), default=0)
        max_disk_seq = max(int(persisted.pop("seq", 0) or 0), max_event_seq)
        persisted["events"], persisted["latest_seq"] = self._run_event_overlay(
            run_id, all_events, broker_view, started_at=persisted.get("started_at"),
            since_seq=since_seq, latest_seq=max_disk_seq,
        )
        self._apply_cached_session_titles((persisted,))
        return persisted

    def list_runs(
        self,
        *,
        status: str = "all",
        limit: int | None = 40,
        include_closed: bool = False,
        parent_session_id: str | None = None,
        _prune: bool = True,
        _disk_only: bool = False,
        _defer_recovery: bool = False,
        _groups: dict | None = None,
        model_visible: bool = False,
        reply_token: str | None = None,
    ) -> list[dict[str, Any]]:
        if _prune:
            self._maybe_prune_expired()
        retention_hours = self._retention_hours()
        groups = self._read_groups() if _groups is None else _groups
        by_run = {rid: group for group in groups.values() for rid in group.get("turns", ())}
        scope_sid = codex_catalog._clean_optional_str(parent_session_id)
        try:
            with os.scandir(self.runs_dir) as entries:
                disk = {entry.name for entry in entries if entry.is_dir(follow_symlinks=False)}
        except OSError:
            disk = set()
        with self._lock:
            local = dict(self._runs)
        with self._cache_lock:
            cached = self._summary_cache.copy()
        for rid in local.keys() | (cached.keys() - disk):
            if self._evict_if_destroyed_on_disk(rid):
                local.pop(rid, None)

        # 时间前缀只精确到秒。同秒的随机后缀不能用于选出最新的一条。
        candidates = disk | local.keys()
        if not include_closed:
            candidates = {rid for rid in candidates if not by_run.get(rid, {}).get("closed")}
        dated = {rid for rid in candidates if re.match(r"^\d{8}-\d{6}-", rid)}
        # 组索引只有最新一轮可能仍在运行。没有可靠索引的旧任务不能被窗口静默截掉。
        required = candidates - dated
        if not include_closed and status in (None, "", "all", "running"):
            for rid in dated:
                group = by_run.get(rid)
                if rid in local or not group or (
                    group.get("head_run_id", rid) == rid and group.get("status") not in codex_recovery.TERMINAL_RUN_STATUSES
                ):
                    required.add(rid)

        now = time.time()
        items = []
        cutoff = None
        matched = 0
        for rid in sorted(candidates, reverse=True):
            past_window = cutoff is not None and rid[:15] < cutoff
            if past_window and not required:
                break
            if past_window and rid not in required:
                continue
            required.discard(rid)
            state = local.get(rid)
            group = by_run.get(rid)
            if _disk_only or (state is not None and state._last_state_write):
                directory = codex_telemetry.verified_run_directory(self.runs_dir, rid)
                if directory is None or not codex_telemetry._regular_path(directory / "state.json", stat.S_ISREG):
                    continue
            if state is not None:
                with state.lock:
                    state.retention_hours = retention_hours
                run = self._live_summary(state, include_recovery=False, groups=groups)
            else:
                old = cached.get(rid)
                run = None
                skip_terminal = (past_window and rid in dated) or (
                    not include_closed and not group and old and old[3].get("closed")
                )
                if (_defer_recovery or skip_terminal) and old and old[3].get("status") in codex_recovery.TERMINAL_RUN_STATUSES:
                    try:
                        state_path = self._state_path(rid)
                        info = state_path.lstat()
                    except (OSError, ValueError):
                        continue
                    if old[:3] == (info.st_mtime_ns, info.st_size, info.st_ino):
                        if skip_terminal:
                            continue
                        # 全局计数仍需历史记录；命中终态缓存时不重读状态和取消标志的内容。
                        if not state_path.with_name("cancel.flag").exists():
                            run = copy.deepcopy(old[3])
                use_cached_terminal = run is not None
                if not use_cached_terminal:
                    try:
                        run = self._load_persisted_state(rid)
                    except ValueError:
                        continue
                if run is None or run.get("launch_rolled_back"):
                    continue
                group = groups.get(run.get("thread_group_id")) or group
                if not include_closed and (group or {}).get("closed", run.get("closed")):
                    continue
                if scope_sid and self._run_parent_session_id(run) != scope_sid:
                    continue
                run = self._normalize_persisted_state(run, None if use_cached_terminal else rid,
                                                      retention_hours=retention_hours)
                run.pop("events", None)
                run.pop("seq", None)
                run["expired"] = False
                if run.get("backend") == "broker" and (run.get("status") not in codex_recovery.TERMINAL_RUN_STATUSES
                                                       or run.get("finished_at") is None):
                    self._broker_merge(run, groups=groups)

            if run.get("launch_rolled_back") or (scope_sid and self._run_parent_session_id(run) != scope_sid):
                continue
            if status and status != "all" and run.get("status") != status:
                continue
            group = groups.get(run.get("thread_group_id")) or group
            if group:
                for key in ("closed", "closed_at", "closed_by", "pinned", "pinned_at"):
                    if key in group:
                        run[key] = group[key]
            if not include_closed and run.get("closed"):
                continue
            run.update(_expiry_fields(
                run.get("status", ""), run.get("pinned") is True,
                run.get("closed_at") or run.get("finished_at") or run.get("started_at"), retention_hours, now,
            ))
            items.append(run)
            if limit and rid in dated:
                matched += 1
                if matched == limit:
                    cutoff = rid[:15]

        items.sort(key=lambda r: (not include_closed and r.get("status") != "running", -float(r.get("started_at") or 0)))
        items = items if limit is None else items[:limit]
        if not _defer_recovery:
            self._apply_recovery_to_runs(items, groups=groups, retention_hours=retention_hours)
        return self.redact_model_recovery(items, reply_token=reply_token, groups=groups) if model_visible else items

    def _write_cancel_flag(
        self, run_id: str, reason: str, cancelled_at: float, *, actor: str = "user",
        reason_code: str | None = None, cancel_reason: str | None = None,
    ) -> dict[str, Any]:
        flag = {"reason": reason, "cancelled_at": cancelled_at, "actor": actor,
                "reason_code": reason_code or cancel_reason_code(actor), "cancel_reason": cancel_reason}
        codex_catalog.atomic_write_text(self._run_file(run_id, "cancel.flag"), json.dumps(flag, ensure_ascii=False) + "\n")
        return flag

    def _cancel_target(self, run_id: str) -> tuple[RunState | None, dict[str, Any]]:
        """仅取本地快照。鉴权和取消前都不应隐式发起 get_run 或离线对账。"""
        run_id = self._validate_run_id(run_id)
        with self._lock:
            state = self._runs.get(run_id)
        snapshot = state.to_summary_dict() if state is not None else self._load_persisted_state(run_id)
        if snapshot is None:
            raise ValueError(f"Unknown run_id: {run_id}")
        snapshot.pop("seq", None)
        snapshot.pop("_pre_normalized_prompt", None)
        return state, snapshot

    def force_stop_broker(self, *, confirm: bool = False, expected_owner_epoch: int | None = None) -> dict[str, Any]:
        """预览只在当前 Sidecar 内有效，确认时一次性消费并重新核验目标，绝不接收 PID。"""
        self._require_writable_storage()
        if type(confirm) is not bool or (expected_owner_epoch is not None and type(expected_owner_epoch) is not int):
            raise ValueError("Invalid force_stop_broker confirmation.")

        def result(code: str, message: str, **extra: Any) -> dict[str, Any]:
            stopped = code == "broker_stopped"
            return {"ok": stopped, "reason_code": code, "message": message, "broker_stopped": stopped,
                    "descendants_confirmed_stopped": False, **extra}

        target = broker_storage.broker_stop_target(self.data_dir)
        with self._broker_guard:
            preview = getattr(self, "_broker_stop_preview", None)
            self._broker_stop_preview = None
            if target is None:
                return result("broker_identity_unverified", "无法核实本插件 Broker 身份，未执行强停。")
            if not confirm:
                self._broker_stop_preview = (target, time.monotonic() + 60.0)
                return result("confirmation_required", "强停将中断此 Broker 管理的所有会话，且不能保证其子进程退出。请再次确认。",
                              expected_owner_epoch=target.epoch)
            if (not preview or preview[0] != target or preview[1] <= time.monotonic()
                    or expected_owner_epoch != target.epoch):
                return result("broker_confirmation_stale", "确认已失效或 Broker 已更换，请重新核对后再操作。")
        if not broker_ipc.stop_broker_process(target):
            return result("broker_stop_unconfirmed", "无法确认 Broker 已退出，请刷新核对。")
        with self._broker_guard:
            if getattr(self.broker, "owner_epoch", None) == target.epoch and getattr(self.broker, "pid", None) == target.pid:
                self.broker = None
                self._broker_version_verified = False
        return result("broker_stopped", "Broker 已终止，未确认其所有子进程已停止。请刷新核对任务状态。")

    @staticmethod
    def _unconfirmed_stop(snapshot: dict[str, Any], status: str | None = None) -> dict[str, Any]:
        return {"run_id": snapshot["run_id"], "thread_group_id": snapshot.get("thread_group_id") or snapshot["run_id"],
                "status": status or snapshot.get("status") or "running", "ok": False, "reason_code": "delivery_unknown",
                "cancel_unconfirmed": True, "can_force_stop_broker": True,
                "error": "停止未确认：未能核实 Broker 已停止此任务，请刷新核对或重试。"}

    def _recheck_broker_stop(self, run_id: str) -> dict[str, Any]:
        # 只读一次，不重放 interrupt。新连探针不走 attach_ui，避免继承普通 RPC 的长超时。
        try:
            client = self.broker
            if client is None:
                with runtime_broker.RuntimeBrokerClient(self.data_dir, connect_timeout=0.5) as probe:
                    return probe.get_run(run_id, timeout=0.75)
            if isinstance(client, runtime_broker.RuntimeBrokerClient):
                return client.get_run(run_id, timeout=0.75)
            return self._broker_call("get_run", run_id)
        except _BROKER_ERRORS + (EOFError,):
            return {}

    def _cancel_offline_broker_run(
        self, run_id: str, *, actor: str, reason: str | None, run_not_found: bool,
    ) -> dict[str, Any]:
        # 串行化不同管理器的离线写入。等待组锁期间可能已完成任务或更换 Broker。
        with self._locked_groups() as groups:
            state, snapshot = self._cancel_target(run_id)
            disk = self._load_persisted_state(run_id) if state is not None else snapshot
            if disk and disk.get("status") in codex_recovery.TERMINAL_RUN_STATUSES:
                disk.pop("seq", None)
                disk.pop("_pre_normalized_prompt", None)
                return disk
            if snapshot.get("status") in codex_recovery.TERMINAL_RUN_STATUSES:
                return snapshot
            group_id = str(snapshot.get("thread_group_id") or run_id)
            _, rec = self._read_broker_control_run(run_id, group_id)
            if rec and rec.get("status") in codex_recovery.TERMINAL_RUN_STATUSES:
                synced = self._reconcile_offline_broker_run(snapshot, groups=groups)
                if synced is not None:
                    return self._summary_recovery(snapshot, broker_view=synced, groups=groups)
            if not run_not_found and not self._is_broker_offline():
                return self._unconfirmed_stop(snapshot)
            code = cancel_reason_code(actor)
            message = cancel_message(code, reason)
            ledger_updates = {"status": "cancelled", "finished_at": time.time(), "reason_code": code,
                              "cancel_actor": actor, "cancel_reason": reason, "diagnostic_output": message}
            updates = {**ledger_updates, "ok": False, "error": message, "transport_state": "lost"}
            if session_id := (rec or {}).get("thread_id") or snapshot.get("session_id"):
                updates["session_id"] = session_id
            self._persist_broker_terminal_sync(
                run_id, group_id, updates, groups=groups, ledger_updates=ledger_updates,
                ledger_event=(actor, "interrupt", "accepted", code), cancel_reason=message,
            )
        summary = self._get_summary(run_id)
        try:
            self._append_ledger(summary)
        except (OSError, ValueError):
            pass
        return summary

    def cancel_run(self, run_id: str, *, actor: str = "user", reason: str | None = None) -> dict[str, Any]:
        self._require_writable_storage()
        state, snapshot = self._cancel_target(run_id)
        actor = normalize_cancel_actor(actor)
        if reason is not None:
            reason = sanitize_cancel_reason(reason, secrets=_collect_runtime_secret_values(codex_run.get_codex_home(self.codex_home)))
        if snapshot.get("backend") == "broker":
            if snapshot.get("status") in codex_recovery.TERMINAL_RUN_STATUSES:
                return self._get_summary(run_id)
            try:
                view = self._broker_call("interrupt_turn", run_id, actor=actor, reason=reason)
            except EOFError:
                view = {}
            if view.get("status") is None:
                missing = view.get("reason_code") == "run_not_found"
                if missing or self._is_broker_offline():
                    return self._cancel_offline_broker_run(run_id, actor=actor, reason=reason, run_not_found=missing)
                view = self._recheck_broker_stop(run_id)
                if view.get("status") is None and view.get("reason_code") == "run_not_found":
                    return self._cancel_offline_broker_run(run_id, actor=actor, reason=reason, run_not_found=True)
                if view.get("status") not in (*codex_recovery.TERMINAL_RUN_STATUSES, "interrupting"):
                    return self._unconfirmed_stop(snapshot, view.get("status"))
            rpc_timeout = view.get("reason_code") == "timeout" and view.get("cancel_actor") != "timeout"
            if (view.get("status") not in codex_recovery.TERMINAL_RUN_STATUSES
                    and (rpc_timeout or view.get("reason_code") in ("transport_lost", "delivery_unknown"))):
                return self._unconfirmed_stop(snapshot, view["status"])
            return self._summary_recovery(snapshot, broker_view=view)
        if state is not None:
            return self._cancel_live_run(state, actor=actor, reason=reason)

        # 拿锁后重读，避免取消已完成的任务。
        path = self._state_path(run_id)
        with codex_run.run_state_lock(path):
            self._invalidate_summary(run_id)
            persisted = self._load_persisted_state(run_id)
            if persisted is None:
                raise ValueError(f"Unknown run_id: {run_id}")
            already_cancelled = self._apply_cancellation(persisted, run_id)
            if already_cancelled or persisted.get("status") != "running":
                persisted.pop("seq", None)
                return persisted

            pid, create_time = persisted.get("pid"), persisted.get("process_create_time")
            code = cancel_reason_code(actor)
            message = cancel_message(code, reason)
            unverified_message = f"{message} 无法核实原进程所有权，已标记取消且未向 PID 发送终止信号"
            verified = persisted.get("process_verified") is not False and codex_run.has_process_identity(pid, create_time)
            if not verified:
                message = unverified_message
            now_ts = time.time()
            flag = self._write_cancel_flag(run_id, message, now_ts, actor=actor, reason_code=code, cancel_reason=reason)
            codex_run.apply_run_cancellation(persisted, flag)
            max_event_seq = max(
                (int(ev.get("seq", 0)) for ev in self._read_persisted_events(run_id)),
                default=0,
            )
            next_seq = max(int(persisted.get("seq") or 0), max_event_seq) + 1
            persisted["seq"] = next_seq
            codex_catalog.atomic_write_text(path, json.dumps(persisted, ensure_ascii=False, indent=2) + "\n")
            self._invalidate_summary(run_id)

            err_ev = {
                "kind": "error", "message": message, "seq": next_seq,
                "ts": round(max(0.0, now_ts - float(persisted.get("started_at") or now_ts)), 2),
            }
            try:
                with self._events_path(run_id).open("a", encoding="utf-8", newline="\n") as fh:
                    fh.write(json.dumps(err_ev, ensure_ascii=False) + "\n")
                self._append_ledger(persisted)
            except (OSError, UnicodeError):
                pass

        if verified:
            deadline = time.monotonic() + 1.5
            while codex_run.has_process_identity(pid, create_time):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    if not codex_run.terminate_verified_process(pid, create_time) and codex_run.has_process_identity(pid, create_time):
                        with codex_run.run_state_lock(path):
                            self._invalidate_summary(run_id)
                            persisted = self._load_persisted_state(run_id) or persisted
                            flag = self._write_cancel_flag(run_id, unverified_message, now_ts, actor=actor,
                                                           reason_code=code, cancel_reason=reason)
                            codex_run.apply_run_cancellation(persisted, flag)
                            codex_catalog.atomic_write_text(path, json.dumps(persisted, ensure_ascii=False, indent=2) + "\n")
                            self._invalidate_summary(run_id)
                    break
                time.sleep(min(0.05, remaining))
        persisted.pop("seq", None)
        return persisted

    def _cancel_live_run(
        self, state: RunState, *, actor: str = "user", reason: str | None = None,
    ) -> dict[str, Any]:
        with state.lock:
            active = state.status == "running"
        if not active:
            return self._live_summary(state)
        path = self._state_path(state.run_id)
        proc = None
        worker = None
        committed = False
        try:
            # 先拿文件锁再短时复核内存。已存在的 flag 是第一次取消的权威归因。
            with codex_run.run_state_lock(path):
                flag = codex_run.read_run_cancellation(path)
                if flag is None:
                    disk = self._load_persisted_state(state.run_id)
                    if disk and disk.get("status") in codex_recovery.TERMINAL_RUN_STATUSES:
                        disk.pop("seq", None)
                        disk.pop("_pre_normalized_prompt", None)
                        return disk
                with state.lock:
                    active = state.status == "running"
                if active:
                    if flag is None:
                        code = cancel_reason_code(actor)
                        message = reason if actor == "system" and reason else cancel_message(code, reason)
                        flag = self._write_cancel_flag(state.run_id, message, time.time(),
                                                       actor=actor, reason_code=code, cancel_reason=reason)
                    cancelled = {"started_at": state.started_at}
                    codex_run.apply_run_cancellation(cancelled, flag)
                    with state.lock:
                        proc, worker = state.process, state.worker
                        state.status = "cancelled"
                        state.pid = state.in_flight_command = None
                        state.error = cancelled["error"]
                        state.finished_at = cancelled["finished_at"]
                        state.duration_sec = cancelled["duration_sec"]
                        state.reason_code = cancelled.get("reason_code")
                        state.cancel_actor = cancelled.get("cancel_actor")
                        state.cancel_reason = cancelled.get("cancel_reason")
                        committed = True
            if not committed:
                return self._live_summary(state)
            self._append_event(state, {"kind": "error", "message": state.error})
            self._persist_state(state, force=True, preserve_cancelled=False)
            return state.to_summary_dict()
        finally:
            # 其他管理器即使已写 flag，也只有本地所有者能回收 Popen；全程不持锁。
            if committed:
                if not state.done_event.is_set():
                    self._notify_done(state)
                if proc is not None and proc.poll() is None:
                    codex_run.terminate_process_tree(proc)
                if proc is not None and worker is not None and worker is not threading.current_thread():
                    worker.join(timeout=4.0)

    def shutdown(self) -> None:
        """Stop new launches and terminate and reap active workers within a shared deadline."""
        with self._lock:
            self._shutting_down = True
            self._any_done_cond.notify_all()
            for wake in self._broker_waiters:
                wake.set()
            states = [s for s in self._runs.values() if s.backend != "broker"]
            mirrors = [s.worker for s in self._runs.values() if s.backend == "broker" and s.worker and s.worker.is_alive()]
        self._broker_stop.set()

        def stop(state: RunState) -> None:
            try:
                self._cancel_live_run(state, actor="system", reason="The host process is shutting down.")
            except (OSError, ValueError):
                pass

        deadline = time.monotonic() + 8.0
        workers = [s.worker for s in states if s.worker is not None and s.worker.is_alive()]
        stoppers = [threading.Thread(target=stop, args=(s,), daemon=True) for s in states if s.status == "running"]
        for thread in stoppers:
            thread.start()
        prune_threads: list[threading.Thread] = []
        dir_key = _prune_dir_key(self.data_dir)
        with _PRUNE_STATE_LOCK:
            shared_prune = _ACTIVE_PRUNE_BY_DIR.get(dir_key)
        for cand in (getattr(self, "_prune_thread", None), shared_prune):
            if cand is not None and cand.is_alive() and cand not in prune_threads:
                prune_threads.append(cand)
        for thread in [*stoppers, *workers, *mirrors, *prune_threads]:
            thread.join(timeout=max(0.0, deadline - time.monotonic()))

    def close_runs(
        self,
        run_ids: list[str],
        *,
        closed_by: str,
        close_all_finished: bool = False,
        parent_session_id: str | None = None,
        candidate_runs: Iterable[Mapping[str, Any]] | None = None,
    ) -> dict[str, Any]:
        scope_sid = codex_catalog._clean_optional_str(parent_session_id)
        with self._locked_groups() as groups:
            requested = [self._validate_run_id(run_id) for run_id in run_ids]
            if close_all_finished:
                if candidate_runs is None:
                    candidate_runs = self.list_runs(
                        status="all", limit=1000, include_closed=False, parent_session_id=scope_sid, _prune=False, _groups=groups,
                    )
                requested = [
                    run["run_id"] for run in candidate_runs
                    if isinstance(run, Mapping)
                    and (not scope_sid or self._run_parent_session_id(run) == scope_sid)
                    and not run.get("closed")
                ]
            if not requested and not close_all_finished:
                raise ValueError("Provide 'run_id', 'run_ids', or 'close_all_finished=true'.")
            targets, running, closing = [], [], {}
            visited = set()
            for run_id in dict.fromkeys(requested):
                group_id, group = self._group_for_run(groups, run_id)
                if not group:
                    summary = self._get_summary(run_id, groups=groups)
                    if scope_sid and self._run_parent_session_id(summary) != scope_sid:
                        continue
                    (running if self._run_is_active(summary) else targets).append(run_id)
                    continue
                if scope_sid and self._run_parent_session_id(group) != scope_sid:
                    continue
                if group_id in visited:
                    continue
                visited.add(group_id)
                existing = [item for rid in group["turns"] if (item := self._summary_if_present(rid, groups=groups))]
                active = [item["run_id"] for item in existing if self._run_is_active(item)]
                if active:
                    running.extend(active)
                    continue
                closing[group_id] = group
                targets.extend(item["run_id"] for item in existing)
            if not targets and not closing and running and not close_all_finished:
                raise ValueError("Cannot close running task(s); call stop_codex_task first.")
            now = time.time()
            result = self._close_run_states(list(dict.fromkeys(targets)), closed_by, now, groups=groups) if targets else {
                "closed_ids": [], "skipped_running_ids": [], "closed_by": closed_by, "closed_at": now if closing else None,
            }
            result["skipped_running_ids"] = list(dict.fromkeys(running + result["skipped_running_ids"]))
            skipped = set(result["skipped_running_ids"])
            closed = []
            for gid, group in closing.items():
                if not skipped.intersection(group["turns"]):
                    group.update(closed=True, closed_at=now, closed_by=closed_by)
                    closed.append(gid)
            if closed:
                self._write_groups(groups)
            result["closed_group_ids"] = closed
        if close_all_finished:
            self._maybe_prune_expired()
        return result

    @staticmethod
    def _run_is_active(data):
        status = data.get("status")
        return status in ("starting", "running", "interrupting") or (data.get("backend") == "broker" and status not in codex_recovery.TERMINAL_RUN_STATUSES)

    def _close_run_states(self, targets: list[str], closed_by: str, now: float, *, groups=None) -> dict[str, Any]:
        retention_hours = self._retention_hours()
        skipped_running_ids: list[str] = []
        closed_ids: list[str] = []
        for rid in targets:
            with self._lock:
                state = self._runs.get(rid)
            if state is not None:
                if self._run_is_active(self._broker_merge(state.to_summary_dict(), groups=groups)):
                    skipped_running_ids.append(rid)
                    continue
                with state.lock:
                    state.closed = True
                    state.closed_at = now
                    state.closed_by = closed_by
                    state.retention_hours = retention_hours
                self._persist_state(state, force=True, preserve_cancelled=False)
                summary = state.to_summary_dict()
            else:
                persisted = self._load_persisted_state(rid)
                if persisted is None:
                    continue
                persisted = self._normalize_persisted_state(persisted, rid)
                if self._run_is_active(self._broker_merge(persisted, groups=groups)):
                    skipped_running_ids.append(rid)
                    continue
                persisted["closed"] = True
                persisted["closed_at"] = now
                persisted["closed_by"] = closed_by
                persisted.update(_expiry_fields(persisted["status"], persisted["pinned"], now, retention_hours, now))
                codex_run.write_run_snapshot(self._state_path(rid), persisted, preserve_cancelled=False)
                with self._cache_lock:
                    self._summary_cache.pop(rid, None)
                summary = persisted

            self._append_ledger(summary)
            closed_ids.append(rid)

        return {
            "closed_ids": closed_ids,
            "skipped_running_ids": skipped_running_ids,
            "closed_by": closed_by,
            "closed_at": now if closed_ids else None,
        }

    def reopen_run(self, run_id: str) -> dict[str, Any]:
        rid = self._validate_run_id(run_id)
        with self._locked_groups() as groups:
            _, group = self._group_for_run(groups, rid)
            summary = self._reopen_run_unlocked(rid)
            if group and group.get("closed"):
                for other in group["turns"]:
                    if other != rid and self._summary_if_present(other, groups=groups):
                        self._reopen_run_unlocked(other)
                group.update(closed=False, closed_at=None, closed_by=None)
                self._write_groups(groups)
            return summary

    def _reopen_run_unlocked(self, run_id: str) -> dict[str, Any]:
        self._require_writable_storage()
        rid = self._validate_run_id(run_id)

        with self._lock:
            state = self._runs.get(rid)
        if state is not None:
            retention_hours = self._retention_hours()
            with state.lock:
                state.closed = False
                state.closed_at = None
                state.closed_by = None
                state.retention_hours = retention_hours
            self._persist_state(state, force=True, preserve_cancelled=False)
            summary = state.to_summary_dict()
            self._append_ledger(summary)
            return summary

        persisted = self._load_persisted_state(rid)
        if persisted is None:
            ledger_ids = {
                rec.get("run_id") for rec in codex_telemetry.read_ledger_records(self.data_dir)
            }
            if rid in ledger_ids:
                raise ValueError(f"Run {rid!r} has expired and cannot be reopened.")
            raise ValueError(f"Unknown run_id: {rid}")

        persisted = self._normalize_persisted_state(persisted, rid)
        persisted["closed"] = False
        persisted["closed_at"] = None
        persisted["closed_by"] = None
        persisted["expired"] = False
        persisted.update(_expiry_fields(persisted["status"], persisted["pinned"], codex_telemetry.retention_reference(persisted),
                                        self._retention_hours(), time.time()))
        codex_run.write_run_snapshot(self._state_path(rid), persisted, preserve_cancelled=False)
        with self._cache_lock:
            self._summary_cache.pop(rid, None)
        self._append_ledger(persisted)
        persisted.pop("events", None)
        persisted.pop("seq", None)
        return persisted

    @staticmethod
    def _transition_error(run_id, group_id, reason, error, *, summary=None, authorized=False):
        data = {"ok": False, "reason_code": reason, "error": error, "thread_group_id": group_id, "run_id": run_id}
        if not authorized or not summary:
            return _apply_recovery(data, authorized=False)
        keys = codex_recovery.compute_recovery_state({}, None, None, authorized=False,
                                                     worktree_intact=False, policy_matches=False)
        data.update({key: summary.get(key) for key in (*keys, "resumable")})
        return data

    @staticmethod
    def _reply_authorized(group, reply_token=None) -> bool:
        if not group or group.get("origin") != "agent":
            return False
        scope = codex_catalog._clean_optional_str(os.environ.get("ANTIGRAVITY_CONVERSATION_ID"))
        owner = codex_catalog._clean_optional_str(group.get("trusted_owner_session_id"))
        if scope or owner:
            return bool(codex_scope._valid_conversation_id(scope) and scope == owner)
        expected = codex_catalog._clean_optional_str(group.get("reply_token_hash"))
        presented = codex_catalog._clean_optional_str(reply_token)
        if not expected or not expected.isascii() or not presented:
            return False
        try:
            digest = hashlib.sha256(presented.encode("utf-8")).hexdigest()
        except UnicodeEncodeError:
            return False
        return hmac.compare_digest(digest, expected)

    def _status_access(self, summary, groups, reply_token=None, reply_tokens=None) -> str:
        """按 run_id 选凭据，只有可信宿主或该线程的令牌能授权读取正文。"""
        rid = summary.get("run_id")
        group = groups.get(summary.get("thread_group_id"))
        if summary.get("origin") not in (None, "agent") or (group and group.get("origin") != "agent"):
            return "foreign"
        if group and "turns" in group and (not isinstance(group["turns"], list) or rid not in group["turns"]):
            return "foreign"
        if reply_tokens is not None:
            if not isinstance(reply_tokens, dict):
                raise ValueError("reply_tokens must map run identifiers to thread secrets.")
            # 显式传错或传空只降级这一项；缺项才沿用单令牌契约。
            reply_token = reply_tokens.get(rid, reply_token)
        if self._reply_authorized(group, reply_token):
            return "authorized"
        scope = codex_catalog._clean_optional_str(os.environ.get("ANTIGRAVITY_CONVERSATION_ID"))
        owner = codex_catalog._clean_optional_str((group or {}).get("trusted_owner_session_id"))
        if scope or owner or not summary.get("owner_instance_id") or summary["owner_instance_id"] != self.owner_instance_id:
            return "foreign"
        return "local"

    @staticmethod
    def _unauthorized_model_projection(summary: dict[str, Any], *, local=False, extra_secrets=()) -> dict[str, Any]:
        # 只从白名单构建响应，新增的摘要字段不能自动进入未授权的状态和简报。
        status = summary.get("status")
        minimal = {
            "run_id": summary.get("run_id"),
            "status": status if status in (*codex_recovery.TERMINAL_RUN_STATUSES, "starting", "running", "interrupting") else "unknown",
            "ok": summary.get("ok") if isinstance(summary.get("ok"), bool) else None,
            "authorized": False, "reason_code": "session_scope_mismatch",
        }
        for key in ("elapsed_sec", "duration_sec"):
            value = summary.get(key)
            minimal[key] = value if type(value) in (int, float) and value >= 0 else None
        if local:
            reason = summary.get("reason_code")
            minimal["reason_code"] = reason if isinstance(reason, str) and re.fullmatch(r"[a-z0-9_]{1,64}", reason) else None
            for key in ("title", "model", "effort", "mode"):
                value = _redact_credentials_text(summary.get(key), extra_secrets=extra_secrets)
                minimal[key] = " ".join(_control_text(value, 140).split()) or None
            for key in ("tokens_used", "completed_commands", "command_count", "event_count"):
                value = summary.get(key)
                if type(value) is int and value >= 0:
                    minimal[key] = value
            usage = summary.get("usage")
            if isinstance(usage, dict):
                minimal["usage"] = {
                    key: usage[key] for key in (*_USAGE_KEYS, "total_tokens")
                    if type(usage.get(key)) is int and usage[key] >= 0
                }
            minimal["has_pending_question"] = bool(summary.get("pending_question")) or summary.get("has_pending_question") is True
            if summary.get("in_flight_command") or minimal.get("completed_commands"):
                minimal["command_type"] = "command_execution"
            latest = summary.get("latest_event")
            event_kinds = (*_BROKER_ACTIVITY_KINDS, "session", "turn_done", "error", "log")
            if status in codex_recovery.TERMINAL_RUN_STATUSES and isinstance(latest, dict) and latest.get("kind") in event_kinds:
                minimal["latest_event"] = {"kind": latest["kind"]}
        return _apply_recovery(minimal, authorized=False)

    def redact_model_recovery(self, summaries, *, reply_token=None, reply_tokens=None, strict_projection=False, groups=None):
        groups = self._read_groups() if groups is None else groups
        extra_secrets = None
        result = []
        for summary in summaries:
            access = self._status_access(summary, groups, reply_token, reply_tokens)
            if summary.get("authorized") is False:
                # 二次投影不能靠同名 run_id 或原始组把已裁剪的记录补回完整状态。
                access = "foreign"
            if access == "authorized":
                summary = dict(summary, authorized=True)
                if summary.get("status") != "running":
                    summary = codex_live_progress.without_pulse(summary, keep_diagnostics=True)
                # 原始 prompt 可能含完整附件；线程凭据不能随状态回传。
                for key in ("prompt", "reply_token", "reply_tokens", "reply_token_hash"):
                    summary.pop(key, None)
            else:
                local = access == "local" and not strict_projection
                if local and extra_secrets is None:
                    home = codex_run.get_codex_home(getattr(self, "codex_home", None))
                    extra_secrets = _collect_runtime_secret_values(home)
                summary = self._unauthorized_model_projection(summary, local=local, extra_secrets=extra_secrets or ())
            result.append(summary)
        return result

    _RECOVERY_CACHE_TTL_SEC = 20.0

    @staticmethod
    def _stat_sig(path: Path) -> tuple[int, int] | None:
        try:
            info = path.stat()
            return (info.st_mtime_ns, info.st_size)
        except OSError:
            return None

    @staticmethod
    def _worktree_head_sig(cwd: Path) -> tuple[Any, ...] | None:
        dot_git = cwd / ".git"
        try:
            st = dot_git.lstat()
        except OSError:
            return None
        if stat.S_ISDIR(st.st_mode):
            head = dot_git / "HEAD"
            try:
                hst = head.lstat()
                return ("dir", hst.st_mtime_ns, hst.st_size)
            except OSError:
                return ("dir", None, None)
        if stat.S_ISREG(st.st_mode):
            try:
                raw = dot_git.read_text(encoding="utf-8", errors="ignore").strip()
                if raw.startswith("gitdir:"):
                    raw_dir = raw.partition(":")[2].strip()
                    gitdir = Path(raw_dir)
                    if not gitdir.is_absolute():
                        gitdir = (cwd / gitdir).resolve()
                    hst = (gitdir / "HEAD").lstat()
                    return ("file", st.st_mtime_ns, st.st_size, str(gitdir), hst.st_mtime_ns, hst.st_size)
            except OSError:
                pass
            return ("file", st.st_mtime_ns, st.st_size)
        return None

    @staticmethod
    def _optional_session_uuid(value: Any) -> str | None:
        if not isinstance(value, str) or not value.strip():
            return None
        try:
            return codex_run.normalize_session_uuid(value)
        except ValueError:
            return None

    def _with_recovery(self, summary, *, groups=None, retention_hours=None, use_cache: bool = True):
        retention_hours = self._retention_hours() if retention_hours is None else retention_hours
        if groups is None:
            groups = self._read_groups()
        group = groups.get(summary.get("thread_group_id"))
        if not group:
            _, group = self._group_for_run(groups, summary["run_id"])
        if group:
            for key in ("closed", "closed_at", "closed_by", "pinned", "pinned_at"):
                if key in group:
                    summary[key] = group[key]
        if (not group or group.get("closed") or summary.get("closed")
                or group.get("head_run_id") != summary["run_id"] or not summary.get("persist")
                or summary.get("status") not in codex_recovery.TERMINAL_RUN_STATUSES):
            return _apply_recovery(summary, group, None, retention_hours=retention_hours)
        spec = self._read_launch_spec(summary["run_id"])
        group_sid = self._optional_session_uuid(group.get("session_id")) if group else None
        summary_sid = self._optional_session_uuid(summary.get("session_id"))
        persist_effective = bool(summary.get("persist_effective") or summary.get("persist")
                                 or (spec or {}).get("persist_effective") or (spec or {}).get("persist")
                                 or (group or {}).get("persist_effective") or (group or {}).get("persist"))
        if persist_effective and group_sid and not summary_sid:
            summary["session_id"] = group_sid
            summary["session_id_seen"] = True
        _apply_recovery(summary, group, spec, worktree_intact=True, policy_matches=True,
                        retention_hours=retention_hours)
        if summary["can_resume_next_turn"]:
            intact = self._worktree_intact(spec, use_cache=use_cache)
            matches = intact and self._current_policy_matches(spec, group, use_cache=use_cache)
            _apply_recovery(summary, group, spec, worktree_intact=intact, policy_matches=matches,
                            retention_hours=retention_hours)
        return summary

    def _current_policy_matches(self, spec, group, *, use_cache: bool = True):
        if any(group.get(key) != spec.get(key) for key in ("home_id", "codex_home_mode", "codex_home_path")):
            return False
        cache_key = None
        now_mono = time.monotonic()
        try:
            params = self._frozen_params(spec)
            source = codex_run.get_codex_home(self.codex_home).resolve()
            if use_cache:
                home_id = spec.get("home_id") or "default"
                private_home = codex_catalog.get_private_codex_home_by_id(self.data_dir, home_id)
                oauth_home = codex_catalog.get_private_codex_home_by_id(self.data_dir, codex_oauth.OAUTH_PRIVATE_HOME_ID)
                env_items = [
                    (k, v) for k, v in sorted(os.environ.items())
                    if _SENSITIVE_ENV_KEY_RE.search(k) or k in ("CODEX_HOME", "AGY_CODEX_DATA_DIR", "CODEX_BIN", "PATH")
                ]
                env_digest = hashlib.sha256(
                    json.dumps(env_items, ensure_ascii=False, separators=(",", ":")).encode("utf-8", errors="ignore")
                ).hexdigest()
                cache_key = (
                    spec.get("policy_fingerprint"), str(source),
                    spec.get("cwd"), spec.get("mode"), spec.get("config_mode"),
                    params.get("model"), params.get("provider"), params.get("effort"), params.get("preset"),
                    spec.get("home_id"), spec.get("codex_home_mode"), spec.get("codex_home_path"),
                    spec.get("persist_requested", spec.get("persist")), spec.get("origin"),
                    bool(spec.get("search")), tuple(spec.get("add_dir") or ()),
                    self._stat_sig(source / "config.toml"),
                    self._stat_sig(source / "worker.config.toml"),
                    self._stat_sig(source / "auth.json"),
                    self._stat_sig(self.data_dir / "workbench-config.json"),
                    self._stat_sig(private_home / codex_catalog.PRIVATE_HOME_RECEIPT),
                    self._stat_sig(oauth_home / "auth.json"),
                    codex_run.find_codex_bin(),
                    id(codex_catalog.resolve_effective_run_config),
                    env_digest,
                )
                with self._cache_lock:
                    cache = getattr(self, "_policy_match_cache", None)
                    if cache is not None and (cached := cache.get(cache_key)) is not None:
                        if now_mono - cached[0] < self._RECOVERY_CACHE_TTL_SEC:
                            return cached[1]
            config = codex_catalog.resolve_effective_run_config(
                source, self.data_dir, cli_model=params.get("model"), cli_provider=params.get("provider"),
                cli_effort=params.get("effort"), preset=params.get("preset"), cli_mode=params["mode"],
                cli_config_mode=params["config_mode"],
            )
            persistence = self._persistence({"persist": spec.get("persist_requested", spec["persist"])}, config,
                                            source, spec["origin"], home_id=spec.get("home_id") or "default")
            home = persistence["runtime_home"].resolve()
            home_mode = persistence["codex_home_mode"]
            if not persistence["persist_effective"] or str(home) != spec.get("codex_home_path"):
                matched = False
            else:
                if home_mode == "private":
                    codex_catalog._read_private_home_receipt(home, spec.get("home_id") or "default")
                cwd = Path(spec["cwd"])
                _, meta = codex_run.build_codex_command(
                    codex_run.find_codex_bin(), cwd, cwd / "unused-output", codex_home=source, data_dir=self.data_dir,
                    cli_model=params.get("model"), cli_provider=params.get("provider"), cli_effort=params.get("effort"),
                    preset=params.get("preset"), cli_mode=spec["mode"], cli_config_mode=spec["config_mode"],
                    persist=True, raw=spec["raw"], search=spec["search"], add_dir=spec["add_dir"], check_git=False,
                    resolved_config=config,
                )
                matched = self._policy_fingerprint(config, meta, cwd=cwd, search=spec["search"], add_dir=spec["add_dir"],
                                                   home_mode=home_mode, home=home) == spec.get("policy_fingerprint")
            if cache_key is not None:
                with self._cache_lock:
                    cache = getattr(self, "_policy_match_cache", None)
                    if cache is None:
                        cache = self._policy_match_cache = {}
                    cache[cache_key] = (now_mono, matched)
                    if len(cache) > 256:
                        cache.pop(next(iter(cache)))
            return matched
        except (KeyError, OSError, ValueError, RuntimeError, TypeError):
            return False

    @staticmethod
    def _request_id(value):
        if not isinstance(value, str) or not value.strip() or len(value) > 128 or not value.isprintable():
            raise ValueError("'request_id' must be a non-empty printable string up to 128 characters.")
        return value

    def _summary_if_present(self, run_id, *, groups: dict[str, Any] | None = None, use_cache: bool = True):
        try:
            return self._get_summary(run_id, groups=groups, use_cache=use_cache)
        except ValueError:
            return None

    def _check_replay(self, run_id, group_id, group, request_id, payload_hash, *, groups=None):
        previous = group["request_ids"].get(request_id)
        if not previous:
            return None
        if previous["payload_hash"] != payload_hash:
            return self._transition_error(run_id, group_id, "idempotency_conflict",
                                          "This request_id was already used with a different payload.")
        recorded = previous["run_id"]
        summary = self._summary_if_present(recorded, groups=groups)
        expired = summary and (summary.get("expired") or summary.get("status") == "expired")
        if summary and not summary.get("launch_rolled_back") and not expired:
            return {**summary, "ok": True, "reason_code": None, "thread_group_id": group_id, "replayed": True}
        created_at = previous.get("created_at")
        retention = (codex_catalog.load_workbench_config(self.data_dir).get("mapping") or {}).get("retention_hours", 24)
        if (not summary and type(created_at) in (int, float) and time.time() - created_at >= retention * 3600
                or expired and not summary.get("launch_rolled_back")):
            return self._transition_error(recorded, group_id, "expired", "The recorded run has expired.")
        return self._transition_error(recorded, group_id, "launch_failed", "The recorded launch was not completed.")

    def _transition_data(self, groups, group_id, group, source_id, request_id, payload_hash):
        return {"groups": groups, "group_id": group_id, "parent_run_id": source_id,
                "run_id": f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}",
                "turn_index": len(group["turns"]) + 1, "request_id": request_id, "payload_hash": payload_hash}

    @staticmethod
    def _frozen_params(spec):
        params = {**spec["contract"], **{key: spec[key] for key in (
            "cwd", "mode", "config_mode", "search", "add_dir", "raw", "origin", "role", "title",
        )}, "timeout": spec["timeout_sec"]}
        params.pop("worktree", None)
        return params

    def _worktree_intact(self, spec, *, use_cache: bool = True):
        try:
            cwd = Path(spec["cwd"])
            if not cwd.is_dir() or _data_path_is_link(cwd) or cwd.resolve() != cwd:
                return False
            wt = spec.get("worktree")
            if not wt:
                return True
            cache_key = None
            now_mono = time.monotonic()
            if use_cache:
                cache_key = (
                    str(cwd), str(wt.get("path") or ""), str(wt.get("branch") or ""),
                    str(wt.get("base_repo") or ""), str(wt.get("git_common_dir") or ""),
                    self._worktree_head_sig(cwd),
                )
                with self._cache_lock:
                    cache = getattr(self, "_worktree_intact_cache", None)
                    if cache is not None and (cached := cache.get(cache_key)) is not None:
                        if now_mono - cached[0] < self._RECOVERY_CACHE_TTL_SEC:
                            return cached[1]
            result = codex_run.run_git(cwd, ["symbolic-ref", "--quiet", "HEAD"], timeout=5)
            common = codex_run.run_git(cwd, ["rev-parse", "--path-format=absolute", "--git-common-dir"], timeout=5)
            base = codex_run.run_git(Path(wt["base_repo"]), ["rev-parse", "--path-format=absolute", "--git-common-dir"], timeout=5)
            intact = (Path(wt["path"]) == cwd and result.returncode == common.returncode == base.returncode == 0
                      and result.stdout.strip() == f"refs/heads/{wt['branch']}"
                      and Path(common.stdout.strip()).resolve() == Path(base.stdout.strip()).resolve()
                      and (not wt.get("git_common_dir") or Path(common.stdout.strip()).resolve() == Path(wt["git_common_dir"])))
            if cache_key is not None:
                with self._cache_lock:
                    cache = getattr(self, "_worktree_intact_cache", None)
                    if cache is None:
                        cache = self._worktree_intact_cache = {}
                    cache[cache_key] = (now_mono, intact)
                    if len(cache) > 256:
                        cache.pop(next(iter(cache)))
            return intact
        except (KeyError, OSError, RuntimeError, TypeError, ValueError, subprocess.SubprocessError):
            return False

    def _reply_locked(self, registration, groups, run_id, prompt, request_id, images, *, context_files=None,
                      reply_token=None, model_visible=True):
        group_id, group = self._group_for_run(groups, run_id)
        summary = None
        authorized = not model_visible or self._reply_authorized(group, reply_token)

        def fail(reason, error):
            return self._transition_error(run_id, group_id if authorized else None, reason, error,
                                          summary=summary, authorized=authorized)

        if model_visible and group and group.get("origin") != "agent":
            return fail("user_thread_forbidden", "A model cannot reply to a user thread.")
        if not authorized:
            return fail("session_scope_mismatch", "Cannot verify conversation ownership. Supply the thread's reply_token "
                        "when host conversation isolation is unavailable.")
        enabled = codex_catalog.load_workbench_config(self.data_dir).get("enabled", True)
        if not enabled and (model_visible or not group or group.get("origin") != "user"):
            return fail("disabled", "Codex subagent dispatch is paused (enabled=false).")
        if not group:
            return fail("not_resumable", "The run has no plugin-owned thread group.")
        payload_hash = self._hash_payload(["reply", run_id, prompt, images or [], context_files or []]
                                          if context_files else ["reply", run_id, prompt, images or []])
        if replay := self._check_replay(run_id, group_id, group, request_id, payload_hash, groups=groups):
            return replay
        summary = self._summary_if_present(run_id, groups=groups, use_cache=False)
        if group.get("closed"):
            return fail("closed", "Reopen this thread group before replying.")
        if group["head_run_id"] != run_id:
            return fail("stale_head", "Reply to the current head run instead.")
        if summary and (summary.get("status") not in codex_recovery.TERMINAL_RUN_STATUSES
                        or self._has_running_worker(run_id)):
            return fail("running", "Wait for the current turn to finish before replying.")
        spec = self._read_launch_spec(run_id)
        if not spec or not summary or summary.get("expired") or summary.get("status") == "expired" or (
            summary.get("expires_at") is not None and time.time() > summary["expires_at"]
        ):
            return fail("expired", "The frozen launch contract has expired.")
        summary_sid = self._optional_session_uuid(summary.get("session_id"))
        group_sid = self._optional_session_uuid(group.get("session_id"))
        effective_sid = summary_sid or (group_sid if summary.get("persist_effective") else None)
        if not summary.get("persist_effective") or not effective_sid or (group_sid and group_sid != effective_sid):
            return fail("not_resumable", "The run has no resumable Codex session.")
        if not summary.get("can_resume_next_turn"):
            if not self._worktree_intact(spec, use_cache=False):
                return fail("worktree_missing", "The original working directory or worktree branch no longer matches.")
            return fail("policy_changed", "The current launch policy differs from the frozen policy.")
        params = self._frozen_params(spec)
        params.pop("review_target", None)
        params.update(prompt=prompt, images=images, persist=spec.get("persist_requested", True),
                      context_files=context_files or [], acceptance_criteria=[], non_goals=[])
        transition = self._transition_data(groups, group_id, group, run_id, request_id, payload_hash)
        turn_raw = True if not model_visible else bool(spec.get("raw", False))
        lenient_handoff = bool(not model_visible and not spec.get("raw", False))
        transition.update(release_groups=registration.close, frozen=spec, session_id=effective_sid,
                          backend=spec.get("backend", "exec"), turn_origin="agent" if model_visible else "user",
                          turn_raw=turn_raw, lenient_handoff=lenient_handoff)
        try:
            state = self.start_run(params, bypass_enabled_check=not model_visible and spec["origin"] == "user",
                                   transition=transition)
        except (ValueError, RuntimeError, OSError) as exc:
            error = str(exc)
            if getattr(exc, "reason_code", None) in ("capacity_exhausted", "model_capacity_exhausted"):
                result = fail(exc.reason_code, error)
                if isinstance(exc, CapacityExhaustedError):
                    result.update(exc.payload())
                return result
            reason = ("unsupported_image_flag" if error.startswith("unsupported_image_flag:") else
                      "invalid_images" if error.startswith(("Image", "images")) else
                      "invalid_context_files" if error.startswith("Context file") else
                      "disabled" if "enabled=false" in error else
                      "policy_changed" if isinstance(exc, ValueError) else "launch_failed")
            return fail(reason, error)
        return {**self._live_summary(state), "ok": True, "reason_code": None}

    def reply_run(self, run_id, prompt, request_id, images=None, *, context_files=None, reply_token=None, model_visible=True):
        run_id = self._validate_run_id(run_id)
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("'prompt' is required.")
        request_id = self._request_id(request_id)
        with ExitStack() as registration:
            groups = registration.enter_context(self._locked_groups())
            res = self._reply_locked(registration, groups, run_id, prompt.strip(), request_id, images, context_files=context_files,
                                     reply_token=reply_token, model_visible=model_visible)
        self._maybe_prune_expired()
        return res

    def reply_session(self, session_id, prompt, images=None, *, reply_token=None):
        session_id = codex_run.normalize_session_uuid(session_id)
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("'prompt' is required.")
        with ExitStack() as registration:
            groups = registration.enter_context(self._locked_groups())
            for group in groups.values():
                if group.get("session_id") == session_id:
                    res = self._reply_locked(registration, groups, group["head_run_id"], prompt.strip(), uuid.uuid4().hex,
                                             images, reply_token=reply_token)
                    break
            else:
                res = self._transition_error(None, None, "session_scope_mismatch",
                                             "Cannot verify conversation ownership for model-visible reply.")
        self._maybe_prune_expired()
        return res

    def send_followup(self, run_id, prompt, images=None, request_id=None):
        return self.reply_run(run_id, prompt, uuid.uuid4().hex if request_id is None else request_id, images,
                              model_visible=False)

    def _record_group_session(self, state):
        if not state.thread_group_id:
            return
        try:
            session_id = codex_run.normalize_session_uuid(state.session_id) if state.persist else None
        except ValueError:
            session_id = None
        try:
            with self._locked_groups() as groups:
                group = groups.get(state.thread_group_id)
                if group and group["head_run_id"] == state.run_id:
                    group.update(status=state.status, finished_at=state.finished_at)
                    if session_id is not None:
                        group["session_id"] = session_id
                    self._write_groups(groups)
        except (OSError, ValueError):
            _LOG.warning("Could not record the Codex thread completion: %s", state.run_id, exc_info=True)

    def retry_run(self, run_id, request_id, *, worktree=None, allow_in_place=False):
        run_id = self._validate_run_id(run_id)
        request_id = self._request_id(request_id)
        if type(allow_in_place) is not bool:
            raise ValueError("'allow_in_place' must be a boolean.")
        if worktree is not None and (not isinstance(worktree, str) or not worktree.strip()):
            raise ValueError("'worktree' must be a non-empty name.")
        with ExitStack() as registration:
            groups = registration.enter_context(self._locked_groups())
            res = self._retry_locked(registration, groups, run_id, request_id, worktree=worktree, allow_in_place=allow_in_place)
        self._maybe_prune_expired()
        return res

    def _retry_locked(self, registration, groups, run_id, request_id, *, worktree=None, allow_in_place=False):
            group_id, group = self._group_for_run(groups, run_id)
            fail = lambda reason, error: self._transition_error(run_id, group_id, reason, error)
            if not group:
                return fail("expired", "The frozen launch contract has expired or is unavailable.")
            payload_hash = self._hash_payload(["retry", run_id, worktree, allow_in_place])
            if replay := self._check_replay(run_id, group_id, group, request_id, payload_hash, groups=groups):
                return replay
            head = self._summary_if_present(group["head_run_id"], groups=groups)
            if head and head.get("status") == "running":
                return fail("running", "Wait for the current turn to finish before retrying.")
            spec = self._read_launch_spec(run_id)
            if not spec:
                return fail("expired", "The frozen launch contract has expired.")
            if spec.get("worktree") and not self._worktree_intact(spec, use_cache=False):
                return fail("worktree_missing", "The original worktree branch or repository identity no longer matches.")
            cwd = Path(spec["cwd"])
            if not cwd.is_dir() or cwd.resolve() != cwd or _data_path_is_link(cwd):
                return fail("worktree_missing", "The original working directory no longer exists or has changed.")
            transition = self._transition_data(groups, group_id, group, run_id, request_id, payload_hash)
            transition.update(release_groups=registration.close, retry_of_run_id=run_id, policy=spec)
            params = self._frozen_params(spec)
            params.update({k: v for k, v in spec["effective"].items() if k in ("model", "provider", "effort", "preset")})
            params["persist"] = spec.get("persist_requested", spec["persist"])
            if spec.get("review_target"):
                params.pop("add_dir", None)
                params.pop("preset", None)
            if spec["mode"] == "read-only":
                transition["existing_worktree"] = spec.get("worktree")
            params.pop("cloned_from_run_id", None)
            if spec["mode"] == "write":
                if codex_run.is_git_repo(cwd):
                    params["worktree"] = worktree or f"retry-{transition['run_id'].rsplit('-', 1)[-1]}"
                elif not allow_in_place:
                    return fail("non_git_write_retry_requires_clone", "Non-Git write retry is disabled; please dispatch a new task from the main conversation or enable allow_in_place.")
            try:
                state = self.start_run(params, bypass_enabled_check=spec["origin"] == "user", transition=transition)
            except (ValueError, RuntimeError, OSError) as exc:
                error = str(exc)
                if isinstance(exc, CapacityExhaustedError):
                    return {**fail(exc.reason_code, error), **exc.payload()}
                reason = getattr(exc, "reason_code", None) or (
                    "policy_changed" if error.startswith("policy_changed:") else "launch_failed"
                )
                return fail(reason, error)
            return {**self._live_summary(state), "ok": True, "reason_code": None}

    def get_clone_draft(self, run_id):
        run_id = self._validate_run_id(run_id)
        self._maybe_prune_expired()
        spec = self._read_launch_spec(run_id)
        if not spec:
            return self._transition_error(run_id, None, "expired", "The frozen launch contract has expired.")
        return {"ok": True, "run_id": run_id, "draft": {**spec["contract"], "cloned_from_run_id": run_id}}

    def pin_run(self, run_id: str, pinned: bool = True) -> dict[str, Any]:
        rid = self._validate_run_id(run_id)
        if type(pinned) is not bool:
            raise ValueError("'pinned' must be a boolean.")
        with self._locked_groups() as groups:
            group_id, group = self._group_for_run(groups, rid)
            targets = group["turns"] if group else [rid]
            original = group or self._load_persisted_state(rid) or {}
            pinned_at = (_pin_fields(original)["pinned_at"] or time.time()) if pinned else None
            pins = {"pinned": pinned, "pinned_at": pinned_at}
            retention_hours = self._retention_hours()
            found = False
            for turn_id in targets:
                if codex_telemetry.verified_run_directory(self.runs_dir, turn_id) is None:
                    continue
                path = self._state_path(turn_id)
                with self._locked_run_storage(groups):
                    if not codex_telemetry._regular_path(path, stat.S_ISREG):
                        continue
                    with codex_run.run_state_lock(path):
                        data = codex_catalog._read_json_object(path, reject_symlink=True)
                        if not data:
                            continue
                        data.update(pins)
                        data.update(_expiry_fields(data.get("status"), pinned, codex_telemetry.retention_reference(data),
                                                   retention_hours, time.time()))
                        codex_catalog.atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
                        self._invalidate_summary(turn_id)
                found = True
                with self._lock:
                    state = self._runs.get(turn_id)
                if state is not None:
                    with state.lock:
                        state.pinned, state.pinned_at, state.retention_hours = pinned, pinned_at, retention_hours
            if not found:
                raise ValueError(f"Unknown run_id: {rid}")
            if group:
                group.update(pins)
                self._write_groups(groups)
            found_runs = [item for turn_id in targets if (item := self._summary_if_present(turn_id, groups=groups))]
            group_summary = self.group_summaries(found_runs, groups=groups)[0] if found_runs else None
            return {"ok": True, "run_id": rid, "thread_group_id": group_id, **pins, "group": group_summary}

    def destroy_run(self, run_id: str) -> dict[str, Any]:
        rid = self._validate_run_id(run_id)
        with self._locked_groups() as groups, self._locked_run_storage(groups):
            group_id, group = self._group_for_run(groups, rid)
            targets = list(dict.fromkeys(group["turns"])) if group else [rid]
            with self._lock:
                active_ids = {key for key in targets if self._has_running_worker(key)}
            if active_ids:
                raise ValueError("Cannot destroy a running task; stop it first.")
            summaries = {}
            for turn_id in targets:
                if not os.path.lexists(self.runs_dir / self._validate_run_id(turn_id)):
                    continue
                if codex_telemetry.verified_run_directory(self.runs_dir, turn_id) is None:
                    raise ValueError(f"Invalid run directory: {turn_id!r}")
                data = self._reconcile_dead_persisted_run(turn_id, groups=groups)
                if not data:
                    raise ValueError(f"Cannot verify run state: {turn_id!r}")
                if self._run_is_active(self._broker_merge(data, groups=groups)):
                    raise ValueError("Cannot destroy a running task; stop it first.")
                summaries[turn_id] = data
            if not summaries:
                raise ValueError(f"Unknown run_id: {rid}")

            private_sessions: set[tuple[str, str]] = set()
            for summary in summaries.values():
                self._append_ledger(summary)
                self._collect_private_session(summary, private_sessions)
            if group_id is not None:
                self._delete_broker_group_journal(group_id, strict=True)
            for turn_id in summaries:
                directory = codex_telemetry.verified_run_directory(self.runs_dir, turn_id)
                if directory is None:
                    raise ValueError(f"Invalid run directory: {turn_id!r}")
                codex_retention._safe_rmtree(directory)
                self._evict_runs([turn_id])
            if group:
                self._collect_private_session(group, private_sessions)
            if group_id is not None:
                del groups[group_id]
                self._write_groups(groups)
            deleted = self._delete_private_sessions(private_sessions, groups)
            return {"ok": True, "destroyed_ids": list(summaries), "thread_group_id": group_id,
                    "deleted_private_sessions": deleted}

    def _recover_merged_summary(self, data, *, use_cache: bool = True, **kwargs):
        # 列表和后续聚合必须共用同一次 Broker 快照，不能在恢复能力判定时重新发 IPC。
        restore = {key: data[key] for key in ("can_steer_live", "next_action") if key in data}
        self._with_recovery(data, use_cache=use_cache, **kwargs)
        if data.get("backend") == "broker" and data.get("status") not in codex_recovery.TERMINAL_RUN_STATUSES:
            data.update(restore)
        data["steer_unavailable_reason"] = codex_broker_telemetry.format_steer_unavailable_reason(data)
        return data

    def _apply_recovery_to_runs(self, runs, *, groups=None, retention_hours=None, use_cache: bool = True):
        if not runs:
            return
        if groups is None:
            groups = self._read_groups()
        if retention_hours is None:
            retention_hours = self._retention_hours()
        for run in runs:
            if (run.get("backend") == "broker" and run.get("status") in codex_recovery.TERMINAL_RUN_STATUSES
                    and run.get("finished_at") is not None):
                # 持久化终态无需 IPC，只为可见项回填本地用量。
                self._broker_merge(run, groups=groups)
            self._attach_control_summary(run)
            self._recover_merged_summary(run, groups=groups, retention_hours=retention_hours, use_cache=use_cache)

    def _apply_group_closure(self, runs, retention_hours):
        self._apply_recovery_to_runs(runs, retention_hours=retention_hours)

    def group_summaries(self, runs, *, model_visible=False, reply_token=None, cached_titles=None, groups=None,
                        snapshot_runs=None):
        runs = list(runs)
        if groups is None:
            groups = self._read_groups()
        if model_visible:
            runs = self.redact_model_recovery(runs, groups=groups, reply_token=reply_token, strict_projection=True)
        titles = self._apply_cached_session_titles((r for r in runs if r.get("authorized") is not False), cached_titles)
        # 模型可见的摘要不可用未投影的快照补全。工作台可复用窗口外的同组运行状态。
        by_id = {run["run_id"]: run for run in runs}
        snapshot = {} if model_visible or snapshot_runs is None else {run["run_id"]: run for run in snapshot_runs}
        members = {}
        for run in runs:
            members.setdefault(run.get("thread_group_id") or run["run_id"], []).append(run)
        result = []
        retention_hours = self._retention_hours()
        now = time.time()
        for group_id, subset in members.items():
            projected = model_visible or any(item.get("authorized") is False for item in subset)
            if any(item.get("authorized") is False for item in subset):
                # 缺少组授权时不披露真实 head、组成员、会话标题、用量或置顶信息。
                for item in subset:
                    rid = item["run_id"]
                    result.append({"thread_group_id": rid, "head_run_id": rid, "turn_count": 1,
                                   "status": item.get("status"), "turns": [rid], "runs": [item], "authorized": False})
                continue
            group = groups.get(group_id, {})
            head_id = group.get("head_run_id") or subset[0]["run_id"]
            turns = group.get("turns", [run["run_id"] for run in subset])
            all_turns = {rid: run for rid in turns if (
                run := by_id.get(rid) or (None if projected else snapshot.get(rid) or self._summary_if_present(rid, groups=groups))
            )}
            if head_id not in by_id and head_id in snapshot:
                head_copy = dict(snapshot[head_id])
                self._apply_recovery_to_runs([head_copy], groups=groups, retention_hours=retention_hours)
                all_turns[head_id] = head_copy
            head = all_turns.get(head_id) or subset[0]
            pins = _pin_fields(group if "pinned" in group else head)
            status = "running" if any(run.get("status") == "running" for run in all_turns.values()) else head.get("status")
            ref = max((ref for run in all_turns.values() if (ref := codex_telemetry.retention_reference(run)) is not None),
                      default=None)
            result.append({
                "thread_group_id": group_id, "head_run_id": head_id, "turn_count": len(turns),
                "session_id": head.get("session_id"),
                "parent_session_id": head.get("parent_session_id"), "parent_session_title": head.get("parent_session_title"),
                "origin": head.get("origin"), "title": head.get("title"), "role": head.get("role"),
                "status": status, "resumable": bool(head.get("resumable")),
                "closed": bool(group.get("closed", head.get("closed"))),
                "closed_at": group.get("closed_at", head.get("closed_at")),
                "closed_by": group.get("closed_by", head.get("closed_by")),
                **pins,
                **(_expiry_fields(status, pins["pinned"], ref, retention_hours, now) if not model_visible else
                   {"expires_at": head.get("expires_at"), "ttl_remaining_sec": head.get("ttl_remaining_sec")}),
                **{key: head.get(key) for key in (*_CONTEXT_FIELDS, "session_id_seen", "can_steer_live",
                   "can_resume_next_turn", "next_action", "persist_requested", "persist_effective", "codex_home_mode",
                   "persist_fallback_reason")},
                "total_tokens": sum(int(run.get("tokens_used") or 0) for run in all_turns.values()),
                "total_duration_sec": round(sum(float(run.get("duration_sec") or 0) for run in all_turns.values()), 2),
                "issue_count": sum(run.get("status") in _ISSUE_STATUSES for run in subset),
                "turns": [run["run_id"] for run in sorted(subset, key=lambda item: item.get("turn_index", 1))],
                "runs": subset,
            })
        # A group's persisted head may not be in the supplied run window.
        self._apply_cached_session_titles((g for g in result if g.get("authorized") is not False), titles)
        return result

    def get_progress_snapshot(self, run_ids, conversation_id=None, *, model_visible=False):
        if not isinstance(run_ids, list) or not run_ids:
            raise ValueError("'run_ids' must be a non-empty array.")
        requested = list(dict.fromkeys(self._validate_run_id(run_id) for run_id in run_ids))
        scope = codex_catalog._clean_optional_str(conversation_id)
        host_scope = codex_catalog._clean_optional_str(os.environ.get("ANTIGRAVITY_CONVERSATION_ID"))
        if model_visible:
            scope = codex_scope.root_scope_for_owner(self.data_dir, host_scope)
        groups = self._read_groups()
        items = []
        seen = set()
        active = {"starting", "running", "interrupting"}
        for run_id in requested:
            group_id, group = self._group_for_run(groups, run_id)
            group_id = group_id or run_id
            if group_id in seen:
                continue
            head_id = group["head_run_id"] if group else run_id
            run = self._summary_if_present(head_id, groups=groups)
            if not run or run.get("status") not in _ISSUE_STATUSES | active | {"done"}:
                continue
            parent = codex_scope._valid_conversation_id(self._run_parent_session_id(run))
            local_projection = False
            if model_visible:
                if run.get("origin") != "agent" or not parent or not group or run.get("thread_group_id") != group_id:
                    continue
                access = self._status_access(run, groups)
                if access == "foreign":
                    continue
                if access == "local":
                    # 未经授权不通过旧轮 ID 发现同组的后续轮次。
                    if run_id != head_id:
                        continue
                    local_projection = True
                    run, = self.redact_model_recovery([run], groups=groups)
                elif scope and parent != scope:
                    # 角色归属以宿主身份核验，不能用模型自报的 conversation_id 授权。
                    if group.get("trusted_owner_session_id") != host_scope:
                        continue
            elif scope and self._run_parent_session_id(run) not in (scope, "unscoped"):
                continue
            seen.add(group_id)
            items.append({
                "attention_kind": self._attention_kind(run),
                "run_id": head_id, "head_run_id": head_id, "thread_group_id": head_id if local_projection else group_id,
                "turn_index": int(run.get("turn_index") or 1),
                "turn_count": len(group["turns"]) if group and not local_projection else 1,
                "title": run.get("title") or head_id, "role": run.get("role") or "",
                "status": run["status"], "health": run.get("health") or "healthy", "health_reason": run.get("health_reason"),
                "elapsed_sec": float(run.get("elapsed_sec") or 0), "completed_commands": int(run.get("completed_commands") or 0),
                "latest_step": (_control_text(run.get("in_flight_command"), 240) or None), "model": run.get("model"),
            })
        return {"conversation_id": scope, "requested_run_ids": requested, "items": items,
                "running_count": sum(item["status"] in active for item in items),
                "done_count": sum(item["status"] == "done" for item in items),
                "attention_count": sum(item["status"] in _ISSUE_STATUSES or item["attention_kind"] is not None for item in items),
                "sidecar_ready": codex_catalog.check_sidecar_ready(self.data_dir, pid_alive_fn=codex_run.is_pid_alive)["ready"],
                "updated_at": time.time()}

    def get_history(
        self,
        *,
        query: str = "",
        filter_mode: str = "all",
        limit: int = 80,
    ) -> dict[str, Any]:
        fmode = str(filter_mode or "all").strip()
        if fmode not in _HISTORY_FILTERS:
            raise ValueError(f"Invalid filter_mode; expected one of {', '.join(_HISTORY_FILTERS)}.")

        items = self.list_runs(status="all", limit=None, include_closed=True, _disk_only=True)
        disk_total = len(items)
        pinned_count = sum(r["pinned"] for r in items)
        if fmode == "pinned":
            items = [r for r in items if bool(r.get("pinned"))]
        elif fmode == "temporary":
            items = [r for r in items if not bool(r.get("pinned"))]
        elif fmode == "closed":
            items = [r for r in items if bool(r.get("closed"))]
        elif fmode == "active":
            items = [r for r in items if not bool(r.get("closed")) and not bool(r.get("expired"))]
        elif fmode == "issue":
            items = [r for r in items if r.get("status") in _ISSUE_STATUSES]

        cached_titles = self._cached_scope_titles(self.data_dir)
        scope_meta = self.read_active_scope_meta()
        q = query.strip().lower()
        if q:
            items = [
                r
                for r in items
                if q in str(r.get("title") or "").lower()
                or q in str(r.get("role") or "").lower()
                or q in str(r.get("work_digest") or "").lower()
                or q in str(r.get("prompt_preview") or "").lower()
                or q in str(r.get("model") or "").lower()
                or q in str(r.get("provider") or "").lower()
                or q in str(r.get("run_id") or "").lower()
                or q in str(r.get("parent_session_id") or "").lower()
                or q in str(r.get("parent_session_title") or "").lower()
                or q in str(cached_titles.get(self._run_parent_session_id(r)) or "").lower()
                or q in str(self._run_project_name(r) or "").lower()
                or q in str(r.get("error") or "").lower()
                or q in str(r.get("cwd") or "").lower()
            ]

        items.sort(key=lambda r: float(r.get("started_at") or 0), reverse=True)
        sliced = items[:limit]
        self._apply_cached_session_titles(sliced, cached_titles)

        grouped: dict[str, dict[str, Any]] = {}
        for r in sliced:
            pid = self._run_parent_session_id(r)
            ptitle = str(r.get("parent_session_title") or pid)
            proj = self._run_project_name(r)
            if not proj and pid == scope_meta["conversation_id"]:
                proj = scope_meta["workspace"]
            grp = grouped.get(pid)
            if grp is None:
                grp = {
                    "session_id": pid,
                    "title": ptitle,
                    "project_name": proj,
                    "parent_session_id": pid,
                    "parent_session_title": ptitle,
                    "workspace": proj or "",
                    "updated_at": float(r.get("started_at") or 0),
                    "latest_started_at": float(r.get("started_at") or 0),
                    "run_count": 0,
                    "active_count": 0,
                    "running_count": 0,
                    "closed_count": 0,
                    "pinned_count": 0,
                    "issue_count": 0,
                    "total_tokens": 0,
                    "runs": [],
                }
                grouped[pid] = grp
            grp["runs"].append(r)
            grp["run_count"] += 1
            if r.get("status") == "running":
                grp["running_count"] += 1
            if not r.get("closed"):
                grp["active_count"] += 1
            if r.get("closed"):
                grp["closed_count"] += 1
            if r.get("pinned"):
                grp["pinned_count"] += 1
            if r.get("status") in _ISSUE_STATUSES:
                grp["issue_count"] += 1
            grp["total_tokens"] += int(r.get("tokens_used") or 0)
            ts = float(r.get("started_at") or 0)
            if proj and not grp["project_name"]:
                grp["project_name"] = proj
                grp["workspace"] = proj
            if ts > grp["latest_started_at"]:
                grp["latest_started_at"] = ts
                grp["updated_at"] = ts
                if ptitle:
                    grp["parent_session_title"] = ptitle
                    grp["title"] = ptitle
                if proj:
                    grp["project_name"] = proj
                    grp["workspace"] = proj

        sessions = sorted(grouped.values(), key=lambda g: g["latest_started_at"], reverse=True)
        for sess in sessions:
            sess["groups"] = self.group_summaries(sess["runs"], cached_titles=cached_titles)
        return {
            "sessions": sessions,
            "groups": self.group_summaries(sliced, cached_titles=cached_titles),
            "runs": sliced,
            "total_runs": len(items),
            "matched_runs": len(items),
            "returned_runs": len(sliced),
            "pinned_count": pinned_count,
            "temporary_count": disk_total - pinned_count,
            "retention_hours": self._retention_hours(),
        }

