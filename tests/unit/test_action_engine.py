from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest

from winact_mcp.core.action_engine import (
    ActionDeliveryError,
    ActionPlan,
    ActionResult,
    TargetGuard,
    VerifiedActionEngine,
    apply_held,
    compact_batch_entry,
    evaluate_mismatch,
    expected_mismatches,
    is_target_mismatch,
    play_script_needs_stop_all_cleanup,
    play_script_release_ops,
    validate_play_step,
)
from winact_mcp.state.input_state import HeldInputRegistry


def hit(title: str = "Document", process: str = "editor.exe") -> dict:
    window = {"title": title, "class": "EditorWindow", "process": process}
    return {"window": window, "root_window": window}


def test_expected_mismatches_preserve_case_in_reason_codes() -> None:
    assert expected_mismatches(None, "Editor", None) == ["missing_hit_test"]
    assert expected_mismatches(hit(), "Editor", "Document") == []
    assert expected_mismatches(hit(), "Browser", "Settings") == [
        "expected_app_not_found:Browser",
        "expected_window_not_found:Settings",
    ]


def test_mismatch_policy_records_prevention_and_force_bypass() -> None:
    refused = evaluate_mismatch(
        hit=hit(),
        expected_app="browser",
        expected_window=None,
        fail_on_mismatch=True,
    )
    assert refused == {
        "reasons": ["expected_app_not_found:browser"],
        "mismatch": True,
        "prevented": True,
        "force_bypassed": False,
    }
    forced = evaluate_mismatch(
        hit=hit(),
        expected_app="browser",
        expected_window=None,
        fail_on_mismatch=True,
        force=True,
    )
    assert forced["prevented"] is False
    assert forced["force_bypassed"] is True
    assert is_target_mismatch(
        hit_app="editor.exe",
        hit_window="Document",
        expected_app="browser",
        expected_window=None,
        force=True,
    ) is False


def test_target_guard_uses_only_injected_operations() -> None:
    sleeps: list[float] = []
    guard = TargetGuard(
        active_window_fn=lambda: hit()["window"],
        hit_test_fn=lambda x, y: hit(f"Point {x},{y}"),
        sleep_fn=sleeps.append,
    )
    point_hit, decision = guard.check_point(
        4,
        7,
        expected_app="editor",
        expected_window="Point 4,7",
        fail_on_mismatch=True,
    )
    assert point_hit["window"]["title"] == "Point 4,7"
    assert decision["prevented"] is False
    guard.focus_settle(25)
    guard.focus_settle(0)
    assert sleeps == [0.025]


def test_compact_batch_entry_drops_nested_payload() -> None:
    entry = compact_batch_entry(
        2,
        "click",
        {
            "status": "ok",
            "backend": "fake",
            "profile": "safe",
            "timing": {"total_ms": 2},
            "changed": False,
            "large_payload": {"ignored": True},
        },
        failed=False,
        require_change=True,
    )
    assert entry["index"] == 2
    assert entry["changed"] is False
    assert entry["require_change"] is True
    assert "large_payload" not in entry


def test_play_step_validation_and_nested_error_paths() -> None:
    assert validate_play_step({"op": "click", "x": 1}) == (
        "click",
        "click_requires_x_y",
    )
    assert validate_play_step(
        {
            "op": "repeat_until",
            "condition": {"kind": "changed", "region": [0, 0, 2, 2]},
            "steps": [{"op": "down", "key": "ctrl", "button": "left"}],
        }
    ) == (
        "repeat_until",
        "repeat_until.steps[0]:down_requires_one_of_key_or_button",
    )
    assert validate_play_step(
        {"op": "assert_template", "template_id": "button", "kind": "template_present"}
    ) == ("assert_template", None)
    assert validate_play_step({"op": "assert_ocr"}) == (
        "assert_ocr",
        "condition_ocr_requires_text_match",
    )


def test_held_bookkeeping_and_release_plan_are_deterministic() -> None:
    keys, buttons = apply_held("down", {"key": "shift"}, set(), {"right"})
    keys, buttons = apply_held("down", {"button": "left"}, keys, buttons)
    keys, buttons = apply_held("up", {"key": "shift"}, keys, buttons)
    assert keys == set()
    assert buttons == {"left", "right"}
    assert play_script_release_ops({"z", "a"}, buttons) == [
        ("key_up", "a"),
        ("key_up", "z"),
        ("mouse_up", "left"),
        ("mouse_up", "right"),
    ]
    assert play_script_needs_stop_all_cleanup("TIMEOUT", True) is True
    assert play_script_needs_stop_all_cleanup("ok", True) is False


def test_count_aware_delivery_fixture_exposes_only_sanitized_receipt_fields() -> None:
    outcome = FakeSendInputOutcome.short(
        stage="unicode", requested=4, inserted=2, requested_text="private text"
    )

    assert outcome.receipt() == {"requested": 4, "inserted": 2, "stage": "unicode"}
    assert "private text" not in repr(outcome)


