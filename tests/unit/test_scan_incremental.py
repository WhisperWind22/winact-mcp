from dataclasses import replace
from hashlib import sha256
import json
import time

import numpy as np
import pytest

from winact_mcp.backends.capture import CaptureRegion
from winact_mcp.state.control_state import ControlLeaseExpiredError, ControlLeaseManager
from winact_mcp.state.frames import Frame, FrameRefusal, FrameWindow, Rectangle
from winact_mcp.state.scan_archive import ScanArchive
from winact_mcp.state.scan_results import Scan
from winact_mcp.tools.inventory_diff import InventoryDiff


def rect(x, y, w, h):
    return Rectangle(left=x, top=y, width=w, height=h)


def frame(pixels):
    h, w = pixels.shape[:2]
    scope = CaptureRegion(0, 0, w, h)
    return Frame(FrameWindow(123, 456, 'PoE2.exe', 'private window title', scope, 1), scope,
                 pixels, (0, 0), time.monotonic() + 30)


def test_archive_reads_after_relaunch_without_live_authority_and_rechecks_current_policy(tmp_path):
    directory = tmp_path.resolve() / 'archive'
    config = {"scan_results_dir": str(directory), "scan_results_retention_seconds": 60,
              "scan_results_regions": {"poe2.exe": [rect(0, 0, 50, 50).model_dump()]}}
    clock = [time.time()]
    archive = ScanArchive(config, lambda: clock[0])
    scan = Scan('consumed-frame', b'no-owner-stored', 'hover_scan', 3)
    scan.rows = [
        {"id": "user-label", "x": 6, "y": 6, "usable": True, "bounds": rect(12, 4, 25, 30).model_dump(),
         "name": "Mana Regeneration", "properties": ["+10", "Unstructured overlay words"],
         "raw_text": "unapproved clipboard data", "value": 10},
        {"x": 7, "y": 7, "usable": True, "bounds": rect(12, 4, 35, 50).model_dump(),
         "name": "Life", "properties": ["+30"]},
        {"x": 7, "y": 7, "usable": True, "bounds": rect(12, 4, 25, 30).model_dump(),
         "name": "Account: private", "properties": ["Life: 10"]},
        {"x": 7, "y": 7, "usable": True, "bounds": rect(12, 4, 25, 30).model_dump(),
         "name": "Private username", "properties": ["Some third-party dialog words"]},
    ]
    assert archive.save(scan, frame(np.zeros((80, 80, 3), dtype=np.uint8))) == 'stored'
    restarted = ScanArchive(config, lambda: clock[0])
    record = restarted.get(scan.operation_id, lambda source: source == 'hover_scan')
    assert record['historical'] and not record['fresh']
    assert record['results'] == [{"ref": scan.rows[0]["history_ref"], "name": "Mana Regeneration",
                                  "stats": [{"name": "Mana Regeneration", "value": 10, "unit": "number"}],
                                  "value": 10}]
    with pytest.raises(FrameRefusal, match='policy_denied'):
        restarted.get(scan.operation_id, lambda _: False)
    narrowed = {**config, "scan_results_regions": {"poe2.exe": [rect(0, 0, 15, 15).model_dump()]}}
    with pytest.raises(FrameRefusal, match='policy_denied'):
        ScanArchive(narrowed, lambda: clock[0]).get(scan.operation_id, lambda _: True)
    clock[0] += 61
    with pytest.raises(FrameRefusal, match='scan_not_available'):
        restarted.get(scan.operation_id, lambda _: True)
    assert not list(directory.glob('*.json'))


def test_archive_refuses_modified_data_and_path_escapes(tmp_path):
    directory = tmp_path.resolve() / 'archive'
    config = {"scan_results_dir": str(directory), "scan_results_regions": {"poe2.exe": [rect(0, 0, 50, 50).model_dump()]}}
    archive = ScanArchive(config)
    scan = Scan('used', b'owner', 'hover_scan', 1)
    scan.rows = [{"x": 6, "y": 6, "usable": True, "bounds": rect(12, 4, 25, 30).model_dump(),
                  "name": "Life", "properties": ["90"]}]
    assert archive.save(scan, frame(np.zeros((80, 80, 3), dtype=np.uint8))) == 'stored'
    path = directory / f'{scan.operation_id}.json'
    altered = json.loads(path.read_bytes())
    altered['record']['results'][0]['item']['name'] = 'other'
    path.write_text(json.dumps(altered))
    with pytest.raises(FrameRefusal, match='archive_integrity_failed'):
        archive.get(scan.operation_id, lambda _: True)
    with pytest.raises(FrameRefusal, match='scan_not_available'):
        archive.get('../outside', lambda _: True)
    directory.rename(tmp_path.resolve() / 'other')
    directory.symlink_to(tmp_path.resolve() / 'other', target_is_directory=True)
    assert archive.save(scan, frame(np.zeros((80, 80, 3), dtype=np.uint8))) == 'archive_unavailable'


