"""Public MCP reconciliation boundary cases, using only synthetic input."""

import pytest

from tests.integration.test_checked_tools import rect, run
from tests.integration.test_inventory_reconciliation import (
    CURSOR, LEFT, OUTLINE, RIGHT, TOP, Panels, inventory_pair, item, reconcile,
)


def panel_guard(left):
    return rect(left, 14, 20, 8)


async def bind(desktop, call, key, left, *, previous=None, guard=None):
    return (await call(
        'inventory_diff', frame_id=key, region=rect(left, TOP, 120, 50), size=12, rows=5,
        empty_reference=rect(left + 110, TOP + 40, 10, 10), outline_rgb=OUTLINE,
        tab_guard=panel_guard(left) if guard is None else guard, previous_id=previous,
        control_lease_token=desktop.token, bind_transfer=True,
    ))[0]


async def copy_page(call, key, points, *, resume=None, guards=None):
    left, right = guards or (panel_guard(LEFT), panel_guard(RIGHT))
    return (await call('inspect_many', frame_id=key, points=points, guard=left,
                       guards=[right] if right != left else [], resume_id=resume,
                       options={'limit': 50, 'timeout_ms': 0, 'delay_ms': 0}))[0]


async def attach(desktop, call, snapshot, scan):
    return (await call('inventory_diff', snapshot_id=snapshot, inspection_operation_id=scan,
                       control_lease_token=desktop.token))[0]


@pytest.mark.parametrize("during_hover", [False, True])
def test_wide_footprint_replacement_outside_the_nine_pixel_patch_blocks_copy(during_hover):
    desktop = Panels()
    original = item('Original blade')
    view = desktop.put(RIGHT, 1, 1, original, w=2)

    def replace():
        # The centre stays identical; the right flank (including artwork) changes.
        view[1:-1, 15:-1] = 87
        desktop.texts[RIGHT + 10, TOP + 5] = item('Replacement blade')

    if during_hover:
        move_to = desktop.move_to

        def move_and_replace(x, y, duration):
            move_to(x, y, duration)
            if (x, y) == (RIGHT - 30, TOP + 5):
                replace()

        desktop.move_to = move_and_replace

    async def scenario(observe, call):
        key = (await observe())['frame_id']
        snapshot = (await bind(desktop, call, key, RIGHT))['data']
        if not during_hover:
            replace()
        page = await copy_page(call, key, snapshot['inspect_points'])
        assert page['error'] == 'inventory_inspection_changed' and not desktop.events

    run(desktop, scenario, 'poe2')


@pytest.mark.parametrize("summary,mode,phase", [
    (True, "strict", "before"), (True, "strict", "hover"), (True, "strict", "after_copy"),
    (False, "strict", "hover"), (True, "off", "hover"),
    (True, "strict", "unchanged"),
])
def test_unbound_copy_stays_available_but_cannot_attach_to_stale_wide_footprint(summary, mode, phase):
    desktop = Panels()
    replacement = item("Replacement blade")
    view = desktop.put(RIGHT, 1, 1, item("Original blade"), w=2)
    guard = panel_guard(RIGHT)

    def replace():
        view[1:-1, 15:-1] = 87
        desktop.texts[RIGHT + 10, TOP + 5] = replacement

    move, hotkey = desktop.move_to, desktop.hotkey

    def hover(x, y, duration):
        move(x, y, duration)
        if phase == "hover" and (x, y) == (RIGHT - 30, TOP + 5):
            replace()

    def copy(*keys):
        if phase == "after_copy":
            replace()
        hotkey(*keys)

    desktop.move_to, desktop.hotkey = hover, copy

    async def scenario(observe, call):
        key = (await observe())["frame_id"]
        result, _ = await call("inventory_diff", frame_id=key, region=rect(RIGHT, TOP, 120, 50),
                               size=12, rows=5, empty_reference=rect(RIGHT+110, TOP+40, 10, 10),
                               outline_rgb=OUTLINE, tab_guard=guard, summary=summary)
        assert result["status"] == "ok", result
        snapshot = result["data"]
        if phase == "before":
            replace()
        result, _ = await call("inspect_many", frame_id=key, points=snapshot["inspect_points"],
                               guard=guard, guard_mode=mode, options={"compact": True, "timeout_ms": 0})
        assert result["status"] == "ok" and result["data"]["confirmed"] == 1, result
        operation = result["data"]["operation_id"]
        text, _ = await call("operation_results", operation_id=operation, ref="text:c1r1",
                             control_lease_token=desktop.token)
        expected = item("Original blade") if phase == "unchanged" else replacement
        assert text["data"]["text"] == expected and desktop.events == [("ctrl", "c")]
        attached, _ = await call("inventory_diff", snapshot_id=snapshot["snapshot_id"], summary=summary,
                                 inspection_operation_id=operation, control_lease_token=desktop.token)
        if phase == "unchanged":
            assert attached["data"]["inspection"]["text_refs"] == {"c1r1": "text:c1r1"}
        else:
            reason = "no_verified_inventory_copies" if mode == "strict" else "inventory_inspection_mismatch"
            assert attached.get("error") == reason, attached

    run(desktop, scenario, "poe2")


