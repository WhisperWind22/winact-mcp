from contextlib import nullcontext
from dataclasses import replace
from io import BytesIO
import struct
from types import SimpleNamespace
from xml.etree import ElementTree as XML
from zipfile import ZipFile

import numpy as np
import pytest
from pydantic import ValidationError

from winact_mcp.extensions import gw2_routes as routes
from winact_mcp.tools import gw2_obstacles
from winact_mcp.tools import gw2_routes as tools
from winact_mcp.tools.context import ToolContext


def observation(x, y=1., z=1., *, tick=1, map_id=15, mount=0, map_open=False):
    return routes.Sample((x, y, z), map_id, 7, tick, 10 + tick * .2, mount, False, map_open)


def test_recorded_gaps_stay_separate_in_blish_pack():
    route = routes.Route("sample", "The <Great> Beast", "boss", "Start", 7, 10.)
    route.accept(observation(1))
    route.marks.add("jump")
    route.accept(observation(4, tick=2, mount=5))
    assert route.sections[0].points[-1].marks == ("jump", "mount_changed")
    route.accept(observation(0, tick=3, map_open=True))
    route.accept(observation(33, tick=4, mount=5))
    route.accept(observation(35, tick=5, mount=5))
    route.accept(observation(2, tick=6, map_id=16))
    route.accept(observation(5, tick=7, map_id=16))
    assert [section.starts_after for section in route.sections] == ["start", "map_open", "map_transition"]
    pack, count = routes.blish_pack(route)
    with ZipFile(BytesIO(pack)) as archive:
        xml = XML.fromstring(archive.read("WinAct.xml"))
        assert xml.find("MarkerCategory").attrib["DisplayName"] == "The <Great> Beast"
        payloads = [archive.read(trail.attrib["trailData"]) for trail in xml.findall("POIs/Trail")]
        for trail in xml.findall("POIs/Trail"):
            assert archive.read(trail.attrib["texture"]).startswith(b"\x89PNG\r\n\x1a\n")
    assert count == 3
    assert [struct.unpack("<ii6f", row) for row in payloads] == [
        (0, 15, 1., 1., 1., 4., 1., 1.),
        (0, 15, 33., 1., 1., 35., 1., 1.),
        (0, 16, 2., 1., 1., 5., 1., 1.),
    ]


def test_guidance_separates_stationary_off_trail_and_wrong_height():
    route = routes.Route("sample", "The Vendor", "vendor", "Start", 7, 10., destination_attested=True)
    route.accept(observation(1))
    route.accept(observation(10, tick=2))
    route.accept(observation(10, z=9., tick=3))
    result = routes.guidance(route, 0, observation(5, tick=10), observation(5, tick=11), 3., 4., 1.5)
    assert result["motion"] == "stationary"
    assert result["progress_m"] == pytest.approx(4.)
    assert result["distance_to_next_m"] == pytest.approx(5.)
    assert result["next_point_kind"] == "turn"
    result = routes.guidance(route, 0, None, observation(10, y=9., z=9., tick=12), 3., 4., 1.5)
    assert result["motion"] == "unknown"
    assert result["guidance_status"] == "off_trail"
    assert "next_leg" not in result
    assert result["known_trail_position"] == (10, 1., 9.)
    assert result["position_evidence"]["status"] == "outside_tolerance"
    assert result["position_evidence"]["horizontal_m"] == 0.
    assert result["position_evidence"]["height_delta_m"] == 8.


def test_skyscale_guidance_preserves_vertical_corner_and_separate_headings(monkeypatch):
    route = routes.Route("sample", "Ridge", "other", None, 7, 10.)
    route.accept(observation(1, mount=8))
    route.accept(observation(1, y=8., tick=2, mount=8))
    route.accept(observation(1, y=8., z=11., tick=3, mount=8))
    result = routes.guidance(route, 0, None, observation(1, y=3., mount=8), 3., 4., 1.5)
    assert result["next_point_kind"] == "turn"
    assert result["next_leg"] == {"horizontal_m": 0, "rise_m": 5, "bearing_deg": None,
                                  "avatar_turn_deg": None, "camera_turn_deg": None}

    state = dict(status="ok", position=[1, 9, 3], map_id=15, process_id=7, tick=5, observed_at=11.,
                 mount_index=8, camera_heading=350., avatar_heading=40.)
    monkeypatch.setattr(routes, "read_state", lambda *_: state)
    monkeypatch.setattr(routes.time, "monotonic", lambda: 11.)
    result = routes.guidance(route, 0, None, routes.sample(7), 3., 4., 1.5)
    assert result["next_leg"] == {"horizontal_m": 8, "rise_m": -1, "bearing_deg": 0,
                                  "avatar_turn_deg": -40, "camera_turn_deg": 10}
    for row in (observation(1), observation(1, mount=8, map_open=True), observation(1, mount=8, map_id=16),
                observation(1, y=8., z=11., mount=8)):
        assert "next_leg" not in routes.guidance(route, 0, None, row, 3., 4., 1.5)


