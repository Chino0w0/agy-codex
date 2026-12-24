#!/usr/bin/env python3
"""Agy Codex model catalog, provider discovery, and isolated whitelist facade.

Storage and workbench policy implementations live in :mod:`codex_storage` and
:mod:`codex_workbench_config`; this module preserves the historical
``codex_catalog`` import surface, including underscore-prefixed symbols.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import re
import stat
import sys
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime, timezone
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

try:
    import tomllib  # Python 3.11+
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 fallback
    tomllib = None  # type: ignore[assignment]

_SERVER_DIR = str(Path(__file__).resolve().parent)
if _SERVER_DIR not in sys.path:
    sys.path.insert(0, _SERVER_DIR)

import codex_storage as _storage
import codex_workbench_config as _workbench_config

# Explicit imports (including private names) preserve the historical facade.
from codex_storage import (
    DATA_RECEIPT_FILENAME, PRIVATE_CODEX_HOME_DIRNAME, PRIVATE_CODEX_HOME_MARKER,
    PRIVATE_HOME_RECEIPT, _PRIVATE_HOME_ID_RE, _PRIVATE_HOME_CONTAINER, _WINDOWS_DEVICE_NAMES,
    SIDECAR_READY_FILENAME, _WORKBENCH_CONFIG_FILENAME, _WORKBENCH_LOCK_FILENAME, _LEGACY_DATA_ENTRIES,
    get_codex_home, get_plugin_data_dir, get_private_codex_home, get_private_codex_home_by_id,
    data_dir_fingerprint, atomic_write_bytes, atomic_write_text, verify_non_link_regular_file,
    read_regular_file_bytes, file_lock, create_rolling_backup, _workbench_config_lock, _reject_json_constant,
    _is_link_or_reparse_point, _read_json_object, _private_home_overlaps,
    is_managed_private_codex_home, _check_private_local_path, _check_private_directory_chain,
    _read_private_receipt_json, _private_home_is_protected, _read_private_home_receipt,
    ensure_private_codex_home_with_receipt, list_private_home_receipts, ensure_private_codex_home,
    check_sidecar_ready, _valid_data_receipt, is_valid_data_receipt, _is_legacy_minimal_data_receipt,
    _assert_claimable_data_dir, ensure_data_receipt,
)
from codex_workbench_config import (
    EFFORT_RANK, EFFORT_RE, EXTRA_KEY_RE, VALID_UI_LAYOUTS, _WORKBENCH_ENUMS,
    _TIMEOUT_FIELDS, _WORKBENCH_TOGGLES, _MAPPING_TOGGLES, _MAPPING_LISTS,
    _RESERVED_EXTRA_KEYS, _valid_extra_key, _SINGLE_PASS_PRECHECK, SUBAGENT_ROLE_PREFIX,
    NESTED_SUBAGENT_PREFIX, _JSON_HANDOFF_REMINDER, DEFAULT_DEVELOPER_INSTRUCTIONS,
    NESTED_SUBAGENT_INSTRUCTIONS, _LEGACY_HANDOFF_END, _SENSITIVE_MAP_KEYS, _PROXY_ENV_KEYS,
    _KEY_PATH_RE, _URL_RE, _SENSITIVE_QUERY_KEY_RE, NON_SECRET_KEYS, SENSITIVE_KEY_PATTERN,
    ADVERSARIAL_REVIEW_INSTRUCTIONS,
    DEFAULT_PRESETS, DEFAULT_WORKBENCH_CONFIG, build_worker_developer_instructions, raw_output_instructions, load_toml_file,
    to_toml_key, to_toml_literal, _key_path_parts, _is_sensitive_path, is_sensitive_key,
    _is_sensitive_query_key, validate_secret_free_url, redact_url, _fingerprint_base_url,
    _probe_base_url_digest, _redact_config_value, redact_value_for_key, _clean_optional_str,
    _ENV_NAME, _STATIC_CREDENTIAL_FIELDS, _provider_credential,
    _normalize_efforts_list, _parse_strict_bool, _normalize_workbench_config, active_presets,
    _validate_workbench_types, _validate_workbench_enums, load_workbench_config,
    save_workbench_config, _save_workbench_config,
)

# Keep monkey-patching the historical facade effective for callers that patch
# catalog.load_workbench_config before invoking catalog.save_workbench_config.
load_workbench_config = _workbench_config.load_workbench_config

def save_workbench_config(payload: dict[str, Any], data_dir: Path | str | None = None) -> dict[str, Any]:
    previous_loader = _workbench_config.load_workbench_config
    _workbench_config.load_workbench_config = load_workbench_config
    try:
        return _workbench_config.save_workbench_config(payload, data_dir)
    finally:
        _workbench_config.load_workbench_config = previous_loader



def is_orchestrator_model(slug: str | None, display_name: str | None = "") -> bool:
    """Return True if 'orchestrator' appears case-insensitively in slug or display_name."""
    return (
        "orchestrator" in (slug or "").lower()
        or "orchestrator" in (display_name or "").lower()
    )

_MAX_CATALOG_BYTES = 16 * 1024 * 1024


def parse_catalog_file(path: Path, source_label: str) -> tuple[list[dict[str, Any]], str | None]:
    """Parse a Codex model catalog or `models_cache.json` file."""
    try:
        if not path.is_file():
            return [], None
        with path.open("rb") as stream:
            payload = stream.read(_MAX_CATALOG_BYTES + 1)
        if len(payload) > _MAX_CATALOG_BYTES:
            raise ValueError("catalog exceeds the 16 MiB size limit")
        raw = json.loads(payload.decode("utf-8-sig"), parse_constant=_reject_json_constant)
    except (OSError, ValueError, RecursionError) as exc:
        return [], f"Failed to parse {path}: {exc}"

    raw_models: Any
    if isinstance(raw, dict):
        raw_models = raw.get("models")
        if raw_models is None and isinstance(raw.get("data"), list):
            raw_models = raw.get("data")
    elif isinstance(raw, list):
        raw_models = raw
    else:
        return [], f"Unexpected catalog structure in {path}"

    if not isinstance(raw_models, list):
        return [], f"Missing 'models' list in {path}"

    models: list[dict[str, Any]] = []
    for item in raw_models:
        if not isinstance(item, dict):
            continue
        slug = _clean_optional_str(item.get("slug") or item.get("id"))
        if not slug:
            continue
        vis = _clean_optional_str(item.get("visibility")) or "list"
        cw = item.get("context_window")
        cw_int = int(cw) if isinstance(cw, (int, float)) and not isinstance(cw, bool) and math.isfinite(cw) and int(cw) > 0 else None
        def_eff = _clean_optional_str(item.get("default_reasoning_level"))
        if def_eff and not EFFORT_RE.match(def_eff):
            def_eff = None
        models.append(
            {
                "slug": slug,
                "display_name": _clean_optional_str(item.get("display_name")) or slug,
                "visibility": vis,
                "provider": _clean_optional_str(item.get("provider")),
                "default_reasoning_level": def_eff,
                "supported_reasoning_levels": _normalize_efforts_list(
                    item.get("supported_reasoning_levels")
                ),
                "context_window": cw_int,
                "tool_mode": _clean_optional_str(item.get("tool_mode")),
                "supports_search_tool": item.get("supports_search_tool")
                if isinstance(item.get("supports_search_tool"), bool)
                else None,
                "source": source_label,
            }
        )
    return models, None

def resolve_catalog_path(
    codex_home: Path,
    base_cfg: dict[str, Any],
    worker_cfg: dict[str, Any],
    wb_cfg: dict[str, Any],
) -> tuple[Path | None, str | None, list[str]]:
    """Resolve active `model_catalog_json` path per `mapping.catalog_mode`."""
    warnings: list[str] = []
    mapping = wb_cfg.get("mapping") or {}
    cat_mode = mapping.get("catalog_mode") or "auto"

    if cat_mode == "off":
        return None, None, warnings

    raw_path: str | None = None
    if cat_mode == "custom":
        raw_path = _clean_optional_str(mapping.get("catalog_path_override"))
        if not raw_path:
            warnings.append("catalog_mode is 'custom' but catalog_path_override is empty.")
            return None, None, warnings
    else:
        raw_path = _clean_optional_str(worker_cfg.get("model_catalog_json")) or _clean_optional_str(
            base_cfg.get("model_catalog_json")
        )
        if not raw_path:
            return None, None, warnings

    p = Path(raw_path).expanduser()
    if not p.is_absolute():
        p = (codex_home / p).resolve()
    else:
        p = p.resolve()

    if not p.is_file():
        warnings.append(f"Configured model_catalog_json does not exist: {p}")
        return None, raw_path, warnings

    return p, raw_path, warnings

def _collect_providers(
    base_cfg: dict[str, Any],
    worker_cfg: dict[str, Any],
    active_provider: str | None,
) -> list[dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {}
    for cfg in (base_cfg, worker_cfg):
        provs = cfg.get("model_providers")
        if not isinstance(provs, dict):
            continue
        for pid, pdata in provs.items():
            if not isinstance(pid, str) or not isinstance(pdata, dict):
                continue
            entry = merged.setdefault(pid, {})
            entry.update(pdata)

    out: list[dict[str, Any]] = []
    for pid, pdata in merged.items():
        has_token = bool(
            _clean_optional_str(pdata.get("experimental_bearer_token"))
            or _clean_optional_str(pdata.get("env_key"))
            or _clean_optional_str(pdata.get("api_key"))
        )
        out.append(
            {
                "id": pid,
                "name": _clean_optional_str(pdata.get("name")) or pid,
                "base_url": redact_url(_clean_optional_str(pdata.get("base_url"))),
                # Public URLs may lose their entire query during redaction. Pass only a route digest for probes.
                "probe_base_url_digest": _probe_base_url_digest(
                    pdata.get("base_url"),
                    pdata.get("query_params") if isinstance(pdata.get("query_params"), Mapping) else None,
                ),
                "wire_api": _clean_optional_str(pdata.get("wire_api")),
                "requires_openai_auth": bool(pdata.get("requires_openai_auth", False)),
                "env_key": _clean_optional_str(pdata.get("env_key")),
                "has_auth_token": has_token,
                "is_builtin": False,
            }
        )

    if not out or (active_provider == "openai" and "openai" not in merged):
        out.append(
            {
                "id": "openai",
                "name": "OpenAI (Built-in)",
                "base_url": None,
                "wire_api": "responses",
                "requires_openai_auth": True,
                "env_key": None,
                "has_auth_token": False,
                "is_builtin": True,
            }
        )
    return out

def _collect_mcp_servers(
    base_cfg: dict[str, Any],
    worker_cfg: dict[str, Any],
    forwarded_ids: list[str],
) -> list[dict[str, Any]]:
    """Collect configured `[mcp_servers.*]` entries without exposing env/headers secrets."""
    merged: dict[str, dict[str, Any]] = {}
    for cfg in (base_cfg, worker_cfg):
        mcps = cfg.get("mcp_servers")
        if not isinstance(mcps, dict):
            continue
        for mid, mdata in mcps.items():
            if not isinstance(mid, str) or not isinstance(mdata, dict):
                continue
            entry = merged.setdefault(mid, {})
            entry.update(mdata)

    forwarded_set = set(forwarded_ids or [])
    out: list[dict[str, Any]] = []
    for mid, mdata in merged.items():
        url = _clean_optional_str(mdata.get("url"))
        out.append(
            {
                "id": mid,
                "type": _clean_optional_str(mdata.get("type")) or ("http" if url else "stdio"),
                "command": _clean_optional_str(mdata.get("command")),
                "url": redact_url(url),
                "enabled": bool(mdata.get("enabled", True)),
                "forwarded": mid in forwarded_set,
            }
        )
    return out

def _collect_all_models(
    codex_home: Path,
    base_cfg: dict[str, Any],
    worker_cfg: dict[str, Any],
    wb_cfg: dict[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    warnings: list[str] = []
    catalog_path, _, cat_warnings = resolve_catalog_path(codex_home, base_cfg, worker_cfg, wb_cfg)
    warnings.extend(cat_warnings)

    catalog_models: list[dict[str, Any]] = []
    catalog_loaded = False
    if catalog_path is not None:
        catalog_models, cat_err = parse_catalog_file(catalog_path, "catalog")
        if cat_err:
            warnings.append(cat_err)
        else:
            catalog_loaded = True

    include_cache = not catalog_loaded or wb_cfg["mapping"].get("include_models_cache", False)
    cache_path = codex_home / "models_cache.json"
    cache_models: list[dict[str, Any]] = []
    models_cache_loaded = False
    if include_cache and cache_path.is_file():
        cache_models, cache_err = parse_catalog_file(cache_path, "models_cache")
        if cache_err:
            warnings.append(cache_err)
        else:
            models_cache_loaded = True

    custom_models = [
        {**m, "source": "custom"} for m in (wb_cfg.get("custom_models") or []) if isinstance(m, dict)
    ]

    by_slug: dict[str, dict[str, Any]] = {}
    for entries in (custom_models, catalog_models):
        for m in entries:
            by_slug.setdefault(m["slug"], m)
    # Keep cache metadata for configured models when it is the only catalog.
    available_cache = {m["slug"]: m for m in cache_models} if include_cache else {}

    for cfg_src in (base_cfg, worker_cfg):
        cfg_model = _clean_optional_str(cfg_src.get("model"))
        if cfg_model and cfg_model not in by_slug:
            by_slug[cfg_model] = {
                "slug": cfg_model,
                "display_name": cfg_model,
                "visibility": "list",
                "provider": _clean_optional_str(cfg_src.get("model_provider")),
                "default_reasoning_level": _clean_optional_str(cfg_src.get("model_reasoning_effort")),
                "supported_reasoning_levels": [],
                "context_window": (
                    int(cfg_src["model_context_window"])
                    if isinstance(cfg_src.get("model_context_window"), (int, float))
                    else None
                ),
                **available_cache.pop(cfg_model, {}),
                "source": "config",
            }
    for m in available_cache.values():
        by_slug.setdefault(m["slug"], m)

    excluded_set = set(wb_cfg.get("excluded_models") or [])
    excl_orch = bool(wb_cfg.get("exclude_orchestrator_models", True))
    all_models: list[dict[str, Any]] = []
    for entry in by_slug.values():
        enriched = dict(entry)
        if "tool_mode" in entry:
            enriched["tool_mode"] = _clean_optional_str(entry.get("tool_mode"))
        if "supports_search_tool" in entry:
            ss = entry.get("supports_search_tool")
            enriched["supports_search_tool"] = ss if isinstance(ss, bool) else None
        orch_blocked = excl_orch and is_orchestrator_model(
            entry.get("slug"), entry.get("display_name")
        )
        enriched["orchestrator_excluded"] = orch_blocked
        enriched["excluded"] = (entry["slug"] in excluded_set) or orch_blocked
        all_models.append(enriched)

    # Match the default resolver's order and exclusions (there is no request/preset here).
    enriched_by_slug = {model["slug"]: model for model in all_models}
    for cfg in (wb_cfg.get("defaults") or {}, worker_cfg, base_cfg):
        slug = _clean_optional_str(cfg.get("model"))
        if not slug or slug in excluded_set or (excl_orch and is_orchestrator_model(
            slug, enriched_by_slug.get(slug, {}).get("display_name", ""),
        )):
            continue
        all_models.sort(key=lambda model: model["slug"] != slug)
        break

    meta = {
        "catalog_path": str(catalog_path) if catalog_path else None,
        "catalog_loaded": catalog_loaded,
        "models_cache_loaded": models_cache_loaded,
        "warnings": warnings,
    }
    return all_models, meta

def discover_models_and_config(
    codex_home: Path | str | None = None,
    data_dir: Path | str | None = None,
    *,
    query: str = "",
    provider: str = "",
    include_hidden: bool = False,
    include_excluded: bool = True,
) -> dict[str, Any]:
    """Discover models, providers, effective defaults, and workbench presets cleanly."""
    from codex_catalog_sync import inspect_catalog_writability

    chome = get_codex_home(codex_home)
    ddir = get_plugin_data_dir(data_dir)

    base_cfg, base_err = load_toml_file(chome / "config.toml")
    worker_cfg, worker_err = load_toml_file(chome / "worker.config.toml")
    wb_cfg = load_workbench_config(ddir)

    warnings: list[str] = []
    if base_err:
        warnings.append(base_err)
    if worker_err:
        warnings.append(worker_err)

    all_models, src_meta = _collect_all_models(chome, base_cfg, worker_cfg, wb_cfg)
    warnings.extend(src_meta["warnings"])
    unres_cat, res_cat, catalog_writable, catalog_writable_reason = inspect_catalog_writability(
        chome, base_cfg, worker_cfg, wb_cfg,
    )
    catalog_file = unres_cat or res_cat

    resolved = resolve_effective_run_config(
        chome, ddir, enforce_orchestrator_guard=False
    )
    warnings.extend(
        w for w in resolved.get("warnings") or [] if w not in warnings
    )
    effective_defaults = {
        **resolved["effective"],
        "fallback_provider": resolve_effective_provider(
            worker_provider=resolved["worker_cfg"].get("model_provider"),
            base_provider=resolved["base_cfg"].get("model_provider"),
        ),
    }
    providers = _collect_providers(base_cfg, worker_cfg, effective_defaults.get("provider"))
    mcp_servers = _collect_mcp_servers(
        base_cfg, worker_cfg, (wb_cfg.get("mapping") or {}).get("forwarded_mcp_servers") or []
    )

    visible_count = sum(1 for m in all_models if m.get("visibility") != "hide")
    hidden_count = len(all_models) - visible_count

    q = query.strip().lower()
    prov_filter = provider.strip()

    filtered: list[dict[str, Any]] = []
    for m in all_models:
        if not include_hidden and m.get("visibility") == "hide":
            continue
        if not include_excluded and m.get("excluded"):
            continue
        if prov_filter and m.get("provider") not in (None, prov_filter):
            continue
        if q and q not in m["slug"].lower() and q not in m["display_name"].lower():
            continue
        filtered.append(m)

    return {
        "enabled": bool(wb_cfg.get("enabled", True)),
        "intercept_native_subagents": bool(wb_cfg.get("intercept_native_subagents", True)),
        "exclude_orchestrator_models": bool(wb_cfg.get("exclude_orchestrator_models", True)),
        "native_passthrough_subagents": list(
            (wb_cfg.get("mapping") or {}).get("native_passthrough_subagents") or []
        ),
        "retention_hours": int((wb_cfg.get("mapping") or {}).get("retention_hours", 24)),
        "models": filtered,
        "hidden_models": [
            m for m in all_models if m.get("visibility") == "hide"
            and (not prov_filter or m.get("provider") in (None, prov_filter))
        ],
        "all_models_count": len(all_models),
        "catalog_empty": len(all_models) == 0,
        "default_model_blocked": bool(resolved.get("default_model_blocked", False)),
        "visible_models_count": visible_count,
        "hidden_models_count": hidden_count,
        "excluded_models": wb_cfg.get("excluded_models", []),
        "providers": providers,
        "mcp_servers": mcp_servers,
        "presets": active_presets(wb_cfg),
        "max_concurrent_runs": (wb_cfg.get("mapping") or {}).get("max_concurrent_runs", 5),
        "catalog_mode": (wb_cfg.get("mapping") or {}).get("catalog_mode", "auto"),
        "catalog_path": src_meta["catalog_path"],
        "catalog_filename": catalog_file.name if catalog_file is not None else None,
        "catalog_writable": catalog_writable,
        "catalog_writable_reason": catalog_writable_reason,
        "catalog_loaded": src_meta["catalog_loaded"],
        "models_cache_loaded": src_meta["models_cache_loaded"],
        "effective_defaults": effective_defaults,
        "workbench_config": wb_cfg,
        "standard_efforts": list(EFFORT_RANK),
        "warnings": warnings,
    }

def _clamp_effort(
    effort: str,
    supported: list[str],
    default_level: str | None,
) -> tuple[str, str | None]:
    """Clamp effort to nearest supported level when declared."""
    if not supported or effort in supported:
        return effort, None

    if effort not in EFFORT_RANK:
        fallback = default_level if (default_level and default_level in supported) else supported[0]
        return fallback, f"effort clamped: {effort} -> {fallback} (unsupported custom effort)"

    req_idx = EFFORT_RANK.index(effort)
    ranked_supported = [(EFFORT_RANK.index(lv), lv) for lv in supported if lv in EFFORT_RANK]
    if not ranked_supported:
        fallback = default_level if (default_level and default_level in supported) else supported[0]
        return fallback, f"effort clamped: {effort} -> {fallback}"

    ranked_supported.sort(key=lambda pair: pair[0])
    lower_or_eq = [lv for idx, lv in ranked_supported if idx <= req_idx]
    if lower_or_eq:
        chosen = lower_or_eq[-1]
    else:
        chosen = ranked_supported[0][1]
    return chosen, f"effort clamped: {effort} -> {chosen} (model supports {', '.join(supported)})"

def resolve_effective_provider(
    explicit_provider: Any = None,
    *,
    preset_provider: Any = None,
    workbench_default_provider: Any = None,
    model_row_provider: Any = None,
    worker_provider: Any = None,
    base_provider: Any = None,
) -> str:
    """Resolve the provider for a dispatch, connectivity probe, or model badge."""
    for value in (explicit_provider, preset_provider, workbench_default_provider,
                  model_row_provider, worker_provider, base_provider):
        if provider := _clean_optional_str(value):
            return provider
    return "openai"

def resolve_effective_run_config(
    codex_home: Path | str | None = None,
    data_dir: Path | str | None = None,
    *,
    cli_model: str | None = None,
    cli_provider: str | None = None,
    cli_effort: str | None = None,
    preset: str | None = None,
    cli_mode: str | None = None,
    cli_config_mode: str | None = None,
    enforce_orchestrator_guard: bool = True,
    enforce_excluded_guard: bool = True,
    workbench_config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Resolve effective `(model, provider, effort, mode, config_mode)` across 5 precedence layers."""
    chome = get_codex_home(codex_home)
    ddir = get_plugin_data_dir(data_dir)
    base_cfg, base_err = load_toml_file(chome / "config.toml")
    worker_cfg, worker_err = load_toml_file(chome / "worker.config.toml")
    wb_cfg = workbench_config if workbench_config is not None else load_workbench_config(ddir)

    warnings: list[str] = []
    if base_err:
        raise RuntimeError(base_err)
    if worker_err:
        raise RuntimeError(worker_err)

    all_models, src_meta = _collect_all_models(chome, base_cfg, worker_cfg, wb_cfg)
    warnings.extend(src_meta["warnings"])
    models_by_slug = {m["slug"]: m for m in all_models}

    presets = active_presets(wb_cfg)
    preset_name = _clean_optional_str(preset)
    preset_obj: dict[str, Any] = {}
    if preset_name:
        if preset_name not in presets:
            raise ValueError(f"Unknown preset: {preset_name!r}")
        preset_obj = presets[preset_name]
    adversarial_review = preset_name == "adversarial-review"
    if adversarial_review and _clean_optional_str(cli_mode) == "write":
        raise ValueError("Preset 'adversarial-review' is strictly read-only and cannot be combined with mode='write'.")

    wb_defaults = wb_cfg.get("defaults") or {}

    def pick(*candidates: Any) -> str | None:
        for cand in candidates:
            s = _clean_optional_str(cand)
            if s is not None:
                return s
        return None

    req_model = _clean_optional_str(cli_model)
    req_provider = _clean_optional_str(cli_provider)
    req_effort = _clean_optional_str(cli_effort)

    if req_effort and not EFFORT_RE.match(req_effort):
        raise ValueError(f"Invalid reasoning effort: {req_effort!r}")

    excluded = set(wb_cfg.get("excluded_models") or [])
    exclude_orch = bool(wb_cfg.get("exclude_orchestrator_models", True))
    skipped_default = False
    eff_model = req_model
    if eff_model is None:
        for value in (preset_obj.get("model"), wb_defaults.get("model"),
                      worker_cfg.get("model"), base_cfg.get("model")):
            candidate = _clean_optional_str(value)
            if not candidate:
                continue
            if candidate in excluded or (exclude_orch and is_orchestrator_model(
                candidate, models_by_slug.get(candidate, {}).get("display_name", "")
            )):
                skipped_default = True
                continue
            eff_model = candidate
            break

    matched_model = models_by_slug.get(eff_model) if eff_model else None
    eff_provider = resolve_effective_provider(
        req_provider,
        preset_provider=preset_obj.get("provider"),
        workbench_default_provider=wb_defaults.get("provider"),
        model_row_provider=(matched_model or {}).get("provider"),
        worker_provider=worker_cfg.get("model_provider"),
        base_provider=base_cfg.get("model_provider"),
    )
    eff_effort = pick(
        req_effort,
        preset_obj.get("effort"),
        wb_defaults.get("effort"),
        worker_cfg.get("model_reasoning_effort"),
        base_cfg.get("model_reasoning_effort"),
    )
    if eff_effort and not EFFORT_RE.match(eff_effort):
        raise ValueError(f"Invalid reasoning effort: {eff_effort!r}")

    eff_mode = "read-only" if adversarial_review else (
        pick(cli_mode, preset_obj.get("mode"), wb_defaults.get("mode"), "write") or "write"
    )
    eff_config_mode = (
        pick(cli_config_mode, wb_defaults.get("config_mode"), "isolated") or "isolated"
    )

    if exclude_orch and eff_model and is_orchestrator_model(
        eff_model, (matched_model or {}).get("display_name", "")
    ):
        if enforce_orchestrator_guard:
            raise ValueError(
                f"Model {eff_model!r} is excluded by exclude_orchestrator_models guard. "
                "Choose a non-orchestrator Codex model or disable exclude_orchestrator_models."
            )
        warnings.append(
            f"Model {eff_model!r} is excluded by exclude_orchestrator_models guard."
        )
    if req_model in excluded:
        message = f"Model {req_model!r} is in excluded_models list."
        if enforce_excluded_guard:
            raise ValueError(message)
        warnings.append(f"{message} Running only because the exclusion guard was explicitly disabled.")

    original_effort = eff_effort
    mapping = wb_cfg.get("mapping") or {}
    effort_policy = mapping.get("effort_policy") or "clamp_with_warning"
    if eff_effort and matched_model and effort_policy == "clamp_with_warning":
        supported = matched_model.get("supported_reasoning_levels") or []
        if supported:
            clamped, clamp_warn = _clamp_effort(
                eff_effort, supported, matched_model.get("default_reasoning_level")
            )
            eff_effort = clamped
            if clamp_warn:
                warnings.append(clamp_warn)

    return {
        "requested": {
            "model": req_model,
            "provider": req_provider,
            "effort": req_effort,
            "preset": preset_name,
        },
        "effective": {
            "model": eff_model,
            "provider": eff_provider,
            "effort": eff_effort,
            "original_effort": original_effort,
            "mode": eff_mode,
            "config_mode": eff_config_mode,
            "preset": preset_name,
        },
        "mode": eff_mode,
        "config_mode": eff_config_mode,
        "preset": preset_name,
        "preset_instructions": ADVERSARIAL_REVIEW_INSTRUCTIONS if adversarial_review else None,
        "catalog_path": src_meta["catalog_path"],
        "matched_model": matched_model,
        "models": all_models,
        "default_model_blocked": skipped_default and eff_model is None,
        "base_cfg": base_cfg,
        "worker_cfg": worker_cfg,
        "wb_cfg": wb_cfg,
        "warnings": warnings,
    }

