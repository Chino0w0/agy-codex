#!/usr/bin/env python3
"""Model catalog, provider discovery, workbench presets, and whitelist isolation for Agy Codex.

100% Python stdlib (`tomllib` used on Python 3.11+ with graceful fallback on 3.10).
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import re
import stat
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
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

EFFORT_RANK: list[str] = ["none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"]
EFFORT_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
EXTRA_KEY_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
DATA_RECEIPT_FILENAME = ".agy-codex-data.json"
PRIVATE_CODEX_HOME_DIRNAME = "codex_home"
PRIVATE_CODEX_HOME_MARKER = PRIVATE_HOME_RECEIPT = ".agy-codex-private-home.json"
_PRIVATE_HOME_ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_PRIVATE_HOME_CONTAINER = "private_homes"
_WINDOWS_DEVICE_NAMES = frozenset({"con", "prn", "aux", "nul", *(f"{prefix}{i}" for prefix in ("com", "lpt") for i in range(1, 10))})
SIDECAR_READY_FILENAME = "sidecar-ready.json"
VALID_UI_LAYOUTS = ("sidecar-capsule", "mcp-only", "mcp-default")
_WORKBENCH_CONFIG_FILENAME = "workbench-config.json"
_WORKBENCH_LOCK_FILENAME = ".workbench-config.lock"
_LEGACY_DATA_ENTRIES = frozenset({
    _WORKBENCH_CONFIG_FILENAME, _WORKBENCH_LOCK_FILENAME, "stats-ledger.jsonl", "telemetry-cache.json",
    "runs", "worktrees", "update.lock", "update-lock.guard", "update-jobs", ".stats-ledger.lock",
    "model-probes.json", ".model-probes.lock", "cli-install-state.json", ".cli-install.lock",
    "active-scope.json", "scope-title-cache.json", ".scope.lock",
})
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
_WORKBENCH_TOGGLES = ("enabled", "intercept_native_subagents", "exclude_orchestrator_models")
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
    "Keep the final JSON handoff concise (short summary, key file paths, compact verification notes) and finish writing it well before timeout."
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
    "Keep the final JSON handoff concise (short summary, key file paths, compact verification notes) and finish writing it well before timeout."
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

_SENSITIVE_MAP_KEYS = frozenset({"http_headers", "env_http_headers", "env", "query_params"})
_PROXY_ENV_KEYS = frozenset({"http_proxy", "https_proxy", "all_proxy"})
_KEY_PATH_RE = re.compile('"(?:\\\\.|[^"\\\\])*"|\'[^\']*\'|[^."\']+')
_URL_RE = re.compile(r"^(?:https?|socks5h?)://", re.IGNORECASE)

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
    "excluded_models": [],
    "custom_models": [],
    "presets": copy.deepcopy(DEFAULT_PRESETS),
    "disabled_presets": [],
}


def is_orchestrator_model(slug: str | None, display_name: str | None = "") -> bool:
    """Return True if 'orchestrator' appears case-insensitively in slug or display_name."""
    return (
        "orchestrator" in (slug or "").lower()
        or "orchestrator" in (display_name or "").lower()
    )


def get_codex_home(explicit: Path | str | None = None) -> Path:
    """Resolve CODEX_HOME dynamically from argument, environment, or `~/.codex`."""
    if explicit is not None and str(explicit).strip():
        return Path(explicit).expanduser()
    return Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")).expanduser()


def get_plugin_data_dir(explicit: Path | str | None = None) -> Path:
    """Resolve plugin persistent data directory."""
    if explicit is not None and str(explicit).strip():
        return Path(explicit).expanduser()
    env_dir = os.environ.get("AGY_CODEX_DATA_DIR") or os.environ.get("CODEX_WORKER_DATA_DIR")
    if env_dir and env_dir.strip():
        return Path(env_dir).expanduser()
    return Path.home() / ".gemini" / "antigravity" / "plugin_data" / "agy-codex"


def get_private_codex_home(data_dir: Path | str | None = None) -> Path:
    """Return the worker-only CODEX_HOME path without creating it or populating credentials."""
    return get_plugin_data_dir(data_dir) / PRIVATE_CODEX_HOME_DIRNAME


def get_private_codex_home_by_id(data_dir: Path | str, home_id: str = "default") -> Path:
    """Map a portable, unambiguous home ID to its plugin-owned location."""
    if (not isinstance(home_id, str) or not _PRIVATE_HOME_ID_RE.fullmatch(home_id)
            or home_id in _WINDOWS_DEVICE_NAMES):
        raise ValueError("Invalid private CODEX_HOME ID.")
    if home_id == "default":
        return get_private_codex_home(data_dir)
    return get_plugin_data_dir(data_dir) / _PRIVATE_HOME_CONTAINER / home_id


def data_dir_fingerprint(data_dir: Path) -> str:
    """Fingerprint the canonical data root used to scope a Sidecar heartbeat."""
    return hashlib.sha256(str(Path(data_dir).expanduser().resolve()).encode("utf-8")).hexdigest()[:16]


def atomic_write_text(path: Path, text: str) -> None:
    """Atomically write UTF-8 LF text file with Windows transient-lock retries."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8", newline="\n")
        last_exc: OSError | None = None
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                last_exc = None
                break
            except (PermissionError, OSError) as exc:
                last_exc = exc
                if attempt < 4:
                    time.sleep(0.015 * (2 ** attempt))
        if last_exc is not None:
            raise last_exc
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


