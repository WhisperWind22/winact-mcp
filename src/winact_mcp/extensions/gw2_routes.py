"""Server-observed GW2 trails. No input, teleport, or inferred connections."""

from __future__ import annotations

import math
import struct
import time
from dataclasses import asdict, dataclass, field
from io import BytesIO
from threading import Event, Lock, Thread
from typing import Annotated, Any, Literal
from uuid import uuid4
from xml.etree import ElementTree as XML
from zipfile import ZIP_DEFLATED, ZipFile

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StringConstraints, model_validator

from winact_mcp.extensions.gw2_state import delta, heading, read_state

Position = tuple[float, float, float]
TargetType = Literal["boss", "vendor", "other"]
MAX_ROUTES = 16
MAX_SAMPLES = 3000
MAX_SECTIONS = 64
MAX_AGE = 1.25
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
Coordinate = Annotated[float, Field(strict=True, gt=-1e6, lt=1e6)]
Mount = Annotated[StrictInt, Field(ge=0, le=255)]
MapId = Annotated[StrictInt, Field(gt=0, le=0x7fffffff)]
Mark = Literal["jump", "transition", "mount_changed"]
Break = Literal["start", "unavailable", "stale", "loading", "target_mismatch", "location_unavailable",
                "map_open", "map_transition", "telemetry_gap", "position_discontinuity", "manual_transition"]


class ExclusionZone(BaseModel):
    """Operator-supplied sphere in MumbleLink XYZ metres, not inferred terrain."""

    model_config = ConfigDict(extra="forbid")
    map_id: MapId
    position: Annotated[list[Coordinate], Field(min_length=3, max_length=3)]
    radius_m: Annotated[float, Field(strict=True, gt=0, le=500)]

    def intersects(self, section: Section) -> bool:
        if self.map_id != section.map_id:
            return False
        center = (self.position[0], self.position[1], self.position[2])
        return _unblocked_length(section.points, center, self.radius_m) is None


class _PortablePoint(BaseModel):
    model_config = ConfigDict(extra="forbid")

    position: Annotated[list[Coordinate], Field(min_length=3, max_length=3)]
    elapsed_s: Annotated[float, Field(strict=True, ge=0, le=610)]
    tick: Annotated[StrictInt, Field(ge=0, le=0xffffffff)]
    mount_index: Mount
    marks: Annotated[list[Mark], Field(max_length=3)]


class _PortableSection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    map_id: MapId
    starts_after: Break
    points: Annotated[list[_PortablePoint], Field(min_length=1, max_length=MAX_SAMPLES)]


class PortableRoute(BaseModel):
    """Route observations only; no paths, scripts, external resources or input."""

    model_config = ConfigDict(extra="forbid")

    version: Literal[1]
    target_name: Name
    target_type: TargetType
    waypoint: Name | None
    destination_attested: Annotated[bool, Field(strict=True)]
    sections: Annotated[list[_PortableSection], Field(min_length=1, max_length=MAX_SECTIONS)]

    @model_validator(mode="before")
    @classmethod
    def limit_samples(cls, value: Any) -> Any:
        if isinstance(value, dict) and isinstance(sections := value.get("sections"), list):
            if len(sections) > MAX_SECTIONS or sum(
                len(section["points"]) for section in sections
                if isinstance(section, dict) and isinstance(section.get("points"), list)
            ) > MAX_SAMPLES:
                raise ValueError("too many route sections or samples")
        return value

    @model_validator(mode="after")
    def check_route(self) -> PortableRoute:
        elapsed = 0.
        for index, section in enumerate(self.sections):
            if (section.starts_after == "start") != (index == 0):
                raise ValueError("invalid section boundary")
            for point in section.points:
                if not any(point.position) or point.elapsed_s < elapsed:
                    raise ValueError("invalid position or sample order")
                elapsed = point.elapsed_s
        return self


class RouteRefusal(Exception):
    """A constant, public refusal code."""


