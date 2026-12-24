"""Compact plain-text MCP response briefs for Antigravity host display.

Host tool outputs often surface only `content[0].text` (not `structuredContent`) to the
main agent, so every actionable field needed for live control (`can_steer_live`,
`active_turn_id`, `control_seq`, `wake_reason`, `control_events`, `pending_question`),
native Git review (`verdict`, `findings`), and recovery must appear concisely here.
"""
from __future__ import annotations

import json
import re
from pathlib import PureWindowsPath
from typing import Any

import codex_catalog
import codex_recovery
import codex_run

__all__ = [
    "_SIDECAR_CAPSULE_HINT",
    "_fmt_ctx_window",
    "_start_progress_note",
    "_format_single_run_digest",
    "format_model_limits",
    "format_models_brief",
    "format_start_brief",
    "format_wait_or_status_brief",
    "format_stop_or_close_brief",
]

_SIDECAR_CAPSULE_HINT = (
    "\nSidecar ready: put [Open Agy Codex](sidecar://agy-codex/workbench/) "
    "on its own line once at the end of your final user reply only."
)

_TERMINAL_ESCAPE = re.compile(r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\|\Z)")
_SECRET_FLAG = re.compile(r"(--(?:api[-_]?key|(?:reply[-_]?|access[-_]?)?token|password|secret|authorization))\s+", re.I)


def _brief(value: Any, limit: int = 128) -> str:
    """动态字段只能占一行；先去控制符、脱敏，再按显示预算裁剪。"""
    if not isinstance(value, (str, int, float)) or limit <= 0:
        return ""
    # 整段去掉终端转义，避免颜色码拆开凭据名。把命令行的空格传参交给同一套键值脱敏规则。
    plain = _TERMINAL_ESCAPE.sub("", str(value))
    clean = "".join(c if c.isprintable() else " " if c.isspace() else "" for c in plain)
    safe = codex_run.redact_credentials_text(_SECRET_FLAG.sub(r"\1=", clean))
    return codex_run.truncate_text(safe, limit) if limit >= 3 else safe.strip()[:limit]


def _fmt_ctx_window(ctx: Any) -> str:
    if isinstance(ctx, (int, float)) and not isinstance(ctx, bool) and ctx > 0:
        if ctx >= 1000:
            return f"{int(round(ctx / 1000))}k"
        return str(int(ctx))
    return ""


def _start_progress_note(run_id: str, sidecar_ready: bool = False) -> str:
    rid = json.dumps(_brief(run_id))
    note = (
        f"Next: call show_codex_progress(run_ids=[{rid}]) once (batch IDs if applicable). "
        "First do independent work: trace callers, check contracts or prepare integration tests. "
        "Compare get_codex_task_status with your findings; use steer_codex_task for missed constraints or drift "
        "if live steering is available. The card only shows progress. MCP will not wake you automatically. "
        f"When no independent work remains, call wait_codex_task(run_id={rid}, timeout=120). "
        "Track unfinished runs to completion and verify every result before your final reply. "
        f'Workbench: open_codex_panel(tab="subagents", run_id={rid}).'
    )
    return note + (_SIDECAR_CAPSULE_HINT if sidecar_ready else "")


def _format_live_control_line(summary: dict[str, Any], *, prefix: str) -> str | None:
    if summary.get("can_steer_live") is not True:
        return None
    turn_id = _brief(summary.get("active_turn_id"))
    if not turn_id:
        return None
    seq = summary.get("control_seq")
    seq_val = seq if type(seq) is int and seq >= 0 else 0
    return f"{prefix}can_steer_live=true | turn_id={turn_id} | control_seq={seq_val}"