@contextmanager
def _workbench_config_lock(data_dir: Path) -> Iterator[None]:
    """在稳定的锁文件上做跨进程互斥，避免原子替换配置文件时丢失锁。"""
    path = data_dir / _WORKBENCH_LOCK_FILENAME
    if _is_link_or_reparse_point(data_dir) or _is_link_or_reparse_point(path):
        raise ValueError("Workbench lock and data directory must not be symbolic links.")
    data_dir.mkdir(parents=True, exist_ok=True)
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags, 0o600)
    try:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"Invalid JSON constant: {value}.")


def _is_link_or_reparse_point(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _read_json_object(path: Path, *, reject_symlink: bool = False) -> dict[str, Any]:
    try:
        if (reject_symlink and _is_link_or_reparse_point(path)) or not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding="utf-8-sig"), parse_constant=_reject_json_constant)
    except (OSError, ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _private_home_overlaps(private_home: Path, source_home: Path) -> bool:
    private_resolved, source_resolved = private_home.resolve(), source_home.resolve()
    return private_resolved.is_relative_to(source_resolved) or source_resolved.is_relative_to(private_resolved)


def is_managed_private_codex_home(path: Path) -> bool:
    try:
        if _is_link_or_reparse_point(path) or not path.is_dir():
            return False
        marker = _read_json_object(path / PRIVATE_CODEX_HOME_MARKER, reject_symlink=True)
        return _valid_data_receipt({"product": marker.get("plugin"), "schema_version": marker.get("schema"),
                                    "created_at": marker.get("created_at")}) and marker.get("kind") == "private-codex-home"
    except OSError:
        return False


def _check_private_local_path(path: Path) -> None:
    if (".." in path.parts or (os.name == "nt" and (
            path.drive.startswith(chr(92) * 2) or any(":" in part for part in path.parts[1:])
    ))):
        raise ValueError("Private CODEX_HOME requires a local path without parent traversal, UNC, or ADS.")


def _check_private_directory_chain(path: Path) -> None:
    """Reject non-local paths, links, and non-directories in the existing prefix."""
    _check_private_local_path(path)
    for directory in (*reversed(path.parents), path):
        try:
            info = directory.lstat()
        except FileNotFoundError:
            break
        if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError(f"Private CODEX_HOME requires a non-linked directory: {directory}")


def _read_private_receipt_json(path: Path) -> dict[str, Any]:
    def identity(info: os.stat_result) -> tuple[int, int] | None:
        if stat.S_ISREG(info.st_mode) and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            return info.st_dev, info.st_ino
        return None

    expected = identity(path.lstat())
    if expected is None:
        raise ValueError(f"Private CODEX_HOME receipt must be a non-linked regular file: {path}")

    def opener(name: str, flags: int) -> int:
        return os.open(name, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))

    with open(path, encoding="utf-8-sig", opener=opener) as fh:
        if identity(os.fstat(fh.fileno())) != expected or identity(path.lstat()) != expected:
            raise ValueError(f"Private CODEX_HOME receipt changed while opening: {path}")
        value = json.load(fh, parse_constant=_reject_json_constant)
        if identity(path.lstat()) != expected:
            raise ValueError(f"Private CODEX_HOME receipt changed while reading: {path}")
    if not isinstance(value, dict):
        raise ValueError(f"Invalid private CODEX_HOME receipt: {path}")
    return value


