"""Exercise the one-shot PoE2 transfer on a deterministic in-memory desktop."""

from hashlib import sha256

import pytest

from tests.integration.test_checked_tools import ITEM, MOVE, _PROBE, _TransferDesktop, rect, run


_SOURCE = (-34, 10)
_DESTINATION = (-26, 10)
_DRAG = [("down", _SOURCE), ("up", _DESTINATION)]
_FINGERPRINT = sha256(ITEM.encode()).hexdigest()


class _ItemDesktop(_TransferDesktop):
    def __init__(self, failure):
        super().__init__()
        self.failure = failure
        self.copies = []

    def hotkey(self, *keys):
        assert keys == ("ctrl", "c")
        self.copies.append(self.cursor)
        if self.cursor == _SOURCE:
            if self.failure == "occupied_during_read":
                self.pixels[8, 12] = 1
            elif self.failure == "stale_source":
                self.copy = None
        elif self.cursor == _DESTINATION:
            if self.failure == "different_item":
                self.copy = ITEM.replace("68", "69")
            elif self.failure == "stale_destination":
                self.copy = None
        super().hotkey(*keys)

    def mouse_up(self, *, button):
        super().mouse_up(button=button)
        if self.failure == "source_not_cleared":
            self.pixels[8, 4] = 1

    def move_to(self, x, y, duration):
        super().move_to(x, y, duration)
        if self.cursor == (-10, 10) and _DESTINATION in self.copies:
            if self.failure == "held_after_copy":
                self.held = 144
            elif self.failure == "refilled_after_copy":
                self.pixels[8, 4] = 1

    @property
    def mouse_events(self):
        return [event for event in self.events if event != ("ctrl", "c")]


@pytest.mark.parametrize("failure", [
    "wrong_process", "missing_probe", "dimensions", "occupied", "occupied_during_read",
    "stale_source", "wrong_fingerprint", "visual_with_fingerprint",
])
def test_poe2_transfer_refuses_unverified_source_or_destination_before_press(failure):
    desktop = _ItemDesktop(failure)
    args = dict(MOVE, mode="poe2", cursor_probe=_PROBE, expected_fingerprint=_FINGERPRINT, timeout_ms=0)
    if failure == "wrong_process":
        desktop.window["process"] = "Other.exe"
    elif failure == "missing_probe":
        del args["cursor_probe"]
    elif failure == "dimensions":
        args["destination"] = rect(12, 8, 3, 4)
    elif failure == "occupied":
        desktop.pixels[8, 12] = 1
    elif failure == "wrong_fingerprint":
        args["expected_fingerprint"] = sha256(b"another item").hexdigest()
    elif failure == "visual_with_fingerprint":
        args["mode"] = "drag"

    async def scenario(observe, call):
        key = (await observe())["frame_id"]
        result, _ = await call("move_verified", frame_id=key, **args)
        assert result["error"] and not result["data"]["input_sent"]
        assert not result["data"]["effect_verified"] and not desktop.mouse_events
        if failure in {"occupied_during_read", "stale_source", "wrong_fingerprint"}:
            assert set(desktop.copies) == {_SOURCE}
        else:
            assert not desktop.copies
        if failure == "wrong_fingerprint":
            assert result["error"] == "source_description_mismatch"

    run(desktop, scenario, "poe2")


@pytest.mark.parametrize("failure", [
    None, "source_not_cleared", "different_item", "stale_destination", "held_after_copy", "refilled_after_copy",
])
def test_poe2_transfer_requires_fresh_matching_description_then_clear_cursor_without_replay(failure):
    desktop = _ItemDesktop(failure)

    async def scenario(observe, call):
        key = (await observe())["frame_id"]
        args = dict(MOVE, frame_id=key, mode="poe2", cursor_probe=_PROBE, timeout_ms=0)
        if failure is None:
            args["expected_fingerprint"] = _FINGERPRINT
        result, _ = await call("move_verified", **args)
        data = result["data"]
        assert data["input_sent"] and data["action_receipt"]["status"] == "COMPLETED", result
        assert data["source_confirmed"] and data["fingerprint"] == _FINGERPRINT
        assert desktop.mouse_events == _DRAG and desktop.events[0] == ("ctrl", "c")
        if failure == "source_not_cleared":
            assert set(desktop.copies) == {_SOURCE}
        else:
            assert desktop.copies[0] == _SOURCE and desktop.copies[-1] == _DESTINATION
        if failure:
            assert result["error"] and not data["effect_verified"] and not data["cursor_verified"]
            if failure == "different_item":
                assert result["error"] == "destination_description_mismatch" and not data["destination_confirmed"]
            elif failure == "held_after_copy":
                assert data["observed"]["cursor"] == "item"
            elif failure == "refilled_after_copy":
                assert data["observed"]["source"] == "unknown"
        else:
            assert result["status"] == "ok" and data["effect_verified"] and data["destination_confirmed"]
            assert data["observed"] == {"source": "empty", "destination": "item", "cursor": "empty"}
            assert data["cursor_verified"] and data["cursor_state"] == "empty" and desktop.cursor == (-10, 10)
        replay, _ = await call("move_verified", **args)
        assert replay["error"] == "stale_frame" and desktop.mouse_events == _DRAG
        history, _ = await call("operation_status", frame_id=key, control_lease_token=desktop.token)
        assert history["data"]["state"] == ("sent_unverified" if failure else "verified")

    run(desktop, scenario, "poe2")
