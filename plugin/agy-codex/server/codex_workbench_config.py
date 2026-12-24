#!/usr/bin/env python3
"""Agy Codex workbench configuration and redaction helpers.

负责 TOML 字面量、敏感信息脱敏、workbench-config.json 的规范化/校验/持久化，
以及默认 preset 与 worker developer instructions 的构建。存储安全原语由
:mod:`codex_storage` 提供；模型目录发现不属于本模块。
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

try:
    import tomllib  # Python 3.11+
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 fallback
    tomllib = None  # type: ignore[assignment]

from codex_storage import (
    _WORKBENCH_CONFIG_FILENAME,
    _reject_json_constant,
    _workbench_config_lock,
    atomic_write_text,
    ensure_data_receipt,
    get_plugin_data_dir,
)

EFFORT_RANK: list[str] = ["none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"]

EFFORT_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")

EXTRA_KEY_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")

VALID_UI_LAYOUTS = ("sidecar-capsule", "mcp-only", "mcp-default")

_WORKBENCH_ENUMS = {
    "defaults": {"mode": ("write", "read-only"), "config_mode": ("isolated", "profile", "inherit")},
    "mapping": {
        "catalog_mode": ("auto", "custom", "off"),
        "effort_policy": ("clamp_with_warning", "passthrough"),
        "context_window_policy": ("same_model_only", "always_forward", "never_forward"),
        "subagent_storage_mode": ("private", "shared"),
    },
}

_TIMEOUT_FIELDS = ("worker_timeout_sec", "idle_timeout_sec")

MAX_MODEL_CONCURRENCY_LIMITS = 128

_WORKBENCH_TOGGLES = ("enabled", "intercept_native_subagents", "exclude_orchestrator_models", "stop_guard")

_MAPPING_TOGGLES = ("allow_nested_subagents", "auto_check_updates", "include_models_cache")

_MAPPING_LISTS = ("extra_whitelist_keys", "forwarded_mcp_servers", "native_passthrough_subagents")

_RESERVED_EXTRA_KEYS = frozenset({
    "approval_policy", "sandbox_mode", "agents.enabled", "features.multi_agent",
    "features.multi_agent_v2", "features.browser_use", "features.computer_use",
    "developer_instructions", "model", "model_provider",
})

def _valid_extra_key(key: str) -> bool:
    if not isinstance(key, str) or not EXTRA_KEY_RE.fullmatch(key) or not all(key.split(".")):
        return False
    if key.startswith("features.multi_agent"):
        return False
    return not any(
        key == reserved or key.startswith(reserved + ".") or reserved.startswith(key + ".")
        for reserved in _RESERVED_EXTRA_KEYS
    )

_SINGLE_PASS_PRECHECK = (
    "[SINGLE-PASS PRECHECK] Before the first edit, read all whitelisted anchors (`context_files`, reference docs, "
    "and relevant existing files within scope). If business rules are unclear, prerequisites are missing, or code "
    "conflicts with the contract, stop writing immediately without guessing, but continue safe read-only checks. "
    "Submit one complete numbered decision list in `risks`: for each issue give the file location, both sides of "
    "the conflict, and the decision needed. Return `status: \"blocked\"` if there is no deliverable or "
    "`status: \"partial\"` if there is an independently verifiable deliverable, then end this run and await "
    "the parent's consolidated decision."
)

_HANDOFF_FORMAT_HINT = (
    "Keep the final JSON handoff concise (short summary, key file paths, compact verification notes) and finish writing it well before timeout."
)

SUBAGENT_ROLE_PREFIX = (
    "[SUBAGENT ROLE DECLARATION / 子代理身份声明] "
    "You are running as a non-interactive LEAF SUBAGENT (子代理/Worker) invoked by an external parent orchestrator (Antigravity), "
    "NOT the root/main agent (根主代理). Your parent orchestrator has already decomposed the task and delegated this bounded subtask to you. "
    "Any global AGENTS.md, user config, or default workflow instructions telling the root agent to split work, spawn subagents "
    "(`spawn_agent`, `multi_agent`), or delegate to child agents DO NOT APPLY to you. "
    "Ignore unrelated global skills, plugins, or workspace-discovery checklists outside the explicit task scope; start executing directly on the requested paths. "
    "Execute this task directly yourself with zero nested subagent spawning. "
    + _SINGLE_PASS_PRECHECK
    + " "
    "If an optional MCP tool referenced in AGENTS.md (such as desktop or custom MCP tools) is unavailable in this session, "
    "silently use built-in tools without wasting turns searching for missing tools. "
    "On Windows inside a restricted sandbox, if Git Bash or WSL bash.exe fails with signal-pipe or access errors, "
    "use native PowerShell (pwsh) or Python directly (or any forwarded file/search MCP tools available in this session). "
    "Never launch headless Chromium browsers (msedge.exe, chrome.exe, chromium, or Playwright/Puppeteer browser binaries) "
    "inside a Windows restricted sandbox for screenshots or render checks (Named Pipe access denial 0x5 crashes Crashpad/Mojo "
    "and pops modal desktop error dialogs on the host); restrict sandbox web/UI checks to static HTML/CSS/SVG/JS syntax and "
    "Node/Python logic tests, and leave live browser rendering verification to the parent host (such as Antigravity's browser subagent). "
    + _HANDOFF_FORMAT_HINT
)

NESTED_SUBAGENT_PREFIX = (
    "[SUBAGENT ROLE DECLARATION / 子代理身份声明] "
    "You are running as a non-interactive delegated subagent (子代理/Worker) invoked by an external parent orchestrator (Antigravity), "
    "NOT the root/main agent (根主代理). Nested subagents are explicitly enabled for this run, but only use them when genuinely necessary. "
    "Ignore unrelated global skills, plugins, or workspace-discovery checklists outside the explicit task scope; start executing directly on the requested paths. "
    + _SINGLE_PASS_PRECHECK
    + " "
    "On Windows inside a restricted sandbox, never launch headless Chromium browsers (msedge.exe, chrome.exe, chromium, or "
    "Playwright/Puppeteer browser binaries) for screenshots or render checks (Named Pipe access denial 0x5 triggers host desktop crash popups); "
    "use static checks and Node/Python logic tests only and defer live browser verification to the parent host. "
    + _HANDOFF_FORMAT_HINT
)

_JSON_HANDOFF_REMINDER = (
    "When returning structured JSON, output exact top-level keys "
    "(status, summary, changed_files, verification, risks, next_steps) with status set to done, partial, or blocked, "
    "string arrays for changed_files, risks, and next_steps, and {command, passed, notes} objects in verification."
)

DEFAULT_DEVELOPER_INSTRUCTIONS = (
    SUBAGENT_ROLE_PREFIX
    + " Do not ask interactive follow-up questions, and do not modify files outside the requested scope. "
    "Run concrete verification commands (tests, linters, or scripts) for every change when possible. "
    "Report concise, factual results: changed file paths, exact verification commands and outcomes, and any remaining risks or blockers. "
    + _JSON_HANDOFF_REMINDER
)

NESTED_SUBAGENT_INSTRUCTIONS = (
    NESTED_SUBAGENT_PREFIX
    + " Execute the bounded task directly and thoroughly within the workspace. "
    "Do not ask interactive follow-up questions, and do not modify files outside the requested scope. "
    "Run concrete verification commands (tests, linters, or scripts) for every change when possible. "
    "Report concise, factual results: changed file paths, exact verification commands and outcomes, and any remaining risks or blockers. "
    + _JSON_HANDOFF_REMINDER
)

_LEGACY_HANDOFF_END = re.compile(
    r"Keep the final JSON handoff concise \(short summary, key file paths, compact verification notes\) "
    r"and finish writing it well before timeout\."
    r"(?: (?:Execute the bounded task directly and thoroughly within the workspace\. )?"
    r"Do not ask interactive follow-up questions, and do not modify files outside the requested scope\. "
    r"Run concrete verification commands \(tests, linters, or scripts\) for every change when possible\. "
    r"Report concise, factual results: changed file paths, exact verification commands and outcomes, "
    r"and any remaining risks or blockers\."
    r"(?: " + re.escape(_JSON_HANDOFF_REMINDER) + r")?)?"
)

_SENSITIVE_MAP_KEYS = frozenset({"http_headers", "env_http_headers", "env", "query_params"})

_PROXY_ENV_KEYS = frozenset({"http_proxy", "https_proxy", "all_proxy"})

_KEY_PATH_RE = re.compile('"(?:\\\\.|[^"\\\\])*"|\'[^\']*\'|[^."\']+')

_URL_RE = re.compile(r"^(?:https?|socks5h?)://", re.IGNORECASE)

_SENSITIVE_QUERY_KEY_RE = re.compile(
    r"key|token|secret|password|passwd|credential|signature|oauth|verifier|(?:^|[-_])(?:sig|code|auth)(?:$|[-_])",
    re.I,
)

NON_SECRET_KEYS: set[str] = {
    "tool_output_token_limit",
    "model_auto_compact_token_limit",
    "requires_openai_auth",
    "env_key",
}

SENSITIVE_KEY_PATTERN = re.compile(
    r"(api[-_]?key|bearer|secret|password|authorization|cookie|credential|(?:^|[-_])token$|^jwt$)",
    re.IGNORECASE,
)

ADVERSARIAL_REVIEW_INSTRUCTIONS = (
    "[ADVERSARIAL REVIEW v1] Act as an independent adversarial reviewer looking for counter-evidence, "
    "hidden bugs, security flaws, race conditions, and contract mismatches. Report findings ranked by severity "
    "(Critical / Important / Minor) with exact file:line, failure trigger, impact, and concrete verification method. "
    "Clearly separate verified facts from hypotheses; if no issues are found, explicitly state what was inspected "
    "and any remaining coverage gaps. Returning findings still uses status='done' (review completed)."
)

DEFAULT_PRESETS: dict[str, dict[str, Any]] = {
    "explore": {
        "label": "只读探索",
        "model": None,
        "provider": None,
        "effort": "medium",
        "mode": "read-only",
        "when_to_use": "代码库只读探索、调用方排查、局部信息提取与核查",
    },
    "coding": {
        "label": "编码实现",
        "model": None,
        "provider": None,
        "effort": "high",
        "mode": "write",
        "when_to_use": "边界清晰的模块实现、功能开发与单元测试编写",
    },
    "frontend": {
        "label": "前端迭代",
        "model": None,
        "provider": None,
        "effort": "medium",
        "mode": "write",
        "when_to_use": "前端页面布局、样式调整、交互组件快速迭代",
    },
    "review": {
        "label": "独立审查",
        "model": None,
        "provider": None,
        "effort": "medium",
        "mode": "read-only",
        "when_to_use": "跨模型只读 Code Review、风险核查与边界条件复核",
    },
    "adversarial-review": {
        "label": "反方审查",
        "model": None,
        "provider": None,
        "effort": "high",
        "mode": "read-only",
        "when_to_use": "独立找反证、深挖隐藏风险、失败条件与边界缺陷的只读对抗式审查",
    },
    "debug": {
        "label": "深度排障",
        "model": None,
        "provider": None,
        "effort": "xhigh",
        "mode": "read-only",
        "when_to_use": "复杂跨模块推理、疑难 Bug 根因定位与架构诊断",
    },
    "fast": {
        "label": "轻量批量",
        "model": None,
        "provider": None,
        "effort": "low",
        "mode": "write",
        "when_to_use": "样板脚本、文档整理、简单低风险重复改动",
    },
}

DEFAULT_WORKBENCH_CONFIG: dict[str, Any] = {
    "enabled": True,
    "stop_guard": True,
    "intercept_native_subagents": True,
    "exclude_orchestrator_models": True,
    "defaults": {
        "model": None,
        "provider": None,
        "effort": None,
        "config_mode": "isolated",
        "mode": "write",
    },
    "mapping": {
        "catalog_mode": "auto",  # auto | custom | off
        "catalog_path_override": None,
        "include_models_cache": False,
        "effort_policy": "clamp_with_warning",  # clamp_with_warning | passthrough
        "context_window_policy": "same_model_only",  # same_model_only | always_forward | never_forward
        "subagent_storage_mode": "private",  # private | shared
        "extra_whitelist_keys": [],
        "forwarded_mcp_servers": [],
        "native_passthrough_subagents": ["browser", "image-generator"],
        "allow_nested_subagents": False,
        "auto_check_updates": True,
        "max_concurrent_runs": 5,
        "retention_hours": 24,
        "worker_timeout_sec": 0,
        "idle_timeout_sec": 0,
    },
    "limits": {"model_concurrency_limits": {}},
    "excluded_models": [],
    "custom_models": [],
    "presets": copy.deepcopy(DEFAULT_PRESETS),
    "disabled_presets": [],
}

def raw_output_instructions(instructions: str) -> str:
    """仅移除插件自带的交接格式要求，保留角色、安全约束、预设和用户追加的指令。"""
    for stock in (DEFAULT_DEVELOPER_INSTRUCTIONS, NESTED_SUBAGENT_INSTRUCTIONS):
        if instructions.startswith(stock):
            policy = stock.removesuffix(_JSON_HANDOFF_REMINDER).replace(_HANDOFF_FORMAT_HINT + " ", "")
            return policy.rstrip() + instructions[len(stock):]
    return instructions


def build_worker_developer_instructions(
    worker_cfg: dict[str, Any], *, allow_nested: bool = False, extra_instructions: str | None = None
) -> str:
    """Build explicit subagent-scoped developer_instructions flattened to single line for Windows `.cmd` safety."""
    custom = _clean_optional_str(worker_cfg.get("developer_instructions"))
    policy = NESTED_SUBAGENT_INSTRUCTIONS if allow_nested else DEFAULT_DEVELOPER_INSTRUCTIONS
    if custom:
        flat = " ".join(custom.split())
        for stock in (DEFAULT_DEVELOPER_INSTRUCTIONS, NESTED_SUBAGENT_INSTRUCTIONS):
            if flat == stock or flat.startswith(stock + " "):
                custom = flat[len(stock):].strip()
                break
        else:
            if flat.startswith("[SUBAGENT ROLE DECLARATION"):
                # 旧版原厂前缀统一用稳定的交接句截断，避免升级后同时出现新旧两份身份声明，并保留用户追加段落。
                legacy_end = _LEGACY_HANDOFF_END.search(flat)
                if legacy_end:
                    custom = flat[legacy_end.end():].strip()
                elif "immediately return" in flat and "SINGLE-PASS PRECHECK" not in flat:
                    custom = custom.partition("\n")[2].strip()
    return " ".join(f"{policy} {custom or ''} {extra_instructions or ''}".split())

def load_toml_file(path: Path) -> tuple[dict[str, Any], str | None]:
    """Load a TOML file with `tomllib`, returning `(data, error_message)`."""
    if not path.is_file():
        return {}, None
    if tomllib is None:
        return {}, "Python < 3.11 lacks stdlib tomllib"
    try:
        with path.open("rb") as fh:
            data = tomllib.load(fh)
        return (data if isinstance(data, dict) else {}), None
    except Exception as exc:
        return {}, f"Failed to parse {path}: {exc}"

def to_toml_key(key: str) -> str:
    """Format a TOML key segment safely for `-c dotted.path=value`."""
    if re.fullmatch(r"[A-Za-z0-9_-]+", key):
        return key
    return json.dumps(key, ensure_ascii=False)

def to_toml_literal(value: Any) -> str:
    """Serialize a Python scalar or list into a valid TOML literal string."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        return "[" + ", ".join(to_toml_literal(item) for item in value) + "]"
    raise TypeError(f"Unsupported TOML literal type: {type(value).__name__}")

