from __future__ import annotations

import asyncio
from threading import Event, Thread
from types import SimpleNamespace
import pytest

from winact_mcp.core.action_engine import VerifiedActionEngine
from winact_mcp.server import create_app
from winact_mcp.state.control_state import ControlLeaseManager
from winact_mcp.state.input_state import HeldInputRegistry
from winact_mcp.tools.context import ToolContext
from winact_mcp.tools.input import tool_handlers


class Input:
    name = "fake"

    def __init__(self):
        self.down = []
        self.up = []
        self.released = Event()
        self.fail_release = False

    def key_down(self, key):
        self.down.append(key)

    def click(self, x=None, y=None, **kwargs):
        self.down.append((x, y))

    def key_up(self, key):
        if self.fail_release:
            raise OSError("private error sentinel")
        self.up.append(key)
        self.released.set()


def context(clock=None):
    backend = Input()
    registry = HeldInputRegistry()
    lease = ControlLeaseManager(**({"clock": clock} if clock else {}))
    engine = VerifiedActionEngine(
        topology=SimpleNamespace(snapshot=lambda: SimpleNamespace(generation=1)),
        resolver=None,
        target_guard=SimpleNamespace(check_active=lambda **_: ({"window": {"hwnd": 42}}, {"prevented": False})),
        registry=registry,
        lease=lease,
        verify_fn=lambda *_: {"matched": True},
    )
    ctx = ToolContext(backends={"input": backend, "input_registry": registry,
                                "active_window": lambda: {"hwnd": 42},
                                "control_lease": lease, "action_engine": engine})
    create_app(context=ctx)
    return ctx, backend, registry, lease, tool_handlers(ctx)


def test_http_persistent_hold_requires_lease_even_when_other_input_does_not():
    ctx, backend, registry, lease, handlers = context()
    try:
        result = handlers["key_down"]("shift", require_control_lease=False)
        assert result.error == "control_lease_required"
        assert backend.down == []
        assert registry.snapshot()["counts"]["keys"] == 0
    finally:
        if hasattr(lease, "close"):
            lease.close()


def test_idle_expiry_releases_without_status_or_new_request():
    ctx, backend, registry, lease, handlers = context()
    try:
        acquired = handlers["control_lease_acquire"](owner="first", ttl_ms=100)
        token = acquired.data["lease"]["token"]
        assert handlers["key_down"]("shift", control_lease_token=token).status == "ok"
        assert backend.released.wait(1), "expiry must release input without another request"
        assert backend.up == ["shift"]
        assert registry.snapshot()["counts"]["keys"] == 0
    finally:
        if hasattr(lease, "close"):
            lease.close()


def test_renewal_keeps_held_inputs_until_the_new_deadline():
    now = 10.0
    ctx, backend, registry, lease, handlers = context(clock=lambda: now)
    try:
        token = handlers["control_lease_acquire"](owner="first", ttl_ms=1000).data["lease"]["token"]
        assert handlers["key_down"]("shift", control_lease_token=token).status == "ok"
        held = registry.snapshot()
        now = 10.5
        renewed = handlers["control_lease_acquire"](renew_token=token, ttl_ms=2000)
        assert renewed.data["status"] == "renewed"
        now = 11.5
        lease.check_expiry()
        assert registry.snapshot() == held and not backend.up
        now = 12.5
        assert handlers["control_lease_acquire"](renew_token=token).data["reason"] == "expired"
        assert handlers["control_lease_acquire"](owner="next").data["status"] == "acquired"
        assert backend.up == ["shift"]
        assert registry.snapshot()["counts"]["keys"] == 0
    finally:
        lease.close()


def test_release_and_force_replacement_clean_previous_owner():
    for replace in (False, True):
        ctx, backend, registry, lease, handlers = context()
        try:
            acquired = handlers["control_lease_acquire"](owner="first")
            token = acquired.data["lease"]["token"]
            assert handlers["key_down"]("shift", control_lease_token=token).status == "ok"
            held_owner = registry.snapshot()["keys"][0]["owner"]
            assert held_owner != "public-held-input"
            assert held_owner != token
            if replace:
                result = handlers["control_lease_acquire"](owner="second", force=True)
                assert result.data["status"] == "acquired"
            else:
                result = handlers["control_lease_release"](token=token)
                assert result.data["status"] == "released"
            assert backend.up == ["shift"]
            assert registry.snapshot()["counts"]["keys"] == 0
        finally:
            if hasattr(lease, "close"):
                lease.close()


