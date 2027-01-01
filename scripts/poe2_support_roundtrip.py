"""Move cut gems in native Russian PoE 2. Support --mode install uses a local receipt.
Resume with the same arguments plus --resume; add --recover to request a checked return.
"""

from __future__ import annotations

import argparse
import asyncio
import ctypes
import importlib
import json
import os
import re
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import numpy as np

from winact_mcp.backends.capture import CaptureRegion, MssCaptureBackend
from winact_mcp.backends.foreground_events import ForegroundEvents
from winact_mcp.backends.win32 import PyWin32WindowBackend, SendInputBackend, enumerate_monitors
from winact_mcp.core.action_engine import TargetGuard, VerifiedActionEngine
from winact_mcp.core.checked_action import CheckedAction
from winact_mcp.core.display_topology import CoordinateResolver, DisplayTopologyService
from winact_mcp.core.frame_target import FrameTarget
from winact_mcp.core.sequence import Click, execute_sequence
from winact_mcp.extensions import gem_socket as gs
from winact_mcp.extensions.cursor import _empty_gem_row, _gem_row_stable_pixels
from winact_mcp.extensions.equipment_templates import empty_backpack_cell
from winact_mcp.ocr.reading import read_crop
from winact_mcp.runtime import RuntimePolicy, _action_engine_verify_fn
from winact_mcp.state.control_state import ControlLeaseManager
from winact_mcp.state.frames import Frame, FrameRefusal, Point, Rectangle
from winact_mcp.state.input_state import HeldInputRegistry
from winact_mcp.tools.context import ToolContext


def box(x: int, y: int, w: int, h: int) -> Rectangle:
    return Rectangle(left=x, top=y, width=w, height=h)


# The lower half of the backpack leaves space for tall tooltips.
HOME = (2450, 1099)
CLEAR = "7b91a26a7f69993f872335f8dfeb6e7dd24b7e7eaba0a7e845fc5f953c09c628"  # pragma: allowlist secret -- UI pixel digest
SUPPORT = "df4258e4a0f9cf1922dee3eb071c96492a14dbc9a968554c0a41e340291d21c6"  # pragma: allowlist secret -- RU class label
# Native gold and silver unlocked openings including their rim, excluding the glow.
OPENINGS = {
    "26388a7cd50a5406a44152189e54a16dc679cea37a74d1183e9f98d39541dcfa",  # pragma: allowlist secret -- UI pixel digest
    "1e35f2daa63585691cc8eae12c00888f8a2bad8444c76793b10256c126e928a7",  # pragma: allowlist secret -- UI pixel digest
}
SLOT_TITLE = box(0, 0, 1050, 1200)
BAG_TITLE = box(1200, 0, 1360, 1150)


def require(ok: object, reason: str) -> None:
    if not ok:
        raise FrameRefusal(reason)


def patch(a: Any, pt: Point, r: int = 24) -> Any:
    x, y = pt
    return a[y - r : y + r, x - r : x + r]


def ink(a: Any) -> Any:
    red, green, blue = a.astype(np.int16).transpose(2, 0, 1)
    return (green > 120) & (green - red > 35) & (blue - red > 34)


def glyphs(mask: Any) -> Any:
    y, x = np.where(mask)
    require(x.size > 100 and 12 <= np.ptp(y) <= 30 and np.ptp(x) > 25, "unexpected_gem_title")
    return mask[y.min() : y.max() + 1, x.min() : x.max() + 1].copy()


def title_line(a: Any, region: Rectangle) -> Any:
    """Locate the Russian support class label and isolate the line above it."""
    pixels = region.crop(a)
    mask = ink(pixels)
    found = []
    for j in np.flatnonzero(mask.sum(axis=1) >= 51):
        if j < 40:
            continue
        line = mask[j : j + 12]
        cols = np.flatnonzero(line.any(axis=0))
        for x in cols[np.diff(cols, prepend=-20) > 7]:
            if gs._digest(line[:, x : x + 102]) == SUPPORT:
                found.append(pixels[j - 40 : j - 7, max(0, x - 6) : x + 730])
    require(len(found) == 1, "unexpected_gem_title")
    return found[0]


def title(a: Any, region: Rectangle) -> Any:
    return glyphs(ink(title_line(a, region)))


# Left edge of the native item tooltip. Skill titles follow a 64 px icon.
FRAME_EDGE = "48812dd7856d2a6e7131259499720e1182c711e486c9bc69103c1df0e65b6c96"  # pragma: allowlist secret -- UI pixel digest
LOCKED = {
    "a01b366151dd6ecc1d269cc2e053badb4999442c013a52fb289e062e4ff2849c",  # pragma: allowlist secret -- UI pixel digest
    "0c8203fb82c37a74932ab3597012cb873c5315e27e2c8e0d042c83cae32f1c89",  # pragma: allowlist secret -- UI pixel digest
    "a94f39c844ea26cfbddb294a2e5ae9effe78f5669b1c67751ab6d7653fde17ba",  # pragma: allowlist secret -- UI pixel digest
}


def skill_anchor(a: Any, region: Rectangle) -> Point:
    pixels = region.crop(a)
    ys, xs = np.where((pixels[:, :, 0] == 194) & (pixels[:, :, 1] == 195) & (pixels[:, :, 2] == 206))
    names = []
    for x, y in zip(xs - 6, ys - 16, strict=True):
        if x >= 0 and y >= 0 and gs._digest(pixels[y + 6 : y + 64, x + 1 : x + 20]) == FRAME_EDGE:
            names.append((int(x) + region.left, int(y) + region.top))
    require(len(names) == 1, "skill_title_missing")
    return names[0]


def skill_title(a: Any, region: Rectangle) -> Any:
    x, y = skill_anchor(a, region)
    return glyphs(ink(a[y + 10 : y + 42, x + 94 : x + 770]))


def opening(a: Any, pt: Point) -> bool:
    y, x = np.ogrid[:48, :48]
    disk = (x - 24) ** 2 + (y - 24) ** 2 <= 29**2
    return any(gs._digest(patch(a, (pt[0] + dx, pt[1]))[disk]) in OPENINGS for dx in (0, 1, -1))