def _format_pending_question_lines(summary: dict[str, Any]) -> list[str]:
    pq = summary.get("pending_question")
    if not isinstance(pq, dict):
        return []
    qid = _brief(pq.get("question_id"))
    if not qid:
        return []
    qturn = _brief(pq.get("turn_id")) or _brief(summary.get("active_turn_id"))
    header = _brief(pq.get("header"), 80)
    question = _brief(pq.get("question"), 400)
    parts = [f"question_id={qid}"]
    if qturn:
        parts.append(f"turn_id={qturn}")
    if header:
        parts.append(f"header={header}")
    out = [f"  pending_question: {' | '.join(parts)}"]
    if question:
        out.append(f"    question: {question}")
    options = pq.get("options") if isinstance(pq.get("options"), list) else []
    rendered_opts: list[str] = []
    for opt in options[:8]:
        if not isinstance(opt, dict):
            continue
        label = _brief(opt.get("label"), 60)
        desc = _brief(opt.get("description"), 100)
        if label and desc:
            rendered_opts.append(f"{label} ({desc})")
        elif label:
            rendered_opts.append(label)
    if rendered_opts or pq.get("is_other") is True:
        opt_text = "; ".join(rendered_opts) if rendered_opts else "(freeform)"
        if pq.get("is_other") is True:
            opt_text += " [other allowed]"
        out.append(f"    options: {opt_text}")
    return out


def _format_control_events_lines(payload: dict[str, Any]) -> list[str]:
    raw_map = payload.get("control_events")
    if not isinstance(raw_map, dict):
        return []
    flags: list[str] = []
    if payload.get("has_more") is True:
        flags.append("has_more=true")
    if payload.get("cursor_expired") is True:
        flags.append("cursor_expired=true")
    suffix = f" ({', '.join(flags)})" if flags else ""
    out: list[str] = []
    for rid, events in raw_map.items():
        if not isinstance(events, list) or not events:
            continue
        items: list[str] = []
        for ev in events[-5:]:
            if not isinstance(ev, dict):
                continue
            seq = _brief(ev.get("seq"), 40)
            actor = _brief(ev.get("actor"), 40) or "?"
            kind = _brief(ev.get("kind"), 40) or "event"
            disp = _brief(ev.get("disposition"), 40) or "?"
            reason = _brief(ev.get("reason_code"), 64)
            tag = f"#{seq} {actor}/{kind}:{disp}" + (f"({reason})" if reason else "")
            items.append(tag)
        if items:
            out.append(f"  control_events ({_brief(rid)}): {', '.join(items)}{suffix}")
    return out


def format_model_limits(limits: dict[str, int], active: dict[str, int] | None = None) -> str:
    """SessionStart 和列表共用单行摘要；具体列表会另逐项展示占用。"""
    if not limits:
        return ""
    parts = []
    for slug, cap in list(limits.items())[:3]:
        maximum = _brief(cap, 16)
        item = f"{_brief(slug, 64)}={maximum}"
        if active is not None:
            item += f" (active={_brief(active.get(slug, '?'), 16)}/{maximum})"
        parts.append(item)
    if len(limits) > len(parts):
        parts.append(f"(+{len(limits) - len(parts)} more)")
    return "model_limits: " + ", ".join(parts)


