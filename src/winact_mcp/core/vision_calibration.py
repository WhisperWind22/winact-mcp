"""Fit named PoE 2 areas to landmarks in the current observation, never cached coordinates."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from itertools import product
import json
import math
import re
import subprocess
import sys
import time
from typing import Any

from winact_mcp.extensions.poe2_readings import TITLES, clean
from winact_mcp.ocr.reading import Language, read_crop
from winact_mcp.state.frames import FrameRefusal, Rectangle
from winact_mcp.tools.context import ToolContext

POE2_REGION_NAMES = frozenset({
    'poe2.character.stats', 'poe2.character.resistances', 'poe2.inventory.backpack',
    'poe2.inventory.gold', 'poe2.skills.list', 'poe2.skills.weapon_sets',
    'poe2.passives.points', 'poe2.stash.grid',
})

_STATS = (
    r'life|жизнь|здоровье', r'mana|мана', r'energy shield|(?:энергетический|энерг\.) щит',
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
                   r'|(?:доступно )?очк(?:а|и|о|ов) (?:пассивных )?(?:умений|талантов)(?: доступно)?'
                   r'|осталось очков')
_INVENTORY_LABELS = {
    'poe2.inventory.gold': r'(?:(?:gold|золото)[: ]+\d[\d ]*|\d[\d ]* (?:gold|золото))',
    'poe2.inventory.backpack': r'inventory|инвентарь',
    'poe2.stash.grid': r'(?:guild )?stash|тайник(?: гильдии)?',
}
_VALUE = r'[+-]?\d+(?: \d{3})*(?:[.,]\d+)?(?: ?%| ?/ ?\d+(?: \d{3})*)?'
_NUMERIC_LOCATOR = re.compile(r'[+-]?\d[\d .,%/()+−;-]*')
_POINTS = r'\d+(?: \d{3})*'
_TEXT = re.compile(r'[^\W\d_]+')
_Layout = list[tuple[str, Rectangle]]


@dataclass(frozen=True, slots=True)
class NamedRegion:
    """Area and isolated field crops, all relative to the current capture."""

    area: Rectangle
    cells: dict[str, Rectangle] = field(default_factory=dict)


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


def _native_headings(context: ToolContext, pixels: Any, lines: _Layout, wanted: set[str],
                     language: Language) -> _Layout:
    """Re-read candidate headings over bright backing, with independent OCR renderings."""
    import numpy as np

    height, width = pixels.shape[:2]
    limit = min(height, max(70, height // 8))
    strip = pixels[:limit]
    gold = (strip[:, :, 0] >= 165) & (strip[:, :, 1] >= 128) & (
        strip[:, :, 0].astype(np.int16) - strip[:, :, 2] >= 22)
    deadline = time.monotonic() + 2.
 
    def on_plaque(box: Rectangle) -> bool:
        return (box.top + box.height <= limit and box.height >= 8 and box.width <= 1100
                and box.crop(gold).mean() >= .32)

    singles = tuple(dict.fromkeys(box for _, box in lines if on_plaque(box)))
    candidates = dict.fromkeys(
        (_rect((a, b), width, height), True)
        for a in singles for b in singles
        if 0 <= b.left - a.left - a.width <= max(a.height, b.height) * 3
        and abs(a.center[1] - b.center[1]) * 2 <= max(a.height, b.height)
    )
    candidates.update(dict.fromkeys((box, False) for box in singles))
    found: _Layout = []
    for box, joined in candidates:
        area = _rect((box,), width, height, pad=box.height // 2)
        if not joined:
            # Textures distort isolated words if there are no quiet side margins.
            left = max(0, area.left - box.height)
            right = min(width, area.left + area.width + box.height)
            area = Rectangle(left=left, top=area.top, width=right-left, height=area.height)
        row = read_crop(context, area.crop(pixels), language=language, deadline=deadline)
        if row.status == 'confirmed' and row.text and (title := clean(row.text)) in wanted:
            found.append((title, box))
    return found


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
        for key in fields:
            assert key is not None
            cells.setdefault(key, []).append(box)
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


def _first_resistance_glyphs(pixels: Any, box: Rectangle) -> Rectangle | None:
    """Find the whitespace between the current percent and the parenthesized cap."""
    import numpy as np

    from winact_mcp.ocr.percent_glyph import percent_boundary

    h = box.height
    plane = box.crop(pixels).max(axis=2)
    low, high = np.percentile(plane, (30, 99))
    if high - low < 45:
        return None

    def gaps(level: float) -> list[tuple[int, int]]:
        columns = np.flatnonzero((plane > low + level * (high - low)).any(axis=0))
        if columns.size < 2:
            return []
        splits = np.flatnonzero(np.diff(columns) > 1)
        # Keep at least two glyph runs on both sides: a lone speck or a
        # trailing OCR punctuation mark is not a parenthesized value.
        return [(int(columns[i])+1, int(columns[i+1])) for i in splits[1:-1]
                if columns[i+1] - columns[i] - 1 >= max(2, h / 7)
                and .8*h <= columns[i] - columns[0] + 1 <= 3.25*h
                and columns[-1] - columns[i+1] + 1 >= h]

    weaker, stronger = gaps(.49), gaps(.61)
    stable = [(end, start) for end, start in weaker if any(
        abs(end - other_end) <= 2 and abs(start - other_start) <= 2
        for other_end, other_start in stronger)]
    if len(stable) > 1:
        # If more than one whitespace gap looks plausible, only a visually
        # recognizable percent glyph can disambiguate the first value.
        crop = box.crop(pixels)
        stable = [(end, start) for end, start in stable if percent_boundary(crop[:, :end]) is not None]
        if len(stable) != 1:
            return None
    if not stable:
        # PoE 2 renders the current percent in bright ink, and the
        # parenthesized cap in dim ink that the ordinary thresholds omit.
        # Require the same split at two low thresholds and a separate
        # dim glyph group. This still does not supply a numeric value.
        bright = np.flatnonzero((plane > low + .60 * (high-low)).any(axis=0))
        if bright.size and .8*h <= bright[-1] - bright[0] + 1 <= 3.25*h:
            end = int(bright[-1]) + 1
            for level in (.28, .36):
                columns = np.flatnonzero((plane[:, end:] > low + level * (high-low)).any(axis=0))
                if (columns.size < 5 or columns[0] < max(2, h/7)
                        or columns[-1] - columns[0] + 1 < h):
                    break
                candidate = (end, end + int(columns[0]))
                if stable and abs(stable[0][1] - candidate[1]) > 2:
                    break
                stable.append(candidate)
            if len(stable) != 2:
                return None
            stable = stable[:1]
    if len(stable) != 1:
        return None
    end, start = stable[0]
    left, top = max(0, box.left - h//4), max(0, box.top - h//5)
    height = min(pixels.shape[0], box.top+box.height+h//5) - top
    return Rectangle(left=left, top=top, width=box.left+(end+start)//2-left, height=height)


def _resistance_crops(lines: _Layout, pixels: Any, area: Rectangle) -> dict[str, Rectangle]:
    labels = {}
    for key, alias in zip(('fire', 'cold', 'lightning', 'chaos'), _RESISTANCES, strict=True):
        if label := _unique(box for text, box in lines if re.fullmatch(alias, text)):
            labels[key] = label
    numbers = [(text, box) for text, box in lines if _NUMERIC_LOCATOR.fullmatch(text)
               and area.left <= box.left and box.left + box.width <= area.left + area.width
               and area.top <= box.top and box.top + box.height <= area.top + area.height]
    cells = {}
    for key, label in labels.items():
        row = [other for other in labels.values() if label.left < other.left
               and abs(label.center[1] - other.center[1])*2 <= max(label.height, other.height)]
        limit = min((other.left for other in row), default=area.left + area.width)
        aligned = [(text, box) for text, box in numbers
                   if 0 <= box.left - label.left - label.width <= 9*label.height
                   and box.left + box.width <= limit
                   and abs(box.center[1] - label.center[1])*2 <= max(label.height, box.height)
                   and .5*label.height <= box.height <= 2*label.height and box.width <= 9*box.height]
        value = _unique(box for _, box in aligned)
        if value is None:
            continue
        readings = {text for text, box in aligned if _same_line(box, value)}
        if any('(' in text and ')' in text for text in readings):
            # OCR text locates the run; it does not identify its digits or
            # even reliably render the first percentage sign.
            if first := _first_resistance_glyphs(pixels, value):
                cells[key] = first
        elif all(re.fullmatch(r'[+-]?\d+(?:[.,]\d+)? ?%', text) for text in readings):
            cells[key] = value
    return cells


def _character_sections(lines: _Layout, heading: Rectangle, pixels: Any,
                        names: set[str]) -> dict[str, NamedRegion]:
    height, width = pixels.shape[:2]
    sections = {}
    near = _near(lines, heading)
    resistance = _unique(box for text, box in near if text in {'resistances', 'сопротивления'})
    for name, aliases in (('stats', _STATS), ('resistances', _RESISTANCES)):
        if f'poe2.character.{name}' not in names:
            continue
        relevant = near
        if resistance is not None:
            timeline = _near(lines, heading, across=26)
            if name == 'stats':
                # The vitals labels mark the start of the statistics block,
                # below the identity and attribute summaries.
                shields = [box for text, box in near if re.fullmatch(_STATS[2], text)]
                life_labels = [box for text, box in near if re.fullmatch(_STATS[0], text)]
                life = _unique(box for box in life_labels if any(
                    box.left < shield.left and abs(shield.center[1]-box.center[1]) <= box.height
                    for shield in shields)) or _unique(life_labels)
                start = life.top - life.height if life is not None else heading.top + heading.height
                relevant = [(text, box) for text, box in timeline if start <= box.top < resistance.top]
            else:
                relevant = [(text, box) for text, box in timeline if box.top > resistance.top]
        boxes = _character_cells(relevant, aliases)
        if not boxes:
            continue
        if resistance is not None:
            # Some values are in a different column, or their label was
            # missed. Extend the region only with aligned visual numerals;
            # these are geometry evidence, not parsed readings.
            anchors = tuple(boxes)
            boxes.extend(box for text, box in relevant if _NUMERIC_LOCATOR.fullmatch(text)
                         and any(abs(box.center[1]-prior.center[1]) <= prior.height * (3 if name == 'stats' else 1)
                                 for prior in anchors))
            if name == 'resistances':
                boxes.append(resistance)
        area = _rect(boxes, width, height, pad=max(r.height for r in boxes) // 4)
        sections[name] = (NamedRegion(area, _resistance_crops(relevant, pixels, area))
                          if name == 'resistances' else NamedRegion(area))
    return sections


def _passive_points(lines: _Layout, width: int, height: int, *, pad: int) -> NamedRegion | None:
    label = rf'(?:{_PASSIVE_POINTS})'
    combined = rf'(?:{label}[: ]+{_POINTS}|{_POINTS}\s+{label})'
    numbers = [box for text, box in lines if re.fullmatch(_POINTS, text)]
    matches: list[tuple[Rectangle, Rectangle | None]] = []
    for text, box in lines:
        if re.fullmatch(combined, text):
            matches.append((box, None))
        elif re.fullmatch(rf'{label}:?', text):
            remaining = text.rstrip(':') == 'осталось очков'
            gap = (8 if remaining else 4) * box.height
            adjacent = [n for n in numbers if abs(n.center[1] - box.center[1]) * 2 <= max(n.height, box.height)
                        and (0 <= n.left - box.left - box.width <= gap
                             or not remaining and 0 <= box.left - n.left - n.width <= gap)]
            value = _unique(adjacent)
            if adjacent and value is None:
                return None
            if value is not None:
                matches.append((_rect((box, value), width, height), value))
            elif remaining and 0 < width - box.left - box.width <= 9 * box.height:
                # WinRT may miss a single trailing digit. Keep the observed
                # baseline, starting after the verified label, up to the edge.
                right_of_label = box.left + box.width
                value = Rectangle(left=right_of_label, top=box.top, width=width-right_of_label, height=box.height)
                matches.append((_rect((box, value), width, height), value))
    area = _unique(box for box, _ in matches)
    if area is None:
        return None
    value = _unique(value for _, value in matches if value is not None)
    area = _rect((area,), width, height, pad=pad)
    if value is None:
        return NamedRegion(area)
    top = max(area.top, value.top - pad)
    bottom = min(area.top + area.height, value.top + value.height + pad)
    return NamedRegion(area, {'points': value.model_copy(update={'top': top, 'height': bottom-top})})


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
    if heading is None:
        return None
    if pair is None:
        return _unique(box for text, box in lines if re.fullmatch(rf'{label}[: ]+{selectors}:?', text)
                       and _same_line(box, heading))
    if _near_value(heading, pair, below=True) or heading.overlaps(pair):
        return _rect((heading, pair), width, height)
    return None


def _levelled_rows(lines: _Layout) -> list[Rectangle]:
    level = re.compile(r'(?:^| )(?:level|уровень)[: ]+\d{1,2}$')
    rows = []
    for text, box in lines:
        match = level.search(text)
        if match is None:
            continue
        if match.start():
            rows.append(box)
            continue
        adjacent = [left for label, left in lines
                    if 0 <= box.left - left.left - left.width <= box.height*6
                    and abs(box.center[1]-left.center[1])*2 <= box.height
                    and _TEXT.search(label) and not level.search(label)]
        if (name := _unique(adjacent)) is not None:
            rows.append(name)
    return rows


def _skill_rows(lines: _Layout, heading: Rectangle) -> list[Rectangle]:
    # Skill cards repeat a text column at the card pitch. A heading and stray
    # nearby text (tabs, a tooltip or chat) do not establish a list.
    named = _levelled_rows(lines)
    rows = sorted(set(named), key=lambda box: box.top)
    if len(rows) < 3:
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


def _skill_panel_layout(pixels: Any, heading: Rectangle, language: Language) -> _Layout:
    """Read the local panel again when full-window OCR loses its card rows."""
    height, width = pixels.shape[:2]
    h = heading.height
    x, y = heading.center
    left, right = max(0, x - 22*h), min(width, x + 22*h)
    top = max(0, heading.top - h)
    bottom = min(height, y + 49*h)
    return [(text, box.model_copy(update={'left': left+box.left, 'top': top+box.top}))
            for text, box in _native_layout(pixels[top:bottom, left:right], language)]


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


def calibrate_named(context: ToolContext, pixels: Any, names: set[str], language: Language) -> dict[str, NamedRegion]:
    """Resolve requested known names from fresh visual labels and grid geometry."""
    if not names <= POE2_REGION_NAMES:
        raise FrameRefusal('unknown_region')
    if not names:
        return {}
    height, width = pixels.shape[:2]
    lines = _layout(context, pixels, language)
    calibrated: dict[str, NamedRegion] = {}
    for name in sorted(names & _INVENTORY_LABELS.keys()):
        box = _unique(box for text, box in lines if re.fullmatch(_INVENTORY_LABELS[name], text))
        if box is None:
            continue
        if name == 'poe2.inventory.gold':
            calibrated[name] = NamedRegion(_rect((box,), width, height, pad=box.height // 3))
        else:
            sizes = ((12, 5),) if name == 'poe2.inventory.backpack' else ((12, 12), (24, 24))
            grids = [grid for x, y in sizes if (grid := _grid(pixels, box, x, y)) is not None]
            if len(grids) == 1:
                calibrated[name] = NamedRegion(grids[0])

    panels = ('character', 'skills', 'passives')
    if not callable(context.backends.get('region_ocr_layout')) and sys.platform == 'win32':
        seen = {text for text, _ in lines}
        wanted = set().union(*(TITLES[panel] for panel in panels
                               if any(name.startswith(f'poe2.{panel}.') for name in names)
                               and seen.isdisjoint(TITLES[panel])))
        if wanted:
            lines.extend(_native_headings(context, pixels, lines, wanted, language))

    for panel in ('character', 'skills', 'passives'):
        prefix = f'poe2.{panel}.'
        if not any(name.startswith(prefix) for name in names):
            continue
        heading = _unique(box for text, box in lines if text in TITLES[panel])
        if heading is None:
            continue
        if panel == 'character':
            calibrated.update((prefix+suffix, region) for suffix, region in
                              _character_sections(lines, heading, pixels, names).items())
        elif panel == 'skills':
            rows = _skill_rows(_near(lines, heading, down=65), heading)
            if not rows and sys.platform == 'win32' and not callable(context.backends.get('region_ocr_layout')):
                local = _skill_panel_layout(pixels, heading, language)
                # Keep the same proof of a repeated column. A failed fit in
                # the smaller crop is still not a list.
                rows = _skill_rows(_near(local, heading, down=65), heading)
            if 'poe2.skills.list' in names and rows:
                calibrated['poe2.skills.list'] = NamedRegion(_rect(rows, width, height, pad=heading.height // 3))
            if 'poe2.skills.weapon_sets' in names:
                near = _near(lines, heading, up=3, down=12)
                if box := _weapon_sets(near, width, height, has_cards=bool(rows)):
                    calibrated['poe2.skills.weapon_sets'] = NamedRegion(_rect((box,), width, height, pad=heading.height // 3))
        elif points := _passive_points(_near(lines, heading, up=3, down=14, across=80), width, height,
                                      pad=heading.height // 3):
            calibrated['poe2.passives.points'] = points
    return calibrated
