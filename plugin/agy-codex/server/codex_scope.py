"""Active Antigravity conversation scope and title synchronization helpers."""
from __future__ import annotations

import http.client
import ipaddress
import json
import os
import re
import socket
import stat
import tempfile
import threading
import time
import urllib.request
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Mapping

ACTIVE_SCOPE_FILENAME = "active-scope.json"
TITLE_CACHE_FILENAME = "scope-title-cache.json"
SCOPE_LOCK_FILENAME = ".scope.lock"
_TITLE_CACHE_LIMIT = 256 * 1024
_TITLE_CACHE_ENTRIES = 128
_THREAD_LOCK = threading.RLock()
_LIST_SYNC_TIMES: dict[str, float] = {}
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
    if value[:7].lower() == "http://":
        value = value[7:]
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


def _read_title_cache(data_dir: Path) -> dict[str, Any]:
    if not _safe_root(data_dir):
        return {}
    path = Path(data_dir).expanduser() / TITLE_CACHE_FILENAME
    try:
        with _THREAD_LOCK:
            if _is_link(path):
                return {}
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_size > _TITLE_CACHE_LIMIT:
                return {}
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
            with os.fdopen(os.open(path, flags), "rb") as stream:
                opened = os.fstat(stream.fileno())
                if _is_link(path) or not os.path.samestat(info, opened) or not stat.S_ISREG(opened.st_mode):
                    return {}
                raw = stream.read(_TITLE_CACHE_LIMIT + 1)
        value = json.loads(raw.decode("utf-8")) if len(raw) <= _TITLE_CACHE_LIMIT else None
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, RecursionError):
        return {}


def _native_title(conversation_id: str, title: str | None) -> str | None:
    if title and title != conversation_id and not _UUID_RE.fullmatch(title):
        return title
    return None


def _cached_title(conversation_id: str, entry: Any) -> str | None:
    title = clean_scope_title(entry.get("title")) if isinstance(entry, dict) else None
    return _native_title(conversation_id, title)


def read_cached_titles(data_dir: Path) -> dict[str, str]:
    """Safely read native conversation titles, including stale entries for offline display."""
    return {
        cid: title for cid, entry in _read_title_cache(data_dir).items()
        if cid.strip() and (title := _cached_title(cid, entry))
    }


def _cache_timestamp(entry: Any) -> float:
    try:
        return float(entry.get("updated_at", 0)) if isinstance(entry, dict) else 0.0
    except (TypeError, ValueError, OverflowError):
        return 0.0


class _NoConversationRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # Never forward the host CSRF token to a redirect target.


def _conversation_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoConversationRedirects())


def _conversation_request(opener: urllib.request.OpenerDirector, address: str, token: str,
                          method: str, payload: dict[str, Any], timeout: float, limit: int) -> Any:
    req = urllib.request.Request(
        f"http://{address}/product.v1.ConversationService/{method}",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "Connect-Protocol-Version": "1", "x-antigravity-csrf-token": token},
        method="POST",
    )
    with opener.open(req, timeout=timeout) as response:
        return json.loads(response.read(limit).decode("utf-8"))


def _merge_title_cache(data_dir: Path, fetched: Mapping[str, str], now: float) -> None:
    with _scope_lock(data_dir):
        records = _read_title_cache(data_dir)
        records.update({cid: {"title": title, "updated_at": now} for cid, title in fetched.items()})
        records = dict(sorted(records.items(), key=lambda item: _cache_timestamp(item[1]), reverse=True)[:_TITLE_CACHE_ENTRIES])
        _atomic_json(data_dir.expanduser() / TITLE_CACHE_FILENAME, records)


def _valid_conversation_id(value: Any) -> str | None:
    cid = value.strip() if isinstance(value, str) else ""
    return cid if cid and cid.casefold() not in {"default", "unscoped", "user-direct"} else None


def title_sync_needed(data_dir: Path, conversation_ids: Iterable[str] = (), *, cache_ttl_sec: float = 60.0) -> bool:
    """Return whether the shared title cache needs a list or ID refresh."""
    if not _safe_root(data_dir):
        return False
    now = time.time()
    root_key = os.path.normcase(str(Path(data_dir).expanduser().resolve()))
    with _THREAD_LOCK:
        last_sync = _LIST_SYNC_TIMES.get(root_key)
    if last_sync is None or not (0 <= now - last_sync < cache_ttl_sec):
        return True
    records = _read_title_cache(Path(data_dir))
    for value in conversation_ids:
        cid = _valid_conversation_id(value)
        if cid is None:
            continue
        entry = records.get(cid)
        if not (_cached_title(cid, entry) and 0 <= now - _cache_timestamp(entry) < cache_ttl_sec):
            return True
    return False


