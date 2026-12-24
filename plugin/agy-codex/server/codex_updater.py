"""GitHub update checks and safe installer orchestration (stdlib only)."""

from __future__ import annotations

import hashlib
import html
import http.client
import json
import logging
import math
import os
import re
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

from codex_process import child_process_env
from codex_storage import atomic_write_text, ensure_data_receipt, read_install_receipt

# 只公开独立随机的进程标识，用于区分重载前后的服务；不复用认证信息或 PID。
_INSTANCE_ID = uuid.uuid4().hex
DEFAULT_REPO = "Chino0w0/agy-codex"
DEFAULT_CHECK_TTL_SEC = 12 * 3600
FAILED_CHECK_BACKOFF_SEC = 300
STALE_LOCK_SEC = 180
MAX_DOWNLOAD_BYTES = 32 * 1024 * 1024
ALLOWED_DOWNLOAD_HOSTS = frozenset({
    "github.com", "api.github.com", "codeload.github.com", "raw.githubusercontent.com",
    "objects.githubusercontent.com", "release-assets.githubusercontent.com",
})

_CHECK_FILE = "update-check.json"
_PUBLIC_CHECK_FIELDS = (
    "ok", "repo", "channel", "requested_channel", "current_version", "current_commit", "remote_version",
    "remote_commit", "remote_short_commit", "latest_id", "update_available", "comparable", "comparison_reason",
    "dismissed_version", "is_dismissed", "release_url", "notes", "published_at", "checked_at", "from_cache",
    "can_self_update", "self_update_blocked_reason", "error",
)
_STATE_FILE = "update-state.json"
_LOCK_FILE = "update.lock"
_FAILURE_KEYS = ("last_failed_check_at", "last_error")
_CHANNELS = ("auto", "release", "main")
_ACTIVE = frozenset({"checking", "downloading", "verifying", "installing"})
_PHASE_MESSAGES = {
    "idle": "尚未开始更新",
    "checking": "正在检查最新版本...",
    "downloading": "正在从 GitHub 下载更新包...",
    "verifying": "正在校验并解压更新包...",
    "installing": "正在原子热同步安装插件文件...",
    "completed": "更新完成",
    "failed": "更新失败",
}
_DEV_REASON = "当前运行在本地开发源码目录中，请使用 git pull 与 install.ps1/install.sh 更新"
_INTERRUPTED = "上次更新进程异常中断，请重试"
_MAX_EXTRACT_BYTES = 128 * 1024 * 1024
_CHUNK_SIZE = 64 * 1024
_SEMVER = re.compile(
    r"[vV]?(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
)
_REPO_SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_][A-Za-z0-9_.-]*")
_COMMIT = re.compile(r"[0-9a-fA-F]{40}")
_SHA256 = re.compile(r"[0-9a-fA-F]{64}")
_WINDOWS_DEVICE = re.compile(r"(?i)(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|COM[1-9¹²³]|LPT[1-9¹²³])")
_REQUIRED_ARCHIVE_FILES = ("install.py", "plugin/agy-codex/plugin.json", "plugin/agy-codex/assets/app.html")
Fetcher = Callable[..., tuple[int, bytes, dict[str, str]]]


def _version_key(version: str) -> tuple[Any, ...]:
    match = _SEMVER.fullmatch(version.strip())
    if not match:
        raise ValueError(f"无效的语义版本: {version!r}")
    major, minor, patch, prerelease = match.groups()
    parts = []
    for part in prerelease.split(".") if prerelease else ():
        if part.isdecimal():
            if len(part) > 1 and part.startswith("0"):
                raise ValueError(f"无效的预发布版本: {version!r}")
            parts.append((0, int(part)))
        else:
            parts.append((1, part))
    return int(major), int(minor), int(patch), prerelease is None, tuple(parts)


def compare_versions(a: str, b: str) -> int:
    left, right = _version_key(a), _version_key(b)
    return (left > right) - (left < right)


def _as_object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _read_json(path: Path) -> dict[str, Any]:
    try:
        return _as_object(json.loads(path.read_text(encoding="utf-8-sig")))
    except (OSError, ValueError):
        return {}


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n")


