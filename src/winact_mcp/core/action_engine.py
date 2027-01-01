"""Pure guarded-action primitives.

The live server supplies platform adapters to :class:`TargetGuard`; this module
contains no GUI imports and is safe to use on every supported Python platform.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Callable

from winact_mcp.core.verification import ActionTimer, should_retry
from winact_mcp.core.display_topology import DisplayTopologyUnavailable
from winact_mcp.state.input_state import release_owner_unblocked
from winact_mcp.state.control_state import ControlLeaseExpiredError


_SAFE_INTEGRITY_BANDS = frozenset(
    {"low", "medium", "high", "system", "unknown", "unavailable"}
)
_INTEGRITY_RANKS = {"low": 0, "medium": 1, "high": 2, "system": 3}


INPUT_SECURITY_STATUSES = frozenset({
    "SECURE_DESKTOP_UNAVAILABLE", "INPUT_SECURITY_STATE_UNKNOWN", "INPUT_INTEGRITY_MISMATCH",
})


class InputSecurityError(PermissionError):
    """A fail-closed input refusal with a bounded, non-sensitive public status."""

    def __init__(self, status: str) -> None:
        if status not in INPUT_SECURITY_STATUSES:
            raise ValueError("unknown input security status")
        self.status = status
        super().__init__(status)


class ActionDeliveryError(RuntimeError):
    """A count-aware expected input-delivery outcome with safe receipt evidence."""

    def __init__(
        self,
        status: str,
        *,
        requested: int,
        inserted: int,
        stage: str,
        integrity: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(str(status))
        self.status = str(status)
        self.requested = max(0, int(requested))
        self.inserted = max(0, int(inserted))
        self.stage = str(stage).strip().lower() or "input"
        self.integrity = dict(integrity or {})


class ActionTargetMismatchError(ActionDeliveryError):
    """Stop a compound action after its target changed, keeping reported counts."""

    def __init__(
        self,
        *,
        hit: dict[str, Any] | None,
        decision: dict[str, Any],
        requested: int = 0,
        inserted: int = 0,
        stage: str = "input",
    ) -> None:
        super().__init__(
            "TARGET_MISMATCH", requested=requested, inserted=inserted, stage=stage,
        )
        self.inserted = min(self.inserted, self.requested)
        self.stage = self.stage[:64]
        self.hit = dict(hit) if hit is not None else None
        self.decision = dict(decision)


class ActionBackendError(RuntimeError):
    """Unexpected backend failure with only proven completed-delivery counts."""

    def __init__(
        self,
        *,
        error_type: str,
        requested: int,
        inserted: int,
        stage: str,
    ) -> None:
        super().__init__(str(error_type))
        self.error_type = str(error_type)
        self.requested = max(0, int(requested))
        self.inserted = max(0, min(int(inserted), self.requested))
        self.stage = str(stage).strip().lower()[:64] or "input"


@dataclass(frozen=True, slots=True)
class CaptureObservation:
    """Keep a capture value private while retaining safe public metadata."""

    value: Any
    evidence: dict[str, Any]


def _bounded_integrity_evidence(value: dict[str, Any]) -> dict[str, str] | None:
    injector = str(value.get("injector", "unknown")).lower()
    target = str(value.get("target", "unknown")).lower()
    verdict = str(value.get("verdict", "unknown")).lower()
    if injector not in _SAFE_INTEGRITY_BANDS or target not in _SAFE_INTEGRITY_BANDS:
        return None
    if verdict not in {"proven", "unknown", "unavailable"}:
        return None
    return {"injector": injector, "target": target, "verdict": verdict}


def _delivery_failure_code(error: ActionDeliveryError, integrity: dict[str, str] | None) -> str:
    if error.status in {"BACKEND_UNAVAILABLE", "VERIFICATION_FAILED"}:
        return error.status
    if 0 < error.inserted < error.requested:
        return "INPUT_PARTIAL"
    target_higher = (
        integrity is not None
        and integrity["verdict"] == "proven"
        and integrity["injector"] in _INTEGRITY_RANKS
        and integrity["target"] in _INTEGRITY_RANKS
        and _INTEGRITY_RANKS[integrity["target"]]
        > _INTEGRITY_RANKS[integrity["injector"]]
    )
    if error.inserted == 0 and target_higher:
        return "UIPI_DENIED"
    return "INPUT_BLOCKED_OR_UIPI"


def _delivery_status(error: ActionDeliveryError) -> tuple[str, dict[str, Any]]:
    """Distinguish a failed native batch from the input already inserted by this action."""
    evidence: dict[str, Any] = {"delivery": {
        "requested": error.requested, "inserted": error.inserted, "stage": error.stage,
    }}
    integrity = _bounded_integrity_evidence(error.integrity)
    if integrity is not None:
        evidence["integrity"] = integrity
    batch = error.__cause__
    if isinstance(batch, ActionDeliveryError) and batch.requested != error.requested:
        evidence["failed_batch"] = {
            "status": _delivery_failure_code(batch, integrity),
            "requested": batch.requested,
            "inserted": batch.inserted,
            "stage": batch.stage,
        }
    return _delivery_failure_code(error, integrity), evidence


def _bounded_delivery_result(value: Any) -> dict[str, Any]:
    """Accept only the small count/cadence receipt emitted by delivery helpers."""
    if not isinstance(value, Mapping):
        return {}
    bounded: dict[str, Any] = {}
    delivery = value.get("delivery")
    if isinstance(delivery, Mapping) and set(delivery) == {
        "requested",
        "inserted",
        "stage",
    }:
        requested = delivery.get("requested")
        inserted = delivery.get("inserted")
        stage = delivery.get("stage")
        if (
            isinstance(requested, int)
            and isinstance(inserted, int)
            and requested >= 0
            and 0 <= inserted <= requested
            and isinstance(stage, str)
        ):
            bounded["delivery"] = {
                "requested": requested,
                "inserted": inserted,
                "stage": stage[:64],
            }
    cadence = value.get("cadence")
    if isinstance(cadence, Mapping) and set(cadence) == {"hz", "resolved_steps"}:
        hz = cadence.get("hz")
        resolved_steps = cadence.get("resolved_steps")
        if (
            isinstance(hz, int)
            and isinstance(resolved_steps, int)
            and 0 < hz <= 1000
            and 0 <= resolved_steps <= 10_000
        ):
            bounded["cadence"] = {"hz": hz, "resolved_steps": resolved_steps}
    return bounded


def _failed_action_evidence(evidence: dict[str, Any]) -> dict[str, Any]:
    """Retain safe delivery progress without leaking failed collaborators' data."""
    return {
        "delivery_attempted": evidence.get("delivery_attempted") is True,
        "delivery_completed": evidence.get("delivery_completed") is True,
        **_bounded_delivery_result(evidence),
    }


