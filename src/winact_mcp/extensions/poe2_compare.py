"""Offline comparisons of supplied PoE 2 copies and slot observations."""

from __future__ import annotations

import json
import re
from difflib import SequenceMatcher
from hashlib import sha256
from typing import TYPE_CHECKING, Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr, TypeAdapter

from winact_mcp.extensions.poe2 import ITEM_DIVIDER, MAX_ITEM_CHARS, ItemCopy, validated_copy
from winact_mcp.extensions.poe2_listing import COMPOSITION_KEY, ListingCheck, ListingChecks
from winact_mcp.schemas import ToolResultEnvelope
from winact_mcp.state.frames import FrameRefusal

if TYPE_CHECKING:
    from winact_mcp.tools.context import ToolContext
    from winact_mcp.tools.contracts import ToolHandler


class _Evidence(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True, frozen=True)


class ItemPosition(_Evidence):
    area: Literal["equipment", "backpack", "stash"]
    index: Annotated[StrictInt, Field(ge=0, lt=576, description="Zero-based slot or row-major cell.")]
    tab: Annotated[StrictInt, Field(ge=0, le=9999)] = 0


_History = Annotated[list[ItemPosition], Field(max_length=64)]
_history = TypeAdapter(_History)


class SlotEvidence(_Evidence):
    position: ItemPosition
    state: Literal["item", "empty", "unknown"] = "unknown"
    text: StrictStr | None = Field(default=None, max_length=MAX_ITEM_CHARS, repr=False)


class GemEvidence(_Evidence):
    slot: Annotated[StrictInt, Field(ge=0, lt=64)]
    name: StrictStr = Field(min_length=1, max_length=128, repr=False)
    level: Annotated[StrictInt, Field(ge=1, le=100)]
    enabled: StrictBool


_Amount = Annotated[StrictInt, Field(ge=0, le=10**9)]
_Percent = Annotated[float, Field(strict=True, ge=-10000, le=10000, allow_inf_nan=False)]
_Rate = Annotated[float, Field(strict=True, ge=0, le=10**12, allow_inf_nan=False)]


class SetStats(_Evidence):
    """Observed values for one weapon set. Omitted values are unknown, not zero."""

    gems: Annotated[list[GemEvidence], Field(max_length=64)] | None = None
    spirit: _Amount | None = None
    reserved_spirit: _Amount | None = None
    life: _Amount | None = None
    mana: _Amount | None = None
    energy_shield: _Amount | None = None
    armour: _Amount | None = None
    evasion: _Amount | None = None
    block_pct: _Percent | None = None
    fire_resistance_pct: _Percent | None = None
    cold_resistance_pct: _Percent | None = None
    lightning_resistance_pct: _Percent | None = None
    chaos_resistance_pct: _Percent | None = None
    movement_speed_pct: _Percent | None = None
    attack_speed: _Rate | None = None
    cast_speed: _Rate | None = None
    dps: _Rate | None = None


class LoadoutSnapshot(_Evidence):
    equipped: SlotEvidence | None = None
    backpack: SlotEvidence | None = None
    reserved_return: SlotEvidence | None = None
    cursor: Literal["empty", "occupied", "unknown"] = "unknown"
    set_1: SetStats = Field(default_factory=SetStats)
    set_2: SetStats = Field(default_factory=SetStats)


def _result(tool: str, data: dict[str, Any], error: str | None = None) -> ToolResultEnvelope:
    return ToolResultEnvelope(
        tool=tool, status="error" if error else "ok", error=error,
        data=data, text=json.dumps(data, separators=(",", ":")),
    )


def _digest(value: str) -> str:
    return sha256(value.encode("utf-8")).hexdigest()


def _line(item: ItemCopy, i: int, header: int) -> dict[str, Any]:
    """Identify changed lines without copying untrusted modifiers into results."""
    raw = item.lines[i]
    line = raw.strip().casefold()
    label = line.partition(":")[0]
    result: dict[str, Any] = {"line": i + 1, "sha256": _digest(raw)}
    if header <= i < header + 3:
        kind = ("item_class", "rarity", "name")[i - header]
    elif line == ITEM_DIVIDER:
        kind = "divider"
    elif i == header + 3:
        kind = "base_type"
    elif i == item.charge_index:
        kind = "charges"
        result["value"] = item.charges
    elif label in {"quality", "качество"}:
        kind = "quality"
        if amount := re.match(r"[^:]+:\s*([+-]?[0-9]{1,4})%", line):
            result["value"] = int(amount[1])
    elif line in {"corrupted", "осквернено", "осквернен", "осквернён", "осквернена"}:
        kind = "corrupted"
    elif label in {"sockets", "гнезда", "гнёзда"}:
        kind = "sockets"
    elif "rune" in line or "рун" in line:
        kind = "rune"
    elif label in {"item level", "уровень предмета"}:
        kind = "item_level"
    elif label in {"requires", "requirements", "required level", "требуется", "требования",
                   "требуется уровень", "требуемый уровень"}:
        kind = "requirements"
    else:
        kind = "property"
    result["field"] = kind
    return result


