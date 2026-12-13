"""G005 filesystem tool handlers with default-deny allowed-root policy."""

from __future__ import annotations

import base64
import glob as globlib
import hashlib
import json
import mimetypes
import zipfile
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from io import BytesIO
from itertools import islice
from pathlib import Path
from typing import Any, cast

from winact_mcp.config.settings import is_path_allowed
from winact_mcp.core.safe_input import SafeInputError, SafeRead, read_absolute_file
from winact_mcp.policy import public_redacted
from winact_mcp.schemas import (
    BinaryPayload,
    BinaryToolResultEnvelope,
    ResultStatus,
    ToolResultEnvelope,
)

from .context import ToolContext
from .contracts import ToolHandler, bind_tool_handler

GET_FILE_MAX_BYTES_DEFAULT = 50 * 1024 * 1024
GET_FILES_ZIP_MAX_BYTES_DEFAULT = 16 * 1024 * 1024
GET_FILES_ZIP_MAX_FILES = 1000
GET_FILES_ZIP_MAX_CANDIDATES = 10000
LIST_DIR_LIMIT_DEFAULT = 1000
LIST_DIR_LIMIT_MAX = 10000
_EXPLICIT_BINARY_DATA_KEYS = frozenset({"data_base64", "zip_base64"})


class _ZipPayloadTooLarge(RuntimeError):
    pass


class _BoundedBytesIO(BytesIO):
    """Seekable in-memory ZIP sink with a hard maximum extent."""

    def __init__(self, max_bytes: int) -> None:
        super().__init__()
        self._max_bytes = max(0, int(max_bytes))

    def write(self, payload: Any) -> int:
        end = self.tell() + len(payload)
        if end > self._max_bytes:
            raise _ZipPayloadTooLarge
        return super().write(payload)

    def seek(self, offset: int, whence: int = 0) -> int:
        position = super().seek(offset, whence)
        if position > self._max_bytes:
            raise _ZipPayloadTooLarge
        return position


def _sanitize_metadata(value: Any) -> Any:
    """Sanitize file-tool metadata while preserving explicit binary payload text."""
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for key, item in value.items():
            key_text = str(key)
            result[key_text] = (
                item if key_text in _EXPLICIT_BINARY_DATA_KEYS else _sanitize_metadata(item)
            )
        return result
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_sanitize_metadata(item) for item in value]
    return public_redacted(value) if isinstance(value, str) else value


def _json_text(payload: Mapping[str, Any]) -> str:
    return json.dumps(dict(payload), ensure_ascii=False, sort_keys=True)


def _envelope(
    tool: str,
    payload: dict[str, Any],
    *,
    status: ResultStatus = "ok",
    error: str | None = None,
    payload_obj: BinaryPayload | None = None,
) -> BinaryToolResultEnvelope:
    public_payload = cast(dict[str, Any], _sanitize_metadata(payload))
    return BinaryToolResultEnvelope(
        status=status,
        tool=tool,
        text=_json_text(public_payload),
        data=public_payload,
        error=error,
        compatibility={"legacy_json_text": True},
        payload=payload_obj,
    )


def _deny(tool: str, reason: str, **extra: Any) -> BinaryToolResultEnvelope:
    return _envelope(
        tool,
        {"status": "error", "error": reason, **extra},
        status="error",
        error=reason,
    )


def _structured_envelope(
    tool: str,
    payload: dict[str, Any],
    *,
    status: ResultStatus = "ok",
    error: str | None = None,
) -> ToolResultEnvelope:
    public_payload = cast(dict[str, Any], _sanitize_metadata(payload))
    return ToolResultEnvelope(
        status=status,
        tool=tool,
        text=_json_text(public_payload),
        data=public_payload,
        error=error,
        compatibility={"legacy_json_text": True},
    )


def _is_unc(raw: str) -> bool:
    return raw.startswith("\\\\") or raw.startswith("//")


def _as_sequence(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, Sequence):
        return [item for item in value if str(item).strip()]
    return []


