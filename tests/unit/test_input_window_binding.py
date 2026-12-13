"""An explicit HWND must bind real input, including same-process windows."""

from __future__ import annotations

import pytest

from winact_mcp.core.action_engine import (
    ActionTargetMismatchError,
    TargetGuard,
    VerifiedActionEngine,
)
from winact_mcp.core.display_topology import (
    CoordinateResolver,
    DisplayTopologyService,
)
from winact_mcp.runtime import _action_engine_verify_fn
from winact_mcp.state.control_state import ControlLeaseManager
from winact_mcp.state.input_state import HeldInputRegistry
from winact_mcp.tools.context import ToolContext
from winact_mcp.tools.input import click, control_lease_acquire, type_text


class DesktopInput:
    name = "fixture"

    def __init__(self):
        self.calls = []

    def click(self, x=None, y=None, *, clicks=1, interval=0, button="left"):
        self.calls.append(("click", x, y, clicks, button))

    def mouse_up(self, x=None, y=None, *, button="left"):
        self.calls.append(("mouse_up", button))

    def type_text(self, text):
        self.calls.append(("type_text", text))

    def key_up(self, key):
        self.calls.append(("key_up", key))


def make_context(*, use_engine, handles=(100,), missing=False, lease=None):
    backend = DesktopInput()
    registry = HeldInputRegistry()
    observations = []

    def active():
        index = min(len(observations), len(handles) - 1)
        observations.append(index)
        if missing:
            return {}
        return {"hwnd": handles[index], "title": "Navigation changes this title", "process": "browser.exe"}

    def point(x, y):
        root = active()
        child = {**root, "hwnd": 101} if root else {}
        return {"window": child, "root_window": root}

    guard = TargetGuard(active_window_fn=active, hit_test_fn=point)
    context = ToolContext(backends={
        "input": backend,
        "input_registry": registry,
        "active_window": active,
        "hit_test": point,
        "target_guard": guard,
        "sleep": lambda _: None,
    })
    if lease is not None:
        context.backends["control_lease"] = lease
    if use_engine:
        topology = DisplayTopologyService(enumerate_fn=lambda: {
            "virtual": {"left": 0, "top": 0, "width": 800, "height": 600},
            "monitors": [{"bounds": (0, 0, 800, 600), "primary": True, "device": "fixture"}],
        })
        context.backends["action_engine"] = VerifiedActionEngine(
            topology=topology,
            resolver=CoordinateResolver(),
            target_guard=guard,
            registry=registry,
            lease=lease,
            verify_fn=_action_engine_verify_fn,
            sleep_fn=lambda _: None,
        )
    return context, backend, registry


def invoke(context, tool, **kwargs):
    if tool == "click":
        return click(context, x=20, y=30, verify=False, **kwargs)
    return type_text(context, "fixture text", verify=False, **kwargs)


@pytest.mark.parametrize("use_engine", [False, True])
@pytest.mark.parametrize("tool", ["click", "type_text"])
def test_explicit_hwnd_blocks_other_window_even_with_force(use_engine, tool):
    context, backend, registry = make_context(use_engine=use_engine, handles=(200,))
    result = invoke(context, tool, hwnd=100, expected_app="browser.exe", force=True)
    assert result.status == "policy_denied"
    assert result.error == "target_mismatch"
    assert backend.calls == []
    assert registry.snapshot()["counts"] == {"keys": 0, "buttons": 0}


@pytest.mark.parametrize("use_engine", [False, True])
@pytest.mark.parametrize("tool", ["click", "type_text"])
def test_explicit_hwnd_accepts_same_window_after_title_changes(use_engine, tool):
    context, backend, _ = make_context(use_engine=use_engine)
    result = invoke(context, tool, hwnd=100)
    assert result.status == "ok"
    assert backend.calls == ([("click", 20, 30, 1, "left")] if tool == "click" else [("type_text", "fixture text")])


@pytest.mark.parametrize("use_engine", [False, True])
@pytest.mark.parametrize("tool", ["click", "type_text"])
def test_explicit_hwnd_requires_trustworthy_window_observation(use_engine, tool):
    context, backend, _ = make_context(use_engine=use_engine, missing=True)
    result = invoke(context, tool, hwnd=100)
    assert result.status == "policy_denied"
    assert result.error == "target_mismatch"
    assert backend.calls == []


@pytest.mark.parametrize("hwnd", [0, -1, True, "100", 100.5])
@pytest.mark.parametrize("tool", ["click", "type_text"])
def test_explicit_hwnd_rejects_malformed_or_zero_handle(hwnd, tool):
    context, backend, _ = make_context(use_engine=False)
    result = invoke(context, tool, hwnd=hwnd)
    assert result.status == "error"
    assert result.error == "invalid_hwnd"
    assert backend.calls == []


@pytest.mark.parametrize("use_engine", [False, True])
@pytest.mark.parametrize("coordinates", [{}, {"x": 20}, {"y": 30}])
def test_bound_click_needs_both_coordinates_to_check_its_actual_target(use_engine, coordinates):
    context, backend, _ = make_context(use_engine=use_engine)
    result = click(context, hwnd=100, verify=False, **coordinates)
    assert result.status == "error"
    assert result.error == "hwnd_requires_coordinates"
    assert backend.calls == []