def test_checked_result_frame_can_form_a_new_inventory_delta():
    desktop = Panels()
    sprite = desktop.put(LEFT, 1, 1, item("Practice blade"))
    click = desktop.click

    def change(x, y, **kwargs):
        click(x, y, **kwargs)
        sprite.fill(0)

    desktop.click = change

    async def scenario(observe, call):
        key = (await observe())["frame_id"]
        guard = panel_guard(LEFT)
        args = dict(region=rect(LEFT, TOP, 120, 50), size=12, rows=5,
                    empty_reference=rect(LEFT+110, TOP+40, 10, 10), outline_rgb=OUTLINE,
                    tab_guard=guard, summary=True)
        first, _ = await call("inventory_diff", frame_id=key, **args)
        action, _ = await call("act_checked", frame_id=key, x=LEFT+5, y=TOP+5, guard=guard,
                               effect=rect(LEFT, TOP, 10, 10), return_frame=True, id_only=True)
        assert action["status"] == "ok" and action["data"]["result_frame_status"] == "captured", action
        later, _ = await call("inventory_diff", frame_id=action["data"]["frame_id"],
                              previous_id=first["data"]["snapshot_id"], **args)
        assert later["data"]["changes"] == {"disappeared": ["c1r1"]}

    run(desktop, scenario, "poe2")


def test_one_tab_guard_cannot_prove_two_inventory_panels():
    desktop = Panels()
    shared = rect(164, 14, 20, 8)
    text = item('Practice blade')

    async def pair(observe, call, previous=(None, None)):
        desktop.pixels[14:22, 164:174] = 99
        key = (await observe())['frame_id']
        a = (await bind(desktop, call, key, LEFT, previous=previous[0], guard=shared))['data']
        b = (await bind(desktop, call, key, RIGHT, previous=previous[1], guard=shared))['data']
        points = [row['scan_point'] for panel in (a, b) for row in panel['footprints']]
        page = await copy_page(call, key, points, guards=(shared, shared))
        for panel in (a, b):
            if panel['footprints']:
                assert (await attach(desktop, call, panel['snapshot_id'], page['data']['operation_id']))['status'] == 'ok'
        return a['snapshot_id'], b['snapshot_id']

    async def scenario(observe, call):
        desktop.put(LEFT, 1, 1, text)
        before = await pair(observe, call)
        desktop.clear()
        desktop.put(RIGHT, 3, 2, text)
        after = await pair(observe, call, before)
        desktop.park()
        result = await reconcile(desktop, call, before, after)
        assert result['task_result'] == 'unknown' and result['reason'] == 'inventory_panels_overlap'

    run(desktop, scenario, 'poe2')


