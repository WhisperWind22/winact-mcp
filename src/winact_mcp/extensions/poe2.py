"""Process and clipboard format checks for the optional PoE 2 item reader."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from winact_mcp.core.checked_action import CheckedAction, GuardMode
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
_UNCUT = re.compile(
    r"(?:Uncut (?:Skill|Support|Spirit) Gem|"
    r"(?:Необработанный|Неогран[её]нный) камень (?:умения|умений|поддержки|духа))"
    r"(?: (?P<level>\((?:Level|Уровень|Ур\.?)\s*:?\s*[1-9][0-9]?\)|"
    r"[1-9][0-9]?(?:-го уровня)?|I{1,3}|IV|V))?", re.IGNORECASE,
)
_GEM_DETAIL = re.compile(
    r"(?:Level|Уровень|Ур\.?)\s*:?\s*[1-9][0-9]?|"
    r"(?:Right[- ]click|Щ[её]лкните правой кнопкой|Нажмите правой кнопкой)\b.*",
    re.IGNORECASE,
)
_REQUIREMENTS = {"requires", "requirements", "требуется", "требования"}
_CUT_GEM_CLASSES = {
    "skill gems", "support gems", "spirit gems", "камни умений", "камни поддержки", "камни духа",
}
_RELIQUARY_KEYS = {
    "vault keys": (
        "currency",
        re.compile(r"[a-z]+(?:[ '’-][a-z]+)* reliquary key", re.IGNORECASE),
        re.compile(r"Open a Reliquary portal by using this item at The Reliquary Vault\. Can only be used once\."),
    ),
    "ключи от хранилищ": (
        "валюта",
        re.compile(r"Ключ от (?:[а-яё]+ )*Реликвария(?: [а-яё]+)*", re.IGNORECASE),
        re.compile(r"Используйте этот предмет в хранилище Реликвария, чтобы открыть портал Реликвария"
                   r" ?\. Можно использовать один раз\."),
    ),
}
_GEM_LEVELS = {"level", "уровень", "ур.", "ур"}
_RU_SUPPORT_FIELDS = {"категория", "требования камней поддержки", "множитель расхода ресурсов"}
_RU_SUPPORT_USAGE = (
    "Вставьте в гнездо для камня поддержки в окне умений, чтобы применить эффекты камня к выбранному умению. "
    "Нельзя использовать несколько камней поддержки одной и той же категории на одном умении."
)
_GEM_VALUE_FIELDS = {
    "cost", "resource cost", "mana cost", "spirit reservation", "reservation", "cost multiplier",
    "attack speed", "attack damage", "cast time", "cooldown time", "sockets",
    "расход ресурсов", "удержано ресурсов", "скорость атаки", "урон от атаки",
    "добавленное время атаки", "лимит кристаллов льда", "вызывает взрывов", "перезарядка",
    "лимит колоколов", "гнезда", "гнёзда",
}
_WEAPONS = {
    "any martial weapon", "quarterstaff", "bow", "crossbow", "spear", "mace", "flail", "axe", "sword",
    "dagger", "wand", "staff", "sceptre", "unarmed", "shield",
    "любое боевое оружие", "боевой посох", "лук", "арбалет", "копьё", "копье", "булава", "цеп", "топор",
    "меч", "кинжал", "жезл", "посох", "скипетр", "без оружия", "щит",
}
_ATTRIBUTES = {
    "level": "level", "уровень": "level", "ур": "level",
    "strength": "strength", "str": "strength", "сила": "strength", "сил": "strength",
    "dexterity": "dexterity", "dex": "dexterity", "ловкость": "dexterity", "ловк": "dexterity",
    "intelligence": "intelligence", "int": "intelligence", "интеллект": "intelligence", "инт": "intelligence",
}


class ItemFormatError(ValueError):
    """Stable failure reason safe to report without including clipboard data."""

    def __init__(self, reason: str = "ambiguous_structure") -> None:
        super().__init__(_INVALID)
        self.reason = reason


def matches_process(name: str) -> bool:
    """Match an executable basename, never a title, path or command line."""
    return isinstance(name, str) and name.isascii() and name.lower() in _EXECUTABLES


def _field(line: str) -> tuple[str, str]:
    label, _, value = line.partition(":")
    return label.strip().casefold(), value.strip()


def _number(value: str, maximum: int = 100) -> int:
    if not re.fullmatch(r"[0-9]{1,4}", value):
        raise ItemFormatError()
    number = int(value)
    if not 1 <= number <= maximum:
        raise ItemFormatError()
    return number


def _add_requirement(requirements: dict[str, int], token: str) -> None:
    # Inline copies use "64 (unmet) Dex"; older copies use "Dex: 64 (unmet)".
    clean = re.sub(r"\((?:augmented|unmet)\)", "", token.casefold())
    if ":" in clean:
        label, amount = _field(clean)
    else:
        words = clean.split()
        if len(words) != 2:
            raise ItemFormatError()
        label, amount = words
        if label.isdecimal():
            label, amount = amount, label
    key = _ATTRIBUTES.get(label.removesuffix("."))
    if key is None or key in requirements:
        raise ItemFormatError()
    requirements[key] = _number(amount, 100 if key == "level" else 9999)


def _header(lines: list[str], standard_only: bool) -> tuple[str | None, str | None, list[str], int, bool]:
    """Uncut gems can omit either label. Never manufacture class or rarity."""
    index = 0
    item_class = rarity = None
    label, value = _field(lines[index])
    if label in _CLASS_LABELS:
        if not value or ":" in value:
            raise ItemFormatError()
        item_class = value
        index += 1
    if index < len(lines):
        rarity_label, value = _field(lines[index])
        if rarity_label in _RARITIES:
            if item_class and (rarity_label == "редкость") != label.startswith("класс"):
                raise ItemFormatError()
            if value.casefold() not in _RARITIES[rarity_label]:
                raise ItemFormatError("unsupported_format" if value else "ambiguous_structure")
            rarity = value
            index += 1
    if index >= len(lines):
        raise ItemFormatError()
    name = lines[index].strip()
    gem = None if standard_only else _UNCUT.fullmatch(name)
    if gem:
        # Some copies put the gem level in the title, others on its own line.
        evidence = bool(gem["level"]) or any(_GEM_DETAIL.fullmatch(line.strip()) for line in lines[index + 1:])
        return item_class, rarity, [name], index + 1, evidence
    if index == 0:
        raise ItemFormatError("unsupported_format")
    if index != 2 or len(lines) < 5:
        raise ItemFormatError()
    divider = 3 if lines[3].strip() == _DIVIDER else 4
    names = [line.strip() for line in lines[2:divider]]
    if lines[divider].strip() != _DIVIDER or any(
        not name or ":" in name or name == _DIVIDER for name in names
    ):
        raise ItemFormatError()
    return item_class, rarity, names, divider + 1, False


def _reliquary_key(
    item_class: str | None, rarity: str | None, names: list[str], lines: list[str], body: int,
) -> bool:
    shape = _RELIQUARY_KEYS.get((item_class or "").casefold())
    if shape is None or len(names) != 1 or len(lines) - body < 3:
        return False
    expected_rarity, name, usage = shape
    if ((rarity or "").casefold() != expected_rarity or not name.fullmatch(names[0])
            or lines[-2].strip() != _DIVIDER or not usage.fullmatch(lines[-1].strip())):
        return False
    # The use instruction is evidence only in its own section, after nonempty lore.
    for index in range(body, len(lines) - 2):
        lore = lines[index].strip()
        if ":" in lore or not any(char.isalpha() for char in lore) or usage.search(lore):
            return False
    return True


def _plain_text(line: str) -> bool:
    return ":" not in line and any(char.isalpha() for char in line)


def _validate_russian_support(lines: list[str], body: int) -> None:
    sections: list[list[str]] = [[]]
    for index in range(body, len(lines)):
        line = lines[index].strip()
        if line == _DIVIDER:
            sections.append([])
        elif line:
            sections[-1].append(line)
    if len(sections) != 5 or not all(sections):
        raise ItemFormatError()
    metadata, attributes, description, effects, usage = sections
    if len(metadata) not in (2, 3) or len(attributes) != 1 or usage != [_RU_SUPPORT_USAGE]:
        raise ItemFormatError()
    tag, *tags = metadata[0].split(",")
    category_label, category = _field(metadata[1])
    attribute_label, attribute = _field(attributes[0])
    if (tag.strip().casefold() != "поддержка" or not all(map(_plain_text, tags))
            or category_label != "категория" or not _plain_text(category)
            or attribute_label != "требования камней поддержки"
            or not re.fullmatch(r"\+[1-9][0-9]{0,3} (?:Сила|Ловк|Ловкость|Инт|Интеллект)", attribute, re.I)
            or not all(map(_plain_text, description))
            or not all(map(_plain_text, effects))):
        raise ItemFormatError()
    if len(metadata) == 3:
        label, multiplier = _field(metadata[2])
        if label != "множитель расхода ресурсов" or not re.fullmatch(r"[1-9][0-9]{0,3}%", multiplier):
            raise ItemFormatError()


def parse_item(text: str, *, standard_only: bool = False) -> dict[str, Any]:
    """Parse one bounded English or Russian item copy without guessing missing levels."""
    if not isinstance(text, str) or not text:
        raise ItemFormatError("unsupported_format")
    if len(text) > _MAX_CHARS:
        raise ItemFormatError("text_limit_exceeded")
    if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ud800-\udfff]", text):
        raise ItemFormatError("malformed_text")
    lines = text.removeprefix("\ufeff").strip().splitlines()
    if not lines:
        raise ItemFormatError("unsupported_format")
    if len(lines) > _MAX_LINES or any(len(line) > _MAX_LINE_CHARS for line in lines):
        raise ItemFormatError("text_limit_exceeded")
    item_class, rarity, names, body, has_stat = _header(lines, standard_only)
    cut_gem = ((item_class or "").casefold() in _CUT_GEM_CLASSES
               and (rarity or "").casefold() in {"gem", "камень"} and _UNCUT.fullmatch(names[0]) is None)
    if cut_gem and (len(names) != 1 or lines[-1].strip() == _DIVIDER):
        raise ItemFormatError()
    # These copies carry a category and a socket attribute cost, not a gem
    # level or character requirements. The title's tier is not a level.
    russian_support_class = (item_class or "").casefold() == "камни поддержки"
    russian_support = (
        body < len(lines)
        and (russian_support_class or lines[body].partition(",")[0].strip().casefold() == "поддержка")
        and any(_field(lines[index])[0] in _RU_SUPPORT_FIELDS for index in range(body, len(lines)))
    )
    if russian_support:
        if not (cut_gem and russian_support_class and (rarity or "").casefold() == "камень"
                and _plain_text(names[0])):
            raise ItemFormatError()
        _validate_russian_support(lines, body)
    requirements: dict[str, int] = {}
    properties: list[str] = []
    item_level = gem_level = None
    weapon_seen = False
    multiline = False
    for raw in lines[body:]:
        line = raw.strip()
        if not line or line == _DIVIDER:
            if multiline and not requirements:
                raise ItemFormatError()
            multiline = False
            continue
        label, value = _field(line)
        if label in _CLASS_LABELS or label in _RARITIES:
            raise ItemFormatError()
        if cut_gem and label in _GEM_VALUE_FIELDS and not value:
            raise ItemFormatError()
        if cut_gem and label in _GEM_LEVELS:
            if gem_level is not None or multiline:
                raise ItemFormatError()
            # The cap marker belongs to the gem level, not to requirements.
            gem_level = _number(value if label == "level" else value.removesuffix(" (макс.)"))
            properties.append(line)
        elif label in {"item level", "уровень предмета"}:
            if item_level is not None:
                raise ItemFormatError()
            item_level = _number(value)
        elif label in _REQUIREMENTS:
            # Cut gems can list character stats and weapon eligibility on separate lines.
            if cut_gem and not multiline and value.casefold() in _WEAPONS:
                if weapon_seen:
                    raise ItemFormatError()
                weapon_seen = True
                properties.append(line)
                continue
            if requirements or multiline or ":" not in line:
                raise ItemFormatError()
            multiline = not value
            if value:
                for token in value.split(","):
                    _add_requirement(requirements, token)
        elif label in {"required level", "требуемый уровень", "требуется уровень"}:
            _add_requirement(requirements, f"level {value}")
        elif multiline:
            _add_requirement(requirements, line)
        else:
            properties.append(line)
            if not has_stat and label and value and any(char.isdecimal() for char in value):
                has_stat = True
    if (multiline and not requirements) or (cut_gem and not russian_support and gem_level is None) or not (
        russian_support or gem_level or item_level or requirements or has_stat
        or _reliquary_key(item_class, rarity, names, lines, body)
    ):
        raise ItemFormatError()
    item = {
        "name": names[0],
        "base_type": names[1] if len(names) == 2 else None,
        "item_class": item_class,
        "rarity": rarity,
        "required_level": requirements.get("level"),
        "item_level": item_level,
        "requirements": requirements,
        "properties": properties,
    }
    if gem_level is not None:
        item["gem_level"] = gem_level
    return item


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
    item = parse_item(text, standard_only=True)
    # Preserve whitespace and separators, including section boundaries. Only
    # the platform-specific newline encoding is irrelevant to stable identity.
    raw_lines = text.replace("\r\n", "\n").replace("\r", "\n").removesuffix("\n").split("\n")
    if len(raw_lines) > _MAX_LINES or any(len(line) > _MAX_LINE_CHARS for line in raw_lines):
        raise ValueError(_INVALID)
    lines = tuple(raw_lines)
    # The display parser also accepts Unicode line/paragraph separators.
    # Keep them literal, but don't infer charge boundaries in such copies.
    if item["item_class"].casefold() not in _FLASK_CLASSES or "\u2028" in text or "\u2029" in text:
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
    raw_count = match[group]
    count = int(raw_count)
    if raw_count != str(count) or (match["capacity"] and count > int(match["capacity"])):
        return _ItemCopy(lines, lines)
    start, end = match.span(group)
    # NUL cannot occur in a validated copy, so no literal property can collide.
    masked = lines[index][:start] + "\0" + lines[index][end:]
    return _ItemCopy(lines, (*lines[:index], masked, *lines[index + 1:]), index, count)


def inspect_at(op: CheckedAction, point: Point, guard: Rectangle, *, allow_ownerless: bool = False,
               guards: list[Rectangle] | None = None, guard_mode: GuardMode = "strict",
               require_tooltip_match: bool = True) -> None:
    from winact_mcp.core.scan import inspect_point
    from winact_mcp.core.scan_guard import ScanGuard
    from winact_mcp.state.frames import FrameRefusal

    if not matches_process(op.frame.window.process):
        raise FrameRefusal("unsupported_process")
    tracker = ScanGuard(op, guard, guards, guard_mode=guard_mode, require_tooltip_match=require_tooltip_match)
    tracker.bind_inventory_source(point)
    row, image = inspect_point(op, point, tracker, allow_ownerless=allow_ownerless,
                               images=False, delay=0, ref="text:item")
    op.data.update(row, effect_verified=row["usable"], text_status=row["status"])
    if row["usable"]:
        op.data["last_confirmed_step"] = row["confirmation"]
    elif image is not None:
        bounds, op.last = image
        op.data.update(image_status="ok", bounds=bounds.model_dump(), last_confirmed_step="tooltip_captured")
    if not row["fresh"] and image is None:
        raise FrameRefusal("clipboard_not_updated" if row["status"] == "no_update" else row["status"])


__all__ = ["inspect_at", "matches_process", "parse_item"]