def format_models_brief(payload: dict[str, Any], *, active_runs: int = 0) -> str:
    """Format a compact ~25-line plain-text dispatch brief for Antigravity."""
    from run_capacity import model_key

    enabled = bool(payload.get("enabled", True))
    intercept = bool(payload.get("intercept_native_subagents", True))
    max_conc = _brief(payload.get("max_concurrent_runs", 5), 16)
    limits = payload.get("model_concurrency_limits") or {}
    limited = {model_key(slug) for slug in limits}

    def concurrency_tag(model: dict[str, Any]) -> str:
        if model_key(model.get("slug")) not in limited:
            return ""
        count = _brief(model.get("active_for_model"), 16) or "?"
        cap = _brief(model.get("max_concurrency"), 16) or "?"
        return f" [concurrency: {count}/{cap}]"

    eff = payload.get("effective_defaults") or {}
    eff_model = codex_catalog._clean_optional_str(eff.get("model"))
    eff_prov = _brief(eff.get("provider")) or "auto"
    eff_effort = _brief(eff.get("effort")) or "default"
    cfg_mode = _brief(eff.get("config_mode")) or "isolated"

    default_blocked = bool(payload.get("default_model_blocked"))
    account_default = payload.get("all_models_count") == 0 and eff_model is None and not default_blocked
    excluded_set = {str(m).strip() for m in (payload.get("excluded_models") or []) if str(m).strip()}
    excl_orch = bool(payload.get("exclude_orchestrator_models", True))
    compliant_default: str | None = None
    if not default_blocked and eff_model and eff_model not in excluded_set:
        if not (excl_orch and codex_catalog.is_orchestrator_model(eff_model)):
            compliant_default = eff_model

    default_label = compliant_default or (
        "(Codex account default)" if account_default else "(none - ask user to pick from Available Models below)"
    )
    presets = payload.get("presets") or {}
    preset_names = [_brief(k) for k, v in presets.items() if isinstance(v, dict)]
    preset_hint = "|".join(preset_names) if preset_names else "coding|explore|frontend|review|adversarial-review|debug|fast"
    lines = [
        "# Agy Codex Dispatch Brief",
        (
            f"Status: enabled={str(enabled).lower()} | intercept_native={str(intercept).lower()} "
            f"| slots={_brief(active_runs, 16)}/{max_conc} | worker_timeout=workbench (0=unlimited) | wait_timeout<=120s"
        ),
        *([format_model_limits(limits)] if limits else []),
        (
            f"Default: {_brief(default_label)} "
            f"(provider={eff_prov}, effort={eff_effort}, config_mode={cfg_mode})"
        ),
        (
            f'Quick call: start_codex_task(prompt=..., cwd=..., preset="{preset_hint}") '
            "-> show_codex_progress(run_ids=[...]) -> independent checks + get_codex_task_status "
            "(steer_codex_task if needed and supported) -> wait_codex_task when blocked -> verify -> close_codex_task"
        ),
        "",
        ("Presets (choose a non-excluded model):" if default_blocked else
         "Presets (omit model to inherit compliant default):" if compliant_default or account_default else "Presets:"),
    ]

    for pname, pobj in presets.items():
        if not isinstance(pobj, dict):
            continue
        pname = _brief(pname)
        pmode = _brief(pobj.get("mode")) or "write"
        peff = _brief(pobj.get("effort")) or "default"
        pmodel = _brief(pobj.get("model"), 128)
        plabel = _brief(pobj.get("label"), 128) or pname
        pwhen = _brief(pobj.get("when_to_use"), 300) or ""
        pmeta = f"{pmode}, effort={peff}" + (f", model={pmodel}" if pmodel else "")
        desc = f"{plabel} - {pwhen}" if pwhen else plabel
        lines.append(f"- {pname} [{pmeta}]: {desc}")

    all_models = [m for m in (payload.get("models") or []) if isinstance(m, dict)]
    available = [m for m in all_models if not m.get("excluded")]
    guarded = [m for m in all_models if m.get("excluded")]

    lines.append("")
    lines.append(f"Available Models ({len(available)}):")
    if account_default:
        lines.append("- 可直接调用 `start_codex_task`（省略 `model` 参数）沿用 Codex 账号默认模型，实际模型身份以运行期观测为准。")
    elif not available:
        lines.append("- (none discovered - pass an explicit model slug or configure ~/.codex/config.toml)")
    else:
        for m in available:
            slug = str(m.get("slug") or "")
            efforts = m.get("supported_reasoning_levels") or []
            eff_str = ",".join(_brief(x, 40) for x in efforts) if efforts else (
                _brief(m.get("default_reasoning_level"), 40) or "default"
            )
            tags = [f"efforts: {eff_str}"]
            ctx_str = _fmt_ctx_window(m.get("context_window"))
            if ctx_str:
                tags.append(f"ctx: {ctx_str}")
            if m.get("tool_mode") == "direct":
                tags.append("direct-only")
            if m.get("supports_search_tool") is False:
                tags.append("no-search")
            default_mark = " (default)" if compliant_default and slug == compliant_default else ""
            lines.append(f"- {_brief(slug)} [{', '.join(tags)}]{concurrency_tag(m)}{default_mark}")

    if guarded:
        g_items = [
            f"{_brief(m.get('slug'))} [{'orchestrator-guarded' if m.get('orchestrator_excluded') else 'excluded'}]"
            f"{concurrency_tag(m)}"
            for m in guarded
        ]
        lines.append("")
        lines.append("Excluded / Guarded (do not select): " + ", ".join(g_items))

    warnings = [_brief(w, 400) for w in (payload.get("warnings") or []) if str(w).strip()]
    if default_blocked:
        warnings.insert(0, "The default model is excluded. Choose another model or remove its exclusion.")
    if warnings:
        lines.append("")
        lines.append("Warnings: " + " | ".join(warnings))

    return "\n".join(lines)


