#!/usr/bin/env python3
"""Provider `/v1/models` discovery and lossless Codex `model_catalog_json` sync (Phase 1).

Phase 1 strictly reads `~/.codex/config.toml` / `worker.config.toml` (read-only) and
writes ONLY to either the resolved `model_catalog_json` (with cross-process lock,
rolling backup, symlink rejection, and lossless metadata merge) or plugin
`workbench-config.json`. It never modifies `config.toml` or `auth.json`.
"""

from __future__ import annotations

import copy
import hashlib
import http.client
import json
import math
import os
import re
import socket
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any
from unicodedata import category
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import codex_storage as _storage
import codex_workbench_config as _wb

DEFAULT_SYNC_TIMEOUT_SEC = 5.0
MIN_SYNC_TIMEOUT_SEC = 1.0
MAX_SYNC_TIMEOUT_SEC = 10.0
MAX_SYNC_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_SYNC_MODELS = 500
DEFAULT_CONTEXT_WINDOW = 272000
MIN_CONTEXT_WINDOW = 1024
MAX_CONTEXT_WINDOW = 10_000_000
DEFAULT_REASONING_LEVEL = "medium"
DEFAULT_REASONING_LEVELS: tuple[str, ...] = ("low", "medium", "high")
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_EFFORT_DESCRIPTIONS: dict[str, str] = {
    "none": "Disable reasoning",
    "minimal": "Minimal reasoning depth",
    "low": "Fast responses with lighter reasoning",
    "medium": "Balances speed and reasoning depth for everyday tasks",
    "high": "Greater reasoning depth for complex problems",
    "xhigh": "Extra high reasoning depth for complex problems",
    "max": "Maximum reasoning depth for the hardest problems",
    "ultra": "Extended reasoning depth",
}
_DEFAULT_BASE_INSTRUCTIONS = (
    "You are Codex, a coding agent. You and the user share the same workspace "
    "and collaborate to achieve the user's goals."
)
_DEFAULT_TRUNCATION_POLICY: dict[str, Any] = {"limit": 10000, "mode": "bytes"}


class _RedirectBlockedError(RuntimeError):
    """Raised when a remote gateway returns 3xx to prevent credential leakage."""

    def __init__(self, code: int) -> None:
        super().__init__(f"redirect blocked (HTTP {code})")
        self.code = code


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        fp.close()
        raise _RedirectBlockedError(code)


def _clamp_timeout(raw: Any) -> float:
    if raw is None:
        return DEFAULT_SYNC_TIMEOUT_SEC
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(raw):
        raise ValueError("'timeout' must be a finite number between 1 and 10.")
    return max(MIN_SYNC_TIMEOUT_SEC, min(MAX_SYNC_TIMEOUT_SEC, float(raw)))


def _clean_slug(raw: Any) -> str | None:
    text = _wb._clean_optional_str(raw)
    if not text or len(text) > 256 or _CONTROL_CHAR_RE.search(text):
        return None
    return text


def _clean_positive_int(raw: Any, *, min_val: int = 1, max_val: int = MAX_CONTEXT_WINDOW) -> int | None:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(raw):
        return None
    val = int(raw)
    if val < min_val or val > max_val:
        return None
    return val