def test_archive_does_not_persist_arbitrary_item_class_or_raw_properties(tmp_path):
    directory = tmp_path.resolve() / 'archive'
    archive = ScanArchive({"scan_results_dir": str(directory),
                           "scan_results_regions": {"poe2.exe": [rect(0, 0, 50, 50).model_dump()]}})
    scan = Scan('used', b'owner', 'inspect_many', 2)
    item = {"name": "Quiet Pace", "base_type": "Laced Boots", "item_class": "Boots", "rarity": "Rare",
            "item_level": 68, "requirements": {"level": 32}, "properties": ["sensitive free text", "Stack Size: 1/10"]}
    row = {"x": 6, "y": 6, "usable": True, "item": item, "confirmation": "pid_matched",
           "fingerprint": sha256(b'verified copy').hexdigest()}
    scan.rows = [row, {**row, "item": {**item, "item_class": "recovery@example.test"}}]
    assert archive.save(scan, frame(np.zeros((80, 80, 3), dtype=np.uint8))) == 'stored'
    record = archive.get(scan.operation_id, lambda _: True)
    stored, = record["results"]
    assert stored["name"] == "Quiet Pace" and stored["requirements"] == {"level": 32}
    assert "properties" not in stored and "item_class" not in stored
    archived = next(directory.glob('*.json')).read_text()
    assert "sensitive free text" not in archived and "example.test" not in archived


def test_activity_renews_only_before_expiry_and_cleanup_cannot_release_successor():
    clock = [10.0]
    lease = ControlLeaseManager(clock=lambda: clock[0], token_factory=lambda: 'same-token')
    token = lease.acquire(owner='caller', ttl_ms=500)['lease']['token']
    activity = lease.begin_activity(token)
    receipt = lease.pulse_activity(activity)
    assert receipt['lease_warning'] and receipt['lease_ms'] > 500
    clock[0] = 11
    assert lease.validate(token=token)['ok']
    assert lease.acquire(owner='successor', ttl_ms=500, force=True)['acquired']
    with pytest.raises(ControlLeaseExpiredError):
        lease.pulse_activity(activity)
    assert not lease.finish_activity(activity)['lease_released']
    successor = lease.begin_activity(token)
    clock[0] = 12
    with pytest.raises(ControlLeaseExpiredError):
        lease.pulse_activity(successor)
    assert lease.finish_activity(successor)['lease_released']
    assert not lease.validate(token=token)['ok']


OUTLINE = (222, 65, 161)


def grid(icons, unknown=None):
    pixels = np.zeros((60, 120, 3), dtype=np.uint8)
    pixels[0:6, :10] = 40
    for (x, y), color in icons.items():
        left, top = x * 10, 10 + y * 10
        pixels[top:top+10, left:left+10] = OUTLINE
        pixels[top+1:top+9, left+1:left+9] = color
    if unknown is not None:
        x, y = unknown
        pixels[10+y*10, x*10:x*10+5] = OUTLINE
    return frame(pixels)


def snapshot(store, key, desktop, older=None):
    return store.capture(key, desktop, rect(0, 10, 120, 50), 12, 5, rect(110, 50, 10, 10), OUTLINE,
                         rect(0, 0, 20, 8), older)


def verified(frame_id, points_and_counts):
    scan = Scan(frame_id, b'owner', 'inspect_many', len(points_and_counts), strict=True, running=False,
                controls=(rect(0, 0, 20, 8),))
    for point, qty in points_and_counts:
        text = f'Item Class: Currency\nRarity: Currency\nGold\n--------\nStack Size: {qty}/40'
        scan.rows.append({**point, 'text': text, 'fingerprint': sha256(text.encode()).hexdigest(),
                          'usable': True, 'confirmation': 'pid_matched'})
    return scan


def test_inventory_diff_does_not_guess_moves_between_indistinguishable_instances():
    state = InventoryDiff()
    old = snapshot(state, 'before', grid({(0, 0): 44, (1, 0): 44, (2, 0): 44}))
    new = snapshot(state, 'after', grid({(0, 0): 44, (3, 0): 44, (4, 0): 44}), old['snapshot_id'])
    assert new['moved'] == new['added'] == new['removed'] == 0
    assert new['unchanged'] == 1
    assert new['ambiguous_moves'] == {'c4r1': ['c2r1', 'c3r1'], 'c5r1': ['c2r1', 'c3r1']}