def format_start_brief(summary: dict[str, Any]) -> str:
    """Format a compact launch confirmation for start_codex_task."""
    run_id = _brief(summary.get("run_id"))
    title = _brief(summary.get("title"), 240) or run_id
    eff = summary.get("effective") or {}
    eff_model = _brief(eff.get("model") or summary.get("model")) or "auto"
    eff_prov = _brief(eff.get("provider") or summary.get("provider")) or "auto"
    eff_effort = _brief(eff.get("effort") or summary.get("effort")) or "default"
    mode = _brief(summary.get("mode")) or "write"
    timeout_sec = summary.get("timeout_sec")
    timeout_label = f"{_brief(timeout_sec, 24)}s" if timeout_sec else "unlimited"
    active = summary.get("active_runs", 1)
    max_conc = summary.get("max_concurrent_runs", 5)

    lines = [
        f"Started Codex task: {run_id} ({title})",
        (
            f"Config: model={eff_model} | provider={eff_prov} | effort={eff_effort} "
            f"| mode={mode} | timeout={timeout_label} | slots={_brief(active, 16)}/{_brief(max_conc, 16)}"
        ),
    ]
    if live_line := _format_live_control_line(summary, prefix="Live control: "):
        lines.append(live_line)
    wt = summary.get("worktree")
    if isinstance(wt, dict) and wt.get("branch"):
        lines.append(f"Worktree: {_brief(wt.get('branch'))} ({_brief(wt.get('path'), 400)})")
    warnings = [_brief(w, 400) for w in (summary.get("warnings") or []) if str(w).strip()]
    if warnings:
        lines.append("Warnings: " + "; ".join(warnings))
    if token := _brief(summary.get("reply_token"), 512):
        lines.append(
            f"Reply token: {token} (secret: pass only as reply_token on this thread; "
            "never put in prompts, files, or user replies)"
        )
    note = summary.get("note")
    if isinstance(note, str) and note.endswith(_SIDECAR_CAPSULE_HINT):
        lines.append(_brief(note.removesuffix(_SIDECAR_CAPSULE_HINT), 1024) + _SIDECAR_CAPSULE_HINT)
    else:
        lines.append(_brief(note, 1024) or _start_progress_note(run_id, bool(summary.get("sidecar_ready"))))
    return "\n".join(lines)


def _has_live_pulse(run: dict[str, Any]) -> bool:
    # 使用投影给出的原始授权和状态；不能把清洗后的字符串当作授权依据。
    return run.get("authorized") is True and run.get("status") == "running"


def _recent_text(items: Any) -> str:
    if not isinstance(items, list):
        return ""
    return " | ".join(text for item in items[-3:] if isinstance(item, str) and (text := _brief(item, 120)))