def _scrub_secrets(text: str, secrets: Sequence[str]) -> str:
    # 先移除整个查询串，再替换已知明文；否则编码后的凭据仍可能残留。
    cleaned = re.sub(r"(?i)(https?://[^?\s<>\"']+)\?[^\s<>\"']*", r"\1", str(text or ""))
    for secret in secrets:
        if isinstance(secret, str) and len(secret) >= 4:
            cleaned = cleaned.replace(secret, "<redacted>")
    cleaned = re.sub(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{6,}", r"\1 <redacted>", cleaned)
    cleaned = re.sub(r"\bsk-[A-Za-z0-9_-]{8,}\b", "<redacted>", cleaned)
    return cleaned.replace("\u00b7", " ").strip()


def _build_models_endpoint(
    raw_base_url: Any, query_params: Mapping[str, Any] | None = None,
) -> tuple[str, str]:
    text = _wb._clean_optional_str(raw_base_url)
    if not text:
        raise ValueError("当前 Provider 未配置自定义网关地址 (base_url)")
    if _CONTROL_CHAR_RE.search(text) or any(ch.isspace() for ch in text):
        raise ValueError("Provider base_url 含有非法空白或控制字符")
    parsed = urlsplit(text)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError("Provider base_url 仅支持 http:// 或 https:// 协议")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Provider base_url 禁止内嵌用户名或密码凭据")
    hostname = (parsed.hostname or "").strip().lower()
    if not hostname:
        raise ValueError("Provider base_url 缺少有效主机名")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ValueError("Provider base_url 端口无效") from exc
    path = parsed.path.rstrip("/")
    models_path = path if path.lower().endswith("/models") else f"{path}/models"
    pairs: list[tuple[str, str]] = []
    for key, value in parse_qsl(parsed.query, keep_blank_values=True):
        if _CONTROL_CHAR_RE.search(key) or _CONTROL_CHAR_RE.search(value):
            continue
        pairs.append((key, value))
    if isinstance(query_params, Mapping):
        for raw_key, raw_value in query_params.items():
            if not isinstance(raw_key, str) or _CONTROL_CHAR_RE.search(raw_key):
                continue
            if isinstance(raw_value, bool):
                value = str(raw_value)
            elif isinstance(raw_value, str):
                value = raw_value
            elif isinstance(raw_value, (int, float)) and not isinstance(raw_value, bool):
                if isinstance(raw_value, float) and not math.isfinite(raw_value):
                    continue
                value = str(raw_value)
            else:
                continue
            if _CONTROL_CHAR_RE.search(value):
                continue
            pairs = [(key, old_value) for key, old_value in pairs if key != raw_key]
            pairs.append((raw_key, value))
    endpoint = urlunsplit((scheme, parsed.netloc, models_path, urlencode(pairs), ""))
    return endpoint, hostname


def _endpoint_query_secrets(endpoint: str) -> list[str]:
    return list(dict.fromkeys(value for _, value in parse_qsl(urlsplit(endpoint).query, keep_blank_values=True) if value))


def _redact_models_endpoint(endpoint: str | None) -> str | None:
    """Redact the display URL while retaining a harmless api-version hint."""
    if not endpoint:
        return None
    try:
        redacted = _wb.redact_url(endpoint) or "<redacted>"
        safe_parts = urlsplit(redacted)
        raw_parts = urlsplit(endpoint)
        display_pairs = []
        for key, value in parse_qsl(raw_parts.query, keep_blank_values=True):
            display_pairs.append((key, value if key.casefold() == "api-version" else "<redacted>"))
        netloc = safe_parts.netloc.rsplit("@", 1)[-1]
        return urlunsplit((safe_parts.scheme, netloc, safe_parts.path, urlencode(display_pairs), ""))
    except ValueError:
        return "<redacted>"


def _read_auth_json_token(codex_home: Path) -> str | None:
    auth = _storage._read_json_object(codex_home / "auth.json")
    for key in ("OPENAI_API_KEY", "api_key", "token", "access_token"):
        val = _wb._clean_optional_str(auth.get(key))
        if val:
            return val
    tokens = auth.get("tokens")
    if isinstance(tokens, dict):
        for key in ("access_token", "api_key", "token"):
            val = _wb._clean_optional_str(tokens.get(key))
            if val:
                return val
    return None


def _allows_personal_credentials(provider: str, cfg: Mapping[str, Any]) -> bool:
    # 显式指定环境变量即限定了凭据来源；私有登录只可回退至官方 HTTPS 端点。
    requires_auth = cfg.get("requires_openai_auth")
    if "env_key" in cfg or requires_auth is False or (provider != "openai" and requires_auth is not True):
        return False
    if "base_url" not in cfg:
        return provider == "openai"
    url = _wb._clean_optional_str(cfg.get("base_url"))
    if not url:
        return False
    try:
        parts = urlsplit(url)
        return parts.scheme == "https" and parts.netloc.lower() in ("api.openai.com", "api.openai.com:443")
    except ValueError:
        return False


def _resolve_provider_headers(
    codex_home: Path,
    provider: str,
    provider_cfg: Mapping[str, Any],
    env: Mapping[str, str],
) -> tuple[dict[str, str], list[str]]:
    headers: dict[str, str] = {
        "Accept": "application/json",
        "User-Agent": "agy-codex-catalog-sync/1.8",
    }
    secrets: list[str] = []

    raw_http = provider_cfg.get("http_headers")
    if isinstance(raw_http, Mapping):
        for k, v in raw_http.items():
            if not isinstance(k, str) or not isinstance(v, str):
                continue
            hk, hv = k.strip(), v.strip()
            if not hk or not hv or _CONTROL_CHAR_RE.search(hk) or _CONTROL_CHAR_RE.search(hv):
                continue
            headers[hk] = hv
            if _wb.is_sensitive_key(hk) or hk.lower() == "authorization":
                secrets.append(hv)

    raw_env_http = provider_cfg.get("env_http_headers")
    if isinstance(raw_env_http, Mapping):
        for k, env_name in raw_env_http.items():
            if not isinstance(k, str) or not isinstance(env_name, str):
                continue
            hk, en = k.strip(), env_name.strip()
            if not hk or not en or _CONTROL_CHAR_RE.search(hk):
                continue
            hv = _wb._clean_optional_str(env.get(en))
            if not hv or _CONTROL_CHAR_RE.search(hv):
                continue
            headers[hk] = hv
            secrets.append(hv)

    has_auth_header = any(k.lower() == "authorization" for k in headers)
    if not has_auth_header:
        token: str | None = None
        env_key = _wb._clean_optional_str(provider_cfg.get("env_key"))
        if env_key:
            token = _wb._clean_optional_str(env.get(env_key))
        if not token:
            for field in ("experimental_bearer_token", "api_key"):
                candidate = _wb._clean_optional_str(provider_cfg.get(field))
                if candidate:
                    token = candidate
                    break
        if not token and _allows_personal_credentials(provider, provider_cfg):
            for key in ("CODEX_API_KEY", "OPENAI_API_KEY"):
                candidate = _wb._clean_optional_str(env.get(key))
                if candidate:
                    token = candidate
                    break
            if not token:
                token = _read_auth_json_token(codex_home)
        if token and not _CONTROL_CHAR_RE.search(token):
            headers["Authorization"] = f"Bearer {token}"
            secrets.extend([token, f"Bearer {token}"])

    return headers, secrets


def _fetch_remote_models_json(
    endpoint: str,
    hostname: str,
    headers: Mapping[str, str],
    *,
    timeout: float,
    secrets: Sequence[str],
    opener_factory: Callable[[bool], urllib.request.OpenerDirector] | None = None,
) -> tuple[Any | None, str | None]:
    is_loopback = hostname in LOOPBACK_HOSTS
    if opener_factory is not None:
        opener = opener_factory(is_loopback)
    elif is_loopback:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())
    else:
        opener = urllib.request.build_opener(_NoRedirectHandler())

    req = urllib.request.Request(endpoint, headers=dict(headers), method="GET")
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read(MAX_SYNC_RESPONSE_BYTES + 1)
    except _RedirectBlockedError as exc:
        return None, f"网关返回重定向 (HTTP {exc.code})，出于凭据安全已拒绝自动跟随。"
    except urllib.error.HTTPError as exc:
        code = int(getattr(exc, "code", 0) or 0)
        try:
            exc.close()
        except Exception:
            pass
        if code in (401, 403):
            return None, f"网关鉴权失败 (HTTP {code})，请检查 Provider 凭据或环境变量。"
        if code == 404:
            return None, "网关未提供 /models 接口 (HTTP 404)，请确认 base_url 配置。"
        return None, f"网关返回异常状态 (HTTP {code})。"
    except (TimeoutError, socket.timeout):
        return None, f"连接网关超时 ({timeout:.0f}s)，请确认网关服务是否已启动。"
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        if isinstance(reason, (TimeoutError, socket.timeout)):
            return None, f"连接网关超时 ({timeout:.0f}s)，请确认网关服务是否已启动。"
        detail = _scrub_secrets(str(reason), secrets)[:180]
        return None, f"连接网关失败：{detail}"
    except (OSError, http.client.HTTPException) as exc:
        detail = _scrub_secrets(str(exc), secrets)[:180]
        return None, f"读取网关响应失败：{detail}"

    if len(raw) > MAX_SYNC_RESPONSE_BYTES:
        return None, "网关响应体超过 2 MiB 限制，已中止解析。"

    try:
        parsed = json.loads(raw.decode("utf-8-sig"), parse_constant=_storage._reject_json_constant)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None, "网关返回的不是有效的 JSON 响应。"

    return parsed, None


