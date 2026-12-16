"""Compare a local PoB 2 XML model with explicit observations, without GUI access."""

from __future__ import annotations

import json
import os
import re
import stat
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

_SLOTS = (
    "Helmet", "Body Armour", "Gloves", "Boots", "Amulet", "Ring 1", "Ring 2", "Belt",
    "Weapon 1", "Weapon 2", "Weapon 1 Swap", "Weapon 2 Swap", "Flask 1", "Flask 2",
    "Charm 1", "Charm 2", "Charm 3",
)
_STATS = (
    "Str", "Dex", "Int", "Life", "Mana", "EnergyShield", "Spirit", "Armour", "Evasion",
    "FireResist", "ColdResist", "LightningResist", "ChaosResist",
)
_DPS = ("FullDPS", "TotalDPS", "CombinedDPS", "TotalDotDPS", "HitDPS", "BleedDPS", "PoisonDPS")
_RARITIES = ("normal", "magic", "rare", "unique")
_HELP = f"""Usage: python scripts/compare_pob.py BUILD.xml OBSERVED.json

Read two UTF-8 regular files on trusted local storage (XML <= 4 MiB, JSON
<= 64 KiB). No URLs, links, DTDs, entity declarations or compressed codes.
Use a PoB 2 export with Items/@activeItemSet selecting an ItemSet by id.

Example observation (supply one or both nonempty maps):
{{"slots":{{"Helmet":{{"rarity":"Rare","name":"Storm Crown",
  "base_type":"Iron Greathelm","item_level":75}},"Ring 2":null}},
 "stats":{{"Str":132,"Life":1700,"FireResist":75}}}}

Use exact XML slot names (including Swap; no automatic weapon switching):
  {', '.join(_SLOTS)}
Use null ONLY for confirmed empty. Omit unobserved entries. Project English
inspect_item fields: rarity (Normal/Magic/Rare/Unique) and name required;
base_type for Rare/Unique, optional item_level integer 1..100. PoB item
headers are not clipboard copies. Only supply directly comparable English
headers. No mod, variant, roll or instance identity is inferred.

stats: exact PlayerStat keys with integer observations in the same units
and conditions (totals, not remaining resources; capped resistances in
percentage points; absolute values below 1 billion). Omit uncertain mappings.
No aliases or rounding:
  {', '.join(_STATS)}
DPS is model-only, never compared with a tooltip or used to infer staleness.

JSON stdout: stale = conflicting evidence, not proof of which input is older;
unknown = missing, ambiguous or unsupported evidence; match = supplied fields
only. A conflict takes precedence over unknown; check both lists of results.
Only requested observations are compared. Unrecognised keys are counted,
not echoed. Exit 0 for a report, 2 for invalid arguments/files.
"""


