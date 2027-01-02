from types import SimpleNamespace
import time

import numpy as np
import pytest

from winact_mcp.backends.capture import CaptureFrame
from winact_mcp.core.display_topology import DisplayTopologyService
from winact_mcp.extensions.gw2_hud import Destination, HudLayout, Signature
from winact_mcp.tools.context import ToolContext
from winact_mcp.tools import gw2_hud


_HWND, _PID, _WIDTH, _HEIGHT = 42, 123, 64, 48


def _rect(left, top, width, height):
    return {"left": left, "top": top, "width": width, "height": height}


def _signature(x, y, code):
    return {"region": _rect(x, y, 2, 1), "samples": [
        {"x": 0, "y": 0, "rgb": [code, 42, 11]},
        {"x": 1, "y": 0, "rgb": [245, code, 52]},
    ]}


def _paint(pixels, signature):
    region = signature["region"]
    for p in signature["samples"]:
        pixels[region["top"] + p["y"], region["left"] + p["x"]] = p["rgb"]


_HUD = _signature(10, 40, 12)
_MINIMAP = _signature(50, 38, 27)
_LOADING = _signature(28, 9, 80)
_READY = _signature(30, 12, 90)
_COVERED = _signature(30, 12, 101)
_NO_TARGET = _signature(29, 5, 33)
_TARGET_OCCLUDED = _signature(29, 5, 34)
_ZERO_HP = _signature(4, 41, 55)
_SKILL = _signature(13, 40, 97)
_BAR = {"kind": "bar", "panel": _HUD, "region": _rect(18, 34, 12, 4),
        "filled": [222, 175, 25], "empty": [40, 40, 40], "tolerance": 0}


def _layout(**patch):
    values = dict(name="normal", width=_WIDTH, height=_HEIGHT, ui_size=1, hud=_HUD, minimap=_MINIMAP,
                  loading=[_LOADING], health={"kind": "number", "panel": _HUD, "region": _rect(3, 38, 5, 2),
                                              "zero": _ZERO_HP},
                  target=[{"value": "none", "signature": _NO_TARGET},
                          {"value": "occluded", "signature": _TARGET_OCCLUDED}],
                  skills=[{"slot": "F1", "states": [{"value": "ready", "signature": _SKILL}]}],
                  endurance=_BAR)
    return HudLayout.model_validate(values | patch)


def _screen(*signatures):
    pixels = np.zeros((_HEIGHT, _WIDTH, 3), dtype=np.uint8)
    for signature in signatures:
        _paint(pixels, signature)
    return pixels


def _data(result):
    return result.structuredContent["data"] if hasattr(result, "structuredContent") else result.data


@pytest.fixture
def desktop(monkeypatch):
    desktop = SimpleNamespace(hwnd=_HWND, pixels=_screen(), capture_count=0, now=time.monotonic(),
                              on_sleep=lambda: None,
                              state=dict(status="ok", process_id=_PID, map_id=42, tick=1, map_open=False,
                                         profession=3, spec=70, ui_size=1, mount_index=0, in_combat=True))

    def active():
        return dict(hwnd=desktop.hwnd, process_id=_PID, visible=True, title="GW2",
                    process=r"C:\Games\GW2\Gw2-64.exe", rect=_rect(10, 20, _WIDTH, _HEIGHT))

    def capture(*, region, target, monitor):
        desktop.capture_count += 1
        return CaptureFrame("mss", region.width, region.height, region.width * 3, "RGB8", desktop.pixels.tobytes())

    def sleep(seconds):
        desktop.now += seconds
        desktop.on_sleep()

    def ocr(pixels, *, language, kind):
        if not pixels.any():
            return None
        return {"available": True, "confidence": getattr(desktop, "confidence", .99),
                "text": getattr(desktop, "ocr_text", str(int(pixels[0, 0, 0])))}

    desktop.monitor = dict(bounds=(0, 0, 1920, 1080), dpi_x=120, dpi_y=120)
    topology = DisplayTopologyService(enumerate_fn=lambda: {
        "virtual": _rect(0, 0, 1920, 1080), "monitors": [desktop.monitor],
    })
    ctx = ToolContext(backends={"active_window": active, "capture": SimpleNamespace(capture=capture),
                                "display_topology": topology, "region_ocr": ocr,
                                "hit_test": lambda *_: {"window": active()},
                                "windows": SimpleNamespace(cursor_position=lambda: (0, 0),
                                                           regions_unoccluded=lambda *_: True)})
    monkeypatch.setattr(gw2_hud, "time", SimpleNamespace(monotonic=lambda: desktop.now, sleep=sleep))
    monkeypatch.setattr(gw2_hud, "read_state", lambda *_args, **_kw: desktop.state | {"observed_at": time.monotonic()})
    desktop.tools = gw2_hud.handlers(ctx)
    return desktop


