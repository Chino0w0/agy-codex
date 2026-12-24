#!/usr/bin/env python3
"""Loopback-only Agy Codex workbench with authenticated app tool access."""

from __future__ import annotations

import argparse
import atexit
import hashlib
import hmac
import http.client
import json
import math
import os
import re
import secrets
import signal
import stat
import socket
import sys
import tempfile
import threading
import time
import unicodedata
import uuid
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit


SERVER_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = SERVER_DIR.parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import codex_catalog  # noqa: E402
import codex_scope  # noqa: E402
import codex_storage  # noqa: E402
import codex_updater  # noqa: E402
import mcp_server  # noqa: E402
from codex_version import SERVER_VERSION  # noqa: E402

_raw_startup_commit = codex_catalog.read_install_receipt(PLUGIN_ROOT).get("commitSha")
STARTUP_COMMIT = _raw_startup_commit.strip().lower() if isinstance(_raw_startup_commit, str) and _raw_startup_commit.strip() else None
SIDECAR_ALLOWED_TOOLS = frozenset({
    "open_codex_panel", "list_runs", "get_run_events", "get_history", "get_stats",
    "get_workbench_config", "save_workbench_config", "toggle_codex_enabled",
    "toggle_exclude_orchestrator", "toggle_intercept_native_subagents", "preview_resolved_command",
    "run_doctor", "probe_model_connectivity", "start_cli_install", "get_cli_install_status",
    "start_user_task", "send_followup", "retry_run", "get_clone_draft", "close_run",
    "reopen_run", "pin_run", "destroy_run", "get_run_diff_preview", "cancel_run", "force_stop_broker",
    "check_for_updates", "start_plugin_update", "get_update_status",
    "steer_run", "restart_sidecar", "sync_provider_models", "apply_catalog_sync", "start_private_oauth_login", "get_private_oauth_status", "cancel_private_oauth_login", "logout_private_oauth",
})
MAX_TOOL_BODY_BYTES = 256 * 1024
_TITLE_SYNC_TOOLS = frozenset({"list_runs", "get_history", "open_codex_panel"})

READY_FILENAME = "sidecar-ready.json"
CSP = ("default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; "
       "img-src 'self' data:; base-uri 'none'; form-action 'self'")
MAX_JSON_BYTES = 16 * 1024 * 1024
MAX_ID = 256


def _probe_host_mcp_status(*, environment: dict[str, str] | None = None, timeout: float = 0.5) -> dict[str, Any] | None:
    """Probe the Antigravity MCP registry without proxies or non-loopback targets."""
    env = codex_scope.host_environment() if environment is None else environment
    address = codex_scope._loopback_address(str(env.get("ANTIGRAVITY_LS_ADDRESS", "")))
    if not address:
        return None
    headers = {"Content-Type": "application/json"}
    csrf = str(env.get("ANTIGRAVITY_CSRF_TOKEN", ""))
    if csrf:
        headers["x-codeium-csrf-token"] = csrf
    request = urllib.request.Request(
        f"http://{address}/exa.language_server_pb.LanguageServerService/GetMcpServerStates",
        data=b"{}", headers=headers, method="POST",
    )
    try:
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), codex_scope._NoConversationRedirects(),
        )
        with opener.open(request, timeout=min(0.5, max(0.001, float(timeout)))) as response:
            payload = json.loads(response.read(1024 * 1024).decode("utf-8"))
    except (OSError, http.client.HTTPException, ValueError, TypeError, RecursionError):
        return codex_storage.host_mcp_sample()

    states = payload.get("states") if isinstance(payload, dict) else None
    if not isinstance(states, list):
        return codex_storage.host_mcp_sample()
    malformed = False
    for item in states:
        spec = item.get("spec") if isinstance(item, dict) else None
        name = spec.get("serverName") if isinstance(spec, dict) else None
        if not isinstance(name, str) or not name:
            malformed = True
            continue
        if name != codex_storage.HOST_MCP_SERVER_NAME:
            continue
        status = item.get("status")
        error = item.get("error")
        if isinstance(status, dict):
            error = error or status.get("error")
            status = status.get("status") or status.get("code")
        return codex_storage.host_mcp_sample(status, has_error=bool(error))
    # 只有完整、可识别的注册列表才能证明未注册。
    return codex_storage.host_mcp_sample(None if malformed else "MCP_SERVER_STATUS_NOT_REGISTERED")


TEXT_FIELDS = {
    "run_id": MAX_ID, "thread_group_id": MAX_ID, "parent_session_id": MAX_ID,
    "title": 140, "role": 140, "status": 32, "health": 32, "health_reason": 140,
    "model": 128, "effort": 32, "mode": 32, "parent_session_title": 140, "work_digest": 140,
    "active_turn_id": MAX_ID,
    "turn_origin": 16, "transport_state": 32, "forked_from_run_id": MAX_ID,
    "next_action": 32, "backend": 16, "live_phase": 32, "steer_unavailable_reason": 256, "codex_home_mode": 32, "persist_fallback_reason": 256,
}


def _regular_stat(path: Path, matches: Callable[[int], bool]) -> os.stat_result | None:
    try:
        info = path.lstat()
    except OSError:
        return None
    if matches(info.st_mode) and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        return info
    return None


