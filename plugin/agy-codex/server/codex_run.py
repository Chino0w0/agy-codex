#!/usr/bin/env python3
"""Wrapper CLI & shared Codex execution helpers for Agy Codex."""
from __future__ import annotations
import argparse
import errno
import hashlib
import ctypes
import json
import logging
import ntpath
import os
import platform
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import uuid
from collections.abc import Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager, suppress
from ctypes import wintypes
from pathlib import Path
from typing import Any, NamedTuple
SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
import codex_catalog  # noqa: E402
import codex_telemetry  # noqa: E402
DEFAULT_SCHEMA = (
    SCRIPT_DIR / "handoff_schema.json"
    if (SCRIPT_DIR / "handoff_schema.json").is_file()
    else SCRIPT_DIR.parent / "resources" / "handoff_schema.json"
)
DEFAULT_LOG_ROOT = Path(tempfile.gettempdir()) / "agy-codex-runs"
DEFAULT_WORKTREE_ROOT = Path(tempfile.gettempdir()) / "agy-codex-worktrees"
_LOG = logging.getLogger(__name__)
_RUN_STATE_LOCKS: dict[str, tuple[threading.Lock, int]] = {}
_RUN_STATE_LOCKS_GUARD = threading.Lock()
SHELL_WRAPPER_RE = re.compile(
    r'^(?:'
    r'"?[^"\r\n]*?(?:bash|zsh)(?:\.exe)?"?\s+-(?:l?c)'
    r'|/usr/bin/env\s+\w+\s+-(?:l?c)'
    r'|"?[^"\r\n]*?(?:pwsh|powershell)(?:\.exe)?"?(?:\s+-\w+)*\s+-(?:c|Command)'
    r'|"?[^"\r\n]*?cmd(?:\.exe)?"?\s+/c'
    r')\s+(.*)$',
    re.IGNORECASE | re.DOTALL,
)
def get_codex_home(explicit: Path | str | None = None) -> Path:
    if not explicit and not os.environ.get("CODEX_HOME"):
        explicit = codex_catalog.read_install_receipt().get("codexHome")
    return codex_catalog.get_codex_home(explicit)
def get_plugin_data_dir(explicit: Path | str | None = None) -> Path:
    if not explicit and not os.environ.get("AGY_CODEX_DATA_DIR"):
        explicit = codex_catalog.read_install_receipt().get("dataDir")
    return codex_catalog.get_plugin_data_dir(explicit)
def get_shared_runs_dir(data_dir: Path | str | None = None) -> Path:
    return get_plugin_data_dir(data_dir) / "runs"
def read_prompt(prompt: str | None, prompt_file: str | None) -> str:
    if prompt_file:
        return Path(prompt_file).read_text(encoding="utf-8")
    if prompt is not None:
        return prompt
    if not sys.stdin.isatty():
        return sys.stdin.read()
    raise ValueError("A prompt is required via --prompt, --prompt-file, or stdin.")
def resolve_config_mode(requested_mode: str, no_worker_profile: bool, quiet: bool) -> str:
    if no_worker_profile:
        return "inherit"
    if requested_mode == "isolated" and codex_catalog.tomllib is None:
        if not quiet:
            print(
                "[codex] warning: Python < 3.11 lacks tomllib; falling back to profile mode.",
                file=sys.stderr,
                flush=True,
            )
        return "profile"
    return requested_mode


def _safe_nonneg_int(value: Any) -> int | None:
    if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 20:
        value = int(value)
    return value if type(value) is int and value >= 0 else None


def parse_telemetry(log_text: str) -> dict[str, Any]:
    """Extract observed session_id, tokens_used, model, and effort from Codex logs."""
    session_match = re.search(r"session id:\s*([0-9a-fA-F-]+)", log_text)
    tokens_match = re.search(r"tokens used\s*\n\s*([0-9,]+)", log_text)
    model_match = re.search(r"^model:\s*(.+)$", log_text, re.MULTILINE)
    effort_match = re.search(r"^reasoning effort:\s*(.+)$", log_text, re.MULTILINE)
    return {
        "session_id": session_match.group(1) if session_match else None,
        "tokens_used": _safe_nonneg_int(tokens_match.group(1).replace(",", "")) if tokens_match else None,
        "model": model_match.group(1).strip() if model_match else None,
        "effort": effort_match.group(1).strip() if effort_match else None,
    }
def truncate_text(text: str, limit: int = 100) -> str:
    clean = " ".join(text.split())
    if len(clean) <= limit:
        return clean
    return clean[: limit - 3] + "..."
SHORT_TITLE_PREFIX_RE = re.compile(
    r"^(?:\[[^\]\r\n]*\]|(?:任务|目标|task|goal)\s*[:：])\s*",
    re.IGNORECASE,
)
def derive_short_title(prompt: str, limit: int = 16) -> str:
    """Derive a concise title by stripping stacked boilerplate prefixes and collapsing whitespace."""
    raw = str(prompt or "").strip()
    if not raw:
        return ""
    cleaned = raw
    while cleaned:
        match = SHORT_TITLE_PREFIX_RE.match(cleaned)
        if not match:
            break
        cleaned = cleaned[match.end() :].lstrip()
    if not cleaned:
        cleaned = raw
    collapsed = " ".join(cleaned.split())
    if limit <= 0:
        return ""
    if len(collapsed) <= limit:
        return collapsed
    if limit > 3:
        return collapsed[: limit - 3] + "..."
    return collapsed[:limit]
def strip_shell_wrapper(command: str) -> str:
    """Strip bash/zsh/powershell/pwsh/cmd shell wrapper for cleaner step titles."""
    text = command.strip()
    match = SHELL_WRAPPER_RE.match(text)
    if not match:
        return text
    inner = match.group(1).strip()
    if len(inner) >= 2 and inner[0] == inner[-1] and inner[0] in ("'", '"'):
        inner = inner[1:-1]
    return inner
_HANDOFF_STATUSES = {
    **dict.fromkeys(("done", "ok", "success", "succeeded", "passed", "completed", "complete", "finished"), "done"),
    "partial": "partial", "incomplete": "partial", "blocked": "blocked", "needs_decision": "blocked",
}
_HANDOFF_ERROR_STATUSES = frozenset(("error", "errored", "fail", "failed", "failure", "aborted", "crashed"))
_HANDOFF_SUMMARIES = ("summary", "message", "result", "output", "conclusion")
_UNSTRUCTURED_WARNING = "Model returned unstructured text instead of strict handoff JSON; accepted gracefully."
def safe_parse_handoff(raw_text: str) -> Any:
    """Extract a JSON object from bare, fenced, or prose-wrapped model output."""
    text = raw_text.strip()
    if not text:
        return ""
    candidates = [text]
    if fence := re.search(r"```(?:json)?[ \t]*\r?\n?(.*?)```", text, re.IGNORECASE | re.DOTALL):
        candidates.insert(0, fence[1].strip())
    decoder = json.JSONDecoder()
    for candidate in candidates:
        try:
            value = decoder.decode(candidate)
        except (ValueError, RecursionError):
            continue
        if isinstance(value, dict):
            return value
        if candidate == text:
            return text  # A top-level JSON scalar or array is not a handoff object.
    for index, match in enumerate(re.finditer(r"\{", text)):
        if index >= 64:
            break  # Bound retries on pathological non-JSON output.
        try:
            value, _ = decoder.raw_decode(text, match.start())
        except (ValueError, RecursionError):
            continue
        if isinstance(value, dict):
            return value
    return text
def is_structured_handoff_text(text: str) -> bool:
    obj = safe_parse_handoff(text)
    return isinstance(obj, dict) and ("status" in obj or any(key in obj for key in _HANDOFF_SUMMARIES))
_MAX_HANDOFF_FORMAT_DEPTH = 12
def format_handoff_list_item(
    item: Any,
    *,
    _depth: int = 0,
    _seen: set[int] | None = None,
) -> str:
    """Format a handoff list entry (string, scalar, list, or structured dict) with bounded recursion."""
    if item is None:
        return ""
    if isinstance(item, str):
        return item.strip()
    if isinstance(item, (list, tuple, dict)):
        if _depth >= _MAX_HANDOFF_FORMAT_DEPTH:
            return "[...]"
        seen = set() if _seen is None else _seen
        obj_id = id(item)
        if obj_id in seen:
            return "[...]"
        seen.add(obj_id)
        try:
            if isinstance(item, (list, tuple)):
                parts = [p for sub in item if (p := format_handoff_list_item(sub, _depth=_depth + 1, _seen=seen))]
                return ", ".join(parts)
            if not item:
                return ""
            def _val_text(val: Any) -> str:
                return format_handoff_list_item(val, _depth=_depth + 1, _seen=seen)
            used: set[Any] = set()
            def _take(*keys: str) -> str:
                for key in keys:
                    if key in item and key not in used:
                        used.add(key)
                        txt = _val_text(item[key])
                        if txt:
                            return txt
                return ""
            segments: list[str] = []
            prefix_parts: list[str] = []
            ident = _take("id", "index", "number", "no")
            if ident:
                prefix_parts.append(f"#{ident}" if not ident.startswith("#") else ident)
            loc = _take("file", "path", "location", "where")
            if loc:
                prefix_parts.append(f"[{loc}]")
            main_txt = _take("summary", "title", "issue", "risk", "problem", "description", "message", "text", "detail")
            lead = " ".join((*prefix_parts, main_txt)).strip()
            if lead:
                segments.append(lead)
            for label, keys in (
                ("conflict", ("conflict", "mismatch", "sides")),
                ("options", ("options", "choices")),
                ("decision", ("decision", "decision_needed", "question", "action", "needed", "recommendation")),
            ):
                val = _take(*keys)
                if val:
                    segments.append(f"{label}: {val}")
            for key, val in item.items():
                if key in used:
                    continue
                txt = _val_text(val)
                if txt:
                    segments.append(f"{key}: {txt}")
            return " | ".join(segments)
        finally:
            seen.discard(obj_id)
    return str(item).strip()
