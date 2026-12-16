from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from winact_mcp.state.control_state import ControlLeaseManager
from winact_mcp.state.input_state import HeldInputRegistry
from winact_mcp import server
from winact_mcp.core.action_engine import VerifiedActionEngine
from winact_mcp.tools.context import ToolContext
from winact_mcp.tools.input import tool_handlers


class FakeInput:
    name = "fake"

    def __init__(self, fail_key_down: bool = False) -> None:
        self.calls: list[tuple] = []
        self.fail_key_down = fail_key_down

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

    def scroll(self, amount: int, x=None, y=None) -> None:
        self.calls.append(("scroll", amount, x, y))

    def key_down(self, key: str) -> None:
        self.calls.append(("key_down", key))
        if self.fail_key_down:
            raise RuntimeError("boom")

    def key_up(self, key: str) -> None:
        self.calls.append(("key_up", key))

    def hotkey(self, *keys: str) -> None:
        self.calls.append(("hotkey", *keys))

    def type_text(self, text: str) -> None:
        self.calls.append(("type_text", text))


class DenyPolicy:
    def allow_tool(self, name: str, arguments: dict) -> bool:
        return False


@pytest.mark.parametrize("arguments", [
    {"element_name": "Save"}, {"control_type": "Button"},
    {"element_name": "Save", "x": 10, "y": 20},
])
def test_click_refuses_unsupported_selectors_before_delivery(arguments) -> None:
    backend = FakeInput()
    result = tool_handlers(ToolContext(backends={"input": backend}))["click"](**arguments)
    assert result.error == "unsupported_selector"
    assert backend.calls == []


def test_empty_legacy_selectors_preserve_coordinate_click() -> None:
    backend = FakeInput()
    result = tool_handlers(ToolContext(backends={"input": backend}))["click"](
        element_name="", control_type="", x=10, y=20,
    )
    assert result.status == "ok"
    assert backend.calls == [("click", 10, 20, 1, 0.0, "left")]


@pytest.fixture(params=[False, True], ids=["direct", "engine"])
def leased_input_runtime(request):
    now = [100.0]
    lease = ControlLeaseManager(clock=lambda: now[0])
    backend = FakeInput()
    registry = HeldInputRegistry()
    window = {"hwnd": 7, "title": "Synthetic editor"}
    hit = {"window": window, "root_window": window}
    context = ToolContext(
        backends={
            "input": backend,
            "input_registry": registry,
            "control_lease": lease,
            "active_window": lambda: window,
            "hit_test": lambda _x, _y: hit,
            "sleep": lambda _: None,
        },
        config={"input": {"require_control_lease": True}},
    )
    if request.param:
        context.backends["action_engine"] = VerifiedActionEngine(
            topology=SimpleNamespace(snapshot=lambda: SimpleNamespace(generation=1)),
            resolver=SimpleNamespace(
                resolve=lambda point, _: SimpleNamespace(
                    ok=True, resolved=SimpleNamespace(x=point.x, y=point.y), reason=None,
                )
            ),
            target_guard=SimpleNamespace(
                check_active=lambda **_: (hit, {"prevented": False}),
                check_point=lambda *_, **__: (hit, {"prevented": False}),
            ),
            registry=registry,
            lease=lease,
            verify_fn=lambda *_: {"matched": True},
        )
    handlers = tool_handlers(context)
    context.backends["tool_handlers"] = handlers
    yield SimpleNamespace(
        context=context, backend=backend, registry=registry,
        lease=lease, now=now, handlers=handlers,
    )
    lease.close()


