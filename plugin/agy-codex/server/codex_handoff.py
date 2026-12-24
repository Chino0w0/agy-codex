"""Strict terminal decoders and bounded file handoff for Codex runs."""

from __future__ import annotations

import codecs
import json
import ntpath
import os
import re
import stat
import subprocess
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any, BinaryIO

import codex_catalog
import codex_run
from codex_app_server_client import redact_diagnostic_text

__all__ = [
    "decode_structured_handoff", "decode_native_review", "stage_handoff_batch", "collect_reverse_handoff",
]

_MIB = 1024 * 1024
_RUN_LIMIT = 20 * _MIB
_EXCERPT_LIMIT = 16 * 1024
_BATCH_EXCERPT_LIMIT = 48 * 1024
_PATCH_LIMIT = 256 * 1024
_UNTRACKED_TEXT_LIMIT = 64 * 1024
_HANDOFF_KEYS = ("status", "summary", "changed_files", "verification", "risks", "next_steps")
_TERMINAL = {"done", "partial", "blocked"}
_JSON_FENCE = re.compile(r"```json[ \t]*\r?\n(.*?)\r?\n```", re.IGNORECASE | re.DOTALL)


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("Duplicate JSON key")
        obj[key] = value
    return obj


def _parse_strict_json_dict(raw: str) -> dict[str, Any] | None:
    try:
        obj = json.loads(raw, object_pairs_hook=_unique_object, parse_constant=codex_catalog._reject_json_constant)
    except (ValueError, RecursionError):
        return None
    return obj if isinstance(obj, dict) else None


def _extract_json_object(text: str, *, allow_trailing_fence: bool = False) -> tuple[dict[str, Any] | None, bool, bool]:
    """Parse exact JSON or full fenced JSON; optionally allow a unique trailing ```json fence after preamble."""
    if fenced := _JSON_FENCE.fullmatch(text):
        obj = _parse_strict_json_dict(fenced[1])
        return obj, False, obj is None
    if (obj := _parse_strict_json_dict(text)) is not None:
        return obj, False, False
    if allow_trailing_fence:
        matches = list(_JSON_FENCE.finditer(text))
        if len(matches) == 1 and matches[0].end() == len(text) and "```" not in text[:matches[0].start()]:
            obj = _parse_strict_json_dict(matches[0].group(1))
            if obj is not None:
                return obj, True, False
            return None, False, True
    return None, False, False


def _json_object(text: str) -> dict[str, Any] | None:
    obj, _, _ = _extract_json_object(text, allow_trailing_fence=False)
    return obj


def _texts(raw_output: str, last_agent_message: str) -> Iterator[str]:
    yield from dict.fromkeys(text for raw in (raw_output, last_agent_message) if (text := raw.strip()))


_CHANGED_FILE_DICT_KEYS = ("path", "file")
_NEXT_STEP_DICT_KEYS = ("step", "summary", "message", "title", "text", "description", "action")
_RISK_DICT_KEYS = (
    "risk", "summary", "message", "title", "text", "description", "detail", "issue",
    "conflict", "decision_needed", "decision", "blocker", "reason", "problem", "mismatch",
)
_VERIF_RESULT_PASS = re.compile(r"^(?:pass(?:ed)?|ok|success(?:ful|eded)?)(?:$|[\s:(\-/])", re.IGNORECASE)
_VERIF_RESULT_FAIL = re.compile(r"^(?:fail(?:ed)?|error)(?:$|[\s:(\-/])", re.IGNORECASE)


def _valid_handoff_list_item(key: str, item: Any) -> str | None:
    if isinstance(item, str):
        return item.strip() or None
    if not isinstance(item, dict) or not item:
        return None
    if key == "changed_files":
        if not any(isinstance(item.get(k), str) and item[k].strip() for k in _CHANGED_FILE_DICT_KEYS):
            return None
    elif key == "next_steps":
        if not any(isinstance(item.get(k), str) and item[k].strip() for k in _NEXT_STEP_DICT_KEYS):
            return None
    elif key == "risks":
        has_text = any(isinstance(item.get(k), str) and item[k].strip() for k in _RISK_DICT_KEYS)
        has_nested_detail = isinstance(item.get("detail"), dict) and bool(item["detail"])
        if not (has_text or has_nested_detail):
            return None
    formatted = codex_run.format_handoff_list_item(item)
    return formatted.strip() or None


