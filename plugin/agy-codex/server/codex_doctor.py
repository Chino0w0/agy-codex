#!/usr/bin/env python3
"""Image-attachment validation and local Codex environment diagnostics."""

from __future__ import annotations

import ctypes
import functools
import json
import os
import ntpath
import re
import shlex
import stat
import subprocess as _stdlib_subprocess
import sys
import tempfile
from collections.abc import Mapping
from contextlib import ExitStack
from ctypes import wintypes
from pathlib import Path
from typing import Any

import codex_catalog
import codex_telemetry
from codex_process import (
    _CLI_PROBE_CACHE,
    _DEFAULT_RUN_CAPABILITIES,
    _SubprocessProxy,
    _facade,
    _facade_compatible,
    _silent_subprocess_kwargs,
    find_codex_bin,
    find_npm_bin,
    probe_cli_capabilities,
)
from codex_git import build_exec_env, build_worker_env, find_git_bin

subprocess = _SubprocessProxy()


def _core_proxy(name):
    def proxy(*args, **kwargs):
        facade = _facade()
        if facade is None:
            import codex_run as facade
        return getattr(facade, name)(*args, **kwargs)
    return proxy

get_codex_home = _core_proxy("get_codex_home")
get_plugin_data_dir = _core_proxy("get_plugin_data_dir")
sanitize_command_for_meta = _core_proxy("sanitize_command_for_meta")
build_codex_command = _core_proxy("build_codex_command")
_SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_SCHEMA = (
    _SCRIPT_DIR / "handoff_schema.json"
    if (_SCRIPT_DIR / "handoff_schema.json").is_file()
    else _SCRIPT_DIR.parent / "resources" / "handoff_schema.json"
)


@_facade_compatible("_check_image_path_syntax")
def _check_image_path_syntax(path: str, label: str) -> None:
    if not isinstance(path, str) or not path.strip() or "\0" in path:
        raise ValueError(f"{label} must be a local file path.")
    windows_path = path.replace(chr(92), "/")
    if windows_path.startswith(("//", "/??/")):
        raise ValueError(f"{label} must not be a UNC/network or Windows device path.")
    if (":" in re.sub(r"^[A-Za-z]:/", "", windows_path) or re.search(
        r"(?:^|/)(?:con|prn|aux|nul|conin\$|conout\$|com[1-9¹²³]|lpt[1-9¹²³])(?:[. :/]|$)", windows_path, re.I,
    )):
        raise ValueError(f"{label} must be a local file path, not a Windows device or ADS path.")

@_facade_compatible("_windows_drive_is_remote")
def _windows_drive_is_remote(drive: str) -> bool:
    if os.name != "nt" or not drive:
        return False
    drive_type = ctypes.windll.kernel32.GetDriveTypeW
    drive_type.argtypes = (wintypes.LPCWSTR,)
    drive_type.restype = wintypes.UINT
    return drive_type(drive + "/") == 4  # DRIVE_REMOTE

@_facade_compatible("check_image_inputs")
def check_image_inputs(images: list[str] | None, cwd: Path | str, add_dir: list[str] | None = None) -> None:
    if images is None:
        return
    if not isinstance(images, list) or len(images) > 4:
        raise ValueError("images must be a list of at most 4 local image paths.")
    if images:
        labeled = [(image, f"Image {index}") for index, image in enumerate(images, 1)]
        labeled.extend((root, "Image authorization root") for root in (str(cwd), *(add_dir or ())))
        for path, label in labeled:
            _check_image_path_syntax(path, label)
        # 盘符映射不是 UNC 字符串，不通过 resolve/open 探测它是否为远程盘。
        drives = {drive.upper() for path, _ in labeled if (drive := ntpath.splitdrive(path)[0])}
        if any(_windows_drive_is_remote(drive) for drive in drives):
            raise ValueError("Image attachments must not use a mapped network drive.")