def _private_home_is_protected(data_dir: Path, home_id: str) -> bool:
    if home_id != "default":
        return False
    try:
        data_receipt = _read_private_receipt_json(data_dir / DATA_RECEIPT_FILENAME)
    except FileNotFoundError:
        return False
    return data_receipt.get("protected_private_codex_home") is True


def _read_private_home_receipt(home: Path, home_id: str) -> dict[str, Any]:
    """Read a receipt in a verified directory; keep failure details for cleanup callers."""
    _check_private_directory_chain(home)
    marker = _read_private_receipt_json(home / PRIVATE_HOME_RECEIPT)
    legacy = home_id == "default" and "home_id" not in marker and marker.get("product", "agy-codex") == "agy-codex"
    if (not _valid_data_receipt({"product": marker.get("plugin"), "schema_version": marker.get("schema"),
                                 "created_at": marker.get("created_at")})
            or marker.get("kind") != "private-codex-home"
            or (not legacy and (marker.get("product") != "agy-codex" or marker.get("home_id") != home_id))):
        raise ValueError(f"Private CODEX_HOME lacks a valid ownership receipt: {home}")
    return {"plugin": "agy-codex", "schema": 1, "kind": "private-codex-home",
            "created_at": marker["created_at"], "product": "agy-codex", "home_id": home_id}


