"""Pure diagnostics redaction, metrics, HTML, and bundle helpers."""

from __future__ import annotations

from codecs import BOM_UTF8, BOM_UTF16_BE, BOM_UTF16_LE, BOM_UTF32_BE, BOM_UTF32_LE
import html
import json
import zipfile
from collections.abc import Mapping
from dataclasses import asdict, is_dataclass
from io import BytesIO
from pathlib import Path, PurePosixPath
from typing import Any

from ..config.settings import redact_sensitive, redact_text
from .events import project_action_event, project_event_semantics

_TEXT_ATTACHMENT_SUFFIXES = frozenset(
    {
        ".cfg",
        ".conf",
        ".csv",
        ".html",
        ".ini",
        ".json",
        ".jsonl",
        ".log",
        ".md",
        ".toml",
        ".tsv",
        ".txt",
        ".xml",
        ".yaml",
        ".yml",
    }
)

_MAX_LOG_TAIL_BYTES = 2 * 1024 * 1024
_MAX_ATTACHMENT_BYTES = 1 * 1024 * 1024
_MAX_BUNDLE_ENTRIES = 64
_MAX_BUNDLE_BYTES = 8 * 1024 * 1024


class _BoundedBytesIO(BytesIO):
    """Bytes buffer that refuses to grow beyond its output contract."""

    def __init__(self, limit: int) -> None:
        super().__init__()
        self._limit = limit
        self._extent = 0

    def write(self, payload: Any) -> int:
        end = self.tell() + len(payload)
        if max(self._extent, end) > self._limit:
            raise ValueError("diagnostics_bundle_too_large")
        written = super().write(payload)
        self._extent = max(self._extent, self.tell())
        return written


def to_jsonable(value: Any) -> Any:
    """Convert common public values into deterministic JSON-compatible data."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Path):
        return str(value)
    if is_dataclass(value) and not isinstance(value, type):
        return to_jsonable(asdict(value))
    if isinstance(value, Mapping):
        return {str(key): to_jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [to_jsonable(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return sorted((to_jsonable(item) for item in value), key=repr)
    return repr(value)


def sanitize_diagnostic(value: Any) -> Any:
    """Convert and redact a value before diagnostic output."""
    return redact_sensitive(to_jsonable(value))


def serialize_diagnostic(value: Any, *, indent: int | None = None) -> str:
    """Serialize a diagnostic value with stable ordering and mandatory redaction."""
    return json.dumps(
        sanitize_diagnostic(value),
        ensure_ascii=False,
        indent=indent,
        sort_keys=True,
    )


_WIDE_ENCODINGS = (
    (BOM_UTF32_LE, "utf-32-le", (2, 3)), (BOM_UTF32_BE, "utf-32-be", (0, 1)),
    (BOM_UTF16_LE, "utf-16-le", (1,)), (BOM_UTF16_BE, "utf-16-be", (0,)),
)


def _log_encoding(prefix: bytes) -> tuple[str, int, int] | None:
    """Recognize text with a BOM or a consistent zero-byte lane, not mixed encodings."""
    for bom, encoding, _ in _WIDE_ENCODINGS:
        if prefix.startswith(bom):
            return encoding, len(bom), len(bom)
    if b"\0" not in prefix:
        return "utf-8", len(BOM_UTF8) if prefix.startswith(BOM_UTF8) else 0, 1
    for width in (4, 2):
        matches = []
        for bom, encoding, high in _WIDE_ENCODINGS:
            if len(bom) != width:
                continue
            zeros = [prefix[i::width].count(0) for i in range(width)]
            limit = len(prefix) // width
            low = 0 if encoding.endswith("-le") else width - 1
            if limit >= 4 and zeros[low] * 4 < limit and all(zeros[i] * 2 > limit for i in high):
                matches.append((encoding, 0, width))
        if matches:
            return matches[0] if len(matches) == 1 else None
    return None


def _decode_log(payload: bytes, layout: tuple[str, int, int], *, offset: int = 0) -> str | None:
    encoding, bom, width = layout
    if offset:
        start = (-offset + bom) % width
        newline = "\n".encode(encoding)
        end = payload.find(newline, start)
        while end >= 0 and (end - start) % width:
            end = payload.find(newline, end + 1)
        if end < 0:
            return ""
        payload = payload[end + width:]
    else:
        payload = payload[bom:]
    try:
        text = payload.decode(encoding, errors="replace" if width == 1 else "strict")
    except UnicodeError:
        return None
    if any(ord(char) < 32 and char not in "\t\r\n" for char in text):
        return None
    return text


def _tail_text(path: Path, max_bytes: int) -> str | None:
    with path.open("rb") as handle:
        layout = _log_encoding(handle.read(4096))
        if layout is None:
            return None
        size = handle.seek(0, 2)
        start = max(0, size - max_bytes)
        handle.seek(start)
        return _decode_log(handle.read(max_bytes), layout, offset=start)


def read_jsonl_tail(
    path: str | Path,
    *,
    lines: int = 500,
    action_id: str | None = None,
    tool: str | None = None,
    redact: bool = True,
    max_bytes: int = _MAX_LOG_TAIL_BYTES,
    project_events: bool = False,
) -> tuple[list[dict[str, Any]], int]:
    """Read a bounded tail, optionally enforcing the managed audit vocabulary.

    Generic explicitly configured diagnostic logs retain their redaction
    contract. Managed audit exports drop malformed bodies instead of returning
    raw text, and never invent event times for legacy records.
    """
    candidate = Path(path)
    if not candidate.exists():
        return [], 0
    records: list[dict[str, Any]] = []
    parse_errors = 0
    text = _tail_text(candidate, max(1, int(max_bytes)))
    if text is None:
        return [], 1
    max_records = max(1, int(lines))
    for raw in text.splitlines():
        try:
            loaded = json.loads(raw)
            if project_events:
                projected = project_action_event(loaded)
                if projected is None:
                    continue
                loaded = projected
            record = loaded if isinstance(loaded, dict) else {"value": loaded}
        except (TypeError, ValueError) as exc:
            parse_errors += 1
            if project_events:
                continue
            record = {"_parse_error": type(exc).__name__, "raw": redact_text(raw)[-2000:]}
        if action_id and record.get("action_id") != action_id:
            continue
        if tool and record.get("tool") != tool:
            continue
        records.append(sanitize_diagnostic(record) if redact else record)
        if len(records) > max_records:
            records = records[-max_records:]
    return records[-max_records:], parse_errors


def percentile(values: list[float], q: float) -> float | None:
    """Return a nearest-rank percentile for an in-memory list."""
    if not values:
        return None
    ordered = sorted(float(value) for value in values)
    index = int(round((len(ordered) - 1) * float(q)))
    index = max(0, min(index, len(ordered) - 1))
    return round(ordered[index], 3)


def latency_metrics(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Keep outer-status counts separate from optional semantic outcome counts."""
    by_tool: dict[str, list[float]] = {}
    status_counts: dict[str, int] = {}
    semantic_counts: dict[str, dict[str, int]] = {
        field: {} for field in ("operation_status", "action_status", "error_code", "cleanup_status")
    }
    for record in records:
        status = str(record.get("status") or "unknown")
        status_counts[status] = status_counts.get(status, 0) + 1
        for field, value in project_event_semantics(record).items():
            if field in semantic_counts:
                counts = semantic_counts[field]
                counts[value] = counts.get(value, 0) + 1
        elapsed = record.get("elapsed_ms")
        if isinstance(elapsed, (int, float)) and not isinstance(elapsed, bool):
            by_tool.setdefault(str(record.get("tool") or "unknown"), []).append(
                float(elapsed)
            )
    tools = {
        tool: {
            "count": len(values),
            "p50_ms": percentile(values, 0.50),
            "p90_ms": percentile(values, 0.90),
            "p99_ms": percentile(values, 0.99),
            "max_ms": round(max(values), 3),
        }
        for tool, values in sorted(by_tool.items())
    }
    return {
        "count": len(records), "status_counts": status_counts, "tools": tools,
        **{f"{field}_counts": counts for field, counts in semantic_counts.items()},
    }