def test_failed_cleanup_blocks_handoff_until_release_succeeds():
    now = [10.0]
    ctx, backend, registry, lease, handlers = context(clock=lambda: now[0])
    try:
        acquired = handlers["control_lease_acquire"](owner="first", ttl_ms=1000)
        token = acquired.data["lease"]["token"]
        assert handlers["key_down"]("shift", control_lease_token=token).status == "ok"
        backend.fail_release = True
        now[0] += 2
        refused = handlers["control_lease_acquire"](owner="second", force=True)
        assert refused.data["status"] != "acquired"
        assert refused.data["reason"] == "cleanup_incomplete"
        assert registry.snapshot()["counts"]["keys"] == 1
        backend.fail_release = False
        assert handlers["control_lease_acquire"](owner="second").data["status"] == "acquired"
        assert registry.snapshot()["counts"]["keys"] == 0
    finally:
        if hasattr(lease, "close"):
            lease.close()


def test_unavailable_monitor_geometry_denies_click_but_allows_key_release(monkeypatch):
    from winact_mcp.backends import desktop_security, win32
    from winact_mcp.runtime import RuntimeConfig, RuntimePolicy, build_tool_context
    from winact_mcp.tools import input as input_tools

    def fail(**kwargs):
        raise OSError("private display sentinel")

    monkeypatch.setattr(win32, "Win32MonitorEnumerator", fail)
    monkeypatch.setattr(desktop_security, "assert_input_allowed", lambda: None)
    ctx = build_tool_context(RuntimeConfig(platform_name="Linux", require_control_lease=False))
    ctx.policy = RuntimePolicy(input_enabled=True)
    backend = Input()
    ctx.backends["input"] = backend
    result = input_tools.click(ctx, x=100, y=100, verify=False)
    assert result.status != "ok"
    assert result.data["status"] == "TOPOLOGY_UNAVAILABLE"
    assert backend.down == []
    ctx.backends["input_registry"].key_down("shift", "fake", owner="public-held-input")
    assert input_tools.key_up(ctx, "shift").status == "ok"
    assert backend.up == ["shift"]
    assert ctx.backends["input_registry"].snapshot()["counts"]["keys"] == 0


@pytest.fixture(params=[True, False], ids=["engine", "direct"])
def tap_runtime(request):
    now = [100.0]
    ctx, backend, registry, lease, handlers = context(clock=lambda: now[0])
    if not request.param:
        del ctx.backends["action_engine"]
    try:
        yield ctx, backend, registry, handlers, now
    finally:
        lease.close()


@pytest.mark.parametrize("duration", [-1, 60_001, 1.5, True])
def test_tap_rejects_unbounded_or_invalid_hold_before_press(tap_runtime, duration):
    _, backend, registry, handlers, _ = tap_runtime
    result = handlers["tap"]("shift", duration_ms=duration)
    assert result.error == "tap_duration_ms_out_of_bounds"
    assert backend.down == backend.up == []
    assert not any(registry.snapshot()["counts"].values())


@pytest.mark.parametrize("held", ["key", "button"])
def test_tap_never_disturbs_existing_input(tap_runtime, held):
    _, backend, registry, handlers, _ = tap_runtime
    if held == "key":
        registry.key_down("shift", "fake", owner="other")
    else:
        registry.mouse_down("left", "fake", owner="other")
    before = registry.snapshot()
    assert handlers["tap"]("shift", duration_ms=100, force=True).error == "held_input"
    assert registry.snapshot() == before
    assert backend.down == backend.up == []


def test_timed_tap_needs_an_observable_foreground(tap_runtime):
    ctx, backend, _, handlers, _ = tap_runtime
    ctx.backends["active_window"] = lambda: {}
    assert handlers["tap"]("shift", duration_ms=1, force=True).error == "foreground_unavailable"
    assert backend.down == backend.up == []


@pytest.mark.parametrize("foreground", [{"hwnd": 43}, {}])
def test_tap_focus_loss_releases_once_without_replay(tap_runtime, foreground):
    ctx, backend, registry, handlers, _ = tap_runtime
    waits = []

    def lose_focus(seconds):
        waits.append(seconds)
        ctx.backends["active_window"] = lambda: foreground

    ctx.backends["sleep"] = lose_focus
    result = handlers["tap"]("shift", duration_ms=60_000, force=True)
    assert result.error == "target_mismatch"
    assert result.data["evidence"]["delivery"]["inserted"] == 1
    assert waits == [0.05]
    assert backend.down == backend.up == ["shift"]
    assert not any(registry.snapshot()["counts"].values())


