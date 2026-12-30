"""One-tab sort execution against an in-memory, fully rendered grid."""

import asyncio
from collections import Counter
from hashlib import sha256
from types import SimpleNamespace

import numpy as np
import pytest

from tests.integration.test_checked_tools import Desktop, ITEM, rect, run
from winact_mcp.extensions import plan_execution


def _text(kind):
    return ITEM.replace("Boots", kind + " Boots")


def _hash(kind):
    return sha256(_text(kind).encode()).hexdigest()


class Tab(Desktop):
    """Render items and carried sprites, and copy the description at the actual cursor."""

    def __init__(self, kinds="ZAA", shape=(1, 1), size=12):
        super().__init__()
        self.response = "normal"
        self.width, self.height = shape
        self.quad = size == 24
        self.clicks = []
        self.copies = []
        self.hidden = False
        self.held = None
        self.changed = None
        pitch, left, top = 16, 18, 36
        side = pitch * size
        w, h = side * 2 + 48, side + 70
        self.window["rect"] = rect(-40, 0, w, h)
        self.pixels = np.zeros((h, w, 3), dtype=np.uint8)
        guard_x = side + 40 if self.quad else 16
        self.pixels[6:15, guard_x:guard_x+38:2] = 155
        for i in range(size + 1):
            self.pixels[top:top+side+1, left+i*pitch] = 42
            self.pixels[top+i*pitch, left:left+side+1] = 42
        self.empty = self.pixels.copy()
        self.slots = {}
        self.args = dict(grid=dict(size=size, **rect(left, top, side, side)), footprints=[], sort_items=[],
                         empty_reference=rect(left+side-pitch, top+side-pitch, pitch, pitch),
                         guard=rect(guard_x, 6, 38, 9), timeout_ms=0)
        for i, kind in enumerate(kinds):
            column = 1 + i * self.width
            identifier = f"{kind}-{i}"
            self.args["footprints"].append(dict(id=identifier, column=column, row=1,
                                                 width=self.width, height=self.height))
            self.args["sort_items"].append(dict(id=identifier, item_class=kind, fingerprint=_hash(kind)))
            art = np.zeros((pitch * self.height, pitch * self.width, 3), dtype=np.uint8)
            art[:] = (80, 80, 80)
            art[2:-2, 2:-2] = (80, 90, 190)
            rows, columns = np.indices(art[4:-4, 4:-4].shape[:2])
            art[4:-4, 4:-4, 1] = ((rows // 4 + columns // 4) % 2) * 200 + 20
            art[4:-4, 4:-4, 2] = ord(kind)
            xy = left + (column-1) * pitch + art.shape[1]//2, top + art.shape[0]//2
            self.slots[xy] = (kind, art)
            self.pixels[self._box(xy, art)] = art

    @property
    def xy(self):
        return self.cursor[0] + 40, self.cursor[1]

    @staticmethod
    def _box(xy, art):
        x, y = xy
        h, w = art.shape[:2]
        return np.s_[y-h//2:y+h//2, x-w//2:x+w//2]

    def hotkey(self, *keys):
        assert keys == ("ctrl", "c") and self.held is None
        self.copies.append(self.xy)
        self.copy = _text(self.slots[self.xy][0]) if self.xy in self.slots else None
        super().hotkey(*keys)

    def capture(self, **kwargs):
        if self.held is None or self.hidden:
            return super().capture(**kwargs)
        _, art = self.held
        if self.quad:
            art = art.repeat(2, axis=0).repeat(2, axis=1)
        box = self._box(self.xy, art)
        behind = self.pixels[box].copy()
        self.pixels[box] = art
        try:
            return super().capture(**kwargs)
        finally:
            self.pixels[box] = behind

    def click(self, x, y, **kwargs):
        self.clicks.append(self.xy)
        if self.held is None:
            self.held = self.slots.pop(self.xy)
            box = self._box(self.xy, self.held[1])
            self.pixels[box] = self.empty[box]
        else:
            assert self.xy not in self.slots
            self.slots[self.xy] = self.held
            self.pixels[self._box(self.xy, self.held[1])] = self.held[1]
            self.held = None
            if self.changed == "extra":
                self.pixels[176:183, 162:169] = 177
            if self.changed == "same_art":
                pos = next(pos for pos, (kind, _) in self.slots.items() if kind == "A")
                self.slots[pos] = "Z", self.slots[pos][1]

    async def execute(self, call, key, **options):
        result, _ = await call("execute_inventory_plan", frame_id=key, control_lease_token=self.token,
                               **(self.args | options))
        return result


@pytest.mark.parametrize("size,shape", [(12, (1, 1)), (12, (2, 2)), (12, (2, 3)), (24, (2, 4))])
def test_preview_is_inert_then_a_checked_move_recounts_every_copy(size, shape):
    tab = Tab(shape=shape, size=size)

    async def scenario(observe, call):
        key = (await observe())["frame_id"]
        preview = await tab.execute(call, key)
        assert preview["status"] == "ok" and preview["data"]["dry_run"], preview
        assert not preview["data"]["composition_verified"] and not tab.events and not tab.clicks
        assert preview["data"]["move_count"] == 1
        result = await tab.execute(call, key, dry_run=False)
        data = result["data"]
        assert result["status"] == "ok" and data["composition_verified"], result
        assert data["composition_before"] == data["composition_after"] == {
            "instance_count": 3, "fingerprint_counts": {_hash("A"): 2, _hash("Z"): 1},
        }
        # 3 independent reads on each side, plus source and destination.
        assert len(tab.copies) == 8 and len(tab.clicks) == 2 and not tab.held
        assert [tab.slots[pos][0] for pos in sorted(tab.slots, key=lambda p: p[::-1])] == list("AAZ")
        replay = await tab.execute(call, key, dry_run=False)
        assert replay["error"] == "stale_frame" and len(tab.clicks) == 2
        journal, _ = await call("inventory_move_journal", control_lease_token=tab.token)
        entry, = journal["data"]["moves"]
        assert entry["frame_id"] == key and entry["fingerprint"] == _hash("Z") and entry["id"] == "Z-0"
        assert entry["source"]["width"] == shape[0] * 16 and entry["source"]["height"] == shape[1] * 16
        assert "Quiet Pace" not in str(journal) and tab.token not in str(journal)

    run(tab, scenario, "poe2")


@pytest.mark.parametrize("fault", ["outside", "tab", "grid", "missing", "fingerprint"])
def test_unverified_composition_and_stale_frames_never_authorize_pickup(fault):
    tab = Tab()

    async def scenario(observe, call):
        key = (await observe())["frame_id"]
        if fault == "outside":
            tab.pixels[168:176, 148:156] = 120
        elif fault == "tab":
            tab.pixels[6:15, 16:54] = 120
        elif fault == "grid":
            tab.args["grid"]["left"] += 2
        elif fault == "missing":
            del tab.args["sort_items"][1]["fingerprint"]
        else:
            tab.args["sort_items"][2]["fingerprint"] = _hash("Z")
        result = await tab.execute(call, key, dry_run=False)
        assert result["error"] == {"tab": "guard_changed", "grid": "grid_changed",
                                   "missing": "fingerprint_required"}.get(fault, "inventory_changed"), result
        assert not tab.clicks and not result["data"]["effect_verified"]
        assert len(tab.copies) == (3 if fault == "fingerprint" else 0)
        if fault == "tab":
            assert result["data"]["changed_pixels"] > 0

    run(tab, scenario, "poe2")


def test_cycle_stages_one_duplicate_pair_through_the_only_declared_empty_cell():
    tab = Tab("BAACD")

    async def scenario(observe, call):
        key = (await observe())["frame_id"]
        result = await tab.execute(call, key, dry_run=False, empty_cells=[dict(column=12, row=12)])
        assert result["status"] == "ok" and result["data"]["composition_verified"], result
        journal, _ = await call("inventory_move_journal", control_lease_token=tab.token)
        first, second, third = journal["data"]["moves"]
        assert first["temporary"] and first["id"] == third["id"] != second["id"]
        assert first["destination"] == tab.args["empty_reference"] == third["source"]
        assert [tab.slots[pos][0] for pos in sorted(tab.slots)] == list("AABCD")

    run(tab, scenario, "poe2")


def test_external_insertion_during_move_stops_before_next_pickup_even_outside_requested_cells():
    tab = Tab("CBAA")
    tab.changed = "extra"

    async def scenario(observe, call):
        result = await tab.execute(call, (await observe())["frame_id"], dry_run=False,
                                   empty_cells=[dict(column=i, row=1) for i in (5, 6)])
        data = result["data"]
        assert result["error"] == "inventory_changed" and data["move_count"] > 1, result
        assert data["processed"] == 1 and len(tab.clicks) == 2 and not data["composition_verified"]
        assert data["resume_id"]

    run(tab, scenario, "poe2")


def test_final_copies_reject_changed_multiplicity_even_when_art_and_fingerprint_set_are_identical():
    tab = Tab()
    tab.changed = "same_art"

    async def scenario(observe, call):
        result = await tab.execute(call, (await observe())["frame_id"], dry_run=False)
        assert result["error"] == "inventory_changed", result
        assert result["data"]["composition_before"]["fingerprint_counts"] == {_hash("A"): 2, _hash("Z"): 1}
        assert Counter(kind for kind, _ in tab.slots.values()) == {"A": 1, "Z": 2}
        assert not result["data"]["composition_verified"] and len(tab.clicks) == 2

    run(tab, scenario, "poe2")


def test_cancellation_then_new_lease_replans_without_replaying_a_verified_move(monkeypatch):
    tab = Tab("CBAA")

    async def scenario(observe, call):
        boundary, resume = asyncio.Event(), asyncio.Event()

        async def pause_at_move_boundary(delay):
            # Gate only the executor's first yield after placement, outside the
            # lease lock, so the cancellation RPC can run before the next move.
            if len(tab.clicks) == 2 and not boundary.is_set():
                boundary.set()
                await resume.wait()
            await asyncio.sleep(delay)

        monkeypatch.setattr(plan_execution, "asyncio",
                            SimpleNamespace(sleep=pause_at_move_boundary, CancelledError=asyncio.CancelledError))
        key = (await observe())["frame_id"]
        task = asyncio.create_task(tab.execute(call, key, dry_run=False))
        try:
            async with asyncio.timeout(5):
                await boundary.wait()
                cancel, _ = await call("operation_cancel", frame_id=key, control_lease_token=tab.token)
        finally:
            resume.set()
            result = await task
        assert cancel["data"]["cancel_requested"] and cancel["data"]["processed"] == 1, cancel
        assert result["error"] == "cancelled", result
        data = result["data"]
        assert data["processed"] == 1 and data["last_confirmed_step"] == "move_verified" and len(tab.clicks) == 2
        old_source = tab.clicks[0]
        tab.token = tab.lease.acquire(owner="next", ttl_ms=30000, force=True)["lease"]["token"]
        journal, _ = await call("inventory_move_journal", control_lease_token=tab.token)
        assert journal["data"]["moves"] == []
        args = dict(dry_run=False, resume_id=data["resume_id"])
        tab.pixels[6:15, 16:54] ^= 127
        changed = await tab.execute(call, (await observe())["frame_id"], **args)
        assert changed["error"] == "plan_context_changed" and len(tab.clicks) == 2
        tab.pixels[6:15, 16:54] ^= 127
        resumed = await tab.execute(call, (await observe())["frame_id"], **args)
        assert resumed["status"] == "ok" and resumed["data"]["replanned"], resumed
        assert resumed["data"]["move_count"] < data["move_count"] and old_source not in tab.clicks[2::2]
        assert resumed["data"]["composition_verified"]

    run(tab, scenario, "poe2")


def test_interrupted_pickup_exports_exact_recovery_then_resumes_from_the_verified_destination():
    tab = Tab()
    tab.hidden = True

    async def scenario(observe, call):
        result = await tab.execute(call, (await observe())["frame_id"], dry_run=False)
        assert result["error"] == "pickup_unverified" and len(tab.clicks) == 1, result
        data = result["data"]
        journal, _ = await call("inventory_move_journal", control_lease_token=tab.token)
        assert not journal["data"]["moves"]
        tab.hidden = False
        recovered, _ = await call("move_verified", timeout_ms=0, **data["recovery"])
        assert recovered["status"] == "ok" and len(tab.clicks) == 2 and tab.held is None, recovered
        resumed = await tab.execute(call, (await observe())["frame_id"], dry_run=False, resume_id=data["resume_id"])
        assert resumed["status"] == "ok" and resumed["data"]["move_count"] == 0, resumed
        assert resumed["data"]["composition_verified"] and len(tab.clicks) == 2
        journal, _ = await call("inventory_move_journal", control_lease_token=tab.token)
        entry, = journal["data"]["moves"]
        assert entry["mode"] == "recover" and entry["operation_id"] == data["failed_move"]["operation_id"]

    run(tab, scenario, "poe2")
