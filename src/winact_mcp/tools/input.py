"""Input and control tool handlers over the shared input service."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from functools import partial, wraps
import inspect
from threading import Event
from typing import Annotated, Any, cast
import uuid

from anyio import CancelScope
from pydantic import BeforeValidator, Field, StrictBool, StrictInt

from winact_mcp.core import input_service as inputs
from winact_mcp.core.action_engine import (
    ActionBackendError,
    ActionDeliveryError,
    ActionPlan,
    ActionResult,
    ActionTargetMismatchError,
    bounded_action_receipt,
)
from winact_mcp.core.display_topology import CoordinateRequest
from winact_mcp.core.input_service import input_error, input_result
from winact_mcp.core.operation_cancel import operation_cancelled
from winact_mcp.policy import policy_refusal
from winact_mcp.schemas import ToolResultEnvelope
from winact_mcp.state.control_state import ControlLeaseExpiredError, ControlLeaseManager
from winact_mcp.state.input_state import normalize_button, normalize_key, release_key_unblocked

from .context import ToolContext
from .contracts import ToolHandler, bind_tool_handler

_DEFAULT_LEASE_TTL_MS = 30_000
_DEFAULT_QUEUE_TTL_MS = 30_000
_MAX_TEXT_CHARS = 200_000
_MAX_TAP_MS = 60_000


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

    lease = inputs.lease(context).status().get("lease")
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


def _engine_fields(result: Any) -> dict[str, Any]:
    return {
        "action_receipt": bounded_action_receipt(result),
        "evidence": result.evidence,
        "topology": result.resolved,
        "timing": result.timing,
    }


def _engine_error(tool: str, result: Any, *, hit: dict[str, Any] | None, decision: dict[str, Any]) -> ToolResultEnvelope:
    if result.status == "INPUT_BACKEND_ERROR":
        return input_error(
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
    return input_result(
        tool,
        payload,
        status=envelope_status,
        error=error_reason,
    )


def _direct_target_mismatch(
    context: ToolContext, tool: str, error: ActionTargetMismatchError, owner: str
) -> ToolResultEnvelope:
    """Retain completed-prefix evidence and the same fail-closed cleanup receipt."""
    released = inputs.release_owner(context, owner)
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


def click(context: ToolContext, element_name: str | None = None, control_type: str | None = None, x: int | None = None, y: int | None = None, app_name: str | None = None, window_title: str | None = None, button: str = "left", clicks: int = 1, interval: float = 0.0, activate: bool = True, expected_app: str | None = None, expected_window: str | None = None, fail_on_mismatch: bool = False, force: bool = False, verify: bool | None = None, retries: int | None = None, retry_interval_ms: int | None = None, verify_region: dict[str, Any] | None = None, expect_region: dict[str, Any] | None = None, focus_settle_ms: int | None = None, post_settle_ms: int | None = None, diff_threshold: float | None = None, scene_threshold: float | None = None, foreground: bool = False, hwnd: int | None = None, profile: str | None = None, input_backend: str | None = None, verify_condition: dict[str, Any] | None = None, control_lease_token: str | None = None) -> ToolResultEnvelope:
    if element_name or control_type:
        return input_error("click", "unsupported_selector")
    del app_name, window_title, activate, foreground, profile
    checked = inputs.preflight(context, "click", {"x": x, "y": y, "button": button, "clicks": clicks, "force": force}, x=x, y=y, expected_app=expected_app, expected_window=expected_window, fail_on_mismatch=fail_on_mismatch, force=force, expected_hwnd=hwnd, control_lease_token=control_lease_token)
    if isinstance(checked, ToolResultEnvelope):
        return checked
    hit, decision = checked
    button_name = normalize_button(button)
    clicks_n = max(1, int(clicks))
    interval_n = max(0.0, float(interval))
    prepared = inputs.validated_backend(context, "click", input_backend, button=button_name)
    if isinstance(prepared, ToolResultEnvelope):
        return prepared
    backend_name, backend = prepared
    registry = inputs.registry(context)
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
            inputs.check_bound_input_target, context, hwnd=hwnd,
            x=target_x, y=target_y, expected_app=expected_app,
            expected_window=expected_window, fail_on_mismatch=fail_on_mismatch,
            force=force, aggregate=aggregate, stage="mouse",
        )
        for index in range(clicks_n):
            check_target()
            # Register only after the identity check, but before a potentially
            # partial native down/up pair. Successful pairs clear immediately.
            registry.mouse_down(button_name, backend_name)
            inputs.deliver_counted(
                lambda: backend.click(target_x, target_y, clicks=1, interval=0.0, button=button_name),
                requested=2, aggregate=aggregate, stage="mouse",
            )
            registry.mouse_up(button_name, backend_name)
            if index + 1 < clicks_n and interval_n:
                inputs.sleep(context, interval_n)
                check_target()
        return {"delivery": {**aggregate, "stage": "mouse"}}

    engine = inputs.action_engine(context)
    if engine is None:
        if hwnd is not None:
            checked = inputs.preflight(context, "click", {"x": x, "y": y, "button": button, "clicks": clicks, "force": force}, x=x, y=y, expected_app=expected_app, expected_window=expected_window, fail_on_mismatch=fail_on_mismatch, force=force, expected_hwnd=hwnd, control_lease_token=control_lease_token)
            if isinstance(checked, ToolResultEnvelope):
                return checked
            hit, decision = checked
        action_owner = uuid.uuid4().hex
        if not inputs.lease(context).track_owner(action_owner):
            return input_error("click", "control_lease_required")
        owner_registry = registry.for_owner(action_owner)
        try:
            _deliver(None, owner_registry)
        except ActionTargetMismatchError as exc:
            return _direct_target_mismatch(context, "click", exc, action_owner)
        except Exception as exc:
            inputs.release_owner(context, action_owner)
            return input_error("click", "input_backend_error", detail=type(exc).__name__, held_inputs=registry.snapshot())
        return input_result("click", {"status": "clicked", "x": x, "y": y, "button": button_name, "clicks": clicks_n, "input_backend": backend_name, "hit": hit, "target_decision": decision})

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
        **inputs.input_action_options(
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
            default_verification_scope=inputs.point_verification_scope(x, y),
        ),
    )
    try:
        result = inputs.execute_input_plan(context, plan, _deliver)
    except Exception as exc:
        return input_error("click", "input_backend_error", detail=type(exc).__name__)

    optional_fields = _engine_fields(result)

    if result.status == "COMPLETED":
        backend_name = resolved_backend.get("name", "input")
        return input_result("click", {"status": "clicked", "x": x, "y": y, "button": button_name, "clicks": clicks_n, "input_backend": backend_name, "hit": hit, "target_decision": decision, **optional_fields})
    return _engine_error("click", result, hit=hit, decision=decision)


def drag(context: ToolContext, start_x: int, start_y: int, end_x: int, end_y: int, app_name: str | None = None, window_title: str | None = None, button: str = "left", duration: float = 0.35, activate: bool = True, expected_app: str | None = None, expected_window: str | None = None, fail_on_mismatch: bool = False, dry_run: bool = False, hold_before: float = 0.15, hold_after: float = 0.10, move_steps: int = 0, verify: bool | None = None, retries: int | None = None, retry_interval_ms: int | None = None, verify_region: dict[str, Any] | None = None, expect_region: dict[str, Any] | None = None, focus_settle_ms: int | None = None, post_settle_ms: int | None = None, diff_threshold: float | None = None, scene_threshold: float | None = None, profile: str | None = None, input_backend: str | None = None, verify_condition: dict[str, Any] | None = None, control_lease_token: str | None = None) -> ToolResultEnvelope:
    del app_name, window_title, activate, profile
    checked = inputs.preflight(context, "drag", {"start_x": start_x, "start_y": start_y, "end_x": end_x, "end_y": end_y, "button": button, "dry_run": dry_run}, x=start_x, y=start_y, expected_app=expected_app, expected_window=expected_window, fail_on_mismatch=fail_on_mismatch, force=False, control_lease_token=control_lease_token)
    if isinstance(checked, ToolResultEnvelope):
        return checked
    hit, decision = checked
    if dry_run:
        return input_result("drag", {"status": "dry_run", "hit": hit, "target_decision": decision})
    button_name = normalize_button(button)
    prepared = inputs.validated_backend(context, "drag", input_backend, button=button_name)
    if isinstance(prepared, ToolResultEnvelope):
        return prepared
    backend_name, backend = prepared
    try:
        result, released = inputs.execute_drag(
            context, "drag", backend_name, backend,
            start_x=start_x, start_y=start_y, end_x=end_x, end_y=end_y,
            button=button_name, duration=duration, hold_before=hold_before,
            hold_after=hold_after, move_steps=move_steps,
            expected_app=expected_app, expected_window=expected_window,
            fail_on_mismatch=fail_on_mismatch, force=False,
            verify=verify, retries=retries, retry_interval_ms=retry_interval_ms,
            verify_region=verify_region, expect_region=expect_region,
            focus_settle_ms=focus_settle_ms, post_settle_ms=post_settle_ms,
            diff_threshold=diff_threshold, scene_threshold=scene_threshold,
            verify_condition=verify_condition,
        )
    except ControlLeaseExpiredError:
        return input_error("drag", "control_lease_required")
    except Exception as exc:
        return input_error("drag", "input_backend_error", detail=type(exc).__name__,
                           held_inputs=inputs.registry(context).snapshot())
    if result is not None and result.status != "COMPLETED":
        return _engine_error("drag", result, hit=hit, decision=decision)
    return input_result("drag", {
        "status": "dragged",
        "start": {"x": int(start_x), "y": int(start_y)},
        "end": {"x": int(end_x), "y": int(end_y)},
        "button": button_name,
        "input_backend": backend_name,
        "hit": hit,
        "target_decision": decision,
        **(_engine_fields(result) if result is not None else {"released": released}),
    })


def type_text(context: ToolContext, text: str, app_name: str | None = None, clear_first: bool = False, method: str = "unicode", verify: bool | None = None, retries: int | None = None, retry_interval_ms: int | None = None, verify_region: dict[str, Any] | None = None, post_settle_ms: int | None = None, diff_threshold: float | None = None, foreground: bool = False, hwnd: int | None = None, expected_app: str | None = None, expected_window: str | None = None, fail_on_mismatch: bool = False, force: bool = False, profile: str | None = None, input_backend: str | None = None, verify_condition: dict[str, Any] | None = None, control_lease_token: str | None = None) -> ToolResultEnvelope:
    del app_name, method, foreground, profile
    body = str(text)
    if len(body) > int(context.config.get("max_type_text_chars", _MAX_TEXT_CHARS)):
        return input_error("type_text", "text_too_large", length=len(body))
    checked = inputs.preflight(context, "type_text", {"text_length": len(body), "clear_first": clear_first}, expected_app=expected_app, expected_window=expected_window, fail_on_mismatch=fail_on_mismatch, force=force, expected_hwnd=hwnd, control_lease_token=control_lease_token)
    if isinstance(checked, ToolResultEnvelope):
        return checked
    hit, decision = checked
    prepared = inputs.validated_backend(
        context, "type_text", input_backend,
        keys=("ctrl", "a", "delete") if clear_first else (),
    )
    if isinstance(prepared, ToolResultEnvelope):
        return prepared
    backend_name, backend = prepared
    check_target = partial(
        inputs.check_bound_input_target, context, hwnd=hwnd,
        expected_app=expected_app, expected_window=expected_window,
        fail_on_mismatch=fail_on_mismatch, force=force,
    )
    engine = inputs.action_engine(context)
    if engine is not None:
        planned_backend: dict[str, str] = {}
        child_actions: list[dict[str, Any]] = []
        action_options = inputs.input_action_options(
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
                inputs.deliver_counted(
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
                inputs.deliver_counted(
                    lambda: backend.key_down("delete"),
                    requested=1,
                    aggregate=aggregate,
                    stage="unicode",
                )
                inputs.deliver_counted(
                    lambda: backend.key_up("delete"),
                    requested=1,
                    aggregate=aggregate,
                    stage="unicode",
                )
                registry.key_up("delete", name)
                child_actions.append({"stage": "clear_delete", "status": "delivered"})
            check_target(aggregate=aggregate, stage="unicode")
            inputs.deliver_counted(
                lambda: backend.type_text(body),
                requested=len(body.encode("utf-16-le", "surrogatepass")),
                aggregate=aggregate,
                stage="unicode",
            )
            child_actions.append({"stage": "unicode", "status": "delivered", "length": len(body)})
            if not action_options["verification_enabled"]:
                inputs.sleep(context, int(action_options["post_settle_ms"]) / 1000.0)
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
            result = inputs.execute_input_plan(context, plan, _deliver)
        except Exception as exc:
            return input_error("type_text", "input_backend_error", detail=type(exc).__name__)
        if result.status != "COMPLETED":
            return _engine_error("type_text", result, hit=hit, decision=decision)
        return input_result(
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
        checked = inputs.preflight(context, "type_text", {"text_length": len(body), "clear_first": clear_first}, expected_app=expected_app, expected_window=expected_window, fail_on_mismatch=fail_on_mismatch, force=force, expected_hwnd=hwnd, control_lease_token=control_lease_token)
        if isinstance(checked, ToolResultEnvelope):
            return checked
        hit, decision = checked
    registry = inputs.registry(context)
    action_owner = uuid.uuid4().hex
    if not inputs.lease(context).track_owner(action_owner):
        return input_error("type_text", "control_lease_required")
    owner_registry = registry.for_owner(action_owner)
    aggregate = {"requested": 0, "inserted": 0}
    try:
        if getattr(backend, "unicode_available", True) is False:
            raise ActionDeliveryError("BACKEND_UNAVAILABLE", requested=0, inserted=0, stage="unicode")
        if clear_first:
            check_target(aggregate=aggregate, stage="key")
            for key in ("ctrl", "a"):
                owner_registry.key_down(key, backend_name)
            inputs.deliver_counted(
                lambda: backend.hotkey("ctrl", "a"),
                requested=4, aggregate=aggregate, stage="unicode",
            )
            for key in ("ctrl", "a"):
                owner_registry.key_up(key, backend_name)
            check_target(aggregate=aggregate, stage="key")
            owner_registry.key_down("delete", backend_name)
            inputs.deliver_counted(
                lambda: backend.key_down("delete"),
                requested=1, aggregate=aggregate, stage="unicode",
            )
            inputs.deliver_counted(
                lambda: backend.key_up("delete"),
                requested=1, aggregate=aggregate, stage="unicode",
            )
            owner_registry.key_up("delete", backend_name)
        check_target(aggregate=aggregate, stage="unicode")
        inputs.deliver_counted(
            lambda: backend.type_text(body),
            requested=len(body.encode("utf-16-le", "surrogatepass")),
            aggregate=aggregate, stage="unicode",
        )
    except ActionTargetMismatchError as exc:
        return _direct_target_mismatch(context, "type_text", exc, action_owner)
    except Exception as exc:
        inputs.release_owner(context, action_owner)
        detail = exc.error_type if isinstance(exc, ActionBackendError) else type(exc).__name__
        return input_error("type_text", "input_backend_error", detail=detail, held_inputs=registry.snapshot())
    return input_result("type_text", {"status": "typed", "length": len(body), "clear_first": bool(clear_first), "input_backend": backend_name, "hit": hit, "target_decision": decision})


def hotkey(context: ToolContext, keys: list[str], verify: bool | None = None, retries: int | None = None, retry_interval_ms: int | None = None, verify_region: dict[str, Any] | None = None, post_settle_ms: int | None = None, diff_threshold: float | None = None, expected_app: str | None = None, expected_window: str | None = None, fail_on_mismatch: bool = False, force: bool = False, profile: str | None = None, input_backend: str | None = None, control_lease_token: str | None = None) -> ToolResultEnvelope:
    del profile
    normalized = [normalize_key(key) for key in keys]
    if not normalized:
        return input_error("hotkey", "empty_keys")
    checked = inputs.preflight(context, "hotkey", {"keys": normalized}, expected_app=expected_app, expected_window=expected_window, fail_on_mismatch=fail_on_mismatch, force=force, control_lease_token=control_lease_token)
    if isinstance(checked, ToolResultEnvelope):
        return checked
    hit, decision = checked
    prepared = inputs.validated_backend(context, "hotkey", input_backend, keys=normalized)
    if isinstance(prepared, ToolResultEnvelope):
        return prepared
    backend_name, backend = prepared
    engine = inputs.action_engine(context)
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
            **inputs.input_action_options(
                verify=verify,
                retries=retries,
                retry_interval_ms=retry_interval_ms,
                verify_region=verify_region,
                post_settle_ms=post_settle_ms,
                diff_threshold=diff_threshold,
            ),
        )
        try:
            result = inputs.execute_input_plan(context, plan, _deliver)
        except Exception as exc:
            return input_error("hotkey", "input_backend_error", detail=type(exc).__name__)
        if result.status != "COMPLETED":
            return _engine_error("hotkey", result, hit=hit, decision=decision)
        return input_result("hotkey", {"status": "hotkey", "keys": normalized, "input_backend": planned_backend.get("name", "input"), "hit": hit, "target_decision": decision, **_engine_fields(result)})
    registry = inputs.registry(context)
    action_owner = uuid.uuid4().hex
    if not inputs.lease(context).track_owner(action_owner):
        return input_error("hotkey", "control_lease_required")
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
        inputs.release_owner(context, action_owner)
        return input_error("hotkey", "input_backend_error", detail=type(exc).__name__, held_inputs=registry.snapshot())
    return input_result("hotkey", {"status": "hotkey", "keys": normalized, "input_backend": backend_name, "hit": hit, "target_decision": decision})


def scroll(context: ToolContext, x: int, y: int, clicks: int = 3, direction: str = "down", expected_app: str | None = None, expected_window: str | None = None, fail_on_mismatch: bool = False, force: bool = False, profile: str | None = None, input_backend: str | None = None, control_lease_token: str | None = None) -> ToolResultEnvelope:
    del profile
    checked = inputs.preflight(context, "scroll", {"x": x, "y": y, "clicks": clicks, "direction": direction}, x=x, y=y, expected_app=expected_app, expected_window=expected_window, fail_on_mismatch=fail_on_mismatch, force=force, control_lease_token=control_lease_token)
    if isinstance(checked, ToolResultEnvelope):
        return checked
    hit, decision = checked
    amount = abs(int(clicks)) * (1 if str(direction).lower() == "up" else -1)
    engine = inputs.action_engine(context)
    if engine is not None:
        planned_backend: dict[str, str] = {}

        def _deliver(resolved: Any, _: Any) -> None:
            name, backend = inputs.resolve_backend(context, input_backend)
            planned_backend["name"] = name
            backend.scroll(amount, resolved.x, resolved.y)

        plan = ActionPlan(tool="scroll", coordinates=CoordinateRequest(space="virtual_physical_px", x=int(x), y=int(y)), expected_app=expected_app, expected_window=expected_window, fail_on_mismatch=fail_on_mismatch, force=force, verification_enabled=False, max_retries=0, idempotent=False)
        try:
            result = inputs.execute_input_plan(context, plan, _deliver)
        except Exception as exc:
            return input_error("scroll", "input_backend_error", detail=type(exc).__name__)
        if result.status != "COMPLETED":
            return _engine_error("scroll", result, hit=hit, decision=decision)
        return input_result("scroll", {"status": "scrolled", "x": int(x), "y": int(y), "amount": amount, "direction": direction, "input_backend": planned_backend.get("name", "input"), "hit": hit, "target_decision": decision, **_engine_fields(result)})
    try:
        backend_name, backend = inputs.resolve_backend(context, input_backend)
        backend.scroll(amount, int(x), int(y))
    except Exception as exc:
        return input_error("scroll", "input_backend_error", detail=type(exc).__name__)
    return input_result("scroll", {"status": "scrolled", "x": int(x), "y": int(y), "amount": amount, "direction": direction, "input_backend": backend_name, "hit": hit, "target_decision": decision})


def key_down(context: ToolContext, key: str, expected_app: str | None = None, expected_window: str | None = None, fail_on_mismatch: bool = False, force: bool = False, profile: str | None = None, input_backend: str | None = None, require_control_lease: bool | None = None, control_lease_token: str | None = None, control_lease_owner: str | None = None) -> ToolResultEnvelope:
    del profile
    key_name = normalize_key(key)
    persistent_http = bool(context.backends.get("http_lease_holds")) and _server_action_owner() is None
    checked = inputs.preflight(context, "key_down", {"key": key_name}, expected_app=expected_app, expected_window=expected_window, fail_on_mismatch=fail_on_mismatch, force=force, require_control_lease=persistent_http or require_control_lease, control_lease_token=control_lease_token, control_lease_owner=control_lease_owner)
    if isinstance(checked, ToolResultEnvelope):
        return checked
    hit, decision = checked
    prepared = inputs.validated_backend(context, "key_down", input_backend, keys=(key_name,))
    if isinstance(prepared, ToolResultEnvelope):
        return prepared
    backend_name, backend = prepared
    engine = inputs.action_engine(context)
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
            result = inputs.execute_input_plan(context, plan, _deliver)
        except Exception as exc:
            return input_error("key_down", "input_backend_error", detail=type(exc).__name__)
        if result.status != "COMPLETED":
            return _engine_error("key_down", result, hit=hit, decision=decision)
        return input_result("key_down", {"status": "key_down", "key": key_name, "input_backend": planned_backend.get("name", "input"), "held": held, "hit": hit, "target_decision": decision, **_engine_fields(result)})
    registry = inputs.registry(context)
    try:
        owner = _held_input_owner(context)
        if not inputs.lease(context).track_owner(owner):
            return input_error("key_down", "control_lease_required")
        held = registry.key_down(key_name, backend_name, owner=None if owner == "public-held-input" else owner)
        backend.key_down(key_name)
    except Exception as exc:
        return input_error("key_down", "input_backend_error", detail=type(exc).__name__, held_inputs=registry.snapshot())
    return input_result("key_down", {"status": "key_down", "key": key_name, "input_backend": backend_name, "held": held, "hit": hit, "target_decision": decision})


def key_up(context: ToolContext, key: str, expected_app: str | None = None, expected_window: str | None = None, fail_on_mismatch: bool = False, force: bool = False, profile: str | None = None, input_backend: str | None = None) -> ToolResultEnvelope:
    del profile
    key_name = normalize_key(key)
    hit, warning = inputs.guard_hit(context, x=None, y=None, expected_app=expected_app, expected_window=expected_window, fail_on_mismatch=fail_on_mismatch, force=force)
    registry = inputs.registry(context)
    engine = inputs.action_engine(context)
    if engine is not None:
        try:
            backend_name, backend = inputs.resolve_backend(context, input_backend)
        except Exception as exc:
            # Releasing input is a safety operation and remains a compatible
            # best-effort no-op when input delivery is disabled. Keep any
            # tracked entry because no OS-level release was proven.
            return input_result(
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
            result = inputs.execute_input_plan(context, plan, _deliver)
        except Exception as exc:
            return input_error("key_up", "input_backend_error", detail=type(exc).__name__)
        if result.status != "COMPLETED":
            return _engine_error("key_up", result, hit=hit, decision=warning)
        return input_result("key_up", {"status": "key_up", "key": key_name, "input_backend": planned_backend.get("name", "input"), "released": released, "hit": hit, "target_warning": warning, **_engine_fields(result)})
    try:
        backend_name, backend = inputs.resolve_backend(context, input_backend)
        owner = _held_input_owner(context)
        released = release_key_unblocked(backend, registry, key_name, backend_name, target_warning=warning if warning.get("mismatch") else None, owner=None if owner == "public-held-input" else owner)
        payload: dict[str, Any] = {"status": "key_up", "key": key_name, "input_backend": backend_name, "released": released, "hit": hit, "target_warning": warning}
        return input_result("key_up", payload)
    except Exception as exc:
        # Do NOT clear the registry here: we cannot prove the OS-level key-up
        # succeeded, so the held-input record must survive (Pitfall 4), matching
        # release_key_unblocked/release_all_unblocked semantics everywhere else.
        payload = {"status": "release_attempted", "key": key_name, "released": [], "hit": hit, "target_warning": warning, "release_errors": [{"error": type(exc).__name__}], "held_inputs": registry.snapshot()}
        return input_result("key_up", payload)


def cancellable_tap(handler: ToolHandler) -> ToolHandler:
    """Keep the MCP disconnect listener responsive during a synchronous hold."""
    if inspect.iscoroutinefunction(handler):
        return handler

    @wraps(handler)
    async def run(*args: Any, **kwargs: Any) -> Any:
        cancelled = operation_cancelled.get() or Event()
        token = operation_cancelled.set(cancelled)
        try:
            # Copy the transport owner into the worker along with the stop signal.
            worker = asyncio.create_task(asyncio.to_thread(handler, *args, **kwargs))
            try:
                return await asyncio.shield(worker)
            except asyncio.CancelledError:
                cancelled.set()
                # Complete owner-scoped release before SSE's disconnect cleanup
                # looks for any failed releases still needing recovery.
                with CancelScope(shield=True):
                    await worker
                raise
        finally:
            operation_cancelled.reset(token)

    return run


def tap(context: ToolContext, key: str, duration_ms: int = 0, expected_app: str | None = None, expected_window: str | None = None, fail_on_mismatch: bool = False, force: bool = False, profile: str | None = None, input_backend: str | None = None, control_lease_token: str | None = None) -> ToolResultEnvelope:
    del profile
    key_name = normalize_key(key)
    if type(duration_ms) is not int or not 0 <= duration_ms <= _MAX_TAP_MS:
        return input_error("tap", "tap_duration_ms_out_of_bounds", max_duration_ms=_MAX_TAP_MS)
    checked = inputs.preflight(context, "tap", {"key": key_name, "duration_ms": duration_ms}, expected_app=expected_app, expected_window=expected_window, fail_on_mismatch=fail_on_mismatch, force=force, control_lease_token=control_lease_token)
    if isinstance(checked, ToolResultEnvelope):
        return checked
    hit, decision = checked
    prepared = inputs.validated_backend(context, "tap", input_backend, keys=(key_name,))
    if isinstance(prepared, ToolResultEnvelope):
        return prepared
    backend_name, backend = prepared
    registry = inputs.registry(context)
    if any(registry.snapshot()["counts"].values()):
        return input_error("tap", "held_input")

    hwnd = None
    if duration_ms:
        window = (hit or {}).get("root_window") or (hit or {}).get("window")
        hwnd = window.get("hwnd") if isinstance(window, Mapping) else None
        if type(hwnd) is not int or hwnd <= 0:
            return input_error("tap", "foreground_unavailable")
    owner = _server_action_owner() if duration_ms else None
    plan = ActionPlan(
        tool="tap", expected_app=expected_app, expected_window=expected_window,
        fail_on_mismatch=fail_on_mismatch, force=force, expected_hwnd=hwnd,
        verification_enabled=False, max_retries=0, idempotent=False, action_owner=owner,
    )

    def deliver(_: Any, scoped: Any) -> dict[str, Any]:
        return inputs.deliver_tap(
            context, plan, scoped, backend, backend_name, key_name, duration_ms,
            cancelled=operation_cancelled.get(),
        )

    fields: dict[str, Any] = {}
    released: dict[str, Any] = {"kind": "key", "key": key_name, "backend": backend_name, "released": True}
    if inputs.action_engine(context) is not None:
        try:
            result = inputs.execute_input_plan(context, plan, deliver)
        except Exception as exc:
            return input_error("tap", "input_backend_error", detail=type(exc).__name__)
        if result.status != "COMPLETED":
            return _engine_error("tap", result, hit=hit, decision=decision)
        fields = _engine_fields(result)
    else:
        owner = owner or uuid.uuid4().hex
        if not inputs.lease(context).track_owner(owner):
            return input_error("tap", "control_lease_required")
        try:
            delivered = deliver(None, registry.for_owner(owner))
        except ActionTargetMismatchError as exc:
            return _direct_target_mismatch(context, "tap", exc, owner)
        except BaseException as exc:
            cleanup = inputs.release_owner(context, owner)
            if not isinstance(exc, Exception):
                raise
            reason = "control_lease_expired" if isinstance(exc, ControlLeaseExpiredError) else "input_backend_error"
            return input_error(
                "tap", reason, detail=type(exc).__name__, held_inputs=cleanup["remaining"],
                release_errors=cleanup["errors"],
            )
        released["was_tracked"] = delivered["was_tracked"]
    return input_result("tap", {"status": "tap", "key": key_name, "duration_ms": duration_ms, "input_backend": backend_name, "released": released, "hit": hit, "target_decision": decision, **fields})


def mouse_move_relative(context: ToolContext, dx: int, dy: int, expected_app: str | None = None, expected_window: str | None = None, fail_on_mismatch: bool = False, force: bool = False, profile: str | None = None, input_backend: str | None = None, control_lease_token: str | None = None) -> ToolResultEnvelope:
    del profile
    checked = inputs.preflight(context, "mouse_move_relative", {"dx": dx, "dy": dy}, expected_app=expected_app, expected_window=expected_window, fail_on_mismatch=fail_on_mismatch, force=force, control_lease_token=control_lease_token)
    if isinstance(checked, ToolResultEnvelope):
        return checked
    hit, decision = checked
    engine = inputs.action_engine(context)
    if engine is not None:
        planned_backend: dict[str, str] = {}

        def _deliver(_: Any, __: Any) -> None:
            name, backend = inputs.resolve_backend(context, input_backend)
            planned_backend["name"] = name
            backend.move_rel(int(dx), int(dy), 0.0)

        plan = ActionPlan(tool="mouse_move_relative", expected_app=expected_app, expected_window=expected_window, fail_on_mismatch=fail_on_mismatch, force=force, verification_enabled=False, max_retries=0, idempotent=False)
        try:
            result = inputs.execute_input_plan(context, plan, _deliver)
        except Exception as exc:
            return input_error("mouse_move_relative", "input_backend_error", detail=type(exc).__name__)
        if result.status != "COMPLETED":
            return _engine_error("mouse_move_relative", result, hit=hit, decision=decision)
        return input_result("mouse_move_relative", {"status": "moved_relative", "dx": int(dx), "dy": int(dy), "input_backend": planned_backend.get("name", "input"), "hit": hit, "target_decision": decision, **_engine_fields(result)})
    try:
        backend_name, backend = inputs.resolve_backend(context, input_backend)
        backend.move_rel(int(dx), int(dy), 0.0)
    except Exception as exc:
        return input_error("mouse_move_relative", "input_backend_error", detail=type(exc).__name__)
    return input_result("mouse_move_relative", {"status": "moved_relative", "dx": int(dx), "dy": int(dy), "input_backend": backend_name, "hit": hit, "target_decision": decision})


def _control_status(manager: ControlLeaseManager) -> dict[str, Any]:
    public = manager.public_status(manager.status())
    pending = public.pop("recovery_pending")
    return {"control_lease": public, "recovery_pending": pending}


def input_status(context: ToolContext) -> ToolResultEnvelope:
    return input_result("input_status", {
        "status": "ok", "held_inputs": inputs.registry(context).snapshot(),
        **_control_status(inputs.lease(context)),
        "input_backend_configured": any(key in context.backends for key in
                                        ("input", "input_backend", "input_backend_factory", "input_factory")),
    })


def stop_all_input(context: ToolContext, profile: str | None = None, input_backend: str | None = None, release_common: bool = True) -> ToolResultEnvelope:
    del profile
    if (focus := context.backends.get("_focus_recovery")) is not None:
        focus.close()
    registry = inputs.registry(context)
    held_before = registry.snapshot()
    result = inputs.release_all(context, input_backend)
    common_released: list[dict[str, Any]] = []
    common_errors: list[dict[str, str]] = []
    if release_common:
        try:
            backend_name, backend = inputs.resolve_backend(context, input_backend)
        except Exception as exc:
            common_errors.append(
                {"kind": "backend", "name": "common", "error": type(exc).__name__}
            )
        else:
            inputs.release_common_inputs(backend, backend_name, registry, common_released, common_errors)
    errors = [*result.get("errors", []), *common_errors]
    payload = {"status": "released_with_errors" if errors else "released", "held_before": held_before, "held_after": registry.snapshot(), "release_common": bool(release_common), "released": result.get("released", []), "common_released": common_released, "release_errors": errors, "release_error_count": len(errors)}
    return input_result("stop_all_input", payload)


def _renewal_value(value: Any) -> Any:
    # FastMCP pre-parses the literal string "null" for optional arguments.
    # An explicit bad token must never become an acquire or force replacement.
    if value is None:
        raise ValueError("renew_token_required")
    return value


def _omit_renewal_default(schema: dict[str, Any]) -> None:
    # Omission is valid; null is not a value clients should fill in.
    schema.pop("default", None)


_RenewToken = Annotated[
    str | None, BeforeValidator(_renewal_value, json_schema_input_type=str),
    Field(json_schema_extra=_omit_renewal_default),
]


def control_lease_busy_guidance() -> str:
    return (
        "For window-bound control, call control_lease_acquire directly with enqueue=true, "
        "target_hwnd and target_pid from window_list or observe, and a bounded queue_ttl_ms. "
        "Keep the returned ticket private. Use claim_token in a separate call when control is free "
        "and your request is first; use cancel_token if you no longer need it. Stop at expires_at. "
        "Use control_lease_status only if you need a fresh view of control and queue depth; "
        "no status check is needed before enqueueing."
    )


def control_lease_acquire(
    context: ToolContext, owner: str = "agent", ttl_ms: int = _DEFAULT_LEASE_TTL_MS,
    force: bool = False, renew_token: _RenewToken = None,
    enqueue: Annotated[StrictBool, Field(description="Join the FIFO without acquiring or activating a window.")] = False,
    target_hwnd: Annotated[StrictInt | None, Field(gt=0, description="Observed target window handle; required with enqueue.")] = None,
    target_pid: Annotated[StrictInt | None, Field(gt=0, description="Observed target process ID; required with enqueue.")] = None,
    queue_ttl_ms: Annotated[StrictInt, Field(ge=1, le=300_000, description="Lifetime of this queued request in milliseconds. Polling does not extend it.")] = _DEFAULT_QUEUE_TTL_MS,
    claim_token: Annotated[_RenewToken, Field(description="Private queue ticket. Claim only at the head and when control is free.")] = None,
    cancel_token: Annotated[_RenewToken, Field(description="Private queue ticket to cancel. Does not release an acquired lease.")] = None,
    recovery_token: Annotated[_RenewToken, Field(description=(
        "Private previous lease token for a pending equipment move. After release/expiry this rotates the token "
        "without clearing the recovery barrier. Observe again under the new lease."
    ))] = None,
) -> ToolResultEnvelope:
    tool = "control_lease_acquire"
    claim = claim_token is not None
    cancel = cancel_token is not None
    queue_mode = enqueue or claim or cancel
    invalid = None
    if recovery_token is not None and (queue_mode or force or renew_token is not None):
        invalid = ("conflicting_recovery_options", "Use recovery_token alone, optionally with ttl_ms.")
    elif sum((enqueue, claim, cancel)) > 1:
        invalid = (
            "conflicting_queue_modes",
            "Choose one queue operation per call: enqueue, claim_token, or cancel_token.",
        )
    elif queue_mode and (force or renew_token is not None):
        invalid = (
            "queue_mode_conflicts_with_force_or_renewal",
            "Omit force and renew_token from queue calls. To renew an acquired lease, send its renew_token "
            "in a separate call without queue options.",
        )
    elif not enqueue and (target_hwnd is not None or target_pid is not None):
        invalid = (
            "target_requires_enqueue",
            "For a window-bound lease, send enqueue=true with target_hwnd and target_pid, then use only "
            "the returned ticket as claim_token in a separate call. If you already have a ticket, "
            "claim or cancel it without target fields. For an ordinary unbound lease, omit all queue options.",
        )
    elif not enqueue and queue_ttl_ms != _DEFAULT_QUEUE_TTL_MS:
        invalid = (
            "queue_ttl_requires_enqueue",
            "Set queue_ttl_ms only when sending enqueue=true. Omit it for claim, cancel, or ordinary acquire calls.",
        )
    elif enqueue and (not target_hwnd or not target_pid):
        invalid = (
            "enqueue_requires_target",
            "Send both target_hwnd and target_pid for the same observed window when enqueue=true.",
        )
    elif enqueue and target_hwnd == 0xFFFF:
        invalid = (
            "enqueue_target_is_broadcast",
            "Use a specific window handle and its process ID from window_list or observe, not a broadcast handle.",
        )
    if invalid is not None:
        invalid_reason, guidance = invalid
        error = "invalid_queue_options"
        return input_result(tool, {"status": "error", "error": error, "reason": invalid_reason,
                                   "guidance": guidance}, status="error", error=error)

    manager = inputs.lease(context)
    if queue_mode or recovery_token is not None:
        def allowed(label: str, ttl: int, target: tuple[int, int], mode: str) -> bool:
            return context.check_policy(tool, {
                "owner": label, "ttl_ms": ttl, "force": False, mode: True,
                "target_hwnd": target[0], "target_pid": target[1],
            })

        if recovery_token is not None:
            result = manager.reacquire_recovery(
                recovery_token, ttl_ms, lambda label, ttl, target: allowed(label, ttl, target, "recovery"),
                lambda: not any(inputs.registry(context).snapshot()["counts"].values()),
            )
        elif enqueue:
            assert target_hwnd is not None and target_pid is not None
            target = (target_hwnd, target_pid)
            if not allowed(owner, ttl_ms, target, "enqueue"):
                return policy_refusal(tool, "policy_denied")
            result = manager.enqueue(owner=owner, ttl_ms=ttl_ms, target=target, queue_ttl_ms=queue_ttl_ms)
        elif claim_token is not None:
            result = manager.claim_request(
                claim_token, lambda label, ttl, target: allowed(label, ttl, target, "claim"),
                lambda: not any(inputs.registry(context).snapshot()["counts"].values()),
            )
        else:
            assert cancel_token is not None
            result = manager.cancel_request(cancel_token)
        if result["status"] == "policy_denied":
            return policy_refusal(tool, "policy_denied")
        if result["status"] == "acquired":
            private = result["lease"]
            public = ControlLeaseManager.public_lease(private)
            assert public is not None
            result["lease"] = {**public, "token": private["token"]}
        return input_result(tool, result)

    with manager.operation():
        arguments: dict[str, Any] = {"owner": owner, "ttl_ms": ttl_ms, "force": force}
        if renew_token is not None:
            # Policy sees the lease being extended, never a caller's substitute label or token.
            arguments.update(owner=manager.current_owner(), renew=True)
        if not context.check_policy(tool, arguments):
            return policy_refusal(tool, "policy_denied")
        result = manager.acquire(owner=owner, ttl_ms=ttl_ms, force=force, renew_token=renew_token)
    lease = result.get("lease")
    if result.get("renewed"):
        status = "renewed"
    elif result.get("acquired"):
        status = "acquired"
    else:
        status = "busy"
        lease = ControlLeaseManager.public_lease(lease)
    reason = result.get("reason")
    payload = {"status": status, "owner": arguments["owner"], "force": bool(force),
               "lease": lease, "reason": reason}
    if reason == "busy" and not force and renew_token is None:
        payload.update(guidance=control_lease_busy_guidance(), queue={"depth": result["queue_depth"]})
    return input_result(tool, payload)


def control_lease_release(
    context: ToolContext, token: str | None = None, owner: str | None = None, force: bool = False,
    acknowledge_manual_recovery: Annotated[StrictBool, Field(
        description="After manually resolving an uncertain pickup, acknowledge with its original lease token. "
                    "Sends no input, does not release a lease, and does not verify an empty cursor.",
    )] = False,
    recovery_operation_id: Annotated[str | None, Field(
        pattern=r"^[0-9a-f]{32}$", description="Required to acknowledge a restored pending transfer.",
    )] = None,
) -> ToolResultEnvelope:
    tool = "control_lease_release"
    if not context.check_policy(tool, {"owner": owner, "force": force}):
        return policy_refusal(tool, "policy_denied")
    manager = inputs.lease(context)
    if acknowledge_manual_recovery:
        if force:
            return input_error(tool, "recovery_force_conflict")
        with manager.operation():
            if any(inputs.registry(context).snapshot()["counts"].values()):
                return input_error(tool, "held_input")
            acknowledged = manager.acknowledge_manual_recovery(token, operation_id=recovery_operation_id)
        return input_result(tool, {
            "status": "manual_recovery_acknowledged" if acknowledged else "not_acknowledged",
            "reason": None if acknowledged else "recovery_not_available",
        })
    if recovery_operation_id is not None:
        return input_error(tool, "recovery_acknowledgment_required")
    result = manager.release(token=token, owner=owner, force=force)
    return input_result("control_lease_release", {"status": "released" if result.get("released") else "not_released", "lease": ControlLeaseManager.public_lease(result.get("lease")), "reason": result.get("reason"), "force": bool(force)})


def control_lease_status(context: ToolContext) -> ToolResultEnvelope:
    manager = inputs.lease(context)
    return input_result("control_lease_status", {
        "status": "ok", **_control_status(manager), "queue": {"depth": manager.queue_depth()},
    })


def _bind_context(
    context: ToolContext, func: Callable[..., ToolResultEnvelope]
) -> ToolHandler:
    """Bind injected context while preserving inspect.signature public params."""
    bound = bind_tool_handler(func, context)
    @wraps(bound)
    def guarded(*args: Any, **kwargs: Any) -> ToolResultEnvelope:
        with inputs.lease(context).operation():
            return bound(*args, **kwargs)

    return cast(ToolHandler, guarded)


def tool_handlers(context: ToolContext) -> Mapping[str, ToolHandler]:
    """Return inspectable context-bound G005 input/control handlers."""
    return {"click": _bind_context(context, click), "drag": _bind_context(context, drag), "type_text": _bind_context(context, type_text), "hotkey": _bind_context(context, hotkey), "scroll": _bind_context(context, scroll), "key_down": _bind_context(context, key_down), "key_up": _bind_context(context, key_up), "tap": _bind_context(context, tap), "mouse_move_relative": _bind_context(context, mouse_move_relative), "input_status": _bind_context(context, input_status), "stop_all_input": _bind_context(context, stop_all_input), "control_lease_acquire": bind_tool_handler(control_lease_acquire, context), "control_lease_release": _bind_context(context, control_lease_release), "control_lease_status": _bind_context(context, control_lease_status)}


__all__ = ["click", "control_lease_acquire", "control_lease_release", "control_lease_status", "drag", "hotkey", "input_status", "key_down", "key_up", "mouse_move_relative", "scroll", "stop_all_input", "tap", "tool_handlers", "type_text"]