@dataclass(slots=True)
class ActionContext:
    """Resolved settings for one guarded action."""

    action_id: str
    tool: str
    profile: str | None = None
    expected_app: str | None = None
    expected_window: str | None = None
    fail_on_mismatch: bool = False
    force: bool = False
    verify_settings: dict[str, Any] | None = None
    capture_backend: str | None = None
    input_backend: str | None = None


def expected_mismatches(
    hit: dict[str, Any] | None,
    expected_app: str | None,
    expected_window: str | None,
) -> list[str]:
    """Return deterministic target mismatch reason codes for a hit-test result."""
    if not expected_app and not expected_window:
        return []
    if not hit:
        return ["missing_hit_test"]

    windows = [hit.get("window") or {}, hit.get("root_window") or {}]
    titles = [str(window.get("title") or "").lower() for window in windows]
    classes = [str(window.get("class") or "").lower() for window in windows]
    processes = [str(window.get("process") or "").lower() for window in windows]
    searchable = titles + classes + processes
    reasons: list[str] = []

    if expected_app:
        needle = expected_app.lower()
        if not any(needle in value for value in searchable):
            reasons.append(f"expected_app_not_found:{expected_app}")
    if expected_window:
        needle = expected_window.lower()
        if not any(needle in value for value in titles):
            reasons.append(f"expected_window_not_found:{expected_window}")
    return reasons