@pytest.mark.parametrize(("middle", "expected"), [
    ({}, "possible_obstruction"), ({"avatar_heading": 355.}, "turning"),
    ({"position": [6., 2., 1.]}, "moved"), ({"tick": 1}, "unknown"),
    ({"game_focus": False}, "unknown"), ({"in_combat": True}, "unknown"),
    ({"mount_index": 8}, "unknown"), ({"map_id": 16}, "unknown"),
])
def test_movement_check_needs_continuous_safe_telemetry(monkeypatch, middle, expected):
    store = routes.RouteStore()

    def record(name, offset=None):
        route = routes.Route(name, "Ridge", "other", None, 7, 10., status="completed", destination_attested=True)
        route.accept(observation(1))
        if offset:
            route.accept(observation(6, z=1 + offset, tick=2))
        route.accept(observation(11, tick=3))
        store._routes[name] = route
        return route

    record("main")
    record("crosses-between-samples")
    record("long", 8)
    record("short", 5)
    record("untrusted", 4).source = "client_import_unverified"
    record("unconfirmed", 7).destination_attested = False
    handlers = tools.handlers(ToolContext(backends={"gw2_routes": store}))
    state = dict(status="ok", position=[6., 1., 1.], map_id=15, process_id=7, mount_index=0,
                 game_focus=True, map_open=False, text_focus=False, in_combat=False, competitive=False,
                 avatar_heading=5.)
    rows = iter([state | dict(tick=i, observed_at=10 + i * .35) | (middle if i == 2 else {})
                 for i in (1, 2, 3)])
    monkeypatch.setattr(routes, "read_state", lambda *_: next(rows))
    monkeypatch.setattr(routes.time, "monotonic", lambda: 11.1)
    monkeypatch.setattr(tools.time, "sleep", lambda _: None)
    data = handlers["gw2_route_guidance"]("main", 0, 7, movement_expected=True).data
    assert data["movement_check"] == expected
    assert not data["input_sent"]
    if expected == "possible_obstruction":
        assert "next_leg" not in data
        assert [r["route_id"] for r in data["alternatives"]] == ["short", "long"]
    else:
        assert "alternatives" not in data


def test_record_stop_refreshes_endpoint_and_export_can_be_imported(monkeypatch):
    rows = iter([observation(2, tick=1), observation(7, tick=2, mount=5)])
    monkeypatch.setattr(routes, "sample", lambda *_: next(rows))
    monkeypatch.setattr(routes.time, "monotonic", lambda: 10.5)
    handlers = tools.handlers(ToolContext())
    start = handlers["gw2_route_record"](tools._Start(action="start", pid=7, target_name="Shadow Behemoth",
                                                      target_type="boss", waypoint="Swamplost", sample_interval_ms=500))
    route_id = start.data["route_id"]
    stopped = handlers["gw2_route_record"](tools._Stop(action="stop", route_id=route_id, reached_destination=True))
    assert stopped.data["destination_attested"] is True
    export = handlers["gw2_route_export"](route_id, format="route_json")
    portable = export.model_dump(mode="json")["data"]["route"]
    assert portable["sections"][0]["points"][-1]["position"] == [7, 1., 1.]
    restored = tools.handlers(ToolContext())
    imported = restored["gw2_route_record"](tools._Import(action="import", route=portable))
    assert imported.data["source"] == "client_import_unverified"
    find = restored["gw2_route_plan"]
    result = find("behemoth", "boss", available_mount_indices=[5], unlocked_waypoints=["Swamplost"])
    assert result.data["recommended_waypoint"] is None
    result = find("behemoth", "boss", unlocked_waypoints=["Swamplost"], include_unverified_imports=True)
    assert result.data["candidates"][0]["sections"][0]["missing_mount_indices"] == [5]
    assert result.data["recommended_waypoint"] is None
    result = find("behemoth", "boss", available_mount_indices=[5], include_unverified_imports=True)
    assert result.data["candidates"][0]["waypoint_availability"] == "unconfirmed"
    result = find("behemoth", "boss", available_mount_indices=[5], unlocked_waypoints=["Swamplost"],
                  include_unverified_imports=True)
    assert result.data["recommended_waypoint"] == "Swamplost"
    assert result.data["recommended_route_id"] == imported.data["route_id"]
    portable["sections"][0]["points"][-1]["position"] = [float("nan"), 1., 2.]
    with pytest.raises(ValidationError):
        tools._Import(action="import", route=portable)


