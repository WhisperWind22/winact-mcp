"""Calibrated PoE 2 panel layouts and bounded snapshot inputs."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr, model_validator

from winact_mcp.state.frames import Rectangle


class Layout(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


WeaponSet = Literal["I", "II"]
Language = Literal["auto", "en", "ru"]
Ref = Annotated[StrictStr, Field(pattern=r"^[a-zA-Z0-9_.-]{1,48}$")]
Fingerprint = Annotated[StrictStr, Field(pattern=r"^[0-9a-f]{64}$")]
Whole = Annotated[StrictInt, Field(ge=0, le=10**9)]
Percent = Annotated[float, Field(strict=True, ge=-100, le=100)]


class StateSamples(Layout):
    region: Rectangle = Field(description="Frame-relative indicator crop to classify.")
    samples: Annotated[dict[Ref, Rectangle], Field(min_length=2, max_length=4)] = Field(
        description="State names mapped to distinct, equal-sized visual examples in the original frame. "
                    "Use examples outside changing panels. A nonmatching indicator is unknown."
    )


Cell = Rectangle | StateSamples
CharacterField = Literal[
    "name", "level", "class", "ascendancy", "league", "life", "mana", "energy_shield", "evasion_percent",
    "fire_resistance", "cold_resistance", "lightning_resistance", "chaos_resistance", "strength",
    "dexterity", "intelligence", "spirit", "reserved_spirit", "reserved_mana", "gold", "active_weapon_set",
    "passive_points", "ascendancy_points", "weapon_set_points",
]


class WeaponSetControls(Layout):
    i: StateSamples
    ii: StateSamples

    @model_validator(mode="after")
    def _independent_controls(self) -> "WeaponSetControls":
        left, right = self.i.region, self.ii.region
        if left.overlaps(right) or any(
            set(control.samples) != {"on", "off"}
            or any(sample.overlaps(left) or sample.overlaps(right) for sample in control.samples.values())
            for control in (self.i, self.ii)
        ):
            raise ValueError("weapon controls must be separate and use on/off samples outside both controls")
        return self


class CharacterLayout(Layout):
    title: Rectangle = Field(description="Frame-relative crop of the visible Character panel heading.")
    fields: Annotated[dict[CharacterField, Cell], Field(min_length=1, max_length=24)] = Field(
        description="Frame-relative stat crops. The optional active_weapon_set label is reported but does not prove activation."
    )
    weapon_set_controls: WeaponSetControls | None = Field(
        default=None, description="Separate I and II controls classified against on/off visual samples. Required for swapping."
    )


class Constraints(Layout):
    minimum_evasion_percent: Percent | None = None
    minimum_elemental_resistance: Percent | None = None
    minimum_chaos_resistance: Percent | None = None
    minimum_life: Whole | None = None
    minimum_energy_shield: Whole | None = None


SkillField = Literal[
    "skill", "level", "supports", "free_sockets", "weapon_set_i", "weapon_set_ii", "key", "dps",
    "mana_cost", "spirit_cost", "enabled",
]


class SkillRow(Layout):
    fields: Annotated[dict[SkillField, Cell], Field(min_length=1, max_length=11)] = Field(
        description="Visible, frame-relative skill row cells; boolean states are on/off (enabled also accepts enabled/disabled)."
    )
    occupancy: StateSamples | None = Field(
        default=None, description="Optional positive empty/occupied visual evidence, including empty rows with no text."
    )
    hover: Rectangle | None = Field(default=None, description="Non-clicking hover target for the row's skill tooltip.")
    tooltip: Annotated[dict[SkillField, Rectangle], Field(max_length=10)] = Field(
        default_factory=dict, description="Frame-relative field crops within the tooltip that appears from this row."
    )


class Scrollbar(Layout):
    track: Rectangle = Field(description="Vertical scrollbar track, excluding borders and arrows.")
    thumb_sample: Rectangle = Field(description="A crop inside the original thumb with at least one solid vertical column.")


class SkillsLayout(Layout):
    title: Rectangle = Field(description="Frame-relative crop of the visible Skills panel heading.")
    scroll_target: Rectangle = Field(description="Noninteractive interior of the Skills list for checked wheel input.")
    scroll_state: StateSamples | Scrollbar = Field(
        description="Scrollbar track and thumb sample, or a calibrated visual indicator for top, middle, bottom or all."
    )
    rows: Annotated[list[SkillRow], Field(min_length=1, max_length=24)] = Field(
        description="Visible row slots, ordered top to bottom; include the skill-name cell in each row. "
                    "Scrolling requires evenly spaced name crops."
    )
    viewport: Rectangle | None = Field(
        default=None, description="Visible scrolling content, excluding fixed headers and clipped areas. "
                                  "If omitted, checked scrolling uses the calibrated row band and needs expected_skills "
                                  "to verify coverage."
    )
    expected_skills: Annotated[StrictInt, Field(ge=1, le=96)] | None = Field(
        default=None, description="Known installed count, if visible. A mismatch leaves coverage unconfirmed."
    )
    max_scrolls: Annotated[StrictInt, Field(ge=0, le=32)] = Field(
        default=12, description="Bound for each top/bottom traversal; one checked wheel notch at a time."
    )


Tree = Literal["general", "ascendancy", "I", "II"]


class PassiveNode(Layout):
    id: Ref = Field(description="Stable caller label for this location, also used to match the optional plan.")
    hit: Rectangle = Field(description="Frame-relative proven visible node location for hover only.")
    allocation: Cell = Field(description="Read allocated/unallocated before generating a tree diff.")
    tree: Cell = Field(description="Visible allocation scope: general, ascendancy, I or II.")
    name: Rectangle = Field(description="Tooltip name crop, relative to the frame, not the node.")
    effects: Rectangle = Field(description="Tooltip effect lines crop, relative to the frame.")
    refund: Rectangle | None = Field(default=None, description="Visible gold refund quote for this node; never click it.")


class PassiveEdge(Layout):
    first: Ref
    second: Ref
    connection: Cell = Field(description="Visible connector evidence: connected/disconnected. Endpoints alone prove nothing.")


class PassiveLayout(Layout):
    title: Rectangle = Field(description="Frame-relative heading of the currently visible Passive Skill Tree.")
    nodes: Annotated[list[PassiveNode], Field(min_length=1, max_length=64)]
    edges: Annotated[list[PassiveEdge], Field(max_length=128)] = Field(default_factory=list)


class PlanNode(Layout):
    id: Ref
    tree: Tree


class EquipmentLayout(Layout):
    equipped: Rectangle = Field(description="Original occupied equipment footprint, shared or in the initially active set.")
    candidate: Rectangle = Field(description="Backpack footprint of the candidate, which must remain reserved for rollback.")
    return_slot: Rectangle = Field(description="Empty backpack footprint reserved exclusively for the original item.")
    empty_reference: Rectangle = Field(description="Separate known-empty cell matching the checked PoE 2 transfer layout.")
    cursor_probe: Rectangle = Field(description="Matching, empty footprint centered at the observed cursor before the trial.")
    guard: Rectangle = Field(description="Stable inventory panel guard, separate from every slot and the probe.")
    original_fingerprint: Fingerprint = Field(description="Original item's confirmed exact description SHA-256.")
    candidate_fingerprint: Fingerprint = Field(description="Candidate item's confirmed exact description SHA-256.")
    minimum_rollback_ms: Annotated[StrictInt, Field(ge=4000, le=15000)] = Field(
        default=8000, description="Reserve this much of the current lease and frame budget before trial placement."
    )