def _touched_files(run: dict[str, Any]) -> str:
    files, worktree = run.get("live_touched_files"), run.get("worktree")
    if run.get("mode") != "write" or not isinstance(worktree, dict) or not worktree.get("path"):
        return ""
    if not isinstance(files, list):
        return ""
    from codex_handoff import _is_sensitive_relpath

    shown = []
    for value in files[:10]:
        if not isinstance(value, str) or not (text := _brief(value, 120)):
            continue
        # 仅作词法检查，不访问文件系统；同时拦住盘符、UNC、绝对路径和父目录跳转。
        path = PureWindowsPath(text)
        if not path.anchor and ".." not in path.parts and not _is_sensitive_relpath(text):
            shown.append(text)
    extra = run.get("live_touched_files_more")
    more = max(0, len(files) - 10) + (extra if type(extra) is int and extra > 0 else 0)
    suffix = f" (+{more} more)" if more and shown else ""
    return ", ".join(shown) + suffix


def _format_running_digest(run: dict[str, Any], headline: str) -> list[str]:
    # 摘要、健康状况、计划和最近步骤各占一行；工作树与待答问题各至多再占一行。
    # 只读进展投影，绝不回退到原始事件、命令输出或尚未交付的 result。
    if live_line := _format_live_control_line(run, prefix="live_control: "):
        headline += " | " + live_line
    out = [headline]
    if _has_live_pulse(run):
        health = _brief(run.get("health"), 40) or "unknown"
        reason = _brief(run.get("health_reason"), 160)
        detail = f"  health: {health}" + (f" ({reason})" if reason else "")
        seq = run.get("guidance_seq")
        if type(seq) is int and seq >= 0:
            detail += f" | guidance_seq={seq}"
        if errors := _recent_text(run.get("recent_errors")):
            detail += f" | recent_errors: {errors}"
        plan = run.get("latest_commentary")
        commentary = _brief(plan, 160) if isinstance(plan, str) else ""
        out.extend([
            detail,
            f"  latest_commentary: {commentary or 'n/a'}",
            f"  recent_steps: {_recent_text(run.get('recent_steps')) or 'n/a'}",
        ])
        if files := _touched_files(run):
            out.append(f"  live_touched_files: {files}")
    if question := _format_pending_question_lines(run):
        out.append("  " + " | ".join(part.strip() for part in question))
    return out