def _is_link_or_reparse_point(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def read_local_install_info(plugin_root: Path) -> dict[str, Any]:
    linked_root = _is_link_or_reparse_point(plugin_root)
    plugin_root = plugin_root.resolve()
    metadata = _read_json(plugin_root / "plugin.json")
    receipt = read_install_receipt(plugin_root) if not linked_root else {}
    source_root = plugin_root.parent.parent
    reason = None
    if plugin_root.parent.name == "plugin" and ((source_root / ".git").exists() or (source_root / "install.py").is_file()):
        reason = _DEV_REASON
    elif linked_root or plugin_root.name != "agy-codex" or not receipt:
        reason = "目标不是带有效安装收据的 agy-codex 目录，请使用安装脚本"
    elif not plugin_root.parent.is_dir() or not os.access(plugin_root.parent, os.W_OK | os.X_OK):
        reason = "插件安装目录不可写，请检查目录权限或手动安装更新"
    commit = str(receipt.get("commitSha") or "")
    return {
        "current_version": str(metadata.get("version") or "0.0.0"),
        "current_commit": commit.lower() if _COMMIT.fullmatch(commit) else None,
        "repository": metadata.get("repository"),
        "homepage": metadata.get("homepage"),
        "installed_at": receipt.get("installedAt"),
        "source_root": receipt.get("sourceRoot"),
        "can_self_update": reason is None,
        "self_update_blocked_reason": reason,
    }


# 安装器会原地更换磁盘文件，启动时的版本不能在查询更新状态时重新读取。
_RUNNING_ROOT = Path(__file__).resolve().parents[1]
_RUNNING_VERSION = _read_json(_RUNNING_ROOT / "plugin.json").get("version")
_RUNNING_COMMIT = read_install_receipt(_RUNNING_ROOT).get("commitSha")


def parse_github_repo(plugin_meta: dict[str, Any]) -> str:
    for value in (os.environ.get("AGY_CODEX_UPDATE_REPO"), plugin_meta.get("repository"), plugin_meta.get("homepage")):
        if isinstance(value, dict):
            value = value.get("url")
        if not isinstance(value, str):
            continue
        candidate = value.strip().removeprefix("git+")
        if "://" in candidate:
            try:
                url = urllib.parse.urlsplit(candidate)
                if url.hostname not in {"github.com", "www.github.com"}:
                    continue
                candidate = url.path.strip("/")
            except ValueError:
                continue
        candidate = candidate.removesuffix(".git")
        if _REPO_SLUG.fullmatch(candidate):
            return candidate
    return DEFAULT_REPO


def _validate_download_url(url: str) -> None:
    if "\\" in url or any(ord(c) <= 32 or ord(c) == 127 for c in url):
        raise ValueError("拒绝格式不安全的更新 URL")
    parsed = urllib.parse.urlsplit(url)
    if (
        parsed.scheme != "https" or parsed.hostname not in ALLOWED_DOWNLOAD_HOSTS
        or parsed.port not in (None, 443) or parsed.username is not None or parsed.password is not None
    ):
        raise ValueError("更新 URL 必须使用白名单内的 HTTPS GitHub 主机")


class _GitHubRedirectHandler(urllib.request.HTTPRedirectHandler):
    def http_error_302(self, req, fp, code, msg, headers):
        # 限流时只读取 latest 指向的发布标签，不跟随跳转去解析 HTML。
        if req.full_url.startswith("https://github.com/") and req.full_url.endswith("/releases/latest"):
            return fp
        return super().http_error_302(req, fp, code, msg, headers)

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            _validate_download_url(newurl)
        except ValueError:
            fp.close()
            raise
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _read_limited(response) -> bytes:
    length = response.headers.get("Content-Length", "")
    if length.isdecimal() and int(length) > MAX_DOWNLOAD_BYTES:
        raise ValueError("下载大小超过 32 MB 限制")
    deadline = time.monotonic() + 90
    data = bytearray()
    while chunk := response.read(min(_CHUNK_SIZE, MAX_DOWNLOAD_BYTES + 1 - len(data))):
        data.extend(chunk)
        if len(data) > MAX_DOWNLOAD_BYTES:
            raise ValueError("下载大小超过 32 MB 限制")
        if time.monotonic() > deadline:
            raise TimeoutError("下载更新包超时")
    return bytes(data)


def _fetch(url: str) -> tuple[int, bytes, dict[str, str]]:
    _validate_download_url(url)
    opener = urllib.request.build_opener(_GitHubRedirectHandler())
    request = urllib.request.Request(url, headers={"User-Agent": "agy-codex-updater"})
    if url.startswith("https://api.github.com/"):
        request.add_header("Accept", "application/vnd.github+json")
        token = (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "").strip()
        if token:
            request.add_unredirected_header("Authorization", f"Bearer {token}")
    try:
        with opener.open(request, timeout=15) as response:
            _validate_download_url(response.geturl())
            return response.status, _read_limited(response), dict(response.headers)
    except urllib.error.HTTPError as exc:
        with exc:
            if exc.code < 400:
                raise ValueError("GitHub 返回了无法安全处理的重定向") from exc
            return exc.code, b"", dict(exc.headers or {})


def _request(url: str, fetcher: Fetcher | None) -> tuple[int, bytes, dict[str, str]]:
    _validate_download_url(url)
    status, body, headers = (fetcher or _fetch)(url)
    if len(body) > MAX_DOWNLOAD_BYTES:
        raise ValueError("下载大小超过 32 MB 限制")
    return status, body, headers


def _require_success(status: int) -> None:
    if status in (403, 429):
        raise ValueError(f"GitHub 请求受限 (HTTP {status})，请稍后重试")
    if status != 200:
        raise ValueError(f"GitHub 请求失败 (HTTP {status})")


def _request_json(url: str, fetcher: Fetcher | None) -> dict[str, Any]:
    status, body, _ = _request(url, fetcher)
    _require_success(status)
    result = json.loads(body)
    if not isinstance(result, dict):
        raise ValueError("GitHub 返回了无效的 JSON 对象")
    return result


def _download_zip(url: str, dest: Path, *, fetcher: Fetcher | None = None,
                  expected_sha256: str | None = None) -> None:
    status, body, _ = _request(url, fetcher)
    _require_success(status)
    if expected_sha256 and hashlib.sha256(body).hexdigest() != expected_sha256.lower():
        raise ValueError("更新包 SHA-256 校验失败")
    dest.write_bytes(body)


def _archive_member_path(info: zipfile.ZipInfo) -> tuple[str, ...]:
    name = info.orig_filename
    parts = tuple(name.removesuffix("/").split("/"))
    if any(
        not part or part in {".", ".."} or part.endswith((".", " "))
        or any(c in r'\:<>"|?*' or ord(c) < 32 for c in part)
        or _WINDOWS_DEVICE.fullmatch(part.partition(".")[0].rstrip(" "))
        for part in parts
    ):
        raise ValueError(f"不安全的 ZIP 路径: {name!r}")
    if stat.S_IFMT(info.external_attr >> 16) == stat.S_IFLNK:
        raise ValueError(f"更新包不允许包含符号链接: {name!r}")
    return parts


def _safe_extract_zip(zip_path: Path, dest_dir: Path) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    if dest_dir.is_symlink() or any(dest_dir.iterdir()):
        raise ValueError("解压目标必须是空目录")
    dest_dir = dest_dir.resolve()
    with zipfile.ZipFile(zip_path) as archive:
        members = archive.infolist()
        if len(members) > 20000 or sum(info.file_size for info in members) > _MAX_EXTRACT_BYTES:
            raise ValueError("更新包解压后超过安全限制")
        files: set[Path] = set()
        paths = []
        for info in members:
            target = dest_dir.joinpath(*_archive_member_path(info))
            if not target.resolve().is_relative_to(dest_dir):
                raise ValueError(f"ZIP 路径超出解压目录: {info.filename!r}")
            paths.append((info, target))
            if not info.is_dir():
                files.add(target)
        roots = {
            install.parent for install in files if install.name == "install.py"
            and all(install.parent / name in files for name in _REQUIRED_ARCHIVE_FILES)
        }
        if len(roots) != 1:
            raise ValueError("更新包缺少唯一的插件安装根目录、清单或 UI 构建产物")
        extracted_bytes = 0
        for info, target in paths:
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info) as reader, target.open("xb") as writer:
                while chunk := reader.read(_CHUNK_SIZE):
                    extracted_bytes += len(chunk)
                    if extracted_bytes > _MAX_EXTRACT_BYTES:
                        raise ValueError("更新包解压后超过安全限制")
                    writer.write(chunk)
        return roots.pop()