def _parse_remote_models(payload: Any) -> tuple[list[dict[str, Any]], list[str], str | None]:
    raw_items: Any
    if isinstance(payload, dict):
        if isinstance(payload.get("data"), list):
            raw_items = payload["data"]
        elif isinstance(payload.get("models"), list):
            raw_items = payload["models"]
        else:
            return [], [], "网关 JSON 缺少 data 或 models 模型列表字段。"
    elif isinstance(payload, list):
        raw_items = payload
    else:
        return [], [], "网关返回的模型列表格式不受支持。"

    warnings: list[str] = []
    seen: set[str] = set()
    parsed: list[dict[str, Any]] = []
    truncated = False

    for item in raw_items:
        if not isinstance(item, dict):
            continue
        slug = _clean_slug(item.get("slug") or item.get("id"))
        if not slug or slug in seen:
            continue
        if len(parsed) >= MAX_SYNC_MODELS:
            truncated = True
            break
        seen.add(slug)
        display_name = _wb._clean_optional_str(item.get("display_name") or item.get("name")) or slug
        owned_by = _wb._clean_optional_str(item.get("owned_by"))
        cw = (
            _clean_positive_int(item.get("context_window"), min_val=MIN_CONTEXT_WINDOW)
            or _clean_positive_int(item.get("max_context_window"), min_val=MIN_CONTEXT_WINDOW)
            or _clean_positive_int(item.get("context_length"), min_val=MIN_CONTEXT_WINDOW)
            or _clean_positive_int(item.get("max_input_tokens"), min_val=MIN_CONTEXT_WINDOW)
        )
        def_eff = _wb._clean_optional_str(item.get("default_reasoning_level"))
        if def_eff and not _wb.EFFORT_RE.match(def_eff):
            def_eff = None
        levels = _wb._normalize_efforts_list(
            item.get("supported_reasoning_levels") or item.get("reasoning_efforts")
        )
        parsed.append(
            {
                "slug": slug,
                "display_name": display_name,
                "owned_by": owned_by,
                "context_window": cw,
                "default_reasoning_level": def_eff,
                "supported_reasoning_levels": levels,
            }
        )

    if truncated:
        warnings.append(f"网关返回超过 {MAX_SYNC_MODELS} 个模型，已截断至前 {MAX_SYNC_MODELS} 个。")

    return parsed, warnings, None


def _resolve_unresolved_catalog_path(
    codex_home: Path,
    base_cfg: Mapping[str, Any],
    worker_cfg: Mapping[str, Any],
    wb_cfg: Mapping[str, Any],
) -> tuple[Path | None, str | None, str]:
    """Return the un-resolved configured catalog path (without following symlinks) and mode."""
    mapping = wb_cfg.get("mapping") or {}
    cat_mode = str(mapping.get("catalog_mode") or "auto")
    if cat_mode == "off":
        return None, None, cat_mode
    if cat_mode == "custom":
        raw_path = _wb._clean_optional_str(mapping.get("catalog_path_override"))
    else:
        raw_path = _wb._clean_optional_str(worker_cfg.get("model_catalog_json")) or _wb._clean_optional_str(
            base_cfg.get("model_catalog_json")
        )
    if not raw_path:
        return None, None, cat_mode
    raw_p = Path(raw_path).expanduser()
    unres = raw_p if raw_p.is_absolute() else (codex_home / raw_p)
    return unres, raw_path, cat_mode


def _inspect_catalog_writability(
    codex_home: Path,
    base_cfg: Mapping[str, Any],
    worker_cfg: Mapping[str, Any],
    wb_cfg: Mapping[str, Any],
) -> tuple[Path | None, Path | None, bool, str | None]:
    """Check catalog path safety without following symlinks and verify JSON object schema."""
    import codex_catalog

    resolved_path, _, _ = codex_catalog.resolve_catalog_path(codex_home, dict(base_cfg), dict(worker_cfg), dict(wb_cfg))
    unres_path, _, cat_mode = _resolve_unresolved_catalog_path(codex_home, base_cfg, worker_cfg, wb_cfg)

    if cat_mode == "off":
        return None, None, False, "当前模型目录来源已设为关闭 (off)，请改用「仅同步到插件工作台」或在高级设置中启用模型目录。"
    if unres_path is None:
        return None, None, False, "当前未配置 model_catalog_json 文件，可改用「仅同步到插件工作台」。"
    if resolved_path is None:
        return unres_path, None, False, f"未找到配置的模型目录文件 ({unres_path.name})，可改用「仅同步到插件工作台」。"
    try:
        _storage.verify_non_link_regular_file(unres_path)
    except ValueError:
        return unres_path, resolved_path, False, "目标模型目录路径为符号链接或重解析点，出于安全拒绝写入，请改用「仅同步到插件工作台」。"

    except OSError:
        return unres_path, resolved_path, False, "无法访问目标 model_catalog_json 文件。"

    if resolved_path.name.casefold() in {"config.toml", "worker.config.toml", "auth.json"}:
        return unres_path, resolved_path, False, "config.toml、worker.config.toml 和 auth.json 不能作为可写模型目录。"

    try:
        raw_bytes = _storage.read_regular_file_bytes(unres_path)
        doc = json.loads(raw_bytes.decode("utf-8-sig"), parse_constant=_storage._reject_json_constant)
    except (OSError, ValueError, UnicodeDecodeError, RecursionError):
        return unres_path, resolved_path, False, "目标 model_catalog_json 无法解析为合法 JSON，请检查文件格式或改用「仅同步到插件工作台」。"

    if not isinstance(doc, dict) or not isinstance(doc.get("models"), list):
        return unres_path, resolved_path, False, "目标 model_catalog_json 顶层缺少 models 数组，无法无损写回，请改用「仅同步到插件工作台」。"

    return unres_path, resolved_path, True, None


def inspect_catalog_writability(
    codex_home: Path,
    base_cfg: Mapping[str, Any],
    worker_cfg: Mapping[str, Any],
    wb_cfg: Mapping[str, Any],
) -> tuple[Path | None, Path | None, bool, str | None]:
    """Return the configured and resolved paths, writability, and any rejection reason."""
    return _inspect_catalog_writability(codex_home, base_cfg, worker_cfg, wb_cfg)


def _with_remote_defaults(model: Mapping[str, Any]) -> dict[str, Any]:
    return {
        **model,
        "context_window": model["context_window"] or DEFAULT_CONTEXT_WINDOW,
        "default_reasoning_level": model["default_reasoning_level"] or DEFAULT_REASONING_LEVEL,
        "supported_reasoning_levels": list(model["supported_reasoning_levels"] or DEFAULT_REASONING_LEVELS),
    }