def _format_single_run_digest(r: dict[str, Any]) -> list[str]:
    rid = _brief(r.get("run_id"))
    status = _brief(r.get("status"), 32) or "unknown"
    title = _brief(r.get("title"), 240) or rid
    model = _brief(r.get("model"), 128) or "auto"
    effort = _brief(r.get("effort"), 40) or "default"
    elapsed = r.get("elapsed_sec")
    if elapsed is None:
        elapsed = r.get("duration_sec")
    elapsed_str = f"{_brief(elapsed, 24)}s" if elapsed is not None else "n/a"
    cmds = r.get("completed_commands")
    cmd_part = f" | cmds={cmds}" if isinstance(cmds, int) else ""
    tok = r.get("tokens_used")
    tok_str = _brief(tok, 24) if tok is not None else "n/a"

    out = [f"- {rid} [{status}] {title} | model={model} ({effort}) | {elapsed_str}{cmd_part} | tokens={tok_str}"]

    if r.get("authorized") is False:
        return out
    if status == "running":
        return _format_running_digest(r, out[0])
    out.extend(_format_pending_question_lines(r))

    health = _brief(r.get("health"), 40) or "healthy"
    resumable = bool(r.get("can_resume_next_turn", r.get("resumable", False)))
    if health != "healthy":
        reason = _brief(r.get("health_reason"), 300)
        out.append(f"  health: {health}" + (f" ({reason})" if reason else ""))
    elif status == "blocked":
        out.append(
            "  attention: awaiting parent decision (reply via reply_codex_task)"
            if resumable
            else "  attention: awaiting parent decision (non-resumable run; start a new task with decision)"
        )
    elif status == "partial":
        out.append(
            "  attention: partial delivery (review and follow up via reply_codex_task)"
            if resumable
            else "  attention: partial delivery (non-resumable run; review and start a new task if needed)"
        )
    res = r.get("result") or r.get("review_result")
    if isinstance(res, dict):
        if res.get("kind") == "review":
            verdict = _brief(res.get("verdict"), 80) or "inconclusive"
            changed_note = " | target_changed=true" if res.get("target_changed") is True else ""
            out.append(f"  review: verdict={verdict}{changed_note}")
        summary_txt = _brief(res.get("summary"), 300)
        if summary_txt:
            out.append(f"  summary: {summary_txt}")
        if res.get("kind") == "review":
            findings = [
                f for f in (res.get("findings") if isinstance(res.get("findings"), list) else [])
                if isinstance(f, dict)
            ]
            if findings:
                out.append(f"  findings ({len(findings)}):")
                for item in findings[:10]:
                    msg = _brief(item.get("message"), 200)
                    path = _brief(item.get("path"), 300)
                    line = item.get("line") if type(item.get("line")) is int and item.get("line") > 0 else None
                    loc = f"{path}:{line}" if path and line else (path or "")
                    if loc and msg:
                        out.append(f"    - {loc}: {msg}")
                    elif msg:
                        out.append(f"    - {msg}")
                if len(findings) > 10:
                    out.append(f"    (+{len(findings) - 10} more findings)")
        changed = [str(p) for p in (res["changed_files"] if isinstance(res.get("changed_files"), list) else []) if str(p).strip()]
        if changed:
            shown = [_brief(path, 300) for path in changed[:15]]
            suffix = f" (+{len(changed) - 15} more)" if len(changed) > 15 else ""
            out.append("  changed_files: " + ", ".join(shown) + suffix)
        verifs = [v for v in (res["verification"] if isinstance(res.get("verification"), list) else []) if isinstance(v, dict)]
        if verifs:
            passed_cnt = sum(1 for v in verifs if v.get("passed"))
            failed_cmds = [str(v.get("command") or "") for v in verifs if not v.get("passed") and v.get("command")]
            fail_note = f" (failed: {', '.join(_brief(cmd, 200) for cmd in failed_cmds[:3])})" if failed_cmds else ""
            out.append(f"  verification: {passed_cnt}/{len(verifs)} passed{fail_note}")
        risks = res.get("risks")
        if isinstance(risks, list) and risks:
            cap = 30 if status in ("blocked", "partial") else 10
            shown = [text for rk in risks[:cap] if (text := _brief(codex_run.format_handoff_list_item(rk), 300))]
            remaining = len(risks) - cap
            if shown:
                out.append("  risks: " + "; ".join(shown) + (f" (+{remaining} more)" if remaining > 0 else ""))
    elif isinstance(res, str) and res.strip():
        out.append(f"  output: {_brief(res, 240)}")

    err = _brief(r.get("error"), 400)
    if err:
        out.append(f"  error: {err}")
        log_file = _brief(r.get("log_file"), 400)
        if log_file:
            out.append(f"  log_file: {log_file}")

    if status in ("error", "cancelled") and resumable and r.get("next_action") == "reply":
        out.append("  recovery: resume this Codex thread with reply_codex_task")

    reverse = r.get("reverse_handoff")
    if isinstance(reverse, dict):
        source = _brief(reverse.get("source")) or "unknown"
        observed = reverse.get("observed_files") if isinstance(reverse.get("observed_files"), list) else []
        artifact = _brief(reverse.get("artifact_ref")) or "none"
        truncated = str(bool(reverse.get("truncated"))).lower()
        out.append(f"  reverse_handoff: {source} | files={len(observed)} | artifact_ref={artifact} | truncated={truncated}")

    return out