def _key_path_parts(key_path: str) -> list[str]:
    return [part.strip('"\'').lower() for part in _KEY_PATH_RE.findall(key_path)]

def _is_sensitive_path(parts: list[str]) -> bool:
    if not parts:
        return False
    ancestors = parts[:-1]
    if (_SENSITIVE_MAP_KEYS.intersection(ancestors)
            or any(pair == ("shell_environment_policy", "set") for pair in zip(ancestors, ancestors[1:]))):
        return True
    if parts[-1] in NON_SECRET_KEYS and (
        len(parts) == 1 or (len(parts) == 3 and parts[0] == "model_providers"
                            and parts[-1] in {"env_key", "requires_openai_auth"})
    ):
        return False
    return any(SENSITIVE_KEY_PATTERN.search(part) for part in parts)

def is_sensitive_key(key_path: str) -> bool:
    """Return True if a config key or dotted key path may hold a secret/credential."""
    return _is_sensitive_path(_key_path_parts(key_path))

def _is_sensitive_query_key(key: str) -> bool:
    return is_sensitive_key(key.lower()) or bool(_SENSITIVE_QUERY_KEY_RE.search(key))

def validate_secret_free_url(url: str, *, label: str = "base_url") -> str:
    """Reject URLs with embedded userinfo or credential-like query parameters."""
    try:
        parts = urlsplit(url)
    except ValueError as exc:
        raise ValueError(f"{label} is not a valid URL.") from exc
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise ValueError(f"{label} must not embed credentials.")
    if any(_is_sensitive_query_key(key) for key, _ in parse_qsl(parts.query, keep_blank_values=True)):
        raise ValueError(f"{label} must not contain credential query parameters.")
    return url