def test_count_aware_delivery_fixture_covers_selected_event_stages_and_zero_count() -> None:
    for stage in ("mouse", "key", "wheel", "unicode"):
        outcome = FakeSendInputOutcome.zero(stage=stage, requested=1)
        assert outcome.receipt() == {"requested": 1, "inserted": 0, "stage": stage}


@dataclass(frozen=True, slots=True)
class FakeSendInputOutcome:
    """Portable delivery fake retaining only count-aware receipt evidence."""

    requested: int
    inserted: int
    stage: str

    @classmethod
    def short(
        cls, *, stage: str, requested: int, inserted: int, requested_text: str
    ) -> FakeSendInputOutcome:
        del requested_text
        return cls(requested=requested, inserted=inserted, stage=stage)

    @classmethod
    def zero(cls, *, stage: str, requested: int) -> FakeSendInputOutcome:
        return cls(requested=requested, inserted=0, stage=stage)

    def receipt(self) -> dict[str, int | str]:
        return {
            "requested": self.requested,
            "inserted": self.inserted,
            "stage": self.stage,
        }


# --- VerifiedActionEngine: injected fakes only, no real backend/monkeypatch ---


class FakeSnapshot:
    """Minimal topology snapshot stand-in exposing only ``.generation``."""

    def __init__(self, generation: int) -> None:
        self.generation = generation


class FakeTopology:
    """Injected topology service: each call returns the next queued generation."""

    def __init__(self, generations: list[int]) -> None:
        self._generations = list(generations)
        self._calls = 0

    def snapshot(self) -> FakeSnapshot:
        index = min(self._calls, len(self._generations) - 1)
        generation = self._generations[index]
        self._calls += 1
        return FakeSnapshot(generation)


class FakeResolvedCoordinate:
    def __init__(self, x: int, y: int) -> None:
        self.x = x
        self.y = y


class FakeResolution:
    def __init__(
        self, *, ok: bool, x: int = 0, y: int = 0, reason: str | None = None
    ) -> None:
        self.ok = ok
        self.resolved = FakeResolvedCoordinate(x, y) if ok else None
        self.reason = reason


class FakeResolver:
    """Always-ok resolver echoing the request's declared coordinates."""

    def resolve(self, request: Any, snapshot: Any) -> FakeResolution:
        return FakeResolution(ok=True, x=request.x, y=request.y)


class FakeGuard:
    """Injected target guard whose ``prevented`` decision is fixed at construction."""

    def __init__(self, *, prevented: bool = False) -> None:
        self._prevented = prevented

    def check_point(self, x: int, y: int, **_kwargs: Any) -> tuple[dict, dict]:
        reasons = ["expected_app_not_found:x"] if self._prevented else []
        return {"window": {"title": "Target"}}, {
            "reasons": reasons,
            "mismatch": self._prevented,
            "prevented": self._prevented,
            "force_bypassed": False,
        }

    def check_active(self, **kwargs: Any) -> tuple[dict, dict]:
        return self.check_point(0, 0, **kwargs)


class FakeInput:
    """Injected input backend that can be told to fail delivery or release."""

    def __init__(self, *, fail_at: str | None = None) -> None:
        self.calls: list[str] = []
        self._fail = fail_at

    def mouse_down(self, *_a: Any, **_k: Any) -> None:
        self.calls.append("mouse_down")
        if self._fail == "delivery":
            raise RuntimeError("boom")

    def mouse_up(self, *_a: Any, **_k: Any) -> None:
        self.calls.append("mouse_up")
        if self._fail == "release":
            raise RuntimeError("release failed")

    def key_down(self, *_a: Any, **_k: Any) -> None:
        self.calls.append("key_down")

    def key_up(self, *_a: Any, **_k: Any) -> None:
        self.calls.append("key_up")


class _CoordRequest:
    """Plain injected coordinate request; not the real ``CoordinateRequest``."""

    def __init__(self, x: int = 10, y: int = 10) -> None:
        self.space = "virtual_physical_px"
        self.x = x
        self.y = y
        self.monitor = None
        self.hwnd = None


def _engine(
    *,
    topology: Any,
    guard: Any,
    registry: HeldInputRegistry,
    verify_fn: Any,
    resolver: Any | None = None,
) -> VerifiedActionEngine:
    return VerifiedActionEngine(
        topology=topology,
        resolver=resolver or FakeResolver(),
        target_guard=guard,
        registry=registry,
        verify_fn=verify_fn,
    )


def _plan(**overrides: Any) -> ActionPlan:
    defaults: dict[str, Any] = {
        "tool": "click",
        "coordinates": _CoordRequest(),
        "expected_app": None,
        "expected_window": None,
        "fail_on_mismatch": False,
        "force": False,
        "verification": {"kind": "changed"},
        "max_retries": 1,
    }
    defaults.update(overrides)
    return ActionPlan(**defaults)


