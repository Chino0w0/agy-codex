#!/usr/bin/env python3
"""Backward-compatible telemetry facade and plugin statistics ledger.

Ledger persistence and the stats aggregation engine remain here.  Local
session discovery and retention are implemented in their dedicated modules;
all historical symbols are re-exported below so existing callers and monkey
patches continue to work.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import stat
import threading
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import codex_catalog
from codex_catalog import (
    _is_link_or_reparse_point, _reject_json_constant, atomic_write_text, get_codex_home, get_plugin_data_dir,
)

LEDGER_FILENAME = "stats-ledger.jsonl"

_RELIABILITY_STATUSES = ("done", "blocked", "partial", "error")

_BUCKET_STATUSES = (*_RELIABILITY_STATUSES, "cancelled")

_TERMINAL_STATUSES = frozenset(_BUCKET_STATUSES)

_ISSUE_MESSAGES = {
    "blocked": "Worker reported blocked",
    "partial": "Worker reported status=partial",
    "error": "Unknown error",
}

_LEDGER_LOCK = threading.Lock()

import codex_local_sessions as _local_sessions
import codex_retention as _retention

from codex_local_sessions import (  # noqa: E402,F401
    _safe_nonneg_int, _safe_nonneg_finite_float,
    normalize_windows_path, find_latest_state_db, _normalize_epoch_sec,
    _read_tail_text, _extract_usage_dict, parse_rollout_tail,
    _load_telemetry_cache, _save_telemetry_cache, _open_readonly_sqlite,
    _classify_local_source, read_local_codex_sessions,
    _extract_recent_rollout_snippets, get_local_session_detail,
    STATE_DB_RE, THREAD_CANDIDATE_COLS,
)
from codex_retention import (  # noqa: E402,F401
    _path_identity, _regular_path, _unlink_windows_verified_rollout,
    _unlink_verified_rollout, _walk_private_rollouts,
    delete_private_codex_sessions, retention_reference, verified_run_directory,
    prune_expired_runs, compute_archive_metrics, _SESSION_UUID_RE,
)

_BRIDGE_LOCK = threading.RLock()
_BRIDGE_ACTIVE: dict[tuple[Any, str], tuple[Any, int]] = {}


@contextmanager
def _facade_bindings(module: Any, names: tuple[str, ...]) -> Iterator[None]:
    """生产路径不改模块；仅将调用者替换的门面函数临时传给旧实现。"""
    active = []
    try:
        with _BRIDGE_LOCK:
            for name in names:
                value = globals()[name]
                if value is _FACADE_ORIGINALS[name] or not hasattr(module, name):
                    continue
                key = (module, name)
                original, count = _BRIDGE_ACTIVE.get(key, (getattr(module, name), 0))
                if not count:
                    setattr(module, name, value)
                _BRIDGE_ACTIVE[key] = (original, count + 1)
                active.append(key)
        yield
    finally:
        if active:
            with _BRIDGE_LOCK:
                for key in active:
                    original, count = _BRIDGE_ACTIVE[key]
                    if count == 1:
                        setattr(module, key[1], original)
                        del _BRIDGE_ACTIVE[key]
                    else:
                        _BRIDGE_ACTIVE[key] = (original, count - 1)


_LOCAL_BRIDGED = (
    "normalize_windows_path", "find_latest_state_db", "_normalize_epoch_sec", "_read_tail_text",
    "_extract_usage_dict", "parse_rollout_tail", "_load_telemetry_cache", "_save_telemetry_cache",
    "_open_readonly_sqlite", "_classify_local_source", "_extract_recent_rollout_snippets",
    "read_local_codex_sessions", "get_local_session_detail",
)
_RETENTION_BRIDGED = (
    "_path_identity", "_regular_path", "_unlink_windows_verified_rollout", "_unlink_verified_rollout",
    "_walk_private_rollouts", "retention_reference", "verified_run_directory", "append_ledger_record",
)

_read_local_codex_sessions_impl = read_local_codex_sessions
_get_local_session_detail_impl = get_local_session_detail
_delete_private_codex_sessions_impl = delete_private_codex_sessions
_prune_expired_runs_impl = prune_expired_runs


def read_local_codex_sessions(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """Facade wrapper preserving legacy monkey-patching of local-session helpers."""
    with _facade_bindings(_local_sessions, _LOCAL_BRIDGED):
        return _read_local_codex_sessions_impl(*args, **kwargs)


def get_local_session_detail(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """Facade wrapper preserving legacy monkey-patching of local-session helpers."""
    with _facade_bindings(_local_sessions, _LOCAL_BRIDGED):
        return _get_local_session_detail_impl(*args, **kwargs)


def delete_private_codex_sessions(*args: Any, **kwargs: Any) -> int:
    """Facade wrapper preserving legacy monkey-patching of retention helpers."""
    with _facade_bindings(_retention, _RETENTION_BRIDGED):
        return _delete_private_codex_sessions_impl(*args, **kwargs)


def prune_expired_runs(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """Facade wrapper preserving legacy monkey-patching of retention helpers."""
    with _facade_bindings(_retention, _RETENTION_BRIDGED):
        return _prune_expired_runs_impl(*args, **kwargs)

def _truncate_compact(text: Any, limit: int) -> str:
    clean = " ".join(str(text or "").split())
    if len(clean) <= limit:
        return clean
    return clean[: limit - 3] + "..."

def _normalize_ledger_record(run_summary: dict[str, Any]) -> dict[str, Any]:
    run_id = str(run_summary.get("run_id") or "").strip()
    status = str(run_summary.get("status") or "unknown")
    mode = run_summary.get("mode")
    cwd_str = str(run_summary.get("cwd") or "")
    prompt_prev = str(run_summary.get("prompt_preview") or "")
    res = run_summary.get("result")
    digest = str(run_summary.get("work_digest") or "").strip()
    if not digest:
        if isinstance(res, dict) and res.get("summary"):
            digest = _truncate_compact(res.get("summary"), 120)
        elif run_summary.get("error"):
            digest = _truncate_compact(run_summary.get("error"), 120)
        elif prompt_prev:
            digest = _truncate_compact(prompt_prev, 120)

    title = str(run_summary.get("title") or "").strip() or _truncate_compact(prompt_prev or run_id, 24)
    role = str(run_summary.get("role") or "").strip() or (
        "只读探索" if mode == "read-only" else "代码实现"
    )
    parent_sid = str(run_summary.get("parent_session_id") or "").strip() or "default"
    parent_stitle = str(run_summary.get("parent_session_title") or "").strip() or (
        Path(cwd_str).name if cwd_str else "default"
    )
    usage = run_summary.get("usage")
    if not isinstance(usage, dict):
        usage = None

    record: dict[str, Any] = {
        "run_id": run_id,
        "session_id": run_summary.get("session_id"),
        "source": str(run_summary.get("source") or "mcp"),
        "parent_session_id": parent_sid,
        "parent_session_title": parent_stitle,
        "title": title,
        "role": role,
        "work_digest": digest,
        "status": status,
        "model": run_summary.get("model"),
        "provider": run_summary.get("provider"),
        "effort": run_summary.get("effort"),
        "mode": mode,
        "started_at": run_summary.get("started_at"),
        "finished_at": run_summary.get("finished_at"),
        "duration_sec": run_summary.get("duration_sec"),
        "tokens_used": run_summary.get("tokens_used"),
        "usage": usage,
        "closed": bool(run_summary.get("closed", False)),
        "closed_at": run_summary.get("closed_at"),
        "closed_by": run_summary.get("closed_by"),
        "error": run_summary.get("error"),
    }
    for key in ("last_turn_usage", "thread_total"):
        if isinstance(run_summary.get(key), dict):
            record[key] = dict(run_summary[key])
    for key in ("origin", "thread_group_id", "parent_run_id", "retry_of_run_id", "cloned_from_run_id",
                "forked_from_run_id", "usage_source", "turn_origin", "persist_fallback_reason", "codex_home_mode"):
        value = run_summary.get(key)
        if isinstance(value, str):
            record[key] = value
    for key in ("raw", "resumable"):
        if isinstance(run_summary.get(key), bool):
            record[key] = run_summary[key]
    if type(run_summary.get("turn_index")) is int:
        record["turn_index"] = run_summary["turn_index"]
    if "timeout_sec" in run_summary:
        raw_timeout = run_summary.get("timeout_sec")
        if raw_timeout is None:
            record["timeout_sec"] = None
        elif not isinstance(raw_timeout, bool):
            try:
                record["timeout_sec"] = int(raw_timeout)
            except (TypeError, ValueError, OverflowError):
                pass
    return record

@contextmanager
def _ledger_lock(path: Path) -> Iterator[None]:
    """Cross-process OS kernel lock (safe across concurrent Windows/POSIX MCP servers)."""
    if _is_link_or_reparse_point(path):
        raise OSError("Unsafe stats ledger lock path")
    path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + 5.0
    fh = path.open("a+b")
    locked = False
    try:
        if os.name == "nt":
            import msvcrt

            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                fh.write(b"\0")
                fh.flush()
            while True:
                try:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    locked = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Timed out acquiring the stats ledger lock.")
                    time.sleep(0.015)
        else:
            import fcntl

            while True:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Timed out acquiring the stats ledger lock.")
                    time.sleep(0.015)
        yield
    finally:
        if locked:
            try:
                if os.name == "nt":
                    import msvcrt

                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        fh.close()

def append_ledger_record(data_dir: Path, run_summary: dict[str, Any]) -> None:
    """Upsert one compact record by run_id; raise on write failure."""
    ddir = Path(data_dir)
    record = _normalize_ledger_record(run_summary)
    run_id = record["run_id"]
    if not run_id:
        return

    ledger_path = ddir / LEDGER_FILENAME
    lock_path = ddir / ".stats-ledger.lock"
    if _is_link_or_reparse_point(ddir):
        raise OSError("Unsafe stats ledger directory")
    ddir.mkdir(parents=True, exist_ok=True)
    line_str = json.dumps(record, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    with _LEDGER_LOCK, _ledger_lock(lock_path):
        if _is_link_or_reparse_point(ledger_path):
            raise OSError("Unsafe stats ledger path")
        try:
            existing = ledger_path.read_bytes()
        except FileNotFoundError:
            existing = b""
        lines = []
        insert_at = None
        # JSONL 只以物理换行分隔；字符串内部允许 U+2028 和 U+2029。
        for raw in existing.split(b"\n"):
            if not raw.strip():
                continue
            try:
                raw_line = raw.decode("utf-8")
            except UnicodeDecodeError:
                continue
            try:
                obj = json.loads(raw_line, parse_constant=_reject_json_constant)
            except (ValueError, RecursionError):
                # 可解码的损坏记录仍保留，供只读诊断报告。
                obj = None
            if isinstance(obj, dict) and isinstance(obj.get("run_id"), str) and obj["run_id"].strip() == run_id:
                insert_at = len(lines)
            else:
                lines.append(raw_line)
        lines.insert(len(lines) if insert_at is None else insert_at, line_str)
        updated = "\n".join(lines) + "\n"
        if updated.encode("utf-8") != existing:
            atomic_write_text(ledger_path, updated)

def _convert_ledger_numbers(record: dict[str, Any]) -> None:
    for key in ("started_at", "finished_at", "duration_sec", "closed_at"):
        if record.get(key) is None:
            continue
        number = _safe_nonneg_finite_float(record[key])
        if number is None or (key == "duration_sec" and number > 2**64):
            raise ValueError(f"Invalid ledger number: {key}")
        if key == "started_at" and number > 0:
            datetime.fromtimestamp(number)
        record[key] = number
    if record.get("tokens_used") is not None:
        tokens = _safe_nonneg_int(record["tokens_used"])
        if tokens is None:
            raise ValueError("Invalid tokens_used")
        record["tokens_used"] = tokens
    for field in ("usage", "last_turn_usage", "thread_total"):
        usage = record.get(field)
        if usage is None:
            continue
        if not isinstance(usage, dict):
            raise TypeError(f"Invalid {field}")
        counters = {}
        for key in ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens", "total_tokens"):
            if usage.get(key) is not None:
                value = _safe_nonneg_int(usage[key])
                if value is None:
                    raise ValueError(f"Invalid {field}.{key}")
                counters[key] = value
        record[field] = counters or None


def _valid_stats_records(records: Iterable[Any], *, local: bool = False) -> Iterator[dict[str, Any]]:
    """先逐条校验，避免坏记录覆盖账本、参与谱系判断或在聚合途中留下半条计数。"""
    for raw in records:
        if not isinstance(raw, dict):
            continue
        try:
            record = dict(raw)
            if local:
                if not isinstance(record.get("thread_id"), str):
                    continue
                record["started_at"] = record.get("updated_at") or record.get("created_at")
            _convert_ledger_numbers(record)
            for key in ("status", "role", "model", "provider", "effort", "error", "run_id", "parent_session_id", "agent_role"):
                if record.get(key) is not None and not isinstance(record[key], str):
                    raise TypeError(f"Invalid {key}")
        except (TypeError, ValueError, OverflowError, OSError, RecursionError):
            continue
        yield record


def read_ledger_records_with_diagnostics(data_dir: Path) -> tuple[list[dict[str, Any]], int]:
    """逐行读取账本，保留每个 run_id 的最后一条有效记录并报告损坏行数。"""
    try:
        ledger = Path(data_dir) / LEDGER_FILENAME
        if _is_link_or_reparse_point(ledger.parent) or _is_link_or_reparse_point(ledger):
            return [], 0
        content = ledger.read_bytes()
    except OSError:
        return [], 0

    by_id: dict[str, dict[str, Any]] = {}
    corrupt_count = 0
    for line in content.split(b"\n"):
        if not line.strip():
            continue
        try:
            obj = json.loads(line.decode("utf-8"), parse_constant=_reject_json_constant)
            if not isinstance(obj, dict):
                raise TypeError("Ledger record must be an object")
            norm = _normalize_ledger_record(obj)
            rid = norm["run_id"]
            if not rid:
                raise ValueError("Ledger record must have a run_id")
            _convert_ledger_numbers(norm)
        except (TypeError, ValueError, OverflowError, OSError, RecursionError):
            corrupt_count += 1
            continue
        norm["ok"] = norm["status"] == "done"
        norm["expired"] = True
        by_id[rid] = norm
    return list(by_id.values()), corrupt_count

def read_ledger_records(data_dir: Path) -> list[dict[str, Any]]:
    return read_ledger_records_with_diagnostics(data_dir)[0]

def _cutoff_timestamp(time_range: str) -> float | None:
    now = datetime.now()
    if time_range == "today":
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        return midnight.timestamp()
    if time_range == "7d":
        return (now - timedelta(days=7)).timestamp()
    if time_range == "30d":
        return (now - timedelta(days=30)).timestamp()
    return None

def _date_label(ts: float) -> str:
    if ts <= 0:
        return "unknown"
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d")

def _stats_ratio(numerator: int, denominator: int) -> dict[str, Any]:
    return {
        "numerator": numerator,
        "denominator": denominator,
        "pct": round(numerator / denominator * 100.0, 1) if denominator else None,
    }

def _execution_reliability(counts: dict[str, int]) -> dict[str, Any]:
    reliable = counts["done"] + counts["blocked"] + counts["partial"]
    return _stats_ratio(reliable, reliable + counts["error"])

def _structured_group_id(run: dict[str, Any]) -> str:
    group_id = run.get("thread_group_id")
    return group_id.strip() if isinstance(group_id, str) else ""

def _is_structured_delegation(run: dict[str, Any]) -> bool:
    return run.get("origin") != "user" and run.get("raw") is not True

def _first_turns_by_group(runs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    first_turns: dict[str, dict[str, Any]] = {}
    first_times: dict[str, float] = {}
    # 任一轮带显式序号时，不从缺失序号的记录推断首轮。
    indexed_groups = {_structured_group_id(run) for run in runs if "turn_index" in run}
    for run in runs:
        group_id = _structured_group_id(run)
        if not group_id or not _is_structured_delegation(run):
            continue
        if group_id in indexed_groups:
            index = run.get("turn_index")
            if type(index) is not int or index != 1:
                continue
        elif run.get("parent_run_id"):
            continue
        started_at = run.get("started_at") or 0.0
        if group_id not in first_times or started_at < first_times[group_id]:
            first_turns[group_id] = run
            first_times[group_id] = started_at
    return first_turns

def compute_stats(
    plugin_runs: list[dict[str, Any]],
    codex_home: Path | str | None = None,
    data_dir: Path | str | None = None,
    *,
    scope: str = "antigravity",
    time_range: str = "7d",
    model: str = "",
    provider: str = "",
) -> dict[str, Any]:
    """Aggregate unified token, cache hit, duration, and breakdown statistics (zero cost fields)."""
    if scope not in ("all", "antigravity", "codex_local"):
        raise ValueError("Invalid scope; expected 'all', 'antigravity', or 'codex_local'.")
    if time_range not in ("today", "7d", "30d", "all"):
        raise ValueError("Invalid time_range; expected 'today', '7d', '30d', or 'all'.")

    ddir = get_plugin_data_dir(data_dir)
    cutoff = _cutoff_timestamp(time_range)
    m_filter = model.strip()
    p_filter = provider.strip()

    ledger_records, corrupt_count = read_ledger_records_with_diagnostics(ddir)
    by_run_id = {r["run_id"]: r for r in ledger_records}
    merged_plugin_runs: list[dict[str, Any]] = []
    for run in _valid_stats_records(plugin_runs):
        rid = str(run.get("run_id") or "").strip()
        if rid:
            by_run_id[rid] = run
        else:
            merged_plugin_runs.append(run)
    merged_plugin_runs.extend(by_run_id.values())

    plugin_session_ids = {
        str(r.get("session_id")).strip()
        for r in merged_plugin_runs
        if isinstance(r.get("session_id"), str) and str(r.get("session_id")).strip()
    }

    local_sessions: list[dict[str, Any]] = []
    warnings: list[str] = []
    if corrupt_count:
        warnings.append(f"统计账本已跳过 {corrupt_count} 条损坏记录。")
    if scope in ("all", "codex_local"):
        local_res = read_local_codex_sessions(codex_home, data_dir, limit=2000)
        warnings.extend(local_res.get("warnings") or [])
        # Strict partition deduplication: exclude local threads already owned by plugin runs
        local_sessions = [
            s for s in _valid_stats_records(local_res["sessions"], local=True) if s["thread_id"] not in plugin_session_ids
        ]

    selected_items: list[dict[str, Any]] = []
    first_pass_numerator = first_pass_denominator = unknown_groups = 0
    user_direct_count = raw_count = 0

    if scope in ("all", "antigravity"):
        # 先在全量谱系中定位首轮，再应用日期、模型和 Provider 筛选。
        first_turns = _first_turns_by_group(merged_plugin_runs)
        for r in merged_plugin_runs:
            ts = r.get("started_at") or 0.0
            if cutoff is not None and ts < cutoff:
                continue
            rmodel = str(r.get("model") or "")
            rprov = str(r.get("provider") or "")
            if m_filter and rmodel != m_filter:
                continue
            if p_filter and rprov != p_filter:
                continue
            st = str(r.get("status") or "unknown")
            user_direct_count += r.get("origin") == "user"
            raw_count += r.get("raw") is True
            if st in _RELIABILITY_STATUSES and _is_structured_delegation(r):
                group_id = _structured_group_id(r)
                if not group_id:
                    unknown_groups += 1
                elif first_turns.get(group_id) is r:
                    first_pass_denominator += 1
                    first_pass_numerator += st == "done"
            rrole = str(
                r.get("role") or ("只读探索" if r.get("mode") == "read-only" else "代码实现")
            )
            selected_items.append(
                {
                    "kind": "plugin",
                    "id": r.get("run_id") or "",
                    "parent_session_id": str(r.get("parent_session_id") or "default"),
                    "ts": ts,
                    "status": st,
                    "model": rmodel or "(default)",
                    "provider": rprov or "(default)",
                    "effort": str(r.get("effort") or "(default)"),
                    "role": rrole,
                    "tokens_used": r.get("tokens_used") or 0,
                    "usage": r.get("usage") if isinstance(r.get("usage"), dict) else None,
                    "duration_sec": r.get("duration_sec"),
                    "error": r.get("error"),
                }
            )

    if scope in ("all", "codex_local"):
        for s in local_sessions:
            ts = s.get("started_at") or 0.0
            if cutoff is not None and ts < cutoff:
                continue
            smodel = str(s.get("model") or "")
            sprov = str(s.get("provider") or "")
            if m_filter and smodel != m_filter:
                continue
            if p_filter and sprov != p_filter:
                continue
            srole = str(s.get("agent_role") or ("subagent" if s.get("is_subagent") else "user"))
            selected_items.append(
                {
                    "kind": "codex_local",
                    "id": s.get("thread_id") or "",
                    "ts": ts,
                    "is_subagent": bool(s.get("is_subagent")),
                    "model": smodel or "(unknown)",
                    "provider": sprov or "(default)",
                    "effort": str(s.get("effort") or "(default)"),
                    "role": srole,
                    "tokens_used": s.get("tokens_used") or 0,
                    "usage": s.get("usage") if isinstance(s.get("usage"), dict) else None,
                }
            )

    plugin_count = 0
    local_user_count = 0
    local_subagent_count = 0
    counts_by_status = dict.fromkeys((*_BUCKET_STATUSES, "running", "unknown"), 0)
    antigravity_sessions: set[str] = set()

    total_tokens = 0
    input_tokens = 0
    cached_input_tokens = 0
    output_tokens = 0
    reasoning_output_tokens = 0
    cache_in_denom = 0
    cache_coverage_count = 0

    dur_sum = 0.0
    dur_count = 0

    daily_map: dict[str, dict[str, Any]] = {}
    model_map: dict[str, dict[str, Any]] = {}
    provider_map: dict[str, dict[str, Any]] = {}
    effort_map: dict[str, dict[str, Any]] = {}
    role_map: dict[str, dict[str, Any]] = {}
    recent_errors: list[dict[str, Any]] = []

    for item in selected_items:
        is_plugin = item["kind"] == "plugin"
        st = item.get("status")
        if is_plugin:
            plugin_count += 1
            psid = item.get("parent_session_id")
            if psid:
                antigravity_sessions.add(psid)
            counts_by_status[st if st in counts_by_status else "unknown"] += 1
            if st in _ISSUE_MESSAGES:
                recent_errors.append(
                    {
                        "run_id": item["id"],
                        "model": item["model"],
                        "ts": item["ts"],
                        "error": str(item.get("error") or _ISSUE_MESSAGES[st]),
                        "status": st,
                    }
                )

            dur = item.get("duration_sec")
            if isinstance(dur, (int, float)) and dur >= 0:
                dur_sum += float(dur)
                dur_count += 1
        else:
            if item.get("is_subagent"):
                local_subagent_count += 1
            else:
                local_user_count += 1

        u = item.get("usage")
        if isinstance(u, dict):
            in_t = u.get("input_tokens") or 0
            c_t = u.get("cached_input_tokens") or 0
            out_t = u.get("output_tokens") or 0
            r_t = u.get("reasoning_output_tokens") or 0
            tok = in_t + out_t or u.get("total_tokens") or item.get("tokens_used") or 0
        else:
            in_t = c_t = out_t = r_t = 0
            tok = item.get("tokens_used") or 0

        total_tokens += tok
        input_tokens += in_t
        cached_input_tokens += c_t
        output_tokens += out_t
        reasoning_output_tokens += r_t
        if in_t > 0:
            cache_in_denom += in_t
            cache_coverage_count += 1

        # Daily bucket
        dkey = _date_label(item["ts"])
        if dkey != "unknown":
            dbucket = daily_map.setdefault(
                dkey,
                {
                    "date": dkey,
                    "count": 0,
                    "plugin_count": 0,
                    "local_count": 0,
                    "tokens": 0,
                    "cached_tokens": 0,
                    "errors": 0,
                    "counts_by_status": dict.fromkeys(_BUCKET_STATUSES, 0),
                },
            )
            dbucket["count"] += 1
            if is_plugin:
                dbucket["plugin_count"] += 1
                if st in _BUCKET_STATUSES:
                    dbucket["counts_by_status"][st] += 1
                if st in _ISSUE_MESSAGES:
                    dbucket["errors"] += 1
            else:
                dbucket["local_count"] += 1
            dbucket["tokens"] += tok
            dbucket["cached_tokens"] += c_t

        # Dimension buckets
        for dim_map, dim_key in (
            (model_map, item["model"]),
            (provider_map, item["provider"]),
            (effort_map, item["effort"]),
            (role_map, item["role"]),
        ):
            b = dim_map.setdefault(
                dim_key,
                {
                    "name": dim_key,
                    "count": 0,
                    "tokens": 0,
                    "input_tokens": 0,
                    "cached_tokens": 0,
                    "output_tokens": 0,
                    "counts_by_status": dict.fromkeys(_BUCKET_STATUSES, 0),
                    "dur_sum": 0.0,
                    "dur_count": 0,
                },
            )
            b["count"] += 1
            b["tokens"] += tok
            b["input_tokens"] += in_t
            b["cached_tokens"] += c_t
            b["output_tokens"] += out_t
            if is_plugin and st in _BUCKET_STATUSES:
                b["counts_by_status"][st] += 1
            if is_plugin and isinstance(item.get("duration_sec"), (int, float)):
                b["dur_sum"] += float(item["duration_sec"])
                b["dur_count"] += 1

    done_count = counts_by_status["done"]
    error_count = sum(counts_by_status[status] for status in _ISSUE_MESSAGES)
    finished_plugin = done_count + error_count
    success_rate = round((done_count / finished_plugin) * 100.0, 1) if finished_plugin > 0 else None
    cache_hit_rate = (
        round(min(1.0, cached_input_tokens / cache_in_denom) * 100.0, 1) if cache_in_denom > 0 else None
    )
    avg_duration_sec = round(dur_sum / dur_count, 2) if dur_count > 0 else None

    def finalize_dim(d: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for val in d.values():
            in_sum = val["input_tokens"]
            dcnt = val["dur_count"]
            counts = val["counts_by_status"]
            errors = sum(counts[status] for status in _ISSUE_MESSAGES)
            terminal = counts["done"] + errors
            rows.append(
                {
                    "name": val["name"],
                    "count": val["count"],
                    "tokens": val["tokens"],
                    "input_tokens": in_sum,
                    "cached_tokens": val["cached_tokens"],
                    "output_tokens": val["output_tokens"],
                    "cache_hit_rate": round(min(1.0, val["cached_tokens"] / in_sum) * 100.0, 1)
                    if in_sum > 0
                    else None,
                    "errors": errors,
                    "done_count": counts["done"],
                    "success_rate": _stats_ratio(counts["done"], terminal)["pct"],
                    "counts_by_status": counts,
                    "execution_reliability_pct": _execution_reliability(counts)["pct"],
                    "avg_duration_sec": round(val["dur_sum"] / dcnt, 2) if dcnt > 0 else None,
                }
            )
        rows.sort(key=lambda r: (r["tokens"], r["count"]), reverse=True)
        return rows

    daily_list = sorted(daily_map.values(), key=lambda d: d["date"])
    for day in daily_list:
        day["execution_reliability_pct"] = _execution_reliability(day["counts_by_status"])["pct"]
    recent_errors.sort(key=lambda e: e["ts"], reverse=True)
    archive_metrics = compute_archive_metrics(ddir / "runs", merged_plugin_runs)

    return {
        "stats_version": 2,
        "scope": scope,
        "range": time_range,
        "overview": {
            "total_items": len(selected_items),
            "plugin_run_count": plugin_count,
            "session_count": len(antigravity_sessions),
            "archive_24h_count": archive_metrics["archive_24h_count"],
            "archive_storage_bytes": archive_metrics["archive_storage_bytes"],
            "local_user_session_count": local_user_count,
            "local_subagent_count": local_subagent_count,
            "running_count": counts_by_status["running"],
            "done_count": done_count,
            "error_count": error_count,
            "cancelled_count": counts_by_status["cancelled"],
            "counts_by_status": counts_by_status,
            "blocked_count": counts_by_status["blocked"],
            "partial_count": counts_by_status["partial"],
            "technical_error_count": counts_by_status["error"],
            "unknown_count": counts_by_status["unknown"],
            "execution_reliability": _execution_reliability(counts_by_status),
            "first_pass": {
                **_stats_ratio(first_pass_numerator, first_pass_denominator),
                "unknown_groups": unknown_groups,
            },
            "user_direct_count": user_direct_count,
            "raw_count": raw_count,
            "corrupt_ledger_lines": corrupt_count,
            "success_rate": success_rate,
            "total_tokens": total_tokens,
            "input_tokens": input_tokens,
            "cached_input_tokens": cached_input_tokens,
            "output_tokens": output_tokens,
            "reasoning_output_tokens": reasoning_output_tokens,
            "cache_hit_rate": cache_hit_rate,
            "cache_coverage_count": cache_coverage_count,
            "avg_duration_sec": avg_duration_sec,
            "total_duration_sec": round(dur_sum, 2),
        },
        "daily": daily_list,
        "by_model": finalize_dim(model_map),
        "by_provider": finalize_dim(provider_map),
        "by_effort": finalize_dim(effort_map),
        "by_role": finalize_dim(role_map),
        "recent_errors": recent_errors[:20],
        "recent_technical_errors": [r for r in recent_errors if r["status"] == "error"][:20],
        "recent_blocked": [r for r in recent_errors if r["status"] in ("blocked", "partial")][:20],
        "warnings": warnings,
    }


# 包装器本身也是公开门面，要在全部定义完成后记录身份。
_FACADE_ORIGINALS = {name: globals()[name] for name in (*_LOCAL_BRIDGED, *_RETENTION_BRIDGED)}