def _release_package(release: dict[str, Any], tag: str, version: str, fetcher: Fetcher | None
                     ) -> tuple[str | None, str | None]:
    raw_assets = release.get("assets")
    if not isinstance(raw_assets, list):
        return None, None
    assets = [_as_object(item) for item in raw_assets]
    for name in (f"agy-codex-{tag}.zip", f"agy-codex-{version}.zip"):
        for asset in assets:
            url = asset.get("browser_download_url")
            if asset.get("name") == name and isinstance(url, str) and url:
                _validate_download_url(url)
                return url, _release_checksum(asset, assets, name, fetcher)
    # 源码 ZIP 与打包产物不是同一文件，回退时不继承资产摘要。
    return None, None


def _release_checksum(asset: dict[str, Any], assets: list[dict[str, Any]], name: str,
                      fetcher: Fetcher | None) -> str | None:
    digests = set()
    value = asset.get("digest")
    if isinstance(value, str) and value.startswith("sha256:"):
        digest = value.removeprefix("sha256:")
        if not _SHA256.fullmatch(digest):
            raise ValueError("GitHub Release 提供的 SHA-256 摘要无效")
        digests.add(digest.lower())
    for sidecar in assets:
        url = sidecar.get("browser_download_url")
        if sidecar.get("name") != name + ".sha256" or not isinstance(url, str) or not url:
            continue
        status, content, _ = _request(url, fetcher)
        _require_success(status)
        fields = content.decode("utf-8-sig").strip().split(maxsplit=1)
        if not fields or not _SHA256.fullmatch(fields[0]) or (len(fields) == 2 and fields[1].lstrip("*") != name):
            raise ValueError("GitHub Release 提供的 SHA-256 校验文件无效")
        digests.add(fields[0].lower())
    if len(digests) > 1:
        raise ValueError("GitHub Release 提供了互相冲突的 SHA-256 摘要")
    return next(iter(digests), None)