def test_no_target_covered_panel_and_zero_hp_are_independent(desktop):
    desktop.pixels = _screen(_HUD, _MINIMAP, _NO_TARGET, _ZERO_HP, _SKILL)
    desktop.pixels[34:38, 18:22] = _BAR["filled"]
    desktop.pixels[34:38, 22:30] = _BAR["empty"]
    tool = desktop.tools["gw2_hud"]
    data = _data(tool(_HWND, _PID, [_layout()]))
    assert data["in_combat"]["value"] is True
    fields = data["fields"]
    assert fields["target"]["value"] == "none"
    assert fields["health"]["value"] == 0
    assert "zero_health" in data["combat_readout"]["warnings"]
    assert "target" not in data["combat_readout"]["missing"]
    assert fields["endurance"]["value"] == 33.33
    assert fields["skills"]["value"] == {"F1": "ready"}
    assert fields["defiance_bar"]["reason"] == "no_target"
    assert desktop.capture_count == 1

    desktop.pixels = _screen(_HUD, _MINIMAP, _TARGET_OCCLUDED)
    desktop.pixels[38, 3] = (185, 1, 1)
    covered = _data(tool(_HWND, _PID, [_layout()]))
    assert covered["combat_readout"]["missing_reasons"]["target_visibility"] == "target_panel_occluded"
    fields = covered["fields"]
    assert fields["health"]["value"] == 185
    assert fields["health"]["source"] == "ocr"
    assert fields["target"]["value"] == "occluded"
    assert fields["defiance_bar"]["reason"] == "target_panel_occluded"
    assert fields["endurance"]["status"] == "unknown"


@pytest.mark.parametrize(("text", "expected"), [
    ("2,337", 2337), ("2,000", 2000), ("1,234,567", 1234567), ("2\u202f337", 2337),
    ("0", 0), ("2,33", None), ("2.337", None), ("2,000.0", None), ("0,123", None),
    ("2,33O", None), ("1,234 567", None), ("2,337/3,000", None),
])
def test_gw2_health_requires_confirmed_integer_groups(desktop, text, expected):
    desktop.pixels = _screen(_HUD, _MINIMAP)
    desktop.pixels[38, 3] = (185, 1, 1)
    desktop.ocr_text = text
    tool = desktop.tools["gw2_hud"]
    health = _data(tool(_HWND, _PID, [_layout()]))["fields"]["health"]
    assert health["value"] == expected
    assert health["status"] == ("confirmed" if expected is not None else "unknown")
    desktop.confidence = .3
    assert _data(tool(_HWND, _PID, [_layout()]))["fields"]["health"]["value"] is None


def test_combat_readout_separates_visibility_from_control_and_skill_availability(desktop):
    desktop.state.update(game_focus=True, text_focus=False, competitive=False)
    alive, deployed = _signature(3, 12, 36), _signature(39, 12, 42)
    layout = _layout(downed=[{"value": False, "signature": alive}],
                     profession_resource=[{"value": "deployed", "signature": deployed}],
                     skills=[{"slot": "F1", "states": [{"value": "cooldown", "signature": _SKILL}]}])
    desktop.pixels = _screen(_HUD, _MINIMAP, _NO_TARGET, alive, deployed, _SKILL)
    desktop.pixels[38, 3] = (185, 1, 1)
    desktop.pixels[34:38, 18:30] = _BAR["filled"]
    tool = desktop.tools["gw2_hud"]
    data = _data(tool(_HWND, _PID, [layout]))
    assert data["combat_readout"] == {"coverage": "complete", "missing": [], "warnings": []}
    assert data["fields"]["skills"]["value"] == {"F1": "cooldown"}
    assert data["actionable"] is False and data["input_sent"] is False and desktop.capture_count == 1

    desktop.state.update(text_focus=True, competitive=True, game_focus=False)
    desktop.pixels = _screen(_HUD, _MINIMAP, _NO_TARGET, alive)
    readout = _data(tool(_HWND, _PID, [layout]))["combat_readout"]
    assert readout["coverage"] == "partial" and "skills" in readout["missing"]
    assert set(readout["warnings"]) == {"text_focus", "competitive", "focus_lost"}


