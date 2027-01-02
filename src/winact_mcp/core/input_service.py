"""Shared input authorization, delivery, verification and owner-scoped recovery.

All state and platform adapters belong to the injected context. Only the
verified action engine may retry an observation; input is never replayed.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from functools import partial
import json
from threading import Event
import time
from typing import TYPE_CHECKING, Any, cast
import uuid

from winact_mcp.backends.input import InputBackend, InputValidationError, validate_input_sequence
from winact_mcp.core.timing import timed_stage
from winact_mcp.core.action_engine import (
    ActionBackendError,
    ActionDeliveryError,
    ActionPlan,
    ActionResult,
    ActionTargetMismatchError,
    CaptureObservation,
    InputSecurityError,
    VerifiedActionEngine,
    evaluate_mismatch,
)
from winact_mcp.core.display_topology import CoordinateRequest
from winact_mcp.policy import policy_refusal
from winact_mcp.schemas import ToolResultEnvelope
from winact_mcp.state.control_state import ControlLeaseExpiredError, ControlLeaseManager
from winact_mcp.state.frames import Frame
from winact_mcp.state.input_state import (
    HeldInputRegistry,
    OwnerScopedHeldInputRegistry,
    release_all_unblocked,
    release_owner_unblocked,
)

if TYPE_CHECKING:
    from winact_mcp.tools.context import ToolContext

_COMMON_RELEASE_KEYS = ("shift", "ctrl", "control", "alt", "win", "cmd", "left", "right", "up", "down", "w", "a", "s", "d", "space")
_COMMON_RELEASE_BUTTONS = ("left", "right", "middle")
_pickup_operation: ContextVar[str | None] = ContextVar("pickup_operation", default=None)
_confirmation_only: ContextVar[bool] = ContextVar("confirmation_only", default=False)


@contextmanager
def pickup_operation(operation_id: str, *, confirmation_only: bool = False) -> Iterator[None]:
    """Limit recovery input to the verified transfer implementation."""
    reset = _pickup_operation.set(operation_id)
    read_only = _confirmation_only.set(confirmation_only)
    try:
        yield
    finally:
        _confirmation_only.reset(read_only)
        _pickup_operation.reset(reset)


def input_result(
    tool: str, payload: dict[str, Any], *, status: str = "ok", error: str | None = None
) -> ToolResultEnvelope:
    """Keep legacy JSON text aligned with the structured input result."""
    return ToolResultEnvelope(
        status=cast(Any, status), tool=tool, data=payload, error=error,
        text=json.dumps(payload, ensure_ascii=False, sort_keys=True),
        compatibility={"legacy_json_text": True},
    )


def input_error(tool: str, reason: str, **extra: Any) -> ToolResultEnvelope:
    payload = {"status": "error", "error": reason, **extra}
    return input_result(tool, payload, status="error", error=reason)


def config_section(context: ToolContext, name: str) -> Mapping[str, Any]:
    value = context.config.get(name)
    return value if isinstance(value, Mapping) else {}


def registry(context: ToolContext) -> HeldInputRegistry:
    """Share one fallback registry across all input consumers of this context."""
    candidate = (
        context.backends.get("held_inputs") or context.backends.get("input_registry")
        or context.config.get("held_inputs") or context.config.get("input_registry")
    )
    if isinstance(candidate, HeldInputRegistry):
        return candidate
    if context._default_held_inputs is None:
        context._default_held_inputs = HeldInputRegistry()
    return context._default_held_inputs


def lease(context: ToolContext) -> ControlLeaseManager:
    """Attach owner-scoped expiry recovery to the same lease used for delivery."""
    candidate = (
        context.backends.get("control_lease") or context.backends.get("control_lease_manager")
        or context.config.get("control_lease") or context.config.get("control_lease_manager")
    )
    if not isinstance(candidate, ControlLeaseManager):
        if context._default_control_lease is None:
            context._default_control_lease = ControlLeaseManager()
            context.backends["control_lease"] = context._default_control_lease
        candidate = context._default_control_lease

    def cleanup(owners: tuple[str, ...]) -> bool:
        complete = True
        for owner in owners:
            result = release_owner(context, owner)
            if result["errors"] or any(result["remaining"]["counts"].values()):
                complete = False
        return complete

    candidate.configure_cleanup(cleanup)
    return candidate


def _backend_name(backend: Any, requested: str | None = None) -> str:
    name = getattr(backend, "name", None) or requested or "input"
    return str(name).strip().lower() or "input"


def _resolve_raw_backend(context: ToolContext, input_backend: str | None = None) -> tuple[str, InputBackend]:
    backends = context.backends
    if input_backend:
        # An explicit request must either match a configured "input_backends"
        # mapping entry, or match the name of whatever single backend is
        # wired at "input"/"input_backend" -- never silently fall back to a
        # different backend than the one requested (WR-01).
        requested = str(input_backend).strip().lower()
        mapping = backends.get("input_backends")
        if isinstance(mapping, Mapping):
            backend = mapping.get(requested) or mapping.get(input_backend)
            if backend is not None:
                return _backend_name(backend, input_backend), cast(InputBackend, backend)
        for key in ("input", "input_backend"):
            backend = backends.get(key)
            if backend is not None:
                resolved_name = _backend_name(backend)
                if resolved_name == requested:
                    return resolved_name, cast(InputBackend, backend)
        factory = backends.get("input_backend_factory") or backends.get("input_factory")
        if factory is not None and hasattr(factory, "create"):
            try:
                backend = factory.create(
                    input_backend, platform_name=context.config.get("platform_name")
                )
            except Exception as exc:
                raise RuntimeError(
                    f"input_backend_not_found:{input_backend}"
                ) from exc
            if backend is not None:
                return _backend_name(backend, input_backend), cast(InputBackend, backend)
        raise RuntimeError(f"input_backend_not_found:{input_backend}")
    for key in ("input", "input_backend"):
        backend = backends.get(key)
        if backend is not None:
            return _backend_name(backend, input_backend), cast(InputBackend, backend)
    factory = backends.get("input_backend_factory") or backends.get("input_factory")
    if factory is not None and hasattr(factory, "create"):
        backend = factory.create(input_backend, platform_name=context.config.get("platform_name"))
        return _backend_name(backend, input_backend), cast(InputBackend, backend)
    raise RuntimeError("input_backend_unavailable")


class _LeaseTimedBackend:
    """Keep adapter-owned waits cooperative while a lease owns input."""

    def __init__(self, context: ToolContext, backend: InputBackend) -> None:
        self._context = context
        self._backend = backend

    def __getattr__(self, name: str) -> Any:
        return getattr(self._backend, name)

    def move_to(self, x: int, y: int, duration: float = 0.0) -> None:
        lease(self._context).check_expiry()
        self._backend.move_to(x, y, 0.0)
        sleep(self._context, duration)

    def move_rel(self, dx: int, dy: int, duration: float = 0.0) -> None:
        lease(self._context).check_expiry()
        self._backend.move_rel(dx, dy, 0.0)
        sleep(self._context, duration)

    def click(self, x: int | None = None, y: int | None = None, *, clicks: int = 1, interval: float = 0.0, button: str = "left") -> None:
        for index in range(max(1, int(clicks))):
            lease(self._context).check_expiry()
            self._backend.click(x, y, clicks=1, interval=0.0, button=button)
            if index + 1 < clicks:
                sleep(self._context, interval)


def resolve_backend(context: ToolContext, input_backend: str | None = None) -> tuple[str, InputBackend]:
    name, backend = _resolve_raw_backend(context, input_backend)
    if lease(context).status().get("lease") is not None:
        backend = cast(InputBackend, _LeaseTimedBackend(context, backend))
    return name, backend


def _resolve_backend_by_name(context: ToolContext, backend_name: str) -> InputBackend:
    return resolve_backend(context, backend_name)[1]


def release_owner(context: ToolContext, owner: str) -> dict[str, Any]:
    """Recover only this owner's held input, including partial deliveries."""
    return release_owner_unblocked(registry(context), owner, partial(_resolve_backend_by_name, context))