def normalize_handoff_payload(raw_text: str | None, parsed: Any) -> tuple[Any, list[str]]:
    """Normalize successful structured-mode output into the six handoff fields."""
    def clean(value: Any) -> str:
        return value.strip() if isinstance(value, str) else ""
    def text_list(value: Any) -> list[str]:
        if isinstance(value, (str, dict)):
            value = [value]
        return [s for item in value if (s := format_handoff_list_item(item))] if isinstance(value, list) else []
    text = clean(raw_text) or clean(parsed)
    if not isinstance(parsed, dict) and text:
        parsed = safe_parse_handoff(text)
    if not isinstance(parsed, dict):
        if not text:
            return None, []
        stripped_text = text.lstrip()
        if stripped_text.startswith("{") or (re.search(r"```(?:json)?\b", text, re.IGNORECASE) and "{" in text):
            return None, ["Structured handoff JSON appears truncated or malformed."]
        return {"status": "done", "summary": text, "changed_files": [], "verification": [],
                "risks": [], "next_steps": []}, [_UNSTRUCTURED_WARNING]
    input_status = clean(parsed.get("status")).lower()
    if input_status in _HANDOFF_ERROR_STATUSES:
        return None, [f"Model reported failure status: {input_status}"]
    warnings: list[str] = []
    if not input_status:
        status = "done"
        warnings.append("Handoff status missing; defaulted to done.")
    else:
        status = _HANDOFF_STATUSES.get(input_status)
        if status is None:
            return None, [f"Unrecognized handoff status: {input_status}"]
    summary = next((s for key in _HANDOFF_SUMMARIES if (s := clean(parsed.get(key)))), None)
    verification = parsed.get("verification")
    if isinstance(verification, (dict, str)):
        verification = [verification]
    checks = []
    for check in verification if isinstance(verification, list) else []:
        if command := clean(check):
            warnings.append(f"Omitted unverified command string from verification: {truncate_text(command, 80)}")
        elif isinstance(check, dict):
            command = next((s for key in ("command", "cmd", "name") if (s := clean(check.get(key)))), "")
            if not command:
                continue
            raw_passed = check.get("passed")
            raw_exit = check.get("exit_code")
            raw_vstatus = clean(check.get("status")).lower()
            passed_val: bool | None = None
            if isinstance(raw_passed, bool):
                passed_val = raw_passed
            elif clean(raw_passed).lower() in ("true", "false"):
                passed_val = clean(raw_passed).lower() == "true"
            elif type(raw_exit) is int:
                passed_val = raw_exit == 0
            elif raw_vstatus in ("pass", "passed", "ok", "success", "succeeded"):
                passed_val = True
            elif raw_vstatus in ("fail", "failed", "error"):
                passed_val = False
            if passed_val is None:
                warnings.append(f"Omitted verification entry without explicit pass/fail outcome: {truncate_text(command, 80)}")
                continue
            notes = clean(check.get("notes"))
            if not notes and type(raw_exit) is int and raw_exit != 0:
                notes = f"exit_code={raw_exit}"
            checks.append({"command": command, "passed": passed_val, "notes": notes})
    normalized = {
        "status": status, "summary": summary or text or json.dumps(parsed, ensure_ascii=False),
        "changed_files": text_list(parsed.get("changed_files")), "verification": checks,
        "risks": text_list(parsed.get("risks")), "next_steps": text_list(parsed.get("next_steps")),
    }
    if normalized != parsed and not warnings:
        warnings.append("Normalized model handoff fields.")
    return normalized, warnings
def resolve_handoff_output_detailed(
    raw_output: str, last_agent_message: str, *, raw: bool, exit_code: int, timed_out: bool, cancelled: bool,
    allow_structured_fallback: bool = False,
) -> tuple[Any, list[str], str | None]:
    """Resolve strict structured output while preserving the legacy two-value wrapper."""
    text = raw_output.strip() or last_agent_message.strip()
    if raw:
        fallback_text = (raw_output.strip() if timed_out else text) or None
        if (allow_structured_fallback and fallback_text and not timed_out and not cancelled
                and exit_code == 0 and "{" in fallback_text):
            import codex_handoff
            try:
                decoded, warnings, reason = codex_handoff.decode_structured_handoff(
                    raw_output, last_agent_message, exit_code=exit_code, timed_out=timed_out, cancelled=cancelled,
                )
            except (ValueError, TypeError, RecursionError):
                decoded, warnings, reason = None, [], "invalid_structured_handoff"
            if decoded is not None and reason is None:
                return decoded, warnings, None
        return fallback_text, [], None
    import codex_handoff
    return codex_handoff.decode_structured_handoff(
        raw_output, last_agent_message, exit_code=exit_code, timed_out=timed_out, cancelled=cancelled,
    )
def resolve_handoff_output(
    raw_output: str, last_agent_message: str, *, raw: bool, exit_code: int, timed_out: bool, cancelled: bool,
) -> tuple[Any, list[str]]:
    payload, warnings, _ = resolve_handoff_output_detailed(
        raw_output, last_agent_message, raw=raw, exit_code=exit_code, timed_out=timed_out, cancelled=cancelled,
    )
    return payload, warnings
def extract_mcp_tool_call_event(
    item: dict[str, Any],
) -> tuple[dict[str, Any], str | None, str | None]:
    """Build normalized timeline command event and optional observed identity from `mcp_tool_call`."""
    item_id = str(item.get("id") or "")
    server_name = str(item.get("server") or "mcp")
    tool_name = str(item.get("tool") or "")
    label = f"mcp:{server_name}.{tool_name}" if tool_name else f"mcp:{server_name}"
    status = str(item.get("status") or "")
    err_obj = item.get("error")
    res_obj = item.get("result")
    out_parts: list[str] = []
    obs_model: str | None = None
    obs_effort: str | None = None
    if isinstance(err_obj, dict):
        msg = err_obj.get("message") or json.dumps(err_obj, ensure_ascii=False)
        out_parts.append(str(msg))
    elif err_obj:
        out_parts.append(str(err_obj))
    if isinstance(res_obj, dict):
        content_list = res_obj.get("content")
        if isinstance(content_list, list):
            for block in content_list:
                if not isinstance(block, dict):
                    continue
                txt = block.get("text")
                if not isinstance(txt, str) or not txt.strip():
                    continue
                out_parts.append(txt.strip())
                if tool_name == "get_runtime_identity":
                    try:
                        parsed = json.loads(txt)
                    except (ValueError, TypeError, RecursionError):
                        parsed = None
                    if isinstance(parsed, dict):
                        m_val = parsed.get("model")
                        e_val = parsed.get("reasoning_effort") or parsed.get("effort")
                        if isinstance(m_val, str) and m_val.strip():
                            obs_model = m_val.strip()
                        if isinstance(e_val, str) and e_val.strip():
                            obs_effort = e_val.strip()
        if not out_parts and res_obj.get("structured_content") is not None:
            out_parts.append(json.dumps(res_obj["structured_content"], ensure_ascii=False))
    elif res_obj is not None:
        out_parts.append(str(res_obj))
    is_done = status in ("completed", "failed", "error") or res_obj is not None or err_obj is not None
    exit_code: int | None = None if not is_done else (1 if (err_obj or status == "failed") else 0)
    ev = {
        "kind": "command",
        "item_id": item_id,
        "command": label,
        "display_command": label,
        "status": status,
        "exit_code": exit_code,
        "output": redact_credentials_text("\n".join(out_parts))[:4000],
    }
    return ev, obs_model, obs_effort
def write_prompt_to_stdin(proc: subprocess.Popen[str], stdin_prompt: str | None) -> None:
    """Write UTF-8 prompt to child stdin and close the pipe immediately."""
    if stdin_prompt is None or proc.stdin is None:
        return
    try:
        proc.stdin.write(stdin_prompt)
        proc.stdin.flush()
    except (OSError, ValueError):
        pass
    finally:
        with suppress(OSError, ValueError):
            proc.stdin.close()


def _validate_launcher_args(cmd: list[str]) -> None:
    if os.name != "nt" or Path(cmd[0]).suffix.lower() not in (".cmd", ".bat"):
        return
    for index, arg in enumerate(cmd[1:], start=1):
        # -c 使用 TOML 自带的字符串引号；即使在引号内也禁止 cmd.exe 展开和命令连接符。
        toml_override = cmd[index - 1] == "-c" and "=" in arg
        if re.search(r'[%!&|<>^\r\n]', arg) or ('"' in arg and not toml_override):
            raise ValueError("Arguments with shell metacharacters require the native Codex launcher on Windows.")


