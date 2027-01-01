from __future__ import annotations

import inspect
import json
import os
import subprocess
import sys
import textwrap
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from winact_mcp.config.settings import redact_text
from winact_mcp.core.safe_output import SafeOutputError
from winact_mcp.registry import exposed_specs
from winact_mcp.state.control_state import ControlLeaseManager
from winact_mcp.state.input_state import HeldInputRegistry
from winact_mcp.tools import collect_tool_handlers
from winact_mcp.tools.context import ToolContext


class AllowPolicy:
    def __init__(self, allowed: bool = True) -> None:
        self.allowed = allowed
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def allow_tool(self, name: str, arguments: dict[str, Any]) -> bool:
        self.calls.append((name, arguments))
        return self.allowed


class FakeInput:
    name = "fake"

    def __init__(self, fail_key: str | None = None) -> None:
        self.calls: list[tuple[Any, ...]] = []
        self.fail_key = fail_key

    def move_to(self, x: int, y: int, duration: float = 0.0) -> None:
        self.calls.append(("move_to", x, y, duration))

    def move_rel(self, dx: int, dy: int, duration: float = 0.0) -> None:
        self.calls.append(("move_rel", dx, dy, duration))

    def click(self, x=None, y=None, *, clicks=1, interval=0.0, button="left") -> None:
        self.calls.append(("click", x, y, clicks, interval, button))

    def mouse_down(self, x=None, y=None, *, button="left") -> None:
        self.calls.append(("mouse_down", x, y, button))

    def mouse_up(self, x=None, y=None, *, button="left") -> None:
        self.calls.append(("mouse_up", x, y, button))

    def key_down(self, key: str) -> None:
        self.calls.append(("key_down", key))
        if self.fail_key == key:
            raise RuntimeError("boom")

    def key_up(self, key: str) -> None:
        self.calls.append(("key_up", key))


@dataclass
class Frame:
    data: bytes
    width: int = 2
    height: int = 2
    stride: int = 6
    pixel_format: str = "RGB8"
    backend: str = "fake"


class FakeCapture:
    name = "fake-capture"

    def __init__(self) -> None:
        self.count = 0

    def capture(self, **kwargs: Any) -> Frame:
        self.count += 1
        value = self.count % 256
        return Frame(bytes([value, 0, 0] * 4))


def payload(result):
    return json.loads(result.text)


def context(
    tmp_path: Path | None = None,
    *,
    policy: Any | None = None,
    backend: FakeInput | None = None,
    lease: ControlLeaseManager | None = None,
    require_control_lease: bool = False,
) -> ToolContext:
    cfg: dict[str, Any] = {"wow": {}, "input": {"require_control_lease": require_control_lease}}
    if tmp_path is not None:
        cfg["wow_output_root"] = str(tmp_path)
    return ToolContext(
        backends={
            "input": backend or FakeInput(),
            "input_registry": HeldInputRegistry(),
            **({"control_lease": lease} if lease is not None else {}),
            "capture": FakeCapture(),
            "sleep": lambda _seconds: None,
        },
        config=cfg,
        policy=policy,
    )