def _read_local(filename: str, limit: int) -> str:
    # Reject network/device syntax before any filesystem lookup.
    if len(filename) > 4096 or filename.startswith(("//", "\\\\")):
        raise ValueError
    path = Path(filename)
    if len(path.parts) > 128 or ":" in filename[len(path.drive):]:
        raise ValueError
    if sys.platform == "win32":
        import ctypes

        if path.drive and not re.fullmatch(r"[A-Za-z]:", path.drive):
            raise ValueError
        path = path.absolute()
        reserved = os.path.isreserved(path) if sys.version_info >= (3, 13) else path.is_reserved()
        if not re.fullmatch(r"[A-Za-z]:", path.drive) or reserved:
            raise ValueError
        if ctypes.windll.kernel32.GetDriveTypeW(path.anchor) not in (2, 3, 5, 6):
            raise ValueError
    for part in (*reversed(path.parents), path):
        info = part.lstat()
        if stat.S_ISLNK(info.st_mode) or (
            getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise ValueError
    if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
        raise ValueError
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError
    return data.decode("utf-8-sig")


class _BuildTree(ET.TreeBuilder):
    """Reject declarations before expansion and cap the in-memory tree."""

    def __init__(self) -> None:
        super().__init__()
        self.depth = self.nodes = 0

    def doctype(self, name: str, pubid: str | None, system: str | None) -> None:
        raise ValueError

    def start_ns(self, prefix: str, uri: str) -> None:
        raise ValueError

    def start(self, tag: str, attrs: dict[str, str]) -> ET.Element:
        self.nodes += 1
        self.depth += 1
        if self.nodes > 40_000 or self.depth > 32 or len(attrs) > 128:
            raise ValueError
        return super().start(tag, attrs)

    def end(self, tag: str) -> ET.Element:
        self.depth -= 1
        return super().end(tag)


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def _reject_number(token: str) -> None:
    raise ValueError


def _observations(text: str) -> tuple[dict[str, Any], dict[str, Any]]:
    data = json.loads(text, object_pairs_hook=_unique, parse_float=_reject_number,
                      parse_constant=_reject_number)
    if not isinstance(data, dict) or data.keys() - {"slots", "stats"}:
        raise ValueError
    slots, stats = data.get("slots", {}), data.get("stats", {})
    if not isinstance(slots, dict) or not isinstance(stats, dict) or not (slots or stats):
        raise ValueError
    for item in slots.values():
        if item is None:
            continue
        if not isinstance(item, dict) or item.keys() - {"name", "rarity", "base_type", "item_level"}:
            raise ValueError
        for key in ("name", "rarity", "base_type"):
            if key == "base_type" and item.get(key) is None:
                continue
            field = item.get(key)
            if not isinstance(field, str) or not field.strip() or len(field) > 512 or not field.isprintable():
                raise ValueError
        level = item.get("item_level")
        if level is not None and (type(level) is not int or not 1 <= level <= 100):
            raise ValueError
    if any(type(value) is not int or abs(value) > 999_999_999 for value in stats.values()):
        raise ValueError
    return slots, stats


def _item_fields(item: ET.Element) -> dict[str, Any] | None:
    # PoB serializes its own header followed by metadata and modifiers, not
    # inspect_item text. Never search arbitrary lines for a matching name.
    text = item.text or ""
    if len(text) > 16_384 or len(item):
        return None
    lines = text.strip().splitlines()
    if not lines or not lines[0].startswith("Rarity: "):
        return None
    rarity = lines[0][8:].strip().lower()
    count = 2 if rarity in ("rare", "unique") else 1
    if rarity not in _RARITIES or len(lines) <= count:
        return None
    names = [line.strip() for line in lines[1:count + 1]]
    if any(not name or len(name) > 512 or re.search(r"[:{}\[\]]|^-+$", name) for name in names):
        return None
    fields: dict[str, Any] = {"rarity": rarity, "name": names[0]}
    if count == 2:
        fields["base_type"] = names[1]
    levels = [line.strip() for line in lines if line.strip().startswith("Item Level:")]
    if len(levels) == 1 and re.fullmatch(r"Item Level: (?:[1-9][0-9]?|100)", levels[0]):
        fields["item_level"] = int(levels[0][12:])
    return fields


def _unknown(reason: str) -> dict[str, Any]:
    return {"status": "unknown", "reason": reason}


def _slot(items: ET.Element, active: ET.Element, name: str, observed: dict[str, Any] | None) -> dict[str, Any]:
    slots = [slot for slot in active.iterfind("Slot") if slot.get("name") == name]
    if len(slots) != 1:
        return _unknown("missing_or_duplicate_slot")
    ref = slots[0].get("itemId", "")
    if not re.fullmatch(r"0|[1-9][0-9]{0,8}", ref):
        return _unknown("unsupported_item_reference")
    if ref == "0":
        if observed is None:
            return {"status": "match", "reason": "both_empty"}
        return {"status": "stale", "reason": "model_slot_empty"}
    candidates = [item for item in items.iterfind("Item") if item.get("id") == ref]
    if len(candidates) != 1:
        return _unknown("missing_or_duplicate_item")
    if observed is None:
        return {"status": "stale", "reason": "observed_slot_empty"}
    model = _item_fields(candidates[0])
    rarity = observed["rarity"].lower()
    if model is None or rarity not in _RARITIES:
        return _unknown("unsupported_item_header")
    if bool(observed.get("base_type")) != (rarity in ("rare", "unique")):
        return _unknown("unsupported_observed_base_type")
    supplied = {key: value for key, value in observed.items() if value is not None}
    supplied["rarity"] = rarity
    differences = sorted(key for key in supplied.keys() & model.keys() if supplied[key] != model[key])
    if differences:
        return {"status": "stale", "reason": "different_fields", "fields": differences}
    if supplied.keys() - model.keys():
        return _unknown("missing_or_ambiguous_model_item_level")
    return {"status": "match", "reason": "header_fields_only", "fields": sorted(supplied)}


def _gear(root: ET.Element, observed: dict[str, Any]) -> dict[str, Any]:
    sections = root.findall("Items")
    if len(sections) != 1:
        return _unknown("missing_or_duplicate_items_section")
    items = sections[0]
    ref = items.get("activeItemSet", "")
    sets = [group for group in items.iterfind("ItemSet") if group.get("id") == ref]
    if not re.fullmatch(r"[1-9][0-9]{0,8}", ref) or len(sets) != 1:
        return _unknown("missing_or_ambiguous_active_item_set")
    return {name: _slot(items, sets[0], name, observed[name]) for name in _SLOTS if name in observed}


def _player_stat(values: list[str], observed: int) -> dict[str, Any]:
    if len(values) != 1:
        return _unknown("missing_or_duplicate_player_stat")
    if not re.fullmatch(r"-?[0-9]{1,9}(?:\.0+)?", values[0]):
        return _unknown("unsupported_or_fractional_model_value")
    expected = int(values[0].partition(".")[0])
    if expected == observed:
        return {"status": "match", "reason": "equal_integer_stat"}
    return {"status": "stale", "reason": "model_higher" if expected > observed else "model_lower"}


def _compare(root: ET.Element, slots: dict[str, Any], stats: dict[str, Any]) -> dict[str, Any]:
    if root.tag not in ("PathOfBuilding", "PathOfBuilding2"):
        raise ValueError
    unknown_keys = len(slots.keys() - _SLOTS) + len(stats.keys() - (_STATS + _DPS))
    gear = _gear(root, slots) if slots else {}
    builds = root.findall("Build")
    values: dict[str, list[str]] = {}
    if len(builds) == 1:
        for entry in builds[0].iterfind("PlayerStat"):
            key = entry.get("stat", "")
            if key in _STATS or key in _DPS:
                values.setdefault(key, []).append(entry.get("value", ""))
    attributes = {key: _player_stat(values.get(key, []), stats[key]) for key in _STATS if key in stats}
    for key in _DPS:
        if key in stats:
            attributes[key] = _unknown("model_only_not_comparable")
    statuses = {row["status"] for row in attributes.values()}
    if "status" in gear:
        statuses.add(gear["status"])
    else:
        statuses.update(row["status"] for row in gear.values())
    if unknown_keys:
        statuses.add("unknown")
    return {
        "status": "stale" if "stale" in statuses else "unknown" if "unknown" in statuses else "match",
        "scope": "supplied_fields_only_not_item_identity_or_build_freshness",
        "slots": gear,
        "stats": attributes,
        "unsupported_observation_keys": unknown_keys,
        "model_only_dps_not_compared": [key for key in _DPS if key in values],
        "item_format": "pob_headers_not_clipboard_text_modifiers_not_compared",
    }


def main() -> int:
    args = sys.argv[1:]
    if args in (["-h"], ["--help"]):
        print(_HELP)
        return 0
    if len(args) != 2:
        print("Expected BUILD.xml OBSERVED.json; see --help.", file=sys.stderr)
        return 2
    stage = "build_xml"
    try:
        text = _read_local(args[0], 4 * 1024 * 1024)
        if "\x00" in text or "<!DOCTYPE" in text or "<!ENTITY" in text:
            raise ValueError
        root = ET.fromstring(text, parser=ET.XMLParser(target=_BuildTree()))
        stage = "observation_json"
        slots, stats = _observations(_read_local(args[1], 64 * 1024))
        stage = "build_format"
        report = _compare(root, slots, stats)
    except (OSError, ValueError, ET.ParseError, RecursionError, OverflowError):
        print(json.dumps({"error": "invalid_or_unreadable_" + stage}), file=sys.stderr)
        return 2
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
