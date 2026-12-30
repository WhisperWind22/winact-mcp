"""Checked item try-on with strictly evidence-gated rollback."""

from collections import Counter
from hashlib import sha256
from itertools import combinations
from typing import Any

from winact_mcp.core.checked_action import CheckedAction
from winact_mcp.core.frame_target import same_pixels
from winact_mcp.core.scan import read_confirmed
from winact_mcp.extensions.inventory import transfer
from winact_mcp.extensions.poe2 import parse_item
from winact_mcp.extensions.poe2_readings import STAT_FIELDS, clean, constraint_outcomes
from winact_mcp.extensions.poe2_snapshot_models import CharacterLayout, Constraints, EquipmentLayout, SkillsLayout, WeaponSet
from winact_mcp.extensions.poe2_snapshot_session import Session
from winact_mcp.extensions.poe2_snapshots import (
    active_set, character_values, select_set, skills_values, validate_character, validate_skills,
)
from winact_mcp.extensions.slot_vision import tiled_slot_match
from winact_mcp.state.control_state import ControlLeaseExpiredError
from winact_mcp.state.frames import FrameRefusal, FrameStore, Rectangle


_GEM_FIELDS = ("skill", "level", "supports", "free_sockets", "weapon_set_i", "weapon_set_ii", "enabled")


def skill_availability(snapshot: dict[str, Any]) -> Counter[tuple[Any, ...]]:
    if not snapshot["coverage_verified"]:
        raise FrameRefusal("skill_coverage_unverified")
    counts: Counter[tuple[Any, ...]] = Counter()
    for row in snapshot["skills"]:
        if any(row.get(key) is None for key in _GEM_FIELDS):
            raise FrameRefusal("gem_state_unverified")
        counts[(clean(row["skill"]), row["level"], tuple(map(clean, row["supports"])), row["free_sockets"],
                row["weapon_set_i"], row["weapon_set_ii"], row["enabled"])] += 1
    return counts


def requirement_outcomes(sets: dict[str, dict[str, Any]], requirements: dict[str, int]) -> list[dict[str, Any]]:
    violations = []
    for weapon_set, row in sets.items():
        for stat, minimum in requirements.items():
            current = row.get(stat)
            if current is None or current < minimum:
                violations.append({"weapon_set": weapon_set, "stat": stat, "after": current, "minimum": minimum,
                                   "reason": "requirement_unverified" if current is None else "item_requirement"})
    return violations