def release_all(context: ToolContext, input_backend: str | None) -> dict[str, Any]:
    """Emergency release across owners, optionally through an explicit backend."""
    return release_all_unblocked(
        registry(context), lambda name: _resolve_backend_by_name(context, input_backend or name)
    )


def release_common_inputs(
    backend: InputBackend,
    backend_name: str,
    held: HeldInputRegistry,
    released: list[dict[str, Any]],
    errors: list[dict[str, str]],
    *,
    owner: str | None = None,
) -> None:
    """Best-effort releases remain available despite target or policy changes."""
    for key in _COMMON_RELEASE_KEYS:
        try:
            backend.key_up(key)
            held.key_up(key, backend_name, owner=owner)
            released.append({"kind": "key", "key": key, "backend": backend_name})
        except Exception as exc:
            errors.append({"kind": "key", "name": key, "error": type(exc).__name__})
    for button in _COMMON_RELEASE_BUTTONS:
        try:
            backend.mouse_up(button=button)
            held.mouse_up(button, backend_name, owner=owner)
            released.append({"kind": "button", "button": button, "backend": backend_name})
        except Exception as exc:
            errors.append({"kind": "button", "name": button, "error": type(exc).__name__})


def validated_backend(
    context: ToolContext,
    tool: str,
    input_backend: str | None,
    *,
    keys: list[str] | tuple[str, ...] = (),
    button: str | None = None,
) -> ToolResultEnvelope | tuple[str, InputBackend]:
    """Reject the complete sequence before action cleanup or registry writes."""
    try:
        name, backend = resolve_backend(context, input_backend)
        validate_input_sequence(backend, keys=keys, button=button)
    except InputValidationError as exc:
        return input_error(tool, exc.reason)
    except Exception as exc:
        return input_error(tool, "input_backend_error", detail=type(exc).__name__)
    return name, backend