def test_verification_failure_preserves_completed_delivery_without_repeating_input() -> None:
    attempts: list[str] = []
    engine = _engine(
        topology=FakeTopology([1, 1, 1]),
        guard=FakeGuard(prevented=False),
        registry=HeldInputRegistry(),
        verify_fn=lambda *_args: {"kind": "changed", "matched": False, "diff_ratio": 0.0},
    )

    def deliver(_resolved: Any, _registry: Any) -> dict[str, Any]:
        attempts.append("click")
        return {"delivery": {"requested": 2, "inserted": 2, "stage": "mouse"}}

    result = engine.execute(
        _plan(max_retries=0, idempotent=False, requested_retries=3),
        deliver_fn=deliver, before_fn=dict, after_fn=dict,
        backend_resolver=lambda _name: FakeInput(),
    )

    assert result.status == "VERIFICATION_FAILED"
    assert result.evidence["delivery_attempted"] is True
    assert result.evidence["delivery_completed"] is True
    assert result.evidence["delivery"] == {"requested": 2, "inserted": 2, "stage": "mouse"}
    assert result.evidence["verdict"]["matched"] is False
    assert attempts == ["click"]


@pytest.mark.parametrize("with_prefix_delivery", [False, True])
def test_target_change_during_delivery_preserves_refusal_and_completed_prefix(
    with_prefix_delivery: bool,
) -> None:
    from winact_mcp.core.action_engine import ActionTargetMismatchError

    registry = HeldInputRegistry()
    backend = FakeInput()
    attempts: list[str] = []
    actual_hit = {"window": {"hwnd": 200}}
    actual_decision = {
        "reasons": ["expected_hwnd_mismatch"], "mismatch": True,
        "prevented": True, "force_bypassed": False,
    }
    engine = _engine(
        topology=FakeTopology([1, 1, 1]), guard=FakeGuard(prevented=False),
        registry=registry, verify_fn=lambda *_args: {"matched": True},
    )

    def deliver(_resolved: Any, scoped: Any) -> None:
        attempts.append("compound")
        if with_prefix_delivery:
            scoped.key_down("ctrl", "fake")
            backend.key_down("ctrl")
            raise ActionTargetMismatchError(
                hit=actual_hit, decision=actual_decision,
                requested=1, inserted=1, stage="clear_select",
            )
        raise ActionTargetMismatchError(hit=actual_hit, decision=actual_decision)

    result = engine.execute(
        _plan(idempotent=False, max_retries=3), deliver_fn=deliver,
        before_fn=lambda: {"private": "discarded capture value"}, after_fn=dict,
        backend_resolver=lambda _name: backend,
    )

    assert result.status == "TARGET_MISMATCH"
    assert result.evidence["hit"] == actual_hit
    assert result.evidence["decision"] == actual_decision
    assert result.evidence["delivery"] == (
        {"requested": 1, "inserted": 1, "stage": "clear_select"}
        if with_prefix_delivery else {"requested": 0, "inserted": 0, "stage": "input"}
    )
    assert result.evidence["delivery_attempted"] is True
    assert result.evidence["delivery_completed"] is False
    assert "private" not in repr(result.evidence)
    assert result.held_after["counts"] == {"keys": 0, "buttons": 0}
    assert backend.calls == (["key_down", "key_up"] if with_prefix_delivery else [])
    assert attempts == ["compound"]


@pytest.mark.parametrize("failing_stage", ["after_capture", "diff"])
def test_post_delivery_observation_errors_preserve_delivery_and_never_retry(failing_stage: str) -> None:
    attempts: list[str] = []

    def fail() -> Any:
        raise RuntimeError("private observation detail")

    engine = _engine(
        topology=FakeTopology([1, 1, 1]),
        guard=FakeGuard(prevented=False),
        registry=HeldInputRegistry(),
        verify_fn=(lambda *_args: fail()) if failing_stage == "diff" else (lambda *_args: {"matched": True}),
    )

    def deliver(_resolved: Any, _registry: Any) -> dict[str, Any]:
        attempts.append("click")
        return {"delivery": {"requested": 2, "inserted": 2, "stage": "mouse"}}

    result = engine.execute(
        _plan(max_retries=3, idempotent=True),
        deliver_fn=deliver,
        before_fn=lambda: {"capture_backend": "synthetic"},
        after_fn=fail if failing_stage == "after_capture" else dict,
        backend_resolver=lambda _name: FakeInput(),
    )

    assert result.status == "VERIFICATION_FAILED"
    assert result.evidence["delivery_completed"] is True
    assert result.evidence["delivery"] == {"requested": 2, "inserted": 2, "stage": "mouse"}
    assert result.evidence["verification_stage"] == failing_stage
    assert result.evidence["verdict"]["matched"] is None
    assert result.evidence["verdict"]["error"] == "RuntimeError"
    assert "private observation detail" not in repr(result)
    assert attempts == ["click"]