@pytest.mark.parametrize(
    ("tool", "arguments", "delivered_call"),
    [
        ("click", {"x": 10, "y": 20, "hwnd": 7, "verify": False},
         ("click", 10, 20, 1, 0.0, "left")),
        ("drag", {"start_x": 10, "start_y": 20, "end_x": 30, "end_y": 40,
                  "duration": 0, "hold_before": 0, "hold_after": 0,
                  "move_steps": 1, "verify": False},
         ("mouse_down", None, None, "left")),
        ("type_text", {"text": "example", "hwnd": 7, "verify": False},
         ("type_text", "example")),
        ("hotkey", {"keys": ["ctrl", "c"], "verify": False},
         ("hotkey", "ctrl", "c")),
        ("scroll", {"x": 10, "y": 20}, ("scroll", -3, 10, 20)),
        ("tap", {"key": "space"}, ("key_down", "space")),
        ("mouse_move_relative", {"dx": 2, "dy": -2}, ("move_rel", 2, -2, 0.0)),
    ],
)
@pytest.mark.parametrize("token_state", ["valid", "missing", "wrong", "expired"])
def test_input_mutations_require_explicit_current_lease_token(
    leased_input_runtime, tool, arguments, delivered_call, token_state,
) -> None:
    runtime = leased_input_runtime
    acquired = runtime.handlers["control_lease_acquire"]("client", ttl_ms=1000)
    assert acquired.data["status"] == "acquired"
    token = acquired.data["lease"]["token"]
    arguments = dict(arguments)
    if token_state != "missing":
        arguments["control_lease_token"] = "wrong-token" if token_state == "wrong" else token
    if token_state == "expired":
        runtime.now[0] += 2
    if token_state != "valid" and tool != "drag":
        # Force can waive a target mismatch, never lease authentication.
        arguments["force"] = True

    result = runtime.handlers[tool](**arguments)

    if token_state == "valid":
        assert result.status == "ok", result.data
        assert delivered_call in runtime.backend.calls
    else:
        assert result.error == "control_lease_required"
        assert result.data["lease"]["reason"] == (
            "expired" if token_state == "expired" else "not_owner"
        )
        assert runtime.backend.calls == []
    assert runtime.registry.snapshot()["counts"] == {"keys": 0, "buttons": 0}
    assert token not in result.model_dump_json()
    assert "wrong-token" not in result.model_dump_json()


def test_batch_forwards_lease_tokens_without_disclosing_them(
    leased_input_runtime, tmp_path,
) -> None:
    from winact_mcp.diagnostics.events import ActionEventLog, LOG_NAME
    from winact_mcp.tools.automation import batch

    runtime = leased_input_runtime
    acquired = runtime.handlers["control_lease_acquire"]("client", ttl_ms=1000)
    token = acquired.data["lease"]["token"]
    event_log = ActionEventLog(tmp_path)
    runtime.context.backends["tool_handlers"] = {
        name: event_log.wrap(name, handler)
        for name, handler in runtime.handlers.items()
    }
    result = batch(runtime.context, [
        {"tool": "click", "args": {"x": 10, "y": 20, "verify": False,
                                   "control_lease_token": token}},
        {"tool": "type_text", "args": {"text": "example", "control_lease_token": token}},
        {"tool": "tap", "args": {"key": "space", "control_lease_token": "wrong-token",
                                 "force": True}},
        {"tool": "type_text", "args": {"text": "must not run", "control_lease_token": token}},
    ])

    assert result.data["count"] == 3
    assert result.data["aggregate_status"] == "error"
    assert [step["status"] for step in result.data["steps"]] == ["ok", "ok", "error"]
    assert ("click", 10, 20, 1, 0.0, "left") in runtime.backend.calls
    assert ("type_text", "example") in runtime.backend.calls
    assert ("key_down", "space") not in runtime.backend.calls
    assert ("type_text", "must not run") not in runtime.backend.calls
    assert token not in result.model_dump_json()
    log_text = (tmp_path / LOG_NAME).read_text(encoding="utf-8")
    assert token not in log_text
    assert "wrong-token" not in log_text
    assert len(log_text.splitlines()) == 3


def test_valid_token_cannot_deliver_after_lease_expires_during_preflight(
    leased_input_runtime,
) -> None:
    runtime = leased_input_runtime
    acquired = runtime.handlers["control_lease_acquire"]("client", ttl_ms=1000)
    token = acquired.data["lease"]["token"]

    def expire_after_token_validation() -> None:
        runtime.now[0] += 2

    runtime.context.backends["input_preflight"] = expire_after_token_validation
    result = runtime.handlers["tap"]("space", control_lease_token=token)

    assert result.error in {"control_lease_required", "control_lease_expired"}
    assert runtime.backend.calls == []
    assert runtime.registry.snapshot()["counts"] == {"keys": 0, "buttons": 0}
    assert token not in result.model_dump_json()


def payload(result):
    return json.loads(result.text)


