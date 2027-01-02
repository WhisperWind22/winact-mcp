"""Read-only route tools for manual Guild Wars 2 navigation."""

import base64
import time
from collections.abc import Callable
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StringConstraints, model_validator

from winact_mcp.backends.capture import CaptureBackendUnavailableError
from winact_mcp.core import input_service as inputs
from winact_mcp.core.action_engine import ActionTargetMismatchError
from winact_mcp.core.display_topology import DisplayTopologyUnavailable
from winact_mcp.core.item_evidence import ocr_session
from winact_mcp.core.vision import bounds, require_read
from winact_mcp.extensions import gw2_routes as routes
from winact_mcp.ocr.reading import Language, read_crop
from winact_mcp.schemas import ToolResultEnvelope, envelope_for_tool
from winact_mcp.state.control_state import ControlLeaseExpiredError
from winact_mcp.state.frames import FrameRefusal, Rectangle
from winact_mcp.tools.context import ToolContext
from winact_mcp.tools.contracts import ToolHandler
from winact_mcp.tools.gw2_obstacles import ObstacleView, observe_obstacle
from winact_mcp.tools.vision import _lease_check, _target

_Pid = Annotated[StrictInt, Field(gt=0, le=0xffffffff, description="GW2 process ID as reported by WinAct.")]
_Id = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]
_Section = Annotated[StrictInt, Field(ge=0, lt=routes.MAX_SECTIONS)]
_Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=180)]


class _RecordCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _Start(_RecordCommand):
    action: Literal["start"]
    pid: _Pid
    target_name: routes.Name
    target_type: routes.TargetType
    waypoint: routes.Name | None = Field(default=None, description="Name of the Waypoint you manually started at.")
    duration_ms: Annotated[StrictInt, Field(ge=1000, le=600_000)] = 120_000
    sample_interval_ms: Annotated[StrictInt, Field(ge=100, le=500)] = 200


class _KnownRoute(_RecordCommand):
    route_id: _Id


class _Status(_KnownRoute):
    action: Literal["status"]


class _Mark(_KnownRoute):
    action: Literal["mark"]
    kind: Literal["jump", "transition"] = Field(description="Annotate the next sampled point; transition also breaks the trail.")


class _Stop(_KnownRoute):
    action: Literal["stop"]
    reached_destination: StrictBool = Field(default=False, description="Operator confirms the final position is the named destination.")


class _Get(_KnownRoute):
    action: Literal["get"]
    section_index: _Section
    offset: Annotated[StrictInt, Field(ge=0, lt=routes.MAX_SAMPLES)] = 0
    limit: Annotated[StrictInt, Field(ge=1, le=200)] = 100


class _Discard(_KnownRoute):
    action: Literal["discard"]


class _Import(_RecordCommand):
    action: Literal["import"]
    route: routes.PortableRoute = Field(description="The JSON route object, not a path or a ZIP. Imported provenance remains unverified.")


_Record = Annotated[_Start | _Status | _Mark | _Stop | _Get | _Discard | _Import, Field(discriminator="action")]


class _Screen(BaseModel):
    model_config = ConfigDict(extra="forbid")

    hwnd: Annotated[StrictInt, Field(gt=0)]
    control_lease_token: str = Field(repr=False, description="Current desktop lease for synchronized OCR; no input is sent.")
    language: Language = "auto"


class _VendorScreen(_Screen):
    kind: Literal["vendor"]
    npc_name_region: Rectangle = Field(description="Tight window-relative crop of the NPC name.")
    interaction_region: Rectangle = Field(description="Separate window-relative crop of the matching vendor interaction prompt.")
    prompt_text: _Label = Field(description="Exact localized line of the visible interaction prompt.")

    @model_validator(mode="after")
    def separate_regions(self) -> "_VendorScreen":
        if self.npc_name_region.overlaps(self.interaction_region):
            raise ValueError("NPC name and interaction prompt must use independent regions")
        return self


class _BossScreen(_Screen):
    kind: Literal["boss"]
    event_region: Rectangle = Field(description="Window-relative crop of the event status, not the map or a schedule.")
    active_event_text: _Label = Field(description="Exact event UI line specific to the active boss phase, not an event title or schedule.")
    inactive_event_text: _Label | None = Field(default=None, description="An exact visible line confirming a non-active phase, if known.")

    @model_validator(mode="after")
    def separate_phases(self) -> "_BossScreen":
        if self.inactive_event_text is not None and self.active_event_text.casefold().split() == self.inactive_event_text.casefold().split():
            raise ValueError("active and inactive event lines must differ")
        return self


_ScreenEvidence = Annotated[_VendorScreen | _BossScreen, Field(discriminator="kind")]


