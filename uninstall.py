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
import shutil
import stat
import sys
import tempfile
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
)
_DATA_DIRS = ("runs", "codex_home")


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


def _read_marker(path: Path) -> dict:
    if _is_link_or_reparse_point(path) or not path.is_file():
        return {}
    try:
        marker = json.loads(path.read_text(encoding="utf-8-sig"))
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


def _managed_private_home(home: Path) -> bool:
    if _is_link_or_reparse_point(home) or not home.is_dir():
        return False
    marker = _read_marker(home / PRIVATE_CODEX_HOME_MARKER)
    timestamp = marker.get("created_at")
    if (marker.get("plugin") != "agy-codex" or marker.get("kind") != "private-codex-home"
            or type(marker.get("schema")) is not int or marker["schema"] != 1
            or not isinstance(timestamp, str) or not timestamp.endswith("Z")):
        return False
    try:
        return datetime.fromisoformat(timestamp[:-1] + "+00:00").tzinfo is not None
    except ValueError:
        return False


def _protect_personal_home_for_next_uninstall(data_dir: Path, *homes: Path | None) -> None:
    if _is_link_or_reparse_point(data_dir):
        return
    private = data_dir / "codex_home"
    if not _managed_private_home(private):
        return
    canonical = private.resolve()
    if not any(home is not None and (home.resolve().is_relative_to(canonical)
               or canonical.is_relative_to(home.resolve())) for home in homes):
        return
    if not _valid_data_receipt(data_dir):
        raise ValueError("Cannot preserve personal Codex home ownership without a valid plugin data receipt.")
    # 保留曾识别到的个人用途，不能在 --keep-data 移除安装收据后丢失这一保护。
    receipt_path = data_dir / DATA_RECEIPT_FILENAME
    receipt = _read_marker(receipt_path)
    if receipt.get("protected_private_codex_home") is True:
        return
    receipt["protected_private_codex_home"] = True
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


def _remove_managed_plugin(root: Path, files: set[Path]) -> None:
    empty_candidates: set[Path] = {root}
    for path in files:
        if path.is_file():
            path.unlink()
        empty_candidates.update(parent for parent in path.parents if parent.is_relative_to(root))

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

    (root / INSTALL_RECEIPT_FILENAME).unlink()
    for directory in sorted(empty_candidates, key=lambda path: -len(path.parts)):
        if directory.is_dir() and not any(directory.iterdir()):
            directory.rmdir()
    if root.exists():
        _safe_print(f"Preserved remaining files in plugin directory: {root}")
    else:
        _safe_print(f"Removed plugin directory: {root}")


def _has_worktrees(data_dir: Path) -> bool:
    worktrees = data_dir / "worktrees"
    # 不遍历链接；未知类型也保留，避免误删重定向的工作树。
    return _is_link_or_reparse_point(worktrees) or (
        worktrees.exists() and (not worktrees.is_dir() or any(worktrees.iterdir()))
    )


def _remove_managed_data(
    data_dir: Path, *, preserve_worktrees: bool, codex_home: Path, installed_codex_home: Path | None,
) -> None:
    for name in _DATA_FILES:
        item = data_dir / name
        if not _is_link_or_reparse_point(item) and item.is_file():
            item.unlink()
    protect_private = _read_marker(data_dir / DATA_RECEIPT_FILENAME).get("protected_private_codex_home") is True
    protected_homes = tuple(home.resolve() for home in (codex_home, installed_codex_home) if home is not None)
    for name in _DATA_DIRS:
        item = data_dir / name
        safe_dir = not _is_link_or_reparse_point(item) and item.is_dir() and item.resolve().parent == data_dir
        if name == "codex_home" and os.path.lexists(item):
            if protect_private:
                _safe_print(f"Preserved Codex home previously identified as personal: {item}")
                continue
            if not safe_dir or not _managed_private_home(item):
                _safe_print(f"Preserved Codex home without a valid private ownership receipt: {item}")
                continue
        if not safe_dir:
            continue
        if any(home.is_relative_to(item.resolve()) or item.resolve().is_relative_to(home) for home in protected_homes):
            _safe_print(f"Preserved directory overlapping a personal Codex home: {item}")
            continue
        shutil.rmtree(item)
    worktrees = data_dir / "worktrees"
    if preserve_worktrees:
        _safe_print(
            f"Warning: Preserved {worktrees}. "
            "Use `git worktree remove` to clean up the remaining worktrees, then rerun uninstall."
        )
    elif not _is_link_or_reparse_point(worktrees) and worktrees.is_dir() and not any(worktrees.iterdir()):
        worktrees.rmdir()
    jobs = data_dir / "update-jobs"
    if not _is_link_or_reparse_point(jobs) and jobs.is_dir() and not any(jobs.iterdir()):
        jobs.rmdir()
    # 保留归属收据，方便手动清理工作树或更新任务目录后再次卸载。
    if not preserve_worktrees and not protect_private and not os.path.lexists(jobs) and _valid_data_receipt(data_dir):
        (data_dir / DATA_RECEIPT_FILENAME).unlink()
    if any(data_dir.iterdir()):
        _safe_print(f"Preserved remaining files in plugin data directory: {data_dir}")
    else:
        data_dir.rmdir()
        _safe_print(f"Removed plugin data directory: {data_dir}")


def main() -> int:
    if sys.version_info < (3, 11):
        _safe_print("Error: Python 3.11+ is required.", error=True)
        return 1
    args = parse_args()
    plugins_dir = Path(
        args.plugins_dir
        or os.environ.get("ANTIGRAVITY_PLUGINS_DIR")
        or (Path.home() / ".gemini" / "config" / "plugins")
    ).expanduser()
    data_dir = Path(
        args.data_dir
        or os.environ.get("AGY_CODEX_DATA_DIR")
        or _default_data_dir()
    ).expanduser()

    codex_home = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex")).expanduser()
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
    if args.keep_data:
        seen_data_dirs: set[Path] = set()
        for candidate in (data_dir, installed_data_dir):
            if candidate is None:
                continue
            key = candidate.absolute()
            if key in seen_data_dirs:
                continue
            seen_data_dirs.add(key)
            _protect_personal_home_for_next_uninstall(candidate, codex_home, installed_codex_home)
    else:
        data_dir = _validate_removable_dir(data_dir, kind="data directory", plugins_dir=plugins_dir, codex_home=codex_home)
        preserve_worktrees = _has_worktrees(data_dir)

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