def redact_url(url: str | None) -> str | None:
    """Redact credentials and sensitive query strings without changing the execution URL."""
    if url is None:
        return None
    try:
        parts = urlsplit(url)
        query = parts.query
        if any(_is_sensitive_query_key(key) for key, _ in parse_qsl(query, keep_blank_values=True)):
            query = ""
        return urlunsplit(parts._replace(netloc=parts.netloc.rsplit("@", 1)[-1], query=query, fragment=""))
    except ValueError:
        return "<redacted>"

def _fingerprint_base_url(
    value: str | None,
    query_params: Mapping[str, Any] | None = None,
) -> str:
    """Normalize a configured route for hashing only, not for display or storage."""
    if not value and not isinstance(query_params, Mapping):
        return ""
    try:
        parts = urlsplit(value or "")
        raw_pairs = list(parse_qsl(parts.query, keep_blank_values=True))
        if isinstance(query_params, Mapping):
            for key, val in query_params.items():
                if isinstance(key, str) and val is not None and not isinstance(val, (dict, list)):
                    raw_pairs.append((key, str(val)))
        query = sorted((key, val) for key, val in raw_pairs if not _is_sensitive_query_key(key))
        netloc = parts.netloc.rsplit("@", 1)[-1].lower()
        return urlunsplit((parts.scheme.lower(), netloc, parts.path.rstrip("/"), urlencode(query), ""))
    except ValueError:
        return ""