def test_avoidance_checks_entire_segments_in_three_dimensions():
    store = routes.RouteStore()
    for name, height in (("blocked", 1.), ("above", 5.)):
        route = routes.Route(name, "Ridge", "other", "Start", 7, 10., status="completed", destination_attested=True)
        route.accept(observation(1, y=height))
        route.accept(observation(11, y=height, tick=2))
        store._routes[name] = route
    plan = tools.handlers(ToolContext(backends={"gw2_routes": store}))["gw2_route_plan"]
    zones = [routes.ExclusionZone(map_id=16, position=[6., 5., 1.], radius_m=2.),
             routes.ExclusionZone(map_id=15, position=[6., 2., 1.], radius_m=1.)]
    data = plan("Ridge", "other", unlocked_waypoints=["Start"], avoid=zones).data
    assert data["recommended_route_id"] == "above"
    assert data["candidates"][1]["sections"][0]["intersecting_zones"] == [1]
    zones.append(routes.ExclusionZone(map_id=15, position=[1., 5., 1.], radius_m=.5))
    assert plan("Ridge", "other", unlocked_waypoints=["Start"], avoid=zones).data["recommended_route_id"] is None


@pytest.mark.parametrize(("anchor", "door", "end_x", "expected"), [
    (True, 255, 3., "opened"), (True, 0, 3., "blocked"), (True, 90, 3., "unknown"),
    (False, 255, 3., "unknown"), (True, 255, 3.5, "unknown"),
])
def test_gate_requires_positive_scene_match_and_stationary_view(monkeypatch, anchor, door, end_x, expected):
    def signature(left, red):
        return dict(region=dict(left=left, top=10, width=2, height=1),
                    samples=[dict(x=0, y=0, rgb=[red, 0, 0]), dict(x=1, y=0, rgb=[0, 255, 0])])

    view = gw2_obstacles.ObstacleView(hwnd=42, control_lease_token="test", position=[3, 1, 1], map_id=15,
                                       camera_deg=359., landmark=signature(10, 100),
                                       blocked=signature(14, 0), opened=signature(14, 255))
    store = routes.RouteStore()
    route = routes.Route("test", "Gate", "other", None, 7, 10.)
    route.accept(observation(1))
    route.accept(observation(11, tick=2))
    imported = store.restore(routes.PortableRoute.model_validate(route.portable()))
    rows = iter(replace(observation(x, tick=i), movement_context=True, camera_heading=1.)
                for i, x in enumerate([3., end_x], 2))
    monkeypatch.setattr(routes, "sample", lambda *_: next(rows))
    monkeypatch.setattr(tools.time, "sleep", lambda _: None)
    pixels = np.zeros((1, 6, 3), dtype=np.uint8)
    pixels[0, 0, 0] = 100 if anchor else 0
    pixels[0, 4, 0] = door
    pixels[0, [1, 5], 1] = 255
    frame = SimpleNamespace(pixels=pixels, window=SimpleNamespace(pid=7, process="Gw2-64.exe"), captured_at=10.5,
                            check_age=lambda: None, screen=lambda point: point)
    lease = SimpleNamespace(operation=nullcontext, check_expiry=lambda: None, validate=lambda **_: {"ok": True})
    monkeypatch.setattr(tools.inputs, "lease", lambda _: lease)
    target = SimpleNamespace(observe=lambda *_args, **_kwargs: frame, check=lambda *_: None)
    monkeypatch.setattr(gw2_obstacles, "frame_target", lambda _: target)
    guide = tools.handlers(ToolContext(backends={"gw2_routes": store}))["gw2_route_guidance"]
    result = guide(imported["route_id"], 0, 7, obstacle_view=view).data
    assert result["obstacle_evidence"]["status"] == expected
    assert ("next_leg" in result) == (expected == "opened")
    assert ("alternatives" in result) == (expected == "blocked")
    assert result["input_sent"] is False


def test_fast_guidance_uses_only_fresh_positions_and_discards_broken_motion_history(monkeypatch):
    route = routes.Route("fast", "Ridge", "other", None, 7, 10.)
    route.accept(observation(1))
    route.accept(observation(11, tick=2))
    store = routes.RouteStore()
    key = store.restore(routes.PortableRoute.model_validate(route.portable()))["route_id"]
    guide = tools.handlers(ToolContext(backends={"gw2_routes": store}))["gw2_route_guidance"]
    samples = iter([replace(observation(2), tick=0xffffffff), replace(observation(4, tick=2), tick=0),
                    routes.RouteRefusal("stale"), observation(7, tick=3), observation(8, tick=12)])

    def fresh(pid):
        row = next(samples)
        if isinstance(row, Exception):
            raise row
        return row

    monkeypatch.setattr(routes, "sample", fresh)
    monkeypatch.setattr(tools, "time", SimpleNamespace(sleep=lambda _: pytest.fail("blocking guidance")))
    assert guide(key, 0, 7).data["motion"] == "unknown"
    moving = guide(key, 0, 7).data
    assert moving["motion"] == "moving" and moving["progress_m"] == pytest.approx(3.)
    assert guide(key, 0, 7).error == "stale"
    assert guide(key, 0, 7).data["motion"] == "unknown"
    assert guide(key, 0, 7).data["motion"] == "unknown"


