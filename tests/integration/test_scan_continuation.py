"""In-memory checked copy series: guard recovery, lease isolation and compact retrieval."""

from types import SimpleNamespace

import numpy as np
import pytest

from tests.integration.test_checked_tools import Desktop, ITEM, rect, run
from tests.integration.test_scan_guard import CONTROL, POINT, Stash
from winact_mcp.core.scan_vision import guard_diagnostics
from winact_mcp.state import scan_results
from winact_mcp.state.frames import Rectangle


def test_guard_diagnostics_count_pixels_not_channels_and_skip_tolerated_noise():
    original = np.zeros((30, 80, 3), dtype=np.uint8)
    current = original.copy()
    current[:, :40] += 3
    current[3:6, 50:54] = (50, 80, 140)
    controls = tuple(Rectangle(**rect(x, 0, 40, 30)) for x in (0, 40))
    assert guard_diagnostics(controls, original, current) == {
        "guard_index": 1, "changed_pixels": 12, "total_pixels": 1200, "changed_ratio": .01,
        "suspected_reason": "control_changed", "recoverable": False,
    }


@pytest.mark.parametrize("fault", ["none", "hidden_tab", "persistent", "preflight", "uncovered"])
def test_masked_tint_and_card_require_all_evidence_again_after_parking(fault):
    desktop = Stash(fault)
    move = desktop.move_to
    hovered = POINT["x"], POINT["y"]
    highlighted = rect(42, 211, 14, 14)

    def show(x, y, duration):
        move(x, y, duration)
        if desktop.moves[-1] == hovered:
            desktop.pixels[211:225, 42:56, 1] += 60
            if fault == "uncovered":
                desktop.pixels[211:225, 58:60] = 120

    desktop.move_to = show

    async def scenario(observe, call):
        key = (await observe())["frame_id"]
        if fault == "preflight":
            desktop.pixels[212:214, 48:51] += 16
        guard = rect(42, 211, 18, 14) if fault == "uncovered" else highlighted
        result, _ = await call("inspect_many", frame_id=key, points=[dict(id="a", **POINT)],
                               guard=CONTROL, guards=[guard], timeout_ms=100)
        data = result["data"]
        if fault == "none":
            assert data["results"][0]["text"] == ITEM
            assert desktop.events == [("ctrl", "c")] and desktop.moves[-1] != hovered
            return
        assert result["error"] == "guard_changed", result
        assert data["changed_pixels"] > 0 and 0 < data["changed_ratio"] <= 1
        assert data["results"] == [] and "Quiet Pace" not in str(result)
        if fault == "hidden_tab":
            assert data["suspected_reason"] == "active_tab_changed" and not data["recoverable"]
        elif fault == "persistent":
            assert data["recoverable"]
        else:
            assert data["guard_index"] == 1 and not desktop.events
            if fault == "preflight":
                assert data["changed_pixels"] == 6 and data["total_pixels"] == 196 and not desktop.moves

    run(desktop, scenario, "poe2")


def test_pid_copy_waits_for_non_occluding_tooltip_after_every_item():
    desktop = Stash()
    original_move = desktop.move_to
    sleep = desktop.sleep
    release_at = None
    waits = []

    def move(x, y, duration):
        nonlocal release_at
        if (x + 40, y) == (POINT["x"], POINT["y"]):
            assert release_at is None
            original_move(x, y, duration)
            # A verified card away from the heading, guard, tab and grid rim.
            desktop.pixels[:] = desktop.clean
            desktop.pixels[64:194, 58:226] = 9
            desktop.pixels[64, 58:226] = 205
            desktop.pixels[75:87, 75:185:3] = 203
            desktop.pixels[130:186:4, 64:208:3] = 173
        else:
            desktop.cursor = x, y
            desktop.moves.append((x + 40, y))
            release_at = desktop.now + .22

    def tick(seconds):
        nonlocal release_at
        sleep(seconds)
        if release_at is not None and desktop.now >= release_at:
            desktop.pixels[:] = desktop.clean
            waits.append(desktop.now)
            release_at = None

    desktop.move_to = move
    desktop.sleep = tick

    async def scenario(observe, call):
        points = [dict(id=str(i), **POINT) for i in range(20)]
        result, _ = await call("inspect_many", frame_id=(await observe())["frame_id"], guard=CONTROL,
                               points=points, timeout_ms=300, compact=True)
        assert result["data"]["confirmed"] == 20 and len(waits) == 20, result
        assert desktop.events == [("ctrl", "c")] * 20
        assert len(desktop.moves) == 40 and all(x > 500 for x, y in desktop.moves[1::2])

    run(desktop, scenario, "poe2")


