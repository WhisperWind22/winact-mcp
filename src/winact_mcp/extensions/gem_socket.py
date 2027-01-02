"""Read-only evidence for unlocked support sockets in a populated skills row."""

from collections.abc import Callable
from functools import cache
from hashlib import sha256
import time
from typing import Annotated, Any, Protocol

from pydantic import BaseModel, ConfigDict, Field, field_validator

from winact_mcp.backends.capture import CaptureRegion
from winact_mcp.core import input_service as inputs
from winact_mcp.core.checked_action import CheckedAction
from winact_mcp.core.frame_target import same_pixels
from winact_mcp.extensions.poe2 import matches_process
from winact_mcp.ocr.reading import Language, normalize_text, read_crop
from winact_mcp.state.frames import Frame, FrameRefusal, Rectangle


class SupportSocket(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    row: Rectangle = Field(description="Full native 751×170 skills row in frame coordinates.")
    socket: int = Field(ge=1, le=5, description="One-based support socket from left to right; excludes the main skill.")
    skill: str = Field(min_length=1, max_length=96, description="Exact displayed name of the installed main skill.")


class SupportSockets(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    row: Rectangle = Field(description="Full native 751×170 skills row in frame coordinates.")
    sockets: list[Annotated[int, Field(ge=1, le=5)]] = Field(
        min_length=1, max_length=5, description="Distinct one-based support sockets; excludes the main skill.",
    )
    skill: str = Field(min_length=1, max_length=96, description="Exact displayed name of the installed main skill.")

    @field_validator("sockets")
    @classmethod
    def distinct_sockets(cls, sockets: list[int]) -> list[int]:
        if len(set(sockets)) != len(sockets):
            raise ValueError("support socket positions must be distinct")
        return sockets


def support_socket_interior(socket: Rectangle) -> Rectangle:
    """Derive an effect crop, not a substitute for full-socket target evidence."""
    width, height = max(1, socket.width // 2), max(1, socket.height // 2)
    x, y = socket.center
    return Rectangle(left=x - width // 2, top=y - height // 2, width=width, height=height)


def socket_regions(socket: Rectangle) -> dict[str, Any]:
    return {"socket_region": socket.model_dump(),
            "socket_effect_region": support_socket_interior(socket).model_dump()}


class SkillReader(Protocol):
    """None means that the name and the visual state after OCR are verified."""

    def __call__(self, frame: Frame, row: Rectangle, label: Rectangle, expected: str, /, *,
                 pose_regions: tuple[Rectangle, ...] = ()) -> str | None: ...

# Exact native painted row chrome; the name and all item icons are outside
# these crops. Scroll changes y, not the layout or the relative socket order.
_BUTTONS = frozenset({
    "8044fa3108190a153dd7fa6af03c7cd8fb91c1113dd0d1d042fb361fb61752e0",  # pragma: allowlist secret -- UI pixel digest
    "1059e8d3f1c3cc61f6bd6f658608db9853daa06698a3c621b1afa06d8fd140be",  # pragma: allowlist secret -- UI pixel digest
})
_RIGHT_EDGES = frozenset({
    "ce78d1e641690ed20421e2daff8944bce89b056833447b3658efa2a66fdce735",  # pragma: allowlist secret -- UI pixel digest
    "db9e1b7879a48c002d7b8f633b857cd1cd32b3306db188517ee6b4f7dff59f6b",  # pragma: allowlist secret -- UI pixel digest
    "63e66dec296653b1649809dc471ba7e761cb29b87ea1818316bb92a108afff7c",  # pragma: allowlist secret -- UI pixel digest
})
# Full 48×48 unlocked rim and its empty interior, including observed
# engravings. No calibration for number 5 or for dark, locked sockets.
_EMPTY_UNLOCKED = {
    1: ("d17fbbfdec2456904aa13b68e5a68f5665ae8a81c8a6c180f5beffeffd09c573",),  # pragma: allowlist secret -- UI pixel digest
    # Additional native rim observed on a two-support row.
    2: ("77515c6b4feb17a406e82391b9e39aed0cd95292067920e9e746ef8e631cc00e",  # pragma: allowlist secret -- UI pixel digest
        "a21bdc1bf9787e11fd62ce3593865e46dd9ae95a38eb8a766e74f557c3911a3b"),  # pragma: allowlist secret -- UI pixel digest
    3: ("398bf364a45d4f30cf2cb5ecf4a26ca530d8feb632d45d8872bafd0af12e2873",  # pragma: allowlist secret -- UI pixel digest
        "3387dd6f5327688e14085193712f1f46904b30868e27165c4f6b3955abb8cfd4",  # pragma: allowlist secret -- UI pixel digest
        "725580180b40c615ce477a71a4fdfe9eed0f863a9ff0fb595752016be8024d28"),  # pragma: allowlist secret -- UI pixel digest
    4: ("81e58866abf20ca1b0fd3483d587a8ec1a432c0a9ecd944cd8a869c71edb8392",  # pragma: allowlist secret -- UI pixel digest
        "d084d70e2040b16ebc54866c3ba441b888648703d2e39f461c81eded1d4bd9b8"),  # pragma: allowlist secret -- UI pixel digest
}
# A pulse can reach (x=0, y=6), the outermost antialiased boundary
# pixel. Keep the rest of the positive empty disk exact, including the
# opening and its rim; check this one sample against its calibrated RGB.
# Number 5 and dark/closed decorations have no positive template.
_GOLD = "309a62784ee3a469d0fbc4d8294dec364148e4399afb3c74712755f9f0cbb084"  # pragma: allowlist secret -- UI pixel digest
_ENGRAVED = "c024ddcef7b187e2d4211decb50df89165b9ec7b526a286177b538d80bfe2495"  # pragma: allowlist secret -- UI pixel digest
_BRONZE = "ef00ebfdd520feecf8266e6cb79a63f5a396ea4f8ecb2eee6ca5d9393115c49c"  # pragma: allowlist secret -- UI pixel digest
_SILVER = "c0a3e6148331fa49b633c6bd5d77024a5e7871bb8f41bb5e38a6c809ec71830f"  # pragma: allowlist secret -- UI pixel digest
_RIM_EDGE = {_GOLD: (64, 58, 50), _ENGRAVED: (44, 43, 37), _BRONZE: (48, 47, 40), _SILVER: (91, 91, 91)}
_HELD_EMPTY_STYLES = {1: (_GOLD,), 2: (_GOLD,), 3: (_ENGRAVED, _BRONZE, _SILVER), 4: (_BRONZE, _SILVER)}
# Observed phases of socket 2 on a two-support row. All include
# the complete disk, including the two changing antialiased rim pixels.
_SECOND_DISKS = frozenset({
    "3c1cf23f0aef15560605d7d7786473a8b21d0e89c7a3ca0e2c3164544e86a85e",  # pragma: allowlist secret -- UI pixel digest
    "af7175c47421aafbfcad54a8876a34918c089ddec832e30dbc4906862a388994",  # pragma: allowlist secret -- UI pixel digest
    "50eaee9a8d2c87767d0ff65ade70dc5143ba8880617428fd943360a0ddf19881",  # pragma: allowlist secret -- UI pixel digest
})
_CENTERS = (216, 323, 429, 535, 643)
# Native window coordinates; exact panel chrome, never skill or item art.
_INVENTORY_TITLE = (2046, 84, 140, 24, "1238ec09d463ec099e166d7a755dde2a8e5fddaa53eece606c56e6a5f1a14b4f")  # pragma: allowlist secret -- UI pixel digest
_SKILLS_INVENTORY_CHROME = (
    (374, 84, 140, 24, "95e6bec283aec5f582dae3e341dc6c60cfcdad1d9025a979acb2461f9a60d5b1"),  # pragma: allowlist secret -- UI pixel digest
    _INVENTORY_TITLE,
    (22, 130, 840, 36, "5f6566b085d907a33e6c162bcd608e97cb8c6cf8cfb0e34eeebb8c2f0a9da83b"),  # pragma: allowlist secret -- UI pixel digest
)


def _digest(pixels: Any) -> str:
    return sha256(pixels.tobytes()).hexdigest()


@cache
def _socket_disk() -> Any:
    import numpy as np

    y, x = np.ogrid[:48, :48]
    return (x - 24)**2 + (y - 24)**2 <= 30**2


@cache
def _socket_stable_disk() -> Any:
    mask = _socket_disk().copy()
    mask[6, 0] = False
    return mask


def _held_empty_style(tile: Any, socket: int) -> str | None:
    styles = _HELD_EMPTY_STYLES.get(socket)
    if styles is None:
        return None
    signature = _digest(tile[_socket_stable_disk()])
    if signature not in styles:
        if socket == 2 and _digest(tile[_socket_disk()]) in _SECOND_DISKS:
            return "second_socket_rim"
        return None
    edge = tile[6, 0]
    # Preserve the boundary sample too, within one measured RGB code step.
    return (signature if all(abs(int(actual)-expected) <= 1
                             for actual, expected in zip(edge, _RIM_EDGE[signature], strict=True)) else None)


def _row_chrome(pixels: Any, x: int, y: int) -> bool:
    return (_digest(pixels[y+12:y+60, x+8:x+32]) in _BUTTONS
            and _digest(pixels[y+60:y+92, x+680:x+728]) in _RIGHT_EDGES)


def inventory_title_guard(frame: Frame) -> Rectangle | None:
    window, region = frame.window.bounds, frame.region
    if (window.width, window.height) != (2560, 1440) or not matches_process(frame.window.process):
        return None
    x, y, width, height, signature = _INVENTORY_TITLE
    left, top = x + window.left - region.left, y + window.top - region.top
    if min(left, top) < 0 or left + width > region.width or top + height > region.height:
        return None
    box = Rectangle(left=left, top=top, width=width, height=height)
    return box if _digest(box.crop(frame.pixels)) == signature else None


def skills_inventory_guards(frame: Frame) -> tuple[Rectangle, ...]:
    """Recognize native G+I chrome before lending a skills-row scan guard."""
    if not matches_process(frame.window.process):
        return ()
    window, region = frame.window.bounds, frame.region
    if (window.width, window.height) != (2560, 1440):
        return ()
    dx, dy = window.left-region.left, window.top-region.top
    chrome: list[Rectangle] = []
    pixels = frame.pixels
    for x, y, w, h, signature in _SKILLS_INVENTORY_CHROME:
        left, top = x+dx, y+dy
        if min(left, top) < 0 or left+w > region.width or top+h > region.height:
            return ()
        box = Rectangle(left=left, top=top, width=w, height=h)
        if _digest(box.crop(pixels)) != signature:
            return ()
        chrome.append(box)
    x = 68+dx
    if x < 0 or x+751 > region.width:
        return ()
    first = chrome[-1].top + chrome[-1].height
    last = region.height-170
    # Two adjacent rows in the native rhythm, with both chrome anchors each.
    # Use the lower row's complete header; never borrow an unresolved crop.
    for y in range(last, first+197, -1):
        if _row_chrome(pixels, x, y) and _row_chrome(pixels, x, y-198):
            return (*chrome, Rectangle(left=x, top=y, width=751, height=61))
    return ()


def _row_offset(pixels: Any) -> int | None:
    if pixels.shape != (170, 751, 3):
        raise FrameRefusal("gem_motion_invalid_layout")
    ys = [dy for dy in range(-8, 9) if _row_chrome(pixels, 0, dy)]
    return ys[0] if len(ys) == 1 else None


def _empty_socket(pixels: Any, row: Rectangle, dy: int, position: int, *, held: bool = False) -> Rectangle | None:
    signatures = _EMPTY_UNLOCKED.get(position)
    if signatures is None and not held:
        return None
    x = _CENTERS[position - 1]
    tile = pixels[101+dy:149+dy, x-24:x+24]
    if ((signatures is not None and _digest(tile) in signatures)
            or (held and _held_empty_style(tile, position) is not None)):
        return Rectangle(left=row.left+x-24, top=row.top+101+dy, width=48, height=48)
    return None


def _main_present(pixels: Any, dy: int) -> bool:
    # The header icon and the installed main socket must both be rendered.
    # A gold empty main socket plus a readable label alone is not sufficient.
    import numpy as np

    main = pixels[110+dy:142+dy, 76:108]
    icon = pixels[20+dy:50+dy, 74:107]
    return all(np.count_nonzero(crop.max(axis=2) > 75) >= 150 for crop in (main, icon))


def _skill_label(row: Rectangle, dy: int) -> Rectangle:
    return Rectangle(left=row.left+145, top=row.top+13+dy, width=225, height=43)


def _support_layout(pixels: Any, row: Rectangle, position: int | None, *, held: bool = False) -> tuple[
    tuple[int, Rectangle | None] | None, str | None
]:
    dy = _row_offset(pixels)
    if dy is None:
        return None, "gem_support_initial_geometry_unverified"
    socket = None
    if position is not None:
        socket = _empty_socket(pixels, row, dy, position, held=held)
        if socket is None:
            return None, "gem_support_initial_socket_unverified"
    if not _main_present(pixels, dy):
        return None, "gem_support_initial_row_incomplete"
    return (dy, socket), None


def _support_geometry(pixels: Any, spec: SupportSocket, held: bool) -> tuple[
    tuple[Rectangle, Rectangle] | None, str | None
]:
    layout, problem = _support_layout(pixels, spec.row, spec.socket, held=held)
    if layout is None:
        return None, problem
    dy, socket = layout
    assert socket is not None
    return (socket, _skill_label(spec.row, dy)), None


def support_socket_geometry(pixels: Any, spec: SupportSocket, *,
                            held: bool = False) -> tuple[Rectangle, Rectangle] | None:
    return _support_geometry(pixels, spec, held)[0]


def _same_support_row(before: Any, current: Any, spec: SupportSocket,
                      geometry: tuple[Rectangle, Rectangle], *, held: bool) -> bool:
    if same_pixels(before, current):
        return True
    if not held or geometry != support_socket_geometry(current, spec, held=True):
        return False
    dy = geometry[0].top - spec.row.top - 101
    if (not same_pixels(before[:61+dy], current[:61+dy])
            or not same_pixels(before[99+dy:151+dy, 68:118], current[99+dy:151+dy, 68:118])):
        return False
    mask = _socket_disk()
    for i, x in enumerate(_CENTERS, 1):
        a = before[101+dy:149+dy, x-24:x+24]
        b = current[101+dy:149+dy, x-24:x+24]
        if not same_pixels(a[mask], b[mask]):
            # A changed neighbour must remain the same known open empty
            # style; an occupied/locked/unknown disk must be exact.
            style = _held_empty_style(a, i)
            if style is None or style != _held_empty_style(b, i):
                return False
    return True


def same_held_support_row(before: Any, current: Any, spec: SupportSocket) -> bool:
    geometry = support_socket_geometry(before, spec, held=True)
    return geometry is not None and _same_support_row(before, current, spec, geometry, held=True)


def verify_support_target(before: Frame, current: Frame, spec: SupportSocket, reader: SkillReader | None, *,
                          second: Frame | None = None,
                          refresh_changed: bool = False,
                          pose_regions: tuple[Rectangle, ...] = ()) -> tuple[Rectangle | None, str | None]:
    held = second is not None
    baseline = spec.row.crop(before.pixels)
    geometry, problem = _support_geometry(baseline, spec, held)
    if geometry is None:
        return None, problem
    if second is not None and not _same_support_row(baseline, spec.row.crop(second.pixels), spec,
                                                    geometry, held=True):
        return None, "gem_support_initial_row_changed"
    if refresh_changed or not _same_support_row(baseline, spec.row.crop(current.pixels), spec, geometry, held=held):
        return None, "gem_support_refresh_row_changed"
    if reader is None:
        return None, "gem_support_ocr_unavailable"
    problem = (reader(current, spec.row, geometry[1], spec.skill, pose_regions=pose_regions)
               if pose_regions else reader(current, spec.row, geometry[1], spec.skill))
    return (geometry[0], None) if problem is None else (None, problem)


def _confirm_row_render(op: CheckedAction, row: Rectangle, dy: int, baseline: Any, candidate: Any,
                        scope: CaptureRegion, crop: Callable[[Any], Any], deadline: float) -> Frame | None:
    """Recover only a peripheral redraw, never a change to the row's evidence."""
    if dy != _row_offset(candidate):
        return None
    # Protect the entire header, both chrome marks, and the complete band
    # containing the main skill and every socket, including their edges.
    for top, bottom in ((0, 61+dy), (60+dy, 92+dy), (99+dy, 151+dy)):
        if not same_pixels(baseline[top:bottom], candidate[top:bottom]):
            return None

    frame = op.frame
    regions = (CaptureRegion(*frame.screen((row.left, row.top)), row.width, row.height),)
    for _ in range(2):
        if time.monotonic()+.05 >= deadline:
            return None
        frame.check_age()
        inputs.lease(op.context).check_expiry()
        inputs.sleep(op.context, .05)
        frame.check_age()
        if time.monotonic() >= deadline:
            return None
        inputs.lease(op.context).check_expiry()
        if reason := op.target.regions_unoccluded(frame, regions):
            raise FrameRefusal(reason)
        fresh = op.target.refresh(frame, scope, frame.cursor)
        if reason := op.target.regions_unoccluded(frame, regions):
            raise FrameRefusal(reason)
        frame.check_age()
        inputs.lease(op.context).check_expiry()
        if time.monotonic() >= deadline or not same_pixels(baseline, crop(fresh.pixels)):
            return None
    return fresh


def skill_reader(op: CheckedAction, *, held: SupportSocket | None = None,
                 budget_end: float | None = None, settle_offset: int | None = None) -> SkillReader:
    def check(frame: Frame, row: Rectangle, label: Rectangle, expected: str, *,
              pose_regions: tuple[Rectangle, ...] = ()) -> str | None:
        if not op.context.check_policy("read_regions", {}):
            raise FrameRefusal("policy_denied")
        language: Language = "ru" if any("\u0400" <= c <= "\u052f" for c in expected) else "en"
        deadline = min(op.frame.expires, time.monotonic()+1.0)
        if budget_end is not None:
            deadline = min(deadline, budget_end)
        result = read_crop(op.context, label.crop(frame.pixels), language=language, deadline=deadline)
        op.frame.check_age()
        if not isinstance(result.value, str):
            return ("gem_support_ocr_unavailable" if result.status == "unavailable"
                    else "gem_support_ocr_unconfirmed")
        if normalize_text(result.value) != normalize_text(expected):
            return "gem_support_skill_mismatch"
        scope = CaptureRegion(*op.frame.screen((row.left, row.top)), row.width, row.height)
        fresh = op.target.refresh(op.frame, frame.region if pose_regions else scope, op.frame.cursor)
        op.frame.check_age()
        if pose_regions and any(not same_pixels(box.crop(frame.pixels), box.crop(fresh.pixels))
                                for box in pose_regions):
            return "gem_support_post_ocr_held_pose_changed"
        previous = row.crop(frame.pixels)
        current = row.crop(fresh.pixels) if pose_regions else fresh.pixels
        stable = (same_held_support_row(previous, current, held) if held is not None
                  else same_pixels(previous, current))
        if not stable and settle_offset is not None:
            stable = _confirm_row_render(op, row, settle_offset, previous, current, scope,
                                         lambda pixels: pixels, deadline) is not None
        return None if stable else "gem_support_post_ocr_row_changed"

    return check


def _socket_result(socket: Rectangle | None, problem: str | None) -> dict[str, Any]:
    if socket is not None:
        return dict(target_empty=True, **socket_regions(socket))
    return dict(target_empty=None, uncertainty_reason="gem_support_socket_unverified",
                target_reason=problem or "gem_support_initial_socket_unverified")


def support_socket_evidence(op: CheckedAction, spec: SupportSocket | SupportSockets) -> dict[str, Any]:
    frame, target, row = op.frame, op.target, spec.row
    if not matches_process(frame.window.process):
        raise FrameRefusal("unsupported_process")
    if frame.foreground_generation is None:
        raise FrameRefusal("foreground_monitor_unavailable")
    regions = (CaptureRegion(*frame.screen((row.left, row.top)), row.width, row.height),)
    if reason := target.regions_unoccluded(frame, regions):
        raise FrameRefusal(reason)
    fresh = target.refresh(frame, frame.region, frame.cursor)
    baseline, current = row.crop(frame.pixels), row.crop(fresh.pixels)
    layout, problem = _support_layout(baseline, row, spec.socket if isinstance(spec, SupportSocket) else None)
    if layout is not None:
        dy, _ = layout
        budget_end = None
        if not same_pixels(baseline, current):
            budget_end = min(frame.expires, time.monotonic()+1.0)
            recovered = _confirm_row_render(op, row, dy, baseline, current, frame.region, row.crop, budget_end)
            if recovered is None:
                problem = "gem_support_refresh_row_changed"
            else:
                fresh = recovered
        if problem is None:
            reader = skill_reader(op, budget_end=budget_end, settle_offset=dy if budget_end is None else None)
            problem = reader(fresh, row, _skill_label(row, dy), spec.skill)
    if reason := target.regions_unoccluded(frame, regions):
        raise FrameRefusal(reason)
    frame.check_age()

    result: dict[str, Any] = dict(input_sent=False, transfer_authorized=False)
    if isinstance(spec, SupportSocket):
        result.update(_socket_result(layout[1] if problem is None and layout is not None else None, problem))
    else:
        result["sockets"] = [
            dict(socket=position, **_socket_result(
                _empty_socket(baseline, row, layout[0], position)
                if problem is None and layout is not None else None,
                problem,
            ))
            for position in spec.sockets
        ]
    return result
