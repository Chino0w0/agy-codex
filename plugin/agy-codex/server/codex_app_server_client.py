"""Private stdio JSON-RPC client for a plugin-owned Codex app-server.

This module deliberately keeps credentials out of configuration files, command
arguments, callbacks, and diagnostics. It uses only the Python standard library.
"""
from __future__ import annotations

import hashlib
import json
import os
import queue
import re
import subprocess
import tempfile
import threading
import time
from collections import deque
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence
from urllib.parse import parse_qsl, urlsplit, urlunsplit

import codex_process

_SECRET_WORDS = re.compile(r"(?:api[-_]?key|bearer|secret|password|authorization|cookie|credential|access[-_]?token|refresh[-_]?token|id[-_]?token|private[-_]?key|jwt)", re.I)
_SECRET_VALUE_WORDS = re.compile(r"(?:^|[-_])(?:token|key|secret|password|credential|authorization|cookie)$", re.I)
_SENSITIVE_QUERY_RE = re.compile(
    r"key|token|secret|password|passwd|credential|signature|oauth|verifier|(?:^|[-_])(?:sig|code|auth)(?:$|[-_])",
    re.I,
)
_ANSI_RE = re.compile(r"\x1b(?:\][^\x07\x1b]*(?:\x07|\x1b\\)|\[[0-?]*[ -/]*[@-~]|[@-_])")
_PEM_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.IGNORECASE,
)
_DIAG_URL_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s<>\"']+")
_DIAG_SECRET_FIELD_RE = re.compile(
    r"(\b[\w-]*(?:api[-_]?key|access[-_]?key|auth(?:[-_]?token)?|token|password|passwd|secret|authorization|cookie|credential|private[-_]?key|jwt|reply[-_]?token)[\w-]*"
    r"[\"']?\s*[:=]\s*)(?:(?:Bearer|Basic)\s+[^\s,;\"')]+|\"[^\"]*\"|'[^']*'|[^\s,;})]+)",
    re.IGNORECASE,
)
_DIAG_SECRET_TOKEN_RE = re.compile(
    r"\b(?:(?:Bearer|Basic)\s+[^\s,;\"')]+|(?:sk-(?:proj-|ant-|live-|test-)?|npm_|gh[pousr]_|github_pat_|xox[baprs]-|AIza|AKIA)[A-Za-z0-9_-]{8,}"
    r"|eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)",
    re.IGNORECASE,
)


def _redact_url_for_diag(match: re.Match[str]) -> str:
    raw = match.group(0)
    try:
        parts = urlsplit(raw)
        netloc = parts.netloc.rsplit("@", 1)[-1]
        if "@" in parts.netloc:
            netloc = "<redacted>@" + netloc
        query = "<redacted>" if parts.query else ""
        return urlunsplit((parts.scheme, netloc, parts.path, query, ""))
    except ValueError:
        return "<redacted>"


def redact_diagnostic_text(text: str, extra_secrets: Sequence[str] = (), *, limit: int = 512,
                           preserve_layout: bool = False) -> str:
    """Clean control/NUL bytes and scrub high-confidence secrets and env secret values."""
    if not isinstance(text, str):
        return ""
    cleaned = text.replace("\x00", "")
    cleaned = _ANSI_RE.sub("", cleaned)
    cleaned = _PEM_BLOCK_RE.sub("<redacted-private-key>", cleaned)
    cleaned = re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", " ", cleaned)
    cleaned = _DIAG_URL_RE.sub(_redact_url_for_diag, cleaned)
    cleaned = _DIAG_SECRET_FIELD_RE.sub(r"\1<redacted>", cleaned)
    cleaned = _DIAG_SECRET_TOKEN_RE.sub("<redacted>", cleaned)
    for secret in extra_secrets:
        if isinstance(secret, str) and len(secret) >= 4:
            cleaned = cleaned.replace(secret, "<redacted>")
    if not preserve_layout:
        cleaned = " ".join(cleaned.split())
    if limit > 3 and len(cleaned) > limit:
        return cleaned[: limit - 3] + "..."
    return cleaned[:limit]


def _env_secret_values(env: Mapping[str, str]) -> tuple[str, ...]:
    secrets_list: list[str] = []
    for key, val in env.items():
        if not isinstance(key, str) or not isinstance(val, str) or len(val) < 4:
            continue
        if _SECRET_WORDS.search(key) or _SECRET_VALUE_WORDS.search(key):
            secrets_list.append(val)
    return tuple(dict.fromkeys(secrets_list))


def windows_no_window_popen_kwargs(*, new_process_group: bool = False) -> dict[str, Any]:
    """Return Windows Popen kwargs that suppress console windows without DETACHED_PROCESS popup cascades."""
    if os.name != "nt":
        return {}
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if new_process_group:
        flags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    kwargs: dict[str, Any] = {"creationflags": flags}
    startupinfo_cls = getattr(subprocess, "STARTUPINFO", None)
    use_show = getattr(subprocess, "STARTF_USESHOWWINDOW", 0)
    sw_hide = getattr(subprocess, "SW_HIDE", 0)
    if startupinfo_cls is not None and use_show:
        si = startupinfo_cls()
        si.dwFlags |= use_show
        si.wShowWindow = sw_hide
        kwargs["startupinfo"] = si
    return kwargs