@pytest.mark.parametrize("profession,spec,kind", [(8, 34, "life_force"), (2, 0, "adrenaline")])
def test_profession_bar_needs_visible_fill_and_background(desktop, profession, spec, kind):
    desktop.state.update(profession=profession, spec=spec)
    layout = _layout(profession=profession, spec=spec, profession_resource={"kind": kind, "meter": _BAR})
    desktop.pixels = _screen(_HUD, _MINIMAP)
    desktop.pixels[34:38, 18:22] = _BAR["filled"]
    desktop.pixels[34:38, 22:30] = _BAR["empty"]
    tool = desktop.tools["gw2_hud"]
    field = _data(tool(_HWND, _PID, [layout]))["fields"]["profession_resource"]
    assert (field["resource"], field["unit"], field["value"]) == (kind, "percent", 33.33)
    desktop.pixels[34:38, 18:30] = 0
    assert _data(tool(_HWND, _PID, [layout]))["fields"]["profession_resource"]["value"] is None


def test_initiative_distinguishes_zero_from_hidden_and_conflicting_counts(desktop):
    desktop.state.update(profession=5, spec=0)
    zero, full = _signature(3, 12, 36), _signature(39, 12, 42)
    resource = {"kind": "initiative", "panel": _READY,
                "states": [{"value": 0, "signature": zero}, {"value": 12, "signature": full}]}
    layout = _layout(profession=5, spec=0, profession_resource=resource)
    for marks, expected in [([zero], None), ([_READY, zero], 0), ([_READY, zero, full], None)]:
        desktop.pixels = _screen(_HUD, _MINIMAP, *marks)
        field = _data(desktop.tools["gw2_hud"](_HWND, _PID, [layout]))["fields"]["profession_resource"]
        assert field["value"] == expected and field["unit"] == "points"


def test_necromancer_common_hud_without_resource_calibration(desktop):
    desktop.state.update(profession=8, spec=0, game_focus=True, text_focus=False, competitive=False)
    alive, effect = _signature(3, 12, 36), _signature(39, 12, 42)
    layout = _layout(profession=8, spec=0, downed=[{"value": False, "signature": alive}],
                     effects=[{"name": "test boon", "states": [{"value": True, "signature": effect}]}])
    desktop.pixels = _screen(_HUD, _MINIMAP, _NO_TARGET, alive, effect, _SKILL)
    desktop.pixels[38, 3] = (185, 1, 1)
    desktop.pixels[34:38, 18:30] = _BAR["filled"]
    tool = desktop.tools["gw2_hud"]
    data = _data(tool(_HWND, _PID, [layout]))
    assert data["combat_readout"] == {
        "coverage": "partial", "missing": ["profession_resource"], "warnings": [],
        "missing_reasons": {"profession_resource": "unsupported_profession_resource"},
    }
    fields = data["fields"]
    assert fields["health"]["value"] == 185
    assert fields["downed"]["value"] is False
    assert fields["endurance"]["value"] == 100
    assert fields["skills"]["value"] == {"F1": "ready"}
    assert fields["effects"]["value"] == {"test boon": True}
    assert fields["profession_resource"]["status"] == "unknown"
    assert fields["profession_resource"]["value"] is None
    assert data["actionable"] is False and data["input_sent"] is False

    desktop.state["mount_index"] = 5
    data = _data(tool(_HWND, _PID, [layout]))
    assert data["combat_readout"] == {"coverage": "unavailable", "reason": "mounted"}
    assert data["fields"]["skills"]["value"] is None


@pytest.mark.parametrize(("profession", "spec", "reason"), [
    (3, 0, "profile_mismatch"),
    (8, 34, "profile_mismatch"),
    (8, None, "profession_identity_unknown"),
    (8, False, "profession_identity_unknown"),
])
def test_on_foot_hud_rejects_unmatched_or_missing_profile_identity(desktop, profession, spec, reason):
    desktop.state.update(profession=profession, spec=spec)
    desktop.pixels = _screen(_HUD, _MINIMAP, _ZERO_HP, _SKILL)
    tool = desktop.tools["gw2_hud"]
    data = _data(tool(_HWND, _PID, [_layout(profession=8, spec=0)]))
    assert data["combat_readout"] == {"coverage": "unavailable", "reason": reason}
    assert all(row["status"] == "unknown" and row["reason"] == reason for row in data["fields"].values())
    assert data["in_combat"]["value"] is True


def test_profile_binding_is_exact_and_mech_calibration_cannot_bind_to_another_profession():
    with pytest.raises(ValueError, match="set profession and spec together"):
        _layout(profession=8)
    with pytest.raises(ValueError, match="only supported for Mechanist"):
        _layout(profession=8, spec=0, profession_resource=[{"value": "deployed", "signature": _SKILL}])


