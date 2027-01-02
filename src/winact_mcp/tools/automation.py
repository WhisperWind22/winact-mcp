"""Automation and semantic-observation handlers using injected backends."""

from __future__ import annotations

import base64
import io
import json
import math
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from types import MappingProxyType
from typing import Any, cast

from winact_mcp.config.settings import is_path_allowed
from winact_mcp.core.action_engine import INPUT_SECURITY_STATUSES, InputSecurityError
from winact_mcp.core.operation_cancel import operation_cancelled
from winact_mcp.core.safe_output import (
    OutputMode,
    SafeOutputError,
    prepare_relative_output,
)
from winact_mcp.core import verification
from winact_mcp.extensions import FRAME_TOOL_NAMES
from winact_mcp.ocr.backend import run_ocr
from winact_mcp.outcomes import ToolOutcome, normalize_result
from winact_mcp.core.timing import timed_stage
from winact_mcp.extensions import SEMANTIC_MUTATIONS
from winact_mcp.policy import public_json, public_redacted
from winact_mcp.schemas import ToolResultEnvelope
from winact_mcp.tools.context import ToolContext
from winact_mcp.tools.contracts import ToolHandler, bind_tool_handler

_MAX_SLEEP_SECONDS = 60.0
_MAX_WAIT_SECONDS = 600.0
_MAX_BATCH_STEPS = 100
_MAX_BATCH_EXPANDED_STEPS = 250
_MAX_BATCH_SECONDS = 60.0
_MAX_BATCH_STEP_SECONDS = 5.0
_MAX_BATCH_METADATA_BYTES = 64 * 1024
_MAX_BATCH_CHILD_METADATA_BYTES = 4 * 1024
_BATCH_EXCLUDED = frozenset({
    "batch", "hover_scan", "inspect_many", "operation_results", "operation_cancel",
    "execute_inventory_plan", "scroll_checked", "keypress_checked", "type_text_checked",
    "drag_checked", "action_sequence", "inventory_diff", "poe2_character_snapshot",
    "poe2_skills_snapshot", "poe2_passive_snapshot", "poe2_try_equipment",
    "session_metrics", "read_regions", "wait_for_state",
    "poe2_currency_status", "gw2_launch", "gw2_route_record", "gw2_wait_transition", "gw2_turn_sample",
    "gw2_scene_probe",
})
_BATCH_HARD_STOP_CODES = frozenset(code.casefold() for code in INPUT_SECURITY_STATUSES | {
    "policy_denied", "control_lease_required", "control_lease_expired",
    "CONTROL_LEASE_EXPIRED", "TARGET_MISMATCH", "target_mismatch",
    "control_lease_busy", "control_lease_not_released",
})
_MAX_TEMPLATE_B64_CHARS = 12 * 1024 * 1024
_MAX_TEMPLATE_BYTES = 8 * 1024 * 1024
_MAX_FRAME_PIXELS = 16_000_000


def _configured_root(context: ToolContext | None, key: str) -> Path | None:
    if context is None:
        return None
    raw = context.config.get(key)
    if raw is None:
        return None
    try:
        root = Path(str(raw)).expanduser().resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return None
    return root if root.is_dir() else None


def _resolve_input_file(
    context: ToolContext | None, raw_path: str, root_key: str
) -> Path:
    root = _configured_root(context, root_key)
    if root is None:
        raise PermissionError(f"{root_key}_required")
    try:
        target = Path(raw_path).expanduser().resolve(strict=True)
    except (OSError, RuntimeError, ValueError) as exc:
        raise FileNotFoundError("template_path_not_found") from exc
    if not target.is_file() or not is_path_allowed(target, [root]):
        raise PermissionError("template_path_outside_allowed_root")
    return target


def _json(data: dict[str, Any]) -> str:
    return public_json(data)


def _ok(tool: str, data: dict[str, Any]) -> ToolResultEnvelope:
    public_data = cast(dict[str, Any], public_redacted(data))
    return ToolResultEnvelope(status="ok", tool=tool, text=_json(public_data), data=public_data)