def sync_provider_models(
    codex_home: Path | str | None = None,
    data_dir: Path | str | None = None,
    *,
    provider: str | None = None,
    timeout: float | int | None = None,
    env: Mapping[str, str] | None = None,
    opener_factory: Callable[[bool], urllib.request.OpenerDirector] | None = None,
) -> dict[str, Any]:
    """Read-only fetch of `/v1/models` from the active/requested Provider + 4-state catalog Diff."""
    import codex_catalog

    timeout_sec = _clamp_timeout(timeout)
    chome = _storage.get_codex_home(codex_home)
    ddir = _storage.get_plugin_data_dir(data_dir)
    environment = os.environ if env is None else env

    base_cfg, base_err = _wb.load_toml_file(chome / "config.toml")
    worker_cfg, worker_err = _wb.load_toml_file(chome / "worker.config.toml")
    wb_cfg = codex_catalog.load_workbench_config(ddir)

    warnings: list[str] = []
    if base_err:
        warnings.append(base_err)
    if worker_err:
        warnings.append(worker_err)

    resolved_eff_model: str | None = None
    resolved_eff_provider: str | None = None
    try:
        resolved = codex_catalog.resolve_effective_run_config(
            chome, ddir, enforce_orchestrator_guard=False, workbench_config=wb_cfg,
        )
        resolved_eff_model = _wb._clean_optional_str(resolved["effective"].get("model"))
        resolved_eff_provider = _wb._clean_optional_str(resolved["effective"].get("provider"))
    except (ValueError, OSError, RuntimeError):
        resolved_eff_provider = codex_catalog.resolve_effective_provider(
            workbench_default_provider=(wb_cfg.get("defaults") or {}).get("provider"),
            worker_provider=worker_cfg.get("model_provider"),
            base_provider=base_cfg.get("model_provider"),
        )

    target_provider = _wb._clean_optional_str(provider) or resolved_eff_provider or "openai"
    provider_cfg = codex_catalog._merged_provider_config(base_cfg, worker_cfg, target_provider)

    unres_catalog, resolved_catalog, catalog_writable, catalog_writable_reason = inspect_catalog_writability(
        chome, base_cfg, worker_cfg, wb_cfg,
    )
    display_catalog_path = str(unres_catalog) if unres_catalog is not None else (
        str(resolved_catalog) if resolved_catalog is not None else None
    )
    catalog_filename = unres_catalog.name if unres_catalog is not None else (
        resolved_catalog.name if resolved_catalog is not None else None
    )

    def error_payload(message: str, *, endpoint: str | None = None) -> dict[str, Any]:
        return {
            "ok": False,
            "provider": target_provider,
            "endpoint": _redact_models_endpoint(endpoint),
            "catalog_path": display_catalog_path,
            "catalog_filename": catalog_filename,
            "catalog_writable": catalog_writable,
            "catalog_writable_reason": catalog_writable_reason,
            "remote_count": 0,
            "remote_models": [],
            "unchanged_count": 0,
            "added": [],
            "unhidden": [],
            "missing_upstream": [],
            "warnings": warnings,
            "error": message,
        }

    try:
        endpoint, hostname = _build_models_endpoint(
            provider_cfg.get("base_url"), provider_cfg.get("query_params"),
        )
        endpoint_secrets = _endpoint_query_secrets(endpoint)
    except ValueError as exc:
        return error_payload(str(exc))

    headers, secrets = _resolve_provider_headers(chome, target_provider, provider_cfg, environment)
    secrets = list(dict.fromkeys([*secrets, *endpoint_secrets]))
    payload, fetch_err = _fetch_remote_models_json(
        endpoint, hostname, headers, timeout=timeout_sec, secrets=secrets, opener_factory=opener_factory,
    )
    if fetch_err is not None:
        return error_payload(fetch_err, endpoint=endpoint)

    remote_models, parse_warnings, parse_err = _parse_remote_models(payload)
    warnings.extend(parse_warnings)
    if parse_err is not None:
        return error_payload(parse_err, endpoint=endpoint)

    active_default_slugs: set[str] = set()
    for cand in (
        resolved_eff_model,
        (wb_cfg.get("defaults") or {}).get("model"),
        worker_cfg.get("model"),
        base_cfg.get("model"),
    ):
        if cleaned := _wb._clean_optional_str(cand):
            active_default_slugs.add(cleaned)

    added: list[dict[str, Any]] = []
    unhidden: list[dict[str, Any]] = []
    missing_upstream: list[dict[str, Any]] = []
    unchanged_count = 0

    catalog_models: list[dict[str, Any]] = []
    catalog_parsed = False
    if resolved_catalog is not None:
        parsed_local, cat_err = codex_catalog.parse_catalog_file(resolved_catalog, "catalog")
        if cat_err:
            warnings.append(cat_err)
        else:
            catalog_models = parsed_local
            catalog_parsed = True

    remote_slugs = {m["slug"] for m in remote_models}

    if catalog_parsed:
        local_by_slug = {m["slug"]: m for m in catalog_models}
        for rm in remote_models:
            slug = rm["slug"]
            local_entry = local_by_slug.get(slug)
            if local_entry is None:
                added.append(_with_remote_defaults(rm))
            elif local_entry.get("visibility") == "hide":
                unhidden.append(
                    {
                        "slug": slug,
                        "display_name": local_entry.get("display_name") or slug,
                        "context_window": local_entry.get("context_window"),
                        "default_reasoning_level": local_entry.get("default_reasoning_level"),
                        "supported_reasoning_levels": list(local_entry.get("supported_reasoning_levels") or []),
                        "current_visibility": "hide",
                    }
                )
            else:
                unchanged_count += 1

        for lm in catalog_models:
            slug = lm["slug"]
            if lm.get("visibility") != "hide" and slug not in remote_slugs:
                missing_upstream.append(
                    {
                        "slug": slug,
                        "display_name": lm.get("display_name") or slug,
                        "context_window": lm.get("context_window"),
                        "default_reasoning_level": lm.get("default_reasoning_level"),
                        "supported_reasoning_levels": list(lm.get("supported_reasoning_levels") or []),
                        "is_active_default": slug in active_default_slugs,
                    }
                )
    else:
        # Fallback diff against workbench custom_models / excluded_models when no catalog file is active.
        custom_list = [m for m in (wb_cfg.get("custom_models") or []) if isinstance(m, dict) and m.get("slug")]
        custom_by_slug = {str(m["slug"]): m for m in custom_list}
        excluded_set = set(wb_cfg.get("excluded_models") or [])
        for rm in remote_models:
            slug = rm["slug"]
            if slug in excluded_set:
                existing = custom_by_slug.get(slug)
                unhidden.append(
                    {
                        "slug": slug,
                        "display_name": (existing.get("display_name") if existing else None) or rm["display_name"],
                        "context_window": (existing.get("context_window") if existing else None) or rm["context_window"],
                        "default_reasoning_level": (existing.get("default_reasoning_level") if existing else None) or rm["default_reasoning_level"],
                        "supported_reasoning_levels": list(
                            (existing.get("supported_reasoning_levels") if existing else None)
                            or rm["supported_reasoning_levels"]
                            or []
                        ),
                        "current_visibility": "excluded",
                    }
                )
            elif slug not in custom_by_slug:
                added.append(_with_remote_defaults(rm))
            else:
                unchanged_count += 1

        for cm in custom_list:
            slug = str(cm["slug"])
            if slug not in excluded_set and slug not in remote_slugs:
                missing_upstream.append(
                    {
                        "slug": slug,
                        "display_name": cm.get("display_name") or slug,
                        "context_window": cm.get("context_window"),
                        "default_reasoning_level": cm.get("default_reasoning_level"),
                        "supported_reasoning_levels": list(cm.get("supported_reasoning_levels") or []),
                        "is_active_default": slug in active_default_slugs,
                    }
                )

    return {
        "ok": True,
        "provider": target_provider,
        "endpoint": _redact_models_endpoint(endpoint),
        "catalog_path": display_catalog_path,
        "catalog_filename": catalog_filename,
        "catalog_writable": catalog_writable,
        "catalog_writable_reason": catalog_writable_reason,
        "remote_count": len(remote_models),
        "remote_models": [_with_remote_defaults(model) for model in remote_models],
        "unchanged_count": unchanged_count,
        "added": added,
        "unhidden": unhidden,
        "missing_upstream": missing_upstream,
        "warnings": warnings,
        "error": None,
    }


