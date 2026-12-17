"""Input validation must precede native effects and held-input bookkeeping."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from winact_mcp.backends.input import PyAutoGuiInputBackend
from winact_mcp.backends.win32 import SendInputBackend
from winact_mcp.core.action_engine import VerifiedActionEngine
from winact_mcp.core.input_service import shared_drag_delivery
from winact_mcp.state.control_state import ControlLeaseManager
from winact_mcp.state.input_state import HeldInputRegistry
from winact_mcp.tools.context import ToolContext
from winact_mcp.tools.input import tool_handlers


class NativeInputSink:
    """Replace only the Windows boundary while exercising real event builders."""

    def __init__(self) -> None:
        self.events: list[Any] = []
        self.moves: list[tuple[int, int]] = []
        self.held: set[int] = set()
        self.held_buttons: set[str] = set()
        self.fail_after_down = False
        self.blocked_releases: set[int] = set()
        self.blocked_button_releases: set[str] = set()

    def SetCursorPos(self, x: int, y: int) -> bool:
        self.moves.append((x, y))
        return True

    def send(self, events: list[Any], *, stage: str) -> None:
        del stage
        for event in events:
            kind, payload = event
            is_down = False
            if kind == 1:
                scan, flags = payload["ki"][1:3]
                if flags & 0x0002 and scan in self.blocked_releases:
                    raise OSError("synthetic key-up failure")
                if flags & 0x0002:
                    self.held.discard(scan)
                else:
                    self.held.add(scan)
                    is_down = True
            else:
                flags = payload["mi"][3]
                down = {0x0002: "left", 0x0008: "right", 0x0020: "middle"}
                up = {0x0004: "left", 0x0010: "right", 0x0040: "middle"}
                if flags in down:
                    self.held_buttons.add(down[flags])
                    is_down = True
                if flags in up:
                    if up[flags] in self.blocked_button_releases:
                        raise OSError("synthetic button-up failure")
                    self.held_buttons.discard(up[flags])
            self.events.append(event)
            if is_down and self.fail_after_down:
                self.fail_after_down = False
                raise OSError("synthetic failure after native delivery")


def portable_backend() -> tuple[Any, NativeInputSink]:
    backend = object.__new__(SendInputBackend)
    sink = NativeInputSink()
    backend._keyboard_input_type = lambda *values: values
    backend._mouse_input_type = lambda *values: values
    backend._input_union_type = lambda **values: values
    backend._input_type = lambda kind, values: (kind, values)
    backend._user32 = sink
    backend._send = sink.send
    return backend, sink


def test_ctrl_click_is_one_native_batch_with_balanced_downs() -> None:
    backend, sink = portable_backend()
    batches = []

    def send(events, *, stage):
        batches.append(len(events))
        sink.send(events, stage=stage)

    backend._send = send
    backend.ctrl_click()
    assert batches == [4]
    down, press, release, up = sink.events
    assert down[1]["ki"][1:3] == (0x1D, 8)
    assert press[1]["mi"][3] == 2 and release[1]["mi"][3] == 4
    assert up[1]["ki"][1:3] == (0x1D, 10)
    assert not sink.held and not sink.held_buttons


@pytest.fixture(params=[False, True], ids=["direct", "engine"])
def input_runtime(request: Any):
    backend, sink = portable_backend()
    registry = HeldInputRegistry()
    lease = ControlLeaseManager()
    backends: dict[str, Any] = {
        "input": backend,
        "input_registry": registry,
        "control_lease": lease,
        "sleep": lambda _: None,
    }
    if request.param:
        backends["action_engine"] = VerifiedActionEngine(
            topology=SimpleNamespace(snapshot=lambda: SimpleNamespace(generation=1)),
            resolver=SimpleNamespace(
                resolve=lambda point, _: SimpleNamespace(
                    ok=True, resolved=SimpleNamespace(x=point.x, y=point.y)
                )
            ),
            target_guard=SimpleNamespace(
                check_active=lambda **_: ({}, {"prevented": False}),
                check_point=lambda *_, **__: ({}, {"prevented": False}),
            ),
            registry=registry,
            lease=lease,
            verify_fn=lambda *_: {"matched": True},
        )
    handlers = tool_handlers(ToolContext(backends=backends))
    yield handlers, backend, sink, registry
    lease.close()


@pytest.mark.parametrize(
    ("alias", "scan"),
    [
        ("win", 0x5B),
        ("winleft", 0x5B),
        ("lwin", 0x5B),
        ("cmd", 0x5B),
        ("winright", 0x5C),
        ("rwin", 0x5C),
    ],
)
def test_windows_hotkey_aliases_emit_extended_down_and_reverse_up(
    alias: str, scan: int
) -> None:
    backend, sink = portable_backend()

    backend.hotkey(alias, "r")

    assert [event[1]["ki"][:3] for event in sink.events] == [
        (0, scan, 0x0009),
        (0, 0x13, 0x0008),
        (0, 0x13, 0x000A),
        (0, scan, 0x000B),
    ]
    assert sink.held == set()


@pytest.mark.parametrize("keys", [["ctrl", "unsupported"], ["unsupported", "ctrl"]])
def test_invalid_hotkey_sequence_leaves_no_effects_or_held_entries(
    input_runtime: Any, keys: list[str]
) -> None:
    handlers, _, sink, registry = input_runtime

    result = handlers["hotkey"](keys, verify=False)

    assert registry.snapshot()["counts"] == {"keys": 0, "buttons": 0}
    assert sink.events == []
    assert result.error == "unsupported_key"


@pytest.mark.parametrize("tool", ["key_down", "tap"])
def test_invalid_press_does_not_release_a_previous_hold(
    input_runtime: Any, tool: str
) -> None:
    handlers, _, sink, registry = input_runtime
    assert handlers["key_down"]("shift").status == "ok"
    before = registry.snapshot()
    sink.events.clear()

    result = handlers[tool]("unsupported")

    assert registry.snapshot() == before
    assert sink.events == []
    assert sink.held == {0x2A}
    assert result.error == "unsupported_key"


@pytest.mark.parametrize("tool", ["click", "drag"])
def test_invalid_mouse_button_does_not_move_or_dirty_registry(
    input_runtime: Any, tool: str
) -> None:
    handlers, _, sink, registry = input_runtime
    arguments = (
        {"x": 5, "y": 7}
        if tool == "click"
        else {"start_x": 5, "start_y": 7, "end_x": 9, "end_y": 11}
    )

    result = handlers[tool](**arguments, button="unsupported", verify=False)

    assert sink.moves == []
    assert sink.events == []
    assert registry.snapshot()["counts"] == {"keys": 0, "buttons": 0}
    assert result.error == "unsupported_button"


@pytest.mark.parametrize("operation", ["click", "mouse_down", "mouse_up"])
def test_native_button_validation_precedes_cursor_movement(operation: str) -> None:
    backend, sink = portable_backend()

    with pytest.raises(ValueError, match="unsupported mouse button"):
        getattr(backend, operation)(4, 6, button="unsupported")

    assert sink.moves == []
    assert sink.events == []


def test_clear_first_validates_delete_before_selecting_text(
    input_runtime: Any, monkeypatch: Any
) -> None:
    from winact_mcp.backends.win32 import KEY_TO_SCANCODE

    handlers, _, sink, registry = input_runtime
    monkeypatch.delitem(KEY_TO_SCANCODE, "delete")

    result = handlers["type_text"]("replacement", clear_first=True, verify=False)

    assert sink.events == []
    assert registry.snapshot()["counts"] == {"keys": 0, "buttons": 0}
    assert result.error == "unsupported_key"


def test_unavailable_unicode_does_not_clear_existing_text(input_runtime: Any) -> None:
    handlers, backend, sink, registry = input_runtime
    backend.unicode_available = False

    result = handlers["type_text"]("replacement", clear_first=True, verify=False)

    assert result.status == "error"
    assert sink.events == []
    assert registry.snapshot()["counts"] == {"keys": 0, "buttons": 0}


@pytest.mark.parametrize("operation", ["key_down", "key_up", "hotkey"])
def test_pyautogui_rejects_invalid_keys_before_calling_native_input(
    operation: str,
) -> None:
    calls: list[Any] = []
    module = SimpleNamespace(
        isValidKey=lambda key: key in {"ctrl", "r", "win", "winleft", "winright"},
        keyDown=lambda key: calls.append(("down", key)),
        keyUp=lambda key: calls.append(("up", key)),
        hotkey=lambda *keys: calls.append(("hotkey", *keys)),
    )
    backend = PyAutoGuiInputBackend(module_loader=lambda _: module)

    with pytest.raises(ValueError, match="unsupported key"):
        if operation == "hotkey":
            backend.hotkey("ctrl", "unsupported")
        else:
            getattr(backend, operation)("unsupported")

    assert calls == []


def test_pyautogui_tool_prevalidation_keeps_registry_and_valid_prefix_untouched() -> (
    None
):
    calls: list[Any] = []
    module = SimpleNamespace(
        isValidKey=lambda key: key == "ctrl",
        hotkey=lambda *keys: calls.append(keys),
        keyUp=lambda key: calls.append((key,)),
    )
    backend = PyAutoGuiInputBackend(module_loader=lambda _: module)
    registry = HeldInputRegistry()
    handlers = tool_handlers(
        ToolContext(backends={"input": backend, "input_registry": registry})
    )

    result = handlers["hotkey"](["ctrl", "unsupported"])

    assert result.error == "unsupported_key"
    assert calls == []
    assert registry.snapshot()["counts"] == {"keys": 0, "buttons": 0}


@pytest.mark.parametrize(
    ("alias", "native"), [("lwin", "winleft"), ("rwin", "winright"), ("cmd", "win")]
)
def test_pyautogui_windows_aliases_use_supported_native_names(
    alias: str, native: str
) -> None:
    calls: list[Any] = []
    module = SimpleNamespace(
        isValidKey=lambda key: key in {"win", "winleft", "winright", "r"},
        hotkey=lambda *keys: calls.append(keys),
    )
    backend = PyAutoGuiInputBackend(module_loader=lambda _: module)

    backend.hotkey(alias, "r")

    assert calls == [(native, "r")]


@pytest.mark.parametrize("operation", ["click", "mouse_down", "mouse_up"])
def test_pyautogui_rejects_invalid_button_before_native_call(operation: str) -> None:
    calls: list[Any] = []
    module = SimpleNamespace(
        click=lambda *args, **kwargs: calls.append((args, kwargs)),
        mouseDown=lambda *args, **kwargs: calls.append((args, kwargs)),
        mouseUp=lambda *args, **kwargs: calls.append((args, kwargs)),
    )
    backend = PyAutoGuiInputBackend(module_loader=lambda _: module)

    with pytest.raises(ValueError, match="unsupported mouse button"):
        getattr(backend, operation)(4, 6, button="unsupported")

    assert calls == []


def test_shared_drag_validates_button_before_first_movement() -> None:
    backend, sink = portable_backend()
    registry = HeldInputRegistry()

    with pytest.raises(ValueError):
        shared_drag_delivery(
            backend=backend,
            registry=registry,
            backend_name="sendinput",
            start_x=4,
            start_y=6,
            end_x=8,
            end_y=10,
            button="unsupported",
            duration=0,
            hold_before=0,
            hold_after=0,
            move_steps=1,
            sleep_fn=lambda _: None,
        )

    assert sink.moves == []
    assert registry.snapshot()["counts"] == {"keys": 0, "buttons": 0}


@pytest.mark.parametrize(
    ("tool", "arguments", "scan"),
    [
        ("tap", {"key": "shift"}, 0x2A),
        (
            "type_text",
            {"text": "replacement", "clear_first": True, "verify": False},
            0x1D,
        ),
    ],
)
def test_uncertain_down_stays_owned_until_release_succeeds(
    input_runtime: Any, tool: str, arguments: dict[str, Any], scan: int
) -> None:
    handlers, _, sink, registry = input_runtime
    acquired = handlers["control_lease_acquire"](owner="first")
    token = acquired.data["lease"]["token"]
    sink.fail_after_down = True
    sink.blocked_releases.add(scan)

    result = handlers[tool](**arguments)

    assert result.status == "error"
    assert sink.held == {scan}
    assert registry.snapshot()["counts"] == {"keys": 1, "buttons": 0}
    refused = handlers["control_lease_release"](token=token)
    assert refused.data["reason"] == "cleanup_incomplete"
    sink.blocked_releases.clear()
    assert handlers["stop_all_input"](release_common=False).data["status"] == "released"
    assert registry.snapshot()["counts"] == {"keys": 0, "buttons": 0}
    assert sink.held == set()
    assert handlers["control_lease_release"](token=token).data["status"] == "released"
    assert (
        handlers["control_lease_acquire"](owner="second").data["status"] == "acquired"
    )


def test_hotkey_cleanup_continues_after_one_release_fails(input_runtime: Any) -> None:
    handlers, _, sink, registry = input_runtime
    acquired = handlers["control_lease_acquire"](owner="first")
    token = acquired.data["lease"]["token"]
    sink.fail_after_down = True
    sink.blocked_releases.add(0x1D)

    result = handlers["hotkey"](["ctrl", "a"], verify=False)

    assert result.status == "error"
    assert [entry["key"] for entry in registry.snapshot()["keys"]] == ["ctrl"]
    assert (
        handlers["control_lease_release"](token=token).data["reason"]
        == "cleanup_incomplete"
    )
    sink.blocked_releases.clear()
    assert handlers["control_lease_release"](token=token).data["status"] == "released"
    assert registry.snapshot()["counts"] == {"keys": 0, "buttons": 0}
    assert (
        handlers["control_lease_acquire"](owner="second").data["status"] == "acquired"
    )


@pytest.mark.parametrize("tool", ["click", "drag"])
def test_uncertain_mouse_down_blocks_lease_release_until_cleanup(
    input_runtime: Any, tool: str
) -> None:
    handlers, _, sink, registry = input_runtime
    arguments = (
        {"x": 5, "y": 7}
        if tool == "click"
        else {"start_x": 5, "start_y": 7, "end_x": 9, "end_y": 11}
    )
    token = handlers["control_lease_acquire"](owner="first").data["lease"]["token"]
    sink.fail_after_down = True
    sink.blocked_button_releases.add("left")

    assert handlers[tool](**arguments, verify=False).status == "error"
    assert sink.held_buttons == {"left"}
    assert registry.snapshot()["counts"] == {"keys": 0, "buttons": 1}
    assert (
        handlers["control_lease_release"](token=token).data["reason"]
        == "cleanup_incomplete"
    )
    sink.blocked_button_releases.clear()
    assert handlers["control_lease_release"](token=token).data["status"] == "released"
    assert registry.snapshot()["counts"] == {"keys": 0, "buttons": 0}
    assert sink.held_buttons == set()
