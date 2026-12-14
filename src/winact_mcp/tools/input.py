
"""G005 input/control tool handlers with injected runtime adapters only."""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable, Mapping
from functools import partial, wraps
from typing import Any, Protocol, cast

from winact_mcp.backends.input import (
    InputValidationError,
    validate_input_sequence,
)
from winact_mcp.core.action_engine import (
    ActionBackendError,
    ActionDeliveryError,
    ActionPlan,
    ActionResult,
    ActionTargetMismatchError,
    CaptureObservation,
    InputSecurityError,
    bounded_action_receipt,
    evaluate_mismatch,
)
from winact_mcp.core.display_topology import CoordinateRequest
from winact_mcp.policy import policy_refusal
from winact_mcp.schemas import ToolResultEnvelope
from winact_mcp.state.control_state import ControlLeaseManager
from winact_mcp.state.input_state import (
    HeldInputRegistry,
    normalize_button,
    normalize_key,
    release_all_unblocked,
    release_key_unblocked,
    release_owner_unblocked,
)

from .context import ToolContext
from .contracts import ToolHandler, bind_tool_handler


class _InputBackend(Protocol):
    name: str
    def move_to(self, x: int, y: int, duration: float = 0.0) -> None: ...
    def move_rel(self, dx: int, dy: int, duration: float = 0.0) -> None: ...
    def click(self, x: int | None = None, y: int | None = None, *, clicks: int = 1, interval: float = 0.0, button: str = "left") -> None: ...
    def mouse_down(self, x: int | None = None, y: int | None = None, *, button: str = "left") -> None: ...
    def mouse_up(self, x: int | None = None, y: int | None = None, *, button: str = "left") -> None: ...
    def scroll(self, amount: int, x: int | None = None, y: int | None = None) -> None: ...
    def key_down(self, key: str) -> None: ...
    def key_up(self, key: str) -> None: ...
    def hotkey(self, *keys: str) -> None: ...
    def type_text(self, text: str) -> None: ...


_COMMON_RELEASE_KEYS = ("shift", "ctrl", "control", "alt", "win", "cmd", "left", "right", "up", "down", "w", "a", "s", "d", "space")
_COMMON_RELEASE_BUTTONS = ("left", "right", "middle")
_DEFAULT_LEASE_TTL_MS = 30_000
_MAX_TEXT_CHARS = 200_000


def _json_text(payload: Mapping[str, Any]) -> str:
    return json.dumps(dict(payload), ensure_ascii=False, sort_keys=True)


def _envelope(tool: str, payload: dict[str, Any], *, status: str = "ok", error: str | None = None) -> ToolResultEnvelope:
    return ToolResultEnvelope(status=cast(Any, status), tool=tool, text=_json_text(payload), data=payload, error=error, compatibility={"legacy_json_text": True})


def _policy_denied(tool: str) -> ToolResultEnvelope:
    return policy_refusal(tool, "policy_denied")


def _error(tool: str, reason: str, **extra: Any) -> ToolResultEnvelope:
    payload = {"status": "error", "error": reason, **extra}
    return _envelope(tool, payload, status="error", error=reason)


def _config_section(context: ToolContext, name: str) -> Mapping[str, Any]:
    value = context.config.get(name)
    return value if isinstance(value, Mapping) else {}


def _registry(context: ToolContext) -> HeldInputRegistry:
    candidate = context.backends.get("held_inputs") or context.backends.get("input_registry") or context.config.get("held_inputs") or context.config.get("input_registry")
    if isinstance(candidate, HeldInputRegistry):
        return candidate
    registry = getattr(context, "_default_held_inputs", None)
    if not isinstance(registry, HeldInputRegistry):
        registry = HeldInputRegistry()
        setattr(context, "_default_held_inputs", registry)
    return registry


def _lease(context: ToolContext) -> ControlLeaseManager:
    candidate = context.backends.get("control_lease") or context.backends.get("control_lease_manager") or context.config.get("control_lease") or context.config.get("control_lease_manager")
    lease = candidate if isinstance(candidate, ControlLeaseManager) else getattr(context, "_default_control_lease", None)
    if not isinstance(lease, ControlLeaseManager):
        lease = ControlLeaseManager()
        setattr(context, "_default_control_lease", lease)
        context.backends["control_lease"] = lease

    def cleanup(owners: tuple[str, ...]) -> bool:
        complete = True
        for owner in owners:
            result = release_owner_unblocked(_registry(context), owner, lambda name: _resolve_backend_by_name(context, name))
            complete = complete and not result["errors"] and not any(result["remaining"]["counts"].values())
        return complete

    lease.configure_cleanup(cleanup)
    return lease


def _backend_name(backend: Any, requested: str | None = None) -> str:
    name = getattr(backend, "name", None) or requested or "input"
    return str(name).strip().lower() or "input"


def _resolve_raw_backend(context: ToolContext, input_backend: str | None = None) -> tuple[str, _InputBackend]:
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
                return _backend_name(backend, input_backend), cast(_InputBackend, backend)
        for key in ("input", "input_backend"):
            backend = backends.get(key)
            if backend is not None:
                resolved_name = _backend_name(backend)
                if resolved_name == requested:
                    return resolved_name, cast(_InputBackend, backend)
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
                return _backend_name(backend, input_backend), cast(_InputBackend, backend)
        raise RuntimeError(f"input_backend_not_found:{input_backend}")
    for key in ("input", "input_backend"):
        backend = backends.get(key)
        if backend is not None:
            return _backend_name(backend, input_backend), cast(_InputBackend, backend)
    factory = backends.get("input_backend_factory") or backends.get("input_factory")
    if factory is not None and hasattr(factory, "create"):
        backend = factory.create(input_backend, platform_name=context.config.get("platform_name"))
        return _backend_name(backend, input_backend), cast(_InputBackend, backend)
    raise RuntimeError("input_backend_unavailable")


class _LeaseTimedBackend:
    """Keep adapter-owned waits cooperative while a lease owns input."""

    def __init__(self, context: ToolContext, backend: _InputBackend) -> None:
        self._context = context
        self._backend = backend

    def __getattr__(self, name: str) -> Any:
        return getattr(self._backend, name)

    def move_to(self, x: int, y: int, duration: float = 0.0) -> None:
        _lease(self._context).check_expiry()
        self._backend.move_to(x, y, 0.0)
        _sleep(self._context, duration)

    def move_rel(self, dx: int, dy: int, duration: float = 0.0) -> None:
        _lease(self._context).check_expiry()
        self._backend.move_rel(dx, dy, 0.0)
        _sleep(self._context, duration)

    def click(self, x: int | None = None, y: int | None = None, *, clicks: int = 1, interval: float = 0.0, button: str = "left") -> None:
        for index in range(max(1, int(clicks))):
            _lease(self._context).check_expiry()
            self._backend.click(x, y, clicks=1, interval=0.0, button=button)
            if index + 1 < clicks:
                _sleep(self._context, interval)


def _resolve_backend(context: ToolContext, input_backend: str | None = None) -> tuple[str, _InputBackend]:
    name, backend = _resolve_raw_backend(context, input_backend)
    if _lease(context).status().get("lease") is not None:
        backend = cast(_InputBackend, _LeaseTimedBackend(context, backend))
    return name, backend


