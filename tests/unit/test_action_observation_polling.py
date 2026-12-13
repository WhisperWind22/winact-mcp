from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from winact_mcp.core.action_engine import ActionPlan, TargetGuard, VerifiedActionEngine
from winact_mcp.state.input_state import HeldInputRegistry


class Clock:
    def __init__(self, *, advances: bool = True) -> None:
        self.now = 0.0
        self.advances = advances
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        if self.advances:
            self.now += seconds


def run_observation(
    clock: Clock,
    observe: Any,
    *,
    timeout_ms: int = 500,
    post_settle_ms: int = 0,
    generations: tuple[int, ...] = (1,),
    topology_state: dict[str, int] | None = None,
) -> tuple[Any, list[str]]:
    deliveries: list[str] = []
    reads = 0

    def snapshot() -> Any:
        nonlocal reads
        if topology_state is not None:
            return SimpleNamespace(generation=topology_state["generation"])
        generation = generations[min(reads, len(generations) - 1)]
        reads += 1
        return SimpleNamespace(generation=generation)

    engine = VerifiedActionEngine(
        topology=SimpleNamespace(snapshot=snapshot),
        resolver=None,
        target_guard=TargetGuard(active_window_fn=dict, hit_test_fn=lambda *_: {}),
        registry=HeldInputRegistry(),
        verify_fn=lambda _before, after, _condition: {"kind": "changed", "matched": after},
        clock=clock,
        sleep_fn=clock.sleep,
    )

    def deliver(_point: Any, _registry: Any) -> dict[str, Any]:
        deliveries.append("click")
        return {"delivery": {"requested": 2, "inserted": 2, "stage": "mouse"}}

    result = engine.execute(
        ActionPlan(
            tool="click",
            verification_timeout_ms=timeout_ms,
            verification_poll_interval_ms=50,
            post_settle_ms=post_settle_ms,
            max_retries=0,
            requested_retries=3,
            idempotent=False,
        ),
        deliver_fn=deliver,
        before_fn=lambda: False,
        after_fn=observe,
        backend_resolver=lambda _name: None,
    )
    return result, deliveries


def test_delayed_change_is_observed_without_redelivering_input() -> None:
    clock = Clock()
    result, deliveries = run_observation(
        clock, lambda: clock.now >= 0.22, post_settle_ms=120,
    )
    assert result.status == "COMPLETED"
    assert deliveries == ["click"]
    assert 0.22 <= clock.now < 0.5
    assert result.evidence["after"] is True
    assert result.evidence["observation"]["samples"] >= 3
    assert result.evidence["observation"]["deadline_reached"] is False


def test_observation_timeout_keeps_delivery_evidence_and_never_replays_click() -> None:
    clock = Clock()
    result, deliveries = run_observation(clock, lambda: False)
    assert result.status == "VERIFICATION_FAILED"
    assert deliveries == ["click"]
    assert clock.now == pytest.approx(0.5)
    assert result.evidence["delivery_completed"] is True
    assert result.evidence["delivery"] == {"requested": 2, "inserted": 2, "stage": "mouse"}
    assert result.evidence["observation"]["samples"] <= 11
    assert result.evidence["observation"]["deadline_reached"] is True
    assert result.cleanup["remaining_count"] == 0


def test_transient_missing_observation_can_recover_without_new_input() -> None:
    clock = Clock()
    result, deliveries = run_observation(clock, lambda: True if clock.now >= 0.1 else None)
    assert result.status == "COMPLETED"
    assert deliveries == ["click"]
    assert result.evidence["after"] is True


def test_final_missing_evidence_remains_unverified() -> None:
    clock = Clock()
    result, deliveries = run_observation(clock, lambda: False if clock.now < 0.1 else None)
    assert result.status == "UNVERIFIED"
    assert deliveries == ["click"]
    assert result.evidence["after"] is None
    assert result.evidence["verdict"]["matched"] is None


def test_nonadvancing_clock_cannot_create_unbounded_observation_loop() -> None:
    clock = Clock(advances=False)
    result, deliveries = run_observation(clock, lambda: False)
    assert result.status == "VERIFICATION_FAILED"
    assert deliveries == ["click"]
    assert result.evidence["observation"]["samples"] <= 11
    assert len(clock.sleeps) <= 10


def test_zero_observation_budget_retains_single_sample_behavior() -> None:
    clock = Clock()
    result, deliveries = run_observation(clock, lambda: False, timeout_ms=0)
    assert result.status == "VERIFICATION_FAILED"
    assert deliveries == ["click"]
    assert clock.sleeps == []
    assert result.evidence["observation"]["samples"] == 1


def test_topology_change_stops_repeated_observation_without_new_delivery() -> None:
    clock = Clock()
    result, deliveries = run_observation(
        clock, lambda: clock.now >= 0.05, generations=(1, 1, 2),
    )
    assert result.status == "TOPOLOGY_CHANGED"
    assert deliveries == ["click"]
    assert result.evidence["delivery_completed"] is True


@pytest.mark.parametrize("change_at", [0.0, 0.05])
def test_topology_change_during_capture_cannot_verify_action(change_at: float) -> None:
    clock = Clock()
    topology_state = {"generation": 1}

    def observe() -> bool:
        if clock.now >= change_at:
            topology_state["generation"] = 2
            return True
        return False

    result, deliveries = run_observation(clock, observe, topology_state=topology_state)
    assert result.status == "TOPOLOGY_CHANGED"
    assert result.evidence["delivery_completed"] is True
    assert deliveries == ["click"]