def test_tap_stops_at_lease_expiry_and_does_not_duplicate_release(tap_runtime):
    ctx, backend, registry, handlers, now = tap_runtime
    token = handlers["control_lease_acquire"](ttl_ms=5000).data["lease"]["token"]
    ctx.config["require_control_lease"] = True
    waits = []

    def expire(seconds):
        waits.append(seconds)
        now[0] += 6

    ctx.backends["sleep"] = expire
    result = handlers["tap"]("shift", duration_ms=60_000, control_lease_token=token)
    assert result.error == "control_lease_expired"
    assert token not in result.model_dump_json()
    assert waits == [0.05]
    assert backend.down == backend.up == ["shift"]
    assert not any(registry.snapshot()["counts"].values())


def test_tap_disconnect_does_not_repeat_coordinator_release(tap_runtime, monkeypatch):
    from winact_mcp.tools import input as input_tools

    ctx, backend, registry, handlers, _ = tap_runtime
    monkeypatch.setattr(input_tools, "_server_action_owner", lambda: "session")
    waits = []

    def disconnect(seconds):
        waits.append(seconds)
        ctx.backends["disconnect_recovery"].release_owner("session")

    ctx.backends["sleep"] = disconnect
    result = handlers["tap"]("shift", duration_ms=60_000)
    assert result.status == "error"
    assert waits == [0.05]
    assert backend.down == backend.up == ["shift"]
    assert not any(registry.snapshot()["counts"].values())


def test_tap_cancellation_propagates_only_after_release(tap_runtime):
    ctx, backend, registry, handlers, _ = tap_runtime

    def cancel(_):
        raise asyncio.CancelledError

    ctx.backends["sleep"] = cancel
    with pytest.raises(asyncio.CancelledError):
        handlers["tap"]("shift", duration_ms=1000)
    assert backend.down == backend.up == ["shift"]
    assert not any(registry.snapshot()["counts"].values())


def test_tap_failed_release_stays_tracked_for_recovery(tap_runtime):
    ctx, backend, registry, handlers, _ = tap_runtime
    backend.fail_release = True
    ctx.backends["sleep"] = lambda _: ctx.backends.update(active_window=lambda: {})
    result = handlers["tap"]("shift", duration_ms=1000)
    assert result.error == "target_mismatch"
    assert registry.snapshot()["counts"]["keys"] == 1
    backend.fail_release = False
    handlers["stop_all_input"](release_common=False)
    assert backend.down == backend.up == ["shift"]
    assert not any(registry.snapshot()["counts"].values())


def test_long_tap_wait_releases_at_expiry_and_finishes_early():
    ctx, backend, registry, lease, handlers = context()
    try:
        handlers["control_lease_acquire"](ttl_ms=100)
        result = []
        worker = Thread(target=lambda: result.append(handlers["tap"]("shift", duration_ms=60_000)))
        worker.start()
        worker.join(1)
        assert not worker.is_alive(), "long input waits must cooperate with lease expiry"
        assert backend.released.is_set()
        assert result[0].status == "error"
        assert registry.snapshot()["counts"]["keys"] == 0
    finally:
        lease.close()


@pytest.mark.parametrize("release_on_error", [False, True])
def test_script_expiry_during_wait_prevents_next_hold_even_without_error_cleanup(release_on_error):
    from winact_mcp.extensions.wow import tool_handlers as wow_handlers

    ctx, backend, registry, lease, handlers = context()
    ctx.policy = SimpleNamespace(allow_tool=lambda *_: True)
    try:
        acquired = handlers["control_lease_acquire"](ttl_ms=100)
        token = acquired.data["lease"]["token"]
        registry.key_down("ctrl", "fake", owner="other-session")
        results = []
        worker = Thread(target=lambda: results.append(wow_handlers(ctx)["play_script"](
            [{"op": "down", "key": "shift"}, {"op": "sleep", "ms": 60_000},
             {"op": "down", "key": "ctrl"}],
            control_lease_token=token, release_on_error=release_on_error,
        )))
        worker.start()
        worker.join(1)
        assert not worker.is_alive(), "script waits must not defer TTL release"
        assert backend.down == ["shift"]
        assert "shift" in backend.up
        assert "ctrl" not in backend.up
        assert results[0].status == "error"
        assert registry.snapshot()["keys"][0]["key"] == "ctrl"
        assert registry.snapshot()["counts"]["keys"] == 1
    finally:
        lease.close()