# CLI、MCP 摘要和 Brief 共用同一套规则，必须在截断或删除空白之前匹配。
_CREDENTIAL_PATTERN = (
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----|\Z)"
    r"|\b(?:sk|ghp|github_pat|xox[baprs]|AIza|AKIA)[-_]?[A-Za-z0-9_-]{8,}|\beyJ[A-Za-z0-9_.-]{12,}"
    r"|\b(?:bearer|basic)\s+\S+|\breply[_-]?token\b\s+[^\s,;:=]+"
    r"|[\"']?\b(?:[A-Za-z0-9_]*(?:token|secret|password|passwd|api[_-]?key|private[_-]?key)[A-Za-z0-9_]*|authorization)"
    r"[\"']?\s*[:=]\s*(?:\"(?:\\.|[^\"\\])*(?:\"|\Z)|'(?:\\.|[^'\\])*(?:'|\Z)|(?:bearer|basic)\s+\S+|[^\s,;]+)"
)
_CREDENTIAL_REDACT_RE = re.compile(_CREDENTIAL_PATTERN + r"|https?://[^/\s<>]+:[^@\s<>]+@[^\s<>]+", re.I | re.S)
_SECRET_HINT = re.compile(_CREDENTIAL_PATTERN + r"|https?://[^\s<>]+", re.I | re.S)


def redact_credentials_text(value: Any, *, extra_secrets: Sequence[str] = ()) -> str:
    if not isinstance(value, str):
        return ""
    return _CREDENTIAL_REDACT_RE.sub("[redacted]", redact_secret_values(value, extra_secrets))


def redact_secret_values(text: str, secrets: Sequence[str]) -> str:
    """解析事件前只剥离已知值，不用凭据正则改写 JSON 键或截断消息。"""
    for secret in secrets:
        if secret and len(secret) >= 8:
            text = text.replace(secret, "[redacted]")
    return text


def sanitize_command_for_meta(cmd: list[str], has_prompt: bool) -> list[str]:
    """Redact potential secret `-c` values and prompt text before storing/displaying."""
    redacted: list[str] = []
    i = 0
    last_idx = len(cmd) - 1 if has_prompt else len(cmd)
    while i < last_idx:
        tok = cmd[i]
        if tok == "-c" and i + 1 < last_idx:
            arg = cmd[i + 1]
            key_part, sep, raw_value = arg.partition("=")
            if codex_catalog.is_sensitive_key(key_part):
                arg = f'{key_part}="<redacted>"'
            elif sep and raw_value.startswith('"'):
                try:
                    value = json.loads(raw_value)
                    safe_value = codex_catalog.redact_value_for_key(key_part, value)
                    if safe_value != value:
                        arg = f"{key_part}={codex_catalog.to_toml_literal(safe_value)}"
                except json.JSONDecodeError:
                    pass
            redacted.extend(["-c", arg])
            i += 2
            continue
        redacted.append(tok)
        i += 1
    if has_prompt:
        redacted.append("<prompt via stdin>" if cmd and cmd[-1] == "-" else "<prompt>")
    return redacted
def normalize_session_uuid(session_id: str) -> str:
    if not isinstance(session_id, str) or not re.fullmatch(
        r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", session_id,
    ):
        raise ValueError("A valid Codex session UUID is required.")
    return str(uuid.UUID(session_id))
def archive_codex_thread(
    codex_bin: str, session_id: str, *, env: Mapping[str, str] | None = None,
) -> tuple[bool, str | None]:
    try:
        result = subprocess.run(
            [*_codex_launcher(codex_bin), "archive", normalize_session_uuid(session_id)],
            env=child_process_env(env), capture_output=True, timeout=5, **_silent_subprocess_kwargs(),
        )
    except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)
    return (True, None) if result.returncode == 0 else (False, f"Codex archive exited with code {result.returncode}.")
class LaunchPlan(NamedTuple):
    argv: list[str]
    metadata: dict[str, Any]