def evaluate_mismatch(
    *,
    hit: dict[str, Any] | None,
    expected_app: str | None,
    expected_window: str | None,
    fail_on_mismatch: bool,
    force: bool = False,
    expected_hwnd: int | None = None,
) -> dict[str, Any]:
    """Combine target expectations and policy into a compact guard decision."""
    reasons = expected_mismatches(hit, expected_app, expected_window)
    gated = bool(reasons) and bool(fail_on_mismatch)
    binding_reason = None
    if expected_hwnd is not None:
        if type(expected_hwnd) is not int or expected_hwnd <= 0:
            binding_reason = "invalid_expected_hwnd"
        else:
            windows = (hit or {}).get("window"), (hit or {}).get("root_window")
            handles = [
                window["hwnd"] for window in windows
                if isinstance(window, Mapping)
                and type(window.get("hwnd")) is int
                and window["hwnd"] > 0
            ]
            if not handles:
                binding_reason = "expected_hwnd_unavailable"
            elif expected_hwnd not in handles:
                binding_reason = "expected_hwnd_mismatch"
        if binding_reason is not None:
            reasons.append(binding_reason)
    return {
        "reasons": reasons,
        "mismatch": bool(reasons),
        "prevented": binding_reason is not None or (gated and not bool(force)),
        "force_bypassed": binding_reason is None and gated and bool(force),
    }


def is_target_mismatch(
    *,
    hit_app: str | None,
    hit_window: str | None,
    expected_app: str | None,
    expected_window: str | None,
    force: bool = False,
    fail_on_mismatch: bool = True,
) -> bool:
    """Return whether an action must be refused for a target mismatch."""
    if not expected_app and not expected_window:
        return False
    if force or not fail_on_mismatch:
        return False
    app_ok = not expected_app or expected_app.lower() in (hit_app or "").lower()
    window_ok = not expected_window or expected_window.lower() in (
        hit_window or ""
    ).lower()
    return not (app_ok and window_ok)


