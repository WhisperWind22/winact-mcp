"""Import-safe public WoW extension handlers.

The extension is exposed only when the registry's ``wow`` gate is enabled. This
module is inert on import: all GUI, capture, policy, and timing dependencies are
provided through ``ToolContext`` at call time.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from functools import wraps
import inspect
import re
import time
import uuid
from pathlib import Path
from typing import Any, Protocol, cast

from winact_mcp.backends.capture import CaptureRegion
from winact_mcp.policy import public_json, public_redacted
from winact_mcp.core.action_engine import (
    ActionPlan,
    CaptureObservation,
    apply_held,
    compact_play_trace_entry,
    evaluate_mismatch,
    play_condition_from_assert_step,
    play_script_needs_stop_all_cleanup,
    validate_play_step,
)
from winact_mcp.core.display_topology import CoordinateRequest
from winact_mcp.tools.input import (
    _lease as _input_lease,
    _sleep as _input_sleep,
    _input_action_options,
    _point_verification_scope,
    shared_drag_delivery,
)
from winact_mcp.core.safe_output import (
    OutputMode,
    SafeOutputError,
    prepare_relative_output,
)
from winact_mcp.core.verification import (
    DEFAULT_CHANGE_THRESHOLD,
    DEFAULT_COLOR_TOLERANCE,
    evaluate_condition,
    pixel_diff_ratio_arrays,
)
from winact_mcp.schemas import TOOL_RESULT_OUTPUT_SCHEMA, ToolResultEnvelope
from winact_mcp.state.control_state import ControlLeaseExpiredError, ControlLeaseManager
from winact_mcp.state.input_state import (
    HeldInputRegistry,
    normalize_button,
    normalize_key,
    release_button_unblocked,
    release_key_unblocked,
)
from winact_mcp.tools.context import ToolContext
from winact_mcp.tools.contracts import ToolHandler, bind_tool_handler

_MAX_SCRIPT_STEPS = 100
_MAX_SCRIPT_EXPANDED_STEPS = 250
_MAX_NESTING = 8
_MAX_SLEEP_MS = 60_000
_MAX_TOTAL_MS = 600_000
_MAX_TICK_MS = 60_000
_MAX_STEP_DURATION_MS = 60_000
_MAX_DRAG_SECONDS = 30.0
_MAX_DRAG_STEPS = 240
_MAX_EVIDENCE_BYTES = 8 * 1024 * 1024
_DEFAULT_PROFILE = "wow"
_COMMON_RELEASE_KEYS = ("shift", "ctrl", "control", "alt", "win", "cmd", "left", "right", "up", "down", "w", "a", "s", "d", "space")
_COMMON_RELEASE_BUTTONS = ("left", "right", "middle")
_SAFE_TAG = re.compile(r"[^A-Za-z0-9_.-]+")
_ALLOWED_SCRIPT_OPS = frozenset({
    "click",
    "move_to",
    "move_rel",
    "down",
    "up",
    "tap",
    "sleep",
    "wait_region_change",
    "assert",
    "assert_color",
    "if",
    "if_else",
    "repeat_until",
    "stop_all",
})


class _InputBackend(Protocol):
    name: str
    def move_to(self, x: int, y: int, duration: float = 0.0) -> None: ...
    def move_rel(self, dx: int, dy: int, duration: float = 0.0) -> None: ...
    def click(self, x: int | None = None, y: int | None = None, *, clicks: int = 1, interval: float = 0.0, button: str = "left") -> None: ...
    def mouse_down(self, x: int | None = None, y: int | None = None, *, button: str = "left") -> None: ...
    def mouse_up(self, x: int | None = None, y: int | None = None, *, button: str = "left") -> None: ...
    def key_down(self, key: str) -> None: ...
    def key_up(self, key: str) -> None: ...


def _json(payload: Mapping[str, Any]) -> str:
    return public_json(dict(payload))


def _envelope(tool: str, payload: dict[str, Any], *, status: str = "ok", error: str | None = None) -> ToolResultEnvelope:
    public_payload = cast(dict[str, Any], public_redacted(payload))
    return ToolResultEnvelope(
        status=cast(Any, status),
        tool=tool,
        text=_json(public_payload),
        data=public_payload,
        error=error,
        compatibility={"legacy_json_text": True},
    )


def _error(tool: str, reason: str, **extra: Any) -> ToolResultEnvelope:
    return _envelope(tool, {"status": "error", "error": reason, **extra}, status="error", error=reason)


def _policy_denied(tool: str) -> ToolResultEnvelope:
    return _envelope(tool, {"status": "POLICY_DENIED", "error": "policy_denied"}, status="policy_denied", error="policy_denied")


def _policy_allowed(context: ToolContext, tool: str, arguments: dict[str, Any]) -> bool:
    # Extension input tools are denied unless an explicit runtime policy hook approves.
    if context.policy is None:
        return False
    return bool(context.policy.allow_tool(tool, arguments))


def _config_section(context: ToolContext, name: str) -> Mapping[str, Any]:
    value = context.config.get(name)
    return value if isinstance(value, Mapping) else {}


def _registry(context: ToolContext) -> HeldInputRegistry:
    candidate = context.backends.get("held_inputs") or context.backends.get("input_registry") or context.config.get("held_inputs") or context.config.get("input_registry")
    return candidate if isinstance(candidate, HeldInputRegistry) else HeldInputRegistry()


def _lease(context: ToolContext) -> ControlLeaseManager | None:
    candidate = context.backends.get("control_lease") or context.backends.get("control_lease_manager") or context.config.get("control_lease") or context.config.get("control_lease_manager")
    return candidate if isinstance(candidate, ControlLeaseManager) else None


def _resolve_backend(context: ToolContext, input_backend: str | None = None) -> tuple[str, _InputBackend]:
    from winact_mcp.tools.input import _resolve_backend as resolve

    name, backend = resolve(context, input_backend)
    return name, cast(_InputBackend, backend)


def _sleep(context: ToolContext, seconds: float) -> None:
    _input_sleep(context, max(0.0, float(seconds)))


def _now(context: ToolContext) -> float:
    clock = context.backends.get("clock")
    return float(clock()) if callable(clock) else time.monotonic()


def _guard_hit(context: ToolContext, *, x: int | None = None, y: int | None = None, expected_app: str | None = None, expected_window: str | None = None, fail_on_mismatch: bool = False, force: bool = False) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    guard = context.backends.get("target_guard") or context.backends.get("foreground_guard")
    if guard is not None:
        if x is not None and y is not None and hasattr(guard, "check_point"):
            guard_hit, guard_decision = guard.check_point(int(x), int(y), expected_app=expected_app, expected_window=expected_window, fail_on_mismatch=fail_on_mismatch, force=force)
            return cast(dict[str, Any], guard_hit), cast(dict[str, Any], guard_decision)
        if hasattr(guard, "check_active"):
            guard_hit, guard_decision = guard.check_active(expected_app=expected_app, expected_window=expected_window, fail_on_mismatch=fail_on_mismatch, force=force)
            return cast(dict[str, Any], guard_hit), cast(dict[str, Any], guard_decision)
    hit: dict[str, Any] | None = None
    try:
        hit_test = context.backends.get("hit_test") or context.backends.get("hit_test_fn")
        active_window = context.backends.get("active_window") or context.backends.get("active_window_fn")
        if x is not None and y is not None and callable(hit_test):
            hit = cast(dict[str, Any], hit_test(int(x), int(y)))
        elif callable(active_window):
            window = cast(dict[str, Any], active_window())
            hit = {"window": window, "root_window": window}
    except Exception as exc:
        hit = {"error": type(exc).__name__}
    return hit, evaluate_mismatch(hit=hit, expected_app=expected_app, expected_window=expected_window, fail_on_mismatch=fail_on_mismatch, force=force)


def _wow_defaults(context: ToolContext, profile: str | None = None) -> dict[str, Any]:
    section = dict(_config_section(context, "wow"))
    profiles = section.get("profiles")
    if isinstance(profiles, Mapping):
        selected = profiles.get(profile or section.get("default_profile") or _DEFAULT_PROFILE)
        if isinstance(selected, Mapping):
            section.update(selected)
    # Public-safe defaults: no real application labels are embedded here. Deployments
    # can configure expected_app/expected_window in ToolContext.config["wow"].
    return section


def _coerce_region(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise ValueError("region_not_mapping")
    return {str(k): int(v) for k, v in value.items() if k in {"left", "top", "width", "height"}}


def _output_root(context: ToolContext) -> Path | None:
    raw = context.config.get("wow_output_root") or _config_section(context, "wow").get("output_root")
    roots_raw = context.config.get("wow_output_roots") or _config_section(context, "wow").get("output_roots")
    candidates: list[Any] = []
    if raw is not None:
        candidates.append(raw)
    if roots_raw is not None:
        if isinstance(roots_raw, (str, bytes)):
            candidates.append(roots_raw)
        else:
            try:
                candidates.extend(list(roots_raw))
            except TypeError:
                candidates.append(roots_raw)
    for candidate in candidates:
        try:
            root = Path(str(candidate)).expanduser().resolve(strict=True)
        except (OSError, RuntimeError, ValueError):
            continue
        if root.is_dir():
            return root
    return None


def _safe_tag(value: str | None) -> str:
    tag = _SAFE_TAG.sub("-", str(value or "wow-drag-drop").strip()).strip(".-_")
    return tag[:80] or "wow-drag-drop"


def _capture_frame(context: ToolContext, region: dict[str, Any] | None = None) -> Any:
    backend = context.backends.get("capture")
    if backend is None:
        raise RuntimeError("capture_backend_unavailable")
    capture_region = CaptureRegion.from_mapping(region) if region is not None else None
    return backend.capture(region=capture_region)


def _frame_bytes(frame: Any) -> tuple[bytes, str]:
    data = bytes(getattr(frame, "data", b""))
    if len(data) > _MAX_EVIDENCE_BYTES:
        raise ValueError("evidence_payload_too_large")
    return data, str(getattr(frame, "pixel_format", "raw"))


def _frame_array(context: ToolContext, region: dict[str, Any] | None = None) -> Any:
    frame = _capture_frame(context, region)
    from winact_mcp.backends.capture import capture_frame_to_rgb_array

    return capture_frame_to_rgb_array(frame)


def _capture_verification_observation(
    context: ToolContext, scope: dict[str, int] | None
) -> dict[str, Any] | CaptureObservation:
    """Keep verification frames private while publishing bounded capture metadata."""
    capture = context.backends.get("capture")
    if capture is None:
        return {}
    evidence = {"capture_backend": str(getattr(capture, "name", "capture"))}
    if scope is None:
        return evidence
    return CaptureObservation(
        value=_frame_array(context, scope),
        evidence={**evidence, "region": dict(scope)},
    )


def _save_evidence(context: ToolContext, *, label: str, region: dict[str, Any] | None) -> dict[str, Any]:
    root = _output_root(context)
    if root is None:
        return {"saved": False, "reason": "wow_output_root_required"}
    name = f"{int(time.time() * 1000)}-{_safe_tag(label)}.raw"
    reservation = prepare_relative_output(root, name, OutputMode.UPSERT_REGULAR)
    frame = None
    payload: bytes | None = None
    pixel_format = "raw"
    try:
        frame = _capture_frame(context, region)
        payload, pixel_format = _frame_bytes(frame)
        committed = reservation.commit_bytes(payload)
    except SafeOutputError as exc:
        if exc.published and payload is not None:
            return {
                "saved": True,
                "published": True,
                "cleanup_complete": False,
                "reason": exc.reason,
                "path": str(reservation.target_path),
                "bytes": len(payload),
                "pixel_format": pixel_format,
                "width": int(getattr(frame, "width", 0)),
                "height": int(getattr(frame, "height", 0)),
                "region": region,
            }
        reservation.abort()
        raise
    except Exception:
        reservation.abort()
        raise
    return {
        "saved": True,
        "path": str(reservation.target_path),
        "bytes": committed.bytes_written,
        "pixel_format": pixel_format,
        "width": int(getattr(frame, "width", 0)),
        "height": int(getattr(frame, "height", 0)),
        "region": region,
    }


def _validate_drag_args(duration: float, hold_before: float, hold_after: float, move_steps: int) -> str | None:
    if not (0.0 <= float(duration) <= _MAX_DRAG_SECONDS):
        return "duration_out_of_bounds"
    if not (0.0 <= float(hold_before) <= _MAX_DRAG_SECONDS):
        return "hold_before_out_of_bounds"
    if not (0.0 <= float(hold_after) <= _MAX_DRAG_SECONDS):
        return "hold_after_out_of_bounds"
    if not (0 <= int(move_steps) <= _MAX_DRAG_STEPS):
        return "move_steps_out_of_bounds"
    return None


def wow_drag_drop(
    context: ToolContext,
    start_x: int,
    start_y: int,
    end_x: int,
    end_y: int,
    tag: str | None = None,
    region: dict[str, Any] | None = None,
    dry_run: bool = False,
    save_before: bool = True,
    save_after: bool = True,
    duration: float = .75,
    hold_before: float = .25,
    hold_after: float = .20,
    move_steps: int = 12,
    verify: bool | None = None,
    retries: int | None = None,
    retry_interval_ms: int | None = None,
    verify_region: dict[str, Any] | None = None,
    expect_region: dict[str, Any] | None = None,
    focus_settle_ms: int | None = None,
    post_settle_ms: int | None = None,
    diff_threshold: float | None = None,
    scene_threshold: float | None = None,
    require_control_lease: bool | None = None,
    control_lease_token: str | None = None,
    control_lease_owner: str | None = None,
) -> ToolResultEnvelope:
    """Slow left-button drag/drop helper with policy, target guard, and bounded evidence."""
    arguments = {"start_x": start_x, "start_y": start_y, "end_x": end_x, "end_y": end_y, "tag": tag, "dry_run": dry_run}
    if not _policy_allowed(context, "wow_drag_drop", arguments):
        return _policy_denied("wow_drag_drop")
    error = _validate_drag_args(duration, hold_before, hold_after, move_steps)
    if error:
        return _error("wow_drag_drop", error)
    try:
        evidence_region = _coerce_region(region)
    except Exception as exc:
        return _error("wow_drag_drop", "invalid_region", detail=type(exc).__name__)

    cfg = _wow_defaults(context)
    expected_app = cast(str | None, cfg.get("expected_app"))
    expected_window = cast(str | None, cfg.get("expected_window"))
    fail_on_mismatch = bool(cfg.get("fail_on_mismatch", bool(expected_app or expected_window)))
    force = bool(cfg.get("force", False))
    hit, decision = _guard_hit(context, x=int(start_x), y=int(start_y), expected_app=expected_app, expected_window=expected_window, fail_on_mismatch=fail_on_mismatch, force=force)
    if decision.get("prevented"):
        return _envelope("wow_drag_drop", {"status": "TARGET_MISMATCH", "hit": hit, "target_decision": decision}, status="policy_denied", error="target_mismatch")

    evidence: dict[str, Any] = {}
    if save_before:
        try:
            evidence["before"] = _save_evidence(context, label=f"{tag or 'wow-drag-drop'}-before", region=evidence_region)
        except Exception as exc:
            evidence["before"] = {"saved": False, "reason": type(exc).__name__}
    if dry_run:
        dry_payload: dict[str, Any] = {"status": "dry_run", "start": {"x": int(start_x), "y": int(start_y)}, "end": {"x": int(end_x), "y": int(end_y)}, "button": "left", "evidence": evidence, "hit": hit, "target_decision": decision}
        return _envelope("wow_drag_drop", dry_payload)

    lease_problem = _lease_error(context, require_control_lease, control_lease_token, control_lease_owner)
    if lease_problem is not None:
        return _error("wow_drag_drop", "control_lease_required", lease=ControlLeaseManager.public_status(lease_problem), evidence=evidence)

    registry = _registry(context)
    backend_name = "input"
    released: dict[str, Any] | None = None
    drag_receipt: dict[str, Any] = {
        "action_kind": "drag",
        "status": "COMPLETED",
        "counts": {"moves": 0},
    }
    try:
        backend_name, backend = _resolve_backend(context, cast(str | None, cfg.get("input_backend")))
        def deliver(_: Any, action_registry: Any) -> None:
            nonlocal released
            released = shared_drag_delivery(
                backend=backend,
                registry=action_registry,
                backend_name=backend_name,
                start_x=start_x,
                start_y=start_y,
                end_x=end_x,
                end_y=end_y,
                button="left",
                duration=duration,
                hold_before=hold_before,
                hold_after=hold_after,
                move_steps=move_steps,
                sleep_fn=lambda seconds: _sleep(context, seconds),
            )

        engine = context.backends.get("action_engine")
        if engine is None:
            deliver(None, registry)
        else:
            action_options = _input_action_options(
                verify=verify,
                retries=retries,
                retry_interval_ms=retry_interval_ms,
                verify_region=verify_region,
                expect_region=expect_region,
                focus_settle_ms=focus_settle_ms,
                post_settle_ms=post_settle_ms,
                diff_threshold=diff_threshold,
                scene_threshold=scene_threshold,
                default_verification_scope=_point_verification_scope(end_x, end_y),
            )
            result = engine.execute(
                ActionPlan(
                    tool="wow_drag_drop",
                    coordinates=CoordinateRequest(
                        space="virtual_physical_px", x=int(start_x), y=int(start_y)
                    ),
                    additional_coordinates=(
                        CoordinateRequest(
                            space="virtual_physical_px", x=int(end_x), y=int(end_y)
                        ),
                    ),
                    expected_app=expected_app,
                    expected_window=expected_window,
                    fail_on_mismatch=fail_on_mismatch,
                    force=force,
                    **action_options,
                ),
                deliver_fn=deliver,
                before_fn=lambda: _capture_verification_observation(
                    context, action_options["verification_scope"]
                ),
                after_fn=lambda: _capture_verification_observation(
                    context, action_options["verification_scope"]
                ),
                backend_resolver=lambda _name: backend,
            )
            drag_receipt["status"] = result.status
            drag_receipt["timing"] = {
                key: value
                for key, value in result.timing.items()
                if key.endswith("_ms") and isinstance(value, (int, float))
            }
            drag_receipt["cleanup"] = {
                "release_error_count": len(result.release_errors),
                "remaining_count": sum(result.held_after.get("counts", {}).values()),
            }
            retry_policy = result.evidence.get("retry_policy")
            if isinstance(retry_policy, Mapping):
                drag_receipt["retry_policy"] = {
                    key: retry_policy[key]
                    for key in (
                        "requested_count",
                        "requested_interval_ms",
                        "executed_repeats",
                        "disposition",
                    )
                    if key in retry_policy
                }
            if result.status != "COMPLETED":
                if result.status == "TARGET_MISMATCH":
                    return _envelope(
                        "wow_drag_drop",
                        {
                            "status": result.status,
                            "hit": result.evidence.get("hit"),
                            "target_decision": result.evidence.get("decision", {}),
                            "denied_coordinate": result.evidence.get(
                                "denied_coordinate"
                            ),
                            "child_receipts": [drag_receipt],
                        },
                        status="policy_denied",
                        error="target_mismatch",
                    )
                return _error(
                    "wow_drag_drop",
                    "input_backend_error",
                    detail=result.status,
                    held_inputs=result.held_after,
                    evidence=evidence,
                    child_receipts=[drag_receipt],
                )
        drag_receipt["counts"] = {"moves": int((released or {}).get("moves", 0))}
    except Exception as exc:
        try:
            _, backend = _resolve_backend(context, cast(str | None, cfg.get("input_backend")))
            release_button_unblocked(backend, registry, "left", backend_name)
        except Exception:
            pass
        reason = (
            "input_backend_not_found"
            if str(exc).startswith("input_backend_not_found:")
            else "input_backend_error"
        )
        return _error("wow_drag_drop", reason, detail=type(exc).__name__, held_inputs=registry.snapshot(), evidence=evidence)

    if save_after:
        try:
            evidence["after"] = _save_evidence(context, label=f"{tag or 'wow-drag-drop'}-after", region=evidence_region)
        except Exception as exc:
            evidence["after"] = {"saved": False, "reason": type(exc).__name__}

    payload: dict[str, Any] = {
        "status": "dragged",
        "start": {"x": int(start_x), "y": int(start_y)},
        "end": {"x": int(end_x), "y": int(end_y)},
        "button": "left",
        "duration": float(duration),
        "hold_before": float(hold_before),
        "hold_after": float(hold_after),
        "move_steps": int(move_steps),
        "input_backend": backend_name,
        "released": released,
        "child_receipts": [drag_receipt],
        "evidence": evidence,
        "verification": (
            result.evidence.get("verdict") if engine is not None else None
        ),
        "hit": hit,
        "target_decision": decision,
    }
    return _envelope("wow_drag_drop", payload)


def _count_steps(steps: Sequence[Any], depth: int = 0) -> tuple[int, str | None]:
    if depth > _MAX_NESTING:
        return 0, "nested_steps_too_deep"
    count = 0
    for step in steps:
        if not isinstance(step, Mapping):
            return count, "step_not_dict"
        count += 1
        op = step.get("op") or step.get("tool")
        if op not in _ALLOWED_SCRIPT_OPS:
            return count, f"unsafe_or_unknown_op:{op}"
        children: list[Any] = []
        if op == "repeat_until" and isinstance(step.get("steps"), list):
            children.extend(cast(list[Any], step["steps"]))
        if op in {"if", "if_else"}:
            for key in ("then", "then_steps", "else", "else_steps"):
                value = step.get(key)
                if isinstance(value, list):
                    children.extend(value)
        if children:
            child_count, error = _count_steps(children, depth + 1)
            count += child_count
            if error:
                return count, error
    return count, None


def _validate_script(steps: Any, max_total_ms: int | None, tick_ms: int | None) -> tuple[list[dict[str, Any]] | None, str | None, dict[str, Any]]:
    if not isinstance(steps, list):
        return None, "steps_not_list", {}
    total, error = _count_steps(steps)
    if error:
        return None, error, {"steps_counted": total}
    if total > _MAX_SCRIPT_STEPS:
        return None, "too_many_steps", {"steps_requested": total, "max_steps": _MAX_SCRIPT_STEPS}
    if max_total_ms is not None and not (0 <= int(max_total_ms) <= _MAX_TOTAL_MS):
        return None, "max_total_ms_out_of_bounds", {"max_total_ms": max_total_ms}
    if tick_ms is not None and not (0 <= int(tick_ms) <= _MAX_TICK_MS):
        return None, "tick_ms_out_of_bounds", {"tick_ms": tick_ms}
    for index, step in enumerate(steps):
        op, step_error = validate_play_step(step)
        if step_error:
            return None, "invalid_step", {"index": index, "op": op, "detail": step_error}
        duration_error = _validate_step_durations(step)
        if duration_error:
            return None, duration_error, {"index": index, "op": op}
    return cast(list[dict[str, Any]], steps), None, {"steps_counted": total}


def _coerce_duration_ms(value: Any, key: str) -> tuple[int, str | None]:
    try:
        duration = int(value)
    except (TypeError, ValueError):
        return 0, f"{key}_invalid"
    if duration < 0:
        return duration, f"{key}_negative"
    if duration > _MAX_STEP_DURATION_MS:
        return duration, f"{key}_out_of_bounds"
    return duration, None


def _validate_step_durations(step: Mapping[str, Any]) -> str | None:
    op = step.get("op") or step.get("tool")
    for key in ("ms", "duration_ms", "timeout_ms", "poll_ms", "max_ms"):
        if step.get(key) is not None:
            duration, error = _coerce_duration_ms(step[key], key)
            if error and (duration < 0 or "invalid" in error or key in {"timeout_ms", "poll_ms", "max_ms"}):
                return error
    if op == "sleep" and int(step.get("ms", step.get("duration_ms", 0))) > _MAX_SLEEP_MS:
        return "sleep_ms_out_of_bounds"
    if op == "tap" and int(step.get("duration_ms", 0)) > _MAX_STEP_DURATION_MS:
        return "tap_duration_ms_out_of_bounds"
    if op == "repeat_until":
        if int(step.get("max_repeats", 1)) > _MAX_SCRIPT_EXPANDED_STEPS:
            return "max_repeats_out_of_bounds"
        for child in cast(list[Any], step.get("steps", [])):
            if isinstance(child, Mapping):
                child_error = _validate_step_durations(child)
                if child_error:
                    return child_error
    if op in {"if", "if_else"}:
        for key in ("then", "then_steps", "else", "else_steps"):
            value = step.get(key)
            if isinstance(value, list):
                for child in value:
                    if isinstance(child, Mapping):
                        child_error = _validate_step_durations(child)
                        if child_error:
                            return child_error
    return None


def _lease_error(context: ToolContext, required: bool | None, token: str | None, owner: str | None) -> dict[str, Any] | None:
    cfg = _config_section(context, "input")
    wow_cfg = _config_section(context, "wow")
    require = bool(required) or bool(context.config.get("require_control_lease")) or bool(cfg.get("require_control_lease")) or bool(wow_cfg.get("require_control_lease"))
    if not require:
        return None
    lease = _lease(context)
    if lease is None:
        return {"ok": False, "reason": "missing_manager"}
    result = lease.validate(token=token, owner=owner)
    return result if result.get("ok") is not True else None


def _release_tracked(context: ToolContext, backend: _InputBackend, backend_name: str, held_keys: set[str], held_buttons: set[str], *, release_common: bool = False, owner: str | None = None) -> dict[str, Any]:
    registry = _registry(context)
    released: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    # The registry is authoritative for partially delivered taps as well as
    # explicit down steps, including when no action engine was injected.
    tracked = registry.snapshot(owner=owner) if owner is not None else {"keys": [], "buttons": []}
    keys = held_keys | {str(entry["key"]) for entry in tracked["keys"]}
    buttons = held_buttons | {str(entry["button"]) for entry in tracked["buttons"]}
    for key in sorted(keys):
        try:
            released.append(release_key_unblocked(backend, registry, key, backend_name, owner=owner))
        except Exception as exc:
            errors.append({"kind": "key", "name": key, "error": type(exc).__name__})
    for button in sorted(buttons):
        try:
            released.append(release_button_unblocked(backend, registry, button, backend_name, owner=owner))
        except Exception as exc:
            errors.append({"kind": "button", "name": button, "error": type(exc).__name__})
    if release_common:
        for key in _COMMON_RELEASE_KEYS:
            try:
                backend.key_up(key)
                registry.key_up(key, backend_name, owner=owner)
                released.append({"kind": "key", "key": key, "backend": backend_name, "released": True, "common": True})
            except Exception as exc:
                errors.append({"kind": "key", "name": key, "error": type(exc).__name__})
        for button in _COMMON_RELEASE_BUTTONS:
            try:
                backend.mouse_up(button=button)
                registry.mouse_up(button, backend_name, owner=owner)
                released.append({"kind": "button", "button": button, "backend": backend_name, "released": True, "common": True})
            except Exception as exc:
                errors.append({"kind": "button", "name": button, "error": type(exc).__name__})
    held_keys.clear()
    held_buttons.clear()
    return {"released": released, "errors": errors, "release_error_count": len(errors), "held_after": registry.snapshot(owner=owner)}


def _condition_region(condition: Mapping[str, Any]) -> dict[str, Any] | None:
    raw = condition.get("region")
    return _coerce_region(raw) if raw is not None else None


def _eval_condition(context: ToolContext, condition: Mapping[str, Any], *, diff_threshold: float) -> dict[str, Any]:
    kind = str(condition.get("kind", "changed"))
    if kind in {"changed", "unchanged"}:
        region = _condition_region(condition)
        before = _frame_array(context, region)
        _sleep(context, min(_MAX_STEP_DURATION_MS, max(0, int(condition.get("poll_ms", 60)))) / 1000.0)
        after = _frame_array(context, region)
        return evaluate_condition(kind, before=before, after=after, change_threshold=diff_threshold)
    if kind == "color":
        region = _condition_region(condition)
        array = _frame_array(context, region)
        return evaluate_condition(
            "color",
            array=array,
            point=condition.get("point"),
            rgb=condition.get("rgb"),
            tolerance=float(condition.get("tolerance", DEFAULT_COLOR_TOLERANCE)),
            color_metric=str(condition.get("metric", "euclidean")),
        )
    return {"kind": kind, "matched": None, "error": f"unsupported_condition:{kind}"}


class _Abort(Exception):
    def __init__(self, status: str, error: str, path: list[Any]) -> None:
        super().__init__(error)
        self.status_value = status
        self.error_value = error
        self.path = list(path)


def play_script(
    context: ToolContext,
    steps: list[Any],
    profile: str | None = None,
    input_backend: str | None = None,
    release_on_error: bool = True,
    compact: bool = True,
    max_total_ms: int | None = None,
    tick_ms: int | None = None,
    expected_app: str | None = None,
    expected_window: str | None = None,
    fail_on_mismatch: bool = False,
    force: bool = False,
    diff_threshold: float | None = None,
    require_control_lease: bool | None = None,
    control_lease_token: str | None = None,
    control_lease_owner: str | None = None,
) -> ToolResultEnvelope:
    """Execute a bounded macro over safe injected input/capture operations."""
    effective_max_total_ms = _MAX_TOTAL_MS if max_total_ms is None else int(max_total_ms)
    arguments = {"steps_count": len(steps) if isinstance(steps, list) else None, "profile": profile, "input_backend": input_backend, "max_total_ms": effective_max_total_ms}
    if not _policy_allowed(context, "play_script", arguments):
        return _policy_denied("play_script")
    script, validation_error, validation_extra = _validate_script(steps, effective_max_total_ms, tick_ms)
    if validation_error:
        return _error("play_script", validation_error, **validation_extra)
    lease_problem = _lease_error(context, require_control_lease, control_lease_token, control_lease_owner)
    if lease_problem is not None:
        return _error("play_script", "control_lease_required", lease=ControlLeaseManager.public_status(lease_problem))

    cfg = _wow_defaults(context, profile)
    guard_expected_app = expected_app if expected_app is not None else cast(str | None, cfg.get("expected_app"))
    guard_expected_window = expected_window if expected_window is not None else cast(str | None, cfg.get("expected_window"))
    guard_fail = bool(fail_on_mismatch or cfg.get("fail_on_mismatch", False))
    hit, decision = _guard_hit(context, expected_app=guard_expected_app, expected_window=guard_expected_window, fail_on_mismatch=guard_fail, force=force)
    if decision.get("prevented"):
        return _envelope("play_script", {"status": "TARGET_MISMATCH", "hit": hit, "target_decision": decision}, status="policy_denied", error="target_mismatch")

    registry = _registry(context)
    try:
        backend_name, backend = _resolve_backend(context, input_backend or cast(str | None, cfg.get("input_backend")))
    except Exception as exc:
        reason = (
            "input_backend_not_found"
            if str(exc).startswith("input_backend_not_found:")
            else "input_backend_error"
        )
        cleanup = {
            "called": False,
            "reason": "backend_resolution_failed_before_input",
            "release_error_count": 0,
            "released": [],
            "errors": [],
            "held_after": registry.snapshot(),
        }
        return _error(
            "play_script",
            reason,
            detail=type(exc).__name__,
            cleanup=cleanup,
            held_at_error={"keys": [], "buttons": []},
            held_inputs=registry.snapshot(),
            input_backend=input_backend or cast(str | None, cfg.get("input_backend")) or "input",
        )
    held_keys: set[str] = set()
    held_buttons: set[str] = set()
    # A protected SSE session must own script-held input too. A successful
    # script ``down`` can outlive its child ActionPlan while later script steps
    # run, so disconnect recovery needs the same transport owner.
    from winact_mcp.server import active_action_owner

    script_owner = active_action_owner() or uuid.uuid4().hex
    trace: list[dict[str, Any]] = []
    child_receipts: list[dict[str, Any]] = []
    completed = 0
    stopped_path: list[Any] | None = None
    error: str | None = None
    status = "ok"
    threshold = DEFAULT_CHANGE_THRESHOLD if diff_threshold is None else max(0.0, float(diff_threshold))
    start = _now(context)
    deadline = start + effective_max_total_ms / 1000.0
    executed_steps = 0

    def remaining_ms() -> int:
        return max(0, int((deadline - _now(context)) * 1000.0))

    def check_timeout(path: list[Any]) -> None:
        if _now(context) >= deadline:
            raise _Abort("TIMEOUT", "timeout:max_total_ms", path)
        if _lease_error(context, require_control_lease, control_lease_token, control_lease_owner) is not None:
            raise _Abort("error", "control_lease_expired", path)
        _input_lease(context).check_expiry()

    def sleep_ms(ms: int, path: list[Any]) -> None:
        wanted = max(0, min(int(ms), _MAX_STEP_DURATION_MS))
        remaining = remaining_ms()
        if remaining <= 0:
            raise _Abort("TIMEOUT", "timeout:max_total_ms", path)
        wanted = min(wanted, remaining)
        _sleep(context, wanted / 1000.0)
        check_timeout(path)

    def record(path: list[Any], op: str, ok: bool, **detail: Any) -> None:
        trace.append(compact_play_trace_entry(path, op, ok, detail))

    def mutate(
        path: list[Any], op: str, deliver: Callable[[Any], Any],
        *, point: Mapping[str, Any] | None = None,
    ) -> Any:
        """Run a script mutation as one no-retry engine child action."""
        engine = context.backends.get("action_engine")
        if engine is None:
            if not _input_lease(context).track_owner(script_owner):
                raise _Abort("error", "control_lease_expired", path)
            value = deliver(registry.for_owner(script_owner))
            child_receipts.append({"action_kind": op, "status": "COMPLETED"})
            return value

        delivered: dict[str, Any] = {}

        def engine_delivery(_: Any, action_registry: Any) -> None:
            delivered["value"] = deliver(action_registry)

        result = engine.execute(
            ActionPlan(
                # Use the engine's release-only lifecycle for both key and
                # button up, so secure-desktop preflight never strands input.
                tool="key_up" if op == "up" else f"play_script:{op}",
                coordinates=(
                    CoordinateRequest(
                        space="virtual_physical_px", x=int(point["x"]), y=int(point["y"])
                    )
                    if point is not None else None
                ),
                # Script assertions own visual verification; mutations need no
                # implicit changed-pixel condition (and supply no image frames).
                verification_enabled=False,
                expected_app=guard_expected_app,
                expected_window=guard_expected_window,
                fail_on_mismatch=guard_fail,
                force=force,
                max_retries=0,
                idempotent=False,
                action_owner=script_owner,
                preserve_held_input=True,
            ),
            deliver_fn=engine_delivery,
            before_fn=lambda: {},
            after_fn=lambda: {},
            backend_resolver=lambda _name: backend,
        )
        receipt: dict[str, Any] = {
            "action_kind": op,
            "status": result.status,
            "timing": {
                key: value
                for key, value in result.timing.items()
                if key.endswith("_ms") and isinstance(value, (int, float))
            },
            "cleanup": {
                "release_error_count": len(result.release_errors),
                "remaining_count": sum(result.held_after.get("counts", {}).values()),
            },
        }
        child_receipts.append(receipt)
        if result.status != "COMPLETED":
            raise _Abort("error", f"child_action_failed:{result.status}", path)
        return delivered.get("value")

    def execute(step_list: list[dict[str, Any]], prefix: list[Any], depth: int = 0) -> None:
        nonlocal completed, executed_steps
        if depth > _MAX_NESTING:
            raise _Abort("error", "nested_steps_too_deep", prefix)
        for index, step in enumerate(step_list):
            path = prefix + [index]
            check_timeout(path)
            executed_steps += 1
            if executed_steps > _MAX_SCRIPT_EXPANDED_STEPS:
                raise _Abort("error", "too_many_executed_steps", path)
            op = str(step.get("op") or step.get("tool"))
            detail: dict[str, Any] = {}
            if op == "click":
                mutate(path, op, lambda _registry: backend.click(int(step["x"]), int(step["y"]), clicks=max(1, int(step.get("clicks", 1))), interval=max(0.0, float(step.get("interval", 0.0))), button=normalize_button(cast(str | None, step.get("button")))), point=step)
            elif op == "move_to":
                mutate(path, op, lambda _registry: backend.move_to(int(step["x"]), int(step["y"]), 0.0), point=step)
            elif op == "move_rel":
                mutate(path, op, lambda _registry: backend.move_rel(int(step["dx"]), int(step["dy"]), 0.0))
            elif op == "down":
                held_keys_new, held_buttons_new = apply_held(op, step, held_keys, held_buttons)
                held_keys.clear()
                held_keys.update(normalize_key(k) for k in held_keys_new)
                held_buttons.clear()
                held_buttons.update(normalize_button(b) for b in held_buttons_new)
                if step.get("key") is not None:
                    key = normalize_key(str(step["key"]))
                    def key_down_delivery(action_registry: Any) -> None:
                        action_registry.key_down(key, backend_name)
                        backend.key_down(key)

                    mutate(path, op, key_down_delivery)
                else:
                    button = normalize_button(cast(str | None, step.get("button")))
                    def button_down_delivery(action_registry: Any) -> None:
                        action_registry.mouse_down(button, backend_name)
                        if step.get("x") is not None and step.get("y") is not None:
                            backend.mouse_down(int(step["x"]), int(step["y"]), button=button)
                        else:
                            backend.mouse_down(button=button)

                    mutate(
                        path, op, button_down_delivery,
                        point=step if step.get("x") is not None and step.get("y") is not None else None,
                    )
            elif op == "up":
                if step.get("key") is not None:
                    key = normalize_key(str(step["key"]))
                    detail["released"] = mutate(path, op, lambda _registry: release_key_unblocked(backend, registry, key, backend_name, owner=script_owner))
                else:
                    button = normalize_button(cast(str | None, step.get("button")))
                    detail["released"] = mutate(path, op, lambda _registry: release_button_unblocked(backend, registry, button, backend_name, owner=script_owner))
                held_keys_new, held_buttons_new = apply_held(op, step, held_keys, held_buttons)
                held_keys.clear()
                held_keys.update(normalize_key(k) for k in held_keys_new)
                held_buttons.clear()
                held_buttons.update(normalize_button(b) for b in held_buttons_new)
            elif op == "tap":
                key = normalize_key(str(step["key"]))
                def tap_delivery(action_registry: Any) -> Any:
                    action_registry.key_down(key, backend_name)
                    backend.key_down(key)
                    duration = max(0, int(step.get("duration_ms", tick_ms or 0)))
                    if duration:
                        sleep_ms(duration, path)
                    return release_key_unblocked(backend, registry, key, backend_name, owner=script_owner)

                detail["released"] = mutate(path, op, tap_delivery)
            elif op == "sleep":
                sleep_ms(int(step.get("ms", step.get("duration_ms", 0))), path)
            elif op == "wait_region_change":
                before = _frame_array(context, _coerce_region(step["region"]))
                sleep_ms(int(step.get("poll_ms", 100)), path)
                after = _frame_array(context, _coerce_region(step["region"]))
                ratio = float(pixel_diff_ratio_arrays(before, after))
                detail = {"changed": ratio > threshold, "diff_ratio": ratio}
            elif op in {"assert", "assert_color"}:
                detail = _eval_condition(context, play_condition_from_assert_step(step), diff_threshold=threshold)
                if not detail.get("matched"):
                    record(path, op, False, **detail)
                    raise _Abort("error", f"assert_failed:{detail.get('kind')}", path)
            elif op in {"if", "if_else"}:
                condition = _eval_condition(context, cast(Mapping[str, Any], step["condition"]), diff_threshold=threshold)
                branch = "then" if condition.get("matched") else "else"
                detail = {"matched": condition.get("matched"), "branch": branch}
                record(path, op, True, **detail)
                completed += 1
                children = step.get(branch, step.get(f"{branch}_steps", [])) or []
                execute(cast(list[dict[str, Any]], children), path + [branch], depth + 1)
                if tick_ms:
                    sleep_ms(int(tick_ms), path)
                continue
            elif op == "repeat_until":
                max_repeats = max(1, min(int(step.get("max_repeats", 3)), _MAX_SCRIPT_STEPS))
                matched = False
                iterations = 0
                for repeat_index in range(max_repeats):
                    execute(cast(list[dict[str, Any]], step["steps"]), path + ["repeat", repeat_index], depth + 1)
                    iterations += 1
                    condition = _eval_condition(context, cast(Mapping[str, Any], step["condition"]), diff_threshold=threshold)
                    if condition.get("matched"):
                        matched = True
                        break
                detail = {"matched": matched, "iterations": iterations}
                if not matched:
                    record(path, op, False, **detail)
                    raise _Abort("error", "repeat_until_failed", path)
            elif op == "stop_all":
                detail["cleanup"] = _release_tracked(context, backend, backend_name, held_keys, held_buttons, release_common=bool(step.get("release_common", True)), owner=script_owner)
            else:
                raise _Abort("error", f"unsupported_op:{op}", path)
            record(path, op, True, **detail)
            completed += 1
            if tick_ms and op not in {"sleep", "tap"}:
                sleep_ms(int(tick_ms), path)

    try:
        execute(cast(list[dict[str, Any]], script), [])
    except _Abort as exc:
        status = exc.status_value
        error = exc.error_value
        stopped_path = exc.path
    except ControlLeaseExpiredError:
        status = "error"
        error = "control_lease_expired"
        stopped_path = []
    except Exception as exc:
        status = "error"
        error = type(exc).__name__
        stopped_path = []
        record([0], "?", False, error=error)

    held_at_error = {"keys": sorted(held_keys), "buttons": sorted(held_buttons)}
    cleanup = {"called": False, "release_error_count": 0, "released": [], "errors": []}
    lease_expired = error in {"control_lease_expired", "child_action_failed:CONTROL_LEASE_EXPIRED"}
    if lease_expired or play_script_needs_stop_all_cleanup(status, release_on_error):
        cleanup_result = _release_tracked(context, backend, backend_name, held_keys, held_buttons, release_common=False, owner=script_owner)
        cleanup = {"called": True, **cleanup_result}

    payload = {
        "status": status,
        "input_backend": backend_name,
        "profile": profile,
        "completed": completed,
        "stopped_at": int(stopped_path[0]) if stopped_path else None,
        "stopped_path": stopped_path,
        "total_steps": len(script or []),
        "executed_steps": executed_steps,
        "max_executed_steps": _MAX_SCRIPT_EXPANDED_STEPS,
        "cleanup": cleanup,
        "release_on_error": bool(release_on_error),
        "held_at_error": held_at_error,
        "held_inputs": registry.snapshot(owner=script_owner),
        "compact": bool(compact),
        "tick_ms": tick_ms,
        "max_total_ms": effective_max_total_ms,
        "steps": trace,
        "child_receipts": child_receipts,
        "error": error,
        "hit_before": hit,
        "target_decision": decision,
    }
    return _envelope("play_script", payload, status="ok" if status == "ok" else "error", error=error)


def _input_schema(fn: Callable[..., Any]) -> dict[str, Any]:
    signature = inspect.signature(fn)
    properties: dict[str, Any] = {}
    required: list[str] = []
    for name, parameter in signature.parameters.items():
        if name == "context":
            continue
        properties[name] = {"title": name}
        if parameter.default is inspect.Parameter.empty:
            required.append(name)
    return {"type": "object", "properties": properties, "required": required}


def _bind_context(context: ToolContext, func: Callable[..., ToolResultEnvelope]) -> ToolHandler:
    bound = bind_tool_handler(func, context)
    setattr(bound, "inputSchema", _input_schema(func))
    setattr(bound, "outputSchema", dict(TOOL_RESULT_OUTPUT_SCHEMA))
    @wraps(bound)
    def guarded(*args: Any, **kwargs: Any) -> ToolResultEnvelope:
        from winact_mcp.server import active_action_owner

        with _input_lease(context).operation():
            if func is play_script and context.backends.get("http_lease_holds") and active_action_owner() is None:
                kwargs["require_control_lease"] = True
            return bound(*args, **kwargs)

    return cast(ToolHandler, guarded)


def tool_handlers(context: ToolContext) -> Mapping[str, ToolHandler]:
    """Return inspectable context-bound WoW extension handlers."""
    return {
        "wow_drag_drop": _bind_context(context, wow_drag_drop),
        "play_script": _bind_context(context, play_script),
    }


__all__ = ["play_script", "tool_handlers", "wow_drag_drop"]