def build_codex_command(
    codex_bin: str,
    cwd: Path,
    output_file: Path,
    *,
    subcommand: str = "exec",
    codex_home: Path | None = None,
    data_dir: Path | None = None,
    cli_model: str | None = None,
    cli_provider: str | None = None,
    cli_effort: str | None = None,
    preset: str | None = None,
    cli_mode: str | None = None,
    cli_config_mode: str | None = None,
    no_worker_profile: bool = False,
    persist: bool = False,
    raw: bool = False,
    search: bool = False,
    add_dir: list[str] | None = None,
    allow_ephemeral: bool = True,
    allow_thread_source: bool = True,
    allow_schema: bool = True,
    allow_extra_dirs: bool = True,
    allow_search: bool = True,
    allow_json: bool = True,
    check_git: bool = True,
    quiet: bool = True,
    resolved_config: dict[str, Any] | None = None,
    images: list[str] | None = None,
    staging_dir: Path | None = None,
    resume_last: bool = False,
    resume_session_id: str | None = None,
    fork_session_id: str | None = None,
    probe_minimal: bool = False,
    review_target: Mapping[str, Any] | None = None,
    handoff_images: Sequence[Mapping[str, Any]] = (),
    out_secret_env: dict[str, str] | None = None,
) -> LaunchPlan:
    """Build full Codex CLI command and resolution metadata consistently for CLI, MCP, and preview."""
    if fork_session_id is not None:
        if (subcommand != "exec" or resume_session_id is not None or resume_last or review_target is not None
                or probe_minimal or cli_mode != "read-only" or not persist):
            raise ValueError("A fork requires a fresh persistent read-only exec session.")
        fork_session_id = normalize_session_uuid(fork_session_id)
        subcommand = "fork"
        allow_ephemeral = allow_thread_source = False
    if search and (review_target is not None or subcommand == "review"):
        raise ValueError("search cannot be combined with review_target or native review.")
    if review_target is not None:
        if probe_minimal or resume_session_id is not None or resume_last or images or handoff_images:
            raise ValueError("review_target cannot be combined with probe, resume, or images.")
        review_target = validate_review_target(cwd, review_target)
        subcommand, cli_mode, raw = "review", "read-only", False
        allow_schema = allow_json = allow_thread_source = allow_extra_dirs = allow_search = False
        add_dir = []
    if probe_minimal:
        if subcommand != "exec" or resume_session_id is not None or resume_last or images or handoff_images:
            raise ValueError("A connectivity probe must use fresh exec without attachments.")
        cli_mode, cli_config_mode = "read-only", "isolated"
        no_worker_profile, persist = False, False
        allow_ephemeral, allow_json = True, True
        allow_schema = allow_search = allow_thread_source = allow_extra_dirs = False
    check_image_inputs(images, cwd, add_dir if allow_extra_dirs else None)
    chome = get_codex_home(codex_home)
    ddir = get_plugin_data_dir(data_dir)
    if resume_session_id is not None:
        resume_session_id = normalize_session_uuid(resume_session_id)
    if resume_session_id or resume_last:
        subcommand = "resume"
        allow_ephemeral = allow_thread_source = False
    # 附件根目录与 CLI 授权目录使用相同的相对路径口径。
    extra_dirs = [str((cwd / path).resolve()) for path in add_dir or []] if allow_extra_dirs else []
    if images and handoff_images:
        raise ValueError("Provide either image paths or staged handoff images, not both.")
    attachments = ([dict(image) for image in handoff_images] if handoff_images
                   else validate_image_attachments(images, cwd, extra_dirs, staging_dir))
    image_args = [item.get("staged_path", item["path"]) for item in attachments]
    if any("," in path for path in image_args):
        raise ValueError("Image paths with commas must be staged before invoking Codex.")
    resolved_cfg = resolved_config if resolved_config is not None else codex_catalog.resolve_effective_run_config(
        chome,
        ddir,
        cli_model=cli_model,
        cli_provider=cli_provider,
        cli_effort=cli_effort,
        preset=preset,
        cli_mode=cli_mode,
        cli_config_mode=cli_config_mode,
    )
    if config_error := resolved_cfg["wb_cfg"].get("_config_error"):
        raise RuntimeError(f"Cannot use the workbench configuration: {config_error}")
    eff = resolved_cfg["effective"]
    req_cfg_mode = cli_config_mode or eff.get("config_mode") or "isolated"
    effective_config_mode = resolve_config_mode(req_cfg_mode, no_worker_profile, quiet)
    if probe_minimal and effective_config_mode != "isolated":
        raise RuntimeError("Isolated configuration is required for a connectivity probe.")
    eff_mode = "read-only" if probe_minimal or review_target is not None else eff.get("mode") or "write"
    sandbox = "read-only" if (subcommand == "review" or eff_mode == "read-only") else "workspace-write"
    structured = allow_schema and not raw
    if structured and not DEFAULT_SCHEMA.is_file():
        raise RuntimeError(f"Structured handoff schema is missing: {DEFAULT_SCHEMA}")
    capabilities = probe_cli_capabilities(codex_bin, env=build_worker_env(chome, ddir))
    capability_warning = None
    if not capabilities["probed"]:
        raise RuntimeError(
            "Unable to verify Codex CLI capabilities (`codex exec --help` failed or returned unrecognized output); refusing to launch."
        )
    supported = set(capabilities["flags"])
    if attachments and "image" not in capabilities["resume_flags" if subcommand == "resume" else "flags"]:
        raise ValueError(f"unsupported_image_flag: this Codex CLI does not support images for {subcommand}.")
    required = {"sandbox"}
    if effective_config_mode == "isolated":
        required.add("ignore_user_config")
    if allow_json:
        required.add("json")
    if structured:
        required.add("output_schema")
    if allow_ephemeral and not persist:
        required.add("ephemeral")
    missing = sorted("--" + name.replace("_", "-") for name in required - supported)
    if missing:
        raise RuntimeError("Incompatible Codex CLI; required flags are missing: " + ", ".join(missing))
    if allow_thread_source and subcommand == "exec" and "thread_source" not in supported:
        allow_thread_source = False
        capability_warning = "Codex CLI does not support --thread-source; omitting the optional display marker."
        _LOG.warning(capability_warning)
    cmd = _codex_launcher(codex_bin)
    if allow_search and search:
        cmd.append("--search")
    cmd.append("exec")
    meta: dict[str, Any] = {
        "requested": resolved_cfg["requested"],
        "effective": {**eff, "config_mode": effective_config_mode, "mode": eff_mode},
        "catalog_path": resolved_cfg["catalog_path"],
        "warnings": list(resolved_cfg["warnings"]),
        "whitelisted_keys": [],
        "redacted_overrides": {},
        "images": attachments,
        "review_target": dict(review_target) if review_target is not None else None,
    }
    extra_instructions = resolved_cfg.get("preset_instructions")
    worker_profile_path = chome / "worker.config.toml"
    if effective_config_mode == "isolated":
        cmd.append("--ignore-user-config")
        overrides, iso_meta = codex_catalog.collect_isolated_overrides(
            chome,
            ddir,
            cli_model=cli_model,
            cli_provider=cli_provider,
            cli_effort=cli_effort,
            preset=preset,
            cli_mode=eff_mode,
            cli_config_mode=effective_config_mode,
            extra_instructions=extra_instructions,
            probe_minimal=probe_minimal,
            resolved_config={**resolved_cfg, "effective": meta["effective"]},
            out_secret_env=out_secret_env,
        )
        for key, val in overrides:
            cmd.extend(["-c", f"{key}={codex_catalog.to_toml_literal(val)}"])
        meta["whitelisted_keys"] = iso_meta["whitelisted_keys"]
        meta["redacted_overrides"] = iso_meta["redacted_overrides"]
        meta["provider_keys"] = iso_meta["provider_keys"]
        meta["warnings"] = iso_meta["warnings"]
    elif effective_config_mode == "profile":
        if worker_profile_path.is_file():
            cmd.extend(["-p", "worker"])
        if eff.get("model"):
            cmd.extend(["-m", str(eff["model"])])
        if eff.get("provider"):
            cmd.extend(["-c", f"model_provider={codex_catalog.to_toml_literal(eff['provider'])}"])
        if eff.get("effort"):
            cmd.extend(["-c", f"model_reasoning_effort={codex_catalog.to_toml_literal(eff['effort'])}"])
    else:  # inherit
        if eff.get("model"):
            cmd.extend(["-m", str(eff["model"])])
        if eff.get("provider"):
            cmd.extend(["-c", f"model_provider={codex_catalog.to_toml_literal(eff['provider'])}"])
        if eff.get("effort"):
            cmd.extend(["-c", f"model_reasoning_effort={codex_catalog.to_toml_literal(eff['effort'])}"])
    if effective_config_mode in ("profile", "inherit"):
        wb_cfg = resolved_cfg["wb_cfg"]
        worker_cfg = resolved_cfg["worker_cfg"]
        active_provider = eff.get("provider")
        if isinstance(active_provider, str) and active_provider:
            merged_provider = codex_catalog._merged_provider_config(
                resolved_cfg.get("base_cfg") or {}, worker_cfg or {}, active_provider,
            )
            raw_base_url = merged_provider.get("base_url")
            if isinstance(raw_base_url, str) and raw_base_url.strip():
                codex_catalog.validate_secret_free_url(
                    raw_base_url, label=f"model_providers.{active_provider}.base_url",
                )
            raw_qparams = merged_provider.get("query_params")
            if isinstance(raw_qparams, Mapping):
                for q_key in raw_qparams:
                    if isinstance(q_key, str) and codex_catalog._is_sensitive_query_key(q_key):
                        raise ValueError(f"model_providers.{active_provider}.query_params.{q_key} must not contain credentials.")
        cmd.extend(["-c", "features.browser_use=false", "-c", "features.computer_use=false"])
        allow_nested = bool((wb_cfg.get("mapping") or {}).get("allow_nested_subagents", False))
        if not allow_nested:
            cmd.extend(["-c", "agents.enabled=false"])
            cmd.extend(["-c", "features.multi_agent=false", "-c", "features.multi_agent_v2=false"])
        dev_inst = codex_catalog.build_worker_developer_instructions(
            worker_cfg, allow_nested=allow_nested, extra_instructions=extra_instructions,
        )
        cmd.extend(["-c", f"developer_instructions={codex_catalog.to_toml_literal(dev_inst)}"])
    # 同线程可在结构化交接和用户自然语言续聊之间切换。冻结原始策略后再切换本轮格式。
    raw_overrides = []
    for index, arg in enumerate(cmd[:-1]):
        if arg != "-c":
            continue
        override = cmd[index + 1]
        raw_overrides.append(override)
        if raw and override.startswith("developer_instructions="):
            instructions = codex_catalog.raw_output_instructions(json.loads(override.partition("=")[2]))
            cmd[index + 1] = "developer_instructions=" + codex_catalog.to_toml_literal(instructions)
            if "developer_instructions" in meta["redacted_overrides"]:
                meta["redacted_overrides"]["developer_instructions"] = codex_catalog.redact_value_for_key(
                    "developer_instructions", instructions,
                )
    if effective_config_mode == "isolated" and iso_meta.get("forwarded_env_digest"):
        raw_overrides.append("forwarded-env:" + iso_meta["forwarded_env_digest"])
    meta["raw_overrides_digest"] = hashlib.sha256(
        json.dumps(raw_overrides, ensure_ascii=True, separators=(",", ":")).encode("ascii")
    ).hexdigest()
    if capability_warning:
        meta["warnings"].append(capability_warning)
    cmd.extend(["-s", sandbox])
    cmd.extend(["-C", str(cwd)])
    for extra_dir in extra_dirs:
        cmd.extend(["--add-dir", extra_dir])
    if probe_minimal or (check_git and not is_git_repo(cwd)):
        cmd.append("--skip-git-repo-check")
    if allow_thread_source and subcommand == "exec":
        cmd.extend(["--thread-source", "subagent"])
    if allow_ephemeral and not persist:
        cmd.append("--ephemeral")
    if structured:
        cmd.extend(["--output-schema", str(DEFAULT_SCHEMA)])
    image_flags = [f"--image={path}" for path in image_args]
    if not (resume_session_id or resume_last or fork_session_id):
        cmd.extend(image_flags)
    if allow_json:
        cmd.append("--json")
    cmd.extend(["-o", str(output_file)])
    if subcommand == "review":
        cmd.append("review")
    if review_target is not None:
        kind = review_target["kind"]
        if kind == "uncommitted":
            cmd.append("--uncommitted")
        elif kind == "base":
            cmd.extend(["--base", review_target["ref"]])
        else:
            cmd.extend(["--commit", review_target["sha"]])
    if resume_session_id or resume_last:
        cmd.extend(["resume", *image_flags])
    if resume_last:
        cmd.append("--last")
    if resume_last:
        cmd.append("-")
    elif resume_session_id:
        cmd.extend([resume_session_id, "-"])
    elif fork_session_id:
        cmd.extend(["fork", *image_flags, fork_session_id, "-"])
    elif subcommand == "exec":
        cmd.append("-")

    _validate_launcher_args(cmd)
    return LaunchPlan(cmd, meta)

def classify_terminal_result(
    *, raw: bool, exit_code: int, timed_out: bool, cancelled: bool, parsed_result: Any, error: str | None,
) -> tuple[str, str | None]:
    if cancelled:
        return "cancelled", "Cancelled by user."
    if timed_out:
        return "error", error or "Timed out."
    if exit_code != 0:
        return "error", error or f"codex exited with code {exit_code}"
    if raw:
        return "done", None
    if isinstance(parsed_result, dict):
        required = {"status", "summary", "changed_files", "verification", "risks", "next_steps"}
        if (set(parsed_result) == required and parsed_result.get("status") in ("done", "partial", "blocked")
                and isinstance(parsed_result.get("summary"), str) and parsed_result["summary"].strip()
                and all(isinstance(parsed_result.get(key), list) for key in required - {"status", "summary"})):
            status = parsed_result["status"]
            return status, truncate_text(parsed_result["summary"], 300) if status != "done" else None
    return "error", "Structured handoff output missing required fields or invalid schema"