def _wait_ids(payload: dict[str, Any], runs: list[Any]) -> tuple[list[str], list[str]]:
    """已完成的 ID 再次用于 wait_mode=any 会立即返回；续等列表必须去重并排除终态。"""
    def ids(key: str) -> dict[str, None]:
        values = payload.get(key)
        return dict.fromkeys(rid for rid in values if isinstance(rid, str) and rid) if isinstance(values, list) else {}

    finished, running = ids("finished_ids"), ids("still_running_ids")
    for run in runs:
        if not isinstance(run, dict):
            continue
        rid = run.get("run_id")
        if not isinstance(rid, str) or not rid:
            continue
        if run.get("status") in codex_recovery.TERMINAL_RUN_STATUSES:
            finished[rid] = None
        elif (run.get("status") in ("starting", "running", "interrupting")
              or run.get("pending_question") or run.get("has_pending_question")):
            running[rid] = None
    return [_brief(rid) for rid in finished], [_brief(rid) for rid in running if rid not in finished]


def _guidance_cursors(runs: list[Any]) -> dict[str, int]:
    # 单任务和批量等待都从逐项授权的 run 取游标，不能相信顶层 ID 列表或共用一个序号。
    cursors = {}
    for run in runs:
        if not isinstance(run, dict) or not _has_live_pulse(run):
            continue
        rid, seq = run.get("run_id"), run.get("guidance_seq")
        if isinstance(rid, str) and rid and type(seq) is int and seq > 0:
            cursors[_brief(rid)] = seq
    return cursors


def _question_answer_hint(run: dict[str, Any]) -> str:
    # 仅使用已授权摘要里的定位字段，缺失时提示先查看状态，不猜测游标或提问编号。
    question = run.get("pending_question")
    question = question if isinstance(question, dict) else {}
    seq = run.get("control_seq")

    def field(value: Any) -> str:
        return json.dumps(_brief(value)) if isinstance(value, str) and value else "..."

    return (
        f'steer_codex_task(run_id={field(run.get("run_id"))}, '
        f'expected_turn_id={field(question.get("turn_id") or run.get("active_turn_id"))}, '
        f'expected_control_seq={seq if type(seq) is int and seq >= 0 else "..."}, request_id=..., '
        f'answer={{"question_id": {field(question.get("question_id"))}, "answer_text": ...}})'
    )