def _verification(items: list[Any], warnings: list[str]) -> tuple[list[dict[str, Any]], bool]:
    checks = []
    omitted_strings = 0
    omitted_dicts = 0
    for item in items:
        if isinstance(item, str):
            command = item.strip()
            if not command:
                return [], False
            warnings.append(f"Omitted unverified command string from verification: {codex_run.truncate_text(command, 80)}")
            omitted_strings += 1
            continue
        if not isinstance(item, dict):
            return [], False
        command = next((s for key in ("command", "cmd", "name") if (s := _text(item.get(key)))), "")
        if not command:
            return [], False
        passed, code = item.get("passed"), item.get("exit_code")
        status = _text(item.get("status")).lower()
        result_text = _text(item.get("result"))
        result_note = ""
        if isinstance(passed, bool):
            pass
        elif _text(passed).lower() in ("true", "false"):
            passed = _text(passed).lower() == "true"
        elif type(code) is int:
            passed = code == 0
        elif status in ("pass", "passed", "ok", "success", "succeeded"):
            passed = True
        elif status in ("fail", "failed", "error"):
            passed = False
        elif result_text and _VERIF_RESULT_PASS.match(result_text):
            passed = True
            result_note = result_text
        elif result_text and _VERIF_RESULT_FAIL.match(result_text):
            passed = False
            result_note = result_text
        else:
            warnings.append(f"Omitted verification entry without explicit pass/fail: {codex_run.truncate_text(command, 80)}")
            omitted_dicts += 1
            continue
        notes = _text(item.get("notes")) or result_note or (f"exit_code={code}" if type(code) is int and code != 0 else "")
        checks.append({"command": command, "passed": passed, "notes": notes})
    if items and not checks:
        if omitted_strings > 0 and omitted_dicts == 0:
            return [], True
        return [], False
    return checks, True


def decode_structured_handoff(
    raw_output: str, last_agent_message: str, *, exit_code: int, timed_out: bool, cancelled: bool,
) -> tuple[dict[str, Any] | None, list[str], str | None]:
    """Prefer a complete output-file object over the final event; never promote commentary."""
    if cancelled:
        return None, [], "cancelled"
    texts = list(_texts(raw_output, last_agent_message))
    raw_payload: dict[str, Any] | None = None
    extracted_from_preamble = False
    saw_malformed_fence = False
    for text in texts:
        obj, used_trailing, malformed = _extract_json_object(text, allow_trailing_fence=True)
        saw_malformed_fence |= malformed
        if obj is not None:
            raw_payload = obj
            extracted_from_preamble = used_trailing
            break
    compat_warnings: list[str] = []
    if extracted_from_preamble:
        compat_warnings.append("Extracted trailing fenced JSON handoff object after preamble text.")
    payload: dict[str, Any] | None = None
    if raw_payload is not None:
        payload = dict(raw_payload)
        if "risks" not in payload and "remaining_risks" in payload:
            payload["risks"] = payload.pop("remaining_risks")
            compat_warnings.append("Normalized handoff field 'remaining_risks' to 'risks'.")
        if "next_steps" not in payload and all(key in payload for key in _HANDOFF_KEYS[:-1]):
            payload["next_steps"] = []
            compat_warnings.append("Defaulted missing optional handoff field 'next_steps' to [].")
        if payload.get("status") == "completed":
            payload["status"] = "done"
            compat_warnings.append("Normalized handoff status 'completed' to 'done'.")
    if payload is None:
        reason = "missing_structured_handoff"
        warning = "Model did not return a complete structured handoff object."
        if saw_malformed_fence or any(text.startswith(("{", "[", "```")) for text in texts):
            reason = "malformed_structured_handoff"
    elif any(key not in payload for key in _HANDOFF_KEYS):
        reason, warning = "incomplete_structured_handoff", "Structured handoff is missing required fields."
    elif (
        len(payload) != len(_HANDOFF_KEYS)
        or _text(payload["status"]) not in _TERMINAL
        or payload["status"] != _text(payload["status"])
        or not _text(payload["summary"])
        or any(not isinstance(payload[key], list) for key in _HANDOFF_KEYS[2:])
    ):
        reason, warning = "invalid_structured_handoff", "Structured handoff has invalid status, summary, or fields."
    else:
        warnings: list[str] = list(compat_warnings)
        result: dict[str, Any] = {"status": payload["status"], "summary": _text(payload["summary"])}
        valid = True
        for key in _HANDOFF_KEYS[2:]:
            if key == "verification":
                checks, ok_checks = _verification(payload[key], warnings)
                if not ok_checks:
                    valid = False
                    break
                result[key] = checks
            else:
                normalized: list[str] = []
                for item in payload[key]:
                    formatted = _valid_handoff_list_item(key, item)
                    if formatted is None:
                        valid = False
                        break
                    normalized.append(formatted)
                if not valid:
                    break
                result[key] = normalized
        if valid:
            if result != raw_payload and not warnings:
                warnings.append("Normalized model handoff fields.")
            return result, warnings, None
        reason, warning = "invalid_structured_handoff", "Structured handoff contains invalid nested field items."
    if timed_out:
        return None, [], "timed_out"
    if exit_code != 0:
        return None, [], f"exit_code_{exit_code}"
    return None, [warning], reason