class RecordingEngine:
    """Exercise action-plan builders without coupling these tests to topology."""

    def __init__(self) -> None:
        self.plans = []

    def execute(self, plan, *, deliver_fn, before_fn, after_fn, backend_resolver):
        del backend_resolver
        self.plans.append(plan)
        deliver_fn(SimpleNamespace(x=13, y=17), HeldInputRegistry())
        before_fn()
        after_fn()
        return SimpleNamespace(
            status="COMPLETED",
            evidence={"verdict": {"matched": True}},
            resolved={"x": 13, "y": 17},
            timing={"total_ms": 0.0},
        )


def test_input_mutators_build_non_retrying_action_plans() -> None:
    backend = FakeInput()
    engine = RecordingEngine()
    ctx = ToolContext(
        backends={
            "input": backend,
            "input_registry": HeldInputRegistry(),
            "action_engine": engine,
            "sleep": lambda _: None,
        }
    )
    handlers = tool_handlers(ctx)

    handlers["click"](x=100, y=120)
    handlers["drag"](1, 2, 5, 6, hold_before=0, hold_after=0, move_steps=2)
    handlers["type_text"]("synthetic-secret", clear_first=True)
    handlers["hotkey"](["ctrl", "c"])
    handlers["scroll"](1, 2)
    handlers["key_down"]("a")
    handlers["key_up"]("a")
    handlers["tap"]("space")
    handlers["mouse_move_relative"](1, -1)

    assert [plan.tool for plan in engine.plans] == [
        "click",
        "drag",
        "type_text",
        "hotkey",
        "scroll",
        "key_down",
        "key_up",
        "tap",
        "mouse_move_relative",
    ]
    assert all(plan.max_retries == 0 for plan in engine.plans)
    assert engine.plans[0].verification_scope == {
        "left": 76,
        "top": 96,
        "width": 48,
        "height": 48,
    }
    assert engine.plans[1].verification_scope == {
        "left": -19,
        "top": -18,
        "width": 48,
        "height": 48,
    }
    assert engine.plans[0].verification_enabled is True
    assert engine.plans[1].verification_enabled is True
    assert all(plan.verification_enabled is False for plan in engine.plans[2:])
    assert engine.plans[5].preserve_held_input is True
    assert engine.plans[5].action_owner == engine.plans[6].action_owner
    assert "synthetic-secret" not in json.dumps(engine.plans[2].__dict__ if hasattr(engine.plans[2], "__dict__") else {})


def test_input_verification_prefers_expect_region_and_requires_a_capture_scope() -> None:
    engine = RecordingEngine()
    ctx = ToolContext(
        backends={
            "input": FakeInput(),
            "input_registry": HeldInputRegistry(),
            "action_engine": engine,
            "sleep": lambda _: None,
        }
    )
    handlers = tool_handlers(ctx)
    verify_region = {"left": 1, "top": 2, "width": 3, "height": 4}
    expect_region = {"left": 10, "top": 20, "width": 30, "height": 40}

    handlers["click"](
        x=100,
        y=100,
        verify_region=verify_region,
        expect_region=expect_region,
    )
    handlers["type_text"]("text", verify=True)

    assert engine.plans[0].verification_scope == expect_region
    assert engine.plans[0].verification_enabled is True
    assert engine.plans[1].verification_scope is None
    assert engine.plans[1].verification_enabled is False


