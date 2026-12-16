from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from winact_mcp.core.action_engine import (
    ActionResult,
    InputSecurityError,
    VerifiedActionEngine,
)
from winact_mcp.core.display_topology import DisplayTopologyUnavailable
from winact_mcp.runtime import _action_engine_verify_fn
from winact_mcp.state.input_state import HeldInputRegistry
from winact_mcp.tools import windows
from winact_mcp.tools.context import ToolContext


class Policy:
    def __init__(self, allowed: bool) -> None:
        self.allowed = allowed
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def allow_tool(self, name: str, arguments: dict[str, Any]) -> bool:
        self.calls.append((name, arguments))
        return self.allowed


class WinBackend:
    def __init__(self) -> None:
        self.ops: list[tuple[int, str, bool]] = []
        self.launches: list[dict[str, Any]] = []

    def list_windows(self, **kwargs):
        return [{"hwnd": 1, "title": "Editor", "process": "editor.exe"}]

    def active_window(self):
        return {"hwnd": 1, "title": "Editor", "process": "editor.exe"}

    def window_state(self, hwnd: int):
        return {"hwnd": hwnd, "visible": True, "foreground": True}

    def hit_test(self, x: int, y: int):
        return {"point": [x, y], "window": {"hwnd": 1}}

    def uia_snapshot(self, **kwargs):
        return [{"name": "Root", "children": []}]

    def launch_app(self, **kwargs):
        self.launches.append(kwargs)
        return {"pid": 123, "target": kwargs["target"], "args": kwargs["args"]}

    def window_op(self, hwnd: int, *, op: str, force: bool = False):
        self.ops.append((hwnd, op, force))
        return {
            "before": {"visible": True},
            "after": {"visible": op != "close"},
            "error": None,
        }


class RecordingEngine:
    """A narrow engine fake that exercises tool-provided action callbacks."""

    def __init__(self, status: str = "COMPLETED") -> None:
        self.status = status
        self.plans: list[Any] = []

    def execute(self, plan, *, deliver_fn, before_fn, after_fn, backend_resolver):
        self.plans.append(plan)
        before = before_fn()
        deliver_fn(None, None)
        after = after_fn()
        return ActionResult(
            status=self.status,
            evidence={
                "before": before,
                "after": after,
                "verdict": {"matched": self.status == "COMPLETED"},
            },
            held_after={},
            release_errors=[],
            timing={"total_ms": 1},
        )


def ctx(policy: Policy | None = None, *, engine: RecordingEngine | None = None) -> ToolContext:
    engine = engine or RecordingEngine()
    backends: dict[str, Any] = {"windows": WinBackend()}
    backends["action_engine"] = engine
    return ToolContext(backends=backends, policy=policy)


class NoObservationBackend(WinBackend):
    window_state = None


def real_engine() -> VerifiedActionEngine:
    class Topology:
        @staticmethod
        def snapshot() -> Any:
            return type("Snapshot", (), {"generation": 1})()

    class Guard:
        @staticmethod
        def check_active(**_kwargs: Any) -> tuple[dict[str, Any], dict[str, bool]]:
            return {}, {"prevented": False}

    return VerifiedActionEngine(
        topology=Topology(),
        resolver=object(),
        target_guard=Guard(),
        registry=HeldInputRegistry(),
        verify_fn=lambda _before, _after, _settings: {"matched": True},
    )


def test_windows_read_handlers_use_injected_backend() -> None:
    c = ctx()
    assert windows.window_list(c).data["count"] == 1
    assert windows.active_window(c).data["window"]["hwnd"] == 1
    assert windows.hit_test(c, 4, 7).data["hit"]["point"] == [4, 7]
    snapshot = windows.uia_snapshot(c).data
    assert snapshot["count"] == 1
    assert set(snapshot["windows"][0]) == {
        "control_type", "class_name", "native_window_handle", "process_id",
        "bounding_rect", "is_enabled", "is_offscreen", "has_keyboard_focus",
        "children", "truncated", "truncation_reasons",
    }
    assert "name" not in snapshot["windows"][0]
    assert windows.window_minimize(c, 1).data["op"] == "minimize"
    assert windows.window_restore(c, 1).data["op"] == "restore"
    assert windows.window_maximize(c, 1).data["op"] == "maximize"
    assert windows.window_foreground(c, 1).data["op"] == "foreground"
    assert windows.window_activate(c, 1).data["op"] == "foreground"