_REVIEW_ROLE = re.compile(r"^codex[ \t]*(?:\r?\n|$)", re.IGNORECASE)
_REVIEW_TOKENS = re.compile(r"(?:^|\n)[ \t]*tokens[ \t]+used[ \t]*\r?\n[ \t]*[0-9][0-9,]*$", re.IGNORECASE)
_REVIEW_ERROR = re.compile(r"^(?:ERROR\b|(?i:error:|fatal:|authentication failed\b|failed to (?:start|run) review\b))")
_NO_FINDINGS = re.compile(
    r"^(?:no (?:(?:actionable|significant|concrete|blocking|new) )*(?:issues?|findings?|problems?|bugs?)"
    r"(?: (?:were )?(?:found|identified|detected))?(?=[.!:,\s]*$|[.!:]|\s+(?:in|with|to report)\b)|"
    r"i (?:did not|didn't|could not|couldn't) (?:find|identify|see|spot) (?:any )?"
    r"(?:(?:actionable|significant|concrete|blocking|new|correctness) )*(?:issues?|findings?|problems?|bugs?)\b|"
    r"(?:未发现|没有发现|未找到|没有找到)(?:任何)?(?:可操作的|明显的|明确的)?(?:问题|缺陷))",
    re.IGNORECASE,
)
_NO_FINDINGS_CAVEAT = re.compile(
    r"\b(?:yet|so far|but|however|unless|inconclusive|because|unavailable|inaccessible|unable|"
    r"missing (?:context|checkout|diff)|(?:without|insufficient|lack of) (?:the )?(?:context|access)|"
    r"(?:could not|couldn't|cannot|can't|failed to) (?:access|check out|inspect|review|read))\b|"
    r"但|暂未|无法|缺少|缺失|不足|未能|不可用", re.IGNORECASE,
)
_REVIEW_HEADING = re.compile(r"^\s*(?:[-*+]\s+|\d+[.)]\s+)?\[P[0-9]+\]\s+(.+)$", re.IGNORECASE)
_REVIEW_LOCATION = re.compile(r"^(.*?)\s+(?:\u2014|\u2013|-)\s+(.+?):([1-9][0-9]*)(?:[-:][0-9]+)?$")


def _finding(item: Any) -> dict[str, Any] | None:
    if isinstance(item, str):
        return {"message": item.strip()} if item.strip() else None
    if not isinstance(item, dict):
        return None
    message = _text(item.get("message")) or _text(item.get("title")) or _text(item.get("body"))
    if not message:
        return None
    location = item.get("code_location")
    location = location if isinstance(location, dict) else {}
    path = _text(item.get("path")) or _text(location.get("absolute_file_path"))
    line_range = location.get("line_range")
    line = item.get("line", line_range.get("start") if isinstance(line_range, dict) else None)
    result: dict[str, Any] = {"message": message}
    if path:
        result["path"] = path
    if type(line) is int and line > 0:
        result["line"] = line
    return result


def _review_content(text: str, obj: dict[str, Any] | None) -> tuple[str, list[dict[str, Any]], str] | None:
    if obj is not None:
        summary = _text(obj.get("summary")) or _text(obj.get("overall_explanation"))
        status = _text(obj.get("status")).lower()
        incomplete_status = bool(status and status not in {"done", "completed", "ok"}) or bool(_NO_FINDINGS_CAVEAT.search(summary))
        if _text(obj.get("verdict")) == "inconclusive" or status in {"error", "failed", "cancelled", "blocked"}:
            return "inconclusive", [], summary or "Review did not complete conclusively."
        entries = obj.get("findings")
        if isinstance(entries, list):
            if not entries:
                if incomplete_status:
                    return "inconclusive", [], summary or "Review did not complete conclusively."
                return "no_findings", [], summary or "No issues found."
            findings = [entry for item in entries if (entry := _finding(item)) is not None]
            if findings:
                return "findings", findings, summary or "Review reported findings."
        elif "findings" not in obj and _text(obj.get("verdict")) == "no_findings":
            if incomplete_status:
                return "inconclusive", [], summary or "Review did not complete conclusively."
            return "no_findings", [], summary or "No issues found."
        return None
    if text.startswith(("{", "[", "```")) and not _REVIEW_HEADING.fullmatch(text.splitlines()[0]):
        return None
    findings = []
    lines = text.splitlines()
    for line in lines:
        if heading := _REVIEW_HEADING.fullmatch(line):
            message = heading[1].strip()
            if loc := _REVIEW_LOCATION.fullmatch(message):
                # Only a positive, explicitly reported line is evidence of a location.
                line_number = int(loc[3]) if len(loc[3]) <= 18 else None
                entry = _finding({"message": loc[1], "path": loc[2].strip("`"), "line": line_number})
                if entry is not None:
                    findings.append(entry)
            elif message:
                findings.append({"message": message})
    if findings:
        return "findings", findings, "Review reported findings."
    conclusion = re.sub(r"^review (?:output|summary):\s*", "", text, flags=re.IGNORECASE)
    if _NO_FINDINGS.match(conclusion) and not _NO_FINDINGS_CAVEAT.search(conclusion):
        return "no_findings", [], conclusion
    return None


def _review_body(raw: str) -> str:
    return _REVIEW_TOKENS.sub("", _REVIEW_ROLE.sub("", raw.strip())).strip()


def clean_review_text(raw: str) -> str:
    return redact_diagnostic_text(_redact_patch_text(_review_body(raw)), limit=16000, preserve_layout=True)