def test_only_confirmed_descriptions_survive_validated_resume_and_refs_never_replay():
    desktop = Desktop()
    desktop.response = "normal"
    points = [dict(id=str(x), x=x, y=10) for x in (6, 13, 21)]
    descriptions = [ITEM + f"\nArmour: {n}" for n in (42, 83, 77)]
    original = desktop.hotkey
    read = desktop.read_updated_text

    def copy(*keys):
        desktop.copy = descriptions[[6, 13, 21].index(desktop.cursor[0] + 40)]
        original(*keys)

    def transient_error(*args, **kwargs):
        if len(desktop.events) == 2:
            raise RuntimeError("clipboard_read_failed")
        return read(*args, **kwargs)

    desktop.hotkey = copy
    desktop.read_updated_text = transient_error

    async def scenario(observe, call):
        key = (await observe())["frame_id"]
        args = dict(points=points, compact=True, timeout_ms=0, capture_tooltips=True)
        first, blocks = await call("inspect_many", frame_id=key, **args)
        data = first["data"]
        assert data["confirmed_indices"] == [0, 2] and data["retry_indices"] == [1], first
        assert data["confirmed_refs"] == ["text:6", "text:21"]
        assert all("text" not in row and "image_status" not in row for row in data["results"])
        assert all(block.type != "image" for block in blocks) and "Armour:" not in str(first)
        invalid, _ = await call("operation_results", frame_id=key, control_lease_token=desktop.token,
                                refs=["text:6", "text:13"])
        assert invalid["error"] == "unknown_reference" and "Armour:" not in str(invalid)
        desktop.token = desktop.lease.acquire(owner="replacement", ttl_ms=30000, force=True)["lease"]["token"]
        denied, _ = await call("operation_results", frame_id=key, control_lease_token=desktop.token,
                               refs=data["confirmed_refs"])
        assert denied["error"] == "scan_not_available"
        args.update(retry_only=True, resume_id=data["resume_id"])
        for change in (dict(resume_id="x" * 32), dict(allow_ownerless=False), dict(points=points[::-1])):
            refused, _ = await call("inspect_many", frame_id=(await observe())["frame_id"], **(args | change))
            assert refused["error"] == "scan_context_changed" and "Armour:" not in str(refused)
        changed_key = (await observe())["frame_id"]
        desktop.pixels[10, 6] = 0
        stale, _ = await call("inspect_many", frame_id=changed_key, **args)
        assert stale["error"] == "scan_context_changed" and len(desktop.events) == 3
        desktop.pixels[10, 6] = 144
        resumed_key = (await observe())["frame_id"]
        resumed, _ = await call("inspect_many", frame_id=resumed_key, **args)
        page = resumed["data"]
        assert [row["index"] for row in page["results"]] == [1] and page["retry_indices"] == []
        assert page["confirmed_indices"] == [0, 1, 2] and page["confirmed_refs"] == ["text:6", "text:13", "text:21"]
        receipt, _ = await call("operation_status", frame_id=key, control_lease_token=desktop.token)
        assert receipt["data"]["state"] == "unknown" and "resume_id" not in str(receipt)
        desktop.token = desktop.lease.acquire(owner="third", ttl_ms=30000, force=True)["lease"]["token"]
        recovered_key = (await observe())["frame_id"]
        recovered, _ = await call("inspect_many", frame_id=recovered_key, **(args | {"retry_only": False}))
        assert not recovered["data"]["input_sent"] and recovered["data"]["processed"] == 0
        query = dict(frame_id=recovered_key, control_lease_token=desktop.token)
        full, _ = await call("operation_results", refs=page["confirmed_refs"][::-1], **query)
        assert [row["text"] for row in full["data"]["results"]] == descriptions[::-1]
        for refs in ([], ["text:6", "text:6"], [f"text:{i}" for i in range(21)]):
            rejected, _ = await call("operation_results", refs=refs, **query)
            assert rejected["error"] == "invalid_references" and "Armour:" not in str(rejected)
        assert len(desktop.events) == 4

    run(desktop, scenario, "poe2")


@pytest.mark.parametrize("size", [12, 24])
def test_unrelated_change_in_calibrated_grid_stops_before_releasing_copy(size):
    desktop = Desktop()
    desktop.window["rect"] = rect(-40, 0, 640, 360)
    desktop.pixels = np.zeros((360, 640, 3), dtype=np.uint8)
    for index in range(size + 1):
        offset = round(index * 210 / size)
        desktop.pixels[42:252, 6 + offset] = 80
        desktop.pixels[42 + offset, 6:216] = 80
    desktop.response = "normal"
    move = desktop.move_to

    def change_grid(x, y, duration):
        move(x, y, duration)
        if desktop.events:
            desktop.pixels[90:104, 150:163] = 147

    desktop.move_to = change_grid

    async def scenario(observe, call):
        key = (await observe())["frame_id"]
        result, _ = await call("inspect_many", frame_id=key, guard=rect(535, 20),
                               points=[dict(id="first", **POINT), dict(id="next", x=80, y=210)])
        assert result["error"] == "guard_changed" and result["data"]["suspected_reason"] == "grid_changed"
        assert result["data"]["confirmed_refs"] == [] and "Quiet Pace" not in str(result)
        assert desktop.events == [("ctrl", "c")]

    run(desktop, scenario, "poe2")


