"""Normalization helpers for RuntimeBroker app-server telemetry.

This module owns protocol-shape compatibility and presentation-safe event
construction; broker lifecycle and persistence remain in ``runtime_broker``.
"""
from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from typing import Any

import codex_run
from codex_app_server_client import redact_diagnostic_text
from codex_pulse import _brief

_USAGE_KEYS = {
    "input_tokens": ("input_tokens", "inputTokens"),
    "cached_input_tokens": ("cached_input_tokens", "cachedInputTokens"),
    "output_tokens": ("output_tokens", "outputTokens"),
    "reasoning_output_tokens": ("reasoning_output_tokens", "reasoningOutputTokens"),
    "total_tokens": ("total_tokens", "totalTokens"),
}


def normalize_usage_dict(obj: Any) -> dict[str, int] | None:
    """Return non-negative integer token counters from either naming style."""
    if not isinstance(obj, Mapping):
        return None
    result: dict[str, int] = {}
    for name, aliases in _USAGE_KEYS.items():
        for key in aliases:
            value = obj.get(key)
            if type(value) is int and value >= 0:
                result[name] = value
                break
    return result or None


def normalize_token_usage_notification(method: str, params: Mapping[str, Any]) -> dict[str, Any] | None:
    """Normalize legacy and current token usage notification payloads."""
    if method == "thread/tokenUsage/updated":
        source = params.get("tokenUsage") or params.get("token_usage") or params
    elif method == "codex/event/token_count":
        payload = params.get("payload")
        info = payload.get("info") if isinstance(payload, Mapping) else None
        source = params.get("info") or info or params.get("tokenUsage") or params
    else:
        return None
    if not isinstance(source, Mapping):
        return None
    last = normalize_usage_dict(
        source.get("last")
        or source.get("lastUsage")
        or source.get("last_usage")
        or source.get("last_token_usage")
        or source.get("lastTokenUsage")
    )
    total = normalize_usage_dict(
        source.get("total")
        or source.get("totalUsage")
        or source.get("total_usage")
        or source.get("total_token_usage")
        or source.get("totalTokenUsage")
    )
    if last is None and total is None:
        direct = normalize_usage_dict(source)
        total = direct
    window = None
    for key in ("model_context_window", "modelContextWindow", "context_window", "contextWindow"):
        value = source.get(key)
        if type(value) is int and value > 0:
            window = value
            break
    result = {"last": last, "total": total, "model_context_window": window}
    return result if any(value is not None for value in result.values()) else None


def normalize_item_status(raw_status: Any, *, started: bool) -> str:
    """Normalize app-server item status spellings for durable event handling."""
    cleaned = str(raw_status or "").strip()
    if started or cleaned.lower() in ("in_progress", "inprogress", "running"):
        return "in_progress"
    return cleaned or "completed"


def _text(item: Mapping[str, Any]) -> str:
    value = item.get("text")
    return value if isinstance(value, str) else ""


def shell_command(item: Mapping[str, Any]) -> str:
    """Decode the full command for matching; do not retain it in telemetry."""
    command = item.get("command", item.get("cmd", ""))
    if isinstance(command, (list, tuple)):
        return " ".join(str(part) for part in command)
    return command if isinstance(command, str) else ""


def normalize_plan(params: Mapping[str, Any], *, env_secrets: Sequence[str] = ()) -> tuple[list[dict[str, str]], str]:
    """Keep the Sidecar preview and one current step, never the raw plan payload."""
    raw = params.get("plan")
    plan = []
    for row in raw[:20] if isinstance(raw, list) else ():
        if isinstance(row, Mapping):
            step = _brief(row.get("step"), 256, env_secrets)
            if step:
                plan.append({"step": step, "status": _brief(row.get("status"), 32, env_secrets)})
    # 已完成的旧步骤不应盖住当前动作；没有进行中步骤时，优先下一步。
    current = next((row["step"] for row in plan if row["status"] in ("inProgress", "in_progress", "running")), None)
    if not current:
        current = next((row["step"] for row in plan if row["status"] != "completed"), None)
    fallback = raw if isinstance(raw, str) else params.get("explanation")
    return plan, current or (plan[-1]["step"] if plan else _brief(fallback, 160, env_secrets))