def _screen_evidence(ctx: ToolContext, pid: int, screen: _VendorScreen | _BossScreen,
                     route: routes.Route, radius: float, height_limit: float) -> dict[str, Any]:
    if screen.kind != route.target_type:
        return {"status": "unknown", "reason": "screen_evidence_type_mismatch"}
    tool = "gw2_route_guidance"
    lease = inputs.lease(ctx)
    with lease.operation():
        try:
            require_read(ctx, tool)
            _lease_check(lease, screen.control_lease_token)
            if isinstance(screen, _VendorScreen):
                fields = [("npc_name", screen.npc_name_region, route.target_name),
                          ("interaction_prompt", screen.interaction_region, screen.prompt_text)]
            else:
                if routes.normalize(screen.active_event_text) == routes.normalize(route.target_name):
                    return {"status": "unknown", "reason": "boss_name_is_not_event_status"}
                fields = [("event_status", screen.event_region, screen.active_event_text)]
            rect = bounds([region for _, region, _ in fields])
            if rect.width * rect.height > 2_000_000:
                return {"status": "unknown", "reason": "evidence_regions_too_large"}
            start = routes.sample(pid)
            if start.map_open or routes.position_evidence(route, start, radius, height_limit)["status"] != "within_tolerance":
                return {"status": "unknown", "reason": "location_changed"}
            relative = [Rectangle(left=area.left - rect.left, top=area.top - rect.top,
                                  width=area.width, height=area.height) for _, area, _ in fields]
            target = _target(ctx)
            frame = target.observe(screen.hwnd, rect, actionable=False, visible_regions=tuple(relative))
            if frame.window.pid != pid:
                return {"status": "unknown", "reason": "target_mismatch"}
            evidence = []
            inactive = False
            deadline = time.monotonic() + 3.5
            with ocr_session():
                for (label, window_rect, expected), local in zip(fields, relative):
                    target.check(frame, frame.screen(local.center))
                    reading = read_crop(ctx, local.crop(frame.pixels), language=screen.language, kind="text",
                                        min_confidence=.8, deadline=deadline, preserve_lines=True)
                    lines = ({routes.normalize(line) for line in (reading.text or "").splitlines()}
                             if reading.status == "confirmed" else set())
                    matched = routes.normalize(expected) in lines
                    if isinstance(screen, _BossScreen) and screen.inactive_event_text is not None:
                        inactive = routes.normalize(screen.inactive_event_text) in lines
                    evidence.append({"field": label, "matched": matched, "ocr_status": reading.status,
                                     "confidence": reading.confidence, "backend": reading.backend,
                                     "region": window_rect.model_dump()})
            _lease_check(lease, screen.control_lease_token)
            frame.check_age()
            target.check(frame, *(frame.screen(local.center) for local in relative))
            end = routes.sample(pid)
            target.check(frame, *(frame.screen(local.center) for local in relative))
            if (end.tick <= start.tick or end.observed_at <= start.observed_at or end.map_open
                    or routes.position_evidence(route, end, radius, height_limit)["status"] != "within_tolerance"):
                return {"status": "unknown", "reason": "location_not_reconfirmed"}
        except (FrameRefusal, routes.RouteRefusal) as exc:
            return {"status": "unknown", "reason": str(exc)}
        except ControlLeaseExpiredError:
            return {"status": "unknown", "reason": "control_lease_expired"}
        except ActionTargetMismatchError:
            return {"status": "unknown", "reason": "target_mismatch"}
        except (CaptureBackendUnavailableError, DisplayTopologyUnavailable, ImportError, OSError):
            return {"status": "unknown", "reason": "observation_unavailable"}
    matched = all(row["matched"] for row in evidence)
    return {"status": "confirmed" if matched and not inactive else "inactive" if inactive and not matched else "unknown",
            "source": "window_ocr", "observed_at": frame.captured_at, "fields": evidence}


