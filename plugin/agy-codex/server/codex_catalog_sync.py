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
from urllib.parse import urlsplit, urlunsplit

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
    cleaned = str(text or "")
    for secret in secrets:
        if isinstance(secret, str) and len(secret) >= 4:
            cleaned = cleaned.replace(secret, "<redacted>")
    cleaned = re.sub(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{6,}", r"\1 <redacted>", cleaned)
    cleaned = re.sub(r"\bsk-[A-Za-z0-9_-]{8,}\b", "<redacted>", cleaned)
    return cleaned.replace("\u00b7", " ").strip()


def _build_models_endpoint(raw_base_url: Any) -> tuple[str, str]:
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
    endpoint = urlunsplit((scheme, parsed.netloc, models_path, parsed.query, ""))
    return endpoint, hostname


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
        if not token and (provider_cfg.get("requires_openai_auth") is True or provider == "openai"):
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

    try:
        raw_bytes = _storage.read_regular_file_bytes(unres_path)
        doc = json.loads(raw_bytes.decode("utf-8-sig"), parse_constant=_storage._reject_json_constant)
    except (OSError, ValueError, UnicodeDecodeError, RecursionError):
        return unres_path, resolved_path, False, "目标 model_catalog_json 无法解析为合法 JSON，请检查文件格式或改用「仅同步到插件工作台」。"

    if not isinstance(doc, dict) or not isinstance(doc.get("models"), list):
        return unres_path, resolved_path, False, "目标 model_catalog_json 顶层缺少 models 数组，无法无损写回，请改用「仅同步到插件工作台」。"

    return unres_path, resolved_path, True, None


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

    unres_catalog, resolved_catalog, catalog_writable, catalog_writable_reason = _inspect_catalog_writability(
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
            "endpoint": _wb.redact_url(endpoint) if endpoint else None,
            "catalog_path": display_catalog_path,
            "catalog_filename": catalog_filename,
            "catalog_writable": catalog_writable,
            "catalog_writable_reason": catalog_writable_reason,
            "remote_count": 0,
            "unchanged_count": 0,
            "added": [],
            "unhidden": [],
            "missing_upstream": [],
            "warnings": warnings,
            "error": message,
        }

    try:
        endpoint, hostname = _build_models_endpoint(provider_cfg.get("base_url"))
    except ValueError as exc:
        return error_payload(str(exc))

    headers, secrets = _resolve_provider_headers(chome, target_provider, provider_cfg, environment)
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
                added.append(
                    {
                        "slug": slug,
                        "display_name": rm["display_name"],
                        "owned_by": rm["owned_by"],
                        "context_window": rm["context_window"] or DEFAULT_CONTEXT_WINDOW,
                        "default_reasoning_level": rm["default_reasoning_level"] or DEFAULT_REASONING_LEVEL,
                        "supported_reasoning_levels": rm["supported_reasoning_levels"] or list(DEFAULT_REASONING_LEVELS),
                    }
                )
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
                added.append(
                    {
                        "slug": slug,
                        "display_name": rm["display_name"],
                        "owned_by": rm["owned_by"],
                        "context_window": rm["context_window"] or DEFAULT_CONTEXT_WINDOW,
                        "default_reasoning_level": rm["default_reasoning_level"] or DEFAULT_REASONING_LEVEL,
                        "supported_reasoning_levels": rm["supported_reasoning_levels"] or list(DEFAULT_REASONING_LEVELS),
                    }
                )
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
        "endpoint": _wb.redact_url(endpoint),
        "catalog_path": display_catalog_path,
        "catalog_filename": catalog_filename,
        "catalog_writable": catalog_writable,
        "catalog_writable_reason": catalog_writable_reason,
        "remote_count": len(remote_models),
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


def apply_catalog_sync(
    codex_home: Path | str | None = None,
    data_dir: Path | str | None = None,
    *,
    target: str,
    provider: str | None = None,
    add: Sequence[Mapping[str, Any]] = (),
    unhide: Sequence[str] = (),
    hide: Sequence[str] = (),
) -> dict[str, Any]:
    """Apply user-confirmed model sync changes to either Codex's catalog JSON or workbench config."""
    import codex_catalog

    if target not in ("codex_catalog", "workbench_only"):
        raise ValueError("'target' must be 'codex_catalog' or 'workbench_only'.")

    add_items = _normalize_add_items(add)
    unhide_slugs = _normalize_slug_list(unhide, "unhide")
    hide_slugs = _normalize_slug_list(hide, "hide")

    add_set = {item["slug"] for item in add_items}
    unhide_set = set(unhide_slugs)
    hide_set = set(hide_slugs)

    if (add_set & hide_set) or (unhide_set & hide_set) or (add_set & unhide_set):
        raise ValueError("同步操作列表中存在冲突的重复模型（add / unhide / hide 不可重叠）。")

    chome = _storage.get_codex_home(codex_home)
    ddir = _storage.get_plugin_data_dir(data_dir)
    base_cfg, _ = _wb.load_toml_file(chome / "config.toml")
    worker_cfg, _ = _wb.load_toml_file(chome / "worker.config.toml")
    wb_cfg = codex_catalog.load_workbench_config(ddir)

    resolved_provider = _wb._clean_optional_str(provider) or codex_catalog.resolve_effective_provider(
        workbench_default_provider=(wb_cfg.get("defaults") or {}).get("provider"),
        worker_provider=worker_cfg.get("model_provider"),
        base_provider=base_cfg.get("model_provider"),
    )

    added_count = 0
    unhidden_count = 0
    hidden_count = 0
    backup_path: str | None = None
    applied_catalog_path: str | None = None

    if target == "codex_catalog":
        unres_catalog, resolved_catalog, writable, reason = _inspect_catalog_writability(
            chome, base_cfg, worker_cfg, wb_cfg,
        )
        if not writable or unres_catalog is None or resolved_catalog is None:
            raise ValueError(reason or "无法写入目标 model_catalog_json，请改用「仅同步到插件工作台」。")
        applied_catalog_path = str(unres_catalog)

        lock_key = hashlib.sha256(str(unres_catalog).encode("utf-8")).hexdigest()[:12]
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
                if not isinstance(entry, dict):
                    continue
                slug = _clean_slug(entry.get("slug") or entry.get("id"))
                if slug and slug not in existing_by_slug:
                    existing_by_slug[slug] = entry

            # 1) Lossless visibility toggles: mutate ONLY `visibility`.
            for slug in unhide_slugs:
                entry = existing_by_slug.get(slug)
                if entry is not None and entry.get("visibility") != "list":
                    entry["visibility"] = "list"
                    unhidden_count += 1

            for slug in hide_slugs:
                entry = existing_by_slug.get(slug)
                if entry is not None and entry.get("visibility") != "hide":
                    entry["visibility"] = "hide"
                    hidden_count += 1

            # 2) Append brand-new models conforming to Codex CLI catalog schema.
            base_instructions, truncation_policy, next_priority = _extract_catalog_template_defaults(models_list)
            for item in add_items:
                slug = item["slug"]
                existing = existing_by_slug.get(slug)
                if existing is not None:
                    if existing.get("visibility") == "hide":
                        existing["visibility"] = "list"
                        unhidden_count += 1
                    continue
                new_entry = _build_codex_catalog_entry(
                    item,
                    provider=resolved_provider,
                    base_instructions=base_instructions,
                    truncation_policy=truncation_policy,
                    priority=next_priority,
                )
                next_priority += 1
                models_list.append(new_entry)
                existing_by_slug[slug] = new_entry
                added_count += 1

            if added_count > 0 or unhidden_count > 0 or hidden_count > 0:
                bak = _storage.create_rolling_backup(unres_catalog, suffix=".agy-sync.bak", max_backups=3)
                backup_path = str(bak)
                serialized = json.dumps(doc, ensure_ascii=False, indent=2) + "\n"
                _storage.atomic_write_text(unres_catalog, serialized)
    else:
        # target == "workbench_only": never touch ~/.codex, update only workbench-config.json.
        custom_models = [
            dict(m) for m in (wb_cfg.get("custom_models") or []) if isinstance(m, dict) and m.get("slug")
        ]
        custom_by_slug = {str(m["slug"]): m for m in custom_models}
        excluded_list = [str(s) for s in (wb_cfg.get("excluded_models") or []) if isinstance(s, str) and s.strip()]
        excluded_set = set(excluded_list)

        for item in add_items:
            slug = item["slug"]
            if slug not in custom_by_slug:
                entry = {
                    "slug": slug,
                    "display_name": item["display_name"],
                    "provider": resolved_provider,
                    "default_reasoning_level": item["default_reasoning_level"],
                    "supported_reasoning_levels": list(item["supported_reasoning_levels"]),
                    "context_window": item["context_window"],
                }
                custom_models.append(entry)
                custom_by_slug[slug] = entry
                added_count += 1
            if slug in excluded_set:
                excluded_set.remove(slug)

        for slug in unhide_slugs:
            if slug in excluded_set:
                excluded_set.remove(slug)
                unhidden_count += 1

        for slug in hide_slugs:
            if slug not in excluded_set:
                excluded_set.add(slug)
                hidden_count += 1

        next_excluded = [s for s in excluded_list if s in excluded_set]
        for slug in hide_slugs:
            if slug in excluded_set and slug not in next_excluded:
                next_excluded.append(slug)

        if added_count > 0 or unhidden_count > 0 or hidden_count > 0:
            codex_catalog.save_workbench_config(
                {"custom_models": custom_models, "excluded_models": next_excluded},
                ddir,
            )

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
        "hidden_count": hidden_count,
        "discover": refreshed,
        "error": None,
    }