def _err(tool: str, exc: Exception) -> ToolResultEnvelope:
    return ToolResultEnvelope(
        status="error",
        tool=tool,
        text=f"{tool} error: {type(exc).__name__}",
        error=type(exc).__name__,
        data={"status": "error"},
    )


def _child_receipt(item: dict[str, Any]) -> dict[str, Any]:
    """Return one bounded aggregate receipt without replayable child arguments.

    Batch is an evidence aggregator, not an alternate action transport.  Child
    tools own their ActionPlan execution; this adapter preserves only the
    outcome metadata a caller needs to understand partial completion.  In
    particular it deliberately never copies child ``text``, clipboard data,
    serialized arguments, paths, or backend output into the aggregate.
    """
    payload = item.get("data")
    data = payload if isinstance(payload, dict) else {}
    receipt: dict[str, Any] = {
        "index": int(item["index"]),
        "action_kind": str(item.get("tool") or "unknown"),
        "status": item.get("status") or "error",
    }
    if "source_index" in item:
        receipt["source_index"] = int(item["source_index"])

    timing = data.get("timing")
    if isinstance(timing, dict):
        receipt["timing"] = {
            key: value
            for key, value in timing.items()
            if key.endswith("_ms") or key in {"attempts", "total"}
            if isinstance(value, (int, float, bool))
        }
    verification = data.get("verification") or data.get("verdict")
    if isinstance(verification, dict):
        receipt["verification"] = {
            key: value
            for key, value in verification.items()
            if key in {"matched", "changed", "status", "reason", "diff_ratio", "threshold"}
            if isinstance(value, (str, int, float, bool)) or value is None
        }
    for key in ("delivery", "cleanup"):
        value = data.get(key)
        if isinstance(value, dict):
            receipt[key] = {
                nested_key: nested_value
                for nested_key, nested_value in value.items()
                if nested_key in {"status", "requested", "inserted", "release_error_count", "remaining_count", "called"}
                if isinstance(nested_value, (str, int, float, bool)) or nested_value is None
            }
    return receipt


@dataclass
class _MetadataBudget:
    remaining: int
    truncated: bool = False


def _safe_aggregate_data(value: Any, budget: _MetadataBudget, depth: int = 0) -> Any:
    """Project metadata without first serializing/copying binary or cyclic data."""
    if budget.remaining < 8 or depth > 6:
        budget.truncated = True
        return None
    budget.remaining -= 8
    if isinstance(value, Mapping):
        safe: dict[str, Any] = {}
        if len(value) > 64:
            budget.truncated = True
        for key, nested in islice(value.items(), 64):
            if not isinstance(key, str):
                continue
            normalized = key.lower()
            if any(
                forbidden in normalized
                for forbidden in (
                    "text",
                    "clipboard",
                    "argument",
                    "payload",
                    "output",
                    "stdout",
                    "stderr",
                    "task",
                    "screenshot",
                    "path",
                    "base64",
                    "_b64",
                    "content",
                    "token",
                )
            ):
                continue
            if len(key) > 128:
                budget.truncated = True
                continue
            cost = len(json.dumps(key).encode("utf-8")) + 2
            if budget.remaining < cost + 8:
                budget.truncated = True
                break
            budget.remaining -= cost
            safe[key] = _safe_aggregate_data(nested, budget, depth + 1)
        return safe
    if isinstance(value, (list, tuple)):
        safe_list: list[Any] = []
        if len(value) > 64:
            budget.truncated = True
        for nested in islice(value, 64):
            if budget.remaining < 8:
                budget.truncated = True
                break
            safe_list.append(_safe_aggregate_data(nested, budget, depth + 1))
        return safe_list
    if isinstance(value, str) and len(value) > 256:
        value = value[:256]
        budget.truncated = True
    if isinstance(value, int) and value.bit_length() > 64:
        budget.truncated = True
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, (str, int, float, bool)) or value is None:
        cost = len(json.dumps(value).encode("utf-8"))
        if cost > budget.remaining:
            budget.truncated = True
            return None
        budget.remaining -= cost
        return value
    return None


