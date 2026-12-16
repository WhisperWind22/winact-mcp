from __future__ import annotations

from types import SimpleNamespace

import pytest

from tests.desktop_e2e.fault_server import (
    PartialDragInputBackend,
    SidecarTimeoutCaptureBackend,
    inject_fault,
)
from winact_mcp.core.action_engine import ActionDeliveryError
from winact_mcp.extensions.native.sidecar import NativeSidecarTimeout


class _InputBackend:
    name = "fake"
    unicode_available = True

    def __init__(self) -> None:
        self.calls: list[tuple[object, ...]] = []

    def move_to(self, x: int, y: int, duration: float = 0.0) -> None:
        self.calls.append(("move_to", x, y, duration))

    def mouse_down(
        self,
        x: int | None = None,
        y: int | None = None,
        *,
        button: str = "left",
    ) -> None:
        self.calls.append(("mouse_down", x, y, button))

    def mouse_up(
        self,
        x: int | None = None,
        y: int | None = None,
        *,
        button: str = "left",
    ) -> None:
        self.calls.append(("mouse_up", x, y, button))


def test_partial_drag_fault_is_armed_only_after_real_button_down() -> None:
    backend = _InputBackend()
    fault = PartialDragInputBackend(backend)

    fault.move_to(10, 20)
    fault.mouse_down(button="left")
    with pytest.raises(ActionDeliveryError) as raised:
        fault.move_to(30, 40, 0.1)
    fault.mouse_up(button="left")
    fault.move_to(50, 60)

    assert raised.value.status == "INPUT_PARTIAL"
    assert (raised.value.requested, raised.value.inserted) == (1, 0)
    assert backend.calls == [
        ("move_to", 10, 20, 0.0),
        ("mouse_down", None, None, "left"),
        ("mouse_up", None, None, "left"),
        ("move_to", 50, 60, 0.0),
    ]


def test_sidecar_fault_raises_the_production_timeout_type() -> None:
    backend = SidecarTimeoutCaptureBackend()

    with pytest.raises(NativeSidecarTimeout):
        backend.diagnostics()
    with pytest.raises(NativeSidecarTimeout):
        backend.capture()


def test_fault_injection_replaces_only_the_declared_backend() -> None:
    input_backend = _InputBackend()
    context = SimpleNamespace(
        backends={
            "input": input_backend,
            "capture": object(),
            "capture_selector": object(),
        }
    )

    inject_fault(context, "partial-input")
    assert isinstance(context.backends["input"], PartialDragInputBackend)
    assert context.backends["capture_selector"] is not None

    inject_fault(context, "sidecar-timeout")
    assert isinstance(context.backends["capture"], SidecarTimeoutCaptureBackend)
    assert "capture_selector" not in context.backends
    assert context.backends["capture_backends"] == {
        "native": context.backends["capture"]
    }


def test_partial_drag_proves_completed_events_through_real_delivery_helper():
    from winact_mcp.core.input_service import shared_drag_delivery
    from winact_mcp.state.input_state import HeldInputRegistry
    from winact_mcp.core.action_engine import _delivery_status

    backend = _InputBackend()
    fault = PartialDragInputBackend(backend)
    registry = HeldInputRegistry()
    with pytest.raises(ActionDeliveryError) as raised:
        shared_drag_delivery(
            backend=fault,
            registry=registry,
            backend_name="fake",
            start_x=10,
            start_y=20,
            end_x=30,
            end_y=40,
            button="left",
            duration=0,
            hold_before=0,
            hold_after=0,
            move_steps=1,
            sleep_fn=lambda _: None,
        )
    status, evidence = _delivery_status(raised.value)
    assert status == "INPUT_PARTIAL"
    assert evidence["delivery"] == {"requested": 3, "inserted": 2, "stage": "drag"}
    assert backend.calls == [
        ("move_to", 10, 20, 0.0),
        ("mouse_down", None, None, "left"),
    ]