def _is_sensitive_query_key(key: str) -> bool:
    return bool(_SECRET_WORDS.search(key) or _SENSITIVE_QUERY_RE.search(key))


def _validate_secret_free_url(url: str, *, label: str = "base_url") -> str:
    try:
        parts = urlsplit(url)
    except ValueError as exc:
        raise ValueError(f"{label} is not a valid URL.") from exc
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise ValueError(f"{label} must not embed credentials.")
    if any(_is_sensitive_query_key(key) for key, _ in parse_qsl(parts.query, keep_blank_values=True)):
        raise ValueError(f"{label} must not contain credential query parameters.")
    return url


def _is_reparse_or_link(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        if os.name == "nt":
            import stat
            return bool(getattr(path.stat(), "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return False


_TOML_ESCAPES = {'\\': '\\\\', '"': '\\"', '\x08': '\\b', '\t': '\\t', '\n': '\\n', '\x0c': '\\f', '\r': '\\r'}


def _toml_basic_string(value: str) -> str:
    # TOML 转义表示 Unicode 标量，不能把非 BMP 字符拆成 JSON 的 UTF-16 代理对。
    parts = ['"']
    for ch in value:
        code = ord(ch)
        if ch in _TOML_ESCAPES:
            parts.append(_TOML_ESCAPES[ch])
        elif 0xD800 <= code <= 0xDFFF:
            parts.append(r"\uFFFD")
        elif code > 0xFFFF:
            parts.append(rf"\U{code:08X}")
        elif code < 0x20 or code == 0x7F:
            parts.append(rf"\u{code:04X}")
        else:
            parts.append(ch)
    parts.append('"')
    return "".join(parts)


def _toml_key(key: str) -> str:
    return key if re.fullmatch(r"[A-Za-z0-9_-]+", key) else _toml_basic_string(key)

def _toml_scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    if value is None:
        return '""'
    if isinstance(value, Mapping):
        pairs = []
        for key in sorted(value):
            pairs.append(f"{_toml_key(str(key))} = {_toml_scalar(value[key])}")
        return "{ " + ", ".join(pairs) + " }"
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_toml_scalar(item) for item in value) + "]"
    return _toml_basic_string(str(value))



def _clean_text(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _provider_config(resolved: Mapping[str, Any], provider: str | None) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for source in (resolved.get("base_cfg"), resolved.get("worker_cfg"), resolved):
        if not isinstance(source, Mapping):
            continue
        providers = source.get("model_providers")
        if isinstance(providers, Mapping) and provider and isinstance(providers.get(provider), Mapping):
            result.update(providers[provider])
        direct = source.get("provider_config")
        if isinstance(direct, Mapping):
            result.update(direct)
    return result


def _environment_sources(resolved: Mapping[str, Any]) -> dict[str, str]:
    result: dict[str, str] = {}
    for key in ("environment", "env", "child_env", "secrets"):
        value = resolved.get(key)
        if isinstance(value, Mapping):
            result.update({str(k): str(v) for k, v in value.items() if isinstance(k, str) and isinstance(v, (str, int, float, bool))})
    return result


_ALLOWED_WINDOWS_SANDBOX = frozenset({"unelevated", "elevated"})
_ALLOWED_WORKSPACE_WRITE_BOOL_KEYS = ("network_access", "exclude_tmpdir_env_var", "exclude_slash_tmp")


def _extract_sandbox_config_sections(
    resolved: Mapping[str, Any], *, sandbox_mode: str
) -> tuple[bool | None, dict[str, Any], dict[str, bool]]:
    """Extract only safe, non-secret Windows and workspace-write sandbox settings."""
    allow_login_shell: bool | None = None
    windows_cfg: dict[str, Any] = {}
    workspace_write_cfg: dict[str, bool] = {}
    for source in (resolved.get("base_cfg"), resolved.get("worker_cfg"), resolved):
        if not isinstance(source, Mapping):
            continue
        if isinstance(source.get("allow_login_shell"), bool):
            allow_login_shell = source["allow_login_shell"]
        win_tbl = source.get("windows")
        if isinstance(win_tbl, Mapping):
            raw_sandbox = _clean_text(win_tbl.get("sandbox"))
            if raw_sandbox in _ALLOWED_WINDOWS_SANDBOX:
                windows_cfg["sandbox"] = raw_sandbox
            if isinstance(win_tbl.get("sandbox_private_desktop"), bool):
                windows_cfg["sandbox_private_desktop"] = win_tbl["sandbox_private_desktop"]
        if sandbox_mode == "workspace-write":
            ww_tbl = source.get("sandbox_workspace_write")
            if isinstance(ww_tbl, Mapping):
                for key in _ALLOWED_WORKSPACE_WRITE_BOOL_KEYS:
                    if isinstance(ww_tbl.get(key), bool):
                        workspace_write_cfg[key] = ww_tbl[key]
    return allow_login_shell, windows_cfg, workspace_write_cfg


def _pos_int(value: Any) -> int | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        num = int(value)
        if num > 0:
            return num
    return None


def _extract_context_window_config(resolved: Mapping[str, Any], model: str | None) -> tuple[int | None, int | None]:
    """Resolve safe integer context-window overrides aligned with codex_catalog policy."""
    context_window: int | None = None
    auto_compact: int | None = None
    matched = resolved.get("matched_model")
    if isinstance(matched, Mapping):
        context_window = _pos_int(matched.get("context_window"))
    if context_window is None and model and isinstance(resolved.get("models"), Sequence):
        for entry in resolved["models"]:
            if isinstance(entry, Mapping) and _clean_text(entry.get("slug")) == model:
                context_window = _pos_int(entry.get("context_window"))
                break
    wb_cfg = resolved.get("wb_cfg") if isinstance(resolved.get("wb_cfg"), Mapping) else {}
    mapping = wb_cfg.get("mapping") if isinstance(wb_cfg.get("mapping"), Mapping) else {}
    policy = _clean_text(mapping.get("context_window_policy")) or "same_model_only"
    base_cfg = resolved.get("base_cfg") if isinstance(resolved.get("base_cfg"), Mapping) else {}
    worker_cfg = resolved.get("worker_cfg") if isinstance(resolved.get("worker_cfg"), Mapping) else {}
    base_default_model = _clean_text(base_cfg.get("model"))
    should_forward = (
        policy == "always_forward"
        or (policy == "same_model_only" and model is not None and model == base_default_model)
    )
    if should_forward:
        for src in (base_cfg, worker_cfg):
            if cw := _pos_int(src.get("model_context_window")):
                context_window = cw
            if ac := _pos_int(src.get("model_auto_compact_token_limit")):
                auto_compact = ac
    if cw := _pos_int(resolved.get("model_context_window")):
        context_window = cw
    if ac := _pos_int(resolved.get("model_auto_compact_token_limit")):
        auto_compact = ac
    return context_window, auto_compact


def build_secret_free_app_server_config(
    resolved_config: Mapping[str, Any], *, sandbox_mode: str, extra_instructions: str = ""
) -> tuple[str, dict[str, str], str]:
    """Build a small allowlisted TOML and return secrets for child-process env injection."""
    effective = resolved_config.get("effective") if isinstance(resolved_config.get("effective"), Mapping) else resolved_config
    base_cfg = resolved_config.get("base_cfg") if isinstance(resolved_config.get("base_cfg"), Mapping) else {}
    worker_cfg = resolved_config.get("worker_cfg") if isinstance(resolved_config.get("worker_cfg"), Mapping) else {}
    provider = _clean_text(effective.get("provider") or effective.get("model_provider") or resolved_config.get("model_provider"))
    provider_cfg = _provider_config(resolved_config, provider)
    env_sources = _environment_sources(resolved_config)
    child_env: dict[str, str] = {}

    model = _clean_text(effective.get("model") or resolved_config.get("model"))
    effort = _clean_text(effective.get("effort") or effective.get("model_reasoning_effort") or resolved_config.get("model_reasoning_effort"))
    base_url = _clean_text(provider_cfg.get("base_url") or resolved_config.get("base_url"))
    if base_url:
        _validate_secret_free_url(base_url, label="model_provider.base_url")
    query_params = provider_cfg.get("query_params")
    safe_query_params: dict[str, Any] = {}
    if isinstance(query_params, Mapping):
        for q_key, q_val in query_params.items():
            if not isinstance(q_key, str):
                continue
            if _is_sensitive_query_key(q_key):
                raise ValueError(f"model_provider.query_params.{q_key} must not contain credentials.")
            if isinstance(q_val, (str, bool, int, float)):
                safe_query_params[q_key] = q_val
    wire_api = _clean_text(provider_cfg.get("wire_api") or resolved_config.get("wire_api"))
    env_key = _clean_text(provider_cfg.get("env_key") or resolved_config.get("env_key"))

    def inject(name: str, value: Any) -> str:
        safe = re.sub(r"[^A-Za-z0-9_]", "_", name).upper().strip("_") or "VALUE"
        env_name = "AGY_CODEX_" + safe
        suffix = 2
        while env_name in child_env:
            env_name = f"AGY_CODEX_{safe}_{suffix}"
            suffix += 1
        child_env[env_name] = str(value)
        return env_name

    static_secret = None
    for key in ("api_key", "experimental_bearer_token", "token", "access_token"):
        if provider_cfg.get(key) not in (None, ""):
            static_secret = provider_cfg[key]
            break
    if static_secret is None:
        for key in ("api_key", "experimental_bearer_token", "token", "access_token"):
            if resolved_config.get(key) not in (None, ""):
                static_secret = resolved_config[key]
                break
    if static_secret is not None:
        env_key = env_key or inject("API_KEY", static_secret)
        if env_key not in child_env:
            child_env[env_key] = env_sources.get(env_key, str(static_secret))
    elif env_key and env_key in env_sources:
        child_env[env_key] = env_sources[env_key]

    allow_login_shell, windows_cfg, workspace_write_cfg = _extract_sandbox_config_sections(
        resolved_config, sandbox_mode=sandbox_mode,
    )
    model_context_window, auto_compact_limit = _extract_context_window_config(resolved_config, model)
    catalog_path = None
    catalog_candidates = [resolved_config.get("catalog_path")]
    for source in (worker_cfg, base_cfg):
        if isinstance(source, Mapping):
            catalog_candidates.append(source.get("model_catalog_json"))
    for raw_path in catalog_candidates:
        if not isinstance(raw_path, (str, Path)) or not str(raw_path).strip():
            continue
        candidate = Path(raw_path).expanduser()
        if candidate.suffix.lower() != ".json" or not candidate.is_file() or _is_reparse_or_link(candidate):
            continue
        catalog_path = candidate
        break
    lines: list[str] = []
    if model:
        lines.append(f"model = {_toml_scalar(model)}")
    if provider:
        lines.append(f"model_provider = {_toml_scalar(provider)}")
    if effort:
        lines.append(f"model_reasoning_effort = {_toml_scalar(effort)}")
    if model_context_window is not None:
        lines.append(f"model_context_window = {_toml_scalar(model_context_window)}")
    if auto_compact_limit is not None:
        lines.append(f"model_auto_compact_token_limit = {_toml_scalar(auto_compact_limit)}")
    if catalog_path is not None:
        lines.append(f"model_catalog_json = {_toml_scalar(str(catalog_path))}")
    if allow_login_shell is not None:
        lines.append(f"allow_login_shell = {_toml_scalar(allow_login_shell)}")
    lines.extend([
        'approval_policy = "never"',
        f"sandbox_mode = {_toml_scalar(sandbox_mode)}",
    ])
    if extra_instructions:
        lines.append(f"developer_instructions = {_toml_scalar(extra_instructions)}")
    headers = provider_cfg.get("http_headers")
    env_headers = provider_cfg.get("env_http_headers")
    header_refs: dict[str, str] = {}
    if isinstance(headers, Mapping):
        for header, value in headers.items():
            if isinstance(header, str) and value is not None:
                header_refs[header] = inject("HEADER_" + header, value)
    if isinstance(env_headers, Mapping):
        for header, value in env_headers.items():
            if not isinstance(header, str) or value is None:
                continue
            if isinstance(value, str) and value in env_sources:
                child_env[value] = env_sources[value]
                header_refs[header] = value
            elif isinstance(value, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", value):
                header_refs[header] = value
            else:
                header_refs[header] = inject("HEADER_" + header, value)

    raw_requires_auth = provider_cfg.get("requires_openai_auth")
    requires_openai_auth = raw_requires_auth if isinstance(raw_requires_auth, bool) else None
    raw_supports_ws = provider_cfg.get("supports_websockets")
    supports_websockets = raw_supports_ws if isinstance(raw_supports_ws, bool) else None
    provider_name = _clean_text(provider_cfg.get("name")) or provider or "default"

    if (
        base_url
        or wire_api
        or env_key
        or safe_query_params
        or header_refs
        or requires_openai_auth is not None
        or supports_websockets is not None
    ):
        lines.append("")
        lines.append(f"[model_providers.{_toml_key(provider or 'default')}]")
        lines.append(f"name = {_toml_scalar(provider_name)}")
        if base_url:
            lines.append(f"base_url = {_toml_scalar(base_url)}")
        if wire_api:
            lines.append(f"wire_api = {_toml_scalar(wire_api)}")
        if env_key:
            lines.append(f"env_key = {_toml_scalar(env_key)}")
        if requires_openai_auth is not None:
            lines.append(f"requires_openai_auth = {_toml_scalar(requires_openai_auth)}")
        if supports_websockets is not None:
            lines.append(f"supports_websockets = {_toml_scalar(supports_websockets)}")
        if safe_query_params:
            lines.append("query_params = " + _toml_scalar({k: safe_query_params[k] for k in sorted(safe_query_params)}))
        if header_refs:
            lines.append("env_http_headers = " + _toml_scalar({k: header_refs[k] for k in sorted(header_refs)}))

    # Copy only non-secret names from shell policy. Values are injected into env.
    for source in (resolved_config.get("base_cfg"), resolved_config.get("worker_cfg"), resolved_config):
        policy = source.get("shell_environment_policy") if isinstance(source, Mapping) else None
        if not isinstance(policy, Mapping):
            continue
        set_values = policy.get("set")
        if isinstance(set_values, Mapping):
            for key, value in set_values.items():
                if isinstance(key, str) and isinstance(value, (str, int, float, bool)):
                    child_env[key] = str(value)

    for key, value in child_env.items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise ValueError("invalid child environment")
    if windows_cfg:
        lines.append("")
        lines.append("[windows]")
        for key in sorted(windows_cfg):
            lines.append(f"{_toml_key(key)} = {_toml_scalar(windows_cfg[key])}")
    if workspace_write_cfg:
        lines.append("")
        lines.append("[sandbox_workspace_write]")
        for key in sorted(workspace_write_cfg):
            lines.append(f"{_toml_key(key)} = {_toml_scalar(workspace_write_cfg[key])}")
    lines.extend([
        "",
        "[features]",
        "browser_use = false",
        "computer_use = false",
        "multi_agent = false",
        "multi_agent_v2 = false",
        "",
        "[agents]",
        "enabled = false",
    ])
    toml_text = "\n".join(lines).rstrip() + "\n"

    # Hash only the serialized policy and public names, never child_env values.
    policy_material = {
        "toml": toml_text,
        "secret_names": sorted(child_env),
        "sandbox_mode": sandbox_mode,
    }
    policy_hash = hashlib.sha256(json.dumps(policy_material, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()[:16]
    return toml_text, child_env, policy_hash


def write_private_app_server_config(private_home: Path, toml_text: str) -> Path:
    """Atomically write config.toml below a verified private home."""
    private_home = Path(private_home)
    if _is_reparse_or_link(private_home):
        raise ValueError("private home must not be a symlink or reparse point")
    private_home.mkdir(parents=True, exist_ok=True)
    if _is_reparse_or_link(private_home) or not private_home.is_dir():
        raise ValueError("private home is not a safe directory")
    target = private_home / "config.toml"
    if _is_reparse_or_link(target):
        raise ValueError("config.toml must not be a symlink or reparse point")
    fd, temp_name = tempfile.mkstemp(prefix=".config.", suffix=".tmp", dir=str(private_home))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(toml_text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, target)
    finally:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass
    return target


class AppServerError(RuntimeError):
    def __init__(self, message: str, *, code: str | int | None = None, reason_code: str = "app_server_error") -> None:
        super().__init__(message)
        self.code = code
        self.reason_code = reason_code


@dataclass
class _Pending:
    event: threading.Event
    result: dict[str, Any] | None = None
    error: AppServerError | None = None


@dataclass(frozen=True)
class _Disconnect:
    reason: str


class AppServerClient:
    SERVER_REQUESTS = frozenset({
        "item/commandExecution/requestApproval", "item/fileChange/requestApproval",
        "item/tool/requestUserInput", "mcpServer/elicitation/request",
        "item/permissions/requestApproval", "item/tool/call",
        "account/chatgptAuthTokens/refresh", "attestation/generate",
        "applyPatchApproval", "execCommandApproval",
    })

    def __init__(self, cmd: Sequence[str], *, cwd: Path, env: Mapping[str, str],
                 on_notification: Callable[[str, dict[str, Any]], None] | None = None,
                 on_question_request: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
                 on_disconnect: Callable[[str], None] | None = None,
                 on_question_pending: Callable[[Any, dict[str, Any]], None] | None = None) -> None:
        self.cmd = tuple(str(x) for x in cmd)
        self.cwd = Path(cwd)
        self.env = dict(env)
        self.on_notification = on_notification
        self.on_question_request = on_question_request
        self.on_question_pending = on_question_pending
        self.on_disconnect = on_disconnect
        self._lock = threading.RLock()
        self._write_lock = threading.Lock()
        self._stderr_lock = threading.Lock()
        self._stderr_tail: deque[str] = deque(maxlen=64)
        self._env_secrets = _env_secret_values(self.env)
        self._pending: dict[int | str, _Pending] = {}
        self._next_id = 1
        self._closed = False
        self._disconnected = False
        self._disconnect_delivered = False
        self._last_used = time.monotonic()
        self.notification_snapshots: dict[str, dict[str, Any]] = {}
        self.turn_diff_snapshots: dict[tuple[str, str], str] = {}
        try:
            self.process = subprocess.Popen(
                list(self.cmd), cwd=str(self.cwd), env=self.env,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, encoding="utf-8", errors="replace", bufsize=1,
                **windows_no_window_popen_kwargs(),
            )
        except OSError as exc:
            raise AppServerError("could not start app-server", reason_code="spawn_failed") from exc
        self._reader = threading.Thread(target=self._read_stdout, name="agy-codex-app-server-reader", daemon=True)
        self._stderr_reader = threading.Thread(target=self._drain_stderr, name="agy-codex-app-server-stderr", daemon=True)
        self._notif_queue: queue.Queue[tuple[str, dict[str, Any]] | _Disconnect | None] = queue.Queue()
        self._notif_worker = threading.Thread(target=self._drain_notifications, name="agy-codex-app-server-notify", daemon=True)
        self._notif_worker.start()
        self._reader.start()
        self._stderr_reader.start()

    @property
    def last_used(self) -> float:
        return self._last_used

    @property
    def notifications_drained(self) -> bool:
        # 进程可能已经退出，但 stdout 仍有待分发的 turn/completed。
        return self.on_disconnect is None or self._disconnect_delivered

    def _send(self, message: dict[str, Any]) -> None:
        with self._write_lock:
            if self._closed or self._disconnected or self.process.stdin is None:
                raise AppServerError("app-server is closed", reason_code="transport_lost")
            try:
                self.process.stdin.write(json.dumps(message, ensure_ascii=True, separators=(",", ":")) + "\n")
                self.process.stdin.flush()
            except (OSError, ValueError) as exc:
                self._mark_disconnected("write_failed")
                raise AppServerError("app-server write failed", reason_code="transport_lost") from exc

    def request(self, method: str, params: dict[str, Any], *, timeout: float = 30.0) -> dict[str, Any]:
        with self._lock:
            if self._closed or self._disconnected:
                raise AppServerError("app-server transport is unavailable", reason_code="transport_lost")
            request_id: int = self._next_id
            self._next_id += 1
            pending = _Pending(threading.Event())
            self._pending[request_id] = pending
            self._last_used = time.monotonic()
        try:
            self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        except Exception:
            with self._lock:
                self._pending.pop(request_id, None)
            raise
        if not pending.event.wait(timeout):
            with self._lock:
                self._pending.pop(request_id, None)
            raise AppServerError(f"RPC timed out: {method}", reason_code="timeout")
        if pending.error:
            raise pending.error
        return pending.result or {}

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        self._send(message)

    def initialize(self, client_name: str = "agy-codex", client_version: str = "1.8.2", *, timeout: float = 30.0) -> dict[str, Any]:
        result = self.request(
            "initialize",
            {"clientInfo": {"name": client_name, "version": client_version}, "capabilities": {"experimentalApi": False}},
            timeout=timeout,
        )
        self.notify("initialized")
        return result

    @staticmethod
    def _optional(params: dict[str, Any], key: str, value: Any) -> None:
        if value is not None:
            params[key] = value

    def thread_start(self, *, cwd: str, model: str | None = None, sandbox: str = "workspace-write",
                     approval_policy: str = "never", developer_instructions: str | None = None,
                     ephemeral: bool = False, timeout: float = 30.0) -> dict[str, Any]:
        p: dict[str, Any] = {"cwd": cwd, "sandbox": sandbox, "approvalPolicy": approval_policy, "ephemeral": ephemeral}
        self._optional(p, "model", model)
        self._optional(p, "developerInstructions", developer_instructions)
        return self.request("thread/start", p, timeout=timeout)

    def thread_resume(self, thread_id: str, **kwargs: Any) -> dict[str, Any]:
        names = {"approval_policy": "approvalPolicy", "developer_instructions": "developerInstructions",
                 "model_provider": "modelProvider", "base_instructions": "baseInstructions"}
        p = {names.get(k, k): v for k, v in kwargs.items() if v is not None}
        p["threadId"] = thread_id
        return self.request("thread/resume", p)

    def thread_read(self, thread_id: str, *, include_turns: bool = False) -> dict[str, Any]:
        params: dict[str, Any] = {"threadId": thread_id}
        if include_turns:
            params["includeTurns"] = True
        return self.request("thread/read", params)

    def thread_fork(self, thread_id: str, *, last_turn_id: str | None = None, cwd: str | None = None,
                    sandbox: str | None = None) -> dict[str, Any]:
        p: dict[str, Any] = {"threadId": thread_id}
        self._optional(p, "lastTurnId", last_turn_id)
        self._optional(p, "cwd", cwd)
        self._optional(p, "sandbox", sandbox)
        return self.request("thread/fork", p)

    def turn_start(self, thread_id: str, input_items: list[dict[str, Any]], *, output_schema: dict[str, Any] | None = None,
                   effort: str | None = None, model: str | None = None, service_tier_for_turn: str | None = None) -> dict[str, Any]:
        p: dict[str, Any] = {"threadId": thread_id, "input": input_items}
        self._optional(p, "outputSchema", output_schema)
        self._optional(p, "effort", effort)
        self._optional(p, "model", model)
        self._optional(p, "serviceTierForTurn", service_tier_for_turn)
        return self.request("turn/start", p)

    def turn_steer(self, thread_id: str, expected_turn_id: str, input_items: list[dict[str, Any]], *,
                   client_user_message_id: str | None = None) -> dict[str, Any]:
        p: dict[str, Any] = {"threadId": thread_id, "expectedTurnId": expected_turn_id, "input": input_items}
        self._optional(p, "clientUserMessageId", client_user_message_id)
        return self.request("turn/steer", p)

    def turn_interrupt(self, thread_id: str, turn_id: str | None = None) -> dict[str, Any]:
        return self.request("turn/interrupt", {"threadId": thread_id, "turnId": turn_id or ""})

    @staticmethod
    def build_user_inputs(prompt: str, *, staged_images: Sequence[Mapping[str, Any]] = (),
                          excerpts: Sequence[Mapping[str, Any]] = ()) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
        for excerpt in excerpts:
            text = excerpt.get("text") or excerpt.get("content")
            if text is not None:
                item: dict[str, Any] = {"type": "text", "text": str(text)}
                if excerpt.get("path") is not None:
                    item["name"] = str(excerpt["path"])
                items.append(item)
        for image in staged_images:
            path = image.get("path") or image.get("localImage")
            if path is not None:
                items.append({"type": "localImage", "path": str(path), "detail": str(image.get("detail", "auto"))})
        return items

    def respond_server_request(self, rpc_id: int | str, *, result: dict[str, Any] | None = None,
                               error: dict[str, Any] | None = None) -> None:
        message: dict[str, Any] = {"jsonrpc": "2.0", "id": rpc_id}
        if error is not None:
            message["error"] = error
        else:
            message["result"] = result if result is not None else {}
        self._send(message)

    def _dispatch_notification(self, method: str, params: dict[str, Any]) -> None:
        actual_method = method
        if method == "error" and params.get("willRetry") is True:
            actual_method = "error.willRetry"
        if method == "turn/diff/updated":
            key = (str(params.get("threadId", "")), str(params.get("turnId", "")))
            self.turn_diff_snapshots[key] = str(params.get("diff", ""))
            params = dict(params)
            params["diff"] = self.turn_diff_snapshots[key]
        self.notification_snapshots[actual_method] = dict(params)
        with self._lock:
            if self.on_notification and not self._disconnected:
                self._notif_queue.put((actual_method, dict(params)))

    def _drain_notifications(self) -> None:
        while True:
            item = self._notif_queue.get()
            if item is None:
                return
            if isinstance(item, _Disconnect):
                with suppress(Exception):
                    if self.on_disconnect:
                        self.on_disconnect(item.reason)
                self._disconnect_delivered = True
            elif self.on_notification:
                with suppress(Exception):
                    self.on_notification(*item)

    def _dispatch_server_request(self, message: dict[str, Any]) -> None:
        rpc_id = message.get("id")
        method = message.get("method")
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        if method == "item/tool/requestUserInput" and self.on_question_pending:
            # The handler owns the response, including expiry. Never send a second reply.
            threading.Thread(target=self.on_question_pending, args=(rpc_id, dict(params)),
                             name="agy-codex-pending-question", daemon=True).start()
            return
        if method == "item/tool/requestUserInput" and self.on_question_request:
            def answer() -> None:
                try:
                    result = self.on_question_request(dict(params))
                except Exception:
                    result = None
                if isinstance(result, dict):
                    try:
                        self.respond_server_request(rpc_id, result=result)
                        return
                    except AppServerError:
                        return
                self._deny(rpc_id, "question_handler_unavailable")
            threading.Thread(target=answer, name="agy-codex-question", daemon=True).start()
            return
        self._deny(rpc_id, "question_handler_unavailable" if method == "item/tool/requestUserInput" else "request_denied")

    def _deny(self, rpc_id: int | str, reason: str) -> None:
        try:
            self.respond_server_request(rpc_id, error={"code": -32001 if reason == "question_handler_unavailable" else -32002, "message": reason, "data": {"reasonCode": reason}})
        except AppServerError:
            pass

    def _read_stdout(self) -> None:
        assert self.process.stdout is not None
        try:
            for line in self.process.stdout:
                try:
                    message = json.loads(line)
                except (TypeError, ValueError, RecursionError):
                    continue
                if not isinstance(message, dict):
                    continue
                if "id" in message and ("result" in message or "error" in message):
                    request_id = message.get("id")
                    with self._lock:
                        pending = self._pending.pop(request_id, None)
                    if pending is None:
                        continue
                    if isinstance(message.get("error"), dict):
                        err = message["error"]
                        pending.error = AppServerError(str(err.get("message", "RPC error")), code=err.get("code"), reason_code=str(err.get("data", {}).get("reasonCode", "rpc_error")) if isinstance(err.get("data"), dict) else "rpc_error")
                    else:
                        pending.result = message.get("result") if isinstance(message.get("result"), dict) else {"value": message.get("result")}
                    pending.event.set()
                elif "method" in message and "id" in message:
                    self._dispatch_server_request(message)
                elif "method" in message:
                    params = message.get("params") if isinstance(message.get("params"), dict) else {}
                    self._dispatch_notification(str(message["method"]), params)
        finally:
            self._mark_disconnected("eof")

    def stderr_tail(self, limit: int = 32) -> list[str]:
        with self._stderr_lock:
            items = list(self._stderr_tail)
        return items[-limit:] if limit > 0 else []

    def _drain_stderr(self) -> None:
        if self.process.stderr is not None:
            for raw_line in self.process.stderr:
                redacted = redact_diagnostic_text(raw_line, self._env_secrets, limit=512)
                if redacted:
                    with self._stderr_lock:
                        self._stderr_tail.append(redacted)

    def _mark_disconnected(self, reason: str) -> None:
        with self._lock:
            if self._disconnected:
                return
            self._disconnected = True
            # RPC 等待者立即失败；断连回调不能越过已排队的通知，也不能被 close 的 None 抢先。
            for item in self._pending.values():
                item.error = AppServerError("app-server transport lost", reason_code="transport_lost")
                item.event.set()
            self._pending.clear()
            self._notif_queue.put(_Disconnect(reason))

    def close(self, timeout: float = 3.0) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        proc = self.process
        timeout = max(0.0, timeout)
        errors = (OSError, ValueError, RuntimeError, subprocess.SubprocessError)

        def wait_for_exit(seconds: float) -> bool:
            with suppress(*errors):
                if proc.poll() is None:
                    proc.wait(timeout=seconds)
                return True
            return False

        # 写线程可能卡在满管道；不能先阻塞等锁或在写入期间关闭 TextIOWrapper。
        stdin_closed = proc.stdin is None
        if not stdin_closed and self._write_lock.acquire(blocking=False):
            try:
                with suppress(*errors):
                    proc.stdin.close()
                    stdin_closed = True
            finally:
                self._write_lock.release()

        if os.name == "nt":
            # Windows 的 terminate 会直接杀父进程，使 taskkill /T 再也找不到后代。
            exited = wait_for_exit(min(timeout, 0.5))
        else:
            with suppress(*errors):
                if proc.poll() is None:
                    proc.terminate()
            exited = wait_for_exit(timeout)
        if not exited:
            with suppress(*errors):
                codex_process.terminate_process_tree(proc, force=True)
            if not wait_for_exit(max(0.1, timeout)):
                with suppress(*errors):
                    proc.kill()
                wait_for_exit(max(0.1, timeout))
        if not stdin_closed and self._write_lock.acquire(timeout=timeout):
            try:
                with suppress(*errors):
                    proc.stdin.close()
            finally:
                self._write_lock.release()

        def join(worker: threading.Thread) -> None:
            with suppress(*errors):
                if worker is not threading.current_thread() and worker.is_alive():
                    worker.join(timeout=timeout)

        join(self._reader)
        self._mark_disconnected("closed")
        self._notif_queue.put(None)
        join(self._notif_worker)
        join(self._stderr_reader)
        for stream, worker in ((proc.stdout, self._reader), (proc.stderr, self._stderr_reader)):
            # 正在读的缓冲流可能仍持锁；超时后交给读线程自然退出。
            with suppress(*errors):
                if stream is not None and not worker.is_alive():
                    stream.close()


class AppServerPool:
    def __init__(self, *, max_clients: int = 5, idle_timeout_sec: float = 300.0,
                 client_factory: Callable[..., AppServerClient] = AppServerClient) -> None:
        if max_clients < 1:
            raise ValueError("max_clients must be positive")
        self.max_clients = max_clients
        self.idle_timeout_sec = idle_timeout_sec
        self.client_factory = client_factory
        self._clients: dict[tuple[Any, ...], AppServerClient] = {}
        self._leases: dict[tuple[Any, ...], int] = {}
        self._lock = threading.RLock()

    @staticmethod
    def _key(key: Sequence[Any]) -> tuple[Any, ...]:
        if len(tuple(key)) != 5:
            raise ValueError("pool key must be (home_id, credential_gen, policy_hash, cli_version, thread_key)")
        return tuple(key)

    def get_or_create(self, key: Sequence[Any], *, cmd: Sequence[str], cwd: Path, env: Mapping[str, str],
                      lease: bool = False, **kwargs: Any) -> AppServerClient:
        normalized = self._key(key)
        with self._lock:
            client = self._clients.get(normalized)
            if client is not None and not self._client_alive(client):
                self._clients.pop(normalized, None)
                self._leases.pop(normalized, None)
                with suppress(Exception):
                    client.close()
                client = None
            if client is None:
                self.evict_idle(now=time.monotonic())
                if len(self._clients) >= self.max_clients:
                    candidates = [k for k in self._clients if not self._leases.get(k)]
                    if not candidates:
                        raise AppServerError("AppServerPool at capacity with active turns", reason_code="pool_exhausted")
                    oldest = min(candidates, key=lambda k: self._clients[k].last_used)
                    self._clients.pop(oldest).close()
                client = self.client_factory(cmd, cwd=cwd, env=env, **kwargs)
                self._clients[normalized] = client
            else:
                client._last_used = time.monotonic()
            if lease:
                self.acquire_lease(normalized)
            return client

    @staticmethod
    def _client_alive(client: AppServerClient) -> bool:
        if getattr(client, "_closed", False) or getattr(client, "_disconnected", False):
            return False
        proc = getattr(client, "process", None)
        if proc is None:
            proc = getattr(client, "_proc", None)
        if proc is not None and callable(getattr(proc, "poll", None)):
            try:
                if proc.poll() is not None:
                    return False
            except OSError:
                return False
        return True

    acquire = get_or_create

    def acquire_lease(self, key: Sequence[Any]) -> None:
        normalized = self._key(key)
        with self._lock:
            if normalized not in self._clients:
                raise KeyError(normalized)
            self._leases[normalized] = self._leases.get(normalized, 0) + 1

    def release_lease(self, key: Sequence[Any]) -> None:
        normalized = self._key(key)
        with self._lock:
            count = self._leases.get(normalized, 0)
            if count == 1:
                del self._leases[normalized]
                self._clients[normalized]._last_used = time.monotonic()
            elif count > 1:
                self._leases[normalized] = count - 1

    def evict_idle(self, now: float | None = None) -> list[tuple[Any, ...]]:
        now = time.monotonic() if now is None else now
        removed: list[tuple[Any, ...]] = []
        with self._lock:
            for key, client in list(self._clients.items()):
                if not self._leases.get(key) and now - client.last_used >= self.idle_timeout_sec:
                    removed.append(key)
                    self._clients.pop(key, None)
                    client.close()
        return removed

    def evict_idle_for_group(self, group_id: Any, *, exclude_key: Sequence[Any] | None = None) -> list[tuple[Any, ...]]:
        excluded = self._key(exclude_key) if exclude_key is not None else None
        removed: list[tuple[Any, ...]] = []
        clients: list[AppServerClient] = []
        with self._lock:
            for key, client in list(self._clients.items()):
                if key[-1] == group_id and key != excluded and not self._leases.get(key):
                    removed.append(key)
                    self._clients.pop(key, None)
                    clients.append(client)
        for client in clients:
            with suppress(Exception):
                client.close()
        return removed

    def evict_key(self, key: Sequence[Any], *, force: bool = False) -> bool:
        normalized = self._key(key)
        client: AppServerClient | None = None
        with self._lock:
            if normalized in self._clients and (force or not self._leases.get(normalized)):
                client = self._clients.pop(normalized)
                if force:
                    self._leases.pop(normalized, None)
        if client is None:
            return False
        with suppress(Exception):
            client.close()
        return True

    def shutdown_all(self) -> None:
        with self._lock:
            clients = list(self._clients.values())
            self._clients.clear()
            self._leases.clear()
        for client in clients:
            with suppress(OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                client.close()

    def __len__(self) -> int:
        with self._lock:
            return len(self._clients)


__all__ = [
    "AppServerError", "AppServerClient", "AppServerPool", "build_secret_free_app_server_config",
    "write_private_app_server_config",
]