def test_input_handlers_preserve_supported_options_in_action_plans() -> None:
    """Public compatibility controls must reach the engine without text payloads."""
    backend = FakeInput()
    engine = RecordingEngine()
    ctx = ToolContext(
        backends={
            "input": backend,
            "input_registry": HeldInputRegistry(),
            "action_engine": engine,
            "sleep": lambda _: None,
        }
    )
    handlers = tool_handlers(ctx)
    region = {"left": 10, "top": 20, "width": 30, "height": 40}

    handlers["click"](
        x=1, y=2, verify=True, retries=3, retry_interval_ms=17,
        verify_region=region, expect_region=region, focus_settle_ms=19,
        post_settle_ms=23, diff_threshold=0.2, scene_threshold=0.8,
        verify_condition={"kind": "unchanged"},
    )
    handlers["drag"](
        1, 2, 5, 6, hold_before=0, hold_after=0, verify=True, retries=4,
        retry_interval_ms=29, verify_region=region, expect_region=region,
        focus_settle_ms=31, post_settle_ms=37, diff_threshold=0.3,
        scene_threshold=0.7, verify_condition={"kind": "unchanged"},
    )
    handlers["type_text"](
        "private typed text", verify=True, retries=5, retry_interval_ms=41,
        verify_region=region, post_settle_ms=43, diff_threshold=0.4,
        verify_condition={"kind": "unchanged"},
    )
    handlers["hotkey"](
        ["ctrl", "shift", "x"], verify=True, retries=6, retry_interval_ms=47,
        verify_region=region, post_settle_ms=53, diff_threshold=0.5,
    )

    click_plan, drag_plan, text_plan, hotkey_plan = engine.plans
    for plan, retries, interval in (
        (click_plan, 3, 17),
        (drag_plan, 4, 29),
        (text_plan, 5, 41),
        (hotkey_plan, 6, 47),
    ):
        assert plan.verification_enabled is True
        assert plan.verification_scope == region
        assert plan.requested_retries == retries
        assert plan.requested_retry_interval_ms == interval
        assert plan.max_retries == 0
        assert plan.idempotent is False
    assert click_plan.verification == {
        "kind": "unchanged", "change_threshold": 0.2, "scene_threshold": 0.8,
    }
    assert drag_plan.verification == {
        "kind": "unchanged", "change_threshold": 0.3, "scene_threshold": 0.7,
    }
    assert text_plan.verification == {"kind": "unchanged", "change_threshold": 0.4}
    assert hotkey_plan.verification == {"kind": "changed", "change_threshold": 0.5}
    assert click_plan.focus_settle_ms == 19
    assert drag_plan.focus_settle_ms == 31
    assert text_plan.focus_settle_ms == 0
    assert hotkey_plan.focus_settle_ms == 0
    assert [
        click_plan.post_settle_ms,
        drag_plan.post_settle_ms,
        text_plan.post_settle_ms,
        hotkey_plan.post_settle_ms,
    ] == [23, 37, 43, 53]
    plan_dump = repr(engine.plans)
    assert "private typed text" not in plan_dump
    assert "Frame(" not in plan_dump


def test_engine_drag_is_endpoint_inclusive_and_registers_before_down() -> None:
    backend = FakeInput()
    engine = RecordingEngine()
    ctx = ToolContext(
        backends={"input": backend, "action_engine": engine, "sleep": lambda _: None}
    )

    result = payload(
        tool_handlers(ctx)["drag"](
            1, 2, 7, 8, button="right", duration=0.2,
            hold_before=0, hold_after=0, move_steps=3,
        )
    )

    assert result["status"] == "dragged"
    plan = engine.plans[0]
    assert plan.coordinates.x == 1
    assert plan.coordinates.y == 2
    assert [(point.x, point.y) for point in plan.additional_coordinates] == [(7, 8)]
    assert backend.calls == [
        ("move_to", 1, 2, 0.0),
        ("mouse_down", None, None, "right"),
        ("move_to", 3, 4, 0.2 / 3),
        ("move_to", 5, 6, 0.2 / 3),
        ("move_to", 7, 8, 0.2 / 3),
        ("mouse_up", None, None, "right"),
    ]


def test_mapping_miss_falls_through_to_explicit_singleton_and_factory() -> None:
    mapped_backend = FakeInput()
    singleton_backend = FakeInput()
    singleton_ctx = ToolContext(
        backends={
            "input_backends": {"mapped": mapped_backend},
            "input": singleton_backend,
        }
    )

    singleton_result = tool_handlers(singleton_ctx)["click"](input_backend="fake")

    assert singleton_result.status == "ok"
    assert len(singleton_backend.calls) == 1
    assert mapped_backend.calls == []

    factory_backend = FakeInput()
    factory_backend.name = "factory"

    class Factory:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str | None]] = []

        def create(self, name: str, *, platform_name: str | None = None):
            self.calls.append((name, platform_name))
            return factory_backend

    factory = Factory()
    factory_ctx = ToolContext(
        backends={
            "input_backends": {"mapped": mapped_backend},
            "input_backend_factory": factory,
        }
    )

    factory_result = tool_handlers(factory_ctx)["click"](input_backend="factory")

    assert factory_result.status == "ok"
    assert factory.calls == [("factory", None)]
    assert len(factory_backend.calls) == 1
    assert mapped_backend.calls == []

    unknown_backend = FakeInput()
    unknown_ctx = ToolContext(
        backends={
            "input_backends": {"mapped": mapped_backend},
            "input": unknown_backend,
        }
    )

    unknown_result = tool_handlers(unknown_ctx)["click"](input_backend="missing")

    assert unknown_result.error == "input_backend_error"
    assert unknown_backend.calls == []
    assert mapped_backend.calls == []