def normalize_broker_item_event(method: str, item: Mapping[str, Any], *, env_secrets: Sequence[str] = (), ts: float | None = None) -> dict[str, Any] | None:
    """Normalize command, MCP, file-change, commentary, and reasoning items."""
    if method not in ("item/started", "item/completed") or not isinstance(item, Mapping):
        return None
    stamp = time.time() if ts is None else ts
    item_id = str(item.get("id") or "")
    raw_type = str(item.get("type") or "")
    kind = raw_type.lower().replace("_", "")
    started = method == "item/started"
    status = normalize_item_status(item.get("status"), started=started)
    if kind == "commandexecution":
        command = shell_command(item)
        display = codex_run.strip_shell_wrapper(command)
        command, display = _brief(command, 240, env_secrets), _brief(display, 240, env_secrets)
        output = item.get("aggregatedOutput", item.get("aggregated_output", item.get("output", "")))
        output = _brief(output, 4000, env_secrets) if not started else ""
        code = item.get("exitCode", item.get("exit_code"))
        event = {"kind": "command", "item_id": item_id, "command": command, "display_command": display,
                 "status": status, "exit_code": code if not started and type(code) is int else None,
                 "output": output, "ts": stamp}
        return {"event_kind": "command", "counts_as_command": True, "item_id": item_id, "started": started,
                "in_flight_command": display if started else None, "event": event}
    if kind == "mcptoolcall":
        event, observed_model, observed_effort = codex_run.extract_mcp_tool_call_event(dict(item))
        event["status"] = status
        for key in ("command", "display_command", "output"):
            event[key] = _brief(event.get(key), 4000 if key == "output" else 240, env_secrets)
        if started:
            event["exit_code"] = None
            event["output"] = ""
        event["ts"] = stamp
        # 保留时间线的 command 形状和计数，但脉搏不能把工具错误当成 shell 非零退出。
        return {"event_kind": "tool", "counts_as_command": True, "item_id": item_id, "started": started,
                "in_flight_command": event.get("display_command") if started else None, "event": event,
                "observed_model": observed_model, "observed_effort": observed_effort}
    if kind == "filechange":
        changes = []
        for change in item.get("changes") or ():
            if isinstance(change, Mapping):
                path = change.get("path", change.get("file", ""))
                changes.append({"path": redact_diagnostic_text(path if isinstance(path, str) else "", env_secrets, limit=240), "kind": change.get("kind")})
        return {"event_kind": "file_change", "counts_as_command": False, "item_id": item_id, "started": started,
                "in_flight_command": None, "event": {"kind": "file_change", "item_id": item_id, "status": status, "changes": changes, "ts": stamp}}
    if kind in ("agentmessage", "commentary", "plan") and not started:
        # 最终答复由 Broker 私有缓冲交给 turn/completed，不进入运行中的时间线或脉搏。
        if str(item.get("phase") or "").lower().replace("_", "") == "finalanswer":
            return None
        text = _text(item)
        if text.strip() and not codex_run.is_structured_handoff_text(text):
            return {"event_kind": "plan" if kind == "plan" else "commentary", "counts_as_command": False,
                    "item_id": item_id, "started": False,
                    "in_flight_command": None, "event": {"kind": "commentary", "item_id": item_id,
                                                        "text": _brief(text, 2000, env_secrets), "ts": stamp}}
    if kind == "reasoning":
        return {"event_kind": "phase", "phase": "thinking", "counts_as_command": False, "item_id": item_id,
                "started": started, "in_flight_command": None, "event": None}
    return None


def compute_live_phase(status: str, *, in_flight_command: str | None = None, completed_commands: int = 0, saw_reasoning: bool = False, saw_any_event: bool = False) -> str:
    """Derive a stable UI phase from broker status and observed activity."""
    if status in ("done", "completed", "partial", "blocked", "error", "failed", "cancelled", "interrupted", "expired"):
        return "completed"
    if status != "running":
        return "idle"
    if in_flight_command:
        return "running_command"
    if saw_reasoning or completed_commands > 0 or saw_any_event:
        return "thinking"
    return "starting"


def format_steer_unavailable_reason(run: Mapping[str, Any]) -> str | None:
    """Explain why a non-live run cannot accept an in-turn steering message."""
    if run.get("status") != "running" or run.get("can_steer_live") is True:
        return None
    transport = run.get("transport_state")
    if transport == "reconciling": return "正在重连核对执行状态，暂不可实时插话"
    if transport == "lost": return "实时通道已断开，暂不可实时插话"
    if run.get("add_dir"): return "当前任务因使用 add_dir 运行在标准执行通道，暂不可盘中插话，完成后可继续对话"
    if run.get("review_target"): return "原生 Git 速审任务运行在标准执行通道，暂不支持盘中插话"
    if run.get("search"): return "联网检索任务运行在标准执行通道，暂不支持盘中插话，完成后可继续对话"
    fallback = run.get("persist_fallback_reason")
    if fallback:
        if "auth.json" in str(fallback): return "当前走个人 auth.json 临时通道，暂不可插话（可在设置开启私有 OAuth 解锁）"
        return redact_diagnostic_text(str(fallback), limit=240)
    if run.get("backend") == "broker": return "正在等待当前轮次就绪..."
    return "当前任务运行在标准执行通道，暂不可盘中插话，完成后可继续对话"