def test_inventory_diff_preserves_duplicate_slots_and_copies_only_changed_or_unknown_items():
    state = InventoryDiff()
    old = snapshot(state, 'before', grid({(0, 0): 44, (1, 0): 44, (2, 0): 77, (3, 0): 100, (4, 0): 135}))
    first_id = old['snapshot_id']
    assert old['inspect_required'] == 5
    state.attach(first_id, verified('before', [(point, 2) for point in old['inspect_points']]))
    desktop = grid({(0, 0): 44, (1, 0): 44, (2, 0): 80, (6, 0): 100, (7, 0): 170}, unknown=(8, 0))
    new = snapshot(state, 'after', desktop, first_id)
    assert new['added_ids'] == ['c8r1'] and new['removed_ids'] == ['c5r1']
    assert new['moves'] == [{"from": 'c4r1', "to": 'c7r1', "evidence": 'visual_candidate'}]
    assert new['unknown_cells'] == [{"column": 9, "row": 1}]
    assert new['unchanged'] == 2
    assert set(new['item_evidence']) == {'c1r1', 'c2r1'}
    assert not any(copy['fresh'] for copy in new['item_evidence'].values())
    assert {point['id'] for point in new['inspect_points']} == {'c3r1', 'c7r1', 'c8r1', 'c9r1'}
    point = next(p for p in new['inspect_points'] if p['id'] == 'c3r1')
    with pytest.raises(FrameRefusal, match='inventory_inspection_mismatch'):
        state.attach(new['snapshot_id'], verified('different frame', [(point, 5)]))
    updated = state.attach(new['snapshot_id'], verified('after', [(point, 5)]))
    assert updated['stack_changes'] == [{"id": 'c3r1', "before": 2, "after": 5, "before_fresh": True}]
    assert updated['item_evidence']['c3r1']['fresh']
    assert not updated['visual_equality_verifies_properties']
    changed = desktop.pixels.copy()
    changed[0, 0] = 220
    with pytest.raises(FrameRefusal, match='inventory_context_changed'):
        snapshot(state, 'other tab', replace(desktop, pixels=changed), first_id)


def test_inventory_diff_reinspects_only_changed_nonempty_cells_without_outline():
    state = InventoryDiff()

    def capture(key, locations, previous=None):
        desktop = grid(locations)
        return state.capture(key, desktop, rect(0, 10, 120, 50), 12, 5, rect(110, 50, 10, 10), None,
                             rect(0, 0, 20, 8), previous)

    before = capture('before', {(5, 4): 90, (0, 0): 55})
    assert before['inspect_required'] == before['unknown'] == 2
    state.attach(before['snapshot_id'], verified('before', [(point, 2) for point in before['inspect_points']]))
    same = capture('same', {(5, 4): 90, (0, 0): 55}, before['snapshot_id'])
    assert same['inspect_points'] == []
    assert not same['cell_evidence']['c6r5']['fresh']

    moved = capture('after', {(6, 4): 90, (0, 0): 55}, same['snapshot_id'])
    assert moved['moved'] == moved['removed'] == moved['added'] == 0
    assert moved['inspect_points'] == [{'id': 'c7r5', 'x': 65, 'y': 55}]
    point, = moved['inspect_points']
    wrong_point = {**point, 'x': point['x'] + 10}
    with pytest.raises(FrameRefusal, match='no_verified_inventory_copies'):
        state.attach(moved['snapshot_id'], verified('after', [(wrong_point, 2)]))
    updated = state.attach(moved['snapshot_id'], verified('after', [(point, 2)]))
    assert updated['unknown'] == 2 and updated['item_evidence'] == {}
    assert updated['cell_evidence']['c7r5']['fresh']
    assert updated['inspect_points'] == []

    returned = capture('returned', {(5, 4): 90, (0, 0): 55}, moved['snapshot_id'])
    assert returned['inspect_points'] == [{'id': 'c6r5', 'x': 55, 'y': 55}]


def test_inventory_diff_limits_copy_points_when_most_of_the_tab_is_unknown():
    state = InventoryDiff()
    tiles = np.full((130, 120, 3), 30, dtype=np.uint8)
    tiles[:6, :10] = 90
    tiles[120:, 90:] = 0  # Only three cells match the known-empty reference.
    tiles[122:128, 52:58] = 170

    def capture(key, pixels, previous=None):
        return state.capture(key, frame(pixels), rect(0, 10, 120, 120), 12, None, rect(110, 120, 10, 10),
                             None, rect(0, 0, 20, 8), previous)

    initial = capture('first', tiles)
    assert initial['unknown'] == 141
    same = capture('same', tiles, initial['snapshot_id'])
    assert same['inspect_points'] == []
    moved_tiles = tiles.copy()
    moved_tiles[122:128, 52:58] = 30
    moved_tiles[122:128, 62:68] = 170
    moved = capture('changed', moved_tiles, same['snapshot_id'])
    assert moved['unknown'] == 141 and moved['moved'] == 0
    assert moved['inspect_points'] == [
        {'id': 'c6r12', 'x': 55, 'y': 125},
        {'id': 'c7r12', 'x': 65, 'y': 125},
    ]


@pytest.mark.parametrize('outline', [OUTLINE, None])
def test_inventory_diff_does_not_attach_a_copy_to_initially_occluded_pixels(outline):
    state = InventoryDiff()
    desktop = grid({(0, 0): 44, (1, 0): 55})
    current = state.capture('before', desktop, rect(0, 10, 120, 50), 12, 5, rect(110, 50, 10, 10),
                            outline, rect(0, 0, 20, 8), None)
    scan = verified('before', [(point, 2) for point in current['inspect_points']])
    # Card overlaps outside of the center patch of the first footprint.
    scan.initial_occlusions = (rect(0, 10, 2, 4),)
    attached = state.attach(current['snapshot_id'], scan)
    assert set(attached['item_evidence' if outline else 'cell_evidence']) == {'c2r1'}
    assert attached['inspect_points'] == [{'id': 'c1r1', 'x': 5, 'y': 15}]
