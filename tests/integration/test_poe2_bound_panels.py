"""Deterministic regressions for stash rebinding and tall source cards."""

from hashlib import sha256
from types import SimpleNamespace

import numpy as np
import pytest

from tests.integration.test_checked_tools import Desktop, ITEM, rect, run
from winact_mcp.extensions import equipment_templates, gem_socket, inventory_panel
from winact_mcp.state.frames import Rectangle


class PanelDesktop(Desktop):
    def regions_unoccluded(self, hwnd, regions):
        return hwnd == self.window["hwnd"] and bool(regions)

    def key_up(self, key):
        pytest.fail(f"unexpected cleanup: {key}")

    def mouse_up(self, *, button):
        pytest.fail(f"unexpected cleanup: {button}")


@pytest.mark.parametrize("panel", ["stash", "equipment", "panel_swap", "other_title", "tab_changes_before_press"])
def test_quick_transfer_rebinds_stash_and_never_clicks_old_equipment_point(panel, monkeypatch):
    desktop = PanelDesktop()
    desktop.window["rect"] = rect(-40, 0, 640, 360)
    desktop.extra_backends = {"foreground_events": SimpleNamespace(generation=lambda: 1)}
    desktop.response = "normal"
    desktop.pixels = pixels = np.zeros((360, 640, 3), np.uint8)
    old = (529, 180)
    pixels[old[1]-8:old[1]+8, old[0]-8:old[0]+8] = 150  # Equipped gloves under the old point.
    target = (88, 101)
    if panel != "equipment":
        for offset in range(13):
            i = round(offset * 210 / 12)
            pixels[40:250, 9+i] = 42
            pixels[40+i, 9:219] = 42
        pixels[27:38, 14:200:3] = 130
        pixels[17:25, 94:137:3] = 190
        pixels[94:109, 82:95] = 180

    def read_title(_ctx, crop, **_kwargs):
        title = "Inventory" if panel == "other_title" else "Сундук"
        return SimpleNamespace(value=title if (crop == 190).any() else None, status="confirmed")

    def move(x, y, duration):
        Desktop.move_to(desktop, x, y, duration)
        if panel == "tab_changes_before_press":
            pixels[31:35, 14:65] = 212

    def ctrl_click():
        desktop.events.append(("ctrl_click", desktop.cursor))
        pixels[94:109, 82:95] = 0

    desktop.move_to = move
    desktop.ctrl_click = ctrl_click
    monkeypatch.setattr(inventory_panel, "read_crop", read_title)

    async def scenario(observe, call):
        frame_id = (await observe())["frame_id"]
        if panel == "panel_swap":
            pixels[:, :220] = 20
        result, _ = await call("act_checked", frame_id=frame_id, x=old[0], y=old[1],
                               effect=rect(*old), ctrl=True,
                               poe2_stash_source={"size": 12, "row": 4, "column": 5})
        if panel == "stash":
            assert result["status"] == "ok", result["text"]
            assert result["data"]["effect_verified"] is True
            sent, = desktop.events
            assert sent[0] == "ctrl_click"
            assert abs(sent[1][0]+40-target[0]) <= 2 and abs(sent[1][1]-target[1]) <= 2
        else:
            assert result["error"] == {
                "equipment": "stash_panel_unverified", "panel_swap": "stash_panel_unverified",
                "other_title": "stash_title_unverified", "tab_changes_before_press": "guard_changed",
            }[panel], result
            assert result["data"]["input_sent"] is False and not desktop.events
        assert (pixels[old[1]-8:old[1]+8, old[0]-8:old[0]+8] == 150).all()
        if panel == "equipment":
            result, _ = await call(
                "move_verified", frame_id=(await observe())["frame_id"], mode="poe2",
                source=rect(old[0]-8, old[1]-8, 16, 16), destination=rect(430, 180, 16, 16),
                cursor_probe=rect(450, 180, 16, 16), empty_reference=rect(470, 180, 16, 16),
                expected_fingerprint=sha256(ITEM.encode()).hexdigest(),
                stash_binding={"endpoint": "source", "size": 12, "row": 4, "column": 5},
            )
            assert result["error"] == "stash_panel_unverified" and not desktop.events

    run(desktop, scenario, "poe2")


