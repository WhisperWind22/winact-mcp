"""Public MCP proof: motion across unlike slots, never an unverified repeat."""

import asyncio
from hashlib import sha256
import time
from types import SimpleNamespace

import numpy as np
from PIL import Image
import pytest

from tests.integration.test_checked_tools import ITEM, Desktop, rect, run
from winact_mcp.core import frame_target
from winact_mcp.core.action_engine import ActionDeliveryError
from winact_mcp.core.operation_cancel import OperationCancellation, operation_cancelled
from winact_mcp.extensions import equipment_motion, equipment_templates, slot_vision
from winact_mcp.extensions.equipment_motion import EquipmentTransfer
from winact_mcp.state import control_state, frames
from winact_mcp.state.frames import FrameStore
from winact_mcp.state.input_state import HeldInputRegistry


def view(pixels, box):
    x, y, w, h = (box[k] for k in ('left', 'top', 'width', 'height'))
    return pixels[y:y+h, x:x+w]


def center(box):
    return box['left'] + box['width']//2 - 40, box['top'] + box['height']//2


def test_tolerant_equipment_finds_native_art_in_rounded_footprint():
    g = np.random.default_rng(307)
    coarse = Image.fromarray(g.integers(8, 160, (20, 20, 3), dtype=np.uint8))
    base = np.asarray(coarse.resize((142, 142), Image.Resampling.BILINEAR))
    original = np.clip(base.astype(np.int16) + g.integers(-30, 31, base.shape), 0, 255).astype(np.uint8)
    pixels = np.zeros((180, 180, 3), dtype=np.uint8)
    nominal = frames.Rectangle(left=20, top=20, width=140, height=140)
    measured = nominal.model_copy(update={"left": 19, "top": 21})
    pixels[21:161, 19:159] = original[1:-1, 1:-1]
    assert slot_vision.locate_sprite(pixels, nominal, original) is None
    assert equipment_motion._locate_equipment_sprite(pixels, nominal, original) == measured
    assert equipment_motion._locate_equipment_sprite(pixels, nominal, original, nominal) == nominal
    pixels[:] = 0
    pixels[21:161, 13:153] = original[1:-1, 1:-1]
    assert equipment_motion._locate_equipment_sprite(pixels, nominal, original, nominal) is None
    pixels[:] = 0
    pixels[21:161, 19:159] = original[-2:0:-1, 1:-1]
    assert equipment_motion._locate_equipment_sprite(pixels, nominal, original) is None


def test_left_ring_vacancy_requires_rendered_neighbor(monkeypatch):
    slot = np.full((71, 72, 3), 17, dtype=np.uint8)
    rendered = np.full_like(slot, 83)
    monkeypatch.setattr(equipment_templates, "_LEFT_RING_EMPTY", equipment_templates._interior_digest(slot))
    monkeypatch.setattr(equipment_templates, "_RIGHT_RING_RENDERED",
                        equipment_templates._interior_digest(rendered))
    assert equipment_templates.empty_left_ring_slot(slot, rendered)
    assert not equipment_templates.empty_left_ring_slot(slot, np.zeros_like(rendered))
    assert not equipment_templates.empty_left_ring_slot(rendered, rendered)
    assert not equipment_templates.empty_equipment_slot(slot, (249, -411))


@pytest.mark.parametrize("size", [(142, 142), (140, 141), (141, 143)])
@pytest.mark.parametrize("offset", [(-1, 1), (1, -1)])
def test_full_equipment_slot_localizes_inset_without_relaxing_boundary(size, offset):
    w, h = size
    g = np.random.default_rng(93)
    rng = Image.fromarray(g.integers(28, 208, (21, 22, 3), dtype=np.uint8))
    textured = np.asarray(rng.resize((w - 24, h - 24), Image.Resampling.BILINEAR))
    textured = np.clip(textured.astype(np.int16) + g.integers(-28, 29, textured.shape), 0, 255).astype(np.uint8)
    original = np.full((h, w, 3), (11, 17, 26), dtype=np.uint8)
    original[12:-12, 12:-12] = textured
    target = frames.Rectangle(left=20, top=20, width=142, height=142)
    expected = np.asarray(Image.fromarray(original).resize((142, 142), Image.Resampling.BILINEAR))
    mask = np.max(abs(expected.astype(np.int16) - (11, 17, 26)), axis=2) > 4
    pixels = np.zeros((182, 182, 3), dtype=np.uint8)

    def render(shift, art=expected):
        x, y = shift
        pixels[:] = 0
        target.crop(pixels)[:] = (7, 48, 11)
        shifted = target.model_copy(update={"left": target.left+x, "top": target.top+y})
        shifted.crop(pixels)[mask] = art[mask]

    assert equipment_motion._forecast_probe(np.zeros_like(expected), original, bounded=True)
    render(offset)
    assert equipment_motion.placement_tint(target.crop(pixels)) is True
    assert equipment_motion._locate_equipment_sprite(pixels, target, original, target) == target
    render((-7, 0))
    assert equipment_motion._locate_equipment_sprite(pixels, target, original, target) is None
    render(offset, expected[::-1])
    assert equipment_motion._locate_equipment_sprite(pixels, target, original, target) is None
    pixels[:] = (7, 48, 11)
    assert equipment_motion._locate_equipment_sprite(pixels, target, original, target) is None


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("pose", ["source", "destination", "probe_2"])
def test_footprint_halo_conflict_refuses_before_hover_or_pickup(pose, dry_run):
    d = Equipment((32, 32), "")
    safe = d.reference
    if pose == "source":
        d.guard = rect(d.source["left"], d.source["top"] - 1, 8, 1)
    if pose == "destination":
        d.guard = rect(d.dest["left"], d.dest["top"] - 1, 8, 1)
    if pose == "probe_2":
        d.reference = rect(d.b["left"] + d.b["width"], d.b["top"], 32, 32)

    async def scenario(observe, call):
        await d.acquire(call)
        cursor = d.cursor
        fid = (await observe())["frame_id"]
        layout = {**d.motion(), "dry_run": dry_run, "visual_policy": "tolerant", "probe_art": [
            rect(p["left"] + 1, p["top"] + 1, 30, 30) for p in (d.a, d.b)
        ]}
        result, _ = await call("move_verified", frame_id=fid, mode="poe2", equipment_endpoint="source",
                               equipment_motion=layout, expected_fingerprint=sha256(ITEM.encode()).hexdigest(), **d.args())
        assert result["error"] == "equipment_footprint_halo_conflict", result
        conflict, = result["data"]["footprint_halo_conflicts"]
        assert conflict["pose"] == pose
        assert conflict["region"] == (d.reference if pose == "probe_2" else d.guard)
        assert d.cursor == cursor and not d.events and not d.lease.recovery_pending()
        if pose == "probe_2":
            replacement, *_ = result["data"]["alternative_empty_references"]
            d.reference = replacement
            read_only, _ = await call("move_verified", frame_id=(await observe())["frame_id"],
                                     mode="poe2", equipment_endpoint="source",
                                     equipment_motion={**layout, "dry_run": True},
                                     expected_fingerprint=sha256(ITEM.encode()).hexdigest(), **d.args())
            assert read_only["status"] == "ok", (safe, read_only)
            assert not d.events and not d.lease.recovery_pending()

    run(d, scenario, 'poe2')


@pytest.mark.parametrize("original_size,slot_size", [((142, 77), (140, 71)), ((140, 71), (142, 77))])
def test_wide_slot_offset_survives_clipping_in_both_directions(original_size, slot_size):
    w, h = original_size
    sw, sh = slot_size
    rng = np.random.default_rng(234)
    original = rng.integers(25, 230, size=(h, w, 3), dtype=np.uint8)
    slot = frames.Rectangle(left=10, top=10, width=sw, height=sh)
    model = equipment_motion._wide_slot_core(original, sw, sh)
    assert model is not None
    core, x, y = model
    ch, cw = core.shape[:2]
    pixels = np.zeros((100, 170, 3), dtype=np.uint8)
    slot.crop(pixels)[:] = (10, 30, 10)
    pixels[slot.top+y-1:slot.top+y-1+ch, slot.left+x-1:slot.left+x-1+cw] = core

    pose = equipment_motion._measure_equipment_sprite(pixels, slot, original, slot)
    assert pose is not None and pose.footprint == slot and pose.offset == (-1, -1)


@pytest.mark.parametrize("endpoint", ["source", "destination"])
def test_wide_belt_preview_follows_probes_in_both_directions(endpoint):
    from dataclasses import replace

    from winact_mcp.backends.capture import CaptureRegion
    from winact_mcp.extensions.equipment_motion import MotionProof

    # Native Belt/backpack dimensions and the recorded (-1, -1) shift.
    # Only pixels are modeled here; public transfer tests cover input accounting.
    belt = frames.Rectangle(left=2045, top=453, width=142, height=77)
    backpack = frames.Rectangle(left=2397, top=992, width=140, height=71)
    src, dst = (belt, backpack) if endpoint == "source" else (backpack, belt)
    a = frames.Rectangle(left=1975, top=711, width=141, height=71)
    b = frames.Rectangle(left=1835, top=922, width=140, height=70)
    rng = np.random.default_rng(234)
    original = rng.integers(25, 230, size=(src.height, src.width, 3), dtype=np.uint8)
    clean = np.zeros((1130, 2554, 3), dtype=np.uint8)
    src.crop(clean)[:] = original
    pixels = clean.copy()
    src.crop(pixels)[:] = 0
    model = equipment_motion._wide_slot_core(original, dst.width, dst.height)
    assert model is not None
    core, x, y = model
    ch, cw = core.shape[:2]
    dst.crop(pixels)[:] = (0, 35, 0)
    pixels[dst.top+y-1:dst.top+y-1+ch, dst.left+x-1:dst.left+x-1+cw] = core

    region = CaptureRegion(0, 75, 2554, 1130)
    window = frames.FrameWindow(10, 51, "PathOfExileSteam.exe", "Game", CaptureRegion(0, 0, 2560, 1440), 1)
    frame = frames.Frame(window, region, clean, (0, 75), 0)
    transfer = object.__new__(EquipmentTransfer)
    transfer.op = SimpleNamespace(data={"probe_art_offsets": [(-1, -1), (0, -1)]})
    transfer.layout = SimpleNamespace(destination_art=dst)
    transfer.proof = MotionProof(transfer.layout, endpoint, (), frame, parked_source=src.crop(pixels))
    transfer.before, transfer.source, transfer.dest, transfer.art = frame, src, dst, original
    transfer.tolerant, transfer.rim, transfer.exact_reserve_halos = True, (), False
    transfer.first, transfer.second, transfer.ring_witness = a, b, None
    ready = replace(frame, pixels=pixels)
    assert transfer.placement_art(ready) == (dst, (-1, -1))

    transfer.op.data["probe_art_offsets"] = [(2, 2), (2, 2)]
    assert transfer.placement_art(ready) is None
    assert transfer.op.data["placement_reason"] == "art_offset_changed"


def test_probe_forecast_keeps_opaque_art_and_refuses_existing_art():
    artwork = np.random.default_rng(817).integers(60, 224, (96, 32, 3), dtype=np.uint8)
    blank = np.zeros_like(artwork)
    assert equipment_motion._forecast_probe(blank, artwork)
    assert not equipment_motion._forecast_probe(artwork, artwork)
    assert not equipment_motion._forecast_probe(blank, blank)


@pytest.fixture(autouse=True)
def native_test_art(monkeypatch):
    # Order fake lease grants strictly before in-memory captures, even on
    # Windows Python's coarse monotonic clock. Production keeps its cutoff.
    tick = time.get_clock_info('monotonic').resolution
    monkeypatch.setattr(control_state, 'time', SimpleNamespace(monotonic=lambda: time.monotonic() - tick))
    # Real digest checks on miniature, generated test artwork; no real screens in fixtures.
    monkeypatch.setattr(equipment_motion, "empty_backpack_cell", lambda p: (
        p.shape == (32, 32, 3) and equipment_templates._interior_digest(p)
        == sha256(bytes(30 * 30 * 3)).hexdigest()
    ))
    monkeypatch.setattr(equipment_templates, "_WEAPON_I_MARKER_Y", -40)
    monkeypatch.setattr(equipment_templates, "_WEAPON_I_MARKERS", tuple(
        (x - 390, sha256(bytes((value,)) * (80 * 23 * 3)).hexdigest())
        for x, value in ((90, 22), (280, 53))
    ))
    monkeypatch.setattr(equipment_motion, "empty_equipment_slot", lambda p, offset, **kwargs: (
        offset == (-350, 10) and equipment_templates._interior_digest(p)
        == sha256(bytes((5, 12, 31)) * ((p.shape[0]-2) * (p.shape[1]-2))).hexdigest()
    ))