def decode_native_review(
    raw_output: str, last_agent_message: str, *, target: Mapping[str, Any], exit_code: int,
    timed_out: bool, cancelled: bool, target_changed: bool = False,
) -> dict[str, Any]:
    """Decode explicit review evidence without mistaking a failed review for a clean one."""
    verdict, findings, summary = "inconclusive", [], "Review produced no output."
    failed = True
    if cancelled:
        summary = "Review was cancelled."
    elif timed_out:
        summary = "Review timed out."
    elif exit_code != 0:
        summary = f"Review exited with code {exit_code}."
    else:
        for raw in _texts(raw_output, last_agent_message):
            text = _review_body(raw)
            if not text:
                continue
            obj = _json_object(text)
            failed = bool(_REVIEW_ERROR.match(text) or (obj is not None and (
                _text(obj.get("status")).lower() in {"error", "failed", "cancelled", "blocked"} or obj.get("error")
            )))
            if failed:
                summary = (_text(obj.get("summary")) if obj else "") or text
            elif (result := _review_content(text, obj)) is not None:
                verdict, findings, summary = result
            else:
                # 纯文本结论也是有效输出；无法证明审查干净时不猜测为 no_findings。
                summary = text
            break

    for finding in findings:
        finding["message"] = clean_review_text(finding["message"])
        if "path" in finding:
            finding["path"] = clean_review_text(finding["path"])
    return {"kind": "review", "target": dict(target), "verdict": verdict, "findings": findings,
            "summary": clean_review_text(summary), "target_changed": target_changed, "failed": failed}


def _check_path_syntax(raw: str, label: str) -> None:
    codex_run._check_image_path_syntax(raw, label)
    drive, tail = ntpath.splitdrive(raw)
    if drive and codex_run._windows_drive_is_remote(drive):
        raise ValueError(f"{label} must not use a mapped network drive.")
    if os.name == "nt" and any(part.endswith((" ", ".")) and part not in (".", "..")
                              for part in re.split(r"[\\/]", tail)):
        raise ValueError(f"{label} must not use aliased Windows path components.")


def _check_unlinked(path: Path, label: str) -> None:
    if any(codex_catalog._is_link_or_reparse_point(part) for part in (*reversed(path.parents), path)):
        raise ValueError(f"{label} must not traverse a symlink, junction, or reparse point.")
    codex_run._check_no_remote_reparse_ancestors(path, label)


def _local_path(path: Path, label: str, *, strict: bool = False) -> Path:
    _check_path_syntax(str(path), label)
    absolute = path.absolute()
    _check_path_syntax(str(absolute), label)
    try:
        _check_unlinked(absolute, label)
        resolved = absolute.resolve(strict=strict)
        _check_path_syntax(str(resolved), label)
        if resolved != absolute:
            _check_unlinked(resolved, label)
        return resolved
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"{label} is not a usable local path.") from exc


def _sensitive(path: Path) -> bool:
    name = path.name.casefold().rstrip(" .")
    return (name in {".env", "auth.json", "credentials.json"} or name.startswith((".env.", "id_rsa"))
            or name.endswith((".pem", ".key")))


def _source_path(
    item: str, label: str, *, cwd: Path, artifact_registry: Mapping[str, Path] | None,
    image_roots: Sequence[Path] | None = None,
) -> tuple[Path, str]:
    if isinstance(item, str) and item.startswith("artifact:"):
        key = item.removeprefix("artifact:")
        registered = artifact_registry.get(key) if key and artifact_registry is not None else None
        if registered is None or not Path(registered).is_absolute():
            raise ValueError(f"{label} is not a registered local artifact.")
        candidate, source = Path(registered), item
    else:
        _check_path_syntax(item, label)
        if image_roots is None and (ntpath.isabs(item) or Path(item).is_absolute() or ntpath.splitdrive(item)[0]):
            raise ValueError(f"{label} must be workspace-relative or a registered artifact.")
        candidate, source = cwd / item, ""
    path = _local_path(candidate, label, strict=True)
    if not source:
        roots = image_roots if image_roots is not None else (cwd,)
        if not any(path.is_relative_to(root) for root in roots):
            raise ValueError(f"{label} is outside the authorized working directories.")
        source = path.relative_to(cwd).as_posix() if path.is_relative_to(cwd) else str(path)
    if _sensitive(candidate) or _sensitive(path):
        raise ValueError(f"{label} names a sensitive file.")
    return path, source


@contextmanager
def _checked_reader(path: Path, label: str) -> Iterator[tuple[BinaryIO, int]]:
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        before = path.lstat()
        if not stat.S_ISREG(before.st_mode):
            raise ValueError(f"{label} is not a regular file.")
        with os.fdopen(codex_run._open_local_image(path, flags), "rb") as stream:
            fd = stream.fileno()
            info, opened_at = os.fstat(fd), path.lstat()
            _check_unlinked(path, label)
            if (not stat.S_ISREG(info.st_mode) or not stat.S_ISREG(opened_at.st_mode)
                    or not os.path.samestat(before, opened_at)
                    or not codex_run._image_fd_matches_path(fd, path, info, opened_at)
                    or path.resolve(strict=True) != path):
                raise ValueError(f"{label} must be a readable regular file at the authorized path.")
            yield stream, info.st_size
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"{label} could not be read as a regular local file.") from exc