@_facade_compatible("_open_local_image")
def _open_local_image(path: Path, flags: int) -> int:
    if os.open not in os.supports_dir_fd or not hasattr(os, "O_NOFOLLOW"):
        return os.open(path, flags)
    # 相对目录 FD 逐级打开，拒绝校验后被替换的上级符号链接。
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(path.anchor, directory_flags)
    try:
        for name in path.parts[1:-1]:
            child = os.open(name, directory_flags, dir_fd=parent)
            os.close(parent)
            parent = child
        return os.open(path.name, flags, dir_fd=parent)
    finally:
        os.close(parent)

@_facade_compatible("_image_fd_matches_path")
def _image_fd_matches_path(fd: int, path: Path, info: os.stat_result, opened_at: os.stat_result) -> bool:
    if os.name != "nt":
        return os.path.samestat(info, opened_at)
    import msvcrt

    # Windows 无 O_NOFOLLOW/dir_fd；以现有句柄的最终路径核对真实打开的文件。
    get_final_path = ctypes.windll.kernel32.GetFinalPathNameByHandleW
    get_final_path.argtypes = (wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD)
    get_final_path.restype = wintypes.DWORD
    buffer = ctypes.create_unicode_buffer(32768)
    length = get_final_path(msvcrt.get_osfhandle(fd), buffer, len(buffer), 0)
    if not 0 < length < len(buffer):
        return False
    return Path(buffer.value.removeprefix(chr(92) * 2 + "?" + chr(92))) == path

@_facade_compatible("_check_no_remote_reparse_ancestors")
def _check_no_remote_reparse_ancestors(candidate: Path, label: str, *, _depth: int = 0) -> None:
    if _depth > 16:
        raise ValueError(f"{label} traverses too many symbolic links.")
    absolute = candidate.absolute()
    parts = absolute.parts
    if not parts:
        return
    cur = Path(parts[0])
    for part in parts[1:]:
        cur = cur / part
        try:
            st = cur.lstat()
        except OSError:
            break
        is_reparse = stat.S_ISLNK(st.st_mode) or bool(
            getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        )
        if not is_reparse:
            continue
        try:
            target = os.readlink(cur)
        except OSError as exc:
            raise ValueError(f"{label} traverses an unreadable reparse point.") from exc
        cleaned = target
        if cleaned.startswith("\\\\?\\UNC\\") or cleaned.startswith("//?/UNC/"):
            raise ValueError(f"{label} must not point to a network path.")
        if cleaned.startswith("\\\\?\\") and len(cleaned) >= 6 and cleaned[5] == ":":
            cleaned = cleaned[4:]
        _check_image_path_syntax(cleaned, label)
        drive = ntpath.splitdrive(cleaned)[0].upper()
        if drive and _windows_drive_is_remote(drive):
            raise ValueError(f"{label} must not point to a mapped network drive.")
        next_target = Path(cleaned) if Path(cleaned).is_absolute() else (cur.parent / cleaned)
        _check_no_remote_reparse_ancestors(next_target, label, _depth=_depth + 1)

