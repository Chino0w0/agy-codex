"""Active Antigravity conversation scope and title synchronization helpers."""
from __future__ import annotations

import ipaddress
import json
import os
import re
import socket
import stat
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Mapping

ACTIVE_SCOPE_FILENAME = "active-scope.json"
TITLE_CACHE_FILENAME = "scope-title-cache.json"
SCOPE_LOCK_FILENAME = ".scope.lock"
_THREAD_LOCK = threading.RLock()
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$", re.I)
_DEFAULT_TITLE_RE = re.compile(r"^(?:conversation|session|chat)(?:[-_ ]?(?:id|default))?$", re.I)


def _is_link(path: Path) -> bool:
    try:
        st = path.lstat()
        return stat.S_ISLNK(st.st_mode) or bool(
            getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        )
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        return True


def _safe_root(data_dir: Path) -> bool:
    try:
        root = Path(data_dir).expanduser()
        return not _is_link(root) and root.exists() and root.is_dir()
    except (OSError, ValueError):
        return False


def _atomic_json(path: Path, value: Any) -> None:
    if _is_link(path):
        raise OSError("refusing link")
    path.parent.mkdir(parents=True, exist_ok=True)
    if _is_link(path.parent):
        raise OSError("refusing linked parent")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(value, fh, ensure_ascii=False, separators=(",", ":"))
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        for attempt in range(8):
            try:
                os.replace(tmp_name, path)
                break
            except PermissionError:
                if os.name != "nt" or attempt == 7:
                    raise
                time.sleep(0.01 * (attempt + 1))
    finally:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass


def clean_scope_title(value: Any, limit: int = 120) -> str | None:
    if not isinstance(value, str) or limit <= 0:
        return None
    cleaned = "".join(ch for ch in value if ch.isprintable() and ch != "\u00b7").strip()
    return cleaned[:limit] or None


def is_raw_session_id_title(title: str | None, conversation_id: str) -> bool:
    cleaned = clean_scope_title(title)
    if not cleaned:
        return True
    cid = str(conversation_id or "").strip()
    return cleaned == cid or bool(_UUID_RE.fullmatch(cleaned)) or bool(_DEFAULT_TITLE_RE.fullmatch(cleaned))


@contextmanager
def _scope_lock(data_dir: Path) -> Iterator[None]:
    """Thread-safe and cross-process exclusive lock around scope metadata read-modify-write operations."""
    root = Path(data_dir).expanduser()
    lock_path = root / SCOPE_LOCK_FILENAME
    with _THREAD_LOCK:
        if _is_link(root) or _is_link(lock_path):
            raise OSError("refusing linked scope lock")
        root.mkdir(parents=True, exist_ok=True)
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        fd = os.open(lock_path, flags, 0o600)
        locked = False
        try:
            post_lstat = lock_path.lstat()
            fd_stat = os.fstat(fd)
            is_reparse = bool(getattr(post_lstat, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)
            if (
                stat.S_ISLNK(post_lstat.st_mode)
                or is_reparse
                or not stat.S_ISREG(fd_stat.st_mode)
                or not os.path.samestat(post_lstat, fd_stat)
            ):
                raise OSError("refusing linked scope lock")
            if os.name == "nt":
                import msvcrt

                if os.fstat(fd).st_size == 0:
                    os.write(fd, b"\0")
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
                locked = True
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX)
                locked = True
            yield
        finally:
            if locked:
                try:
                    if os.name == "nt":
                        import msvcrt

                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            os.close(fd)


def _loopback_address(value: str) -> str | None:
    """Validate and canonicalize a loopback-only host[:port] into a literal loopback IP target."""
    value = value.strip()
    if not value or any(ch in value for ch in "/@?#\\") or any(ch.isspace() for ch in value):
        return None
    port_str: str | None = None
    if value.startswith("["):
        match = re.fullmatch(r"\[([0-9a-fA-F:]+)\](?::([1-9][0-9]{0,4}))?", value)
        if not match:
            return None
        raw_host, port_str = match.group(1), match.group(2)
    else:
        match = re.fullmatch(r"([^:]+)(?::([1-9][0-9]{0,4}))?", value)
        if not match:
            return None
        raw_host, port_str = match.group(1), match.group(2)
    port: int | None = None
    if port_str is not None:
        port = int(port_str)
        if not 0 < port < 65536:
            return None
    suffix = f":{port}" if port is not None else ""
    try:
        addr = ipaddress.ip_address(raw_host)
    except ValueError:
        if raw_host.lower() != "localhost":
            return None
        try:
            infos = socket.getaddrinfo("localhost", port or 80, type=socket.SOCK_STREAM)
        except OSError:
            return None
        if not infos:
            return None
        resolved_ips: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
        for info in infos:
            ip_text = str(info[4][0]).split("%", 1)[0]
            try:
                resolved = ipaddress.ip_address(ip_text)
            except ValueError:
                return None
            if not resolved.is_loopback:
                return None
            resolved_ips.append(resolved)
        chosen = next((ip for ip in resolved_ips if ip.version == 4), resolved_ips[0])
        return (f"[{chosen}]{suffix}" if chosen.version == 6 else f"{chosen}{suffix}")
    if not addr.is_loopback:
        return None
    return f"[{addr}]{suffix}" if addr.version == 6 else f"{addr}{suffix}"