def test_sequence_failure_before_hover_does_not_send_input_or_stop_remaining_series():
    desktop = Desktop()
    desktop.response = "normal"
    original = desktop.sequence_number
    failed = False

    def unavailable():
        nonlocal failed
        if not failed:
            failed = True
            raise RuntimeError("clipboard_sequence_unavailable")
        return original()

    desktop.sequence_number = unavailable

    async def scenario(observe, call):
        args = dict(points=[dict(id="first", x=6, y=10), dict(id="second", x=13, y=10)])
        result, _ = await call("inspect_many", frame_id=(await observe())["frame_id"], **args)
        data = result["data"]
        assert [row["status"] for row in data["results"]] == ["clipboard_sequence_unavailable", "ok"]
        assert data["retry_indices"] == [0] and data["confirmed_refs"] == ["text:second"]
        assert desktop.events == [("ctrl", "c")]

    run(desktop, scenario, "poe2")


def test_fifty_item_page_keeps_unparsed_preview_out_of_confirmed_refs_and_resume():
    desktop = Desktop()
    desktop.response = "normal"
    hotkey = desktop.hotkey
    unknown = "Unknown item format\n--------\nFuture property"

    def copy(*keys):
        desktop.copy = unknown if len(desktop.events) in {1, 3} else ITEM
        hotkey(*keys)

    desktop.hotkey = copy

    async def scenario(observe, call):
        points = [dict(id=str(i), x=i % 30, y=10) for i in range(51)]
        key = (await observe())["frame_id"]
        args = dict(points=points, timeout_ms=0, guard_mode="off", compact=True)
        result, _ = await call("inspect_many", frame_id=key, limit=50, **args)
        data = result["data"]
        assert data["processed"] == data["next_index"] == 50
        assert data["retry_indices"] == [] and data["confirmed"] == 48
        assert "Unknown item format" not in str(result)
        query = dict(frame_id=key, control_lease_token=desktop.token)
        page, _ = await call("operation_results", **query)
        row = page["data"]["results"][1]
        assert row["status"] == "unparsed" and row["raw_text"] == unknown
        assert row["clipboard_changed"] and not row["format_valid"] and not row["usable"]
        assert not {"text", "text_ref", "fingerprint", "item"}.intersection(row)
        blocked, _ = await call("operation_results", ref="text:1", **query)
        assert blocked["error"] == "unknown_reference"
        args.update(resume_id=data["resume_id"], retry_only=True, limit=1)
        for change in (dict(guard_mode="strict"), dict(require_tooltip_match=False), dict(points=points[::-1])):
            result, _ = await call("inspect_many", frame_id=(await observe())["frame_id"], **(args | change))
            assert result["error"] == "scan_context_changed"
        desktop.pixels[:] = 128
        retried, _ = await call("inspect_many", frame_id=(await observe())["frame_id"], **args)
        assert retried["error"] == "no_pending_points" and len(desktop.events) == 50
        assert "Unknown item format" not in str(retried)
        resumed, _ = await call("inspect_many", frame_id=(await observe())["frame_id"],
                                **(args | {"retry_only": False}))
        assert [r["index"] for r in resumed["data"]["results"]] == [50]
        assert resumed["data"]["confirmed"] == 1 and resumed["data"]["retry_indices"] == []
        assert "Unknown item format" not in str(resumed)
        desktop.token = desktop.lease.acquire(owner="replacement", ttl_ms=30000, force=True)["lease"]["token"]
        refused, _ = await call("inspect_many", frame_id=(await observe())["frame_id"], **args)
        assert refused["error"] == "scan_context_changed" and len(desktop.events) == 51

    run(desktop, scenario, "poe2")


