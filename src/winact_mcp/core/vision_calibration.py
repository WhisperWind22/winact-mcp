"""Fit named PoE 2 areas to landmarks in the current observation, never cached coordinates."""

from __future__ import annotations

from collections.abc import Iterable
from itertools import product
import json
import math
import re
import subprocess
import sys
import time
from typing import Any

from winact_mcp.extensions.poe2_readings import TITLES, clean
from winact_mcp.ocr.reading import Language
from winact_mcp.state.frames import FrameRefusal, Rectangle
from winact_mcp.tools.context import ToolContext

_NAMES = (
    'poe2.character.stats', 'poe2.character.resistances', 'poe2.inventory.backpack',
    'poe2.inventory.gold', 'poe2.skills.list', 'poe2.skills.weapon_sets',
    'poe2.passives.points', 'poe2.stash.grid',
)

_STATS = (
    r'life|жизнь|здоровье', r'mana|мана', r'energy shield|энергетический щит',
    r'evasion(?: rating)?|(?:шанс )?уклонени[ея]', r'spirit|дух', r'armou?r|броня',
    r'strength|сила', r'dexterity|ловкость', r'intelligence|интеллект',
)
_RESISTANCES = (
    r'fire resistance|сопротивление огню|огонь',
    r'cold resistance|сопротивление холоду|холод',
    r'lightning resistance|сопротивление молнии|молния',
    r'chaos resistance|сопротивление хаосу|хаос',
)
_WEAPON_SETS = r'weapon sets?|комплект(?:ы|а)? оружия|набор(?:ы|а)? оружия'
_PASSIVE_POINTS = (r'(?:(?:available|unspent) )?(?:passive (?:skill )?points|skill points)(?: available)?'
                   r'|(?:доступно )?очк(?:а|и|о|ов) (?:пассивных )?(?:умений|талантов)(?: доступно)?')
_INVENTORY_LABELS = {
    'poe2.inventory.gold': r'(?:(?:gold|золото)[: ]+\d[\d ]*|\d[\d ]* (?:gold|золото))',
    'poe2.inventory.backpack': r'inventory|инвентарь',
    'poe2.stash.grid': r'(?:guild )?stash|тайник(?: гильдии)?',
}
_VALUE = r'[+-]?\d+(?: \d{3})*(?:[.,]\d+)?(?: ?%| ?/ ?\d+(?: \d{3})*)?'
_POINTS = r'\d+(?: \d{3})*'
_TEXT = re.compile(r'[^\W\d_]+')
_Layout = list[tuple[str, Rectangle]]


def _tiles(size: int) -> tuple[tuple[int, int], ...]:
    # Keep a generous overlap for complete lines near the split. Smaller OCR
    # requests also avoid the WinRT worker's capped geometry-response buffer.
    if size <= 1280:
        return ((0, size),)
    split, overlap = size // 2, size // 8
    return ((0, split + overlap), (split - overlap, size))