def _resolve_backend_by_name(context: ToolContext, backend_name: str) -> _InputBackend:
    return _resolve_backend(context, backend_name)[1]


def _validated_backend(
    context: ToolContext,
    tool: str,
    input_backend: str | None,
    *,
    keys: list[str] | tuple[str, ...] = (),
    button: str | None = None,
) -> ToolResultEnvelope | tuple[str, _InputBackend]:
    """Reject the complete sequence before action cleanup or registry writes."""
    try:
        name, backend = _resolve_backend(context, input_backend)
        validate_input_sequence(backend, keys=keys, button=button)
    except InputValidationError as exc:
        return _error(tool, exc.reason)
    except Exception as exc:
        return _error(tool, "input_backend_error", detail=type(exc).__name__)
    return name, backend


def _guard_hit(context: ToolContext, *, x: int | None, y: int | None, expected_app: str | None, expected_window: str | None, fail_on_mismatch: bool, force: bool, expected_hwnd: int | None = None) -> tuple[dict[str, Any] | None, dict[str, Any]]:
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


def _check_lease(context: ToolContext, *, required: bool | None, token: str | None, owner: str | None) -> dict[str, Any] | None:
    cfg = _config_section(context, "input")
    require = bool(required) or bool(context.config.get("require_control_lease")) or bool(cfg.get("require_control_lease"))
    if not require:
        return None
    result = _lease(context).validate(token=token, owner=owner)
    return result if result.get("ok") is not True else None


def _preflight(context: ToolContext, tool: str, arguments: dict[str, Any], *, x: int | None = None, y: int | None = None, expected_app: str | None = None, expected_window: str | None = None, fail_on_mismatch: bool = False, force: bool = False, require_control_lease: bool | None = None, control_lease_token: str | None = None, control_lease_owner: str | None = None, expected_hwnd: int | None = None) -> ToolResultEnvelope | tuple[dict[str, Any] | None, dict[str, Any]]:
    if not context.check_policy(tool, arguments):
        return _policy_denied(tool)
    lease_error = _check_lease(context, required=require_control_lease, token=control_lease_token, owner=control_lease_owner)
    if lease_error is not None:
        return _error(tool, "control_lease_required", lease=ControlLeaseManager.public_status(lease_error))
    if expected_hwnd is not None:
        if type(expected_hwnd) is not int or expected_hwnd <= 0:
            return _error(tool, "invalid_hwnd")
        if tool == "click" and (x is None or y is None):
            return _error(tool, "hwnd_requires_coordinates")
    preflight = context.backends.get("input_preflight")
    if tool != "key_up" and callable(preflight):
        try:
            preflight()
        except InputSecurityError as exc:
            return _envelope(tool, {"status": exc.status}, status="error", error=exc.status)
        except Exception:
            return _envelope(tool, {"status": "INPUT_SECURITY_STATE_UNKNOWN"}, status="error", error="INPUT_SECURITY_STATE_UNKNOWN")
    hit, decision = _guard_hit(context, x=x, y=y, expected_app=expected_app, expected_window=expected_window, fail_on_mismatch=fail_on_mismatch, force=force, expected_hwnd=expected_hwnd)
    if decision.get("prevented"):
        return _envelope(tool, {"status": "TARGET_MISMATCH", "hit": hit, "decision": decision}, status="policy_denied", error="target_mismatch")
    return hit, decision


def _sleep(context: ToolContext, seconds: float) -> None:
    sleeper = context.backends.get("sleep")
    sleep_fn = sleeper if callable(sleeper) else time.sleep
    lease = _lease(context)
    if lease.status().get("lease") is None:
        sleep_fn(max(0.0, seconds))
        return
    remaining = max(0.0, seconds)
    while remaining > 0:
        lease.check_expiry()
        delay = min(0.05, remaining)
        sleep_fn(delay)
        remaining -= delay
    lease.check_expiry()


def _action_engine(context: ToolContext) -> Any:
    """Return the injected VerifiedActionEngine, or ``None`` when absent."""
    return context.backends.get("action_engine")


def _server_action_owner() -> str | None:
    """Return the protected transport owner without creating an import cycle."""
    # Import lazily: server imports tool registration during app construction.
    # At delivery time this module is fully initialized.
    from winact_mcp.server import active_action_owner

    return active_action_owner()


def _held_input_owner(context: ToolContext) -> str:
    """Return the stable owner for a public held-input sequence.

    The server supplies a session owner when one is active.  Non-SSE callers
    keep a context-local owner so key_down/key_up remain paired across calls.
    """
    active_owner = _server_action_owner()
    if active_owner:
        return active_owner

    lease = _lease(context).status().get("lease")
    if lease and lease.get("input_owner"):
        return str(lease["input_owner"])

    owner = context.backends.get("_held_input_owner")
    if not isinstance(owner, str) or not owner:
        owner = "public-held-input"
        context.backends["_held_input_owner"] = owner
    return owner


_ENGINE_STATUS_ENVELOPE = {
    # engine ActionResult.status -> (envelope top-level status, error reason)
    "TARGET_MISMATCH": ("policy_denied", "target_mismatch"),
    "TARGET_NOT_READY": ("error", "target_not_ready"),
    "TOPOLOGY_CHANGED": ("error", "topology_changed"),
    "VERIFICATION_FAILED": ("error", "verification_failed"),
    "UNVERIFIED": ("unavailable", "verification_inconclusive"),
    "CLEANUP_INCOMPLETE": ("error", "cleanup_incomplete"),
}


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


def _execute_input_plan(
    context: ToolContext,
    plan: ActionPlan,
    deliver_fn: Callable[[Any, Any], Any],
) -> Any:
    """Run one input mutation through the injected verified-action lifecycle."""
    engine = _action_engine(context)
    if engine is None:
        return None
    return engine.execute(
        plan,
        deliver_fn=deliver_fn,
        before_fn=lambda: _capture_evidence(context, plan.verification_scope),
        after_fn=lambda: _capture_evidence(context, plan.verification_scope),
        backend_resolver=lambda name: _resolve_backend_by_name(context, name),
    )


def _engine_fields(result: Any) -> dict[str, Any]:
    return {
        "action_receipt": bounded_action_receipt(result),
        "evidence": result.evidence,
        "topology": result.resolved,
        "timing": result.timing,
    }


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