@_facade_compatible("validate_image_attachments")
def validate_image_attachments(
    images: list[str] | None, cwd: Path, add_dir: list[str] | None = None, staging_dir: Path | None = None,
) -> list[dict[str, Any]]:
    check_image_inputs(images, cwd, add_dir)
    if not images:
        return []
    if staging_dir is not None:
        _check_image_path_syntax(str(staging_dir), "Image staging directory")
        staging_dir = staging_dir.absolute()
        if _windows_drive_is_remote(staging_dir.drive):
            raise ValueError("Image staging directory must not use a mapped network drive.")
        if "," in str(staging_dir):
            raise ValueError("Image staging directory must not contain commas.")
    _check_no_remote_reparse_ancestors(cwd, "Image authorization root")
    for extra in add_dir or ():
        _check_no_remote_reparse_ancestors(cwd / extra, "Image authorization root")
    for index, image in enumerate(images, 1):
        _check_no_remote_reparse_ancestors(cwd / image, f"Image {index}")
    roots = [cwd.resolve(), *((cwd / path).resolve() for path in add_dir or [])]
    limit = 10 * 1024 * 1024
    total = 0
    metadata = []
    for index, image in enumerate(images, 1):
        label = f"Image {index}"
        try:
            path = (cwd / image).resolve(strict=True)
            if not any(path.is_relative_to(root) for root in roots):
                raise ValueError(f"{label} is outside the authorized working directories.")
            flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
            flags |= getattr(os, "O_NOFOLLOW", 0)
            with os.fdopen(_open_local_image(path, flags), "rb", buffering=0) as stream:
                info = os.fstat(stream.fileno())
                opened_at = path.lstat()
                if (not stat.S_ISREG(info.st_mode) or not stat.S_ISREG(opened_at.st_mode)
                        or getattr(opened_at, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                        or not _image_fd_matches_path(stream.fileno(), path, info, opened_at)
                        or path.resolve(strict=True) != path):
                    raise ValueError(f"{label} must be a readable regular file in an authorized directory.")
                quota = min(limit, 2 * limit - total)
                limit_error = (f"{label} exceeds 10 MiB." if quota == limit
                               else "Image attachments exceed 20 MiB in total.")
                if info.st_size > quota:
                    raise ValueError(limit_error)
                header = stream.read(min(8, quota + 1))
                if len(header) > quota:
                    raise ValueError(limit_error)
                if header == b"\x89PNG\r\n\x1a\n":
                    mime, ext = "image/png", ".png"
                elif header.startswith(b"\xff\xd8\xff"):
                    mime, ext = "image/jpeg", ".jpg"
                else:
                    raise ValueError(f"{label} is not a PNG or JPEG file.")
                staged = staging_dir / f"img_{index:02d}{ext}" if staging_dir is not None else None
                tmp = None
                size = len(header)
                try:
                    with ExitStack() as output:
                        sink = None
                        if staged is not None:
                            staging_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                            if codex_catalog._is_link_or_reparse_point(staging_dir):
                                raise ValueError("Image staging directory must not be linked.")
                            sink = output.enter_context(tempfile.NamedTemporaryFile(dir=staging_dir, delete=False))
                            tmp = Path(sink.name)
                            sink.write(header)
                        # 只转存已验证打开的 FD；多读一字节仅用于拒绝 fstat 后增长的文件。
                        while chunk := stream.read(min(64 * 1024, quota - size + 1)):
                            size += len(chunk)
                            if size > quota:
                                raise ValueError(limit_error)
                            if sink is not None:
                                sink.write(chunk)
                    if tmp is not None:
                        os.replace(tmp, staged)
                finally:
                    if tmp is not None:
                        tmp.unlink(missing_ok=True)
        except (OSError, RuntimeError) as exc:
            raise ValueError(f"{label} could not be read or staged as a regular file.") from exc
        total += size
        attachment = {"path": str(path), "name": path.name, "size": size, "mime": mime}
        if staged is not None:
            attachment["staged_path"] = str(staged)
        metadata.append(attachment)
    return metadata

@_facade_compatible("preview_command_report")
def preview_command_report(
    codex_home: Path | str | None = None,
    data_dir: Path | str | None = None,
    *,
    model: str | None = None,
    provider: str | None = None,
    effort: str | None = None,
    preset: str | None = None,
    config_mode: str | None = None,
    mode: str | None = None,
) -> dict[str, Any]:
    """Build a dry-run preview of the redacted Codex command and resolved config."""
    try:
        codex_bin = find_codex_bin()
    except FileNotFoundError:
        codex_bin = "codex"

    cmd, meta = build_codex_command(
        codex_bin,
        Path("."),
        Path("output.json"),
        codex_home=codex_home,
        data_dir=data_dir,
        cli_model=model,
        cli_provider=provider,
        cli_effort=effort,
        preset=preset,
        cli_mode=mode,
        cli_config_mode=config_mode,
        check_git=False,
        quiet=True,
    )
    redacted_cmd = sanitize_command_for_meta(cmd, has_prompt=False)
    return {
        "command": redacted_cmd,
        "command_line": " ".join(
            shlex.quote(tok) if os.name != "nt" else (f'"{tok}"' if " " in tok else tok)
            for tok in redacted_cmd
        ),
        **meta,
    }

@_facade_compatible("doctor_report")
def doctor_report(
    codex_home: Path | str | None = None,
    data_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Validate local prerequisites and return structured health check report (secrets redacted)."""
    chome = get_codex_home(codex_home)
    ddir = get_plugin_data_dir(data_dir)
    env = build_exec_env()
    checks: dict[str, dict[str, Any]] = {}
    all_required_ok = True

    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    checks["python"] = {
        "ok": sys.version_info >= (3, 11),
        "required": True,
        "version": py_ver,
        "tomllib_available": codex_catalog.tomllib is not None,
    }
    if not checks["python"]["ok"]:
        all_required_ok = False

    npm_bin = find_npm_bin(env)
    npm_ver: str | None = None
    if npm_bin:
        try:
            npm = subprocess.run(
                [npm_bin, "--version"], env=env, shell=False, capture_output=True,
                text=True, encoding="utf-8", errors="replace", timeout=5, **_silent_subprocess_kwargs(),
            )
            version = npm.stdout.strip()
            if npm.returncode == 0 and re.fullmatch(r"\d+\.\d+\.\d+(?:[-+][A-Za-z0-9.+-]+)?", version):
                npm_ver = version
        except (OSError, subprocess.SubprocessError):
            pass
    checks["npm"] = {"ok": bool(npm_bin), "required": False, "path": npm_bin, "version": npm_ver}

    codex_bin: str | None = None
    try:
        codex_bin = find_codex_bin()
        capabilities = probe_cli_capabilities(codex_bin, env=build_worker_env(chome, ddir))
        missing_required = sorted(_DEFAULT_RUN_CAPABILITIES - set(capabilities["flags"]))
        capabilities = {
            **capabilities,
            "default_run_supported": capabilities["probed"] and not missing_required,
            "missing_required": missing_required,
        }
        checks["codex_bin"] = {
            "ok": capabilities["version_ok"] and capabilities["default_run_supported"],
            "required": True,
            "path": codex_bin,
            "version": capabilities["version"],
            "capabilities": capabilities,
        }
    except Exception as exc:
        checks["codex_bin"] = {"ok": False, "required": True, "path": codex_bin, "error": str(exc)}
    if not checks["codex_bin"]["ok"]:
        all_required_ok = False

    # Config + catalog + models discovery
    base_cfg_path = chome / "config.toml"
    worker_cfg_path = chome / "worker.config.toml"
    _, base_err = codex_catalog.load_toml_file(base_cfg_path)
    _, worker_err = codex_catalog.load_toml_file(worker_cfg_path)

    disc: dict[str, Any] = {}
    iso_meta: dict[str, Any] = {}
    cfg_err: str | None = None
    if codex_catalog.tomllib is not None and not base_err and not worker_err:
        try:
            disc = codex_catalog.discover_models_and_config(chome, ddir)
            cfg_err = disc.get("workbench_config", {}).get("_config_error")
            if not cfg_err:
                _, iso_meta = codex_catalog.collect_isolated_overrides(chome, ddir)
        except Exception as exc:
            cfg_err = str(exc)

    config_ok = codex_catalog.tomllib is not None and not (base_err or worker_err or cfg_err)
    checks["config"] = {
        "ok": config_ok,
        "required": True,
        "codex_home": str(chome),
        "data_dir": str(ddir),
        "config_toml_exists": base_cfg_path.is_file(),
        "worker_config_exists": worker_cfg_path.is_file(),
        "catalog_mode": disc.get("catalog_mode"),
        "catalog_path": disc.get("catalog_path"),
        "catalog_loaded": bool(disc.get("catalog_loaded")),
        "models_cache_loaded": bool(disc.get("models_cache_loaded")),
        "all_models_count": disc.get("all_models_count", 0),
        "visible_models_count": disc.get("visible_models_count", 0),
        "hidden_models_count": disc.get("hidden_models_count", 0),
        "providers": disc.get("providers", []),
        "effective_defaults": disc.get("effective_defaults", {}),
        "redacted_overrides": iso_meta.get("redacted_overrides", {}),
        "warnings": (disc.get("warnings") or []) + (iso_meta.get("warnings") or []),
        "error": base_err or worker_err or cfg_err,
    }
    if not config_ok:
        all_required_ok = False

    auth_file = chome / "auth.json"
    try:
        auth_exists = auth_file.is_file() and auth_file.stat().st_size > 0
    except OSError:
        auth_exists = False
    auth = codex_catalog.check_active_provider_auth(chome, ddir, env=env)
    has_provider_auth = auth["ok"] and auth["source"] not in (
        "auth.json",
        "auth_not_required",
        "anonymous_endpoint",
    )
    checks["auth"] = {
        **auth,
        "required": not has_provider_auth
        and auth["source"] not in ("auth_not_required", "anonymous_endpoint"),
        "auth_json_exists": auth_exists,
        "provider_auth_configured": has_provider_auth,
        "path": str(auth_file),
        "hint": None if auth["ok"] else "Run 'codex login' or configure provider env_key/token in config.toml.",
    }
    if not auth["ok"]:
        all_required_ok = False

    # Schema
    schema_ok = False
    schema_err: str | None = None
    if DEFAULT_SCHEMA.is_file():
        try:
            json.loads(DEFAULT_SCHEMA.read_text(encoding="utf-8"))
            schema_ok = True
        except Exception as exc:
            schema_err = str(exc)
    else:
        schema_err = "Schema file missing"
    checks["schema"] = {
        "ok": schema_ok,
        "required": True,
        "path": str(DEFAULT_SCHEMA),
        "error": schema_err,
    }
    if not schema_ok:
        all_required_ok = False

    # Git (optional, required for --worktree)
    git_bin = find_git_bin(env)
    git_ok = False
    git_ver: str | None = None
    if git_bin:
        try:
            gp = subprocess.run(
                [git_bin, "--version"],
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
                **_silent_subprocess_kwargs(),
            )
            git_ok = gp.returncode == 0
            git_ver = gp.stdout.strip()
        except Exception:
            git_ok = False
    checks["git"] = {"ok": git_ok, "required": False, "path": git_bin, "version": git_ver}

    # Local SQLite telemetry status (optional)
    db_path = codex_telemetry.find_latest_state_db(chome)
    checks["telemetry_db"] = {
        "ok": db_path is not None,
        "required": False,
        "path": str(db_path) if db_path else None,
        "hint": None if db_path else "No local state_*.sqlite found yet (optional).",
    }

    if not codex_bin:
        status, title, detail = "missing_cli", "尚未安装 Codex CLI", "安装 Codex CLI 后重新检查。"
    elif not checks["codex_bin"]["ok"]:
        status, title, detail = "outdated_cli", "需要升级 Codex CLI", "当前版本无法运行隔离的 Codex 任务，请升级后重试。"
    elif not (checks["python"]["ok"] and config_ok and schema_ok) or auth["source"] == "config":
        status, title, detail = "config_error", "配置需要修复", "检查下方诊断，修复配置或本地运行环境后重试。"
    elif not auth["ok"]:
        status, title, detail = "missing_auth", "未检测到 Codex 登录凭据", "运行 codex login 或设置当前模型提供方的凭据。"
    else:
        status, title, detail = "ready", "Codex CLI 已就绪", "已检测到兼容的 CLI 和可用的身份验证配置。"

    return {
        "ok": all_required_ok,
        "recommended_config_mode": "isolated" if codex_catalog.tomllib is not None else "profile",
        "checks": checks,
        "onboarding": {
            "status": status,
            "title": title,
            "detail": detail,
            "npm_available": bool(npm_bin),
            "npm_path": npm_bin,
            "install_command": "npm install -g @openai/codex",
            "upgrade_command": "npm install -g @openai/codex@latest",
            "docs_url": "https://developers.openai.com/codex/cli/",
        },
    }

@_facade_compatible("run_doctor")
def run_doctor() -> int:
    report = doctor_report()
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1