@pytest.mark.parametrize("tool", ["window_activate", "launch_app"])
@pytest.mark.parametrize(
    ("action_status", "envelope_status"),
    [
        ("SECURE_DESKTOP_UNAVAILABLE", "unavailable"),
        ("INPUT_SECURITY_STATE_UNKNOWN", "unavailable"),
        ("INPUT_INTEGRITY_MISMATCH", "policy_denied"),
        ("CONTROL_LEASE_EXPIRED", "policy_denied"),
        ("TOPOLOGY_UNAVAILABLE", "unavailable"),
    ],
)
def test_window_tools_surface_real_engine_preflight_refusals_without_delivery(
    tmp_path, tool: str, action_status: str, envelope_status: str,
) -> None:
    backend = WinBackend()

    def preflight() -> None:
        if action_status.startswith("INPUT_") or action_status == "SECURE_DESKTOP_UNAVAILABLE":
            raise InputSecurityError(action_status)

    def snapshot() -> Any:
        if action_status == "TOPOLOGY_UNAVAILABLE":
            raise DisplayTopologyUnavailable("private topology detail")
        return SimpleNamespace(generation=1)

    engine = VerifiedActionEngine(
        topology=SimpleNamespace(snapshot=snapshot),
        resolver=object(),
        target_guard=SimpleNamespace(check_active=lambda **_kwargs: ({}, {"prevented": False})),
        registry=HeldInputRegistry(),
        lease=SimpleNamespace(track_owner=lambda _owner: False) if action_status == "CONTROL_LEASE_EXPIRED" else None,
        input_preflight=preflight,
        verify_fn=lambda *_args: {"matched": True},
    )
    context = ToolContext(
        backends={"windows": backend, "action_engine": engine}, policy=Policy(True),
        config={"launch_app": {"allowed_roots": [str(tmp_path)]}},
    )
    if tool == "launch_app":
        target = tmp_path / "allowed.exe"
        target.write_text("fixture")
        result = windows.launch_app(context, str(target))
    else:
        result = windows.window_activate(context, 1)

    assert result.status == envelope_status
    assert result.error == action_status.lower()
    assert result.data["action_status"] == action_status
    assert result.data["evidence"]["delivery_attempted"] is False
    assert result.data["evidence"]["delivery_completed"] is False
    assert backend.ops == []
    assert backend.launches == []
    assert "private topology detail" not in result.text


@pytest.mark.parametrize("tool", ["window_activate", "launch_app"])
def test_window_tools_never_treat_unrecognized_engine_status_as_success(tmp_path, tool: str) -> None:
    context = ctx(Policy(True), engine=RecordingEngine(status="FUTURE_REFUSAL"))
    if tool == "launch_app":
        target = tmp_path / "allowed.exe"
        target.write_text("fixture")
        context.config["launch_app"] = {"allowed_roots": [str(tmp_path)]}
        result = windows.launch_app(context, str(target))
    else:
        result = windows.window_activate(context, 1)

    assert result.status == "unavailable"
    assert result.data["action_status"] == "FUTURE_REFUSAL"


def test_launch_and_close_are_policy_gated() -> None:
    denied = Policy(False)
    c = ctx(denied)
    assert windows.launch_app(c, "app.exe").status == "policy_denied"
    assert windows.window_close(c, 1).status == "policy_denied"
    assert [call[0] for call in denied.calls] == ["launch_app", "window_close"]

    allowed = Policy(True)
    c2 = ctx(allowed)
    refused = windows.launch_app(c2, "app.exe", args='--name "hello world"')
    assert refused.status == "policy_denied"
    assert refused.data["reason"] == "launch_allowlist_required"
    assert set(refused.data) == {"status", "code", "policy_mode", "tool", "allowed", "reason"}
    assert windows.window_close(c2, 1, force=True).data["op"] == "close"


def test_windows_tool_handlers_cover_all_owned_window_tools() -> None:
    handlers = windows.tool_handlers(ctx())
    assert {
        "window_list",
        "active_window",
        "hit_test",
        "uia_snapshot",
        "launch_app",
        "window_activate",
        "window_minimize",
        "window_restore",
        "window_maximize",
        "window_foreground",
        "window_close",
    } == set(handlers)


@pytest.mark.parametrize(
    ("handler", "args"),
    [
        (windows.window_activate, (1,)),
        (windows.window_minimize, (1,)),
        (windows.window_restore, (1,)),
        (windows.window_maximize, (1,)),
        (windows.window_foreground, (1,)),
        (windows.window_close, (1,)),
    ],
)
def test_window_mutators_delegate_to_the_engine_and_keep_legacy_envelope(
    handler, args
) -> None:
    engine = RecordingEngine()

    result = handler(ctx(Policy(True), engine=engine), *args)

    assert result.status == "ok"
    assert result.data["status"] == "COMPLETED"
    assert len(engine.plans) == 1


def test_window_mutator_surfaces_target_mismatch_as_a_policy_refusal() -> None:
    engine = RecordingEngine(status="TARGET_MISMATCH")

    result = windows.window_activate(ctx(Policy(True), engine=engine), 1)

    assert result.status == "policy_denied"
    assert result.error == "target_mismatch"
    assert result.data["action_status"] == "TARGET_MISMATCH"
    assert result.data["evidence"]["verdict"]["matched"] is False


def test_window_mutator_reports_unverified_when_observation_is_unavailable() -> None:
    engine = RecordingEngine(status="UNVERIFIED")

    result = windows.window_minimize(
        ToolContext(
            backends={"windows": NoObservationBackend(), "action_engine": engine},
            policy=Policy(True),
        ),
        1,
    )

    assert result.status == "ok"
    assert result.data["status"] == "UNVERIFIED"
    assert result.data["evidence"]["verification"] == "unavailable"


