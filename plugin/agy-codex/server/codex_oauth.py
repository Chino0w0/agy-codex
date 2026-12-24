"""Official Codex login in a receipt-backed, plugin-owned home."""
from __future__ import annotations

import errno
import json
import os
import re
import subprocess
import threading
import time
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import codex_catalog
import codex_run
from codex_process import child_process_env
from codex_version import SERVER_VERSION
from codex_app_server_client import AppServerClient, AppServerError
from runtime_broker import _FILE_FLAGS, _regular, _verified_fd, _directory

OAUTH_PRIVATE_HOME_ID = "oauth-private"
_MARKER = ".agy-private-oauth.json"
_HANDSHAKE = ".agy-oauth-handshake.json"
_LOGIN_LIMIT = 10 * 60
_HANDSHAKE_TTL = 24 * 60 * 60
_AUTH_URL = re.compile(r"https://auth\.openai\.com/[A-Za-z0-9/?=%&_.~+:-]+")
_OAUTH_QUERY_KEYS = {"response_type", "client_id", "redirect_uri", "scope", "code_challenge",
                     "code_challenge_method", "state", "id_token_add_organizations", "codex_cli_simplified_flow",
                     "originator", "prompt", "audience", "login_hint", "organization_id"}
_ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\x5c))")
_DEVICE_CODE = re.compile(r"(?<![A-Za-z0-9_-])(?!CODEX-HOME)[A-Z0-9]{4,5}-[A-Z0-9]{4,5}(?![A-Za-z0-9_-])")
_ENV_NAMES = frozenset({"PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC", "USERPROFILE", "HOME", "APPDATA",
                        "LOCALAPPDATA", "TEMP", "TMP", "TMPDIR", "LANG", "LC_ALL", "SSL_CERT_FILE",
                        "SSL_CERT_DIR", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY", "BROWSER"})


@dataclass
class _Job:
    home: Path
    source: Path
    fd: int
    device_auth: bool
    proc: subprocess.Popen[str] | None = None
    cancelled: threading.Event = field(default_factory=threading.Event)
    login_url: str | None = None
    device_code: str | None = None


_guard = threading.RLock()
_jobs: dict[Path, _Job] = {}
_outcomes: dict[Path, str] = {}


def private_oauth_env(home: Path) -> dict[str, str]:
    """Exclude inherited API auth and credential-store/endpoint overrides."""
    env = {name: value for name, value in child_process_env().items() if name.upper() in _ENV_NAMES}
    env["NO_COLOR"] = "1"
    env["CODEX_HOME"] = str(home)
    return env


def _source_homes(source: Path | None) -> set[Path]:
    return {Path.home() / ".codex", codex_catalog.get_codex_home(),
            codex_catalog.get_codex_home(codex_catalog.read_install_receipt().get("codexHome")),
            *([source] if source is not None else [])}


def _home(data_dir: Path, home_id: str, source: Path | None = None) -> Path:
    if home_id == "default":
        raise ValueError("the default worker home is not an OAuth login home")
    path = codex_catalog.get_private_codex_home_by_id(data_dir, home_id)
    home = _directory(path, private=True)
    if any(codex_catalog._private_home_overlaps(home, item) for item in _source_homes(source)):
        raise ValueError("OAuth home overlaps personal storage")
    return home


def _receipt(home: Path, home_id: str) -> dict[str, Any]:
    receipt_path = home / codex_catalog.PRIVATE_HOME_RECEIPT
    _regular(receipt_path)
    return codex_catalog._read_private_home_receipt(home, home_id)


def _json(home: Path, name: str) -> dict[str, Any]:
    path = home / name
    _regular(path)
    return codex_catalog._read_private_receipt_json(path)


def _owned(home: Path, home_id: str, source: Path | None = None) -> dict[str, Any]:
    receipt = _receipt(home, home_id)
    marker = _json(home, _MARKER)
    if (marker.get("home_id") != home_id or marker.get("created_at") != receipt["created_at"]
            or not isinstance(marker.get("source"), str) or not Path(marker["source"]).is_absolute()
            or marker.get("kind") != "private-oauth"):
        raise ValueError("invalid OAuth ownership marker")
    recorded_source = Path(marker["source"])
    if codex_catalog._private_home_overlaps(home, recorded_source):
        raise ValueError("OAuth home overlaps recorded personal storage")
    if source is not None and source.resolve() != recorded_source.resolve():
        raise ValueError("OAuth home belongs to a different source home")
    return marker


def _present(home: Path, name: str) -> bool:
    try:
        _regular(home / name)
    except FileNotFoundError:
        return False
    return True


def _lock(home: Path) -> int | None:
    path = home / ".agy-oauth.lock"
    before = None
    with suppress(FileNotFoundError):
        before = _regular(path)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | _FILE_FLAGS, 0o600)
    try:
        _verified_fd(fd, path, before)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _verified_fd(fd, path)
    except OSError as exc:
        os.close(fd)
        if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
            return None
        raise
    except BaseException:
        os.close(fd)
        raise
    return fd


_UI_STATE_MAP = {
    "ready": "ready",
    "login_pending": "running",
    "cancelling": "running",
    "cancelled": "cancelled",
    "login_failed": "error",
    "unsafe_home": "error",
    "not_logged_in": "idle",
    "verification_required": "verification_required",
}


def _response(home_id: str, status: str, *, exists: bool = False, verified: bool = False, **extra: Any) -> dict[str, Any]:
    ready = exists and verified
    ui_state = "ready" if ready else _UI_STATE_MAP.get(status, "idle")
    if ui_state == "ready" and not ready:
        ui_state = "verification_required" if exists else "idle"
    reason_code = extra.get("reason_code")
    login_url = extra.get("login_url")
    device_code = extra.get("device_code")
    message = (f"一次性验证码: {device_code}" if device_code else
               "正在等待官方私有登录完成" if ui_state == "running" else
               "私有独立登录已就绪" if ui_state == "ready" else
               "私有登录校验已过期，请重新验证或重新登录" if ui_state == "verification_required" else
               "已取消私有登录" if ui_state == "cancelled" else
               str(reason_code or status) if ui_state == "error" else None)
    last_error = str(reason_code or status) if ui_state == "error" else None
    private_oauth = {
        "state": ui_state, "status": status, "ready": ready, "home_id": home_id, "auth_exists": exists,
        "login_url": login_url, "device_code": device_code, "message": message,
        "last_error": last_error, "reason_code": reason_code,
    }
    return {
        "ok": ui_state != "error" and not reason_code,
        "home_id": home_id, "status": status, "state": ui_state,
        "auth_exists": exists, "handshake_verified": verified, "ready": ready,
        "message": message, "last_error": last_error, "private_oauth": private_oauth,
        **extra,
    }


def get_private_oauth_status(data_dir: Path, source_codex_home: Path, *, home_id: str = OAUTH_PRIVATE_HOME_ID) -> dict[str, Any]:
    try:
        home = _home(data_dir, home_id, source_codex_home)
        try:
            marker = _owned(home, home_id, source_codex_home)
        except FileNotFoundError:
            if _present(home, "auth.json") or _present(home, _HANDSHAKE):
                raise ValueError("unowned OAuth credentials")
            return _response(home_id, "not_logged_in")
        with _guard:
            if job := _jobs.get(home):
                return _response(home_id, "cancelling" if job.cancelled.is_set() else "login_pending",
                                 exists=_present(home, "auth.json"), login_url=job.login_url, device_code=job.device_code)
            outcome = _outcomes.get(home)
        exists = _present(home, "auth.json")
        verified = False
        if _present(home, _HANDSHAKE):
            receipt = _json(home, _HANDSHAKE)
            when = receipt.get("verified_at")
            verified = (exists and receipt.get("home_created_at") == marker["created_at"]
                        and type(when) in (int, float) and 0 <= time.time() - when <= _HANDSHAKE_TTL)
        if verified:
            status = "ready"
        elif exists:
            status = outcome if outcome in ("login_failed", "cancelled", "unsafe_home") else "verification_required"
        else:
            status = outcome if outcome not in (None, "ready") else "not_logged_in"
        return _response(home_id, status, exists=exists, verified=verified, last_outcome=outcome)
    except (OSError, ValueError, RuntimeError):
        return _response(home_id, "unsafe_home", reason_code="unsafe_private_oauth_home")


def _remove_credentials(home: Path, home_id: str, source: Path | None = None) -> None:
    _directory(home, private=True)
    _owned(home, home_id, source)
    names = [name for name in (_HANDSHAKE, "auth.json") if _present(home, name)]
    if os.name == "posix":
        fd = os.open(home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            if not os.path.samestat(os.fstat(fd), home.lstat()):
                raise ValueError("OAuth home changed")
            for name in names:
                if not os.path.samestat(os.stat(name, dir_fd=fd, follow_symlinks=False), _regular(home / name)):
                    raise ValueError("OAuth file changed")
                os.unlink(name, dir_fd=fd)
        finally:
            os.close(fd)
    else:
        for name in names:
            _directory(home, private=True)
            _owned(home, home_id, source)
            _regular(home / name)
            (home / name).unlink()


def _capture(job: _Job, line: str) -> None:
    # Never retain raw output or arbitrary URLs. OAuth state is needed in the
    # browser URL; it is only returned to the authenticated UI, never logged.
    line = _ANSI.sub("", line)
    with _guard:
        if job.cancelled.is_set():
            return
        for match in _AUTH_URL.finditer(line):
            if job.login_url is not None:
                break
            url = match.group().rstrip(".:,;)")
            parsed = urlsplit(url)
            if len(url) <= 2500 and parsed.netloc == "auth.openai.com" and parsed.path in (
                "/oauth/authorize", "/codex/device", "/activate", "/device",
            ):
                try:
                    pairs = parse_qsl(parsed.query, keep_blank_values=True, max_num_fields=24)
                except ValueError:
                    continue
                if all(key in _OAUTH_QUERY_KEYS for key, _ in pairs):
                    job.login_url = url
                    break
        if job.device_auth and job.device_code is None and (match := _DEVICE_CODE.search(line)):
            job.device_code = match.group()


def _drain_login(job: _Job) -> None:
    assert job.proc is not None and job.proc.stdout is not None
    with job.proc.stdout as stream:
        while line := stream.readline(8192):
            _capture(job, line)


def _verify(job: _Job, launcher: list[str], env: dict[str, str]) -> bool:
    client = AppServerClient([*launcher, "-c", 'cli_auth_credentials_store="file"', "app-server", "--stdio"],
                             cwd=job.home, env=env)
    try:
        client.request("initialize", {"clientInfo": {"name": "agy-codex-oauth", "version": SERVER_VERSION}}, timeout=10)
        client._send({"jsonrpc": "2.0", "method": "initialized"})
        account = client.request("account/read", {"refreshToken": True}, timeout=10).get("account")
        return isinstance(account, dict) and account.get("type") == "chatgpt"
    finally:
        client.close()


def _terminate(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is None:
        codex_run.terminate_process_tree(proc, force=True)
    with suppress(OSError, subprocess.TimeoutExpired):
        proc.wait(timeout=5)


def _finish(job: _Job, home_id: str, launcher: list[str], env: dict[str, str], *, had_auth: bool) -> None:
    outcome = "login_failed"
    try:
        if job.proc is not None:
            reader = threading.Thread(target=_drain_login, args=(job,), daemon=True)
            reader.start()
            try:
                if job.proc.wait(timeout=_LOGIN_LIMIT) != 0:
                    return
            except subprocess.TimeoutExpired:
                _terminate(job.proc)
                return
            finally:
                reader.join(timeout=1)
        if job.cancelled.is_set() or not _present(job.home, "auth.json") or not _verify(job, launcher, env):
            return
        with _guard:
            if not job.cancelled.is_set():
                marker = _owned(job.home, home_id, job.source)
                codex_catalog.atomic_write_text(job.home / _HANDSHAKE, json.dumps({
                    "home_created_at": marker["created_at"], "verified_at": time.time(),
                }) + "\n")
                outcome = "ready"
    except (AppServerError, OSError, ValueError, RuntimeError):
        pass
    finally:
        with _guard:
            if job.cancelled.is_set():
                outcome = "cancelled"
            if not had_auth and outcome != "ready":
                with suppress(OSError, ValueError, RuntimeError):
                    _remove_credentials(job.home, home_id, job.source)
            _jobs.pop(job.home, None)
            _outcomes[job.home] = outcome
            os.close(job.fd)


def start_private_oauth_login(data_dir: Path, source_codex_home: Path, *, codex_bin: str | None = None,
                              home_id: str = OAUTH_PRIVATE_HOME_ID, device_auth: bool = False) -> dict[str, Any]:
    if type(device_auth) is not bool:
        raise ValueError("device_auth must be a boolean")
    with _guard:
        fd = None
        proc = None
        launch_attempted = False
        try:
            home = _home(data_dir, home_id, source_codex_home)
            if home in _jobs:
                return get_private_oauth_status(data_dir, source_codex_home, home_id=home_id)
            launcher = codex_run._codex_launcher(codex_bin or codex_run.find_codex_bin())
            if os.name == "nt" and Path(launcher[0]).suffix.lower() in (".cmd", ".bat"):
                return _response(home_id, "login_failed", reason_code="native_codex_required")
            home, _ = codex_catalog.ensure_private_codex_home_with_receipt(data_dir, source_codex_home, home_id=home_id)
            fd = _lock(home)
            if fd is None:
                return _response(home_id, "login_pending")
            try:
                _owned(home, home_id, source_codex_home)
            except FileNotFoundError:
                if _present(home, "auth.json") or _present(home, _HANDSHAKE):
                    raise ValueError("unowned OAuth credentials")
                receipt = _receipt(home, home_id)
                codex_catalog.atomic_write_text(home / _MARKER, json.dumps({"kind": "private-oauth", "home_id": home_id,
                    "created_at": receipt["created_at"], "source": str(source_codex_home.resolve())}) + "\n")
            current = get_private_oauth_status(data_dir, source_codex_home, home_id=home_id)
            if current["ready"] or current["status"] == "unsafe_home":
                return current
            had_auth = current["auth_exists"]
            # 首次过期先尝试刷新；用户选择设备码或上次验证失败后，才重置已核验归属的私有凭据。
            if had_auth and (device_auth or current["status"] == "login_failed"):
                _remove_credentials(home, home_id, source_codex_home)
                had_auth = False
            env = private_oauth_env(home)
            launch_attempted = True
            if not had_auth:
                cmd = [*launcher, "-c", 'cli_auth_credentials_store="file"', "login"]
                if device_auth:
                    cmd.append("--device-auth")
                flags = ({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt"
                         else {"start_new_session": True})
                proc = subprocess.Popen(cmd, cwd=home, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                        stderr=subprocess.STDOUT, encoding="utf-8", errors="replace", **flags)
            job = _Job(home, source_codex_home, fd, device_auth, proc=proc)
            _jobs[home] = job
            threading.Thread(target=_finish, args=(job, home_id, launcher, env), kwargs={"had_auth": had_auth},
                             daemon=True).start()
            fd = None  # Ownership transferred to the watcher.
            return _response(home_id, "login_pending", exists=had_auth, login_url=None, device_code=None)
        except (OSError, ValueError, RuntimeError):
            if launch_attempted:
                _jobs.pop(home, None)
                if proc is not None:
                    _terminate(proc)
                    with suppress(OSError, ValueError, RuntimeError):
                        _remove_credentials(home, home_id, source_codex_home)
                _outcomes[home] = "login_failed"
            return _response(home_id, "login_failed" if launch_attempted else "unsafe_home",
                             reason_code="oauth_launch_failed" if launch_attempted else "unsafe_private_oauth_home")
        finally:
            if fd is not None:
                os.close(fd)


def cancel_private_oauth_login(data_dir: Path, *, home_id: str = OAUTH_PRIVATE_HOME_ID) -> dict[str, Any]:
    try:
        home = _home(data_dir, home_id)
        with _guard:
            job = _jobs.get(home)
            if job is None:
                return _response(home_id, "not_running")
            job.cancelled.set()
        if job.proc is not None:
            _terminate(job.proc)
        return _response(home_id, "cancelling")
    except (OSError, ValueError, RuntimeError):
        return _response(home_id, "unsafe_home", reason_code="unsafe_private_oauth_home")


def logout_private_oauth(data_dir: Path, *, home_id: str = OAUTH_PRIVATE_HOME_ID) -> dict[str, Any]:
    try:
        home = _home(data_dir, home_id)
        with _guard:
            if home in _jobs:
                return _response(home_id, "login_pending", reason_code="cancel_login_first")
            try:
                _owned(home, home_id)
            except FileNotFoundError:
                if _present(home, "auth.json") or _present(home, _HANDSHAKE):
                    raise ValueError("unowned OAuth credentials")
                return _response(home_id, "not_logged_in")
            fd = _lock(home)
            if fd is None:
                return _response(home_id, "login_pending", reason_code="cancel_login_first")
            try:
                _remove_credentials(home, home_id)
                _outcomes.pop(home, None)
            finally:
                os.close(fd)
        return _response(home_id, "not_logged_in")
    except (OSError, ValueError, RuntimeError):
        return _response(home_id, "unsafe_home", reason_code="unsafe_private_oauth_home")