def _diff(before: ItemCopy, after: ItemCopy) -> list[dict[str, Any]]:
    if before.lines == after.lines:
        return []

    # Parsing skips leading whitespace and an optional BOM. Keep original
    # line numbers, but classify the header relative to its actual start.
    def header(item: ItemCopy) -> int:
        return next(i for i, line in enumerate(item.lines) if line.removeprefix("\ufeff").strip())

    first, second = header(before), header(after)
    changes = []
    for op, a, b, c, d in SequenceMatcher(None, before.lines, after.lines, autojunk=False).get_opcodes():
        if op == "equal":
            continue
        changes.append({
            "operation": op,
            "before": [_line(before, i, first) for i in range(a, b)],
            "after": [_line(after, i, second) for i in range(c, d)],
        })
    return changes


_Before = Annotated[StrictStr, Field(max_length=MAX_ITEM_CHARS, description="First complete English or Russian item copy.")]
_After = Annotated[StrictStr, Field(max_length=MAX_ITEM_CHARS, description="Second complete English or Russian item copy.")]
_Start = Annotated[ItemPosition | None, Field(description="First observed slot, if known.")]
_End = Annotated[ItemPosition | None, Field(description="Second observed slot, if known.")]
_Movement = Annotated[_History | None, Field(description="Ordered observed positions; not proof of a move.")]


def compare_items(
    before: _Before, after: _After,
    before_position: _Start = None, after_position: _End = None, movement_history: _Movement = None,
) -> ToolResultEnvelope:
    """Compare stable item text and locate every changed line without returning raw text."""
    try:
        first, second = validated_copy(before), validated_copy(after)
        start = ItemPosition.model_validate(before_position) if before_position is not None else None
        end = ItemPosition.model_validate(after_position) if after_position is not None else None
        history = _history.validate_python(movement_history) if movement_history is not None else []
    except ValueError:
        return _result("compare_items", {}, "invalid_item_evidence")
    match = first.stable == second.stable
    return _result("compare_items", {
        "exact_match": before == after,
        "stable_match": match,
        "charge_only_change": match and first.lines != second.lines,
        "before_sha256": _digest(before), "after_sha256": _digest(after),
        "before_stable_sha256": _digest("\n".join(first.stable)),
        "after_stable_sha256": _digest("\n".join(second.stable)),
        "changes": _diff(first, second),
        "before_position": start.model_dump() if start else None,
        "after_position": end.model_dump() if end else None,
        "different_positions": start != end if start and end else None,
        "movement_history": [position.model_dump() for position in history],
        "instance_identity": "ambiguous" if match else "stable_properties_differ",
    })


_SLOTS = ("equipped", "backpack", "reserved_return")


def _copies(snapshot: LoadoutSnapshot) -> dict[str, ItemCopy]:
    copies = {}
    for key in _SLOTS:
        slot = getattr(snapshot, key)
        if slot is None:
            continue
        if slot.state == "item":
            copies[key] = validated_copy(slot.text)
        elif slot.text is not None:
            raise ValueError("unexpected_slot_text")
    return copies


def _observed_slots(snapshot: LoadoutSnapshot, copies: dict[str, ItemCopy]) -> dict[str, Any]:
    slots: dict[str, Any] = {"cursor": snapshot.cursor}
    for key in _SLOTS:
        slot: SlotEvidence | None = getattr(snapshot, key)
        slots[key] = {
            "state": slot.state if slot else "unknown",
            "position": slot.position.model_dump() if slot else None,
            "stable_sha256": _digest("\n".join(copies[key].stable)) if key in copies else None,
        }
    return slots