# Physical grid rulings for the verified 2560x1440 panel.
COLUMNS = (1694, 1764, 1835, 1905, 1975, 2046, 2116, 2186, 2256, 2326, 2397, 2467, 2537)
ROWS = (787, 857, 927, 997, 1067, 1138)
CURSOR_REFERENCE = box(HOME[0] - 24, HOME[1] - 24, 48, 48)


def cell_at(row: int, column: int) -> tuple[Point, Rectangle]:
    require(1 <= row <= 5 and 1 <= column <= 12, "invalid_cell")
    x, y = COLUMNS[column - 1], ROWS[row - 1]
    cell = box(x, y, COLUMNS[column] - x, ROWS[row] - y)
    return (x + cell.width // 2, y + cell.height // 2), cell


def cells_for(
    a: Any, preferred: int = 0, *, occupied: bool = False, column: int = 11
) -> dict[Point, Rectangle]:
    for row in [preferred] if preferred else [3, 2, 4, 1, 5]:
        bag, cell = cell_at(row, column)
        if cell.overlaps(CURSOR_REFERENCE) or empty_backpack_cell(cell.crop(a)) == occupied:
            continue
        probes = []
        for probe_row in dict.fromkeys((row, 3, 2, 4, 1, 5)):
            for col in (10, 12, 9, 8, 7, 6, 5, 4, 3, 2, 1, 11):
                pt, region = cell_at(probe_row, col)
                # Reject overlaps before examining the candidate; never probe the source in error.
                if region.overlaps(CURSOR_REFERENCE) or region.overlaps(cell) or any(
                    region.overlaps(other) for _, other in probes
                ):
                    continue
                if empty_backpack_cell(region.crop(a)):
                    probes.append((pt, region))
                    if len(probes) == 2:
                        return dict((probes[0], (bag, cell), probes[1]))
    raise FrameRefusal("three_free_cells_required" if not occupied else "two_disjoint_probes_required")


def rows(a: Any) -> list[int]:
    return [y for y in range(210, 1030) if gs._row_chrome(a, 68, y)]


def match(a: Any, b: Any, minimum: float) -> None:
    score = np.corrcoef(a.flatten(), b.flatten())[0, 1]
    print("sprite correlation", round(float(score), 5))
    require(score > minimum, "gem_sprite_changed")


def carried(sprite: Any, current: Any) -> None:
    # Only compare visible sprite ink. The transparent corners now show the socket rim.
    visible = sprite.max(axis=2) > 60
    require(visible.sum() >= 350, "held_art_missing")
    require(np.mean((sprite[visible] == current[visible]).all(axis=1)) > 0.80, "held_art_changed")
    match(sprite[visible], current[visible], 0.96)


COMPATIBLE = "6582381c7edfac742d5fc9f2aee259cc134624a8fcbd805711c97101e77b902b"  # pragma: allowlist secret -- RU list header
BLANK_LABEL = "90dc00f7355548773f8f6babca87c7a9c9ed2da32acea42a78f22895f9cd3239"  # pragma: allowlist secret -- UI pixel digest


def compatible(ctx: ToolContext, a: Any, skill: str, column: int) -> bool:
    # Search only the positive (left) list. Never accept text from the exclusion column.
    x = min(1661, column - 450)
    if x < 0:
        return False
    red, green, blue = a[:1138, x + 29 : x + 244].astype(np.int16).transpose(2, 0, 1)
    mask = (green > 85) & (green - red > 20) & (blue - red > 20)
    heads = [
        int(y) for y in np.flatnonzero(mask.sum(axis=1) == 86) if gs._digest(mask[y : y + 9]) == COMPATIBLE
    ]
    if len(heads) != 1:
        return False
    for y in range(heads[0] + 35, min(heads[0] + 350, 1110), 27):
        line = a[y - 13 : y + 13, x + 60 : x + 409]
        if line.std() < 9:
            break
        value = read_crop(ctx, line, language="ru", deadline=time.monotonic() + 1.5).value
        if value == skill:
            return True
    return False


def moved_from_cell(stored: Any, held: Any) -> None:
    # Backpack art and cursor centres can differ by a few native pixels.
    sample = held[10:38, 10:38]
    require(sample.std() > 20, "featureless_sprite")
    best = max(
        float(np.mean((sample == stored[j : j + 28, i : i + 28]).all(axis=2)))
        for j in range(6, 15)
        for i in range(6, 15)
    )
    require(best > 0.72, "inventory_sprite_mismatch")


def save_receipt(path: Path, receipt: dict[str, Any], *, create: bool = False) -> None:
    """Flush the intent before input; an interrupted update cannot erase the old phase."""
    if create:
        with path.open("x", encoding="utf-8") as stream:
            json.dump(receipt, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        return
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, encoding="utf-8", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(receipt, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            temporary.unlink()
            raise
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


class Trial:
    column = 11
    mode = "roundtrip"
    checkpoint: Path | None = None
    resume: bool = False
    main_slot: bool = False
    started: bool = False
    expected_gem: str | None = None
    ggg_gem: str | None = None
    recover: bool = False

    def __init__(self, ctx: ToolContext, token: str, hwnd: int, pid: int, renew: Callable[[], None]):
        self.renew = renew
        self.ctx, self.token, self.hwnd = ctx, token, hwnd
        self.target = FrameTarget(ctx.backends, lambda region: ctx.backends["capture"].capture(region=region))
        self.start = self.target.observe(hwnd, None)
        w = self.start.window
        require(
            w.pid == pid
            and w.process.lower() == "pathofexilesteam.exe"
            and w.bounds == CaptureRegion(0, 0, 2560, 1440)
            and self.start.foreground_generation is not None,
            "wrong_target",
        )
        self.pos = self.start.cursor

    def ready(self, pt: Point) -> None:
        back = self.ctx.backends
        require(back["control_lease"].validate(token=self.token)["ok"], "expired")
        require(
            not any(
                getattr(ctypes, "windll").user32.GetAsyncKeyState(v) & 0x8000
                for v in (1, 2, 4, 5, 6, 16, 17, 18, 91, 92)
            )
            and not back["windows"].mouse_capture_window(self.hwnd),
            "input_busy",
        )
        self.target.check(self.start, pt)
        require(self.target.cursor() == self.pos, "cursor_moved")

    def see(self, pt: Point) -> Frame:
        self.ready(pt)
        if self.pos != pt:
            self.ctx.backends["input"].move_to_witnessed(*pt)
            self.pos = pt
            time.sleep(0.55)
        self.ready(pt)
        f = self.target.observe(
            self.hwnd,
            None,
            sample_points=(pt,),
            visible_regions=(
                box(68, 210, 751, 990),
                box(1694, 787, 843, 351),
                box(374, 84, 140, 24),
                box(2046, 84, 140, 24),
                SLOT_TITLE,
                BAG_TITLE,
            ),
        )
        require(
            f.cursor == pt
            and f.window == self.start.window
            and f.foreground_generation == self.start.foreground_generation,
            "target_changed",
        )
        for index, (x, y, w, h, sig) in enumerate(gs._SKILLS_INVENTORY_CHROME[:2]):
            if (pt == getattr(self, "slot", None) and index == 0) or (
                pt == getattr(self, "bag", None) and index == 1
            ):
                continue
            require(gs._digest(f.pixels[y : y + h, x : x + w]) == sig, "panel_changed")
        return f

    def action(self, f: Frame) -> CheckedAction:
        return CheckedAction(
            self.ctx,
            self.target,
            f,
            self.token,
            2000,
            dict(input_sent=False, last_confirmed_step="none", effect_verified=False),
        )

    def click(self, f: Frame, guard: Rectangle, *evidence: Rectangle) -> None:
        self.renew()
        self.ready(f.cursor)
        guards = (guard, *evidence)
        op = self.action(replace(f, guards=guards, required_guard_count=len(guards)))
        x, y = f.cursor
        try:
            execute_sequence(op, [Click(type="click", x=x, y=y)], guard, "strict", True, False)
        finally:
            print("click", f.cursor, "sent", op.data["input_sent"], flush=True)
        require(op.data["input_sent"] is True, "delivery_unknown")
        time.sleep(0.45)

    def select(self, a: Any, skill: str, socket: int, bag_row: int) -> None:
        require(0 <= socket <= 5, "invalid_socket")
        self.main_slot = socket == 0
        matches = []
        installing = self.mode == "install"
        if installing and self.main_slot:
            matches = [y for y in range(210, 1030) if gs._digest(a[y + 13 : y + 56, 213:438]) == BLANK_LABEL]
            require(len(matches) == 1, "no_unique_empty_row")
        for y in [] if matches else rows(a):
            label = box(213, y + 13, 225, 43)
            name = read_crop(self.ctx, label.crop(a), language="ru", deadline=time.monotonic() + 2).value
            print("row", y, name)
            if name == skill:
                matches.append(y)
        require(len(matches) == 1, "skill_missing_or_ambiguous")
        y = matches[0]
        self.spec = gs.SupportSocket(row=box(68, y, 751, 170), skill=skill, socket=max(1, socket))
        self.guard = box(213, y + 13, 225, 43)
        self.label = self.guard.crop(a).copy()
        offset = (92, *gs._CENTERS)[socket]
        self.slot = (68 + offset, y + 125)
        self.slot_region = box(self.slot[0] - 24, self.slot[1] - 24, 48, 48)
        self.art = patch(a, self.slot).copy()
        if not (self.resume or installing):
            require(self.art[12:36, 12:36].std() > 20, "no_gem")
        self.art_id = gs._digest(self.art)
        self.neighbors = {
            (68 + x, y + 125): patch(a, (68 + x, y + 125)).copy() for x in (92, *gs._CENTERS) if x != offset
        }
        if self.main_slot and not installing:
            require(
                all(opening(a, pt) or gs._digest(tile) in LOCKED for pt, tile in self.neighbors.items()),
                "attached_supports_or_unknown",
            )
        if installing and not self.main_slot:
            # On resumption the source may be occupied, vacant, or awaiting recovery.
            self.bag, self.source = cell_at(bag_row, self.column)
            require(not self.source.overlaps(CURSOR_REFERENCE), "source_is_cursor_reference")
            return
        if installing:
            require(bag_row > 0 and self.vacant(a, False), "target_not_empty")
            self.started = True
        self.probes(a, bag_row, occupied=self.resume or installing)
        print("selected", skill, socket, self.slot, self.bag)

    def probes(self, a: Any, bag_row: int, *, occupied: bool) -> None:
        self.cells = cells_for(a, bag_row, occupied=occupied, column=self.column)
        self.left, self.bag, self.right = self.cells

    def empty(self, a: Any, except_at: Point | None = None) -> None:
        for pt, cell in self.cells.items():
            if pt != except_at:
                require(empty_backpack_cell(cell.crop(a)), f"cell_unverified_{pt}")

    def row(self, a: Any, *, full: bool = False) -> None:
        if self.main_slot and self.started:
            require(self.vacant(a, True), "main_row_not_empty")
            return
        require(
            gs._row_chrome(a, 68, self.spec.row.top) and np.array_equal(self.guard.crop(a), self.label),
            "skill_changed",
        )
        for pt, original in self.neighbors.items():
            current = patch(a, pt)
            require(
                np.array_equal(current, original)
                if full
                else np.array_equal(current[12:36, 12:36], original[12:36, 12:36]),
                "neighbor_changed",
            )

    def installed(self, *, initial: bool = False) -> Frame:
        a = self.see(HOME).pixels
        self.row(a, full=True)
        self.empty(a)
        require(
            gs._digest(patch(a, HOME)) == CLEAR and gs._digest(patch(a, self.slot)) == self.art_id,
            "installed_state_unverified",
        )
        f = self.see(self.slot)
        name = self.read_name(f.pixels, SLOT_TITLE)
        if initial:
            self.name_id = gs._digest(name)
        else:
            require(gs._digest(name) == self.name_id, "gem_name_changed")
        self.empty(f.pixels)
        require(gs._digest(patch(f.pixels, self.slot)) == self.art_id, "wrong_socket")
        print("installed", self.spec.skill, 0 if self.main_slot else self.spec.socket, gs._digest(name)[:12])
        return f

    def read_name(self, a: Any, region: Rectangle) -> Any:
        return skill_title(a, region) if self.main_slot else title(a, region)

    def vacant(self, a: Any, held: bool) -> bool:
        if self.main_slot:
            row = self.spec.row.crop(a)
            if gs._digest(row) == "22dde69c45c4316a919cbe441fc43160b955ff02c30f6dde5906b1a47b52ff1c":  # pragma: allowlist secret -- native empty row
                return True
            return (
                _empty_gem_row(row, settle=True)
                or gs._digest(row[_gem_row_stable_pixels(fringe=True)])
                == "f8627d6bbcf3ac9edffec76e5fd4be43e8a9dd1abd123ffb19917b709df6b70b"  # pragma: allowlist secret -- native empty main socket
            )
        return (
            opening(a, self.slot)
            or gs.support_socket_geometry(self.spec.row.crop(a), self.spec, held=held) is not None
        )

    def empty_phase(self, pt: Point) -> Frame:
        deadline = time.monotonic() + 3
        while True:
            f = self.see(pt)
            self.row(f.pixels)
            self.empty(f.pixels, pt)
            if self.vacant(f.pixels, True):
                return f
            require(time.monotonic() < deadline, "socket_not_empty")
            time.sleep(0.06)

    def held(self, returning: bool) -> Any:
        samples = []
        for pt in (self.left, self.right):
            a = self.empty_phase(pt).pixels
            sprite = patch(a, pt)
            require(sprite.mean() > 18 and sprite.std() > 20, "no_held_gem")
            samples.append(sprite)
        match(samples[0], samples[1], 0.99)
        if returning and self.mode == "install":
            moved_from_cell(self.stored, samples[0])
        elif returning:
            require(gs._digest(samples[0]) == self.sprite_id, "different_held_item")
        return samples[0]

    def pickup(self, *, inspect_only: bool = False) -> None:
        f = self.see(HOME)
        self.row(f.pixels, full=True)
        self.empty(f.pixels, self.bag)
        require(gs._digest(patch(f.pixels, HOME)) == CLEAR, "cursor_not_clear")
        deposited = patch(f.pixels, self.bag)
        require(deposited.std() > 20 and self.vacant(f.pixels, False), "empty_socket_unverified")
        if self.resume:
            require(gs._digest(deposited) == self.bag_art, "different_deposit")
        f = self.see(self.bag)
        self.row(f.pixels)
        require(self.vacant(f.pixels, False), "socket_changed")
        name = self.read_name(f.pixels, BAG_TITLE)
        if self.mode == "install":
            self.name_id = gs._digest(name)
            self.stored = deposited.copy()
            if self.main_slot:
                x, y = skill_anchor(f.pixels, BAG_TITLE)
                reading = read_crop(
                    self.ctx,
                    f.pixels[y + 8 : y + 43, x + 90 : x + 550],
                    language="ru",
                    deadline=time.monotonic() + 2,
                )
                require(reading.value == self.spec.skill, "unexpected_main_skill")
            else:
                require(
                    compatible(self.ctx, f.pixels, self.spec.skill, self.bag[0]), "compatibility_unverified"
                )
        else:
            require(gs._digest(name) == self.name_id, "gem_name_changed")
        require(
            np.array_equal(deposited[12:36, 12:36], patch(f.pixels, self.bag, 12)), "deposit_core_changed"
        )
        match(deposited[6:42,6:42],patch(f.pixels,self.bag,18),.95)
        if self.checkpoint is not None and not self.resume:
            save_receipt(
                self.checkpoint,
                dict(target=self.identity(), name=self.name_id, art=self.art_id, sprite=self.sprite_id,
                     bag_art=gs._digest(deposited)),
                create=True,
            )
        print("inventory gem verified", self.name_id[:12])
        if self.mode == "remove" or inspect_only:
            self.see(HOME)
            return
        if self.mode == "install":
            # OCR may have allowed the observed panel or tooltip to go stale.
            fresh = self.see(self.bag)
            self.row(fresh.pixels)
            require(
                self.vacant(fresh.pixels, False)
                and gs._digest(self.read_name(fresh.pixels, BAG_TITLE)) == self.name_id
                and np.array_equal(patch(f.pixels, self.bag), patch(fresh.pixels, self.bag)),
                "source_changed",
            )
            f = fresh
        if self.main_slot:
            self.empty_header = self.guard.crop(f.pixels).copy()
        if self.checkpoint is not None:
            receipt = json.loads(self.checkpoint.read_text(encoding="utf-8"))
            require(not receipt.get("pickup_attempted"), "legacy_pickup_already_attempted_no_replay")
            save_receipt(self.checkpoint, dict(receipt, pickup_attempted=True))
        self.click(f, box(380, 85, 105, 20) if self.main_slot else self.guard)

    def install(self) -> None:
        self.sprite = self.held(True)
        f = self.see(self.slot)
        if self.main_slot:
            require(np.array_equal(self.empty_header, self.guard.crop(f.pixels)), "main_header_changed")
        else:
            self.row(f.pixels)
        self.empty(f.pixels)
        carried(self.sprite, patch(f.pixels, self.slot))
        self.click(f, box(380, 85, 105, 20) if self.main_slot else self.guard)
        self.started = False
        if self.mode == "install":
            a = self.see(HOME).pixels
            require(patch(a, self.slot, 12).std() > 20 and not self.vacant(a, False), "placement_unverified")
            self.art_id = gs._digest(patch(a, self.slot))
            if self.main_slot:
                self.label = self.guard.crop(a).copy()
                require(
                    read_crop(self.ctx, self.label, language="ru", deadline=time.monotonic() + 2).value
                    == self.spec.skill,
                    "placed_wrong_skill",
                )
                self.neighbors = {pt: patch(a, pt).copy() for pt in self.neighbors}
        self.installed()
        self.see(HOME)
        print("installation verified" if self.mode == "install" else "roundtrip verified")

    def support_name(self, a: Any, region: Rectangle) -> tuple[str, str]:
        line = title_line(a, region)
        name = read_crop(self.ctx, line, language="ru", deadline=time.monotonic() + 2).value
        require(isinstance(name, str) and name, "support_name_unconfirmed")
        return name, gs._digest(glyphs(ink(line)))

    def confirmed_slot(self, a: Any, expected: str, name_id: str | None) -> str | None:
        if self.vacant(a, False):
            return None
        # Hover the exact selected socket and check its interior, not compatibility glow.
        f = self.see(self.slot)
        interior = gs.support_socket_interior(self.slot_region)
        sprite = interior.crop(f.pixels)
        require(sprite.std() > 20 and np.array_equal(sprite, interior.crop(a)), "slot_art_changed")
        name, glyph_id = self.support_name(f.pixels, SLOT_TITLE)
        require(name == expected and (name_id is None or glyph_id == name_id), "target_has_different_gem")
        settled = self.see(HOME).pixels
        self.row(settled, full=True)
        require(
            gs._digest(patch(settled, HOME)) == CLEAR
            and empty_backpack_cell(self.source.crop(settled))
            and np.array_equal(interior.crop(settled), sprite),
            "installed_state_unverified",
        )
        return glyph_id

    def source_witness(self, home: Frame, expected: str | None, *, copy: bool) -> tuple[Frame, str, str, Any]:
        deposited = patch(home.pixels, self.bag)
        require(deposited.std() > 20 and self.vacant(home.pixels, False), "empty_socket_unverified")
        f = self.see(self.bag)
        self.row(f.pixels)
        name, name_id = self.support_name(f.pixels, BAG_TITLE)
        require(expected is None or name == expected, "source_has_different_gem")
        require(compatible(self.ctx, f.pixels, self.spec.skill, self.bag[0]), "compatibility_unverified")
        if copy:
            parked = self.see(HOME)
            self.row(parked.pixels, full=True)
            self.empty(parked.pixels, self.bag)
            require(gs._digest(patch(parked.pixels, HOME)) == CLEAR
                    and np.array_equal(patch(parked.pixels, self.bag), deposited), "source_changed")
            require(self.copy_support(self.bag, self.guard) == name, "support_copy_mismatch")
            # Strict inspection parks the pointer after copying. Rebind locally
            # and verify the unhovered source under the original foreground.
            self.pos = self.target.cursor()
            restored = self.see(HOME).pixels
            self.row(restored, full=True)
            self.empty(restored, self.bag)
            require(gs._digest(patch(restored, HOME)) == CLEAR
                    and np.array_equal(patch(restored, self.bag), deposited), "source_changed")
        fresh = self.see(self.bag)
        self.row(fresh.pixels)
        tile = patch(fresh.pixels, self.bag)
        require(
            self.vacant(fresh.pixels, False)
            and gs._digest(self.read_name(fresh.pixels, BAG_TITLE)) == name_id
            and np.array_equal(tile, patch(f.pixels, self.bag))
            and np.array_equal(deposited[12:36, 12:36], tile[12:36, 12:36]),
            "source_changed",
        )
        match(deposited[6:42, 6:42], tile[6:42, 6:42], .95)
        return fresh, name, name_id, deposited

    def confirmed_return(self, a: Any, stored: Any, name: str, name_id: str) -> None:
        self.row(a)
        require(gs._digest(patch(a, HOME)) == CLEAR and np.array_equal(stored, patch(a, self.bag)),
                "returned_source_unverified")
        f = self.see(self.bag)
        require(self.support_name(f.pixels, BAG_TITLE) == (name, name_id), "returned_name_unverified")
        settled = self.see(HOME).pixels
        self.row(settled)
        require(gs._digest(patch(settled, HOME)) == CLEAR and np.array_equal(stored, patch(settled, self.bag)),
                "returned_source_unverified")

    def held_support(self, stored: Any) -> Any:
        samples = []
        for pt in (self.left, self.right):
            f = self.see(pt)
            self.row(f.pixels)
            self.empty(f.pixels, pt)
            sprite = patch(f.pixels, pt)
            require(sprite.mean() > 18 and sprite.std() > 20, "cursor_state_unknown")
            samples.append(sprite)
        match(samples[0], samples[1], 0.99)
        moved_from_cell(stored, samples[0])
        return samples[0]

    def transfer(self, execute: bool, skill: str, socket: int, bag_row: int) -> None:
        path = self.checkpoint
        require(not execute or path is not None, "support_install_requires_checkpoint")
        require(not self.resume or path is not None, "resume_requires_checkpoint")
        require(not self.recover or (self.resume and execute), "recover_requires_execute_and_resume")
        key = [self.hwnd, self.start.window.pid, skill, socket, bag_row, self.column]
        phases = {"pickup_pending", "held", "place_pending", "return_pending",
                  "installed", "already_installed", "returned"}
        receipt: dict[str, Any] = {"transfer": key, "phase": "ready"}
        if self.resume:
            try:
                assert path is not None
                receipt = json.loads(path.read_text(encoding="utf-8"))
                require(isinstance(receipt, dict) and receipt.get("transfer") == key, "resume_target_changed")
                require(receipt.get("phase") in phases and isinstance(receipt.get("gem"), str)
                        and isinstance(receipt.get("name"), str), "invalid_transfer_receipt")
            except (OSError, ValueError, TypeError) as exc:
                raise FrameRefusal("invalid_transfer_receipt") from exc
        elif path is not None:
            require(not path.exists() and path.parent.is_dir(), "invalid_checkpoint")
        expected = receipt.get("gem", self.expected_gem)
        require(self.expected_gem in (None, expected), "resume_gem_changed")

        def record(phase: str, *, create: bool = False, **evidence: Any) -> None:
            receipt.update(phase=phase, **evidence)
            if execute:
                assert path is not None
                save_receipt(path, receipt, create=create)

        def complete(phase: str, gem: str, name_id: str, *, create: bool = False) -> None:
            ggg = self.ggg_gem if self.ggg_gem is not None else receipt.get("ggg_gem")
            discrepancy = None if ggg is None or ggg == gem else {"client": gem, "ggg": ggg}
            record(phase, create=create, gem=gem, name=name_id, ggg_gem=ggg, ggg_discrepancy=discrepancy)
            print(json.dumps({"phase": phase, "skill": skill, "socket": socket, "gem": gem,
                              "ggg_discrepancy": discrepancy}, ensure_ascii=False))

        home = self.see(HOME)
        self.select(home.pixels, skill, socket, bag_row)
        self.row(home.pixels, full=True)
        phase = receipt["phase"]
        if phase == "returned":
            print("already returned; no input")
            return
        clear = gs._digest(patch(home.pixels, HOME)) == CLEAR
        source_empty = empty_backpack_cell(self.source.crop(home.pixels))
        if clear and source_empty and not self.vacant(home.pixels, False):
            require(expected is not None, "target_not_empty")
            name_id = self.confirmed_slot(home.pixels, expected, receipt.get("name"))
            require(name_id is not None, "installed_state_unverified")
            # The client can show that crafting (or another actor) placed the gem,
            # but we cannot attribute that placement to this script.
            completion = "installed" if phase in ("place_pending", "installed") else "already_installed"
            complete(completion, expected, name_id, create=not self.resume)
            return
        require(phase not in ("installed", "already_installed"), "completed_transfer_changed_no_replay")

        if phase == "ready":
            require(clear, "cursor_not_clear")
            require(not source_empty and self.vacant(home.pixels, False), "target_not_empty_or_source_missing")
            self.probes(home.pixels, bag_row, occupied=True)
            f, gem, name_id, stored = self.source_witness(home, expected, copy=execute)
            if not execute:
                self.see(HOME)
                print("preflight verified; no click")
                return
            record("pickup_pending", create=True, gem=gem, name=name_id,
                   art=stored.tobytes().hex(), ggg_gem=self.ggg_gem)
            self.click(f, self.guard, self.source)
            home = self.see(HOME)
            phase = "pickup_pending"
            clear = gs._digest(patch(home.pixels, HOME)) == CLEAR
            source_empty = empty_backpack_cell(self.source.crop(home.pixels))
        else:
            try:
                stored = np.frombuffer(bytes.fromhex(receipt["art"]), dtype=np.uint8).reshape((48, 48, 3))
            except (KeyError, TypeError, ValueError) as exc:
                raise FrameRefusal("invalid_transfer_receipt") from exc
            gem, name_id = receipt["gem"], receipt["name"]

        if not source_empty:
            if phase == "return_pending" and clear:
                self.confirmed_return(home.pixels, stored, gem, name_id)
                record("returned")
                print("return verified; no replay")
                return
            raise FrameRefusal("source_not_empty_no_replay")
        require(not clear, "cursor_empty_effect_unknown_no_replay")
        self.probes(home.pixels, bag_row, occupied=False)
        self.sprite = self.held_support(stored)
        if phase == "return_pending":
            raise FrameRefusal("return_already_attempted_no_replay")
        if phase == "pickup_pending":
            record("held")
        if not self.recover and (not execute or phase == "place_pending"):
            print("held gem and empty source verified; use --resume --execute --recover to return without replay")
            require(not execute, "placement_already_attempted_no_replay")
            return
        if self.recover:
            f = self.see(self.bag)
            self.row(f.pixels)
            self.empty(f.pixels, self.bag)
            carried(self.sprite, patch(f.pixels, self.bag))
            record("return_pending")
            self.click(f, self.guard, self.source)
            self.confirmed_return(self.see(HOME).pixels, stored, gem, name_id)
            record("returned")
            print("return verified")
            return

        try:
            self.empty_phase(self.right)
        except FrameRefusal as exc:
            if str(exc) == "socket_not_empty":
                print("target unverified; use --resume --execute --recover to recheck a return")
            raise
        f = self.see(self.slot)
        self.row(f.pixels)
        self.empty(f.pixels)
        carried(self.sprite, patch(f.pixels, self.slot))
        record("place_pending")
        self.click(f, self.guard, gs.support_socket_interior(self.slot_region))
        deadline = time.monotonic() + 1.5
        while True:
            a = self.see(HOME).pixels
            self.row(a, full=True)
            if (gs._digest(patch(a, HOME)) == CLEAR and empty_backpack_cell(self.source.crop(a))
                    and self.confirmed_slot(a, gem, name_id) == name_id):
                complete("installed", gem, name_id)
                return
            require(time.monotonic() < deadline, "placement_unverified")
            time.sleep(.06)

    def run(self, execute: bool, skill: str, socket: int, bag_row: int) -> None:
        require(self.mode in ("roundtrip", "remove", "install"), "invalid_mode")
        if self.mode == "install" and socket:
            self.transfer(execute, skill, socket, bag_row)
            return
        require(not (self.recover or self.expected_gem is not None or self.ggg_gem is not None),
                "support_install_options_only")
        require(
            not (self.mode == "install" and self.checkpoint)
            and (not self.resume or self.mode == "roundtrip"),
            "invalid_checkpoint_mode",
        )
        a = self.see(HOME).pixels
        self.select(a, skill, socket, bag_row)
        if self.mode == "install":
            self.pickup(inspect_only=not execute)
            if execute:
                self.install()
            return
        if self.resume:
            require(
                execute and not self.main_slot and self.checkpoint is not None and bool(bag_row),
                "resume_requires_explicit_target",
            )
            assert self.checkpoint is not None
            state = json.loads(self.checkpoint.read_text(encoding="utf-8"))
            require(state["target"] == self.identity(), "resume_target_changed")
            require(not state.get("pickup_attempted"), "legacy_pickup_already_attempted_no_replay")
            self.name_id, self.art_id, self.sprite_id = state["name"], state["art"], state["sprite"]
            self.bag_art = state["bag_art"]
            self.started = True
            self.pickup()
            self.install()
            return
        require(
            self.checkpoint is None
            or (not self.main_slot and not self.checkpoint.exists() and self.checkpoint.parent.is_dir()),
            "invalid_checkpoint",
        )
        f = self.installed(initial=True)
        if not execute:
            self.see(HOME)
            return
        self.click(f, box(2046, 84, 140, 24))
        self.started = True
        self.sprite = self.held(False)
        self.sprite_id = gs._digest(self.sprite)
        f = self.empty_phase(self.bag)
        match(self.sprite, patch(f.pixels, self.bag), 0.99)
        self.click(f, box(380, 85, 105, 20) if self.main_slot else self.guard)
        self.pickup()
        if self.mode != "remove":
            self.install()

    def identity(self) -> list[Any]:
        return [
            self.hwnd,
            self.start.window.pid,
            self.spec.skill,
            self.spec.socket,
            list(self.bag),
            gs._digest(self.label),
            *[gs._digest(z) for z in self.neighbors.values()],
        ]


def desktop(
    hwnd: int,
    pid: int,
    execute: bool,
    skill: str,
    socket: int,
    bag_row: int,
    renew: Callable[[], None],
    copy_support: Callable[[Point, Rectangle], str],
    checkpoint: Path | None,
    resume: bool,
    mode: str,
    column: int,
    expected_gem: str | None,
    ggg_gem: str | None,
    recover: bool,
) -> None:
    windows = PyWin32WindowBackend(module_loader=importlib.import_module)
    topology = DisplayTopologyService(enumerate_fn=enumerate_monitors)
    lease = ControlLeaseManager()
    registry = HeldInputRegistry()
    engine = VerifiedActionEngine(
        topology=topology,
        resolver=CoordinateResolver(),
        lease=lease,
        registry=registry,
        target_guard=TargetGuard(active_window_fn=windows.active_window, hit_test_fn=windows.hit_test),
        verify_fn=_action_engine_verify_fn,
    )
    with windows.physical_capture_coordinates():
        capture = MssCaptureBackend()
        events = ForegroundEvents()
        try:
            ctx = ToolContext(
                policy=RuntimePolicy(input_enabled=True),
                backends=dict(
                    windows=windows,
                    active_window=windows.active_window,
                    hit_test=windows.hit_test,
                    display_topology=topology,
                    control_lease=lease,
                    input_registry=registry,
                    action_engine=engine,
                    input=SendInputBackend(),
                    capture=capture,
                    foreground_events=events,
                ),
            )
            token = lease.acquire(owner="roundtrip", ttl_ms=55000)["lease"]["token"]
            try:
                trial = Trial(ctx, token, hwnd, pid, renew)
                trial.copy_support = copy_support
                trial.column = column
                trial.mode = mode
                trial.checkpoint, trial.resume = checkpoint, resume
                trial.expected_gem, trial.ggg_gem, trial.recover = expected_gem, ggg_gem, recover
                trial.run(execute, skill, socket, bag_row)
            finally:
                lease.release(token=token)
        finally:
            events.close()
            capture.close()


_SERVER_REASONS = {
    "busy": "Wait until the desktop is idle; then inspect the client before resuming.",
    "desktop_busy": "Wait until the desktop is idle; then inspect the client before resuming.",
    "desktop_stopping": "Reconnect once the server is available; inspect the client before resuming.",
    "no_image": "Check that the game is foreground and unobstructed; obtain a fresh observation.",
    "capture_unavailable": "Check that the game is foreground and unobstructed; obtain a fresh observation.",
    "image_unavailable": "Check that the game is foreground and unobstructed; obtain a fresh observation.",
    "connection_lost": "Reconnect and inspect the client. If a receipt exists, use --resume; never replay a click.",
    "request_timeout": "Check the server and inspect the client. If a receipt exists, use --resume.",
    "clipboard_owner_unavailable": "Check the game and clipboard owner; do not relax strict source verification.",
}
_SAFE_NEXT = "Inspect the client. If a receipt exists, use --resume; never replay a click."


class ServerRefusal(FrameRefusal):
    def __init__(self, stage: str, reason: object):
        # Never echo server-supplied error text or tool arguments.
        if not isinstance(reason, str) or reason not in _SERVER_REASONS:
            reason = "server_request_failed"
        super().__init__(f"{stage}: {reason}. {_SERVER_REASONS.get(reason, _SAFE_NEXT)}")


async def call_server(session: Any, name: str, stage: str, **kwargs: Any) -> dict[str, Any]:
    try:
        result = await session.call_tool(name, kwargs)
    except TimeoutError:
        raise ServerRefusal(stage, "request_timeout") from None
    except Exception:
        # MCP/HTTP exceptions can include the URI, request body or credentials.
        raise ServerRefusal(stage, "connection_lost") from None

    envelope = result.structuredContent
    if not isinstance(envelope, dict):
        raise ServerRefusal(stage, "server_request_failed")
    reason = envelope.get("error") or envelope.get("reason")
    if result.isError or envelope.get("status") != "ok" or reason:
        raise ServerRefusal(stage, reason or envelope.get("status"))

    data = envelope.get("data")
    if not isinstance(data, dict):
        raise ServerRefusal(stage, "server_request_failed")
    reason = data.get("error") or data.get("reason")
    if data.get("status") in ("busy", "error", "no_image", "unavailable") or reason in (
        "busy", "desktop_busy", "no_image", "capture_unavailable", "image_unavailable",
    ):
        raise ServerRefusal(stage, reason or data["status"])
    return data


async def main(
    hwnd: int,
    pid: int,
    execute: bool = False,
    skill: str = "Покров",
    socket: int = 2,
    bag_row: int = 0,
    checkpoint: Path | None = None,
    resume: bool = False,
    mode: str = "roundtrip",
    column: int = 11,
    expected_gem: str | None = None,
    ggg_gem: str | None = None,
    recover: bool = False,
) -> None:
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    async with (
        streamable_http_client("http://127.0.0.1:8767/mcp") as (r, w, _),
        ClientSession(r, w) as session,
    ):
        try:
            await session.initialize()
        except Exception:
            raise ServerRefusal("connect", "connection_lost") from None

        async def call(name: str, stage: str, **kwargs: Any) -> dict[str, Any]:
            return await call_server(session, name, stage, **kwargs)

        async def idle() -> None:
            state = await call("input_status", "input preflight")
            if state.get("status") != "ok":
                raise ServerRefusal("input preflight", "server_request_failed")
            require(state.get("recovery_pending") is False and not any(state["held_inputs"]["counts"].values()),
                    "server_input_recovery_required")

        lease = await call("control_lease_acquire", "acquire control", owner="poe2-roundtrip", ttl_ms=60000)
        if lease.get("status") != "acquired":
            raise ServerRefusal("acquire control", lease.get("reason"))
        token = lease["lease"]["token"]
        loop = asyncio.get_running_loop()

        async def renew_server() -> None:
            reply = await call("control_lease_acquire", "renew control", owner="poe2-roundtrip",
                               ttl_ms=60000, renew_token=token)
            if reply.get("status") != "renewed":
                raise ServerRefusal("renew control", reply.get("reason"))
            await idle()

        def wait_for_server(request: Any, stage: str, timeout: int) -> Any:
            future = asyncio.run_coroutine_threadsafe(request, loop)
            try:
                return future.result(timeout=timeout)
            except TimeoutError:
                raise ServerRefusal(stage, "request_timeout") from None
            finally:
                future.cancel()

        def renew() -> None:
            wait_for_server(renew_server(), "renew control", 2)

        async def strict_copy(pt: Point, guard: Rectangle) -> str:
            await renew_server()
            observed = await call("observe", "observe source", hwnd=hwnd, compact=True)
            # Compact observation intentionally omits the image block. A live
            # frame ID, not a screenshot attachment, is what the copy needs.
            frame_id = observed.get("frame_id")
            if not isinstance(frame_id, str) or not frame_id:
                raise ServerRefusal("observe source", "no_image")
            require(observed.get("hwnd") == hwnd and observed.get("process_id") == pid
                    and observed.get("origin") == [0, 0], "wrong_copy_target")
            result = await call(
                "inspect_item", "strict source copy", frame_id=frame_id, x=pt[0], y=pt[1], guard=guard.model_dump(),
                control_lease_token=token, guard_mode="strict", allow_ownerless=False, compact=True,
            )
            item = result.get("item")
            if not (result.get("text_status") == "ok" and result.get("usable") is True
                    and result.get("owner_verified") is True and isinstance(item, dict)
                    and item.get("item_class", "").casefold() == "камни поддержки"
                    and isinstance(item.get("name"), str)):
                raise ServerRefusal("strict source copy", result.get("text_status"))
            return item["name"]

        def copy_support(pt: Point, guard: Rectangle) -> str:
            return wait_for_server(strict_copy(pt, guard), "strict source copy", 5)

        async def release() -> None:
            reply = await call("control_lease_release", "release control", token=token)
            if reply.get("status") != "released":
                raise ServerRefusal("release control", "server_request_failed")
            print("server lease released")

        try:
            await idle()
            await asyncio.to_thread(
                desktop, hwnd, pid, execute, skill, socket, bag_row, renew, copy_support, checkpoint, resume, mode, column,
                expected_gem, ggg_gem, recover,
            )
        except BaseException:
            try:
                await release()
            except ServerRefusal as exc:
                print(exc, file=sys.stderr)
            raise
        else:
            await release()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog='PowerShell: $game = Get-Process PathOfExileSteam; python scripts/poe2_support_roundtrip.py '
               '--hwnd $game.MainWindowHandle --pid $game.Id --mode install --skill "Покров" '
               '--socket 2 --bag-row 3 --gem "Ясность ума I" --checkpoint transfer.json',
    )
    parser.add_argument("--hwnd", type=int, required=True)
    parser.add_argument("--pid", type=int, required=True)
    parser.add_argument(
        "--execute", action="store_true",
        help="Enable clicks and strict Ctrl+C source inspection (overwrites the clipboard).",
    )
    parser.add_argument("--skill", default="Покров")
    parser.add_argument("--socket", type=int, choices=range(0, 6), default=2)
    parser.add_argument("--bag-row", type=int, choices=range(1, 6), default=0)
    parser.add_argument("--checkpoint", type=Path)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--recover", action="store_true", help="Return only a proven held support to its empty source.")
    parser.add_argument("--gem", help="Exact client title including rank; required to recognize a crafted auto-insert.")
    parser.add_argument("--ggg-gem", help="Externally observed title for the same GGG socket; pass '' for empty.")
    parser.add_argument("--mode", choices=("roundtrip", "install", "remove"), default="roundtrip")
    parser.add_argument("--column", type=int, choices=range(1, 13), default=11)
    opts = parser.parse_args()
    from anyio import BrokenResourceError, ClosedResourceError, EndOfStream
    from httpx import HTTPError
    from mcp.shared.exceptions import McpError

    def report_failures(error: BaseException) -> None:
        if isinstance(error, BaseExceptionGroup):
            for nested in error.exceptions:
                report_failures(nested)
        elif isinstance(error, ServerRefusal):
            print(error, file=sys.stderr)
        else:
            reason = str(error)
            if not re.fullmatch(r"[a-z][a-z0-9_]{0,80}", reason):
                reason = "desktop_precondition_failed"
            print(f"transfer: {reason}. {_SAFE_NEXT}", file=sys.stderr)

    failed = False
    try:
        asyncio.run(
            main(
                opts.hwnd,
                opts.pid,
                opts.execute,
                opts.skill,
                opts.socket,
                opts.bag_row,
                opts.checkpoint,
                opts.resume,
                opts.mode,
                opts.column,
                opts.gem,
                opts.ggg_gem,
                opts.recover,
            )
        )
    except* FrameRefusal as errors:
        report_failures(errors)
        failed = True
    except* (OSError, HTTPError, McpError, BrokenResourceError, ClosedResourceError, EndOfStream):
        print(ServerRefusal("desktop or server session", "connection_lost"), file=sys.stderr)
        failed = True
    if failed:
        raise SystemExit(1)