@dataclass(frozen=True, slots=True)
class Sample:
    position: Position
    map_id: int
    pid: int
    tick: int
    observed_at: float
    mount: int
    in_combat: bool
    map_open: bool
    avatar_heading: float | None = None
    camera_heading: float | None = None
    movement_context: bool = False


def sample(pid: int, timeout_ms: int = 350) -> Sample:
    state = read_state(pid, timeout_ms)
    status = state.get("status")
    if status != "ok":
        raise RouteRefusal(status if status in ("stale", "loading", "target_mismatch", "unavailable") else "unavailable")
    if state.get("process_id") != pid:
        raise RouteRefusal("target_mismatch")
    pos = state.get("position")
    map_id, tick, observed_at = state.get("map_id"), state.get("tick"), state.get("observed_at")
    mount = state.get("mount_index")
    if (not isinstance(pos, (list, tuple)) or len(pos) != 3
            or not all(type(v) in (int, float) and math.isfinite(v) and abs(v) < 1e6 for v in pos)
            or not any(pos) or type(map_id) is not int or not 0 < map_id <= 0x7fffffff
            or type(tick) is not int or not 0 <= tick <= 0xffffffff
            or type(mount) is not int or not 0 <= mount <= 255
            or observed_at is None or type(observed_at) not in (float, int) or not math.isfinite(observed_at)):
        raise RouteRefusal("location_unavailable")
    if not 0 <= time.monotonic() - observed_at <= MAX_AGE:
        raise RouteRefusal("stale")
    return Sample((pos[0], pos[1], pos[2]), map_id, pid, tick, observed_at, mount,
                  state.get("in_combat") is True, state.get("map_open") is True,
                  state.get("avatar_heading"), state.get("camera_heading"),
                  state.get("game_focus") is True and all(state.get(k) is False for k in
                                                         ("competitive", "text_focus", "in_combat", "map_open")))


@dataclass(frozen=True, slots=True)
class Point:
    position: Position
    elapsed_s: float
    tick: int
    mount_index: int
    marks: tuple[str, ...] = ()


@dataclass(slots=True)
class Section:
    map_id: int
    starts_after: str
    points: list[Point] = field(default_factory=list)

    def mounts(self) -> set[int]:
        return {point.mount_index for point in self.points} - {0}

    def navigable(self) -> bool:
        return any(p.position != self.points[0].position for p in self.points)


@dataclass(slots=True)
class Route:
    id: str
    target_name: str
    target_type: TargetType
    waypoint: str | None
    pid: int
    started: float
    sections: list[Section] = field(default_factory=list)
    status: str = "recording"
    source: str = "manual_pass_mumblelink"
    destination_attested: bool = False
    attest_on_stop: bool = False
    sample_count: int = 0
    last: Sample | None = None
    gap: str | None = "start"
    marks: set[str] = field(default_factory=set)

    def accept(self, row: Sample) -> None:
        if row.map_open:
            self.gap = self.gap or "map_open"
            return
        last = self.last
        if last is not None and (row.tick, row.map_id) == (last.tick, last.map_id):
            return
        reason = self.gap
        if last is not None:
            dt = row.observed_at - last.observed_at
            if row.map_id != last.map_id:
                reason = "map_transition"
            elif reason is None:
                if not 0 < dt <= MAX_AGE or row.tick < last.tick:
                    reason = "telemetry_gap"
                elif math.dist(last.position, row.position) > max(12.0, 65.0 * dt):
                    reason = "position_discontinuity"
        self.last = row
        self.gap = None
        if reason is not None:
            self.sections.append(Section(row.map_id, reason))
        section = self.sections[-1]
        marks = self.marks
        if last is not None and row.mount != last.mount:
            marks.add("mount_changed")
        if reason not in (None, "start"):
            marks.add("transition")
        if (not section.points or marks
                or math.dist(section.points[-1].position, row.position) >= .25):
            section.points.append(Point(row.position, max(0., row.observed_at - self.started), row.tick,
                                        row.mount, tuple(sorted(marks))))
            self.sample_count += 1
        marks.clear()

    def summary(self) -> dict[str, Any]:
        return {"route_id": self.id, "recording_status": self.status, "target_name": self.target_name,
                "target_type": self.target_type, "waypoint": self.waypoint,
                "destination_attested": self.destination_attested, "sample_count": self.sample_count, "source": self.source,
                "current_gap": self.gap, "pending_marks": sorted(self.marks),
                "section_count": len(self.sections), "coordinate_units": "world_xyz_metres_y_up"}

    def portable(self) -> dict[str, Any]:
        return {"version": 1, "target_name": self.target_name, "target_type": self.target_type,
                "waypoint": self.waypoint, "destination_attested": self.destination_attested,
                "sections": [asdict(section) for section in self.sections]}

    def section_data(self, index: int) -> dict[str, Any]:
        section = self.sections[index]
        return {"section_index": index, "map_id": section.map_id, "starts_after": section.starts_after,
                "required_mount_indices": sorted(section.mounts()), "navigable": section.navigable(),
                "sample_count": len(section.points)}