@contextmanager
def run_state_lock(state_path: Path, *, lock_name: str = ".state.lock", timeout: float = 30.0) -> Iterator[None]:
    # 本地互斥和文件锁共用一个期限，等待者也持有引用，避免拆出两把同名锁。
    lock_path = state_path.with_name(lock_name)
    lock_key = os.path.normcase(os.path.abspath(lock_path))
    deadline = time.monotonic() + max(0.0, timeout)
    with _RUN_STATE_LOCKS_GUARD:
        process_lock, refs = _RUN_STATE_LOCKS.get(lock_key) or (threading.Lock(), 0)
        _RUN_STATE_LOCKS[lock_key] = (process_lock, refs + 1)
    acquired = False
    try:
        acquired = process_lock.acquire(timeout=max(0.0, deadline - time.monotonic()))
        if not acquired:
            raise TimeoutError(errno.ETIMEDOUT, f"Timed out waiting for local lock {lock_name}")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            info = lock_path.lstat()
        except FileNotFoundError:
            info = None
        if info is not None and (not stat.S_ISREG(info.st_mode)
                                 or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise ValueError("Lock path must be a regular file, not a link or reparse point.")
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        fd = os.open(lock_path, flags, 0o600)
        try:
            opened = os.fstat(fd)
            if not stat.S_ISREG(opened.st_mode) or (info is not None and not os.path.samestat(info, opened)):
                raise ValueError("Lock file changed during open.")
            delay = 0.005
            while True:
                try:
                    if os.name == "nt":
                        import msvcrt
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                        raise
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError(errno.ETIMEDOUT, f"Timed out waiting for file lock {lock_name}") from exc
                    time.sleep(min(remaining, delay))
                    delay = min(0.05, delay * 2)
            try:
                yield
            finally:
                if os.name == "nt":
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
    finally:
        if acquired:
            process_lock.release()
        with _RUN_STATE_LOCKS_GUARD:
            _, refs = _RUN_STATE_LOCKS[lock_key]
            if refs == 1:
                del _RUN_STATE_LOCKS[lock_key]
            else:
                _RUN_STATE_LOCKS[lock_key] = (process_lock, refs - 1)

def read_run_cancellation(state_path: Path) -> dict[str, Any] | None:
    flag_path = state_path.with_name("cancel.flag")
    if flag_path.is_symlink() or not flag_path.is_file():
        return None
    flag = codex_catalog._read_json_object(flag_path, reject_symlink=True)
    # 空文件、损坏 JSON 和单独的归因字段都不是取消证据。不要把非法时间传给快照计算。
    reason, timestamp = flag.get("reason"), flag.get("cancelled_at")
    if not isinstance(reason, str) or not reason.strip():
        flag.pop("reason", None)
    if type(timestamp) not in (int, float) or not 0 < timestamp <= sys.float_info.max:
        flag.pop("cancelled_at", None)
    return flag if "reason" in flag or "cancelled_at" in flag else None

def apply_run_cancellation(payload: dict[str, Any], flag: dict[str, Any]) -> None:
    finished_at = flag.get("cancelled_at")
    if type(finished_at) not in (int, float):
        finished_at = time.time()
    reason = flag.get("reason")
    for source, target in (("actor", "cancel_actor"), ("cancel_reason", "cancel_reason"), ("reason_code", "reason_code")):
        if flag.get(source):
            payload[target] = flag[source]
    payload.update(status="cancelled", ok=False, pid=None, remaining_timeout_sec=None, in_flight_command=None,
                   health="healthy", health_reason=None, idle_sec=None, finished_at=finished_at, updated_at=finished_at,
                   error=reason if isinstance(reason, str) and reason else "Cancelled by user.")
    if not payload.get("raw"):
        review = payload.get("review_result")
        if isinstance(review, dict) and review.get("verdict") == "inconclusive":
            payload["result"] = review
        else:
            payload["result"] = None
            if "review_result" in payload:
                payload["review_result"] = None
        if "diagnostic_output" in payload:
            payload["diagnostic_output"] = None
    if isinstance(started_at := payload.get("started_at"), (int, float)):
        payload["duration_sec"] = payload["elapsed_sec"] = round(max(0.0, finished_at - started_at), 2)

def write_run_snapshot(
    state_path: Path, payload: dict[str, Any], *, preserve_cancelled: bool = True,
) -> dict[str, Any] | None:
    """Persist a snapshot without replacing a cancellation committed by another process."""
    with run_state_lock(state_path):
        flag = read_run_cancellation(state_path)
        if flag is not None:
            apply_run_cancellation(payload, flag)
            if preserve_cancelled and codex_catalog._read_json_object(state_path).get("status") == "cancelled":
                return flag
        codex_catalog.atomic_write_text(state_path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        return flag

class PanelStateSyncer:
    """Best-effort atomic sync of live CLI run progress into the Agy Codex MCP panel runs dir."""

    def __init__(self, runs_dir: Path, meta: dict[str, Any]) -> None:
        self.run_id = str(meta["run_id"])
        self.owner_instance_id = uuid.uuid4().hex
        self.state_path = runs_dir / self.run_id / "state.json"
        self.events_path = runs_dir / self.run_id / "events.jsonl"
        self.started_at = float(meta.get("started_at") or time.time())
        self._last_state_write = 0.0
        self.seq = 0
        prompt_str = redact_credentials_text(meta.get("prompt"))
        cwd_str = str(meta.get("cwd") or ".")
        self.state: dict[str, Any] = {
            "run_id": self.run_id,
            "source": "cli",
            "pid": None,
            "process_create_time": None,
            "owner_instance_id": None,
            "owner_pid": os.getpid(),
            "owner_process_create_time": get_process_create_time(os.getpid()),
            "ok": False,
            "status": "running",
            "title": redact_credentials_text(meta.get("title")) or derive_short_title(prompt_str, 16),
            "role": meta.get("role")
            or ("只读探索" if meta.get("mode") == "read-only" else "代码实现"),
            "work_digest": truncate_text(prompt_str, 120),
            "parent_session_id": meta.get("parent_session_id") or "default",
            "parent_session_title": meta.get("parent_session_title") or Path(cwd_str).name,
            "closed": False,
            "closed_at": None,
            "closed_by": None,
            "cwd": meta.get("cwd"),
            "mode": meta.get("mode"),
            "config_mode": meta.get("config_mode"),
            "model": meta.get("model"),
            "provider": meta.get("provider"),
            "effort": meta.get("effort"),
            "preset": meta.get("preset"),
            "persist": bool(meta.get("persist", False)),
            "requested": meta.get("requested"),
            "effective": meta.get("effective"),
            "observed": {"model": None, "effort": None},
            "warnings": meta.get("warnings") or [],
            "prompt_preview": prompt_str[:180],
            "started_at": self.started_at,
            "finished_at": None,
            "elapsed_sec": 0.0,
            "duration_sec": None,
            "exit_code": None,
            "session_id": None,
            "tokens_used": None,
            "usage": None,
            "usage_source": "none",
            "worktree": meta.get("worktree"),
            "result": None,
            "error": None,
            "log_file": meta.get("log_file"),
            "output_file": meta.get("output_file"),
        }

    def write(self, *, force: bool = False) -> None:
        now_mono = time.monotonic()
        if not force and (now_mono - self._last_state_write) < 0.25:
            return
        try:
            if self.state["duration_sec"] is None:
                self.state["elapsed_sec"] = round(max(0.0, time.time() - self.started_at), 2)
            payload = {**self.state, "seq": self.seq}
            if write_run_snapshot(self.state_path, payload) is not None:
                payload.pop("seq")
                self.state.update(payload)
            self._last_state_write = time.monotonic()
        except (OSError, ValueError):
            pass

    def append_event(self, payload: dict[str, Any]) -> None:
        self.seq += 1
        payload["seq"] = self.seq
        payload.setdefault("ts", round(max(0.0, time.time() - self.started_at), 2))
        try:
            self.events_path.parent.mkdir(parents=True, exist_ok=True)
            with self.events_path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(payload, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def was_cancelled_externally(self) -> bool:
        return read_run_cancellation(self.state_path) is not None

def emit_progress(quiet: bool, message: str) -> None:
    if not quiet:
        print(f"[codex] {message}", file=sys.stderr, flush=True)

def run_codex(
    cmd: list[str],
    log_file: Path,
    output_file: Path,
    timeout: int | None,
    *,
    quiet: bool,
    fallback_model: str | None = None,
    panel_meta: dict[str, Any] | None = None,
    data_dir: Path | str | None = None,
    stdin_prompt: str | None = None,
    raw: bool = False,
    cwd: Path | None = None,
    codex_home: Path | None = None,
    worktree: Mapping[str, str] | None = None,
    extra_env: Mapping[str, str] | None = None,
    native_review: bool = False,
) -> dict[str, Any]:
    """Execute Codex CLI via Popen, stream milestones to stderr, and capture telemetry."""
    env = build_worker_env(get_codex_home(codex_home), get_plugin_data_dir(data_dir), cwd, worktree=worktree)
    if extra_env:
        env.update(extra_env)
    start = time.monotonic()
    timed_out = False
    fallback = parse_telemetry("")
    token_header = False
    review_block: str | None = None

    syncer = (
        PanelStateSyncer(get_shared_runs_dir(data_dir), panel_meta)
        if panel_meta is not None
        else None
    )

    session_id: str | None = None
    last_agent_message = ""
    worker_error: str | None = None
    observed_model: str | None = None
    observed_effort: str | None = None
    usage_totals = {
        "input_tokens": 0,
        "cached_input_tokens": 0,
        "output_tokens": 0,
        "reasoning_output_tokens": 0,
    }
    saw_usage = False

    popen_kwargs: dict[str, Any] = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT,
        "stdin": subprocess.PIPE if stdin_prompt is not None else subprocess.DEVNULL,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "bufsize": 1,
        "env": child_process_env(env),
    }
    if os.name != "nt":
        popen_kwargs["start_new_session"] = True
    else:
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    try:
        proc = subprocess.Popen(cmd, **popen_kwargs)
    except (OSError, ValueError):
        if worktree is not None and not rollback_new_worktree(worktree):
            _LOG.warning("Could not roll back the new worktree: %s", worktree["path"])
        raise
    finish_lock = threading.Lock()
    finishing = False

    def on_timeout() -> None:
        nonlocal timed_out
        with finish_lock:
            if finishing or proc.poll() is not None:
                return
            timed_out = True
        terminate_process_tree(proc, force=True)
        emit_progress(quiet, f"timeout after {timeout}s; terminating process tree")

    timer: threading.Timer | None = None
    writer: threading.Thread | None = None
    log_stream = None
    try:
        if timeout and timeout > 0:
            timer = threading.Timer(timeout, on_timeout)
            timer.daemon = True
            timer.start()
        if syncer is not None:
            syncer.state.update(
                pid=proc.pid,
                process_create_time=get_process_create_time(proc.pid),
                owner_instance_id=syncer.owner_instance_id,
                owner_pid=os.getpid(),
                owner_process_create_time=get_process_create_time(os.getpid()),
            )
            syncer.write(force=True)
        log_stream = log_file.open("w", encoding="utf-8", newline="\n", buffering=1)
        if stdin_prompt is not None:
            # 子进程可能先写满 stdout 才读 stdin；主线程须立即排空输出，不能同步写提示。
            writer = threading.Thread(target=write_prompt_to_stdin, args=(proc, stdin_prompt),
                                      name="agy-codex-stdin", daemon=True)
            writer.start()
        assert proc.stdout is not None
        extra_secrets = tuple((extra_env or {}).values())
        for raw_line in proc.stdout:
            raw_line = redact_secret_values(raw_line, extra_secrets)
            safe_line = redact_credentials_text(raw_line)
            log_stream.write(safe_line)
            stripped = raw_line.strip()
            if native_review:
                if stripped.lower() == "codex":
                    review_block = ""
                elif review_block is not None and len(review_block) < 16000:
                    review_block += safe_line[:16000 - len(review_block)]
            if not stripped:
                continue
            if token_header:
                count = _safe_nonneg_int(stripped.replace(",", ""))
                if count is not None:
                    fallback["tokens_used"] = count
            token_header = stripped.lower() == "tokens used"
            if stripped.startswith(("session id:", "model:", "reasoning effort:")):
                for key, value in parse_telemetry(stripped).items():
                    if value is not None and fallback[key] is None:
                        fallback[key] = value

            if not native_review and stripped.startswith("{"):
                try:
                    event = json.loads(stripped, parse_constant=codex_catalog._reject_json_constant)
                except (ValueError, TypeError, RecursionError):
                    event = None
                if isinstance(event, dict):
                    etype = event.get("type")
                    if isinstance(event.get("model"), str) and event["model"].strip():
                        observed_model = event["model"].strip()
                    if isinstance(event.get("reasoning_effort"), str) and event["reasoning_effort"].strip():
                        observed_effort = event["reasoning_effort"].strip()
                    if etype == "thread.started":
                        tid = event.get("thread_id")
                        if isinstance(tid, str) and tid:
                            session_id = tid
                            emit_progress(quiet, f"session={tid}")
                            if syncer is not None:
                                syncer.state["session_id"] = tid
                                syncer.append_event({"kind": "session", "session_id": tid})
                                syncer.write(force=True)
                    elif etype in ("item.started", "item.completed"):
                        item = event.get("item")
                        if not isinstance(item, dict):
                            continue
                        item_id = str(item.get("id") or "")
                        itype = str(item.get("type") or "")
                        if itype == "command_execution":
                            raw_cmd = redact_credentials_text(str(item.get("command") or ""))
                            cmd_txt = truncate_text(raw_cmd, 100)
                            if etype == "item.started":
                                emit_progress(quiet, f"run: {cmd_txt}")
                            else:
                                emit_progress(
                                    quiet, f"done (exit={item.get('exit_code')}): {cmd_txt}"
                                )
                            if syncer is not None:
                                syncer.append_event(
                                    {
                                        "kind": "command",
                                        "item_id": item_id,
                                        "command": raw_cmd,
                                        "display_command": strip_shell_wrapper(raw_cmd),
                                        "status": str(item.get("status") or ""),
                                        "exit_code": item.get("exit_code"),
                                        "output": redact_credentials_text(item.get("aggregated_output"))[:12000],
                                    }
                                )
                                syncer.write()
                        elif itype == "file_change":
                            if etype == "item.completed":
                                emit_progress(quiet, itype)
                            if syncer is not None:
                                changes = item.get("changes")
                                if not isinstance(changes, list):
                                    continue
                                norm_changes = [
                                    {
                                        "path": str(c.get("path") or ""),
                                        "kind": str(c.get("kind") or "modify"),
                                    }
                                    for c in changes
                                    if isinstance(c, dict)
                                ]
                                syncer.append_event(
                                    {
                                        "kind": "file_change",
                                        "item_id": item_id,
                                        "status": str(item.get("status") or ""),
                                        "changes": norm_changes,
                                    }
                                )
                                syncer.write()
                        elif itype == "agent_message" and etype == "item.completed":
                            txt = item.get("text")
                            if isinstance(txt, str):
                                last_agent_message = txt
                                if syncer is not None and txt.strip() and not is_structured_handoff_text(txt):
                                    syncer.append_event(
                                        {
                                            "kind": "commentary",
                                            "item_id": item_id,
                                            "text": redact_credentials_text(txt.strip()),
                                        }
                                    )
                                    syncer.write()
                        elif itype == "mcp_tool_call":
                            mcp_ev, obs_m, obs_e = extract_mcp_tool_call_event(item)
                            if obs_m:
                                observed_model = obs_m
                            if obs_e:
                                observed_effort = obs_e
                            if etype == "item.started":
                                emit_progress(quiet, f"mcp: {mcp_ev['display_command']}")
                            else:
                                emit_progress(
                                    quiet,
                                    f"mcp done (exit={mcp_ev['exit_code']}): {mcp_ev['display_command']}",
                                )
                            if syncer is not None:
                                syncer.append_event(mcp_ev)
                                syncer.write()
                        elif etype == "item.completed" and itype:
                            emit_progress(quiet, itype)
                    elif etype == "turn.completed":
                        u = event.get("usage")
                        if isinstance(u, dict):
                            counts = {key: _safe_nonneg_int(u.get(key)) for key in usage_totals}
                            if all(value is None for value in counts.values()):
                                continue
                            saw_usage = True
                            turn_usage = {key: value or 0 for key, value in counts.items()}
                            for key, value in turn_usage.items():
                                usage_totals[key] += value
                            in_t, c_t, out_t = (turn_usage[key] for key in ("input_tokens", "cached_input_tokens", "output_tokens"))
                            emit_progress(
                                quiet, f"turn done (in={in_t}, cached={c_t}, out={out_t})"
                            )
                            if syncer is not None:
                                syncer.state["usage"] = dict(usage_totals)
                                syncer.state["usage_source"] = "turn.completed"
                                syncer.state["tokens_used"] = (
                                    usage_totals["input_tokens"] + usage_totals["output_tokens"]
                                )
                                syncer.append_event(
                                    {
                                        "kind": "turn_done",
                                        "usage": turn_usage,
                                    }
                                )
                                syncer.write()
                    elif etype in ("error", "turn.failed"):
                        err_obj = event.get("error")
                        msg = (
                            event.get("message")
                            or (err_obj.get("message") if isinstance(err_obj, dict) else None)
                            or stripped
                        )
                        worker_error = redact_credentials_text(str(msg))
                        emit_progress(quiet, f"error: {truncate_text(worker_error, 160)}")
                        if syncer is not None:
                            syncer.state["error"] = worker_error
                            syncer.append_event({"kind": "error", "message": worker_error})
                            syncer.write(force=True)
                    continue

            if "ERROR" in stripped or "fatal" in stripped.lower():
                stripped = safe_line.strip()
                emit_progress(quiet, truncate_text(stripped, 160))
                if syncer is not None:
                    syncer.append_event({"kind": "log", "text": stripped})
                    syncer.write(force=True)

        proc.wait()
        if timed_out:
            log_stream.write(f"\n[codex_run] Timed out after {timeout}s\n")
    finally:
        with finish_lock:
            finishing = True
        if timer is not None:
            timer.cancel()
        if proc.poll() is None:
            terminate_process_tree(proc, force=True)
            with suppress(OSError, subprocess.TimeoutExpired):
                proc.wait(timeout=5)
        if writer is not None and writer.ident is not None:
            writer.join(timeout=1)
        elif proc.stdin is not None:
            with suppress(OSError, ValueError):
                proc.stdin.close()
        if proc.stdout is not None:
            with suppress(OSError, ValueError):
                proc.stdout.close()
        if log_stream is not None:
            log_stream.close()

    exit_code = 124 if timed_out else (proc.returncode if proc.returncode is not None else 1)
    duration_sec = round(time.monotonic() - start, 2)
    raw_output = output_file.read_text(encoding="utf-8", errors="replace").strip() if output_file.is_file() else ""
    cancelled = syncer is not None and syncer.was_cancelled_externally()
    if native_review:
        import codex_handoff
        review = codex_handoff.decode_native_review(
            raw_output, review_block or "", target={}, exit_code=exit_code, timed_out=timed_out, cancelled=cancelled,
        )
        parsed_result, handoff_warnings = review["summary"], []
        if review["failed"]:
            worker_error = review["summary"]
        elif review["findings"]:
            parsed_result = codex_handoff.clean_review_text(raw_output or review_block or "")
    else:
        try:
            parsed_result, handoff_warnings = resolve_handoff_output(
                raw_output, last_agent_message, raw=raw, exit_code=exit_code, timed_out=timed_out, cancelled=cancelled,
            )
        except (ValueError, TypeError, RecursionError):
            parsed_result, handoff_warnings = None, ["Invalid handoff output."]

    resolved_session = session_id or fallback["session_id"]
    resolved_tokens = (
        usage_totals["input_tokens"] + usage_totals["output_tokens"]
        if saw_usage
        else fallback["tokens_used"]
    )
    obs_model = observed_model or fallback["model"]
    obs_effort = observed_effort or fallback["effort"]
    resolved_model = obs_model or fallback_model

    handoff_summary = parsed_result.get("summary") if isinstance(parsed_result, dict) else None
    if not isinstance(handoff_summary, str) or not handoff_summary.strip():
        handoff_summary = None
    final_status, err_msg = classify_terminal_result(
        raw=raw, exit_code=exit_code, timed_out=timed_out,
        cancelled=cancelled, parsed_result=parsed_result,
        error=f"Timed out after {timeout}s" if timed_out else worker_error,
    )
    if native_review and worker_error and final_status == "done":
        final_status, err_msg = "error", worker_error
    if syncer is not None:
        digest_src = handoff_summary or err_msg or str(syncer.state.get("work_digest") or "")
        syncer.state.update(
            {
                "pid": None,
                "ok": final_status == "done",
                "status": final_status,
                "model": resolved_model,
                "observed": {"model": obs_model, "effort": obs_effort},
                "work_digest": truncate_text(digest_src, 120),
                "finished_at": time.time(),
                "duration_sec": duration_sec,
                "elapsed_sec": duration_sec,
                "exit_code": exit_code,
                "session_id": resolved_session,
                "tokens_used": resolved_tokens,
                "usage": dict(usage_totals) if saw_usage else None,
                "result": parsed_result,
                "warnings": [*syncer.state["warnings"], *handoff_warnings],
                "error": err_msg,
            }
        )
        syncer.write(force=True)
        final_status, err_msg = syncer.state["status"], syncer.state["error"]

    summary: dict[str, Any] = {
        "ok": final_status == "done",
        "status": final_status,
        "exit_code": exit_code,
        "timed_out": timed_out,
        "duration_sec": duration_sec,
        "model": resolved_model,
        "observed": {"model": obs_model, "effort": obs_effort},
        "session_id": resolved_session,
        "tokens_used": resolved_tokens,
        "usage_source": "turn.completed" if saw_usage else "none",
        "result": parsed_result,
        "warnings": handoff_warnings,
        "error": err_msg,
        "output_file": str(output_file),
        "log_file": str(log_file),
    }
    if saw_usage:
        summary["usage"] = usage_totals
    return summary

# Compatibility facade: these imports intentionally remain on codex_run so legacy
# callers and mock.patch("codex_run.<name>") targets keep working.
from codex_process import (  # noqa: E402,F401
    child_process_env, _cli_install_dirs, find_codex_bin, find_npm_bin, _npm_codex_package, _npm_codex_exe, _codex_launcher,
    _silent_subprocess_kwargs, _PROCESS_QUERY_LIMITED_INFORMATION, _STILL_ACTIVE, _open_windows_process,
    _windows_process_exit_status, _windows_process_is_alive, _windows_process_create_time, is_pid_alive,
    get_process_create_time, process_identity_status, has_process_identity, terminate_verified_process,
    terminate_process_tree, _CLI_CAPABILITIES, _DEFAULT_RUN_CAPABILITIES, _CLI_PROBE_CACHE, _CLI_PROBE_LOCK,
    _CLI_OPTION_RE, clear_cli_probe_cache, probe_cli_capabilities, _APP_SERVER_PROBE_CACHE, supports_app_server,
)
from codex_git import (  # noqa: E402,F401
    worktree_safe_git_dirs, _read_git_config_entries, _merge_git_config_safe_dirs, _write_git_config_entries,
    build_exec_env, find_git_bin, build_worker_env, _git_invocation, run_git, run_git_limited, is_git_repo,
    get_git_root, _normal_repo_safe_git_dirs, get_worktree_root, create_isolated_worktree, rollback_new_worktree,
    relocate_command_cwd, extract_shell_env_policy, apply_worktree_git_safe_dirs, _GIT_OID_RE, _review_git,
    compute_uncommitted_fingerprint, validate_review_target,
)
from codex_doctor import (  # noqa: E402,F401
    _check_image_path_syntax, _windows_drive_is_remote, check_image_inputs, _open_local_image,
    _image_fd_matches_path, _check_no_remote_reparse_ancestors, validate_image_attachments,
    preview_command_report, doctor_report, run_doctor,
)

def add_shared_options(parser: argparse.ArgumentParser, default_mode: str | None = None) -> None:
    parser.add_argument("-C", "--cwd", default=".", help="Working directory for Codex.")
    parser.add_argument(
        "--mode",
        choices=["write", "read-only"],
        default=default_mode,
        help="Sandbox mode (`write` or `read-only`).",
    )
    parser.add_argument(
        "--config-mode",
        choices=["isolated", "profile", "inherit"],
        default=None,
        help="Config isolation mode: isolated, profile, or inherit.",
    )
    parser.add_argument("-m", "--model", default=None, help="Override Codex model.")
    parser.add_argument("--provider", default=None, help="Override Codex model_provider.")
    parser.add_argument("--effort", default=None, help="Override model_reasoning_effort.")
    parser.add_argument("--preset", default=None, help="Role preset (explore/coding/frontend/review/debug/fast).")
    parser.add_argument("--persist", action="store_true", help="Keep session on disk (disable --ephemeral).")
    parser.add_argument("--add-dir", action="append", default=[], help="Extra writable directory.")
    parser.add_argument("--raw", action="store_true", help="Disable JSON output schema.")
    parser.add_argument("--search", action="store_true", help="Enable live web search.")
    parser.add_argument("--no-worker-profile", action="store_true", help="Alias for `--config-mode inherit`.")
    parser.add_argument("--quiet", action="store_true", help="Suppress live stderr progress milestones.")
    parser.add_argument("--no-panel-sync", action="store_true", help="Disable live sync to panel.")
    parser.add_argument("--timeout", type=int, default=600, help="Timeout in seconds (default: 600).")
    parser.add_argument("--log-dir", default=str(DEFAULT_LOG_ROOT), help="Directory for run logs.")

def main() -> int:
    parser = argparse.ArgumentParser(description="Orchestrate OpenAI Codex CLI cleanly (Agy Codex).")
    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    p_exec = subparsers.add_parser("exec", help="Run a new non-interactive Codex task.")
    add_shared_options(p_exec, default_mode=None)
    p_exec.add_argument(
        "--worktree",
        nargs="?",
        const="",
        default=None,
        metavar="NAME",
        help="Run inside an isolated Git worktree.",
    )
    p_exec.add_argument("-i", "--image", action="append", help="Attach a local PNG or JPEG.")
    p_exec.add_argument("--prompt", default=None, help="Task prompt.")
    p_exec.add_argument("--prompt-file", default=None, help="File containing the task prompt.")

    p_resume = subparsers.add_parser("resume", help="Resume an existing Codex session.")
    add_shared_options(p_resume, default_mode=None)
    p_resume.add_argument("session_id", nargs="?", default=None, help="Session ID to resume.")
    p_resume.add_argument("--last", action="store_true", help="Resume the most recent session.")
    p_resume.add_argument("-i", "--image", action="append", help="Attach a local PNG or JPEG.")
    p_resume.add_argument("--prompt", default=None, help="Follow-up instructions.")
    p_resume.add_argument("--prompt-file", default=None, help="File containing follow-up instructions.")

    p_review = subparsers.add_parser("review", help="Run a read-only code review.")
    add_shared_options(p_review, default_mode="read-only")
    review_targets = p_review.add_mutually_exclusive_group()
    review_targets.add_argument("--base", default=None, help="Review changes against a base branch.")
    review_targets.add_argument("--commit", default=None, help="Review a specific commit SHA.")
    review_targets.add_argument("--uncommitted", action="store_true", help="Review uncommitted changes.")
    p_review.add_argument("--prompt", default=None, help="Custom review instructions.")
    p_review.add_argument("--prompt-file", default=None, help="File containing custom review instructions.")

    subparsers.add_parser("doctor", help="Check local Codex CLI, auth, catalog, config, and SQLite health.")

    p_models = subparsers.add_parser("models", help="List visible Codex models, providers, and presets.")
    p_models.add_argument("--query", default="", help="Filter models by slug/display name.")
    p_models.add_argument("--provider", default="", help="Filter models by provider.")
    p_models.add_argument("--exclude-filtered", action="store_true", help="Hide excluded_models entries.")

    p_preview = subparsers.add_parser("preview", help="Dry-run preview of resolved Codex flags (redacted).")
    p_preview.add_argument("-m", "--model", default=None)
    p_preview.add_argument("--provider", default=None)
    p_preview.add_argument("--effort", default=None)
    p_preview.add_argument("--preset", default=None)
    p_preview.add_argument("--config-mode", choices=["isolated", "profile", "inherit"], default=None)
    p_preview.add_argument("--mode", choices=["write", "read-only"], default=None)

    args = parser.parse_args()
    if args.subcommand == "doctor":
        return run_doctor()
    if args.subcommand == "models":
        res = dict(
            codex_catalog.discover_models_and_config(
                get_codex_home(), get_plugin_data_dir(),
                query=args.query,
                provider=args.provider,
                include_hidden=False,
                include_excluded=not args.exclude_filtered,
            )
        )
        res.pop("hidden_models_count", None)
        res["all_models_count"] = res["visible_models_count"]
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if args.subcommand == "preview":
        res = preview_command_report(
            model=args.model,
            provider=args.provider,
            effort=args.effort,
            preset=args.preset,
            config_mode=args.config_mode,
            mode=args.mode,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    images = getattr(args, "image", None)
    check_image_inputs(images, args.cwd, args.add_dir)
    with ExitStack() as cleanup:
        staging_dir = Path(cleanup.enter_context(tempfile.TemporaryDirectory(prefix="agy-codex-images-"))) if images else None
        return _run_cli_task(args, images, staging_dir)

def _run_cli_task(args: argparse.Namespace, images: list[str] | None, staging_dir: Path | None) -> int:
    codex_bin = find_codex_bin()
    codex_home = get_codex_home()
    data_dir = get_plugin_data_dir()
    resolved = codex_catalog.resolve_effective_run_config(
        codex_home, data_dir, cli_model=args.model, cli_provider=args.provider, cli_effort=args.effort,
        preset=args.preset, cli_mode="read-only" if args.subcommand == "review" else args.mode,
        cli_config_mode=args.config_mode,
    )
    initial_cwd = Path(args.cwd).expanduser().resolve()
    if not initial_cwd.is_dir():
        raise ValueError(f"Working directory does not exist: {initial_cwd}")
    run_id = f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    run_dir = Path(args.log_dir) / run_id
    log_file = run_dir / "codex.log"
    output_file = run_dir / (
        "output.txt" if args.raw or args.subcommand == "review" else "output.json"
    )

    worktree_info: dict[str, str] | None = None
    cwd = initial_cwd
    wants_worktree = args.subcommand == "exec" and args.worktree is not None

    has_prompt = False
    prompt_text = ""
    secret_env: dict[str, str] = {}

    if args.subcommand == "exec":
        prompt_text = read_prompt(args.prompt, args.prompt_file)
        cmd, meta = build_codex_command(
            codex_bin,
            cwd,
            output_file,
            subcommand="exec",
            codex_home=codex_home,
            data_dir=data_dir,
            cli_model=args.model,
            cli_provider=args.provider,
            cli_effort=args.effort,
            preset=args.preset,
            cli_mode=args.mode,
            cli_config_mode=args.config_mode,
            no_worker_profile=args.no_worker_profile,
            persist=args.persist,
            raw=args.raw,
            search=args.search,
            add_dir=args.add_dir,
            allow_ephemeral=True,
            allow_schema=True,
            allow_extra_dirs=True,
            allow_search=True,
            allow_json=True,
            check_git=not wants_worktree,
            quiet=args.quiet,
            resolved_config=resolved, images=images, staging_dir=staging_dir,
            out_secret_env=secret_env,
        )
        has_prompt = True
    elif args.subcommand == "resume":
        if not args.last and not args.session_id:
            raise ValueError("Provide a session_id or pass --last.")
        prompt_text = read_prompt(args.prompt, args.prompt_file)
        cmd, meta = build_codex_command(
            codex_bin,
            cwd,
            output_file,
            subcommand="resume",
            codex_home=codex_home,
            data_dir=data_dir,
            cli_model=args.model,
            cli_provider=args.provider,
            cli_effort=args.effort,
            preset=args.preset,
            cli_mode=args.mode,
            cli_config_mode=args.config_mode,
            no_worker_profile=args.no_worker_profile,
            persist=args.persist,
            raw=args.raw,
            allow_ephemeral=False,
            allow_schema=True,
            allow_extra_dirs=False,
            allow_search=False,
            allow_json=True,
            check_git=True,
            quiet=args.quiet,
            resolved_config=resolved, images=images, staging_dir=staging_dir, resume_last=args.last,
            resume_session_id=None if args.last else args.session_id,
            out_secret_env=secret_env,
        )
        has_prompt = True
    elif args.subcommand == "review":
        has_prompt = args.prompt is not None or args.prompt_file is not None
        if has_prompt and (args.uncommitted or args.base is not None or args.commit is not None):
            raise ValueError("Custom review instructions cannot be combined with a review target.")
        if args.base is not None:
            review_target = {"kind": "base", "ref": args.base}
        elif args.commit is not None:
            review_target = {"kind": "commit", "sha": args.commit}
        else:
            review_target = None if has_prompt else {"kind": "uncommitted"}
        cmd, meta = build_codex_command(
            codex_bin,
            cwd,
            output_file,
            subcommand="review",
            codex_home=codex_home,
            data_dir=data_dir,
            cli_model=args.model,
            cli_provider=args.provider,
            cli_effort=args.effort,
            preset=args.preset,
            cli_mode="read-only",
            cli_config_mode=args.config_mode,
            no_worker_profile=args.no_worker_profile,
            persist=args.persist,
            raw=args.raw,
            allow_ephemeral=True,
            allow_schema=False,
            allow_extra_dirs=False,
            allow_search=False,
            allow_json=False,
            check_git=False,
            quiet=args.quiet, resolved_config=resolved,
            out_secret_env=secret_env, review_target=review_target, search=args.search,
        )
        if has_prompt:
            prompt_text = read_prompt(args.prompt, args.prompt_file)
            cmd.append("-")
    else:
        raise ValueError(f"Unsupported subcommand: {args.subcommand}")

    runtime_codex_home = codex_home
    wants_persistent_home = bool(args.persist or args.subcommand == "resume")
    if wants_persistent_home and (resolved["wb_cfg"].get("mapping") or {}).get("subagent_storage_mode") != "shared":
        flag_label = "--persist" if args.persist else "resume"
        if meta["effective"]["config_mode"] != "isolated":
            raise ValueError(f"Cannot use {flag_label}: private CODEX_HOME requires config_mode='isolated'.")
        usable, reason = codex_catalog.can_use_private_codex_home(codex_home, data_dir, cfg=resolved, env=os.environ)
        if not usable:
            raise ValueError(f"Cannot use {flag_label}: {reason}")
        runtime_codex_home = codex_catalog.ensure_private_codex_home(data_dir, codex_home)

    run_dir.mkdir(parents=True, exist_ok=False)
    if wants_worktree:
        worktree_info = create_isolated_worktree(
            initial_cwd, args.worktree if args.worktree else None, run_id, data_dir=data_dir
        )
        cwd = Path(worktree_info["path"])
        relocate_command_cwd(cmd, initial_cwd, cwd)
        inherit_policy, profile_env_set = extract_shell_env_policy(
            resolved, config_mode=str(meta["effective"].get("config_mode") or "isolated"),
        )
        apply_worktree_git_safe_dirs(
            cmd, worktree_info, cwd, inherit_policy=inherit_policy, profile_env_set=profile_env_set,
        )
        try:
            _validate_launcher_args(cmd)
        except ValueError:
            rollback_new_worktree(worktree_info)
            raise
        emit_progress(
            args.quiet,
            f"worktree={worktree_info['path']} (branch={worktree_info['branch']})",
        )

    eff = meta["effective"]
    fallback_model = eff.get("model")
    panel_meta: dict[str, Any] | None = None
    if args.subcommand in ("exec", "resume") and not args.no_panel_sync:
        panel_meta = {
            "run_id": run_id,
            "cwd": str(cwd),
            "mode": eff.get("mode"),
            "config_mode": eff.get("config_mode"),
            "model": fallback_model,
            "provider": eff.get("provider"),
            "effort": eff.get("effort"),
            "preset": eff.get("preset"),
            "persist": bool(args.persist),
            "requested": meta.get("requested"),
            "effective": eff,
            "warnings": meta.get("warnings") or [],
            "prompt": prompt_text,
            "worktree": worktree_info,
            "started_at": time.time(),
            "log_file": str(log_file),
            "output_file": str(output_file),
        }

    summary = run_codex(
        cmd,
        log_file,
        output_file,
        args.timeout,
        quiet=args.quiet,
        fallback_model=fallback_model,
        panel_meta=panel_meta,
        data_dir=data_dir,
        stdin_prompt=prompt_text if has_prompt else None,
        raw=args.raw or args.subcommand == "review", native_review=args.subcommand == "review",
        cwd=cwd, codex_home=runtime_codex_home, worktree=worktree_info, extra_env=secret_env,
    )
    summary["config_mode"] = eff.get("config_mode")
    summary["provider"] = eff.get("provider")
    summary["effort"] = eff.get("effort")
    summary["preset"] = eff.get("preset")
    summary["requested"] = meta.get("requested")
    summary["effective"] = eff
    summary["warnings"] = [*(meta.get("warnings") or []), *(summary.get("warnings") or [])]
    if worktree_info is not None:
        summary["worktree"] = worktree_info
    summary["command"] = sanitize_command_for_meta(cmd, has_prompt)

    codex_catalog.atomic_write_text(
        run_dir / "meta.json", json.dumps(summary, ensure_ascii=False, indent=2) + "\n"
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if summary["ok"] else 1

if __name__ == "__main__":
    raise SystemExit(main())