def _remote_main_from_atom(repo: str, fetcher: Fetcher | None) -> tuple[dict[str, Any], str, str | None]:
    """Rate-limit-free fallback using github.com main.atom + raw.githubusercontent.com."""
    atom_url = f"https://github.com/{repo}/commits/main.atom"
    status, raw, _ = _request(atom_url, fetcher)
    _require_success(status)
    text = raw.decode("utf-8", errors="replace")
    entry_match = re.search(r"<entry\b[^>]*>(.*?)</entry>", text, re.DOTALL)
    if not entry_match:
        raise ValueError("GitHub Atom 未包含提交记录")
    entry = entry_match.group(1)
    sha_match = re.search(r"Commit/([0-9a-fA-F]{40})", entry)
    if not sha_match:
        raise ValueError("GitHub Atom 未包含有效的提交 SHA")
    sha = sha_match.group(1).lower()
    title_match = re.search(r"<title[^>]*>(.*?)</title>", entry, re.DOTALL)
    updated_match = re.search(r"<updated[^>]*>(.*?)</updated>", entry, re.DOTALL)
    notes = html.unescape(title_match.group(1)).strip()[:1200] if title_match else ""
    published_at = updated_match.group(1).strip() if updated_match else None
    manifest = _request_json(f"https://raw.githubusercontent.com/{repo}/{sha}/plugin/agy-codex/plugin.json", fetcher)
    version = str(manifest.get("version") or "")
    _version_key(version)
    return {
        "channel": "main",
        "remote_version": version,
        "remote_commit": sha,
        "remote_short_commit": sha[:7],
        "latest_id": f"{version}@{sha[:7]}",
        "release_url": f"https://github.com/{repo}/commit/{sha}",
        "notes": notes,
        "published_at": published_at,
    }, f"https://codeload.github.com/{repo}/zip/{sha}", None


def _latest_release(repo: str, fetcher: Fetcher | None) -> dict[str, Any] | None:
    status, raw, _ = _request(f"https://api.github.com/repos/{repo}/releases/latest", fetcher)
    if status == 404:
        return None
    if status not in (403, 429):
        _require_success(status)
        return _as_object(json.loads(raw))

    # REST 限流不等于没有发布版本。只接受同仓库的 HTTPS 发布跳转。
    latest = f"https://github.com/{repo}/releases/latest"
    status, _, headers = _request(latest, fetcher)
    if status == 404:
        return None
    if status != 302:
        _require_success(status)
        raise ValueError("GitHub 未返回最新 Release 标签跳转")
    location = next((val for key, val in headers.items() if key.lower() == "location"), "")
    url = urllib.parse.urljoin(latest, location)
    _validate_download_url(url)
    parsed = urllib.parse.urlsplit(url)
    prefix = f"/{repo}/releases/tag/"
    if (parsed.hostname != "github.com" or not parsed.path.casefold().startswith(prefix.casefold())
            or parsed.query or parsed.fragment):
        raise ValueError("GitHub Release 标签跳转与仓库不匹配")
    return {"tag_name": urllib.parse.unquote(parsed.path[len(prefix):]), "html_url": url}


def _remote_update(repo: str, channel: str, fetcher: Fetcher | None) -> tuple[dict[str, Any], str, str | None]:
    api_url = f"https://api.github.com/repos/{repo}"
    archive_url = f"https://codeload.github.com/{repo}/zip"
    if channel != "main":
        release = _latest_release(repo, fetcher)
        if release is None and channel == "release":
            raise ValueError("GitHub 未找到最新 Release (HTTP 404)；release 通道不会回退到 main")
        if release is not None:
            tag = str(release.get("tag_name") or "")
            _version_key(tag)
            version = tag[1:] if tag.startswith(("v", "V")) else tag
            asset_url, checksum = _release_package(release, tag, version, fetcher)
            source_url = f"{archive_url}/refs/tags/{urllib.parse.quote(tag, safe='')}"
            return {
                "channel": "release",
                "remote_version": version,
                "latest_id": version,
                "release_url": release.get("html_url"),
                "notes": str(release.get("body") or "")[:1200],
                "published_at": release.get("published_at"),
            }, asset_url or source_url, checksum

    status, raw, _ = _request(f"{api_url}/commits/main", fetcher)
    if status in (403, 429):
        try:
            return _remote_main_from_atom(repo, fetcher)
        except Exception:
            _require_success(status)
    _require_success(status)
    head = _as_object(json.loads(raw))
    sha = str(head.get("sha") or "").lower()
    if not _COMMIT.fullmatch(sha):
        raise ValueError("GitHub main 未返回有效的提交 SHA")
    manifest = _request_json(f"https://raw.githubusercontent.com/{repo}/{sha}/plugin/agy-codex/plugin.json", fetcher)
    commit = _as_object(head.get("commit"))
    version = str(manifest.get("version") or "")
    return {
        "channel": "main",
        "remote_version": version,
        "remote_commit": sha,
        "remote_short_commit": sha[:7],
        "latest_id": f"{version}@{sha[:7]}",
        "release_url": f"https://github.com/{repo}/commit/{sha}",
        "notes": str(commit.get("message") or "")[:1200],
        "published_at": _as_object(commit.get("committer")).get("date") or _as_object(commit.get("author")).get("date"),
    }, f"{archive_url}/{sha}", None


