"""Active Antigravity conversation scope and title synchronization helpers."""
from __future__ import annotations

import json
import os
import re
import stat
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Mapping

ACTIVE_SCOPE_FILENAME = "active-scope.json"
TITLE_CACHE_FILENAME = "scope-title-cache.json"
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$", re.I)
_DEFAULT_TITLE_RE = re.compile(r"^(?:conversation|session|chat)(?:[-_ ]?(?:id|default))?$", re.I)


def _is_link(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        st = path.lstat()
        return bool(getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    except FileNotFoundError:
        return os.path.lexists(path)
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
        os.replace(tmp_name, path)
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


def _loopback_address(value: str) -> str | None:
    value = value.strip()
    if not value or "/" in value or "@" in value or "?" in value or "#" in value:
        return None
    if value.startswith("["):
        match = re.fullmatch(r"\[([0-9a-fA-F:]+)\](?::([0-9]{1,5}))?", value)
        if not match or match.group(1) != "::1" or (match.group(2) and not 0 < int(match.group(2)) < 65536):
            return None
        return value
    match = re.fullmatch(r"([^:]+)(?::([0-9]{1,5}))?", value)
    if not match or match.group(1).lower() not in {"127.0.0.1", "localhost"}:
        return None
    if match.group(2) and not 0 < int(match.group(2)) < 65536:
        return None
    return value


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
        old: dict[str, Any] = {}
        try:
            if not _is_link(path) and path.is_file():
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    old = loaded
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            old = {}
        title = clean_scope_title(conversation_title)
        if not title and old.get("conversation_id") == cid:
            title = clean_scope_title(old.get("conversation_title"))
        workspace = clean_scope_title(fallback_workspace)
        if resolve_remote_title and (not title or is_raw_session_id_title(title, cid) or (workspace and title == workspace)):
            title = lookup_conversation_title(Path(data_dir), cid, env=env) or title
        if not title and workspace:
            title = workspace
        result = {"conversation_id": cid, "conversation_title": title, "updated_at": time.time()}
        _atomic_json(path, result)
        return result
    except Exception:
        return None


def read_active_scope(data_dir: Path) -> tuple[str | None, str | None]:
    try:
        if not _safe_root(data_dir):
            return None, None
        path = Path(data_dir) / ACTIVE_SCOPE_FILENAME
        if _is_link(path) or not path.is_file():
            return None, None
        value = json.loads(path.read_text(encoding="utf-8"))
        cid = str(value.get("conversation_id") or "").strip() if isinstance(value, dict) else ""
        if not cid or cid.lower() == "default":
            return None, None
        return cid, clean_scope_title(value.get("conversation_title"))
    except Exception:
        return None, None