def test_unavailable_verification_is_unverified_and_never_repeats_delivery() -> None:
    attempts: list[str] = []
    engine = _engine(
        topology=FakeTopology([1, 1, 1]),
        guard=FakeGuard(prevented=False),
        registry=HeldInputRegistry(),
        verify_fn=lambda *_args: {"kind": "window_state", "matched": None, "error": "window_state_unavailable"},
    )

    result = engine.execute(
        _plan(max_retries=3, idempotent=True),
        deliver_fn=lambda *_args: attempts.append("delivery"),
        before_fn=dict, after_fn=dict,
        backend_resolver=lambda _name: FakeInput(),
    )

    assert result.status == "UNVERIFIED"
    assert result.evidence["delivery_completed"] is True
    assert attempts == ["delivery"]


def test_verified_action_engine_completes_on_first_attempt_when_postcondition_matches() -> (
    None
):
    registry = HeldInputRegistry()
    topology = FakeTopology([1, 1, 1])
    guard = FakeGuard(prevented=False)
    fake_input = FakeInput()

    def deliver_fn(resolved: Any, reg: HeldInputRegistry) -> None:
        reg.mouse_down("left", "fake")
        fake_input.mouse_down()
        reg.mouse_up("left", "fake")
        fake_input.mouse_up()

    engine = _engine(
        topology=topology,
        guard=guard,
        registry=registry,
        verify_fn=lambda before, after, verification: {"matched": True},
    )
    result = engine.execute(
        _plan(),
        deliver_fn=deliver_fn,
        before_fn=lambda: {"tag": "before"},
        after_fn=lambda: {"tag": "after"},
        backend_resolver=lambda name: fake_input,
    )
    assert isinstance(result, ActionResult)
    assert result.status == "COMPLETED"
    assert result.held_after["counts"] == {"keys": 0, "buttons": 0}
    assert result.release_errors == []
    assert "total_ms" in result.timing
    assert fake_input.calls.count("mouse_down") == 1


def test_verified_action_engine_returns_topology_changed_without_delivering() -> None:
    registry = HeldInputRegistry()
    # generation changes between preflight (1) and pre-delivery revalidate (2).
    topology = FakeTopology([1, 2, 2])
    guard = FakeGuard(prevented=False)
    delivered: list[str] = []

    def deliver_fn(resolved: Any, reg: HeldInputRegistry) -> None:
        delivered.append("called")

    def _unused_backend(_name: str) -> Any:
        raise AssertionError("no backend needed: nothing should be held")

    engine = _engine(
        topology=topology,
        guard=guard,
        registry=registry,
        verify_fn=lambda before, after, verification: {"matched": True},
    )
    result = engine.execute(
        _plan(),
        deliver_fn=deliver_fn,
        before_fn=lambda: {"tag": "before"},
        after_fn=lambda: {"tag": "after"},
        backend_resolver=_unused_backend,
    )
    assert result.status == "TOPOLOGY_CHANGED"
    assert delivered == []
    assert result.held_after["counts"] == {"keys": 0, "buttons": 0}


def test_verified_action_engine_rejects_an_invalid_additional_endpoint() -> None:
    class EndpointRejectingResolver(FakeResolver):
        def resolve(self, request: Any, snapshot: Any) -> FakeResolution:
            del snapshot
            if request.x == 900:
                return FakeResolution(ok=False, reason="TARGET_MISMATCH")
            return FakeResolution(ok=True, x=request.x, y=request.y)

    registry = HeldInputRegistry()
    delivered: list[str] = []
    engine = _engine(
        topology=FakeTopology([1, 1, 1]),
        guard=FakeGuard(prevented=False),
        registry=registry,
        resolver=EndpointRejectingResolver(),
        verify_fn=lambda before, after, verification: {"matched": True},
    )

    result = engine.execute(
        _plan(additional_coordinates=(_CoordRequest(x=900, y=10),)),
        deliver_fn=lambda _resolved, _registry: delivered.append("called"),
        before_fn=lambda: {},
        after_fn=lambda: {},
        backend_resolver=lambda _name: FakeInput(),
    )

    assert result.status == "TARGET_MISMATCH"
    assert delivered == []


def test_verified_action_engine_returns_target_mismatch_without_delivering() -> None:
    registry = HeldInputRegistry()
    topology = FakeTopology([1, 1, 1])
    guard = FakeGuard(prevented=True)
    delivered: list[str] = []

    def deliver_fn(resolved: Any, reg: HeldInputRegistry) -> None:
        delivered.append("called")

    def _unused_backend(_name: str) -> Any:
        raise AssertionError("no backend needed: nothing should be held")

    engine = _engine(
        topology=topology,
        guard=guard,
        registry=registry,
        verify_fn=lambda before, after, verification: {"matched": True},
    )
    result = engine.execute(
        _plan(expected_app="browser", fail_on_mismatch=True),
        deliver_fn=deliver_fn,
        before_fn=lambda: {"tag": "before"},
        after_fn=lambda: {"tag": "after"},
        backend_resolver=_unused_backend,
    )
    assert result.status == "TARGET_MISMATCH"
    assert delivered == []