def test_only_persistent_engine_input_plans_use_the_active_sse_owner() -> None:
    backend = FakeInput()
    engine = RecordingEngine()
    ctx = ToolContext(backends={"input": backend, "action_engine": engine})
    token = server._active_action_owner.set("session-owner")  # type: ignore[attr-defined]
    try:
        handlers = tool_handlers(ctx)
        handlers["click"]()
        handlers["drag"](1, 2, 5, 6, hold_before=0, hold_after=0, move_steps=1)
        handlers["type_text"]("synthetic-secret")
        handlers["hotkey"](["ctrl", "c"])
        handlers["scroll"](1, 2)
        handlers["key_down"]("a")
        handlers["key_up"]("a")
        handlers["tap"]("space")
        handlers["mouse_move_relative"](1, -1)
    finally:
        server._active_action_owner.reset(token)  # type: ignore[attr-defined]

    assert len(engine.plans) == 9
    assert [plan.action_owner for plan in engine.plans] == [
        None,
        None,
        None,
        None,
        None,
        "session-owner",
        "session-owner",
        None,
        None,
    ]


def test_session_key_hold_survives_transient_actions_until_explicit_key_up() -> None:
    class Topology:
        @staticmethod
        def snapshot():
            return SimpleNamespace(generation=1)

    class Resolver:
        @staticmethod
        def resolve(request, _snapshot):
            return SimpleNamespace(
                ok=True,
                resolved=SimpleNamespace(x=request.x, y=request.y),
                reason=None,
            )

    class Guard:
        @staticmethod
        def check_active(**_kwargs):
            return {}, {"prevented": False, "mismatch": False}

        @staticmethod
        def check_point(_x, _y, **_kwargs):
            return {}, {"prevented": False, "mismatch": False}

    backend = FakeInput()
    registry = HeldInputRegistry()
    engine = VerifiedActionEngine(
        topology=Topology(),
        resolver=Resolver(),
        target_guard=Guard(),
        registry=registry,
        verify_fn=lambda _before, _after, _settings: {"matched": True},
    )
    ctx = ToolContext(
        backends={
            "input": backend,
            "input_registry": registry,
            "action_engine": engine,
            "sleep": lambda _: None,
        }
    )
    token = server._active_action_owner.set("session-owner")  # type: ignore[attr-defined]
    try:
        handlers = tool_handlers(ctx)
        assert handlers["key_down"]("a").status == "ok"
        assert registry.snapshot(owner="session-owner")["counts"] == {
            "keys": 1,
            "buttons": 0,
        }

        transient_results = (
            handlers["mouse_move_relative"](1, -1),
            handlers["click"](),
            handlers["drag"](
                1,
                2,
                5,
                6,
                hold_before=0,
                hold_after=0,
                move_steps=1,
            ),
        )
        assert all(result.status == "ok" for result in transient_results)
        assert registry.snapshot(owner="session-owner")["counts"] == {
            "keys": 1,
            "buttons": 0,
        }
        assert ("key_up", "a") not in backend.calls

        released = payload(handlers["key_up"]("a"))["released"]
    finally:
        server._active_action_owner.reset(token)  # type: ignore[attr-defined]

    assert released["was_tracked"] is True
    assert backend.calls.count(("key_up", "a")) == 1
    assert registry.snapshot(owner="session-owner")["counts"] == {
        "keys": 0,
        "buttons": 0,
    }


def test_key_up_and_stop_all_bypass_policy_to_release_inputs() -> None:
    backend = FakeInput()
    registry = HeldInputRegistry()
    registry.key_down("w", "fake")
    ctx = ToolContext(backends={"input": backend, "input_registry": registry}, policy=DenyPolicy())
    handlers = tool_handlers(ctx)

    up = payload(handlers["key_up"]("w"))
    assert up["status"] == "key_up"
    assert ("key_up", "w") in backend.calls
    assert registry.snapshot()["counts"] == {"keys": 0, "buttons": 0}

    registry.key_down("a", "fake")
    stopped = payload(handlers["stop_all_input"](release_common=False))
    assert stopped["status"] == "released"
    assert ("key_up", "a") in backend.calls
    assert registry.snapshot()["counts"]["keys"] == 0