def _read_object(path: Path, limit: int = MAX_JSON_BYTES) -> dict[str, Any]:
    info = _regular_stat(path, stat.S_ISREG)
    if info is None or info.st_size > limit:
        return {}
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        with os.fdopen(os.open(path, flags), "rb") as stream:
            if not os.path.samestat(info, os.fstat(stream.fileno())):
                return {}
            raw = stream.read(limit + 1)
        value = json.loads(raw.decode("utf-8-sig")) if len(raw) <= limit else None
    except (OSError, ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def _ownership_receipt(data_dir: Path) -> Path | None:
    if _regular_stat(data_dir, stat.S_ISDIR) is None:
        return None
    receipt = data_dir / ".agy-codex-data.json"
    marker = _read_object(receipt, 4096)
    created = marker.get("created_at")
    if (marker.get("product") == "agy-codex" and type(marker.get("schema_version")) is int
            and marker["schema_version"] == 1 and isinstance(created, str) and created.endswith("Z")):
        try:
            if datetime.fromisoformat(created[:-1] + "+00:00").tzinfo is not None:
                return receipt
        except ValueError:
            pass
    # 仅本次 capsule 的安装收据可替代数据收据，不因任意 CLI 参数认领目录。
    install_receipt = Path(__file__).resolve().parent.parent / ".agy-codex-install.json"
    installed = _read_object(install_receipt)
    if (installed.get("product") == "agy-codex" and installed.get("uiLayout") == "sidecar-capsule"
            and installed.get("dataDir") == str(data_dir.resolve())):
        return install_receipt
    return None


@contextmanager
def _heartbeat_lock(receipt: Path) -> Iterator[None]:
    # 在既有收据上加锁，不另外创建锁文件，也不读取或改写其内容。
    info = _regular_stat(receipt, stat.S_ISREG)
    if info is None:
        raise OSError("Heartbeat receipt unavailable")
    with receipt.open("rb") as stream:
        fd = stream.fileno()
        if not os.path.samestat(info, os.fstat(fd)):
            raise OSError("Heartbeat receipt changed")
        for attempt in range(5):
            try:
                if os.name == "nt":
                    import msvcrt

                    stream.seek(1 << 24)  # 不阻塞收据正文读取。
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                if attempt == 4:
                    raise
                time.sleep(0.02)
            else:
                break
        yield


class Heartbeat:
    def __init__(self, data_dir: Path, interval: float, ttl: float, *, status_callback: Callable[[dict[str, Any] | None], None] | None = None) -> None:
        self.data_dir = data_dir
        self.path = data_dir / READY_FILENAME
        self.receipt = _ownership_receipt(data_dir)
        self.interval = interval
        self.ttl = ttl
        self.instance_id = str(uuid.uuid4())
        self.data_dir_hash = hashlib.sha256(str(data_dir.resolve()).encode("utf-8")).hexdigest()[:16]
        self.stop = threading.Event()
        self.thread: threading.Thread | None = None
        self.status_callback = status_callback
        self._last_host_status: dict[str, Any] | None = None

    def _sample_host_status(self) -> dict[str, Any] | None:
        # 宿主诊断不影响 Sidecar 启动和心跳。短暂失败时保持上次明确采样的原始时间。
        try:
            sample = codex_storage.validated_host_mcp_status(_probe_host_mcp_status())
        except Exception:
            sample = codex_storage.host_mcp_sample()
        if sample is not None and sample["ready"] is not None:
            self._last_host_status = sample
            return sample
        return codex_storage.validated_host_mcp_status(self._last_host_status) or sample

    def publish(self) -> None:
        if self.receipt is None or _regular_stat(self.data_dir, stat.S_ISDIR) is None:
            return
        temp = None
        host_mcp_status = self._sample_host_status()
        if self.status_callback is not None:
            try:
                self.status_callback(host_mcp_status.copy() if host_mcp_status else None)
            except Exception:
                pass
        try:
            with _heartbeat_lock(self.receipt):
                if _regular_stat(self.data_dir, stat.S_ISDIR) is None:
                    return
                payload = {
                    "product": "agy-codex", "layout": "sidecar-capsule", "instance_id": self.instance_id,
                    "data_dir_hash": self.data_dir_hash, "pid": os.getpid(),
                    "updated_at": time.time(), "ttl_sec": self.ttl,
                }
                if host_mcp_status is not None:
                    payload["host_mcp_status"] = host_mcp_status
                with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", dir=self.data_dir,
                                                 prefix=".sidecar-ready-", suffix=".tmp", delete=False) as stream:
                    temp = Path(stream.name)
                    json.dump(payload, stream)
                    stream.write("\n")
                os.replace(temp, self.path)
                temp = None
        except OSError:
            # 瞬时锁定或卸载不影响只读页面；不记录本地路径或请求数据。
            pass
        finally:
            if temp is not None:
                try:
                    temp.unlink(missing_ok=True)
                except OSError:
                    pass

    def start(self) -> None:
        if self.receipt is None:
            return
        self.publish()
        self.thread = threading.Thread(target=self._refresh, name="sidecar-heartbeat", daemon=True)
        self.thread.start()

    def _refresh(self) -> None:
        while not self.stop.wait(self.interval):
            self.publish()

    def close(self) -> None:
        self.stop.set()
        if self.thread is not None and self.thread.ident is not None:
            self.thread.join()
        if self.receipt is None or _regular_stat(self.data_dir, stat.S_ISDIR) is None:
            return
        try:
            with _heartbeat_lock(self.receipt):
                # 与刷新共用锁，避免旧进程退出时删掉新实例的心跳。
                if (_regular_stat(self.data_dir, stat.S_ISDIR) is not None
                        and _read_object(self.path, 4096).get("instance_id") == self.instance_id):
                    self.path.unlink(missing_ok=True)
        except OSError:
            pass