def test_import_safety_without_optional_or_os_modules() -> None:
    package_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "src"))
    script = textwrap.dedent(
        f"""
        import builtins, sys
        sys.path.insert(0, {package_root!r})
        blocked = {{'mcp','win32api','pyautogui','pydirectinput','numpy','PIL','cv2'}}
        original = builtins.__import__
        def guarded(name, globals=None, locals=None, fromlist=(), level=0):
            if name.split('.')[0] in blocked:
                raise ModuleNotFoundError(name)
            return original(name, globals, locals, fromlist, level)
        builtins.__import__ = guarded
        import winact_mcp.extensions.wow as wow
        assert callable(wow.tool_handlers)
        assert not any(name.split('.')[0] in blocked for name in sys.modules)
        print('ok')
        """
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(item for item in sys.path if item and "site-packages" not in item)
    result = subprocess.run([sys.executable, "-I", "-c", script], check=True, text=True, capture_output=True, env=env)
    assert result.stdout.strip() == "ok"


def test_handlers_are_registry_collectable_and_signatures_stable(tmp_path: Path) -> None:
    handlers = collect_tool_handlers(context=context(tmp_path, policy=AllowPolicy()), specs=exposed_specs(enabled_extensions=["wow"]))
    assert "wow_drag_drop" in handlers
    assert "play_script" in handlers
    wow_sig = inspect.signature(handlers["wow_drag_drop"])
    play_sig = inspect.signature(handlers["play_script"])
    assert list(wow_sig.parameters) == [
        "start_x", "start_y", "end_x", "end_y", "tag", "region", "dry_run", "save_before", "save_after", "duration", "hold_before", "hold_after", "move_steps", "verify", "retries", "retry_interval_ms", "verify_region", "expect_region", "focus_settle_ms", "post_settle_ms", "diff_threshold", "scene_threshold", "require_control_lease", "control_lease_token", "control_lease_owner",
    ]
    assert list(play_sig.parameters) == [
        "steps", "profile", "input_backend", "release_on_error", "compact", "max_total_ms", "tick_ms", "expected_app", "expected_window", "fail_on_mismatch", "force", "diff_threshold", "require_control_lease", "control_lease_token", "control_lease_owner",
    ]
    assert getattr(handlers["wow_drag_drop"], "inputSchema")["required"] == ["start_x", "start_y", "end_x", "end_y"]
    assert "text" in getattr(handlers["play_script"], "outputSchema")["properties"]


def test_explicit_policy_required_for_both_tools(tmp_path: Path) -> None:
    from winact_mcp.extensions.wow import tool_handlers

    backend = FakeInput()
    handlers = tool_handlers(context(tmp_path, backend=backend))
    assert handlers["wow_drag_drop"](1, 2, 3, 4).status == "policy_denied"
    assert handlers["play_script"]([{"op": "tap", "key": "w"}]).status == "policy_denied"
    assert backend.calls == []


def test_wow_drag_drop_dry_run_evidence_stays_under_configured_root(
    tmp_path: Path, monkeypatch
) -> None:
    import winact_mcp.extensions.wow as wow

    timestamp = 1_234_567
    monkeypatch.setattr(wow.time, "time", lambda: timestamp / 1000)
    handlers = wow.tool_handlers(context(tmp_path, policy=AllowPolicy()))
    out = payload(handlers["wow_drag_drop"](1, 2, 3, 4, tag="safe/tag", region={"left": 0, "top": 0, "width": 2, "height": 2}, dry_run=True))
    assert out["status"] == "dry_run"
    before = out["evidence"]["before"]
    assert before["saved"] is True
    target = tmp_path / f"{timestamp}-safe-tag-before.raw"
    assert target.is_file()
    assert target.resolve().is_relative_to(tmp_path.resolve())
    assert before["path"] == redact_text(str(target.resolve()))


def test_wow_evidence_denies_existing_target_symlink_before_capture(
    tmp_path: Path, monkeypatch
) -> None:
    import winact_mcp.extensions.wow as wow

    timestamp = 1_234_567
    monkeypatch.setattr(wow.time, "time", lambda: timestamp / 1000)
    outside = tmp_path.parent / f"{tmp_path.name}-wow-sentinel.raw"
    outside.write_bytes(b"outside-original")
    target = tmp_path / f"{timestamp}-case-before.raw"
    try:
        target.symlink_to(outside)
    except (NotImplementedError, OSError) as exc:
        pytest.skip(f"file symlink unavailable: {exc}")
    ctx = context(tmp_path, policy=AllowPolicy())
    capture = ctx.backends["capture"]
    out = payload(
        wow.tool_handlers(ctx)["wow_drag_drop"](
            1, 2, 3, 4, tag="case", dry_run=True, save_after=False
        )
    )
    assert out["evidence"]["before"]["saved"] is False
    assert capture.count == 0
    assert outside.read_bytes() == b"outside-original"


def test_wow_evidence_preserves_regular_collision_overwrite_compatibility(
    tmp_path: Path, monkeypatch
) -> None:
    import winact_mcp.extensions.wow as wow

    timestamp = 2_345_678
    monkeypatch.setattr(wow.time, "time", lambda: timestamp / 1000)
    target = tmp_path / f"{timestamp}-case-before.raw"
    target.write_bytes(b"old-regular-content")
    out = payload(
        wow.tool_handlers(context(tmp_path, policy=AllowPolicy()))["wow_drag_drop"](
            1, 2, 3, 4, tag="case", dry_run=True, save_after=False
        )
    )
    assert out["evidence"]["before"]["saved"] is True
    assert target.is_file() and not target.is_symlink()
    assert target.read_bytes() != b"old-regular-content"


def test_wow_evidence_target_replacement_race_cannot_redirect_write(
    tmp_path: Path, monkeypatch
) -> None:
    import winact_mcp.extensions.wow as wow

    timestamp = 3_456_789
    monkeypatch.setattr(wow.time, "time", lambda: timestamp / 1000)
    outside = tmp_path.parent / f"{tmp_path.name}-wow-race-sentinel.raw"
    outside.write_bytes(b"outside-original")
    target = tmp_path / f"{timestamp}-race-before.raw"

    ctx = context(tmp_path, policy=AllowPolicy())
    capture = ctx.backends["capture"]
    original_capture = capture.capture

    def swap_after_reservation(**kwargs: Any) -> Frame:
        target.symlink_to(outside)
        return original_capture(**kwargs)

    monkeypatch.setattr(capture, "capture", swap_after_reservation)
    out = payload(
        wow.tool_handlers(ctx)["wow_drag_drop"](
            1, 2, 3, 4, tag="race", dry_run=True, save_after=False
        )
    )
    assert out["evidence"]["before"]["saved"] is False
    assert outside.read_bytes() == b"outside-original"


@pytest.mark.parametrize("published", [True, False])
def test_wow_evidence_reports_partial_publication_only_after_commit(
    tmp_path: Path, monkeypatch, published: bool
) -> None:
    import winact_mcp.extensions.wow as wow

    target = tmp_path / "evidence.raw"
    committed_bytes = 0

    class FailingReservation:
        target_path = target

        def commit_bytes(self, payload_bytes: bytes) -> None:
            nonlocal committed_bytes
            committed_bytes = len(payload_bytes)
            if published:
                target.write_bytes(payload_bytes)
            raise SafeOutputError("output_cleanup_failed", published=published)

        def abort(self) -> None:
            pass

    monkeypatch.setattr(
        wow, "prepare_relative_output", lambda *_args, **_kwargs: FailingReservation()
    )
    out = payload(
        wow.tool_handlers(context(tmp_path, policy=AllowPolicy()))["wow_drag_drop"](
            1, 2, 3, 4, tag="case", dry_run=True, save_after=False
        )
    )
    evidence = out["evidence"]["before"]

    if published:
        assert target.is_file()
        assert evidence["saved"] is True
        assert evidence["published"] is True
        assert evidence["cleanup_complete"] is False
        assert evidence["reason"] == "output_cleanup_failed"
        assert evidence["path"] == redact_text(str(target))
        assert evidence["bytes"] == committed_bytes
    else:
        assert not target.exists()
        assert evidence["saved"] is False
        assert "path" not in evidence
        assert "bytes" not in evidence
        assert "published" not in evidence


def test_wow_drag_drop_slow_left_drag_semantics(tmp_path: Path) -> None:
    from winact_mcp.extensions.wow import tool_handlers

    backend = FakeInput()
    out = payload(tool_handlers(context(tmp_path, policy=AllowPolicy(), backend=backend))["wow_drag_drop"](0, 0, 12, 0, save_before=False, save_after=False))
    assert out["status"] == "dragged"
    assert ("mouse_down", None, None, "left") in backend.calls
    assert ("mouse_up", None, None, "left") in backend.calls
    moves = [call for call in backend.calls if call[0] == "move_to"]
    assert len(moves) == 13  # initial move plus 12 slow path steps
    assert moves[-1] == ("move_to", 12, 0, pytest.approx(0.75 / 12))


def test_wow_drag_uses_the_generic_drag_primitive_and_emits_a_safe_receipt(
    tmp_path: Path,
) -> None:
    from winact_mcp.tools import input as input_tools
    from winact_mcp.extensions.wow import tool_handlers

    generic_backend = FakeInput()
    wow_backend = FakeInput()
    generic_context = context(tmp_path, policy=AllowPolicy(), backend=generic_backend)
    wow_context = context(tmp_path, policy=AllowPolicy(), backend=wow_backend)

    generic = input_tools.drag(
        generic_context,
        0,
        0,
        6,
        3,
        button="left",
        duration=0.2,
        hold_before=0,
        hold_after=0,
        move_steps=2,
    )
    wow = payload(
        tool_handlers(wow_context)["wow_drag_drop"](
            0,
            0,
            6,
            3,
            save_before=False,
            save_after=False,
            duration=0.2,
            hold_before=0,
            hold_after=0,
            move_steps=2,
        )
    )

    assert generic.status == "ok"
    assert wow_backend.calls == generic_backend.calls
    assert wow["child_receipts"] == [
        {"action_kind": "drag", "status": "COMPLETED", "counts": {"moves": 2}}
    ]
    assert "text" not in repr(wow["child_receipts"])
    assert "clipboard" not in repr(wow["child_receipts"])


def test_wow_drag_translates_supported_options_into_the_canonical_action_plan(
    tmp_path: Path,
) -> None:
    from winact_mcp.core.action_engine import ActionResult
    from winact_mcp.extensions.wow import tool_handlers

    class RecordingEngine:
        def __init__(self, registry: HeldInputRegistry) -> None:
            self.registry = registry
            self.plans: list[Any] = []

        def execute(self, plan, *, deliver_fn, before_fn, after_fn, backend_resolver):
            self.plans.append(plan)
            deliver_fn(None, self.registry)
            return ActionResult(
                status="COMPLETED",
                evidence={
                    "verdict": {"kind": "disabled", "matched": True},
                    "retry_policy": {
                        "requested_count": 3,
                        "requested_interval_ms": 27,
                        "executed_repeats": 0,
                        "disposition": "withheld_non_idempotent",
                    },
                },
                held_after={"counts": {"keys": 0, "buttons": 0}},
                release_errors=[],
                timing={"total_ms": 1.0},
            )

    ctx = context(tmp_path, policy=AllowPolicy())
    engine = RecordingEngine(ctx.backends["input_registry"])
    ctx.backends["action_engine"] = engine
    region = {"left": 2, "top": 3, "width": 4, "height": 5}

    out = payload(
        tool_handlers(ctx)["wow_drag_drop"](
            1,
            2,
            10,
            20,
            save_before=False,
            save_after=False,
            verify=False,
            retries=3,
            retry_interval_ms=27,
            verify_region=region,
            expect_region={"left": 9, "top": 9, "width": 1, "height": 1},
            focus_settle_ms=13,
            post_settle_ms=17,
            diff_threshold=0.25,
            scene_threshold=0.75,
        )
    )

    assert len(engine.plans) == 1
    plan = engine.plans[0]
    assert plan.verification_enabled is False
    assert plan.verification_scope == {"left": 9, "top": 9, "width": 1, "height": 1}
    assert plan.verification == {
        "kind": "changed",
        "change_threshold": 0.25,
        "scene_threshold": 0.75,
    }
    assert plan.focus_settle_ms == 13
    assert plan.post_settle_ms == 17
    assert plan.requested_retries == 3
    assert plan.requested_retry_interval_ms == 27
    assert plan.max_retries == 0
    assert plan.idempotent is False
    assert out["child_receipts"][0]["retry_policy"] == {
        "requested_count": 3,
        "requested_interval_ms": 27,
        "executed_repeats": 0,
        "disposition": "withheld_non_idempotent",
    }
    assert "unused_compat_args" not in out
    assert "private" not in repr(out)

    payload(
        tool_handlers(ctx)["wow_drag_drop"](
            1, 2, 10, 20, save_before=False, save_after=False
        )
    )
    assert engine.plans[-1].verification_enabled is True


def test_wow_drag_real_engine_withholds_requested_retries_after_one_delivery(
    tmp_path: Path,
) -> None:
    from types import SimpleNamespace

    from winact_mcp.core.action_engine import VerifiedActionEngine
    from winact_mcp.extensions.wow import tool_handlers

    class Topology:
        @staticmethod
        def snapshot() -> Any:
            return SimpleNamespace(generation=1)

    class Resolver:
        @staticmethod
        def resolve(request: Any, _snapshot: Any) -> Any:
            return SimpleNamespace(
                ok=True,
                resolved=SimpleNamespace(x=request.x, y=request.y),
                reason=None,
            )

    class Guard:
        def __init__(self) -> None:
            self.focused: list[int] = []

        @staticmethod
        def check_point(x: int, y: int, **_kwargs: Any) -> tuple[dict[str, int], dict[str, bool]]:
            return {"x": x, "y": y}, {"prevented": False, "mismatch": False}

        def focus_settle(self, settle_ms: int) -> None:
            self.focused.append(settle_ms)

    backend = FakeInput()
    sleeps: list[float] = []
    now = 0.0

    def observe_wait(seconds: float) -> None:
        nonlocal now
        sleeps.append(seconds)
        now += seconds

    ctx = context(tmp_path, policy=AllowPolicy(), backend=backend)
    guard = Guard()
    ctx.backends["action_engine"] = VerifiedActionEngine(
        topology=Topology(),
        resolver=Resolver(),
        target_guard=guard,
        registry=ctx.backends["input_registry"],
        verify_fn=lambda _before, _after, _settings: {"matched": False},
        clock=lambda: now,
        sleep_fn=observe_wait,
    )

    result = tool_handlers(ctx)["wow_drag_drop"](
        0,
        0,
        4,
        0,
        save_before=False,
        save_after=False,
        verify=True,
        retries=2,
        retry_interval_ms=19,
        focus_settle_ms=11,
        post_settle_ms=13,
        duration=0,
        hold_before=0,
        hold_after=0,
        move_steps=1,
    )

    assert result.status == "error"
    data = payload(result)
    assert len([call for call in backend.calls if call[0] == "mouse_down"]) == 1
    receipt = data["child_receipts"][0]
    assert receipt["retry_policy"] == {
        "requested_count": 2,
        "requested_interval_ms": 19,
        "executed_repeats": 0,
        "disposition": "withheld_non_idempotent",
    }
    assert receipt["cleanup"] == {"release_error_count": 0, "remaining_count": 0}
    assert guard.focused == [11]
    assert sleeps[0] == 0.013
    assert len(sleeps) > 1
    assert sum(sleeps) == pytest.approx(0.5)
    assert "unused_compat_args" not in data
    assert "private" not in repr(data)


def test_wow_drag_rejects_an_unguarded_endpoint_before_backend_delivery(
    tmp_path: Path,
) -> None:
    from types import SimpleNamespace

    from winact_mcp.core.action_engine import VerifiedActionEngine
    from winact_mcp.extensions.wow import tool_handlers

    class Topology:
        @staticmethod
        def snapshot() -> Any:
            return SimpleNamespace(generation=1)

    class Resolver:
        @staticmethod
        def resolve(request: Any, _snapshot: Any) -> Any:
            return SimpleNamespace(
                ok=True,
                resolved=SimpleNamespace(x=request.x, y=request.y),
                reason=None,
            )

    class EndpointGuard:
        def __init__(self) -> None:
            self.points: list[tuple[int, int]] = []

        def check_point(self, x: int, y: int, **_kwargs: Any) -> tuple[dict, dict]:
            self.points.append((x, y))
            prevented = (x, y) == (99, 100)
            return {"x": x, "y": y}, {
                "reasons": ["endpoint_denied"] if prevented else [],
                "prevented": prevented,
                "mismatch": prevented,
            }

        @staticmethod
        def check_active(**_kwargs: Any) -> tuple[dict, dict]:
            return {}, {"prevented": False, "mismatch": False}

    backend = FakeInput()
    guard = EndpointGuard()
    ctx = context(tmp_path, policy=AllowPolicy(), backend=backend)
    ctx.backends["target_guard"] = guard
    ctx.backends["action_engine"] = VerifiedActionEngine(
        topology=Topology(),
        resolver=Resolver(),
        target_guard=guard,
        registry=ctx.backends["input_registry"],
        verify_fn=lambda _before, _after, _settings: {"matched": True},
    )

    result = tool_handlers(ctx)["wow_drag_drop"](
        1, 2, 99, 100, save_before=False, save_after=False
    )

    assert result.status == "policy_denied"
    assert result.error == "target_mismatch"
    data = payload(result)
    assert data["hit"] == {"x": 99, "y": 100}
    assert data["target_decision"] == {
        "reasons": ["endpoint_denied"],
        "prevented": True,
        "mismatch": True,
    }
    assert data["denied_coordinate"] == {
        "role": "endpoint",
        "index": 1,
        "x": 99,
        "y": 100,
    }
    assert (99, 100) in guard.points
    assert backend.calls == []


def test_play_script_preserves_ordered_safe_child_receipts(tmp_path: Path) -> None:
    from winact_mcp.extensions.wow import tool_handlers

    result = payload(
        tool_handlers(context(tmp_path, policy=AllowPolicy()))["play_script"](
            [
                {"op": "move_to", "x": 1, "y": 2},
                {"op": "tap", "key": "space"},
            ]
        )
    )

    assert [receipt["action_kind"] for receipt in result["child_receipts"]] == [
        "move_to",
        "tap",
    ]
    assert all(receipt["status"] == "COMPLETED" for receipt in result["child_receipts"])
    assert "text" not in repr(result["child_receipts"])
    assert "clipboard" not in repr(result["child_receipts"])


def test_play_script_uses_one_zero_retry_engine_plan_per_mutation(tmp_path: Path) -> None:
    from winact_mcp import server
    from winact_mcp.core.action_engine import ActionResult
    from winact_mcp.extensions.wow import tool_handlers

    class RecordingEngine:
        def __init__(self, registry: HeldInputRegistry) -> None:
            self.registry = registry
            self.plans: list[Any] = []

        def execute(self, plan, *, deliver_fn, before_fn, after_fn, backend_resolver):
            self.plans.append(plan)
            deliver_fn(None, self.registry)
            return ActionResult(
                status="COMPLETED",
                evidence={},
                held_after={"counts": {"keys": 0, "buttons": 0}},
                release_errors=[],
                timing={"total_ms": 1.0},
            )

    ctx = context(tmp_path, policy=AllowPolicy())
    engine = RecordingEngine(ctx.backends["input_registry"])
    ctx.backends["action_engine"] = engine
    token = server._active_action_owner.set("session-owner")  # type: ignore[attr-defined]
    try:
        out = payload(
            tool_handlers(ctx)["play_script"](
                [{"op": "move_to", "x": 1, "y": 2}, {"op": "tap", "key": "space"}]
            )
        )
    finally:
        server._active_action_owner.reset(token)  # type: ignore[attr-defined]

    assert [plan.tool for plan in engine.plans] == [
        "play_script:move_to",
        "play_script:tap",
    ]
    assert all(plan.max_retries == 0 and plan.idempotent is False for plan in engine.plans)
    assert all(plan.verification_enabled is False for plan in engine.plans)
    assert {plan.action_owner for plan in engine.plans} == {"session-owner"}
    assert [receipt["status"] for receipt in out["child_receipts"]] == [
        "COMPLETED",
        "COMPLETED",
    ]


def test_wow_drag_drop_requires_configured_control_lease_before_input(tmp_path: Path) -> None:
    from winact_mcp.extensions.wow import tool_handlers

    backend = FakeInput()
    lease = ControlLeaseManager(token_factory=lambda: "tok")
    handlers = tool_handlers(context(tmp_path, policy=AllowPolicy(), backend=backend, lease=lease, require_control_lease=True))

    denied = payload(handlers["wow_drag_drop"](0, 0, 12, 0, save_before=False, save_after=False))
    assert denied["error"] == "control_lease_required"
    assert backend.calls == []

    lease.acquire(owner="me", ttl_ms=5000)
    ok = payload(handlers["wow_drag_drop"](0, 0, 12, 0, save_before=False, save_after=False, control_lease_token="tok"))
    assert ok["status"] == "dragged"
    assert ("mouse_down", None, None, "left") in backend.calls


def test_wow_drag_drop_dry_run_bypasses_configured_lease_without_input(tmp_path: Path) -> None:
    from winact_mcp.extensions.wow import tool_handlers

    backend = FakeInput()
    out = payload(
        tool_handlers(context(tmp_path, policy=AllowPolicy(), backend=backend, require_control_lease=True))["wow_drag_drop"](
            0, 0, 12, 0, dry_run=True, save_before=False, save_after=False
        )
    )
    assert out["status"] == "dry_run"
    assert backend.calls == []


def test_play_script_validates_bounds_before_input(tmp_path: Path) -> None:
    from winact_mcp.extensions.wow import tool_handlers

    backend = FakeInput()
    result = payload(tool_handlers(context(tmp_path, policy=AllowPolicy(), backend=backend))["play_script"]([{"op": "sleep", "ms": 60001}]))
    assert result["error"] == "sleep_ms_out_of_bounds"
    assert backend.calls == []


@pytest.mark.parametrize(
    "step, error, detail",
    [
        pytest.param(
            {"op": ["private-script-data"]},
            "unsafe_or_unknown_op", None, id="list-op",
        ),
        pytest.param(
            {"op": [], "tool": "tap", "key": "q"},
            "unsafe_or_unknown_op", None, id="falsey-op-cannot-fall-back",
        ),
        pytest.param(
            {"op": 1},
            "unsafe_or_unknown_op", None, id="integer-op",
        ),
        pytest.param(
            {
                "op": "repeat_until",
                "condition": {"kind": "color", "rgb": [0, 0, 0]},
                "steps": [{"tool": {"private-script-data": []}}],
            },
            "unsafe_or_unknown_op", None, id="nested-dict-tool-alias",
        ),
        pytest.param(
            {"op": "assert", "kind": ["private-script-data"]},
            "invalid_step", "condition_kind_not_string", id="list-kind-in-shorthand",
        ),
        pytest.param(
            {
                "op": "if",
                "condition": {"kind": "color", "rgb": [1, 0, 0]},
                "then": [{"op": "tap", "key": "q"}],
                "else": [{"op": "assert_color", "condition": {"kind": {"private-script-data": []}}}],
            },
            "invalid_step", "if.else[0]:condition_kind_not_string", id="dict-kind-in-branch",
        ),
        pytest.param(
            {"op": "if_else", "condition": {"kind": False}},
            "invalid_step", "condition_kind_not_string", id="boolean-kind",
        ),
        pytest.param(
            {"op": "click", "x": 1},
            "invalid_step", "click_requires_x_y", id="missing-click-coordinate",
        ),
        pytest.param(
            {
                "op": "repeat_until",
                "condition": {"kind": "changed", "region": [0, 0, 2, 2]},
                "steps": [{"op": "down", "key": "ctrl", "button": "left"}],
            },
            "invalid_step", "repeat_until.steps[0]:down_requires_one_of_key_or_button",
            id="nested-down-with-two-targets",
        ),
    ],
)
def test_play_script_rejects_invalid_steps_before_dispatch(
    step: dict[str, Any], error: str, detail: str | None,
) -> None:
    from winact_mcp.extensions.wow import tool_handlers

    backend = FakeInput()
    ctx = context(policy=AllowPolicy(), backend=backend)
    result = tool_handlers(ctx)["play_script"]([{"tool": "tap", "key": "w"}, step])

    assert result.status == "error"
    data = payload(result)
    assert data["error"] == error
    assert data.get("detail") == detail
    if detail is not None:
        assert data["index"] == 1
        assert data["op"] == step["op"]
    assert "private-script-data" not in result.text
    assert backend.calls == []
    assert ctx.backends["capture"].count == 0


def test_script_without_explicit_registry_can_be_recovered_by_stop_all() -> None:
    from winact_mcp.extensions.wow import tool_handlers
    from winact_mcp.tools.input import stop_all_input

    backend = FakeInput()
    ctx = ToolContext(backends={"input": backend}, policy=AllowPolicy())
    result = tool_handlers(ctx)["play_script"]([{"op": "down", "key": "q"}])
    assert result.status == "ok"
    stopped = payload(stop_all_input(ctx, release_common=False))
    assert stopped["held_before"]["counts"]["keys"] == 1
    assert stopped["held_after"]["counts"]["keys"] == 0
    assert backend.calls == [("key_down", "q"), ("key_up", "q")]


def test_drag_failure_before_press_does_not_release_an_existing_hold() -> None:
    from winact_mcp.extensions.wow import tool_handlers

    class BrokenMove(FakeInput):
        def move_to(self, x: int, y: int, duration: float = 0.0) -> None:
            raise RuntimeError("move failed")

    backend = BrokenMove()
    ctx = context(policy=AllowPolicy(), backend=backend)
    held = ctx.backends["input_registry"]
    held.mouse_down("left", backend.name)
    result = tool_handlers(ctx)["wow_drag_drop"](1, 2, 3, 4, save_before=False, save_after=False)
    assert result.error == "input_backend_error"
    assert backend.calls == []
    assert held.snapshot()["counts"]["buttons"] == 1


def test_direct_extension_security_refusal_never_sends_an_unmatched_release() -> None:
    from winact_mcp.core.action_engine import InputSecurityError
    from winact_mcp.extensions.wow import tool_handlers

    def blocked() -> None:
        raise InputSecurityError("SECURE_DESKTOP_UNAVAILABLE")

    ctx = context(policy=AllowPolicy())
    ctx.backends["input_preflight"] = blocked
    handlers = tool_handlers(ctx)
    drag = handlers["wow_drag_drop"](1, 2, 3, 4, save_before=False, save_after=False)
    down = handlers["play_script"]([{"op": "down", "key": "q"}])
    assert drag.error == down.error == "SECURE_DESKTOP_UNAVAILABLE"
    assert ctx.backends["input"].calls == []
    up = handlers["play_script"]([{"op": "up", "key": "q"}])
    assert up.status == "ok"
    assert ctx.backends["input"].calls == [("key_up", "q")]


def test_play_script_backend_resolution_failure_is_structured(tmp_path: Path) -> None:
    from winact_mcp.extensions.wow import tool_handlers

    ctx = context(tmp_path, policy=AllowPolicy())
    ctx.backends.pop("input")
    result = tool_handlers(ctx)["play_script"]([{"op": "tap", "key": "w"}])
    data = payload(result)
    assert result.status == "error"
    assert result.error == "input_backend_error"
    assert data["cleanup"]["called"] is False
    assert data["cleanup"]["reason"] == "backend_resolution_failed_before_input"
    assert data["held_at_error"] == {"keys": [], "buttons": []}
    assert data["held_inputs"]["counts"] == {"keys": 0, "buttons": 0}


@pytest.mark.parametrize("candidate", ["singleton", "factory"])
def test_play_script_mapping_miss_falls_through_to_other_explicit_candidates(
    tmp_path: Path, candidate: str
) -> None:
    from winact_mcp.extensions.wow import tool_handlers

    mapped_backend = FakeInput()
    selected_backend = FakeInput()
    selected_name = "fake"
    ctx = context(tmp_path, policy=AllowPolicy(), backend=selected_backend)
    ctx.backends["input_backends"] = {"mapped": mapped_backend}

    factory_calls: list[tuple[str, str | None]] = []
    if candidate == "factory":
        selected_name = "factory"
        selected_backend.name = selected_name
        ctx.backends.pop("input")

        class Factory:
            @staticmethod
            def create(name: str, *, platform_name: str | None = None) -> FakeInput:
                factory_calls.append((name, platform_name))
                return selected_backend

        ctx.backends["input_backend_factory"] = Factory()

    result = tool_handlers(ctx)["play_script"](
        [{"op": "tap", "key": "w"}], input_backend=selected_name
    )

    assert result.status == "ok"
    assert selected_backend.calls == [("key_down", "w"), ("key_up", "w")]
    assert mapped_backend.calls == []
    assert factory_calls == (
        [("factory", None)] if candidate == "factory" else []
    )


@pytest.mark.parametrize("backend_layout", ["unknown_mapping", "mismatched_singleton"])
def test_play_script_rejects_an_explicit_unknown_backend_without_delivery(
    tmp_path: Path, backend_layout: str
) -> None:
    from winact_mcp.extensions.wow import tool_handlers

    backend = FakeInput()
    ctx = context(tmp_path, policy=AllowPolicy(), backend=backend)
    if backend_layout == "unknown_mapping":
        ctx.backends["input_backends"] = {"configured": backend}

    result = tool_handlers(ctx)["play_script"](
        [{"op": "tap", "key": "w"}], input_backend="missing"
    )

    assert result.error == "input_backend_not_found"
    assert payload(result)["error"] == "input_backend_not_found"
    assert backend.calls == []


def test_wow_drag_rejects_a_configured_unknown_backend_without_delivery(
    tmp_path: Path,
) -> None:
    from winact_mcp.extensions.wow import tool_handlers

    backend = FakeInput()
    ctx = context(tmp_path, policy=AllowPolicy(), backend=backend)
    ctx.config["wow"] = {"input_backend": "missing"}
    ctx.backends["input_backends"] = {"configured": backend}

    result = tool_handlers(ctx)["wow_drag_drop"](
        0, 0, 12, 0, save_before=False, save_after=False
    )

    assert result.error == "input_backend_not_found"
    assert backend.calls == []


def test_play_script_releases_held_input_on_error(tmp_path: Path) -> None:
    from winact_mcp.extensions.wow import tool_handlers

    backend = FakeInput(fail_key="bad")
    result = tool_handlers(context(tmp_path, policy=AllowPolicy(), backend=backend))["play_script"]([
        {"op": "down", "key": "w"},
        {"op": "down", "key": "bad"},
    ])
    data = payload(result)
    assert result.status == "error"
    assert data["cleanup"]["called"] is True
    assert ("key_up", "w") in backend.calls
    assert data["held_inputs"]["counts"] == {"keys": 0, "buttons": 0}


@pytest.mark.parametrize(
    ("step", "down_call", "up_call", "remaining"),
    [
        (
            {"op": "down", "key": "q"},
            ("key_down", "q"),
            ("key_up", "q"),
            {"keys": 1, "buttons": 0},
        ),
        (
            {"op": "down", "button": "right"},
            ("mouse_down", None, None, "right"),
            ("mouse_up", None, None, "right"),
            {"keys": 0, "buttons": 1},
        ),
    ],
)
def test_engine_script_partial_down_attempts_release_and_retains_failed_entry(
    tmp_path: Path,
    step: dict[str, Any],
    down_call: tuple[Any, ...],
    up_call: tuple[Any, ...],
    remaining: dict[str, int],
) -> None:
    from winact_mcp.core.action_engine import (
        ActionDeliveryError,
        VerifiedActionEngine,
    )
    from winact_mcp.extensions.wow import tool_handlers

    class PartialDownBackend(FakeInput):
        def key_down(self, key: str) -> None:
            super().key_down(key)
            raise ActionDeliveryError(
                "INPUT_PARTIAL", requested=2, inserted=1, stage="script_key_down"
            )

        def key_up(self, key: str) -> None:
            super().key_up(key)
            if key == "q":
                raise RuntimeError("release failed")

        def mouse_down(self, x=None, y=None, *, button="left") -> None:
            super().mouse_down(x, y, button=button)
            raise ActionDeliveryError(
                "INPUT_PARTIAL", requested=2, inserted=1, stage="script_mouse_down"
            )

        def mouse_up(self, x=None, y=None, *, button="left") -> None:
            super().mouse_up(x, y, button=button)
            if button == "right":
                raise RuntimeError("release failed")

    class Topology:
        @staticmethod
        def snapshot() -> Any:
            return type("Snapshot", (), {"generation": 1})()

    class Guard:
        @staticmethod
        def check_active(**_kwargs: Any) -> tuple[dict[str, Any], dict[str, bool]]:
            return {}, {"prevented": False}

    backend = PartialDownBackend()
    ctx = context(tmp_path, policy=AllowPolicy(), backend=backend)
    registry = ctx.backends["input_registry"]
    ctx.backends["action_engine"] = VerifiedActionEngine(
        topology=Topology(),
        resolver=object(),
        target_guard=Guard(),
        registry=registry,
        verify_fn=lambda _before, _after, _settings: {"matched": True},
    )

    result = payload(tool_handlers(ctx)["play_script"]([step]))

    assert result["error"] == "child_action_failed:INPUT_PARTIAL"
    assert down_call in backend.calls
    assert up_call in backend.calls
    assert result["child_receipts"][0]["status"] == "INPUT_PARTIAL"
    assert result["held_inputs"]["counts"] == remaining


def test_play_script_uses_injected_backend_for_safe_subset(tmp_path: Path) -> None:
    from winact_mcp.extensions.wow import tool_handlers

    backend = FakeInput()
    out = payload(tool_handlers(context(tmp_path, policy=AllowPolicy(), backend=backend))["play_script"]([
        {"tool": "move_to", "x": 1, "y": 2},
        {"op": "click", "x": 3, "y": 4},
        {"op": "tap", "key": "space", "duration_ms": 1},
    ]))
    assert out["status"] == "ok"
    assert out["completed"] == 3
    assert backend.calls[:4] == [("move_to", 1, 2, 0.0), ("click", 3, 4, 1, 0.0, "left"), ("key_down", "space"), ("key_up", "space")]


def test_play_script_default_timeout_expanded_budget_duration_cap_and_cleanup(tmp_path: Path) -> None:
    from winact_mcp.extensions.wow import tool_handlers

    now = 0.0
    sleeps: list[float] = []

    def clock() -> float:
        return now

    def sleeper(seconds: float) -> None:
        nonlocal now
        sleeps.append(seconds)
        now += seconds

    backend = FakeInput()
    ctx = context(tmp_path, policy=AllowPolicy(), backend=backend)
    ctx.backends["clock"] = clock
    ctx.backends["sleep"] = sleeper
    result = payload(tool_handlers(ctx)["play_script"]([{"op": "sleep", "ms": 60000} for _ in range(20)]))
    assert result["status"] == "TIMEOUT"
    assert result["error"] == "timeout:max_total_ms"
    assert result["max_total_ms"] == 600000
    assert sum(sleeps) == 600.0

    invalid = payload(tool_handlers(context(tmp_path, policy=AllowPolicy(), backend=FakeInput()))["play_script"]([{"op": "sleep", "ms": 60001}]))
    assert invalid["error"] == "sleep_ms_out_of_bounds"

    backend2 = FakeInput()
    repeated = payload(tool_handlers(context(tmp_path, policy=AllowPolicy(), backend=backend2))["play_script"]([
        {"op": "repeat_until", "max_repeats": 125, "steps": [{"op": "tap", "key": "w"}, {"op": "tap", "key": "a"}, {"op": "tap", "key": "s"}], "condition": {"kind": "color", "rgb": [255, 255, 255]}}
    ]))
    assert repeated["error"] == "too_many_executed_steps"
    assert repeated["cleanup"]["called"] is True
    assert repeated["held_inputs"]["counts"] == {"keys": 0, "buttons": 0}


def _runtime_script_engine(ctx: ToolContext, *, input_preflight=None, guard=None):
    """Use the production verifier, so empty observations cannot pass silently."""
    from types import SimpleNamespace

    from winact_mcp.core.action_engine import TargetGuard, VerifiedActionEngine
    from winact_mcp.runtime import _action_engine_verify_fn

    class Topology:
        def snapshot(self):
            return SimpleNamespace(generation=1)

    class Resolver:
        def resolve(self, request, _snapshot):
            return SimpleNamespace(
                ok=True, resolved=SimpleNamespace(x=request.x, y=request.y)
            )

    return VerifiedActionEngine(
        topology=Topology(),
        resolver=Resolver(),
        target_guard=guard or TargetGuard(
            active_window_fn=lambda: {"process": "expected.exe"},
            hit_test_fn=lambda _x, _y: {"window": {"process": "expected.exe"}},
        ),
        registry=ctx.backends["input_registry"],
        input_preflight=input_preflight,
        verify_fn=_action_engine_verify_fn,
    )


@pytest.mark.parametrize("rgb, expected", [([1, 0, 0], "ok"), ([255, 0, 0], "error")])
def test_script_runtime_engine_leaves_visual_verification_to_assertions(tmp_path, rgb, expected):
    from winact_mcp.extensions.wow import tool_handlers

    ctx = context(tmp_path, policy=AllowPolicy())
    ctx.backends["action_engine"] = _runtime_script_engine(ctx)
    out = payload(tool_handlers(ctx)["play_script"]([
        {"op": "tap", "key": "space"},
        {"op": "click", "x": 3, "y": 4},
        {"op": "assert_color", "point": [0, 0], "rgb": rgb, "tolerance": 0},
    ]))

    assert out["status"] == expected
    assert [receipt["status"] for receipt in out["child_receipts"]] == ["COMPLETED", "COMPLETED"]
    assert ctx.backends["input"].calls[:3] == [("key_down", "space"), ("key_up", "space"), ("click", 3, 4, 1, 0.0, "left")]
    assert not any(call[0] in {"click", "key_down"} for call in ctx.backends["input"].calls[3:])
    assert ctx.backends["capture"].count == 1
    if expected == "error":
        assert out["error"] == "assert_failed:color"
        assert out["stopped_path"] == [2]


@pytest.mark.parametrize("release", [{"key": "w"}, {"button": "right"}])
def test_script_runtime_engine_releases_input_after_secure_desktop_transition(tmp_path, release):
    from winact_mcp.core.action_engine import InputSecurityError
    from winact_mcp.extensions.wow import tool_handlers

    ctx = context(tmp_path, policy=AllowPolicy())
    backend = ctx.backends["input"]

    def preflight():
        if backend.calls:
            raise InputSecurityError("SECURE_DESKTOP_UNAVAILABLE")

    ctx.backends["action_engine"] = _runtime_script_engine(ctx, input_preflight=preflight)
    out = payload(tool_handlers(ctx)["play_script"]([
        {"op": "down", **release}, {"op": "up", **release},
        {"op": "tap", "key": "space"},
    ]))

    assert [receipt["status"] for receipt in out["child_receipts"]] == [
        "COMPLETED", "COMPLETED", "SECURE_DESKTOP_UNAVAILABLE",
    ]
    assert out["stopped_path"] == [2]
    assert out["held_inputs"]["counts"] == {"keys": 0, "buttons": 0}
    if "key" in release:
        assert backend.calls[:2] == [("key_down", "w"), ("key_up", "w")]
    else:
        assert backend.calls[:2] == [("mouse_down", None, None, "right"), ("mouse_up", None, None, "right")]
    assert ("key_down", "space") not in backend.calls


@pytest.mark.parametrize("step", [
    {"op": "click", "x": 3, "y": 4},
    {"op": "move_to", "x": 3, "y": 4},
    {"op": "down", "button": "right", "x": 3, "y": 4},
])
def test_script_runtime_engine_checks_point_target_before_delivery(tmp_path, step):
    from winact_mcp.core.action_engine import TargetGuard
    from winact_mcp.extensions.wow import tool_handlers

    points = []

    def hit_test(x, y):
        points.append((x, y))
        return {"window": {"process": "other.exe"}}

    guard = TargetGuard(
        active_window_fn=lambda: {"process": "expected.exe"}, hit_test_fn=hit_test,
    )
    ctx = context(tmp_path, policy=AllowPolicy())
    ctx.backends["target_guard"] = guard
    ctx.backends["action_engine"] = _runtime_script_engine(ctx, guard=guard)
    out = payload(tool_handlers(ctx)["play_script"](
        [step], expected_app="expected.exe", fail_on_mismatch=True,
        release_on_error=False,
    ))

    assert out["error"] == "child_action_failed:TARGET_MISMATCH"
    assert points == [(3, 4)]
    assert not any(call[0] in {"click", "move_to", "mouse_down"} for call in ctx.backends["input"].calls)