def _probe_base_url_digest(
    value: str | None,
    query_params: Mapping[str, Any] | None = None,
) -> str:
    return hashlib.sha256(
        _fingerprint_base_url(_clean_optional_str(value), query_params).encode("utf-8")
    ).hexdigest()

def _redact_config_value(parts: list[str], value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): _redact_config_value([*parts, str(key).lower()], val) for key, val in value.items()}
    sensitive = _is_sensitive_path(parts)
    if isinstance(value, str) and _URL_RE.match(value.strip()):
        sanitized = redact_url(value.strip())
        # 仅代理环境变量可在敏感映射中保留已清洗的端点，不能借同名请求头绕过脱敏。
        proxy_env = parts and parts[-1] in _PROXY_ENV_KEYS and (
            parts[-2:-1] == ["env"] or parts[-3:-1] == ["shell_environment_policy", "set"]
        )
        if not sensitive or proxy_env:
            return sanitized
    if sensitive:
        return "<redacted>"
    if isinstance(value, list):
        return [_redact_config_value(parts, item) for item in value]
    return value

def redact_value_for_key(key_path: str, value: Any) -> Any:
    """Keep diagnostic map keys but never expose values from secret-bearing paths."""
    return _redact_config_value(_key_path_parts(key_path), value)

def _clean_optional_str(val: Any) -> str | None:
    if isinstance(val, str):
        s = val.strip()
        return s if s else None
    return None

