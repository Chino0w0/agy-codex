"""Isolated model connectivity probes and user-confirmed Codex CLI installation."""

from __future__ import annotations

import codecs
import hashlib
import json
import os
import queue
import re
import stat
import subprocess
import tempfile
import threading
import time
import uuid
import weakref
from collections import deque
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, unquote, urlsplit, urlunsplit

import codex_catalog
import codex_run

PROBE_CACHE_FILENAME = "model-probes.json"
_PROBE_LOCK_FILENAME = ".model-probes.lock"
_PROBE_CACHE_LOCK = threading.Lock()
CLI_INSTALL_STATE_FILENAME = "cli-install-state.json"
_CLI_INSTALL_LOCK_FILENAME = ".cli-install.lock"
_CLI_INSTALL_LOCK = threading.Lock()
CLI_INSTALL_TIMEOUT_SEC = 300
_CLI_INSTALL_STALE_SEC = 360
_CLI_INSTALL_FLUSH_SEC = 0.5
_INSTALL_CHUNK_BYTES = 4096
_INSTALL_PENDING_CHARS = 8192
_PROBE_FIELDS = ("status", "latency_ms", "observed_model", "error_category", "error_summary", "checked_at", "fingerprint")
_IDENTIFIER = re.compile(r"[A-Za-z0-9_.][A-Za-z0-9._/:@+-]{0,255}")
_ANSI = re.compile(r"\x1b(?:\][^\x07\x1b]*(?:\x07|\x1b\\)|\[[0-?]*[ -/]*[@-~]|[@-_])")
_SECRET_TOKEN = re.compile(
    r"\b(?:(?:Bearer|Basic)\s+[^\s,;\"']+|(?:sk-|npm_|ghp_|github_pat_)[\w-]+"
    r"|eyJ[\w-]+\.[\w-]+\.[\w-]+)", re.I,
)
_SECRET_FIELD = re.compile(
    r"(\b(?:[\w-]*[-_])?(?:api[-_]?key|_?auth(?:[-_]?token)?|token|password|passwd|secret|authorization)"
    r"[\"']?\s*[:=]\s*)(?:(?:Bearer|Basic)\s+[^\s,;\"']+|\"[^\"]*\"|'[^']*'|[^\s,;}]+)", re.I,
)
_URL = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s<>\"']+")


def _clean_str(value: Any) -> str | None:
    return (value.strip() or None) if isinstance(value, str) else None


def _normalized_base_url(value: str | None) -> str:
    if not value:
        return ""
    try:
        parts = urlsplit(value)
        netloc = parts.netloc.rsplit("@", 1)[-1].lower()
        return urlunsplit((parts.scheme.lower(), netloc, parts.path.rstrip("/"), "", ""))
    except ValueError:
        return ""


def probe_fingerprint(
    model: str,
    provider: str | None,
    providers: Sequence[Mapping[str, Any]],
    effective_defaults: Mapping[str, Any],
) -> str:
    """Hash the selected route without storing provider configuration in the probe cache."""
    effective_provider = codex_catalog.resolve_effective_provider(
        provider, base_provider=effective_defaults.get("provider"),
    )
    # Discovery can omit the built-in provider when a custom provider is active.
    builtin = {"wire_api": "responses"} if effective_provider == "openai" else {}
    config = next((entry for entry in providers if entry.get("id") == effective_provider), builtin)
    route = config.get("probe_base_url_digest") or codex_catalog._probe_base_url_digest(
        config.get("base_url"),
        config.get("query_params") if isinstance(config.get("query_params"), Mapping) else None,
    )
    fields = [model.strip(), effective_provider, route,
              _clean_str(config.get("wire_api")) or "", _clean_str(config.get("env_key")) or ""]
    return hashlib.sha256(json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()


def _redact_log(text: str, secrets: Sequence[str] = ()) -> str:
    text = _ANSI.sub("", text)
    text = re.sub(r"[\x00-\x1f\x7f-\x9f\u00b7]", " ", text)
    # Strip URL credentials and whole queries, even when the parameter name looks innocuous.
    text = _URL.sub(lambda match: _normalized_base_url(match[0]) or "<redacted>", text)
    text = _SECRET_FIELD.sub(r"\1<redacted>", text)
    text = _SECRET_TOKEN.sub("<redacted>", text)
    for secret in secrets:
        text = text.replace(secret, "<redacted>")
    return text.strip()


def _env_secrets(env: Mapping[str, str]) -> set[str]:
    return {value for key, value in env.items() if len(value) >= 4 and codex_catalog.is_sensitive_key(key)}


def _safe_identifier(value: Any) -> str | None:
    value = _clean_str(value)
    if value and "://" not in value and _IDENTIFIER.fullmatch(value) and not _SECRET_TOKEN.search(value):
        return value
    return None


def _assert_safe_cache_paths(data_dir: Path, *filenames: str) -> None:
    filenames = filenames or (PROBE_CACHE_FILENAME, _PROBE_LOCK_FILENAME)
    paths = (data_dir, *data_dir.parents, *(data_dir / name for name in filenames))
    if any(codex_catalog._is_link_or_reparse_point(path) for path in paths):
        raise ValueError("Cache paths must not be symbolic links or reparse points.")


@contextmanager
def _cache_file_lock(data_dir: Path, state_name: str, lock_name: str) -> Iterator[None]:
    _assert_safe_cache_paths(data_dir, state_name, lock_name)
    data_dir.mkdir(parents=True, exist_ok=True)
    lock_path = data_dir / lock_name
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(lock_path, flags, 0o600)
    try:
        lock_stat = os.fstat(fd)
        if not stat.S_ISREG(lock_stat.st_mode):
            raise ValueError("Cache lock is not a regular file.")
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX)
        _assert_safe_cache_paths(data_dir, state_name, lock_name)
        if not os.path.samestat(lock_stat, lock_path.lstat()):
            raise ValueError("Cache lock is not at the expected path.")
        yield
    finally:
        os.close(fd)