def _read_limited(stream: BinaryIO, size: int, budget: int, message: str) -> bytes:
    if budget < 0 or size > budget:
        raise ValueError(message)
    data = stream.read(budget + 1)
    if len(data) > budget:
        raise ValueError(message)
    return data


def stage_handoff_batch(
    run_dir: Path, batch_seq: int, *, cwd: Path, images: Sequence[str] = (), context_files: Sequence[str] = (),
    artifact_registry: Mapping[str, Path] | None = None, existing_run_bytes: int = 0, add_dir: Sequence[str] = (),
) -> dict[str, Any]:
    """Allocate a new batch. Inline excerpts have a separate cap and use no staging quota."""
    if type(batch_seq) is not int or batch_seq < 0:
        raise ValueError("Batch sequence must be a nonnegative integer.")
    if type(existing_run_bytes) is not int or not 0 <= existing_run_bytes <= _RUN_LIMIT:
        raise ValueError("Invalid existing handoff bytes; run quota is 20 MiB.")
    if isinstance(images, (str, bytes)) or len(images) > 4:
        raise ValueError("A handoff batch accepts at most 4 images.")
    if isinstance(context_files, (str, bytes)):
        raise ValueError("Context files must be a sequence of paths or artifact references.")
    batch = _local_path(run_dir / "handoff" / f"{batch_seq:03d}", "Handoff batch")
    if batch.exists():
        raise ValueError("Handoff batch already exists.")
    if images and "," in str(batch):
        raise ValueError("Image staging directory must not contain commas.")
    cwd = _local_path(cwd, "Workspace", strict=True)
    image_roots = (cwd,)
    if images:
        image_roots += tuple(_local_path(cwd / root, "Image authorization root", strict=True) for root in add_dir)
    staged_images, context_items, excerpts = [], [], []
    copies: list[tuple[Path, bytes]] = []
    bytes_added = excerpt_bytes = 0
    quota_error = "Handoff attachments exceed the 20 MiB run quota."
    for index, image in enumerate(images, 1):
        label = f"Image {index}"
        path, source = _source_path(image, label, cwd=cwd, artifact_registry=artifact_registry, image_roots=image_roots)
        with _checked_reader(path, label) as (stream, size):
            remaining = _RUN_LIMIT - existing_run_bytes - bytes_added
            limit = min(10 * _MIB, remaining)
            data = _read_limited(stream, size, limit, f"{label} exceeds 10 MiB." if limit == 10 * _MIB else quota_error)
        if data.startswith(b"\x89PNG\r\n\x1a\n"):
            ext, mime = "png", "image/png"
        elif data.startswith(b"\xff\xd8\xff"):
            ext, mime = "jpg", "image/jpeg"
        else:
            raise ValueError(f"{label} is not a PNG or JPEG file.")
        dest = batch / f"img_{index:02d}.{ext}"
        copies.append((dest, data))
        bytes_added += len(data)
        staged_images.append({"path": str(path), "source": source, "name": path.name, "size": len(data),
                              "mime": mime, "staged_path": str(dest)})
    for index, item in enumerate(context_files, 1):
        label = f"Context file {index}"
        path, source = _source_path(item, label, cwd=cwd, artifact_registry=artifact_registry)
        with _checked_reader(path, label) as (stream, size):
            remaining = _RUN_LIMIT - existing_run_bytes - bytes_added
            data = _read_limited(stream, size, max(_EXCERPT_LIMIT, remaining), quota_error)
        try:
            content = data.decode("utf-8") if b"\0" not in data else None
        except UnicodeDecodeError:
            content = None
        if content is None:
            raise ValueError(f"{label} is not UTF-8 text.")
        dest = None
        if len(data) <= _EXCERPT_LIMIT:
            prefix = data[:_BATCH_EXCERPT_LIMIT - excerpt_bytes].decode("utf-8", errors="ignore")
            excerpt_bytes += len(prefix.encode("utf-8"))
            excerpts.append({"label": path.name, "source": source, "content": prefix, "truncated": prefix != content})
        else:
            dest = batch / f"context_{index:02d}.txt"
            copies.append((dest, data))
            bytes_added += len(data)
        context_items.append({"label": path.name, "source": source, "size": len(data),
                              "staged_path": str(dest) if dest is not None else None})

    # On Windows inherit the host run directory ACL, including any sandbox read grant.
    mode = 0o777 if os.name == "nt" else 0o700
    batch.parent.mkdir(mode=mode, parents=True, exist_ok=True)
    _check_unlinked(batch.parent, "Handoff directory")
    try:
        batch.mkdir(mode=mode)
    except FileExistsError as exc:
        raise ValueError("Handoff batch already exists.") from exc
    written: list[Path] = []
    try:
        _check_unlinked(batch, "Handoff batch")
        for dest, data in copies:
            with dest.open("xb") as stream:
                written.append(dest)
                stream.write(data)
            dest.chmod(stat.S_IREAD)
    except (OSError, ValueError):
        for dest in reversed(written):
            with suppress(OSError):
                dest.chmod(stat.S_IREAD | stat.S_IWRITE)
                dest.unlink()
        with suppress(OSError):
            batch.rmdir()
        raise
    return {"batch_seq": batch_seq, "batch_dir": str(batch), "images": staged_images, "context_items": context_items,
            "excerpts": excerpts, "bytes_added": bytes_added, "total_run_bytes": existing_run_bytes + bytes_added}


