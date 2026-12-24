#!/usr/bin/env python3
"""Read-only discovery and enrichment of local Codex Desktop sessions.

This module owns SQLite state discovery, rollout-tail parsing, and the bounded
telemetry cache used to expose local user and subagent sessions.  It does not
write session databases or mutate rollout files.
"""

from __future__ import annotations

import json
import math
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
from codex_catalog import _reject_json_constant, atomic_write_text, get_codex_home, get_plugin_data_dir

STATE_DB_RE = re.compile(r"^state_(\d+)\.sqlite$")

THREAD_CANDIDATE_COLS = (
    "id",
    "rollout_path",
    "created_at",
    "updated_at",
    "created_at_ms",
    "updated_at_ms",
    "source",
    "model_provider",
    "cwd",
    "title",
    "preview",
    "first_user_message",
    "tokens_used",
    "archived",
    "git_branch",
    "model",
    "reasoning_effort",
    "thread_source",
    "originator",
    "agent_role",
    "agent_nickname",
    "attached_thread_parent_id",
)

def normalize_windows_path(path: str | None) -> str:
    """Strip Windows extended-length path prefixes (`\\?\\`, `\\?\\UNC\\`)."""
    if not path:
        return ""
    s = str(path).strip()
    if s.startswith("\\\\?\\UNC\\"):
        return "\\\\" + s[8:]
    if s.startswith("\\\\?\\"):
        return s[4:]
    return s

def find_latest_state_db(codex_home: Path) -> Path | None:
    """Locate the highest-numbered `state_*.sqlite` file under `codex_home`."""
    if not codex_home.is_dir():
        return None
    numbered: list[tuple[int, Path]] = []
    for child in codex_home.iterdir():
        if not child.is_file():
            continue
        m = STATE_DB_RE.match(child.name)
        if m:
            numbered.append((int(m.group(1)), child))
    if numbered:
        numbered.sort(key=lambda pair: pair[0], reverse=True)
        return numbered[0][1]
    fallback = codex_home / "state.sqlite"
    return fallback if fallback.is_file() else None

def _safe_nonneg_int(value: Any) -> int | None:
    # 拒绝 bool、截断小数及超大数字串；计数器必须能装入 64 位。
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,20}", value.strip()):
        value = int(value)
    if type(value) is float and value.is_integer():
        value = int(value)
    return value if type(value) is int and 0 <= value < 2**64 else None