@pytest.mark.parametrize("tool", ["click", "type_text"])
def test_engine_rechecks_bound_window_after_initial_guard(tool):
    context, backend, registry = make_context(use_engine=True, handles=(100, 100, 200))
    result = invoke(context, tool, hwnd=100)
    assert result.status == "policy_denied"
    assert result.error == "target_mismatch"
    assert backend.calls == []
    assert registry.snapshot()["counts"] == {"keys": 0, "buttons": 0}


class SwitchingInput(DesktopInput):
    """Record actual destination windows and move focus at a native boundary."""

    def __init__(self, target, switch_after):
        super().__init__()
        self.target = target
        self.switch_after = switch_after
        self.effects = []
        self.releases = []

    def _effect(self, operation, value):
        self.effects.append((operation, self.target[0], value))
        if self.switch_after == operation:
            self.target[0] = 200

    def hotkey(self, *keys):
        self._effect("hotkey", keys)

    def key_down(self, key):
        self._effect("key_down", key)

    def key_up(self, key):
        self.releases.append(("key_up", self.target[0], key))

    def type_text(self, text):
        self._effect("type_text", text)

    def click(self, x=None, y=None, *, clicks=1, interval=0, button="left"):
        for _ in range(clicks):
            self._effect("click", (x, y, button))

    def mouse_up(self, x=None, y=None, *, button="left"):
        self.releases.append(("mouse_up", self.target[0], button))


@pytest.mark.parametrize("use_engine", [False, True], ids=["direct", "engine"])
@pytest.mark.parametrize(("switch_after", "inserted"), [("hotkey", 4), ("key_down", 6)])
def test_bound_clear_first_stops_before_next_effect_after_focus_changes(
    use_engine, switch_after, inserted
):
    target = [100]
    lease = ControlLeaseManager()
    context, _, registry = make_context(use_engine=use_engine, handles=target, lease=lease)
    backend = SwitchingInput(target, switch_after)
    context.backends["input"] = backend
    try:
        assert control_lease_acquire(context, owner="fixture").data["status"] == "acquired"

        result = type_text(context, "replacement", hwnd=100, clear_first=True,
                           verify=False, force=True)

        assert all(effect[1] == 100 for effect in backend.effects)
        assert not any(effect[0] == "type_text" for effect in backend.effects)
        assert result.status == "policy_denied"
        assert result.error == "target_mismatch"
        assert result.data["target_decision"]["prevented"] is True
        assert result.data["hit"]["root_window"]["hwnd"] == 200
        delivery = result.data["action_receipt"]["delivery"]
        assert delivery["requested"] == inserted
        assert delivery["inserted"] == inserted
        assert result.data["evidence"]["delivery_attempted"] is True
        assert result.data["evidence"]["delivery_completed"] is False
        assert registry.snapshot()["counts"] == {"keys": 0, "buttons": 0}
        if switch_after == "key_down":
            assert backend.releases == [("key_up", 200, "delete")]
        else:
            assert backend.releases == []
    finally:
        lease.close()


@pytest.mark.parametrize("use_engine", [False, True], ids=["direct", "engine"])
@pytest.mark.parametrize("switch_after", ["click", "wait"])
def test_bound_repeated_click_rechecks_target_after_each_click_and_wait(
    use_engine, switch_after
):
    target = [100]
    lease = ControlLeaseManager()
    context, _, registry = make_context(use_engine=use_engine, handles=target, lease=lease)
    backend = SwitchingInput(target, switch_after)
    context.backends["input"] = backend
    if switch_after == "wait":
        context.backends["sleep"] = lambda _: target.__setitem__(0, 200)
    try:
        assert control_lease_acquire(context, owner="fixture").data["status"] == "acquired"

        result = click(context, x=20, y=30, hwnd=100, clicks=2, interval=0.1,
                       verify=False, force=True)

        assert backend.effects == [("click", 100, (20, 30, "left"))]
        assert result.status == "policy_denied"
        assert result.error == "target_mismatch"
        assert result.data["target_decision"]["prevented"] is True
        assert result.data["hit"]["root_window"]["hwnd"] == 200
        assert result.data["action_receipt"]["delivery"] == {
            "requested": 2, "inserted": 2, "stage": "mouse",
        }
        assert result.data["evidence"]["delivery_attempted"] is True
        assert result.data["evidence"]["delivery_completed"] is False
        assert registry.snapshot()["counts"] == {"keys": 0, "buttons": 0}
    finally:
        lease.close()


@pytest.mark.parametrize("use_engine", [False, True], ids=["direct", "engine"])
def test_backend_target_refusal_keeps_type_and_completed_clear_prefix(use_engine):
    target = [100]
    context, _, registry = make_context(use_engine=use_engine, handles=target)

    class BoundaryRefusal(SwitchingInput):
        def type_text(self, text):
            target[0] = 200
            raise ActionTargetMismatchError(
                hit={"window": {"hwnd": 200}, "root_window": {"hwnd": 200}},
                decision={"prevented": True, "mismatch": True, "reasons": ["hwnd"]},
                stage="unicode",
            )

    backend = BoundaryRefusal(target, switch_after=None)
    context.backends["input"] = backend

    result = type_text(context, "replacement", hwnd=100, clear_first=True, verify=False)

    assert result.status == "policy_denied"
    assert result.error == "target_mismatch"
    assert result.data["action_receipt"]["delivery"] == {
        "requested": 6, "inserted": 6, "stage": "unicode",
    }
    assert result.data["hit"]["root_window"]["hwnd"] == 200
    assert registry.snapshot()["counts"] == {"keys": 0, "buttons": 0}