def _exchange(before: LoadoutSnapshot, after: LoadoutSnapshot) -> dict[str, Any]:
    old, new = _copies(before), _copies(after)
    reasons = []
    if before.cursor != "empty" or after.cursor != "empty":
        reasons.append("cursor_not_confirmed_empty")
    positions = set()
    for key in _SLOTS:
        left, right = getattr(before, key), getattr(after, key)
        if not left or not right or "unknown" in (left.state, right.state):
            reasons.append(f"{key}_unknown")
            continue
        pos = left.position
        area = "equipment" if key == "equipped" else "backpack"
        if pos != right.position or pos.area != area or pos.tab or (area == "backpack" and pos.index >= 60):
            reasons.append(f"{key}_position_invalid")
        if pos in positions:
            reasons.append("overlapping_slots")
        positions.add(pos)
    if "reserved_return" in old:
        reasons.append("return_space_not_empty")
    if "equipped" not in old or "backpack" not in old:
        reasons.append("missing_original_items")
    elif old["equipped"].stable == old["backpack"].stable:
        reasons.append("indistinguishable_items")
    destination = None
    if not reasons:
        if "equipped" not in new or old["backpack"].stable != new["equipped"].stable:
            reasons.append("equipped_item_mismatch")
        returns = [key for key in ("backpack", "reserved_return") if key in new]
        if len(returns) != 1 or new[returns[0]].stable != old["equipped"].stable:
            reasons.append("returned_item_mismatch")
        else:
            destination = returns[0]
    return {
        "exchange_verified": not reasons, "reasons": reasons, "returned_to": destination,
        "evidence_source": "supplied_snapshots", "input_sent": False,
        "before_slots": _observed_slots(before, old), "after_slots": _observed_slots(after, new),
    }


def _gems(stats: SetStats) -> dict[int, GemEvidence]:
    gems = {}
    for gem in stats.gems or ():
        if gem.slot in gems or not gem.name.strip():
            raise ValueError("invalid_gem_evidence")
        gems[gem.slot] = gem
    return gems


def _stats(before: SetStats, after: SetStats) -> dict[str, Any]:
    missing = []
    changes: dict[str, Any] = {}
    for key in SetStats.model_fields:
        a, b = getattr(before, key), getattr(after, key)
        if a is None or b is None:
            missing.append(key)
        elif key != "gems" and a != b:
            changes[key] = {"before": a, "after": b, "delta": b - a}
    first, second = _gems(before), _gems(after)
    if "gems" not in missing:
        gems = []
        for slot in sorted(first.keys() | second.keys()):
            left, right = first.get(slot), second.get(slot)
            if left != right:
                gems.append({
                    "slot": slot,
                    "before": left.model_dump(exclude={"name", "slot"}) if left else None,
                    "after": right.model_dump(exclude={"name", "slot"}) if right else None,
                    "replaced": bool(left and right and left.name != right.name),
                })
        if gems:
            changes["gems"] = gems
    return {"changes": changes, "unknown": missing}


def compare_loadouts(
    before: Annotated[LoadoutSnapshot, Field(description="Pre-exchange slots, reserved return space, cursor and both weapon sets.")],
    after: Annotated[LoadoutSnapshot, Field(description="Re-observe the same slots, cursor and both weapon sets after the exchange.")],
) -> ToolResultEnvelope:
    """Check a supplied exchange and report measured trade-offs, never move or undo items."""
    try:
        before = LoadoutSnapshot.model_validate(before)
        after = LoadoutSnapshot.model_validate(after)
        data = _exchange(before, after)
        data["set_1"] = _stats(before.set_1, after.set_1)
        data["set_2"] = _stats(before.set_2, after.set_2)
    except ValueError:
        return _result("compare_loadouts", {"exchange_verified": False}, "invalid_loadout_evidence")
    data["stats_complete"] = not (data["set_1"]["unknown"] or data["set_2"]["unknown"])
    return _result("compare_loadouts", data)


def tool_handlers(context: ToolContext) -> dict[str, ToolHandler]:
    checks = ListingChecks()
    context.backends[COMPOSITION_KEY] = checks

    def compare(
        before: _Before | None = None, after: _After | None = None,
        before_position: _Start = None, after_position: _End = None, movement_history: _Movement = None,
        listing_check: Annotated[ListingCheck | None, Field(description=(
            "Optional live listing verification, without input. Phase before reads dialog and a shop baseline "
            "using a verified source-copy reference. Phase after checks the resulting lot and ~b/o after "
            "separate confirmation, including when the confirmation reply was lost. Omit offline arguments."
        ))] = None,
    ) -> ToolResultEnvelope:
        if listing_check is None:
            if before is None or after is None:
                return _result("compare_items", {}, "invalid_item_evidence")
            return compare_items(before, after, before_position, after_position, movement_history)
        if any(value is not None for value in (before, after, before_position, after_position, movement_history)):
            return _result("compare_items", {}, "mixed_listing_evidence")
        try:
            return _result("compare_items", checks.run(listing_check))
        except FrameRefusal as exc:
            return _result("compare_items", {}, str(exc))
        except ValueError:
            return _result("compare_items", {}, "invalid_listing_evidence")

    return {"compare_items": compare, "compare_loadouts": compare_loadouts}
