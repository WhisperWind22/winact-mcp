"""Parse explicit English/Russian PoE 2 panel cells; never substitute a default for OCR."""

from collections.abc import Mapping
import re
from typing import Any
from unicodedata import normalize

from winact_mcp.extensions.poe2_snapshot_models import Constraints


CHARACTER_FIELDS = (
    "name", "level", "class", "ascendancy", "league", "life", "mana", "energy_shield", "evasion_percent",
    "fire_resistance", "cold_resistance", "lightning_resistance", "chaos_resistance", "strength",
    "dexterity", "intelligence", "spirit", "reserved_spirit", "reserved_mana", "gold", "active_weapon_set",
    "passive_points", "ascendancy_points", "weapon_set_points",
)
STAT_FIELDS = CHARACTER_FIELDS[5:20]
SKILL_FIELDS = (
    "skill", "level", "supports", "free_sockets", "weapon_set_i", "weapon_set_ii", "key", "dps",
    "mana_cost", "spirit_cost", "enabled",
)
TITLES = {
    "character": {"character", "character panel", "персонаж", "герой"},
    "skills": {"skills", "skill gems", "умения", "камни умений", "навыки"},
    "passives": {
        "passive skill tree", "passive skills", "passive tree",
        "дерево пассивных умений", "дерево талантов", "пассивные умения",
    },
}
_ON = {"on", "enabled", "yes", "true", "✓", "✔", "вкл", "да", "включено", "доступно"}
_OFF = {"off", "disabled", "no", "false", "✗", "✘", "выкл", "нет", "отключено", "недоступно", "cannot be used"}
_EMPTY = {"empty", "empty slot", "пусто", "пустое гнездо"}
_NONE = {"none", "no supports", "нет", "нет поддержек", "без поддержки"}
_LABELS = {
    "level": {"level", "уровень", "ур."},
    "supports": {"supports", "support gems", "поддержки", "камни поддержки"},
    "evasion_percent": {"evasion", "chance to evade", "уклонение", "шанс уклонения"},
    "fire_resistance": {"fire resistance", "fire", "сопротивление огню", "огонь"},
    "cold_resistance": {"cold resistance", "cold", "сопротивление холоду", "холод"},
    "lightning_resistance": {"lightning resistance", "lightning", "сопротивление молнии", "молния"},
    "chaos_resistance": {"chaos resistance", "chaos", "сопротивление хаосу", "хаос"},
    "life": {"life", "жизнь", "здоровье"}, "mana": {"mana", "мана"},
    "energy_shield": {"energy shield", "энергетический щит"},
    "strength": {"strength", "сила"}, "dexterity": {"dexterity", "ловкость"},
    "intelligence": {"intelligence", "интеллект"}, "spirit": {"spirit", "дух"}, "gold": {"gold", "золото"},
    "reserved_spirit": {"spirit reserved", "reserved spirit", "зарезервировано духа"},
    "reserved_mana": {"mana reserved", "reserved mana", "зарезервировано маны"},
    "passive_points": {"passive skill points", "passive points", "очки пассивных умений", "очки талантов"},
    "ascendancy_points": {"ascendancy points", "очки восхождения"},
    "weapon_set_points": {"weapon set points", "очки комплектов оружия"},
    "free_sockets": {"free sockets", "empty sockets", "свободные гнёзда", "свободные гнезда"},
    "dps": {"dps", "damage per second", "увс", "урон в секунду"},
    "mana_cost": {"mana cost", "расход маны", "затраты маны"},
    "spirit_cost": {"spirit cost", "расход духа", "затраты духа"},
    "refund": {"refund cost", "cost to refund", "стоимость возврата", "стоимость сброса"},
}
_TEXT = {"name", "class", "ascendancy", "league", "skill", "effects"}
_INTEGER = r"(?:0|[1-9][0-9]{0,9}|[1-9][0-9]{0,2}(?: [0-9]{3}){1,3})"
_NUM = re.compile(rf"(?P<number>[+-]?{_INTEGER})(?P<decimal>[.,][0-9]{{1,2}})?(?P<percent> ?%)?")


def clean(text: str) -> str:
    return " ".join(normalize("NFKC", text).casefold().split()).replace("−", "-")


def _unlabel(key: str, text: str) -> str:
    for label in sorted(_LABELS.get(key, ()), key=len, reverse=True):
        if text.startswith((label + " ", label + ":")):
            return text[len(label):].lstrip(": ")
    return text