@contextmanager
def _probe_cache_lock(data_dir: Path) -> Iterator[None]:
    with _PROBE_CACHE_LOCK, _cache_file_lock(data_dir, PROBE_CACHE_FILENAME, _PROBE_LOCK_FILENAME):
        yield


def load_probe_cache(data_dir: Path) -> dict[str, dict[str, Any]]:
    """Read the last atomic cache snapshot without creating any files."""
    data_dir = data_dir.absolute()
    _assert_safe_cache_paths(data_dir)
    raw = codex_catalog._read_json_object(data_dir / PROBE_CACHE_FILENAME, reject_symlink=True)
    return {key: value for key, value in raw.items() if isinstance(value, dict)}


def save_probe_result(data_dir: Path, model: str, record: dict[str, Any]) -> None:
    """Atomically upsert a probe result while holding the process and thread locks."""
    if not (model := _safe_identifier(model)):
        raise ValueError("Invalid model identifier for probe cache.")
    data_dir = data_dir.absolute()
    # Only persist public result fields, never raw subprocess output or provider configuration.
    safe_record = {key: record[key] for key in ("ok", "model", "provider", *_PROBE_FIELDS)
                   if key in record and type(record[key]) in (str, bool, int, float, type(None))}
    for key, value in safe_record.items():
        if isinstance(value, str):
            safe_record[key] = _redact_log(value)
    with _probe_cache_lock(data_dir):
        cache = load_probe_cache(data_dir)
        cache[model] = safe_record
        codex_catalog.atomic_write_text(data_dir / PROBE_CACHE_FILENAME,
                                        json.dumps(cache, ensure_ascii=False, allow_nan=False, indent=2) + "\n")


class _UnspecifiedProvider:
    pass


_UNSPECIFIED_PROVIDER = _UnspecifiedProvider()


def attach_probe_states(
    models: list[dict[str, Any]],
    data_dir: Path,
    providers: Sequence[Mapping[str, Any]],
    effective_defaults: Mapping[str, Any],
    *,
    workbench_default_provider: str | None = None,
    fallback_provider: str | None | _UnspecifiedProvider = _UNSPECIFIED_PROVIDER,
) -> list[dict[str, Any]]:
    if workbench_default_provider is None:
        wb_cfg = codex_catalog.load_workbench_config(data_dir)
        workbench_default_provider = (wb_cfg.get("defaults") or {}).get("provider")
    if fallback_provider is _UNSPECIFIED_PROVIDER:
        # Modern discovery includes the worker/base fallback; older callers can only supply their default.
        fallback_provider = effective_defaults.get("fallback_provider", effective_defaults.get("provider"))
    try:
        cache = load_probe_cache(data_dir)
    except (OSError, ValueError):
        cache = {}
    enriched = []
    for model in models:
        slug = _clean_str(model.get("slug")) or ""
        provider = codex_catalog.resolve_effective_provider(
            workbench_default_provider=workbench_default_provider,
            model_row_provider=model.get("provider"),
            base_provider=fallback_provider,
        )
        fingerprint = probe_fingerprint(slug, provider, providers, effective_defaults)
        record = cache.get(slug, {})
        if record.get("fingerprint") == fingerprint and record.get("status") in ("verified", "failed"):
            state = {key: record.get(key) for key in _PROBE_FIELDS}
        else:
            state = dict.fromkeys(_PROBE_FIELDS)
            state.update(status="untested", fingerprint=fingerprint)
        enriched.append({**model, "probe": state})
    return enriched