def _merged_provider_config(
    base_cfg: dict[str, Any], worker_cfg: dict[str, Any], provider: str
) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for cfg in (base_cfg, worker_cfg):
        providers = cfg.get("model_providers")
        if isinstance(providers, dict) and isinstance(providers.get(provider), dict):
            merged.update(providers[provider])
    return merged

def check_active_provider_auth(
    codex_home: Path,
    data_dir: Path,
    *,
    cfg: dict[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Check only the effective provider; cfg can be a workbench or already-resolved config."""
    if cfg is not None and all(key in cfg for key in ("effective", "base_cfg", "worker_cfg", "wb_cfg")):
        resolved = cfg
    else:
        try:
            resolved = resolve_effective_run_config(codex_home, data_dir, workbench_config=cfg)
        except (OSError, RuntimeError, ValueError):
            return {"status": "unknown", "ok": False, "provider": "", "source": "config",
                    "detail": "Could not resolve the active provider."}

    base_cfg, worker_cfg = resolved["base_cfg"], resolved["worker_cfg"]
    provider = resolved["effective"]["provider"]
    provider_cfg = _merged_provider_config(base_cfg, worker_cfg, provider)
    environment = os.environ if env is None else env

    def result(status: str, source: str, detail: str) -> dict[str, Any]:
        return {"status": status, "ok": status == "ready", "provider": provider, "source": source, "detail": detail}

    if resolved["wb_cfg"].get("_config_error"):
        return result("unknown", "config", "Workbench configuration is damaged or unreadable.")
    env_key = _clean_optional_str(provider_cfg.get("env_key"))
    if env_key and _clean_optional_str(environment.get(env_key)):
        return result("ready", "provider_env_key", "The active provider's environment credential is set.")
    for key in ("experimental_bearer_token", "api_key"):
        if _clean_optional_str(provider_cfg.get(key)):
            return result("ready", key, "The active provider has a configured credential.")
    if provider != "openai":
        if "env_key" in provider_cfg:
            return result("unconfigured", f"missing_env:{env_key or 'env_key'}",
                          "The active provider's environment credential is not set.")
        requires_openai_auth = provider_cfg.get("requires_openai_auth")
        if requires_openai_auth is False and _clean_optional_str(provider_cfg.get("base_url")):
            return result("ready", "anonymous_endpoint", "The active endpoint explicitly allows anonymous access.")
        if requires_openai_auth is not True:
            return result("unconfigured", "none", "No credential was detected for the active provider.")
    for key in ("CODEX_API_KEY", "OPENAI_API_KEY"):
        if _clean_optional_str(environment.get(key)):
            return result("ready", key, "A Codex environment credential is set.")

    auth = _read_json_object(codex_home / "auth.json")
    tokens = auth.get("tokens")
    if (any(_clean_optional_str(auth.get(key)) for key in ("OPENAI_API_KEY", "api_key", "token"))
            or any(_clean_optional_str(entry.get(key))
                   for entry in (auth, tokens) if isinstance(entry, dict)
                   for key in ("access_token", "refresh_token", "id_token"))):
        return result("ready", "auth.json", "Codex has a stored login credential.")
    credential_store = (_clean_optional_str(worker_cfg.get("cli_auth_credentials_store"))
                        or _clean_optional_str(base_cfg.get("cli_auth_credentials_store")))
    if credential_store == "keyring":
        return result("unknown", "keyring", "Keyring credentials cannot be verified locally.")
    return result("unconfigured", "none", "No credential was detected for the active provider.")

def can_use_private_codex_home(
    source_codex_home: Path,
    data_dir: Path,
    *,
    cfg: dict[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
    home_id: str = "default",
) -> tuple[bool, str]:
    """Check private persistence eligibility without copying or linking personal auth.json."""
    if _private_home_overlaps(get_private_codex_home_by_id(data_dir, home_id), source_codex_home):
        return False, "Private CODEX_HOME overlaps personal CODEX_HOME."
    auth = check_active_provider_auth(source_codex_home, data_dir, cfg=cfg, env=env)
    source = auth["source"]
    if source == "auth.json":
        reason = "当前活动 provider 仅依赖个人 CODEX_HOME/auth.json，不会复制或链接个人凭据到私有目录。"
    elif auth["status"] == "keyring" or source == "keyring":
        reason = "无法确认当前活动 provider 的 keyring 凭据可用于私有 CODEX_HOME。"
    elif auth["ok"] and source in {
        "provider_env_key", "CODEX_API_KEY", "OPENAI_API_KEY", "env:CODEX_API_KEY", "env:OPENAI_API_KEY",
        "experimental_bearer_token", "api_key", "anonymous_endpoint",
    }:
        return True, f"private_isolated:{source}"
    else:
        reason = "当前活动 provider 没有已确认且独立于个人 CODEX_HOME 的凭据。"
    return False, reason + "自动持久化将退回临时模式，也可在设置中显式切换 shared 模式。"

def collect_isolated_overrides(
    codex_home: Path | str | None = None,
    data_dir: Path | str | None = None,
    *,
    cli_model: str | None = None,
    cli_provider: str | None = None,
    cli_effort: str | None = None,
    preset: str | None = None,
    cli_mode: str | None = None,
    cli_config_mode: str | None = None,
    extra_instructions: str | None = None,
    probe_minimal: bool = False,
    resolved_config: dict[str, Any] | None = None,
    out_secret_env: dict[str, str] | None = None,
) -> tuple[list[tuple[str, Any]], dict[str, Any]]:
    """Build whitelisted `(dotted_key, scalar_value)` overrides for `--ignore-user-config`."""
    resolved = resolved_config if resolved_config is not None else resolve_effective_run_config(
        codex_home,
        data_dir,
        cli_model=cli_model,
        cli_provider=cli_provider,
        cli_effort=cli_effort,
        preset=preset,
        cli_mode=cli_mode,
        cli_config_mode=cli_config_mode,
    )
    base_cfg: dict[str, Any] = resolved["base_cfg"]
    worker_cfg: dict[str, Any] = resolved["worker_cfg"]
    wb_cfg: dict[str, Any] = resolved["wb_cfg"]
    mapping: dict[str, Any] = wb_cfg.get("mapping") or {}
    eff: dict[str, Any] = resolved["effective"]
    warnings: list[str] = list(resolved["warnings"])

    overrides: dict[str, Any] = {}

    if not probe_minimal:
        # 先应用用户扩展白名单，禁止它改写强制策略或伪造策略键的父级。
        for extra_key in mapping.get("extra_whitelist_keys") or []:
            if extra_key == "model_catalog_json" or not _valid_extra_key(extra_key):
                continue
            for src in (base_cfg, worker_cfg):
                val = src.get(extra_key)
                if isinstance(val, (str, bool, int, float)):
                    overrides[extra_key] = val

    if eff.get("model"):
        overrides["model"] = eff["model"]
    if eff.get("provider"):
        overrides["model_provider"] = eff["provider"]
    if eff.get("effort") and not probe_minimal:
        overrides["model_reasoning_effort"] = eff["effort"]

    # Keep the configured credential backend available even with --ignore-user-config.
    preferences = ("cli_auth_credentials_store",) if probe_minimal else (
        "cli_auth_credentials_store", "model_reasoning_summary", "service_tier", "personality",
        "tool_output_token_limit", "allow_login_shell",
    )
    for key in preferences:
        for src in (base_cfg, worker_cfg):
            val = src.get(key)
            if isinstance(val, (str, bool, int, float)):
                overrides[key] = val

    # Windows & workspace-write sandbox settings needed for --ignore-user-config execution
    for section in (("windows",) if probe_minimal else ("windows", "sandbox_workspace_write")):
        for src in (base_cfg, worker_cfg):
            tbl = src.get(section)
            if isinstance(tbl, dict):
                for s_key, s_val in tbl.items():
                    if isinstance(s_key, str) and isinstance(s_val, (str, bool, int, float)):
                        overrides[f"{section}.{to_toml_key(s_key)}"] = s_val

    if not probe_minimal:
        # Context window policy
        cw_policy = mapping.get("context_window_policy") or "same_model_only"
        base_default_model = _clean_optional_str(base_cfg.get("model"))
        should_forward_cw = (
            cw_policy == "always_forward"
            or (
                cw_policy == "same_model_only"
                and eff.get("model") is not None
                and eff.get("model") == base_default_model
            )
        )
        if should_forward_cw:
            for key in ("model_context_window", "model_auto_compact_token_limit"):
                for src in (base_cfg, worker_cfg):
                    val = src.get(key)
                    if isinstance(val, (int, float)) and int(val) > 0:
                        overrides[key] = int(val)

    # Resolved model_catalog_json (absolute path when present and not off)
    if resolved["catalog_path"]:
        overrides["model_catalog_json"] = resolved["catalog_path"]

    # Safe non-interactive worker defaults
    overrides["approval_policy"] = "never"
    overrides["sandbox_mode"] = "read-only" if probe_minimal or eff["mode"] == "read-only" else "workspace-write"
    overrides["suppress_unstable_features_warning"] = True
    overrides["features.browser_use"] = False
    overrides["features.computer_use"] = False

    allow_nested = not probe_minimal and bool(mapping.get("allow_nested_subagents", False))
    if not allow_nested:
        overrides["agents.enabled"] = False
        overrides["features.multi_agent"] = False
        overrides["features.multi_agent_v2"] = False

    if probe_minimal:
        overrides["web_search"] = "disabled"
        overrides["developer_instructions"] = "You are responding to a minimal connectivity check. Reply briefly with OK."
    else:
        instruction_parts = (extra_instructions, resolved.get("preset_instructions"))
        overrides["developer_instructions"] = build_worker_developer_instructions(
            worker_cfg, allow_nested=allow_nested,
            extra_instructions=" ".join(dict.fromkeys(part for part in instruction_parts if part)),
        )

    # Active model provider table (scalars + 1-level string maps; credentials injected via env only)
    active_provider = eff.get("provider")
    provider_keys: list[str] = []
    secret_env: dict[str, str] = {}
    env_values: dict[str, str] = {}

    def _set_child_env(key: str, value: Any) -> None:
        # 多个 MCP 共享同一子进程环境，不能让后一个服务悄悄拿到其他服务的凭据。
        if not _ENV_NAME.fullmatch(key):
            raise ValueError("Invalid forwarded environment variable name.")
        key_id = os.path.normcase(key)
        if key_id in env_values and env_values[key_id] != str(value):
            raise ValueError(f"Conflicting values for forwarded environment variable {key!r}.")
        env_values[key_id] = secret_env[key] = str(value)

    def _inject_secret(name: str, value: Any) -> str:
        safe = re.sub(r"[^A-Za-z0-9_]", "_", name).upper().strip("_") or "VALUE"
        env_name = f"AGY_CODEX_{safe}"
        suffix = 2
        while os.path.normcase(env_name) in env_values or env_name in os.environ:
            env_name = f"AGY_CODEX_{safe}_{suffix}"
            suffix += 1
        _set_child_env(env_name, value)
        return env_name

    if isinstance(active_provider, str) and active_provider:
        merged_provider = _merged_provider_config(base_cfg, worker_cfg, active_provider)

        p_prefix = f"model_providers.{to_toml_key(active_provider)}"
        env_name, static_secret = _provider_credential(os.environ, merged_provider)
        if static_secret:
            if env_name:
                _set_child_env(env_name, static_secret)
            else:
                env_name = _inject_secret("API_KEY", static_secret)
        elif env_name and (live := _clean_optional_str(os.environ.get(env_name))):
            env_values[os.path.normcase(env_name)] = live
        if env_name:
            overrides[f"{p_prefix}.env_key"] = env_name
            provider_keys.append("env_key")

        for p_key, p_val in merged_provider.items():
            if not isinstance(p_key, str) or p_key in _STATIC_CREDENTIAL_FIELDS or p_key == "env_key":
                continue
            if p_key == "base_url" and isinstance(p_val, str) and p_val.strip():
                validate_secret_free_url(p_val, label=f"{p_prefix}.base_url")
            if isinstance(p_val, (str, bool, int, float)):
                dotted = f"{p_prefix}.{to_toml_key(p_key)}"
                if is_sensitive_key(p_key):
                    warnings.append(f"Skipped unsupported sensitive provider field: {dotted}")
                    continue
                overrides[dotted] = p_val
                provider_keys.append(p_key)
            elif isinstance(p_val, dict) and p_key == "http_headers":
                for sub_k, sub_v in p_val.items():
                    if isinstance(sub_k, str) and isinstance(sub_v, (str, bool, int, float)):
                        env_name = _inject_secret(f"HEADER_{sub_k}", sub_v)
                        dotted = f"{p_prefix}.env_http_headers.{to_toml_key(sub_k)}"
                        overrides[dotted] = env_name
                        provider_keys.append(f"env_http_headers.{sub_k}")
            elif isinstance(p_val, dict) and p_key == "env_http_headers":
                for sub_k, sub_v in p_val.items():
                    if isinstance(sub_k, str) and isinstance(sub_v, str):
                        dotted = f"{p_prefix}.env_http_headers.{to_toml_key(sub_k)}"
                        if _ENV_NAME.fullmatch(sub_v):
                            overrides[dotted] = sub_v
                        else:
                            overrides[dotted] = _inject_secret(f"HEADER_{sub_k}", sub_v)
                        provider_keys.append(f"env_http_headers.{sub_k}")
            elif isinstance(p_val, dict) and p_key == "query_params":
                for sub_k, sub_v in p_val.items():
                    if isinstance(sub_k, str) and isinstance(sub_v, (str, bool, int, float)):
                        if _is_sensitive_query_key(sub_k):
                            raise ValueError(f"{p_prefix}.query_params.{sub_k} must not contain credentials.")
                        dotted = f"{p_prefix}.query_params.{to_toml_key(sub_k)}"
                        overrides[dotted] = sub_v
                        provider_keys.append(f"query_params.{sub_k}")

    # 先合并再分类，避免较低优先级的值在 argv 或环境中残留。
    provider_env = set(secret_env)
    env_set: dict[str, Any] = {}
    for src in (() if probe_minimal else (base_cfg, worker_cfg)):
        policy = src.get("shell_environment_policy")
        if not isinstance(policy, dict):
            continue
        inherit = policy.get("inherit")
        if isinstance(inherit, str):
            overrides["shell_environment_policy.inherit"] = inherit
        if isinstance(policy.get("set"), dict):
            env_set.update(policy["set"])
    env_policy_keys: list[str] = []
    for e_key, e_val in env_set.items():
        if not isinstance(e_key, str) or not isinstance(e_val, (str, bool, int, float)):
            continue
        env_policy_keys.append(e_key)
        sensitive = _is_sensitive_query_key(e_key) or os.path.normcase(e_key) in env_values
        if isinstance(e_val, str) and "://" in e_val:
            try:
                validate_secret_free_url(e_val.strip())
            except ValueError:
                sensitive = True
        if sensitive:
            _set_child_env(e_key, e_val)
        else:
            overrides[f"shell_environment_policy.set.{to_toml_key(e_key)}"] = e_val

    # Selectively forwarded [mcp_servers.*] entries (opt-in; empty by default)
    forwarded_mcps = [] if probe_minimal else mapping.get("forwarded_mcp_servers") or []
    if forwarded_mcps:
        merged_mcps: dict[str, dict[str, Any]] = {}
        for src in (base_cfg, worker_cfg):
            mcps = src.get("mcp_servers")
            if isinstance(mcps, dict):
                for mid, mdata in mcps.items():
                    if isinstance(mid, str) and isinstance(mdata, dict):
                        merged_mcps.setdefault(mid, {}).update(mdata)

        active_forwarded_mcps: list[str] = []
        for mid in forwarded_mcps:
            mdata = merged_mcps.get(mid)
            if not isinstance(mdata, dict):
                warnings.append(f"forwarded_mcp_servers entry {mid!r} not found in config.toml")
                continue
            if mdata.get("enabled") is False:
                continue
            active_forwarded_mcps.append(mid)
            m_prefix = f"mcp_servers.{to_toml_key(mid)}"
            for m_key in (
                "command",
                "url",
                "cwd",
                "enabled",
                "startup_timeout_sec",
                "tool_timeout_sec",
                "bearer_token_env_var",
                "default_tools_approval_mode",
            ):
                m_val = mdata.get(m_key)
                if isinstance(m_val, (str, bool, int, float)):
                    if m_key == "url" and isinstance(m_val, str):
                        validate_secret_free_url(m_val, label=f"{m_prefix}.url")
                    overrides[f"{m_prefix}.{to_toml_key(m_key)}"] = m_val
            for m_list_key in ("args", "env_vars", "enabled_tools", "disabled_tools"):
                m_list = mdata.get(m_list_key)
                if isinstance(m_list, list) and all(
                    isinstance(x, (str, bool, int, float)) for x in m_list
                ):
                    overrides[f"{m_prefix}.{to_toml_key(m_list_key)}"] = list(m_list)
            m_env = mdata.get("env")
            if isinstance(m_env, dict):
                for key, value in m_env.items():
                    if isinstance(key, str) and isinstance(value, (str, bool, int, float)):
                        _set_child_env(key, value)
                        names = overrides.setdefault(f"{m_prefix}.env_vars", [])
                        if key not in names:
                            names.append(key)
            for section in ("http_headers", "env_http_headers"):
                headers = mdata.get(section)
                if not isinstance(headers, dict):
                    continue
                for key, value in headers.items():
                    if not isinstance(key, str) or not isinstance(value, (str, bool, int, float)):
                        continue
                    if section == "env_http_headers" and isinstance(value, str) and _ENV_NAME.fullmatch(value):
                        ref = value
                    else:
                        ref = _inject_secret(f"MCP_{mid}_HEADER_{key}", value)
                    overrides[f"{m_prefix}.env_http_headers.{to_toml_key(key)}"] = ref
        if active_forwarded_mcps:
            overrides["features.code_mode.direct_only_tool_namespaces"] = [
                f"mcp__{mid}" for mid in active_forwarded_mcps
            ]

    if out_secret_env is not None:
        out_secret_env.update(secret_env)

    redacted_overrides = {
        k: redact_value_for_key(k, v)
        for k, v in overrides.items()
    }
    redacted_keys = [k for k in overrides if is_sensitive_key(k)]

    meta = {
        "model": eff.get("model"),
        "provider": active_provider,
        "effort": eff.get("effort"),
        "original_effort": eff.get("original_effort"),
        "requested": resolved["requested"],
        "effective": eff,
        "catalog_path": resolved["catalog_path"],
        "provider_keys": provider_keys,
        "env_set_keys": env_policy_keys,
        "whitelisted_keys": list(overrides.keys()),
        "redacted_keys": redacted_keys,
        "redacted_overrides": redacted_overrides,
        "warnings": warnings,
    }
    # 从 argv 移走的转发策略仍须纳入续聊一致性检查；不持久化任何配置原值。
    forwarded = {key: value for key, value in secret_env.items() if key not in provider_env}
    if forwarded:
        meta["forwarded_env_digest"] = hashlib.sha256(
            json.dumps(forwarded, sort_keys=True, separators=(",", ":")).encode("ascii")
        ).hexdigest()
    return list(overrides.items()), meta

def read_install_receipt(plugin_root: Path | None = None) -> dict[str, Any]:
    """Compatibility facade for the storage receipt reader."""
    root = plugin_root if plugin_root is not None else Path(__file__).resolve().parent.parent
    return _storage.read_install_receipt(root)


def sync_provider_models(
    codex_home: Path | str | None = None,
    data_dir: Path | str | None = None,
    *,
    provider: str | None = None,
    timeout: float | int | None = None,
    env: Mapping[str, str] | None = None,
    opener_factory: Any = None,
) -> dict[str, Any]:
    """Facade wrapper for :func:`codex_catalog_sync.sync_provider_models`."""
    import codex_catalog_sync

    return codex_catalog_sync.sync_provider_models(
        codex_home, data_dir, provider=provider, timeout=timeout, env=env, opener_factory=opener_factory,
    )


def apply_catalog_sync(
    codex_home: Path | str | None = None,
    data_dir: Path | str | None = None,
    *,
    target: str,
    provider: str | None = None,
    add: Any = (),
    unhide: Any = (),
    hide: Any = (),
    update: Sequence[Mapping[str, Any]] = (),
    remove_custom: Sequence[str] = (),
) -> dict[str, Any]:
    """Facade wrapper for :func:`codex_catalog_sync.apply_catalog_sync`."""
    import codex_catalog_sync

    return codex_catalog_sync.apply_catalog_sync(
        codex_home, data_dir, target=target, provider=provider, add=add, unhide=unhide, hide=hide,
        update=update, remove_custom=remove_custom,
    )


