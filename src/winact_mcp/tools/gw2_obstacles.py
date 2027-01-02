"""Check a known obstacle from a calibrated viewpoint. Never infer clearance from missing pixels."""
from __future__ import annotations

import math
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, StrictInt, model_validator

from winact_mcp.core import input_service as inputs
from winact_mcp.core.capture import frame_target
from winact_mcp.core.vision import (
    OBSERVATION_ERRORS, evidence_regions, require_observation_lease, require_read, unknown_evidence,
)
from winact_mcp.core.vision_state import StateProbe
from winact_mcp.extensions import gw2_routes as routes
from winact_mcp.extensions.gw2_hud import Signature
from winact_mcp.core.navigation import delta
from winact_mcp.extensions.game_profiles import GW2
from winact_mcp.state.frames import FrameRefusal
from winact_mcp.tools.context import ToolContext


class ObstacleView(BaseModel):
    model_config = ConfigDict(extra="forbid")
    hwnd: Annotated[StrictInt, Field(gt=0)]
    control_lease_token: str = Field(repr=False)
    map_id: routes.MapId
    position: Annotated[list[routes.Coordinate], Field(min_length=3, max_length=3)]
    camera_deg: Annotated[float, Field(strict=True, ge=0, lt=360)]
    landmark: Signature = Field(description="Independent, fixed world landmark in the same view.")
    blocked: Signature = Field(description="Positive signature of the closed gate or known obstacle.")
    opened: Signature = Field(description="Positive signature of the open state, not a failed blocked check.")

    @model_validator(mode="after")
    def _independent(self) -> ObstacleView:
        if self.blocked.region != self.opened.region or self.landmark.region.overlaps(self.blocked.region):
            raise ValueError("Use one obstacle crop and a separate landmark")
        if not any((a.x, a.y) == (b.x, b.y) and a.distinct_from(b)
                   for a in self.blocked.samples for b in self.opened.samples):
            raise ValueError("Obstacle states must disagree at a shared sample")
        return self

    def aligned(self, row: routes.Sample) -> bool:
        offset = delta(row.camera_heading, self.camera_deg)
        return (row.movement_context and row.map_id == self.map_id and offset is not None
                and abs(offset) <= 3 and math.dist(row.position, self.position) <= 1)


def observe_obstacle(ctx: ToolContext, view: ObstacleView, row: routes.Sample) -> dict[str, Any]:
    if not view.aligned(row):
        return {"status": "unknown", "reason": "viewpoint_unverified"}
    regions = [view.landmark.region, view.blocked.region]
    try:
        crop, local = evidence_regions(regions, max_pixels=2_000_000)
    except FrameRefusal as exc:
        return {"status": "unknown", "reason": str(exc)}
    lease = inputs.lease(ctx)
    with lease.operation():
        try:
            require_read(ctx, "gw2_route_guidance")
            require_observation_lease(lease, view.control_lease_token)
            target = frame_target(ctx)
            probes = [StateProbe(s) for s in (view.landmark, view.blocked, view.opened)]
            points = tuple(dict.fromkeys(p for probe in probes for p in probe.points_in(crop)))
            frame = target.observe(view.hwnd, crop, actionable=False, visible_regions=local, sample_points=points)
            if frame.window.pid != row.pid or not GW2.matches_process(frame.window.process):
                raise FrameRefusal("target_mismatch")
            landmark, obstacle = (region.crop(frame.pixels) for region in local)
            anchor, blocked, opened = (probe.evaluate(ctx, pixels, frame.captured_at)
                                       for probe, pixels in zip(probes, (landmark, obstacle, obstacle)))
            end = routes.sample(row.pid)
            require_observation_lease(lease, view.control_lease_token)
            frame.check_age()
            target.check(frame, *(frame.screen(point) for point in points))
            if (not view.aligned(end) or end.mount != row.mount or not 0 < (end.tick - row.tick) % (1 << 32) < (1 << 31)
                    or not row.observed_at <= frame.captured_at <= end.observed_at
                    or end.observed_at - row.observed_at > routes.MAX_AGE or math.dist(row.position, end.position) >= .1):
                return {"status": "unknown", "reason": "viewpoint_changed"}
            if not anchor or blocked == opened:
                return {"status": "unknown", "reason": "landmark_unverified" if not anchor else "state_unverified"}
            return {"status": "blocked" if blocked else "opened", "source": "calibrated_pixels",
                    "observed_at": frame.captured_at}
        except routes.RouteRefusal as exc:
            return {"status": "unknown", "reason": str(exc)}
        except OBSERVATION_ERRORS as exc:
            return unknown_evidence(exc)