_PROBE_ERRORS = (
    ("auth_error", r"\b(?:401|403|unauthorized|invalid[_ -]api[_ -]key|authentication|login)\b",
     "身份验证失败，请检查 Codex 登录状态或模型提供方凭据。"),
    ("model_not_found", r"\b(?:404|model[_ -]not[_ -]found|does not exist|not found|unsupported[_ -]model)\b",
     "未找到目标模型，或当前提供方不支持此模型。"),
    ("rate_limited", r"\b(?:429|rate[_ -]limit\w*|quota)\b", "请求已被限流或配额不足，请稍后重试。"),
    ("network_error", r"\b(?:connection(?:error)?|failed to connect|network is unreachable|dns|econnrefused|tls|ssl|502|503|504|socket)\b",
     "无法连接模型提供方，请检查网络和服务地址。"),
)


def classify_probe_error(output: str, exit_code: int | None, timed_out: bool) -> tuple[str, str]:
    """Use localized, fixed summaries so even unrecognized credential formats cannot leak."""
    if timed_out:
        return "timeout", "模型连通性探测超时，请检查网络后重试。"
    for category, pattern, summary in _PROBE_ERRORS:
        if re.search(pattern, output, re.I) or (exit_code is not None and re.search(pattern, str(exit_code))):
            return category, summary
    return "cli_error", "Codex CLI 未能完成探测，请检查 CLI 和模型配置。"


def _parse_probe_events(stdout: str) -> tuple[str | None, list[str], bool, bool]:
    observed_model = None
    errors = []
    completed = terminal_failure = False
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(event, dict):
            continue
        for item in (event, event.get("response"), event.get("turn"), event.get("session")):
            if isinstance(item, dict):
                observed_model = (_safe_identifier(item.get("observed_model"))
                                  or _safe_identifier(item.get("model")) or observed_model)
        event_type = event.get("type")
        if event_type in ("turn.failed", "response.failed", "error"):
            # Keep status codes and nested error messages for classification, not persistence.
            errors.append(line)
            terminal_failure |= event_type != "error"
        elif event_type == "turn.completed":
            completed = True
        elif event_type == "item.completed":
            item = event.get("item")
            completed |= isinstance(item, dict) and item.get("type") == "agent_message" and bool(item.get("text"))
    return observed_model, errors, completed, terminal_failure


def _run_probe(argv: list[str], *, cwd: Path, env: dict[str, str], timeout: int) -> tuple[str, str, int | None, bool]:
    kwargs = codex_run._silent_subprocess_kwargs()
    kwargs["stdin"] = subprocess.PIPE
    if os.name != "nt":
        kwargs["start_new_session"] = True
    with subprocess.Popen(argv, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, shell=False,
                          text=True, encoding="utf-8", errors="replace", **kwargs) as proc:
        try:
            stdout, stderr = proc.communicate("Reply with OK.", timeout=timeout)
            return stdout, stderr, proc.returncode, False
        except subprocess.TimeoutExpired:
            codex_run.terminate_process_tree(proc, force=True)
            try:
                stdout, stderr = proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                stdout, stderr = "", ""
            return stdout, stderr, proc.returncode, True


