"""Bounded, sanitized progress and guidance edges shared by exec and Broker.

The owning run lock protects each Pulse. No I/O, notifications or timers here.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import codex_briefs
import codex_run
from codex_app_server_client import redact_diagnostic_text

STALL_SECONDS = 180
_ERROR_STATUSES = frozenset({"error"})
_UTF16_BOM_NUL_RE = re.compile(r"\ufffd+(?=[\x09\x0a\x0d\x20-\x7e]\x00)")


def _clean_error_text(text: str) -> str:
    """Clean WSL/Windows UTF-16LE NUL-interleaved stderr before redaction."""
    if not isinstance(text, str):
        return ""
    return _UTF16_BOM_NUL_RE.sub("", text).replace("\x00", "") if "\x00" in text else text


def _brief(text: Any, limit: int, secrets: Sequence[str] = ()) -> str:
    # 先清控制符、环境值及凭据，再裁剪。尤其不能让截断破坏凭据匹配。
    text = _clean_error_text(text)
    if not text:
        return ""
    text = redact_diagnostic_text(text, secrets, limit=len(text) * 10 + 64)
    return codex_briefs._brief(text, limit)


def _run_health(status: str, last_activity_at: float, loop_reason: str | None,
                now: float) -> tuple[str, str | None, float | None]:
    if status != "running":
        return ("error" if status in _ERROR_STATUSES else "healthy", None, None)
    idle = max(0.0, now - last_activity_at)
    if idle >= STALL_SECONDS:
        return "stalled", "已较长时间无新输出", round(idle, 1)
    if loop_reason:
        return "loop_warning", loop_reason, round(idle, 1)
    return "healthy", None, round(idle, 1)


def _digest(value: str) -> bytes:
    return hashlib.sha256(value.encode("utf-8", errors="replace")).digest()


@dataclass
class Pulse:
    latest_event: dict[str, str] | None = None
    latest_commentary: str = ""
    recent_steps: list[str] = field(default_factory=list)
    recent_errors: list[str] = field(default_factory=list)
    consecutive_command_failures: int = 0
    guidance_seq: int = 0
    health: str = "healthy"
    health_reason: str | None = None
    idle_sec: float | None = None
    last_activity_at: float = 0.0
    _failure_alert: bool = False
    _loop_reason: str | None = None
    _failure_command: bytes = b""
    _failure_fingerprint: bytes = b""
    _failure_count: int = 0
    _fingerprint_count: int = 0
    _tool_ids: deque[bytes] = field(default_factory=lambda: deque(maxlen=128), repr=False)
    _tool_key: bytes = b""
    _tool_count: int = 0

    def record_event(self, event: Mapping[str, Any], *, secrets: Sequence[str] = ()) -> None:
        """Display only. The owner deduplicates completions before recording outcomes."""
        kind = event.get("kind")
        if kind in ("commentary", "plan"):
            text = _brief(event.get("text"), 160, secrets)
            if not text:
                return
            self.latest_commentary = text
            step = f"[{kind}] {text}"
        elif kind in ("command", "tool"):
            command = _brief(event.get("display_command") or event.get("command") or event.get("text"), 120, secrets)
            code = event.get("exit_code")
            if kind == "tool":
                tag = "tool"
            elif event.get("started") or event.get("status") in ("started", "in_progress", "inProgress", "running"):
                tag = "cmd started"
            elif type(code) is int:
                tag = "cmd ok" if code == 0 else f"cmd exit={code}"
            else:
                tag = "cmd done"
            step = f"[{tag}] {command}"
        elif kind == "file_change":
            changes = event.get("changes")
            step = f"[file] {len(changes)}" if isinstance(changes, list) else "[file]"
        elif kind == "error":
            step = "[error] " + _brief(event.get("message"), 120, secrets)
        elif kind in ("session", "turn_done"):
            self.latest_event = {"kind": kind}
            return
        else:
            return
        step = codex_run.truncate_text(step, 120)
        self.latest_event = {"kind": kind, "text": step}
        self.recent_steps.append(step)
        del self.recent_steps[:-5]

    def record_error(self, message: str, *, secrets: Sequence[str] = ()) -> None:
        compact = _brief(message, 300, secrets)
        if compact:
            if compact in self.recent_errors:
                self.recent_errors.remove(compact)
            self.recent_errors.append(compact)
            del self.recent_errors[:-5]

    def record_command_outcome(self, command: str, exit_code: Any, output: str,
                               *, secrets: Sequence[str] = ()) -> None:
        # 三次非零退出与四次同命令循环是独立信号。MCP、旁白和命令开始均不冒充 shell 退出。
        failed = type(exit_code) is int and exit_code != 0
        self.consecutive_command_failures = self.consecutive_command_failures + 1 if failed else 0
        self._tool_key, self._tool_count = b"", 0
        self._loop_reason = None
        normalized = " ".join(_clean_error_text(command).split())
        if not failed or not normalized:
            self._failure_command = self._failure_fingerprint = b""
            self._failure_count = self._fingerprint_count = 0
            if not failed:
                return
        else:
            key = _digest(normalized)
            fingerprint = _digest(" ".join(_clean_error_text(output).split()))
            same_command = key == self._failure_command
            self._failure_count = self._failure_count + 1 if same_command else 1
            self._fingerprint_count = (
                self._fingerprint_count + 1 if same_command and fingerprint == self._failure_fingerprint else 1
            )
            self._failure_command, self._failure_fingerprint = key, fingerprint
        label = _brief(normalized, 80, secrets)
        excerpt = _brief(output, 180, secrets)
        self.record_error(f"命令 {label!r} 退出码 {exit_code}" + (f": {excerpt}" if excerpt else ""))
        if self._fingerprint_count >= 4:
            self._loop_reason = f"检测到命令 {label!r} 连续 {self._fingerprint_count} 次相同报错循环"
        elif self._failure_count >= 4:
            self._loop_reason = f"检测到命令 {label!r} 连续 {self._failure_count} 次失败"

    def record_tool_call(self, item: Mapping[str, Any], label: str, *, secrets: Sequence[str] = ()) -> None:
        item_id = str(item.get("id") or "")
        if item_id:
            # 完成去重由调用方负责；这里只为短时间内成对的 started/completed 合并一次调用。
            item_key = _digest(item_id)
            if item_key in self._tool_ids:
                return
            self._tool_ids.append(item_key)
        args = item.get("arguments")
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except (ValueError, RecursionError):
                pass
        # 不保存参数正文，仍按相同参数而非仅按工具名判定循环。
        key = _digest(json.dumps([label, args], sort_keys=True, ensure_ascii=False))
        self._tool_count = self._tool_count + 1 if key == self._tool_key else 1
        self._tool_key = key
        self._failure_command = self._failure_fingerprint = b""
        self._failure_count = self._fingerprint_count = 0
        self._loop_reason = (
            f"检测到工具 {_brief(label, 80, secrets)!r} 连续 {self._tool_count} 次使用相同参数调用"
            if self._tool_count >= 6 else None
        )

    def refresh(self, status: str, last_activity_at: float, now: float) -> bool:
        """Advance once per newly observed warning; never for another poll of the same warning."""
        before = self.guidance_seq
        previous = self.health
        if status not in ("starting", "running", "interrupting"):
            self._tool_ids.clear()
        # 静默期间可能只有另一进程在轮询。恢复时也给此前未观察到的 stalled 留出序号。
        if (status == "running" and previous != "stalled" and self.last_activity_at > 0
                and last_activity_at - self.last_activity_at >= STALL_SECONDS):
            self.guidance_seq += 1
        self.last_activity_at = last_activity_at
        self.health, self.health_reason, self.idle_sec = _run_health(status, last_activity_at, self._loop_reason, now)
        failures = status == "running" and self.consecutive_command_failures >= 3
        if ((failures and not self._failure_alert)
                or (self.health in ("loop_warning", "stalled") and self.health != previous)):
            self.guidance_seq += 1
        self._failure_alert = failures
        return self.guidance_seq != before

    def snapshot(self) -> dict[str, Any]:
        """Detach mutable values; no arguments, output, deduplication keys or raw events."""
        return {
            "latest_event": dict(self.latest_event) if self.latest_event else None,
            "latest_commentary": self.latest_commentary,
            "recent_steps": list(self.recent_steps), "recent_errors": list(self.recent_errors),
            "consecutive_command_failures": self.consecutive_command_failures, "guidance_seq": self.guidance_seq,
            "health": self.health, "health_reason": self.health_reason, "idle_sec": self.idle_sec,
            "last_activity_at": self.last_activity_at,
        }

    def restore(self, data: Mapping[str, Any]) -> None:
        """Adopt a Broker snapshot without replaying telemetry as new guidance."""
        event = data.get("latest_event")
        kind = _brief(event.get("kind"), 40) if isinstance(event, Mapping) else ""
        self.latest_event = {"kind": kind} if kind else None
        if kind and (text := _brief(event.get("text"), 120)):
            self.latest_event["text"] = text
        self.latest_commentary = _brief(data.get("latest_commentary"), 160)
        for name, limit in (("recent_steps", 120), ("recent_errors", 300)):
            values = data.get(name)
            tail = values[-5:] if isinstance(values, list) else []
            setattr(self, name, [text for value in tail if (text := _brief(value, limit))])
        seq = data.get("guidance_seq")
        if type(seq) is int and seq >= 0:
            self.guidance_seq = max(self.guidance_seq, seq)
        count = data.get("consecutive_command_failures")
        self.consecutive_command_failures = count if type(count) is int and count >= 0 else 0
        self._failure_alert = self.consecutive_command_failures >= 3
        health = data.get("health")
        self.health = health if health in ("healthy", "stalled", "loop_warning", "error") else "healthy"
        self.health_reason = _brief(data.get("health_reason"), 300) or None
        self._loop_reason = self.health_reason if self.health == "loop_warning" else None
        for name in ("last_activity_at", "idle_sec"):
            value = data.get(name)
            if type(value) in (int, float) and 0 <= value < math.inf:
                setattr(self, name, value)
            elif name == "idle_sec":
                self.idle_sec = None