def _validate_channel(channel: str) -> None:
    if channel not in _CHANNELS:
        raise ValueError("channel 必须是 auto、release 或 main")


def _check_for_updates(plugin_root: Path, data_dir: Path, *, force: bool, channel: str,
                       dismiss_version: str | None, fetcher: Fetcher | None, respect_auto_check: bool = False,
                       ) -> tuple[dict[str, Any], str | None, str | None]:
    _validate_channel(channel)
    local = read_local_install_info(plugin_root)
    repo = parse_github_repo(local)
    cache_path = data_dir / _CHECK_FILE
    state_path = data_dir / _STATE_FILE
    cache = _read_json(cache_path)
    now = time.time()
    context = {name: local[name] for name in (
        "current_version", "current_commit", "can_self_update", "self_update_blocked_reason",
    )}
    result = {
        **context, "ok": True, "repo": repo, "channel": channel, "requested_channel": channel, "remote_version": None,
        "remote_commit": None, "remote_short_commit": None, "latest_id": None, "update_available": False,
        "dismissed_version": cache.get("dismissed_version"), "is_dismissed": False, "release_url": None,
        "notes": "", "published_at": None, "checked_at": None, "from_cache": False, "error": None,
        "comparable": True,
    }
    if dismiss_version is not None:
        with _lock_transition(data_dir):
            cache = _read_json(cache_path)
            result.update(cache, dismissed_version=dismiss_version)
            result.update(is_dismissed=bool(dismiss_version and dismiss_version == result["latest_id"]))
            _write_json(cache_path, result)
        return {**result, **context, "from_cache": bool(cache)}, None, None

    if not force and respect_auto_check:
        mapping = _as_object(_read_json(data_dir / "workbench-config.json").get("mapping"))
        if mapping.get("auto_check_updates") is False:
            return {**result, "skipped": True, "auto_check_disabled": True}, None, None

    if not force:
        state = _read_json(state_path)
        failed_at = state.get("last_failed_check_at")
        if isinstance(failed_at, (int, float)) and 0 <= now - failed_at < FAILED_CHECK_BACKOFF_SEC:
            return {
                **result, "ok": False, "from_cache": True, "checked_at": failed_at,
                "error": state.get("last_error"), "backoff_remaining_sec": math.ceil(FAILED_CHECK_BACKOFF_SEC - (now - failed_at)),
            }, None, None

    checked_at = cache.get("checked_at")
    cached_req_channel = cache.get("requested_channel") or cache.get("channel")
    if (
        not force and cache.get("ok") and isinstance(checked_at, (int, float))
        and 0 <= now - checked_at < DEFAULT_CHECK_TTL_SEC
        and cached_req_channel == channel
        and all(cache.get(k) == result[k] for k in ("repo", "current_version", "current_commit"))
    ):
        return {**result, **cache, **context, "from_cache": True}, None, None

    result["checked_at"] = now
    try:
        remote, zip_url, checksum = _remote_update(repo, channel, fetcher)
        version_delta = compare_versions(remote["remote_version"], result["current_version"])
        remote_commit, current_commit = remote.get("remote_commit"), result["current_commit"]
        result.update(remote, update_available=version_delta > 0 or bool(
            version_delta == 0 and remote_commit and current_commit and current_commit != remote_commit
        ))
        if remote["channel"] == "main" and version_delta == 0 and not current_commit:
            result.update(
                comparable=False, comparison_reason="本地安装未记录提交 SHA，无法比较同版本的 main 更新；请手动安装以记录提交。",
            )
        # 请求可能在忽略操作之前开始，保存时以最新的忽略记录为准。
        with _lock_transition(data_dir):
            result["dismissed_version"] = _read_json(cache_path).get("dismissed_version")
            result["is_dismissed"] = bool(result["dismissed_version"] and result["dismissed_version"] == result["latest_id"])
            _write_json(cache_path, result)
            state = _read_json(state_path)
            if any(key in state for key in _FAILURE_KEYS):
                _write_json(state_path, {key: value for key, value in state.items() if key not in _FAILURE_KEYS})
        return result, zip_url, checksum
    except (OSError, ValueError, RuntimeError, http.client.HTTPException) as exc:
        result.update(ok=False, error=f"检查更新失败: {exc}", update_available=False)
        try:
            with _lock_transition(data_dir):
                state = _read_json(state_path)
                state.update(last_failed_check_at=time.time(), last_error=result["error"])
                _write_json(state_path, state)
        except OSError:
            # 缓存不可写时仍向调用者返回原始检查失败原因。
            pass
        return result, None, None