def _native_layout(pixels: Any, language: Language) -> _Layout:
    height, width = pixels.shape[:2]
    if sys.platform != 'win32' or max(height, width) > 4096:
        return []
    from winact_mcp.core.item_evidence import _read_crop, ocr_session

    gray = pixels.max(axis=2)
    lines: _Layout = []
    deadline = time.monotonic() + 4.
    tiles = tuple(product(_tiles(height), _tiles(width)))
    with ocr_session():
        for lang in ('en', 'ru') if language == 'auto' else (language,):
            completed = 0
            for (y, bottom), (x, right) in tiles:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return []
                try:
                    text = _read_crop(gray[y:bottom, x:right], lang == 'ru', geometry=True, timeout=remaining)
                    if not text:
                        continue
                    rows = json.loads(text)
                except (ImportError, OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                    return []
                completed += 1
                for row in rows:
                    left, top = math.floor(row['left']), math.floor(row['top'])
                    r, b = math.ceil(row['right']), math.ceil(row['bottom'])
                    if 0 <= left < r <= right - x and 0 <= top < b <= bottom - y:
                        # A tile-edge fragment must not become an exact heading.
                        if ((x and left <= 1) or (y and top <= 1)
                                or (right < width and r >= right - x - 1)
                                or (bottom < height and b >= bottom - y - 1)):
                            continue
                        lines.append((row['text'], Rectangle(left=x+left, top=y+top, width=r-left, height=b-top)))
            # An unavailable language returns no replies; an empty scene
            # returns JSON []. A partial reply could hide a competing region.
            if completed not in (0, len(tiles)):
                return []
    return lines


def _same_line(a: Rectangle, b: Rectangle) -> bool:
    if not a.overlaps(b):
        return False
    # Overlapping tiles can have different OCR boxes for the same glyphs.
    return (abs(a.center[1] - b.center[1]) * 2 <= min(a.height, b.height)
            and abs(a.center[0] - b.center[0]) * 2 <= min(a.width, b.width))


def _layout(context: ToolContext, pixels: Any, language: Language) -> _Layout:
    provider = context.backends.get('region_ocr_layout')
    source = provider(pixels, language=language) if callable(provider) else _native_layout(pixels, language)
    height, width = pixels.shape[:2]
    by_text: dict[str, list[Rectangle]] = {}
    for text, box in source:
        if not text or box.left + box.width > width or box.top + box.height > height:
            continue
        boxes = by_text.setdefault(clean(text), [])
        if not any(_same_line(box, prior) for prior in boxes):
            boxes.append(box)
    return [(text, box) for text, boxes in by_text.items() for box in boxes]


def _rect(boxes: Iterable[Rectangle], width: int, height: int, *, pad: int = 0) -> Rectangle:
    rows = tuple(boxes)
    left, top = max(0, min(r.left for r in rows) - pad), max(0, min(r.top for r in rows) - pad)
    right = min(width, max(r.left + r.width for r in rows) + pad)
    bottom = min(height, max(r.top + r.height for r in rows) + pad)
    return Rectangle(left=left, top=top, width=right - left, height=bottom - top)


def _unique(boxes: Iterable[Rectangle]) -> Rectangle | None:
    hits: list[Rectangle] = []
    for box in boxes:
        if not any(_same_line(box, other) for other in hits):
            hits.append(box)
            if len(hits) > 1:
                return None
    return hits[0] if hits else None


def _near(lines: _Layout, heading: Rectangle, *, up: int = 0, down: int = 40, across: int = 22) -> _Layout:
    x, y = heading.center
    h = heading.height
    return [(text, box) for text, box in lines if not box.overlaps(heading)
            and y - up*h <= box.center[1] <= y + down*h
            and abs(box.center[0] - x) <= across*h]


def _near_value(label: Rectangle, value: Rectangle, *, below: bool = False) -> bool:
    x, y = label.center
    vx, vy = value.center
    h = max(label.height, value.height)
    if abs(vy - y) * 2 <= h:
        return (0 <= value.left - label.left - label.width <= h*4
                or 0 <= label.left - value.left - value.width <= h*4)
    return below and 0 < value.top - label.top <= h*3 and abs(vx - x) <= max(h, label.width // 2)


def _character_cells(lines: _Layout, aliases: tuple[str, ...]) -> list[Rectangle]:
    # WinRT may recognize each label/value individually, or combine adjacent
    # columns in one line. Only accept lines made of known labels and values.
    pattern = re.compile(r'(?<!\w)(?:' + '|'.join(f'(?P<f{i}>{label})' for i, label in enumerate(aliases)) + r')(?!\w)')
    numbers = [box for text, box in lines if re.fullmatch(_VALUE, text)]
    cells: dict[str, list[Rectangle]] = {}
    for text, box in lines:
        labels = list(pattern.finditer(text))
        remainder = pattern.sub(' ', text)
        if not labels or re.sub(r'[\s:|]+', '', re.sub(_VALUE, '', remainder)):
            continue
        fields = {match.lastgroup for match in labels}
        if len(fields) != len(labels):
            return []
        for field in fields:
            assert field is not None
            cells.setdefault(field, []).append(box)
    if len(cells) < 3:
        return []
    selected: set[Rectangle] = set()
    for options in cells.values():
        cell = _unique(options)
        if cell is None:
            return []
        selected.add(cell)
        number = _unique(value for value in numbers if _near_value(cell, value, below=True))
        if number is not None:
            selected.add(number)
    return list(selected)


def _passive_points(lines: _Layout, width: int, height: int) -> Rectangle | None:
    label = rf'(?:{_PASSIVE_POINTS})'
    combined = rf'(?:{label}[: ]+{_POINTS}|{_POINTS}\s+{label})'
    numbers = [box for text, box in lines if re.fullmatch(_POINTS, text)]
    matches = []
    for text, box in lines:
        if re.fullmatch(combined, text):
            matches.append(box)
        elif re.fullmatch(label, text):
            adjacent = [n for n in numbers if _near_value(box, n)]
            value = _unique(adjacent)
            if adjacent and value is None:
                return None
            if value is not None:
                matches.append(_rect((box, value), width, height))
    return _unique(matches)


def _weapon_sets(lines: _Layout, width: int, height: int, *, has_cards: bool) -> Rectangle | None:
    label = rf'(?:{_WEAPON_SETS})'
    one, two = r'(?:i|і|1)', r'(?:ii|іі|2)'
    selectors = rf'{one} *(?:[/|] *)?{two}'
    explicit = [box for text, box in lines if re.fullmatch(rf'{label}(?:[: ]+{selectors})?:?', text)]
    firsts = [(text, box) for text, box in lines if re.fullmatch(rf'(?:{label}[: ]+)?{one}', text)]
    seconds = [(text, box) for text, box in lines if re.fullmatch(rf'(?:{label}[: ]+)?{two}', text)]
    pairs = [box for text, box in lines if has_cards and re.fullmatch(rf'{one}(?: *[/|] *| ){two}', text)]
    endpoints: tuple[Rectangle, Rectangle] | None = None
    for left, first in firsts:
        for right, second in seconds:
            if ((explicit or has_cards or re.match(label, left) and re.match(label, right))
                    and 0 <= second.left - first.left - first.width <= max(first.height, second.height)*5
                    and abs(first.center[1] - second.center[1])*2 <= max(first.height, second.height)):
                if endpoints is not None and not (_same_line(first, endpoints[0]) and _same_line(second, endpoints[1])):
                    return None
                endpoints = first, second
    if endpoints is not None:
        pairs.append(_rect(endpoints, width, height))
    pair = _unique(pairs)
    if pairs and pair is None:
        return None
    if not explicit:
        return pair
    heading = _unique(explicit)
    if heading is None or pair is None:
        return heading
    if _near_value(heading, pair, below=True) or heading.overlaps(pair):
        return _rect((heading, pair), width, height)
    return None


def _skill_rows(lines: _Layout, heading: Rectangle) -> list[Rectangle]:
    # Skill cards repeat a text column at the card pitch. A heading and stray
    # nearby text (tabs, a tooltip or chat) do not establish a list.
    rows = sorted((box for text, box in lines if _TEXT.search(text)), key=lambda box: box.top)
    runs: list[list[Rectangle]] = []
    for i, first in enumerate(rows):
        h = max(first.height, heading.height)
        column = [box for box in rows[i+1:] if abs(box.left - first.left) <= h]
        for index, second in enumerate(column):
            pitch = second.top - first.top
            if pitch < h*5:
                continue
            if pitch > h*16:
                break
            run = [first, second]
            for j in range(index+1, len(column)):
                box = column[j]
                delta = box.top - run[-1].top
                if pitch - h <= delta <= pitch + h:
                    run.append(box)
                elif delta > pitch + h:
                    break
            if len(run) >= 3:
                runs.append(run)
    if not runs:
        return []
    best = max(runs, key=len)
    h = heading.height
    tolerance = max(h, (best[1].top - best[0].top) // 4)
    supported = set(best)
    for run in runs:
        # Other fields can be lower on each card or in a parallel column.
        # A disjoint run is a competing list rather than more rows.
        if abs(run[0].left - best[0].left) > h*20 or any(
            not any(abs(box.top - other.top) <= tolerance for other in best) for box in run
        ):
            return []
        supported.update(run)
    return list(supported)


def _grid(pixels: Any, heading: Rectangle, x_count: int, y_count: int) -> Rectangle | None:
    """Check ruling length, cell aspect, section attachment and ambiguity."""
    from winact_mcp.extensions.grid_calibration import _axis, _ridges, _support

    height, width = pixels.shape[:2]
    top = heading.top + heading.height
    horizontal_limit = heading.height * 45
    left = max(0, heading.center[0] - horizontal_limit // 2)
    right = min(width, heading.center[0] + horizontal_limit // 2)
    bottom = min(height, top + heading.height * 65)
    plane = pixels[top:bottom, left:right, 0].astype('int16')
    if min(plane.shape) < 42:
        return None
    vertical, horizontal = _ridges(plane), _ridges(plane.T)
    matches = []
    for x, y in product(_axis(vertical, x_count), _axis(horizontal, y_count)):
        pitch = x.span / x_count
        if not (x.start + left <= heading.center[0] <= x.start + left + x.span):
            continue
        if abs(pitch - y.span / y_count) > max(.6, pitch * .025):
            continue
        a, b = _support(vertical, x, y, x_count), _support(horizontal, y, x, y_count)
        if a >= .13 and b >= .13:
            matches.append((a + b + x.score + y.score, x, y))
    if not matches:
        return None
    score, x, y = max(matches, key=lambda match: match[0])
    if any(value >= score * .97 and (abs(a.start - x.start) > 3 or abs(b.start - y.start) > 3
                                    or abs(a.span - x.span) > 4 or abs(b.span - y.span) > 4)
           for value, a, b in matches):
        return None
    return Rectangle(left=left+x.start, top=top+y.start, width=x.span, height=y.span)


def calibrate_named(context: ToolContext, pixels: Any, names: set[str], language: Language) -> dict[str, Rectangle]:
    """Resolve requested known names from fresh visual labels and grid geometry."""
    if not names <= set(_NAMES):
        raise FrameRefusal('unknown_region')
    if not names:
        return {}
    height, width = pixels.shape[:2]
    lines = _layout(context, pixels, language)
    calibrated = {}
    for name in sorted(names & _INVENTORY_LABELS.keys()):
        box = _unique(box for text, box in lines if re.fullmatch(_INVENTORY_LABELS[name], text))
        if box is None:
            continue
        if name == 'poe2.inventory.gold':
            calibrated[name] = _rect((box,), width, height, pad=box.height // 3)
        else:
            sizes = ((12, 5),) if name == 'poe2.inventory.backpack' else ((12, 12), (24, 24))
            grids = [grid for x, y in sizes if (grid := _grid(pixels, box, x, y)) is not None]
            if len(grids) == 1:
                calibrated[name] = grids[0]

    for panel in ('character', 'skills', 'passives'):
        prefix = f'poe2.{panel}.'
        if not any(name.startswith(prefix) for name in names):
            continue
        heading = _unique(box for text, box in lines if text in TITLES[panel])
        if heading is None:
            continue
        if panel == 'character':
            near = _near(lines, heading)
            for suffix, labels in (('stats', _STATS), ('resistances', _RESISTANCES)):
                name = prefix + suffix
                if name in names and (boxes := _character_cells(near, labels)):
                    calibrated[name] = _rect(boxes, width, height, pad=max(r.height for r in boxes) // 4)
        elif panel == 'skills':
            rows = _skill_rows(_near(lines, heading, down=65), heading)
            if 'poe2.skills.list' in names and rows:
                calibrated['poe2.skills.list'] = _rect(rows, width, height, pad=heading.height // 3)
            if 'poe2.skills.weapon_sets' in names:
                near = _near(lines, heading, up=3, down=12)
                if box := _weapon_sets(near, width, height, has_cards=bool(rows)):
                    calibrated['poe2.skills.weapon_sets'] = _rect((box,), width, height, pad=heading.height // 3)
        elif box := _passive_points(_near(lines, heading, up=3, down=14, across=45), width, height):
            calibrated['poe2.passives.points'] = _rect((box,), width, height, pad=heading.height // 3)
    return calibrated
