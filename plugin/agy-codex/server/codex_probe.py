"""Isolated model connectivity probes and user-confirmed Codex CLI installation."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
import threading
import time
from collections import deque
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import codex_catalog
import codex_run

PROBE_CACHE_FILENAME = "model-probes.json"
_PROBE_LOCK_FILENAME = ".model-probes.lock"
_PROBE_CACHE_LOCK = threading.Lock()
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


def _probe_provider(
    provider: str | None, effective_defaults: Mapping[str, Any], *, model_provider: Any = None,
) -> str | None:
    return _clean_str(provider) or _clean_str(model_provider) or _clean_str(effective_defaults.get("provider"))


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
    """Hash the probed route; callers with model metadata pass its provider when there is no override."""
    effective_provider = _probe_provider(provider, effective_defaults)
    config = next((entry for entry in providers if entry.get("id") == effective_provider), {})
    fields = [model.strip(), effective_provider or "", _normalized_base_url(_clean_str(config.get("base_url"))),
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


def _assert_safe_cache_paths(data_dir: Path) -> None:
    paths = (data_dir, *data_dir.parents, data_dir / PROBE_CACHE_FILENAME, data_dir / _PROBE_LOCK_FILENAME)
    if any(codex_catalog._is_link_or_reparse_point(path) for path in paths):
        raise ValueError("Probe cache paths must not be symbolic links or reparse points.")


@contextmanager
def _probe_cache_lock(data_dir: Path) -> Iterator[None]:
    with _PROBE_CACHE_LOCK:
        _assert_safe_cache_paths(data_dir)
        data_dir.mkdir(parents=True, exist_ok=True)
        lock_path = data_dir / _PROBE_LOCK_FILENAME
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        fd = os.open(lock_path, flags, 0o600)
        try:
            _assert_safe_cache_paths(data_dir)
            lock_stat = os.fstat(fd)
            if not stat.S_ISREG(lock_stat.st_mode) or not os.path.samestat(lock_stat, lock_path.lstat()):
                raise ValueError("Probe cache lock is not a regular file at the expected path.")
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)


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


def attach_probe_states(
    models: list[dict[str, Any]],
    data_dir: Path,
    providers: Sequence[Mapping[str, Any]],
    effective_defaults: Mapping[str, Any],
) -> list[dict[str, Any]]:
    try:
        cache = load_probe_cache(data_dir)
    except (OSError, ValueError):
        cache = {}
    enriched = []
    for model in models:
        slug = _clean_str(model.get("slug")) or ""
        provider = _probe_provider(None, effective_defaults, model_provider=model.get("provider"))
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
        defaults = codex_catalog.resolve_effective_run_config(chome, ddir, enforce_orchestrator_guard=False)
        model_row = next((row for row in defaults["models"] if row["slug"] == model), {})
        provider = _probe_provider(provider, defaults["effective"], model_provider=model_row.get("provider"))
        providers = codex_catalog._collect_providers(defaults["base_cfg"], defaults["worker_cfg"],
                                                    defaults["effective"].get("provider"))
        fingerprint = probe_fingerprint(model, provider, providers, defaults["effective"])
        resolved = codex_catalog.resolve_effective_run_config(
            chome, ddir, cli_model=model, cli_provider=provider, cli_mode="read-only", cli_config_mode="isolated",
        )
        provider = resolved["effective"]["provider"]
        # Hash the precise configuration snapshot passed to the CLI, even if a config changed while resolving.
        providers = codex_catalog._collect_providers(resolved["base_cfg"], resolved["worker_cfg"],
                                                    defaults["effective"].get("provider"))
        fingerprint = probe_fingerprint(model, provider, providers, defaults["effective"])
        with tempfile.TemporaryDirectory(prefix="agy-codex-probe-") as temp_dir:
            cwd = Path(temp_dir)
            output_file = cwd / "output.txt"
            command, _ = codex_run.build_codex_command(
                codex_run.find_codex_bin(), cwd, output_file, codex_home=chome, data_dir=ddir,
                cli_model=model, cli_provider=provider, cli_mode="read-only", cli_config_mode="isolated",
                persist=False, raw=True, search=False, check_git=False, allow_search=False, allow_schema=False,
                probe_minimal=True, resolved_config=resolved,
            )
            env = codex_run.build_worker_env(chome, ddir)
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


class CliInstaller:
    """Manage one user-confirmed install job, with a bounded and sanitized log tail."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._state: dict[str, Any] = {"ok": True, "status": "idle"}
        self._logs: deque[str] = deque(maxlen=80)

    def _snapshot(self) -> dict[str, Any]:
        return {**copy.deepcopy(self._state), "logs": list(self._logs)}

    def start_install(
        self, codex_home: Path | str | None, data_dir: Path | str | None, *, confirm: bool = False,
    ) -> dict[str, Any]:
        if confirm is not True:
            raise ValueError("Explicit user confirmation (confirm=true) is required to install Codex CLI.")
        with self._lock:
            if self._state["status"] == "running":
                return {**self._snapshot(), "already_running": True}
            self._logs.clear()
            npm_bin = codex_run.find_npm_bin()
            if not npm_bin:
                self._state = {
                    "ok": False, "status": "failed",
                    "error": "未检测到 npm，请先安装 Node.js (https://nodejs.org/) 后重试。",
                }
                return dict(self._state)
            chome = codex_run.get_codex_home(codex_home)
            ddir = codex_run.get_plugin_data_dir(data_dir)
            self._state = {"ok": True, "status": "running", "exit_code": None}
            worker = threading.Thread(target=self._install, args=(npm_bin, chome, ddir), daemon=True)
            try:
                worker.start()
            except RuntimeError:
                self._state = {"ok": False, "status": "failed", "error": "无法启动 CLI 安装任务。"}
            return self._snapshot()

    def get_status(self, codex_home: Path | str | None, data_dir: Path | str | None) -> dict[str, Any]:
        with self._lock:
            return self._snapshot()

    def _install(self, npm_bin: str, codex_home: Path, data_dir: Path) -> None:
        state: dict[str, Any] = {"ok": False, "status": "failed", "error": "无法完成 Codex CLI 安装。"}
        try:
            env = codex_run.build_exec_env()
            secrets = sorted(_env_secrets(env), key=len, reverse=True)
            with subprocess.Popen(
                [npm_bin, "install", "-g", "@openai/codex@latest"], shell=False, env=env,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
                **codex_run._silent_subprocess_kwargs(),
            ) as proc:
                assert proc.stdout is not None
                for raw_line in proc.stdout:
                    line = _redact_log(raw_line, secrets)
                    if line:
                        with self._lock:
                            self._logs.append(line[:2048])
                exit_code = proc.wait()
            state["exit_code"] = exit_code
            if exit_code == 0:
                codex_run.clear_cli_probe_cache()
                state = {"ok": True, "status": "completed", "exit_code": exit_code}
                try:
                    state["doctor"] = codex_run.doctor_report(codex_home, data_dir)
                except Exception:
                    state["doctor_error"] = "安装已完成，但无法刷新诊断，请重新检查。"
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            pass
        finally:
            with self._lock:
                self._state = state


_CLI_INSTALLER = CliInstaller()


def start_cli_install(
    codex_home: Path | str | None, data_dir: Path | str | None, *, confirm: bool = False,
) -> dict[str, Any]:
    return _CLI_INSTALLER.start_install(codex_home, data_dir, confirm=confirm)


def get_cli_install_status(codex_home: Path | str | None, data_dir: Path | str | None) -> dict[str, Any]:
    return _CLI_INSTALLER.get_status(codex_home, data_dir)