def _normalize_add_items(raw_add: Any) -> list[dict[str, Any]]:
    if raw_add is None:
        return []
    if not isinstance(raw_add, (list, tuple)):
        raise ValueError("'add' must be a list of model objects.")
    if len(raw_add) > MAX_SYNC_MODELS:
        raise ValueError(f"'add' exceeds maximum of {MAX_SYNC_MODELS} items.")
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw_add:
        if not isinstance(item, Mapping):
            raise ValueError("Each item in 'add' must be an object.")
        slug = _clean_slug(item.get("slug"))
        if not slug:
            raise ValueError("Each item in 'add' requires a valid non-empty 'slug'.")
        if slug in seen:
            continue
        seen.add(slug)
        display_name = _wb._clean_optional_str(item.get("display_name")) or slug
        if len(display_name) > 256 or _CONTROL_CHAR_RE.search(display_name):
            display_name = slug
        cw_raw = item.get("context_window")
        cw = DEFAULT_CONTEXT_WINDOW if cw_raw is None else _clean_positive_int(cw_raw, min_val=MIN_CONTEXT_WINDOW)
        if cw is None:
            raise ValueError(f"Invalid context_window for '{slug}': must be between {MIN_CONTEXT_WINDOW} and {MAX_CONTEXT_WINDOW}.")
        efforts = _wb._normalize_efforts_list(item.get("supported_reasoning_levels"))
        if not efforts:
            efforts = list(DEFAULT_REASONING_LEVELS)
        def_eff = _wb._clean_optional_str(item.get("default_reasoning_level"))
        if def_eff is not None and not _wb.EFFORT_RE.match(def_eff):
            raise ValueError(f"Invalid default_reasoning_level for '{slug}': {def_eff!r}")
        if not def_eff:
            def_eff = DEFAULT_REASONING_LEVEL if DEFAULT_REASONING_LEVEL in efforts else efforts[0]
        elif def_eff not in efforts:
            efforts.append(def_eff)
        out.append(
            {
                "slug": slug,
                "display_name": display_name,
                "context_window": cw,
                "default_reasoning_level": def_eff,
                "supported_reasoning_levels": efforts,
            }
        )
    return out


def _normalize_update_items(raw_update: Any) -> list[dict[str, Any]]:
    if raw_update is None:
        return []
    if not isinstance(raw_update, (list, tuple)):
        raise ValueError("'update' must be a list of model objects.")
    if len(raw_update) > MAX_SYNC_MODELS:
        raise ValueError(f"'update' exceeds maximum of {MAX_SYNC_MODELS} items.")
    out: dict[str, dict[str, Any]] = {}
    for item in raw_update:
        if not isinstance(item, dict):
            raise ValueError("Each item in 'update' must be an object.")
        slug = _clean_slug(item.get("slug"))
        if not slug:
            raise ValueError("Each item in 'update' requires a valid non-empty 'slug'.")
        patch: dict[str, Any] = {"slug": slug}
        if "display_name" in item:
            raw_name = item["display_name"]
            if (not isinstance(raw_name, str) or len(raw_name) > 256
                    or any(category(ch) == "Cc" for ch in raw_name)):
                raise ValueError(f"Invalid display_name for '{slug}'.")
            patch["display_name"] = raw_name
        if "context_window" in item:
            cw = item["context_window"]
            if type(cw) is not int or not MIN_CONTEXT_WINDOW <= cw <= MAX_CONTEXT_WINDOW:
                raise ValueError(f"Invalid context_window for '{slug}': must be an integer between "
                                 f"{MIN_CONTEXT_WINDOW} and {MAX_CONTEXT_WINDOW}.")
            patch["context_window"] = cw
        if "default_reasoning_level" in item:
            default = item["default_reasoning_level"]
            if not isinstance(default, str) or not _wb.EFFORT_RE.fullmatch(default):
                raise ValueError(f"Invalid default_reasoning_level for '{slug}'.")
            patch["default_reasoning_level"] = default
        if "supported_reasoning_levels" in item:
            raw_levels = item["supported_reasoning_levels"]
            if not isinstance(raw_levels, list):
                raise ValueError(f"Invalid supported_reasoning_levels for '{slug}': must be a list.")
            levels = _wb._normalize_efforts_list(raw_levels)
            if (default := patch.get("default_reasoning_level")) and default not in levels:
                levels.append(default)
            patch["supported_reasoning_levels"] = levels
        out.setdefault(slug, patch)
    return list(out.values())