def test_verified_action_engine_retries_once_when_idempotency_gate_is_satisfied() -> None:
    registry = HeldInputRegistry()
    topology = FakeTopology([1, 1, 1, 1])
    guard = FakeGuard(prevented=False)
    fake_input = FakeInput()
    attempts: list[int] = []

    def deliver_fn(resolved: Any, reg: HeldInputRegistry) -> None:
        attempts.append(len(attempts))
        reg.mouse_down("left", "fake")
        fake_input.mouse_down()
        reg.mouse_up("left", "fake")
        fake_input.mouse_up()

    verdicts = iter([{"matched": False}, {"matched": True}])

    engine = _engine(
        topology=topology,
        guard=guard,
        registry=registry,
        verify_fn=lambda before, after, verification: next(verdicts),
    )
    result = engine.execute(
        _plan(),
        deliver_fn=deliver_fn,
        before_fn=lambda: {"tag": "before"},
        after_fn=lambda: {"tag": "after"},
        backend_resolver=lambda name: fake_input,
    )
    assert len(attempts) == 2
    assert result.status == "COMPLETED"


def test_verified_action_engine_no_blind_retry_when_input_still_held() -> None:
    registry = HeldInputRegistry()
    topology = FakeTopology([1, 1, 1, 1])
    guard = FakeGuard(prevented=False)
    fake_input = FakeInput()
    attempts: list[int] = []

    def deliver_fn(resolved: Any, reg: HeldInputRegistry) -> None:
        attempts.append(len(attempts))
        # mouse_down succeeds and is tracked, but mouse_up is never called: a
        # server-owned button remains held after this attempt (D-05 gate).
        reg.mouse_down("left", "fake")
        fake_input.mouse_down()

    engine = _engine(
        topology=topology,
        guard=guard,
        registry=registry,
        verify_fn=lambda before, after, verification: {"matched": False},
    )
    result = engine.execute(
        _plan(),
        deliver_fn=deliver_fn,
        before_fn=lambda: {"tag": "before"},
        after_fn=lambda: {"tag": "after"},
        backend_resolver=lambda name: fake_input,
    )
    assert len(attempts) == 1
    assert result.status == "TARGET_NOT_READY"


def test_verified_action_engine_no_blind_retry_when_topology_generation_changes_mid_attempt() -> (
    None
):
    registry = HeldInputRegistry()
    # gen 1 at preflight+revalidate, then changes to 2 during post-capture checking.
    topology = FakeTopology([1, 1, 2, 2])
    guard = FakeGuard(prevented=False)
    fake_input = FakeInput()
    attempts: list[int] = []

    def deliver_fn(resolved: Any, reg: HeldInputRegistry) -> None:
        attempts.append(len(attempts))
        reg.mouse_down("left", "fake")
        fake_input.mouse_down()
        reg.mouse_up("left", "fake")
        fake_input.mouse_up()

    engine = _engine(
        topology=topology,
        guard=guard,
        registry=registry,
        verify_fn=lambda before, after, verification: {"matched": False},
    )
    result = engine.execute(
        _plan(),
        deliver_fn=deliver_fn,
        before_fn=lambda: {"tag": "before"},
        after_fn=lambda: {"tag": "after"},
        backend_resolver=lambda name: fake_input,
    )
    assert len(attempts) == 1
    assert result.status == "TOPOLOGY_CHANGED"
    assert result.evidence["delivery_completed"] is True


def test_verified_action_engine_preflight_failure_delivers_nothing_and_cleans_up() -> None:
    registry = HeldInputRegistry()
    topology = FakeTopology([1, 1, 1])
    guard = FakeGuard(prevented=True)
    delivered: list[str] = []

    def deliver_fn(resolved: Any, reg: HeldInputRegistry) -> None:
        delivered.append("called")

    def _unused_backend(_name: str) -> Any:
        raise AssertionError("no backend needed: nothing should be held")

    engine = _engine(
        topology=topology,
        guard=guard,
        registry=registry,
        verify_fn=lambda before, after, verification: {"matched": True},
    )
    result = engine.execute(
        _plan(expected_app="browser", fail_on_mismatch=True),
        deliver_fn=deliver_fn,
        before_fn=lambda: {"tag": "before"},
        after_fn=lambda: {"tag": "after"},
        backend_resolver=_unused_backend,
    )
    assert delivered == []
    assert result.held_after["counts"] == {"keys": 0, "buttons": 0}
    assert result.release_errors == []