def _clean_text(value: Any, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    return "".join(c for c in value[:limit] if unicodedata.category(c) not in {"Cc", "Cs"}).strip()


def _snapshot_scrub(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: _snapshot_scrub(item)
            for key, item in value.items()
            if isinstance(key, str) and "prompt" not in key.casefold()
        }
    if isinstance(value, list):
        return [_snapshot_scrub(item) for item in value]
    return value


def _project(state: dict[str, Any], directory_name: str) -> dict[str, Any]:
    # 显式按字段和类型投影，绝不透传任意嵌套值或回退到 prompt/result。
    run: dict[str, Any] = {key: _clean_text(state.get(key), limit) for key, limit in TEXT_FIELDS.items()}
    run["title"] = mcp_server._redact_credentials_text(run["title"])
    run["work_digest"] = mcp_server._redact_credentials_text(run["work_digest"])
    run["run_id"] = run["run_id"] or _clean_text(directory_name, MAX_ID)
    run["thread_group_id"] = run["thread_group_id"] or run["run_id"]
    run["parent_session_id"] = run["parent_session_id"] or "default"
    run["status"] = run["status"] or "unknown"
    run["closed"] = state.get("closed") is True
    run["ephemeral_broker"] = state.get("ephemeral_broker") is True
    for key in ("turn_index", "completed_commands", "control_seq"):
        value = state.get(key)
        run[key] = value if type(value) is int and value >= 0 else None
    for key in ("started_at", "finished_at", "elapsed_sec", "duration_sec"):
        value = state.get(key)
        run[key] = value if type(value) is int or (type(value) is float and math.isfinite(value)) else None
    for key in ("can_steer_live", "can_resume_next_turn", "persist_effective"):
        run[key] = state.get(key) is True
    run["persist_fallback_reason"] = mcp_server._control_text(state.get("persist_fallback_reason"), 256)
    pending = state.get("pending_question")
    run["pending_question"] = mcp_server._pending_question(pending)
    events = state.get("control_events")
    run["control_events"] = [
        {key: value for key, value in item.items() if key != "prompt_preview"}
        for raw in events[:32]
        if (item := mcp_server._control_event(raw))
    ] if isinstance(events, list) else []
    steer_count = state.get("steer_count")
    run["steer_count"] = steer_count if type(steer_count) is int and steer_count >= 0 else 0
    run["live_diff_preview"] = mcp_server._control_text(state.get("live_diff_preview"), 8192)
    plan = state.get("live_plan_preview")
    run["live_plan_preview"] = [{key: mcp_server._control_text(step.get(key), 256) for key in ("step", "status")}
                               for step in (plan[:20] if isinstance(plan, list) else []) if isinstance(step, dict)]
    reverse = state.get("reverse_handoff")
    run["reverse_handoff"] = None
    if isinstance(reverse, dict) and reverse.get("source") in ("observed_git", "model_reported", "unknown"):
        ref = reverse.get("artifact_ref")
        safe_ref = ref if isinstance(ref, str) and re.fullmatch(r"(?:artifact:)?(?:[A-Za-z0-9_-]+/)?artifacts/diff[.]patch", ref) else None
        run["reverse_handoff"] = {"source": reverse["source"], "artifact_ref": safe_ref,
                                  "truncated": reverse.get("truncated") is True,
                                  "stats": mcp_server._control_text(reverse.get("stats"), 512)}
        for key in ("added_lines", "deleted_lines", "file_count"):
            value = reverse.get(key)
            if type(value) is int and value >= 0:
                run["reverse_handoff"][key] = value
        for key in ("observed_files", "model_reported_files"):
            files = reverse.get(key)
            run["reverse_handoff"][key] = [mcp_server._control_text(name, 256) for name in files[:32]
                                            if isinstance(name, str)] if isinstance(files, list) else []
    review = state.get("review_result")
    if isinstance(review, dict) and review.get("verdict") in ("findings", "no_findings", "inconclusive"):
        findings = review.get("findings")
        run["review_result"] = {"kind": "review", "verdict": review["verdict"],
                                "target_changed": review.get("target_changed") is True,
                                "summary": mcp_server._control_text(review.get("summary"), 512),
                                "findings": [{**{key: mcp_server._control_text(item.get(key), 384)
                                                 for key in ("title", "message", "path", "severity")},
                                              "line": item["line"] if type(item.get("line")) is int and item["line"] >= 1 else None}
                                             for item in (findings[:24] if isinstance(findings, list) else []) if isinstance(item, dict)]}
    return _snapshot_scrub(run)


def _control_events_for_run(
    data_dir: Path, run_id: str, group_id: str | None, *, turn_index: int = 1,
) -> tuple[list[dict[str, Any]], int, int]:
    gid = group_id or run_id
    if not isinstance(gid, str) or not mcp_server._RUN_ID_RE.fullmatch(gid):
        return [], 0, 0
    journal = _read_object(data_dir / "broker-control" / f"{gid}.json", 16 * 1024 * 1024)
    control_seq = journal.get("control_seq")
    control_seq = control_seq if type(control_seq) is int and control_seq >= 0 else 0
    filtered: list[dict[str, Any]] = []
    for raw in journal.get("events") if isinstance(journal.get("events"), list) else []:
        if not isinstance(raw, dict):
            continue
        raw_run_id = raw.get("run_id")
        if isinstance(raw_run_id, str) and raw_run_id.strip():
            if raw_run_id != run_id:
                continue
        elif turn_index != 1 and run_id != gid:
            continue
        if event := mcp_server._control_event(raw):
            filtered.append(event)
    steer_count = sum(
        1 for event in filtered if event.get("kind") == "steer" and event.get("disposition") == "accepted"
    )
    return filtered[-32:], steer_count, control_seq


def _iter_runs(data_dir: Path, manager: mcp_server.RunManager | None = None) -> Iterator[dict[str, Any]]:
    runs_dir = data_dir / "runs"
    if _regular_stat(data_dir, stat.S_ISDIR) is None or _regular_stat(runs_dir, stat.S_ISDIR) is None:
        return
    try:
        groups = manager._read_groups() if manager is not None else None
    except (OSError, ValueError, RecursionError):
        groups = {}
    retention_hours = manager._retention_hours() if manager is not None else None
    try:
        for run_dir in runs_dir.iterdir():
            if _regular_stat(run_dir, stat.S_ISDIR) is not None:
                state = _read_object(run_dir / "state.json")
                if state:
                    try:
                        if manager is not None and state.get("backend") == "broker":
                            try:
                                state = manager._get_summary(
                                    run_dir.name, groups=groups, retention_hours=retention_hours,
                                )
                            except (OSError, ValueError):
                                pass
                        turn_index = state.get("turn_index") if type(state.get("turn_index")) is int else 1
                        if manager is not None:
                            events, steer_count, control_seq = manager._control_events_for_run(
                                run_dir.name, state.get("thread_group_id"), turn_index=turn_index,
                            )
                        else:
                            events, steer_count, control_seq = _control_events_for_run(
                                data_dir, run_dir.name, state.get("thread_group_id"), turn_index=turn_index,
                            )
                        state["control_events"] = events
                        state["steer_count"] = steer_count
                        if type(state.get("control_seq")) is not int or control_seq > state["control_seq"]:
                            state["control_seq"] = control_seq
                        yield _project(state, run_dir.name)
                    except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
                        continue  # 单条损坏快照不影响其余任务。
    except OSError:
        return


def _has_title_sync_env() -> bool:
    return all(codex_scope.host_environment().values())


def snapshot(data_dir: Path, parent_session_id: str | None, include_closed: bool, *,
             manager: mcp_server.RunManager | None = None,
             host_mcp_status: dict[str, Any] | None = None) -> dict[str, Any]:
    runs = list(_iter_runs(data_dir, manager))
    candidates = sorted({cid for run in runs if (cid := codex_scope._valid_conversation_id(run["parent_session_id"]))})
    if explicit := codex_scope._valid_conversation_id(parent_session_id):
        candidates.insert(0, explicit)
    cached_titles = codex_scope.sync_conversation_titles(data_dir, candidates, timeout=0.4)
    scope_meta = codex_scope.read_active_scope_meta(data_dir)
    sessions: dict[str, tuple[float, str, str | None]] = {}
    grouped: dict[str, list[dict[str, Any]]] = {}
    for run in runs:
        session = run["parent_session_id"]
        if parent_session_id is not None and session != parent_session_id:
            continue
        if cached_title := cached_titles.get(session):
            run["parent_session_title"] = cached_title
        title = run["parent_session_title"] or session
        project_name = scope_meta["workspace"] if session == scope_meta["conversation_id"] else None
        started_at = run["started_at"] if run["started_at"] is not None else -math.inf
        if session not in sessions:
            sessions[session] = (started_at, title, project_name)
        else:
            prev_ts, prev_title, prev_proj = sessions[session]
            if started_at > prev_ts:
                sessions[session] = (started_at, title, project_name or prev_proj)
            elif not prev_proj and project_name:
                sessions[session] = (prev_ts, prev_title, project_name)
        if include_closed or not run["closed"]:
            grouped.setdefault(run["thread_group_id"], []).append(run)
    groups = []
    for group_id, turns in grouped.items():
        turns.sort(key=lambda run: (run["turn_index"] or 0, run["started_at"] or 0, run["run_id"]))
        first, latest = turns[0], turns[-1]
        groups.append({
            "thread_group_id": group_id, "title": first["title"] or latest["title"] or group_id,
            "turn_count": len(turns), "status": latest["status"], "latest_summary": latest["work_digest"],
            "turns": turns,
        })
    groups.sort(key=lambda group: (group["turns"][-1]["started_at"] or 0, group["thread_group_id"]), reverse=True)
    local = codex_updater.read_local_install_info(PLUGIN_ROOT)
    session_list = []
    for key, (_, title, proj) in sorted(sessions.items()):
        entry: dict[str, Any] = {"id": key, "title": title}
        if proj:
            entry["project_name"] = proj
        session_list.append(entry)
    payload = {
        "groups": groups, "sessions": session_list,
        "server_version": SERVER_VERSION, "server_commit": STARTUP_COMMIT,
        "disk_version": local.get("current_version"), "disk_commit": local.get("current_commit"),
        "host_mcp_status": codex_storage.validated_host_mcp_status(host_mcp_status),
    }
    if manager is not None and (mismatch := getattr(manager, "broker_version_mismatch_info", lambda: None)()):
        payload["broker_version_mismatch"] = mismatch
    return payload


def _query(raw: str) -> dict[str, list[str]]:
    if re.search(r"%(?![a-fA-F0-9]{2})", raw):
        raise ValueError("Invalid percent encoding")
    return parse_qs(raw, keep_blank_values=True, strict_parsing=True, errors="strict", max_num_fields=12)


def _snapshot_filters(query: str) -> tuple[str | None, bool]:
    if len(query) > 4096:
        raise ValueError("Invalid snapshot query")
    args = _query(query)
    if args.keys() - {"parent_session_id", "include_closed"} or any(len(values) != 1 for values in args.values()):
        raise ValueError("Invalid snapshot query")
    parent = args.get("parent_session_id", [None])[0]
    closed = args.get("include_closed", ["0"])[0]
    if (parent is not None and (not parent or len(parent) > MAX_ID or any(
        unicodedata.category(c) in {"Cc", "Cs"} for c in parent
    ))) or closed not in {"0", "1"}:
        raise ValueError("Invalid snapshot query")
    return parent, closed == "1"


def _normalize_origin(raw: str | None) -> tuple[str, str, int] | None:
    """Normalize an HTTP(S) Origin into (scheme, host, effective_port), rejecting malformed or non-origin values."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text or text.lower() == "null":
        return None
    try:
        parsed = urlsplit(text)
        port = parsed.port
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if (
        scheme not in {"http", "https"}
        or not host
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        return None
    effective_port = port if port is not None else (80 if scheme == "http" else 443)
    if not (1 <= effective_port <= 65535):
        return None
    return scheme, host, effective_port


def _configured_allowed_origins() -> frozenset[tuple[str, str, int]]:
    """Read optional host-configured trusted external origins from startup environment."""
    raw = ",".join(
        part
        for key in ("ANTIGRAVITY_SIDECAR_ALLOWED_ORIGINS", "ANTIGRAVITY_SIDECAR_ORIGIN")
        if (part := os.environ.get(key, "").strip())
    )
    allowed: set[tuple[str, str, int]] = set()
    for item in raw.split(","):
        normalized = _normalize_origin(item)
        if normalized is not None:
            allowed.add(normalized)
    return frozenset(allowed)


class SidecarHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = os.name != "nt"

    def server_bind(self) -> None:
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def __init__(self, port: int, token: str, data_dir: Path, *, broker: Any = None) -> None:
        self.data_dir = data_dir
        self.host_mcp_status: dict[str, Any] | None = None
        self.token = token.encode("utf-8", errors="surrogateescape")
        self.extra_allowed_origins = _configured_allowed_origins()
        super().__init__(("127.0.0.1", port), Handler)
        actual_port = self.server_address[1]
        self.session = hmac.new(f"agy-codex-sidecar-session-v1:{actual_port}".encode("ascii"), self.token, hashlib.sha256).hexdigest()
        self.requested_exit_code = 0
        self.stopped = threading.Event()
        self._restart_lock = threading.Lock()
        self._restart_scheduled = False
        self.manager = mcp_server.RunManager(data_dir, claim_storage=_ownership_receipt(data_dir) is not None,
                                             broker=broker)
        self.mcp_server = mcp_server.McpServer(self.manager)
        self.manager.attach_ui()
        self._title_sync_worker = threading.Lock()
        if _has_title_sync_env():
            self._sync_titles_in_background()

    def schedule_restart(self, *, delay_sec: float = 0.15, exit_code: int = 75) -> bool:
        def restart() -> None:
            # 留出返回 HTTP 回执的时间，关闭和清理只由主线程执行。
            if not self.stopped.wait(delay_sec):
                self.requested_exit_code = exit_code
                self.stopped.set()

        with self._restart_lock:
            if self._restart_scheduled or self.stopped.is_set():
                return False
            threading.Thread(target=restart, name="agy-codex-sidecar-restart", daemon=True).start()
            self._restart_scheduled = True
        return True

    def _sync_titles_in_background(self, conversation_ids: tuple[str, ...] = ()) -> None:
        if not self._title_sync_worker.acquire(blocking=False):
            return

        def sync() -> None:
            try:
                codex_scope.sync_conversation_titles(self.data_dir, conversation_ids, timeout=0.4)
            except Exception:
                pass
            finally:
                self._title_sync_worker.release()

        try:
            threading.Thread(target=sync, name="agy-codex-title-sync", daemon=True).start()
        except Exception:
            self._title_sync_worker.release()

    def server_close(self) -> None:
        try:
            if getattr(self, "manager", None) is not None:
                self.manager.detach_ui()
        finally:
            super().server_close()

    def handle_error(self, request: Any, client_address: Any) -> None:
        # 基类会输出异常栈；请求异常不应进入日志。
        pass


class Handler(BaseHTTPRequestHandler):
    server: SidecarHTTPServer
    timeout = 5

    def log_message(self, format: str, *args: Any) -> None:
        # 不输出 request line、URL 或 header，包括语法异常及未授权请求。
        pass

    def end_headers(self) -> None:
        for name, value in (
            ("Cache-Control", "no-store"), ("Pragma", "no-cache"), ("Referrer-Policy", "no-referrer"),
            ("X-Content-Type-Options", "nosniff"), ("Content-Security-Policy", CSP),
        ):
            self.send_header(name, value)
        super().end_headers()

    def _respond(self, status: int, body: bytes, content_type: str = "text/plain; charset=utf-8", **headers: str) -> None:
        # 即使请求省略版本或解析提前失败，也不能绕过安全响应头。
        if self.request_version == "HTTP/0.9":
            self.request_version = "HTTP/1.0"
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        if body and self.command != "HEAD":
            self.wfile.write(body)

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        # 标准实现可能把请求方法或协议片段插入错误响应。
        self._respond(code, f"{HTTPStatus(code).phrase}\n".encode("ascii"))

    def __getattr__(self, name: str) -> Any:
        if name.startswith("do_"):
            return self._method_not_allowed
        raise AttributeError(name)

    def _method_not_allowed(self) -> None:
        self._respond(405, b"Method Not Allowed\n", Allow="GET, POST")

    def _matches_token(self, value: str | None, *, header: bool = False) -> bool:
        if value is None:
            return False
        normalized = hmac.compare_digest(value.encode("utf-8", errors="surrogateescape"), self.server.token)
        # HTTP 头由标准库以 ISO-8859-1 解码，同时接受原始 UTF-8 线缆表示。
        return (hmac.compare_digest(value.encode("latin-1"), self.server.token) or normalized) if header else normalized

    def _authenticated(self) -> bool:
        def matches(value: str | None) -> bool:
            return self._matches_token(value, header=True) or (
                value is not None and hmac.compare_digest(value.encode("utf-8"), self.server.session.encode("ascii"))
            )

        if matches(self.headers.get("x-sidecar-token")):
            return True
        scheme, _, bearer = self.headers.get("Authorization", "").partition(" ")
        return scheme.lower() == "bearer" and matches(bearer)

    def do_GET(self) -> None:
        # 使用原始 request-target，避免标准库将 // 前缀规范化成合法路由。
        path, _, query = self.requestline.split()[1].partition("?")
        if path == "/":
            if query:
                try:
                    tokens = _query(query).get("token", [])
                except ValueError:
                    tokens = []
                if len(tokens) == 1 and self._matches_token(tokens[0]):
                    self._respond(302, b"", Location=f"/#sid={self.server.session}")
                else:
                    self.send_error(401)
            else:
                self._respond(200, _workbench_html().encode("utf-8"), "text/html; charset=utf-8")
        elif not self._authenticated():
            self.send_error(401)
        elif path == "/healthz":
            self._respond(200, b"OK\n")
        elif path == "/api/snapshot":
            try:
                filters = _snapshot_filters(query)
            except ValueError:
                self.send_error(400)
                return
            data = json.dumps(snapshot(self.server.data_dir, *filters, manager=self.server.manager, host_mcp_status=self.server.host_mcp_status), ensure_ascii=False, allow_nan=False)
            self._respond(200, data.encode("utf-8"), "application/json; charset=utf-8")
        else:
            self.send_error(404)


    def _origin_rejection_reason(self) -> str | None:
        """Defense-in-depth browser origin check for Bearer-authenticated /api/tool requests.

        Primary auth is a 256-bit per-boot Bearer/x-sidecar-token credential (no cookies,
        no CORS ACAO headers, OPTIONS -> 405, Content-Type: application/json required).
        Antigravity hosts sidecar panes via direct loopback, a local host proxy (e.g. plugin://
        or another loopback port), or a remote per-sidecar gateway.
        """
        fetch_sites = self.headers.get_all("Sec-Fetch-Site")
        site = ""
        if fetch_sites:
            if len(fetch_sites) != 1:
                return "origin_cross_site"
            site = fetch_sites[0].strip().lower()
            if site not in {"same-origin", "none"}:
                return "origin_cross_site"

        origins = self.headers.get_all("Origin")
        if not origins:
            return None
        if len(origins) != 1:
            return "origin_malformed"
        raw_origin = origins[0].strip()
        if not raw_origin:
            return "origin_malformed"
        if raw_origin.lower() == "null":
            # Unregistered Electron custom schemes (e.g. plugin://) can emit Origin: null on same-origin fetch.
            return None

        scheme_prefix, sep, rest = raw_origin.partition("://")
        if sep and scheme_prefix.lower() not in {"http", "https"}:
            lower_scheme = scheme_prefix.lower()
            if (
                lower_scheme not in {"file", "data", "javascript", "blob", "about", "ftp"}
                and re.fullmatch(r"[a-z][a-z0-9+.-]{0,31}", lower_scheme)
                and rest
                and not any(ch in rest for ch in " \t\r\n/?#@")
            ):
                return None
            return "origin_malformed"

        normalized = _normalize_origin(raw_origin)
        if normalized is None:
            return "origin_malformed"
        scheme, host, _port = normalized
        if scheme == "http" and host in {"127.0.0.1", "localhost", "::1"}:
            return None
        if normalized in self.server.extra_allowed_origins:
            return None
        if site == "same-origin":
            return None
        return "origin_untrusted"

    def do_POST(self) -> None:
        if self.requestline.split()[1] != "/api/tool":
            self._method_not_allowed()
            return
        if not self._authenticated():
            self.send_error(401)
            return
        if reason := self._origin_rejection_reason():
            self._respond(403, f"Forbidden: {reason}\n".encode("ascii"))
            return
        content_types = self.headers.get_all("Content-Type", [])
        if len(content_types) != 1 or content_types[0].partition(";")[0].strip().lower() != "application/json":
            self.send_error(415)
            return
        lengths = self.headers.get_all("Content-Length", [])
        if self.headers.get("Transfer-Encoding") is not None or len(lengths) != 1 or not re.fullmatch(r"[0-9]+", lengths[0]):
            self.send_error(400)
            return
        digits = lengths[0].lstrip("0") or "0"
        if len(digits) > len(str(MAX_TOOL_BODY_BYTES)) or int(digits) > MAX_TOOL_BODY_BYTES:
            self.send_error(413)
            return
        try:
            length = int(digits)
            raw = self.rfile.read(length)
            if len(raw) != length:
                raise ValueError("Incomplete body")
            body = json.loads(raw.decode("utf-8"), parse_constant=codex_catalog._reject_json_constant)
            if not isinstance(body, dict):
                raise ValueError("Expected a JSON object")
        except (OSError, ValueError, RecursionError):
            self.send_error(400)
            return
        tool = body.get("name")
        if not isinstance(tool, str) or tool not in SIDECAR_ALLOWED_TOOLS:
            self._respond(403, b"Forbidden: tool_not_allowed\n")
            return
        try:
            arguments = body.get("arguments", {})
            if not isinstance(arguments, dict):
                raise ValueError("'arguments' must be an object.")
            if tool == "restart_sidecar":
                if arguments:
                    raise ValueError("restart_sidecar arguments must be empty.")
                scheduled = self.server.schedule_restart()
                result = {"isError": False, "content": [{"type": "text", "text": "Sidecar workbench restart scheduled."}], "structuredContent": {"ok": True, "restarting": scheduled, "exit_code": 75}}
                self._respond(200, json.dumps(result).encode("ascii"), "application/json; charset=utf-8")
                return
            sync_titles = tool in _TITLE_SYNC_TOOLS
            host_available = sync_titles and _has_title_sync_env()
            candidates: tuple[str, ...] = ()
            cached_titles: dict[str, str] = {}
            if host_available:
                active_id = codex_scope.read_active_scope(self.server.data_dir)[0]
                candidates = tuple(dict.fromkeys(
                    cid for value in (arguments.get("parent_session_id"), arguments.get("conversation_id"), active_id)
                    if (cid := codex_scope._valid_conversation_id(value))
                ))
                cached_titles = codex_scope.read_cached_titles(self.server.data_dir)
                if codex_scope.title_sync_needed(self.server.data_dir, candidates):
                    self.server._sync_titles_in_background(candidates)
            result = self.server.mcp_server._call_tool(tool, arguments, trusted_ui=True)
            if tool in {"open_codex_panel", "list_runs", "get_workbench_config"} and not result.get("isError"):
                structured = result.get("structuredContent")
                if isinstance(structured, dict):
                    structured["host_mcp_status"] = codex_storage.validated_host_mcp_status(self.server.host_mcp_status)
            if host_available and not result.get("isError"):
                payload = result["structuredContent"]
                missing = dict.fromkeys(
                    cid for field in ("active_sessions", "sessions") for session in payload.get(field, ())
                    if (cid := codex_scope._valid_conversation_id(session.get("session_id")))
                    and cid not in cached_titles and cid not in candidates
                )
                if missing:
                    self.server._sync_titles_in_background(tuple(missing)[:6])
        except Exception as exc:
            error = str(exc)
            result = {"isError": True, "content": [{"type": "text", "text": error}],
                      "structuredContent": {"error": error}}
        self._respond(200, json.dumps(result).encode("ascii"), "application/json; charset=utf-8")


def _workbench_html() -> str:
    try:
        html = (PLUGIN_ROOT / "assets" / "app.html").read_text(encoding="utf-8")
    except FileNotFoundError:
        html = HTML
    marker = '<meta name="agy-codex-surface" content="sidecar">'
    if head_end := re.search(r"</head\s*>", html, re.IGNORECASE):
        return html[:head_end.start()] + marker + "\n" + html[head_end.start():]
    return marker + "\n" + html


HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Agy Codex</title>
<style>
:root{color-scheme:dark;--bg:#10141b;--panel:#171d27;--line:#2e3949;--text:#e8eef7;--muted:#a7b4c6;--accent:#85e1bd}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:14px/1.55 system-ui,sans-serif}
main{max-width:820px;margin:auto;padding:clamp(16px,4vw,36px)}header{border-bottom:1px solid var(--line);padding-bottom:18px}
.kicker{color:var(--accent);font-size:12px;letter-spacing:.12em}h1{margin:4px 0;font-size:clamp(25px,5vw,36px)}
p{margin:6px 0;color:var(--muted)}.controls{display:flex;align-items:center;flex-wrap:wrap;gap:10px;margin:20px 0 10px}
.controls label{display:flex;gap:6px;align-items:center}select,button{max-width:100%;background:var(--panel);color:var(--text);border:1px solid var(--line);border-radius:7px;padding:6px 9px;font:inherit}
button{cursor:pointer}button:hover,summary:hover{color:var(--accent)}:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
#notice{margin-bottom:12px;min-height:1.5em}details{border:1px solid var(--line);border-radius:9px;background:var(--panel);margin-bottom:9px;overflow-wrap:anywhere}
summary{cursor:pointer;padding:10px 12px}.digest{display:block;margin:6px 0;color:var(--muted)}.meta{color:var(--muted);font-size:12px;margin-left:8px}
ol{margin:0 12px 10px;padding:0;list-style:none}li{border-top:1px solid var(--line);padding:8px 2px}li p{margin:2px 0}
</style>
</head>
<body><main>
<header><div class="kicker">只读监控</div><h1>Agy Codex</h1>
<p>停止任务、回复、新建直连对话与修改配置请打开左侧「插件 -> Agy Codex」完整工作台。</p></header>
<div class="controls">
<label>会话 <select id="scope"><option value="">全部会话</option></select></label>
<label><input type="checkbox" id="closed">包含已关闭轮次</label>
<button type="button" id="refresh">刷新</button>
</div>
<p id="notice" role="status">正在读取快照...</p><section id="groups" aria-label="任务组"></section>
</main>
<script>
'use strict';
const sidKey='agy_codex_sidecar_sid';
const incoming=/^#sid=([a-f0-9]{64})$/.exec(location.hash);
let sid=incoming?.[1]||null;
if(location.hash)history.replaceState(null,'','/');
try{
  if(sid)sessionStorage.setItem(sidKey,sid);
  else sid=sessionStorage.getItem(sidKey);
}catch(e){/* 受限容器禁用储存时，当前页面仍可用。 */}
const scope=document.getElementById('scope'), closed=document.getElementById('closed');
const groups=document.getElementById('groups'), notice=document.getElementById('notice');
const statusLabels={running:'运行中',queued:'排队中',done:'已完成',failed:'失败',error:'错误',cancelled:'已取消',timeout:'已超时',unknown:'未知'};
const statusText=(status)=>Object.hasOwn(statusLabels,status)?statusLabels[status]:status;
const el=(tag,text,klass)=>{const node=document.createElement(tag);node.textContent=text;if(klass)node.className=klass;return node;};
const sessionLabel=(s)=>{const title=(s.title||s.id||'默认会话').trim();const proj=(s.project_name||'').trim();const prefix=proj||'Conversation';if(proj&&title.toLowerCase()===proj.toLowerCase())return title;if(title.toLowerCase().startsWith(`${prefix.toLowerCase()} / `))return title;return `${prefix} / ${title}`;};
let generation=0;
function render(data){
  if(!scope.value){
    scope.replaceChildren(new Option('全部会话',''),...data.sessions.map(s=>new Option(sessionLabel(s),s.id)));
  }
  const expanded=new Set(Array.from(groups.querySelectorAll('details[open]'),n=>n.dataset.group));
  const fragment=document.createDocumentFragment();
  for(const group of data.groups){
    const detail=el('details','');detail.dataset.group=group.thread_group_id;detail.open=expanded.has(group.thread_group_id);
    const title=el('summary','');title.append(el('strong',group.title),el('span',`${statusText(group.status)} / ${group.turn_count} 轮`,'meta'));
    if(group.latest_summary)title.append(el('span',group.latest_summary,'digest'));
    const turns=el('ol','');
    group.turns.forEach((turn,i)=>{
      const row=el('li','');row.append(el('strong',`第 ${turn.turn_index ?? i+1} 轮: ${turn.title||turn.run_id}`));
      row.append(el('p',[statusText(turn.status),turn.role,turn.model,turn.effort,turn.closed?'已关闭':''].filter(Boolean).join(' / ')));
      if(turn.work_digest)row.append(el('p',turn.work_digest));turns.append(row);
    });
    detail.append(title,turns);fragment.append(detail);
  }
  groups.replaceChildren(fragment);
  notice.textContent=data.groups.length?`${data.groups.length} 个任务组 / ${new Date().toLocaleTimeString()} 更新`:'当前范围没有任务。';
}
async function refresh(){
  if(document.hidden||refreshTimer===null)return;
  const ticket=++generation;
  const params=new URLSearchParams({include_closed:closed.checked?'1':'0'});
  if(scope.value)params.set('parent_session_id',scope.value);
  try{
    const headers=sid?{Authorization:`Bearer ${sid}`}:{ };
    const response=await fetch(`/api/snapshot?${params}`,{cache:'no-store',credentials:'omit',headers});
    if(response.status===401){
      clearInterval(refreshTimer);refreshTimer=null;++generation;
      groups.replaceChildren();notice.textContent='认证已失效，请从 Antigravity 重新打开 Sidecar。';
      return;
    }
    if(!response.ok)throw new Error('snapshot');
    const data=await response.json();if(ticket===generation)render(data);
  }catch(e){if(ticket===generation)notice.textContent='无法读取快照，请刷新或重新打开胶囊。';}
}
scope.addEventListener('change',refresh);closed.addEventListener('change',refresh);
document.getElementById('refresh').addEventListener('click',refresh);
let refreshTimer=setInterval(refresh,10000);
document.addEventListener('visibilitychange',refresh);
refresh();
</script>
</body></html>
"""


def _host_port() -> int | None:
    raw = os.environ.get("ANTIGRAVITY_SIDECAR_WEB_PORT", "").lstrip("0")
    if re.fullmatch(r"[0-9]{1,5}", raw):
        port = int(raw)
        if 1 <= port <= 65535:
            return port
    return None


def _positive_seconds(value: str) -> float:
    try:
        seconds = float(value)
    except ValueError:
        seconds = 0
    if not math.isfinite(seconds) or not 0 < seconds <= threading.TIMEOUT_MAX:
        raise argparse.ArgumentTypeError("must be a positive number of seconds")
    return seconds


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the interactive Agy Codex Sidecar workbench.")
    parser.add_argument("--data-dir", help="Absolute plugin data directory (or AGY_CODEX_DATA_DIR).")
    parser.add_argument("--heartbeat-interval", type=_positive_seconds, default=10)
    parser.add_argument("--heartbeat-ttl", type=_positive_seconds, default=30)
    args = parser.parse_args(argv)
    port, token = _host_port(), os.environ.pop("ANTIGRAVITY_SIDECAR_UI_TOKEN", None)
    codex_scope.capture_host_environment()
    if port is None or not token:
        print("Agy Codex sidecar: missing or invalid host web port or UI token; not starting.", file=sys.stderr)
        return 0
    raw_data_dir = codex_storage.bound_data_dir(args.data_dir)
    if not raw_data_dir or not Path(raw_data_dir).is_absolute():
        parser.error("--data-dir or AGY_CODEX_DATA_DIR must be an absolute path")
    data_dir = Path(raw_data_dir)
    try:
        server = SidecarHTTPServer(port, token, data_dir)
    except OSError:
        print("Agy Codex sidecar: could not bind the host web port on loopback.", file=sys.stderr)
        return 1
    with server:
        def request_exit(_signum: int, _frame: Any) -> None:
            server.stopped.set()

        previous = {sig: signal.signal(sig, request_exit) for sig in (signal.SIGINT, signal.SIGTERM)}
        heartbeat = Heartbeat(data_dir, args.heartbeat_interval, args.heartbeat_ttl, status_callback=lambda status: setattr(server, "host_mcp_status", status))
        atexit.register(heartbeat.close)
        try:
            heartbeat.start()
            server.timeout = 0.25
            while not server.stopped.is_set():
                server.handle_request()
        finally:
            try:
                server.manager.shutdown()
            finally:
                heartbeat.close()
                atexit.unregister(heartbeat.close)
                for sig, handler in previous.items():
                    signal.signal(sig, handler)
    return server.requested_exit_code


if __name__ == "__main__":
    raise SystemExit(main())