def _normalize_slug_list(raw_list: Any, field: str) -> list[str]:
    if raw_list is None:
        return []
    if not isinstance(raw_list, (list, tuple)):
        raise ValueError(f"'{field}' must be a list of model slug strings.")
    if len(raw_list) > MAX_SYNC_MODELS:
        raise ValueError(f"'{field}' exceeds maximum of {MAX_SYNC_MODELS} items.")
    out: list[str] = []
    seen: set[str] = set()
    for val in raw_list:
        slug = _clean_slug(val)
        if not slug:
            raise ValueError(f"Invalid model slug in '{field}'.")
        if slug not in seen:
            seen.add(slug)
            out.append(slug)
    return out


def _extract_catalog_template_defaults(models: Sequence[Any]) -> tuple[str, dict[str, Any], int]:
    base_instructions = _DEFAULT_BASE_INSTRUCTIONS
    truncation_policy = copy.deepcopy(_DEFAULT_TRUNCATION_POLICY)
    max_priority = 999
    found_base = False
    found_trunc = False
    for entry in models:
        if not isinstance(entry, Mapping):
            continue
        if not found_base and isinstance(entry.get("base_instructions"), str) and entry["base_instructions"].strip():
            base_instructions = entry["base_instructions"]
            found_base = True
        if not found_trunc and isinstance(entry.get("truncation_policy"), dict) and entry["truncation_policy"]:
            truncation_policy = copy.deepcopy(entry["truncation_policy"])
            found_trunc = True
        prio = entry.get("priority")
        if type(prio) is int and prio > max_priority:
            max_priority = prio
    return base_instructions, truncation_policy, max_priority + 1


def _build_codex_catalog_entry(
    spec: Mapping[str, Any],
    *,
    provider: str | None,
    base_instructions: str,
    truncation_policy: Mapping[str, Any],
    priority: int,
) -> dict[str, Any]:
    cw = int(spec["context_window"])
    efforts = list(spec["supported_reasoning_levels"])
    default_effort = str(spec["default_reasoning_level"])
    return {
        "slug": spec["slug"],
        "display_name": spec["display_name"],
        "description": (
            f"Synced from provider '{provider}'" if provider else "Synced from provider gateway"
        ),
        "visibility": "list",
        "supported_in_api": True,
        "shell_type": "shell_command",
        "input_modalities": ["text", "image"],
        "context_window": cw,
        "max_context_window": cw,
        "effective_context_window_percent": 95,
        "default_reasoning_level": default_effort,
        "default_reasoning_summary": "none",
        "supported_reasoning_levels": [
            {
                "effort": lv,
                "description": _EFFORT_DESCRIPTIONS.get(lv, f"Reasoning level {lv}"),
            }
            for lv in efforts
        ],
        "supports_reasoning_summaries": True,
        "supports_parallel_tool_calls": False,
        "supports_image_detail_original": False,
        "supports_search_tool": False,
        "support_verbosity": False,
        "experimental_supported_tools": [],
        "base_instructions": base_instructions,
        "truncation_policy": copy.deepcopy(dict(truncation_policy)),
        "priority": priority,
        "availability_nux": None,
        "upgrade": None,
    }


def _catalog_effort(level: str) -> dict[str, str]:
    return {
        "effort": level,
        "description": _EFFORT_DESCRIPTIONS.get(level, f"Reasoning effort: {level}"),
    }


def _patch_model_parameters(entry: dict[str, Any], item: Mapping[str, Any], *, catalog: bool) -> bool:
    patch = {key: value for key, value in item.items() if key != "slug"}
    if catalog and "context_window" in patch:
        patch["max_context_window"] = patch["context_window"]

    effort_key = "supported_reasoning_levels"
    default_key = "default_reasoning_level"
    default = patch.get(default_key, entry.get(default_key))
    if effort_key in patch:
        levels = list(patch[effort_key])
        if isinstance(default, str) and _wb.EFFORT_RE.fullmatch(default) and default not in levels:
            levels.append(default)
        patch[effort_key] = [_catalog_effort(lv) for lv in levels] if catalog else levels
    elif default_key in patch:
        original_levels = entry.get(effort_key)
        if default not in _wb._normalize_efforts_list(original_levels):
            # A default-only edit keeps the original entries, including their descriptions.
            levels = list(original_levels) if isinstance(original_levels, list) else []
            patch[effort_key] = levels + [_catalog_effort(default) if catalog else default]

    changed = any(key not in entry or entry[key] != value or type(entry[key]) is not type(value)
                  for key, value in patch.items())
    if changed:
        entry.update(patch)
    return changed


def _workbench_entry(model: Mapping[str, Any], *, provider: str | None) -> dict[str, Any]:
    return {
        "slug": model["slug"],
        "display_name": model.get("display_name") or model["slug"],
        "provider": model.get("provider") or provider,
        "context_window": model.get("context_window"),
        "default_reasoning_level": model.get("default_reasoning_level"),
        "supported_reasoning_levels": list(model.get("supported_reasoning_levels") or []),
        "visibility": model.get("visibility", "list"),
    }