def test_verified_action_engine_delivery_failure_preserves_held_record_on_failed_release() -> (
    None
):
    registry = HeldInputRegistry()
    topology = FakeTopology([1, 1, 1])
    guard = FakeGuard(prevented=False)
    fake_input = FakeInput(fail_at="release")

    def deliver_fn(resolved: Any, reg: HeldInputRegistry) -> None:
        reg.mouse_down("left", "fake")
        fake_input.mouse_down()
        raise RuntimeError("delivery boom")

    engine = _engine(
        topology=topology,
        guard=guard,
        registry=registry,
        verify_fn=lambda before, after, verification: {"matched": True},
    )
    result = engine.execute(
        _plan(),
        deliver_fn=deliver_fn,
        before_fn=lambda: {"tag": "before"},
        after_fn=lambda: {"tag": "after"},
        backend_resolver=lambda name: fake_input,
    )
    assert result.status == "INPUT_BACKEND_ERROR"
    # The failed release must SURVIVE, not be cleared (Pitfall 4) -- both in
    # the returned result and in the registry itself.
    assert result.held_after["buttons"][0]["button"] == "left"
    assert len(result.release_errors) == 1
    assert registry.snapshot()["buttons"][0]["button"] == "left"


def test_verified_action_engine_postcondition_failure_releases_held_input() -> None:
    registry = HeldInputRegistry()
    topology = FakeTopology([1, 1, 1, 1])
    guard = FakeGuard(prevented=False)
    fake_input = FakeInput()

    def after_fn_raiser() -> dict[str, Any]:
        raise RuntimeError("postcondition boom")

    def deliver_fn(resolved: Any, reg: HeldInputRegistry) -> None:
        reg.mouse_down("left", "fake")
        fake_input.mouse_down()

    engine = _engine(
        topology=topology,
        guard=guard,
        registry=registry,
        verify_fn=lambda before, after, verification: {"matched": True},
    )
    result = engine.execute(
        _plan(),
        deliver_fn=deliver_fn,
        before_fn=lambda: {"tag": "before"},
        after_fn=after_fn_raiser,
        backend_resolver=lambda name: fake_input,
    )
    assert result.status == "VERIFICATION_FAILED"
    assert result.evidence["delivery_completed"] is True
    assert result.evidence["verification_stage"] == "after_capture"
    assert result.held_after["counts"] == {"keys": 0, "buttons": 0}
    assert result.release_errors == []
    assert "mouse_up" in fake_input.calls


def test_delivery_outcomes_are_bounded_and_precisely_classified() -> None:
    cases = (
        (
            ActionDeliveryError(
                "INPUT_BLOCKED_OR_UIPI",
                requested=4,
                inserted=2,
                stage="unicode",
            ),
            "INPUT_PARTIAL",
        ),
        (
            ActionDeliveryError(
                "INPUT_BLOCKED_OR_UIPI",
                requested=1,
                inserted=0,
                stage="key",
                integrity={
                    "injector": "medium",
                    "target": "high",
                    "verdict": "proven",
                },
            ),
            "UIPI_DENIED",
        ),
        (
            ActionDeliveryError(
                "INPUT_BLOCKED_OR_UIPI",
                requested=1,
                inserted=0,
                stage="key",
                integrity={
                    "injector": "medium",
                    "target": "high",
                    "verdict": "unknown",
                },
            ),
            "INPUT_BLOCKED_OR_UIPI",
        ),
        (
            ActionDeliveryError(
                "BACKEND_UNAVAILABLE", requested=0, inserted=0, stage="unicode"
            ),
            "BACKEND_UNAVAILABLE",
        ),
    )
    for error, expected_status in cases:
        engine = _engine(
            topology=FakeTopology([1, 1, 1]),
            guard=FakeGuard(prevented=False),
            registry=HeldInputRegistry(),
            verify_fn=lambda before, after, verification: {"matched": True},
        )
        result = engine.execute(
            _plan(),
            deliver_fn=lambda resolved, registry, error=error: (_ for _ in ()).throw(
                error
            ),
            before_fn=lambda: {"private": "before"},
            after_fn=lambda: {"private": "after"},
            backend_resolver=lambda name: (_ for _ in ()).throw(
                AssertionError(f"no backend needed: {name}")
            ),
        )
        assert result.status == expected_status
        assert result.evidence["delivery"] == {
            "requested": error.requested,
            "inserted": error.inserted,
            "stage": error.stage,
        }
        assert "private" not in repr(result.evidence)


def test_non_idempotent_input_is_not_retried_after_ambiguous_delivery() -> None:
    attempts: list[int] = []
    engine = _engine(
        topology=FakeTopology([1, 1, 1, 1]),
        guard=FakeGuard(prevented=False),
        registry=HeldInputRegistry(),
        verify_fn=lambda before, after, verification: {"matched": False},
    )

    def deliver_fn(resolved: Any, registry: HeldInputRegistry) -> None:
        attempts.append(1)
        raise ActionDeliveryError(
            "INPUT_BLOCKED_OR_UIPI", requested=1, inserted=0, stage="mouse"
        )

    result = engine.execute(
        _plan(tool="click", max_retries=1, idempotent=False),
        deliver_fn=deliver_fn,
        before_fn=lambda: {},
        after_fn=lambda: {},
        backend_resolver=lambda name: (_ for _ in ()).throw(
            AssertionError(f"no backend needed: {name}")
        ),
    )
    assert attempts == [1]
    assert result.status == "INPUT_BLOCKED_OR_UIPI"


