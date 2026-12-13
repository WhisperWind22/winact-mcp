from __future__ import annotations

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
        target_guard=SimpleNamespace(check_active=lambda **_: ({}, {"prevented": False})),
        registry=registry,
        lease=lease,
        verify_fn=lambda *_: {"matched": True},
    )
    ctx = ToolContext(backends={"input": backend, "input_registry": registry,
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
