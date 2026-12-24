#!/usr/bin/env python3
"""Cross-platform installer for Agy Codex (`agy-codex`).

Installs:
1. The `agy-codex` plugin bundle (`plugin.json`, `mcp_config.json`, `assets/`, `rules/`,
   `skills/`, `server/`) into `$ANTIGRAVITY_PLUGINS_DIR/agy-codex`.
2. The lightweight `worker.config.toml` into `$CODEX_HOME/worker.config.toml` (preserving user edits).
3. Runs `codex_run.py doctor` unless `--skip-doctor` is passed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import runpy
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any


INSTALL_RECEIPT_FILENAME = ".agy-codex-install.json"
DATA_RECEIPT_FILENAME = ".agy-codex-data.json"
SIDECAR_CONFIG = "sidecars/workbench/sidecar.json"
UI_LAYOUTS = ("sidecar-capsule", "mcp-only", "mcp-default")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Install the Agy Codex Antigravity plugin.")
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite existing ~/.codex/worker.config.toml if present.",
    )
    parser.add_argument(
        "--plugins-dir",
        default=None,
        help="Override target Antigravity plugins directory (default: ~/.gemini/config/plugins).",
    )
    parser.add_argument(
        "--codex-home",
        default=None,
        help="Override target Codex home directory (default: ~/.codex).",
    )
    parser.add_argument(
        "--data-dir",
        default=None,
        help="Bind MCP, Sidecar, hooks and doctor to this plugin data directory.",
    )
    parser.add_argument(
        "--skip-doctor",
        action="store_true",
        help="Skip running `codex_run.py doctor` after installation.",
    )
    parser.add_argument(
        "--ui-layout", choices=UI_LAYOUTS,
        help="Keep the installed layout, or choose sidecar-capsule (fresh default) or mcp-only (alias: mcp-default).",
    )
    parser.add_argument("--python", metavar="PATH", help="Bind the plugin to this Python 3.11+ interpreter.")
    parser.add_argument(
        "--rebind-python", action="store_true", help="Only change the Python binding of an installed plugin.",
    )
    parser.add_argument("--commit-sha", default=None, help="Record the source commit in the install receipt.")
    return parser.parse_args()


def _detect_git_commit(repo_root: Path) -> str | None:
    if not (repo_root / ".git").exists():
        return None
    try:
        result = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "HEAD"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="ascii", errors="replace", timeout=5, check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    sha = result.stdout.strip()
    return sha if re.fullmatch(r"[0-9a-fA-F]{40}", sha) else None


def make_executable(path: Path) -> None:
    if os.name != "nt" and path.is_file():
        mode = path.stat().st_mode
        path.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def copy_tree_clean(src: Path, dst: Path, *, skip_files: frozenset[str] = frozenset()) -> list[dict[str, str]]:
    """Copy a directory tree (skipping __pycache__ and optional dev-only filenames) and return receipt entries."""
    receipt_files: list[dict[str, str]] = []
    for root, dirs, files in os.walk(src):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        rel_root = Path(root).relative_to(src)
        target_root = dst / rel_root
        target_root.mkdir(parents=True, exist_ok=True)
        for fname in files:
            if fname.endswith((".pyc", ".pyo")) or fname in skip_files:
                continue
            src_file = Path(root) / fname
            dst_file = target_root / fname
            shutil.copy2(src_file, dst_file)
            rel_path = (rel_root / fname).as_posix()
            receipt_files.append({"path": rel_path, "sha256": sha256_file(dst_file)})
    return receipt_files


def _safe_print(msg: str, *, error: bool = False) -> None:
    stream = sys.stderr if error else sys.stdout
    try:
        print(msg, file=stream, flush=True)
    except UnicodeEncodeError:
        encoding = stream.encoding or "ascii"
        print(msg.encode(encoding, errors="replace").decode(encoding), file=stream, flush=True)


def _is_link_or_reparse_point(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"Invalid JSON constant: {value}")


def _read_object(path: Path) -> dict[str, Any]:
    if _is_link_or_reparse_point(path) or not path.is_file():
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"), parse_constant=_reject_json_constant)
    except (OSError, ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def _read_install_receipt(target: Path) -> dict[str, Any]:
    if _is_link_or_reparse_point(target):
        return {}
    receipt = _read_object(target / INSTALL_RECEIPT_FILENAME)
    # 与运行时的收据校验一致；安装器不导入旧安装目录中的代码。
    if receipt.get("product", receipt.get("name")) != "agy-codex":
        return {}
    if "uiLayout" in receipt and receipt["uiLayout"] not in UI_LAYOUTS:
        return {}
    for key in ("codexHome", "dataDir"):
        if key in receipt:
            path = receipt[key]
            if not isinstance(path, str) or "\0" in path or not Path(path).is_absolute() or ".." in Path(path).parts:
                return {}
    return receipt


def _validate_plugin_target(target: Path, source: Path) -> None:
    if _is_link_or_reparse_point(target):
        raise ValueError(f"Refusing to install over a symlink or reparse point: {target}")
    resolved = target.resolve()
    if resolved.is_relative_to(source) or source.is_relative_to(resolved):
        raise ValueError(f"Refusing to install over the source plugin or an overlapping directory: {target}")
    if not target.exists():
        return
    if not target.is_dir():
        raise ValueError(f"Plugin destination is not a directory: {target}")
    if not any(target.iterdir()):
        return
    if _read_install_receipt(target) or _read_object(target / "plugin.json").get("name") == "agy-codex":
        return
    raise ValueError(f"Refusing to replace a non-empty directory not marked as Agy Codex: {target}")


def _hook_prefix(py_cmd: str, script: Path) -> str:
    if os.name == "nt":
        return f'"{py_cmd}" "{script}" '
    return shlex.join((py_cmd, str(script))) + " "


def _rewrite_hook_commands(node: Any, old_prefix: str, new_prefix: str, env: dict[str, str] | None = None) -> Any:
    if isinstance(node, dict):
        command = node.get("command")
        if isinstance(command, str) and command.startswith(old_prefix):
            result = {**node, "command": new_prefix + command[len(old_prefix):]}
            if env:
                result["env"] = {**node.get("env", {}), **env}
            return result
        return {key: _rewrite_hook_commands(value, old_prefix, new_prefix, env) for key, value in node.items()}
    if isinstance(node, list):
        return [_rewrite_hook_commands(item, old_prefix, new_prefix, env) for item in node]
    return node


def _select_python(explicit_path: str | None) -> str:
    if explicit_path is None:
        return sys.executable
    # 保留虚拟环境解释器所在路径，不能解析符号链接后跳过 pyvenv.cfg。
    command = os.path.abspath(Path(explicit_path).expanduser())
    try:
        result = subprocess.run(
            [command, "-c", "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)"],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(f"Could not run Python interpreter {command}: {exc}") from exc
    if result.returncode:
        raise ValueError(f"Python 3.11+ is required; interpreter check failed: {command}")
    return command


def _write_json(path: Path, payload: Any) -> None:
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def _build_plugin(
    repo_root: Path, src_plugin: Path, stage: Path, target_plugin: Path, *, py_cmd: str,
    profile_meta: dict[str, Any], codex_home: Path | None, data_dir: Path | None, commit_sha: str | None,
    ui_layout: str,
) -> dict[str, Any]:
    plugin_meta = json.loads((src_plugin / "plugin.json").read_text(encoding="utf-8"))
    shutil.copy2(src_plugin / "plugin.json", stage / "plugin.json")

    mcp_cfg = json.loads((src_plugin / "mcp_config.json").read_text(encoding="utf-8"))
    codex_server = mcp_cfg["mcpServers"]["codex"]
    codex_server["command"] = py_cmd
    bindings = {}
    if data_dir is not None:
        # Both transports must point at the same run and configuration store.
        codex_server["args"] = [str(data_dir) if arg == "${PLUGIN_DATA}" else arg for arg in codex_server["args"]]
        bindings["AGY_CODEX_DATA_DIR"] = str(data_dir)
    if codex_home is not None:
        bindings["CODEX_HOME"] = str(codex_home)
    if bindings:
        codex_server.setdefault("env", {}).update(bindings)
    _write_json(stage / "mcp_config.json", mcp_cfg)

    receipt_files = [
        {"path": name, "sha256": sha256_file(stage / name)}
        for name in ("plugin.json", "mcp_config.json")
    ]

    src_hooks = src_plugin / "hooks.json"
    if src_hooks.is_file():
        hooks_cfg = json.loads(src_hooks.read_text(encoding="utf-8"))
        script = target_plugin / "server" / "routing_hook.py"
        _write_json(stage / "hooks.json", _rewrite_hook_commands(
            hooks_cfg, "python3 server/routing_hook.py ", _hook_prefix(py_cmd, script), bindings,
        ))
        receipt_files.append({"path": "hooks.json", "sha256": sha256_file(stage / "hooks.json")})

    subdirs = ("assets", "rules", "skills", "server")
    if ui_layout == "sidecar-capsule":
        subdirs += ("sidecars",)
    for sub in subdirs:
        src_sub = src_plugin / sub
        if src_sub.is_dir():
            skip = frozenset({"README.md"}) if sub == "server" else frozenset()
            for entry in copy_tree_clean(src_sub, stage / sub, skip_files=skip):
                receipt_files.append({"path": f"{sub}/{entry['path']}", "sha256": entry["sha256"]})

    if ui_layout == "sidecar-capsule":
        sidecar_script = Path("server/sidecar_server.py")
        if not (stage / sidecar_script).is_file():
            raise FileNotFoundError(f"Missing sidecar server at {src_plugin / sidecar_script}")
        sidecar_path = stage / SIDECAR_CONFIG
        sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
        sidecar["command"] = py_cmd
        sidecar["args"] = [str(target_plugin / sidecar_script), "--data-dir", str(data_dir)]
        sidecar.setdefault("env", {}).update(bindings)
        _write_json(sidecar_path, sidecar)
        next(item for item in receipt_files if item["path"] == SIDECAR_CONFIG)["sha256"] = sha256_file(sidecar_path)
        make_executable(stage / sidecar_script)

    for script_name in ("mcp_server.py", "codex_run.py", "routing_hook.py"):
        make_executable(stage / "server" / script_name)

    receipt = {
        "product": "agy-codex",
        "name": plugin_meta.get("name", "agy-codex"),
        "version": plugin_meta.get("version", "1.0.0"),
        "installedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "sourceRoot": str(repo_root),
        "pythonExecutable": py_cmd,
        "uiLayout": ui_layout,
        "profileMeta": profile_meta,
        "files": receipt_files,
    }
    if commit_sha:
        receipt["commitSha"] = commit_sha.strip().lower()
    if codex_home is not None:
        receipt["codexHome"] = str(codex_home)
    if data_dir is not None:
        receipt["dataDir"] = str(data_dir)
    return receipt


def _clean_temp_tree(path: Path) -> None:
    retries = 3 if os.name == "nt" else 0
    for attempt in range(retries + 1):
        try:
            shutil.rmtree(path)
            return
        except OSError as exc:
            if attempt == retries:
                _safe_print(f"Warning: Could not clean temporary directory {path}: {exc}", error=True)
                return
        time.sleep(0.1)


def _unlink_temp_file(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        _safe_print(f"Warning: Could not clean temporary file {path}: {exc}", error=True)


def _copy_file_atomically(src: Path, dst: Path) -> None:
    fd, name = tempfile.mkstemp(prefix=f".{dst.name}-", dir=dst.parent)
    temp = Path(name)
    try:
        os.close(fd)
        shutil.copy2(src, temp)
        os.replace(temp, dst)
    finally:
        temp.unlink(missing_ok=True)


def _stale_managed_path(target: Path, relative: str) -> Path | None:
    parts = relative.split("/")
    if any(not part or part in (".", "..") or any(c in part for c in "\\:\x00") for part in parts):
        return None
    if Path(relative) == Path(INSTALL_RECEIPT_FILENAME):
        return None
    path = target
    for part in parts:
        path /= part
        if _is_link_or_reparse_point(path):
            return None
    return path if path.is_file() and path.resolve().is_relative_to(target.resolve()) else None


@contextmanager
def _sync_staged_in_place(stage: Path, target_plugin: Path, backup: Path) -> Iterator[None]:
    """保留原地同步的回滚副本，直到 profile 和安装收据全部提交。"""
    old_files = _read_install_receipt(target_plugin).get("files")
    old_managed = {
        Path(item["path"]): item["path"] for item in old_files
        if isinstance(item, dict) and isinstance(item.get("path"), str) and "\x00" not in item["path"]
    } if isinstance(old_files, list) else {}
    new_managed: set[Path] = set()
    changes: list[tuple[Path, Path | None]] = []
    new_dirs: list[Path] = []
    backup.mkdir()
    keep_backup = False

    def snapshot(dst: Path) -> Path | None:
        if not dst.exists():
            return None
        saved = backup / dst.relative_to(target_plugin)
        saved.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(dst, saved)
        return saved

    try:
        for root, _, files in os.walk(stage):
            rel_root = Path(root).relative_to(stage)
            dst_dir = target_plugin / rel_root
            if _is_link_or_reparse_point(dst_dir):
                raise ValueError(f"Refusing to sync into symlink or reparse point: {dst_dir}")
            if not dst_dir.is_dir():
                dst_dir.mkdir()
                new_dirs.append(dst_dir)
            for fname in files:
                dst = dst_dir / fname
                if _is_link_or_reparse_point(dst):
                    raise ValueError(f"Refusing to overwrite symlink or reparse point: {dst}")
                saved = snapshot(dst)
                _copy_file_atomically(Path(root) / fname, dst)
                changes.append((dst, saved))
                new_managed.add(rel_root / fname)

        for relative in sorted(old_managed.keys() - new_managed):
            stale = _stale_managed_path(target_plugin, old_managed[relative])
            if stale is not None:
                saved = snapshot(stale)
                stale.unlink()
                changes.append((stale, saved))
        yield
    except BaseException:
        errors = []
        for dst, saved in reversed(changes):
            try:
                if saved is None:
                    dst.unlink(missing_ok=True)
                else:
                    os.replace(saved, dst)
            except OSError as exc:
                errors.append(str(exc))
        for directory in reversed(new_dirs):
            try:
                directory.rmdir()
            except OSError as exc:
                errors.append(str(exc))
        if errors:
            keep_backup = True
            raise OSError(f"In-place install rollback failed; check backup at {backup}: {'; '.join(errors)}")
        raise
    else:
        if Path(SIDECAR_CONFIG) in old_managed.keys() - new_managed:
            # 提交后只清理空目录，不移除用户放入的其他文件。
            sidecars = target_plugin / "sidecars"
            workbench = sidecars / "workbench"
            if not _is_link_or_reparse_point(sidecars) and not _is_link_or_reparse_point(workbench):
                for directory in (workbench, sidecars):
                    try:
                        directory.rmdir()
                    except OSError:
                        pass
    finally:
        if not keep_backup:
            _clean_temp_tree(backup)


def _commit_profile_and_receipt(
    target: Path, receipt: dict[str, Any], staged_profile: Path | None,
    profile: Path, original_hash: str | None, *, force: bool,
) -> None:
    # 先准备收据和 profile 的回滚副本，最后才让新安装收据可见。
    receipt_path = target / INSTALL_RECEIPT_FILENAME
    if _is_link_or_reparse_point(receipt_path):
        raise ValueError(f"Refusing to overwrite a linked install receipt: {receipt_path}")
    fd, name = tempfile.mkstemp(prefix=".receipt-", dir=target)
    pending_receipt = Path(name)
    saved_profile = None
    profile_committed = False
    try:
        os.close(fd)
        _write_json(pending_receipt, receipt)
        if staged_profile is not None:
            _check_profile_unchanged(profile, original_hash, force=force)
            if profile.is_file():
                fd, name = tempfile.mkstemp(prefix=f".{profile.name}-backup-", dir=profile.parent)
                saved_profile = Path(name)
                os.close(fd)
                shutil.copy2(profile, saved_profile)
            _check_profile_unchanged(profile, original_hash, force=force)
            os.replace(staged_profile, profile)
            profile_committed = True
        os.replace(pending_receipt, receipt_path)
    except BaseException:
        if profile_committed:
            if saved_profile is None:
                profile.unlink()
            else:
                try:
                    os.replace(saved_profile, profile)
                except OSError as exc:
                    recovery = saved_profile
                    saved_profile = None
                    raise OSError(f"Profile rollback failed; check backup at {recovery}: {exc}") from exc
        raise
    finally:
        _unlink_temp_file(pending_receipt)
        if saved_profile is not None:
            _unlink_temp_file(saved_profile)


def _validate_data_dir(data_dir: Path, *protected: Path) -> Path:
    resolved = data_dir.resolve()
    for directory in protected:
        other = directory.resolve()
        if resolved.is_relative_to(other) or other.is_relative_to(resolved):
            raise ValueError(f"Refusing to install with overlapping data directory: {resolved} and {other}")
    return resolved


def install_plugin(
    repo_root: Path, plugins_dir: Path, *, commit_sha: str | None = None, py_cmd: str | None = None,
    target_profile: Path | None = None, force: bool = False, codex_home: Path | None = None,
    data_dir: Path | None = None, ui_layout: str = "mcp-default",
) -> Path:
    if ui_layout not in UI_LAYOUTS:
        raise ValueError(f"Unknown UI layout: {ui_layout}")
    src_plugin = (repo_root / "plugin" / "agy-codex").resolve()
    plugins_dir = plugins_dir.resolve()
    target_plugin = plugins_dir / "agy-codex"
    _validate_plugin_target(target_plugin, src_plugin)
    installed = _read_install_receipt(target_plugin)
    profile_path = target_profile or (codex_home or _codex_home()) / "worker.config.toml"
    if ui_layout == "sidecar-capsule" and data_dir is None:
        data_dir = _default_data_dir()
    resolved_data = None
    if data_dir is not None:
        # 先检查规范路径，但保留原始路径交给存储层检查链接和重解析点。
        protected = [src_plugin, target_plugin, plugins_dir, profile_path.parent]
        if codex_home is not None:
            protected.append(codex_home)
        resolved_data = _validate_data_dir(data_dir, *protected)
    # 即使本次改绑了路径，也不能随旧插件备份一起删除旧版内嵌的数据。
    if ("dataDir" in installed and Path(installed["dataDir"]).resolve().is_relative_to(target_plugin)
            and os.path.lexists(installed["dataDir"])):
        raise ValueError("Refusing to replace a plugin containing its data directory; move the data out first.")

    if not (src_plugin / "plugin.json").is_file():
        raise FileNotFoundError(f"Missing plugin.json at {src_plugin}")

    app_html = src_plugin / "assets" / "app.html"
    if not app_html.is_file():
        raise FileNotFoundError(
            f"Missing prebuilt MCP App UI bundle at {app_html}. "
            "Run `npm install && npm run build` inside plugin/agy-codex/ui-src first."
        )

    plugins_dir.mkdir(parents=True, exist_ok=True)
    stage_prefix = ".agy-codex-stage-"
    stage = Path(tempfile.mkdtemp(prefix=f"{stage_prefix}{os.getpid()}-", dir=plugins_dir))
    backup = stage.with_name(".agy-codex-backup-" + stage.name.removeprefix(stage_prefix))
    profile_meta: dict[str, Any] = {"path": str(profile_path), "managed": False}
    staged_profile = None
    original_profile_hash = None
    try:
        if target_profile is not None:
            staged_profile, original_profile_hash = _stage_profile(
                repo_root / "profiles" / "worker.config.toml", target_profile,
                installed.get("profileMeta"), force=force,
            )
            if staged_profile is not None:
                profile_meta.update(managed=True, sha256=sha256_file(staged_profile))
        source_commit = commit_sha if commit_sha is not None else _detect_git_commit(repo_root)
        receipt = _build_plugin(
            repo_root, src_plugin, stage, target_plugin, py_cmd=os.path.abspath(py_cmd or sys.executable),
            profile_meta=profile_meta, codex_home=codex_home, data_dir=resolved_data, commit_sha=source_commit,
            ui_layout=ui_layout,
        )
        _validate_plugin_target(target_plugin, src_plugin)
        if staged_profile is not None:
            _check_profile_unchanged(profile_path, original_profile_hash, force=force)
        if data_dir is not None:
            _ensure_data_receipt(data_dir, src_plugin)

        def commit() -> None:
            _commit_profile_and_receipt(
                target_plugin, receipt, staged_profile, profile_path, original_profile_hash, force=force,
            )

        # 暂存全部完成后才移动旧版本；切换失败时恢复原安装。
        had_old_plugin = target_plugin.exists()
        if had_old_plugin:
            if os.path.lexists(backup):
                raise FileExistsError(f"Plugin backup path is already occupied: {backup}")
            try:
                os.replace(target_plugin, backup)
            except OSError as exc:
                if os.name != "nt" or getattr(exc, "winerror", None) not in (5, 32):
                    raise
                with _sync_staged_in_place(stage, target_plugin, backup):
                    commit()
                _safe_print(
                    "  -> Target folder is in use by a running process; updated plugin files atomically in place."
                )
                return target_plugin / "server" / "codex_run.py"
        switched = False
        try:
            os.replace(stage, target_plugin)
            switched = True
            commit()
        except BaseException:
            try:
                if switched:
                    os.replace(target_plugin, stage)
                if had_old_plugin:
                    if os.path.lexists(target_plugin):
                        raise FileExistsError(f"Plugin destination is already occupied: {target_plugin}")
                    os.replace(backup, target_plugin)
            except OSError as exc:
                recovery = f"; check backup at {backup}" if had_old_plugin else ""
                raise OSError(f"Install rollback failed{recovery}: {exc}") from exc
            raise
        if had_old_plugin:
            _clean_temp_tree(backup)
    finally:
        if staged_profile is not None:
            _unlink_temp_file(staged_profile)
        if stage.exists():
            _clean_temp_tree(stage)
    return target_plugin / "server" / "codex_run.py"


def _validate_profile_target(target: Path) -> None:
    if _is_link_or_reparse_point(target):
        raise ValueError(f"Refusing to write worker profile to a symlink or reparse point: {target}")
    if target.exists() and not target.is_file():
        raise ValueError(f"Worker profile destination must be a regular file, not a directory or special file: {target}")


def _stage_profile(source: Path, target: Path, old_meta: Any, *, force: bool) -> tuple[Path | None, str | None]:
    _validate_profile_target(target)
    exists = target.is_file()
    if exists and not os.access(target, os.W_OK):
        raise PermissionError(f"Worker profile is not writable: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    if not os.access(target.parent, os.W_OK | os.X_OK):
        raise PermissionError(f"Worker profile directory is not writable: {target.parent}")

    original_hash = None
    if exists and not force:
        if (not isinstance(old_meta, dict) or old_meta.get("managed") is not True
                or old_meta.get("path") != str(target)):
            return None, None
        original_hash = sha256_file(target)
        if original_hash != old_meta.get("sha256"):
            return None, None

    # 在插件切换前实际创建同目录暂存文件，提前发现权限和写入错误。
    fd, name = tempfile.mkstemp(prefix=f".{target.name}-", dir=target.parent)
    temp = Path(name)
    try:
        os.close(fd)
        shutil.copy2(source, temp)
    except OSError:
        temp.unlink(missing_ok=True)
        raise
    return temp, original_hash


def _check_profile_unchanged(target: Path, original_hash: str | None, *, force: bool) -> None:
    _validate_profile_target(target)
    if not force and (sha256_file(target) if target.is_file() else None) != original_hash:
        raise ValueError(f"Worker profile changed during installation; retry to preserve your edits: {target}")


def _codex_home(explicit_path: str | None = None) -> Path:
    return Path(explicit_path or os.environ.get("CODEX_HOME", "").strip() or Path.home() / ".codex").expanduser().resolve()


def _default_data_dir() -> Path:
    return Path.home() / ".gemini" / "antigravity" / "plugin_data" / "agy-codex"


def _installed_home(receipt: dict[str, Any]) -> str | None:
    if "codexHome" in receipt:
        return receipt["codexHome"]
    # v1.8.2 只把环境指定的 CODEX_HOME 记在 worker 配置路径中。默认目录不是绑定。
    meta = receipt.get("profileMeta")
    if not isinstance(meta, dict) or not isinstance(meta.get("managed"), bool):
        return None
    raw = meta.get("path")
    if not isinstance(raw, str) or "\0" in raw:
        return None
    profile = Path(raw)
    if (profile.is_absolute() and ".." not in profile.parts and profile.name == "worker.config.toml"
            and profile.parent != (Path.home() / ".codex").resolve() and profile.is_file()):
        return str(profile.parent)
    return None


def _legacy_update_job(repo_root: Path, data_dir: Path) -> bool:
    # 旧更新器在 data_dir 内解包，且一律把运行时路径当作显式参数传回。
    jobs = data_dir / "update-jobs"
    if not repo_root.is_relative_to(jobs):
        return False
    parts = repo_root.relative_to(jobs).parts
    if len(parts) < 2 or parts[1] != "source":
        return False
    lock = _read_object(data_dir / "update.lock")
    job_id = lock.get("job_id")
    return (lock.get("pid") == os.getppid() and isinstance(job_id, str)
            and bool(re.fullmatch(r"[0-9a-f]{32}", job_id)) and parts[0].startswith(job_id + "-"))


@contextmanager
def _install_source(repo_root: Path, plugins_dir: Path, legacy_job: bool) -> Iterator[Path]:
    if not legacy_job:
        yield repo_root
        return
    # 从仍在运行的旧更新器升级时先隔离源码，不给 install_plugin 的重叠检查开例外。
    with tempfile.TemporaryDirectory(prefix=".agy-codex-upgrade-", dir=plugins_dir, ignore_cleanup_errors=True) as tmp:
        source = Path(tmp)
        for name in ("plugin/agy-codex", "profiles"):
            shutil.copytree(repo_root / name, source / name, symlinks=True)
        yield source


def _ensure_data_receipt(path: Path, src_plugin: Path) -> None:
    # 使用同一份运行时策略；仅加载本次安装的可信源码，不加载目标目录内的模块。
    storage_file = src_plugin / "server" / "codex_storage.py"
    target = storage_file if storage_file.is_file() else (src_plugin / "server" / "codex_catalog.py")
    storage = runpy.run_path(str(target))
    storage["ensure_data_receipt"](path)


def _rebind_python(target: Path, source: Path, py_cmd: str) -> None:
    _validate_plugin_target(target, source)
    receipt = _read_install_receipt(target)
    if not receipt:
        raise ValueError(f"A valid Agy Codex installation receipt is required to rebind Python: {target}")
    files = receipt.get("files")
    entries = [item for item in files if isinstance(item, dict)] if isinstance(files, list) else []
    names = ("mcp_config.json", "hooks.json")
    if any(sum(item.get("path") == name for item in entries) != 1 for name in names):
        raise ValueError("The installation receipt must list mcp_config.json and hooks.json exactly once.")

    mcp_cfg, hooks_cfg = (_read_object(target / name) for name in names)
    servers = mcp_cfg.get("mcpServers")
    codex = servers.get("codex") if isinstance(servers, dict) else None
    old_cmd = codex.get("command") if isinstance(codex, dict) else None
    if not isinstance(old_cmd, str) or not old_cmd or not hooks_cfg:
        raise ValueError("The installed MCP or hook configuration is missing, invalid, or a link.")
    script = target / "server" / "routing_hook.py"
    new_prefix = _hook_prefix(py_cmd, script)
    codex["command"] = py_cmd
    old_python = receipt.get("pythonExecutable") or old_cmd
    if not isinstance(old_python, str):
        raise ValueError("The Python path in the installation receipt is invalid.")
    hooks_cfg = _rewrite_hook_commands(hooks_cfg, _hook_prefix(old_python, script), new_prefix)
    hooks_cfg = _rewrite_hook_commands(hooks_cfg, "python3 server/routing_hook.py ", new_prefix)

    payloads = dict(zip(names, (mcp_cfg, hooks_cfg)))
    sidecar_path = target / SIDECAR_CONFIG
    if any(_is_link_or_reparse_point(path) for path in (sidecar_path.parent.parent, sidecar_path.parent, sidecar_path)):
        raise ValueError("The installed sidecar configuration must not be a symlink or reparse point.")
    sidecar_entries = sum(item.get("path") == SIDECAR_CONFIG for item in entries)
    if os.path.lexists(sidecar_path) or sidecar_entries:
        sidecar = _read_object(sidecar_path)
        if not sidecar or sidecar_entries != 1:
            raise ValueError("Rebinding requires a valid sidecar configuration listed exactly once in the install receipt.")
        sidecar["command"] = py_cmd
        payloads[SIDECAR_CONFIG] = sidecar
        names += (SIDECAR_CONFIG,)

    with tempfile.TemporaryDirectory(prefix=".agy-codex-rebind-", dir=target.parent) as stage_name:
        stage = Path(stage_name)
        for item in entries:
            name = item.get("path")
            if name in names:
                (stage / name).parent.mkdir(parents=True, exist_ok=True)
                _write_json(stage / name, payloads[name])
                item["sha256"] = sha256_file(stage / name)
        receipt["pythonExecutable"] = py_cmd
        _write_json(stage / INSTALL_RECEIPT_FILENAME, receipt)
        # 先准备全部替换文件与备份，再提交，收据最后替换。
        replaced = []
        try:
            for name in (*names, INSTALL_RECEIPT_FILENAME):
                shutil.copy2(target / name, stage / (name + ".old"))
            for name in (*names, INSTALL_RECEIPT_FILENAME):
                os.replace(stage / name, target / name)
                replaced.append(name)
        except OSError:
            for name in reversed(replaced):
                os.replace(stage / (name + ".old"), target / name)
            raise


def main() -> int:
    if sys.version_info < (3, 11):
        _safe_print("Error: Python 3.11+ is required.", error=True)
        return 1
    args = parse_args()
    repo_root = Path(__file__).resolve().parent

    plugins_dir = Path(
        args.plugins_dir
        or os.environ.get("ANTIGRAVITY_PLUGINS_DIR", "").strip()
        or (Path.home() / ".gemini" / "config" / "plugins")
    ).expanduser().resolve()
    py_cmd = _select_python(args.python)
    target_plugin = plugins_dir / "agy-codex"
    if args.rebind_python:
        _rebind_python(target_plugin, (repo_root / "plugin" / "agy-codex").resolve(), py_cmd)
        _safe_print(f"Rebound Agy Codex to {py_cmd}")
        return 0

    installed = _read_install_receipt(target_plugin)
    ui_layout = args.ui_layout or installed.get("uiLayout", "mcp-default" if installed else "sidecar-capsule")
    legacy_job = bool(installed and args.skip_doctor and args.data_dir and args.codex_home
                      and _legacy_update_job(repo_root, Path(args.data_dir)))
    # 环境变量仅在首次安装时选址。升级保留原绑定（包括未绑定的默认路径），显式命令行可改绑。
    raw_home = (None if legacy_job else args.codex_home) or _installed_home(installed)
    raw_data_dir = (None if legacy_job else args.data_dir) or installed.get("dataDir")
    default_home = (Path.home() / ".codex").resolve()
    codex_home = default_home if installed and not raw_home else _codex_home(raw_home)
    if not raw_data_dir and not installed:
        raw_data_dir = os.environ.get("AGY_CODEX_DATA_DIR", "").strip()
    data_dir = Path(raw_data_dir).expanduser().absolute() if raw_data_dir else None
    if ui_layout == "sidecar-capsule" and data_dir is None:
        data_dir = _default_data_dir()
    target_profile = codex_home / "worker.config.toml"
    if legacy_job:
        _validate_data_dir(Path(args.data_dir), plugins_dir, codex_home)
        if data_dir is not None:
            _validate_data_dir(data_dir, plugins_dir, codex_home)
    total_steps = 2 + (0 if args.skip_doctor else 1)

    _safe_print(f"[1/{total_steps}] Installing Agy Codex plugin to {target_plugin}")
    _safe_print(f"[2/{total_steps}] Checking Codex worker profile at {target_profile}")
    with _install_source(repo_root, plugins_dir, legacy_job) as source:
        codex_run_path = install_plugin(
            source, plugins_dir, commit_sha=args.commit_sha, py_cmd=py_cmd,
            target_profile=target_profile, force=args.force,
            codex_home=codex_home if raw_home or codex_home != default_home else None,
            data_dir=data_dir, ui_layout=ui_layout,
        )

    legacy_plugin = plugins_dir / "codex-in-anti"
    if legacy_plugin.is_dir():
        _safe_print(
            f"  [note] Legacy plugin folder detected at {legacy_plugin} (left untouched; "
            "you may remove it manually if migrating)."
        )

    if args.skip_doctor:
        _safe_print("Done! (Skipped doctor check.)")
        return 0

    _safe_print(f"[3/{total_steps}] Running `codex_run.py doctor`")
    env = os.environ.copy()
    env["CODEX_HOME"] = str(codex_home)
    env["PYTHONIOENCODING"] = f"{sys.stdout.encoding or 'utf-8'}:replace"
    if data_dir is not None:
        env["AGY_CODEX_DATA_DIR"] = str(data_dir.resolve())
    proc = subprocess.run([py_cmd, str(codex_run_path), "doctor"], env=env)
    return proc.returncode


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, RuntimeError) as exc:
        _safe_print(f"Installation failed: {exc}", error=True)
        raise SystemExit(1) from None