def _git(cwd: Path, *args: str) -> str:
    result = codex_run.run_git(cwd, ["-c", "core.fsmonitor=false", *args])
    if result.returncode != 0:
        raise ValueError("Git handoff collection could not validate the worktree or baseline.")
    return result.stdout


def _untracked_text(root: Path, name: str) -> tuple[bytes | None, str]:
    size: int | str = "unknown"
    binary = "unknown"
    raw = None
    try:
        path = _local_path(root / name, "Untracked file", strict=True)
        if not path.is_relative_to(root):
            raise ValueError("Untracked file must be in the worktree.")
        with _checked_reader(path, "Untracked file") as (stream, size):
            if size > _UNTRACKED_TEXT_LIMIT:
                sample = stream.read(8000)
            else:
                # Read one extra byte so a file that grows during collection cannot exceed the cap.
                sample = stream.read(_UNTRACKED_TEXT_LIMIT + 1)
                size = len(sample)
            binary = "yes" if b"\0" in sample else "no"
            if size <= _UNTRACKED_TEXT_LIMIT and binary == "no":
                raw = sample
    except ValueError:
        pass
    return raw, f"# {json.dumps(name, ensure_ascii=True)}: bytes={size}, binary={binary}\n"


def _diff_path(path: str) -> str:
    """Quote unusual paths using Git's C-style representation."""
    encoded = path.encode("utf-8")
    if all(32 < byte < 127 and byte not in (34, 92) for byte in encoded):
        return path
    escaped = "".join(
        "\\" + chr(byte) if byte in (34, 92) else chr(byte) if 32 <= byte < 127 else f"\\{byte:03o}"
        for byte in encoded
    )
    return f'"{escaped}"'


def _untracked_patch(name: str, lines: list[str], *, ends_with_newline: bool) -> bytes:
    before, after = _diff_path(f"a/{name}"), _diff_path(f"b/{name}")
    header = _redact_patch_text(f"diff --git {before} {after}\nnew file mode 100644\n--- /dev/null\n+++ {after}\n")
    if not lines:
        return header.encode("utf-8")
    body = _redact_patch_text("".join(f"+{line}\n" for line in lines))
    # PEM redaction can collapse multiple lines; describe the redacted hunk, not the original.
    if not body.endswith("\n"):
        body += "\n"
    line_count = body.count("\n")
    header += f"@@ -0,0 +1,{line_count} @@\n"
    if not ends_with_newline:
        body += "\\ No newline at end of file\n"
    return (header + body).encode("utf-8")