def _batch_child_result(result: ToolOutcome, tool: str) -> tuple[str, str | None, bool]:
    """Classify the original evidence, independently of the metadata budget."""
    status, error, data = result.status, result.error, result.data
    operation_status = data.get("status")
    if tool in SEMANTIC_MUTATIONS and data.get("verified") is not True:
        return "error", error or "semantic_effect_unverified", True
    if tool == "inspect_item" and operation_status == "unparsed":
        return "error", "invalid_item_format", True
    lease_failure = {
        ("control_lease_acquire", "busy"): "control_lease_busy",
        ("control_lease_release", "not_released"): "control_lease_not_released",
    }.get((tool, operation_status)) if isinstance(operation_status, str) else None
    if lease_failure:
        status, error = "error", lease_failure
    refusal = any(
        code.casefold() in _BATCH_HARD_STOP_CODES
        for code in (
            status, error, operation_status, data.get("error"), data.get("action_status"),
            data.get("code"), result.action_receipt.get("status"),
        )
        if isinstance(code, str)
    )
    if status == "ok" and (refusal or operation_status in ("error", "unavailable", "released_with_errors")):
        status = "error"
    # A successful pickup still requires a separate cursor check before placing.
    pickup = tool == "move_verified" and data.get("mode") == "pick"
    return status, error, refusal or pickup


def _capture_backend(context: ToolContext) -> Any:
    backend = context.backends.get("capture")
    if backend is None:
        raise RuntimeError("capture backend is unavailable")
    return backend


@timed_stage("capture")
def _capture_frame(
    context: ToolContext,
    region: dict[str, Any] | None = None,
    target: Any = None,
    backend: str | None = None,
) -> Any:
    del backend
    from winact_mcp.backends.capture import CaptureRegion

    capture_region = CaptureRegion.from_mapping(region) if region is not None else None
    return _capture_backend(context).capture(region=capture_region, target=target)


def _frame_array(frame: Any) -> Any:
    from winact_mcp.backends.capture import capture_frame_to_rgb_array

    raw = getattr(frame, "data", b"")
    raw_len = len(raw) if hasattr(raw, "__len__") else 0
    height = int(getattr(frame, "height", 0))
    width = int(getattr(frame, "width", 0))
    if height < 0 or width < 0 or height * width > _MAX_FRAME_PIXELS:
        raise ValueError("captured_frame_dimensions_too_large")
    if raw_len > _MAX_TEMPLATE_BYTES:
        raise ValueError("captured_frame_payload_too_large")
    return capture_frame_to_rgb_array(frame)


def _decode_template(
    template_id: str | None = None,
    template_png_path: str | None = None,
    template_png_b64: str | None = None,
    context: ToolContext | None = None,
) -> Any:
    if template_png_b64:
        if len(template_png_b64) > _MAX_TEMPLATE_B64_CHARS:
            raise ValueError("template_payload_too_large")
        payload = base64.b64decode(template_png_b64, validate=True)
        if len(payload) > _MAX_TEMPLATE_BYTES:
            raise ValueError("template_payload_too_large")
    else:
        path = (
            _resolve_input_file(context, template_png_path, "template_roots")
            if template_png_path
            else _template_path(context, template_id)
        )
        if path.stat().st_size > _MAX_TEMPLATE_BYTES:
            raise ValueError("template_payload_too_large")
        payload = path.read_bytes()
    from PIL import Image
    import io
    import numpy as np

    with Image.open(io.BytesIO(payload)) as image:
        return np.asarray(image.convert("RGB"), dtype=np.uint8)


def _template_dir(context: ToolContext | None) -> Path:
    root = _configured_root(context, "template_dir")
    if root is None:
        raise PermissionError("template_dir_required")
    return root


def _template_path(context: ToolContext | None, template_id: str | None) -> Path:
    normalized = verification.normalize_template_id(str(template_id or ""))
    return _template_dir(context) / f"{normalized}.png"


def server_info(context: ToolContext) -> ToolResultEnvelope:
    """Registry-compatible wrapper for the observe-owned server_info handler."""
    from winact_mcp.tools.observe import server_info as observe_server_info

    return observe_server_info(context)