def _apply_workbench_changes(
    chome: Path,
    ddir: Path,
    base_cfg: dict[str, Any],
    worker_cfg: dict[str, Any],
    wb_cfg: dict[str, Any],
    *,
    catalog_slugs: set[str] | None,
    provider: str | None,
    add_items: list[dict[str, Any]],
    unhide_slugs: list[str],
    hide_slugs: list[str],
    update_items: list[dict[str, Any]],
    remove_slugs: list[str],
) -> tuple[int, int, set[str], int, int]:
    import codex_catalog

    original_custom = wb_cfg.get("custom_models") or []
    original_excluded = wb_cfg.get("excluded_models") or []
    custom = {m["slug"]: dict(m) for m in original_custom}
    excluded = dict.fromkeys(original_excluded)
    original_custom_slugs = set(custom)
    visible_custom = {slug for slug, row in custom.items() if row.get("visibility") != "hide"}
    hide_set = set(hide_slugs)
    remove_set = set(remove_slugs)
    removed_custom_count = sum(slug in custom for slug in remove_slugs)
    hidden: set[str] = set()
    added_count = unhidden_count = updated_count = 0

    # Remove explicit orphans first, so a simultaneous hide still takes effect on backing models.
    for slug in remove_slugs:
        custom.pop(slug, None)
        if slug not in hide_set:
            excluded.pop(slug, None)

    # 两种目标都可能删除覆盖项而重新暴露 config/cache，不能只检查目录中的 slug。
    backed: dict[str, dict[str, Any]] = {}
    if (catalog_slugs is None and (update_items or unhide_slugs)) or (hide_set - (catalog_slugs or set())):
        models, _ = codex_catalog._collect_all_models(chome, base_cfg, worker_cfg, {
            **wb_cfg, "custom_models": [],
            "mapping": {**(wb_cfg.get("mapping") or {}), "include_models_cache": True},
        })
        backed = {m["slug"]: m for m in models}

    if catalog_slugs is None:
        for item in add_items:
            slug = item["slug"]
            added_count += slug not in custom
            custom[slug] = _workbench_entry(item, provider=provider)
            excluded.pop(slug, None)
        for slug in unhide_slugs:
            if slug in excluded:
                excluded.pop(slug, None)
                unhidden_count += 1
            if slug in custom and custom[slug].get("visibility") == "hide":
                custom[slug]["visibility"] = "list"
                unhidden_count += 1
            elif backed.get(slug, {}).get("visibility") == "hide" and slug not in custom:
                custom[slug] = {**_workbench_entry(backed[slug], provider=provider), "visibility": "list"}
                unhidden_count += 1
        for item in update_items:
            slug = item["slug"]
            if slug not in custom:
                custom[slug] = _workbench_entry(backed.get(slug, {"slug": slug}), provider=provider)
                excluded.pop(slug, None)
                _patch_model_parameters(custom[slug], item, catalog=False)
                updated_count += 1
            else:
                updated_count += _patch_model_parameters(custom[slug], item, catalog=False)
    else:
        for slug in [*(item["slug"] for item in add_items), *unhide_slugs]:
            excluded.pop(slug, None)
            if slug in catalog_slugs:
                custom.pop(slug, None)
        for item in update_items:
            slug = item["slug"]
            if slug not in catalog_slugs and slug in custom:
                updated_count += _patch_model_parameters(custom[slug], item, catalog=False)

    for slug in hide_slugs:
        was_custom = slug in original_custom_slugs
        in_catalog = catalog_slugs is not None and slug in catalog_slugs
        if catalog_slugs is None and slug in custom and slug not in backed:
            # 仅工作台模式下没有后备来源的覆盖项可以原地隐藏，保留可逆性。
            custom[slug]["visibility"] = "hide"
            excluded.pop(slug, None)
        else:
            custom.pop(slug, None)
            if in_catalog or (was_custom and slug not in backed):
                excluded.pop(slug, None)
            else:
                if (not was_custom and slug not in excluded and slug in backed
                        and backed[slug].get("visibility") != "hide"):
                    hidden.add(slug)
                excluded[slug] = None
        if slug in visible_custom and (slug not in remove_set or in_catalog or slug in backed):
            hidden.add(slug)

    next_custom = list(custom.values())
    next_excluded = list(excluded)
    if next_custom != original_custom or next_excluded != original_excluded:
        _wb._save_workbench_config(
            {"custom_models": next_custom, "excluded_models": next_excluded}, ddir,
        )
    return added_count, unhidden_count, hidden, updated_count, removed_custom_count


def apply_catalog_sync(
    codex_home: Path | str | None = None,
    data_dir: Path | str | None = None,
    *,
    target: str,
    provider: str | None = None,
    add: Sequence[Mapping[str, Any]] = (),
    unhide: Sequence[str] = (),
    hide: Sequence[str] = (),
    update: Sequence[Mapping[str, Any]] = (),
    remove_custom: Sequence[str] = (),
) -> dict[str, Any]:
    """Apply user-confirmed changes to the Codex catalog and/or workbench config."""
    import codex_catalog

    if target not in ("codex_catalog", "workbench_only"):
        raise ValueError("'target' must be 'codex_catalog' or 'workbench_only'.")

    add_items = _normalize_add_items(add)
    unhide_slugs = _normalize_slug_list(unhide, "unhide")
    hide_slugs = _normalize_slug_list(hide, "hide")
    update_items = _normalize_update_items(update)
    remove_slugs = _normalize_slug_list(remove_custom, "remove_custom")

    add_set = {item["slug"] for item in add_items}
    unhide_set = set(unhide_slugs)
    hide_set = set(hide_slugs)
    update_set = {item["slug"] for item in update_items}
    remove_set = set(remove_slugs)
    if (add_set & hide_set) or (unhide_set & hide_set) or (add_set & unhide_set):
        raise ValueError("同步操作列表中存在冲突的重复模型（add / unhide / hide 不可重叠）。")
    if update_set & (hide_set | remove_set) or remove_set & (add_set | unhide_set):
        raise ValueError("同步操作列表中存在冲突的重复模型（update / remove_custom 操作重叠）。")

    chome = _storage.get_codex_home(codex_home)
    ddir = _storage.get_plugin_data_dir(data_dir)
    base_cfg, base_err = _wb.load_toml_file(chome / "config.toml")
    worker_cfg, worker_err = _wb.load_toml_file(chome / "worker.config.toml")
    if base_err or worker_err:
        raise RuntimeError(base_err or worker_err)
    if codex_catalog.load_workbench_config(ddir).get("_config_error"):
        raise ValueError("Workbench config is damaged or unreadable; repair it before syncing.")

    # 先认领再加锁；固定顺序为工作台锁 -> 目录锁，锁内禁止调用公开保存接口重入。
    _storage.ensure_data_receipt(ddir)
    with _storage._workbench_config_lock(ddir):
        wb_cfg = codex_catalog.load_workbench_config(ddir)
        if wb_cfg.get("_config_error"):
            raise ValueError("Workbench config is damaged or unreadable; repair it before syncing.")
        return _apply_catalog_sync_locked(
            chome, ddir, base_cfg, worker_cfg, wb_cfg, target=target, provider=provider,
            add_items=add_items, unhide_slugs=unhide_slugs, hide_slugs=hide_slugs,
            update_items=update_items, remove_slugs=remove_slugs,
        )