def handlers(ctx: ToolContext) -> dict[str, ToolHandler]:
    store = ctx.backends.setdefault("gw2_routes", routes.RouteStore())
    previous: routes.Sample | None = None

    def reply(tool: str, arguments: dict[str, Any], run: Callable[[], dict[str, Any]]) -> ToolResultEnvelope:
        reads_link = tool == "gw2_route_guidance" or arguments.get("action") == "start"
        if not ctx.check_policy(tool, arguments) or (reads_link and not ctx.check_policy("gw2_state", {})):
            return envelope_for_tool(tool, status="error", text="policy_denied", error="policy_denied",
                                     data={"input_sent": False})
        try:
            data = run()
        except routes.RouteRefusal as exc:
            return envelope_for_tool(tool, status="error", text=str(exc), error=str(exc), data={"input_sent": False})
        data["input_sent"] = False
        return envelope_for_tool(tool, data=data)

    def gw2_route_record(request: _Record) -> ToolResultEnvelope:
        """Start or manage a server-side manual recording; import previously exported route JSON."""
        def run() -> dict[str, Any]:
            if isinstance(request, _Start):
                return store.start(request.pid, request.target_name, request.target_type, request.waypoint,
                                   request.duration_ms, request.sample_interval_ms)
            if isinstance(request, _Import):
                return store.restore(request.route)
            if isinstance(request, _Stop):
                return store.stop(request.route_id, request.reached_destination)
            if isinstance(request, _Mark):
                return store.mark(request.route_id, request.kind)
            if isinstance(request, _Discard):
                return store.discard(request.route_id)
            if isinstance(request, _Get):
                return store.describe(request.route_id, request.section_index, request.offset, request.limit)
            return store.describe(request.route_id)
        return reply("gw2_route_record", {"action": request.action}, run)

    def gw2_route_plan(
        name: routes.Name,
        target_type: routes.TargetType,
        available_mount_indices: Annotated[list[routes.Mount], Field(max_length=32, description="Mounts available on this account; 0 is walking.")] | None = None,
        unlocked_waypoints: Annotated[list[routes.Name], Field(max_length=64, description="Waypoint names you have confirmed unlocked and usable.")] | None = None,
        map_id: Annotated[routes.MapId, Field(description="Optional destination map filter.")] | None = None,
        include_unverified_imports: Annotated[StrictBool, Field(description="Allow recommendations from unverified imported trails.")] = False,
        avoid: Annotated[list[routes.ExclusionZone], Field(max_length=8, description="Exclude recorded segments touching these map-specific XYZ spheres.")] | None = None,
    ) -> ToolResultEnvelope:
        """Find recorded routes by destination name/type. Never interpolate a route or assume a Waypoint is unlocked."""
        return reply("gw2_route_plan", {}, lambda: store.plan(name, target_type, available_mount_indices or [],
                                                            unlocked_waypoints or [], map_id, include_unverified_imports, avoid))

    def gw2_route_guidance(
        route_id: _Id,
        section_index: _Section,
        pid: _Pid,
        off_trail_m: Annotated[float, Field(gt=0, le=50)] = 5.,
        arrival_radius_m: Annotated[float, Field(gt=0, le=30)] = 4.,
        arrival_height_m: Annotated[float, Field(gt=0, le=10)] = 1.5,
        screen_evidence: _ScreenEvidence | None = None,
        movement_expected: Annotated[StrictBool, Field(
            description="Only while manually trying to move throughout the check. Samples for 0.7 s; no input."
        )] = False,
        obstacle_view: ObstacleView | None = None,
    ) -> ToolResultEnvelope:
        """Read fresh position, advise along one known trail section, and independently verify arrival evidence."""
        def run() -> dict[str, Any]:
            nonlocal previous
            route = store.completed(route_id)
            if section_index >= len(route.sections):
                raise routes.RouteRefusal("section_not_found")
            # Reuse only motion history, never a current position or a stall check.
            before, previous = previous, None
            middle = None
            if movement_expected:
                before = routes.sample(pid)
                time.sleep(.35)
                middle = routes.sample(pid)
                time.sleep(.35)
            after = routes.sample(pid)
            previous = after
            result = routes.guidance(route, section_index, before, after, off_trail_m, arrival_radius_m, arrival_height_m)
            if movement_expected:
                check = routes.movement_check(before, middle, after, result)
                result["movement_check"] = check
            within = result["position_evidence"]["status"] == "within_tolerance"
            blocked = False
            if obstacle_view is not None:
                evidence = (observe_obstacle(ctx, obstacle_view, after)
                            if result["guidance_status"] == "on_trail" and not within else
                            {"status": "unknown", "reason": "not_on_active_leg"})
                result["obstacle_evidence"] = evidence
                blocked = evidence["status"] == "blocked"
                if evidence["status"] != "opened":
                    result.pop("next_leg", None)
            if blocked or result.get("movement_check") == "possible_obstruction":
                result.pop("next_leg", None)
                result["alternatives"] = store.detours(route, after)
                result["hint"] = ("Check the scene. No collision confirmed. Alternatives start at their recorded "
                                  "origins; backtrack only by a known safe path.")
            if screen_evidence is not None and within:
                visual = _screen_evidence(ctx, pid, screen_evidence, route, arrival_radius_m, arrival_height_m)
            else:
                visual = {"status": "not_checked"}
            result["screen_evidence"] = visual
            result["arrival_status"] = ("location_not_confirmed" if not within else
                                        "confirmed" if route.target_type == "other" or visual["status"] == "confirmed" else
                                        "boss_event_inactive" if visual["status"] == "inactive" else "location_only")
            return result
        return reply("gw2_route_guidance", {"route_id": route_id, "section_index": section_index, "pid": pid}, run)

    def gw2_route_export(
        route_id: _Id,
        format: Literal["blish", "route_json"] = "blish",
    ) -> ToolResultEnvelope:
        """Export a base64 .taco marker pack for Blish HUD, or portable JSON for a future recording import."""
        def run() -> dict[str, Any]:
            route = store.completed(route_id)
            if format == "route_json":
                return {"route_id": route_id, "format": format, "route": route.portable()}
            pack, count = routes.blish_pack(route)
            return {"route_id": route_id, "format": format, "file_name": f"winact-{route_id}.taco",
                    "media_type": "application/zip", "trail_count": count,
                    "data_base64": base64.b64encode(pack).decode("ascii")}
        return reply("gw2_route_export", {"route_id": route_id, "format": format}, run)

    return {fn.__name__: fn for fn in (gw2_route_record, gw2_route_plan, gw2_route_guidance, gw2_route_export)}