def guard_hit(
    context: ToolContext,
    *,
    x: int | None = None,
    y: int | None = None,
    expected_app: str | None = None,
    expected_window: str | None = None,
    fail_on_mismatch: bool = False,
    force: bool = False,
    expected_hwnd: int | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    def bind(hit: dict[str, Any] | None, decision: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[str, Any]]:
        if expected_hwnd is not None:
            binding = evaluate_mismatch(hit=hit, expected_app=None, expected_window=None, fail_on_mismatch=True, expected_hwnd=expected_hwnd)
            if binding["prevented"]:
                # Retain any stricter injected guard decision; explicit window
                # identity is an additional requirement, never an override.
                decision = {**decision, "reasons": [*decision.get("reasons", []), *binding["reasons"]], "mismatch": True, "prevented": True, "force_bypassed": False}
        return hit, decision

    guard = context.backends.get("target_guard") or context.backends.get("foreground_guard")
    if guard is not None:
        if x is not None and y is not None and hasattr(guard, "check_point"):
            guard_hit, decision = guard.check_point(int(x), int(y), expected_app=expected_app, expected_window=expected_window, fail_on_mismatch=fail_on_mismatch, force=force)
            return bind(cast(dict[str, Any], guard_hit), cast(dict[str, Any], decision))
        if hasattr(guard, "check_active"):
            guard_hit, decision = guard.check_active(expected_app=expected_app, expected_window=expected_window, fail_on_mismatch=fail_on_mismatch, force=force)
            return bind(cast(dict[str, Any], guard_hit), cast(dict[str, Any], decision))
    active_window = context.backends.get("active_window") or context.backends.get("active_window_fn")
    hit_test = context.backends.get("hit_test") or context.backends.get("hit_test_fn")
    hit: dict[str, Any] | None = None
    try:
        if x is not None and y is not None and callable(hit_test):
            hit = cast(dict[str, Any], hit_test(int(x), int(y)))
        elif callable(active_window):
            window = cast(dict[str, Any], active_window())
            hit = {"window": window, "root_window": window}
    except Exception as exc:
        hit = {"error": type(exc).__name__}
    return bind(hit, evaluate_mismatch(hit=hit, expected_app=expected_app, expected_window=expected_window, fail_on_mismatch=fail_on_mismatch, force=force))


def check_lease(context: ToolContext, *, required: bool | None, token: str | None, owner: str | None) -> dict[str, Any] | None:
    cfg = config_section(context, "input")
    require = bool(required) or bool(context.config.get("require_control_lease")) or bool(cfg.get("require_control_lease"))
    if not require:
        return None
    result = lease(context).validate(token=token, owner=owner)
    return result if result.get("ok") is not True else None


def check_input_security(context: ToolContext) -> None:
    """Fail closed if the injected desktop preflight cannot determine safety."""
    check = context.backends.get("input_preflight")
    if callable(check):
        try:
            check()
        except InputSecurityError:
            raise
        except Exception as exc:
            raise InputSecurityError("INPUT_SECURITY_STATE_UNKNOWN") from exc


def preflight(
    context: ToolContext,
    tool: str,
    arguments: dict[str, Any],
    *,
    x: int | None = None,
    y: int | None = None,
    expected_app: str | None = None,
    expected_window: str | None = None,
    fail_on_mismatch: bool = False,
    force: bool = False,
    require_control_lease: bool | None = None,
    control_lease_token: str | None = None,
    control_lease_owner: str | None = None,
    expected_hwnd: int | None = None,
    frame: Frame | None = None,
) -> ToolResultEnvelope | tuple[dict[str, Any] | None, dict[str, Any]]:
    """Authorize one primitive before backend resolution or input bookkeeping."""
    if not context.check_policy(tool, arguments):
        return policy_refusal(tool, "policy_denied")
    manager = lease(context)
    confirmation = _confirmation_only.get()
    if confirmation and not (tool == "mouse_move_relative"
                             or tool == "hotkey" and arguments.get("keys") == ["ctrl", "c"]):
        return input_error(tool, "recovery_confirmation_input_refused")
    if (tool != "key_up" and manager.recovery_pending()
            and (not manager.recovery_matches(control_lease_token, _pickup_operation.get())
                 or manager.restored_recovery() and not confirmation)):
        return input_error(tool, "manual_recovery_required")
    if manager.target() is not None and frame is None and tool != "key_up":
        return policy_refusal(tool, "target_lease_requires_checked_input",
                              code="target_lease_requires_checked_input")
    lease_error = check_lease(context, required=require_control_lease, token=control_lease_token, owner=control_lease_owner)
    if lease_error is not None:
        return input_error(tool, "control_lease_required", lease=ControlLeaseManager.public_status(lease_error))
    if frame is not None:
        reason = manager.frame_error(frame.window.hwnd, frame.window.pid, frame.captured_at)
        if reason is not None:
            return input_error(tool, reason)
    if expected_hwnd is not None:
        if type(expected_hwnd) is not int or expected_hwnd <= 0:
            return input_error(tool, "invalid_hwnd")
        if tool == "click" and (x is None or y is None):
            return input_error(tool, "hwnd_requires_coordinates")
    if tool != "key_up":
        try:
            check_input_security(context)
        except InputSecurityError as exc:
            return input_result(tool, {"status": exc.status}, status="error", error=exc.status)
    hit, decision = guard_hit(context, x=x, y=y, expected_app=expected_app, expected_window=expected_window, fail_on_mismatch=fail_on_mismatch, force=force, expected_hwnd=expected_hwnd)
    if decision.get("prevented"):
        return input_result(tool, {"status": "TARGET_MISMATCH", "hit": hit, "decision": decision}, status="policy_denied", error="target_mismatch")
    return hit, decision


def sleep(context: ToolContext, seconds: float) -> None:
    sleeper = context.backends.get("sleep")
    sleep_fn = sleeper if callable(sleeper) else time.sleep
    manager = lease(context)
    if manager.status().get("lease") is None:
        sleep_fn(max(0.0, seconds))
        return
    remaining = max(0.0, seconds)
    while remaining > 0:
        manager.check_expiry()
        delay = min(0.05, remaining)
        sleep_fn(delay)
        remaining -= delay
    manager.check_expiry()


def action_engine(context: ToolContext) -> VerifiedActionEngine | None:
    """Return the injected VerifiedActionEngine, or ``None`` when absent."""
    return context.backends.get("action_engine")


def _capture_evidence(
    context: ToolContext, scope: dict[str, int] | None = None
) -> dict[str, Any] | CaptureObservation:
    """Return bounded capture identity without exposing image or target data."""
    capture = context.backends.get("capture")
    if capture is None:
        return CaptureObservation(value=None, evidence={"available": False})
    evidence = {"capture_backend": str(getattr(capture, "name", "capture"))}
    if scope is None:
        return evidence
    from winact_mcp.backends.capture import (
        CaptureRegion,
        capture_frame_to_rgb_array,
    )

    frame = capture.capture(region=CaptureRegion.from_mapping(scope))
    return CaptureObservation(
        value=capture_frame_to_rgb_array(frame),
        evidence={**evidence, "region": dict(scope)},
    )


def execute_input_plan(
    context: ToolContext,
    plan: ActionPlan,
    deliver_fn: Callable[[Any, Any], Any],
    *,
    before_fn: Callable[[], Any] | None = None,
    after_fn: Callable[[], Any] | None = None,
    backend_resolver: Callable[[str], Any] | None = None,
) -> ActionResult:
    """Execute one plan; checked actions can supply their own private observations."""
    engine = action_engine(context)
    if engine is None:
        raise RuntimeError("action_engine_unavailable")
    if before_fn is None or after_fn is None:
        capture = partial(_capture_evidence, context, plan.verification_scope)
        if before_fn is None:
            before_fn = capture
        if after_fn is None:
            after_fn = capture
    if backend_resolver is None:
        backend_resolver = partial(_resolve_backend_by_name, context)
    return engine.execute(
        plan, deliver_fn=deliver_fn, before_fn=before_fn, after_fn=after_fn,
        backend_resolver=backend_resolver,
    )


def _bounded_int(value: int | None, *, maximum: int = 60_000) -> int:
    """Normalize caller-controlled timing and retry numbers to safe bounds."""
    if value is None:
        return 0
    return max(0, min(maximum, int(value)))


def _bounded_threshold(value: float | None) -> float | None:
    if value is None:
        return None
    return min(1.0, max(0.0, float(value)))


def _verification_scope(value: dict[str, Any] | None) -> dict[str, int] | None:
    """Allowlist bounded capture geometry; never retain arbitrary caller keys."""
    if not isinstance(value, dict):
        return None
    keys = ("left", "top", "width", "height")
    if set(value) != set(keys):
        return None
    scope = {key: int(value[key]) for key in keys}
    if scope["width"] <= 0 or scope["height"] <= 0:
        return None
    return scope


def point_verification_scope(
    x: int | None, y: int | None, *, size: int = 48
) -> dict[str, int] | None:
    """Return the documented point-centered verification crop."""
    if x is None or y is None:
        return None
    bounded_size = max(1, int(size))
    radius = bounded_size // 2
    return {
        "left": int(x) - radius,
        "top": int(y) - radius,
        "width": bounded_size,
        "height": bounded_size,
    }


def input_action_options(
    *,
    verify: bool | None,
    retries: int | None,
    retry_interval_ms: int | None,
    verify_region: dict[str, Any] | None,
    expect_region: dict[str, Any] | None = None,
    focus_settle_ms: int | None = None,
    post_settle_ms: int | None = None,
    diff_threshold: float | None = None,
    scene_threshold: float | None = None,
    verify_condition: dict[str, Any] | None = None,
    default_verification_scope: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Translate retained public controls into one safe ActionPlan contract."""
    condition = dict(verify_condition or {})
    change_threshold = _bounded_threshold(diff_threshold)
    normalized_scene_threshold = _bounded_threshold(scene_threshold)
    if change_threshold is not None:
        condition["change_threshold"] = change_threshold
    if normalized_scene_threshold is not None:
        condition["scene_threshold"] = normalized_scene_threshold
    if condition and "kind" not in condition:
        condition["kind"] = "changed"
    scope = (
        _verification_scope(expect_region)
        or _verification_scope(verify_region)
        or default_verification_scope
    )
    return {
        "verification": condition or None,
        "verification_enabled": verify is not False and scope is not None,
        "verification_required": verify is True or any(value is not None for value in (
            verify_condition, verify_region, expect_region, diff_threshold, scene_threshold,
        )),
        "verification_scope": scope,
        "focus_settle_ms": _bounded_int(focus_settle_ms),
        "post_settle_ms": 120 if post_settle_ms is None else _bounded_int(post_settle_ms),
        "verification_timeout_ms": 500,
        "verification_poll_interval_ms": 50,
        "requested_retries": _bounded_int(retries, maximum=10),
        "requested_retry_interval_ms": _bounded_int(retry_interval_ms),
        # Input mutations must not repeat; requested retries remain auditable.
        "max_retries": 0,
        "idempotent": False,
    }


def _drag_steps(start_x: int, start_y: int, end_x: int, end_y: int, duration: float, move_steps: int) -> list[tuple[int, int, float]]:
    """Return deterministic endpoint-inclusive interpolation at an explicit or 60Hz rate."""
    seconds = max(0.0, float(duration))
    steps = max(0, int(move_steps)) or max(1, min(600, round(seconds * 60)))
    return [
        (
            int(start_x + (end_x - start_x) * step / steps),
            int(start_y + (end_y - start_y) * step / steps),
            seconds / steps,
        )
        for step in range(1, steps + 1)
    ]


@timed_stage("input")
def deliver_counted(
    operation: Callable[[], Any],
    *,
    requested: int,
    aggregate: dict[str, int],
    stage: str,
) -> None:
    """Accumulate successful events and re-raise typed failures as action totals."""
    try:
        operation()
    except ActionTargetMismatchError as exc:
        raise ActionTargetMismatchError(
            hit=exc.hit,
            decision=exc.decision,
            requested=aggregate["requested"] + exc.requested,
            inserted=aggregate["inserted"] + exc.inserted,
            stage=exc.stage,
        ) from exc
    except ActionDeliveryError as exc:
        raise ActionDeliveryError(
            exc.status,
            requested=aggregate["requested"] + exc.requested,
            inserted=aggregate["inserted"] + exc.inserted,
            stage=exc.stage,
            integrity=exc.integrity,
        ) from exc
    except ActionBackendError:
        raise
    except Exception as exc:
        # A generic exception cannot prove whether the failing operation was
        # inserted. Preserve only counts from operations that already returned
        # successfully; do not fabricate delivery for the failed call.
        raise ActionBackendError(
            error_type=type(exc).__name__,
            requested=aggregate["requested"],
            inserted=aggregate["inserted"],
            stage=stage,
        ) from exc
    aggregate["requested"] += max(0, int(requested))
    aggregate["inserted"] += max(0, int(requested))


def check_bound_input_target(
    context: ToolContext,
    *,
    hwnd: int | None,
    expected_app: str | None,
    expected_window: str | None,
    fail_on_mismatch: bool,
    force: bool,
    aggregate: dict[str, int],
    stage: str,
    x: int | None = None,
    y: int | None = None,
) -> None:
    """Recheck explicit identity before each press, without blocking releases."""
    if hwnd is None:
        return
    hit, decision = guard_hit(
        context, x=x, y=y, expected_app=expected_app,
        expected_window=expected_window, fail_on_mismatch=fail_on_mismatch,
        force=force, expected_hwnd=hwnd,
    )
    if decision.get("prevented"):
        raise ActionTargetMismatchError(
            hit=hit, decision=decision, requested=aggregate["requested"],
            inserted=aggregate["inserted"], stage=stage,
        )


def deliver_tap(
    context: ToolContext,
    plan: ActionPlan,
    scoped: OwnerScopedHeldInputRegistry,
    backend: InputBackend,
    backend_name: str,
    key: str,
    duration_ms: int,
    *,
    cancelled: Event | None,
) -> dict[str, Any]:
    """Issue one tracked press. On interruption the caller releases its owner."""
    manager = lease(context)
    aggregate = {"requested": 0, "inserted": 0}

    def check_hold() -> None:
        check_bound_input_target(
            context, hwnd=plan.expected_hwnd, expected_app=plan.expected_app,
            expected_window=plan.expected_window, fail_on_mismatch=plan.fail_on_mismatch,
            force=plan.force, aggregate=aggregate, stage="tap",
        )
        manager.check_expiry()
        if cancelled is not None and cancelled.is_set():
            raise InterruptedError("tap_cancelled")

    check_hold()
    scoped.key_down(key, backend_name)
    deliver_counted(lambda: backend.key_down(key), requested=1, aggregate=aggregate, stage="tap")
    if duration_ms:
        deadline = time.monotonic() + duration_ms / 1000
        # Bound both elapsed time (including guard calls) and the number of
        # samples when the injected sleeper advances a synthetic clock only.
        for elapsed in range(0, duration_ms, 50):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            sleep(context, min(remaining, (duration_ms - elapsed) / 1000, 0.05))
            if not scoped.snapshot()["keys"]:
                raise InterruptedError("tap_released")
            check_hold()
    deliver_counted(lambda: backend.key_up(key), requested=1, aggregate=aggregate, stage="tap")
    was_tracked = scoped.key_up(key, backend_name)
    return {"delivery": {**aggregate, "stage": "tap"}, "was_tracked": was_tracked}


def shared_drag_delivery(
    *,
    backend: Any,
    registry: Any,
    backend_name: str,
    start_x: int,
    start_y: int,
    end_x: int,
    end_y: int,
    button: str,
    duration: float,
    hold_before: float,
    hold_after: float,
    move_steps: int,
    sleep_fn: Callable[[float], None],
    before_press: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Deliver a tracked drag, counting only confirmed events."""
    validate_input_sequence(backend, button=button)
    aggregate = {"requested": 0, "inserted": 0}
    deliver_counted(
        lambda: backend.move_to(int(start_x), int(start_y), 0.0),
        requested=1,
        aggregate=aggregate,
        stage="drag",
    )
    if hold_before > 0:
        sleep_fn(float(hold_before))
    if before_press is not None:
        before_press()
    registry.mouse_down(button, backend_name)
    deliver_counted(
        lambda: backend.mouse_down(button=button),
        requested=1,
        aggregate=aggregate,
        stage="drag",
    )
    steps = _drag_steps(start_x, start_y, end_x, end_y, duration, move_steps)
    for px, py, step_duration in steps:
        deliver_counted(
            partial(backend.move_to, px, py, step_duration),
            requested=1,
            aggregate=aggregate,
            stage="drag",
        )
    if hold_after > 0:
        sleep_fn(float(hold_after))
    deliver_counted(
        lambda: backend.mouse_up(button=button),
        requested=1,
        aggregate=aggregate,
        stage="drag",
    )
    registry.mouse_up(button, backend_name)
    cadence = (
        {"hz": 60, "resolved_steps": len(steps)}
        if int(move_steps) <= 0 and float(duration) > 0
        else {}
    )
    return {
        "button": button,
        "released": True,
        "moves": len(steps),
        "delivery": {**aggregate, "stage": "drag"},
        "cadence": cadence,
    }


def execute_drag(
    context: ToolContext,
    tool: str,
    backend_name: str,
    backend: InputBackend,
    *,
    start_x: int,
    start_y: int,
    end_x: int,
    end_y: int,
    button: str,
    duration: float,
    hold_before: float,
    hold_after: float,
    move_steps: int,
    expected_app: str | None,
    expected_window: str | None,
    fail_on_mismatch: bool,
    force: bool,
    verify: bool | None,
    retries: int | None,
    retry_interval_ms: int | None,
    verify_region: dict[str, Any] | None,
    expect_region: dict[str, Any] | None,
    focus_settle_ms: int | None,
    post_settle_ms: int | None,
    diff_threshold: float | None,
    scene_threshold: float | None,
    verify_condition: dict[str, Any] | None = None,
) -> tuple[ActionResult | None, dict[str, Any] | None]:
    """Use the same guarded endpoints, verification crop and delivery for every drag."""
    delivered: dict[str, Any] | None = None

    def deliver(_: Any, held: Any) -> dict[str, Any]:
        nonlocal delivered
        delivered = shared_drag_delivery(
            backend=backend, registry=held, backend_name=backend_name,
            start_x=start_x, start_y=start_y, end_x=end_x, end_y=end_y,
            button=button, duration=duration, hold_before=hold_before,
            hold_after=hold_after, move_steps=move_steps, sleep_fn=partial(sleep, context),
        )
        return delivered

    if action_engine(context) is None:
        # Direct adapters still need a unique owner: a failed press must not
        # release another operation's held button, even on the same backend.
        owner = uuid.uuid4().hex
        if not lease(context).track_owner(owner):
            raise ControlLeaseExpiredError("control_lease_expired")
        held = registry(context)
        try:
            return None, deliver(None, held.for_owner(owner))
        except Exception:
            release_owner_unblocked(held, owner, lambda _: backend)
            raise

    plan = ActionPlan(
        tool=tool,
        coordinates=CoordinateRequest("virtual_physical_px", int(start_x), int(start_y)),
        additional_coordinates=(CoordinateRequest("virtual_physical_px", int(end_x), int(end_y)),),
        expected_app=expected_app, expected_window=expected_window,
        fail_on_mismatch=fail_on_mismatch, force=force,
        **input_action_options(
            verify=verify, retries=retries, retry_interval_ms=retry_interval_ms,
            verify_region=verify_region, expect_region=expect_region,
            focus_settle_ms=focus_settle_ms, post_settle_ms=post_settle_ms,
            diff_threshold=diff_threshold, scene_threshold=scene_threshold,
            verify_condition=verify_condition,
            default_verification_scope=point_verification_scope(end_x, end_y),
        ),
    )
    result = execute_input_plan(context, plan, deliver, backend_resolver=lambda _: backend)
    return result, delivered