def probe_model_connectivity(
    codex_home: Path | str | None,
    data_dir: Path | str | None,
    *,
    model: str,
    provider: str | None = None,
    timeout: int = 25,
) -> dict[str, Any]:
    """Probe without the run manager, workbench history, or persisted Codex sessions."""
    if not (model := _safe_identifier(model)) or model in _env_secrets(os.environ):
        raise ValueError("A valid, non-empty model identifier is required.")
    if isinstance(provider, str) and not provider.strip():
        provider = None
    if provider is not None and not (provider := _safe_identifier(provider)):
        raise ValueError("Invalid provider identifier.")
    timeout = min(60, max(5, int(timeout)))
    chome = codex_run.get_codex_home(codex_home).absolute()
    ddir = codex_run.get_plugin_data_dir(data_dir).absolute()
    _assert_safe_cache_paths(ddir)
    started_at = time.monotonic()
    fingerprint = probe_fingerprint(model, provider, (), {})
    observed_model = None
    error_category = error_summary = None
    try:
        resolved = codex_catalog.resolve_effective_run_config(
            chome, ddir, cli_model=model, cli_provider=provider, cli_mode="read-only", cli_config_mode="isolated",
        )
        provider = resolved["effective"]["provider"]
        # Hash the same configuration snapshot that will be passed to the CLI.
        providers = codex_catalog._collect_providers(resolved["base_cfg"], resolved["worker_cfg"], provider)
        fingerprint = probe_fingerprint(model, provider, providers, {})
        with tempfile.TemporaryDirectory(prefix="agy-codex-probe-") as temp_dir:
            cwd = Path(temp_dir)
            output_file = cwd / "output.txt"
            secret_env: dict[str, str] = {}
            command, _ = codex_run.build_codex_command(
                codex_run.find_codex_bin(), cwd, output_file, codex_home=chome, data_dir=ddir,
                cli_model=model, cli_provider=provider, cli_mode="read-only", cli_config_mode="isolated",
                persist=False, raw=True, search=False, check_git=False, allow_search=False, allow_schema=False,
                probe_minimal=True, resolved_config=resolved, out_secret_env=secret_env,
            )
            env = codex_run.build_worker_env(chome, ddir)
            env.update(secret_env)
            stdout, stderr, exit_code, timed_out = _run_probe(command, cwd=cwd, env=env, timeout=timeout)
            observed_model, errors, completed, terminal_failure = _parse_probe_events(stdout)
            if observed_model:
                config = codex_catalog._merged_provider_config(resolved["base_cfg"], resolved["worker_cfg"], provider)
                secrets = _env_secrets(env)
                if env_key := _clean_str(config.get("env_key")):
                    secrets.add(env.get(env_key, ""))
                for key, value in config.items():
                    if isinstance(value, str) and codex_catalog.is_sensitive_key(key):
                        secrets.add(value)
                    elif isinstance(value, dict) and key in ("http_headers", "query_params"):
                        secrets.update(item for item in value.values() if isinstance(item, str))
                if base_url := _clean_str(config.get("base_url")):
                    try:
                        url = urlsplit(base_url)
                        secrets.update(value for _, value in parse_qsl(url.query))
                        secrets.update(unquote(value) for value in (url.username, url.password) if value)
                    except ValueError:
                        pass
                if observed_model in secrets:
                    observed_model = None
            output = ""
            if not codex_catalog._is_link_or_reparse_point(output_file) and output_file.is_file():
                with output_file.open(encoding="utf-8", errors="replace") as stream:
                    output = stream.read(4096)
            if timed_out or exit_code != 0 or terminal_failure or (errors and not completed) or not (completed or output.strip()):
                error_category, error_summary = classify_probe_error(
                    "\n".join(errors or [stderr, stdout, output]), exit_code, timed_out,
                )
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        error_category, error_summary = classify_probe_error("", None, False)

    ok = error_category is None
    result = {
        "ok": ok, "status": "verified" if ok else "failed", "model": model, "provider": provider,
        "observed_model": observed_model, "latency_ms": round((time.monotonic() - started_at) * 1000),
        "error_category": error_category, "error_summary": error_summary, "checked_at": time.time(),
        "fingerprint": fingerprint,
    }
    save_probe_result(ddir, model, result)
    return result


_CLI_INSTALL_IDLE = {
    "ok": True, "status": "idle", "owner_pid": None, "started_at": None, "updated_at": None,
    "exit_code": None, "logs": [], "error": None, "doctor": None, "doctor_error": None,
}


@contextmanager
def _cli_install_lock(data_dir: Path) -> Iterator[None]:
    with _CLI_INSTALL_LOCK, _cache_file_lock(data_dir, CLI_INSTALL_STATE_FILENAME, _CLI_INSTALL_LOCK_FILENAME):
        yield


def _read_cli_install_state(data_dir: Path) -> dict[str, Any]:
    saved = codex_catalog._read_json_object(data_dir / CLI_INSTALL_STATE_FILENAME, reject_symlink=True)
    return {**_CLI_INSTALL_IDLE, "logs": [], **saved}


def _write_cli_install_state(data_dir: Path, state: dict[str, Any]) -> None:
    state["updated_at"] = time.time()
    codex_catalog.atomic_write_text(data_dir / CLI_INSTALL_STATE_FILENAME,
                                    json.dumps(state, ensure_ascii=False, allow_nan=False, indent=2) + "\n")


def _pid_is_verified_alive(pid: Any, create_time: Any) -> bool:
    if type(pid) is not int or pid <= 0 or create_time is None:
        return False
    return codex_run.process_identity_status(pid, create_time) == "verified"