def _safe_nonneg_finite_float(value: Any) -> float | None:
    if type(value) not in (int, float, str):
        return None
    try:
        number = float(value)
    except (ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and number >= 0 else None


def _safe_finite_pos_float(value: Any) -> float | None:
    return _safe_nonneg_finite_float(value) or None


def _normalize_epoch_sec(ms_val: Any, sec_val: Any) -> float:
    ms = _safe_finite_pos_float(ms_val)
    if ms is not None:
        return ms / 1000.0
    sec = _safe_finite_pos_float(sec_val) or 0.0
    return sec / 1000.0 if sec > 1e12 else sec

def _read_tail_text(path: Path, max_bytes: int) -> str:
    size = path.stat().st_size
    with path.open("rb") as fh:
        if size > max_bytes:
            fh.seek(size - max_bytes)
            # Discard potentially partial first line
            fh.readline()
        raw = fh.read()
    return raw.decode("utf-8", errors="replace")

def _extract_usage_dict(obj: Any) -> dict[str, int] | None:
    if not isinstance(obj, dict):
        return None
    keys = ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens")
    if not any(k in obj for k in ("input_tokens", "output_tokens", "total_tokens")):
        return None
    usage = {}
    for key in keys:
        value = _safe_nonneg_int(obj.get(key, 0))
        if value is None:
            return None
        usage[key] = value
    total = _safe_nonneg_int(obj.get("total_tokens", usage["input_tokens"] + usage["output_tokens"]))
    if total is None:
        return None
    return {**usage, "total_tokens": total}

def parse_rollout_tail(rollout_path: Path, cache: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Parse token_count & turn_context from a rollout `.jsonl` tail with mtime/size cache."""
    key = str(rollout_path)
    try:
        st = rollout_path.stat()
    except OSError:
        return {}, False

    cached = cache.get(key)
    if (
        isinstance(cached, dict)
        and cached.get("mtime_ns") == st.st_mtime_ns
        and cached.get("size") == st.st_size
        and isinstance(cached.get("data"), dict)
    ):
        # 缓存可能来自旧版本，命中也不能绕过数值检查。
        raw = cached["data"]
        clean = {key: raw[key] for key in ("model", "effort", "cwd") if isinstance(raw.get(key), str)}
        for field in ("total_token_usage", "last_token_usage"):
            if usage := _extract_usage_dict(raw.get(field)):
                clean[field] = usage
        if window := _safe_nonneg_int(raw.get("model_context_window")):
            clean["model_context_window"] = window
        return clean, False

    data: dict[str, Any] = {}
    for tail_bytes in (96 * 1024, 512 * 1024):
        try:
            text = _read_tail_text(rollout_path, tail_bytes)
        except OSError:
            return {}, False
        lines = text.split("\n")
        for line in reversed(lines):
            stripped = line.strip()
            if not stripped.startswith("{"):
                continue
            try:
                evt = json.loads(stripped, parse_constant=_reject_json_constant)
            except (ValueError, RecursionError):
                continue
            if not isinstance(evt, dict):
                continue
            etype = evt.get("type")
            payload = evt.get("payload")
            if not isinstance(payload, dict):
                continue

            if (
                ("total_token_usage" not in data or "last_token_usage" not in data)
                and etype == "event_msg"
                and payload.get("type") == "token_count"
                and isinstance(payload.get("info"), dict)
            ):
                info = payload["info"]
                if "total_token_usage" not in data:
                    tot = _extract_usage_dict(info.get("total_token_usage"))
                    if tot is not None:
                        data["total_token_usage"] = tot
                if "last_token_usage" not in data:
                    last = _extract_usage_dict(info.get("last_token_usage"))
                    if last is not None:
                        data["last_token_usage"] = last
                if "model_context_window" not in data:
                    if cw := _safe_nonneg_int(info.get("model_context_window")):
                        data["model_context_window"] = cw

            if "model" not in data and etype == "turn_context":
                if isinstance(payload.get("model"), str) and payload["model"].strip():
                    data["model"] = payload["model"].strip()
                if isinstance(payload.get("effort"), str) and payload["effort"].strip():
                    data["effort"] = payload["effort"].strip()
                if isinstance(payload.get("cwd"), str) and payload["cwd"].strip():
                    data["cwd"] = normalize_windows_path(payload["cwd"])

            if "total_token_usage" in data and "model" in data:
                break
        if "total_token_usage" in data or st.st_size <= tail_bytes:
            break

    cache[key] = {
        "mtime_ns": st.st_mtime_ns,
        "size": st.st_size,
        "data": data,
    }
    return data, True

def _load_telemetry_cache(data_dir: Path) -> dict[str, Any]:
    path = data_dir / "telemetry-cache.json"
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"), parse_constant=_reject_json_constant)
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError, RecursionError):
        return {}

def _save_telemetry_cache(data_dir: Path, cache: dict[str, Any]) -> None:
    if len(cache) > 2500:
        # Keep cache bounded to recent entries
        keys = list(cache.keys())[-2000:]
        cache = {k: cache[k] for k in keys}
    try:
        atomic_write_text(
            data_dir / "telemetry-cache.json",
            json.dumps(cache, ensure_ascii=False, allow_nan=False),
        )
    except (OSError, ValueError, RecursionError):
        pass

def _open_readonly_sqlite(db_path: Path) -> sqlite3.Connection:
    uri = db_path.resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=0.5)
    conn.execute("PRAGMA query_only = ON")
    return conn

def _classify_local_source(row: dict[str, Any]) -> tuple[str, str | None]:
    ts = str(row.get("thread_source") or "").strip().lower()
    raw_src = row.get("source")
    parent_id: str | None = None
    if isinstance(raw_src, str) and raw_src.strip().startswith("{"):
        try:
            src_obj = json.loads(raw_src, parse_constant=_reject_json_constant)
            if isinstance(src_obj, dict) and isinstance(src_obj.get("subagent"), dict):
                sub = src_obj["subagent"]
                if isinstance(sub.get("thread_spawn"), dict):
                    pid = sub["thread_spawn"].get("parent_thread_id")
                    if isinstance(pid, str) and pid:
                        parent_id = pid
        except (ValueError, RecursionError):
            pass
    if not parent_id and isinstance(row.get("attached_thread_parent_id"), str):
        parent_id = row.get("attached_thread_parent_id") or None

    if ts in ("subagent", "guardian_review") or parent_id:
        return (ts or "subagent"), parent_id
    return (ts or "user"), parent_id

def read_local_codex_sessions(
    codex_home: Path | str | None = None,
    data_dir: Path | str | None = None,
    *,
    limit: int = 1000,
    enrich_recent_days: int = 30,
    enrich_max: int = 200,
) -> dict[str, Any]:
    """Read local Codex sessions from `$CODEX_HOME/state_*.sqlite` and rollout tails."""
    chome = get_codex_home(codex_home)
    ddir = get_plugin_data_dir(data_dir)
    db_path = find_latest_state_db(chome)
    warnings: list[str] = []

    if db_path is None:
        return {
            "sessions": [],
            "spawn_edges": [],
            "db_path": None,
            "warnings": ["Local Codex state_*.sqlite not found; showing plugin runs only."],
        }

    sessions_raw: list[dict[str, Any]] = []
    spawn_edges: list[dict[str, Any]] = []
    conn: sqlite3.Connection | None = None
    try:
        conn = _open_readonly_sqlite(db_path)
        cur = conn.cursor()
        tables = {
            r[0]
            for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "threads" not in tables:
            return {
                "sessions": [],
                "spawn_edges": [],
                "db_path": str(db_path),
                "warnings": [f"SQLite DB {db_path.name} has no 'threads' table."],
            }

        existing_cols = {r[1] for r in cur.execute("PRAGMA table_info(threads)").fetchall()}
        select_cols = [c for c in THREAD_CANDIDATE_COLS if c in existing_cols]
        if "id" not in select_cols:
            return {
                "sessions": [],
                "spawn_edges": [],
                "db_path": str(db_path),
                "warnings": [f"SQLite DB {db_path.name} missing 'id' column."],
            }

        order_col = (
            "updated_at_ms"
            if "updated_at_ms" in existing_cols
            else ("updated_at" if "updated_at" in existing_cols else "rowid")
        )
        sql = f'SELECT {", ".join(select_cols)} FROM threads ORDER BY {order_col} DESC LIMIT ?'
        for row in cur.execute(sql, (int(limit),)).fetchall():
            sessions_raw.append(dict(zip(select_cols, row)))

        if "thread_spawn_edges" in tables:
            edge_cols = {
                r[1] for r in cur.execute("PRAGMA table_info(thread_spawn_edges)").fetchall()
            }
            if {"parent_thread_id", "child_thread_id"}.issubset(edge_cols):
                has_status = "status" in edge_cols
                esql = (
                    "SELECT parent_thread_id, child_thread_id, status FROM thread_spawn_edges"
                    if has_status
                    else "SELECT parent_thread_id, child_thread_id, '' FROM thread_spawn_edges"
                )
                for p_id, c_id, st in cur.execute(esql).fetchall():
                    spawn_edges.append(
                        {
                            "parent_thread_id": str(p_id or ""),
                            "child_thread_id": str(c_id or ""),
                            "status": str(st or ""),
                        }
                    )
    except sqlite3.Error as exc:
        warnings.append(f"SQLite read warning ({db_path.name}): {exc}")
        return {
            "sessions": [],
            "spawn_edges": [],
            "db_path": str(db_path),
            "warnings": warnings,
        }
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    edge_children: dict[str, list[dict[str, str]]] = {}
    edge_parent: dict[str, str] = {}
    for e in spawn_edges:
        pid = e["parent_thread_id"]
        cid = e["child_thread_id"]
        if pid and cid:
            edge_children.setdefault(pid, []).append(
                {"child_thread_id": cid, "status": e["status"]}
            )
            edge_parent.setdefault(cid, pid)

    cache = _load_telemetry_cache(ddir)
    cache_dirty = False
    cutoff_enrich = time.time() - (enrich_recent_days * 86400)
    enriched_count = 0

    sessions: list[dict[str, Any]] = []
    for row in sessions_raw:
        tid = str(row.get("id") or "")
        created_ts = _normalize_epoch_sec(row.get("created_at_ms"), row.get("created_at"))
        updated_ts = _normalize_epoch_sec(row.get("updated_at_ms"), row.get("updated_at")) or created_ts
        thread_kind, src_parent = _classify_local_source(row)
        parent_id = src_parent or edge_parent.get(tid)
        is_subagent = thread_kind != "user" or bool(parent_id)

        rollout_str = normalize_windows_path(row.get("rollout_path"))
        rollout_data: dict[str, Any] = {}
        if (
            rollout_str
            and enriched_count < enrich_max
            and (updated_ts == 0 or updated_ts >= cutoff_enrich)
        ):
            rp = Path(rollout_str)
            if rp.is_file():
                rollout_data, updated_cache = parse_rollout_tail(rp, cache)
                if updated_cache:
                    cache_dirty = True
                enriched_count += 1

        tot_usage = _extract_usage_dict(rollout_data.get("total_token_usage"))
        last_usage = _extract_usage_dict(rollout_data.get("last_token_usage"))
        cw = _safe_nonneg_int(rollout_data.get("model_context_window")) or None
        usage = None
        tokens_used = _safe_nonneg_int(row.get("tokens_used")) or 0
        if tot_usage:
            usage = {k: v for k, v in tot_usage.items() if k != "total_tokens"}
            tokens_used = usage["input_tokens"] + usage["output_tokens"] or tot_usage["total_tokens"]

        title = str(row.get("title") or row.get("preview") or row.get("first_user_message") or "").strip()
        sessions.append(
            {
                "thread_id": tid,
                "source": "codex_local",
                "thread_kind": thread_kind,
                "is_subagent": is_subagent,
                "parent_thread_id": parent_id,
                "child_threads": edge_children.get(tid, []),
                "model": row.get("model") or rollout_data.get("model"),
                "provider": row.get("model_provider"),
                "effort": row.get("reasoning_effort") or rollout_data.get("effort"),
                "cwd": normalize_windows_path(row.get("cwd")) or rollout_data.get("cwd") or "",
                "git_branch": row.get("git_branch") or "",
                "title": title[:180],
                "originator": row.get("originator") or "",
                "agent_nickname": row.get("agent_nickname"),
                "agent_role": row.get("agent_role"),
                "archived": bool(row.get("archived")),
                "created_at": created_ts,
                "updated_at": updated_ts,
                "tokens_used": tokens_used,
                "usage": usage,
                "last_token_usage": last_usage,
                "model_context_window": cw,
                "rollout_path": rollout_str,
            }
        )

    if cache_dirty:
        _save_telemetry_cache(ddir, cache)

    return {
        "sessions": sessions,
        "spawn_edges": spawn_edges,
        "db_path": str(db_path),
        "warnings": warnings,
    }

def _extract_recent_rollout_snippets(rollout_path: Path, max_snippets: int = 5) -> list[dict[str, str]]:
    if not rollout_path.is_file():
        return []
    try:
        text = _read_tail_text(rollout_path, 256 * 1024)
    except OSError:
        return []
    snippets: list[dict[str, str]] = []
    for line in reversed(text.split("\n")):
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            evt = json.loads(stripped, parse_constant=_reject_json_constant)
        except (ValueError, RecursionError):
            continue
        if not isinstance(evt, dict):
            continue
        etype = evt.get("type")
        payload = evt.get("payload")
        if not isinstance(payload, dict):
            continue
        role = ""
        msg_text = ""
        if etype == "response_item" and payload.get("type") == "message":
            role = str(payload.get("role") or "")
            content = payload.get("content")
            if isinstance(content, list):
                parts = []
                for blk in content:
                    if isinstance(blk, dict) and isinstance(blk.get("text"), str):
                        parts.append(blk["text"])
                msg_text = "\n".join(parts).strip()
        elif etype == "event_msg" and payload.get("type") in ("user_message", "agent_message"):
            role = "user" if payload.get("type") == "user_message" else "assistant"
            msg_text = str(payload.get("message") or payload.get("text") or "").strip()

        if role in ("user", "assistant") and msg_text:
            clean = " ".join(msg_text.split())
            if len(clean) > 400:
                clean = clean[:397] + "..."
            snippets.append({"role": role, "text": clean})
            if len(snippets) >= max_snippets:
                break
    snippets.reverse()
    return snippets

def get_local_session_detail(
    codex_home: Path | str | None,
    data_dir: Path | str | None,
    thread_id: str,
) -> dict[str, Any]:
    """Fetch detailed metadata, spawn tree, context occupancy, and recent snippets for a local thread."""
    tid = str(thread_id or "").strip()
    if not tid:
        raise ValueError("'thread_id' is required.")

    local_data = read_local_codex_sessions(codex_home, data_dir, limit=1500)
    sessions_by_id = {s["thread_id"]: s for s in local_data["sessions"]}
    target = sessions_by_id.get(tid)
    if target is None:
        raise ValueError(f"Local Codex thread not found: {tid}")

    cache = _load_telemetry_cache(get_plugin_data_dir(data_dir))
    rollout_str = target.get("rollout_path") or ""
    snippets: list[dict[str, str]] = []
    if rollout_str:
        rp = Path(rollout_str)
        if rp.is_file():
            rdata, dirty = parse_rollout_tail(rp, cache)
            if dirty:
                _save_telemetry_cache(get_plugin_data_dir(data_dir), cache)
            if tu := _extract_usage_dict(rdata.get("total_token_usage")):
                target["usage"] = {k: v for k, v in tu.items() if k != "total_tokens"}
                target["tokens_used"] = tu["input_tokens"] + tu["output_tokens"] or tu["total_tokens"]
            if rdata.get("last_token_usage"):
                target["last_token_usage"] = rdata["last_token_usage"]
            if rdata.get("model_context_window"):
                target["model_context_window"] = rdata["model_context_window"]
            snippets = _extract_recent_rollout_snippets(rp, max_snippets=5)

    last_u = _extract_usage_dict(target.get("last_token_usage")) or {}
    cw = _safe_nonneg_int(target.get("model_context_window"))
    context_percent: float | None = None
    context_raw_ratio: float | None = None
    if cw and last_u.get("input_tokens"):
        ratio = last_u["input_tokens"] / cw * 100.0
        context_raw_ratio = round(ratio, 2)
        context_percent = round(max(0.0, min(100.0, ratio)), 1)

    child_details: list[dict[str, Any]] = []
    for edge in target.get("child_threads") or []:
        cid = edge.get("child_thread_id") or ""
        cs = sessions_by_id.get(cid)
        child_details.append(
            {
                "thread_id": cid,
                "status": edge.get("status") or "",
                "title": (cs or {}).get("title") or cid[:12],
                "model": (cs or {}).get("model"),
                "effort": (cs or {}).get("effort"),
                "thread_kind": (cs or {}).get("thread_kind") or "subagent",
                "tokens_used": (cs or {}).get("tokens_used") or 0,
            }
        )

    return {
        **target,
        "context_percent": context_percent,
        "context_raw_ratio": context_raw_ratio,
        "child_details": child_details,
        "snippets": snippets,
        "warnings": local_data.get("warnings", []),
    }