def screen_info(context: ToolContext) -> ToolResultEnvelope:
    backend = context.backends.get("capture")
    monitors = getattr(backend, "monitors", None)
    if callable(monitors):
        monitors = monitors()
    data = {
        "status": "ok",
        "monitors": monitors or [],
        "capture_backend": getattr(backend, "name", None),
    }
    return _ok("screen_info", data)


def sleep(context: ToolContext, seconds: float) -> ToolResultEnvelope:
    del context
    requested = float(seconds)
    bounded = max(0.0, min(requested, _MAX_SLEEP_SECONDS))
    started = time.monotonic()
    time.sleep(bounded)
    data = {
        "status": "ok",
        "requested_seconds": requested,
        "slept_seconds": round(time.monotonic() - started, 3),
    }
    return _ok("sleep", data)


def wait_for_region_change(
    context: ToolContext,
    region: dict[str, Any],
    timeout: float = 10.0,
    poll_interval: float = 0.25,
    diff_threshold: float = verification.DEFAULT_CHANGE_THRESHOLD,
) -> ToolResultEnvelope:
    timeout_s = max(0.0, min(float(timeout), _MAX_WAIT_SECONDS))
    poll_s = max(0.01, min(float(poll_interval), 10.0))
    try:
        before = _frame_array(_capture_frame(context, region=region))
        started = time.monotonic()
        polls = 0
        ratio = 0.0
        changed = False
        while True:
            time.sleep(poll_s)
            polls += 1
            after = _frame_array(_capture_frame(context, region=region))
            ratio = verification.pixel_diff_ratio_arrays(before, after)
            changed = verification.is_changed(ratio, diff_threshold)
            if changed or (time.monotonic() - started) >= timeout_s:
                break
        data = {
            "status": "ok",
            "changed": changed,
            "diff_ratio": ratio,
            "polls": polls,
            "elapsed_ms": round((time.monotonic() - started) * 1000.0, 3),
        }
        return _ok("wait_for_region_change", data)
    except Exception as exc:
        return ToolResultEnvelope(
            status="unavailable",
            tool="wait_for_region_change",
            text=_json({"status": "unavailable", "error": type(exc).__name__}),
            data={"status": "unavailable", "error": type(exc).__name__},
            error=type(exc).__name__,
        )


def color_probe(
    context: ToolContext,
    point: Any = None,
    region: dict[str, Any] | None = None,
    rgb: Any = None,
    tolerance: float | None = None,
    metric: str = "euclidean",
    backend: str | None = None,
    target: Any = None,
) -> ToolResultEnvelope:
    try:
        array = _frame_array(
            _capture_frame(context, region=region, target=target, backend=backend)
        )
        sampled = (
            verification.color_at(array, point)
            if point is not None
            else tuple(int(x) for x in array.reshape(-1, 3).mean(axis=0))
        )
        tol = (
            verification.DEFAULT_COLOR_TOLERANCE
            if tolerance is None
            else float(tolerance)
        )
        matched = (
            None
            if rgb is None
            else verification.color_matches(sampled, rgb, tol, metric=metric)
        )
        data = {
            "status": "ok",
            "sampled_rgb": list(sampled),
            "matched": matched,
            "tolerance": tol,
            "metric": metric,
        }
        return _ok("color_probe", data)
    except Exception as exc:
        return _err("color_probe", exc)