def _pid_is_still_active(pid: Any, create_time: Any = None) -> bool:
    if type(pid) is not int or pid <= 0:
        return False
    if create_time is not None:
        return codex_run.process_identity_status(pid, create_time) in ("verified", "unverified")
    return codex_run.is_pid_alive(pid)


def _recover_cli_install_state(data_dir: Path) -> dict[str, Any]:
    """Read and recover an interrupted job while holding the state lock."""
    state = _read_cli_install_state(data_dir)
    if state["status"] == "running":
        now = time.time()
        started_at = state["started_at"]
        # Never mark a kernel-verified live install subprocess failed or start a duplicate global npm install.
        install_verified = _pid_is_verified_alive(
            state.get("install_pid"), state.get("install_pid_create_time"),
        )
        within_window = type(started_at) in (int, float) and now - _CLI_INSTALL_STALE_SEC <= started_at <= now
        still_active = install_verified or (
            within_window and (
                _pid_is_still_active(state.get("owner_pid"), state.get("owner_process_create_time"))
                or _pid_is_still_active(state.get("install_pid"), state.get("install_pid_create_time"))
            )
        )
        if not still_active:
            state.update(
                ok=False, status="failed", install_pid=None, install_pid_create_time=None,
                error="上次 CLI 安装进程异常退出或已超时，请重试。",
            )
            _write_cli_install_state(data_dir, state)
    return state


def _cli_install_snapshot(state: dict[str, Any]) -> dict[str, Any]:
    return {key: state[key] for key in _CLI_INSTALL_IDLE}


def _redact_install_diagnostics(value: Any, secrets: Sequence[str]) -> Any:
    """Keep the shape of the doctor report without persisting URL queries or environment secrets."""
    if isinstance(value, dict):
        return {key: _redact_install_diagnostics(item, secrets) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact_install_diagnostics(item, secrets) for item in value]
    return _redact_log(value, secrets) if isinstance(value, str) else value


class _InstallLogTail:
    def __init__(self, secrets: Sequence[str]) -> None:
        self.lines: deque[str] = deque(maxlen=80)
        self.pending = ""
        self.secrets = secrets

    def feed(self, text: str, *, eof: bool = False) -> bool:
        parts = re.split(r"[\r\n]", text)
        changed = False
        for idx, part in enumerate(parts):
            # Once full, ignore the rest of this line until its delimiter.
            self.pending += part[:_INSTALL_PENDING_CHARS - len(self.pending)]
            if idx < len(parts) - 1 or eof:
                line = _redact_log(self.pending, self.secrets)
                self.pending = ""
                if line:
                    self.lines.append(line[:2048])
                    changed = True
        return changed


_WINDOWS_JOBS_LOCK = threading.Lock()
_WINDOWS_INSTALL_JOBS: weakref.WeakKeyDictionary[Any, int] = weakref.WeakKeyDictionary()


def _win32_job_api() -> Any | None:
    if os.name != "nt":
        return None
    import ctypes
    import ctypes.wintypes as wt

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.argtypes = [wt.LPVOID, wt.LPCWSTR]
    kernel32.CreateJobObjectW.restype = wt.HANDLE
    kernel32.SetInformationJobObject.argtypes = [wt.HANDLE, wt.DWORD, wt.LPVOID, wt.DWORD]
    kernel32.SetInformationJobObject.restype = wt.BOOL
    kernel32.AssignProcessToJobObject.argtypes = [wt.HANDLE, wt.HANDLE]
    kernel32.AssignProcessToJobObject.restype = wt.BOOL
    kernel32.TerminateJobObject.argtypes = [wt.HANDLE, wt.UINT]
    kernel32.TerminateJobObject.restype = wt.BOOL
    kernel32.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wt.HANDLE
    kernel32.Thread32First.argtypes = [wt.HANDLE, wt.LPVOID]
    kernel32.Thread32First.restype = wt.BOOL
    kernel32.Thread32Next.argtypes = [wt.HANDLE, wt.LPVOID]
    kernel32.Thread32Next.restype = wt.BOOL
    kernel32.OpenThread.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    kernel32.OpenThread.restype = wt.HANDLE
    kernel32.ResumeThread.argtypes = [wt.HANDLE]
    kernel32.ResumeThread.restype = wt.DWORD
    kernel32.CloseHandle.argtypes = [wt.HANDLE]
    kernel32.CloseHandle.restype = wt.BOOL
    return kernel32


