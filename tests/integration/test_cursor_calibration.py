"""Test an operator-confirmed, same-position probe with no desktop input."""

from types import SimpleNamespace
import time

import numpy as np
import pytest

from tests.integration.test_checked_tools import Desktop, rect, run
from winact_mcp.extensions import cursor_calibration
from winact_mcp.tools.context import ToolContext


@pytest.mark.parametrize(("variant", "probe", "expected"), [
    ("empty", rect(120, 110, 35, 35), None),
    ("empty", rect(240, 160, 70, 35), None),
    ("occupied", rect(240, 160, 70, 35), "cursor_calibration_pixels_changed"),
    ("held", rect(240, 160, 70, 35), "cursor_calibration_pixels_changed"),
    ("overlay", rect(240, 160, 70, 35), "cursor_calibration_pixels_changed"),
    ("occluded", rect(240, 160, 70, 35), "occluded"),
    ("unknown_visibility", rect(240, 160, 70, 35), "ownership_unavailable"),
    ("shifted", rect(240, 160, 70, 35), "cursor_calibration_center_mismatch"),
    ("expired", rect(240, 160, 70, 35), "stale_frame"),
    ("invalidated", rect(240, 160, 70, 35), "stale_frame"),
    ("panel_changed", rect(240, 160, 70, 35), "cursor_calibration_panel_changed"),
    ("crop_changed", rect(240, 160, 70, 35), "cursor_calibration_context_changed"),
    ("foreground_changed", rect(240, 160, 70, 35), "cursor_calibration_context_changed"),
    ("lease_changed", rect(240, 160, 70, 35), "cursor_calibration_unavailable"),
    ("unconfirmed", rect(240, 160, 70, 35), "cursor_operator_confirmation_required"),
    ("continuity_unconfirmed", rect(240, 160, 70, 35), "cursor_operator_confirmation_required"),
    ("no_fresh_frame", rect(240, 160, 70, 35), "cursor_calibration_fresh_frame_required"),
    ("prior_lease_registration", rect(240, 160, 70, 35), "cursor_calibration_frame_lease_mismatch"),
    ("prior_lease_verification", rect(240, 160, 70, 35), "cursor_calibration_frame_lease_mismatch"),
    ("unleased_capture", rect(240, 160, 70, 35), "cursor_calibration_frame_lease_mismatch"),
    ("capture_handoff", rect(240, 160, 70, 35), "cursor_calibration_frame_lease_mismatch"),
    ("renewed", rect(240, 160, 70, 35), None),
    ("foreign_token", rect(240, 160, 70, 35), None),
    ("stale_attempt", rect(240, 160, 70, 35), "stale_frame"),
    ("spent_attempt", rect(240, 160, 70, 35), "stale_frame"),
    ("invalid_arguments", rect(240, 160, 70, 35), "invalid_cursor_calibration_arguments"),
    ("screenshot_denied", rect(240, 160, 70, 35), "policy_denied"),
])
def test_calibration_stays_bound_to_confirmed_exact_position(monkeypatch, variant, probe, expected):
    desktop = Desktop()
    yy, xx = np.indices((260, 440))
    desktop.pixels = np.repeat(((xx * xx + yy * 3) % 27).astype(np.uint8)[:, :, None], 3, axis=2)
    desktop.window["rect"] = rect(-40, 0, 440, 260)
    desktop.cursor = (-10, 25)
    foreground = 1
    visibility = True
    desktop.extra_backends = {"foreground_events": SimpleNamespace(generation=lambda: foreground)}
    desktop.regions_unoccluded = lambda hwnd, regions: visibility
    panel, guard = rect(60, 30, 350, 200), rect(70, 35, 95, 18)
    options = dict(panel=panel, probe=probe, panel_guard=guard, operator_confirmed_empty=variant != "unconfirmed")

    async def scenario(observe, call):
        nonlocal foreground, visibility
        old_frame = None
        if variant == "prior_lease_verification":
            old_frame = (await observe())["frame_id"]
        if variant == "unleased_capture":
            desktop.lease.release(token=desktop.token)
        if variant == "capture_handoff":
            capture = desktop.capture

            def capture_with_handoff(**kwargs):
                observed = capture(**kwargs)
                desktop.token = desktop.lease.acquire(owner="other", ttl_ms=30000, force=True)["lease"]["token"]
                return observed

            desktop.capture = capture_with_handoff
        before = (await observe())["frame_id"]
        if variant in {"prior_lease_registration", "prior_lease_verification", "unleased_capture"}:
            desktop.token = desktop.lease.acquire(owner="other", ttl_ms=30000, force=True)["lease"]["token"]
        if variant == "prior_lease_verification":
            before = (await observe())["frame_id"]
        result, _ = await call("cursor_state", frame_id=before, control_lease_token=desktop.token,
                               calibrate_empty=options)
        if variant in {"unconfirmed", "unleased_capture", "prior_lease_registration", "capture_handoff"}:
            assert result["error"] == expected
            return
        assert result["status"] == "ok" and result["data"]["holding_item"] is None
        key = result["data"]["calibration_id"]
        x, y = probe["left"] + probe["width"] // 2, probe["top"] + probe["height"] // 2
        desktop.cursor = (x - 40, y)
        if variant == "shifted":
            desktop.cursor = (x - 39, y)
        if variant == "foreground_changed":
            foreground += 1
        if variant == "lease_changed":
            desktop.token = desktop.lease.acquire(owner="other", ttl_ms=30000, force=True)["lease"]["token"]
        if variant == "invalidated":
            desktop.lease.invalidate_frames()
        if variant == "occupied":
            desktop.pixels[y-5:y+5, x-7:x+7] = (20, 120, 220)
        if variant == "held":
            # A large sprite can change only the clearance, outside the central probe.
            desktop.pixels[y-7:y+7, x+probe["width"]//2:x+probe["width"]//2+8] = (30, 140, 210)
        if variant == "panel_changed":
            desktop.pixels[40, 80] ^= 200
        obs = {"region": rect(0, 0, 439, 260)} if variant == "crop_changed" else {}
        after = before if variant == "no_fresh_frame" else (await observe(**obs))["frame_id"]
        if variant == "renewed":
            assert desktop.lease.acquire(owner="test", renew_token=desktop.token, ttl_ms=60000)["renewed"]
        if variant == "spent_attempt":
            refused, _ = await call("act_checked", frame_id=after, x=900, y=30, effect=probe)
            assert refused["error"] == "outside_frame" and not desktop.events
        if variant == "overlay":
            desktop.pixels[y-2:y+2, x-2:x+2] ^= 128
        if variant in {"occluded", "unknown_visibility"}:
            visibility = False if variant == "occluded" else None
        if variant == "expired":
            expired = time.monotonic() + 40
            monkeypatch.setattr(cursor_calibration, "time", SimpleNamespace(monotonic=lambda: expired))
        args = dict(frame_id=after, control_lease_token=desktop.token,
                    verify_empty=dict(calibration_id=key,
                                      operator_confirmed_pointer_only=variant != "continuity_unconfirmed"))
        if variant == "foreign_token":
            refused, _ = await call("cursor_state", **{**args, "control_lease_token": "foreign-token"})
            assert refused["error"] == "control_lease_required"
        attempt = args
        if variant == "stale_attempt":
            attempt = {**args, "frame_id": "0" * 32}
        if variant == "prior_lease_verification":
            attempt = {**args, "frame_id": old_frame}
        if variant == "invalid_arguments":
            attempt = {**args, "source": probe}
        with monkeypatch.context() as policy:
            if variant == "screenshot_denied":
                allowed = ToolContext.check_policy
                policy.setattr(ToolContext, "check_policy",
                               lambda context, name, args: name != "screenshot" and allowed(context, name, args))
            result, blocks = await call("cursor_state", **attempt)
        assert all(block.type == "text" for block in blocks) and not desktop.events
        if expected is None:
            assert result["data"]["holding_item"] is False
            assert result["data"]["evidence"] == "operator_confirmed_same_position"
            assert result["data"]["transfer_authorized"] is False
            assert result["data"]["input_sent"] is False
        elif result["status"] == "error":
            assert result["error"] == expected and (result.get("data") or {}).get("holding_item") is not False
        else:
            assert result["data"]["holding_item"] is None and not result["data"]["transfer_authorized"]
            assert result["data"]["uncertainty_reason"] == expected
            expected_stage = {"overlay": "observation_to_live", "panel_changed": "panel_guard"}.get(
                variant, "baseline_to_observation")
            assert result["data"]["evidence_stage"] == expected_stage
            assert "new" in result["data"]["next_step"]
        if variant != "lease_changed":
            if variant in {
                "stale_attempt", "spent_attempt", "invalid_arguments", "prior_lease_verification", "screenshot_denied",
            }:
                args["frame_id"] = (await observe())["frame_id"]
            repeated, _ = await call("cursor_state", **args)
            assert repeated["error"] == "cursor_calibration_unavailable"

    run(desktop, scenario, "poe2")
