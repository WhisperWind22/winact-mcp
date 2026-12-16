"""Process and clipboard format checks for the optional PoE 2 item reader."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from winact_mcp.core.checked_action import CheckedAction
    from winact_mcp.state.frames import Point, Rectangle

_EXECUTABLES = {
    "pathofexile.exe",
    "pathofexilesteam.exe",
    "pathofexile_x64.exe",
    "pathofexile_x64steam.exe",
    "pathofexile2.exe",
    "pathofexile2steam.exe",
}
_MAX_CHARS = 16_384
_MAX_LINES = 128
_MAX_LINE_CHARS = 512
_INVALID = "invalid_item_format"
_DIVIDER = "--------"
_CLASS_LABELS = {"item class", "class", "класс предмета", "класс"}
_RARITIES = {
    "rarity": {
        "normal", "magic", "rare", "unique", "gem", "currency", "divination card", "quest",
    },
    "редкость": {
        "обычный", "волшебный", "редкий", "уникальный", "камень", "валюта",
        "гадальная карта", "задание",
    },
}
_REQUIREMENTS = {"requires", "requirements", "требуется", "требования"}
_ATTRIBUTES = {
    "level": "level", "уровень": "level", "ур": "level",
    "strength": "strength", "str": "strength", "сила": "strength", "сил": "strength",
    "dexterity": "dexterity", "dex": "dexterity", "ловкость": "dexterity", "ловк": "dexterity",
    "intelligence": "intelligence", "int": "intelligence", "интеллект": "intelligence", "инт": "intelligence",
}


def matches_process(name: str) -> bool:
    """Match an executable basename, never a title, path or command line."""
    return isinstance(name, str) and name.isascii() and name.lower() in _EXECUTABLES


def _field(line: str) -> tuple[str, str]:
    label, _, value = line.partition(":")
    return label.strip().casefold(), value.strip()


def _number(value: str, maximum: int = 100) -> int:
    if not re.fullmatch(r"[0-9]{1,4}", value):
        raise ValueError(_INVALID)
    number = int(value)
    if not 1 <= number <= maximum:
        raise ValueError(_INVALID)
    return number


def _add_requirement(requirements: dict[str, int], token: str) -> None:
    # Inline copies use "64 (unmet) Dex"; older copies use "Dex: 64 (unmet)".
    clean = re.sub(r"\((?:augmented|unmet)\)", "", token.casefold())
    if ":" in clean:
        label, amount = _field(clean)
    else:
        words = clean.split()
        if len(words) != 2:
            raise ValueError(_INVALID)
        label, amount = words
        if label.isdecimal():
            label, amount = amount, label
    key = _ATTRIBUTES.get(label.removesuffix("."))
    if key is None or key in requirements:
        raise ValueError(_INVALID)
    requirements[key] = _number(amount, 100 if key == "level" else 9999)


def parse_item(text: str) -> dict[str, Any]:
    """Parse one bounded English or Russian item copy without guessing missing levels."""
    if not isinstance(text, str) or not 0 < len(text) <= _MAX_CHARS:
        raise ValueError(_INVALID)
    if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ud800-\udfff]", text):
        raise ValueError(_INVALID)
    lines = text.removeprefix("\ufeff").strip().splitlines()
    if not 5 <= len(lines) <= _MAX_LINES or any(len(line) > _MAX_LINE_CHARS for line in lines):
        raise ValueError(_INVALID)
    class_label, item_class = _field(lines[0])
    rarity_label, rarity = _field(lines[1])
    expected_rarity = "редкость" if class_label.startswith("класс") else "rarity"
    if (
        class_label not in _CLASS_LABELS
        or not item_class
        or ":" in item_class
        or rarity_label != expected_rarity
        or rarity.casefold() not in _RARITIES[expected_rarity]
    ):
        raise ValueError(_INVALID)
    divider = 3 if lines[3].strip() == _DIVIDER else 4
    names = [line.strip() for line in lines[2:divider]]
    if lines[divider].strip() != _DIVIDER or any(
        not name or ":" in name or name == _DIVIDER for name in names
    ):
        raise ValueError(_INVALID)

    requirements: dict[str, int] = {}
    properties: list[str] = []
    item_level = None
    multiline = False
    has_stat = False
    for raw in lines[divider + 1:]:
        line = raw.strip()
        if not line or line == _DIVIDER:
            if multiline and not requirements:
                raise ValueError(_INVALID)
            multiline = False
            continue
        label, value = _field(line)
        if label in _CLASS_LABELS or label in _RARITIES:
            raise ValueError(_INVALID)
        if label in {"item level", "уровень предмета"}:
            if item_level is not None:
                raise ValueError(_INVALID)
            item_level = _number(value)
        elif label in _REQUIREMENTS:
            if requirements or multiline or ":" not in line:
                raise ValueError(_INVALID)
            multiline = not value
            if value:
                for token in value.split(","):
                    _add_requirement(requirements, token)
        elif label in {"required level", "требуемый уровень", "требуется уровень"}:
            _add_requirement(requirements, f"level {value}")
        elif multiline:
            _add_requirement(requirements, line)
        else:
            # A standalone Level: is a gem property, not a character requirement.
            properties.append(line)
            if not has_stat and label and value and any(char.isdecimal() for char in value):
                has_stat = True
    if (multiline and not requirements) or not (item_level or requirements or has_stat):
        raise ValueError(_INVALID)
    return {
        "name": names[0],
        "base_type": names[1] if len(names) == 2 else None,
        "item_class": item_class,
        "rarity": rarity,
        "required_level": requirements.get("level"),
        "item_level": item_level,
        "requirements": requirements,
        "properties": properties,
    }


# Match only the current count. Capacity, costs, modifiers and even the rest of
# the charge line stay in the identity. An ambiguous duplicate is never masked.
_FLASK_CLASSES = {
    "life flasks", "mana flasks", "flasks",
    "флаконы жизни", "флаконы здоровья", "флаконы маны", "флаконы",
}
_CURRENT_CHARGES = re.compile(
    r"(?:(?:Currently has|Содержит) (?P<count>[0-9]{1,4}) (?:Charges?|заряд(?:а|ов)?)"
    r"|(?:Charges|Current Charges|Заряды|Зарядов|Текущие заряды|Сейчас зарядов|"
    r"В данный момент зарядов|Содержит зарядов): "
    r"(?P<current>[0-9]{1,4})(?:(?:/| из | of )(?P<capacity>[0-9]{1,4}))?)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class _ItemCopy:
    lines: tuple[str, ...]
    stable: tuple[str, ...]
    charge_index: int | None = None
    charges: int | None = None


def _validated_copy(text: str) -> _ItemCopy:
    item = parse_item(text)
    # Preserve whitespace and separators, including section boundaries. Only
    # the platform-specific newline encoding is irrelevant to stable identity.
    raw_lines = text.splitlines()
    if len(raw_lines) > _MAX_LINES or any(len(line) > _MAX_LINE_CHARS for line in raw_lines):
        raise ValueError(_INVALID)
    lines = tuple(raw_lines)
    if item["item_class"].casefold() not in _FLASK_CLASSES:
        return _ItemCopy(lines, lines)

    divider = next(i for i, line in enumerate(lines) if line.strip() == _DIVIDER)
    candidate = None
    for i in range(divider + 1, len(lines)):
        match = _CURRENT_CHARGES.fullmatch(lines[i])
        if not match:
            continue
        if candidate is not None:
            return _ItemCopy(lines, lines)
        candidate = (i, match)
    if candidate is None:
        return _ItemCopy(lines, lines)
    index, match = candidate
    group = "count" if match["count"] else "current"
    count = int(match[group])
    if match["capacity"] and count > int(match["capacity"]):
        return _ItemCopy(lines, lines)
    start, end = match.span(group)
    # NUL cannot occur in a validated copy, so no literal property can collide.
    masked = lines[index][:start] + "\0" + lines[index][end:]
    return _ItemCopy(lines, (*lines[:index], masked, *lines[index + 1:]), index, count)


def inspect_at(op: CheckedAction, point: Point, guard: Rectangle, *, allow_ownerless: bool = False) -> None:
    from winact_mcp.core.clipboard_reader import OwnerRefusal, copy_at
    from winact_mcp.state.frames import FrameRefusal

    if not matches_process(op.frame.window.process):
        raise FrameRefusal("unsupported_process")
    try:
        update, hovered = copy_at(op, point, guard, allow_ownerless=allow_ownerless)
    except FrameRefusal as exc:
        if str(exc) != "clipboard_owner_unavailable" or not op.context.check_policy("screenshot", {}):
            raise
        from winact_mcp.core.scan import sample_tooltip

        op.data.update(text_status=str(exc), image_status="unverified", owner_verified=False,
                       owner_status=exc.reason if isinstance(exc, OwnerRefusal) else "unavailable")
        image = sample_tooltip(op, point, guard, op.frame.pixels, 0)
        if image is None:
            raise
        bounds, op.last = image
        op.data.update(image_status="ok", bounds=bounds.model_dump(), last_confirmed_step="tooltip_captured")
        return
    try:
        item = parse_item(update.text)
    except ValueError:
        raise FrameRefusal("invalid_item_format") from None
    if update.owner_verified:
        op.data.update(effect_verified=True, last_confirmed_step="verified")
    else:
        from winact_mcp.core.scan import corroborate, sample_tooltip

        image = None
        if op.timeout and op.context.check_policy("screenshot", {}):
            image = sample_tooltip(op, point, guard, op.frame.pixels, 0)
        confirmation = corroborate(op, point, guard, update.text, item, hovered, image)
        confirmed = confirmation == "tooltip_confirmed"
        op.data.update(confirmation=confirmation, effect_verified=confirmed,
                       text_status=confirmation if confirmed else "owner_unverified")
        if confirmed:
            op.data["last_confirmed_step"] = confirmation
    op.data.update(item=item, fresh=True, owner_verified=update.owner_verified,
                   owner_status="pid_matched" if update.owner_verified else "null_owner")


__all__ = ["inspect_at", "matches_process", "parse_item"]