def _resume_windows_process_threads(pid: int) -> bool:
    """Resume the primary thread of a newly created CREATE_SUSPENDED Windows process."""
    import ctypes
    import ctypes.wintypes as wt

    class _THREADENTRY32(ctypes.Structure):
        _fields_ = [
            ("dwSize", wt.DWORD), ("cntUsage", wt.DWORD), ("th32ThreadID", wt.DWORD),
            ("th32OwnerProcessID", wt.DWORD), ("tpBasePri", wt.LONG), ("tpDeltaPri", wt.LONG),
            ("dwFlags", wt.DWORD),
        ]

    kernel32 = _win32_job_api()
    if kernel32 is None:
        return False
    invalid_handle = ctypes.c_void_p(-1).value
    snap = kernel32.CreateToolhelp32Snapshot(0x00000004, 0)  # TH32CS_SNAPTHREAD
    if snap in (None, 0, invalid_handle):
        return False
    resumed = 0
    try:
        entry = _THREADENTRY32()
        entry.dwSize = ctypes.sizeof(entry)
        if kernel32.Thread32First(snap, ctypes.byref(entry)):
            while True:
                if int(entry.th32OwnerProcessID) == pid:
                    th = kernel32.OpenThread(0x0002, False, int(entry.th32ThreadID))  # THREAD_SUSPEND_RESUME
                    if not th:
                        return False
                    try:
                        prev_count = int(kernel32.ResumeThread(th))
                    finally:
                        kernel32.CloseHandle(th)
                    # prev_count == 0xFFFFFFFF is an error; prev_count > 1 means the thread remains suspended.
                    if prev_count == 0xFFFFFFFF or prev_count > 1:
                        return False
                    if prev_count == 1:
                        resumed += 1
                if not kernel32.Thread32Next(snap, ctypes.byref(entry)):
                    break
    finally:
        kernel32.CloseHandle(snap)
    return resumed > 0


def _attach_windows_job(proc: Any, *, required: bool = False) -> int | None:
    """Bind a Windows subprocess tree to a KILL_ON_JOB_CLOSE Job Object so descendants survive no timeout or exit."""
    if os.name != "nt":
        return None
    raw_handle = getattr(proc, "_handle", None)
    if not isinstance(raw_handle, int) or raw_handle <= 0:
        return None
    with _WINDOWS_JOBS_LOCK:
        if existing := _WINDOWS_INSTALL_JOBS.get(proc):
            return existing
    import ctypes
    import ctypes.wintypes as wt

    class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wt.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wt.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wt.DWORD),
            ("SchedulingClass", wt.DWORD),
        ]

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    kernel32 = _win32_job_api()
    if kernel32 is None:
        if required:
            raise OSError("Windows Job Object API is unavailable.")
        return None
    job = kernel32.CreateJobObjectW(None, None)
    if not job:
        if required:
            raise OSError("CreateJobObjectW failed.")
        return None
    try:
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
            raise OSError("SetInformationJobObject failed.")
        if not kernel32.AssignProcessToJobObject(job, int(raw_handle)):
            raise OSError("AssignProcessToJobObject failed.")
    except OSError:
        kernel32.CloseHandle(job)
        if required:
            raise
        return None
    with _WINDOWS_JOBS_LOCK:
        _WINDOWS_INSTALL_JOBS[proc] = int(job)
    return int(job)


def _terminate_windows_job(proc: Any) -> bool:
    with _WINDOWS_JOBS_LOCK:
        job = _WINDOWS_INSTALL_JOBS.pop(proc, None)
    if not job:
        return False
    kernel32 = _win32_job_api()
    if kernel32 is None:
        return False
    try:
        return bool(kernel32.TerminateJobObject(job, 1))
    finally:
        kernel32.CloseHandle(job)


def _close_windows_job(proc: Any) -> None:
    with _WINDOWS_JOBS_LOCK:
        job = _WINDOWS_INSTALL_JOBS.pop(proc, None)
    if not job:
        return
    kernel32 = _win32_job_api()
    if kernel32 is not None:
        kernel32.CloseHandle(job)


def _launch_popen_in_windows_job(cmd: list[str], env: dict[str, str] | None = None) -> subprocess.Popen[bytes]:
    """Launch a subprocess bound to a Windows Job Object BEFORE its primary thread runs any instruction."""
    kwargs = codex_run._silent_subprocess_kwargs()
    if os.name == "nt":
        kwargs["creationflags"] = int(kwargs.get("creationflags", 0)) | 0x00000004  # CREATE_SUSPENDED
    else:
        kwargs["start_new_session"] = True
    popen_kwargs: dict[str, Any] = {
        "shell": False, "stdout": subprocess.PIPE, "stderr": subprocess.STDOUT, "bufsize": 0, **kwargs,
    }
    if env is not None:
        popen_kwargs["env"] = env
    proc = subprocess.Popen(cmd, **popen_kwargs)
    if os.name == "nt" and isinstance(getattr(proc, "_handle", None), int) and proc._handle > 0:
        try:
            _attach_windows_job(proc, required=True)
            if not _resume_windows_process_threads(int(proc.pid)):
                raise OSError("Failed to resume suspended Windows CLI installer thread.")
        except Exception:
            _terminate_windows_job(proc)
            try:
                proc.kill()
                proc.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                pass
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except OSError:
                    pass
            raise
    return proc