def _number(key: str, text: str) -> float | int | None:
    if key == "refund":
        text = re.sub(r" (?:gold|золота)$", "", text)
    percent = key == "evasion_percent" or key.endswith("_resistance")
    # With exact labelled cells, English comma-grouped DPS/amounts are supported as well.
    if re.fullmatch(r"[+-]?[1-9][0-9]{0,2}(?:,[0-9]{3})+(?:\.[0-9]{1,2})?(?: ?%)?", text):
        text = text.replace(",", "")
    match = _NUM.fullmatch(text)
    if not match or bool(match["percent"]) != percent:
        return None
    value: float | int = int(match["number"].replace(" ", ""))
    if match["decimal"]:
        if key != "dps" and not percent:
            return None
        value = float((match["number"] + match["decimal"].replace(",", ".")).replace(" ", ""))
    if key == "level":
        return value if 1 <= value <= 100 else None
    if key == "free_sockets":
        return value if 0 <= value <= 6 else None
    if percent:
        return value if -100 <= value <= 100 else None
    return value if 0 <= value <= 10**9 else None


def parse_cell(key: str, raw: str) -> Any:
    value = clean(raw)
    if not value or len(value) > 1024 or any(ord(c) < 32 for c in value):
        return None
    if key in {"active_weapon_set", "tree"}:
        if key == "tree" and value in {"general", "общие", "обычные", "ascendancy", "восхождение"}:
            return "general" if value in {"general", "общие", "обычные"} else "ascendancy"
        for label in ("weapon set", "комплект оружия"):
            if value.startswith(label + " "):
                value = value[len(label) + 1:]
        return value.upper() if value in {"i", "ii"} else None
    if key in {"enabled", "weapon_set_i", "weapon_set_ii"}:
        return True if value in _ON else False if value in _OFF else None
    if key == "allocation":
        if value in {"allocated", "выбран", "распределено", "выбрано"}:
            return True
        return False if value in {"unallocated", "не выбран", "не распределено", "не выбрано"} else None
    if key == "connection":
        return True if value == "connected" else False if value == "disconnected" else None
    if key in _TEXT:
        # A visible empty skill slot is positive evidence, not a blank OCR crop.
        if key == "skill" and value in _EMPTY:
            return False
        return raw.strip() if any(c.isalpha() for c in value) else None
    if key == "supports":
        entries = [r.strip() for r in re.split(r"[\r\n;]+", raw) if r.strip()]
        if not entries:
            return None
        prefix, separator, rest = entries[0].partition(":")
        if clean(prefix) in _LABELS["supports"]:
            entries = ([rest.strip()] if separator and rest.strip() else []) + entries[1:]
        if len(entries) == 1 and clean(entries[0]) in _NONE:
            return []
        if 1 <= len(entries) <= 6 and all(clean(r) not in _NONE and any(c.isalpha() for c in r) for r in entries):
            return entries
        return None
    if key == "key":
        return "unbound" if value in _NONE | {"unbound", "не назначено"} else (
            value.upper() if re.fullmatch(r"[a-z0-9]|f(?:[1-9]|1[0-2])|lmb|mmb|rmb", value) else None
        )
    return _number(key, _unlabel(key, value))


def constraint_outcomes(sets: Mapping[str, Mapping[str, Any]], constraints: Constraints,
                        before: Mapping[str, Mapping[str, Any]] | None = None) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    floors = {
        "evasion_percent": constraints.minimum_evasion_percent,
        "fire_resistance": constraints.minimum_elemental_resistance,
        "cold_resistance": constraints.minimum_elemental_resistance,
        "lightning_resistance": constraints.minimum_elemental_resistance,
        "chaos_resistance": constraints.minimum_chaos_resistance,
        "life": constraints.minimum_life,
        "energy_shield": constraints.minimum_energy_shield,
    }
    violations: list[dict[str, Any]] = []
    unknown: list[dict[str, str]] = []
    for weapon_set, row in sets.items():
        for key, minimum in floors.items():
            if minimum is None:
                continue
            actual = row.get(key)
            if actual is None:
                unknown.append({"stat": key, "weapon_set": weapon_set})
            elif actual < minimum:
                violations.append({"stat": key, "weapon_set": weapon_set, "after": actual,
                                   "before": before.get(weapon_set, {}).get(key) if before else None, "minimum": minimum})
    return violations, unknown