_MANIFEST_BYTE_LIMIT = 512 * 1024
_OBSERVED_FILES_LIMIT = 200
_GIT_OPTIONS = ("-c", "core.fsmonitor=false")
# 残缺的密钥最多吞到当前文件结尾，绝不跨越下一个 diff 头寻找 END。
_PATCH_PEM_RE = re.compile(
    r"^([ +-]?[ \t]*[\"']?)-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----.*?"
    r"(?:^[ +-]?[ \t]*[\"']?-----END [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----|(?=^diff --git |\Z))",
    re.MULTILINE | re.DOTALL | re.IGNORECASE,
)
_PATCH_CRED_URL_RE = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*://)([^\s/@\"'<>:]+:[^\s/@\"'<>]+@)")
_PATCH_BEARER_RE = re.compile(r"\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE)
_PATCH_SECRET_TOKEN_RE = re.compile(
    r"\b(?:sk-(?:proj-|ant-|live-|test-|or-v1-)[A-Za-z0-9_-]{6,}"
    r"|sk-[A-Za-z0-9_-]{16,}"
    r"|(?:gh[pousr]_|github_pat_|npm_)[A-Za-z0-9_]{12,}"
    r"|xox[baprs]-[A-Za-z0-9-]{10,}"
    r"|AIza[0-9A-Za-z_-]{20,}"
    r"|AKIA[0-9A-Z]{16}"
    r"|eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,})"
)


def _redact_patch_text(text: str) -> str:
    """Scrub high-confidence credentials from reverse diff patches without altering safe diffs."""
    def replace_key(match: re.Match[str]) -> str:
        return match[1] + "<redacted-private-key>" + ("\n" if match[0].endswith("\n") else "")

    text = _PATCH_PEM_RE.sub(replace_key, text)
    text = _PATCH_CRED_URL_RE.sub(r"\1<redacted>@", text)
    text = _PATCH_BEARER_RE.sub(r"\1 <redacted>", text)
    text = _PATCH_SECRET_TOKEN_RE.sub("<redacted>", text)
    return text


def _is_sensitive_relpath(rel_path: str) -> bool:
    for part in re.split(r"[\\/]", rel_path):
        if part and _sensitive(Path(part)):
            return True
    return _sensitive(Path(rel_path))


class _UnsupportedDiffPathspec(ValueError):
    pass


def _git_limited(cwd: Path, *args: str, max_bytes: int, stdin_bytes: bytes | None = None) -> tuple[bytes, bool]:
    rc, data, truncated = codex_run.run_git_limited(
        cwd, [*_GIT_OPTIONS, *args], max_bytes=max_bytes, stdin_bytes=stdin_bytes,
    )
    if rc == 129 and "--pathspec-from-file=-" in args:
        raise _UnsupportedDiffPathspec
    if rc != 0:
        raise ValueError("Git handoff collection could not validate the worktree or baseline.")
    return data, truncated


def _diff_argv_batches(root: Path, diff: tuple[str, ...], base_oid: str, names: list[str]) -> Iterator[list[str]]:
    # git diff 尚未普遍支持从标准输入读路径。按两个命令中较长的前缀、转义及 UTF-16 终止符计费。
    argv, _ = codex_run._git_invocation(root, [*_GIT_OPTIONS, *diff, "--numstat", "-z", base_oid, "--"])
    budget = 32767 - 1 - len(subprocess.list2cmdline(argv).encode("utf-16-le")) // 2
    batch: list[str] = []
    used = 0
    for name in names:
        cost = 1 + len(subprocess.list2cmdline([name]).encode("utf-16-le")) // 2
        if cost > budget:
            raise ValueError("Git path exceeds the command line limit.")
        if used + cost > budget:
            yield [base_oid, "--", *batch]
            batch, used = [], 0
        batch.append(name)
        used += cost
    if batch:
        yield [base_oid, "--", *batch]


def _selected_patch_sections(raw: bytes, selected: set[bytes]) -> Iterator[bytes]:
    # 文件变目录时，Git 的字面 pathspec 仍递归匹配后代。禁用 rename 并固定前缀后，
    # 两侧路径必须相同；在补丁本身再核对一次，避免统计和读取之间工作树发生变化。
    for section in re.split(rb"(?m)(?=^diff --git )", raw):
        header = re.match(rb'diff --git (?:a/(.*) b/\1|"a/(.*)" "b/\2")\n', section)
        if header is None:
            continue
        try:
            name = header[1] if header[1] is not None else codecs.escape_decode(header[2])[0]
        except ValueError:
            continue
        if name in selected:
            yield section


def _tracked_diff(root: Path, diff: tuple[str, ...], base_oid: str, names: list[str], *, via_stdin: bool):
    diff = (*diff, "--src-prefix=a/", "--dst-prefix=b/")
    if via_stdin:
        stdin = b"\0".join(name.encode("utf-8") for name in names) + b"\0"
        batches = (["--pathspec-from-file=-", "--pathspec-file-nul", base_oid],)
    else:
        stdin = None
        batches = _diff_argv_batches(root, diff, base_oid, names)
    added = deleted = 0
    patch = bytearray()
    patch_trunc = stat_trunc = False
    for tail in batches:
        selected = {name.encode("utf-8") for name in (names if via_stdin else tail[2:])}
        stat_raw, truncated = _git_limited(
            root, *diff, "--numstat", "-z", *tail, stdin_bytes=stdin,
            max_bytes=_MANIFEST_BYTE_LIMIT + 64 * len(names),
        )
        stat_trunc |= truncated
        for record in stat_raw.split(b"\0")[:-1]:
            fields = record.split(b"\t", 2)
            if len(fields) == 3 and fields[2] in selected and fields[0].isdigit() and fields[1].isdigit():
                added += int(fields[0])
                deleted += int(fields[1])
        remaining = _PATCH_LIMIT - len(patch)
        if patch_trunc or not remaining:
            patch_trunc = True
            continue
        # 每批始于新文件。先超读、脱敏再裁剪，预算用尽后仍需统计后续批次。
        raw, truncated = _git_limited(root, *diff, "--patch", *tail, stdin_bytes=stdin, max_bytes=remaining + 2048)
        raw = b"".join(_selected_patch_sections(raw, selected))
        safe = _redact_patch_text(raw.decode("utf-8", errors="ignore")).encode("utf-8")
        patch.extend(safe[:remaining])
        patch_trunc = truncated or len(safe) > remaining
    return added, deleted, patch, patch_trunc, stat_trunc


def collect_reverse_handoff(
    run_dir: Path, cwd: Path, *, worktree: Mapping[str, str] | None, base_oid: str | None,
    model_changed_files: Sequence[str],
) -> dict[str, Any]:
    """Observe Git only on a verified linked worktree with a fixed commit baseline."""
    reported = list(model_changed_files)
    result: dict[str, Any] = {"source": "model_reported" if reported else "unknown", "artifact_ref": None,
                              "stats": "", "added_lines": 0, "deleted_lines": 0, "file_count": 0,
                              "truncated": False, "observed_files": [], "model_reported_files": reported}
    if not worktree or not base_oid or not re.fullmatch(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})", base_oid):
        return result
    try:
        path = worktree.get("path")
        if not path or not Path(path).is_absolute():
            return result
        root = _local_path(Path(path), "Worktree", strict=True)
        if not _local_path(cwd, "Worktree cwd", strict=True).is_relative_to(root):
            return result
        metadata = _git(root, "rev-parse", "--show-toplevel", "--absolute-git-dir", "--git-common-dir").splitlines()
        if len(metadata) != 3 or Path(metadata[0]).resolve() != root:
            return result
        if (root / metadata[1]).resolve() == (root / metadata[2]).resolve():
            return result  # Do not attribute edits from the main/shared checkout.
        if _git(root, "cat-file", "-t", base_oid).strip() != "commit":
            return result
        diff = ("--literal-pathspecs", "diff", "--no-ext-diff", "--no-textconv", "--no-color", "--no-renames",
                "--ignore-submodules=none")
        tracked_raw, tracked_trunc = _git_limited(root, *diff, "--name-only", "-z", base_oid, "--", max_bytes=_MANIFEST_BYTE_LIMIT)
        untracked_raw, untracked_trunc = _git_limited(
            root, "ls-files", "--others", "--exclude-standard", "-z", "--", max_bytes=_MANIFEST_BYTE_LIMIT,
        )
        # Drop any trailing incomplete filename fragment when the NUL-delimited stream hit max_bytes.
        tracked_complete = tracked_raw.rsplit(b"\0", 1)[0] if tracked_trunc and not tracked_raw.endswith(b"\0") else tracked_raw
        untracked_complete = untracked_raw.rsplit(b"\0", 1)[0] if untracked_trunc and not untracked_raw.endswith(b"\0") else untracked_raw
        tracked_all = [name for name in tracked_complete.decode("utf-8", errors="replace").split("\0") if name]
        untracked_all = [name for name in untracked_complete.decode("utf-8", errors="replace").split("\0") if name]
        safe_tracked = [name for name in tracked_all if not _is_sensitive_relpath(name)]
        safe_untracked = [name for name in untracked_all if not _is_sensitive_relpath(name)]
        omitted_sensitive = (len(tracked_all) - len(safe_tracked)) + (len(untracked_all) - len(safe_untracked))
        added_lines = deleted_lines = 0
        patch_bytes = bytearray()
        patch_trunc = stat_trunc = False
        if safe_tracked:
            try:
                tracked = _tracked_diff(root, diff, base_oid, safe_tracked, via_stdin=True)
            except _UnsupportedDiffPathspec:
                tracked = _tracked_diff(root, diff, base_oid, safe_tracked, via_stdin=False)
            added_lines, deleted_lines, patch_bytes, patch_trunc, stat_trunc = tracked
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return result
    overflow = patch_trunc or stat_trunc or tracked_trunc or untracked_trunc
    if omitted_sensitive:
        note = f"\n# Omitted {omitted_sensitive} sensitive file(s) from reverse diff patch\n".encode("utf-8")
        if len(patch_bytes) + len(note) <= _PATCH_LIMIT:
            patch_bytes.extend(note)
        else:
            overflow = True
    for name in safe_untracked:
        raw, note = _untracked_text(root, name)
        remaining = _PATCH_LIMIT - len(patch_bytes)
        if raw is not None:
            lines = raw.decode("utf-8", errors="replace").splitlines()
            added_lines += len(lines)
            if not patch_trunc and remaining > 0:
                part = _untracked_patch(name, lines, ends_with_newline=raw.endswith(b"\n"))
                if len(part) <= remaining:
                    patch_bytes.extend(part)
                    continue
            overflow = True
        entry = _redact_patch_text(note).encode("utf-8")
        if len(entry) <= remaining:
            patch_bytes.extend(entry)
        else:
            overflow = True
    all_observed = sorted(set(safe_tracked + safe_untracked))
    file_count = len(all_observed)
    if file_count > _OBSERVED_FILES_LIMIT:
        all_observed = all_observed[:_OBSERVED_FILES_LIMIT]
        overflow = True
    artifact_ref = "artifacts/diff.patch"
    artifact = _local_path(run_dir / artifact_ref, "Reverse handoff patch")
    codex_catalog.atomic_write_text(artifact, patch_bytes.decode("utf-8", errors="ignore"))
    stats = f"{file_count} 个文件 (+{added_lines} / -{deleted_lines})" if file_count else ""
    result.update(source="observed_git", artifact_ref=artifact_ref, stats=stats,
                  added_lines=added_lines, deleted_lines=deleted_lines, file_count=file_count,
                  truncated=overflow, observed_files=all_observed,
                  **({"omitted_sensitive_count": omitted_sensitive} if omitted_sensitive else {}))
    return result