def _launch_cli_install(npm_bin: str, env: dict[str, str]) -> subprocess.Popen[bytes]:
    return _launch_popen_in_windows_job([npm_bin, "install", "-g", "@openai/codex@latest"], env=env)


class CliInstaller:
    """Manage user-confirmed installs with a shared job record per data directory."""

    def __init__(self, *, timeout: float = CLI_INSTALL_TIMEOUT_SEC) -> None:
        self._timeout = timeout

    def start_install(
        self, codex_home: Path | str | None, data_dir: Path | str | None, *, confirm: bool = False,
    ) -> dict[str, Any]:
        if confirm is not True:
            raise ValueError("Explicit user confirmation (confirm=true) is required to install Codex CLI.")
        chome = codex_run.get_codex_home(codex_home).absolute()
        ddir = codex_run.get_plugin_data_dir(data_dir).absolute()
        with _cli_install_lock(ddir):
            previous = _recover_cli_install_state(ddir)
            if previous["status"] == "running":
                return {**_cli_install_snapshot(previous), "already_running": True}
            owner_pid = os.getpid()
            state = {
                **_CLI_INSTALL_IDLE, "logs": [], "started_at": time.time(),
                "owner_pid": owner_pid,
                "owner_process_create_time": codex_run.get_process_create_time(owner_pid),
                "install_pid": None,
                "install_pid_create_time": None,
                "job_id": uuid.uuid4().hex,
            }
            npm_bin = codex_run.find_npm_bin()
            if not npm_bin:
                state.update(ok=False, status="failed", error="未检测到 npm，请先安装 Node.js (https://nodejs.org/) 后重试。")
                _write_cli_install_state(ddir, state)
                return _cli_install_snapshot(state)
            state["status"] = "running"
            _write_cli_install_state(ddir, state)
            worker = threading.Thread(target=self._install, args=(npm_bin, chome, ddir, state["job_id"]), daemon=True)
            try:
                worker.start()
            except RuntimeError:
                state.update(ok=False, status="failed", error="无法启动 CLI 安装任务。")
                _write_cli_install_state(ddir, state)
            return _cli_install_snapshot(state)

    def get_status(
        self, codex_home: Path | str | None, data_dir: Path | str | None, *, read_only: bool = False,
    ) -> dict[str, Any]:
        if read_only:
            return {**_CLI_INSTALL_IDLE, "logs": []}
        ddir = codex_run.get_plugin_data_dir(data_dir).absolute()
        _assert_safe_cache_paths(ddir, CLI_INSTALL_STATE_FILENAME, _CLI_INSTALL_LOCK_FILENAME)
        # A status request before any install should not create an unclaimed data directory.
        if not (ddir / _CLI_INSTALL_LOCK_FILENAME).exists() and not (ddir / CLI_INSTALL_STATE_FILENAME).exists():
            return {**_CLI_INSTALL_IDLE, "logs": []}
        with _cli_install_lock(ddir):
            return _cli_install_snapshot(_recover_cli_install_state(ddir))

    def _publish(self, data_dir: Path, job_id: str, **fields: Any) -> bool:
        with _cli_install_lock(data_dir):
            state = _read_cli_install_state(data_dir)
            if state.get("job_id") != job_id or state["status"] != "running":
                return False  # A stale job must not overwrite its replacement.
            state.update(fields)
            _write_cli_install_state(data_dir, state)
            return True

    def _capture_output(self, proc: subprocess.Popen[bytes], tail: _InstallLogTail,
                        data_dir: Path, job_id: str, deadline: float) -> int:
        assert proc.stdout is not None
        stream = proc.stdout
        chunks: queue.Queue[bytes | Exception | None] = queue.Queue(maxsize=8)
        stop = threading.Event()

        def send(chunk: bytes | Exception | None) -> bool:
            while not stop.is_set():
                try:
                    chunks.put(chunk, timeout=0.1)
                    return True
                except queue.Full:
                    pass
            return False

        def read_stdout() -> None:
            try:
                with stream:
                    while not stop.is_set() and (chunk := stream.read(_INSTALL_CHUNK_BYTES)):
                        if not send(chunk):
                            return
            except Exception as exc:
                send(exc)
            finally:
                send(None)

        # Pipe reads can block on both Windows and POSIX, so keep the deadline in this thread.
        reader = threading.Thread(target=read_stdout, daemon=True)
        try:
            reader.start()
        except RuntimeError:
            stream.close()
            raise
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        dirty = False
        next_flush = time.monotonic()
        try:
            while True:
                now = time.monotonic()
                if now >= deadline:
                    raise subprocess.TimeoutExpired(proc.args, self._timeout)
                if dirty and now >= next_flush:
                    if not self._publish(data_dir, job_id, logs=list(tail.lines)):
                        raise RuntimeError("CLI install is no longer current.")
                    dirty = False
                    next_flush = time.monotonic() + _CLI_INSTALL_FLUSH_SEC
                    continue
                wait_until = min(deadline, next_flush) if dirty else deadline
                try:
                    chunk = chunks.get(timeout=max(0, wait_until - now))
                except queue.Empty:
                    continue
                if chunk is None:
                    tail.feed(decoder.decode(b"", final=True), eof=True)
                    break
                if isinstance(chunk, Exception):
                    raise chunk
                dirty |= tail.feed(decoder.decode(chunk))
            # The subprocess may close stdout well before it exits.
            return proc.wait(timeout=max(0, deadline - time.monotonic()))
        finally:
            stop.set()

    def _install(self, npm_bin: str, codex_home: Path, data_dir: Path, job_id: str) -> None:
        state: dict[str, Any] = {"ok": False, "status": "failed", "error": "无法完成 Codex CLI 安装。"}
        tail = _InstallLogTail(())
        proc = None
        try:
            deadline = time.monotonic() + self._timeout
            env = codex_run.build_exec_env()
            secrets = sorted(_env_secrets(env), key=len, reverse=True)
            tail = _InstallLogTail(secrets)
            with _cli_install_lock(data_dir):
                current = _read_cli_install_state(data_dir)
                if current.get("job_id") != job_id or current["status"] != "running":
                    return
                proc = _launch_cli_install(npm_bin, env)
                _attach_windows_job(proc, required=True)
                install_pid = proc.pid if type(getattr(proc, "pid", None)) is int and proc.pid > 0 else None
                install_create_time = codex_run.get_process_create_time(install_pid) if install_pid is not None else None
                current.update(install_pid=install_pid, install_pid_create_time=install_create_time)
                _write_cli_install_state(data_dir, current)
            exit_code = self._capture_output(proc, tail, data_dir, job_id, deadline)
            state["exit_code"] = exit_code
            if exit_code == 0:
                codex_run.clear_cli_probe_cache()
                state.update(ok=True, status="completed", error=None)
                try:
                    state["doctor"] = _redact_install_diagnostics(codex_run.doctor_report(codex_home, data_dir), secrets)
                except Exception:
                    state["doctor_error"] = "安装已完成，但无法刷新诊断，请重新检查。"
        except subprocess.TimeoutExpired:
            state["error"] = f"Codex CLI 安装超时（{self._timeout:g} 秒），请重试。"
            if proc is not None:
                self._terminate(proc)
                state["exit_code"] = proc.returncode
        except Exception:
            if proc is not None:
                self._terminate(proc)
        finally:
            if proc is not None:
                _close_windows_job(proc)
            self._publish(data_dir, job_id, install_pid=None, install_pid_create_time=None,
                          logs=list(tail.lines), **state)

    @staticmethod
    def _terminate(proc: subprocess.Popen[bytes]) -> None:
        try:
            already_exited = os.name == "nt" and proc.poll() is not None
            codex_run.terminate_process_tree(proc, force=True)
            killed_via_job = _terminate_windows_job(proc)
            if not killed_via_job and already_exited and type(getattr(proc, "pid", None)) is int and proc.pid > 0:
                codex_run.terminate_process_tree(proc.pid, force=True)
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
                proc.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                pass
        except OSError:
            pass


_CLI_INSTALLER = CliInstaller()


def start_cli_install(
    codex_home: Path | str | None, data_dir: Path | str | None, *, confirm: bool = False,
) -> dict[str, Any]:
    return _CLI_INSTALLER.start_install(codex_home, data_dir, confirm=confirm)


def get_cli_install_status(
    codex_home: Path | str | None, data_dir: Path | str | None, *, read_only: bool = False,
) -> dict[str, Any]:
    return _CLI_INSTALLER.get_status(codex_home, data_dir, read_only=read_only)