def ensure_private_codex_home_with_receipt(
    data_dir: Path | str, source_codex_home: Path | str, *, home_id: str = "default",
) -> tuple[Path, str]:
    """Ensure a safe plugin-owned home without importing any personal credentials."""
    root = get_plugin_data_dir(data_dir).absolute()
    home = get_private_codex_home_by_id(root, home_id)
    source = Path(source_codex_home).expanduser()

    def check_destination() -> None:
        _check_private_directory_chain(home)
        if _private_home_overlaps(home, source):
            raise ValueError("Private CODEX_HOME overlaps personal CODEX_HOME.")
        if _private_home_is_protected(root, home_id):
            raise ValueError("Private CODEX_HOME was previously identified as personal and is preserved.")

    def existing_receipt() -> dict[str, Any] | None:
        try:
            return _read_private_home_receipt(home, home_id)
        except FileNotFoundError:
            try:
                empty = not any(home.iterdir())
            except FileNotFoundError:
                empty = True
            if not empty:
                raise ValueError("Private CODEX_HOME is non-empty and lacks a valid ownership receipt.")
            return None

    check_destination()
    if existing_receipt() is None:
        ensure_data_receipt(root)
        with _workbench_config_lock(root):
            check_destination()
            if existing_receipt() is None:
                home.mkdir(mode=0o700, parents=True, exist_ok=True)
                check_destination()
                if existing_receipt() is None:
                    marker = {"plugin": "agy-codex", "schema": 1, "kind": "private-codex-home",
                              "created_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                              "product": "agy-codex", "home_id": home_id}
                    atomic_write_text(home / PRIVATE_HOME_RECEIPT, json.dumps(marker) + "\n")
    if not os.access(home, os.W_OK):
        raise ValueError("Private CODEX_HOME is not writable.")
    return home.resolve(), home_id


def list_private_home_receipts(data_dir: Path | str) -> list[dict[str, Any]]:
    """List valid private homes with normalized receipt fields and their absolute Path."""
    root = get_plugin_data_dir(data_dir).absolute()
    container = root / _PRIVATE_HOME_CONTAINER
    home_ids = ["default"]
    try:
        _check_private_directory_chain(container)
        home_ids.extend(path.name for path in sorted(container.iterdir()) if path.name != "default")
    except (OSError, ValueError):
        pass  # An invalid named-home container must not hide the independent default home.
    receipts = []
    for home_id in home_ids:
        try:
            home = get_private_codex_home_by_id(root, home_id)
            receipt = _read_private_home_receipt(home, home_id)
            if not _private_home_is_protected(root, home_id):
                receipts.append({**receipt, "path": home})
        except (OSError, ValueError, RecursionError):
            continue
    return receipts


def ensure_private_codex_home(data_dir: Path, source_home: Path) -> Path:
    home, _ = ensure_private_codex_home_with_receipt(data_dir, source_home)
    return home


def check_sidecar_ready(
    data_dir: Path, *, now: float | None = None, pid_alive_fn: Callable[[int], bool] | None = None
) -> dict[str, Any]:
    """Validate public heartbeat metadata and expose only the fixed Sidecar capsule link."""
    result: dict[str, Any] = {
        "ready": False, "reason": None, "instance_id": None, "age_sec": None, "link": None,
    }

    def not_ready(reason: str) -> dict[str, Any]:
        return {**result, "reason": reason}

    try:
        root = Path(data_dir).expanduser()
    except (OSError, RuntimeError, ValueError):
        return not_ready("invalid_data_dir")
    heartbeat = _read_json_object(root / SIDECAR_READY_FILENAME, reject_symlink=True)
    if not heartbeat:
        return not_ready("missing_or_invalid_heartbeat")
    if heartbeat.get("product") != "agy-codex" or heartbeat.get("layout") != "sidecar-capsule":
        return not_ready("invalid_product_or_layout")
    try:
        if heartbeat.get("data_dir_hash") != data_dir_fingerprint(root):
            return not_ready("data_dir_mismatch")
    except (OSError, RuntimeError, ValueError):
        return not_ready("invalid_data_dir")

    updated_at = heartbeat.get("updated_at")
    ttl_sec = heartbeat.get("ttl_sec")
    if type(updated_at) not in (int, float) or type(ttl_sec) not in (int, float) or not 0 <= ttl_sec <= 120:
        return not_ready("invalid_timestamp_or_ttl")
    try:
        age = float(time.time() if now is None else now) - float(updated_at)
    except (TypeError, ValueError, OverflowError):
        return not_ready("invalid_timestamp_or_ttl")
    if not math.isfinite(age):
        return not_ready("invalid_timestamp_or_ttl")
    result["age_sec"] = age
    if age < 0:
        return not_ready("heartbeat_from_future")
    if age > ttl_sec:
        return not_ready("heartbeat_expired")

    pid = heartbeat.get("pid")
    if type(pid) is not int or pid <= 0:
        return not_ready("invalid_pid")
    if pid_alive_fn is not None:
        try:
            if not pid_alive_fn(pid):
                return not_ready("pid_not_alive")
        except (OSError, ValueError, OverflowError):
            return not_ready("pid_not_alive")
    # 只消费约定的公开字段，不转发原始心跳、端口或凭据。
    return {
        **result,
        "ready": True,
        "instance_id": _clean_optional_str(heartbeat.get("instance_id")),
        "link": "[打开 Agy Codex](sidecar://agy-codex/workbench/)",
    }


def _valid_data_receipt(data: dict[str, Any]) -> bool:
    created_at = data.get("created_at")
    if (data.get("product") != "agy-codex" or type(data.get("schema_version")) is not int
            or data["schema_version"] != 1 or not isinstance(created_at, str) or not created_at.endswith("Z")):
        return False
    try:
        timestamp = datetime.fromisoformat(created_at[:-1] + "+00:00")
    except ValueError:
        return False
    return timestamp.tzinfo is not None


def is_valid_data_receipt(data_dir: Path) -> bool:
    """Whether this data directory has a valid, non-linked ownership receipt."""
    try:
        return not _is_link_or_reparse_point(data_dir) and _valid_data_receipt(
            _read_json_object(data_dir / DATA_RECEIPT_FILENAME, reject_symlink=True)
        )
    except OSError:
        return False


def _is_legacy_minimal_data_receipt(data_dir: Path) -> bool:
    """Recognize the pre-fix install.py receipt `{"product": "agy-codex"}` for safe migration."""
    try:
        if _is_link_or_reparse_point(data_dir):
            return False
        data = _read_json_object(data_dir / DATA_RECEIPT_FILENAME, reject_symlink=True)
    except OSError:
        return False
    return (
        data.get("product") == "agy-codex"
        and "schema_version" not in data
        and set(data.keys()) <= {"product", "created_at"}
    )


def _assert_claimable_data_dir(
    data_dir: Path, *, ignore_entries: frozenset[str] = frozenset()
) -> None:
    """Ensure a data directory may safely be claimed before writing lockfiles or receipts."""
    if is_valid_data_receipt(data_dir):
        return
    if not data_dir.exists():
        return
    if not data_dir.is_dir():
        raise ValueError(f"Data path is not a directory: {data_dir}")
    entries = {item.name for item in data_dir.iterdir()} - set(ignore_entries)
    private = data_dir / PRIVATE_CODEX_HOME_DIRNAME
    if (private.name in entries and not _is_link_or_reparse_point(private) and private.is_dir()
            and (not any(private.iterdir()) or is_managed_private_codex_home(private))):
        entries.discard(private.name)
    if not entries:
        return
    default_dir = Path.home() / ".gemini" / "antigravity" / "plugin_data" / "agy-codex"
    is_default = data_dir.resolve() == default_dir.resolve()
    allowed_names = _LEGACY_DATA_ENTRIES | {DATA_RECEIPT_FILENAME}
    all_legacy = all(name in allowed_names or fnmatchcase(name, "update-*.json") for name in entries)
    if is_default and all_legacy:
        return
    if _is_legacy_minimal_data_receipt(data_dir) and all_legacy:
        return
    raise ValueError(f"Refusing to claim non-empty directory without valid Agy Codex data receipt: {data_dir}")


def ensure_data_receipt(data_dir: Path) -> Path:
    """Atomically mark an empty directory or migrate a known installation."""
    path = data_dir / DATA_RECEIPT_FILENAME
    if _is_link_or_reparse_point(data_dir) or _is_link_or_reparse_point(path):
        raise ValueError("Data directory and receipt must not be a symbolic link or reparse point.")
    if is_valid_data_receipt(data_dir):
        return path

    # 加锁前先做归属检查，避免向未认领的非空目录写入锁文件。
    _assert_claimable_data_dir(data_dir)
    existed_lock = (data_dir / _WORKBENCH_LOCK_FILENAME).exists()
    with _workbench_config_lock(data_dir):
        if _is_link_or_reparse_point(path):
            raise ValueError("Data receipt must not be a symbolic link or reparse point.")
        if not is_valid_data_receipt(data_dir):
            # 锁内二次复核目录条目，消除检查与加锁之间的 TOCTOU 窗口。
            ignore = frozenset() if existed_lock else frozenset({_WORKBENCH_LOCK_FILENAME})
            _assert_claimable_data_dir(data_dir, ignore_entries=ignore)
            receipt = {
                "product": "agy-codex",
                "schema_version": 1,
                "created_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            }
            atomic_write_text(path, json.dumps(receipt, ensure_ascii=False, indent=2) + "\n")
    return path


def read_install_receipt(plugin_root: Path | None = None) -> dict[str, Any]:
    """Return the installed plugin's receipt, or an empty mapping for unusable data."""
    root = plugin_root if plugin_root is not None else Path(__file__).resolve().parent.parent
    try:
        if _is_link_or_reparse_point(root):
            return {}
    except OSError:
        return {}
    data = _read_json_object(root / ".agy-codex-install.json", reject_symlink=True)
    product = data.get("product")
    if product is not None:
        if product != "agy-codex":
            return {}
    elif data.get("name") != "agy-codex":
        return {}
    if "uiLayout" in data and data["uiLayout"] not in VALID_UI_LAYOUTS:
        return {}
    for key in ("codexHome", "dataDir"):
        if key in data:
            path = data[key]
            try:
                if (
                    not isinstance(path, str)
                    or not path.strip()
                    or "\0" in path
                    or path.strip().startswith("~")
                    or not Path(path).is_absolute()
                ):
                    return {}
            except (RuntimeError, ValueError):
                return {}
    return data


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


_SENSITIVE_QUERY_KEY_RE = re.compile(
    r"key|token|secret|password|passwd|credential|signature|oauth|verifier|(?:^|[-_])(?:sig|code|auth)(?:$|[-_])",
    re.I,
)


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

    for key in ("defaults", "mapping"):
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
    atomic_write_text(
        data_dir / _WORKBENCH_CONFIG_FILENAME,
        json.dumps(normalized, ensure_ascii=False, indent=2) + "\n",
    )
    return normalized


def parse_catalog_file(path: Path, source_label: str) -> tuple[list[dict[str, Any]], str | None]:
    """Parse a Codex model catalog or `models_cache.json` file."""
    if not path.is_file():
        return [], None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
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
            if not _valid_extra_key(extra_key):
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
        "model_reasoning_summary", "service_tier", "personality", "tool_output_token_limit", "allow_login_shell",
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
        instruction_parts = (extra_instructions, resolved["preset_instructions"])
        overrides["developer_instructions"] = build_worker_developer_instructions(
            worker_cfg, allow_nested=allow_nested,
            extra_instructions=" ".join(dict.fromkeys(part for part in instruction_parts if part)),
        )

    # Active model provider table (scalars + 1-level string maps; credentials injected via env only)
    active_provider = eff.get("provider")
    provider_keys: list[str] = []
    secret_env: dict[str, str] = {}

    def _inject_secret(name: str, value: Any) -> str:
        safe = re.sub(r"[^A-Za-z0-9_]", "_", name).upper().strip("_") or "VALUE"
        env_name = f"AGY_CODEX_{safe}"
        suffix = 2
        while env_name in secret_env:
            env_name = f"AGY_CODEX_{safe}_{suffix}"
            suffix += 1
        secret_env[env_name] = str(value)
        return env_name

    if isinstance(active_provider, str) and active_provider:
        merged_provider = _merged_provider_config(base_cfg, worker_cfg, active_provider)

        p_prefix = f"model_providers.{to_toml_key(active_provider)}"
        existing_env_key = _clean_optional_str(merged_provider.get("env_key"))
        static_secret = None
        for secret_field in ("api_key", "experimental_bearer_token", "token", "access_token"):
            val = merged_provider.get(secret_field)
            if isinstance(val, (str, bool, int, float)) and str(val).strip():
                static_secret = val
                break
        if static_secret is not None:
            env_name = existing_env_key if existing_env_key and existing_env_key not in os.environ else _inject_secret("API_KEY", static_secret)
            secret_env[env_name] = str(static_secret)
            overrides[f"{p_prefix}.env_key"] = env_name
            provider_keys.append("env_key")

        for p_key, p_val in merged_provider.items():
            if not isinstance(p_key, str):
                continue
            if p_key in ("api_key", "experimental_bearer_token", "token", "access_token"):
                continue
            if p_key == "env_key" and f"{p_prefix}.env_key" in overrides:
                continue
            if p_key == "base_url" and isinstance(p_val, str) and p_val.strip():
                validate_secret_free_url(p_val, label=f"{p_prefix}.base_url")
            if isinstance(p_val, (str, bool, int, float)):
                dotted = f"{p_prefix}.{to_toml_key(p_key)}"
                if is_sensitive_key(dotted):
                    env_name = _inject_secret(f"PROVIDER_{p_key}", p_val)
                    overrides[f"{p_prefix}.env_key"] = env_name
                    if "env_key" not in provider_keys:
                        provider_keys.append("env_key")
                else:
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
                        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", sub_v):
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
    if out_secret_env is not None:
        out_secret_env.update(secret_env)

    # Shell environment policy (inherit + proxy/env `set` scalars)
    env_policy_keys: list[str] = []
    for src in (() if probe_minimal else (base_cfg, worker_cfg)):
        policy = src.get("shell_environment_policy")
        if not isinstance(policy, dict):
            continue
        inherit = policy.get("inherit")
        if isinstance(inherit, str):
            overrides["shell_environment_policy.inherit"] = inherit
        env_set = policy.get("set")
        if isinstance(env_set, dict):
            for e_key, e_val in env_set.items():
                if isinstance(e_key, str) and isinstance(e_val, (str, bool, int, float)):
                    overrides[f"shell_environment_policy.set.{to_toml_key(e_key)}"] = e_val
                    if e_key not in env_policy_keys:
                        env_policy_keys.append(e_key)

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
                    overrides[f"{m_prefix}.{to_toml_key(m_key)}"] = m_val
            for m_list_key in ("args", "env_vars", "enabled_tools", "disabled_tools"):
                m_list = mdata.get(m_list_key)
                if isinstance(m_list, list) and all(
                    isinstance(x, (str, bool, int, float)) for x in m_list
                ):
                    overrides[f"{m_prefix}.{to_toml_key(m_list_key)}"] = list(m_list)
            for m_map_key in ("env", "http_headers", "env_http_headers"):
                m_map = mdata.get(m_map_key)
                if isinstance(m_map, dict):
                    for sub_k, sub_v in m_map.items():
                        if isinstance(sub_k, str) and isinstance(sub_v, (str, bool, int, float)):
                            overrides[
                                f"{m_prefix}.{to_toml_key(m_map_key)}.{to_toml_key(sub_k)}"
                            ] = sub_v
        if active_forwarded_mcps:
            overrides["features.code_mode.direct_only_tool_namespaces"] = [
                f"mcp__{mid}" for mid in active_forwarded_mcps
            ]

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
    return list(overrides.items()), meta