class Equipment(Desktop):
    def __init__(self, size, fault):
        super().__init__()
        self.lease.release(token=self.token)
        self.window['rect'] = rect(-40, 0, 830, 300)
        self.inputs = HeldInputRegistry()
        self.extra_backends = {
            'foreground_events': SimpleNamespace(generation=lambda: 1),
            'held_inputs': self.inputs,
        }
        self.response = 'custom'
        self.fault = fault
        w, h = size
        self.source = rect(40, 80, w+4, h+6)
        self.dest = rect(390, 70, w, h)
        self.a, self.b = rect(518, 70, w, h), rect(646, 70, w, h)
        self.reference, self.guard = rect(742, 198, 32, 32), rect(10, 12, 55, 10)
        self.pixels = np.zeros((300, 830, 3), dtype=np.uint8)
        self.pixels[30:53, 90:170] = 22
        self.pixels[30:53, 280:360] = 53
        view(self.pixels, self.source)[:] = (5, 12, 31)
        yy, xx = np.indices((self.source['height'], self.source['width']))
        self.art = np.stack((60+((xx//5)%2)*150, 50+((yy//5)%2)*175, 80+(((xx+yy)//9)%2)*151), axis=2).astype('uint8')
        self.held = False
        self.copies = []
        self.put(self.source)

    def put(self, box, *, different=False):
        pixels = np.asarray(Image.fromarray(self.art).resize((box['width'], box['height']), Image.Resampling.BILINEAR))
        view(self.pixels, box)[:] = pixels[:, ::-1] if different else pixels

    def regions_unoccluded(self, hwnd, regions):
        return self.fault != 'occluded'

    def click(self, x, y, **kwargs):
        self.events.append(('click', self.cursor))
        if self.cursor == center(self.source):
            assert not self.held
            self.held = True
            if self.fault != 'source_remains':
                view(self.pixels, self.source)[:] = (
                    (25, 35, 45) if self.fault == 'replaced_source'
                    else (5, 12, 31) if self.source['left'] < 390 else 0
                )
        else:
            assert self.cursor == center(self.dest) and self.held
            self.held = False
            self.put(self.dest)

    def capture(self, **kwargs):
        if not self.held or self.fault == 'hidden':
            return super().capture(**kwargs)
        if self.fault == 'stationary' and self.cursor == center(self.b):
            box = self.a
        else:
            box = next((r for r in (self.a, self.b, self.dest) if self.cursor == center(r)), None)
        if box is None:
            return super().capture(**kwargs)
        patch = view(self.pixels, box)
        old = patch.copy()
        if self.fault == 'tint_only':
            patch[:] = (0, 75, 0)
        else:
            self.put(box, different=self.fault == 'wrong_sprite')
        try:
            return super().capture(**kwargs)
        finally:
            patch[:] = old

    def read_updated_text(self, previous, expected_pid, *, allow_ownerless=False):
        if self.fault == 'delayed_copy' and self.cursor == center(self.dest):
            self.delayed_reads += 1
            if self.delayed_reads == 9:
                self.seq += 1
                self.copy = ITEM
        return super().read_updated_text(previous, expected_pid, allow_ownerless=allow_ownerless)

    def hotkey(self, *keys):
        self.copies.append(self.cursor)
        if ((self.fault == 'wrong_copy' and self.cursor == center(self.dest))
                or (self.fault == 'wrong_bracket_copy' and len(self.copies) == 3)):
            self.copy = ITEM + '\nUpdated'
        elif self.cursor == center(self.dest) and self.dest['left'] < 390 and not self.held:
            self.delayed_reads = 0
            self.copy = ITEM if np.any(view(self.pixels, self.dest) > 45) else None
        else:
            self.copy = ITEM
        super().hotkey(*keys)

    async def acquire(self, call):
        queued, _ = await call('control_lease_acquire', enqueue=True, target_hwnd=10, target_pid=51)
        grant, _ = await call('control_lease_acquire', claim_token=queued['data']['queue']['token'])
        self.token = grant['data']['lease']['token']

    @property
    def clicks(self):
        return [event for event in self.events if event[0] == 'click']

    def args(self):
        return dict(source=self.source, destination=self.dest, empty_reference=self.reference, guard=self.guard,
                    timeout_ms=750 if self.dest['left'] < 390 else 0)

    def motion(self):
        return dict(dry_run=False, source_art=self.source, destination_art=self.dest, probes=[self.a, self.b],
                    columns=list(range(390, 390+13*32, 32)), rows=list(range(70, 70+6*32, 32)))


@pytest.mark.parametrize('case, error, copies', [
    ('helm_read', None, 1),
    ('weapon_read', 'guard_changed', 0),
    ('marker_only_change', 'guard_changed', 0),
    ('explicit_guard', 'guard_changed', 0),
    ('not_restored', 'guard_changed', 1),
    ('pickup', 'test_press_boundary', 1),
    ('replacement_hover', 'equipment_source_changed', 1),
    ('late_halo_change', 'guard_changed', 1),
    ('belt_header', None, 1),
    ('belt_real_set_change', 'guard_changed', 1),
    ('belt_header_weapon', 'guard_changed', 0),
    ('belt_wrong_art', 'equipment_hover_art_changed', 0),
    ('belt_caps_only', 'guard_changed', 0),
])
def test_nonweapon_tooltip_requires_the_verified_hover_at_pickup(case, error, copies, monkeypatch):
    d = Equipment((64, 128), '')
    d.a = d.dest
    d.pixels[22:61, 82:178] = 100
    d.pixels[30:53, 90:170] = 22
    if case == 'explicit_guard':
        d.guard = rect(84, 27, 16, 14)
    if case not in ('weapon_read', 'belt_header_weapon'):
        key = (d.source['left']-390, d.source['top']-70, d.source['height'], d.source['width'])
        monkeypatch.setitem(equipment_templates._NONWEAPON_SLOTS, 'helm', key)

    capture = d.capture
    move = d.move_to
    visits = 0
    corrupt_halo = False
    press_checks = []

    def track_hover(x, y, duration):
        nonlocal visits
        move(x, y, duration)
        if (x, y) == center(d.source):
            visits += 1

    d.move_to = track_hover

    def hover_pixels(**kwargs):
        if case == 'belt_real_set_change' and d.cursor != center(d.source) and d.copies:
            d.pixels[40:49, 93:112] = 245
        if d.cursor != center(d.source) and not (case == 'not_restored' and d.copies):
            return capture(**kwargs)
        if case.startswith('belt_'):
            header = d.pixels[24:59, 90:360]
            saved = header.copy()
            item = view(d.pixels, d.source)
            art = item.copy()
            if case == 'belt_caps_only':
                header[6:29, :80] = header[6:29, -80:] = (50, 41, 27)
            else:
                header[:] = (50, 41, 27)
                header[[1, 31]] = (171, 149, 70)
            if case == 'belt_wrong_art':
                item[30:67, 12:42] = (15, 28, 255)
            try:
                return capture(**kwargs)
            finally:
                header[:] = saved
                item[:] = art
        region = (d.pixels[30:53, 90:170] if case == 'marker_only_change'
                  else d.pixels[22:61, 82:178])
        baseline = region.copy()
        region[:] = 4
        if case == 'replacement_hover' and visits > 1:
            region[10, 10] = 5
        if corrupt_halo:
            region[2, 4] = 5  # Outside the selector itself, inside its witnessed context.
        try:
            return capture(**kwargs)
        finally:
            region[:] = baseline

    d.capture = hover_pixels
    if case in ('pickup', 'late_halo_change'):
        validate = EquipmentTransfer.validate_press

        def stop_at_press(transfer, frame, target):
            nonlocal corrupt_halo
            press_checks.append(target)
            corrupt_halo = case == 'late_halo_change'
            validate(transfer, frame, target)
            raise frames.FrameRefusal('test_press_boundary')

        monkeypatch.setattr(EquipmentTransfer, 'validate_press', stop_at_press)

    async def scenario(observe, call):
        await d.acquire(call)
        original = (await observe())['frame_id']
        result, _ = await call('move_verified', frame_id=original, mode='poe2', equipment_endpoint='source',
                               expected_fingerprint=sha256(ITEM.encode()).hexdigest(),
                               equipment_motion={**d.motion(), 'visual_policy':'tolerant',
                                                 'verify_source_read':case not in (
                                                     'pickup', 'replacement_hover', 'late_halo_change')}, **d.args())
        assert result.get('error') == error, result
        assert not d.clicks and len(d.copies) == copies and not d.lease.recovery_pending()
        assert not result['data']['input_sent']
        assert result['data']['return_preflight'] == {
            'empty_slot_reference_available': False, 'planned_probes_after_storage': 1,
            'blockers': ['equipment_empty_slot_reference_missing', 'equipment_return_probes_overlap_storage'],
            'fresh_vacancy_required': True,
        }
        if case in ('helm_read', 'belt_header'):
            assert result['data']['source_read_verified']
            assert 'nonweapon_tooltip_covers_weapon_set' in result['data']['visual_warnings']
            assert d.cursor == center(d.b)
        elif case in ('pickup', 'replacement_hover', 'late_halo_change'):
            assert result['data']['transfer_stage'] == 'pickup'
            assert press_checks == ([] if case == 'replacement_hover' else [center(d.source)])

    run(d, scenario, 'poe2')


@pytest.mark.parametrize("case, error, clicks", [
    ("complete", None, 2),
    ("read_only", None, 0),
    ("stuck_after_read", "guard_changed", 0),
    ("stuck_after_pickup", "guard_changed", 1),
    ("different_hover", "equipment_source_changed", 0),
    ("different_item", "equipment_hover_art_changed", 0),
    ("different_copy", "equipment_description_mismatch", 0),
    ("cell_only", "guard_changed", 0),
    ("strict", "guard_changed", 0),
    ("explicit_guard", "guard_changed", 0),
])
def test_reference_tooltip_requires_exact_restoration_before_placement(case, error, clicks, monkeypatch):
    class TooltipDesktop(Equipment):
        visits = 0

        def move_to(self, x, y, duration):
            if (x, y) == center(self.source) and self.cursor != (x, y):
                self.visits += 1
            super().move_to(x, y, duration)

        def capture(self, **kwargs):
            on_source = self.cursor == center(self.source)
            on_destination = len(self.clicks) == 2 and self.cursor == center(self.dest)
            sticking = (case == "stuck_after_read" and self.copies
                        or case == "stuck_after_pickup" and self.held)
            if not (on_source or on_destination or sticking):
                return super().capture(**kwargs)
            context = view(self.pixels, self.reference) if case == "cell_only" else self.pixels[190:238, 734:782]
            old = context.copy()
            occupied = view(self.pixels, self.source)
            item = occupied.copy()
            context[:] = 4
            if case == "different_hover" and self.visits > 1:
                context[4, 6] = 5
            if case == "different_item":
                occupied[6:28, 8:28] = (7, 239, 54)
            try:
                return super().capture(**kwargs)
            finally:
                context[:] = old
                occupied[:] = item

        def hotkey(self, *keys):
            super().hotkey(*keys)
            if case == "different_copy":
                self.copy = ITEM + "\nDifferent"

    d = TooltipDesktop((64, 128), "")
    d.a = d.dest
    d.pixels[190:238, 734:782] = 24
    if case == "explicit_guard":
        d.guard = d.reference
    ordinary_empty = equipment_motion.empty_backpack_cell
    monkeypatch.setattr(equipment_motion, "empty_backpack_cell", lambda p: (
        ordinary_empty(p) or (p.shape == (32, 32, 3) and (p == 24).all())
    ))

    async def scenario(observe, call):
        await d.acquire(call)
        frame = (await observe())["frame_id"]
        result, _ = await call("move_verified", mode="poe2", frame_id=frame, equipment_endpoint="source",
                               expected_fingerprint=sha256(ITEM.encode()).hexdigest(),
                               equipment_motion={**d.motion(), "visual_policy": "strict" if case == "strict"
                                                 else "tolerant", "verify_source_read": case == "read_only"},
                               **d.args())
        assert result.get("error") == error and len(d.clicks) == clicks, result["data"]
        if case == "complete":
            assert result["data"]["effect_verified"] and result["data"]["cursor_state"] == "empty", result
            assert d.copies == [center(d.source), center(d.dest)]
            assert "item_tooltip_covers_empty_reference" in result["data"]["visual_warnings"]
        elif case == "stuck_after_pickup":
            assert d.lease.recovery_pending() and result["data"]["placement_input_sent"] is False
        elif case == "read_only":
            assert result["data"]["source_read_verified"] and not result["data"]["input_sent"]
        else:
            assert not d.lease.recovery_pending()

    run(d, scenario, "poe2")


@pytest.mark.parametrize("case, error", [
    ("center_clean", None),
    ("rune", None),
    ("continued_unknown_landed", None),
    ("continued_unknown_held", "equipment_placement_unverified"),
    ("continued_unknown_wrong_art", "equipment_placement_unverified"),
    ("continued_unknown_source_changed", "equipment_placement_unverified"),
    ("continued_unknown_bad_copy", "equipment_description_mismatch"),
    ("bad_copy", "equipment_description_mismatch"),
    ("stuck_hover", "equipment_hover_art_changed"),
    ("late_replacement", "equipment_hover_art_changed"),
    ("framed_early_repaint", None),
    ("framed_late_repaint", None),
    ("framed_late_replacement", "equipment_hover_art_changed"),
    ("framed_bad_copy", "equipment_description_mismatch"),
])
def test_landing_copy_falls_back_only_after_proven_placement(case, error, monkeypatch):
    framed = case.startswith("framed_")
    class RuneHover(Equipment):
        confirmation_hovered = False
        landing_hover_injected = False

        def capture(self, **kwargs):
            landed = not self.held and len(self.clicks) == 2
            if not landed or case == "center_clean":
                return super().capture(**kwargs)
            x, y = self.cursor
            in_landing = (self.dest['left'] <= x+40 < self.dest['left']+self.dest['width']
                          and self.dest['top'] <= y < self.dest['top']+self.dest['height'])
            if framed:
                if not in_landing:
                    return super().capture(**kwargs)
                header = self.pixels[24:59, 90:360]
                art = view(self.pixels, self.dest)
                old_header, old_art = header.copy(), art.copy()
                header[:] = (50, 41, 27)
                header[[1, 31]] = (171, 149, 70)
                if case == "framed_late_replacement" and self.copying_landing:
                    art[10:25, 8:27] = (10, 20, 240)
                elif self.copying_landing:
                    interior = art[6:-6, 4:-4]
                    interior[:] = np.clip(interior.astype('int16') + (-3, 14, -3), 0, 255)
                try:
                    return super().capture(**kwargs)
                finally:
                    header[:], art[:] = old_header, old_art
            if (self.cursor != center(self.dest) and not (case == "stuck_hover" and self.confirmation_hovered)
                    and not (case == "late_replacement" and in_landing and self.copying_landing)):
                return super().capture(**kwargs)
            box = view(self.pixels, self.dest)
            saved = box.copy()
            box[8:24, 8:24] = (180, 15, 225)
            try:
                return super().capture(**kwargs)
            finally:
                box[:] = saved

        def move_to(self, x, y, duration):
            if (x, y) == center(self.dest) and self.cursor != (x, y) and not self.held and len(self.clicks) == 2:
                self.confirmation_hovered = True
            self.copying_landing = (self.cursor == (x, y) and not self.held and len(self.clicks) == 2)
            super().move_to(x, y, duration)

        def hotkey(self, *keys):
            super().hotkey(*keys)
            if len(self.clicks) == 2 and case.endswith("bad_copy"):
                self.copy = ITEM + "\nDifferent"

        def click(self, x, y, **kwargs):
            if self.cursor == center(self.dest) and case.startswith("continued_unknown"):
                if case == "continued_unknown_held":
                    self.events.append(("click", self.cursor))
                else:
                    super().click(x, y, **kwargs)
                    if case == "continued_unknown_wrong_art":
                        view(self.pixels, self.dest)[:] = (110, 36, 70)
                    elif case == "continued_unknown_source_changed":
                        view(self.pixels, self.source)[12, 12] = (110, 36, 70)
                raise RuntimeError("unknown delivery")
            super().click(x, y, **kwargs)

    d = RuneHover((32, 32), "")
    if framed:
        d.source, d.dest = d.dest, d.source
        d.put(d.source)
        view(d.pixels, d.dest)[:] = (5, 12, 31)
        monkeypatch.setitem(equipment_templates._NONWEAPON_SLOTS, 'belt', (-350, 10, 38, 36))
    d.copying_landing = False
    if case == "framed_early_repaint":
        from dataclasses import replace

        raw_capture = EquipmentTransfer.capture

        def first_copy_capture(move, cursor, **kwargs):
            frame = raw_capture(move, cursor, **kwargs)
            if (kwargs.get("copy_box") == move.dest and len(d.clicks) == 2 and not d.landing_hover_injected):
                d.landing_hover_injected = True
                pixels = frame.pixels.copy()
                move.dest.crop(pixels)[10:25, 8:27] = (10, 20, 240)
                move.op.frame = frame = replace(frame, pixels=pixels)
            return frame

        monkeypatch.setattr(EquipmentTransfer, "capture", first_copy_capture)
    label = rect(685, 30, 75, 20)
    d.extra_backends["region_ocr"] = lambda *_a, **_k: {"available": True, "text": "TestHero", "confidence": 1.0}

    async def scenario(observe, call):
        await d.acquire(call)
        common = {**d.args(), "timeout_ms": 750}
        first, _ = await call("move_verified", frame_id=(await observe())["frame_id"], mode="poe2",
                              equipment_endpoint="destination" if framed else "source",
                              expected_fingerprint=sha256(ITEM.encode()).hexdigest(),
                              equipment_motion={**d.motion(), "visual_policy": "tolerant",
                                                "recovery_identity": {"character": "TestHero", "region": label}},
                              **common)
        recovery = case.startswith("continued_unknown")
        if recovery:
            assert first["error"] == "input_backend_error" and first["data"]["placement_input_sent"] is None
            assert d.lease.recovery_pending()
            result, _ = await call("move_verified", frame_id=(await observe())["frame_id"], mode="recover_pending",
                                   recovery_operation_id=first["data"]["recovery_operation_id"], **common)
            assert not result["data"]["input_sent"] and result["data"]["placement_input_sent"] is False
        else:
            result = first
        assert result.get("error") == error, result
        assert d.clicks == [("click", center(d.source)), ("click", center(d.dest))]
        if error == "equipment_placement_unverified":
            assert d.copies == [center(d.source)]
            assert "placement_evidence" not in result["data"]
            assert result["data"]["placement_reason"] == {
                "continued_unknown_held": "final_probe_not_clear",
                "continued_unknown_wrong_art": "art_unverified",
                "continued_unknown_source_changed": "source_background_changed",
            }[case]
        else:
            evidence = result["data"]["placement_evidence"]
            assert evidence == {"matched_art_at_landing": True, "unchanged_departed_backing": True,
                                "clean_probe_samples": 2 if recovery else 1, "description_confirmed": error is None}
            if framed:
                data = result['data']
                assert data['landing_read_attempts'] == 1
                assert "destination_read_point" not in data
                if case == "framed_late_replacement":
                    assert data['landing_read_failure'] == "art_changed_during_copy"
                elif error is None:
                    warning = ("equipment_landing_hover_settled" if case == "framed_early_repaint"
                               else "equipment_landing_hover_repaint")
                    assert warning in data["visual_warnings"]
            elif error is None and case != "center_clean":
                assert result["data"]["destination_read_point"] == [395, 96]
                assert d.copies == [center(d.source), (355, 96)]
            elif error is None:
                assert "destination_read_point" not in result["data"]
                assert d.copies == [center(d.source), center(d.dest)]
            elif case.endswith("bad_copy"):
                assert d.copies == [center(d.source), (355, 96)]  # No attempt at the other corner.
            elif case == "stuck_hover":
                assert "hover_cleanup_error" in result["data"] and d.copies == [center(d.source)]
        assert d.lease.recovery_pending() is (error is not None)
        assert result["data"]["cursor_state"] == ("empty" if error is None else "unknown")

    run(d, scenario, "poe2")


class TintedEquipment(Equipment):
    def capture(self, **kwargs):
        if self.held:
            return super().capture(**kwargs)
        item = self.dest if len(self.clicks) == 2 else self.source
        if self.cursor != center(item):
            return super().capture(**kwargs)
        patch = view(self.pixels, item)
        old = patch.copy()
        left, top, height = (item[k] for k in ('left', 'top', 'height'))
        rim = self.pixels[top:top+height, left-2:left]
        old_rim = rim.copy()
        patch[:] = np.clip(patch.astype(np.int16) + (-7, 14, -7), 0, 255)
        if item is self.source:
            rim[:] = 2  # Tooltip edge outside the slot, never an active-set landmark.
        if self.fault == 'wrong_hover' or (self.fault == 'wrong_return_hover' and self.copies):
            patch[8:25, 8:25] = (170, 20, 25)
        try:
            return super().capture(**kwargs)
        finally:
            patch[:] = old
            rim[:] = old_rim

    def hotkey(self, *keys):
        super().hotkey(*keys)
        if self.fault == 'wrong_source_text':
            self.copy = ITEM + '\nChanged'
        if self.fault == 'changed_source_on_return':
            view(self.pixels, self.source)[8:25, 8:25] = 13


@pytest.mark.parametrize("direction", ["source", "destination"])
@pytest.mark.parametrize("change", ["none", "vanish_after_observe", "replacement_at_press",
                                    "preview_redraw", "preview_replacement", "final_replacement"])
def test_calibrated_left_ring_preserves_complete_right_witness(direction, change, tmp_path, monkeypatch):
    from winact_mcp.state.recovery_journal import RecoveryJournal
    from winact_mcp.state.uia_refs import WindowIdentity

    companion = rect(100, 190, 36, 38)

    class Rings(Equipment):
        def capture(self, **kwargs):
            if (direction == "destination" and self.held and self.cursor == center(self.dest)
                    and change in ("preview_redraw", "preview_replacement")):
                first = strips[0].crop(self.pixels)
                right = strips[-1].crop(self.pixels)
                old_first, old_right = first.copy(), right.copy()
                first[:] = (14, 61, 9)
                right[:] = green_right
                if change == "preview_replacement":
                    right[5, 7, 0] ^= 1
                try:
                    return super().capture(**kwargs)
                finally:
                    first[:], right[:] = old_first, old_right
            return super().capture(**kwargs)

        def click(self, *args, **kwargs):
            super().click(*args, **kwargs)
            if change == "final_replacement" and not self.held:
                view(self.pixels, companion)[0, 0, 0] ^= 1

        def hotkey(self, *keys):
            super().hotkey(*keys)
            expected_copies = 1 if direction == "source" else 2
            if (change == "replacement_at_press" and self.cursor == center(self.source)
                    and self.copies.count(self.cursor) == expected_copies):
                # Same calibrated interior, changed outer pixel: a digest-only check misses it.
                view(self.pixels, companion)[0, 0, 0] = 99

    d = Rings((32, 32), "")
    d.lease = control_state.ControlLeaseManager(
        journal=RecoveryJournal(tmp_path / "pending", lambda p: p, lambda p: p),
    )
    d.extra_backends.update(
        recovery_window_identity=lambda hwnd: WindowIdentity(hwnd, 51, 100),
        region_ocr=lambda *_a, **_k: {"available": True, "text": "TestHero", "confidence": 1.0},
    )
    view(d.pixels, companion)[:] = (124, 117, 61)
    monkeypatch.setitem(equipment_templates._NONWEAPON_SLOTS, "ring_left", (-350, 10, 38, 36))
    monkeypatch.setitem(equipment_templates._NONWEAPON_SLOTS, "ring_right", (-290, 120, 38, 36))
    monkeypatch.setattr(equipment_templates, "_RIGHT_RING_RENDERED",
                        equipment_templates._interior_digest(view(d.pixels, companion)))
    fixture_empty = np.full((38, 36, 3), (5, 12, 31), dtype=np.uint8)
    monkeypatch.setattr(equipment_templates, "_LEFT_RING_EMPTY", equipment_templates._interior_digest(fixture_empty))
    if direction == "destination":
        d.source, d.dest = d.dest, d.source
        view(d.pixels, d.dest)[:] = fixture_empty
        d.put(d.source)
    equipment = frames.Rectangle(**(d.dest if direction == "destination" else d.source))
    rim = equipment_motion._outside(frames.Rectangle(left=equipment.left - 2, top=equipment.top - 2,
                                                      width=equipment.width + 4, height=equipment.height + 4),
                                    equipment)
    strips = (*rim, frames.Rectangle(**companion))
    green_right = view(d.pixels, companion).copy()
    green_right[2:-2, 2:-2] = (40, 154, 27)
    green = d.pixels.copy()
    strips[0].crop(green)[:] = (14, 61, 9)
    strips[-1].crop(green)[:] = green_right
    for name, pixels in (("_LEFT_RING_PREVIEW", d.pixels), ("_LEFT_RING_PREVIEW_GREEN", green)):
        monkeypatch.setattr(equipment_templates, name, tuple(sha256(box.crop(pixels).tobytes()).hexdigest()
                                                             for box in strips))

    async def scenario(observe, call):
        await d.acquire(call)
        frame = (await observe())["frame_id"]
        if change == "vanish_after_observe":
            view(d.pixels, companion)[:] = 0
        result, _ = await call(
            "move_verified", frame_id=frame, mode="poe2", equipment_endpoint=direction,
            expected_fingerprint=sha256(ITEM.encode()).hexdigest(),
            equipment_motion={**d.motion(), "visual_policy": "tolerant", "recovery_identity": {
                "character": "TestHero", "region": rect(685, 30, 75, 20),
            }}, **{**d.args(), "timeout_ms": 750},
        )
        if change == "final_replacement":
            assert result["error"] == "equipment_ring_render_witness_changed", result
            assert result["data"]["placement_input_sent"] and len(d.clicks) == 2
            assert d.lease.recovery_pending()
        elif change == "preview_replacement" and direction == "destination":
            assert result["error"] == "equipment_ring_render_witness_changed", result
            assert not result["data"]["placement_input_sent"] and len(d.clicks) == 1
            assert d.lease.recovery_pending()
        elif change in ("vanish_after_observe", "replacement_at_press"):
            assert result["error"] == "equipment_ring_render_witness_changed", result
            assert not d.clicks and not result["data"]["input_sent"]
            assert not d.lease.recovery_pending()
        else:
            assert result["status"] == "ok" and result["data"]["destination_confirmed"], result
            assert len(d.clicks) == 2 and not d.lease.recovery_pending()

    run(d, scenario, "poe2")


@pytest.mark.parametrize("probe_conflict", ["destination", "halo", "other_probe", "missing_vacancy"])
def test_durable_move_requires_two_separate_post_placement_probes(probe_conflict, tmp_path):
    from winact_mcp.state.recovery_journal import RecoveryJournal

    d = Equipment((32, 32), "")
    d.lease = control_state.ControlLeaseManager(
        journal=RecoveryJournal(tmp_path / "pending", lambda p: p, lambda p: p),
    )
    if probe_conflict == "destination":
        d.a = d.dest
    elif probe_conflict == "halo":
        d.a = {**d.dest, "left": d.dest["left"] + d.dest["width"]}
    elif probe_conflict == "other_probe":
        d.a = {**d.b, "left": d.b["left"] - 16}

    async def scenario(observe, call):
        await d.acquire(call)
        result, _ = await call(
            "move_verified", frame_id=(await observe())["frame_id"], mode="poe2", equipment_endpoint="source",
            expected_fingerprint=sha256(ITEM.encode()).hexdigest(),
            equipment_motion={**d.motion(), "recovery_identity": {
                "character": "TestHero", "region": rect(685, 30, 75, 20),
            }}, **d.args(),
        )
        error = ("equipment_durable_source_vacancy_reference_missing" if probe_conflict == "missing_vacancy"
                 else "equipment_durable_confirmation_needs_two_independent_probes")
        assert result["error"] == error
        assert not result["data"]["input_sent"] and not d.clicks and not d.copies
        assert not d.lease.recovery_pending()

    run(d, scenario, "poe2")


@pytest.mark.parametrize("case,error", [
    ("live", None), ("restart", None), ("restart_unknown", None), ("substitute", "equipment_description_mismatch"),
    ("false_empty", "equipment_source_still_has_item"), ("process", "equipment_recovery_process_changed"),
    ("character", "equipment_recovery_character_unverified"),
])
def test_owner_confirmation_without_redelivery(case, error, tmp_path, monkeypatch):
    from winact_mcp.state.recovery_journal import RecoveryJournal
    from winact_mcp.state.uia_refs import WindowIdentity

    class DesktopAfterPartial(Equipment):
        def click(self, x, y, **kwargs):
            super().click(x, y, **kwargs)
            if self.cursor == center(self.source):
                # Temporary source backing while the item follows the cursor.
                view(self.pixels, self.source)[:] = (25, 35, 45)
            else:
                view(self.pixels, self.source)[:] = (5, 12, 31)
                if case == "restart_unknown":
                    raise RuntimeError("unknown delivery")
                if case != "live":
                    raise ActionDeliveryError("INPUT_PARTIAL", requested=2, inserted=1, stage="click")

        def hotkey(self, *keys):
            if self.cursor == center(self.source) and len(self.clicks) == 2 and case != "false_empty":
                self.copies.append(self.cursor)
                self.copy = None
                Desktop.hotkey(self, *keys)
            else:
                super().hotkey(*keys)

    d = DesktopAfterPartial((32, 32), "")
    monkeypatch.setattr(equipment_motion, "empty_equipment_reference",
                        lambda box, *_: box.model_dump() == d.source)
    journal = RecoveryJournal(tmp_path / "pending", lambda p: p, lambda p: p)
    d.lease = control_state.ControlLeaseManager(journal=journal)
    created = 100
    character = "TestHero"
    d.extra_backends.update(
        recovery_window_identity=lambda hwnd: WindowIdentity(hwnd, 51, created),
        region_ocr=lambda *_a, **_k: {"available": True, "text": character, "confidence": 1.0},
    )
    operation_id = ""
    common = {**d.args(), "timeout_ms": 750}

    async def confirm(observe, call, expected):
        outcome, _ = await call("move_verified", mode="recover_pending", recovery_operation_id=operation_id,
                                recovery_action="confirm_destination", frame_id=(await observe())["frame_id"], **common)
        assert outcome.get("error") == expected, outcome
        assert not outcome["data"]["input_sent"] and len(d.clicks) == 2
        assert d.lease.recovery_pending() == (expected is not None)
        if expected is None:
            assert outcome["data"]["placement_evidence"]["clean_probe_samples"] == 2
            assert outcome["data"]["destination_confirmed"] and outcome["data"]["cursor_verified"]
            assert journal.load() is None

    async def first(observe, call):
        nonlocal operation_id
        await d.acquire(call)
        result, _ = await call("move_verified", frame_id=(await observe())["frame_id"], mode="poe2",
                               equipment_endpoint="source", expected_fingerprint=sha256(ITEM.encode()).hexdigest(),
                               equipment_motion={**d.motion(), "recovery_identity": {
                                   "character": "TestHero", "region": rect(685, 30, 75, 20),
                               }}, **common)
        assert len(d.clicks) == 2 and d.lease.recovery_pending(), result
        operation_id = result["data"]["recovery_operation_id"]
        entry = journal.load()
        assert entry is not None and entry.equipment_confirmation is not None
        assert d.token not in journal.path.read_text()
        if case == "live":
            assert result["data"]["placement_reason"] == "source_background_changed"
            await confirm(observe, call, None)
        elif case == "restart_unknown":
            assert result["data"]["placement_input_sent"] is None
        else:
            assert result["data"]["placement_input_sent"] is True

    run(d, first, "poe2")
    if case == "live":
        return
    prior = d.token
    d.lease = control_state.ControlLeaseManager(journal=journal)
    if case == "substitute":
        d.fault = "wrong_copy"  # Identical item art, different full description.
    if case == "process":
        created += 1  # HWND and PID unchanged, process creation identity differs.
    if case == "character":
        character = "Other"

    async def restored(observe, call):
        foreign, _ = await call("control_lease_acquire", recovery_token="a" * 32)
        assert "lease" not in foreign["data"]
        grant, _ = await call("control_lease_acquire", recovery_token=prior)
        d.token = grant["data"]["lease"]["token"]
        for action in ("destination", "return_source"):
            refused, _ = await call("move_verified", mode="recover_pending", recovery_operation_id=operation_id,
                                    recovery_action=action, frame_id=(await observe())["frame_id"], **common)
            assert refused["error"] == "equipment_recovery_confirmation_only"
            assert len(d.clicks) == 2
        await confirm(observe, call, error)
        if case == "process":  # Simulates an owner attestation after manual resolution.
            ack = dict(acknowledge_manual_recovery=True, recovery_operation_id=operation_id)
            blocked, _ = await call("control_lease_release", token=d.token, **ack)
            assert blocked["data"]["status"] == "not_acknowledged"
            released, _ = await call("control_lease_release", token=d.token)
            assert released["data"]["status"] == "released"
            rejected, _ = await call("control_lease_release", token=prior, **ack)
            assert rejected["data"]["status"] == "not_acknowledged"
            cleared, _ = await call("control_lease_release", token=d.token, **ack)
            assert cleared["data"]["status"] == "manual_recovery_acknowledged"
            assert len(d.clicks) == 2 and not d.lease.recovery_pending() and journal.load() is None
            assert not d.lease.validate(token=d.token)["ok"]

    run(d, restored, "poe2")


@pytest.mark.parametrize('fault,verify_source,code,clicks,copies', [
    ('', True, None, 0, 1), ('', False, None, 2, 2),
    ('wrong_hover', False, 'equipment_item_hover_unverified', 0, 0),
    ('wrong_source_text', True, 'equipment_description_mismatch', 0, 1),
    ('changed_source_on_return', False, 'guard_changed', 0, 1),
    ('wrong_return_hover', False, 'guard_changed', 0, 1),
    ('wrong_copy', False, 'equipment_description_mismatch', 2, 2),
])
def test_tinted_copy_needs_clean_return_and_full_fingerprint(fault, verify_source, code, clicks, copies):
    d = TintedEquipment((64, 128), fault)
    before = view(d.pixels, d.source).copy()

    async def scenario(observe, call):
        await d.acquire(call)
        frame = (await observe())['frame_id']
        args = dict(mode='poe2', frame_id=frame, equipment_endpoint='source',
                    expected_fingerprint=sha256(ITEM.encode()).hexdigest(), **d.args())
        result, _ = await call('move_verified', equipment_motion={
            **d.motion(), 'verify_source_read': verify_source}, **args)
        assert result.get('error') == code, result
        assert len(d.clicks) == clicks and len(d.copies) == copies
        if code is None:
            assert result['data']['cursor_state'] == 'empty'
            assert d.cursor == center(d.a)
            if verify_source:
                assert result['data']['source_read_verified'] and not result['data']['input_sent']
                assert not result['data']['effect_verified'] and np.array_equal(before, view(d.pixels, d.source))
            else:
                assert result['data']['effect_verified'] and result['data']['destination_confirmed']
        else:
            assert not result['data']['effect_verified'] and 'continuation_id' not in result['data']
            assert d.lease.recovery_pending() is (clicks == 2)
        replay, _ = await call('move_verified', equipment_motion=d.motion(), **args)
        assert replay['error'] == 'stale_frame' and len(d.clicks) == clicks

    run(d, scenario, 'poe2')


@pytest.mark.parametrize('size', [(64, 128), (32, 96), (32, 32), (64, 32), (64, 64)],
                         ids=['bow', 'dagger', 'ring', 'belt', 'helmet'])
def test_move_between_different_equipment_and_backpack_footprints(size):
    d = Equipment(size, '')
    if size == (64, 32):
        # The two samples share one column but must witness travel between
        # two different pointer positions.
        d.b = d.b | {"left": d.a["left"] + 32}

    async def scenario(observe, call):
        await d.acquire(call)
        digest = sha256(ITEM.encode()).hexdigest()
        first = (await observe())['frame_id']
        result, _ = await call('move_verified', frame_id=first, mode='poe2', equipment_endpoint='source',
                               equipment_motion=d.motion(), expected_fingerprint=digest, **d.args())
        assert result['status'] == 'ok', result
        data = result['data']
        assert data['original_left_source'] is True and 'source_cleared' not in data
        assert data['effect_verified'] and data['destination_confirmed'] and data['cursor_state'] == 'empty'
        assert d.copies == [center(d.source), center(d.dest)]
        assert d.clicks == [('click', center(d.source)), ('click', center(d.dest))]
        assert not d.lease.recovery_pending()
        vacancy = data['vacated_frame_id']
        d.source, d.dest = d.dest, d.source
        second = (await observe())['frame_id']
        result, _ = await call('move_verified', frame_id=second, mode='poe2', equipment_endpoint='destination',
                               equipment_motion={**d.motion(), 'vacated_frame_id': vacancy},
                               expected_fingerprint=digest, **d.args())
        assert result['status'] == 'ok', result
        assert d.clicks[-2:] == [('click', center(d.source)), ('click', center(d.dest))]
        assert len(d.clicks) == 4 and not d.lease.recovery_pending()

    run(d, scenario, 'poe2')


def test_native_wide_belt_round_trip_keeps_clicks_bound_to_motion(monkeypatch):
    """Model both deliveries at native dimensions, not the desktop backend."""
    class NativeBelt(Equipment):
        def capture(self, **kwargs):
            nominal = next((box for box in (self.a, self.b, self.dest) if self.cursor == center(box)), None)
            if not self.held or nominal is None:
                return super().capture(**kwargs)
            w, h = nominal["width"], nominal["height"]
            native = equipment_motion._wide_slot_core(self.art, w, h)
            if native is None:
                return super().capture(**kwargs)
            core, x, y = native
            ch, cw = core.shape[:2]
            slot = view(self.pixels, nominal)
            saved = slot.copy()
            try:
                slot[y-1:y-1+ch, x-1:x-1+cw] = core
                return Desktop.capture(self, **kwargs)
            finally:
                slot[:] = saved

        def motion(self):
            return {**super().motion(), "visual_policy": "tolerant", "columns": list(range(390, 1231, 70)),
                    "rows": [70, 141, 212, 282, 352, 422]}

    d = NativeBelt((64, 32), "")
    d.pixels = np.zeros((440, 1250, 3), dtype=np.uint8)
    d.window["rect"] = rect(-40, 0, 1250, 440)
    d.pixels[30:53, 90:170] = 22
    d.pixels[30:53, 280:360] = 53
    d.source, d.dest = rect(40, 80, 142, 77), rect(390, 70, 140, 71)
    d.a, d.b = rect(600, 70, 140, 71), rect(880, 70, 140, 71)
    d.reference = rect(1160, 282, 70, 70)
    monkeypatch.setattr(equipment_motion, "empty_backpack_cell", lambda p: (
        all(70 <= side <= 71 for side in p.shape[:2]) and not p[1:-1, 1:-1].any()
    ))
    d.art = np.random.default_rng(234).integers(50, 225, size=(77, 142, 3), dtype=np.uint8)
    d.put(d.source)

    async def scenario(observe, call):
        await d.acquire(call)
        for endpoint in ("source", "destination"):
            result, _ = await call(
                "move_verified", frame_id=(await observe())["frame_id"], mode="poe2",
                equipment_endpoint=endpoint, equipment_motion=d.motion(),
                expected_fingerprint=sha256(ITEM.encode()).hexdigest(), **d.args(),
            )
            assert result["status"] == "ok" and result["data"]["destination_confirmed"], result
            assert result["data"]["placement_art_offset"] == [-1, -1]
            assert d.clicks[-2:] == [("click", center(d.source)), ("click", center(d.dest))]
            assert not d.lease.recovery_pending()
            d.source, d.dest = d.dest, d.source
            d.art = view(d.pixels, d.source).copy()
        assert len(d.clicks) == 4

    run(d, scenario, "poe2")


@pytest.mark.parametrize(('fault', 'code', 'clicks'), [
    ('hidden', 'equipment_motion_unverified', 1), ('stationary', 'equipment_motion_unverified', 1),
    ('source_remains', 'equipment_motion_unverified', 1), ('wrong_sprite', 'equipment_motion_unverified', 1),
    ('occluded', 'occluded', 0), ('wrong_copy', 'equipment_description_mismatch', 2),
    ('occupied', 'equipment_grid_not_proved_empty', 0), ('tint_only', 'equipment_motion_unverified', 1),
    ('placement_guard', 'guard_changed', 1),
])
def test_unproved_motion_never_authorizes_placement(fault, code, clicks, monkeypatch):
    d = Equipment((64, 32), fault)
    if fault == 'placement_guard':
        validate = EquipmentTransfer.validate_press

        def change_before_press(move, frame, target):
            if target == center(d.dest) and d.fault == 'placement_guard':
                view(d.pixels, d.guard)[:] = 20
            return validate(move, frame, target)

        monkeypatch.setattr(EquipmentTransfer, 'validate_press', change_before_press)
    if fault == 'occupied':
        d.put(d.dest)

    async def scenario(observe, call):
        await d.acquire(call)
        action = (await observe(guard_regions=[d.guard] if fault == 'hidden' else None))['frame_id']
        result, _ = await call('move_verified', frame_id=action, mode='poe2', equipment_endpoint='source',
                               equipment_motion=d.motion(), expected_fingerprint=sha256(ITEM.encode()).hexdigest(),
                               **d.args())
        assert result['error'] == code, result
        recovered = result['data'].get('continuation_id')
        assert len(d.clicks) == clicks and not result['data']['effect_verified']
        assert 'vacated_frame_id' not in result['data']
        assert (recovered is not None) == (clicks == 1)
        if fault == 'placement_guard':
            assert result['data']['input_sent'] is True and result['data']['cursor_state'] == 'unknown'
            assert result['data']['transfer_stage'] == 'placement' and d.lease.recovery_pending()
            view(d.pixels, d.guard)[:] = 0
            d.fault = ''
            repaired, _ = await call('move_verified', frame_id=recovered, mode='recover', **d.args())
            assert repaired['status'] == 'ok' and repaired['data']['resumed'] and len(d.clicks) == 2, repaired
        if fault in {'hidden', 'stationary'}:
            if fault == 'hidden':
                for timeout in (-1, 5001):
                    bad_timeout, _ = await call('move_verified', frame_id=recovered, mode='recover',
                                                **{**d.args(), 'timeout_ms': timeout})
                    assert bad_timeout['error'] == 'invalid_timeout' and not bad_timeout['data']['input_sent']
                d.inputs.key_down('shift', 'test')
                blocked, _ = await call('move_verified', frame_id=recovered, mode='recover', **d.args())
                assert blocked['error'] == 'held_input' and not blocked['data']['input_sent']
                d.inputs.key_up('shift', 'test')
                view(d.pixels, d.guard)[:] = 20
                changed, _ = await call('move_verified', frame_id=recovered, mode='recover', **d.args())
                assert changed['error'] == 'guard_changed' and not changed['data']['input_sent']
                assert changed['data']['guard_check']['source'] == 'explicit_landmark'
                assert len(d.clicks) == 1
                view(d.pixels, d.guard)[:] = 0
            bad, _ = await call('move_verified', frame_id=recovered, mode='recover',
                                **{**d.args(), 'destination': d.b})
            assert bad['error'] == 'invalid_continuation' and len(d.clicks) == 1
            evidence, _ = await call('cursor_state', frame_id=recovered, control_lease_token=d.token)
            assert evidence['data']['holding_item'] is None and not evidence['data']['transfer_authorized']
            d.fault = ''
            replies = await asyncio.gather(
                call('move_verified', frame_id=recovered, mode='recover', **d.args()),
                call('move_verified', frame_id=recovered, mode='recover', **d.args()),
            )
            results = [result for result, _ in replies]
            success, = (result for result in results if result['status'] == 'ok')
            assert success['data']['resumed'], success
            assert [result['error'] for result in results if result is not success] == ['stale_frame']
            assert d.clicks == [('click', center(d.source)), ('click', center(d.dest))]

    run(d, scenario, 'poe2')


@pytest.mark.parametrize("case", [
    "transient", "expired", "release", "already_placed", "ambiguous_placed", "ambiguous_held",
    "occupied", "wrong_character", "wrong_sprite", "return_source", "bad_geometry", "old_continuation",
    "lost_reacquire", "old_unknown", "russian", "russian_wrong_text",
])
def test_equipment_recovery_fresh_lease_and_frame(case, monkeypatch):
    elapsed = [0.0]
    clock = SimpleNamespace(monotonic=lambda: time.monotonic() + elapsed[0])
    monkeypatch.setattr(frames, "time", clock)
    monkeypatch.setattr(frame_target, "time", clock)
    monkeypatch.setattr(equipment_motion, "time", clock)

    class RecoveryDesktop(Equipment):
        def capture(self, **kwargs):
            if self.held and case == "transient" and self.transient_frames < 2:
                self.transient_frames += 1
                guard = view(self.pixels, self.guard)
                old = guard.copy()
                guard[:] = 29
                try:
                    return super().capture(**kwargs)
                finally:
                    guard[:] = old
            if self.held and self.allow_return and self.cursor in (center(self.source), center(self.dest)):
                target = self.source if self.cursor == center(self.source) else self.dest
                box = view(self.pixels, target)
                old = box.copy()
                self.put(target)
                if target == self.dest:
                    # Preserve artwork but report rejected placement on the slot rim.
                    box[:3] = (180, 0, 0)
                    box[-3:] = (180, 0, 0)
                    box[:, :3] = (180, 0, 0)
                    box[:, -3:] = (180, 0, 0)
                try:
                    return Desktop.capture(self, **kwargs)
                finally:
                    box[:] = old
            return super().capture(**kwargs)

        def click(self, x, y, **kwargs):
            if self.allow_return and self.held and self.cursor == center(self.source):
                self.events.append(('click', self.cursor))
                self.held = False
                self.put(self.source)
                return
            if self.cursor == center(self.dest) and case in ("ambiguous_held", "old_continuation", "old_unknown"):
                self.events.append(('click', self.cursor))
                if case == "old_unknown":
                    raise RuntimeError("backend disconnected after dispatch")
                raise ActionDeliveryError("INPUT_PARTIAL", requested=2, inserted=1, stage="click")
            super().click(x, y, **kwargs)
            if self.cursor == center(self.dest) and case == "ambiguous_placed":
                raise ActionDeliveryError("INPUT_PARTIAL", requested=2, inserted=1, stage="click")

    d = RecoveryDesktop((32, 32), '' if case.startswith('ambiguous') or case == 'transient' else 'hidden')
    d.transient_frames, d.allow_return = 0, False
    d.lease._clock = clock.monotonic
    label = rect(685, 30, 75, 20)
    view(d.pixels, label)[:] = 84
    character = 'ТестовыйГерой' if case.startswith('russian') else 'TestHero'

    def ocr(pixels, *, language, kind):
        assert language == ('ru' if case.startswith('russian') else 'en') and kind == 'text'
        return {'available': True, 'backend': 'fake-character-label',
                'text': 'Другой' if case == 'russian_wrong_text' else character, 'confidence': 1.0}

    d.extra_backends['region_ocr'] = ocr

    async def scenario(observe, call):
        await d.acquire(call)
        old = d.token
        fid = (await observe(guard_regions=[d.guard]))['frame_id']
        args = {**d.args(), 'timeout_ms': 750}
        result, _ = await call('move_verified', frame_id=fid, mode='poe2', **args, equipment_endpoint='source',
                               equipment_motion={**d.motion(), 'visual_policy':'tolerant',
                                                 'recovery_identity':{'character':character,'region':label}},
                               expected_fingerprint=sha256(ITEM.encode()).hexdigest())
        if case == 'russian_wrong_text':
            assert result['error'] == 'equipment_recovery_character_unverified'
            assert not d.clicks and not d.lease.recovery_pending()
            return
        if case == 'transient':
            assert result['status'] == 'ok' and d.transient_frames == 2
            assert d.clicks == [('click', center(d.source)), ('click', center(d.dest))]
            return
        assert result['status'] == 'error' and d.lease.recovery_pending(), result
        operation = result['data']['recovery_operation_id']
        continuation = result['data'].get('continuation_id')
        old_capture = (await observe(guard_regions=[d.guard]))['frame_id']
        if case == "release":
            released, _ = await call('control_lease_release', token=old)
            assert released['data']['status'] == 'released'
        elif not case.startswith('old_'):
            elapsed[0] += 400
        d.fault = ''
        if case == 'already_placed':
            d.held = False
            d.put(d.dest)
        elif case == 'occupied':
            view(d.pixels, d.dest)[:] = (179, 11, 48)
        elif case == 'wrong_character':
            view(d.pixels, label)[:] = 184
        elif case == 'wrong_sprite':
            d.fault = 'wrong_sprite'
        elif case == 'return_source':
            d.allow_return = True
        forbidden, _ = await call('control_lease_acquire', recovery_token='other-owner')
        assert forbidden['data']['reason'] == 'equipment_recovery_unavailable'
        grant, _ = await call('control_lease_acquire', recovery_token=old, ttl_ms=1000)
        assert grant['data']['recovery_operation_id'] == operation
        issued = grant['data']['lease']
        again, _ = await call('control_lease_acquire', recovery_token=old, ttl_ms=1000)
        assert again['data']['lease'] == issued and again['data']['recovery_operation_id'] == operation
        if case == 'lost_reacquire':
            elapsed[0] += 2
            renewed, _ = await call('control_lease_acquire', recovery_token=old)
            assert renewed['data']['recovery_operation_id'] == operation
            assert issued['token'] != renewed['data']['lease']['token']
            issued = renewed['data']['lease']
        d.token = issued['token']
        assert (d.token == old) == case.startswith('old_') and d.lease.recovery_pending()
        if not case.startswith('old_'):
            stale, _ = await call('move_verified', frame_id=continuation or old_capture, mode='recover', **args)
            assert stale['error'] in ('stale_frame', 'control_lease_required')
            rejected, _ = await call('move_verified', control_lease_token=old,
                                     frame_id=(await observe(guard_regions=[d.guard]))['frame_id'],
                                     mode='recover_pending', recovery_operation_id=operation, **args)
            assert rejected['error'] == 'control_lease_required'
        params = dict(args, mode='recover_pending', recovery_operation_id=operation)
        if case == 'return_source':
            params['recovery_action'] = 'return_source'
        if case == 'bad_geometry':
            params['destination'] = d.b
        current = (await observe(guard_regions=[d.guard]))['frame_id']
        before = tuple(d.clicks)
        replies = await asyncio.gather(*(call('move_verified', frame_id=current, **params) for _ in range(2)))
        results = [row for row, _ in replies]
        assert 'stale_frame' in [row.get('error') for row in results]
        actual, = [row for row in results if row.get('error') != 'stale_frame']
        if case.startswith('old_'):
            assert actual['status'] == 'error'
            assert actual['data']['input_sent'] is (None if case == 'old_unknown' else True)
            assert 'continuation_id' not in actual['data']
            clicks = tuple(d.clicks)
            legacy, _ = await call('move_verified', frame_id=continuation, mode='recover', **args)
            assert legacy['error'] == 'equipment_placement_unverified' and not legacy['data']['input_sent']
            assert tuple(d.clicks) == clicks and d.lease.recovery_pending()
            return
        failures = {'occupied':'equipment_destination_not_proved_empty',
                    'wrong_character':'equipment_recovery_character_changed',
                    'wrong_sprite':'equipment_motion_unverified',
                    'ambiguous_held':'equipment_placement_unverified',
                    'bad_geometry':'equipment_recovery_unavailable'}
        if case in failures:
            assert actual.get('error') == failures[case], actual
            assert tuple(d.clicks) == before and d.lease.recovery_pending()
        else:
            assert actual['status'] == 'ok' and actual['data']['cursor_verified'], actual
            if case == 'return_source':
                assert actual['data']['returned_to_source'] and d.clicks[-1] == ('click', center(d.source))
            elif case in ('already_placed', 'ambiguous_placed'):
                assert tuple(d.clicks) == before and not actual['data']['input_sent']
                assert actual['data']['already_completed'] is True
            else:
                assert d.clicks == [('click', center(d.source)), ('click', center(d.dest))]
            assert not d.lease.recovery_pending()

    run(d, scenario, 'poe2')


@pytest.mark.parametrize("fault,code", [
    ("", None), ("source_remains", "equipment_motion_unverified"),
    ("marker", "guard_changed"), ("rim", "guard_changed"),
    ("after_place", "equipment_weapon_set_not_restored"),
])
def test_weapon_placement_feedback_does_not_replace_set_or_motion_evidence(fault, code):
    class WeaponPlacement(Equipment):
        def capture(self, **kwargs):
            if not self.held and not (fault == "after_place" and len(self.clicks) == 2):
                return super().capture(**kwargs)
            left = self.pixels[30:53, 90:170]
            right = self.pixels[30:53, 280:360]
            rim = self.pixels[78:80, 38:78]
            saved = [patch.copy() for patch in (left, right, rim)]
            left[6:, :, 1] += 28
            right[6:, :, 1] += 35
            rim[..., 1] += 24
            if fault == "marker":
                left[2, 19] = 155
            if fault == "rim":
                rim[0, 0] = (90, 90, 90)
            try:
                return super().capture(**kwargs)
            finally:
                for patch, before in zip((left, right, rim), saved, strict=True):
                    patch[:] = before

    d = WeaponPlacement((32, 32), fault)

    async def scenario(observe, call):
        await d.acquire(call)
        result, _ = await call("move_verified", frame_id=(await observe())["frame_id"], mode="poe2",
                               equipment_endpoint="source", equipment_motion={**d.motion(), 'visual_policy': 'tolerant'},
                               expected_fingerprint=sha256(ITEM.encode()).hexdigest(), **d.args())
        assert result.get("error") == code, result
        assert len(d.clicks) == (2 if code is None or fault == "after_place" else 1)
        if fault in ("marker", "rim"):
            guard_check = result['data']['guard_check']
            category, left = ('equipment_weapon_set', 90) if fault == 'marker' else ('equipment_rim', 38)
            assert guard_check['source'] == category and guard_check['region']['left'] == left
            evidence, content = await call('cursor_state', frame_id=result['data']['continuation_id'],
                                           control_lease_token=d.token)
            assert guard_check['diff_thumbnail']['kind'] == 'changed_pixel_mask'
            assert evidence['data']['guard_check'] == {
                k: v for k, v in guard_check.items() if k not in ('stage', 'diff_thumbnail')
            }
            assert d.lease.recovery_pending()
            assert not any(block.type == 'image' for block in content)
        elif fault == "source_remains":
            assert not result['data']['effect_verified'] and d.lease.recovery_pending()
        elif fault == "after_place":
            assert 'continuation_id' not in result['data'] and d.lease.recovery_pending()
        else:
            assert result['data']['cursor_state'] == 'empty' and not d.lease.recovery_pending()

    run(d, scenario, 'poe2')


@pytest.mark.parametrize('offset', [
    0, 4, 15, 'unrelated_drop_offset', 'changed_drop_offset', 'foreign', 'late_foreign', 'late_set',
    'late_tooltip', 'rim_stuck', 'strict',
    'verify', 'wrong_repeat', 'wrong_art', 'foreign_clip',
    'first_hover_guard', 'first_hover_probe', 'first_hover_focus', 'partial', 'unknown_delivery',
    'off_socket', 'outside_art', 'tint_during_copy', 'replacement_during_copy',
    'probe_rim', 'placement_rim', 'probe_rim_set', 'partial_pickup_rim', 'cancel_validate',
    'edge', 'edge_deep', 'edge_strong', 'edge_faint_item', 'edge_foreign', 'edge_offset',
    'edge_before_press', 'edge_after_click', 'disjoint',
])
def test_dagger_art_in_larger_weapon_slot_and_transient_probe_occlusion(offset, monkeypatch):
    class Dagger(Equipment):
        def capture(self, **kwargs):
            if not self.held:
                if self.offset == 'edge_after_click' and len(self.clicks) == 2:
                    strip = self.edge_strip(0)
                    old = strip.copy()
                    strip[:] = 12
                    try:
                        return super().capture(**kwargs)
                    finally:
                        strip[:] = old
                if self.cursor == self.source_screen:
                    self.rim_active = True
                elif self.offset != 'rim_stuck' or not self.rim_active:
                    return super().capture(**kwargs)
                rim = self.pixels[214:216, 38:110]
                slot, art = view(self.pixels, self.dest), view(self.pixels, self.source)
                guard, probe = view(self.pixels, self.guard), view(self.pixels, self.a)
                saved = (rim.copy(), slot.copy(), art.copy(), guard.copy(), probe.copy())
                rim[:] = (73, 48, 22)
                slot[24:110, 2:-2] = (38, 28, 20)
                if self.offset != 'tint_during_copy' or not self.copies:
                    art[:] = art.astype(np.int16) + (0, 26, -26)
                if self.offset == 'wrong_art' or (self.offset == 'replacement_during_copy' and self.copies):
                    art[7:19, 8:22] = (171, 26, 20)
                if self.offset in ('first_hover_guard', 'first_hover_probe'):
                    guard[:] = 37
                if self.offset == 'first_hover_probe':
                    probe[:] = 23
                try:
                    return super().capture(**kwargs)
                finally:
                    rim[:], slot[:], art[:], guard[:], probe[:] = saved
            slot = view(self.pixels, self.dest)
            original = slot.copy()
            slot[..., 1] += 30
            if self.offset == 'foreign':
                slot[10:40, 10:20] = (85, 102, 120)
            rims = [self.pixels[78:80, 38:110], self.pixels[214:216, 38:110]]
            saved_rims = [rim.copy() for rim in rims]
            selector = self.pixels[30:53, 280:360]
            saved_selector = selector.copy()
            for rim in rims:
                rim[..., 1] += 18
            if (self.offset in ('probe_rim', 'probe_rim_set', 'partial_pickup_rim') and self.cursor != center(self.dest)
                    or self.offset == 'placement_rim' and self.cursor == center(self.dest)):
                rims[1][:] = (73, 48, 22)
            if self.offset == 'probe_rim_set':
                selector[:] = (189, 35, 62)
            if self.offset == 'late_tooltip' and getattr(self, 'placement_tooltip_reads', 0):
                self.placement_tooltip_reads -= 1
                selector[:] = 4  # Only the first final-placement capture is covered.
            edge = None
            if isinstance(self.offset, str) and self.offset.startswith('edge') and self.cursor == center(self.a):
                edge = self.edge_strip(1 if self.offset == 'edge_deep' else 0)
            elif self.offset == 'edge_before_press' and self.cursor == center(self.dest):
                edge = self.edge_strip(0)
            old_edge = edge.copy() if edge is not None else None
            try:
                if edge is not None:
                    if self.offset == 'edge_faint_item':
                        edge[:, 9:13] = (10, 12, 7)
                    else:
                        edge[:] = 20 if self.offset == 'edge_strong' else 12
                if self.cursor == center(self.a):
                    self.sampled_first += 1
                    if self.sampled_first <= 2:
                        # The first pointer-only witness has not settled yet.
                        return Desktop.capture(self, **kwargs)
                if self.cursor == center(self.b) and self.offset in ('edge_foreign', 'edge_offset'):
                    art = self.b if self.offset == 'edge_foreign' else self.b | {'left': self.b['left'] + 5}
                    saved = view(self.pixels, art).copy()
                    self.put(art, different=self.offset == 'edge_foreign')
                    try:
                        return Desktop.capture(self, **kwargs)
                    finally:
                        view(self.pixels, art)[:] = saved
                if self.offset == 4 and self.cursor in (center(self.a), center(self.b)):
                    probe = self.a if self.cursor == center(self.a) else self.b
                    art = probe | {'left': probe['left'] + 4}
                    patch = view(self.pixels, art)
                    saved = patch.copy()
                    self.put(art)
                    try:
                        return Desktop.capture(self, **kwargs)
                    finally:
                        patch[:] = saved
                if self.cursor == center(self.dest):
                    shift = 4 if self.offset == 'unrelated_drop_offset' else self.offset if isinstance(self.offset, int) else 0
                    self.put(self.destination_art | {'left': self.destination_art['left'] + shift})
                    return Desktop.capture(self, **kwargs)
                return super().capture(**kwargs)
            finally:
                slot[:] = original
                for rim, saved in zip(rims, saved_rims, strict=True):
                    rim[:] = saved
                selector[:] = saved_selector
                if edge is not None:
                    edge[:] = old_edge

        def edge_strip(self, depth):
            return view(self.pixels, self.a | {'top': self.a['top'] + self.a['height'] + depth, 'height': 1})

        def move_to(self, x, y, duration):
            super().move_to(x, y, duration)
            if self.offset == 'first_hover_focus' and (x, y) == center(self.source):
                self.window['hwnd'] += 1

        def hotkey(self, *keys):
            super().hotkey(*keys)
            if self.offset == 'wrong_repeat' and len(self.copies) == 2:
                self.copy = ITEM + '\nDifferent'

        def click(self, x, y, **kwargs):
            if self.cursor != center(self.dest):
                super().click(x, y, **kwargs)
                if self.offset == 'partial_pickup_rim':
                    raise ActionDeliveryError("INPUT_PARTIAL", requested=2, inserted=1, stage="click")
                return
            assert self.held
            self.events.append(('click', self.cursor))
            if self.offset == 'partial':
                raise ActionDeliveryError("INPUT_PARTIAL", requested=2, inserted=1, stage="click")
            if self.offset == 'unknown_delivery':
                raise RuntimeError("backend disconnected after dispatch")
            self.held = False
            self.put(self.destination_art)
            # Equip can redraw socket UI beyond the held-art rectangle.
            self.pixels[112:126, 43:52] = (65, 40, 20)

    d = Dagger((32, 96), '')
    view(d.pixels, d.source)[:] = 0
    d.source, d.dest = d.dest, rect(40, 80, 68, 134)
    view(d.pixels, d.dest)[:] = (5, 12, 31)
    d.destination_art = rect(58, 99, 32, 96)
    if offset != 'disjoint':
        d.b = rect(518, 134, 32, 96)  # One overlapping cell; the art must travel two.
    d.sampled_first = 0
    d.offset = offset
    d.rim_active = False
    if offset in ('verify', 'wrong_repeat', 'tint_during_copy', 'replacement_during_copy', 'off_socket'):
        d.response = 'ownerless'
    elif offset == 'foreign_clip':
        d.response = 'foreign'
    rng = np.random.default_rng(817)
    d.art = rng.integers(60, 224, size=(96, 32, 3), dtype=np.uint8)
    d.put(d.source)
    layout_extra = {}
    d.source_screen = center(d.source)
    if offset in ('off_socket', 'outside_art'):
        x, y = d.source_screen
        d.source_screen = (x, y-24 if offset == 'off_socket' else y-70)
        layout_extra['source_point'] = (d.source_screen[0]+40, d.source_screen[1])
    readonly = offset in ('verify', 'wrong_repeat', 'wrong_art', 'foreign_clip',
                          'off_socket', 'outside_art', 'tint_during_copy', 'replacement_during_copy')

    if offset == 'cancel_validate':
        recheck = EquipmentTransfer.recheck_placement
        raw_validate = frame_target.FrameTarget.validate
        run_transfer = EquipmentTransfer.run
        event = OperationCancellation()
        ready = False

        def cancellable(move, **kwargs):
            if d.offset != 'cancel_validate':
                return run_transfer(move, **kwargs)
            token = operation_cancelled.set(event)
            try:
                return run_transfer(move, **kwargs)
            finally:
                operation_cancelled.reset(token)

        def recheck_first(move, expected):
            nonlocal ready
            recheck(move, expected)
            ready = True

        def cancel_final(target, *args, **kwargs):
            raw_validate(target, *args, **kwargs)
            if ready and d.offset == 'cancel_validate':
                event.set()

        monkeypatch.setattr(EquipmentTransfer, 'run', cancellable)
        monkeypatch.setattr(EquipmentTransfer, 'recheck_placement', recheck_first)
        monkeypatch.setattr(frame_target.FrameTarget, 'validate', cancel_final)

    if offset == 'late_tooltip':
        recheck = EquipmentTransfer.recheck_placement

        def transient_tooltip(move, expected):
            d.placement_tooltip_reads = 1
            return recheck(move, expected)

        monkeypatch.setattr(EquipmentTransfer, 'recheck_placement', transient_tooltip)

    if offset in ('late_foreign', 'late_set'):
        recheck = EquipmentTransfer.recheck_placement

        def change_before_press(move, expected):
            if d.offset not in ('late_foreign', 'late_set'):
                return recheck(move, expected)
            pixels = d.pixels[88:99, 44:54] if d.offset == 'late_foreign' else d.pixels[30:53, 90:170]
            saved = pixels.copy()
            pixels[:] = (173, 47, 13)
            try:
                return recheck(move, expected)
            finally:
                pixels[:] = saved

        monkeypatch.setattr(EquipmentTransfer, 'recheck_placement', change_before_press)

    if offset == 'changed_drop_offset':
        recheck = EquipmentTransfer.recheck_placement

        def change_drop_offset(transfer, expected):
            d.offset = 'unrelated_drop_offset'
            return recheck(transfer, expected)

        monkeypatch.setattr(EquipmentTransfer, 'recheck_placement', change_drop_offset)

    async def scenario(observe, call):
        await d.acquire(call)
        original = (await observe())["frame_id"]
        result, _ = await call("move_verified", frame_id=original,
                               mode="poe2", equipment_endpoint="destination",
                               equipment_motion={**d.motion(), **layout_extra, 'destination_art': d.destination_art,
                                                 'visual_policy': 'strict' if offset == 'strict' else 'tolerant',
                                                 'verify_source_read': readonly},
                               expected_fingerprint=sha256(ITEM.encode()).hexdigest(), **d.args())
        if offset in (0, 4, 'late_foreign', 'edge_foreign', 'partial', 'unknown_delivery'):
            forecast = result["data"]["recognition_preflight"]
            assert forecast == {"kind": "synthetic_probe_render", "passed": True,
                                "failed_probes": [], "destination_passed": True}
        if offset in ('first_hover_guard', 'first_hover_probe', 'first_hover_focus'):
            assert result['error'] == ('target_mismatch' if offset == 'first_hover_focus' else 'guard_changed')
            assert not d.clicks and not d.copies and not d.lease.recovery_pending()
            assert d.cursor == center(d.a if offset == 'first_hover_guard' else d.source)
            if offset != 'first_hover_guard':
                assert result['data']['hover_cleanup_error'] == result['error']
            return
        if offset == 'partial_pickup_rim':
            assert result['status'] == 'error' and result['data']['input_sent'] is True
            continuation = result['data']['continuation_id']
            recovered, _ = await call("move_verified", frame_id=continuation, mode="recover", **d.args())
            assert recovered['error'] == 'guard_changed'
            assert recovered['data']['guard_check']['source'] == 'equipment_rim'
            assert not recovered['data']['input_sent'] and d.lease.recovery_pending()
            assert d.cursor == d.source_screen and d.clicks == [('click', d.source_screen)]
            return
        if offset in ('partial', 'unknown_delivery'):
            assert result['status'] == 'error' and not result['data']['effect_verified']
            assert 'continuation_id' not in result['data'] and result['data']['input_sent'] is (
                True if offset == 'partial' else None
            )
            assert result['data']['transfer_stage'] == 'placement' and d.lease.recovery_pending()
            replay, _ = await call("move_verified", frame_id=original, mode="recover", **d.args())
            assert replay['error'] == 'stale_frame' and not replay['data']['input_sent']
            assert d.clicks == [('click', center(d.source)), ('click', center(d.dest))]
            return
        if offset == 'outside_art':
            assert result['error'] == 'equipment_source_point_outside_art' and not d.events
            assert not result['data'].get('pointer_moved')
            return
        if offset in ('verify', 'off_socket', 'tint_during_copy'):
            assert result['data']['source_read_verified'] and not result['data']['input_sent']
            assert 'hover_background_occluded' in result['data']['visual_warnings'] and d.copies == [d.source_screen]*2
            assert d.cursor == center(d.a) and not d.clicks and not d.lease.recovery_pending()
            return
        if offset in ('strict', 'rim_stuck', 'wrong_repeat', 'wrong_art', 'foreign_clip', 'replacement_during_copy'):
            assert result['error'] == {'strict': 'guard_changed', 'rim_stuck': 'equipment_hover_not_restored',
                                       'wrong_repeat': 'copy_mismatch', 'wrong_art': 'equipment_hover_art_changed',
                                       'foreign_clip': 'clipboard_owner_mismatch',
                                       'replacement_during_copy': 'equipment_hover_art_changed'}[offset]
            assert result['data']['pointer_moved'] and not d.clicks and not d.lease.recovery_pending()
            return
        if offset in ('edge_deep', 'edge_strong', 'edge_faint_item', 'edge_foreign', 'edge_offset',
                      'edge_before_press', 'edge_after_click'):
            expected = {
                'edge_deep': 'opposite_probe_background', 'edge_strong': 'opposite_probe_background',
                'edge_faint_item': 'opposite_probe_background',
                'edge_foreign': 'sprite_match', 'edge_offset': 'probe_offset_disagreement',
                'edge_before_press': 'placement_probe_not_clear', 'edge_after_click': 'final_probe_not_clear',
            }
            diagnostic = result['data']['motion_check']
            assert diagnostic['predicate'] == expected[offset], result
            if offset == 'edge_faint_item':
                assert diagnostic['diff'] == rect(527, 166, 4, 1)
                assert diagnostic['changed_pixels'] == 4
                assert diagnostic['refusals'] == {'sprite_match': 1, 'opposite_probe_background': 1}
            if offset in ('edge_deep', 'edge_strong', 'edge_before_press', 'edge_after_click'):
                diff = result['data']['motion_check']['diff']
                assert diff == rect(518, 167 if offset == 'edge_deep' else 166, 32, 1)
            assert len(d.clicks) == (2 if offset == 'edge_after_click' else 1)
            assert d.lease.recovery_pending() and not result['data']['effect_verified']
            assert ('continuation_id' in result['data']) == (offset != 'edge_after_click')
            return
        if offset == 'foreign':
            assert result['error'] == 'equipment_destination_not_proved_empty' and len(d.clicks) == 1
            assert d.lease.recovery_pending() and not result['data']['effect_verified']
            return
        if offset == 'cancel_validate':
            assert result['error'] == 'cancelled' and len(d.clicks) == 1
            assert result['data']['input_sent'] is True and d.lease.recovery_pending()
            continuation = result['data']['continuation_id']
            d.offset = 0
            result, _ = await call("move_verified", frame_id=continuation, mode="recover", **d.args())
            assert result['status'] == 'ok'
        if offset in ('unrelated_drop_offset', 'changed_drop_offset'):
            assert result['error'] == 'equipment_placement_unverified', result
            assert result['data']['placement_reason'] == 'art_offset_changed'
            assert result['data']['probe_art_offsets'] == [[0, 0], [0, 0]]
            assert (result['data']['transfer_stage'] == 'placement') == (offset == 'changed_drop_offset')
            assert not result['data']['placement_input_sent'] and d.lease.recovery_pending()
            assert d.clicks == [('click', center(d.source))]
            return
        if offset in (15, 'late_foreign', 'late_set', 'placement_rim', 'probe_rim_set'):
            refused = ('guard_changed' if offset in ('late_set', 'probe_rim_set', 'placement_rim')
                       else 'equipment_placement_unverified')
            assert result['error'] == refused and len(d.clicks) == 1
            continuation = result['data']['continuation_id']
            d.offset = 0
            result, _ = await call("move_verified", frame_id=continuation, mode="recover", **d.args())
            assert result['data']['resumed']
            replay, _ = await call("move_verified", frame_id=continuation, mode="recover", **d.args())
            assert replay['error'] == 'stale_frame'
        assert result['status'] == 'ok', result
        if offset == 'probe_rim':
            assert 'held_probe_rim_redraw' in result['data']['visual_warnings']
        if offset == 'late_tooltip':
            assert d.placement_tooltip_reads == 0
            assert 'visual_settled' in result['data']['visual_warnings']
        if offset == 'edge':
            assert 'held_probe_edge_feedback' in result['data']['visual_warnings']
        assert d.sampled_first > 2 and d.clicks == [('click', center(d.source)), ('click', center(d.dest))]
        assert result['data']['placement_art_offset'] == [4 if offset == 4 else 0, 0]
        assert result['data']['destination_confirmed'] and result['data']['cursor_state'] == 'empty'
        assert not d.lease.recovery_pending()

    run(d, scenario, 'poe2')


@pytest.mark.parametrize('fault', ['column_shift', 'row_shift', 'left_ii', 'right_ii'])
def test_equipment_requires_both_weapon_set_markers_independent_of_slot_geometry(fault):
    d = Equipment((32, 32), '')
    # Keep source, destination, probes and reference at their original physical
    # pixels. The reported grid edges still describe the same empty rectangles.
    d.dest = rect(486, 102, 32, 32)
    d.a = rect(518, 102, 32, 32)
    d.b = rect(646, 102, 32, 32)
    layout = d.motion()
    if fault == 'column_shift':
        layout['columns'] = [x + 96 for x in layout['columns']]
    if fault == 'row_shift':
        layout['rows'] = [y + 32 for y in layout['rows']]
    if fault == 'left_ii':
        d.pixels[30:53, 90:170] = 53
    if fault == 'right_ii':
        d.pixels[30:53, 280:360] = 22

    async def scenario(observe, call):
        await d.acquire(call)
        args = dict(mode='poe2', equipment_endpoint='source', expected_fingerprint=sha256(ITEM.encode()).hexdigest(),
                    **d.args())
        for dry_run in (True, False):
            result, _ = await call('move_verified', frame_id=(await observe())['frame_id'],
                                   equipment_motion={**layout, 'dry_run': dry_run}, **args)
            assert result['error'] == 'equipment_weapon_set_unverified', result
            assert not result['data']['input_sent'] and not d.events and not d.copies
            assert not d.lease.recovery_pending()

    run(d, scenario, 'poe2')


@pytest.mark.parametrize("occupied_twin,dry_run", [(False, True), (True, True), (True, False)])
def test_reject_identically_occupied_reference_and_destination_before_input(occupied_twin, dry_run):
    d = Equipment((32, 32), '')
    if occupied_twin:
        d.put(d.dest)
        d.put(d.reference)

    async def scenario(observe, call):
        await d.acquire(call)
        latest = (await observe())["frame_id"]
        cursor = d.cursor
        result, _ = await call("move_verified", frame_id=latest, mode="poe2", equipment_endpoint="source",
                               equipment_motion={**d.motion(), "dry_run": dry_run},
                               expected_fingerprint=sha256(ITEM.encode()).hexdigest(), **d.args())
        if occupied_twin:
            assert result["error"] == "equipment_grid_not_proved_empty", result
        else:
            assert result["status"] == "ok" and result["data"]["preflight_verified"]
            assert result["data"]["probe_points"] == [list(center(p)) for p in (d.a, d.b)]
        assert d.cursor == cursor and not d.events and not d.copies and not d.lease.recovery_pending()

    run(d, scenario, 'poe2')


@pytest.mark.parametrize("fault,timeout,code", [
    ("occupied", 750, "equipment_destination_silhouette_unverified"),
    ("", 0, "equipment_copy_timeout_too_short"),
    ("delayed_copy", 750, "equipment_destination_has_item"),
    ("wrong_bracket_copy", 750, "equipment_description_mismatch"),
    ("", 750, None),
])
def test_empty_equipment_requires_positive_silhouette_and_clipboard_window(fault, timeout, code):
    d = Equipment((32, 32), fault)
    view(d.pixels, d.source)[:] = (5, 12, 31)
    d.source, d.dest = d.dest, d.source
    d.put(d.source)
    if fault == 'occupied':
        d.put(d.dest)

    async def scenario(observe, call):
        await d.acquire(call)
        action = (await observe())["frame_id"]
        result, _ = await call("move_verified", frame_id=action, mode="poe2", equipment_endpoint="destination",
                               equipment_motion=d.motion(), expected_fingerprint=sha256(ITEM.encode()).hexdigest(),
                               **{**d.args(), "timeout_ms": timeout})
        assert result.get("error") == code, result
        assert len(d.clicks) == (2 if code is None else 0)
        if fault == 'delayed_copy':
            assert d.delayed_reads >= 9 and d.copies == [center(d.source), center(d.dest)]
        if fault == 'wrong_bracket_copy':
            assert d.copies == [center(d.source), center(d.dest), center(d.source)]
            assert not result['data'].get('equipment_vacancy_verified')
        if code is None:
            assert d.copies == [center(d.source), center(d.dest), center(d.source), center(d.dest)]
            assert result['data']['equipment_vacancy_verified']
        if timeout == 0 or fault == 'occupied':
            assert not d.copies

    run(d, scenario, 'poe2')


def test_vacated_frame_expires_and_known_silhouette_can_be_observed_again(monkeypatch):
    d = Equipment((32, 32), '')
 
    async def scenario(observe, call):
        await d.acquire(call)
        first, _ = await call("move_verified", frame_id=(await observe())["frame_id"], mode="poe2",
                              equipment_endpoint="source", equipment_motion=d.motion(),
                              expected_fingerprint=sha256(ITEM.encode()).hexdigest(), **d.args())
        vacancy = first['data']['vacated_frame_id']
        d.source, d.dest = d.dest, d.source
        past_expiry = time.monotonic() + frames.FRAME_TTL
        read_vacancy = FrameStore.vacancy

        def expire_vacancy(store, *args):
            # Advance only the vacancy age check, not the lease or the current observation.
            with monkeypatch.context() as scoped:
                scoped.setattr(frames, 'time', SimpleNamespace(monotonic=lambda: past_expiry))
                return read_vacancy(store, *args)

        monkeypatch.setattr(FrameStore, 'vacancy', expire_vacancy)
        args = dict(mode="poe2", equipment_endpoint="destination",
                    expected_fingerprint=sha256(ITEM.encode()).hexdigest(), **d.args())
        expired, _ = await call("move_verified", frame_id=(await observe())["frame_id"],
                                equipment_motion={**d.motion(), "vacated_frame_id": vacancy}, **args)
        assert expired["error"] == "stale_frame" and len(d.clicks) == 2
        current, _ = await call("move_verified", frame_id=(await observe())["frame_id"],
                                equipment_motion=d.motion(), **args)
        assert current["status"] == "ok" and len(d.clicks) == 4, current

    run(d, scenario, 'poe2')


@pytest.mark.parametrize("case, refusal", [
    ("return_without_red", None),
    ("occupied_source", "equipment_grid_not_proved_empty"),
    ("wrong_character", "equipment_recovery_character_unverified"),
    ("placement_partial", "equipment_placement_unverified"),
    ("placement_unknown", "equipment_placement_unverified"),
    ("return_partial", "equipment_placement_unverified"),
    ("external_before_return", "inventory_input_continuity_lost"),
    ("external_after_return", None),
    ("reserve_reference", None),
    ("reserve_shared_guard", "guard_changed"),
    ("reserve_foreign", "equipment_motion_unverified"),
    ("reserve_occupied", "equipment_grid_not_proved_empty"),
    ("reserve_occupied_probe", "equipment_motion_unverified"),
    ("reserve_stationary", "equipment_motion_unverified"),
    ("reserve_external", "inventory_input_continuity_lost"),
    ("reserve_partial", "equipment_return_delivery_possible"),
    ("reserve_unknown", "equipment_return_delivery_possible"),
    ("reserve_return_partial", "equipment_return_delivery_possible"),
    ("reserve_adjacent", None),
    ("reserve_adjacent_changed_neighbor", "equipment_motion_unverified"),
    ("reserve_return_shift", "equipment_return_unverified"),
    ("reserve_return_drift", "equipment_return_unverified"),
    ("reserve_no_pair", None),
])
def test_equipment_return_after_refused_destination_preview(case, refusal, monkeypatch):
    from winact_mcp.extensions import inventory

    reserve = case.startswith("reserve_")
    return_shift = case in ("reserve_return_shift", "reserve_return_drift")
    possible_placement = case.startswith("placement_") or case in ("reserve_partial", "reserve_unknown")
    anchors = (equipment_motion.Rectangle(**rect(190, 10, 5, 5)),)
    if reserve:
        monkeypatch.setattr(inventory, "_character_anchors", lambda *_: anchors)

    class BackpackToEquipment(Equipment):
        def move_to(self, x, y, duration):
            if self.held and (x, y) == center(self.source) and case == "external_before_return":
                self.foreign += 1
            if self.held and (x, y) != self.cursor and (x, y) == center(self.dest):
                self.destination_visits += 1
            super().move_to(x, y, duration)

        def capture(self, **kwargs):
            if not self.held:
                return super().capture(**kwargs)
            for box in self.reserve_probes:
                if self.cursor == center(box):
                    art_slot = self.reserve_probes[0] if case == "reserve_stationary" else box
                    area = view(self.pixels, art_slot)
                    old = area.copy()
                    self.put(art_slot, different=case == "reserve_foreign")
                    try:
                        return Desktop.capture(self, **kwargs)
                    finally:
                        area[:] = old
            patch = view(self.pixels, self.dest)
            previous = patch.copy()
            patch[..., 1] += 29  # Green even when the held item is parked elsewhere.
            try:
                if self.cursor == center(self.dest) and not possible_placement:
                    return Desktop.capture(self, **kwargs)  # Glow, but no matching sprite and no red.
                if self.cursor == center(self.source):
                    slot = view(self.pixels, self.source)
                    saved = slot.copy()
                    if return_shift:
                        art = self.source_art | {"left": self.source_art["left"] + self.return_offset}
                        self.put(art)
                    else:
                        self.put(self.source)
                    try:
                        return Desktop.capture(self, **kwargs)
                    finally:
                        slot[:] = saved
                return super().capture(**kwargs)
            finally:
                patch[:] = previous

        def hotkey(self, *keys):
            if reserve:
                self.owned += 4
            super().hotkey(*keys)

        def click(self, x, y, **kwargs):
            self.events.append(('click', self.cursor))
            if reserve:
                self.owned += 2
            if not self.held:
                assert self.cursor == pickup and len(self.clicks) == 1
                self.held = True
                view(self.pixels, self.source)[:] = 0
                if case == "reserve_reference":
                    view(self.pixels, self.reference)[:] = (180, 40, 20)
                    view(self.pixels, self.dest)[:] = (23, 15, 31)
            elif self.cursor == center(self.dest):
                assert possible_placement
                if case in ("placement_unknown", "reserve_unknown"):
                    raise RuntimeError("backend lost the delivery acknowledgment")
                raise ActionDeliveryError("INPUT_PARTIAL", requested=2, inserted=1, stage="click")
            else:
                assert self.cursor == center(self.source) and self.cursor != pickup
                if case in ("return_partial", "reserve_return_partial"):
                    raise ActionDeliveryError("INPUT_PARTIAL", requested=2, inserted=1, stage="click")
                self.held = False
                self.put(self.source)
                if case == "external_after_return":
                    self.foreign += 1

    d = BackpackToEquipment((32, 32), '')
    view(d.pixels, d.source)[:] = (5, 12, 31)
    d.source, d.dest = d.dest, d.source
    d.source_art = d.source
    if return_shift:
        d.source_art = rect(d.source["left"] + 4, d.source["top"] + 4, 24, 24)
        d.art = np.random.default_rng(119).integers(40, 210, (24, 24, 3), dtype=np.uint8)
        d.return_offset = 4 if case == "reserve_return_shift" else -2
    d.put(d.source_art)
    d.destination_visits = d.foreign = d.owned = 0
    d.reserve_probes = []
    adjacent = case.startswith("reserve_adjacent")
    adjacent_cells = (rect(518, 102, 32, 32), rect(646, 102, 32, 32))
    if case == "reserve_no_pair" or adjacent:
        spare = adjacent_cells if adjacent else ()
        keep = tuple(equipment_motion.Rectangle(**r) for r in (d.source, d.a, d.b, d.reference, *spare))
        for x in range(390, 390+12*32, 32):
            for y in range(70, 70+5*32, 32):
                cell = rect(x, y, 32, 32)
                if equipment_motion.Rectangle(**cell) not in keep:
                    view(d.pixels, cell)[:] = 55
    d.extra_backends['foreground_events'].input_witness = lambda: (d.foreign, d.owned, 0, 1)
    point = (d.source['left'] + 10, d.source['top'] + 12)
    pickup = (point[0]-40, point[1])
    if case == "reserve_return_drift":
        execute = equipment_motion.CheckedAction.execute
        observed_offsets = []
        measure = EquipmentTransfer.measure_sprite

        def late_drift(action, point, regions, **kwargs):
            before_press = kwargs.get("before_press")
            if before_press is not None and point == (d.source["left"]+16, d.source["top"]+16) and d.held:
                def changed_before_press():
                    d.return_offset = 2
                    before_press()

                kwargs["before_press"] = changed_before_press
            return execute(action, point, regions, **kwargs)

        def observe_return(transfer, pixels, art, limit=None):
            pose = measure(transfer, pixels, art, limit)
            if limit == transfer.source and transfer.op.data.get("transfer_stage") == "return_source":
                assert pose is not None and transfer.follows_probe_offsets(pose)
                observed_offsets.append(pose.offset)
            return pose

        monkeypatch.setattr(equipment_motion.CheckedAction, "execute", late_drift)
        monkeypatch.setattr(EquipmentTransfer, "measure_sprite", observe_return)
    label = rect(685, 30, 75, 20)
    reading = ["TestHero"]
    d.extra_backends['region_ocr'] = lambda *_a, **_k: {
        'available': True, 'text': reading[0], 'confidence': 1.0,
    }

    async def scenario(observe, call):
        await d.acquire(call)
        args = d.args()
        fid = (await observe(guard_regions=[d.guard]))["frame_id"]
        layout = {**d.motion(), "source_art": d.source_art, "source_point": point, "visual_policy": "tolerant",
                  "recovery_identity": {"character": "TestHero", "region": label}}
        if return_shift:
            layout["destination_art"] = rect(d.dest["left"] + 2, d.dest["top"] + 3, 32, 32)
        transfer = dict(mode="poe2", equipment_endpoint="destination",
                        expected_fingerprint=sha256(ITEM.encode()).hexdigest(), **args)
        if reserve:
            preview, _ = await call("move_verified", frame_id=fid, equipment_motion={**layout, "dry_run": True},
                                    **transfer)
            assert preview["status"] == "ok" and not d.clicks, preview
            plan = preview["data"]["return_reserve"]
            if case == "reserve_no_pair":
                assert plan == {"available": False, "reason": "equipment_return_reserve_no_independent_pair"}
            else:
                assert plan["available"] and len(plan["probe_regions"]) == 2, preview
                d.reserve_probes = plan["probe_regions"]
                if adjacent:
                    assert tuple(d.reserve_probes) == adjacent_cells
            fid = (await observe(guard_regions=[d.guard]))["frame_id"]
        first, _ = await call("move_verified", frame_id=fid, equipment_motion=layout, **transfer)
        assert first["error"] == ({
            "placement_partial": "input_partial", "placement_unknown": "input_backend_error",
            "reserve_partial": "input_partial", "reserve_unknown": "input_backend_error",
            "reserve_reference": "guard_changed",
        }.get(case, "equipment_placement_unverified")), first
        assert len(d.clicks) == (2 if possible_placement else 1)
        assert first["data"]["recognition_preflight"]["destination_passed"]
        assert first["data"]["placement_input_sent"] is (
            None if case in ("placement_unknown", "reserve_unknown") else possible_placement
        )
        if not possible_placement and case != "reserve_reference":
            assert first["data"]["transfer_stage"] == "destination_preflight"
            assert first["data"]["placement_reason"] == "art_unverified"
        assert d.lease.recovery_pending()
        if case in ("occupied_source", "reserve_occupied"):
            view(d.pixels, d.source)[:] = (180, 40, 20)
        if case == "reserve_occupied_probe":
            view(d.pixels, d.reserve_probes[0])[:] = (180, 40, 20)
        if case == "reserve_shared_guard":
            view(d.pixels, d.guard)[:] = 80
        if case == "reserve_adjacent_changed_neighbor":
            # Outside the reserved cell, inside its halo and the primary pose.
            d.pixels[101, 521] = 85
        if case == "reserve_external":
            d.foreign += 1
        if case == "wrong_character":
            reading[0] = "Other"
        visits = d.destination_visits
        params = dict(args, mode="recover_pending", recovery_action="return_source",
                      recovery_operation_id=first["data"]["recovery_operation_id"])

        async def recover():
            frame = (await observe(guard_regions=[d.guard]))["frame_id"]
            response, _ = await call("move_verified", frame_id=frame, **params)
            return response

        if case in ("return_partial", "reserve_return_partial"):
            delivered = await recover()
            assert delivered["error"] == "input_partial" and delivered["data"]["input_sent"], delivered
        if case == "external_after_return":
            delivered = await recover()
            assert delivered["error"] == "inventory_input_continuity_lost", delivered
            assert delivered["data"]["placement_input_sent"] is True and delivered["data"]["input_sent"] is True
            assert delivered["data"]["delivery_witness_error"] == "inventory_input_continuity_lost"
            assert d.clicks[-1] == ('click', center(d.source)) and d.lease.recovery_pending()
        before = list(d.clicks)
        if case == "reserve_reference":
            edited, _ = await call("move_verified", frame_id=(await observe())["frame_id"],
                                   **{**params, "empty_reference": d.reserve_probes[0]})
            assert edited["error"] == "equipment_recovery_unavailable" and d.clicks == before, edited
        response = await recover()
        if case == "external_after_return":
            assert response["status"] == "ok" and response["data"]["returned_to_source"], response
            assert not response["data"]["input_sent"] and d.clicks == before and not d.lease.recovery_pending()
        elif refusal:
            assert response["error"] == refusal and not response["data"]["input_sent"], response
            assert d.clicks == before and d.lease.recovery_pending()
            if case == "reserve_adjacent_changed_neighbor":
                assert response["data"]["motion_check"]["predicate"] == "opposite_probe_background"
            if return_shift:
                assert response["data"]["placement_reason"] == "art_offset_changed"
                assert response["data"]["probe_art_offsets"] == [[0, 0], [0, 0]]
            if case == "reserve_return_drift":
                assert observed_offsets == [(-2, 0), (2, 0)]
        else:
            assert response["status"] == "ok" and response["data"]["returned_to_source"], response
            assert response["data"]["cursor_state"] == "empty" and not d.lease.recovery_pending()
            assert d.clicks == before + [('click', center(d.source))]
            if case in ("reserve_reference", "reserve_adjacent"):
                assert response["data"]["return_path"] == "independent"
        assert d.destination_visits == visits  # No red hover required for an explicit return.

    run(d, scenario, 'poe2')


def test_original_left_source_does_not_certify_a_replacement():
    d = Equipment((32, 32), 'replaced_source')

    async def scenario(observe, call):
        await d.acquire(call)
        result, _ = await call("move_verified", frame_id=(await observe())["frame_id"], mode="poe2",
                               equipment_endpoint="source", equipment_motion=d.motion(),
                               expected_fingerprint=sha256(ITEM.encode()).hexdigest(), **d.args())
        assert result["status"] == "ok" and result["data"]["original_left_source"]
        assert "vacated_frame_id" not in result["data"]
        d.source, d.dest = d.dest, d.source
        result, _ = await call("move_verified", frame_id=(await observe())["frame_id"], mode="poe2",
                               equipment_endpoint="destination", equipment_motion=d.motion(),
                               expected_fingerprint=sha256(ITEM.encode()).hexdigest(), **d.args())
        assert result["error"] == "equipment_destination_silhouette_unverified"
        assert len(d.clicks) == 2

    run(d, scenario, 'poe2')