def test_window_close_is_non_idempotent_and_never_retries() -> None:
    engine = RecordingEngine()

    windows.window_close(ctx(Policy(True), engine=engine), 1)

    assert engine.plans[0].idempotent is False
    assert engine.plans[0].max_retries == 0


def test_launch_policy_and_allowlist_deny_before_engine_delivery() -> None:
    engine = RecordingEngine()
    backend = WinBackend()
    context = ToolContext(backends={"windows": backend, "action_engine": engine}, policy=Policy(True))

    result = windows.launch_app(context, "not-allowlisted.exe")

    assert result.status == "policy_denied"
    assert engine.plans == []
    assert backend.launches == []


def test_launch_app_uses_one_non_idempotent_engine_delivery(tmp_path) -> None:
    target = tmp_path / "allowed.exe"
    target.write_text("test")
    engine = RecordingEngine()
    backend = WinBackend()
    context = ToolContext(
        backends={"windows": backend, "action_engine": engine},
        policy=Policy(True),
        config={"launch_app": {"allowed_roots": [str(tmp_path)]}},
    )

    result = windows.launch_app(context, str(target))

    assert result.status == "ok"
    assert result.data["status"] == "UNVERIFIED"
    assert result.data["launched"] is None
    assert result.data["delivery_attempted"] is True
    assert len(engine.plans) == 1
    assert engine.plans[0].idempotent is False
    assert engine.plans[0].max_retries == 0
    assert len(backend.launches) == 1


def test_real_launch_verifier_reports_delivery_without_claiming_readiness(tmp_path) -> None:
    target = tmp_path / "allowed.exe"
    target.write_text("test")
    backend = WinBackend()
    engine = real_engine()
    engine._verify_fn = _action_engine_verify_fn
    context = ToolContext(
        backends={"windows": backend, "action_engine": engine},
        policy=Policy(True),
        config={"launch_app": {"allowed_targets": [str(target)]}},
    )

    result = windows.launch_app(context, str(target))

    assert result.status == "ok"
    assert result.data["status"] == "UNVERIFIED"
    assert result.data["launched"] is None
    assert result.data["evidence"]["delivery_completed"] is True
    assert result.data["evidence"]["verdict"] == {
        "kind": "launch", "matched": None, "error": "launch_postcondition_unavailable"
    }
    assert len(backend.launches) == 1


def test_real_launch_policy_refusal_never_dispatches(tmp_path) -> None:
    target = tmp_path / "allowed.exe"
    target.write_text("test")
    backend = WinBackend()
    engine = real_engine()
    engine._verify_fn = _action_engine_verify_fn
    context = ToolContext(
        backends={"windows": backend, "action_engine": engine},
        policy=Policy(False),
        config={"launch_app": {"allowed_targets": [str(target)]}},
    )
    result = windows.launch_app(context, str(target), force=True)
    assert result.status == "policy_denied"
    assert backend.launches == []


@pytest.mark.parametrize("handler", [windows.window_activate, windows.launch_app])
def test_engine_delivery_failures_are_not_returned_as_top_level_success(
    tmp_path, handler: Any
) -> None:
    engine = RecordingEngine(status="INPUT_BACKEND_ERROR")
    if handler is windows.launch_app:
        target = tmp_path / "allowed.exe"
        target.write_text("test")
        context = ToolContext(
            backends={"windows": WinBackend(), "action_engine": engine},
            policy=Policy(True),
            config={"launch_app": {"allowed_roots": [str(tmp_path)]}},
        )
        result = handler(context, str(target))
    else:
        result = handler(ctx(Policy(True), engine=engine), 1)

    assert result.status == "unavailable"
    assert result.error == "action_delivery_failed"
    assert result.data["action_status"] == "INPUT_BACKEND_ERROR"


@pytest.mark.parametrize("handler", [windows.window_activate, windows.launch_app])
def test_real_engine_maps_thrown_window_delivery_to_sanitized_unavailable(
    tmp_path, handler: Any
) -> None:
    class FailingWinBackend(WinBackend):
        def launch_app(self, **kwargs: Any) -> Any:
            del kwargs
            raise RuntimeError("private launch target sentinel")

        def window_op(self, hwnd: int, *, op: str, force: bool = False) -> Any:
            del hwnd, op, force
            raise RuntimeError("private window sentinel")

    backend = FailingWinBackend()
    context = ToolContext(
        backends={"windows": backend, "action_engine": real_engine()},
        policy=Policy(True),
        config={"launch_app": {"allowed_roots": [str(tmp_path)]}},
    )
    if handler is windows.launch_app:
        target = tmp_path / "allowed.exe"
        target.write_text("test")
        result = handler(context, str(target))
    else:
        result = handler(context, 1)

    assert result.status == "unavailable"
    assert result.error == "action_delivery_failed"
    assert result.data["action_status"] == "INPUT_BACKEND_ERROR"
    assert result.data["evidence"]["error"] == "RuntimeError"
    assert result.data["evidence"]["delivery_attempted"] is True
    assert result.data["evidence"]["delivery_completed"] is False
    assert "sentinel" not in result.text
