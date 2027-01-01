"""Exercise the one-shot PoE2 transfer on a deterministic in-memory desktop."""

from hashlib import sha256

import numpy as np
import pytest

from tests.integration.test_checked_tools import GUARD, ITEM, MOVE, _PROBE, _TransferDesktop, rect, run


_SOURCE = (-34, 10)
_DESTINATION = (-26, 10)
_CLICKS = [("click", _SOURCE), ("click", _DESTINATION)]
_FINGERPRINT = sha256(ITEM.encode()).hexdigest()


def test_quad_cursor_requires_the_same_icon_not_just_a_filled_probe():
    from winact_mcp.extensions.slot_vision import held_evidence
    from winact_mcp.state.frames import Rectangle

    slot = Rectangle(left=25, top=25, width=30, height=30)
    item = np.zeros((30, 30, 3), dtype=np.uint8)
    item[2:14, 5:24] = (214, 95, 5)
    item[14:25, 5:11] = (200, 210, 210)
    pixels = np.zeros((80, 80, 3), dtype=np.uint8)
    pixels[10:70, 10:70] = item.repeat(2, axis=0).repeat(2, axis=1)
    assert held_evidence(pixels, slot, item)[0] == 2
    assert held_evidence(pixels, slot, item[::-1])[0] == 0
    assert held_evidence(pixels, slot, item[:, :, ::-1])[0] == 0


class _ItemDesktop(_TransferDesktop):
    def __init__(self, failure):
        super().__init__()
        self.failure = failure
        self.copies = []
        self.pending = 0

    def capture(self, **kwargs):
        if self.pending and self.cursor == (-10, 10):
            self.pending -= 1
            if not self.pending:
                self.pixels[8:12, 4:8] = 0
                self.pixels[8:12, 20:24] = 0
            else:
                # A lingering panel still covers the reference at pickup.
                self.pixels[8:12, 20:24] = 62
        return super().capture(**kwargs)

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

    def click(self, x, y, **kwargs):
        super().click(x, y, **kwargs)
        if self.cursor == _SOURCE:
            if self.failure == "source_not_cleared":
                self.pixels[8, 4] = 1
            if self.failure == "missing_sprite":
                self.held = 0
            if self.failure == "delayed":
                self.pending = 4
                self.pixels[8:12, 4:8] = 144
                self.pixels[8:12, 20:24] = 62

    def move_to(self, x, y, duration):
        super().move_to(x, y, duration)
        if self.cursor == _DESTINATION and self.failure == "different_sprite":
            self.held = 100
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
        if failure == "occupied_during_read":
            assert result["error"] == "guard_changed"
            assert result["data"]["transfer_stage"] == "source_recheck"
            assert result["data"]["suspected_reason"] == "item_patch_changed"
            assert result["data"]["cursor_state"] == "unknown"

    run(desktop, scenario, "poe2")


def test_poe2_transfer_refuses_changed_explicit_guard_before_hover_or_copy():
    desktop = _ItemDesktop(None)

    async def scenario(observe, call):
        key = (await observe())["frame_id"]
        cursor = desktop.cursor
        desktop.pixels[GUARD["top"], GUARD["left"]] = 255
        result, _ = await call("move_verified", frame_id=key, mode="poe2", cursor_probe=_PROBE, **MOVE)
        assert result["error"] == "guard_changed"
        assert result["data"]["transfer_stage"] == "source_preflight"
        assert result["data"]["suspected_reason"] == "control_changed"
        assert result["data"]["input_sent"] is False
        assert result["data"]["cursor_state"] == "unknown"
        assert desktop.cursor == cursor and not desktop.copies and not desktop.events

    run(desktop, scenario, "poe2")


def test_delayed_guild_pickup_waits_for_empty_source_without_another_click():
    desktop = _ItemDesktop("delayed")

    async def scenario(observe, call):
        result, _ = await call("move_verified", frame_id=(await observe())["frame_id"],
                               mode="poe2", cursor_probe=_PROBE, timeout_ms=750, **MOVE)
        assert desktop.mouse_events == _CLICKS
        assert result["data"]["destination_confirmed"] and result["data"]["cursor_state"] == "empty"

    run(desktop, scenario, "poe2")


@pytest.mark.parametrize("timeout_ms", [0, 1, 49, 50, 500])
@pytest.mark.parametrize("settles", [False, True])
def test_placement_requires_consecutive_unobscured_probe_observations(settles, timeout_ms):
    desktop = _ItemDesktop(None)
    capture = desktop.capture
    observed = []
    timestamps = []
    has_retries = timeout_ms == 500

    def capture_with_occlusion(*, region, **kwargs):
        if not (desktop.held and desktop.cursor == _DESTINATION and region.width == 40 and region.height == 24):
            return capture(region=region, **kwargs)
        clear = len(observed) % 2 == 0 or settles and (not has_retries or len(observed) >= 2)
        observed.append(clear)
        timestamps.append(desktop.now)
        desktop.pixels[8, 28] = 0 if clear else 62
        try:
            return capture(region=region, **kwargs)
        finally:
            desktop.pixels[8, 28] = 0

    desktop.capture = capture_with_occlusion

    async def scenario(observe, call):
        args = dict(MOVE, frame_id=(await observe())["frame_id"], mode="poe2", cursor_probe=_PROBE,
                    timeout_ms=timeout_ms)
        result, _ = await call("move_verified", **args)
        if settles:
            assert result["status"] == "ok", result
            assert observed == ([True, False, True, True] if has_retries else [True, True])
            assert desktop.mouse_events == _CLICKS and result["data"]["cursor_verified"]
        else:
            assert not result["data"]["effect_verified"], result
            assert desktop.mouse_events == _CLICKS[:1]
            if has_retries:
                assert observed[:3] == [True, False, True]
            else:
                assert observed == [True, False]
            replay, _ = await call("move_verified", **args)
            assert replay["error"] == "stale_frame" and desktop.mouse_events == _CLICKS[:1]
        if timeout_ms < 50:
            assert timestamps[0] == timestamps[1]

    run(desktop, scenario, "poe2")


@pytest.mark.parametrize("failure", [
    None, "source_not_cleared", "missing_sprite", "different_sprite",
    "different_item", "stale_destination", "held_after_copy", "refilled_after_copy",
])
def test_poe2_transfer_requires_fresh_matching_description_then_clear_cursor_without_replay(failure):
    desktop = _ItemDesktop(failure)

    async def scenario(observe, call):
        key = (await observe())["frame_id"]
        args = dict(MOVE, frame_id=key, mode="poe2", cursor_probe=_PROBE, timeout_ms=0, response_mode="full")
        if failure is None:
            args["expected_fingerprint"] = _FINGERPRINT
        result, _ = await call("move_verified", **args)
        data = result["data"]
        assert data["input_sent"] and data["action_receipt"]["status"] == "COMPLETED", result
        assert data["source_confirmed"] and data["fingerprint"] == _FINGERPRINT
        incomplete = failure in {"source_not_cleared", "missing_sprite", "different_sprite"}
        expected = _CLICKS[:1] if incomplete else _CLICKS
        assert desktop.mouse_events == expected and desktop.events[0] == ("ctrl", "c")
        if incomplete:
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
        assert replay["error"] == "stale_frame" and desktop.mouse_events == expected
        history, _ = await call("operation_status", frame_id=key, control_lease_token=desktop.token)
        assert history["data"]["state"] == ("sent_unverified" if failure else "verified")

    run(desktop, scenario, "poe2")