def sync_conversation_titles(data_dir: Path, conversation_ids: Iterable[str] = (), *,
                             env: Mapping[str, str] | None = None, timeout: float = 0.4,
                             cache_ttl_sec: float = 60.0) -> dict[str, str]:
    """Refresh the shared title cache from the Sidecar's host connection when available."""
    if not _safe_root(data_dir):
        return {}
    environment = os.environ if env is None else env
    token = str(environment.get("ANTIGRAVITY_CSRF_TOKEN", ""))
    if not token or not (address := _loopback_address(str(environment.get("ANTIGRAVITY_LS_ADDRESS", "")))):
        return read_cached_titles(data_dir)

    data_dir = Path(data_dir)
    now = time.time()
    try:
        deadline = time.monotonic() + float(timeout)
        root_key = os.path.normcase(str(data_dir.expanduser().resolve()))
        opener = _conversation_opener()
    except (OSError, ValueError, TypeError, RuntimeError):
        return read_cached_titles(data_dir)

    def request(method: str, payload: dict[str, Any], limit: int) -> Any:
        remaining = deadline - time.monotonic()
        if remaining > 0:
            try:
                return _conversation_request(opener, address, token, method, payload, remaining, limit)
            except (OSError, http.client.HTTPException, ValueError, TypeError, RecursionError):
                pass
        return None

    fetched: dict[str, str] = {}
    # Reserve the refresh before doing I/O so concurrent startup and polling don't duplicate the list request.
    with _THREAD_LOCK:
        last_sync = _LIST_SYNC_TIMES.get(root_key)
        refresh = deadline > time.monotonic() and not (last_sync is not None and 0 <= now - last_sync < cache_ttl_sec)
        if refresh:
            _LIST_SYNC_TIMES[root_key] = now
    if refresh:
        data = request("ListConversations", {"pageSize": 50, "includeArchived": False}, 512 * 1024)
        entries = data.get("conversations") if isinstance(data, dict) else None
        if isinstance(entries, list):
            for item in entries:
                if isinstance(item, dict):
                    cid = str(item.get("id") or item.get("conversationId") or "").strip()
                    if _valid_conversation_id(cid) and (title := _native_title(cid, _title_from_response(item))):
                        fetched[cid] = title

    checked = set(fetched)
    if conversation_ids:
        records = _read_title_cache(data_dir)
        requests = 0
        for value in conversation_ids:
            if requests >= 6 or deadline <= time.monotonic():
                break
            cid = _valid_conversation_id(value)
            if not cid or cid in checked:
                continue
            checked.add(cid)
            entry = records.get(cid)
            if _cached_title(cid, entry) and 0 <= now - _cache_timestamp(entry) < cache_ttl_sec:
                continue
            requests += 1
            data = request("GetConversation", {"conversationId": cid}, 256 * 1024)
            if title := _native_title(cid, _title_from_response(data)):
                fetched[cid] = title

    if fetched:
        try:
            _merge_title_cache(data_dir, fetched, now)
        except (OSError, ValueError):
            pass
    return {**read_cached_titles(data_dir), **fetched}


def lookup_conversation_title(data_dir: Path, conversation_id: str, *, env: Mapping[str, str] | None = None, timeout: float = 0.3, cache_ttl_sec: float = 60.0) -> str | None:
    """Resolve a real title from the loopback ConversationService, with a short safe cache."""
    if not conversation_id or not _safe_root(data_dir):
        return None
    now = time.time()
    entry = _read_title_cache(data_dir).get(conversation_id)
    if now - _cache_timestamp(entry) <= cache_ttl_sec and (title := _cached_title(conversation_id, entry)):
        return title
    environment = os.environ if env is None else env
    address = _loopback_address(str(environment.get("ANTIGRAVITY_LS_ADDRESS", "")))
    token = str(environment.get("ANTIGRAVITY_CSRF_TOKEN", ""))
    if not address or not token:
        return None
    try:
        data = _conversation_request(_conversation_opener(), address, token, "GetConversation",
                                     {"conversationId": conversation_id}, max(0.001, float(timeout)), 256 * 1024)
        title = _title_from_response(data)
    except (OSError, http.client.HTTPException, ValueError, TypeError, RecursionError):
        return None
    if not title:
        return None
    try:
        _merge_title_cache(Path(data_dir), {conversation_id: title}, now)
    except (OSError, ValueError):
        pass  # A valid service response still wins if the cache can't be updated.
    return title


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
        remote_title = lookup_conversation_title(Path(data_dir), cid, env=env) if resolve_remote_title else None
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
            old_workspace = clean_scope_title(old.get("workspace")) if old.get("conversation_id") == cid else None
            resolved_workspace = workspace or old_workspace
            resolved_title = remote_title or read_cached_titles(data_dir).get(cid) or title or old_title or workspace
            old_seq = old.get("seq")
            next_seq = (old_seq + 1) if type(old_seq) is int and old_seq >= 0 else 1
            result = {
                "conversation_id": cid,
                "conversation_title": resolved_title,
                "workspace": resolved_workspace,
                "updated_at": time.time(),
                "seq": next_seq,
            }
            _atomic_json(path, result)
            return result
    except Exception:
        return None


def read_active_scope_meta(data_dir: Path) -> dict[str, Any]:
    empty: dict[str, Any] = {
        "conversation_id": None,
        "conversation_title": None,
        "workspace": None,
        "seq": None,
    }
    try:
        if not _safe_root(data_dir):
            return empty
        path = Path(data_dir) / ACTIVE_SCOPE_FILENAME
        with _THREAD_LOCK:
            if _is_link(path) or not path.is_file():
                return empty
            value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            return empty
        cid = str(value.get("conversation_id") or "").strip()
        if not cid or cid.lower() == "default":
            return empty
        raw_seq = value.get("seq")
        seq = raw_seq if type(raw_seq) is int and raw_seq >= 0 else None
        return {
            "conversation_id": cid,
            "conversation_title": clean_scope_title(value.get("conversation_title")),
            "workspace": clean_scope_title(value.get("workspace")),
            "seq": seq,
        }
    except Exception:
        return empty


def read_active_scope(data_dir: Path) -> tuple[str | None, str | None]:
    meta = read_active_scope_meta(data_dir)
    return meta["conversation_id"], meta["conversation_title"]