def _allowed_roots(context: ToolContext) -> list[Path]:
    roots: list[Any] = []
    for key in ("allowed_file_roots", "file_roots"):
        roots.extend(_as_sequence(context.config.get(key)))
    files_cfg = context.config.get("files")
    if isinstance(files_cfg, Mapping):
        roots.extend(_as_sequence(files_cfg.get("allowed_roots")))
    get_file_cfg = context.config.get("get_file")
    if isinstance(get_file_cfg, Mapping):
        roots.extend(_as_sequence(get_file_cfg.get("allowed_roots")))
    resolved: list[Path] = []
    seen: set[str] = set()
    for root in roots:
        raw = str(root)
        if _is_unc(raw):
            continue
        try:
            path = Path(raw).expanduser().resolve(strict=True)
        except (OSError, RuntimeError, ValueError):
            continue
        key = str(path).replace("\\", "/").lower()
        if key not in seen and path.is_dir():
            seen.add(key)
            resolved.append(path)
    return resolved


def _resolve_allowed(
    context: ToolContext, raw_path: str, *, require_file: bool | None = None
) -> tuple[Path | None, str | None, list[Path]]:
    if _is_unc(raw_path):
        return None, "unc_paths_denied", []
    roots = _allowed_roots(context)
    if not roots:
        return None, "allowed_roots_required", roots
    try:
        target = Path(raw_path).expanduser().resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return None, "not_found", roots
    if require_file is True and not target.is_file():
        return None, "not_file", roots
    if require_file is False and not target.exists():
        return None, "not_found", roots
    if not is_path_allowed(target, roots):
        return None, "path_outside_allowed_root", roots
    return target, None, roots


def _relative_to_roots(path: Path, roots: Sequence[Path]) -> str | None:
    for root in roots:
        try:
            return path.relative_to(root).as_posix()
        except ValueError:
            continue
    return None


def _cap(value: int | None, default: int) -> int:
    try:
        requested = int(value) if value is not None else default
    except (TypeError, ValueError):
        requested = default
    if requested <= 0:
        requested = default
    return min(requested, default)


def _public_safe_input_reason(error: SafeInputError) -> str:
    if error.reason == "too_large":
        return "too_large"
    if error.reason == "input_not_found":
        return "not_found"
    if error.reason == "not_file":
        return "not_file"
    if error.reason in {
        "invalid_input_name",
        "invalid_input_path",
        "input_path_not_allowed",
        "unsafe_input_root",
        "unsafe_input_component",
        "unsafe_input_leaf",
        "unsupported_input_root",
    }:
        return "path_outside_allowed_root"
    if error.reason == "unsupported_safe_input":
        return "safe_input_unavailable"
    return "input_read_failed"


def get_file(
    context: ToolContext, path: str, max_bytes: int = GET_FILE_MAX_BYTES_DEFAULT
) -> BinaryToolResultEnvelope:
    if not context.check_policy("get_file", {"path": path, "max_bytes": max_bytes}):
        return _envelope(
            "get_file",
            {"status": "POLICY_DENIED", "error": "policy_denied"},
            status="policy_denied",
            error="policy_denied",
        )
    raw = str(path)
    if _is_unc(raw):
        return _deny("get_file", "unc_paths_denied")
    roots = _allowed_roots(context)
    if not roots:
        return _deny("get_file", "allowed_roots_required")
    limit = _cap(
        max_bytes,
        int(context.config.get("get_file_max_bytes", GET_FILE_MAX_BYTES_DEFAULT)),
    )
    try:
        safe_read = read_absolute_file(roots, raw, max_bytes=limit)
    except SafeInputError as exc:
        reason = _public_safe_input_reason(exc)
        if reason != "too_large":
            return _deny("get_file", reason)
        observed_bytes = (
            exc.observed_bytes if exc.observed_bytes is not None else limit + 1
        )
        return _deny(
            "get_file",
            reason,
            bytes=observed_bytes,
            max_bytes=limit,
        )
    target = safe_read.target_path
    data = safe_read.data
    media_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
    encoded = base64.b64encode(data).decode("ascii")
    payload = {
        "status": "ok",
        "path": str(target),
        "name": target.name,
        "relative_path": safe_read.relative_path,
        "bytes": len(data),
        "encoding": "base64",
        "media_type": media_type,
        "sha256_12": hashlib.sha256(data).hexdigest()[:12],
        "data_base64": encoded,
    }
    binary = BinaryPayload(
        media_type=media_type, encoding="base64", data=encoded, bytes=len(data)
    )
    return _envelope("get_file", payload, payload_obj=binary)


