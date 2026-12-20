"""Fit named PoE 2 areas to landmarks in the current observation, never cached coordinates."""

from __future__ import annotations

from collections.abc import Iterable
from itertools import product
import json
import math
import re
import subprocess
import sys
from typing import Any

from winact_mcp.ocr.reading import Language, normalize_text
from winact_mcp.state.frames import FrameRefusal, Rectangle
from winact_mcp.tools.context import ToolContext

_NAMES = (
    'poe2.character.stats', 'poe2.character.resistances', 'poe2.inventory.backpack',
    'poe2.inventory.gold', 'poe2.skills.list', 'poe2.skills.weapon_sets',
    'poe2.passives.points', 'poe2.stash.grid',
)

_LABELS = {
    'poe2.character.stats': (
        r'life|здоровье', r'mana|мана', r'energy shield|энергетический щит',
        r'evasion(?: rating)?|уклонение', r'spirit|дух', r'armou?r|броня',
        r'strength|сила', r'dexterity|ловкость', r'intelligence|интеллект',
    ),
    'poe2.character.resistances': tuple(
        rf'{en} resistance|сопротивление {ru}'
        for en, ru in (('fire', 'огню'), ('cold', 'холоду'), ('lightning', 'молнии'), ('chaos', 'хаосу'))
    ),
    'poe2.inventory.gold': (r'gold|золото',),
    'poe2.inventory.backpack': (r'inventory|инвентарь',),
    'poe2.stash.grid': (r'(?:guild )?stash|(?:тайник гильдии|тайник)',),
    'poe2.skills.list': (r'skills|умения|навыки',),
    'poe2.skills.weapon_sets': (r'weapon sets?|комплекты? оружия|наборы? оружия',),
    'poe2.passives.points': (r'(?:available |unspent )?(?:passive (?:skill )?points|skill points)(?: available)?'
                             r'|(?:доступно )?очк[аио] (?:пассивных )?умений(?: доступно)?',),
}


def _layout(context: ToolContext, pixels: Any, language: Language) -> list[tuple[str, Rectangle]]:
    provider = context.backends.get('region_ocr_layout')
    if callable(provider):
        return list(provider(pixels, language=language))
    height, width = pixels.shape[:2]
    if sys.platform != 'win32' or max(height, width) > 4096:
        return []
    from winact_mcp.core.item_evidence import _read_crop, ocr_session

    gray = pixels.max(axis=2)
    lines: list[tuple[str, Rectangle]] = []
    with ocr_session():
        for lang in ('en', 'ru') if language == 'auto' else (language,):
            try:
                rows = json.loads(_read_crop(gray, lang == 'ru', geometry=True) or '[]')
            except (ImportError, OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                continue
            for row in rows:
                left, top = math.floor(row['left']), math.floor(row['top'])
                right, bottom = math.ceil(row['right']), math.ceil(row['bottom'])
                if 0 <= left < right <= width and 0 <= top < bottom <= height:
                    lines.append((row['text'], Rectangle(left=left, top=top, width=right-left, height=bottom-top)))
    return lines


def _rect(boxes: Iterable[Rectangle], width: int, height: int, *, pad: int = 0) -> Rectangle:
    rows = tuple(boxes)
    left, top = max(0, min(r.left for r in rows) - pad), max(0, min(r.top for r in rows) - pad)
    right = min(width, max(r.left + r.width for r in rows) + pad)
    bottom = min(height, max(r.top + r.height for r in rows) + pad)
    return Rectangle(left=left, top=top, width=right - left, height=bottom - top)


def _landmarks(name: str, lines: list[tuple[str, Rectangle]]) -> list[tuple[int, Rectangle]]:
    hits: list[tuple[int, Rectangle]] = []
    bare = name in {'poe2.inventory.backpack', 'poe2.stash.grid', 'poe2.skills.list'}
    number = r'[+−-]?[0-9][0-9 .,/%+−-]*'
    for pattern_index, label in enumerate(_LABELS[name]):
        if bare:
            pattern = label
        elif name == 'poe2.skills.weapon_sets':
            pattern = rf'(?:{label})[: ]*(?:[iіivv12 /]+)?'
        else:
            pattern = rf'(?:(?:{label})[: ]+{number}|{number}\s+(?:{label}))'
        for text, box in lines:
            if re.fullmatch(pattern, normalize_text(text)) and not any(
                pattern_index == index and box.overlaps(existing) for index, existing in hits
            ):
                hits.append((pattern_index, box))
    return hits


def _cluster(hits: list[tuple[int, Rectangle]], minimum: int) -> list[Rectangle]:
    # Two separate panels with plausible landmarks are not one region.
    clusters = []
    for index, origin in hits:
        group = {index: origin}
        for k, box in hits:
            if abs(box.left - origin.left) <= origin.height * 3 and abs(box.top - origin.top) <= origin.height * 22:
                if k in group and group[k] != box:
                    break
                group[k] = box
        else:
            if len(group) >= minimum:
                clusters.append(group)
    if not clusters:
        return []
    best = max(clusters, key=len)
    return list(best.values()) if all(group.items() <= best.items() for group in clusters) else []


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
    for name in sorted(names):
        hits = _landmarks(name, lines)
        if name in {'poe2.character.stats', 'poe2.character.resistances'}:
            boxes = _cluster(hits, minimum=3)
            if boxes:
                calibrated[name] = _rect(boxes, width, height, pad=max(r.height for r in boxes) // 4)
        elif len(hits) == 1:
            _, box = hits[0]
            if name in {'poe2.inventory.backpack', 'poe2.stash.grid'}:
                sizes = ((12, 5),) if name == 'poe2.inventory.backpack' else ((12, 12), (24, 24))
                grids = [grid for x, y in sizes if (grid := _grid(pixels, box, x, y)) is not None]
                if len(grids) == 1:
                    calibrated[name] = grids[0]
            elif name == 'poe2.skills.list':
                # The label alone is insufficient. Find the bounded run of
                # similarly aligned lines below it, up to its first large gap.
                avg = box.height
                rows = sorted((r for _, r in lines if box.top < r.top and abs(r.left - box.left) <= avg * 5),
                              key=lambda r: r.top)
                group = [box]
                for r in rows:
                    if r.top - group[-1].top > avg * 5:
                        break
                    if not any(r.overlaps(prior) for prior in group):
                        group.append(r)
                if len(group) >= 3:
                    calibrated[name] = _rect(group, width, height, pad=avg // 3)
            else:
                calibrated[name] = _rect((box,), width, height, pad=box.height // 3)
    return calibrated