def _point_verification_scope(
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


def _input_action_options(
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


def _engine_error(tool: str, result: Any, *, hit: dict[str, Any] | None, decision: dict[str, Any]) -> ToolResultEnvelope:
    if result.status == "INPUT_BACKEND_ERROR":
        return _error(
            tool,
            "input_backend_error",
            detail=result.evidence.get("error"),
            held_inputs=result.held_after,
            cleanup=dict(result.cleanup),
            release_errors=list(result.release_errors),
            **_engine_fields(result),
        )
    if result.status == "TARGET_MISMATCH":
        hit = result.evidence.get("hit", hit)
        decision = result.evidence.get("decision", decision)
    envelope_status, error_reason = _ENGINE_STATUS_ENVELOPE.get(
        result.status, ("error", result.status.lower())
    )
    payload = {"status": result.status, "hit": hit, "target_decision": decision, **_engine_fields(result)}
    if result.status in {"VERIFICATION_FAILED", "UNVERIFIED"} and result.evidence.get("delivery_completed"):
        payload["next_step"] = "observe_before_retry"
    return _envelope(
        tool,
        payload,
        status=envelope_status,
        error=error_reason,
    )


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


def _deliver_counted(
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


def _check_bound_input_target(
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
    hit, decision = _guard_hit(
        context, x=x, y=y, expected_app=expected_app,
        expected_window=expected_window, fail_on_mismatch=fail_on_mismatch,
        force=force, expected_hwnd=hwnd,
    )
    if decision.get("prevented"):
        raise ActionTargetMismatchError(
            hit=hit, decision=decision, requested=aggregate["requested"],
            inserted=aggregate["inserted"], stage=stage,
        )


def _direct_target_mismatch(
    context: ToolContext, tool: str, error: ActionTargetMismatchError, owner: str
) -> ToolResultEnvelope:
    """Retain completed-prefix evidence and the same fail-closed cleanup receipt."""
    released = release_owner_unblocked(
        _registry(context), owner, lambda name: _resolve_backend_by_name(context, name)
    )
    cleanup = {
        "owner_scope": "action",
        "status": "partial" if released["errors"] else "ok",
        "attempted_count": released["attempted"],
        "released_count": len(released["released"]),
        "remaining_count": sum(released["remaining"]["counts"].values()),
    }
    result = ActionResult(
        status="TARGET_MISMATCH",
        evidence={
            "hit": error.hit,
            "decision": error.decision,
            "delivery_attempted": error.requested > 0,
            "delivery_completed": False,
            "delivery": {"requested": error.requested, "inserted": error.inserted,
                         "stage": error.stage},
        },
        held_after=released["remaining"], release_errors=released["errors"],
        timing={}, cleanup=cleanup,
    )
    return _engine_error(tool, result, hit=error.hit, decision=error.decision)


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
    """Deliver the sole drag event sequence used by generic and WoW tools."""
    validate_input_sequence(backend, button=button)
    aggregate = {"requested": 0, "inserted": 0}
    _deliver_counted(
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
    _deliver_counted(
        lambda: backend.mouse_down(button=button),
        requested=1,
        aggregate=aggregate,
        stage="drag",
    )
    steps = _drag_steps(start_x, start_y, end_x, end_y, duration, move_steps)
    for px, py, step_duration in steps:
        _deliver_counted(
            partial(backend.move_to, px, py, step_duration),
            requested=1,
            aggregate=aggregate,
            stage="drag",
        )
    if hold_after > 0:
        sleep_fn(float(hold_after))
    _deliver_counted(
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


def click(context: ToolContext, element_name: str | None = None, control_type: str | None = None, x: int | None = None, y: int | None = None, app_name: str | None = None, window_title: str | None = None, button: str = "left", clicks: int = 1, interval: float = 0.0, activate: bool = True, expected_app: str | None = None, expected_window: str | None = None, fail_on_mismatch: bool = False, force: bool = False, verify: bool | None = None, retries: int | None = None, retry_interval_ms: int | None = None, verify_region: dict[str, Any] | None = None, expect_region: dict[str, Any] | None = None, focus_settle_ms: int | None = None, post_settle_ms: int | None = None, diff_threshold: float | None = None, scene_threshold: float | None = None, foreground: bool = False, hwnd: int | None = None, profile: str | None = None, input_backend: str | None = None, verify_condition: dict[str, Any] | None = None, control_lease_token: str | None = None) -> ToolResultEnvelope:
    if element_name or control_type:
        return _error("click", "unsupported_selector")
    del app_name, window_title, activate, foreground, profile
    checked = _preflight(context, "click", {"x": x, "y": y, "button": button, "clicks": clicks, "force": force}, x=x, y=y, expected_app=expected_app, expected_window=expected_window, fail_on_mismatch=fail_on_mismatch, force=force, expected_hwnd=hwnd, control_lease_token=control_lease_token)
    if isinstance(checked, ToolResultEnvelope):
        return checked
    hit, decision = checked
    button_name = normalize_button(button)
    clicks_n = max(1, int(clicks))
    interval_n = max(0.0, float(interval))
    prepared = _validated_backend(context, "click", input_backend, button=button_name)
    if isinstance(prepared, ToolResultEnvelope):
        return prepared
    backend_name, backend = prepared
    registry = _registry(context)
    resolved_backend: dict[str, str] = {}

    def _deliver(resolved: Any, registry: Any) -> dict[str, Any] | None:
        resolved_backend["name"] = backend_name
        target_x = resolved.x if resolved is not None else x
        target_y = resolved.y if resolved is not None else y
        if hwnd is None:
            registry.mouse_down(button_name, backend_name)
            backend.click(target_x, target_y, clicks=clicks_n, interval=interval_n, button=button_name)
            registry.mouse_up(button_name, backend_name)
            return None

        aggregate = {"requested": 0, "inserted": 0}
        check_target = partial(
            _check_bound_input_target, context, hwnd=hwnd,
            x=target_x, y=target_y, expected_app=expected_app,
            expected_window=expected_window, fail_on_mismatch=fail_on_mismatch,
            force=force, aggregate=aggregate, stage="mouse",
        )
        for index in range(clicks_n):
            check_target()
            # Register only after the identity check, but before a potentially
            # partial native down/up pair. Successful pairs clear immediately.
            registry.mouse_down(button_name, backend_name)
            _deliver_counted(
                lambda: backend.click(target_x, target_y, clicks=1, interval=0.0, button=button_name),
                requested=2, aggregate=aggregate, stage="mouse",
            )
            registry.mouse_up(button_name, backend_name)
            if index + 1 < clicks_n and interval_n:
                _sleep(context, interval_n)
                check_target()
        return {"delivery": {**aggregate, "stage": "mouse"}}

    engine = _action_engine(context)
    # A coordinate-less click (x or y omitted -- "click wherever the cursor
    # already is") has no virtual_physical_px CoordinateRequest to build, so
    # it always keeps the direct-delivery path even when an engine is present.
    if engine is None:
        if hwnd is not None:
            checked = _preflight(context, "click", {"x": x, "y": y, "button": button, "clicks": clicks, "force": force}, x=x, y=y, expected_app=expected_app, expected_window=expected_window, fail_on_mismatch=fail_on_mismatch, force=force, expected_hwnd=hwnd, control_lease_token=control_lease_token)
            if isinstance(checked, ToolResultEnvelope):
                return checked
            hit, decision = checked
        action_owner = uuid.uuid4().hex
        if not _lease(context).track_owner(action_owner):
            return _error("click", "control_lease_required")
        owner_registry = registry.for_owner(action_owner)
        try:
            _deliver(None, owner_registry)
        except ActionTargetMismatchError as exc:
            return _direct_target_mismatch(context, "click", exc, action_owner)
        except Exception as exc:
            release_owner_unblocked(registry, action_owner, lambda name: _resolve_backend_by_name(context, name))
            return _error("click", "input_backend_error", detail=type(exc).__name__, held_inputs=registry.snapshot())
        return _envelope("click", {"status": "clicked", "x": x, "y": y, "button": button_name, "clicks": clicks_n, "input_backend": backend_name, "hit": hit, "target_decision": decision})

    # Engine-delegating path: click() becomes an ActionPlan builder and hands
    # delivery/verify/retry/cleanup to the injected VerifiedActionEngine (D-04).
    # The coordinate is expressed through the signed virtual-physical-pixel
    # contract (D-01) -- never ad-hoc arithmetic -- and the engine re-resolves
    # and revalidates topology itself before delivery (D-03).
    plan = ActionPlan(
        tool="click",
        coordinates=(
            CoordinateRequest(space="virtual_physical_px", x=int(x), y=int(y))
            if x is not None and y is not None
            else None
        ),
        expected_app=expected_app,
        expected_window=expected_window,
        expected_hwnd=hwnd,
        fail_on_mismatch=fail_on_mismatch,
        force=force,
        **_input_action_options(
            verify=verify,
            retries=retries,
            retry_interval_ms=retry_interval_ms,
            verify_region=verify_region,
            expect_region=expect_region,
            focus_settle_ms=focus_settle_ms,
            post_settle_ms=post_settle_ms,
            diff_threshold=diff_threshold,
            scene_threshold=scene_threshold,
            verify_condition=verify_condition,
            default_verification_scope=_point_verification_scope(x, y),
        ),
    )
    try:
        result = _execute_input_plan(context, plan, _deliver)
    except Exception as exc:
        return _error("click", "input_backend_error", detail=type(exc).__name__)

    optional_fields = _engine_fields(result)

    if result.status == "COMPLETED":
        backend_name = resolved_backend.get("name", "input")
        return _envelope("click", {"status": "clicked", "x": x, "y": y, "button": button_name, "clicks": clicks_n, "input_backend": backend_name, "hit": hit, "target_decision": decision, **optional_fields})
    return _engine_error("click", result, hit=hit, decision=decision)


def drag(context: ToolContext, start_x: int, start_y: int, end_x: int, end_y: int, app_name: str | None = None, window_title: str | None = None, button: str = "left", duration: float = 0.35, activate: bool = True, expected_app: str | None = None, expected_window: str | None = None, fail_on_mismatch: bool = False, dry_run: bool = False, hold_before: float = 0.15, hold_after: float = 0.10, move_steps: int = 0, verify: bool | None = None, retries: int | None = None, retry_interval_ms: int | None = None, verify_region: dict[str, Any] | None = None, expect_region: dict[str, Any] | None = None, focus_settle_ms: int | None = None, post_settle_ms: int | None = None, diff_threshold: float | None = None, scene_threshold: float | None = None, profile: str | None = None, input_backend: str | None = None, verify_condition: dict[str, Any] | None = None, control_lease_token: str | None = None) -> ToolResultEnvelope:
    del app_name, window_title, activate, profile
    checked = _preflight(context, "drag", {"start_x": start_x, "start_y": start_y, "end_x": end_x, "end_y": end_y, "button": button, "dry_run": dry_run}, x=start_x, y=start_y, expected_app=expected_app, expected_window=expected_window, fail_on_mismatch=fail_on_mismatch, force=False, control_lease_token=control_lease_token)
    if isinstance(checked, ToolResultEnvelope):
        return checked
    hit, decision = checked
    if dry_run:
        return _envelope("drag", {"status": "dry_run", "hit": hit, "target_decision": decision})
    button_name = normalize_button(button)
    prepared = _validated_backend(context, "drag", input_backend, button=button_name)
    if isinstance(prepared, ToolResultEnvelope):
        return prepared
    backend_name, backend = prepared
    engine = _action_engine(context)
    if engine is not None:
        planned_backend: dict[str, str] = {}

        def _deliver(_: Any, registry: Any) -> dict[str, Any]:
            name = backend_name
            planned_backend["name"] = name
            return shared_drag_delivery(
                backend=backend,
                registry=registry,
                backend_name=name,
                start_x=start_x,
                start_y=start_y,
                end_x=end_x,
                end_y=end_y,
                button=button_name,
                duration=duration,
                hold_before=hold_before,
                hold_after=hold_after,
                move_steps=move_steps,
                sleep_fn=lambda seconds: _sleep(context, seconds),
            )

        plan = ActionPlan(
            tool="drag",
            coordinates=CoordinateRequest(space="virtual_physical_px", x=int(start_x), y=int(start_y)),
            additional_coordinates=(
                CoordinateRequest(
                    space="virtual_physical_px", x=int(end_x), y=int(end_y)
                ),
            ),
            expected_app=expected_app,
            expected_window=expected_window,
            fail_on_mismatch=fail_on_mismatch,
            **_input_action_options(
                verify=verify,
                retries=retries,
                retry_interval_ms=retry_interval_ms,
                verify_region=verify_region,
                expect_region=expect_region,
                focus_settle_ms=focus_settle_ms,
                post_settle_ms=post_settle_ms,
                diff_threshold=diff_threshold,
                scene_threshold=scene_threshold,
                verify_condition=verify_condition,
                default_verification_scope=_point_verification_scope(end_x, end_y),
            ),
        )
        try:
            result = _execute_input_plan(context, plan, _deliver)
        except Exception as exc:
            return _error("drag", "input_backend_error", detail=type(exc).__name__)
        if result.status != "COMPLETED":
            return _engine_error("drag", result, hit=hit, decision=decision)
        return _envelope(
            "drag",
            {
                "status": "dragged",
                "start": {"x": int(start_x), "y": int(start_y)},
                "end": {"x": int(end_x), "y": int(end_y)},
                "button": button_name,
                "input_backend": planned_backend.get("name", "input"),
                "hit": hit,
                "target_decision": decision,
                **_engine_fields(result),
            },
        )
    registry = _registry(context)
    action_owner = uuid.uuid4().hex
    if not _lease(context).track_owner(action_owner):
        return _error("drag", "control_lease_required")
    try:
        released = shared_drag_delivery(
            backend=backend,
            registry=registry.for_owner(action_owner),
            backend_name=backend_name,
            start_x=start_x,
            start_y=start_y,
            end_x=end_x,
            end_y=end_y,
            button=button_name,
            duration=duration,
            hold_before=hold_before,
            hold_after=hold_after,
            move_steps=move_steps,
            sleep_fn=lambda seconds: _sleep(context, seconds),
        )
    except Exception as exc:
        # The shared primitive registers before down so ambiguous partial
        # delivery is always released by the same tracked state.
        release_owner_unblocked(registry, action_owner, lambda name: _resolve_backend_by_name(context, name))
        return _error("drag", "input_backend_error", detail=type(exc).__name__, held_inputs=registry.snapshot())
    return _envelope("drag", {"status": "dragged", "start": {"x": int(start_x), "y": int(start_y)}, "end": {"x": int(end_x), "y": int(end_y)}, "button": button_name, "input_backend": backend_name, "released": released, "hit": hit, "target_decision": decision})


def type_text(context: ToolContext, text: str, app_name: str | None = None, clear_first: bool = False, method: str = "unicode", verify: bool | None = None, retries: int | None = None, retry_interval_ms: int | None = None, verify_region: dict[str, Any] | None = None, post_settle_ms: int | None = None, diff_threshold: float | None = None, foreground: bool = False, hwnd: int | None = None, expected_app: str | None = None, expected_window: str | None = None, fail_on_mismatch: bool = False, force: bool = False, profile: str | None = None, input_backend: str | None = None, verify_condition: dict[str, Any] | None = None, control_lease_token: str | None = None) -> ToolResultEnvelope:
    del app_name, method, foreground, profile
    body = str(text)
    if len(body) > int(context.config.get("max_type_text_chars", _MAX_TEXT_CHARS)):
        return _error("type_text", "text_too_large", length=len(body))
    checked = _preflight(context, "type_text", {"text_length": len(body), "clear_first": clear_first}, expected_app=expected_app, expected_window=expected_window, fail_on_mismatch=fail_on_mismatch, force=force, expected_hwnd=hwnd, control_lease_token=control_lease_token)
    if isinstance(checked, ToolResultEnvelope):
        return checked
    hit, decision = checked
    prepared = _validated_backend(
        context, "type_text", input_backend,
        keys=("ctrl", "a", "delete") if clear_first else (),
    )
    if isinstance(prepared, ToolResultEnvelope):
        return prepared
    backend_name, backend = prepared
    check_target = partial(
        _check_bound_input_target, context, hwnd=hwnd,
        expected_app=expected_app, expected_window=expected_window,
        fail_on_mismatch=fail_on_mismatch, force=force,
    )
    engine = _action_engine(context)
    if engine is not None:
        planned_backend: dict[str, str] = {}
        child_actions: list[dict[str, Any]] = []
        action_options = _input_action_options(
            verify=verify,
            retries=retries,
            retry_interval_ms=retry_interval_ms,
            verify_region=verify_region,
            post_settle_ms=post_settle_ms,
            diff_threshold=diff_threshold,
            verify_condition=verify_condition,
        )

        def _deliver(_: Any, registry: Any) -> dict[str, Any]:
            name = backend_name
            planned_backend["name"] = name
            aggregate = {"requested": 0, "inserted": 0}
            if getattr(backend, "unicode_available", True) is False:
                raise ActionDeliveryError(
                    "BACKEND_UNAVAILABLE",
                    requested=0,
                    inserted=0,
                    stage="unicode",
                )
            if clear_first:
                check_target(aggregate=aggregate, stage="key")
                for key in ("ctrl", "a"):
                    registry.key_down(key, name)
                _deliver_counted(
                    lambda: backend.hotkey("ctrl", "a"),
                    requested=4,
                    aggregate=aggregate,
                    stage="unicode",
                )
                for key in ("ctrl", "a"):
                    registry.key_up(key, name)
                child_actions.append({"stage": "clear_select", "status": "delivered"})
                check_target(aggregate=aggregate, stage="key")
                registry.key_down("delete", name)
                _deliver_counted(
                    lambda: backend.key_down("delete"),
                    requested=1,
                    aggregate=aggregate,
                    stage="unicode",
                )
                _deliver_counted(
                    lambda: backend.key_up("delete"),
                    requested=1,
                    aggregate=aggregate,
                    stage="unicode",
                )
                registry.key_up("delete", name)
                child_actions.append({"stage": "clear_delete", "status": "delivered"})
            check_target(aggregate=aggregate, stage="unicode")
            _deliver_counted(
                lambda: backend.type_text(body),
                requested=len(body.encode("utf-16-le", "surrogatepass")),
                aggregate=aggregate,
                stage="unicode",
            )
            child_actions.append({"stage": "unicode", "status": "delivered", "length": len(body)})
            if not action_options["verification_enabled"]:
                _sleep(context, int(action_options["post_settle_ms"]) / 1000.0)
            return {"delivery": {**aggregate, "stage": "unicode"}}

        plan = ActionPlan(
            tool="type_text",
            expected_app=expected_app,
            expected_window=expected_window,
            expected_hwnd=hwnd,
            fail_on_mismatch=fail_on_mismatch,
            force=force,
            **action_options,
        )
        try:
            result = _execute_input_plan(context, plan, _deliver)
        except Exception as exc:
            return _error("type_text", "input_backend_error", detail=type(exc).__name__)
        if result.status != "COMPLETED":
            return _engine_error("type_text", result, hit=hit, decision=decision)
        return _envelope(
            "type_text",
            {
                "status": "typed",
                "length": len(body),
                "clear_first": bool(clear_first),
                "input_backend": planned_backend.get("name", "input"),
                "child_actions": child_actions,
                "hit": hit,
                "target_decision": decision,
                **_engine_fields(result),
            },
        )
    if hwnd is not None:
        checked = _preflight(context, "type_text", {"text_length": len(body), "clear_first": clear_first}, expected_app=expected_app, expected_window=expected_window, fail_on_mismatch=fail_on_mismatch, force=force, expected_hwnd=hwnd, control_lease_token=control_lease_token)
        if isinstance(checked, ToolResultEnvelope):
            return checked
        hit, decision = checked
    registry = _registry(context)
    action_owner = uuid.uuid4().hex
    if not _lease(context).track_owner(action_owner):
        return _error("type_text", "control_lease_required")
    owner_registry = registry.for_owner(action_owner)
    aggregate = {"requested": 0, "inserted": 0}
    try:
        if getattr(backend, "unicode_available", True) is False:
            raise ActionDeliveryError("BACKEND_UNAVAILABLE", requested=0, inserted=0, stage="unicode")
        if clear_first:
            check_target(aggregate=aggregate, stage="key")
            for key in ("ctrl", "a"):
                owner_registry.key_down(key, backend_name)
            _deliver_counted(
                lambda: backend.hotkey("ctrl", "a"),
                requested=4, aggregate=aggregate, stage="unicode",
            )
            for key in ("ctrl", "a"):
                owner_registry.key_up(key, backend_name)
            check_target(aggregate=aggregate, stage="key")
            owner_registry.key_down("delete", backend_name)
            _deliver_counted(
                lambda: backend.key_down("delete"),
                requested=1, aggregate=aggregate, stage="unicode",
            )
            _deliver_counted(
                lambda: backend.key_up("delete"),
                requested=1, aggregate=aggregate, stage="unicode",
            )
            owner_registry.key_up("delete", backend_name)
        check_target(aggregate=aggregate, stage="unicode")
        _deliver_counted(
            lambda: backend.type_text(body),
            requested=len(body.encode("utf-16-le", "surrogatepass")),
            aggregate=aggregate, stage="unicode",
        )
    except ActionTargetMismatchError as exc:
        return _direct_target_mismatch(context, "type_text", exc, action_owner)
    except Exception as exc:
        release_owner_unblocked(registry, action_owner, lambda name: _resolve_backend_by_name(context, name))
        detail = exc.error_type if isinstance(exc, ActionBackendError) else type(exc).__name__
        return _error("type_text", "input_backend_error", detail=detail, held_inputs=registry.snapshot())
    return _envelope("type_text", {"status": "typed", "length": len(body), "clear_first": bool(clear_first), "input_backend": backend_name, "hit": hit, "target_decision": decision})


def hotkey(context: ToolContext, keys: list[str], verify: bool | None = None, retries: int | None = None, retry_interval_ms: int | None = None, verify_region: dict[str, Any] | None = None, post_settle_ms: int | None = None, diff_threshold: float | None = None, expected_app: str | None = None, expected_window: str | None = None, fail_on_mismatch: bool = False, force: bool = False, profile: str | None = None, input_backend: str | None = None, control_lease_token: str | None = None) -> ToolResultEnvelope:
    del profile
    normalized = [normalize_key(key) for key in keys]
    if not normalized:
        return _error("hotkey", "empty_keys")
    checked = _preflight(context, "hotkey", {"keys": normalized}, expected_app=expected_app, expected_window=expected_window, fail_on_mismatch=fail_on_mismatch, force=force, control_lease_token=control_lease_token)
    if isinstance(checked, ToolResultEnvelope):
        return checked
    hit, decision = checked
    prepared = _validated_backend(context, "hotkey", input_backend, keys=normalized)
    if isinstance(prepared, ToolResultEnvelope):
        return prepared
    backend_name, backend = prepared
    engine = _action_engine(context)
    if engine is not None:
        planned_backend: dict[str, str] = {}

        def _deliver(_: Any, registry: Any) -> None:
            name = backend_name
            planned_backend["name"] = name
            for key in normalized:
                registry.key_down(key, name)
            backend.hotkey(*normalized)
            for key in normalized:
                registry.key_up(key, name)

        plan = ActionPlan(
            tool="hotkey",
            expected_app=expected_app,
            expected_window=expected_window,
            fail_on_mismatch=fail_on_mismatch,
            force=force,
            **_input_action_options(
                verify=verify,
                retries=retries,
                retry_interval_ms=retry_interval_ms,
                verify_region=verify_region,
                post_settle_ms=post_settle_ms,
                diff_threshold=diff_threshold,
            ),
        )
        try:
            result = _execute_input_plan(context, plan, _deliver)
        except Exception as exc:
            return _error("hotkey", "input_backend_error", detail=type(exc).__name__)
        if result.status != "COMPLETED":
            return _engine_error("hotkey", result, hit=hit, decision=decision)
        return _envelope("hotkey", {"status": "hotkey", "keys": normalized, "input_backend": planned_backend.get("name", "input"), "hit": hit, "target_decision": decision, **_engine_fields(result)})
    registry = _registry(context)
    action_owner = uuid.uuid4().hex
    if not _lease(context).track_owner(action_owner):
        return _error("hotkey", "control_lease_required")
    owner_registry = registry.for_owner(action_owner)
    try:
        # Register every key as held before the combined-SendInput hotkey
        # delivery and only clear afterwards: SendInputBackend._send() can
        # raise on partial delivery, so a failure here must leave
        # HeldInputRegistry entries behind for recovery, mirroring
        # drag()/tap() (CR-02).
        for key in normalized:
            owner_registry.key_down(key, backend_name)
        backend.hotkey(*normalized)
        for key in normalized:
            owner_registry.key_up(key, backend_name)
    except Exception as exc:
        release_owner_unblocked(registry, action_owner, lambda name: _resolve_backend_by_name(context, name))
        return _error("hotkey", "input_backend_error", detail=type(exc).__name__, held_inputs=registry.snapshot())
    return _envelope("hotkey", {"status": "hotkey", "keys": normalized, "input_backend": backend_name, "hit": hit, "target_decision": decision})


def scroll(context: ToolContext, x: int, y: int, clicks: int = 3, direction: str = "down", expected_app: str | None = None, expected_window: str | None = None, fail_on_mismatch: bool = False, force: bool = False, profile: str | None = None, input_backend: str | None = None, control_lease_token: str | None = None) -> ToolResultEnvelope:
    del profile
    checked = _preflight(context, "scroll", {"x": x, "y": y, "clicks": clicks, "direction": direction}, x=x, y=y, expected_app=expected_app, expected_window=expected_window, fail_on_mismatch=fail_on_mismatch, force=force, control_lease_token=control_lease_token)
    if isinstance(checked, ToolResultEnvelope):
        return checked
    hit, decision = checked
    amount = abs(int(clicks)) * (1 if str(direction).lower() == "up" else -1)
    engine = _action_engine(context)
    if engine is not None:
        planned_backend: dict[str, str] = {}

        def _deliver(resolved: Any, _: Any) -> None:
            name, backend = _resolve_backend(context, input_backend)
            planned_backend["name"] = name
            backend.scroll(amount, resolved.x, resolved.y)

        plan = ActionPlan(tool="scroll", coordinates=CoordinateRequest(space="virtual_physical_px", x=int(x), y=int(y)), expected_app=expected_app, expected_window=expected_window, fail_on_mismatch=fail_on_mismatch, force=force, verification_enabled=False, max_retries=0, idempotent=False)
        try:
            result = _execute_input_plan(context, plan, _deliver)
        except Exception as exc:
            return _error("scroll", "input_backend_error", detail=type(exc).__name__)
        if result.status != "COMPLETED":
            return _engine_error("scroll", result, hit=hit, decision=decision)
        return _envelope("scroll", {"status": "scrolled", "x": int(x), "y": int(y), "amount": amount, "direction": direction, "input_backend": planned_backend.get("name", "input"), "hit": hit, "target_decision": decision, **_engine_fields(result)})
    try:
        backend_name, backend = _resolve_backend(context, input_backend)
        backend.scroll(amount, int(x), int(y))
    except Exception as exc:
        return _error("scroll", "input_backend_error", detail=type(exc).__name__)
    return _envelope("scroll", {"status": "scrolled", "x": int(x), "y": int(y), "amount": amount, "direction": direction, "input_backend": backend_name, "hit": hit, "target_decision": decision})


def key_down(context: ToolContext, key: str, expected_app: str | None = None, expected_window: str | None = None, fail_on_mismatch: bool = False, force: bool = False, profile: str | None = None, input_backend: str | None = None, require_control_lease: bool | None = None, control_lease_token: str | None = None, control_lease_owner: str | None = None) -> ToolResultEnvelope:
    del profile
    key_name = normalize_key(key)
    persistent_http = bool(context.backends.get("http_lease_holds")) and _server_action_owner() is None
    checked = _preflight(context, "key_down", {"key": key_name}, expected_app=expected_app, expected_window=expected_window, fail_on_mismatch=fail_on_mismatch, force=force, require_control_lease=persistent_http or require_control_lease, control_lease_token=control_lease_token, control_lease_owner=control_lease_owner)
    if isinstance(checked, ToolResultEnvelope):
        return checked
    hit, decision = checked
    prepared = _validated_backend(context, "key_down", input_backend, keys=(key_name,))
    if isinstance(prepared, ToolResultEnvelope):
        return prepared
    backend_name, backend = prepared
    engine = _action_engine(context)
    if engine is not None:
        planned_backend: dict[str, str] = {}
        held: dict[str, Any] = {}

        def _deliver(_: Any, registry: Any) -> None:
            name = backend_name
            planned_backend["name"] = name
            held.update(registry.key_down(key_name, name))
            backend.key_down(key_name)

        plan = ActionPlan(
            tool="key_down",
            expected_app=expected_app,
            expected_window=expected_window,
            fail_on_mismatch=fail_on_mismatch,
            force=force,
            verification_enabled=False,
            max_retries=0,
            idempotent=False,
            action_owner=_held_input_owner(context),
            preserve_held_input=True,
        )
        try:
            result = _execute_input_plan(context, plan, _deliver)
        except Exception as exc:
            return _error("key_down", "input_backend_error", detail=type(exc).__name__)
        if result.status != "COMPLETED":
            return _engine_error("key_down", result, hit=hit, decision=decision)
        return _envelope("key_down", {"status": "key_down", "key": key_name, "input_backend": planned_backend.get("name", "input"), "held": held, "hit": hit, "target_decision": decision, **_engine_fields(result)})
    registry = _registry(context)
    try:
        owner = _held_input_owner(context)
        if not _lease(context).track_owner(owner):
            return _error("key_down", "control_lease_required")
        held = registry.key_down(key_name, backend_name, owner=None if owner == "public-held-input" else owner)
        backend.key_down(key_name)
    except Exception as exc:
        return _error("key_down", "input_backend_error", detail=type(exc).__name__, held_inputs=registry.snapshot())
    return _envelope("key_down", {"status": "key_down", "key": key_name, "input_backend": backend_name, "held": held, "hit": hit, "target_decision": decision})


def key_up(context: ToolContext, key: str, expected_app: str | None = None, expected_window: str | None = None, fail_on_mismatch: bool = False, force: bool = False, profile: str | None = None, input_backend: str | None = None) -> ToolResultEnvelope:
    del profile
    key_name = normalize_key(key)
    hit, warning = _guard_hit(context, x=None, y=None, expected_app=expected_app, expected_window=expected_window, fail_on_mismatch=fail_on_mismatch, force=force)
    registry = _registry(context)
    engine = _action_engine(context)
    if engine is not None:
        try:
            backend_name, backend = _resolve_backend(context, input_backend)
        except Exception as exc:
            # Releasing input is a safety operation and remains a compatible
            # best-effort no-op when input delivery is disabled. Keep any
            # tracked entry because no OS-level release was proven.
            return _envelope(
                "key_up",
                {
                    "status": "release_attempted",
                    "key": key_name,
                    "released": [],
                    "hit": hit,
                    "target_warning": warning,
                    "release_errors": [{"error": type(exc).__name__}],
                    "held_inputs": registry.snapshot(
                        owner=_held_input_owner(context)
                    ),
                },
            )
        planned_backend: dict[str, str] = {"name": backend_name}
        released: dict[str, Any] = {}

        def _deliver(_: Any, owner_registry: Any) -> None:
            backend.key_up(key_name)
            released.update(
                {
                    "kind": "key",
                    "key": key_name,
                    "backend": backend_name,
                    "released": True,
                    "was_tracked": owner_registry.key_up(key_name, backend_name),
                }
            )

        plan = ActionPlan(
            tool="key_up",
            expected_app=expected_app,
            expected_window=expected_window,
            fail_on_mismatch=fail_on_mismatch,
            force=force,
            verification_enabled=False,
            max_retries=0,
            idempotent=False,
            action_owner=_held_input_owner(context),
        )
        try:
            result = _execute_input_plan(context, plan, _deliver)
        except Exception as exc:
            return _error("key_up", "input_backend_error", detail=type(exc).__name__)
        if result.status != "COMPLETED":
            return _engine_error("key_up", result, hit=hit, decision=warning)
        return _envelope("key_up", {"status": "key_up", "key": key_name, "input_backend": planned_backend.get("name", "input"), "released": released, "hit": hit, "target_warning": warning, **_engine_fields(result)})
    try:
        backend_name, backend = _resolve_backend(context, input_backend)
        owner = _held_input_owner(context)
        released = release_key_unblocked(backend, registry, key_name, backend_name, target_warning=warning if warning.get("mismatch") else None, owner=None if owner == "public-held-input" else owner)
        payload: dict[str, Any] = {"status": "key_up", "key": key_name, "input_backend": backend_name, "released": released, "hit": hit, "target_warning": warning}
        return _envelope("key_up", payload)
    except Exception as exc:
        # Do NOT clear the registry here: we cannot prove the OS-level key-up
        # succeeded, so the held-input record must survive (Pitfall 4), matching
        # release_key_unblocked/release_all_unblocked semantics everywhere else.
        payload = {"status": "release_attempted", "key": key_name, "released": [], "hit": hit, "target_warning": warning, "release_errors": [{"error": type(exc).__name__}], "held_inputs": registry.snapshot()}
        return _envelope("key_up", payload)


def tap(context: ToolContext, key: str, duration_ms: int = 0, expected_app: str | None = None, expected_window: str | None = None, fail_on_mismatch: bool = False, force: bool = False, profile: str | None = None, input_backend: str | None = None, control_lease_token: str | None = None) -> ToolResultEnvelope:
    del profile
    key_name = normalize_key(key)
    duration = max(0, int(duration_ms))
    checked = _preflight(context, "tap", {"key": key_name, "duration_ms": duration}, expected_app=expected_app, expected_window=expected_window, fail_on_mismatch=fail_on_mismatch, force=force, control_lease_token=control_lease_token)
    if isinstance(checked, ToolResultEnvelope):
        return checked
    hit, decision = checked
    prepared = _validated_backend(context, "tap", input_backend, keys=(key_name,))
    if isinstance(prepared, ToolResultEnvelope):
        return prepared
    backend_name, backend = prepared
    engine = _action_engine(context)
    if engine is not None:
        planned_backend: dict[str, str] = {}
        released: dict[str, Any] = {}

        def _deliver(_: Any, registry: Any) -> None:
            name = backend_name
            planned_backend["name"] = name
            registry.key_down(key_name, name)
            backend.key_down(key_name)
            if duration:
                _sleep(context, duration / 1000.0)
            backend.key_up(key_name)
            registry.key_up(key_name, name)
            released.update({"kind": "key", "key": key_name, "backend": name, "released": True})

        plan = ActionPlan(tool="tap", expected_app=expected_app, expected_window=expected_window, fail_on_mismatch=fail_on_mismatch, force=force, verification_enabled=False, max_retries=0, idempotent=False)
        try:
            result = _execute_input_plan(context, plan, _deliver)
        except Exception as exc:
            return _error("tap", "input_backend_error", detail=type(exc).__name__)
        if result.status != "COMPLETED":
            return _engine_error("tap", result, hit=hit, decision=decision)
        return _envelope("tap", {"status": "tap", "key": key_name, "duration_ms": duration, "input_backend": planned_backend.get("name", "input"), "released": released, "hit": hit, "target_decision": decision, **_engine_fields(result)})
    registry = _registry(context)
    action_owner = uuid.uuid4().hex
    if not _lease(context).track_owner(action_owner):
        return _error("tap", "control_lease_required")
    try:
        registry.key_down(key_name, backend_name, owner=action_owner)
        backend.key_down(key_name)
        if duration:
            _sleep(context, duration / 1000.0)
        released = release_key_unblocked(backend, registry, key_name, backend_name, owner=action_owner)
    except Exception as exc:
        release_owner_unblocked(registry, action_owner, lambda name: _resolve_backend_by_name(context, name))
        return _error("tap", "input_backend_error", detail=type(exc).__name__, held_inputs=registry.snapshot())
    return _envelope("tap", {"status": "tap", "key": key_name, "duration_ms": duration, "input_backend": backend_name, "released": released, "hit": hit, "target_decision": decision})


def mouse_move_relative(context: ToolContext, dx: int, dy: int, expected_app: str | None = None, expected_window: str | None = None, fail_on_mismatch: bool = False, force: bool = False, profile: str | None = None, input_backend: str | None = None, control_lease_token: str | None = None) -> ToolResultEnvelope:
    del profile
    checked = _preflight(context, "mouse_move_relative", {"dx": dx, "dy": dy}, expected_app=expected_app, expected_window=expected_window, fail_on_mismatch=fail_on_mismatch, force=force, control_lease_token=control_lease_token)
    if isinstance(checked, ToolResultEnvelope):
        return checked
    hit, decision = checked
    engine = _action_engine(context)
    if engine is not None:
        planned_backend: dict[str, str] = {}

        def _deliver(_: Any, __: Any) -> None:
            name, backend = _resolve_backend(context, input_backend)
            planned_backend["name"] = name
            backend.move_rel(int(dx), int(dy), 0.0)

        plan = ActionPlan(tool="mouse_move_relative", expected_app=expected_app, expected_window=expected_window, fail_on_mismatch=fail_on_mismatch, force=force, verification_enabled=False, max_retries=0, idempotent=False)
        try:
            result = _execute_input_plan(context, plan, _deliver)
        except Exception as exc:
            return _error("mouse_move_relative", "input_backend_error", detail=type(exc).__name__)
        if result.status != "COMPLETED":
            return _engine_error("mouse_move_relative", result, hit=hit, decision=decision)
        return _envelope("mouse_move_relative", {"status": "moved_relative", "dx": int(dx), "dy": int(dy), "input_backend": planned_backend.get("name", "input"), "hit": hit, "target_decision": decision, **_engine_fields(result)})
    try:
        backend_name, backend = _resolve_backend(context, input_backend)
        backend.move_rel(int(dx), int(dy), 0.0)
    except Exception as exc:
        return _error("mouse_move_relative", "input_backend_error", detail=type(exc).__name__)
    return _envelope("mouse_move_relative", {"status": "moved_relative", "dx": int(dx), "dy": int(dy), "input_backend": backend_name, "hit": hit, "target_decision": decision})


def input_status(context: ToolContext) -> ToolResultEnvelope:
    return _envelope("input_status", {"status": "ok", "held_inputs": _registry(context).snapshot(), "control_lease": ControlLeaseManager.public_status(_lease(context).status()), "input_backend_configured": any(key in context.backends for key in ("input", "input_backend", "input_backend_factory", "input_factory"))})


def stop_all_input(context: ToolContext, profile: str | None = None, input_backend: str | None = None, release_common: bool = True) -> ToolResultEnvelope:
    del profile
    registry = _registry(context)
    held_before = registry.snapshot()
    result = release_all_unblocked(registry, lambda name: _resolve_backend_by_name(context, input_backend or name))
    common_released: list[dict[str, Any]] = []
    common_errors: list[dict[str, str]] = []
    if release_common:
        try:
            backend_name, backend = _resolve_backend(context, input_backend)
        except Exception as exc:
            common_errors.append(
                {"kind": "backend", "name": "common", "error": type(exc).__name__}
            )
        else:
            for key in _COMMON_RELEASE_KEYS:
                try:
                    backend.key_up(key)
                    registry.key_up(key, backend_name)
                    common_released.append({"kind": "key", "key": key, "backend": backend_name})
                except Exception as exc:
                    common_errors.append({"kind": "key", "name": key, "error": type(exc).__name__})
            for button in _COMMON_RELEASE_BUTTONS:
                try:
                    backend.mouse_up(button=button)
                    registry.mouse_up(button, backend_name)
                    common_released.append({"kind": "button", "button": button, "backend": backend_name})
                except Exception as exc:
                    common_errors.append({"kind": "button", "name": button, "error": type(exc).__name__})
    errors = [*result.get("errors", []), *common_errors]
    payload = {"status": "released_with_errors" if errors else "released", "held_before": held_before, "held_after": registry.snapshot(), "release_common": bool(release_common), "released": result.get("released", []), "common_released": common_released, "release_errors": errors, "release_error_count": len(errors)}
    return _envelope("stop_all_input", payload)


def control_lease_acquire(context: ToolContext, owner: str = "agent", ttl_ms: int = _DEFAULT_LEASE_TTL_MS, force: bool = False) -> ToolResultEnvelope:
    if not context.check_policy("control_lease_acquire", {"owner": owner, "ttl_ms": ttl_ms, "force": force}):
        return _policy_denied("control_lease_acquire")
    result = _lease(context).acquire(owner=owner, ttl_ms=max(1, int(ttl_ms)), force=force)
    lease = result.get("lease") if result.get("acquired") else ControlLeaseManager.public_lease(result.get("lease"))
    return _envelope("control_lease_acquire", {"status": "acquired" if result.get("acquired") else "busy", "owner": owner, "force": bool(force), "lease": lease, "reason": result.get("reason")})


def control_lease_release(context: ToolContext, token: str | None = None, owner: str | None = None, force: bool = False) -> ToolResultEnvelope:
    if not context.check_policy("control_lease_release", {"owner": owner, "force": force}):
        return _policy_denied("control_lease_release")
    result = _lease(context).release(token=token, owner=owner, force=force)
    return _envelope("control_lease_release", {"status": "released" if result.get("released") else "not_released", "lease": ControlLeaseManager.public_lease(result.get("lease")), "reason": result.get("reason"), "force": bool(force)})


def control_lease_status(context: ToolContext) -> ToolResultEnvelope:
    return _envelope("control_lease_status", {"status": "ok", "control_lease": ControlLeaseManager.public_status(_lease(context).status())})


def _bind_context(
    context: ToolContext, func: Callable[..., ToolResultEnvelope]
) -> ToolHandler:
    """Bind injected context while preserving inspect.signature public params."""
    bound = bind_tool_handler(func, context)
    @wraps(bound)
    def guarded(*args: Any, **kwargs: Any) -> ToolResultEnvelope:
        with _lease(context).operation():
            return bound(*args, **kwargs)

    return cast(ToolHandler, guarded)


def tool_handlers(context: ToolContext) -> Mapping[str, ToolHandler]:
    """Return inspectable context-bound G005 input/control handlers."""
    return {"click": _bind_context(context, click), "drag": _bind_context(context, drag), "type_text": _bind_context(context, type_text), "hotkey": _bind_context(context, hotkey), "scroll": _bind_context(context, scroll), "key_down": _bind_context(context, key_down), "key_up": _bind_context(context, key_up), "tap": _bind_context(context, tap), "mouse_move_relative": _bind_context(context, mouse_move_relative), "input_status": _bind_context(context, input_status), "stop_all_input": _bind_context(context, stop_all_input), "control_lease_acquire": _bind_context(context, control_lease_acquire), "control_lease_release": _bind_context(context, control_lease_release), "control_lease_status": _bind_context(context, control_lease_status)}


__all__ = ["click", "control_lease_acquire", "control_lease_release", "control_lease_status", "drag", "hotkey", "input_status", "key_down", "key_up", "mouse_move_relative", "scroll", "stop_all_input", "tap", "tool_handlers", "type_text"]