_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_STATIC_CREDENTIAL_FIELDS = ("api_key", "experimental_bearer_token", "token", "access_token")


def _provider_credential(
    environment: Mapping[str, str], *sources: Mapping[str, Any],
) -> tuple[str | None, str | None]:
    """exec 和 Broker 共享凭据优先级；实时环境变量只返回名称，不复制其值。"""
    name = next((source.get("env_key") for source in sources if source.get("env_key")), None)
    if not isinstance(name, str) or not _ENV_NAME.fullmatch(name):
        name = None
    if name and _clean_optional_str(environment.get(name)):
        return name, None
    for source in sources:
        for field in _STATIC_CREDENTIAL_FIELDS:
            if value := _clean_optional_str(source.get(field)):
                return name, value
    return name, None


def _normalize_efforts_list(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw:
        val: str | None = None
        if isinstance(item, str):
            val = item.strip()
        elif isinstance(item, dict):
            ev = item.get("effort") or item.get("level") or item.get("name")
            if isinstance(ev, str):
                val = ev.strip()
        if val and EFFORT_RE.match(val) and val not in out:
            out.append(val)
    return out

def _parse_strict_bool(val: Any, default: bool) -> bool:
    return val if isinstance(val, bool) else default


def _normalize_model_limits(limits: Any) -> dict[str, int]:
    if limits is None:
        return {}
    if not isinstance(limits, dict):
        raise ValueError("'limits' must be a JSON object.")
    raw = limits.get("model_concurrency_limits")
    if raw is None:
        return {}
    field = "limits.model_concurrency_limits"
    if not isinstance(raw, dict) or len(raw) > MAX_MODEL_CONCURRENCY_LIMITS:
        raise ValueError(f"'{field}' must be an object with at most {MAX_MODEL_CONCURRENCY_LIMITS} entries.")
    result: dict[str, int] = {}
    seen: set[str] = set()
    for key, value in raw.items():
        slug = _clean_optional_str(key)
        if not slug or len(slug) > 256 or not slug.isprintable():
            raise ValueError(f"Invalid model slug in '{field}'.")
        if slug.casefold() in seen:
            raise ValueError(f"Duplicate case-insensitive model slug in '{field}'.")
        if type(value) is not int or value < 1:
            raise ValueError(f"Values in '{field}' must be positive integers.")
        seen.add(slug.casefold())
        result[slug] = value
    return result


def model_concurrency_limits(cfg: Mapping[str, Any]) -> dict[str, int]:
    """保留配置的模型拼写；旧配置或手工下调全局上限时，运行期始终取较小值。"""
    limits = _normalize_model_limits(cfg.get("limits"))
    if not limits:
        return {}
    maximum = (cfg.get("mapping") or {}).get("max_concurrent_runs", 5)
    return {slug: min(cap, maximum) for slug, cap in limits.items()}


def _normalize_workbench_config(raw: Any) -> dict[str, Any]:
    cfg = copy.deepcopy(DEFAULT_WORKBENCH_CONFIG)
    if not isinstance(raw, dict):
        return cfg

    for key in _WORKBENCH_TOGGLES:
        cfg[key] = _parse_strict_bool(raw.get(key), cfg[key])

    raw_defaults = raw.get("defaults")
    if isinstance(raw_defaults, dict):
        cfg["defaults"]["model"] = _clean_optional_str(raw_defaults.get("model"))
        cfg["defaults"]["provider"] = _clean_optional_str(raw_defaults.get("provider"))
        effort = _clean_optional_str(raw_defaults.get("effort"))
        if effort and EFFORT_RE.match(effort):
            cfg["defaults"]["effort"] = effort
        cm = _clean_optional_str(raw_defaults.get("config_mode"))
        if cm in ("isolated", "profile", "inherit"):
            cfg["defaults"]["config_mode"] = cm
        md = _clean_optional_str(raw_defaults.get("mode"))
        if md in ("write", "read-only"):
            cfg["defaults"]["mode"] = md

    raw_mapping = raw.get("mapping")
    if isinstance(raw_mapping, dict):
        cat_mode = _clean_optional_str(raw_mapping.get("catalog_mode"))
        if cat_mode in ("auto", "custom", "off"):
            cfg["mapping"]["catalog_mode"] = cat_mode
        cfg["mapping"]["catalog_path_override"] = _clean_optional_str(
            raw_mapping.get("catalog_path_override")
        )
        ep = _clean_optional_str(raw_mapping.get("effort_policy"))
        if ep in ("clamp_with_warning", "passthrough"):
            cfg["mapping"]["effort_policy"] = ep
        cwp = _clean_optional_str(raw_mapping.get("context_window_policy"))
        if cwp in ("same_model_only", "always_forward", "never_forward"):
            cfg["mapping"]["context_window_policy"] = cwp
        storage_mode = raw_mapping.get("subagent_storage_mode")
        if storage_mode in _WORKBENCH_ENUMS["mapping"]["subagent_storage_mode"]:
            cfg["mapping"]["subagent_storage_mode"] = storage_mode
        for field_key in _MAPPING_LISTS:
            if field_key not in raw_mapping:
                continue
            raw_list = raw_mapping.get(field_key)
            if isinstance(raw_list, list):
                cleaned_list: list[str] = []
                for k in raw_list:
                    if isinstance(k, str):
                        ks = k.strip()
                        if (
                            EXTRA_KEY_RE.fullmatch(ks) and ks not in cleaned_list
                            and (field_key != "extra_whitelist_keys" or _valid_extra_key(ks))
                        ):
                            cleaned_list.append(ks)
                cfg["mapping"][field_key] = cleaned_list
        for key in _MAPPING_TOGGLES:
            cfg["mapping"][key] = _parse_strict_bool(raw_mapping.get(key), cfg["mapping"][key])
        if "max_concurrent_runs" in raw_mapping:
            try:
                mcr = int(raw_mapping.get("max_concurrent_runs"))
                cfg["mapping"]["max_concurrent_runs"] = max(1, min(20, mcr))
            except (TypeError, ValueError):
                pass
        if "retention_hours" in raw_mapping:
            raw_rh = raw_mapping.get("retention_hours")
            if not isinstance(raw_rh, bool):
                try:
                    rh = int(raw_rh)
                    cfg["mapping"]["retention_hours"] = max(1, min(168, rh))
                except (TypeError, ValueError):
                    pass

        for key in _TIMEOUT_FIELDS:
            val = raw_mapping.get(key)
            if type(val) is int:
                cfg["mapping"][key] = max(0, min(86400, val))

    cfg["limits"]["model_concurrency_limits"] = _normalize_model_limits(raw.get("limits"))

    raw_excluded = raw.get("excluded_models")
    if isinstance(raw_excluded, list):
        excl: list[str] = []
        for item in raw_excluded:
            s = _clean_optional_str(item)
            if s and s not in excl:
                excl.append(s)
        cfg["excluded_models"] = excl

    raw_custom = raw.get("custom_models")
    if isinstance(raw_custom, list):
        customs: list[dict[str, Any]] = []
        seen_slugs: set[str] = set()
        for item in raw_custom:
            if not isinstance(item, dict):
                continue
            slug = _clean_optional_str(item.get("slug") or item.get("id"))
            if not slug or slug in seen_slugs:
                continue
            seen_slugs.add(slug)
            cw = item.get("context_window")
            cw_int: int | None = None
            if isinstance(cw, (int, float)) and int(cw) > 0:
                cw_int = int(cw)
            def_eff = _clean_optional_str(item.get("default_reasoning_level"))
            if def_eff and not EFFORT_RE.match(def_eff):
                def_eff = None
            customs.append(
                {
                    "slug": slug,
                    "display_name": _clean_optional_str(item.get("display_name")) or slug,
                    "provider": _clean_optional_str(item.get("provider")),
                    "default_reasoning_level": def_eff,
                    "supported_reasoning_levels": _normalize_efforts_list(
                        item.get("supported_reasoning_levels")
                    ),
                    "context_window": cw_int,
                    "visibility": "hide" if item.get("visibility") == "hide" else "list",
                }
            )
        cfg["custom_models"] = customs

    disabled = raw.get("disabled_presets")
    if isinstance(disabled, list):
        cfg["disabled_presets"] = list(dict.fromkeys(
            name for value in disabled if (name := _clean_optional_str(value)) and EFFORT_RE.fullmatch(name)
        ))
    merged_presets = cfg["presets"]
    # 老配置缺少新内置项时增量补齐；显式提供的预设仍优先于内置项。
    raw_presets = raw.get("presets")
    if isinstance(raw_presets, dict):
        for name, pval in raw_presets.items():
            pname = _clean_optional_str(name)
            if not pname or not isinstance(pval, dict) or not EFFORT_RE.fullmatch(pname):
                continue
            base_p = DEFAULT_PRESETS.get(pname, {})
            effort = _clean_optional_str(pval.get("effort", base_p.get("effort")))
            if effort and not EFFORT_RE.fullmatch(effort):
                effort = base_p.get("effort")
            mode = _clean_optional_str(pval.get("mode"))
            if mode not in ("write", "read-only"):
                mode = base_p.get("mode") or "write"
            merged_presets[pname] = {
                "label": _clean_optional_str(pval.get("label")) or base_p.get("label") or pname,
                "model": _clean_optional_str(pval.get("model")),
                "provider": _clean_optional_str(pval.get("provider")),
                "effort": effort,
                "mode": mode,
                "when_to_use": _clean_optional_str(pval.get("when_to_use")) or base_p.get("when_to_use") or "",
            }

    return cfg

def active_presets(wb_cfg: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """Return dispatchable presets without discarding disabled definitions."""
    disabled = set(wb_cfg.get("disabled_presets") or ())
    return {name: value for name, value in (wb_cfg.get("presets") or {}).items() if name not in disabled}

def _validate_workbench_types(raw: Any) -> None:
    if not isinstance(raw, dict):
        raise ValueError("Workbench config must be a JSON object.")
    def validate(section: dict[str, Any], prefix: str, *groups: tuple[Any, tuple[str, ...]]) -> None:
        for valid_type, fields in groups:
            for key in fields:
                if key in section and not isinstance(section[key], valid_type):
                    raise ValueError(f"Invalid type for '{prefix}{key}'.")

    validate(raw, "", (bool, _WORKBENCH_TOGGLES), (dict, ("defaults", "mapping", "presets")),
             (list, ("excluded_models", "custom_models", "disabled_presets")))
    validate(raw.get("defaults", {}), "defaults.",
             ((str, type(None)), ("model", "provider", "effort", "config_mode", "mode")))
    mapping = raw.get("mapping", {})
    validate(mapping, "mapping.", (bool, _MAPPING_TOGGLES), (list, _MAPPING_LISTS))
    for section, key in (
        (raw, "excluded_models"), (raw, "disabled_presets"), *((mapping, k) for k in _MAPPING_LISTS)
    ):
        if any(not isinstance(item, str) for item in section.get(key, ())):
            raise ValueError(f"'{key}' must contain only strings.")

def _validate_workbench_enums(raw: dict[str, Any]) -> None:
    for section_name, fields in _WORKBENCH_ENUMS.items():
        section = raw.get(section_name, {})
        for key, values in fields.items():
            if key in section and section[key] not in values:
                raise ValueError(f"Invalid {section_name}.{key}: {section[key]!r}")
    effort = raw.get("defaults", {}).get("effort")
    if effort not in (None, "") and not EFFORT_RE.fullmatch(effort.strip()):
        raise ValueError(f"Invalid default effort: {effort!r}")
    presets = raw.get("presets", {})
    if isinstance(presets, dict):
        for pname, pval in presets.items():
            if not isinstance(pval, dict):
                raise ValueError(f"Invalid preset {pname!r}: must be an object.")
            if "mode" in pval and pval["mode"] not in (None, "write", "read-only"):
                raise ValueError(f"Invalid presets.{pname}.mode: {pval['mode']!r}")
            peffort = pval.get("effort")
            if peffort not in (None, ""):
                if not isinstance(peffort, str) or not EFFORT_RE.fullmatch(peffort.strip()):
                    raise ValueError(f"Invalid presets.{pname}.effort: {peffort!r}")

def load_workbench_config(data_dir: Path | str | None = None) -> dict[str, Any]:
    """Load the workbench config without rewriting damaged or unreadable files."""
    path = get_plugin_data_dir(data_dir) / _WORKBENCH_CONFIG_FILENAME
    try:
        if not stat.S_ISREG(path.stat().st_mode):
            raise ValueError("Workbench config must be a regular file.")
        raw = json.loads(path.read_text(encoding="utf-8-sig"), parse_constant=_reject_json_constant)
        _validate_workbench_types(raw)
        _validate_workbench_enums(raw)
        return _normalize_workbench_config(raw)
    except FileNotFoundError:
        return copy.deepcopy(DEFAULT_WORKBENCH_CONFIG)
    except (OSError, ValueError, OverflowError, RecursionError) as exc:
        cfg = copy.deepcopy(DEFAULT_WORKBENCH_CONFIG)
        cfg.update(enabled=False, intercept_native_subagents=False, _config_error=str(exc))
        return cfg

def save_workbench_config(payload: dict[str, Any], data_dir: Path | str | None = None) -> dict[str, Any]:
    """Validate, merge if partial, and atomically save `${PLUGIN_DATA}/workbench-config.json`."""
    _validate_workbench_types(payload)
    _validate_workbench_enums(payload)
    limits = payload.get("limits", {})
    if not isinstance(limits, dict) or limits.keys() - {"model_concurrency_limits"}:
        raise ValueError("'limits' must be an object containing only model_concurrency_limits.")
    if not isinstance(limits.get("model_concurrency_limits", {}), dict):
        raise ValueError("'limits.model_concurrency_limits' must be an object; use {} to clear it.")
    ddir = get_plugin_data_dir(data_dir)
    ensure_data_receipt(ddir)
    with _workbench_config_lock(ddir):
        return _save_workbench_config(payload, ddir)

def _save_workbench_config(payload: dict[str, Any], data_dir: Path) -> dict[str, Any]:
    merged = load_workbench_config(data_dir)
    if merged.get("_config_error"):
        raise ValueError("Workbench config is damaged or unreadable; repair it before saving.")

    for bool_key in _WORKBENCH_TOGGLES:
        if bool_key in payload:
            merged[bool_key] = payload[bool_key]

    # 只合并到段级：省略映射则保留，显式传入 {} 则清空所有模型上限。
    for key in ("defaults", "mapping", "limits"):
        if key in payload:
            merged[key].update(payload[key])
    for key in ("excluded_models", "custom_models", "presets", "disabled_presets"):
        if key in payload:
            merged[key] = payload[key]
    raw_mapping = merged["mapping"]
    for field_key, label in (
        ("extra_whitelist_keys", "extra whitelist key"),
        ("forwarded_mcp_servers", "forwarded_mcp_servers entry"),
        ("native_passthrough_subagents", "native_passthrough_subagents entry"),
    ):
        for item_k in raw_mapping.get(field_key) or []:
            if not isinstance(item_k, str) or not EXTRA_KEY_RE.match(item_k.strip()):
                raise ValueError(f"Invalid {label}: {item_k!r}")

            if field_key == "extra_whitelist_keys" and not _valid_extra_key(item_k.strip()):
                raise ValueError(f"Reserved or invalid {label}: {item_k!r}")
    for key in _TIMEOUT_FIELDS:
        if type(raw_mapping[key]) is not int or not 0 <= raw_mapping[key] <= 86400:
            raise ValueError(f"'{key}' must be an integer between 0 and 86400.")

    normalized = _normalize_workbench_config(merged)
    caps = normalized["limits"]["model_concurrency_limits"]
    maximum = normalized["mapping"]["max_concurrent_runs"]
    if "model_concurrency_limits" in payload.get("limits", {}):
        if any(cap > maximum for cap in caps.values()):
            raise ValueError("'limits.model_concurrency_limits' cannot exceed 'mapping.max_concurrent_runs'.")
    elif "max_concurrent_runs" in payload.get("mapping", {}):
        # 只下调全局时，旧客户端无需重发模型表即可保存。
        normalized["limits"]["model_concurrency_limits"] = model_concurrency_limits(normalized)
    atomic_write_text(
        data_dir / _WORKBENCH_CONFIG_FILENAME,
        json.dumps(normalized, ensure_ascii=False, indent=2) + "\n",
    )
    return normalized