class Trial:
    def __init__(self, run: Session, store: FrameStore, positions: EquipmentLayout,
                 character: CharacterLayout, skills: SkillsLayout, constraints: Constraints) -> None:
        self.run, self.store, self.positions = run, store, positions
        self.character, self.skills, self.constraints = character, skills, constraints
        self.data = run.data
        self.data.update(accepted=False, cursor_state="unknown", rollback_verified=None, moves=[], violations=[])
        self.original = active_set(run, character)
        self.closed_skills_title = skills.title.crop(run.pixels)
        if run.title("skills", skills.title):
            raise FrameRefusal("skills_panel_must_start_closed")
        self.skills_closed = True
        self.phase = "original"
        self.slots = positions.equipped, positions.candidate, positions.return_slot
        footprints = (*self.slots, positions.cursor_probe)
        boxes = (*footprints, positions.empty_reference, positions.guard)
        if (positions.original_fingerprint == positions.candidate_fingerprint
                or len({(box.width, box.height) for box in footprints}) != 1
                or any(a.overlaps(b) for a, b in combinations(boxes, 2))
                or any(run.guard.overlaps(box) for box in (*footprints, positions.empty_reference))):
            raise FrameRefusal("ambiguous_trial_layout")
        run.validate_cells(boxes)
        if not all(run.op.context.check_policy(name, {}) for name in ("move_verified", "inspect_item", "get_clipboard")):
            raise FrameRefusal("policy_denied")
        self.inventory_guard = positions.guard.crop(run.pixels)
        self.empty = positions.empty_reference.crop(run.pixels)
        self.original_slots = self.expected = tuple(box.crop(run.pixels) for box in self.slots)
        if (not tiled_slot_match(self.expected[2], self.empty)
                or any(tiled_slot_match(crop, self.empty) for crop in self.expected[:2])):
            raise FrameRefusal("trial_slots_unverified")
        if run.op.frame.cursor != run.op.frame.screen(positions.cursor_probe.center):
            raise FrameRefusal("cursor_probe_required")
        self.probe()
        validate_character(run, character)
        validate_skills(run, skills)

    def _check_slots(self) -> None:
        p, pixels = self.positions, self.run.pixels
        if (not self.skills_closed or not same_pixels(p.guard.crop(pixels), self.inventory_guard)
                or not same_pixels(p.empty_reference.crop(pixels), self.empty)
                or not all(same_pixels(box.crop(pixels), expected)
                           for box, expected in zip(self.slots, self.expected, strict=True))):
            raise FrameRefusal("trial_slots_changed")

    def probe(self) -> None:
        p, run = self.positions, self.run
        self.data["cursor_state"] = "unknown"
        if run.op.frame.cursor != run.op.frame.screen(p.cursor_probe.center):
            raise FrameRefusal("cursor_unverified")
        run.capture()
        self._check_slots()
        if not tiled_slot_match(p.cursor_probe.crop(run.pixels), self.empty):
            raise FrameRefusal("cursor_or_inventory_unverified")
        self.data["cursor_state"] = "empty"

    def slots_verified(self) -> None:
        p, run = self.positions, self.run
        self.data["cursor_state"] = "unknown"
        if run.op.frame.cursor != run.op.frame.screen(p.cursor_probe.center):
            # Prove the observed slots still match before parking the pointer.
            run.capture()
            self._check_slots()
            run.hover(p.cursor_probe, ())
        self.probe()

    def description(self, slot: Rectangle, fingerprint: str) -> dict[str, Any]:
        self.slots_verified()
        op = self.run.op
        child = CheckedAction(op.context, op.target, op.frame, op.token, op.timeout, {})
        try:
            text = read_confirmed(child, slot.center, self.positions.guard)
        finally:
            self.run.remember_input(child.data)
        op.frame = child.frame
        if sha256(text.encode()).hexdigest() != fingerprint:
            raise FrameRefusal("trial_description_mismatch")
        return parse_item(text, standard_only=True)

    def move(self, source: Rectangle, dest: Rectangle, fingerprint: str, phase: str) -> None:
        self.slots_verified()
        p = self.positions
        run = self.run
        op = run.op
        row: dict[str, Any] = {"step": phase, "source": source.model_dump(), "destination": dest.model_dump(),
                               "operation_id": self.data["operation_id"], "input_sent": False,
                               "effect_verified": False, "cursor_state": "unknown", "last_confirmed_step": "none"}
        self.data["moves"].append(row)
        child = CheckedAction(op.context, op.target, op.frame, op.token, op.timeout, row)
        self.phase = "unknown"
        self.data["cursor_state"] = "unknown"
        transfer_completed = False
        try:
            transfer(child, self.store, "poe2", source, dest, p.empty_reference, p.guard, p.cursor_probe, fingerprint,
                     unchanged=tuple(box for box in self.slots if box not in (source, dest)))
            if not (row["effect_verified"] and row.get("source_confirmed") and row.get("destination_confirmed")
                    and row.get("cursor_verified") and row["cursor_state"] == "empty"):
                raise FrameRefusal("trial_move_unverified")
            # Recheck against the transfer's proved transition, not against a
            # subsequent arbitrary capture. Never rebaseline the untouched slot.
            op.frame = child.frame
            self.expected = tuple(box.crop(child.frame.pixels) if box in (source, dest) else expected
                                  for box, expected in zip(self.slots, self.expected, strict=True))
            self.probe()
            self.phase = phase
            self.data["last_confirmed_step"] = phase
            transfer_completed = True
        finally:
            run.remember_input(row)
            if not transfer_completed:
                self.data["manual_inspection_required"] = True
                self.data["cursor_state"] = "unknown"

    def _skill_panel(self) -> Counter[tuple[Any, ...]]:
        run, layout = self.run, self.skills
        run.capture()
        if not same_pixels(layout.title.crop(run.pixels), self.closed_skills_title):
            raise FrameRefusal("skills_panel_state_unverified")
        self.skills_closed = False
        reserve = run.minimum_budget
        try:
            run.key("g", (layout.title,), proof=(layout.title, self.character.title))
            run.require_title("skills", layout.title)
            observation = skills_values(run, layout, reserve_ms=reserve)
            return skill_availability(observation)
        finally:
            # Spend part of the reserve on verified cleanup if a scan was
            # stopped early to save enough time for rollback. Don't replay
            # the opening tap or toggle an unclassified panel.
            run.minimum_budget = 0
            try:
                run.capture()
                if not same_pixels(layout.title.crop(run.pixels), self.closed_skills_title):
                    run.require_title("skills", layout.title)
                    run.key("g", (layout.title,), proof=(layout.title,))
                    if not same_pixels(layout.title.crop(run.pixels), self.closed_skills_title):
                        raise FrameRefusal("skills_panel_close_unverified")
                self.skills_closed = True
                run.require_title("character", self.character.title)
            finally:
                run.minimum_budget = reserve

    def sets(self, *, gems: bool, requirements_only: bool = False, original_last: bool = False) -> tuple[
        dict[str, dict[str, Any]], dict[str, Counter[tuple[Any, ...]]]
    ]:
        rows: dict[str, dict[str, Any]] = {}
        skill_sets: dict[str, Counter[tuple[Any, ...]]] = {}
        other: WeaponSet = "II" if self.original == "I" else "I"
        run, layout = self.run, self.character
        order = (other, self.original) if original_last else (self.original, other)
        try:
            for wanted in order:
                select_set(run, layout, wanted)
                if requirements_only:
                    rows[wanted] = {key: run.read(key, cell) if (cell := layout.fields.get(key)) is not None else None
                                    for key in ("level", "strength", "dexterity", "intelligence")}
                else:
                    values = character_values(run, layout)
                    rows[wanted] = {key: values[key] for key in STAT_FIELDS}
                    if not all(value is not None for value in rows[wanted].values()):
                        raise FrameRefusal("trial_stats_unverified")
                if gems:
                    skill_sets[wanted] = self._skill_panel()
        finally:
            # Do not compound an unknown panel or input state.
            if self.skills_closed:
                reserve = run.minimum_budget
                run.minimum_budget = 0
                try:
                    select_set(run, layout, self.original)
                finally:
                    run.minimum_budget = reserve
        return rows, skill_sets

    def rollback(self, before: dict[str, dict[str, Any]], gems: dict[str, Counter[tuple[Any, ...]]]) -> None:
        run, p = self.run, self.positions
        self.data["rollback_verified"] = False
        run.minimum_budget = 0
        if self.phase == "unknown" or not self.skills_closed:
            raise FrameRefusal("rollback_state_unknown")
        # No simultaneous exchange and no hotkey that chooses a placement.
        # Both inverse moves must reverify the exact instance and empty cursor.
        self.slots_verified()
        select_set(run, self.character, self.original)
        if self.phase == "candidate_equipped":
            self.move(p.equipped, p.candidate, p.candidate_fingerprint, "candidate_returned")
        self.move(p.return_slot, p.equipped, p.original_fingerprint, "original_returned")
        # The rejected trial may have left the original set with unverified
        # stats. Read it after a checked switch back, using the same two taps.
        restored, restored_gems = self.sets(gems=True, original_last=True)
        self.slots_verified()
        slots_restored = all(same_pixels(box.crop(run.pixels), initial)
                             for box, initial in zip(self.slots, self.original_slots, strict=True))
        self.data.update(restored=restored, rollback_verified=slots_restored and restored == before and restored_gems == gems,
                         original_items_restored=slots_restored, original_weapon_set=self.original)
        if not self.data["rollback_verified"]:
            raise FrameRefusal("rollback_stats_or_gems_changed")
        self.data.update(effect_verified=True, last_confirmed_step="rollback_verified")

    def execute(self) -> None:
        p, run = self.positions, self.run
        self.description(p.equipped, p.original_fingerprint)
        item = self.description(p.candidate, p.candidate_fingerprint)
        before, gems = self.sets(gems=True)
        self.data.update(before=before, original_weapon_set=self.original, item_requirements=item["requirements"],
                         initial_positions={"original": p.equipped.model_dump(), "candidate": p.candidate.model_dump(),
                                            "reserved": p.return_slot.model_dump()})
        run.require_budget(p.minimum_rollback_ms + 3 * run.op.timeout)
        run.minimum_budget = p.minimum_rollback_ms
        error = None
        try:
            self.move(p.equipped, p.return_slot, p.original_fingerprint, "original_reserved")
            requirements, _ = self.sets(gems=False, requirements_only=True)
            self.data["without_original"] = requirements
            violations = requirement_outcomes(requirements, item["requirements"])
            self.data["violations"].extend(violations)
            if not violations:
                run.require_budget(p.minimum_rollback_ms + 2 * run.op.timeout)
                self.move(p.candidate, p.equipped, p.candidate_fingerprint, "candidate_equipped")
                after, after_gems = self.sets(gems=True)
                violations, unknown = constraint_outcomes(after, self.constraints, before)
                for weapon_set, original in gems.items():
                    enabled = Counter({key: count for key, count in original.items() if key[-1]})
                    for key, count in (enabled - after_gems[weapon_set]).items():
                        violations.append({"stat": "working_skill", "skill": key[0], "weapon_set": weapon_set,
                                           "missing_instances": count})
                self.slots_verified()
                changes = {
                    weapon_set: {key: {"before": original, "after": values[key], "delta": values[key] - original}
                                 for key, original in before[weapon_set].items() if values[key] != original}
                    for weapon_set, values in after.items()
                }
                self.data.update(after=after, violations=violations, unknown_constraints=unknown, changes=changes,
                                 gems={"before": _gem_payload(gems), "after": _gem_payload(after_gems)})
                if not violations and not unknown:
                    self.data.update(accepted=True, effect_verified=True, last_confirmed_step="trial_verified")
                    return
        except (FrameRefusal, ControlLeaseExpiredError) as exc:
            error = exc
            self.data["trial_error"] = str(exc)
        except Exception:
            # Unexpected backend failures do not authorize an inverse action.
            self.data.update(manual_inspection_required=self.phase != "original", cursor_state="unknown",
                             rollback_verified=False if self.phase != "original" else None)
            raise
        finally:
            run.minimum_budget = 0
        if self.phase == "unknown":
            self.data["rollback_verified"] = False
            raise FrameRefusal("rollback_state_unknown") from error
        # Unknown inventory evidence is never authority for inverse input,
        # even if a later observation might make the pixels look familiar.
        if self.phase in {"original_reserved", "candidate_equipped"}:
            if error is not None and (self.data["cursor_state"] == "unknown" or str(error) not in {
                "trial_stats_unverified", "skill_coverage_unverified", "gem_state_unverified", "insufficient_control_budget",
            }):
                self.data.update(rollback_verified=False, manual_inspection_required=True, cursor_state="unknown")
                raise error
            try:
                self.rollback(before, gems)
            finally:
                if not self.data["rollback_verified"]:
                    self.data.update(manual_inspection_required=True, cursor_state="unknown")
        if error:
            raise error


def _gem_payload(sets: dict[str, Counter[tuple[Any, ...]]]) -> dict[str, list[dict[str, Any]]]:
    return {weapon_set: [{"skill": name, "level": level, "supports": supports, "free_sockets": sockets,
                          "weapon_set_I": first, "weapon_set_II": second, "enabled": enabled, "count": count}
                         for (name, level, supports, sockets, first, second, enabled), count in skills.items()]
            for weapon_set, skills in sets.items()}