def save_template(
    context: ToolContext,
    template_id: str,
    region: dict[str, Any] | None = None,
    target: Any = None,
    backend: str | None = None,
    overwrite: bool = False,
) -> ToolResultEnvelope:
    reservation = None
    payload: bytes | None = None
    try:
        normalized = verification.normalize_template_id(template_id)
        mode = OutputMode.UPSERT_REGULAR if overwrite else OutputMode.CREATE_NEW
        reservation = prepare_relative_output(
            _template_dir(context), f"{normalized}.png", mode
        )
        path = reservation.target_path
        array = _frame_array(
            _capture_frame(context, region=region, target=target, backend=backend)
        )
        from PIL import Image

        buffer = io.BytesIO()
        Image.fromarray(array, mode="RGB").save(buffer, format="PNG")
        payload = buffer.getvalue()
        if len(payload) > _MAX_TEMPLATE_BYTES:
            raise ValueError("template_payload_too_large")
        metadata = verification.template_metadata(
            template_id,
            array,
            png_path=path,
            region=region,
            target=target,
            capture_backend=backend,
        )
        reservation.commit_bytes(payload)
        data = {
            "status": "ok",
            "template_id": metadata["id"],
            "path": str(path),
            "metadata": metadata,
        }
        return _ok("save_template", data)
    except SafeOutputError as exc:
        if exc.published and reservation is not None and payload is not None:
            data = cast(
                dict[str, Any],
                public_redacted(
                    {
                        "status": "error",
                        "error": exc.reason,
                        "published": True,
                        "cleanup_complete": False,
                        "path": str(reservation.target_path),
                        "bytes": len(payload),
                    }
                ),
            )
            return ToolResultEnvelope(
                status="error",
                tool="save_template",
                text=_json(data),
                data=data,
                error=exc.reason,
            )
        if reservation is not None:
            reservation.abort()
        return _err("save_template", exc)
    except Exception as exc:
        if reservation is not None:
            reservation.abort()
        return _err("save_template", exc)


def template_match(
    context: ToolContext,
    region: dict[str, Any] | None = None,
    template_id: str | None = None,
    template_png_path: str | None = None,
    template_png_b64: str | None = None,
    threshold: float | None = None,
    backend: str | None = None,
    target: Any = None,
) -> ToolResultEnvelope:
    try:
        template = _decode_template(
            template_id, template_png_path, template_png_b64, context
        )
        array = _frame_array(
            _capture_frame(context, region=region, target=target, backend=backend)
        )
        thr = (
            verification.DEFAULT_TEMPLATE_THRESHOLD
            if threshold is None
            else float(threshold)
        )
        score = verification.template_score(array, template)
        data = {
            "status": "ok",
            "matched": bool(score["score"] >= thr),
            "score": round(float(score["score"]), 4),
            "location": score["location"],
            "threshold": thr,
            "template_id": template_id,
        }
        return _ok("template_match", data)
    except Exception as exc:
        return _err("template_match", exc)


def wait_for_template(
    context: ToolContext,
    region: dict[str, Any] | None = None,
    template_id: str | None = None,
    template_png_path: str | None = None,
    template_png_b64: str | None = None,
    threshold: float | None = None,
    timeout_ms: int = 10000,
    poll_interval_ms: int = 250,
    backend: str | None = None,
    target: Any = None,
) -> ToolResultEnvelope:
    started = time.monotonic()
    timeout_s = max(0.0, min(float(timeout_ms) / 1000.0, _MAX_WAIT_SECONDS))
    poll_s = max(0.01, min(float(poll_interval_ms) / 1000.0, 10.0))
    polls = 0
    last: ToolResultEnvelope | None = None
    while True:
        polls += 1
        last = template_match(
            context,
            region,
            template_id,
            template_png_path,
            template_png_b64,
            threshold,
            backend,
            target,
        )
        if last.data.get("matched") or (time.monotonic() - started) >= timeout_s:
            break
        time.sleep(poll_s)
    data = dict(last.data if last else {}) | {
        "polls": polls,
        "elapsed_ms": round((time.monotonic() - started) * 1000.0, 3),
    }
    return _ok("wait_for_template", data)


def ocr_region(
    context: ToolContext,
    region: dict[str, Any] | None = None,
    target: Any = None,
    backend: str | None = None,
    ocr_backend_name: str | None = None,
) -> ToolResultEnvelope:
    try:
        array = _frame_array(
            _capture_frame(context, region=region, target=target, backend=backend)
        )
        result = run_ocr(array, backend=ocr_backend_name)
        data = {"status": "ok" if result.get("available") else "unavailable", **result}
        return ToolResultEnvelope(
            status="ok" if result.get("available") else "unavailable",
            tool="ocr_region",
            text=_json(data),
            data=data,
        )
    except Exception as exc:
        return _err("ocr_region", exc)