def check_for_updates(plugin_root: Path, data_dir: Path, *, force: bool = False, channel: str = "auto",
                      dismiss_version: str | None = None, fetcher: Fetcher | None = None,
                      respect_auto_check: bool = False) -> dict[str, Any]:
    result, _, _ = _check_for_updates(
        plugin_root, data_dir, force=force, channel=channel, dismiss_version=dismiss_version, fetcher=fetcher,
        respect_auto_check=respect_auto_check,
    )
    return result


def _pid_alive(pid: Any) -> bool:
    if type(pid) is not int or not 0 < pid <= 0x7FFFFFFF:
        return False
    if pid == os.getpid():
        return True
    if os.name == "nt":
        # Windows 上 os.kill(pid, 0) 可能终止目标进程；改用只读进程句柄。
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel.CloseHandle.restype = wintypes.BOOL
        handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return ctypes.get_last_error() == 5  # ERROR_ACCESS_DENIED
        try:
            return kernel.WaitForSingleObject(handle, 0) == 258  # WAIT_TIMEOUT: still running
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


@contextmanager
def _lock_transition(data_dir: Path) -> Iterator[None]:
    # 将判断过期、移除旧锁和原子新建串行化，避免不同 MCP 进程误删互相的新锁。
    data_dir.mkdir(parents=True, exist_ok=True)
    with (data_dir / "update-lock.guard").open("a+b") as guard:
        if os.name == "nt":
            import msvcrt

            if guard.tell() == 0:
                guard.write(b"\0")
                guard.flush()
            guard.seek(0)
            msvcrt.locking(guard.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                guard.seek(0)
                msvcrt.locking(guard.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(guard, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(guard, fcntl.LOCK_UN)


def _with_phase(state: dict[str, Any], phase: str, *, error: str | None = None,
                message: str | None = None) -> dict[str, Any]:
    return {
        **state, "status": phase, "phase_label": _PHASE_MESSAGES[phase], "updated_at": time.time(),
        "message": message or error or _PHASE_MESSAGES[phase], "error": error,
    }


def _read_state_and_recover(data_dir: Path) -> tuple[dict[str, Any], bool]:
    """调用方须先获取状态转换锁。"""
    state_path = data_dir / _STATE_FILE
    lock = data_dir / _LOCK_FILE
    state = _read_json(state_path)
    try:
        live = time.time() - lock.stat().st_mtime <= STALE_LOCK_SEC and _pid_alive(_read_json(lock).get("pid"))
        if not live:
            lock.unlink(missing_ok=True)
    except FileNotFoundError:
        live = False
    if not live and state.get("status") in _ACTIVE:
        state = _with_phase(state, "failed", error=_INTERRUPTED)
        _write_json(state_path, state)
    return state, live


def _same_build(version: Any, commit: Any, target_version: Any, target_commit: Any) -> bool:
    if not isinstance(version, str) or not isinstance(target_version, str):
        return False
    try:
        return compare_versions(version, target_version) == 0 and (
            not target_commit or str(commit or "").lower() == str(target_commit).lower()
        )
    except ValueError:
        return False


def _status_payload(plugin_root: Path, data_dir: Path, state: dict[str, Any]) -> dict[str, Any]:
    local = read_local_install_info(plugin_root)
    version, commit = local["current_version"], local["current_commit"]
    check = _read_json(data_dir / _CHECK_FILE)
    # 旧检查基于另一份本地安装时不能冒充最新结果（尤其是同版本不同 main 提交）。
    if check and (check.get("current_version"), check.get("current_commit")) != (version, commit):
        check = {}
    if state.get("status") == "completed":
        target = state.get("target_version"), state.get("target_commit")
        on_disk = _same_build(version, commit, *target)
        running = (_RUNNING_VERSION, _RUNNING_COMMIT) if plugin_root.resolve() == _RUNNING_ROOT else (version, commit)
        applied = state.get("completed_by") != _INSTANCE_ID and _same_build(*running, *target)
        # 状态文件由多进程共享，不能因本实例已生效而抹掉其他旧进程的重载提示。
        if not on_disk or applied:
            state = {}
    fields = {
        "status": "idle", "phase_label": _PHASE_MESSAGES["idle"], "target_version": None,
        "target_commit": None, "channel": "auto", "started_at": None, "updated_at": None,
        "completed_at": None, "restart_required": False, "message": _PHASE_MESSAGES["idle"], "error": None,
    }
    return {
        **{name: state.get(name, default) for name, default in fields.items()},
        **{name: local[name] for name in (
            "current_version", "current_commit", "can_self_update", "self_update_blocked_reason",
        )},
        "instance_id": _INSTANCE_ID,
        "check": {key: check[key] for key in _PUBLIC_CHECK_FIELDS if key in check} or None,
    }


def get_update_status(plugin_root: Path, data_dir: Path) -> dict[str, Any]:
    if not (data_dir / _STATE_FILE).exists() and not (data_dir / _LOCK_FILE).exists():
        return _status_payload(plugin_root, data_dir, {})
    with _lock_transition(data_dir):
        state, _ = _read_state_and_recover(data_dir)
    return _status_payload(plugin_root, data_dir, state)


def _plugin_install(source: Path, plugins_dir: Path, codex_home: Path, data_dir: Path,
                    commit: str | None) -> None:
    script = source / "install.py"
    args = [sys.executable, str(script), "--skip-doctor", "--plugins-dir", str(plugins_dir)]
    installed = read_install_receipt(plugins_dir / "agy-codex")
    # MCP 传入的是运行时解析结果，不代表用户选择了永久绑定。仅传回原绑定或显式覆盖。
    ambient_home = os.environ.get("CODEX_HOME", "").strip()
    if "codexHome" in installed:
        args += ["--codex-home", installed["codexHome"]]
    elif (codex_home != (Path.home() / ".codex").resolve()
          and (not ambient_home or codex_home != Path(ambient_home).expanduser().resolve())):
        args += ["--codex-home", str(codex_home)]
    if "dataDir" in installed:
        args += ["--data-dir", installed["dataDir"]]
    installer = script.read_text(encoding="utf-8")
    if commit and "--commit-sha" in installer:
        args += ["--commit-sha", commit]
    if installed:
        layout = installed.get("uiLayout", "mcp-default")  # Receipts predating the layout field were MCP-only.
        if "--ui-layout" in installer:
            target_layout = "mcp-default" if (layout == "mcp-only" and "mcp-only" not in installer) else layout
            args += ["--ui-layout", target_layout]
        elif layout == "sidecar-capsule":
            raise ValueError(f"The target installer cannot preserve UI layout {layout!r}.")
    env = {key: value for key, value in child_process_env().items()
           if key.upper() not in {"GITHUB_TOKEN", "GH_TOKEN", "OPENAI_API_KEY", "CODEX_API_KEY",
                                  "CODEX_HOME", "AGY_CODEX_DATA_DIR"}}
    result = subprocess.run(
        args, cwd=source, stdin=subprocess.DEVNULL, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=120,
        env={**env, "PYTHONIOENCODING": "utf-8"},
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if result.returncode:
        detail = (result.stderr or result.stdout).strip()[-1200:]
        raise RuntimeError(f"安装程序失败 (退出码 {result.returncode}): {detail}")


@contextmanager
def _update_job(plugins_dir: Path) -> Iterator[Path]:
    # 让解包源码与数据目录分离。提交成功后的 Windows 清理错误不应触发重复安装。
    installed = False
    try:
        with tempfile.TemporaryDirectory(
            prefix=".agy-codex-update-", dir=plugins_dir, ignore_cleanup_errors=True,
        ) as job_path:
            yield Path(job_path)
            installed = True
    except OSError:
        if not installed:
            raise
        logging.getLogger(__name__).warning("插件已安装，但更新临时目录未能完全清理。")


def start_plugin_update(
    plugin_root: Path, data_dir: Path, *, channel: str = "auto", expected_version: str | None = None,
    codex_home: Path | None = None, plugins_dir_override: Path | None = None,
    fetcher: Fetcher | None = None, sync: bool = False,
) -> dict[str, Any]:
    _validate_channel(channel)
    initial = _status_payload(plugin_root, data_dir, {})
    if not initial["can_self_update"]:
        return _with_phase(initial, "failed", error=initial["self_update_blocked_reason"])
    plugin_root = plugin_root.resolve()
    target_plugins = (plugins_dir_override if plugins_dir_override is not None else plugin_root.parent).resolve()
    target_plugin = target_plugins / "agy-codex"
    target_info = read_local_install_info(target_plugin)
    if not target_info["can_self_update"]:
        return _with_phase(initial, "failed", error=target_info["self_update_blocked_reason"])
    target_home = Path(codex_home or os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().resolve()
    resolved_data = data_dir.resolve()
    installed = read_install_receipt(target_plugin)
    for protected in (target_plugins, target_home, Path(installed.get("codexHome", target_home)).resolve()):
        if resolved_data.is_relative_to(protected) or protected.is_relative_to(resolved_data):
            return _with_phase(initial, "failed", error="更新数据目录不能与插件目录或 CODEX_HOME 重叠")
    try:
        ensure_data_receipt(data_dir)
    except (OSError, ValueError) as exc:
        return _with_phase(initial, "failed", error=str(exc))
    data_dir = data_dir.resolve()

    lock = data_dir / _LOCK_FILE
    state_path = data_dir / _STATE_FILE
    job_id = uuid.uuid4().hex
    state = _with_phase({"channel": channel, "started_at": time.time()}, "checking")
    with _lock_transition(data_dir):
        previous, live = _read_state_and_recover(data_dir)
        if live:
            return _status_payload(plugin_root, data_dir, previous)
        state.update({key: previous[key] for key in _FAILURE_KEYS if key in previous})
        try:
            with lock.open("x", encoding="utf-8") as writer:
                json.dump({"pid": os.getpid(), "job_id": job_id}, writer)
            _write_json(state_path, state)
        except OSError:
            lock.unlink(missing_ok=True)
            raise

    def owns_lock() -> bool:
        claim = _read_json(lock)
        return claim.get("pid") == os.getpid() and claim.get("job_id") == job_id

    def advance(phase: str, *, error: str | None = None, message: str | None = None, **fields: Any) -> None:
        nonlocal state
        with _lock_transition(data_dir):
            if not owns_lock():
                raise RuntimeError(_INTERRUPTED)
            lock.touch()
            state = _with_phase({**_read_json(state_path), **fields}, phase, error=error, message=message)
            _write_json(state_path, state)

    def release() -> None:
        with _lock_transition(data_dir):
            if owns_lock():
                lock.unlink(missing_ok=True)

    def perform() -> None:
        try:
            check, url, checksum = _check_for_updates(
                plugin_root, data_dir, force=True, channel=channel, dismiss_version=None, fetcher=fetcher,
            )
            if not check["ok"]:
                raise RuntimeError(check["error"])
            version = check["remote_version"]
            commit = check["remote_commit"]
            actual_channel = "main" if commit else "release"
            if (check["channel"] != actual_channel or (channel != "auto" and channel != actual_channel)
                    or (channel == "auto" and commit and expected_version is not None and "@" not in expected_version)):
                raise RuntimeError("更新通道已变化，请重新检查后再更新")
            if expected_version is not None and expected_version not in (version, f"v{version}", check["latest_id"]):
                raise RuntimeError("最新版本已变化，请重新检查后再更新")
            if not check["update_available"] or not url:
                raise RuntimeError("没有可安装的更新")
            advance("downloading", target_version=version, target_commit=commit, channel=actual_channel)
            with _update_job(target_plugins) as job:
                archive = job / "update.zip"
                _download_zip(url, archive, fetcher=fetcher)
                advance("verifying")
                if checksum:
                    digest = hashlib.sha256()
                    with archive.open("rb") as reader:
                        while chunk := reader.read(_CHUNK_SIZE):
                            digest.update(chunk)
                    if digest.hexdigest() != checksum:
                        raise ValueError("更新包 SHA-256 校验失败")
                source = _safe_extract_zip(archive, job / "source")
                manifest = _read_json(source / "plugin" / "agy-codex" / "plugin.json")
                if compare_versions(str(manifest.get("version") or ""), version) != 0:
                    raise ValueError("更新包清单版本与 GitHub 版本不一致")
                advance("installing")
                target_info = read_local_install_info(target_plugin)
                if not target_info["can_self_update"]:
                    raise ValueError(target_info["self_update_blocked_reason"])
                _plugin_install(source, target_plugins, target_home, data_dir, commit)
            cache_path = data_dir / _CHECK_FILE
            with _lock_transition(data_dir):
                cache = _read_json(cache_path)
                if owns_lock() and cache.get("repo") == check["repo"] and cache.get("latest_id") == check["latest_id"]:
                    local = read_local_install_info(plugin_root)
                    _write_json(cache_path, {
                        **cache, "update_available": False, "current_version": local["current_version"],
                        "current_commit": local["current_commit"],
                    })
            label = version if version.startswith(("v", "V")) else f"v{version}"
            advance(
                "completed", completed_at=time.time(), completed_by=_INSTANCE_ID, restart_required=True,
                message=f"已同步至 {label}，请在 Antigravity 设置 -> MCP Servers 中刷新 agy-codex 或重启客户端生效",
            )
        except Exception as exc:
            # 后台边界必须为 ZIP、网络或子进程异常写入终态，不能只在 stderr 退出。
            try:
                advance("failed", error=str(exc) or type(exc).__name__)
            except (OSError, RuntimeError):
                # 其他进程已接管过期锁时，不覆盖新任务的状态。
                pass
        finally:
            release()

    if sync:
        perform()
        return get_update_status(plugin_root, data_dir)
    try:
        threading.Thread(target=perform, name="agy-codex-update", daemon=True).start()
    except RuntimeError as exc:
        try:
            advance("failed", error=str(exc))
        finally:
            release()
    return _status_payload(plugin_root, data_dir, state)
