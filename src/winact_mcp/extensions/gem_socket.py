"""Read-only evidence for one unlocked support socket in a populated skills row."""

from collections.abc import Callable
from functools import cache
from hashlib import sha256
import time
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from winact_mcp.backends.capture import CaptureRegion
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


# None means that the name and the visual state after OCR are verified.
SkillReader = Callable[[Frame, Rectangle, Rectangle, str], str | None]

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
    2: ("77515c6b4feb17a406e82391b9e39aed0cd95292067920e9e746ef8e631cc00e",),  # pragma: allowlist secret -- UI pixel digest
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
_CENTERS = (216, 323, 429, 535, 643)
# Native window coordinates; exact panel chrome, never skill or item art.
_SKILLS_INVENTORY_CHROME = (
    (374, 84, 140, 24, "95e6bec283aec5f582dae3e341dc6c60cfcdad1d9025a979acb2461f9a60d5b1"),  # pragma: allowlist secret -- UI pixel digest
    (2046, 84, 140, 24, "1238ec09d463ec099e166d7a755dde2a8e5fddaa53eece606c56e6a5f1a14b4f"),  # pragma: allowlist secret -- UI pixel digest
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
        return None
    edge = tile[6, 0]
    # Preserve the boundary sample too, within one measured RGB code step.
    return (signature if all(abs(int(actual)-expected) <= 1
                             for actual, expected in zip(edge, _RIM_EDGE[signature], strict=True)) else None)


def _row_chrome(pixels: Any, x: int, y: int) -> bool:
    return (_digest(pixels[y+12:y+60, x+8:x+32]) in _BUTTONS
            and _digest(pixels[y+60:y+92, x+680:x+728]) in _RIGHT_EDGES)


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


def _support_geometry(pixels: Any, spec: SupportSocket, held: bool) -> tuple[
    tuple[Rectangle, Rectangle] | None, str | None
]:
    if pixels.shape != (170, 751, 3):
        raise FrameRefusal("gem_motion_invalid_layout")
    ys = [dy for dy in range(-8, 9) if _row_chrome(pixels, 0, dy)]
    if len(ys) != 1:
        return None, "gem_support_initial_geometry_unverified"
    dy = ys[0]
    signatures = _EMPTY_UNLOCKED.get(spec.socket, ())
    x = _CENTERS[spec.socket - 1]
    tile = pixels[101+dy:149+dy, x-24:x+24]
    if (_digest(tile) not in signatures
            and (not held or _held_empty_style(tile, spec.socket) is None)):
        return None, "gem_support_initial_socket_unverified"
    # The header icon and the installed main socket must both be rendered.
    # A gold empty main socket plus a readable label alone is not sufficient.
    import numpy as np

    main = pixels[110+dy:142+dy, 76:108]
    icon = pixels[20+dy:50+dy, 74:107]
    if any(np.count_nonzero(crop.max(axis=2) > 75) < 150 for crop in (main, icon)):
        return None, "gem_support_initial_row_incomplete"
    return ((Rectangle(left=spec.row.left+x-24, top=spec.row.top+101+dy, width=48, height=48),
             Rectangle(left=spec.row.left+145, top=spec.row.top+13+dy, width=225, height=43)), None)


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
                          second: Frame | None = None) -> tuple[Rectangle | None, str | None]:
    held = second is not None
    baseline = spec.row.crop(before.pixels)
    geometry, problem = _support_geometry(baseline, spec, held)
    if geometry is None:
        return None, problem
    if not _same_support_row(baseline, spec.row.crop(current.pixels), spec, geometry, held=held):
        if second is not None and not _same_support_row(baseline, spec.row.crop(second.pixels), spec,
                                                        geometry, held=True):
            return None, "gem_support_initial_row_changed"
        return None, "gem_support_refresh_row_changed"
    if reader is None:
        return None, "gem_support_ocr_unavailable"
    problem = reader(current, spec.row, geometry[1], spec.skill)
    return (geometry[0], None) if problem is None else (None, problem)


def skill_reader(op: CheckedAction, *, held: SupportSocket | None = None) -> SkillReader:
    def check(frame: Frame, row: Rectangle, label: Rectangle, expected: str) -> str | None:
        if not op.context.check_policy("read_regions", {}):
            raise FrameRefusal("policy_denied")
        language: Language = "ru" if any("\u0400" <= c <= "\u052f" for c in expected) else "en"
        result = read_crop(op.context, label.crop(frame.pixels), language=language,
                           deadline=min(op.frame.expires, time.monotonic()+1.0))
        op.frame.check_age()
        if not isinstance(result.value, str):
            return ("gem_support_ocr_unavailable" if result.status == "unavailable"
                    else "gem_support_ocr_unconfirmed")
        if normalize_text(result.value) != normalize_text(expected):
            return "gem_support_skill_mismatch"
        scope = CaptureRegion(*op.frame.screen((row.left, row.top)), row.width, row.height)
        fresh = op.target.refresh(op.frame, scope, op.frame.cursor)
        op.frame.check_age()
        previous = row.crop(frame.pixels)
        stable = (same_held_support_row(previous, fresh.pixels, held) if held is not None
                  else same_pixels(previous, fresh.pixels))
        return None if stable else "gem_support_post_ocr_row_changed"

    return check


def support_socket_evidence(op: CheckedAction, spec: SupportSocket) -> dict[str, Any]:
    frame, target = op.frame, op.target
    if not matches_process(frame.window.process):
        raise FrameRefusal("unsupported_process")
    if frame.foreground_generation is None:
        raise FrameRefusal("foreground_monitor_unavailable")
    regions = (CaptureRegion(*frame.screen((spec.row.left, spec.row.top)), spec.row.width, spec.row.height),)
    if reason := target.regions_unoccluded(frame, regions):
        raise FrameRefusal(reason)
    fresh = target.refresh(frame, frame.region, frame.cursor)
    socket, problem = verify_support_target(frame, fresh, spec, skill_reader(op))
    if reason := target.regions_unoccluded(frame, regions):
        raise FrameRefusal(reason)
    frame.check_age()
    return dict(input_sent=False, transfer_authorized=False, target_empty=True if problem is None else None,
                **({"socket_region": socket.model_dump()} if socket is not None else
                   {"uncertainty_reason": "gem_support_socket_unverified", "target_reason": problem}))