def test_stale_telemetry_cannot_confirm_arrival(monkeypatch):
    store = routes.RouteStore()
    route = routes.Route("sample", "Nightmare", "boss", None, 7, 10., destination_attested=True)
    route.accept(observation(1))
    route.accept(observation(6, tick=2))
    imported = store.restore(routes.PortableRoute.model_validate(route.portable()))
    handlers = tools.handlers(ToolContext(backends={"gw2_routes": store}))
    monkeypatch.setattr(routes, "read_state", lambda *_: {"status": "stale"})
    result = handlers["gw2_route_guidance"](imported["route_id"], 0, 7)
    assert result.error == "stale"
    assert "arrival_status" not in result.data


def test_boss_arrival_requires_screen_evidence_even_at_the_endpoint(monkeypatch):
    store = routes.RouteStore()
    route = routes.Route("sample", "Shadow Behemoth", "boss", None, 7, 10., destination_attested=True)
    route.accept(observation(1))
    route.accept(observation(6, tick=2))
    imported = store.restore(routes.PortableRoute.model_validate(route.portable()))
    handlers = tools.handlers(ToolContext(backends={"gw2_routes": store}))
    rows = iter([observation(6, tick=5), observation(6, tick=6)])
    monkeypatch.setattr(routes, "sample", lambda *_: next(rows))
    monkeypatch.setattr(tools.time, "sleep", lambda _: None)
    result = handlers["gw2_route_guidance"](imported["route_id"], 0, 7)
    assert result.data["position_evidence"]["status"] == "within_tolerance"
    assert result.data["arrival_status"] == "location_only"
    assert result.data["screen_evidence"]["status"] == "not_checked"


@pytest.mark.parametrize(("prompt", "ending_x", "expected"), [
    ("Shop [F]", 6, "confirmed"),
    ("Talk [F]", 6, "location_only"),
    ("Shop [F]", 25, "location_only"),
])
def test_vendor_needs_both_ocr_fields_and_reconfirmed_position(monkeypatch, prompt, ending_x, expected):
    store = routes.RouteStore()
    route = routes.Route("sample", "Merchant Alann", "vendor", None, 7, 10., destination_attested=True)
    route.accept(observation(1))
    route.accept(observation(6, tick=2))
    imported = store.restore(routes.PortableRoute.model_validate(route.portable()))
    pixels = np.zeros((20, 40, 3), dtype=np.uint8)
    pixels[:, 20:, 0] = 1
    frame = SimpleNamespace(pixels=pixels, window=SimpleNamespace(pid=7), captured_at=11.,
                            check_age=lambda: None, screen=lambda point: point)
    target = SimpleNamespace(observe=lambda *_args, **_kwargs: frame, check=lambda *_: None)
    lease = SimpleNamespace(operation=nullcontext, check_expiry=lambda: None, validate=lambda **_: {"ok": True})
    ctx = ToolContext(backends={"gw2_routes": store, "region_ocr": lambda crop, **_: {
        "available": True, "backend": "test_ocr", "confidence": .9,
        "text": prompt if crop[0, 0, 0] else "Merchant Alann",
    }})
    screen = tools._VendorScreen(kind="vendor", hwnd=42, control_lease_token="test",
                                 npc_name_region=tools.Rectangle(left=10, top=10, width=20, height=20),
                                 interaction_region=tools.Rectangle(left=30, top=10, width=20, height=20),
                                 prompt_text="Shop [F]")
    rows = iter(observation(x, tick=tick) for tick, x in enumerate((6, 6, ending_x), 4))
    monkeypatch.setattr(routes, "sample", lambda *_: next(rows))
    monkeypatch.setattr(tools.time, "sleep", lambda _: None)
    monkeypatch.setattr(tools.inputs, "lease", lambda _: lease)
    monkeypatch.setattr(tools, "frame_target", lambda _: target)
    result = tools.handlers(ctx)["gw2_route_guidance"](imported["route_id"], 0, 7, screen_evidence=screen)
    assert result.data["arrival_status"] == expected
    if ending_x == 25:
        assert result.data["screen_evidence"]["reason"] == "location_not_reconfirmed"
    else:
        assert [row["matched"] for row in result.data["screen_evidence"]["fields"]] == [True, prompt == "Shop [F]"]