def test_last_destination_space_can_be_filled_without_resampling_an_occupied_cell_as_empty():
    desktop = Panels()
    text = item('Practice blade')

    def setup(after):
        desktop.clear()
        for i in range(59):
            desktop.put(RIGHT, i % 12 + 1, i // 12 + 1, item('Block'), color=88, copy=False)
        if after:
            desktop.put(RIGHT, 12, 5, text)
        else:
            desktop.put(LEFT, 1, 1, text)

    async def scenario(observe, call):
        setup(False)
        before = await inventory_pair(desktop, observe, call)
        setup(True)
        after = await inventory_pair(desktop, observe, call, before)
        desktop.park()
        result = await reconcile(desktop, call, before, after, 'c12r5')
        assert result['task_result'] == 'verified' and result['destination']['id'] == 'c12r5'

    run(desktop, scenario, 'poe2')


def test_poe2_pickup_continuation_does_not_destroy_transfer_read_evidence():
    desktop = Panels()
    source = desktop.put(LEFT, 1, 1, item('Practice blade'))
    sprite = source.copy()

    def click(x, y, **kwargs):
        desktop.events.append(('click', desktop.cursor))
        source.fill(0)
        desktop.texts.clear()

    desktop.click = click

    async def scenario(observe, call):
        before = await inventory_pair(desktop, observe, call)
        action_frame = (await observe())['frame_id']
        x, y = CURSOR
        picked, _ = await call('move_verified', frame_id=action_frame, mode='poe2', source=rect(LEFT, TOP, 10, 10),
                               destination=rect(RIGHT, TOP, 10, 10), cursor_probe=rect(x-5, y-5, 10, 10),
                               empty_reference=rect(LEFT + 110, TOP + 40, 10, 10), options={'timeout_ms': 0})
        assert picked['error'] == 'pickup_unverified' and picked['data']['continuation_id']
        desktop.park()
        desktop.pixels[y-5:y+5, x-5:x+5] = sprite  # The carried sprite appears after the interrupted verification.
        after = await inventory_pair(desktop, observe, call, before)
        result = await reconcile(desktop, call, before, after)
        assert result['kind'] == 'pickup_only' and result['task_result'] == 'unknown'
        stale, _ = await call('act_checked', frame_id=action_frame, x=LEFT+5, y=TOP+5, effect=rect(LEFT, TOP, 10, 10))
        assert stale['error'] == 'stale_frame'
        assert [event for event in desktop.events if event[0] == 'click'] == [('click', (LEFT - 35, TOP + 5))]

    run(desktop, scenario, 'poe2')


@pytest.mark.parametrize('changed', [None, 'before_observe', 'after_observe', 'lease'])
def test_second_page_with_fresh_frame_attaches_only_to_an_unchanged_snapshot(changed):
    desktop = Panels()
    for i in range(51):
        desktop.put(RIGHT, i % 12 + 1, i // 12 + 1, item(f'Practice item {i}'))

    async def scenario(observe, call):
        key = (await observe())['frame_id']
        snap = (await bind(desktop, call, key, RIGHT))['data']
        points = snap['inspect_points']
        first = await copy_page(call, key, points)
        assert first['data']['confirmed'] == 50
        current = await attach(desktop, call, snap['snapshot_id'], first['data']['operation_id'])
        assert len(current['data']['item_evidence']) == 50
        if changed == 'before_observe':
            desktop.pixels[TOP, RIGHT + 1] = 77  # Outside every patch, inside the panel.
        if changed == 'lease':
            desktop.token = desktop.lease.acquire(owner='replacement', ttl_ms=30000, force=True)['lease']['token']
        again = (await observe())['frame_id']
        if changed == 'after_observe':
            desktop.pixels[TOP, RIGHT + 1] = 77
        end = await copy_page(call, again, points, resume=first['data']['resume_id'])
        if changed == 'lease':
            assert end['error'] == 'inventory_inspection_mismatch' and len(desktop.events) == 50
        elif changed:
            assert end['error'] in {'inventory_inspection_changed', 'scan_context_changed'} and len(desktop.events) == 50
        else:
            assert end['data']['confirmed'] == 1 and len(desktop.events) == 51
            attached = await attach(desktop, call, snap['snapshot_id'], end['data']['operation_id'])
            assert attached['status'] == 'ok' and len(attached['data']['item_evidence']) == 51
            assert all(row['fresh'] for row in attached['data']['item_evidence'].values())

    run(desktop, scenario, 'poe2')
