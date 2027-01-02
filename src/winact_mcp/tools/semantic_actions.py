"""Lease-guarded actions on retained elements in the local semantic UIA worker."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from pydantic import Field, StrictBool, StrictInt, StrictStr

from winact_mcp.backends.semantic_process import SemanticProcess
from winact_mcp.core import input_service as inputs
from winact_mcp.core.action_engine import ActionPlan, CaptureObservation, InputSecurityError
from winact_mcp.core.semantic_uia import MAX_VALUE
from winact_mcp.policy import policy_refusal
from winact_mcp.schemas import ResultStatus, ToolResultEnvelope
from winact_mcp.state.uia_refs import StaleReference

from .context import ToolContext
from .contracts import ToolHandler

_StatePattern = Literal["fill", "select", "toggle"]
_Pattern = Literal["invoke", "fill", "select", "toggle"]
_StateValue = str | bool | None
_VERIFY_MS = 1_000
_MAX_WAIT_MS = 5_000
_POLL_MS = 50
_REQUEST_SECONDS = 2.0
_Hwnd = Annotated[StrictInt, Field(gt=0, lt=2**64, description="Exact foreground window handle.")]
_Pid = Annotated[StrictInt, Field(gt=0, lt=2**32, description="Expected process_id of that window.")]
_WaitMs = Annotated[StrictInt, Field(ge=1, le=_MAX_WAIT_MS)]
_WORKER_ERRORS = frozenset({
    "stale_uia_ref", "invalid_uia_request", "uia_unavailable", "focus_changed",
    "protected_element", "element_disabled", "pattern_unsupported", "element_read_only",
    "toggle_indeterminate", "dispatch_unknown",
})
_ENGINE_ERRORS = frozenset({
    "TARGET_MISMATCH", "CONTROL_LEASE_EXPIRED", "TOPOLOGY_CHANGED", "TOPOLOGY_UNAVAILABLE",
    "SECURE_DESKTOP_UNAVAILABLE", "INPUT_SECURITY_STATE_UNKNOWN", "INPUT_INTEGRITY_MISMATCH",
    "CLEANUP_INCOMPLETE",
})


class _Refusal(Exception):
    """A bounded error safe to report without a provider exception or its arguments."""


@dataclass(frozen=True, slots=True)
class _Check:
    ref: str
    pattern: _Pattern
    value: _StateValue = None

    def valid(self) -> bool:
        if not isinstance(self.ref, str) or not 1 <= len(self.ref) <= 128:
            return False
        match self.pattern:
            case "fill":
                return isinstance(self.value, str) and len(self.value) <= MAX_VALUE
            case "toggle":
                return type(self.value) is bool
            case "select":
                return self.value is None or self.value is True
            case "invoke":
                return self.value is None
        return False


def _valid_target(hwnd: int, pid: int) -> bool:
    return type(hwnd) is int and 0 < hwnd < 2**64 and type(pid) is int and 0 < pid < 2**32


def _result(
    tool: str, error: str | None = None, *, dispatched: bool | None = False,
    observed: bool | None = None, verified: bool = False,
    observation_error: str | None = None,
) -> ToolResultEnvelope:
    status: ResultStatus = "ok" if error is None else "unavailable" if error in {
        "uia_unavailable", "action_engine_unavailable", "topology_unavailable",
    } else "error"
    data = {
        "status": error.upper() if error else "COMPLETED",
        "ok": error is None,
        "dispatched": dispatched,
        "observed_satisfied": observed,
        "verified": verified,
    }
    if observation_error is not None:
        data["observation_error"] = observation_error
    return ToolResultEnvelope(status=status, tool=tool, text=error or "Semantic UIA state verified",
                              data=data, error=error)


def tool_handlers(context: ToolContext) -> dict[str, ToolHandler]:
    # The observation extension and actions must share the same process generation.
    if "semantic_uia" not in context.backends:
        context.backends["semantic_uia"] = SemanticProcess()
    worker = context.backends["semantic_uia"]

    def request(
        operation: Literal["inspect", "mutate"], hwnd: int, pid: int, state: _Check,
        timeout: float = _REQUEST_SECONDS,
    ) -> tuple[bool, bool]:
        malformed = "dispatch_unknown" if operation == "mutate" else "uia_unavailable"
        try:
            reply = worker.request(operation, {
                "hwnd": hwnd, "pid": pid, "ref": state.ref, "pattern": state.pattern, "value": state.value,
            }, timeout=timeout)
        except StaleReference:
            raise _Refusal("stale_uia_ref") from None
        except Exception:
            raise _Refusal(malformed) from None
        if type(reply) is dict:
            if reply.get("ok") is False:
                code = reply.get("error")
                if type(code) is str and code in _WORKER_ERRORS:
                    raise _Refusal(code)
            if reply.get("ok") is True:
                satisfied, dispatched = reply.get("satisfied"), reply.get("dispatched")
                if type(satisfied) is bool and type(dispatched) is bool:
                    if operation == "inspect" and not dispatched:
                        return satisfied, False
                    if operation == "mutate" and dispatched != satisfied and (
                        dispatched or state.pattern != "invoke"
                    ):
                        return satisfied, dispatched
        raise _Refusal(malformed)

    def mutate(
        tool: str, hwnd: int, pid: int, action: _Check, token: str, post: _Check | None,
    ) -> ToolResultEnvelope:
        if not _valid_target(hwnd, pid) or not action.valid() or (post is not None and not post.valid()):
            return _result(tool, "invalid_uia_request")
        if context.policy is None or not context.check_policy(tool, {"hwnd": hwnd, "pid": pid}):
            return policy_refusal(tool, "policy_denied")
        engine = inputs.action_engine(context)
        if engine is None:
            return _result(tool, "action_engine_unavailable")
        manager = inputs.lease(context)

        def authorize() -> None:
            if not manager.validate(token=token).get("ok"):
                raise _Refusal("control_lease_required")
            if manager.recovery_pending():
                raise _Refusal("manual_recovery_required")
            lease_target = manager.target()
            if lease_target is not None and lease_target != (hwnd, pid):
                raise _Refusal("target_mismatch")
            hit, decision = inputs.guard_hit(context, expected_hwnd=hwnd, fail_on_mismatch=True)
            window = (hit or {}).get("root_window") or (hit or {}).get("window") or {}
            if (decision.get("prevented") or window.get("hwnd") != hwnd
                    or window.get("process_id", window.get("pid")) != pid):
                raise _Refusal("target_mismatch")

        failure = None
        observation_error = None
        dispatched: bool | None = False
        baseline: bool | None = None
        observed: bool | None = None
        observation_deadline = 0.0

        def before() -> CaptureObservation:
            nonlocal failure, baseline
            try:
                ready = request("inspect", hwnd, pid, action)[0]
                if post is not None:
                    baseline = ready if post is action else request("inspect", hwnd, pid, post)[0]
                return CaptureObservation(value=baseline, evidence={"available": baseline is not None})
            except _Refusal as exc:
                failure = str(exc)
                raise

        def deliver(_resolved: Any, _held: Any) -> None:
            nonlocal failure, dispatched, observation_deadline
            try:
                inputs.check_input_security(context)
                authorize()
                remaining = manager.remaining_ms() / 1_000
                if remaining <= 0:
                    raise _Refusal("control_lease_required")
            except (InputSecurityError, _Refusal) as exc:
                failure = str(exc).lower()
                raise
            try:
                _, dispatched = request("mutate", hwnd, pid, action, min(remaining, _REQUEST_SECONDS))
            except _Refusal as exc:
                failure = str(exc)
                if failure != "dispatch_unknown":
                    raise
                # A lost reply cannot prove non-delivery. Read back but never replay.
                dispatched = None
            observation_deadline = time.monotonic() + _VERIFY_MS / 1_000

        def after() -> CaptureObservation:
            nonlocal observation_error, observed
            if post is None:
                return CaptureObservation(value=None, evidence={"available": False})
            try:
                remaining = observation_deadline - time.monotonic()
                if remaining <= 0:
                    raise _Refusal("verification_timeout")
                observed = request("inspect", hwnd, pid, post, remaining)[0]
                if time.monotonic() >= observation_deadline:
                    raise _Refusal("verification_timeout")
                if action.pattern == "invoke" and baseline is True:
                    # A condition that was true before invoke cannot prove its effect.
                    raise _Refusal("postcondition_already_satisfied")
                return CaptureObservation(value=observed, evidence={"available": True})
            except _Refusal as exc:
                observation_error = str(exc)
                raise

        plan = ActionPlan(tool=tool, expected_hwnd=hwnd, fail_on_mismatch=True,
                          verification={"kind": "semantic_state"},
                          verification_timeout_ms=_VERIFY_MS if post is not None else 0,
                          verification_poll_interval_ms=_POLL_MS, idempotent=False, max_retries=0)
        with manager.operation():
            try:
                authorize()
            except _Refusal as exc:
                return _result(tool, str(exc))
            result = engine.execute(plan, deliver_fn=deliver, before_fn=before, after_fn=after,
                                    backend_resolver=lambda _: None)

        if failure is not None:
            error = failure
        elif result.status == "COMPLETED":
            error = None
        elif result.status in _ENGINE_ERRORS:
            error = result.status.lower()
        elif result.status in {"UNVERIFIED", "VERIFICATION_FAILED"}:
            error = "unverified"
        else:
            error = "action_backend_error"
        return _result(tool, error, dispatched=dispatched, observed=observed,
                       verified=error is None, observation_error=observation_error)

    def ui_invoke(
        hwnd: _Hwnd, pid: _Pid, ref: StrictStr, control_lease_token: StrictStr,
        postcondition: dict[str, Any] | None = None,
    ) -> ToolResultEnvelope:
        """Invoke a retained element once. To verify, provide a separate {ref, pattern, value?} state check."""
        post = None
        if postcondition is not None:
            if (not isinstance(postcondition, dict) or postcondition.keys() - {"ref", "pattern", "value"}
                    or not isinstance(postcondition.get("ref"), str)
                    or postcondition.get("pattern") not in ("fill", "select", "toggle")):
                return _result("ui_invoke", "invalid_uia_request")
            post = _Check(postcondition["ref"], postcondition["pattern"], postcondition.get("value"))
        return mutate("ui_invoke", hwnd, pid, _Check(ref, "invoke"), control_lease_token, post)

    def ui_fill(
        hwnd: _Hwnd, pid: _Pid, ref: StrictStr, value: StrictStr, control_lease_token: StrictStr,
    ) -> ToolResultEnvelope:
        """Set an exact ValuePattern string and read it back privately. Never types a keyboard fallback."""
        state = _Check(ref, "fill", value)
        return mutate("ui_fill", hwnd, pid, state, control_lease_token, state)

    def ui_select(hwnd: _Hwnd, pid: _Pid, ref: StrictStr, control_lease_token: StrictStr) -> ToolResultEnvelope:
        """Ensure a retained SelectionItem is selected, without reselecting an already selected item."""
        state = _Check(ref, "select")
        return mutate("ui_select", hwnd, pid, state, control_lease_token, state)

    def ui_toggle(
        hwnd: _Hwnd, pid: _Pid, ref: StrictStr, value: StrictBool, control_lease_token: StrictStr,
    ) -> ToolResultEnvelope:
        """Ensure a retained two-state TogglePattern control is on (true) or off (false)."""
        state = _Check(ref, "toggle", value)
        return mutate("ui_toggle", hwnd, pid, state, control_lease_token, state)

    def ui_wait(
        hwnd: _Hwnd, pid: _Pid, ref: StrictStr, pattern: _StatePattern, value: StrictStr | StrictBool | None = None,
        timeout_ms: _WaitMs = _VERIFY_MS,
    ) -> ToolResultEnvelope:
        """Wait read-only for an exact Value, selected SelectionItem, or desired Toggle state (1–5000 ms)."""
        state = _Check(ref, pattern, value)
        if (not _valid_target(hwnd, pid) or pattern not in ("fill", "select", "toggle") or not state.valid()
                or type(timeout_ms) is not int or not 1 <= timeout_ms <= _MAX_WAIT_MS):
            return _result("ui_wait", "invalid_uia_request")
        if context.policy is None or not context.check_policy("ui_wait", {"hwnd": hwnd, "pid": pid}):
            return policy_refusal("ui_wait", "policy_denied")
        deadline = time.monotonic() + timeout_ms / 1_000
        observed = None
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                observed, _ = request("inspect", hwnd, pid, state, remaining)
            except _Refusal as exc:
                return _result("ui_wait", str(exc), observed=observed)
            remaining = deadline - time.monotonic()
            if observed and remaining > 0:
                return _result("ui_wait", observed=True, verified=True)
            if remaining > 0:
                time.sleep(min(remaining, _POLL_MS / 1_000))
        return _result("ui_wait", "wait_timeout", observed=observed)

    return {"ui_invoke": ui_invoke, "ui_fill": ui_fill, "ui_select": ui_select,
            "ui_toggle": ui_toggle, "ui_wait": ui_wait}
