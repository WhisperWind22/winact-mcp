"""Delivery bookkeeping shared by inventory and equipment, not proof of effects."""

from collections.abc import Callable
from typing import Protocol

from winact_mcp.core import input_service as inputs
from winact_mcp.core.checked_action import CheckedAction
from winact_mcp.state.frames import FrameRefusal


class PlacementRecord(Protocol):
    placement_may_have_run: bool


InputWitness = tuple[int, int, int, int]


def input_witness(op: CheckedAction) -> InputWitness:
    monitor = op.context.backends.get("foreground_events")
    read = getattr(monitor, "input_witness", None)
    proof = read() if callable(read) else None
    if proof is None:
        raise FrameRefusal("inventory_input_continuity_unavailable")
    return proof


def require_witness(op: CheckedAction, original: InputWitness | None, *, actions: tuple[int, ...] = (0,),
                    moved: bool = False, quiet: bool = False) -> InputWitness:
    current = input_witness(op)
    if (original is None or current[0] != original[0] or current[1]-original[1] not in actions
            or moved and current[2]-original[2] != 1 or quiet and current[3] != original[3]):
        raise FrameRefusal("inventory_input_continuity_lost")
    return current


def deliver_pickup(op: CheckedAction, deliver: Callable[[], None]) -> None:
    try:
        deliver()
    finally:
        if op.data.get("input_sent", False) is not False:
            window = op.frame.window
            inputs.lease(op.context).note_pickup(op.token, op.data["operation_id"], (window.hwnd, window.pid))


def record_placement(op: CheckedAction, placement: CheckedAction, pending: PlacementRecord | None) -> bool | None:
    """Record delivery before any post-delivery check can fail.

    False is proven not sent; True or None forbid another placement for a
    pending move. Callers separately decide what this receipt proves.
    """
    if "action_receipt" in placement.data:
        op.data["place_receipt"] = placement.data["action_receipt"]
    delivery = placement.data.get("input_sent", False)
    op.data["placement_input_sent"] = delivery
    if delivery is not False:
        op.data["input_sent"] = delivery
        if pending is not None:
            pending.placement_may_have_run = True
    return delivery
