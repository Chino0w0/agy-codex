"""Admission uses one run ID per slot, even while a manager mirrors a Broker turn."""
from __future__ import annotations

import json
import re
from pathlib import Path

import codex_process
import codex_storage
import codex_workbench_config
from run_errors import CapacityExhaustedError

ACTIVE = ("starting", "running", "interrupting")


def global_limit(cfg: dict) -> int:
    try:
        return max(1, min(20, int((cfg.get("mapping") or {}).get("max_concurrent_runs", 5))))
    except (TypeError, ValueError, OverflowError):
        return 5


def model_key(slug) -> str:
    return slug.strip().casefold() if isinstance(slug, str) else ""


def model_usage(active: dict[str, str | None], slug: str) -> list[str]:
    key = model_key(slug)
    return sorted(rid for rid, model in active.items() if key and model_key(model) == key)


def enforce_capacity(cfg, model, active: dict[str, str | None], *, check_global=True) -> None:
    maximum = global_limit(cfg)
    # 同时达到两种上限时，向调用方提供更精确的模型占用信息。
    key = model_key(model)
    if key:
        for slug, limit in codex_workbench_config.model_concurrency_limits(cfg).items():
            if model_key(slug) == key:
                ids = model_usage(active, slug)
                if len(ids) >= limit:
                    from codex_run import redact_credentials_text
                    raise CapacityExhaustedError(len(active), maximum, model=redact_credentials_text(slug),
                                                 model_limit=limit, active_run_ids=ids)
                break
    if check_global and len(active) >= maximum:
        raise CapacityExhaustedError(len(active), maximum)


def _object(path: Path) -> dict:
    try:
        data = json.loads(codex_storage.read_regular_file_bytes(path))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, RecursionError):
        return {}


def disk_active_models(ddir: Path, groups=None, *, broker_known=False) -> dict[str, str | None]:
    """只读活动组头；不扫描历史、不做 RPC、不重入组锁或恢复流程。"""
    root = Path(ddir)
    if not codex_storage.is_valid_data_receipt(root):
        return {}
    if groups is None:
        groups = _object(root / "thread-groups.json")
    active = {}
    for group in groups.values():
        if not isinstance(group, dict) or group.get("status") not in ACTIVE:
            continue
        rid = group.get("head_run_id")
        if not isinstance(rid, str) or ".." in rid or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", rid):
            continue
        state = _object(root / "runs" / rid / "state.json")
        if state.get("status") not in ACTIVE or state.get("launch_rolled_back"):
            continue
        if state.get("backend") == "broker" and state.get("launch_confirmed"):
            if broker_known:
                continue  # 已确认投递的轮次以 Broker 当前活动表为准。
        else:
            owner = state.get("owner_pid")
            if type(owner) is int and 0 < owner <= 0xFFFFFFFF and codex_process.process_identity_status(
                owner, state.get("owner_process_create_time"),
            ) in ("exited", "reused"):
                # 宿主退出时，已投递的 exec 子进程可能还在执行。
                pid = state.get("pid")
                if not (type(pid) is int and 0 < pid <= 0xFFFFFFFF and
                        codex_process.process_identity_status(pid, state.get("process_create_time")) == "verified"):
                    continue
        effective = state.get("effective")
        active[rid] = effective.get("model") if isinstance(effective, dict) and effective.get("model") else state.get("model")
    return active