def _apply_catalog_sync_locked(
    chome: Path, ddir: Path, base_cfg: dict[str, Any], worker_cfg: dict[str, Any], wb_cfg: dict[str, Any],
    *, target: str, provider: str | None, add_items: list[dict[str, Any]], unhide_slugs: list[str],
    hide_slugs: list[str], update_items: list[dict[str, Any]], remove_slugs: list[str],
) -> dict[str, Any]:
    import codex_catalog

    resolved_provider = _wb._clean_optional_str(provider) or codex_catalog.resolve_effective_provider(
        workbench_default_provider=(wb_cfg.get("defaults") or {}).get("provider"),
        worker_provider=worker_cfg.get("model_provider"),
        base_provider=base_cfg.get("model_provider"),
    )

    added_count = unhidden_count = updated_count = 0
    hidden: set[str] = set()
    backup_path: str | None = None
    applied_catalog_path: str | None = None

    def apply_workbench(catalog_slugs: set[str] | None) -> int:
        nonlocal added_count, unhidden_count, updated_count
        added, unhidden, wb_hidden, updated, removed = _apply_workbench_changes(
            chome, ddir, base_cfg, worker_cfg, wb_cfg, catalog_slugs=catalog_slugs, provider=resolved_provider,
            add_items=add_items, unhide_slugs=unhide_slugs, hide_slugs=hide_slugs,
            update_items=update_items, remove_slugs=remove_slugs,
        )
        added_count += added
        unhidden_count += unhidden
        updated_count += updated
        hidden.update(wb_hidden)
        return removed

    remove_only = bool(remove_slugs) and not (add_items or unhide_slugs or hide_slugs or update_items)
    if target == "workbench_only" or remove_only:
        removed_custom_count = apply_workbench(None if target == "workbench_only" else set())
    else:
        unres_catalog, resolved_catalog, writable, reason = inspect_catalog_writability(
            chome, base_cfg, worker_cfg, wb_cfg,
        )
        if not writable or unres_catalog is None or resolved_catalog is None:
            raise ValueError(reason or "无法写入目标 model_catalog_json，请改用「仅同步到插件工作台」。")
        applied_catalog_path = str(unres_catalog)

        lock_key = hashlib.sha256(os.path.normcase(str(resolved_catalog)).encode("utf-8")).hexdigest()[:12]
        lock_path = ddir / f".catalog-sync-{lock_key}.lock"
        with _storage.file_lock(lock_path):
            # Re-verify symlink / regular-file safety inside the lock.
            raw_bytes = _storage.read_regular_file_bytes(unres_catalog)
            try:
                doc = json.loads(raw_bytes.decode("utf-8-sig"), parse_constant=_storage._reject_json_constant)
            except (UnicodeDecodeError, ValueError, RecursionError) as exc:
                raise ValueError(f"解析目标 model_catalog_json 失败：{exc}") from exc
            if not isinstance(doc, dict) or not isinstance(doc.get("models"), list):
                raise ValueError("目标 model_catalog_json 顶层缺少 models 数组。")

            models_list: list[Any] = doc["models"]
            existing_by_slug: dict[str, dict[str, Any]] = {}
            for entry in models_list:
                if isinstance(entry, dict) and (slug := _clean_slug(entry.get("slug") or entry.get("id"))):
                    existing_by_slug.setdefault(slug, entry)

            for slug in unhide_slugs:
                entry = existing_by_slug.get(slug)
                if entry is not None and entry.get("visibility") != "list":
                    entry["visibility"] = "list"
                    unhidden_count += 1
            for slug in hide_slugs:
                entry = existing_by_slug.get(slug)
                if entry is not None and entry.get("visibility") != "hide":
                    entry["visibility"] = "hide"
                    hidden.add(slug)

            if add_items:
                base_instructions, truncation_policy, next_priority = _extract_catalog_template_defaults(models_list)
                for item in add_items:
                    slug = item["slug"]
                    existing = existing_by_slug.get(slug)
                    if existing is not None:
                        if existing.get("visibility") != "list":
                            existing["visibility"] = "list"
                            unhidden_count += 1
                        continue
                    new_entry = _build_codex_catalog_entry(
                        item, provider=resolved_provider, base_instructions=base_instructions,
                        truncation_policy=truncation_policy, priority=next_priority,
                    )
                    next_priority += 1
                    models_list.append(new_entry)
                    existing_by_slug[slug] = new_entry
                    added_count += 1

            if update_items:
                missing_update_slugs = [item["slug"] for item in update_items if item["slug"] not in existing_by_slug]
                wb_custom_slugs = {m["slug"] for m in (wb_cfg.get("custom_models") or []) if isinstance(m, Mapping) and m.get("slug")}
                promote_candidates = [slug for slug in missing_update_slugs if slug not in wb_custom_slugs]
                backed_for_promote: dict[str, dict[str, Any]] = {}
                if promote_candidates:
                    models_all, _ = codex_catalog._collect_all_models(chome, base_cfg, worker_cfg, {
                        **wb_cfg, "custom_models": [],
                        "mapping": {**(wb_cfg.get("mapping") or {}), "include_models_cache": True},
                    })
                    backed_for_promote = {m["slug"]: m for m in models_all}
                    base_instructions, truncation_policy, next_priority = _extract_catalog_template_defaults(models_list)
                for item in update_items:
                    slug = item["slug"]
                    entry = existing_by_slug.get(slug)
                    if entry is not None:
                        updated_count += _patch_model_parameters(entry, item, catalog=True)
                    elif slug in backed_for_promote:
                        base_item = backed_for_promote[slug]
                        merged_spec = _normalize_add_items([{
                            "slug": slug,
                            "display_name": item.get("display_name") or base_item.get("display_name") or slug,
                            "context_window": item.get("context_window") or base_item.get("context_window") or DEFAULT_CONTEXT_WINDOW,
                            "default_reasoning_level": item.get("default_reasoning_level") or base_item.get("default_reasoning_level") or DEFAULT_REASONING_LEVEL,
                            "supported_reasoning_levels": item.get("supported_reasoning_levels") or base_item.get("supported_reasoning_levels") or list(DEFAULT_REASONING_LEVELS),
                        }])[0]
                        new_entry = _build_codex_catalog_entry(
                            merged_spec, provider=resolved_provider, base_instructions=base_instructions,
                            truncation_policy=truncation_policy, priority=next_priority,
                        )
                        next_priority += 1
                        models_list.append(new_entry)
                        existing_by_slug[slug] = new_entry
                        updated_count += 1

            if added_count or unhidden_count or hidden or updated_count:
                bak = _storage.create_rolling_backup(unres_catalog, suffix=".agy-sync.bak", max_backups=3)
                backup_path = str(bak)
                serialized = json.dumps(doc, ensure_ascii=False, indent=2) + "\n"
                _storage.atomic_write_text(unres_catalog, serialized)

            removed_custom_count = apply_workbench(set(existing_by_slug))

    refreshed = codex_catalog.discover_models_and_config(
        chome, ddir, include_hidden=False, include_excluded=True,
    )
    return {
        "ok": True,
        "target": target,
        "provider": resolved_provider,
        "catalog_path": applied_catalog_path or refreshed.get("catalog_path"),
        "backup_path": backup_path,
        "added_count": added_count,
        "unhidden_count": unhidden_count,
        "hidden_count": len(hidden),
        "updated_count": updated_count,
        "removed_custom_count": removed_custom_count,
        "discover": refreshed,
        "error": None,
    }