def batch(
    context: ToolContext,
    steps: list[Any],
    stop_on_error: bool = True,
    profile: str | None = None,
    compact: bool = False,
) -> ToolResultEnvelope:
    handlers: dict[str, Any] = dict(context.backends.get("tool_handlers", {}))
    if not context.backends.get("batch_dispatch_authoritative"):
        # Direct Python callers historically can inject only their own tools.
        # An app-bound dispatch table is authoritative, including sleep access.
        handlers.setdefault("sleep", bind_tool_handler(sleep, context))
    results: list[dict[str, Any]] = []
    started = time.monotonic()
    expanded: list[tuple[int, dict[str, Any], str | None]] = []
    truncated = len(steps) > _MAX_BATCH_STEPS
    for source_index, step in enumerate(steps[:_MAX_BATCH_STEPS]):
        if len(expanded) >= _MAX_BATCH_EXPANDED_STEPS:
            truncated = True
            break
        if not isinstance(step, dict):
            expanded.append((source_index, {}, "invalid_step"))
            continue
        try:
            repeat = max(1, int(step.get("repeat", 1) or 1))
        except (TypeError, ValueError, OverflowError):
            expanded.append((source_index, step, "invalid_repeat"))
            continue
        step_name = step.get("tool") or step.get("name")
        if repeat > 1 and isinstance(step_name, str) and step_name in handlers and step_name in SEMANTIC_MUTATIONS:
            expanded.append((source_index, step, "semantic_repeat_not_allowed"))
            continue
        if repeat > _MAX_BATCH_EXPANDED_STEPS - len(expanded):
            truncated = True
        repeat = min(repeat, _MAX_BATCH_EXPANDED_STEPS - len(expanded))
        for _ in range(repeat):
            expanded.append((source_index, step, None))
    metadata_remaining = _MAX_BATCH_METADATA_BYTES
    metadata_truncated = False
    cancelled = operation_cancelled.get()
    for index, (source_index, step, validation_error) in enumerate(expanded):
        if cancelled is not None and cancelled.is_set():
            results.append({"index": index, "status": "error", "error": "batch_cancelled"})
            break
        if time.monotonic() - started > _MAX_BATCH_SECONDS:
            results.append({"index": index, "status": "error", "error": "batch_deadline_exceeded"})
            break
        tool = step.get("tool") or step.get("name") or ""
        if not isinstance(tool, str) or len(tool) > 128:
            tool, validation_error = "", "invalid_tool_name"
        item: dict[str, Any] = {"index": index, "source_index": source_index, "tool": tool}
        handler = None if tool in _BATCH_EXCLUDED else handlers.get(tool)
        stop_on_failure = stop_on_error or tool in FRAME_TOOL_NAMES or tool in SEMANTIC_MUTATIONS or tool == "ui_wait"
        stop = stop_on_failure
        if validation_error or handler is None:
            item.update({
                "status": "error",
                "error": validation_error or ("recursive_batch" if tool == "batch" else "unknown_tool"),
            })
        else:
            try:
                raw_args = step.get("args")
                if raw_args is not None and not isinstance(raw_args, dict):
                    raise ValueError("invalid_step_arguments")
                args = dict(raw_args or {})
                if tool == "move_verified" and args.get("mode") in ("poe2", "recover", "recover_pending"):
                    raise ValueError("poe2_move_requires_direct_call")
                if tool in FRAME_TOOL_NAMES and args.get("return_frame", False) is not False:
                    raise ValueError("return_frame_requires_direct_call")
                if tool == "inspect_item":
                    if (
                        "options" in args
                        or args.get("allow_ownerless", False) is not False
                        or args.get("guard_mode", "strict") != "strict"
                        or args.get("require_tooltip_match", True) is not True
                    ):
                        raise ValueError("relaxed_inspection_requires_direct_call")
                    args.update(allow_ownerless=False, guard_mode="strict", require_tooltip_match=True)
                if profile and "profile" not in args:
                    args["profile"] = profile
                if tool == "sleep" and "seconds" in args:
                    seconds = float(args["seconds"])
                    if not math.isfinite(seconds):
                        raise ValueError("invalid_sleep_seconds")
                    args["seconds"] = max(0.0, min(seconds, _MAX_BATCH_STEP_SECONDS))
                outcome = normalize_result(handler(**args))
                status, error, hard_stop = _batch_child_result(outcome, tool)
                stop = hard_stop or (stop_on_failure and status != "ok")
                item["status"] = status[:64]
                if error:
                    item["error"] = error[:128]
                budget = _MetadataBudget(min(metadata_remaining, _MAX_BATCH_CHILD_METADATA_BYTES))
                before = budget.remaining
                item["data"] = _safe_aggregate_data(outcome.data, budget)
                if not compact:
                    if outcome.compatibility is not None:
                        item["compatibility"] = _safe_aggregate_data(outcome.compatibility, budget)
                    if outcome.image is not None:
                        item["image"] = _safe_aggregate_data(outcome.image_metadata(), budget)
                metadata_remaining -= before - budget.remaining
                metadata_truncated = metadata_truncated or budget.truncated
            except Exception as exc:
                code = exc.status if isinstance(exc, InputSecurityError) else type(exc).__name__
                item.update({"status": "error", "error": code})
                stop = stop or stop_on_failure or code.casefold() in _BATCH_HARD_STOP_CODES
        results.append(item)
        if stop:
            break
    child_receipts = [_child_receipt(item) for item in results]
    aggregate_status = (
        "ok"
        if all(receipt["status"] in {"ok", None} for receipt in child_receipts)
        else "error"
    )
    data = {
        "status": "ok",
        "count": len(results),
        "steps": results,
        "aggregate_status": aggregate_status,
        "child_receipts": child_receipts,
        "truncated": truncated,
        "metadata_truncated": metadata_truncated,
        "expanded_count": len(expanded),
        "deadline_seconds": _MAX_BATCH_SECONDS,
        "max_step_seconds": _MAX_BATCH_STEP_SECONDS,
    }
    return _ok("batch", data)