class RouteStore:
    """Bounded server-lifetime route catalog; one sampler, with no desktop access."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._routes: dict[str, Route] = {}
        self._stop: Event | None = None
        self._worker: Thread | None = None

    def start(self, pid: int, target_name: str, target_type: TargetType, waypoint: str | None,
              duration_ms: int, sample_interval_ms: int) -> dict[str, Any]:
        with self._lock:
            if self._worker is not None and self._worker.is_alive():
                raise RouteRefusal("recording_in_progress")
            if len(self._routes) >= MAX_ROUTES:
                raise RouteRefusal("route_catalog_full")
            row = sample(pid)
            if row.map_open:
                raise RouteRefusal("map_open")
            route = Route(uuid4().hex, target_name, target_type, waypoint, pid, row.observed_at)
            route.accept(row)
            stop = Event()
            worker = Thread(target=self._record, args=(route, stop, duration_ms / 1000, sample_interval_ms / 1000),
                            name="winact-gw2-route", daemon=True)
            self._routes[route.id] = route
            self._stop, self._worker = stop, worker
            worker.start()
            return route.summary()

    def _record(self, route: Route, stop: Event, duration: float, interval: float) -> None:
        deadline = time.monotonic() + duration
        until_next = time.monotonic() + interval
        reason = "sampling_failed"
        try:
            while not stop.wait(max(0., min(until_next, deadline) - time.monotonic())):
                if time.monotonic() >= deadline:
                    reason = "duration_limit"
                    break
                until_next = time.monotonic() + interval
                try:
                    row = sample(route.pid, min(350, max(1, int((deadline - time.monotonic()) * 1000))))
                except RouteRefusal as exc:
                    with self._lock:
                        route.gap = route.gap or str(exc)
                else:
                    with self._lock:
                        route.accept(row)
                        if route.sample_count >= MAX_SAMPLES:
                            reason = "sample_limit"
                            break
                        if len(route.sections) >= MAX_SECTIONS:
                            reason = "section_limit"
                            break
            else:
                reason = "stopped"
                if route.attest_on_stop:
                    try:
                        row = sample(route.pid)
                    except RouteRefusal as exc:
                        with self._lock:
                            route.gap = route.gap or str(exc)
                    else:
                        with self._lock:
                            route.accept(row)
        finally:
            with self._lock:
                if reason == "stopped" and route.attest_on_stop:
                    last = route.last
                    if last is not None and route.gap is None and time.monotonic() - last.observed_at <= MAX_AGE:
                        points = route.sections[-1].points
                        if points[-1].position != last.position and route.sample_count < MAX_SAMPLES:
                            points.append(Point(last.position, last.observed_at - route.started, last.tick, last.mount))
                            route.sample_count += 1
                        route.destination_attested = True
                route.status = reason

    def _lookup(self, route_id: str) -> Route:
        try:
            return self._routes[route_id]
        except KeyError:
            raise RouteRefusal("route_not_found") from None

    def stop(self, route_id: str, reached_destination: bool) -> dict[str, Any]:
        with self._lock:
            route = self._lookup(route_id)
            if route.status != "recording":
                return route.summary()
            assert self._stop is not None and self._worker is not None
            if not self._stop.is_set():
                route.attest_on_stop = reached_destination
                self._stop.set()
            worker = self._worker
        worker.join()
        with self._lock:
            result = route.summary()
            if reached_destination and not route.destination_attested:
                result["destination_attestation_status"] = "destination_sample_unavailable"
            return result

    def mark(self, route_id: str, kind: Literal["jump", "transition"]) -> dict[str, Any]:
        with self._lock:
            route = self._lookup(route_id)
            if route.status != "recording" or (self._stop is not None and self._stop.is_set()):
                raise RouteRefusal("recording_not_active")
            route.marks.add(kind)
            if kind == "transition":
                route.gap = "manual_transition"
            return route.summary()

    def describe(self, route_id: str, section_index: int | None = None, offset: int = 0,
                 limit: int = 100) -> dict[str, Any]:
        with self._lock:
            route = self._lookup(route_id)
            result = route.summary()
            if section_index is not None:
                if section_index >= len(route.sections):
                    raise RouteRefusal("section_not_found")
                section = route.sections[section_index]
                result["section"] = route.section_data(section_index)
                result["points"] = [asdict(point) for point in section.points[offset:offset + limit]]
                result["next_offset"] = offset + limit if offset + limit < len(section.points) else None
            return result

    def discard(self, route_id: str) -> dict[str, Any]:
        with self._lock:
            if self._lookup(route_id).status == "recording":
                raise RouteRefusal("recording_in_progress")
            del self._routes[route_id]
            return {"route_id": route_id, "discarded": True}

    def restore(self, prior: PortableRoute) -> dict[str, Any]:
        with self._lock:
            if len(self._routes) >= MAX_ROUTES:
                raise RouteRefusal("route_catalog_full")
            sections = [Section(section.map_id, section.starts_after, [
                Point((point.position[0], point.position[1], point.position[2]), point.elapsed_s,
                      point.tick, point.mount_index, tuple(point.marks)) for point in section.points
            ]) for section in prior.sections]
            route = Route(uuid4().hex, prior.target_name, prior.target_type, prior.waypoint, 0, 0,
                          sections=sections, status="imported", source="client_import_unverified",
                          destination_attested=prior.destination_attested, gap=None,
                          sample_count=sum(len(section.points) for section in sections))
            self._routes[route.id] = route
            return route.summary()

    def completed(self, route_id: str) -> Route:
        with self._lock:
            route = self._lookup(route_id)
            if route.status == "recording":
                raise RouteRefusal("recording_in_progress")
            return route

    def detours(self, route: Route, row: Sample) -> list[dict[str, Any]]:
        """Return whole recorded alternatives, never an inferred connection from the stop."""
        if not route.destination_attested or len(route.sections) != 1:
            return []
        points = route.sections[0].points
        with self._lock:
            candidates = [r for r in self._routes.values()
                          if r.id != route.id and r.status != "recording" and r.destination_attested
                          and r.source == "manual_pass_mumblelink" and len(r.sections) == 1
                          and r.sections[0].map_id == row.map_id and r.target_type == route.target_type
                          and normalize(r.target_name) == normalize(route.target_name)]
        found: list[dict[str, Any]] = []
        for candidate in candidates:
            section = candidate.sections[0]
            trail = section.points
            if (not section.navigable() or math.dist(trail[0].position, points[0].position) > 2
                    or math.dist(trail[-1].position, points[-1].position) > 2):
                continue
            length = _unblocked_length(trail, row.position, 2.)
            if length is not None:
                found.append({"route_id": candidate.id, "start": trail[0].position,
                              "length_m": round(length, 2), "required_mount_indices": sorted(section.mounts())})
        return sorted(found, key=lambda item: item["length_m"])[:3]

    def plan(self, name: str, target_type: TargetType, available_mounts: list[int],
             unlocked_waypoints: list[str], map_id: int | None, include_unverified_imports: bool = False,
             avoid: list[ExclusionZone] | None = None) -> dict[str, Any]:
        wanted = normalize(name)
        unlocked = {normalize(waypoint) for waypoint in unlocked_waypoints}
        mounts = set(available_mounts)
        with self._lock:
            routes = tuple(route for route in self._routes.values() if route.status != "recording")
        candidates = []
        for route in routes:
            if (route.target_type != target_type or wanted not in normalize(route.target_name) or not route.sections
                    or (map_id is not None and route.sections[-1].map_id != map_id)):
                continue
            waypoint_available = route.waypoint is not None and normalize(route.waypoint) in unlocked
            sections = []
            for index, section in enumerate(route.sections):
                data = route.section_data(index)
                missing = sorted(section.mounts() - mounts)
                if avoid:
                    data["intersecting_zones"] = [i for i, zone in enumerate(avoid) if zone.intersects(section)]
                sections.append({**data, "missing_mount_indices": missing,
                                 "suitable": data["navigable"] and not missing and not data.get("intersecting_zones")})
            eligible = (waypoint_available and route.destination_attested and len(sections) == 1
                        and sections[0]["suitable"]
                        and (route.source == "manual_pass_mumblelink" or include_unverified_imports))
            candidates.append({**route.summary(), "waypoint_availability": "operator_confirmed" if waypoint_available
                               else "unconfirmed" if route.waypoint else "no_waypoint_recorded",
                               "sections": sections, "continuous": len(sections) == 1,
                               "recommended": eligible})
        candidates.sort(key=lambda row: (not row["recommended"], normalize(row["target_name"]) != wanted))
        best = next((row for row in candidates if row["recommended"]), None)
        return {"recommended_route_id": best["route_id"] if best else None,
                "recommended_waypoint": best["waypoint"] if best else None,
                "candidates": candidates, "passability": "recorded_sections_only"}


def normalize(text: str) -> str:
    return " ".join(text.casefold().split())


def _height_and_radius(position: Position, endpoint: Position) -> tuple[float, float]:
    return abs(position[1] - endpoint[1]), math.hypot(position[0] - endpoint[0], position[2] - endpoint[2])


def position_evidence(route: Route, row: Sample, radius: float, height_limit: float) -> dict[str, Any]:
    if not route.destination_attested:
        return {"status": "destination_not_attested"}
    section = route.sections[-1]
    if row.map_id != section.map_id:
        return {"status": "wrong_map", "target_map_id": section.map_id}
    height, horizontal = _height_and_radius(row.position, section.points[-1].position)
    return {"status": "within_tolerance" if horizontal <= radius and height <= height_limit else "outside_tolerance",
            "target_map_id": section.map_id, "horizontal_m": horizontal, "height_delta_m": height,
            "radius_m": radius, "height_limit_m": height_limit}


def _project(position: Position, a: Position, b: Position, length: float) -> tuple[float, Position]:
    x, y, z = (b[i] - a[i] for i in range(3))
    fraction = min(1., max(0., ((position[0] - a[0]) * x + (position[1] - a[1]) * y
                                + (position[2] - a[2]) * z) / (length * length)))
    return fraction, (a[0] + fraction * x, a[1] + fraction * y, a[2] + fraction * z)


def _unblocked_length(points: list[Point], center: Position, radius: float) -> float | None:
    """A segment can cross a forbidden area even when neither recorded endpoint does."""
    if math.dist(points[0].position, center) <= radius:
        return None
    length = 0.
    for a, b in zip(points, points[1:]):
        span = math.dist(a.position, b.position)
        if not span:
            continue
        _, near = _project(center, a.position, b.position, span)
        if math.dist(center, near) <= radius:
            return None
        length += span
    return length


def _turn(a: Position, b: Position, c: Position, flight_legs: float) -> bool:
    ux, uz = b[0] - a[0], b[2] - a[2]
    vx, vz = c[0] - b[0], c[2] - b[2]
    legs = math.hypot(ux, uz) * math.hypot(vx, vz)
    dot = ux * vx + uz * vz
    if legs > .25 and dot <= .9063 * legs:  # 25 degrees in the horizontal plane
        return True
    # A climb followed by level flight has no horizontal corner.
    return flight_legs > .25 and dot + (b[1] - a[1]) * (c[1] - b[1]) <= .9063 * flight_legs


def _next_leg(row: Sample, point: Position) -> dict[str, float | None]:
    dx, dy, dz = (end - start for start, end in zip(row.position, point))
    horizontal = math.hypot(dx, dz)
    course = heading(dx, dz) if horizontal >= .1 else None
    body = delta(row.avatar_heading, course)
    camera = delta(row.camera_heading, course)
    return {"horizontal_m": round(horizontal, 3), "rise_m": round(dy, 3),
            "bearing_deg": None if course is None else round(course, 2) % 360,
            "avatar_turn_deg": None if body is None else round(body, 2),
            "camera_turn_deg": None if camera is None else round(camera, 2)}


def guidance(route: Route, section_index: int, before: Sample | None, after: Sample,
             tolerance: float, radius: float, height_limit: float) -> dict[str, Any]:
    section = route.sections[section_index]
    comparable = (before is not None and before.pid == after.pid and before.mount == after.mount
                  and before.map_id == after.map_id and not before.map_open and not after.map_open
                  and 0 < (after.tick - before.tick) % (1 << 32) < (1 << 31)
                  and .1 <= after.observed_at - before.observed_at <= MAX_AGE)
    motion = ("moving" if math.dist(before.position, after.position) >= .1 else "stationary") if comparable and before else "unknown"
    result: dict[str, Any] = {"route_id": route.id, "section_index": section_index, "map_id": after.map_id,
                              "route_source": route.source,
                              "position": after.position, "mount_index": after.mount, "in_combat": after.in_combat,
                              "tick": after.tick, "observed_at": after.observed_at, "motion": motion}
    if after.map_open:
        return {**result, "guidance_status": "map_open", "position_evidence": {"status": "map_open"}}
    result["position_evidence"] = position_evidence(route, after, radius, height_limit)
    if section.map_id != after.map_id:
        return {**result, "guidance_status": "wrong_map", "section_map_id": section.map_id}
    walked = 0.
    projections = []
    turns = []
    points = section.points
    incoming: Position | None = None
    previous_length = 0.
    for a, b in zip(points, points[1:]):
        length = math.dist(a.position, b.position)
        if not length:
            continue
        if "jump" in a.marks:
            turns.append((walked, a.position, "jump"))
        elif incoming is not None and _turn(incoming, a.position, b.position,
                                            previous_length * length if a.mount_index == 8 else 0.):
            turns.append((walked, a.position, "turn"))
        fraction, near = _project(after.position, a.position, b.position, length)
        projections.append((math.dist(after.position, near), walked + fraction * length, near, a.mount_index))
        walked += length
        incoming = a.position
        previous_length = length
    if not projections:
        return {**result, "guidance_status": "section_without_trail"}
    deviation, along, closest, required_mount = min(projections)
    if any(distance <= deviation + .75 and abs(progress - along) > 8.
           for distance, progress, _, _ in projections):
        return {**result, "guidance_status": "ambiguous_trail_position", "deviation_m": deviation,
                "hint": "Identify the intended leg on the recorded trail before proceeding."}
    height_delta, horizontal = _height_and_radius(after.position, closest)
    result.update(deviation_m=deviation, horizontal_deviation_m=horizontal, height_deviation_m=height_delta,
                  progress_m=along, progress_fraction=along / walked, section_length_m=walked,
                  recorded_mount_index=required_mount)
    if deviation > tolerance:
        return {**result, "guidance_status": "off_trail", "known_trail_position": closest,
                "hint": "Backtrack by a known safe path to the recorded trail; no direct connection is verified."}
    end = points[-1].position
    next_at, next_pos, next_kind = next((turn for turn in turns if turn[0] > along + .25),
                                      (walked, end, "section_end"))
    status = "mount_differs" if after.mount != required_mount else "on_trail"
    if walked - along <= .25:
        status = "section_end" if math.dist(after.position, end) <= tolerance else "on_trail"
    result.update(guidance_status=status, next_point=next_pos, distance_to_next_m=next_at - along,
                  next_point_kind=next_kind)
    if status == "on_trail":
        result["next_leg"] = _next_leg(after, next_pos)
    if status == "section_end" and section_index + 1 < len(route.sections):
        result["hint"] = "The next section starts after a break. Verify the transition manually; no connection is verified."
    return result


def movement_check(before: Sample | None, middle: Sample | None, after: Sample,
                   result: dict[str, Any]) -> str:
    """A requested translation that didn't happen is evidence of a stall, not a wall."""
    if (before is None or middle is None or result["guidance_status"] != "on_trail"
            or result["position_evidence"]["status"] == "within_tolerance"):
        return "unknown"
    rows = before, middle, after
    if (not all(s.movement_context and (s.pid, s.map_id, s.mount) == (after.pid, after.map_id, after.mount)
                for s in rows) or not .6 <= after.observed_at - before.observed_at <= MAX_AGE):
        return "unknown"
    turned = False
    moved = False
    for a, b in ((before, middle), (middle, after)):
        if not (0 < (b.tick - a.tick) % (1 << 32) < (1 << 31) and a.observed_at < b.observed_at):
            return "unknown"
        rotation = delta(a.avatar_heading, b.avatar_heading)
        if rotation is None:
            return "unknown"
        turned |= abs(rotation) >= 1
        moved |= math.dist(a.position, b.position) >= .1
    if moved or math.dist(before.position, after.position) >= .1:
        return "moved"
    return "turning" if turned else "possible_obstruction"


