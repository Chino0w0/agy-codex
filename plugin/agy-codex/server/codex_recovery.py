"""Persistence policy, run recovery capabilities, and private rollout retention."""

from __future__ import annotations

import math
import os
import re
import stat
import time
from collections import defaultdict
from collections.abc import Callable, Collection, Mapping
from pathlib import Path
from typing import Any

import codex_catalog
import codex_telemetry
from codex_run import normalize_session_uuid

TERMINAL_RUN_STATUSES = frozenset({"done", "partial", "blocked", "error", "cancelled", "expired"})
_RECONCILABLE_STATUSES = ("running", "starting", "interrupting")
_ROLLOUT_NAME = re.compile(
    r"rollout-(?:.+-)?([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})[.]jsonl", re.IGNORECASE,
)


def resolve_persistence_policy(
    persist_arg: bool | str | None, resolved: Mapping[str, Any], source_home: Path, data_dir: Path,
    origin: str, *, is_probe: bool = False, home_id: str = "default", env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Plan persistence without creating a home. Both task origins use the same policy."""
    if persist_arg is None:
        requested = "auto"
    elif type(persist_arg) is bool or (isinstance(persist_arg, str) and persist_arg == "auto"):
        requested = persist_arg
    else:
        raise ValueError("persist must be True, False, 'auto', or None.")

    policy = {"persist_requested": requested, "persist_effective": False, "codex_home_mode": "temporary",
              "runtime_home": source_home, "home_id": None, "persist_fallback_reason": None}
    if is_probe or requested is False:
        return policy

    if requested is True and ((resolved.get("wb_cfg") or {}).get("mapping") or {}).get(
        "subagent_storage_mode"
    ) == "shared":
        return {**policy, "persist_effective": True, "codex_home_mode": "shared"}

    if resolved.get("config_mode", (resolved.get("effective") or {}).get("config_mode")) != "isolated":
        usable, reason = False, "Private CODEX_HOME persistence requires config_mode='isolated'."
    else:
        private_home = codex_catalog.get_private_codex_home_by_id(data_dir, home_id)
        try:
            usable, reason = codex_catalog.can_use_private_codex_home(
                source_home, data_dir, cfg=dict(resolved), home_id=home_id, env=env,
            )
        except (OSError, RuntimeError, ValueError):
            usable, reason = False, "Private CODEX_HOME eligibility could not be verified."
        if usable:
            return {**policy, "persist_effective": True, "codex_home_mode": "private",
                    "runtime_home": private_home, "home_id": home_id}
    if requested is True:
        raise ValueError(f"Cannot use persist=True: {reason}")
    return {**policy, "persist_fallback_reason": reason}


def _session_uuid(value: Any) -> str | None:
    try:
        return normalize_session_uuid(value)
    except ValueError:
        return None


def _finite_number(value: Any) -> float | None:
    if type(value) not in (int, float):
        return None
    try:
        return float(value) if math.isfinite(value) else None
    except OverflowError:
        return None


def _retention_anchor(record: Mapping[str, Any]) -> float:
    return max(_finite_number(record.get("closed_at")) or 0, _finite_number(record.get("finished_at")) or 0, 0)


def _is_terminal(status: Any) -> bool:
    return isinstance(status, str) and status in TERMINAL_RUN_STATUSES


def compute_recovery_state(
    summary: Mapping[str, Any], group: Mapping[str, Any] | None, spec: Mapping[str, Any] | None, *,
    authorized: bool, worktree_intact: bool, policy_matches: bool, live_broker_attached: bool = False,
    active_turn_id: str | None = None, retention_hours: float = 24.0, needs_reconcile: bool = False,
) -> dict[str, Any]:
    """Separate observed thread identity, live steering, and permission to start the next turn."""
    result = {"session_id_seen": False, "can_steer_live": False, "can_resume_next_turn": False,
              "next_action": "none", "persist_requested": None, "persist_effective": False,
              "codex_home_mode": "temporary", "persist_fallback_reason": None, "expires_at": None}
    if not authorized:
        return result

    thread = group if group is not None else {}
    launch = spec if spec is not None else {}

    def launch_field(key: str, default: Any = None, *, legacy_key: str | None = None) -> Any:
        for record in (launch, thread, summary):
            if key in record:
                return record[key]
            if legacy_key is not None and legacy_key in record:
                return record[legacy_key]
        return default

    status = summary.get("status")
    terminal = _is_terminal(status)
    session_id = _session_uuid(summary.get("session_id"))
    persist_effective = launch_field("persist_effective", False, legacy_key="persist") is True
    pinned = thread.get("pinned", summary.get("pinned")) is True
    closed = bool(thread.get("closed", summary.get("closed")))
    expires_at = None
    if terminal and not pinned:
        anchor = _retention_anchor({"closed_at": thread.get("closed_at", summary.get("closed_at")),
                                    "finished_at": summary.get("finished_at")})
        if not anchor:
            anchor = _finite_number(summary.get("started_at")) or 0
        expires_at = anchor + retention_hours * 3600 if anchor > 0 else _finite_number(summary.get("expires_at"))
    expired = (status == "expired" or bool(thread.get("expired")) or bool(summary.get("expired"))
               or (expires_at is not None and time.time() > expires_at))
    can_steer = live_broker_attached and bool(active_turn_id) and status == "running"
    run_id = summary.get("run_id")
    can_resume = (terminal and not closed and not expired and spec is not None and group is not None
                  and isinstance(run_id, str) and bool(run_id) and thread.get("head_run_id") == run_id
                  and persist_effective and session_id is not None and thread.get("session_id") in (None, session_id)
                  and worktree_intact and policy_matches)

    if needs_reconcile and status in _RECONCILABLE_STATUSES:
        action = "reconcile"
    elif can_steer:
        action = "steer"
    elif not terminal:
        action = "wait"
    else:
        action = "reply" if can_resume else "none"
    return {"session_id_seen": session_id is not None, "can_steer_live": can_steer,
            "can_resume_next_turn": can_resume, "next_action": action,
            "persist_requested": launch_field("persist_requested"), "persist_effective": persist_effective,
            "codex_home_mode": launch_field("codex_home_mode", "temporary"),
            "persist_fallback_reason": launch_field("persist_fallback_reason"), "expires_at": expires_at}


def _group_retention_protection(
    group: Mapping[str, Any], now: float, ttl_seconds: float,
    load_turn_summary: Callable[[str], Mapping[str, Any] | None] | None,
) -> str | None:
    if group.get("pinned") is True:
        return "pinned"
    if "pending_launch" in group:
        return "pending_launch"
    status = group.get("status")
    if status is not None and not _is_terminal(status):
        return "non_terminal"
    anchor = _retention_anchor(group)
    turns = group.get("turns", ())
    if not isinstance(turns, (list, tuple)):
        return "unverified"
    if load_turn_summary is not None and turns:
        for run_id in turns:
            turn = load_turn_summary(run_id) if isinstance(run_id, str) and run_id else None
            if not isinstance(turn, Mapping):
                return "unverified_turn"
            if turn.get("pinned") is True:
                return "pinned_turn"
            if not _is_terminal(turn.get("status")):
                return "non_terminal_turn"
            turn_anchor = _retention_anchor(turn)
            if turn_anchor <= 0:
                return "unverified_turn"
            anchor = max(anchor, turn_anchor)
    elif not _is_terminal(status):
        return "unverified"
    if anchor <= 0:
        return "unverified"
    return "unexpired" if now - anchor <= ttl_seconds else None


def _prune_home_rollouts(
    root: Path, home: Path, home_id: str, session_ids: Collection[str], personal_homes: Collection[Path],
    record_error: Callable[[str, Path, str], None],
) -> dict[str, int]:
    """Visit a home once, reusing verified POSIX/Windows unlink primitives from telemetry."""
    removed: dict[str, int] = defaultdict(int)
    sessions = home / "sessions"

    def report(path: Path, error: str, session_id: str | None = None) -> None:
        for sid in (session_ids if session_id is None else (session_id,)):
            record_error(sid, path, error)

    try:
        # Validate ancestors before opening any receipt or walking a session path.
        codex_catalog._check_private_directory_chain(home)
        if any(codex_catalog._private_home_overlaps(home, source) for source in personal_homes):
            raise ValueError("Private CODEX_HOME overlaps personal CODEX_HOME.")
        directories = {}
        for directory in (*reversed(sessions.parents), sessions):
            try:
                info = directory.lstat()
            except FileNotFoundError:
                if directory == sessions:
                    break  # Still verify the ownership receipt below.
                raise
            identity = codex_telemetry._path_identity(info, stat.S_ISDIR)
            if identity is None or not identity[1]:
                report(directory, "Session directory is linked or its identity cannot be verified.")
                return removed
            directories[directory] = identity
        if codex_catalog._private_home_is_protected(root, home_id):
            raise ValueError("Private CODEX_HOME was previously identified as personal and is preserved.")
        codex_catalog._read_private_home_receipt(home, home_id)
    except (OSError, RuntimeError, ValueError) as exc:
        report(home, str(exc))
        return removed

    def walk(directory: Path, chain: dict[Path, tuple[int, int]], parent_fd: int | None = None) -> None:
        fd = None
        try:
            if os.name == "posix":
                fd = os.open(directory if parent_fd is None else directory.name,
                             os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
                if codex_telemetry._path_identity(os.fstat(fd), stat.S_ISDIR) != chain[directory]:
                    raise ValueError("Session directory identity changed during cleanup.")
            for name in sorted(os.listdir(directory if fd is None else fd)):
                child = directory / name
                match = _ROLLOUT_NAME.fullmatch(name)
                sid = match[1].lower() if match else None
                try:
                    codex_catalog._check_private_local_path(child)
                    info = child.lstat() if fd is None else os.lstat(name, dir_fd=fd)
                    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                        if sid is None or sid in session_ids:
                            report(child, "Refusing a symlink or reparse point in the session tree.", sid)
                        continue
                    if identity := codex_telemetry._path_identity(info, stat.S_ISDIR):
                        if not identity[1] or identity in chain.values():
                            report(child, "Session directory identity cannot be verified.")
                        else:
                            walk(child, {**chain, child: identity}, fd)
                    elif sid in session_ids:
                        identity = codex_telemetry._path_identity(info, stat.S_ISREG)
                        if identity is None or not codex_telemetry._unlink_verified_rollout(child, identity, chain, fd):
                            report(child, "Could not verify or remove rollout; retry cleanup.", sid)
                        else:
                            removed[sid] += 1
                except (OSError, ValueError) as exc:
                    if sid is None or sid in session_ids:
                        report(child, str(exc), sid)
        except (OSError, RuntimeError, ValueError) as exc:
            report(directory, str(exc))
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError as exc:
                    report(directory, str(exc))

    if sessions in directories:
        walk(sessions, directories)
    return removed


def prune_expired_private_homes(
    data_dir: Path, groups: Mapping[str, Mapping[str, Any]], *, retention_hours: float, now: float,
    active_home_ids: Collection[str] = (), source_codex_home: Path | None = None,
    load_turn_summary: Callable[[str], Mapping[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Remove only expired session rollouts, not homes or receipts.

    Callers coordinate group snapshots with launch/retention locks. Entries are per unique
    home/session pair, with `removed_files` counting successful unlinks and errors retryable.
    """
    result = {"pruned_sessions": [], "skipped_active": [], "errors": []}
    ttl = _finite_number(retention_hours)
    clock = _finite_number(now)
    if ttl is None or not 0 <= ttl * 3600 < math.inf or clock is None:
        raise ValueError("Retention and clock must be finite, and retention must be non-negative.")
    root = codex_catalog.get_plugin_data_dir(data_dir).absolute()
    ttl_seconds = ttl * 3600
    active_homes = set(active_home_ids)
    refs: dict[tuple[str, str], list[tuple[str, str | None]]] = defaultdict(list)

    def error(home_id: str, sid: str, path: Path, message: str) -> None:
        result["errors"].append({"home_id": home_id, "session_id": sid, "path": str(path), "error": message})

    for group_id, group in sorted(groups.items()):
        mode = group.get("codex_home_mode")
        sid = _session_uuid(group.get("session_id"))
        if sid is None or mode in ("temporary", "shared"):
            continue
        home_id = group.get("home_id")
        if home_id is None:
            home_id = "default"
        try:
            home = codex_catalog.get_private_codex_home_by_id(root, home_id)
        except ValueError as exc:
            error(home_id if isinstance(home_id, str) else "", sid, root, str(exc))
            continue
        try:
            if home_id in active_homes:
                reason = "active_home"
            elif mode != "private":
                reason = "unverified_home_mode"
            else:
                reason = _group_retention_protection(group, clock, ttl_seconds, load_turn_summary)
        except Exception as exc:
            error(home_id, sid, home, f"Cannot verify group {group_id!r}: {exc}")
            reason = "unverified_turn"
        refs[home_id, sid].append((group_id, reason))

    candidates: dict[str, dict[str, str]] = defaultdict(dict)
    for (home_id, sid), entries in sorted(refs.items()):
        protecting = next(((group_id, reason) for group_id, reason in entries if reason is not None), None)
        if protecting is not None:
            group_id, reason = protecting
            result["skipped_active"].append({"home_id": home_id, "session_id": sid, "group_id": group_id, "reason": reason})
        else:
            candidates[home_id][sid] = entries[0][0]

    if not candidates:
        return result
    personal_homes = {Path.home() / ".codex", codex_catalog.get_codex_home(),
                      codex_catalog.get_codex_home(codex_catalog.read_install_receipt().get("codexHome"))}
    if source_codex_home is not None:
        personal_homes.add(source_codex_home)
    for home_id, ids in candidates.items():
        home = codex_catalog.get_private_codex_home_by_id(root, home_id)
        counts = _prune_home_rollouts(root, home, home_id, ids.keys(), personal_homes,
                                      lambda sid, path, msg: error(home_id, sid, path, msg))
        for sid, count in sorted(counts.items()):
            result["pruned_sessions"].append({"home_id": home_id, "session_id": sid,
                                               "group_id": ids[sid], "removed_files": count})
    return result