@pytest.mark.parametrize("case", ["visible_source", "hidden_source", "heading_not_restored", "stale_copy"])
def test_tall_card_needs_full_source_fresh_copy_and_restoration(case, monkeypatch):
    desktop = PanelDesktop()
    desktop.window["rect"] = rect(-40, 0, 2560, 1440)
    desktop.response = "normal"
    desktop.pixels = pixels = np.full((1440, 2560, 3), 60, np.uint8)
    x, y = 2291, 822  # Native backpack R1C9.
    title = (2046, 84, 140, 24)
    title_box = Rectangle(**rect(*title))
    title_crop = title_box.crop(pixels)
    title_crop[:, :110] = 182
    title_crop[:, ::5] = 38
    monkeypatch.setattr(gem_socket, "_INVENTORY_TITLE", (*title, sha256(title_crop.tobytes()).hexdigest()))
    # The exact fixture backings are the only independently witnessed empty cells.
    monkeypatch.setattr(equipment_templates, "_BACKPACK", frozenset(
        sha256(np.full((h, w, 3), 60, np.uint8).tobytes()).hexdigest()
        for h in (68, 69) for w in (68, 69)
    ))
    pixels[y-9:y+10, x-14:x+15] = (134, 219, 120)
    clean = pixels.copy()
    if case == "stale_copy":
        desktop.copy = None

    def move(sx, sy, duration):
        Desktop.move_to(desktop, sx, sy, duration)
        if (sx+40, sy) != (x, y):
            pixels[:] = clean
            if case == "heading_not_restored":
                title_box.crop(pixels)[:12] = 141
            return
        left, right, top, bottom = 1800, (2280 if case == "hidden_source" else 2250), 35, 845
        pixels[top:bottom, left:right] = 9
        pixels[top, left:right] = 205
        pixels[top+14:top+25, left+50:right-40:3] = 190
        pixels[top+70:bottom-12:4, left+24:right-37:3] = 178

    desktop.move_to = move

    async def scenario(observe, call):
        frame_id = (await observe())["frame_id"]
        result, _ = await call("inspect_item", frame_id=frame_id, x=x, y=y, guard=rect(*title), timeout_ms=0)
        data = result["data"]
        if case == "visible_source":
            assert result["status"] == "ok" and data["text"] == ITEM, result["text"]
            bounds = Rectangle.model_validate(data["source_tooltip_bounds"])
            assert bounds.height > 700 and bounds.overlaps(title_box)
            assert desktop.events == [("ctrl", "c")]
            assert desktop.cursor != (x-40, y)
        else:
            assert result["error"] == ("clipboard_not_updated" if case == "stale_copy" else "guard_changed"), result
            assert "text" not in data
            if case == "hidden_source":
                assert not desktop.events and data["suspected_reason"] == "source_unverified"
                assert data["tooltip_evidence"] == "verified"
                suggestion = data["suggested_relocation"]
                assert 2 <= suggestion["row"] <= 5 and 1 <= suggestion["column"] <= 12
                region = Rectangle.model_validate(suggestion["region"])
                assert equipment_templates.empty_backpack_cell(region.crop(pixels))
            else:
                assert desktop.events == [("ctrl", "c")]

    run(desktop, scenario, "poe2")


@pytest.mark.parametrize("size", [32, 48, 73])
def test_socket_effect_interior_excludes_rim_churn_at_each_scale(size):
    socket = Rectangle(**rect(5, 9, size, size))
    effect = gem_socket.support_socket_interior(socket)
    base = np.zeros((socket.top + size, socket.left + size, 3), np.uint8)
    pulse = base.copy()
    socket.crop(pulse)[:size//8] = 200
    assert not np.array_equal(socket.crop(base), socket.crop(pulse))
    assert np.array_equal(effect.crop(base), effect.crop(pulse))
    assert effect.center == socket.center and effect.width == effect.height == size//2
    pulse[effect.top:effect.top+effect.height, effect.left:effect.left+effect.width] = 120
    assert not np.array_equal(effect.crop(base), effect.crop(pulse))