def test_non_idempotent_requested_retry_is_observational_and_verification_can_disable() -> None:
    attempts: list[int] = []
    verification_calls: list[dict[str, Any] | None] = []
    engine = _engine(
        topology=FakeTopology([1, 1, 1, 1]),
        guard=FakeGuard(prevented=False),
        registry=HeldInputRegistry(),
        verify_fn=lambda before, after, verification: (
            verification_calls.append(verification) or {"matched": False}
        ),
    )

    failed = engine.execute(
        _plan(
            tool="click",
            idempotent=False,
            max_retries=0,
            requested_retries=2,
            requested_retry_interval_ms=15,
        ),
        deliver_fn=lambda _resolved, _registry: attempts.append(1),
        before_fn=lambda: {},
        after_fn=lambda: {},
        backend_resolver=lambda _name: FakeInput(),
    )
    assert attempts == [1]
    assert failed.status == "VERIFICATION_FAILED"
    assert failed.evidence["retry_policy"] == {
        "requested_count": 2,
        "requested_interval_ms": 15,
        "executed_repeats": 0,
        "disposition": "withheld_non_idempotent",
    }

    disabled = engine.execute(
        _plan(verification_enabled=False),
        deliver_fn=lambda _resolved, _registry: None,
        before_fn=lambda: {"private": "before"},
        after_fn=lambda: {"private": "after"},
        backend_resolver=lambda _name: FakeInput(),
    )
    assert disabled.status == "COMPLETED"
    assert disabled.evidence["verdict"] == {"kind": "disabled", "matched": True}
    assert len(verification_calls) == 1
    assert "private" not in repr(disabled.evidence)


def test_engine_applies_focus_and_post_settle_in_canonical_timing_phases() -> None:
    events: list[str] = []

    class SettlingGuard(FakeGuard):
        def focus_settle(self, settle_ms: int) -> None:
            events.append(f"focus:{settle_ms}")

    ticks = iter(value / 1000 for value in range(100))
    engine = VerifiedActionEngine(
        topology=FakeTopology([1, 1, 1]),
        resolver=FakeResolver(),
        target_guard=SettlingGuard(prevented=False),
        registry=HeldInputRegistry(),
        verify_fn=lambda before, after, verification: {"matched": True},
        clock=lambda: next(ticks),
        sleep_fn=lambda seconds: events.append(f"post:{round(seconds * 1000)}"),
    )

    result = engine.execute(
        _plan(focus_settle_ms=12, post_settle_ms=17),
        deliver_fn=lambda _resolved, _registry: events.append("deliver"),
        before_fn=lambda: {},
        after_fn=lambda: {},
        backend_resolver=lambda _name: FakeInput(),
    )

    assert result.status == "COMPLETED"
    assert events == ["focus:12", "deliver", "post:17"]
    assert result.timing["target_guard_ms"] > 0
    assert result.timing["post_wait_ms"] > 0


def test_action_cleanup_releases_only_its_owner_and_has_status_precedence() -> None:
    registry = HeldInputRegistry()
    action_input = FakeInput(fail_at="release")
    other_input = FakeInput()
    registry.mouse_down("right", "other", owner="owner-b")

    def deliver_fn(resolved: Any, scoped_registry: Any) -> None:
        scoped_registry.mouse_down("left", "action")
        action_input.mouse_down()

    engine = _engine(
        topology=FakeTopology([1, 1, 1]),
        guard=FakeGuard(prevented=False),
        registry=registry,
        verify_fn=lambda before, after, verification: {"matched": True},
    )
    result = engine.execute(
        _plan(action_owner="owner-a"),
        deliver_fn=deliver_fn,
        before_fn=lambda: {},
        after_fn=lambda: {},
        backend_resolver=lambda name: action_input if name == "action" else other_input,
    )

    assert result.status == "CLEANUP_INCOMPLETE"
    assert result.held_after["counts"] == {"keys": 0, "buttons": 1}
    assert registry.snapshot(owner="owner-b")["counts"] == {"keys": 0, "buttons": 1}
    assert other_input.calls == []


