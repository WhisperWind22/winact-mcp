"""Calibrated, one-frame recognition of GW2 combat and Skyscale HUDs."""

from __future__ import annotations

from dataclasses import dataclass
import re
import time
from typing import Annotated, Any, Generic, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, model_validator

from winact_mcp.core.vision_state import StateProbe, VisibleCondition
from winact_mcp.ocr.reading import Language, read_crop
from winact_mcp.state.frames import Frame, FrameRefusal, Rectangle
from winact_mcp.tools.context import ToolContext

Label = Annotated[str, Field(min_length=1, max_length=64)]
UiSize = Annotated[int, Field(ge=0, le=3)]
PositiveId = Annotated[int, Field(strict=True, gt=0)]
RGB = Annotated[list[Annotated[int, Field(ge=0, le=255)]], Field(min_length=3, max_length=3)]
_MAX_STATE_SKEW = .5
_ENGINEER, _MECHANIST = 3, 70
_RESOURCE_IDENTITIES = {
    "life_force": (8, (0, 34, 60, 64, 76)),  # Necromancer, Reaper, Scourge, Harbinger, Ritualist
    "adrenaline": (2, (0, 18, 61, 74)),  # Warrior, Berserker, Spellbreaker, Paragon; not Bladesworn's Flow
    "initiative": (5, (0, 7, 58, 71, 77)),  # Thief, Daredevil, Deadeye, Specter, Antiquary
}
_VALUE_FIELDS = (
    "health", "barrier", "downed", "endurance", "target", "target_name", "defiance_bar", "defiance_state",
    "skills", "profession_resource", "effects", "skyscale_flight_pct", "skyscale_endurance_pct",
)


def unknown_fields(reason: str, captured_at: float | None) -> dict[str, dict[str, Any]]:
    return {key: {"status": "unknown", "source": "frame", "captured_at": captured_at,
                  "value": None, "reason": reason} for key in _VALUE_FIELDS}


