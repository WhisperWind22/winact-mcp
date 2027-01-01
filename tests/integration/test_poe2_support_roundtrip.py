"""The live driver must stop before any speculative follow-up input."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import numpy as np
import pytest

from scripts import poe2_support_roundtrip as rt
from winact_mcp.state.frames import FrameRefusal


@pytest.mark.parametrize("reason", ["desktop_busy", "no_image"])
def test_server_rejects_error_envelope_before_any_data_read(reason):
    class Refusal(dict):
        def get(self, key, default=None):
            if key == "data":
                pytest.fail("attempted to read a rejected reply's data")
            return super().get(key, default)

    result = SimpleNamespace(isError=False, structuredContent=Refusal(status="error", error=reason))
    session = SimpleNamespace(call_tool=AsyncMock(return_value=result))
    with pytest.raises(rt.ServerRefusal, match=f"observe source: {reason}"):
        asyncio.run(rt.call_server(session, "observe", "observe source"))


def test_server_network_error_does_not_disclose_request():
    session = SimpleNamespace(call_tool=AsyncMock(side_effect=OSError("token=private-lease-token")))
    with pytest.raises(rt.ServerRefusal, match="strict source copy: connection_lost") as exc:
        asyncio.run(rt.call_server(session, "inspect_item", "strict source copy",
                                   control_lease_token="private-lease-token"))
    assert "private-lease-token" not in str(exc.value)
    assert "--resume" in str(exc.value)


@pytest.fixture
def trial(monkeypatch):
    t = object.__new__(rt.Trial)
    t.ctx = None
    t.renew = Mock()
    t.ready = Mock()
    t.action = Mock(return_value=SimpleNamespace(data={"input_sent": None}))
    pixels = np.zeros((1440, 2560, 3), dtype=np.uint8)
    t.see = Mock(side_effect=lambda pt: SimpleNamespace(cursor=pt, pixels=pixels))
    t.guard = rt.box(213, 589, 225, 43)
    t.spec = rt.gs.SupportSocket(row=rt.box(68, 576, 751, 170), socket=2, skill="Покров")
    t.label = t.guard.crop(pixels).copy()
    t.neighbors = {(284, 701): rt.patch(pixels, (284, 701)).copy()}
    t.bag = (2432, 962)
    t.right = (2502, 962)
    t.empty = Mock()
    monkeypatch.setattr(rt.gs, "_row_chrome", lambda *_: True)
    return t


def test_neighbor_change_stops_trial(trial):
    a = trial.see(rt.HOME).pixels
    trial.row(a)
    rt.patch(a, (284, 701))[24, 24, 0] = 1
    with pytest.raises(FrameRefusal, match="neighbor_changed"):
        trial.row(a)


@pytest.mark.parametrize("region", [rt.SLOT_TITLE, rt.BAG_TITLE])
def test_different_name_is_rejected(trial, region):
    a = trial.see(rt.HOME).pixels
    region.crop(a)[3, 5] = [0, 200, 200]
    with pytest.raises(FrameRefusal, match="unexpected_gem_title"):
        rt.title(a, region)


def test_lost_lease_prevents_press(trial):
    trial.renew.side_effect = FrameRefusal("server_lease_lost")
    with pytest.raises(FrameRefusal, match="server_lease_lost"):
        trial.click(trial.see(trial.bag), trial.guard)
    trial.action.assert_not_called()


def test_unknown_delivery_is_never_replayed(trial, monkeypatch):
    send = Mock()
    monkeypatch.setattr(rt, "execute_sequence", send)
    monkeypatch.setattr(rt, "replace", lambda f, **kwargs: f)
    with pytest.raises(FrameRefusal, match="delivery_unknown"):
        trial.click(trial.see(trial.bag), trial.guard)
    send.assert_called_once()
    assert send.call_args.args[3:] == ("strict", True, False)


def test_no_click_while_waiting_for_glow(trial, monkeypatch):
    trial.vacant = Mock(side_effect=[False, False, True])
    f = trial.empty_phase(trial.right)
    assert f.cursor == trial.right
    assert trial.see.call_count == 3
    trial.action.assert_not_called()


def test_no_third_click_without_positive_socket_evidence(trial, monkeypatch):
    trial.click = Mock()
    trial.vacant = Mock(return_value=False)
    monkeypatch.setattr(rt.gs, "_digest", lambda _: rt.CLEAR)
    rt.patch(trial.see(rt.HOME).pixels, trial.bag)[:24] = 255
    with pytest.raises(FrameRefusal, match="empty_socket_unverified"):
        trial.pickup()
    trial.click.assert_not_called()


def test_transparent_corners_do_not_define_held_gem():
    sprite = np.zeros((48, 48, 3), dtype=np.uint8)
    sprite[6:42, 6:42] = [44, 164, 72]
    over_socket = sprite.copy()
    over_socket[:6] = 255
    rt.carried(sprite, over_socket)
    over_socket[8:40, 8:40] = [41, 72, 164]
    with pytest.raises(FrameRefusal, match="held_art_changed"):
        rt.carried(sprite, over_socket)


def test_rank_change_is_not_the_same_title(trial, monkeypatch):
    name = np.ones((20, 300), dtype=bool)
    changed = name.copy()
    changed[:, -4:] = False
    trial.slot = (391, 701)
    trial.name_id = rt.gs._digest(name)
    trial.art_id = rt.gs._digest(rt.patch(trial.see(rt.HOME).pixels, trial.slot))
    monkeypatch.setattr(rt, "CLEAR", trial.art_id)
    trial.read_name = Mock(return_value=changed)
    with pytest.raises(FrameRefusal, match="gem_name_changed"):
        trial.installed()


def test_no_fallback_to_stale_row_when_name_is_ambiguous(trial, monkeypatch):
    monkeypatch.setattr(rt, "rows", lambda _: [330, 528])
    monkeypatch.setattr(rt, "read_crop", lambda *_a, **_kw: SimpleNamespace(value="Покров"))
    with pytest.raises(FrameRefusal, match="skill_missing_or_ambiguous"):
        trial.select(trial.see(rt.HOME).pixels, "Покров", 2, 0)


def test_grid_avoids_occupied_row(trial, monkeypatch):
    a = trial.see(rt.HOME).pixels
    monkeypatch.setattr(rt, "empty_backpack_cell", lambda tile: not tile.any())
    a[962, 2432] = 255
    assert (2432, 892) in rt.cells_for(a)
    with pytest.raises(FrameRefusal, match="three_free"):
        rt.cells_for(a, 3)


@pytest.mark.parametrize("row,column", [(1, 1), (2, 12), (4, 9), (5, 2)])
def test_source_and_probes_are_distinct(trial, monkeypatch, row, column):
    a = trial.see(rt.HOME).pixels
    monkeypatch.setattr(rt, "empty_backpack_cell", lambda tile: not tile.any())
    pt, cell = rt.cell_at(row, column)
    cell.crop(a)[:] = 255
    cells = rt.cells_for(a, row, column=column, occupied=True)
    assert len(cells) == 3 and list(cells)[1] == pt
    assert all(not region.crop(a).any() for key, region in cells.items() if key != pt)


def test_shifted_source_matches_only_same_gem():
    stored = np.random.default_rng(6).integers(0, 256, (48, 48, 3), dtype=np.uint8)
    rt.moved_from_cell(stored, np.roll(stored, (1, -2), axis=(0, 1)))
    with pytest.raises(FrameRefusal, match="inventory_sprite_mismatch"):
        rt.moved_from_cell(stored, stored[::-1])


def test_sparse_backpack_search_includes_last_row_and_source_column(trial, monkeypatch):
    a = trial.see(rt.HOME).pixels
    a[:] = 1
    monkeypatch.setattr(rt, "empty_backpack_cell", lambda tile: not tile.any())
    free = [rt.cell_at(5, 6), rt.cell_at(3, 11)]
    for _, region in free:
        region.crop(a)[:] = 0
    cells = rt.cells_for(a, 2, column=11, occupied=True)
    assert set(cells) == {rt.cell_at(2, 11)[0], *(pt for pt, _ in free)}


def test_resume_refuses_wrong_row_before_pickup(trial, tmp_path):
    trial.select = Mock()
    trial.pickup = Mock()
    trial.resume = True
    trial.checkpoint = tmp_path / "receipt.json"
    trial.checkpoint.write_text('{"target":[]}')
    trial.identity = Mock(return_value=["other"])
    with pytest.raises(FrameRefusal, match="resume_target_changed"):
        trial.run(True, "Умение", 1, 3)
    trial.pickup.assert_not_called()


def test_unsupported_skill_never_picks_up(trial, monkeypatch):
    trial.mode = "install"
    trial.vacant = Mock(return_value=True)
    trial.read_name = Mock(return_value=np.ones((24, 60)))
    trial.click = Mock()
    a = trial.see(rt.HOME).pixels
    rt.patch(a, trial.bag)[:24] = 255
    monkeypatch.setattr(rt, "CLEAR", rt.gs._digest(rt.patch(a, rt.HOME)))
    with pytest.raises(FrameRefusal, match="compatibility_unverified"):
        trial.pickup()
    trial.click.assert_not_called()


@pytest.mark.parametrize("mode,expected", [("roundtrip", 4), ("remove", 2)])
def test_driver_stops_at_requested_end_state(trial, monkeypatch, mode, expected):
    trial.mode = mode
    trial.select = Mock()
    trial.slot = (391, 701)
    trial.installed = Mock(return_value=trial.see(trial.slot))
    trial.held = Mock(return_value=np.ones((48, 48, 3)))
    trial.empty_phase = trial.see
    trial.click = Mock()
    trial.pickup = Mock(
        side_effect=lambda **kw: trial.click(trial.see(trial.bag), trial.guard) if mode != "remove" else None
    )
    trial.install = Mock(side_effect=lambda: trial.click(trial.see(trial.slot), trial.guard))
    monkeypatch.setattr(rt, "match", Mock())
    trial.run(True, "Умение", 2, 3)
    assert trial.click.call_count == expected


@pytest.fixture
def support(trial, monkeypatch, tmp_path):
    """Simulated frame sequence; calls the actual transfer, receipt and probe code."""
    trial.mode = "install"
    trial.hwnd = 1
    trial.start = SimpleNamespace(window=SimpleNamespace(pid=2))
    trial.checkpoint = tmp_path / "transfer.json"
    trial.expected_gem = "Ясность ума I"
    trial.ggg_gem = ""
    monkeypatch.setattr(rt, "rows", lambda _: [state.row])
    monkeypatch.setattr(rt, "read_crop", lambda *a, **kw: SimpleNamespace(value="Покров"))
    monkeypatch.setattr(rt, "empty_backpack_cell", lambda tile: not tile.any())
    monkeypatch.setattr(rt, "compatible", lambda *a: True)
    monkeypatch.setattr(rt.time, "sleep", lambda _: None)
    blank = trial.see(rt.HOME).pixels
    monkeypatch.setattr(rt, "CLEAR", rt.gs._digest(rt.patch(blank, rt.HOME)))
    sprite = np.random.default_rng(4).integers(64, 256, (48, 48, 3), dtype=np.uint8)
    name = np.ones((20, 100), dtype=bool)
    title = rt.gs._digest(name)
    trial.read_name = Mock(return_value=name)
    trial.support_name = Mock(return_value=(trial.expected_gem, title))
    trial.copy_support = Mock(return_value=trial.expected_gem)
    trial.target = SimpleNamespace(cursor=lambda: (400, 90))
    state = SimpleNamespace(location="source", fail=None, calls=[], row=576)

    def see(pt):
        frame = blank.copy()
        source = rt.cell_at(3, 11)[0]
        if state.location == "source":
            rt.patch(frame, source)[:] = sprite
        if state.location == "held":
            rt.patch(frame, pt)[:] = sprite
        if state.location == "slot":
            rt.patch(frame, (68 + rt.gs._CENTERS[1], state.row + 125))[:] = sprite
        return SimpleNamespace(cursor=pt, pixels=frame)

    def click(frame, *_guards):
        pt = frame.cursor
        state.calls.append(pt)
        if state.location == "source" and pt == trial.bag:
            state.location = "held"
        elif state.location == "held" and pt == trial.bag:
            state.location = "source"
        elif state.location == "held" and pt == trial.slot and state.fail != "place_before":
            state.location = "slot"
        if state.fail in ("pickup_after", "place_before", "place_after", "return_after"):
            if (state.fail == "pickup_after" and pt == trial.bag
                    or state.fail.startswith("place") and pt == trial.slot
                    or state.fail == "return_after" and pt == trial.bag):
                raise FrameRefusal("delivery_unknown")

    trial.see = see
    trial.click = click
    trial.vacant = lambda *_: state.location != "slot"
    trial.empty = rt.Trial.empty.__get__(trial)
    return trial, state


def test_crafted_gem_in_exact_socket_is_not_picked_up(support):
    trial, state = support
    state.location = "slot"
    trial.run(True, "Покров", 2, 3)
    receipt = json.loads(trial.checkpoint.read_text(encoding="utf-8"))
    assert receipt["phase"] == "already_installed"
    assert receipt["ggg_discrepancy"] == {"client": "Ясность ума I", "ggg": ""}
    trial.copy_support.assert_not_called()
    assert not state.calls


def test_different_gem_in_target_is_not_credited(support):
    trial, state = support
    state.location = "slot"
    trial.support_name.return_value = ("Ясность ума II", "other title")
    with pytest.raises(FrameRefusal, match="target_has_different_gem"):
        trial.run(True, "Покров", 2, 3)
    assert not trial.checkpoint.exists()
    assert not state.calls


def test_conflicting_strict_source_copy_blocks_pickup(support):
    trial, state = support
    trial.copy_support.return_value = "Ясность ума II"
    with pytest.raises(FrameRefusal, match="support_copy_mismatch"):
        trial.run(True, "Покров", 2, 3)
    assert not trial.checkpoint.exists()
    assert not state.calls


@pytest.mark.parametrize("failure", [None, "pickup_after", "place_after"])
def test_transfer_passively_reconciles_delivered_input(support, failure):
    trial, state = support
    state.fail = failure
    if failure:
        with pytest.raises(FrameRefusal, match="delivery_unknown"):
            trial.run(True, "Покров", 2, 3)
        trial.resume = True
        state.fail = None
        if failure == "pickup_after":
            state.row += 150  # The same skill moved while the operation was paused.
    trial.run(True, "Покров", 2, 3)
    assert state.location == "slot"
    assert state.calls == [trial.bag, (68 + rt.gs._CENTERS[1], state.row + 125)]
    assert json.loads(trial.checkpoint.read_text(encoding="utf-8"))["phase"] == "installed"


def test_failed_placement_is_never_replayed_and_return_can_be_verified(support):
    trial, state = support
    state.fail = "place_before"
    with pytest.raises(FrameRefusal, match="delivery_unknown"):
        trial.run(True, "Покров", 2, 3)
    trial.resume = True
    with pytest.raises(FrameRefusal, match="placement_already_attempted_no_replay"):
        trial.run(True, "Покров", 2, 3)
    assert state.calls == [trial.bag, trial.slot]
    trial.recover = True
    state.fail = "return_after"
    with pytest.raises(FrameRefusal, match="delivery_unknown"):
        trial.run(True, "Покров", 2, 3)
    trial.run(True, "Покров", 2, 3)
    assert state.location == "source"
    assert state.calls == [trial.bag, trial.slot, trial.bag]
    assert json.loads(trial.checkpoint.read_text(encoding="utf-8"))["phase"] == "returned"


def test_empty_cursor_does_not_unlock_uncertain_pickup(support):
    trial, state = support
    state.fail = "pickup_after"
    with pytest.raises(FrameRefusal, match="delivery_unknown"):
        trial.run(True, "Покров", 2, 3)
    trial.resume = trial.recover = True
    state.location = "unknown"
    with pytest.raises(FrameRefusal, match="cursor_empty_effect_unknown_no_replay"):
        trial.run(True, "Покров", 2, 3)
    assert state.calls == [trial.bag]