def test_persistent_held_input_survives_success_then_releases_on_followup() -> None:
    registry = HeldInputRegistry()
    fake_input = FakeInput()
    engine = _engine(
        topology=FakeTopology([1, 1, 1, 1, 1]),
        guard=FakeGuard(prevented=False),
        registry=registry,
        verify_fn=lambda before, after, verification: {"matched": True},
    )

    down = engine.execute(
        _plan(action_owner="public-held-input", preserve_held_input=True),
        deliver_fn=lambda _resolved, scoped: (
            scoped.key_down("a", "fake"),
            fake_input.key_down("a"),
        ),
        before_fn=lambda: {},
        after_fn=lambda: {},
        backend_resolver=lambda _name: fake_input,
    )

    assert down.status == "COMPLETED"
    assert fake_input.calls == ["key_down"]
    assert registry.snapshot(owner="public-held-input")["counts"] == {
        "keys": 1,
        "buttons": 0,
    }

    up = engine.execute(
        _plan(action_owner="public-held-input"),
        deliver_fn=lambda _resolved, scoped: (
            fake_input.key_up("a"),
            scoped.key_up("a", "fake"),
        ),
        before_fn=lambda: {},
        after_fn=lambda: {},
        backend_resolver=lambda _name: fake_input,
    )

    assert up.status == "COMPLETED"
    assert fake_input.calls == ["key_down", "key_up"]
    assert registry.snapshot(owner="public-held-input")["counts"] == {
        "keys": 0,
        "buttons": 0,
    }


def test_security_refusal_precedes_capture_and_cleans_up_owner() -> None:
    from winact_mcp.core.action_engine import InputSecurityError

    calls: list[str] = []
    registry = HeldInputRegistry()
    registry.for_owner("guarded").key_down("ctrl", "fake")
    backend = FakeInput()

    def refuse() -> None:
        raise InputSecurityError("SECURE_DESKTOP_UNAVAILABLE")

    engine = VerifiedActionEngine(
        topology=FakeTopology([1]), resolver=FakeResolver(), target_guard=FakeGuard(),
        registry=registry, input_preflight=refuse,
        verify_fn=lambda *args: {"matched": True},
    )
    result = engine.execute(
        _plan(action_owner="guarded", force=True),
        deliver_fn=lambda *args: calls.append("delivery"),
        before_fn=lambda: calls.append("capture"),
        after_fn=lambda: calls.append("after"), backend_resolver=lambda name: backend,
    )
    assert result.status == "SECURE_DESKTOP_UNAVAILABLE"
    assert calls == []
    assert backend.calls == ["key_up"]
    assert result.held_after["counts"] == {"keys": 0, "buttons": 0}


def test_security_is_rechecked_after_capture_and_before_retry() -> None:
    from winact_mcp.core.action_engine import InputSecurityError

    for refusal_call, expected_deliveries in ((2, 0), (3, 1)):
        checks: list[int] = []
        deliveries: list[str] = []

        def preflight() -> None:
            checks.append(1)
            if len(checks) == refusal_call:
                raise InputSecurityError("INPUT_INTEGRITY_MISMATCH")

        engine = VerifiedActionEngine(
            topology=FakeTopology([1]), resolver=FakeResolver(), target_guard=FakeGuard(),
            registry=HeldInputRegistry(), input_preflight=preflight,
            verify_fn=lambda *args: {"matched": False},
        )
        result = engine.execute(
            _plan(), deliver_fn=lambda *args: deliveries.append("input"),
            before_fn=lambda: None, after_fn=lambda: None,
            backend_resolver=lambda name: FakeInput(),
        )
        assert result.status == "INPUT_INTEGRITY_MISMATCH"
        assert len(deliveries) == expected_deliveries
        assert len(checks) == refusal_call


def test_release_only_plan_ignores_security_preflight() -> None:
    calls: list[str] = []

    def unexpected_check() -> None:
        raise AssertionError("release must stay available")

    engine = VerifiedActionEngine(
        topology=FakeTopology([1]), resolver=FakeResolver(), target_guard=FakeGuard(),
        registry=HeldInputRegistry(), input_preflight=unexpected_check,
        verify_fn=lambda *args: {"matched": True},
    )
    result = engine.execute(
        _plan(tool="key_up", verification_enabled=False),
        deliver_fn=lambda *args: calls.append("key_up"),
        before_fn=lambda: None, after_fn=lambda: None,
        backend_resolver=lambda name: FakeInput(),
    )
    assert result.status == "COMPLETED"
    assert calls == ["key_up"]


def test_failed_security_probe_has_bounded_unknown_status() -> None:
    def failed_probe() -> None:
        raise RuntimeError("private backend detail")

    engine = VerifiedActionEngine(
        topology=FakeTopology([1]), resolver=FakeResolver(), target_guard=FakeGuard(),
        registry=HeldInputRegistry(), input_preflight=failed_probe,
        verify_fn=lambda *args: {"matched": True},
    )
    result = engine.execute(
        _plan(), deliver_fn=lambda *args: None, before_fn=lambda: None,
        after_fn=lambda: None, backend_resolver=lambda name: FakeInput(),
    )
    assert result.status == "INPUT_SECURITY_STATE_UNKNOWN"
    assert "private" not in repr(result)