def blish_pack(route: Route) -> tuple[bytes, int]:
    """A `.taco` ZIP with individual v0 trails (little-endian header, metre XYZ)."""
    buffer = BytesIO()
    overlay = XML.Element("OverlayData")
    category = f"winact_{route.id}"
    # XML 1.0 excludes control characters even when escaped as attributes.
    name = "".join(ch for ch in route.target_name if ord(ch) >= 32 and ord(ch) not in (0xfffe, 0xffff))
    XML.SubElement(overlay, "MarkerCategory", {"name": category, "DisplayName": name})
    pois = XML.SubElement(overlay, "POIs")
    count = 0
    with ZipFile(buffer, "w", compression=ZIP_DEFLATED) as pack:
        try:
            from PIL import Image, ImageDraw
        except ImportError as exc:
            raise RouteRefusal("trail_image_backend_unavailable") from exc
        texture = "Data/WinAct/path.png"
        tile = Image.new("RGBA", (32, 32))
        ImageDraw.Draw(tile).rounded_rectangle((10, 2, 21, 29), radius=3, fill=(47, 224, 248, 230), outline="black")
        with pack.open(texture, "w") as stream:
            tile.save(stream, format="PNG")
        for index, section in enumerate(route.sections):
            if not section.navigable():
                continue
            trail_file = f"Data/WinAct/section-{index}.trl"
            payload = bytearray(struct.pack("<ii", 0, section.map_id))
            previous = None
            for point in section.points:
                if point.position != previous:
                    payload.extend(struct.pack("<fff", *point.position))
                    previous = point.position
            pack.writestr(trail_file, payload)
            XML.SubElement(pois, "Trail", {"type": category, "MapID": str(section.map_id),
                                            "trailData": trail_file, "texture": texture})
            count += 1
        if not count:
            raise RouteRefusal("no_exportable_trail")
        pack.writestr("WinAct.xml", XML.tostring(overlay, encoding="utf-8", xml_declaration=True))
    return buffer.getvalue(), count
