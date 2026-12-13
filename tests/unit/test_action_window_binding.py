"""Explicit HWND bindings must survive title changes and focus races."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from winact_mcp.core.action_engine import (
    ActionPlan,
    TargetGuard,
    VerifiedActionEngine,
    evaluate_mismatch,
)
from winact_mcp.state.input_state import HeldInputRegistry


@pytest.mark.parametrize("expected_hwnd", [100, 101])
def test_hwnd_binding_accepts_matching_root_or_child(expected_hwnd: int) -> None:
    decision = evaluate_mismatch(
        hit={"window": {"hwnd": 101, "title": "Changed title"}, "root_window": {"hwnd": 100}},
        expected_app=None, expected_window=None, expected_hwnd=expected_hwnd,
        fail_on_mismatch=False,
    )
    assert decision["prevented"] is False


@pytest.mark.parametrize("observed", [None, {}, {"window": {}}, {"window": {"hwnd": 200}}])
def test_hwnd_binding_cannot_be_bypassed_by_force_or_disabled_title_policy(observed: Any) -> None:
    decision = evaluate_mismatch(
        hit=observed, expected_app=None, expected_window=None, expected_hwnd=100,
        fail_on_mismatch=False, force=True,
    )
    assert decision["mismatch"] is True
    assert decision["prevented"] is True
    assert decision["force_bypassed"] is False


@pytest.mark.parametrize("expected_hwnd", [True, False, 0, -1, 100.5, "100"])
def test_hwnd_binding_rejects_invalid_target_handles(expected_hwnd: Any) -> None:
    decision = evaluate_mismatch(
        hit={"window": {"hwnd": 100}}, expected_app=None, expected_window=None,
        expected_hwnd=expected_hwnd, fail_on_mismatch=False, force=True,
    )
    assert decision["prevented"] is True


@pytest.mark.parametrize("coordinate_target", [False, True])
def test_engine_rechecks_explicit_target_after_capture_before_any_delivery(coordinate_target: bool) -> None:
    actual = {"hwnd": 100}
    attempts: list[str] = []
    guard = TargetGuard(
        active_window_fn=lambda: dict(actual),
        hit_test_fn=lambda _x, _y: {"window": dict(actual)},
    )
    engine = VerifiedActionEngine(
        topology=SimpleNamespace(snapshot=lambda: SimpleNamespace(generation=1)),
        resolver=SimpleNamespace(resolve=lambda _request, _snapshot: SimpleNamespace(
            ok=True, resolved=SimpleNamespace(x=10, y=20),
        )),
        target_guard=guard, registry=HeldInputRegistry(),
        verify_fn=lambda *_args: {"matched": True},
    )

    def before() -> dict[str, Any]:
        actual["hwnd"] = 200
        return {}

    result = engine.execute(
        ActionPlan(tool="click" if coordinate_target else "type_text", expected_hwnd=100,
                   coordinates=object() if coordinate_target else None, max_retries=0),
        deliver_fn=lambda *_args: attempts.append("delivered"),
        before_fn=before, after_fn=dict, backend_resolver=lambda _name: object(),
    )

    assert result.status == "TARGET_MISMATCH"
    assert result.evidence["decision"]["prevented"] is True
    assert result.evidence["delivery_attempted"] is False
    assert attempts == []