def _title_from_response(data: Any) -> str | None:
    candidates = []
    if isinstance(data, dict):
        candidates.extend([
            data.get("annotations", {}).get("title") if isinstance(data.get("annotations"), dict) else None,
            data.get("conversation", {}).get("annotations", {}).get("title") if isinstance(data.get("conversation"), dict) and isinstance(data["conversation"].get("annotations"), dict) else None,
            data.get("state", {}).get("summary") if isinstance(data.get("state"), dict) else None,
            data.get("conversation", {}).get("state", {}).get("summary") if isinstance(data.get("conversation"), dict) and isinstance(data["conversation"].get("state"), dict) else None,
        ])
    for value in candidates:
        title = clean_scope_title(value)
        if title:
            return title
    return None


def lookup_conversation_title(data_dir: Path, conversation_id: str, *, env: Mapping[str, str] | None = None, timeout: float = 0.3, cache_ttl_sec: float = 300.0) -> str | None:
    """Resolve a real title from the loopback ConversationService, with a short safe cache."""
    if not conversation_id or not _safe_root(data_dir):
        return None
    cache_path = Path(data_dir) / TITLE_CACHE_FILENAME
    now = time.time()
    try:
        with _THREAD_LOCK:
            if not _is_link(cache_path) and cache_path.is_file():
                cached = json.loads(cache_path.read_text(encoding="utf-8"))
                entry = cached.get(conversation_id) if isinstance(cached, dict) else None
                if isinstance(entry, dict) and now - float(entry.get("updated_at", 0)) <= cache_ttl_sec:
                    title = clean_scope_title(entry.get("title"))
                    if title:
                        return title
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        pass
    environment = os.environ if env is None else env
    address = _loopback_address(str(environment.get("ANTIGRAVITY_LS_ADDRESS", "")))
    token = str(environment.get("ANTIGRAVITY_CSRF_TOKEN", ""))
    if not address or not token:
        return None
    try:
        req = urllib.request.Request(
            f"http://{address}/product.v1.ConversationService/GetConversation",
            data=json.dumps({"conversationId": conversation_id}).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-Codeium-Csrf-Token": token},
            method="POST",
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=max(0.001, float(timeout))) as response:
            title = _title_from_response(json.loads(response.read(262144).decode("utf-8")))
        if not title:
            return None
        with _scope_lock(Path(data_dir)):
            records: dict[str, Any] = {}
            try:
                if not _is_link(cache_path) and cache_path.is_file():
                    loaded = json.loads(cache_path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        records = loaded
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                records = {}
            records[conversation_id] = {"title": title, "updated_at": now}
            records = dict(sorted(records.items(), key=lambda item: float(item[1].get("updated_at", 0)) if isinstance(item[1], dict) else 0, reverse=True)[:64])
            _atomic_json(cache_path, records)
        return title
    except Exception:
        return None


def record_active_scope(data_dir: Path, conversation_id: str | None, conversation_title: str | None = None, *, resolve_remote_title: bool = False, env: Mapping[str, str] | None = None, fallback_workspace: str | None = None) -> dict[str, Any] | None:
    """Atomically record the active conversation and a trustworthy display title."""
    try:
        if not _safe_root(data_dir):
            return None
        cid = str(conversation_id or "").strip()
        if not cid or cid.lower() == "default":
            return None
        path = Path(data_dir) / ACTIVE_SCOPE_FILENAME
        title = clean_scope_title(conversation_title)
        workspace = clean_scope_title(fallback_workspace)
        remote_title: str | None = None
        if resolve_remote_title and (not title or is_raw_session_id_title(title, cid) or (workspace and title == workspace)):
            remote_title = lookup_conversation_title(Path(data_dir), cid, env=env)
        with _scope_lock(Path(data_dir)):
            old: dict[str, Any] = {}
            try:
                if not _is_link(path) and path.is_file():
                    loaded = json.loads(path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        old = loaded
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                old = {}
            old_title = clean_scope_title(old.get("conversation_title")) if old.get("conversation_id") == cid else None
            resolved_title = remote_title or title
            if old_title and (not resolved_title or (is_raw_session_id_title(resolved_title, cid) and not is_raw_session_id_title(old_title, cid))):
                resolved_title = old_title
            if not resolved_title and workspace:
                resolved_title = workspace
            old_seq = old.get("seq")
            next_seq = (old_seq + 1) if type(old_seq) is int and old_seq >= 0 else 1
            result = {
                "conversation_id": cid,
                "conversation_title": resolved_title,
                "updated_at": time.time(),
                "seq": next_seq,
            }
            _atomic_json(path, result)
            return result
    except Exception:
        return None


def read_active_scope(data_dir: Path) -> tuple[str | None, str | None]:
    try:
        if not _safe_root(data_dir):
            return None, None
        path = Path(data_dir) / ACTIVE_SCOPE_FILENAME
        with _THREAD_LOCK:
            if _is_link(path) or not path.is_file():
                return None, None
            value = json.loads(path.read_text(encoding="utf-8"))
        cid = str(value.get("conversation_id") or "").strip() if isinstance(value, dict) else ""
        if not cid or cid.lower() == "default":
            return None, None
        return cid, clean_scope_title(value.get("conversation_title"))
    except Exception:
        return None, None