def _iso_mtime(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).isoformat()


def _entry(path: Path, roots: Sequence[Path]) -> dict[str, Any]:
    stat = path.stat()
    return {
        "name": path.name,
        "path": str(path),
        "relative_path": _relative_to_roots(path, roots),
        "is_dir": path.is_dir(),
        "size": 0 if path.is_dir() else stat.st_size,
        "mtime": _iso_mtime(stat.st_mtime),
    }


def _has_glob(raw: str) -> bool:
    return any(ch in raw for ch in "*?[")


def _glob_candidates(raw: str, recursive: bool, limit: int) -> list[str]:
    if "**" in raw and not recursive:
        return []
    return list(islice(globlib.iglob(raw, recursive=recursive), max(1, int(limit))))


def list_dir(
    context: ToolContext,
    glob_or_dir: str,
    recursive: bool = False,
    include_dirs: bool = True,
    limit: int = LIST_DIR_LIMIT_DEFAULT,
) -> ToolResultEnvelope:
    if not context.check_policy(
        "list_dir",
        {
            "glob_or_dir": glob_or_dir,
            "recursive": recursive,
            "include_dirs": include_dirs,
            "limit": limit,
        },
    ):
        return _structured_envelope(
            "list_dir",
            {"status": "POLICY_DENIED", "error": "policy_denied"},
            status="policy_denied",
            error="policy_denied",
        )
    raw = str(glob_or_dir)
    if _is_unc(raw):
        return _structured_envelope(
            "list_dir",
            {"status": "error", "error": "unc_paths_denied"},
            status="error",
            error="unc_paths_denied",
        )
    roots = _allowed_roots(context)
    if not roots:
        return _structured_envelope(
            "list_dir",
            {"status": "error", "error": "allowed_roots_required"},
            status="error",
            error="allowed_roots_required",
        )
    count_limit = max(1, min(int(limit), LIST_DIR_LIMIT_MAX))
    entries: list[dict[str, Any]] = []
    skipped = 0
    has_glob = _has_glob(raw)
    candidate_roots = roots
    candidates: Iterable[str | Path]
    if has_glob:
        candidates = _glob_candidates(raw, bool(recursive), count_limit + 1)
    else:
        target, _, candidate_roots = _resolve_allowed(
            context, raw, require_file=None
        )
        if target is None:
            skipped += 1
            candidates = ()
        elif target.is_dir():
            candidates = target.rglob("*") if recursive else target.iterdir()
        else:
            candidates = (target,)

    truncated = False
    for index, candidate in enumerate(islice(candidates, count_limit + 1)):
        if index == count_limit:
            truncated = True
            break
        try:
            if has_glob:
                resolved, _, match_roots = _resolve_allowed(
                    context, str(candidate), require_file=None
                )
                if resolved is None:
                    skipped += 1
                    continue
                entry_roots = match_roots or roots
            else:
                resolved = cast(Path, candidate).resolve(strict=True)
                entry_roots = candidate_roots or roots
            if not include_dirs and resolved.is_dir():
                continue
            if not is_path_allowed(resolved, roots):
                skipped += 1
                continue
            entries.append(_entry(resolved, entry_roots))
        except (OSError, RuntimeError, ValueError):
            skipped += 1
    payload = {
        "status": "ok",
        "base": raw,
        "count": len(entries),
        "limit": count_limit,
        "truncated": truncated,
        "skipped": skipped,
        "entries": entries,
    }
    return _structured_envelope("list_dir", payload)


