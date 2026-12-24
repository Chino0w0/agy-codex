"""Bounded, read-only projection of progress for authorized model status and wait calls."""
from __future__ import annotations

import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import codex_briefs
import codex_catalog
import codex_handoff
import codex_run


PULSE_FIELDS = frozenset({
    'latest_commentary', 'recent_steps', 'latest_event', 'guidance_seq', 'consecutive_command_failures',
    'live_touched_files', 'live_touched_files_more',
})


_UNTRUSTED_RUN_FIELDS = PULSE_FIELDS | {'recent_errors', 'health_reason'}


def without_pulse(payload: dict[str, Any], *, keep_diagnostics: bool = False) -> dict[str, Any]:
    """Other MCP tools may embed run snapshots in groups/sessions. Keep their old contract."""
    result = payload
    hidden = PULSE_FIELDS if keep_diagnostics else _UNTRUSTED_RUN_FIELDS
    if 'run_id' in payload and hidden.intersection(payload):
        result = {k: v for k, v in payload.items() if k not in hidden}
    for key in ('runs', 'sessions', 'groups', 'items'):
        items = payload.get(key)
        if isinstance(items, list):
            if result is payload:
                result = dict(payload)
            result[key] = [without_pulse(item, keep_diagnostics=keep_diagnostics)
                           if isinstance(item, dict) else item for item in items]
    return result


def _line(value, limit, secrets):
    return codex_briefs._brief(codex_run.redact_credentials_text(value, extra_secrets=secrets), limit)


def project_pulse(run: dict[str, Any], secrets: tuple[str, ...]) -> None:
    """Only called on a fresh, authorized projection. Never trust paths cached in state.json."""
    run.pop('live_touched_files', None)
    run.pop('live_touched_files_more', None)
    if run.get('status') != 'running':
        for key in PULSE_FIELDS:
            run.pop(key, None)
        return
    run.pop('live_diff_preview', None)
    run.pop('live_plan_preview', None)
    run.pop('events', None)
    for key in ('guidance_seq', 'consecutive_command_failures'):
        if type(run.get(key)) is not int or run[key] < 0:
            run.pop(key, None)
    latest = run.pop('latest_event', None)
    if isinstance(latest, dict) and latest.get('kind') in (
        'command', 'tool', 'commentary', 'plan', 'error', 'file_change', 'session', 'turn_done',
    ):
        event = {'kind': latest['kind']}
        if text := _line(latest.get('text'), 120, secrets):
            event['text'] = text
        run['latest_event'] = event
    for key, limit in (('latest_commentary', 160), ('health_reason', 180), ('in_flight_command', 120)):
        if key in run and run[key] is not None:
            run[key] = _line(run[key], limit, secrets)
    for key, count, limit in (('recent_steps', 3, 120), ('recent_errors', 5, 300)):
        items = run.get(key)
        if isinstance(items, list):
            run[key] = [line for value in items[-count:] if (line := _line(value, limit, secrets))]
        else:
            run.pop(key, None)


def _sample_paths(root: Path, path: Path, secrets: tuple[str, ...]):
    # 只认插件创建的独立工作树。拒绝链接、主仓库及能把 Git 重定向到其他目录的环境。
    if (not path.is_absolute() or path.parent != root or path.resolve() != path
            or any(os.environ.get(key) for key in ('GIT_DIR', 'GIT_WORK_TREE', 'GIT_COMMON_DIR', 'GIT_INDEX_FILE'))):
        return None
    codex_catalog._check_private_directory_chain(path)
    dot_git = path / '.git'
    if not dot_git.is_file() or dot_git.is_symlink():
        return None
    rc, data, truncated = codex_run.run_git_limited(
        path, ['--no-optional-locks', '-c', 'core.fsmonitor=false', 'status', '--porcelain=v1', '-z',
               '--untracked-files=all', '--ignore-submodules=dirty'], max_bytes=512 * 1024, timeout=2,
    )
    if rc or truncated or (data and not data.endswith(b'\0')):
        return None
    paths = []
    total = 0
    records = iter(data.split(b'\0'))
    for record in records:
        if not record:
            continue
        if len(record) < 4 or record[2] != 32:
            return None
        # porcelain -z 将新路径放在前面，重命名/复制的第二段是旧路径，不是另一条记录。
        if b'R' in record[:2] or b'C' in record[:2]:
            if not next(records, None):
                return None
        name = record[3:].decode('utf-8', errors='replace')
        if Path(name).anchor or '..' in Path(name).parts or codex_handoff._is_sensitive_relpath(name):
            continue
        total += 1
        if len(paths) < 10:
            paths.append(_line(codex_handoff._redact_patch_text(name), 120, secrets))
    return tuple(paths), total - len(paths)


class LiveWorktreeFiles:
    """Reserve a sample in memory. Slow Git must never serialize concurrent status readers."""

    def __init__(self, data_dir: Path):
        self.root = (Path(data_dir) / 'worktrees').resolve()
        self._lock = threading.Lock()
        self._cache = {}

    def attach(self, run: dict[str, Any], secrets: tuple[str, ...]) -> None:
        wt = run.get('worktree')
        if (run.get('authorized') is not True or run.get('status') != 'running' or run.get('mode') != 'write'
                or not isinstance(wt, dict) or not isinstance(wt.get('path'), str) or wt['path'] != run.get('cwd')):
            return
        rid, path = run['run_id'], Path(wt['path'])
        now = time.monotonic()
        with self._lock:
            cached = self._cache.get(rid)
            sample = cached is None or now - cached[0] >= 5
            if sample:
                if len(self._cache) >= 256:
                    self._cache = {key: row for key, row in self._cache.items() if now - row[0] < 5}
                    if len(self._cache) >= 256:
                        return
                self._cache[rid] = (now, path, None)
            elif cached[1] != path:
                return
            else:
                result = cached[2]
        if sample:
            try:
                result = _sample_paths(self.root, path, secrets)
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                result = None
            with self._lock:
                if self._cache.get(rid, (None,))[0] == now:
                    self._cache[rid] = (now, path, result)
        if result is not None:
            paths, more = result
            run['live_touched_files'] = list(paths)
            if more:
                run['live_touched_files_more'] = more
