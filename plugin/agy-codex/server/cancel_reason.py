"""Shared cancellation attribution and safe display text for broker and local runs."""
from __future__ import annotations

import re
from collections.abc import Sequence

from codex_app_server_client import redact_diagnostic_text


_REASON_CODES = {
    "agent": "agent_stopped",
    "user": "user_cancelled",
    "timeout": "timeout",
    "system": "remote_interrupted",
}
_DEFAULT_MESSAGES = {
    "agent_stopped": "Stopped by parent agent.",
    "user_cancelled": "Cancelled by user.",
    "timeout": "Timed out.",
    "idle_timeout": "Timed out due to inactivity.",
    "remote_interrupted": "Interrupted remotely.",
    "transport_lost": "Connection lost.",
}
# 除常规凭据格式，还要遮住以空格分隔的 reply_token 和被单独粘贴的 32 位令牌。
_REPLY_VALUE = re.compile(r"(?i)\breply[-_]?token\s+(?![:=])[^\s,;]+|(?<![\w-])[A-Za-z0-9_-]{32}(?![\w-])")


def normalize_cancel_actor(actor: str) -> str:
    normalized = actor.strip().casefold() if isinstance(actor, str) else ""
    if normalized not in _REASON_CODES:
        raise ValueError("invalid cancel actor")
    return normalized


def cancel_reason_code(actor: str) -> str:
    return _REASON_CODES[normalize_cancel_actor(actor)]


def sanitize_cancel_reason(reason: str | None, *, secrets: Sequence[str] = (), limit: int = 600) -> str | None:
    """先完整脱敏再截断，防止截断后的令牌前缀逃过匹配并写入审计。"""
    if reason is None:
        return None
    if not isinstance(reason, str):
        raise ValueError("invalid cancel reason")
    clean = redact_diagnostic_text(reason, secrets, limit=len(reason) * 10 + 64)
    clean = _REPLY_VALUE.sub("<redacted>", clean)
    if len(clean) > limit:
        clean = clean[:limit - 3] + "..." if limit > 3 else clean[:max(0, limit)]
    return clean or None


def cancel_message(reason_code: str | None, reason: str | None = None) -> str:
    """旧记录或远端自行中断时，不把未知发起人默认为用户。"""
    base = _DEFAULT_MESSAGES.get(reason_code, _DEFAULT_MESSAGES["remote_interrupted"])
    detail = sanitize_cancel_reason(reason, limit=600 - len(base) - 1)
    return f"{base} {detail}" if detail else base