class _Model(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class Signature(VisibleCondition):
    """Positive, multi-color evidence sampled from a known native-size game frame."""

    kind: Literal["panel"] = "panel"

    @model_validator(mode="after")
    def _contrast(self) -> Signature:
        if not any(
            max(abs(x - y) for x, y in zip(a.rgb, b.rgb)) > a.tolerance + b.tolerance
            for i, a in enumerate(self.samples) for b in self.samples[i + 1:]
        ):
            raise ValueError("signature must distinguish at least two colors even at its stated tolerance")
        return self


class TextRegion(_Model):
    panel: Signature = Field(description="Positive local panel evidence required before reading the crop.")
    region: Rectangle = Field(description="Tight native-window OCR crop.")

    @model_validator(mode="after")
    def _crop_size(self) -> TextRegion:
        if self.region.width > 640 or self.region.height > 120:
            raise ValueError("OCR crop must be at most 640 by 120 native pixels")
        return self


def _meter_count(text: str) -> int | None:
    # GW2 displays whole hit points. Keep grouping intact until both OCR renderings agree.
    if re.fullmatch(r"[0-9]{1,9}", text):
        return int(text)
    if re.fullmatch(r"[1-9][0-9]{0,2}([, \u00a0\u202f])[0-9]{3}(?:\1[0-9]{3})?", text):
        return int("".join(text.replace(",", "").split()))
    return None


class NumericRegion(TextRegion):
    kind: Literal["number"] = "number"
    zero: Signature | None = Field(default=None, description="Optional positive signature of an empty/zero reading.")


class BarRegion(_Model):
    kind: Literal["bar"] = "bar"
    panel: Signature = Field(description="Positive evidence of this meter, independent of fill.")
    region: Rectangle = Field(description="Inset strip within the meter, free of ticks, borders, and text.")
    filled: RGB
    empty: RGB
    tolerance: int = Field(default=16, ge=0, le=32)
    direction: Literal["left_to_right", "right_to_left"] = "left_to_right"

    @model_validator(mode="after")
    def _calibrated_strip(self) -> BarRegion:
        if not (8 <= self.region.width <= 2048 and 3 <= self.region.height <= 24):
            raise ValueError("bar strip must be 8–2048 pixels wide and 3–24 pixels high")
        if max(abs(a - b) for a, b in zip(self.filled, self.empty)) <= 2 * self.tolerance:
            raise ValueError("filled and empty colors overlap at the stated tolerance")
        return self


Meter = Annotated[NumericRegion | BarRegion, Field(discriminator="kind")]
T = TypeVar("T")


class State(_Model, Generic[T]):
    value: T
    signature: Signature


class ProfessionBar(_Model):
    kind: Literal["life_force", "adrenaline"]
    meter: BarRegion = Field(description="Calibrate the full visible fill range, not one stage of a multi-stage bar.")


InitiativePoints = Annotated[int, Field(ge=0, le=15)]


class InitiativeIndicators(_Model):
    kind: Literal["initiative"]
    panel: Signature = Field(description="Positive evidence of the initiative display independent of its count.")
    states: list[State[InitiativePoints]] = Field(
        min_length=1, max_length=32,
        description="Positive signatures of exact displayed counts across the pip row, including evidence for zero.",
    )


ProfessionResource = Annotated[ProfessionBar | InitiativeIndicators, Field(discriminator="kind")]
MechStates = Annotated[list[State[Literal["deployed", "ready_to_deploy", "unavailable"]]], Field(max_length=6)]


class Skill(_Model):
    slot: Label
    states: list[State[Literal["ready", "cooldown", "unavailable"]]] = Field(min_length=1, max_length=6)


class Effect(_Model):
    name: Label
    states: list[State[bool]] = Field(min_length=1, max_length=6)


class HudLayout(_Model):
    name: Label
    width: int = Field(ge=32, le=16384)
    height: int = Field(ge=32, le=16384)
    ui_size: UiSize = Field(description="GW2 MumbleLink interface size (0–3) used to calibrate this layout.")
    profession: int = Field(
        default=_ENGINEER, ge=1, le=65535, description="MumbleLink profession ID for on-foot readings; set with spec.",
    )
    spec: int = Field(
        default=_MECHANIST, ge=0, le=65535,
        description="Exact MumbleLink spec ID for on-foot readings (0 for no elite spec); set with profession.",
    )
    hud: Signature = Field(description="Stable in-world HUD landmark, not an icon whose contents change.")
    minimap: Signature = Field(description="Independent minimap chrome landmark; not the moving map texture.")
    loading: list[Signature] = Field(default_factory=list, max_length=4)
    health: Meter | None = None
    barrier: Meter | None = None
    downed: list[State[bool]] = Field(default_factory=list, max_length=6)
    endurance: Meter | None = None
    skyscale: Signature | None = Field(
        default=None, description="180×100 native crop with health globe apex at (90,46); sample fixed panel landmarks.",
    )
    target: list[State[Literal["present", "none", "occluded"]]] = Field(default_factory=list, max_length=6)
    target_name: TextRegion | None = None
    defiance_bar: BarRegion | None = None
    defiance_state: list[State[Literal["active", "locked", "recharging", "absent"]]] = Field(
        default_factory=list, max_length=8,
    )
    skills: list[Skill] = Field(default_factory=list, max_length=15)
    profession_resource: MechStates | ProfessionResource = Field(
        default_factory=list,
        description="Mechanist state signatures, a life_force or adrenaline bar, or initiative count signatures.",
    )
    effects: list[Effect] = Field(default_factory=list, max_length=24)

    @model_validator(mode="after")
    def _layout(self) -> HudLayout:
        if ("profession" in self.model_fields_set) != ("spec" in self.model_fields_set):
            raise ValueError("set profession and spec together, or omit both for Mechanist")
        resource = self.profession_resource
        if isinstance(resource, list):
            if resource and (self.profession, self.spec) != (_ENGINEER, _MECHANIST):
                raise ValueError("a profession_resource state list is only supported for Mechanist")
        else:
            profession, specs = _RESOURCE_IDENTITIES[resource.kind]
            if self.profession != profession or self.spec not in specs:
                raise ValueError(f"{resource.kind} calibration is incompatible with this profession and spec")
        if self.hud.region.overlaps(self.minimap.region):
            raise ValueError("HUD and minimap landmarks must be independent")
        if len({s.slot for s in self.skills}) != len(self.skills):
            raise ValueError("skill slots must be distinct")
        if len({e.name for e in self.effects}) != len(self.effects):
            raise ValueError("effect names must be distinct")
        reads = [r for r in (self.health, self.barrier, self.endurance, self.target_name, self.defiance_bar)
                 if r is not None]
        signatures = [self.hud, self.minimap, *self.loading]
        if isinstance(resource, ProfessionBar):
            reads.append(resource.meter)
        elif isinstance(resource, InitiativeIndicators):
            signatures.append(resource.panel)
            signatures.extend(s.signature for s in resource.states)
        else:
            signatures.extend(s.signature for s in resource)
        if self.skyscale:
            if (self.skyscale.region.width, self.skyscale.region.height) != (180, 100):
                raise ValueError("Skyscale arc calibration requires a 180×100 crop")
            signatures.append(self.skyscale)
        for r in reads:
            signatures.append(r.panel)
            if isinstance(r, NumericRegion) and r.zero is not None:
                signatures.append(r.zero)
        for states in (self.downed, self.target, self.defiance_state):
            signatures.extend(s.signature for s in states)
        signatures.extend(s.signature for skill in self.skills for s in skill.states)
        signatures.extend(s.signature for effect in self.effects for s in effect.states)
        if any(r.left + r.width > self.width or r.top + r.height > self.height
               for r in [*(r.region for r in reads), *(s.region for s in signatures)]):
            raise ValueError("calibrated region lies outside the native window dimensions")
        return self


Layouts = Annotated[list[HudLayout], Field(min_length=1, max_length=6)]


class Destination(_Model):
    ready: Signature = Field(description="Positive signature of the specific result, not a loading-screen map title.")
    occluded: Signature | None = Field(default=None, description="Positive evidence that the expected result is covered.")
    expected_map_id: PositiveId | None = None


@dataclass(slots=True)
class HudFrame:
    context: ToolContext
    frame: Frame
    layouts: Layouts
    telemetry: dict[str, Any]

    def matches(self, signature: Signature) -> bool:
        try:
            crop = signature.region.crop(self.frame.pixels)
        except FrameRefusal:
            return False
        return StateProbe(signature).evaluate(self.context, crop, self.frame.captured_at) is True

    @property
    def fresh(self) -> bool:
        state = self.telemetry
        observed_at = state.get("observed_at")
        return (state.get("status") == "ok" and state.get("process_id") == self.frame.window.pid
                and observed_at is not None and type(observed_at) in (int, float)
                and abs(observed_at - self.frame.captured_at) <= _MAX_STATE_SKEW)

    def phase(self) -> tuple[str, str | None, HudLayout | None]:
        native = [p for p in self.layouts if (p.width, p.height) == (self.frame.region.width, self.frame.region.height)]
        aligned = [p for p in native if self.matches(p.hud) and self.matches(p.minimap)]
        loading = (any(self.matches(s) for p in native for s in p.loading) or
                   (self.telemetry.get("status") == "loading" and self.telemetry.get("process_id") == self.frame.window.pid))
        if loading:
            return ("unknown", "conflicting_frame_evidence", None) if aligned else ("loading", None, None)
        if not self.fresh:
            return "unknown", "telemetry_not_fresh", None
        if self.telemetry.get("map_open") is True:
            return "unknown", "map_open", None
        if self.telemetry.get("map_open") is not False:
            return "unknown", "map_state_unknown", None
        matched = [p for p in aligned if p.ui_size == self.telemetry.get("ui_size")]
        if len(matched) != 1:
            reason = "ambiguous_layout" if matched else "layout_unverified"
            return "unknown", reason, None
        return "world", None, matched[0]

    def evidence(self, source: str, value: Any = None, *, region: Rectangle | None = None,
                 confidence: float | None = None, reason: str | None = None, **detail: Any) -> dict[str, Any]:
        reading = {"status": "confirmed" if value is not None else "unknown", "source": source,
                   "captured_at": self.frame.captured_at, "value": value, **detail}
        if region is not None:
            reading["region"] = region.model_dump()
        if confidence is not None:
            reading["confidence"] = confidence
        if reason is not None:
            reading["reason"] = reason
        return reading

    def choice(self, states: list[State[T]]) -> dict[str, Any]:
        if not states:
            return self.evidence("calibrated_pixels", reason="uncalibrated")
        matches = [s for s in states if self.matches(s.signature)]
        if matches and all(s.value == matches[0].value for s in matches):
            return self.evidence("calibrated_pixels", matches[0].value, region=matches[0].signature.region)
        return self.evidence("calibrated_pixels", reason="conflicting_evidence" if matches else "unverified")

    def read(self, field: TextRegion | BarRegion | None, language: Language, deadline: float) -> dict[str, Any]:
        if field is None:
            return self.evidence("frame", reason="uncalibrated")
        source = "calibrated_bar" if isinstance(field, BarRegion) else "ocr"
        if not self.matches(field.panel):
            return self.evidence(source, region=field.region, reason="panel_unverified")
        if isinstance(field, NumericRegion) and field.zero is not None and self.matches(field.zero):
            return self.evidence("calibrated_pixels", 0, region=field.zero.region)
        crop = field.region.crop(self.frame.pixels)
        if isinstance(field, BarRegion):
            percent = bar_percent(crop, field)
            return self.evidence(source, percent, region=field.region, unit="percent",
                                 reason="unreadable" if percent is None else None)
        if time.monotonic() >= deadline:
            return self.evidence(source, region=field.region, reason="read_budget_expired")
        ocr = read_crop(self.context, crop, language=language, kind="text", deadline=deadline)
        value = ocr.text if ocr.status == "confirmed" else None
        reading = _meter_count(value) if isinstance(field, NumericRegion) and value is not None else value
        return self.evidence(source, reading, region=field.region, confidence=ocr.confidence,
                             reason="unreadable" if reading is None else None)

    def _profession_resource(self, profile: HudLayout, language: Language, deadline: float,
                             mounted_reason: str | None) -> dict[str, Any]:
        if mounted_reason:
            return self.evidence("frame", reason=mounted_reason)
        resource = profile.profession_resource
        if isinstance(resource, ProfessionBar):
            reading = self.read(resource.meter, language, deadline)
            reading.update(resource=resource.kind, unit="percent")
            return reading
        if isinstance(resource, InitiativeIndicators):
            reading = (self.choice(resource.states) if self.matches(resource.panel) else
                       self.evidence("calibrated_pixels", region=resource.panel.region, reason="panel_unverified"))
            reading.update(resource=resource.kind, unit="points")
            return reading
        if (profile.profession, profile.spec) != (_ENGINEER, _MECHANIST):
            return self.evidence("frame", reason="unsupported_profession_resource")
        return self.choice(resource)

    def _combat_readout(self, fields: dict[str, Any]) -> dict[str, Any]:
        """Summarize visibility, never permission to act or target hostility."""
        missing = {name: fields[name]["reason"]
                   for name in ("health", "downed", "endurance", "target", "skills", "profession_resource")
                   if fields[name]["status"] != "confirmed"}
        if type(self.telemetry.get("in_combat")) is not bool:
            missing["in_combat"] = "telemetry_flag_unknown"
        target = fields["target"]["value"]
        if target == "present" and fields["target_name"]["status"] != "confirmed":
            missing["target_name"] = fields["target_name"]["reason"]
        warnings = []
        for name, expected in (("game_focus", True), ("text_focus", False), ("competitive", False)):
            flag = self.telemetry.get(name)
            if type(flag) is not bool:
                missing[name] = "telemetry_flag_unknown"
            elif flag != expected:
                warnings.append("focus_lost" if name == "game_focus" else name)
        if target == "occluded":
            missing["target_visibility"] = "target_panel_occluded"
        if fields["health"]["value"] == 0:
            warnings.append("zero_health")
        if fields["downed"]["value"] is True:
            warnings.append("downed")
        result: dict[str, Any] = {
            "coverage": "partial" if missing else "complete", "missing": list(missing), "warnings": warnings,
        }
        if missing:
            result["missing_reasons"] = missing
        return result

    def snapshot(self, language: Language, deadline: float) -> dict[str, Any]:
        phase, reason, profile = self.phase()
        combat = self.telemetry.get("in_combat") if self.fresh else None
        result = {
            "phase": phase, "phase_reason": reason, "layout": profile.name if profile else None,
            "in_combat": self.evidence("mumble_link", combat if type(combat) is bool else None,
                                       observed_at=self.telemetry.get("observed_at") if self.fresh else None),
        }
        mount = self.telemetry.get("mount_index")
        if profile and type(mount) is int and mount == 8:
            fields = unknown_fields("mounted", self.frame.captured_at)
            panel = profile.skyscale
            verified = panel is not None and self.matches(panel)
            pixels = panel.region.crop(self.frame.pixels) if panel and verified else None
            for name in ("skyscale_flight_pct", "skyscale_endurance_pct"):
                value = _arc_percent(pixels, flight=name == "skyscale_flight_pct") if pixels is not None else None
                failure = "unreadable" if verified else "panel_unverified" if panel else "uncalibrated"
                fields[name] = self.evidence("calibrated_arc", value, region=panel.region if panel else None,
                                             reason=failure if value is None else None)
            result["fields"] = fields
            result["combat_readout"] = {"coverage": "unavailable", "reason": "mounted"}
            return result
        profession, spec = self.telemetry.get("profession"), self.telemetry.get("spec")
        if profile is None:
            unknown = reason
        elif type(profession) is not int or type(spec) is not int:
            unknown = "profession_identity_unknown"
        elif (profession, spec) != (profile.profession, profile.spec):
            unknown = "profile_mismatch"
        else:
            unknown = None
        if profile is None or unknown is not None:
            unknown = unknown or phase
            result["fields"] = unknown_fields(unknown, self.frame.captured_at)
            result["combat_readout"] = {"coverage": "unavailable", "reason": unknown}
            return result

        mounted_reason = None if type(mount) is int and mount == 0 else (
            "mounted" if type(mount) is int and mount > 0 else "mount_state_unknown"
        )
        target = self.choice(profile.target)
        target_reason = None if target["value"] == "present" else (
            {"none": "no_target", "occluded": "target_panel_occluded"}.get(target["value"], "target_unverified")
        )

        def read(field: TextRegion | BarRegion | None, reason: str | None = None) -> dict[str, Any]:
            return self.evidence("frame", reason=reason) if reason else self.read(field, language, deadline)

        def group(readings: dict[str, Any], reason: str | None = None) -> dict[str, Any]:
            if not readings:
                return self.evidence("calibrated_pixels", reason=reason or "uncalibrated")
            if any(row["status"] != "confirmed" for row in readings.values()):
                return self.evidence("calibrated_pixels", reason="incomplete_evidence", readings=readings)
            return self.evidence("calibrated_pixels", {key: row["value"] for key, row in readings.items()},
                                 readings=readings)

        skills = {s.slot: self.choice(s.states) for s in profile.skills} if not mounted_reason else {}
        effects = {e.name: self.choice(e.states) for e in profile.effects}
        defiance = self.evidence("frame", reason=target_reason) if target_reason else self.choice(profile.defiance_state)
        fields = {
            "health": read(profile.health, mounted_reason),
            "barrier": read(profile.barrier, mounted_reason),
            "downed": self.evidence("frame", reason=mounted_reason) if mounted_reason else self.choice(profile.downed),
            "endurance": read(profile.endurance, mounted_reason),
            "target": target,
            "target_name": read(profile.target_name, target_reason),
            "defiance_bar": read(profile.defiance_bar, target_reason or (
                "bar_absent" if defiance["value"] == "absent" else None)),
            "defiance_state": defiance,
            "skills": group(skills, mounted_reason),
            "profession_resource": self._profession_resource(profile, language, deadline, mounted_reason),
            "effects": group(effects),
            "skyscale_flight_pct": self.evidence("frame", reason="not_skyscale"),
            "skyscale_endurance_pct": self.evidence("frame", reason="not_skyscale"),
        }
        result["fields"] = fields
        result["combat_readout"] = ({"coverage": "unavailable", "reason": mounted_reason}
                                    if mounted_reason else self._combat_readout(fields))
        return result

    def transition(self, destination: Destination) -> tuple[str, str | None]:
        phase, reason, _ = self.phase()
        if phase == "loading" or reason in {"map_open", "conflicting_frame_evidence", "ambiguous_layout"}:
            return phase, reason
        ready = self.matches(destination.ready)
        if (destination.occluded is not None and self.fresh and self.telemetry.get("map_open") is False
                and any((p.width, p.height, p.ui_size) == (
                    self.frame.region.width, self.frame.region.height, self.telemetry.get("ui_size"),
                ) for p in self.layouts)
                and self.matches(destination.occluded)):
            return ("unknown", "conflicting_destination_evidence") if ready else ("occluded", "dialog_occluded")
        if phase != "world":
            return phase, reason
        if destination.expected_map_id is not None and self.telemetry.get("map_id") != destination.expected_map_id:
            return "unknown", "destination_map_unverified"
        return ("ready", None) if ready else ("unknown", "destination_unverified")


def bar_percent(pixels: Any, bar: BarRegion) -> float | None:
    """Accept a monotone fill with at most one ambiguous pixel at the leading edge."""
    import numpy as np

    rgb = pixels.astype(np.int16)
    votes = (rgb.shape[0] * 2 + 2) // 3
    filled = (np.abs(rgb - np.array(bar.filled, dtype=np.int16)).max(axis=2) <= bar.tolerance).sum(axis=0) >= votes
    empty = (np.abs(rgb - np.array(bar.empty, dtype=np.int16)).max(axis=2) <= bar.tolerance).sum(axis=0) >= votes
    if bar.direction == "right_to_left":
        filled, empty = filled[::-1], empty[::-1]
    return _fill_percent(filled, empty)


def _arc_percent(pixels: Any, *, flight: bool) -> float | None:
    """Sample the two native globe arcs by angle, skipping the endurance divider."""
    import numpy as np

    radius, start, end = (103, .018, .724) if flight else (90, .06, .90)
    half = np.linspace(start, end, 25)
    angles = np.concatenate((-half[::-1], half))
    # The unfilled arc is translucent; vote across its thickness to reject background speckles.
    radii = np.arange(radius - 2, radius + 3, 2)[:, None]
    x = np.rint(89.5 + radii * np.sin(angles)).astype(int)
    y = np.rint(131 - radii * np.cos(angles)).astype(int)
    rgb = pixels[y, x, :3]
    r, g, b = np.moveaxis(rgb, -1, 0)
    filled = ((g > 95) & (g < 190) & (b > 65) & (r < 45) & (g > b) if flight else
              (r > 150) & (g > 96) & (b < 42) & (r > g))
    empty = (rgb.max(axis=2) <= 120) & ~filled
    return _fill_percent(filled.sum(axis=0) >= 2, empty.sum(axis=0) >= 2)


def _fill_percent(filled: Any, empty: Any) -> float | None:
    width = len(filled)
    count = int(filled.sum())
    gap = width - count - int(empty.sum())
    if gap > 1 or not filled[:count].all() or not empty[count + gap:].all() or (gap and count in (0, width - 1)):
        return None
    return round(100 * count / width, 2)
