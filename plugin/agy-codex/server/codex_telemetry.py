#!/usr/bin/env python3
"""Read-only local Codex telemetry & dual-source statistics engine for Agy Codex.

Reads:
1. Antigravity plugin runs (`mcp` / `cli`) from `${PLUGIN_DATA}/runs/*/state.json`
2. Local Codex CLI/Desktop sessions from `$CODEX_HOME/state_*.sqlite` (read-only)
   and rollout `.jsonl` tails cached incrementally in `${PLUGIN_DATA}/telemetry-cache.json`.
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
from codex_catalog import atomic_write_text, get_codex_home, get_plugin_data_dir

LEDGER_FILENAME = "stats-ledger.jsonl"
_LEDGER_LOCK = threading.Lock()
_RELIABILITY_STATUSES = ("done", "blocked", "partial", "error")
_BUCKET_STATUSES = (*_RELIABILITY_STATUSES, "cancelled")
_TERMINAL_STATUSES = frozenset(_BUCKET_STATUSES)
_ISSUE_MESSAGES = {
    "blocked": "Worker reported blocked",
    "partial": "Worker reported status=partial",
    "error": "Unknown error",
}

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


def _normalize_epoch_sec(ms_val: Any, sec_val: Any) -> float:
    if isinstance(ms_val, (int, float)) and ms_val > 0:
        return float(ms_val) / 1000.0
    if isinstance(sec_val, (int, float)) and sec_val > 0:
        val = float(sec_val)
        return val / 1000.0 if val > 1e12 else val
    return 0.0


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
    in_t = int(obj.get("input_tokens") or 0)
    c_t = int(obj.get("cached_input_tokens") or 0)
    out_t = int(obj.get("output_tokens") or 0)
    r_t = int(obj.get("reasoning_output_tokens") or 0)
    tot_t = int(obj.get("total_tokens") or (in_t + out_t))
    return {
        "input_tokens": in_t,
        "cached_input_tokens": c_t,
        "output_tokens": out_t,
        "reasoning_output_tokens": r_t,
        "total_tokens": tot_t,
    }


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
        return cached["data"], False

    data: dict[str, Any] = {}
    for tail_bytes in (96 * 1024, 512 * 1024):
        try:
            text = _read_tail_text(rollout_path, tail_bytes)
        except OSError:
            return {}, False
        lines = text.splitlines()
        for line in reversed(lines):
            stripped = line.strip()
            if not stripped.startswith("{"):
                continue
            try:
                evt = json.loads(stripped)
            except json.JSONDecodeError:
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
                    cw = info.get("model_context_window")
                    if isinstance(cw, (int, float)) and int(cw) > 0:
                        data["model_context_window"] = int(cw)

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
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def _save_telemetry_cache(data_dir: Path, cache: dict[str, Any]) -> None:
    if len(cache) > 2500:
        # Keep cache bounded to recent entries
        keys = list(cache.keys())[-2000:]
        cache = {k: cache[k] for k in keys}
    try:
        atomic_write_text(
            data_dir / "telemetry-cache.json",
            json.dumps(cache, ensure_ascii=False),
        )
    except OSError:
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
            src_obj = json.loads(raw_src)
            if isinstance(src_obj, dict) and isinstance(src_obj.get("subagent"), dict):
                sub = src_obj["subagent"]
                if isinstance(sub.get("thread_spawn"), dict):
                    pid = sub["thread_spawn"].get("parent_thread_id")
                    if isinstance(pid, str) and pid:
                        parent_id = pid
        except json.JSONDecodeError:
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

        tot_usage = rollout_data.get("total_token_usage")
        last_usage = rollout_data.get("last_token_usage")
        cw = rollout_data.get("model_context_window")

        sqlite_tokens = int(row.get("tokens_used") or 0)
        if isinstance(tot_usage, dict):
            usage = {
                "input_tokens": int(tot_usage.get("input_tokens") or 0),
                "cached_input_tokens": int(tot_usage.get("cached_input_tokens") or 0),
                "output_tokens": int(tot_usage.get("output_tokens") or 0),
                "reasoning_output_tokens": int(tot_usage.get("reasoning_output_tokens") or 0),
            }
            tokens_used = usage["input_tokens"] + usage["output_tokens"]
        else:
            usage = None
            tokens_used = sqlite_tokens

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
    for line in reversed(text.splitlines()):
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            evt = json.loads(stripped)
        except json.JSONDecodeError:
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
            if isinstance(rdata.get("total_token_usage"), dict):
                tu = rdata["total_token_usage"]
                target["usage"] = {
                    "input_tokens": int(tu.get("input_tokens") or 0),
                    "cached_input_tokens": int(tu.get("cached_input_tokens") or 0),
                    "output_tokens": int(tu.get("output_tokens") or 0),
                    "reasoning_output_tokens": int(tu.get("reasoning_output_tokens") or 0),
                }
                target["tokens_used"] = (
                    target["usage"]["input_tokens"] + target["usage"]["output_tokens"]
                )
            if rdata.get("last_token_usage"):
                target["last_token_usage"] = rdata["last_token_usage"]
            if rdata.get("model_context_window"):
                target["model_context_window"] = rdata["model_context_window"]
            snippets = _extract_recent_rollout_snippets(rp, max_snippets=5)

    last_u = target.get("last_token_usage") or {}
    cw = target.get("model_context_window")
    context_percent: float | None = None
    context_raw_ratio: float | None = None
    if isinstance(cw, int) and cw > 0 and isinstance(last_u, dict) and last_u.get("input_tokens"):
        ratio = (float(last_u["input_tokens"]) / float(cw)) * 100.0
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
    for key in ("origin", "thread_group_id", "parent_run_id", "retry_of_run_id", "cloned_from_run_id",
                "persist_fallback_reason", "codex_home_mode"):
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

    ddir.mkdir(parents=True, exist_ok=True)
    ledger_path = ddir / LEDGER_FILENAME
    line_str = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
    with _LEDGER_LOCK, _ledger_lock(ddir / ".stats-ledger.lock"):
        try:
            existing = ledger_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            existing = ""
        lines = []
        insert_at = None
        # JSONL 只以物理换行分隔；字符串内部允许 U+2028 和 U+2029。
        for raw_line in existing.split("\n"):
            if not raw_line.strip():
                continue
            try:
                obj = json.loads(raw_line)
            except json.JSONDecodeError:
                obj = None
            if isinstance(obj, dict) and str(obj.get("run_id") or "").strip() == run_id:
                insert_at = len(lines)
            else:
                lines.append(raw_line)
        lines.insert(len(lines) if insert_at is None else insert_at, line_str)
        updated = "\n".join(lines) + "\n"
        if updated != existing:
            atomic_write_text(ledger_path, updated)


def _convert_ledger_numbers(record: dict[str, Any]) -> None:
    for key in ("started_at", "finished_at", "duration_sec", "closed_at"):
        value = record[key]
        if value is not None:
            number = float(value)
            if not math.isfinite(number):
                raise ValueError(f"Invalid ledger number: {key}")
            if key == "started_at" and number > 0:
                # 避免超出平台时间戳范围的值在日统计聚合阶段中断请求。
                datetime.fromtimestamp(number)
            record[key] = number
    if record["tokens_used"] is not None:
        record["tokens_used"] = int(record["tokens_used"])
    usage = record["usage"]
    if usage is not None:
        for key in ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens"):
            if key in usage and usage[key] is not None:
                usage[key] = int(usage[key])


def read_ledger_records_with_diagnostics(data_dir: Path) -> tuple[list[dict[str, Any]], int]:
    """逐行读取账本，保留每个 run_id 的最后一条有效记录并报告损坏行数。"""
    try:
        content = (Path(data_dir) / LEDGER_FILENAME).read_bytes()
    except OSError:
        return [], 0

    by_id: dict[str, dict[str, Any]] = {}
    corrupt_count = 0
    for line in content.split(b"\n"):
        if not line.strip():
            continue
        try:
            obj = json.loads(line.decode("utf-8"))
            if not isinstance(obj, dict):
                raise TypeError("Ledger record must be an object")
            norm = _normalize_ledger_record(obj)
            rid = norm["run_id"]
            if not rid:
                raise ValueError("Ledger record must have a run_id")
            _convert_ledger_numbers(norm)
        except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError, OverflowError, OSError):
            corrupt_count += 1
            continue
        norm["ok"] = norm["status"] == "done"
        norm["expired"] = True
        by_id[rid] = norm
    return list(by_id.values()), corrupt_count


def read_ledger_records(data_dir: Path) -> list[dict[str, Any]]:
    return read_ledger_records_with_diagnostics(data_dir)[0]


_SESSION_UUID_RE = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")


def _path_identity(info: os.stat_result, kind: Any) -> tuple[int, int] | None:
    if kind(info.st_mode) and not (getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        return (info.st_dev, info.st_ino)
    return None


def _regular_path(path: Path, kind: Any) -> bool:
    try:
        return _path_identity(path.lstat(), kind) is not None
    except OSError:
        return False


def _unlink_windows_verified_rollout(
    child: Path, identity: tuple[int, int], directories: dict[Path, tuple[int, int]],
) -> bool:
    """Pin the approved Windows session subtree and delete the verified file via its open handle."""
    import ctypes
    import ctypes.wintypes as wt

    class _FILE_BASIC_INFO(ctypes.Structure):
        _fields_ = [
            ("CreationTime", ctypes.c_int64),
            ("LastAccessTime", ctypes.c_int64),
            ("LastWriteTime", ctypes.c_int64),
            ("ChangeTime", ctypes.c_int64),
            ("FileAttributes", wt.DWORD),
        ]

    class _FILE_ID_INFO(ctypes.Structure):
        _fields_ = [
            ("VolumeSerialNumber", ctypes.c_uint64),
            ("FileId", ctypes.c_ubyte * 16),
        ]

    class _FILETIME(ctypes.Structure):
        _fields_ = [("dwLowDateTime", wt.DWORD), ("dwHighDateTime", wt.DWORD)]

    class _BY_HANDLE_FILE_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("dwFileAttributes", wt.DWORD),
            ("ftCreationTime", _FILETIME),
            ("ftLastAccessTime", _FILETIME),
            ("ftLastWriteTime", _FILETIME),
            ("dwVolumeSerialNumber", wt.DWORD),
            ("nFileSizeHigh", wt.DWORD),
            ("nFileSizeLow", wt.DWORD),
            ("nNumberOfLinks", wt.DWORD),
            ("nFileIndexHigh", wt.DWORD),
            ("nFileIndexLow", wt.DWORD),
        ]

    class _FILE_DISPOSITION_INFO(ctypes.Structure):
        _fields_ = [("DeleteFile", ctypes.c_ubyte)]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.argtypes = [
        wt.LPCWSTR, wt.DWORD, wt.DWORD, wt.LPVOID, wt.DWORD, wt.DWORD, wt.HANDLE,
    ]
    kernel32.CreateFileW.restype = wt.HANDLE
    kernel32.GetFileInformationByHandleEx.argtypes = [wt.HANDLE, wt.DWORD, wt.LPVOID, wt.DWORD]
    kernel32.GetFileInformationByHandleEx.restype = wt.BOOL
    kernel32.GetFileInformationByHandle.argtypes = [wt.HANDLE, wt.LPVOID]
    kernel32.GetFileInformationByHandle.restype = wt.BOOL
    kernel32.GetFinalPathNameByHandleW.argtypes = [wt.HANDLE, wt.LPWSTR, wt.DWORD, wt.DWORD]
    kernel32.GetFinalPathNameByHandleW.restype = wt.DWORD
    kernel32.SetFileInformationByHandle.argtypes = [wt.HANDLE, wt.DWORD, wt.LPVOID, wt.DWORD]
    kernel32.SetFileInformationByHandle.restype = wt.BOOL
    kernel32.CloseHandle.argtypes = [wt.HANDLE]
    kernel32.CloseHandle.restype = wt.BOOL

    invalid_handle = ctypes.c_void_p(-1).value
    dir_flag = 0x00000010

    def _handle_attrs(handle: Any) -> int | None:
        basic = _FILE_BASIC_INFO()
        if not kernel32.GetFileInformationByHandleEx(handle, 0, ctypes.byref(basic), ctypes.sizeof(basic)):
            return None
        return int(basic.FileAttributes)

    def _handle_matches_identity(handle: Any, expected: tuple[int, int]) -> bool:
        # Python 3.12+ populates st_dev from 64-bit FileIdInfo.VolumeSerialNumber;
        # Python 3.11 populates st_dev from 32-bit BY_HANDLE_FILE_INFORMATION.dwVolumeSerialNumber.
        file_id = _FILE_ID_INFO()
        if kernel32.GetFileInformationByHandleEx(handle, 18, ctypes.byref(file_id), ctypes.sizeof(file_id)):
            vol64 = int(file_id.VolumeSerialNumber)
            ino128 = int.from_bytes(bytes(file_id.FileId), "little")
            if (vol64, ino128) == expected:
                return True
        legacy = _BY_HANDLE_FILE_INFORMATION()
        if kernel32.GetFileInformationByHandle(handle, ctypes.byref(legacy)):
            legacy_ino = (int(legacy.nFileIndexHigh) << 32) | int(legacy.nFileIndexLow)
            if (int(legacy.dwVolumeSerialNumber), legacy_ino) == expected:
                return True
        return False

    def _final_path(handle: Any) -> str:
        buf = ctypes.create_unicode_buffer(1024)
        length = int(kernel32.GetFinalPathNameByHandleW(handle, buf, len(buf), 0))
        if length >= len(buf):
            buf = ctypes.create_unicode_buffer(length + 1)
            length = int(kernel32.GetFinalPathNameByHandleW(handle, buf, len(buf), 0))
        return buf.value if length > 0 else ""

    dir_items = list(directories.items())
    if not dir_items or dir_items[-1][0] != child.parent:
        return False
    # Pin directories from the private sessions root down to child.parent without FILE_SHARE_DELETE (0x3)
    # so no directory in the approved subtree or the file itself can be renamed/moved during verification.
    pin_start = next((idx for idx, (path, _) in enumerate(dir_items) if path.name == "sessions"), len(dir_items) - 1)
    pinned_handles: list[tuple[Path, Any, str]] = []
    file_handle = None
    try:
        for path, expected in dir_items[pin_start:]:
            # FILE_LIST_DIRECTORY (0x1) | FILE_READ_ATTRIBUTES (0x80) participates in NTFS share-mode
            # enforcement so omitting FILE_SHARE_DELETE (0x3) blocks concurrent DELETE/rename (error 32).
            dh = kernel32.CreateFileW(os.fsdecode(path), 0x00000081, 0x3, None, 3, 0x02200000, None)
            if dh in (None, 0, invalid_handle):
                return False
            attrs = _handle_attrs(dh)
            if attrs is None or not (attrs & dir_flag) or (attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                kernel32.CloseHandle(dh)
                return False
            if not _handle_matches_identity(dh, expected):
                kernel32.CloseHandle(dh)
                return False
            fp = _final_path(dh)
            if not fp:
                kernel32.CloseHandle(dh)
                return False
            if pinned_handles:
                prev_fp = pinned_handles[-1][2]
                if os.path.normcase(fp) != os.path.normcase(prev_fp.rstrip("\\") + "\\" + path.name):
                    kernel32.CloseHandle(dh)
                    return False
            pinned_handles.append((path, dh, fp))

        # DELETE (0x10000) | FILE_READ_ATTRIBUTES (0x80), share read|write only (0x3),
        # OPEN_EXISTING (3), FILE_FLAG_OPEN_REPARSE_POINT (0x00200000).
        file_handle = kernel32.CreateFileW(os.fsdecode(child), 0x00010000 | 0x00000080, 0x3, None, 3, 0x00200000, None)
        if file_handle in (None, 0, invalid_handle):
            file_handle = None
            return False
        attrs = _handle_attrs(file_handle)
        if attrs is None or (attrs & (dir_flag | stat.FILE_ATTRIBUTE_REPARSE_POINT)):
            return False
        if not _handle_matches_identity(file_handle, identity):
            return False
        file_fp = _final_path(file_handle)
        parent_fp = pinned_handles[-1][2]
        if not file_fp or os.path.normcase(file_fp) != os.path.normcase(parent_fp.rstrip("\\") + "\\" + child.name):
            return False
        if any(_path_identity(path.lstat(), stat.S_ISDIR) != expected for path, expected in dir_items):
            return False
        disp = _FILE_DISPOSITION_INFO(1)
        return bool(kernel32.SetFileInformationByHandle(file_handle, 4, ctypes.byref(disp), ctypes.sizeof(disp)))
    finally:
        # Close file handle first so the disposition delete executes while parent directories remain pinned.
        if file_handle is not None:
            kernel32.CloseHandle(file_handle)
        for _, dh, _ in reversed(pinned_handles):
            kernel32.CloseHandle(dh)


def _unlink_verified_rollout(
    child: Path, identity: tuple[int, int], directories: dict[Path, tuple[int, int]], dir_fd: int | None,
) -> bool:
    """Recheck the file and its full directory chain immediately before deletion."""
    if not identity[1]:
        return False
    if dir_fd is None and os.name == "nt":
        return _unlink_windows_verified_rollout(child, identity, directories)
    if dir_fd is not None:
        info = os.lstat(child.name, dir_fd=dir_fd)
    else:
        info = child.lstat()
    if _path_identity(info, stat.S_ISREG) != identity:
        return False
    if any(_path_identity(path.lstat(), stat.S_ISDIR) != expected for path, expected in directories.items()):
        return False
    if dir_fd is not None:
        # POSIX lacks funlink(fd); unlinkat on the pinned dir_fd is the strongest kernel-supported primitive.
        os.unlink(child.name, dir_fd=dir_fd)
    else:
        child.unlink()
    return True


def _walk_private_rollouts(
    directory: Path, names: re.Pattern[str], directories: dict[Path, tuple[int, int]], *,
    use_dir_fd: bool, parent_fd: int | None = None,
) -> int:
    deleted = 0
    fd = None
    try:
        if use_dir_fd:
            fd = os.open(directory.name if parent_fd is not None else directory,
                         os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
            if _path_identity(os.fstat(fd), stat.S_ISDIR) != directories[directory]:
                return 0
        for name in os.listdir(fd if fd is not None else directory):
            child = directory / name
            try:
                info = os.lstat(name, dir_fd=fd) if fd is not None else child.lstat()
                if (identity := _path_identity(info, stat.S_ISDIR)) is not None:
                    if identity[1] and identity not in directories.values():
                        deleted += _walk_private_rollouts(child, names, {**directories, child: identity},
                                                          use_dir_fd=use_dir_fd, parent_fd=fd)
                elif (child.suffix.lower() == ".jsonl" and names.search(name)
                      and (identity := _path_identity(info, stat.S_ISREG)) is not None):
                    deleted += _unlink_verified_rollout(child, identity, directories, fd)
            except OSError:
                continue
    except OSError:
        pass
    finally:
        if fd is not None:
            os.close(fd)
    return deleted


def delete_private_codex_sessions(
    data_dir: Path, session_ids: Iterable[str], *, home_id: str = "default",
) -> int:
    """Remove matching rollouts only from a verified, non-linked, plugin-owned session tree."""
    ids = {sid.lower() for sid in session_ids if isinstance(sid, str) and _SESSION_UUID_RE.fullmatch(sid)}
    if not ids:
        return 0
    names = re.compile(r"(?<![0-9a-f])(?:" + "|".join(sorted(ids)) + r")(?![0-9a-f])", re.IGNORECASE)
    home = codex_catalog.get_private_codex_home_by_id(data_dir, home_id).absolute()
    sessions = home / "sessions"
    try:
        directories = {}
        for path in (*reversed(sessions.parents), sessions):
            identity = _path_identity(path.lstat(), stat.S_ISDIR)
            if not identity or not identity[1]:
                return 0
            directories[path] = identity
        if not codex_catalog.is_managed_private_codex_home(home):
            return 0
        codex_catalog._read_private_home_receipt(home, home_id)
        if any(codex_catalog._private_home_overlaps(home, personal) for personal in (
            Path.home() / ".codex", get_codex_home(),
            codex_catalog.get_codex_home(codex_catalog.read_install_receipt().get("codexHome")),
        )):
            return 0
        if codex_catalog._private_home_is_protected(data_dir, home_id):
            return 0
    except (OSError, RuntimeError, ValueError):
        return 0

    return _walk_private_rollouts(sessions, names, directories, use_dir_fd=os.name == "posix")


def retention_reference(data: dict[str, Any], fallback: float | None = None) -> float | None:
    for key in ("closed_at", "finished_at", "started_at"):
        value = data.get(key)
        if type(value) in (int, float) and value > 0 and math.isfinite(value):
            return float(value)
    return fallback


def verified_run_directory(runs_dir: Path, run_id: str) -> Path | None:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", run_id) or ".." in run_id:
        return None
    child = runs_dir / run_id
    try:
        if (all(_regular_path(path, stat.S_ISDIR) for path in (runs_dir.parent, runs_dir, child))
                and child.resolve(strict=True) == runs_dir.resolve(strict=True) / run_id):
            return child
    except (OSError, RuntimeError, ValueError):
        pass
    return None


def prune_expired_runs(
    runs_dir: Path,
    data_dir: Path | None = None,
    retention_hours: int = 24,
    active_run_ids: set[str] | None = None,
    pinned_run_ids: set[str] | None = None,
    protected_run_ids: set[str] | None = None,
) -> dict[str, Any]:
    """Account for expired runs before deleting their directories; report private session IDs for cleanup."""
    if data_dir is None:
        ddir = Path(runs_dir)
        rdir = ddir / "runs"
    else:
        rdir = Path(runs_dir)
        ddir = Path(data_dir)
    pruned_ids: list[str] = []
    session_ids: set[str] = set()
    excluded = (active_run_ids or set()) | (pinned_run_ids or set()) | (protected_run_ids or set())
    cutoff = time.time() - max(1, int(retention_hours)) * 3600
    if _regular_path(rdir, stat.S_ISDIR) and _regular_path(ddir, stat.S_ISDIR):
        for child in sorted(rdir.iterdir()):
            if child.name in excluded or verified_run_directory(rdir, child.name) is None:
                continue
            state_path = child / "state.json"
            if not _regular_path(state_path, stat.S_ISREG):
                continue
            try:
                data = json.loads(state_path.read_text(encoding="utf-8"))
                if not isinstance(data, dict) or data.get("status") not in _TERMINAL_STATUSES or data.get("pinned") is True:
                    continue
                if retention_reference(data, state_path.stat().st_mtime) >= cutoff:
                    continue
                data["run_id"] = child.name
                if not data.get("launch_rolled_back"):
                    append_ledger_record(ddir, data)
                shutil.rmtree(child)
            except (OSError, ValueError):
                continue
            pruned_ids.append(child.name)
            if (not data.get("launch_rolled_back") and data.get("codex_home_mode") == "private"
                    and isinstance(data.get("session_id"), str)):
                session_ids.add(data["session_id"])
    return {"pruned": len(pruned_ids), "pruned_run_ids": pruned_ids, "private_session_ids": sorted(session_ids)}


def compute_archive_metrics(runs_dir: Path, runs: list[dict[str, Any]]) -> dict[str, Any]:
    """Count closed non-expired runs and compute total byte size inside `runs_dir`."""
    closed_count = sum(
        1 for r in runs if (r.get("closed") or r.get("closed_at")) and not r.get("expired")
    )
    total_bytes = 0
    rdir = Path(runs_dir)
    if rdir.is_dir():
        for root, _, files in os.walk(rdir):
            for fname in files:
                try:
                    total_bytes += (Path(root) / fname).stat().st_size
                except OSError:
                    pass
    return {
        "archive_24h_count": closed_count,
        "archive_storage_bytes": total_bytes,
    }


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
        started_at = float(run.get("started_at") or 0)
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
    for run in plugin_runs:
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
            s for s in local_res["sessions"] if s["thread_id"] not in plugin_session_ids
        ]

    selected_items: list[dict[str, Any]] = []
    first_pass_numerator = first_pass_denominator = unknown_groups = 0
    user_direct_count = raw_count = 0

    if scope in ("all", "antigravity"):
        # 先在全量谱系中定位首轮，再应用日期、模型和 Provider 筛选。
        first_turns = _first_turns_by_group(merged_plugin_runs)
        for r in merged_plugin_runs:
            ts = float(r.get("started_at") or 0)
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
                    "tokens_used": int(r.get("tokens_used") or 0),
                    "usage": r.get("usage") if isinstance(r.get("usage"), dict) else None,
                    "duration_sec": r.get("duration_sec"),
                    "error": r.get("error"),
                }
            )

    if scope in ("all", "codex_local"):
        for s in local_sessions:
            ts = float(s.get("updated_at") or s.get("created_at") or 0)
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
                    "tokens_used": int(s.get("tokens_used") or 0),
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
            in_t = int(u.get("input_tokens") or 0)
            c_t = int(u.get("cached_input_tokens") or 0)
            out_t = int(u.get("output_tokens") or 0)
            r_t = int(u.get("reasoning_output_tokens") or 0)
            tok = in_t + out_t
        else:
            in_t = c_t = out_t = r_t = 0
            tok = int(item.get("tokens_used") or 0)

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
        round((cached_input_tokens / cache_in_denom) * 100.0, 1) if cache_in_denom > 0 else None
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
                    "cache_hit_rate": round((val["cached_tokens"] / in_sum) * 100.0, 1)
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