def test_nonmechanist_identity_preserves_legacy_binding_and_does_not_gate_transitions(desktop):
    desktop.state.update(profession=8, spec=0)
    desktop.pixels = _screen(_HUD, _MINIMAP, _READY, _ZERO_HP, _SKILL)
    desktop.on_sleep = lambda: desktop.state.update(tick=desktop.state["tick"] + 1)
    legacy = _layout()
    hud = _data(desktop.tools["gw2_hud"](_HWND, _PID, [legacy]))
    assert hud["fields"]["skills"]["reason"] == "profile_mismatch"
    destination = Destination.model_validate(dict(ready=_READY, expected_map_id=42))
    transition = desktop.tools["gw2_wait_transition"](
        _HWND, _PID, [legacy], destination, timeout_ms=200, poll_ms=50, include_frame=False,
    )
    assert _data(transition)["outcome"] == "ready"


def test_scale_is_reidentified_and_mount_skills_never_fill_the_profession_slots(desktop):
    large_hud, large_map = _signature(6, 30, 123), _signature(48, 30, 150)
    large = _layout(name="large", ui_size=2, hud=large_hud, minimap=large_map)
    desktop.pixels = _screen(_HUD, _MINIMAP, _SKILL)
    desktop.state.update(ui_size=2)
    tool = desktop.tools["gw2_hud"]
    data = _data(tool(_HWND, _PID, [_layout(), large]))
    assert data["phase_reason"] == "layout_unverified"
    assert data["fields"]["skills"]["value"] is None

    desktop.pixels = _screen(large_hud, large_map, _SKILL)
    desktop.state.update(mount_index=5)
    data = _data(tool(_HWND, _PID, [_layout(), large]))
    assert data["layout"] == "large"
    assert data["fields"]["skills"]["reason"] == "mounted"
    assert data["combat_readout"] == {"coverage": "unavailable", "reason": "mounted"}

    desktop.state.update(map_open=True)
    data = _data(tool(_HWND, _PID, [_layout(), large]))
    assert data["phase_reason"] == "map_open"
    assert data["combat_readout"] == {"coverage": "unavailable", "reason": "map_open"}
    assert data["fields"]["skills"]["status"] == "unknown"


def test_hud_refuses_ambiguous_or_inexact_native_profiles(desktop):
    desktop.pixels = _screen(_HUD, _MINIMAP, _ZERO_HP)
    tool = desktop.tools["gw2_hud"]
    calibrated = _layout(name="120 dpi", dpi=120)
    wrong_dpi = _layout(name="96 dpi", dpi=96)
    wrong_width = _layout(name="wider", width=_WIDTH + 1)
    other_scale = _layout(name="smaller interface", ui_size=0)
    data = _data(tool(_HWND, _PID, [wrong_dpi, wrong_width, other_scale, calibrated]))
    assert data["layout"] == "120 dpi" and data["fields"]["health"]["value"] == 0

    for profiles, reason in [([calibrated, _layout()], "ambiguous_layout"),
                             ([wrong_dpi, wrong_width, other_scale], "layout_unverified")]:
        data = _data(tool(_HWND, _PID, profiles))
        assert data["phase_reason"] == reason and data["fields"]["health"]["value"] is None

    desktop.pixels = _screen(_HUD, _ZERO_HP)
    data = _data(tool(_HWND, _PID, [calibrated]))
    assert data["phase_reason"] == "layout_unverified" and data["fields"]["health"]["value"] is None


def test_dpi_bound_profile_never_accepts_the_windows_96_dpi_fallback(desktop):
    desktop.pixels = _screen(_HUD, _MINIMAP, _ZERO_HP)
    desktop.monitor.update(dpi_x=96, dpi_y=96, dpi_source="fallback_96")
    layout = _layout(name="measured 96 DPI", dpi=96)
    tool = desktop.tools["gw2_hud"]
    data = _data(tool(_HWND, _PID, [layout]))
    assert data["phase_reason"] == "layout_unverified" and data["fields"]["health"]["value"] is None
    desktop.monitor["dpi_source"] = "get_dpi_for_monitor"
    data = _data(tool(_HWND, _PID, [layout]))
    assert data["layout"] == "measured 96 DPI" and data["fields"]["health"]["value"] == 0