def test_stop_all_input_preserves_unresolved_owner_state_when_backend_is_missing() -> None:
    registry = HeldInputRegistry()
    registry.key_down("w", "missing", owner="session-owner")
    handlers = tool_handlers(ToolContext(backends={"input_registry": registry}))

    stopped = payload(handlers["stop_all_input"]())

    assert stopped["status"] == "released_with_errors"
    assert stopped["held_after"]["counts"] == {"keys": 1, "buttons": 0}
    assert stopped["held_after"]["keys"][0]["owner"] == "session-owner"
    assert stopped["release_errors"] == [
        {"kind": "key", "name": "w", "error": "RuntimeError"},
        {"kind": "backend", "name": "common", "error": "RuntimeError"},
    ]
    assert registry.snapshot() == stopped["held_after"]


def test_engine_key_up_reports_the_stable_owner_entry_it_removes() -> None:
    class OwnerScopedEngine:
        def __init__(self, registry: HeldInputRegistry) -> None:
            self.registry = registry

        def execute(self, plan, *, deliver_fn, before_fn, after_fn, backend_resolver):
            del before_fn, after_fn, backend_resolver
            deliver_fn(None, self.registry.for_owner(plan.action_owner))
            return SimpleNamespace(
                status="COMPLETED",
                evidence={},
                resolved=None,
                timing={"total_ms": 0.0},
            )

    backend = FakeInput()
    registry = HeldInputRegistry()
    ctx = ToolContext(
        backends={
            "input": backend,
            "input_registry": registry,
            "action_engine": OwnerScopedEngine(registry),
        }
    )
    handlers = tool_handlers(ctx)

    handlers["key_down"]("a")
    released = payload(handlers["key_up"]("a"))["released"]

    assert released["was_tracked"] is True
    assert registry.snapshot()["counts"] == {"keys": 0, "buttons": 0}


def test_policy_blocks_input_press_but_not_status() -> None:
    backend = FakeInput()
    ctx = ToolContext(backends={"input": backend, "input_registry": HeldInputRegistry()}, policy=DenyPolicy())
    result = tool_handlers(ctx)["key_down"]("w")
    assert result.status == "policy_denied"
    assert backend.calls == []


def test_lease_required_and_token_allows_key_down_tracking() -> None:
    backend = FakeInput()
    registry = HeldInputRegistry()
    lease = ControlLeaseManager(token_factory=lambda: "tok")
    ctx = ToolContext(backends={"input": backend, "input_registry": registry, "control_lease": lease})
    handlers = tool_handlers(ctx)

    denied = payload(handlers["key_down"]("w", require_control_lease=True))
    assert denied["error"] == "control_lease_required"

    acquired = payload(handlers["control_lease_acquire"]("me", ttl_ms=5000))
    assert acquired["lease"]["token"] == "tok"
    ok = payload(handlers["key_down"]("w", require_control_lease=True, control_lease_token="tok"))
    assert ok["status"] == "key_down"
    assert registry.snapshot()["keys"][0]["key"] == "w"


def test_tap_releases_even_when_backend_down_operation_fails_after_tracking() -> None:
    class FailsOnUp(FakeInput):
        def key_up(self, key: str) -> None:
            self.calls.append(("key_up", key))

    backend = FailsOnUp()
    registry = HeldInputRegistry()
    ctx = ToolContext(backends={"input": backend, "input_registry": registry, "sleep": lambda _: None,
                                "active_window": lambda: {"hwnd": 42}})
    out = payload(tool_handlers(ctx)["tap"]("space", duration_ms=1))
    assert out["status"] == "tap"
    assert registry.snapshot()["counts"]["keys"] == 0


def test_guard_mismatch_prevents_click_before_backend_call() -> None:
    backend = FakeInput()
    ctx = ToolContext(
        backends={"input": backend, "hit_test": lambda x, y: {"window": {"title": "Other"}}}
    )
    result = tool_handlers(ctx)["click"](x=1, y=2, expected_window="Target", fail_on_mismatch=True)
    assert result.status == "policy_denied"
    assert payload(result)["status"] == "TARGET_MISMATCH"
    assert backend.calls == []