def format_wait_or_status_brief(payload: dict[str, Any], *, is_wait: bool = False) -> str:
    """Format a compact human/LLM digest for wait_codex_task and get_codex_task_status."""
    if "runs" in payload and isinstance(payload["runs"], list):
        runs = payload["runs"]
    elif "run_id" in payload:
        runs = [payload]
    else:
        runs = []

    wait_timed_out = bool(payload.get("wait_timed_out"))
    wake_reason = _brief(payload.get("wake_reason"), 64)
    guidance = _guidance_cursors(runs)
    affected = {}
    if wake_reason == "needs_guidance":
        ids = payload.get("guidance_run_ids")
        affected = {rid: seq for rid, seq in guidance.items() if not isinstance(ids, list) or rid in ids}
        if not affected:
            wake_reason = ""
    lines: list[str] = []
    if is_wait:
        mode = _brief(payload.get("wait_mode"), 32) or "single"
        wake_part = f", wake_reason={wake_reason}" if wake_reason else ""
        lines.append(f"Codex Wait Result (mode={mode}, wait_timed_out={str(wait_timed_out).lower()}{wake_part})")
        if payload.get("wait_timeout_clamped_sec"):
            lines.append("Note: wait timeout clamped to 120s to avoid MCP transport timeout.")
        finished_ids, running_ids = _wait_ids(payload, runs)
        if mode == "any" or running_ids:
            lines.append(f"finished_ids={json.dumps(finished_ids)} | still_running_ids={json.dumps(running_ids)}")
        if wake_reason == "needs_guidance":
            lines.append(
                f"guidance_run_ids={json.dumps(list(affected))}. Inspect recent_errors and recent_steps against the source first. "
                "If live steering is available, use steer_codex_task to correct drift or supply missing constraints. "
                "Resume with the processed guidance cursors to avoid an immediate repeat wake."
            )
        elif wait_timed_out:
            lines.append(
                "WAIT TIMED OUT (NOT A TASK FAILURE): review the available plan, steps, touched files and errors below. "
                "For drift, missed constraints or repeated failures, check the source or use steer_codex_task "
                "if live steering is available. Do not re-spawn the task."
            )
    else:
        active = payload.get("active_runs", 0)
        max_conc = payload.get("max_concurrent_runs", 5)
        wake_part = f", wake_reason={wake_reason}" if wake_reason else ""
        lines.append(f"Codex Status (slots={_brief(active, 16)}/{_brief(max_conc, 16)}, tracked={len(runs)}{wake_part})")

    for r in runs:
        if isinstance(r, dict):
            lines.extend(_format_single_run_digest(r))
    lines.extend(_format_control_events_lines(payload))
    control_events = payload.get("control_events")
    questions = [r for r in runs if isinstance(r, dict) and r.get("authorized") is not False
                 and (r.get("pending_question") or r.get("has_pending_question"))]
    if wake_reason == "question_pending" or questions:
        lines.append(
            "A worker question is pending. Check missing details via authorized get_codex_task_status. "
            "Answer business questions before waiting again; never grant permission on behalf of the user."
        )
        lines.extend(_question_answer_hint(run) for run in questions or [{}])
    elif isinstance(control_events, dict) and any(
        isinstance(e, dict) and e.get("actor") == "user" and e.get("kind") == "steer" and e.get("disposition") == "accepted"
        for events in control_events.values()
        if isinstance(events, list)
        for e in events
    ):
        lines.append("A human supplemented the active turn.")
    if is_wait and running_ids:
        next_mode = "any" if mode == "any" else "all"
        # 提问、控制事件或其他任务先完成时，快照可能已含尚未通知的异常。不能把它直接写进续等游标。
        cursors = {rid: affected[rid] for rid in running_ids if rid in affected}
        resume = ", after_guidance_seq=" + (json.dumps(cursors) if cursors else "...") if guidance else ""
        condition = "when progress is healthy and no independent work remains, " if wait_timed_out or wake_reason else ""
        if not condition:
            lines.append("Review finished results, share relevant findings and complete independent checks before waiting.")
        lines.append(
            f'Next: {condition}call wait_codex_task(run_ids={json.dumps(running_ids)}, wait_mode="{next_mode}", '
            f"timeout=120, after_control_seq=...{resume}). Merge only processed cursors per run; "
            "do not re-add finished IDs. MCP will not wake you automatically."
        )
    return "\n".join(lines)


def format_stop_or_close_brief(payload: dict[str, Any], *, action: str) -> str:
    """Format a concise one-line confirmation for stop_codex_task / close_codex_task."""
    if action == "stop":
        rid = _brief(payload.get("run_id"))
        status = _brief(payload.get("status"), 32) or "cancelled"
        if status != "cancelled":
            return f"Task {rid} already finished (status={status}); no stop issued."
        detail = _brief(payload.get("error"), 400)
        if detail and detail != "Cancelled by user.":
            return f"Codex task {rid} (status={status}): {detail}"
        return f"Stopped Codex task {rid} (status={status})."
    closed_ids = [_brief(x) for x in (payload.get("closed_ids") or [])]
    skipped = [_brief(x) for x in (payload.get("skipped_running_ids") or [])]
    closed_str = ", ".join(closed_ids) if closed_ids else "none"
    msg = f"Closed Codex task(s): {closed_str}."
    if skipped:
        msg += f" Skipped still-running: {', '.join(skipped)}."
    return msg
