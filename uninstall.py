#!/usr/bin/env python3
"""Cross-platform uninstaller for Agy Codex (`agy-codex`).

Removes `$ANTIGRAVITY_PLUGINS_DIR/agy-codex` and (unless `--keep-data`)
`${PLUGIN_DATA}` (`~/.gemini/antigravity/plugin_data/agy-codex`).
Preserves non-empty worktrees. Never touches `~/.codex/config.toml`, `auth.json`, `state_*.sqlite`, other plugins,
or `~/.gemini/config/config.json`.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import stat
import sys
import tempfile
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Uninstall the Agy Codex Antigravity plugin.")
    parser.add_argument(
        "--keep-data",
        action="store_true",
        help="Preserve workbench-config.json, telemetry cache, and run logs.",
    )
    parser.add_argument(
        "--plugins-dir",
        default=None,
        help="Override Antigravity plugins directory (default: ~/.gemini/config/plugins).",
    )
    parser.add_argument(
        "--data-dir",
        default=None,
        help="Override Agy Codex plugin data directory.",
    )
    return parser.parse_args()


INSTALL_RECEIPT_FILENAME = ".agy-codex-install.json"
DATA_RECEIPT_FILENAME = ".agy-codex-data.json"
PRIVATE_CODEX_HOME_MARKER = ".agy-codex-private-home.json"
_DATA_FILES = (
    "workbench-config.json", "stats-ledger.jsonl", "telemetry-cache.json", "update-state.json",
    "update-check.json", "update.lock", "update-lock.guard", ".stats-ledger.lock", ".workbench-config.lock",
    "sidecar-ready.json", "thread-groups.json", ".thread-groups.lock",
    "runtime-broker.token", "runtime-broker.json", "runtime-broker.epoch", "runtime-broker.lock", "runtime-broker.sock",
    "active-scope.json", "scope-title-cache.json", ".scope.lock", "model-probes.json", ".model-probes.lock",
    ".run-lifecycle.lock", "cli-install-state.json", ".cli-install.lock", ".stop-guard.lock", "stop-guard.json",
)
_DATA_DIRS = ("runs", "broker-control")
# 与 codex_catalog_sync 生成的路径摘要同宽，不认领形似锁文件的用户文件。
_CATALOG_SYNC_LOCK = re.compile(r"\.catalog-sync-[0-9a-f]{12}\.lock")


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
    raise ValueError("Invalid JSON constant in ownership receipt.")


def _read_marker(path: Path) -> dict:
    if _is_link_or_reparse_point(path) or not path.is_file():
        return {}
    try:
        marker = json.loads(path.read_text(encoding="utf-8-sig"), parse_constant=_reject_json_constant)
    except (ValueError, OSError, RecursionError):
        return {}
    return marker if isinstance(marker, dict) else {}


def _is_source_tree(path: Path) -> bool:
    roots = (path, path.parent, path.parent.parent) if path.parent.name.casefold() == "plugin" else (path, path.parent)
    return (path / "ui-src").is_dir() or any(
        os.path.lexists(root / name) for root in roots for name in (".git", "install.py", "uninstall.py")
    )


def _managed_plugin_paths(root: Path) -> set[Path]:
    receipt = _read_marker(root / INSTALL_RECEIPT_FILENAME)
    files = receipt.get("files")
    if (receipt.get("product") != "agy-codex" and receipt.get("name") != "agy-codex") or not isinstance(files, list):
        raise ValueError(f"Refusing to remove a plugin directory without a valid Agy Codex install receipt: {root}")
    paths = set()
    for entry in files:
        relative = entry.get("path") if isinstance(entry, dict) else None
        parts = relative.split("/") if isinstance(relative, str) else []
        if not parts or any(
            not part or part in (".", "..") or any(char in part for char in "\\:\x00") for part in parts
        ):
            raise ValueError(f"Invalid file path in Agy Codex install receipt: {relative!r}")
        path = root
        for part in parts:
            path /= part
            if _is_link_or_reparse_point(path):
                break
        else:
            if not path.resolve().is_relative_to(root) or path == root:
                raise ValueError(f"Invalid file path in Agy Codex install receipt: {relative!r}")
            if path != root / INSTALL_RECEIPT_FILENAME:
                paths.add(path)
    return paths


def _valid_data_receipt(root: Path) -> bool:
    receipt = _read_marker(root / DATA_RECEIPT_FILENAME)
    created_at = receipt.get("created_at")
    if (receipt.get("product") != "agy-codex" or type(receipt.get("schema_version")) is not int
            or receipt["schema_version"] != 1 or not isinstance(created_at, str) or not created_at.endswith("Z")):
        return False
    try:
        return datetime.fromisoformat(created_at[:-1] + "+00:00").tzinfo is not None
    except ValueError:
        return False


def _safe_child_dir(path: Path) -> bool:
    return not _is_link_or_reparse_point(path) and path.is_dir() and path.resolve().parent == path.parent


def _private_home_candidates(data_dir: Path) -> Iterator[tuple[Path, str]]:
    default = data_dir / "codex_home"
    if os.path.lexists(default):
        yield default, "default"
    container = data_dir / "private_homes"
    if not _safe_child_dir(container):
        return
    for home in container.iterdir():
        # 命名目录必须与 codex_storage.get_private_codex_home_by_id 的映射一致。
        if (re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", home.name)
                and not re.fullmatch(r"default|con|prn|aux|nul|(?:com|lpt)[1-9]", home.name)):
            yield home, home.name


def _managed_private_home(home: Path, home_id: str) -> bool:
    if not _safe_child_dir(home):
        return False
    marker = _read_marker(home / PRIVATE_CODEX_HOME_MARKER)
    timestamp = marker.get("created_at")
    # 只有默认目录可以沿用老版无 home_id 的收据，命名目录不能借用别人的收据。
    legacy = home_id == "default" and "home_id" not in marker and marker.get("product", "agy-codex") == "agy-codex"
    if (marker.get("plugin") != "agy-codex" or marker.get("kind") != "private-codex-home"
            or (not legacy and (marker.get("product") != "agy-codex" or marker.get("home_id") != home_id))
            or type(marker.get("schema")) is not int or marker["schema"] != 1
            or not isinstance(timestamp, str) or not timestamp.endswith("Z")):
        return False
    try:
        return datetime.fromisoformat(timestamp[:-1] + "+00:00").tzinfo is not None
    except ValueError:
        return False


def _overlaps_home(path: Path, homes: tuple[Path, ...]) -> bool:
    canonical = path.resolve()
    return any(home.is_relative_to(canonical) or canonical.is_relative_to(home) for home in homes)


def _protected_private_ids(receipt: dict) -> set[str]:
    named = receipt.get("protected_private_home_ids", [])
    if not isinstance(named, list) or not all(isinstance(name, str) for name in named):
        raise ValueError("Invalid private home protection record in Agy Codex data receipt.")
    protected = set(named)
    if receipt.get("protected_private_codex_home") is True:
        protected.add("default")
    return protected


def _protect_personal_home_for_next_uninstall(data_dir: Path, *homes: Path | None) -> None:
    if _is_link_or_reparse_point(data_dir) or not data_dir.is_dir():
        return
    data_dir = data_dir.resolve()
    protected = tuple(home.resolve() for home in homes if home is not None)
    if not _overlaps_home(data_dir, protected):
        return
    personal = {
        home_id for private, home_id in _private_home_candidates(data_dir)
        if _managed_private_home(private, home_id) and _overlaps_home(private, protected)
    }
    if not personal:
        return
    if not _valid_data_receipt(data_dir):
        raise ValueError("Cannot preserve personal Codex home ownership without a valid plugin data receipt.")
    # 安装收据删除后仍要保护个人目录；命名目录单独记录，避免连带保留其他私有目录。
    receipt_path = data_dir / DATA_RECEIPT_FILENAME
    receipt = _read_marker(receipt_path)
    previous = _protected_private_ids(receipt)
    if personal <= previous:
        return
    if "default" in personal:
        receipt["protected_private_codex_home"] = True
    named = (personal | previous) - {"default"}
    if named:
        receipt["protected_private_home_ids"] = sorted(named)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", dir=data_dir, delete=False) as f:
        temporary = Path(f.name)
        json.dump(receipt, f)
        f.write("\n")
    try:
        os.replace(temporary, receipt_path)
    finally:
        temporary.unlink(missing_ok=True)


def _default_data_dir() -> Path:
    return Path.home() / ".gemini" / "antigravity" / "plugin_data" / "agy-codex"


def _validate_removable_dir(path: Path, *, kind: str, plugins_dir: Path, codex_home: Path) -> Path:
    if _is_link_or_reparse_point(path):
        raise ValueError(f"Refusing to remove a symlink or reparse point as {kind}: {path}")
    resolved = path.resolve()
    plugins_dir = plugins_dir.resolve()
    codex_homes = (codex_home.resolve(), (Path.home() / ".codex").resolve())
    if (
        resolved == resolved.parent
        or resolved == Path.home().resolve()
        or any(home.is_relative_to(resolved) for home in codex_homes)
        or plugins_dir.is_relative_to(resolved)
    ):
        raise ValueError(f"Refusing to remove a protected directory as {kind}: {path}")
    if kind == "data directory":
        target_plugin = (plugins_dir / "agy-codex").resolve()
        if any(
            resolved.is_relative_to(protected) or protected.is_relative_to(resolved)
            for protected in (target_plugin, plugins_dir, *codex_homes)
        ):
            raise ValueError(f"Refusing to remove a data directory overlapping the plugin or Codex home: {path}")
    if not resolved.exists():
        return resolved
    if not resolved.is_dir():
        raise ValueError(f"Not a directory ({kind}): {path}")
    if kind == "plugin directory" and _is_source_tree(resolved):
        raise ValueError(f"Refusing to remove an Agy Codex source tree: {path}")
    if (
        kind == "data directory" and resolved != _default_data_dir().resolve()
        and not _valid_data_receipt(resolved)
        and any(resolved.iterdir())
    ):
        raise ValueError(f"Refusing to remove a non-empty data directory not marked as Agy Codex: {path}")
    return resolved


def _finish_removal(root: Path, receipt: Path | None, kind: str) -> None:
    # 收据最后删除。任何剩余条目（包括断链）都需要保留归属，才能安全地重装或重试。
    if any(item != receipt for item in root.iterdir()):
        _safe_print(f"Preserved remaining files in {kind}: {root}")
        return
    if receipt is not None:
        receipt.unlink()
    root.rmdir()
    _safe_print(f"Removed {kind}: {root}")


def _remove_managed_plugin(root: Path, files: set[Path]) -> None:
    empty_candidates: set[Path] = set()
    for path in files:
        if path.is_file():
            path.unlink()
        empty_candidates.update(parent for parent in path.parents if parent != root and parent.is_relative_to(root))

    # 只清理与清单内受管 .py 模块对应的字节码，保留第三方 .pyc/.pyo 文件。
    managed_py_stems: dict[Path, set[str]] = {}
    for path in files:
        if path.suffix == ".py":
            managed_py_stems.setdefault(path.parent, set()).add(path.stem)
    for directory, stems in managed_py_stems.items():
        cache = directory / "__pycache__"
        if _is_link_or_reparse_point(cache) or not cache.is_dir():
            continue
        for file in cache.iterdir():
            module_stem = file.name.split(".", 1)[0]
            if (
                file.suffix in (".pyc", ".pyo")
                and module_stem in stems
                and not _is_link_or_reparse_point(file)
                and file.is_file()
            ):
                file.unlink()
        empty_candidates.add(cache)

    for directory in sorted(empty_candidates, key=lambda path: -len(path.parts)):
        if _safe_child_dir(directory) and not any(directory.iterdir()):
            directory.rmdir()
    _finish_removal(root, root / INSTALL_RECEIPT_FILENAME, "plugin directory")


def _has_worktrees(data_dir: Path) -> bool:
    worktrees = data_dir / "worktrees"
    # 不遍历链接；未知类型也保留，避免误删重定向的工作树。
    return _is_link_or_reparse_point(worktrees) or (
        worktrees.exists() and (not worktrees.is_dir() or any(worktrees.iterdir()))
    )


def _remove_managed_data(
    data_dir: Path, *, preserve_worktrees: bool, codex_home: Path, installed_codex_home: Path | None,
) -> None:
    receipt = data_dir / DATA_RECEIPT_FILENAME
    protected_ids = _protected_private_ids(_read_marker(receipt))
    protected_homes = tuple(home.resolve() for home in (codex_home, installed_codex_home) if home is not None)
    for item in data_dir.iterdir():
        if item.name not in _DATA_FILES and not _CATALOG_SYNC_LOCK.fullmatch(item.name):
            continue
        if not _is_link_or_reparse_point(item) and (
            item.is_file() or (item.name == "runtime-broker.sock" and item.is_socket())
        ):
            item.unlink()
    for name in _DATA_DIRS:
        item = data_dir / name
        if not _safe_child_dir(item):
            continue
        if _overlaps_home(item, protected_homes):
            _safe_print(f"Preserved directory overlapping a personal Codex home: {item}")
            continue
        # 卸载器可单文件运行，不从待删除目录加载 Python 模块。
        def retry_attachment(func, filename, error):
            exc = error[1] if isinstance(error, tuple) else error
            path = Path(filename)
            if (name != "runs" or not isinstance(exc, PermissionError) or func not in (os.remove, os.unlink)
                    or _is_link_or_reparse_point(path) or not path.is_relative_to(item)
                    or path.resolve(strict=True) != item.resolve(strict=True) / path.relative_to(item)):
                raise exc
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink > 1 or info.st_mode & stat.S_IWRITE:
                raise exc
            path.chmod(info.st_mode | stat.S_IWRITE)
            func(filename)

        options = {"onexc": retry_attachment} if sys.version_info >= (3, 12) else {"onerror": retry_attachment}
        shutil.rmtree(item, **options)

    # 不递归清空 private_homes，逐个核对子目录及其收据。
    for private, home_id in _private_home_candidates(data_dir):
        if home_id in protected_ids:
            _safe_print(f"Preserved Codex home previously identified as personal: {private}")
        elif not _managed_private_home(private, home_id):
            _safe_print(f"Preserved Codex home without a valid private ownership receipt: {private}")
        elif _overlaps_home(private, protected_homes):
            _safe_print(f"Preserved directory overlapping a personal Codex home: {private}")
        else:
            shutil.rmtree(private)

    for name in ("private_homes", "worktrees", "update-jobs"):
        directory = data_dir / name
        if name == "worktrees" and preserve_worktrees:
            _safe_print(
                f"Warning: Preserved {directory}. "
                "Use `git worktree remove` to clean up the remaining worktrees, then rerun uninstall."
            )
        elif (_safe_child_dir(directory) and not _overlaps_home(directory, protected_homes)
              and not any(directory.iterdir())):
            directory.rmdir()
    _finish_removal(data_dir, receipt if _valid_data_receipt(data_dir) else None, "plugin data directory")


def main() -> int:
    if sys.version_info < (3, 11):
        _safe_print("Error: Python 3.11+ is required.", error=True)
        return 1
    args = parse_args()
    plugins_dir = Path(
        args.plugins_dir
        or os.environ.get("ANTIGRAVITY_PLUGINS_DIR", "").strip()
        or (Path.home() / ".gemini" / "config" / "plugins")
    ).expanduser()
    codex_home = Path(os.environ.get("CODEX_HOME", "").strip() or (Path.home() / ".codex")).expanduser()
    # 在删除任何内容前检查所有将被删除的目录和工作树状态。
    target_plugin = _validate_removable_dir(
        plugins_dir / "agy-codex", kind="plugin directory", plugins_dir=plugins_dir, codex_home=codex_home
    )
    managed_files = _managed_plugin_paths(target_plugin) if target_plugin.exists() else None
    installed_codex_home = None
    installed_data_dir = None
    preserve_worktrees = False
    if managed_files is not None:
        install_receipt = _read_marker(target_plugin / INSTALL_RECEIPT_FILENAME)
        home = install_receipt.get("codexHome")
        if isinstance(home, str) and "\x00" not in home and Path(home).is_absolute():
            installed_codex_home = Path(home).resolve()
        raw_data_dir = install_receipt.get("dataDir")
        if isinstance(raw_data_dir, str) and "\x00" not in raw_data_dir and Path(raw_data_dir).is_absolute():
            installed_data_dir = Path(raw_data_dir)

    data_dir = Path(
        args.data_dir or os.environ.get("AGY_CODEX_DATA_DIR", "").strip() or installed_data_dir or _default_data_dir()
    ).expanduser()
    if not args.keep_data:
        data_dir = _validate_removable_dir(data_dir, kind="data directory", plugins_dir=plugins_dir, codex_home=codex_home)
        if installed_codex_home is not None and data_dir.is_relative_to(installed_codex_home):
            raise ValueError(f"Refusing to remove a data directory inside the installed Codex home: {data_dir}")
        preserve_worktrees = _has_worktrees(data_dir)

    # 无论是否保留数据，先把安装收据里的个人目录归属转存到各自的数据收据。
    for candidate in dict.fromkeys((data_dir, installed_data_dir)):
        if candidate is not None:
            _protect_personal_home_for_next_uninstall(candidate, codex_home, installed_codex_home)

    if managed_files is not None:
        _remove_managed_plugin(target_plugin, managed_files)
    else:
        _safe_print(f"Plugin directory not present: {target_plugin}")

    if args.keep_data:
        _safe_print(f"Preserved plugin data directory: {data_dir}")
    elif data_dir.exists():
        _remove_managed_data(data_dir, preserve_worktrees=preserve_worktrees, codex_home=codex_home,
                             installed_codex_home=installed_codex_home)
    else:
        _safe_print(f"Plugin data directory not present: {data_dir}")

    _safe_print("Agy Codex uninstalled. Codex config, sessions, and other plugins were untouched.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, RuntimeError) as exc:
        _safe_print(f"Uninstallation failed: {exc}", error=True)
        raise SystemExit(1) from None