def test_reuse_points_rechecks_lease_guard_and_checkpoint_before_copy(monkeypatch):
    desktop = Desktop()
    desktop.response = "normal"
    desktop.tool_profile = "poe2"
    points = [dict(id=str(x), x=x, y=10) for x in (6, 13, 21, 29)]
    now = 0
    monkeypatch.setattr(scan_results, "time", SimpleNamespace(monotonic=lambda: now))

    async def scenario(observe, call):
        nonlocal now

        async def page(**args):
            reply, _ = await call("inspect_many", frame_id=(await observe())["frame_id"],
                                  options={"limit": 2}, **args)
            return reply

        first = (await page(points=points))["data"]
        assert first["next_index"] == 2 and first["confirmed_refs"] == ["text:6", "text:13"]
        assert all("text" not in row and row["usable"] for row in first["results"])
        resume = dict(points=[], reuse_points=True, resume_id=first["resume_id"])
        for change, error in [
            ({"resume_id": None}, "invalid_scan_options"),
            ({"resume_id": "x" * 32}, "scan_context_changed"),
            ({"points": points}, "invalid_scan_options"),
            ({"guard_mode": "off"}, "invalid_scan_options"),
        ]:
            assert (await page(**(resume | change)))["error"] == error
        # A client using cached discovery can silently drop the new flag.
        missing = await page(points=[], resume_id=first["resume_id"], response_mode="minimal")
        assert missing["error"] == "invalid_scan_points"
        assert missing["data"]["reason"] == "missing_reuse_points"
        assert "tools/list" in missing["data"]["guidance"]
        assert missing["data"]["input_sent"] is False
        assert first["resume_id"] not in str(missing)
        desktop.pixels[10, 21] = 255
        assert (await page(**resume))["error"] == "scan_context_changed"
        desktop.pixels[10, 21] = 0
        assert len(desktop.events) == 2
        last = (await page(**resume))["data"]
        assert last["confirmed_indices"] == [0, 1, 2, 3]
        assert [r["text_ref"] for r in last["results"]] == ["text:21", "text:29"]
        assert last["next_index"] is None and len(desktop.events) == 4
        desktop.token = desktop.lease.acquire(owner="replacement", ttl_ms=30000, force=True)["lease"]["token"]
        assert (await page(**resume))["error"] == "scan_context_changed"
        first = (await page(points=points))["data"]
        now = 61
        assert (await page(**(resume | {"resume_id": first["resume_id"]})))["error"] == "scan_context_changed"
        assert len(desktop.events) == 6

    run(desktop, scenario, "poe2")


def test_minimal_mixed_page_keeps_failure_and_retrievable_success_without_replay():
    desktop = Desktop()
    desktop.response = "normal"
    desktop.tool_profile = "poe2"
    read = desktop.read_updated_text

    def intermittent(*args, **kwargs):
        if len(desktop.events) == 2:
            raise RuntimeError("clipboard_busy")
        return read(*args, **kwargs)

    desktop.read_updated_text = intermittent

    async def scenario(observe, call):
        frame = (await observe())["frame_id"]
        result, _ = await call("inspect_many", frame_id=frame, response_mode="minimal",
                               points=[dict(id=str(x), x=x, y=10) for x in (6, 13)])
        data = result["data"]
        ok, failed = data["results"]
        assert ok["text_ref"] == "text:6" and ok["owner_verified"] and ok["usable"]
        assert ITEM not in str(data) and "item" not in ok and "text" not in ok
        assert not failed["usable"] and failed["failure_reason"] == "clipboard_busy"
        assert data["retry_indices"] == [1] and not data["effect_verified"]
        assert "confirmed_refs" not in data and "action_receipt" in data
        details, _ = await call("operation_results", frame_id=frame, control_lease_token=desktop.token)
        assert details["data"]["confirmed_refs"] == ["text:6"]
        assert details["data"]["results"][0]["text"] == ITEM
        retry, _ = await call("inspect_many", frame_id=(await observe())["frame_id"], points=[],
                              reuse_points=True, retry_only=True, resume_id=data["resume_id"], response_mode="minimal")
        assert [r["text_ref"] for r in retry["data"]["results"]] == ["text:13"]
        assert len(desktop.events) == 3

    run(desktop, scenario, "poe2")


def test_replacing_lease_does_not_extend_checkpoint_expiry(monkeypatch):
    now = 0
    monkeypatch.setattr(scan_results, "time", SimpleNamespace(monotonic=lambda: now))
    desktop = Desktop()
    desktop.response = "normal"
    desktop.tool_profile = "poe2"

    async def scenario(observe, call):
        nonlocal now
        args = dict(points=[dict(id="a", x=6, y=10)], options={"compact": True})
        first, _ = await call("inspect_many", frame_id=(await observe())["frame_id"], **args)
        assert first["data"]["confirmed_refs"] == ["text:a"] and "text" not in first["data"]["results"][0]
        now = 61
        desktop.token = desktop.lease.acquire(owner="replacement", ttl_ms=30000, force=True)["lease"]["token"]
        result, _ = await call("inspect_many", frame_id=(await observe())["frame_id"],
                               resume_id=first["data"]["resume_id"], **args)
        assert result["error"] == "scan_context_changed" and "Quiet Pace" not in str(result)
        assert len(desktop.events) == 1

    run(desktop, scenario, "poe2")