def test_loading_map_title_cannot_be_ready_and_timeout_returns_the_last_frame(desktop):
    desktop.pixels = _screen(_LOADING, _READY)
    destination = Destination.model_validate(dict(ready=_READY, expected_map_id=42))
    result = desktop.tools["gw2_wait_transition"](_HWND, _PID, [_layout()], destination, timeout_ms=200, poll_ms=50)
    data = _data(result)
    assert data["outcome"] == "timeout" and data["phase"] == "loading"
    assert result.content[0].type == "image"


@pytest.mark.parametrize("include_frame", [False, True])
@pytest.mark.parametrize(("next_pixels", "next_hwnd", "expected", "captures"), [
    ((_READY, _HUD, _MINIMAP), _HWND, "ready", 3),
    ((_COVERED,), _HWND, "occluded", 2),
    ((_READY, _HUD, _MINIMAP), _HWND + 1, "focus_lost", 1),
])
def test_loading_exits_only_on_checked_result_or_focus_stop(desktop, next_pixels, next_hwnd, expected, captures,
                                                          include_frame):
    desktop.pixels = _screen(_LOADING, _READY)

    def advance():
        desktop.hwnd = next_hwnd
        desktop.pixels = _screen(*next_pixels)
        desktop.state["tick"] += 1

    desktop.on_sleep = advance
    destination = Destination.model_validate(dict(ready=_READY, occluded=_COVERED, expected_map_id=42))
    result = desktop.tools["gw2_wait_transition"](_HWND, _PID, [_layout()], destination, timeout_ms=200,
                                                  poll_ms=50, include_frame=include_frame)
    assert _data(result)["outcome"] == expected
    assert desktop.capture_count == captures
    if include_frame:
        assert result.content[0].type == "image"
    else:
        assert result.image is None and _data(result)["capture_available"]
        assert "image_scale_x" not in _data(result)


def test_ready_pixels_with_one_telemetry_tick_never_complete_wait(desktop):
    desktop.pixels = _screen(_HUD, _MINIMAP, _READY)
    destination = Destination.model_validate(dict(ready=_READY))
    result = desktop.tools["gw2_wait_transition"](_HWND, _PID, [_layout()], destination, timeout_ms=200,
                                                  poll_ms=50, include_frame=False)
    data = _data(result)
    assert result.image is None
    assert data["outcome"] == "timeout"
    assert data["phase"] == "confirming_ready"


def test_skyscale_arcs_are_independent_of_profession_and_reject_occlusion(desktop, monkeypatch):
    monkeypatch.setitem(globals(), "_WIDTH", 180)
    monkeypatch.setitem(globals(), "_HEIGHT", 100)
    panel = _signature(0, 0, 42) | {"region": _rect(0, 0, 180, 100)}
    minimap = _signature(170, 95, 27)
    desktop.pixels = _screen(_HUD, minimap, panel)
    desktop.state.update(profession=8, spec=0, mount_index=8)
    y, x = np.indices((100, 180))
    radius = np.hypot(x - 89.5, y - 131)
    desktop.pixels[(radius > 97) & (radius < 109)] = [3, 142, 99]
    desktop.pixels[(radius > 85) & (radius < 95) & (x < 88)] = [230, 160, 10]

    def read():
        layout = _layout(skyscale=panel, minimap=minimap)
        return _data(desktop.tools["gw2_hud"](_HWND, _PID, [layout]))["fields"]

    fields = read()
    assert fields["skyscale_flight_pct"]["value"] == 100
    assert fields["skyscale_endurance_pct"]["value"] == 50
    assert fields["endurance"]["value"] is None
    desktop.pixels[25:31, 82:98] = 255
    assert read()["skyscale_flight_pct"]["reason"] == "unreadable"
    desktop.pixels[0, :2] = 0
    assert read()["skyscale_endurance_pct"]["reason"] == "panel_unverified"
    desktop.state.update(mount_index=5)
    assert read()["skyscale_endurance_pct"]["value"] is None


def test_rejects_flat_signature_and_ambiguous_bar(desktop):
    invalid = _signature(2, 2, 0)
    invalid["samples"][1]["rgb"] = invalid["samples"][0]["rgb"]
    with pytest.raises(ValueError, match="distinguish at least two colors"):
        Signature.model_validate(invalid)
    desktop.pixels = _screen(_HUD, _MINIMAP)
    desktop.pixels[34:38, 18:30:2] = _BAR["filled"]
    desktop.pixels[34:38, 19:30:2] = _BAR["empty"]
    result = desktop.tools["gw2_hud"](_HWND, _PID, [_layout()])
    assert _data(result)["fields"]["endurance"]["reason"] == "unreadable"
