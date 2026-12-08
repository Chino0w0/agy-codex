#!/usr/bin/env python3
"""Antigravity lifecycle routing hook for Agy Codex (`SessionStart` / `PreToolUse`).

Reads workbench configuration (`enabled`, `intercept_native_subagents`,
`exclude_orchestrator_models`, `native_passthrough_subagents`) and checks fast local
Codex CLI readiness (zero subprocess calls) so general subagent delegations
default to `agy-codex` MCP when enabled and fail open to native Antigravity
subagents when disabled, overridden by the user, or not yet configured.
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import codex_catalog  # noqa: E402
import codex_run  # noqa: E402
import codex_scope  # noqa: E402

BUILTIN_PASSTHROUGH_SUBAGENTS: frozenset[str] = frozenset(
    {
        "browser",
        "image-generator",
        "flutter_a11y_agent",
        "bundle-scrubber",
        "session-analyst",
    }
)

# 未知类型可能是用户安装的原生子代理，只有确认的通用编码/调研/审查类型才接管。
_GENERAL_SUBAGENTS = frozenset(
    {
        "self",
        "general",
        "research",
        "implementer",
        "implementer-flash",
        "implementer-pro",
        "code-reviewer",
        "spec-reviewer",
        "final-reviewer",
        "re-reviewer",
    }
)
_ACCOUNT_DEFAULT_MODEL = "Codex 账号默认模型（实际身份以运行观测为准）"
_DELEGATION_RULE = (
    "主 Agent 抓规划验收；除极小改动或专有代理外，编码/重构/排障/审查/调研/并行优先主动派给 `agy-codex`，勿包办。"
)
_SKILL_POINTER = (
    "未读对应 Skill 先读 `codex-dispatch`/`codex-parallel-worktree`/`codex-second-opinion`。"
)

_NATIVE_TARGET = r"(?:(?:(?:the\s+)?Antigravity\s+)?native\s+subagents?|invoke_subagent)\b"
_CHINESE_NATIVE_TARGET = r"(?:Antigravity\s*)?原生(?:子代理|子\s*agent|agent)?"
USER_NATIVE_OVERRIDE_RE = re.compile(
    # 先吞掉否定指令，避免其中的肯定子串作为单独指令命中。
    r"\b(?:do\s+not|don['’]t|not|never)\s+(?:use|call|invoke|choose)\s+" + _NATIVE_TARGET
    + r"|(?:不要|别|勿|不|禁止)\s*(?:使用|用|调用|选择)\s*" + _CHINESE_NATIVE_TARGET
    + r"|(?P<override>"
    + r"(?:不|别|勿|不要|停止|关闭|禁用|暂停)\s*(?:使用|用)?\s*codex\b"
    + r"|(?:使用|用|调用)\s*" + _CHINESE_NATIVE_TARGET
    + r"|\b(?:use|call|invoke|choose)\s+" + _NATIVE_TARGET
    + r"|\b(?:bypass|without)\s+codex\b)",
    re.IGNORECASE,
)


def _first_env_path(*names: str) -> str | None:
    for name in names:
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return None


def resolve_hook_data_dir(install_receipt: dict[str, Any] | None = None) -> Path:
    """Resolve persistent data from the environment, installation receipt, or defaults."""
    value = _first_env_path("PLUGIN_DATA", "AGY_CODEX_DATA_DIR", "CODEX_WORKER_DATA_DIR")
    if value:
        return Path(value).expanduser()
    receipt = install_receipt if install_receipt is not None else codex_catalog.read_install_receipt()
    return codex_catalog.get_plugin_data_dir(receipt.get("dataDir"))


def _data_dir_writable(data_dir: Path) -> bool:
    """Probe real write access without leaving a file or creating the data directory."""
    try:
        probe_dir = data_dir
        if probe_dir.is_symlink():
            return False
        while not probe_dir.exists():
            if probe_dir.is_symlink() or probe_dir.parent == probe_dir:
                return False
            probe_dir = probe_dir.parent
        if not probe_dir.is_dir():
            return False
        with tempfile.TemporaryFile(dir=probe_dir):
            return True
    except (OSError, ValueError):
        return False


def _inspect_codex_readiness(
    codex_home: Path,
    data_dir: Path,
    workbench_config: dict[str, Any] | None,
) -> tuple[dict[str, Any] | None, str | None]:
    wb_cfg = workbench_config if workbench_config is not None else codex_catalog.load_workbench_config(data_dir)
    if wb_cfg.get("_config_error"):
        return None, "工作台配置损坏或无法读取"
    if not _data_dir_writable(data_dir):
        return None, "工作台数据目录不可写"
    try:
        codex_run.find_codex_bin()
    except OSError:
        return None, "无法确认本地 codex CLI 可执行文件"

    try:
        resolved = codex_catalog.resolve_effective_run_config(codex_home, data_dir, workbench_config=wb_cfg)
        if resolved["default_model_blocked"]:
            return None, "所有已配置的默认模型均被排除"
        auth = codex_catalog.check_active_provider_auth(codex_home, data_dir, cfg=resolved)
    except (OSError, RuntimeError, ValueError):
        return None, "无法解析 Codex 默认配置"
    if not auth["ok"]:
        return None, "尚未确认活动 Provider 的 Codex 登录凭据或免认证配置"
    return resolved, None


def check_codex_readiness(
    codex_home: Path,
    data_dir: Path,
    *,
    workbench_config: dict[str, Any] | None = None,
) -> tuple[bool, str | None, str | None]:
    """Check binary, credentials, and compliant defaults without spawning processes."""
    resolved, reason = _inspect_codex_readiness(codex_home, data_dir, workbench_config)
    return resolved is not None, reason, resolved["effective"]["model"] if resolved else None


def _sync_scope_from_payload(payload: dict[str, Any], data_dir: Path, *, resolve_remote_title: bool = False) -> None:
    """Best-effort synchronization of the active Antigravity conversation scope."""
    try:
        conversation_id = payload.get("conversationId")
        workspace_paths = payload.get("workspacePaths")
        fallback = None
        if isinstance(workspace_paths, list) and workspace_paths:
            first = workspace_paths[0]
            if isinstance(first, str) and first.strip():
                fallback = Path(first).name or None
        if conversation_id and _data_dir_writable(data_dir):
            codex_scope.record_active_scope(
                data_dir, str(conversation_id),
                payload.get("conversationTitle") if isinstance(payload.get("conversationTitle"), str) else None,
                resolve_remote_title=resolve_remote_title,
                fallback_workspace=fallback,
            )
    except Exception:
        pass


def handle_pre_invocation(payload: dict[str, Any], data_dir: Path) -> dict[str, Any]:
    _sync_scope_from_payload(payload, data_dir, resolve_remote_title=True)
    return {}


def handle_session_start(
    payload: dict[str, Any],
    codex_home: Path,
    data_dir: Path,
) -> dict[str, Any]:
    """Build SessionStart systemMessage reflecting current live switch and readiness."""
    _sync_scope_from_payload(payload, data_dir, resolve_remote_title=True)
    wb_cfg = codex_catalog.load_workbench_config(data_dir)
    if not wb_cfg.get("enabled", True):
        return {
            "injectSteps": [
                {
                    "systemMessage": {
                        "systemMessage": (
                            ("[Agy Codex 路由状态] 工作台配置损坏或无法读取，已暂停 Codex 联动。"
                             if wb_cfg.get("_config_error") else
                             "[Agy Codex 路由状态] Codex 联动开关当前为关闭 (enabled=false)。")
                            + "请直接使用 Antigravity 原生子代理 (invoke_subagent) 执行子任务。"
                        )
                    }
                }
            ]
        }

    resolved, reason = _inspect_codex_readiness(codex_home, data_dir, wb_cfg)
    if resolved is None:
        return {
            "injectSteps": [
                {
                    "systemMessage": {
                        "systemMessage": (
                            f"[Agy Codex 就绪提醒] {reason}。问题解决前，通用子任务已自动放行 "
                            "Antigravity 原生子代理 (invoke_subagent)，不阻塞正常使用。"
                        )
                    }
                }
            ]
        }

    sidecar_ready = bool(codex_catalog.check_sidecar_ready(data_dir, pid_alive_fn=codex_run.is_pid_alive).get("ready"))
    sidecar_hint = (" sidecar_ready=true（每次准备派发 start_codex_task 时，同轮进度说明末尾附独立一行 [Open Agy Codex](sidecar://agy-codex/workbench/)）。" if sidecar_ready else "")
    intercept = bool(wb_cfg.get("intercept_native_subagents", True))
    if not intercept:
        return {
            "injectSteps": [
                {
                    "systemMessage": {
                        "systemMessage": (
                            "[Agy Codex 路由状态] enabled=true, intercept_native_subagents=false（按需模式）："
                            "仅在用户显式指定 Codex 时走 `agy-codex` MCP，否则直接走原生 `invoke_subagent`."
                            + sidecar_hint + _SKILL_POINTER
                        )
                    }
                }
            ]
        }

    max_conc = int((wb_cfg.get("mapping") or {}).get("max_concurrent_runs", 5))
    default_model = resolved["effective"]["model"]
    if default_model:
        model_hint = (
            f"default_model=`{default_model}`，max_concurrent_runs={max_conc}（直派，免先调 `list_codex_models`）。"
        )
    elif not resolved["models"]:
        model_hint = (
            f"本地模型目录为空，max_concurrent_runs={max_conc}，省略 `model` 直接派发，使用{_ACCOUNT_DEFAULT_MODEL}。"
        )
    else:
        model_hint = (
            f"尚未绑定合规默认模型，max_concurrent_runs={max_conc}，首次委派前先调 `list_codex_models` 供用户选定。"
        )

    return {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": (
                        "[Agy Codex 默认路由已激活] enabled=true, intercept_native_subagents=true；"
                        + model_hint + sidecar_hint + _DELEGATION_RULE + _SKILL_POINTER
                    )
                }
            }
        ]
    }


def _parse_tool_args(raw_args: Any) -> dict[str, Any]:
    if isinstance(raw_args, dict):
        return raw_args
    if isinstance(raw_args, str) and raw_args.strip():
        try:
            parsed = json.loads(raw_args)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}
    return {}


def _subagent_types(args: dict[str, Any]) -> list[str]:
    batches = [args[key] for key in ("Subagents", "subagents") if key in args]
    items = [args]
    if batches:
        if len(batches) != 1 or not isinstance(batches[0], list) or not batches[0]:
            return []
        items = batches[0]
    types: list[str] = []
    for item in items:
        if not isinstance(item, dict):
            return []
        names = [item[key] for key in ("TypeName", "typeName", "type_name") if key in item]
        if not names or any(not isinstance(name, str) or not name.strip() for name in names):
            return []
        normalized = {name.strip().lower() for name in names}
        if len(normalized) != 1:
            return []
        types.append(normalized.pop())
    return types


def handle_pre_tool_use(
    payload: dict[str, Any],
    codex_home: Path,
    data_dir: Path,
) -> dict[str, Any]:
    """Intercept general `invoke_subagent` calls when Codex default routing is active."""
    _sync_scope_from_payload(payload, data_dir, resolve_remote_title=True)
    tool_call = payload.get("toolCall")
    if not isinstance(tool_call, dict):
        return {"decision": "allow"}

    tool_name = str(tool_call.get("name") or "").strip().lower()
    if tool_name not in ("invoke_subagent", "subagent"):
        return {"decision": "allow"}

    wb_cfg = codex_catalog.load_workbench_config(data_dir)
    if wb_cfg.get("_config_error") or not wb_cfg.get("enabled", True):
        return {"decision": "allow"}
    if not wb_cfg.get("intercept_native_subagents", True):
        return {"decision": "allow"}

    args = _parse_tool_args(tool_call.get("args"))
    types = _subagent_types(args)

    extra_passthrough = {
        str(x).strip().lower()
        for x in ((wb_cfg.get("mapping") or {}).get("native_passthrough_subagents") or [])
        if str(x).strip()
    }
    passthrough = BUILTIN_PASSTHROUGH_SUBAGENTS | extra_passthrough
    if not types or any(name in passthrough or name not in _GENERAL_SUBAGENTS for name in types):
        return {"decision": "allow"}

    last_user_input = str(payload.get("lastUserInput") or "")
    if any(match.group("override") for match in USER_NATIVE_OVERRIDE_RE.finditer(last_user_input)):
        return {"decision": "allow"}

    resolved, _ = _inspect_codex_readiness(codex_home, data_dir, wb_cfg)
    if resolved is None:
        return {"decision": "allow"}

    default_model = resolved["effective"]["model"]
    if default_model:
        model_guidance = f"当前合规默认模型: `{default_model}`，可直接派发无需再问"
    elif not resolved["models"]:
        model_guidance = f"省略 `model` 直接派发，使用{_ACCOUNT_DEFAULT_MODEL}"
    else:
        model_guidance = "若未选定模型，请先调用 `list_codex_models` 供用户选定"

    sub_label = "、".join(f"`{name}`" for name in dict.fromkeys(types))
    return {
        "decision": "deny",
        "reason": (
            f"当前「Codex 联动」已开启，通用子代理 {sub_label} 已由 Agy Codex 默认接管（{model_guidance}）。"
            f"{_SKILL_POINTER}随后改用 `agy-codex` MCP 的 `start_codex_task` 派发，验收归档时调用 `close_codex_task`。"
            "若用户需要改回原生子代理，可在工作台顶部随时关闭「Codex 联动」开关。"
        ),
    }


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    cli_event = args[0] if args else ""

    for stream in (sys.stdin, sys.stdout):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass

    event_name = cli_event
    try:
        raw_stdin = sys.stdin.read()
        payload = json.loads(raw_stdin) if raw_stdin and raw_stdin.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
        if not event_name:
            event_name = str(payload.get("hookEventName") or "")

        env_home = _first_env_path("CODEX_HOME")
        receipt = {}
        if not env_home or not _first_env_path("PLUGIN_DATA", "AGY_CODEX_DATA_DIR", "CODEX_WORKER_DATA_DIR"):
            receipt = codex_catalog.read_install_receipt()
        codex_home = codex_catalog.get_codex_home(env_home or receipt.get("codexHome") or Path.home() / ".codex")
        data_dir = resolve_hook_data_dir(receipt)

        if event_name == "PreInvocation":
            result = handle_pre_invocation(payload, data_dir)
        elif event_name == "PreToolUse":
            result = handle_pre_tool_use(payload, codex_home, data_dir)
        elif event_name == "SessionStart":
            result = handle_session_start(payload, codex_home, data_dir)
        else:
            result = {}
    except Exception:
        result = {"decision": "allow"} if event_name == "PreToolUse" else {}

    sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