def render_trace_html(action_id: str, records: list[dict[str, Any]]) -> str:
    """Render redacted records as self-contained, escaped HTML."""
    title = f"WinAct trace {action_id}"
    sections: list[str] = []
    for raw_record in records:
        record = sanitize_diagnostic(raw_record)
        pretty = json.dumps(record, ensure_ascii=False, indent=2, sort_keys=True)
        sections.append(
            "<section>"
            f"<h2>{html.escape(str(record.get('tool', 'record')))}</h2>"
            f"<p><b>Status:</b> {html.escape(str(record.get('status')))} "
            f"<b>Elapsed:</b> {html.escape(str(record.get('elapsed_ms')))} ms</p>"
            f"<pre>{html.escape(pretty)}</pre>"
            "</section>"
        )
    body = "\n".join(sections) or "<p>No records found.</p>"
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>{html.escape(title)}</title>
<style>
body {{ font-family: system-ui, sans-serif; margin: 24px; }}
section {{ border: 1px solid #d0d7de; border-radius: 6px; padding: 12px; margin: 12px 0; }}
pre {{ white-space: pre-wrap; word-break: break-word; background: #f6f8fa; padding: 12px; }}
</style>
</head>
<body>
<h1>{html.escape(title)}</h1>
{body}
</body>
</html>
"""


def collect_referenced_files(
    records: list[dict[str, Any]],
    *,
    root: str | Path,
) -> list[Path]:
    """Collect existing referenced files restricted beneath ``root``."""
    root_path = Path(root).resolve()
    found: dict[str, Path] = {}

    def visit(value: Any) -> None:
        if isinstance(value, Mapping):
            for item in value.values():
                visit(item)
        elif isinstance(value, (list, tuple)):
            for item in value:
                visit(item)
        elif isinstance(value, str):
            try:
                candidate = Path(value)
                if not candidate.is_file():
                    return
                resolved = candidate.resolve()
                if resolved == root_path or root_path in resolved.parents:
                    found[str(resolved)] = resolved
            except (OSError, ValueError):
                return

    for record in records:
        visit(record)
    return [found[key] for key in sorted(found)]


def _safe_arcname(name: Any, fallback: str) -> str:
    text = str(name).replace("\\", "/").strip("/") or fallback
    path = PurePosixPath(text)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        raise ValueError(f"unsafe archive entry: {name!r}")
    return str(path)


def _redact_json_text(text: str) -> str:
    try:
        return json.dumps(redact_sensitive(json.loads(text)))
    except ValueError:
        return redact_text(text)
    except RecursionError:
        return '"[REDACTED]"'


def _attachment_bytes(path: Path, *, max_bytes: int = _MAX_ATTACHMENT_BYTES) -> bytes | None:
    """Redact text including rotations; don't pass through unrecognized binary attachments."""
    with path.open("rb") as handle:
        payload = handle.read(max_bytes + 1)
    if len(payload) > max_bytes:
        raise ValueError("diagnostics_attachment_too_large")
    suffix = next((value.lower() for value in reversed(path.suffixes)
                   if value.lower() in _TEXT_ATTACHMENT_SUFFIXES), None)
    if suffix is None and (
        (path.suffix.lower() == ".png" and payload.startswith(b"\x89PNG\r\n\x1a\n"))
        or (path.suffix.lower() in (".jpg", ".jpeg") and payload.startswith(b"\xff\xd8\xff"))
        or (path.suffix.lower() == ".webp" and payload.startswith(b"RIFF") and payload[8:12] == b"WEBP")
    ):
        return payload
    layout = _log_encoding(payload[:4096])
    text = _decode_log(payload, layout) if layout is not None else None
    if text is None:
        return b"[REDACTED]" if suffix is not None else None
    if suffix == ".json":
        return _redact_json_text(text).encode("utf-8")
    # JSON lines can also be in .log and rotated files. Keep original line
    # ending presence for ordinary text attachments.
    return "\n".join(_redact_json_text(line) for line in text.split("\n")).encode("utf-8")


def build_diagnostics_bundle(
    *,
    manifest: dict[str, Any],
    json_entries: dict[str, Any] | None = None,
    file_entries: list[tuple[str, Any]] | None = None,
    max_attachment_bytes: int = _MAX_ATTACHMENT_BYTES,
    max_entries: int = _MAX_BUNDLE_ENTRIES,
    max_bundle_bytes: int = _MAX_BUNDLE_BYTES,
) -> tuple[bytes, dict[str, Any]]:
    """Build a bounded redacted zip bundle with traversal-safe archive names."""
    written: list[str] = []
    omitted: list[dict[str, Any]] = []
    aggregate_bytes = 0

    def can_add(name: str, payload_len: int) -> bool:
        return len(written) < max_entries and aggregate_bytes + payload_len <= max_bundle_bytes

    manifest_payload = serialize_diagnostic(manifest, indent=2).encode("utf-8")
    if len(manifest_payload) > max_bundle_bytes:
        raise ValueError("diagnostics_bundle_too_large")

    buffer = _BoundedBytesIO(max_bundle_bytes)
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", manifest_payload)
        aggregate_bytes += len(manifest_payload)
        written.append("manifest.json")
        for name, value in (json_entries or {}).items():
            archive_name = _safe_arcname(name, "entry.json")
            payload = serialize_diagnostic(value, indent=2).encode("utf-8")
            if not can_add(archive_name, len(payload)):
                omitted.append({"name": archive_name, "reason": "bundle_limit_exceeded"})
                continue
            archive.writestr(archive_name, payload)
            aggregate_bytes += len(payload)
            written.append(archive_name)
        for name, source in file_entries or []:
            if len(written) >= max_entries:
                omitted.append({"name": str(name), "reason": "max_entries_exceeded"})
                continue
            source_path = Path(source)
            if not source_path.is_file():
                continue
            archive_name = _safe_arcname(name, source_path.name)
            if source_path.stat().st_size > max_attachment_bytes:
                omitted.append({"name": archive_name, "reason": "attachment_too_large"})
                continue
            attachment = _attachment_bytes(source_path, max_bytes=max_attachment_bytes)
            if attachment is None:
                omitted.append({"name": archive_name, "reason": "attachment_encoding_unverified"})
                continue
            if not can_add(archive_name, len(attachment)):
                omitted.append({"name": archive_name, "reason": "bundle_limit_exceeded"})
                continue
            archive.writestr(archive_name, attachment)
            aggregate_bytes += len(attachment)
            written.append(archive_name)
    payload = buffer.getvalue()
    if len(payload) > max_bundle_bytes:
        raise ValueError("diagnostics_bundle_too_large")
    return payload, {
        "bytes": len(payload),
        "files": written,
        "omitted": omitted,
        "max_bundle_bytes": max_bundle_bytes,
    }


__all__ = [
    "build_diagnostics_bundle",
    "collect_referenced_files",
    "latency_metrics",
    "percentile",
    "read_jsonl_tail",
    "redact_text",
    "render_trace_html",
    "sanitize_diagnostic",
    "serialize_diagnostic",
    "to_jsonable",
]