def bind_batch_dispatch(
    context: ToolContext, handlers: Mapping[str, ToolHandler],
    *, prepare: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
) -> ToolHandler:
    """Bind an immutable app-local child registry without changing its runtime.

    HTTP and SSE apps may share backend objects while exposing different tools.
    Child handlers retain their original context and policy; only the batch
    dispatcher gets a shallow context with this app's allowed handler table.
    """
    # Use the same SDK argument metadata/pre-parser as FastMCP Tool.run. All
    # production handlers are synchronous and already have their context bound.
    from mcp.server.fastmcp.utilities.func_metadata import func_metadata

    event_log = context.backends.get("event_log")

    def validated_handler(name: str, handler: ToolHandler) -> ToolHandler:
        if event_log is not None:
            handler = event_log.wrap(name, handler)
        metadata = func_metadata(handler, structured_output=False)

        def dispatch(**arguments: Any) -> Any:
            if prepare is not None:
                arguments = prepare(name, arguments)
            parsed = metadata.arg_model.model_validate(metadata.pre_parse_json(arguments))
            return handler(**parsed.model_dump_one_level())

        return dispatch

    batch_context = ToolContext(
        backends={
            **context.backends,
            "batch_dispatch_authoritative": True,
            "tool_handlers": MappingProxyType({
                name: validated_handler(name, handler)
                for name, handler in handlers.items() if name not in _BATCH_EXCLUDED
            }),
        },
        config=context.config,
        policy=context.policy,
    )
    return bind_tool_handler(batch, batch_context)


def tool_handlers(context: ToolContext) -> dict[str, ToolHandler]:
    """Return annotated handlers bound to an injected context."""
    return {
        "server_info": bind_tool_handler(server_info, context),
        "screen_info": bind_tool_handler(screen_info, context),
        "sleep": bind_tool_handler(sleep, context),
        "batch": bind_tool_handler(batch, context),
    }


__all__ = [
    "tool_handlers",
    "server_info",
    "screen_info",
    "sleep",
    "batch",
    "wait_for_region_change",
    "color_probe",
    "save_template",
    "template_match",
    "wait_for_template",
    "ocr_region",
]