class TargetGuard:
    """Target guard whose platform operations are injected callables."""

    def __init__(
        self,
        *,
        active_window_fn: Callable[[], dict[str, Any]],
        hit_test_fn: Callable[[int, int], dict[str, Any]],
        sleep_fn: Callable[[float], None] | None = None,
    ) -> None:
        self._active_window_fn = active_window_fn
        self._hit_test_fn = hit_test_fn
        self._sleep_fn = sleep_fn

    def active_hit(self) -> dict[str, Any]:
        """Build a hit record from the active window for point-less actions."""
        info = self._active_window_fn()
        return {"window": info, "root_window": info}

    def check_active(
        self,
        *,
        expected_app: str | None,
        expected_window: str | None,
        fail_on_mismatch: bool,
        force: bool = False,
        expected_hwnd: int | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Evaluate the guard against the active window."""
        hit = self.active_hit()
        return hit, evaluate_mismatch(
            hit=hit,
            expected_app=expected_app,
            expected_window=expected_window,
            fail_on_mismatch=fail_on_mismatch,
            force=force,
            expected_hwnd=expected_hwnd,
        )

    def check_point(
        self,
        x: int,
        y: int,
        *,
        expected_app: str | None,
        expected_window: str | None,
        fail_on_mismatch: bool,
        force: bool = False,
        expected_hwnd: int | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Evaluate the guard against the window at ``(x, y)``."""
        hit = self._hit_test_fn(x, y)
        return hit, evaluate_mismatch(
            hit=hit,
            expected_app=expected_app,
            expected_window=expected_window,
            fail_on_mismatch=fail_on_mismatch,
            force=force,
            expected_hwnd=expected_hwnd,
        )

    def focus_settle(self, settle_ms: int | None) -> None:
        """Sleep for a positive focus-settle delay when a sleeper was supplied."""
        if settle_ms and settle_ms > 0 and self._sleep_fn:
            self._sleep_fn(settle_ms / 1000.0)


@dataclass(frozen=True, slots=True)
class ActionPlan:
    """Everything one verified mutation needs: target, coordinates, retry budget."""

    tool: str
    coordinates: Any | None = None
    expected_app: str | None = None
    expected_window: str | None = None
    expected_hwnd: int | None = None
    fail_on_mismatch: bool = False
    force: bool = False
    verification: dict[str, Any] | None = None
    verification_enabled: bool = True
    verification_required: bool = True
    verification_scope: dict[str, int] | None = None
    focus_settle_ms: int = 0
    post_settle_ms: int = 0
    verification_timeout_ms: int = 0
    verification_poll_interval_ms: int = 50
    requested_retries: int = 0
    requested_retry_interval_ms: int = 0
    max_retries: int = 1
    idempotent: bool = True
    action_owner: str | None = None
    preserve_held_input: bool = False
    additional_coordinates: tuple[Any, ...] = ()


@dataclass(frozen=True, slots=True)
class ActionResult:
    """Structured outcome of one :class:`VerifiedActionEngine` execution."""

    status: str
    evidence: dict[str, Any]
    held_after: dict[str, Any]
    release_errors: list[Any]
    timing: dict[str, Any]
    resolved: dict[str, Any] | None = None
    cleanup: dict[str, Any] = field(default_factory=dict)


def bounded_action_receipt(result: ActionResult) -> dict[str, Any]:
    """Return the public-safe aggregate needed to audit one action delivery."""
    receipt: dict[str, Any] = {
        "status": str(result.status),
        "cadence": dict(result.evidence.get("cadence", {})),
        "cleanup": dict(getattr(result, "cleanup", {})),
    }
    delivery = result.evidence.get("delivery")
    if isinstance(delivery, dict):
        receipt["delivery"] = dict(delivery)
    failed_batch = result.evidence.get("failed_batch")
    if isinstance(failed_batch, dict):
        receipt["failed_batch"] = dict(failed_batch)
    integrity = result.evidence.get("integrity")
    if isinstance(integrity, dict) and integrity.get("verdict") == "proven":
        receipt["integrity"] = dict(integrity)
    return receipt


class VerifiedActionEngine:
    """Single verified-action lifecycle every mutating tool routes through.

    Composes already-injected primitives -- ``topology``/``resolver``
    (``core/display_topology.py``), ``target_guard``/``evaluate_mismatch``
    (this module), ``registry``/``release_all_unblocked``
    (``state/input_state.py``) -- into one transaction: preflight ->
    before-evidence -> topology revalidate -> one bounded attempt ->
    postcondition -> idempotency-gated retry -> unconditional ``finally``
    cleanup (D-04). Every collaborator is a constructor-injected callable or
    object; this class contains no GUI imports.
    """

    def __init__(
        self,
        *,
        topology: Any,
        resolver: Any,
        target_guard: Any,
        registry: Any,
        lease: Any | None = None,
        input_preflight: Callable[[], None] | None = None,
        verify_fn: Callable[[Any, Any, dict[str, Any] | None], dict[str, Any]],
        clock: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self._topology = topology
        self._resolver = resolver
        self._target_guard = target_guard
        self._registry = registry
        self._lease = lease
        self._input_preflight = input_preflight
        self._verify_fn = verify_fn
        self._clock = clock
        self._sleep_fn = sleep_fn

    @staticmethod
    def _observation(value: Any) -> tuple[Any, Any]:
        if isinstance(value, CaptureObservation):
            return value.value, value.evidence
        return value, value

    @staticmethod
    def _retry_policy(plan: ActionPlan) -> dict[str, Any] | None:
        if not plan.requested_retries and not plan.requested_retry_interval_ms:
            return None
        return {
            "requested_count": max(0, int(plan.requested_retries)),
            "requested_interval_ms": max(0, int(plan.requested_retry_interval_ms)),
            "executed_repeats": 0,
            "disposition": (
                "withheld_non_idempotent" if not plan.idempotent else "requested"
            ),
        }

    def execute(
        self,
        plan: ActionPlan,
        *,
        deliver_fn: Callable[[Any, Any], Any],
        before_fn: Callable[[], Any],
        after_fn: Callable[[], Any],
        backend_resolver: Callable[[str], Any],
    ) -> ActionResult:
        """Run the full verified-action lifecycle for ``plan``.

        Unexpected delivery/preflight failures map to ``INPUT_BACKEND_ERROR``.
        Observation or predicate failures after delivery remain verification
        failures and preserve the delivery receipt. Other outcomes (mismatch,
        topology change, retry-gated failure) are structured statuses. The ``finally`` clause always
        releases held state and preserves failed releases (Pitfall 4) --
        cleanup runs even when the try body raised or returned early.
        """
        # Importing pure semantic primitives must not load the frame models.
        from winact_mcp.state.frames import FrameRefusal

        timer = ActionTimer(clock=self._clock)
        status = "COMPLETED"
        # These describe calls at our backend boundary, not application-level
        # acceptance. Retained event counts are the delivery helper's accounting.
        evidence: dict[str, Any] = {
            "delivery_attempted": False,
            "delivery_completed": False,
        }
        retry_policy = self._retry_policy(plan)
        resolved_stamp: dict[str, Any] | None = None
        action_owner = plan.action_owner or uuid.uuid4().hex
        try:
            status, evidence, resolved_stamp = self._run(
                plan,
                deliver_fn=deliver_fn,
                before_fn=before_fn,
                after_fn=after_fn,
                timer=timer,
                action_owner=action_owner,
                evidence=evidence,
            )
        except ControlLeaseExpiredError:
            status = "CONTROL_LEASE_EXPIRED"
            evidence = {**_failed_action_evidence(evidence), "error": "control_lease_expired"}
        except DisplayTopologyUnavailable:
            status = "TOPOLOGY_UNAVAILABLE"
            evidence = {**_failed_action_evidence(evidence), "error": "display_topology_unavailable"}
        except InputSecurityError as exc:
            status = exc.status
            evidence = {**_failed_action_evidence(evidence), "error": exc.status}
        except FrameRefusal as exc:
            # A checked delivery may refuse the frame before sending anything,
            # or after a pointer move. This is not a failed input backend.
            status = "TARGET_MISMATCH" if str(exc) in {
                "guard_changed", "target_mismatch", "cursor_moved", "item_position_changed",
                "window_or_display_changed", "stale_frame",
            } else "UNVERIFIED"
            evidence = {**_failed_action_evidence(evidence), "error": str(exc)}
        except ActionTargetMismatchError as exc:
            status = "TARGET_MISMATCH"
            evidence = {
                **_failed_action_evidence(evidence),
                "delivery": {
                    "requested": exc.requested,
                    "inserted": exc.inserted,
                    "stage": exc.stage,
                },
                "hit": exc.hit,
                "decision": exc.decision,
            }
        except ActionDeliveryError as exc:
            status, delivery_evidence = _delivery_status(exc)
            evidence = {**_failed_action_evidence(evidence), **delivery_evidence}
        except ActionBackendError as exc:
            status = "INPUT_BACKEND_ERROR"
            evidence = {
                **_failed_action_evidence(evidence),
                "error": exc.error_type,
                "delivery": {
                    "requested": exc.requested,
                    "inserted": exc.inserted,
                    "stage": exc.stage,
                },
            }
        except Exception as exc:  # unexpected backend failure, not a structured outcome
            status = "INPUT_BACKEND_ERROR"
            evidence = {**_failed_action_evidence(evidence), "error": type(exc).__name__}
        finally:
            if retry_policy is not None:
                evidence["retry_policy"] = retry_policy
            # A public key-down is intentionally persistent: its owner must
            # survive a successful action until key_up/stop_all_input or the
            # session disconnect coordinator releases it.  Failures still
            # clean up the same owner because delivery may have partially
            # reached the OS boundary.
            if status == "COMPLETED" and plan.preserve_held_input:
                held_after = self._registry.snapshot(owner=action_owner)
                release_errors = []
                cleanup = {
                    "owner_scope": "action",
                    "status": "not_attempted",
                    "attempted_count": 0,
                    "released_count": 0,
                    "remaining_count": sum(held_after.get("counts", {}).values()),
                }
            else:
                release_result = release_owner_unblocked(
                    self._registry, action_owner, backend_resolver
                )
                held_after = release_result["remaining"]
                release_errors = release_result["errors"]
                cleanup = {
                    "owner_scope": "action",
                    "status": "ok" if not release_errors else "partial",
                    "attempted_count": int(release_result["attempted"]),
                    "released_count": len(release_result["released"]),
                    "remaining_count": sum(held_after.get("counts", {}).values()),
                }
                if status == "COMPLETED" and release_errors:
                    status = "CLEANUP_INCOMPLETE"
        return ActionResult(
            status=status,
            evidence=evidence,
            held_after=held_after,
            release_errors=release_errors,
            timing=timer.as_dict(),
            resolved=resolved_stamp,
            cleanup=cleanup,
        )

    @staticmethod
    def _check_input_security(preflight: Callable[[], None]) -> None:
        try:
            preflight()
        except InputSecurityError:
            raise
        except Exception:
            raise InputSecurityError("INPUT_SECURITY_STATE_UNKNOWN") from None

    def _run(
        self,
        plan: ActionPlan,
        *,
        deliver_fn: Callable[[Any, Any], Any],
        before_fn: Callable[[], Any],
        after_fn: Callable[[], Any],
        timer: ActionTimer,
        action_owner: str,
        evidence: dict[str, Any],
    ) -> tuple[str, dict[str, Any], dict[str, Any] | None]:
        """Return ``(status, evidence, resolved_stamp)`` without touching cleanup."""
        # Release-only actions must remain available even on a secure desktop.
        preflight = self._input_preflight if plan.tool != "key_up" else None
        if plan.tool == "key_up":
            # Release never depends on display/security availability.
            evidence["delivery_attempted"] = True
            deliver_fn(None, self._registry.for_owner(action_owner))
            evidence["delivery_completed"] = True
            return "COMPLETED", evidence, None
        if preflight is not None:
            self._check_input_security(preflight)
        resolved = None
        resolved_stamp: dict[str, Any] | None = None
        with timer.phase("target_guard"):
            snap0 = self._topology.snapshot()
            if plan.coordinates is not None:
                coordinate_requests = (plan.coordinates, *plan.additional_coordinates)
                for index, coordinate_request in enumerate(coordinate_requests):
                    resolution = self._resolver.resolve(coordinate_request, snap0)
                    if not resolution.ok:
                        evidence["resolution_reason"] = resolution.reason
                        return resolution.reason or "TARGET_MISMATCH", evidence, None
                    candidate = resolution.resolved
                    hit, decision = self._target_guard.check_point(
                        candidate.x,
                        candidate.y,
                        expected_app=plan.expected_app,
                        expected_window=plan.expected_window,
                        fail_on_mismatch=plan.fail_on_mismatch,
                        force=plan.force,
                        **({"expected_hwnd": plan.expected_hwnd}
                           if index == 0 and plan.expected_hwnd is not None else {}),
                    )
                    if index == 0:
                        resolved = candidate
                        resolved_stamp = {"x": resolved.x, "y": resolved.y}
                        evidence["hit"] = hit
                        evidence["decision"] = decision
                    if decision["prevented"]:
                        evidence["hit"] = hit
                        evidence["decision"] = decision
                        evidence["denied_coordinate"] = {
                            "role": "start" if index == 0 else "endpoint",
                            "index": index,
                            "x": int(candidate.x),
                            "y": int(candidate.y),
                        }
                        return "TARGET_MISMATCH", evidence, resolved_stamp
            else:
                hit, decision = self._target_guard.check_active(
                    expected_app=plan.expected_app,
                    expected_window=plan.expected_window,
                    fail_on_mismatch=plan.fail_on_mismatch,
                    force=plan.force,
                    **({"expected_hwnd": plan.expected_hwnd}
                       if plan.expected_hwnd is not None else {}),
                )
                evidence["hit"] = hit
                evidence["decision"] = decision
                if decision["prevented"]:
                    return "TARGET_MISMATCH", evidence, resolved_stamp

            focus_settle = max(0, int(plan.focus_settle_ms))
            if focus_settle and hasattr(self._target_guard, "focus_settle"):
                self._target_guard.focus_settle(focus_settle)

        if plan.verification_enabled:
            with timer.phase("before_capture"):
                before, before_evidence = self._observation(before_fn())
                evidence["before"] = before_evidence
        else:
            before = None

        # Revalidate immediately before delivery (D-03): a cached snapshot
        # would defeat the whole point of the topology-generation contract.
        snap_revalidate = self._topology.snapshot()
        if snap_revalidate.generation != snap0.generation:
            return "TOPOLOGY_CHANGED", evidence, resolved_stamp

        attempt = 0
        while True:
            with timer.phase("input"):
                if preflight is not None:
                    self._check_input_security(preflight)
                if self._lease is not None and not self._lease.track_owner(action_owner):
                    return "CONTROL_LEASE_EXPIRED", evidence, resolved_stamp
                if plan.expected_hwnd is not None:
                    # Capture/focus settling can race with a user changing the
                    # active target.  Recheck the explicit binding at delivery.
                    guard_options = {
                        "expected_app": plan.expected_app,
                        "expected_window": plan.expected_window,
                        "fail_on_mismatch": plan.fail_on_mismatch,
                        "force": plan.force,
                        "expected_hwnd": plan.expected_hwnd,
                    }
                    if resolved is None:
                        hit, decision = self._target_guard.check_active(**guard_options)
                    else:
                        hit, decision = self._target_guard.check_point(
                            resolved.x, resolved.y, **guard_options
                        )
                    evidence["hit"] = hit
                    evidence["decision"] = decision
                    if decision["prevented"]:
                        return "TARGET_MISMATCH", evidence, resolved_stamp
                evidence["delivery_attempted"] = True
                delivery_result = deliver_fn(
                    resolved, self._registry.for_owner(action_owner)
                )
                evidence["delivery_completed"] = True
                evidence.update(_bounded_delivery_result(delivery_result))
            if not plan.verification_enabled:
                evidence["verdict"] = {"kind": "disabled", "matched": True}
                return "COMPLETED", evidence, resolved_stamp
            verification_stage = "post_wait"
            try:
                # Observe an asynchronous result without replaying the action.
                # The sample cap also bounds injected clocks/sleepers which do
                # not advance time; native capture itself keeps its own timeout.
                timeout_ms = max(0, min(5_000, int(plan.verification_timeout_ms)))
                interval_ms = max(1, min(1_000, int(plan.verification_poll_interval_ms)))
                sample_limit = 1 + (timeout_ms + interval_ms - 1) // interval_ms
                observation_start = self._clock()
                deadline = observation_start + timeout_ms / 1000.0
                remaining = timeout_ms / 1000.0
                observation = {
                    "samples": 0,
                    "timeout_ms": timeout_ms,
                    "interval_ms": interval_ms,
                    "elapsed_ms": 0.0,
                    "deadline_reached": False,
                }
                evidence["observation"] = observation
                post_settle = max(0, int(plan.post_settle_ms))
                if post_settle:
                    with timer.phase("post_wait"):
                        self._sleep_fn(post_settle / 1000.0)
                for sample in range(sample_limit):
                    if sample:
                        verification_stage = "post_wait"
                        with timer.phase("post_wait"):
                            self._sleep_fn(min(interval_ms / 1000.0, remaining))
                        # Pixel evidence from another topology cannot validate
                        # this action. Delivery has already happened; retain it.
                        if self._topology.snapshot().generation != snap0.generation:
                            return "TOPOLOGY_CHANGED", evidence, resolved_stamp
                    verification_stage = "after_capture"
                    with timer.phase("after_capture"):
                        after, after_evidence = self._observation(after_fn())
                        evidence["after"] = after_evidence
                    # A layout change during capture invalidates even a
                    # seemingly matching image, including the first sample.
                    if self._topology.snapshot().generation != snap0.generation:
                        return "TOPOLOGY_CHANGED", evidence, resolved_stamp
                    verification_stage = "diff"
                    with timer.phase("diff"):
                        verdict = self._verify_fn(before, after, plan.verification)
                    evidence["verdict"] = verdict
                    now = self._clock()
                    remaining = max(0.0, deadline - now)
                    observation.update(
                        samples=sample + 1,
                        elapsed_ms=round(max(0.0, now - observation_start) * 1000.0, 3),
                        deadline_reached=remaining <= 1e-9,
                    )
                    if verdict.get("matched") is True:
                        return "COMPLETED", evidence, resolved_stamp
                    if remaining <= 1e-9:
                        break
            except Exception as exc:  # noqa: BLE001 - isolate injected verifier/capture failures
                evidence["verification_stage"] = verification_stage
                evidence["verdict"] = {"matched": None, "error": type(exc).__name__}
                return "VERIFICATION_FAILED", evidence, resolved_stamp
            if verdict.get("matched") is None:
                # Missing evidence says nothing about application side effects.
                # Retain that uncertainty and never repeat a delivered action.
                return "UNVERIFIED", evidence, resolved_stamp
            if not plan.verification_required:
                # An automatic crop is only a hint: a click can change content
                # elsewhere or focus an already focused field. Its unchanged
                # pixels cannot establish that the delivered action failed.
                return "UNVERIFIED", evidence, resolved_stamp

            # Idempotency gate (D-05): retry only when a slot remains AND no
            # server-owned input is held AND the topology generation is
            # unchanged since preflight -- never a blind retry.
            held_snapshot = self._registry.snapshot(owner=action_owner)
            held_clear = (
                held_snapshot["counts"]["keys"] == 0
                and held_snapshot["counts"]["buttons"] == 0
            )
            snap_retry = self._topology.snapshot()
            gen_unchanged = snap_retry.generation == snap0.generation
            slot_remains = should_retry(
                changed=bool(verdict.get("matched")),
                attempt=attempt + 1,
                max_retries=plan.max_retries,
                verify=True,
            )
            if slot_remains and plan.idempotent and held_clear and gen_unchanged:
                attempt += 1
                continue
            if not slot_remains:
                return "VERIFICATION_FAILED", evidence, resolved_stamp
            return "TARGET_NOT_READY", evidence, resolved_stamp


def compact_batch_entry(
    index: int,
    tool: str | None,
    parsed: Any,
    *,
    failed: bool | None = None,
    require_change: bool = False,
) -> dict[str, Any]:
    """Shape a batch step into a stable compact trace record."""
    entry: dict[str, Any] = {"index": index, "tool": tool}
    if isinstance(parsed, dict):
        for key in ("status", "backend", "profile", "timing"):
            entry[key] = parsed.get(key)
        if "changed" in parsed:
            entry["changed"] = parsed.get("changed")
    else:
        entry["status"] = "ok"
    if failed is not None:
        entry["failed"] = bool(failed)
    if require_change:
        entry["require_change"] = True
    return entry


__all__ = [
    "ActionBackendError",
    "InputSecurityError",
    "INPUT_SECURITY_STATUSES",
    "ActionContext",
    "ActionPlan",
    "ActionResult",
    "ActionTargetMismatchError",
    "TargetGuard",
    "VerifiedActionEngine",
    "bounded_action_receipt",
    "compact_batch_entry",
    "evaluate_mismatch",
    "expected_mismatches",
    "is_target_mismatch",
]
