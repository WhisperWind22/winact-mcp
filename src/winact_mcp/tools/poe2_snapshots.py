"""Opt-in PoE 2 snapshots using the checked tool family's lease and frames."""

from collections.abc import Callable
from typing import Annotated

from pydantic import Field, StrictBool, StrictInt, StrictStr

from winact_mcp.core.checked_action import CheckedAction
from winact_mcp.core.item_evidence import ocr_session
from winact_mcp.extensions.poe2 import matches_process
from winact_mcp.extensions.poe2_equipment import Trial
from winact_mcp.extensions.poe2_snapshot_models import (
    CharacterLayout, Constraints, EquipmentLayout, Language, PassiveLayout, PlanNode, SkillsLayout, WeaponSet,
)
from winact_mcp.extensions.poe2_snapshot_session import Session
from winact_mcp.extensions.poe2_snapshots import character_snapshot, passive_snapshot, skills_values, validate_skills
from winact_mcp.schemas import ImageToolResultEnvelope
from winact_mcp.state.frames import FrameRefusal, Rectangle
from winact_mcp.tools.checked import CheckedTools
from winact_mcp.tools.context import ToolContext
from winact_mcp.tools.contracts import ToolHandler


_Frame = Annotated[str, Field(description="Fresh single-use observe frame ID for the foreground PoE 2 window.")]
_Lease = Annotated[str, Field(description="Active control lease covering the checked observation and any input.")]
_Guard = Annotated[Rectangle, Field(description="Stable frame-relative noninteractive visual anchor outside changing fields.")]
_Language = Annotated[Language, Field(description="Language of the local PoE 2 UI; auto tries installed recognizers.")]
_Timeout = Annotated[StrictInt, Field(ge=350, le=3000, description="Maximum polling/copy time per checked step in milliseconds.")]
_Settle = Annotated[StrictInt, Field(ge=50, le=250, description="Interval between confirming visual samples in milliseconds.")]
_Character = Annotated[CharacterLayout, Field(description="Calibrated Character title, independent weapon controls and stats.")]
_Skills = Annotated[SkillsLayout, Field(description="Calibrated Skills title, scrollbar, row fields and optional tooltip crops.")]
_Constraints = Annotated[Constraints, Field(description="Caller-supplied inclusive stat floors, evaluated separately per weapon set.")]


def tool_handlers(context: ToolContext, *, checked: CheckedTools) -> dict[str, ToolHandler]:
    def _run(tool: str, frame_id: str, token: str, guard: Rectangle, language: Language,
             settle: int, timeout: int, execute: Callable[[Session], None]) -> ImageToolResultEnvelope:
        def action(op: CheckedAction) -> None:
            if not matches_process(op.frame.window.process):
                raise FrameRefusal("unsupported_process")
            if not all(context.check_policy(name, {}) for name in ("screenshot", "read_regions")):
                raise FrameRefusal("policy_denied")
            with ocr_session():
                execute(Session(op, guard, language, settle))

        return checked._run(tool, frame_id, token, timeout, action)

    def poe2_character_snapshot(
        frame_id: _Frame, control_lease_token: _Lease, guard: _Guard, layout: _Character,
        constraints: _Constraints | None = None,
        check_weapon_sets: Annotated[list[WeaponSet], Field(max_length=2, description=(
            "When omitted, read visible stats without input. Checked X taps require both calibrated weapon controls."
        ))] | None = None,
        restore_original_set: Annotated[StrictBool, Field(description="Restore the originally verified set when changed.")] = True,
        language: _Language = "auto", timeout_ms: _Timeout = 1000, settle_ms: _Settle = 80,
    ) -> ImageToolResultEnvelope:
        """Read verified character stats; optionally swap weapon sets and restore the original."""
        return _run("poe2_character_snapshot", frame_id, control_lease_token, guard, language, settle_ms, timeout_ms,
                    lambda run: character_snapshot(run, layout, constraints or Constraints(), check_weapon_sets or (),
                                                   restore_original_set))

    def poe2_skills_snapshot(
        frame_id: _Frame, control_lease_token: _Lease, guard: _Guard, layout: _Skills,
        language: _Language = "auto", timeout_ms: _Timeout = 1000, settle_ms: _Settle = 80,
    ) -> ImageToolResultEnvelope:
        """Read the installed skills with checked wheels and optional hovers, without clicking or changing assignments."""
        def execute(run: Session) -> None:
            validate_skills(run, layout)
            run.data.update(skills_values(run, layout), last_confirmed_step="skills_observed")
            run.data["effect_verified"] = bool(run.data["input_sent"] and run.data["coverage_verified"])

        return _run("poe2_skills_snapshot", frame_id, control_lease_token, guard, language, settle_ms, timeout_ms, execute)

    def poe2_passive_snapshot(
        frame_id: _Frame, control_lease_token: _Lease, guard: _Guard,
        layout: Annotated[PassiveLayout, Field(description="Visible passive nodes, tooltips, allocation and edge crops.")],
        plan: Annotated[list[PlanNode], Field(max_length=256, description=(
            "Optional complete plan for the supplied view. Entries outside the view are unknown, never live allocation evidence."
        ))] | None = None,
        query: Annotated[StrictStr, Field(min_length=1, max_length=128, description="Search observed titles and effects.")] | None = None,
        language: _Language = "auto", timeout_ms: _Timeout = 1000, settle_ms: _Settle = 80,
    ) -> ImageToolResultEnvelope:
        """Hover visible passive nodes, export confirmed evidence, and compare to a plan; never click or refund."""
        return _run("poe2_passive_snapshot", frame_id, control_lease_token, guard, language, settle_ms, timeout_ms,
                    lambda run: passive_snapshot(run, layout, plan, query))

    def poe2_try_equipment(
        frame_id: _Frame, control_lease_token: _Lease, guard: _Guard,
        layout: Annotated[EquipmentLayout, Field(description="Verified slots, empty cursor probe and item fingerprints.")],
        character: _Character, skills: _Skills, constraints: _Constraints,
        confirm_try_on: Annotated[StrictBool, Field(description=(
            "Explicitly authorize moving these two items, checked X/G taps, and inverse moves on rejection. "
            "A verified accepted trial leaves the candidate equipped and the original in the reserved slot."
        ))],
        language: _Language = "auto", timeout_ms: _Timeout = 1500, settle_ms: _Settle = 80,
    ) -> ImageToolResultEnvelope:
        """Try an item, compare both weapon sets, and restore both instances only while live state is unambiguous."""
        def execute(run: Session) -> None:
            if not confirm_try_on:
                raise FrameRefusal("trial_confirmation_required")
            Trial(run, checked.frames, layout, character, skills, constraints).execute()

        return _run("poe2_try_equipment", frame_id, control_lease_token, guard, language, settle_ms, timeout_ms, execute)

    return {"poe2_character_snapshot": poe2_character_snapshot, "poe2_skills_snapshot": poe2_skills_snapshot,
            "poe2_passive_snapshot": poe2_passive_snapshot, "poe2_try_equipment": poe2_try_equipment}
