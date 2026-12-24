#!/usr/bin/env python3
"""Antigravity lifecycle routing hook for Agy Codex (`SessionStart`, `PreInvocation`, `PreToolUse`, `Stop`).

Reads workbench configuration (`enabled`, `stop_guard`, `intercept_native_subagents`,
`exclude_orchestrator_models`, `native_passthrough_subagents`) and checks fast local
Codex CLI readiness (zero subprocess calls) so general subagent delegations
default to `agy-codex` MCP when enabled and fail open to native Antigravity
subagents when disabled, overridden by the user, or not yet configured.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import codex_catalog  # noqa: E402
import codex_run  # noqa: E402
import codex_scope  # noqa: E402
import codex_storage  # noqa: E402
from codex_briefs import _brief, format_model_limits  # noqa: E402
from codex_workbench_config import model_concurrency_limits  # noqa: E402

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
_CHINESE_NATIVE_TARGET = r"(?:Antigravity\s*)?原生\s*(?:子代理|子\s*agent|agent|代理)"
USER_NATIVE_OVERRIDE_RE = re.compile(
    # 先吞掉否定指令，避免其中的肯定子串作为单独指令命中。
    r"\b(?:do\s+not|don['’]t|not|never)\s+(?:use|call|invoke|choose)\s+" + _NATIVE_TARGET
    + r"|(?:不要|别|勿|不|禁止)\s*(?:使用|用|调用|选择)\s*" + _CHINESE_NATIVE_TARGET
    + r"|(?P<override>"
    + r"(?:不|别|勿|不要|停止|关闭|禁用|暂停)\s*(?:使用|用)?\s*codex(?![A-Za-z0-9_])"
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


def resolve_hook_data_dir(install_receipt: dict[str, Any] | None = None, *, explicit=None) -> Path:
    return codex_storage.bound_data_dir(explicit, receipt=install_receipt)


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


def _sidecar_readiness(data_dir: Path) -> dict[str, Any]:
    try:
        if codex_catalog.read_install_receipt().get("uiLayout") == "mcp-only":
            return {}
        sidecar = codex_catalog.check_sidecar_ready(data_dir, pid_alive_fn=codex_run.is_pid_alive)
        if isinstance(sidecar, dict) and sidecar.get("ready") is True:
            return sidecar
    except Exception:
        pass  # 可选诊断不可用时沿用原有路由策略。
    return {}


def _inspect_codex_readiness(
    codex_home: Path,
    data_dir: Path,
    workbench_config: dict[str, Any] | None,
    *, sidecar: dict[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    wb_cfg = workbench_config if workbench_config is not None else codex_catalog.load_workbench_config(data_dir)
    if wb_cfg.get("_config_error"):
        return None, "工作台配置损坏或无法读取"
    if not _data_dir_writable(data_dir):
        return None, "工作台数据目录不可写"
    if sidecar is None:
        sidecar = _sidecar_readiness(data_dir)
    host_status = codex_storage.validated_host_mcp_status(sidecar.get("host_mcp_status"))
    if host_status is not None and host_status["ready"] is False:
        status = host_status["status"]
        if status == "MCP_SERVER_STATUS_DISABLED_BY_ADMIN":
            return None, "agy-codex MCP 未拉起或已被禁用（MCP_SERVER_STATUS_DISABLED_BY_ADMIN），当前无法派发 Codex，本轮先回退原生子代理；若用户未主动禁用，多为启动时未完成加载，可提示用户重启 Antigravity 恢复"
        return None, f"agy-codex MCP 当前未连接（{status}），当前无法派发 Codex，本轮先回退原生子代理；可提示用户刷新 MCP 或重启 Antigravity 恢复"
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


def _sync_scope_from_payload(
    payload: dict[str, Any], data_dir: Path, *, only_if_changed: bool = False,
) -> None:
    """Best-effort synchronization of the active Antigravity conversation scope."""
    try:
        thread = codex_scope._valid_conversation_id(payload.get("conversationId"))
        cid = codex_scope._valid_conversation_id(payload.get("rootConversationId")) or thread
        if not cid or not codex_storage.is_valid_data_receipt(data_dir):
            return
        workspace_paths = payload.get("workspacePaths")
        fallback = None
        if isinstance(workspace_paths, list) and workspace_paths:
            first = workspace_paths[0]
            if isinstance(first, str) and first.strip():
                fallback = Path(first).name or None
        field = "rootConversationTitle" if thread and thread != cid else "conversationTitle"
        title = codex_scope.clean_scope_title(payload.get(field))
        workspace = codex_scope.clean_scope_title(fallback)
        if only_if_changed:
            meta = codex_scope.read_active_scope_meta(data_dir)
            if cid == meta["conversation_id"] and (thread or cid) == (meta.get("thread_session_id") or cid):
                # 同会话缺省字段沿用旧值，宿主缓存标题优先级与 record_active_scope 一致。
                cached = codex_scope.read_cached_titles(data_dir).get(cid)
                effective_title = cached or title or meta["conversation_title"] or workspace
                if (effective_title == meta["conversation_title"]
                        and (workspace or meta["workspace"]) == meta["workspace"]):
                    return
        if _data_dir_writable(data_dir):
            codex_scope.record_active_scope(
                data_dir, cid, title, resolve_remote_title=True, fallback_workspace=workspace, thread_session_id=thread,
            )
    except Exception:
        pass


def handle_pre_invocation(payload: dict[str, Any], data_dir: Path) -> dict[str, Any]:
    if payload.get("invocationNum") in (0, None):
        _sync_scope_from_payload(payload, data_dir, only_if_changed=True)
    return {}


def _session_model_limits(wb_cfg: dict[str, Any], data_dir: Path, default_model: str | None) -> str:
    limits = model_concurrency_limits(wb_cfg)
    if not limits:
        return ""
    from run_capacity import disk_active_models, model_key, model_usage

    # 同步 Hook 只读一次磁盘快照，绝不启动或连接 Broker；读取失败也不能中断路由。
    try:
        active = disk_active_models(data_dir)
        usage = {slug: len(model_usage(active, slug)) for slug in limits}
    except (OSError, ValueError, RuntimeError):
        usage = {}
    default_key = model_key(default_model)
    ordered = sorted(limits, key=lambda slug: (model_key(slug) != default_key, -usage.get(slug, 0)))
    summary = format_model_limits({slug: limits[slug] for slug in ordered}, usage)
    return f" {summary}。"


def handle_session_start(
    payload: dict[str, Any],
    codex_home: Path,
    data_dir: Path,
) -> dict[str, Any]:
    """Build SessionStart systemMessage reflecting current live switch and readiness."""
    _sync_scope_from_payload(payload, data_dir)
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

    sidecar = _sidecar_readiness(data_dir)
    resolved, reason = _inspect_codex_readiness(codex_home, data_dir, wb_cfg, sidecar=sidecar)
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

    sidecar_ready = sidecar.get("ready") is True
    sidecar_hint = (" sidecar_ready=true（派发后仅在最终答复末尾独立一行附一次 [Open Agy Codex](sidecar://agy-codex/workbench/)）。" if sidecar_ready else "")
    default_model = resolved["effective"]["model"]
    limit_hint = _session_model_limits(wb_cfg, data_dir, default_model)
    intercept = bool(wb_cfg.get("intercept_native_subagents", True))
    if not intercept:
        return {
            "injectSteps": [
                {
                    "systemMessage": {
                        "systemMessage": (
                            "[Agy Codex 路由状态] enabled=true, intercept_native_subagents=false（按需模式）："
                            "仅在用户显式指定 Codex 时走 `agy-codex` MCP，否则直接走原生 `invoke_subagent`."
                            + limit_hint + sidecar_hint + _SKILL_POINTER
                        )
                    }
                }
            ]
        }

    max_conc = int((wb_cfg.get("mapping") or {}).get("max_concurrent_runs", 5))
    if default_model:
        direct = "" if limit_hint else "（直派，免先调 `list_codex_models`）"
        model_hint = f"default_model=`{_brief(default_model)}`，max_concurrent_runs={max_conc}{direct}。"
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
                        + model_hint + limit_hint + sidecar_hint + _DELEGATION_RULE + _SKILL_POINTER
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
    _sync_scope_from_payload(payload, data_dir)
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
        model_guidance = f"当前合规默认模型: `{_brief(default_model)}`，可直接派发无需再问"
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


_STOP_INTENT = re.compile(
    r"停|先别|取消|暂缓|中止|/compact\b|\b(?:stop|pause|cancel|abort|halt)\b", re.IGNORECASE | re.ASCII,
)
_TRANSCRIPT_TAIL = 256 * 1024
_START_RECEIPT = re.compile(r"^Started Codex task: ([A-Za-z0-9][A-Za-z0-9._-]{0,127})(?=\s|$)")


def _transcript_starts(path: Path, conversation_id: str) -> set[str]:
    """只认宿主 JSONL 工具返回中的启动回执，不搜索用户输入、模型回复或工具参数。"""
    if not path.is_absolute():
        return set()
    expected = codex_catalog.verify_non_link_regular_file(path)
    with path.open("rb") as stream:
        actual = os.fstat(stream.fileno())
        if not os.path.samestat(expected, actual):
            return set()
        start = max(0, actual.st_size - _TRANSCRIPT_TAIL)
        stream.seek(start)
        tail = stream.read(_TRANSCRIPT_TAIL)
    if start:
        # 开头可能正好截在一条 JSON 或多字节字符中间，保守丢弃这个残片。
        tail = tail.partition(b"\n")[2]
    starts: set[str] = set()
    for line in tail.splitlines():
        if not line.strip():
            continue
        step = json.loads(line, parse_constant=codex_catalog._reject_json_constant)
        if not isinstance(step, dict):
            raise ValueError("Invalid transcript step")
        if any(step.get(key, conversation_id) != conversation_id for key in ("conversationId", "conversation_id")):
            continue
        role = str(step.get("role") or "").lower()
        kind = str(step.get("type") or step.get("step_type") or step.get("stepType") or "").upper()
        kind = kind.removeprefix("CORTEX_STEP_TYPE_")
        if role not in ("", "tool") or not (
            kind in ("TOOL_RESULT", "TOOL_RESPONSE", "TOOL_OUTPUT", "MCP_TOOL", "MCP_TOOL_RESULT", "MCP_TOOL_RESPONSE")
            or (role == "tool" and kind in ("", "MESSAGE", "TOOL"))
        ):
            continue
        name = step.get("tool_name") or step.get("toolName") or step.get("name")
        if name and not re.search(r"(?:^|[_.:/-])(?:start|reply)_codex_task$", str(name)):
            continue
        body = step.get("content") or step.get("result") or step.get("output") or step.get("text")
        if isinstance(body, dict):
            body = body.get("content") or body.get("text")
        for block in body if isinstance(body, list) else [body]:
            text = block.get("text") if isinstance(block, dict) else block
            if isinstance(text, str) and (match := _START_RECEIPT.match(text.lstrip())):
                starts.add(match[1])
                break
    return starts


def _stop_json(path: Path) -> dict[str, Any]:
    # 不能把损坏的归属或限次记录当作空字典，否则可能误拦，或再次要求继续。
    raw = codex_catalog.read_regular_file_bytes(path)
    value = json.loads(raw, parse_constant=codex_catalog._reject_json_constant)
    if not isinstance(value, dict):
        raise ValueError("Invalid Stop guard data")
    return value


def _stop_run_ids(payload: dict[str, Any], data_dir: Path, deadline: float) -> list[str]:
    from codex_recovery import TERMINAL_RUN_STATUSES
    from codex_retention import verified_run_directory

    conversation = payload["conversationId"]
    groups = _stop_json(data_dir / "thread-groups.json")

    # 只从可信归属或本次宿主回执选择 head，绝不用全局 scope 或未筛选的运行列表。
    def eligible(group: dict[str, Any]) -> bool:
        return (not group.get("closed") and group.get("origin") != "user"
                and group.get("status") not in TERMINAL_RUN_STATUSES)

    candidates = [
        (gid, group) for gid, group in groups.items()
        if group.get("trusted_owner_session_id") == conversation and eligible(group)
    ]
    transcript = payload.get("transcriptPath")
    if (not candidates and not os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()
            and isinstance(transcript, str) and transcript.strip()
            and any(g.get("trusted_owner_session_id") in (None, "") and eligible(g) for g in groups.values())):
        started = _transcript_starts(Path(transcript), conversation)
        candidates = [
            (gid, group) for gid, group in groups.items()
            if group.get("trusted_owner_session_id") in (None, "") and group.get("head_run_id") in started
            and eligible(group)
        ]
    active = set()
    for group_id, group in candidates:
        if time.monotonic() >= deadline:
            return []
        run_id = group.get("head_run_id")
        if not isinstance(run_id, str) or ("turns" in group and run_id not in group["turns"]):
            return []
        directory = verified_run_directory(data_dir / "runs", run_id)
        if directory is None:
            return []
        state = _stop_json(directory / "state.json")
        if (state.get("run_id") != run_id or state.get("thread_group_id", group_id) != group_id
                or state.get("trusted_owner_session_id") not in (None, "", conversation)
                or state.get("origin") == "user" or state.get("turn_origin") == "user" or state.get("closed")
                or state.get("launch_rolled_back") or (directory / "cancel.flag").exists()):
            continue
        status = state.get("status")
        question = state.get("pending_question")
        if status in ("starting", "running", "interrupting") or (
            status not in TERMINAL_RUN_STATUSES and isinstance(question, dict) and question.get("question_id")
        ):
            active.add(run_id)
    return sorted(active)


def _claim_stop_notice(data_dir: Path, key: str) -> bool:
    path = data_dir / "stop-guard.json"
    with codex_run.run_state_lock(path, lock_name=".stop-guard.lock", timeout=0.25):
        try:
            path.lstat()
        except FileNotFoundError:
            seen = []
        else:
            seen = _stop_json(path).get("seen")
            if not isinstance(seen, list) or any(not isinstance(k, str) or not re.fullmatch(r"[0-9a-f]{64}", k) for k in seen):
                return False
        if key in seen:
            return False
        seen.append(key)
        codex_catalog.atomic_write_text(path, json.dumps({"seen": seen}) + "\n")
        return True


def handle_stop(payload: dict[str, Any], data_dir: Path) -> dict[str, Any]:
    """Request one more tool call only when this conversation has unfinished work."""
    try:
        conversation = payload.get("conversationId")
        user = payload.get("lastUserInput")
        if (payload.get("hookEventName", "Stop") != "Stop" or payload.get("terminationReason") != "NO_TOOL_CALL"
                or payload.get("fullyIdle") is not True or payload.get("continuationActive") is not False
                or not isinstance(conversation, str) or not conversation.strip()
                or not isinstance(user, str) or not user.strip() or _STOP_INTENT.search(user)):
            return {}
        deadline = time.monotonic() + 3.0
        codex_catalog._check_private_directory_chain(data_dir)
        if codex_catalog._is_link_or_reparse_point(data_dir / codex_catalog._WORKBENCH_CONFIG_FILENAME):
            return {}
        config = codex_catalog.load_workbench_config(data_dir)
        if config.get("_config_error") or not config.get("enabled") or config.get("stop_guard") is not True:
            return {}
        runs = _stop_run_ids(payload, data_dir, deadline)
        if not runs or time.monotonic() >= deadline:
            return {}
        # 不持久化用户输入，executionNum、时间戳及进度变化也不能重复获得续跑机会。
        key = hashlib.sha256(json.dumps([conversation, user, runs]).encode("utf-8")).hexdigest()
        if not _claim_stop_notice(data_dir, key):
            return {}
        return {
            "decision": "continue",
            "reason": (
                "本会话仍有未完成的 Codex 任务。MCP 不会自动唤醒，请调用 "
                f'wait_codex_task(run_ids={json.dumps(runs)}, wait_mode="any", timeout=120)，'
                "续传已处理的 after_control_seq，处理待答问题并仅续等未完成项，不要重复派发。"
            ),
        }
    except Exception:
        # Stop 是宿主同步钩子，读取、锁争用或写入有任何异常都应允许正常结束。
        return {}


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    cli_event = args[0] if args else ""

    for stream in (sys.stdin, sys.stdout):
        if hasattr(stream, "reconfigure"):
            try:
                strict_stdin = stream is sys.stdin and cli_event == "Stop"
                stream.reconfigure(encoding="utf-8", errors="strict" if strict_stdin else "replace")
            except Exception:
                pass

    event_name = cli_event
    try:
        raw_stdin = sys.stdin.read()
        payload = json.loads(raw_stdin, parse_constant=codex_catalog._reject_json_constant) if raw_stdin.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
        if not event_name:
            event_name = str(payload.get("hookEventName") or "")

        env_home = _first_env_path("CODEX_HOME")
        receipt = codex_catalog.read_install_receipt()
        codex_scope.capture_host_environment()
        codex_home = codex_catalog.get_codex_home(env_home or receipt.get("codexHome") or Path.home() / ".codex")
        explicit = args[2] if len(args) == 3 and args[1] == "--data-dir" else None
        data_dir = resolve_hook_data_dir(receipt, explicit=explicit)

        if event_name == "Stop":
            result = handle_stop(payload, data_dir)
        elif event_name == "PreInvocation":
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