def get_files_zip(
    context: ToolContext,
    glob: str,
    max_bytes: int = GET_FILES_ZIP_MAX_BYTES_DEFAULT,
    recursive: bool = False,
) -> BinaryToolResultEnvelope:
    if not context.check_policy(
        "get_files_zip", {"glob": glob, "max_bytes": max_bytes, "recursive": recursive}
    ):
        return _envelope(
            "get_files_zip",
            {"status": "POLICY_DENIED", "error": "policy_denied"},
            status="policy_denied",
            error="policy_denied",
        )
    raw = str(glob)
    if _is_unc(raw):
        return _deny("get_files_zip", "unc_paths_denied")
    roots = _allowed_roots(context)
    if not roots:
        return _deny("get_files_zip", "allowed_roots_required")
    if "**" in raw and not recursive:
        return _deny("get_files_zip", "recursive_glob_requires_recursive_true")
    cap = _cap(
        max_bytes,
        int(
            context.config.get(
                "get_files_zip_max_bytes", GET_FILES_ZIP_MAX_BYTES_DEFAULT
            )
        ),
    )
    max_files = _cap(
        context.config.get("get_files_zip_max_files"), GET_FILES_ZIP_MAX_FILES
    )
    max_candidates = _cap(
        context.config.get("get_files_zip_max_candidates"), GET_FILES_ZIP_MAX_CANDIDATES
    )
    matches = _glob_candidates(raw, bool(recursive), max_candidates + 1)
    files: list[tuple[str, SafeRead]] = []
    member_names: set[str] = set()
    total = 0
    skipped = 0
    for index, match in enumerate(matches):
        if index == max_candidates:
            return _deny(
                "get_files_zip", "too_many_candidates", max_candidates=max_candidates
            )
        remaining = cap - total
        try:
            safe_read = read_absolute_file(roots, match, max_bytes=remaining)
        except SafeInputError as exc:
            reason = _public_safe_input_reason(exc)
            if reason in {"not_found", "not_file", "path_outside_allowed_root"}:
                skipped += 1
                continue
            if reason == "too_large":
                observed = (
                    exc.observed_bytes
                    if exc.observed_bytes is not None
                    else remaining + 1
                )
                return _deny(
                    "get_files_zip",
                    "too_large",
                    total_bytes=total + observed,
                    max_bytes=cap,
                )
            return _deny("get_files_zip", reason)
        member_name = safe_read.relative_path
        if len(roots) > 1:
            root_index = next(
                index
                for index, root in enumerate(roots, start=1)
                if safe_read.target_path.is_relative_to(root)
            )
            member_name = f"root-{root_index}/{member_name}"
        # Archives are commonly extracted on Windows: reject names that would
        # collide there even when the current filesystem is case-sensitive.
        member_key = member_name.casefold()
        if member_key in member_names:
            return _deny("get_files_zip", "archive_name_collision")
        member_names.add(member_key)
        files.append((member_name, safe_read))
        total += len(safe_read.data)
        if len(files) > max_files:
            return _deny("get_files_zip", "too_many_files", max_files=max_files)
    raw_zip_cap = (cap // 4) * 3
    buffer = _BoundedBytesIO(raw_zip_cap)
    try:
        with zipfile.ZipFile(
            buffer,
            "w",
            compression=zipfile.ZIP_DEFLATED,
            allowZip64=False,
        ) as archive:
            for member_name, safe_read in files:
                archive.writestr(member_name, safe_read.data)
    except (_ZipPayloadTooLarge, zipfile.LargeZipFile):
        return _deny(
            "get_files_zip",
            "encoded_zip_too_large",
            max_bytes=cap,
        )
    zip_bytes = buffer.getvalue()
    encoded_length = 4 * ((len(zip_bytes) + 2) // 3)
    if encoded_length > cap:
        return _deny(
            "get_files_zip",
            "encoded_zip_too_large",
            bytes=len(zip_bytes),
            max_bytes=cap,
        )
    encoded = base64.b64encode(zip_bytes).decode("ascii")
    payload = {
        "status": "ok",
        "file_count": len(files),
        "skipped": skipped,
        "total_bytes": total,
        "zip_bytes": len(zip_bytes),
        "sha256_12": hashlib.sha256(zip_bytes).hexdigest()[:12],
        "zip_base64": encoded,
    }
    return _envelope(
        "get_files_zip",
        payload,
        payload_obj=BinaryPayload(
            media_type="application/zip",
            encoding="base64",
            data=encoded,
            bytes=len(zip_bytes),
        ),
    )


def tool_handlers(context: ToolContext) -> Mapping[str, ToolHandler]:
    return {
        "get_file": bind_tool_handler(get_file, context),
        "list_dir": bind_tool_handler(list_dir, context),
        "get_files_zip": bind_tool_handler(get_files_zip, context),
    }


__all__ = ["get_file", "get_files_zip", "list_dir", "tool_handlers"]
