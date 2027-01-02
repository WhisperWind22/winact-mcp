"""Compact game metadata and response projections. No backend or session dependencies."""
from __future__ import annotations

from typing import Any

GAME_OPTIONS = {"inspect_many": {"limit"}}
GAME_EXAMPLES: dict[str, dict[str, Any]] = {
    "inspect_many": {"capture_tooltips": True, "delay_ms": 350},
    "inspect_item": {"allow_ownerless": False},
}


def project_game_schema(name: str, visible: dict[str, Any]) -> None:
    """Only modify the brief schema copy, never the validating model or detailed help."""
    if name == "gw2_route_record":
        # One generic object per union arm would make every request match
        # multiple oneOf branches after removing definitions in brief mode.
        tags = visible["request"]["discriminator"]["mapping"]
        visible["request"] = {"type": "object", "required": ["action"],
                              "properties": {"action": {"enum": list(tags)}}}
    elif name == "gw2_route_guidance":
        visible["screen_evidence"] = {"type": ["object", "null"]}


def project_game_data(name: str, data: dict[str, Any], *, minimal: bool, leased: bool) -> dict[str, Any]:
    if minimal and name == "gw2_state":
        return {k: v for k, v in data.items() if k not in {"avatar_front", "camera_front", "tick_changed_at"}}
    if minimal and name == "gw2_route_guidance" and data.get("guidance_status") == "on_trail":
        # Keep arrival, hazards, signed deviation and the next cue. Static route
        # geometry and the underlying XYZ are available in compact/full replies.
        return {k: v for k, v in data.items() if k not in {
            "position", "next_point", "section_length_m", "progress_m", "recorded_mount_index",
        }}
    if minimal and name == "gw2_route_record" and "points" in data:
        columns = ("position", "elapsed_s", "tick", "mount_index", "marks")
        short = {k: v for k, v in data.items() if k != "points"}
        short["point_columns"] = columns
        short["point_rows"] = [[row[k] for k in columns] for row in data["points"]]
        return short
    if minimal and name == "gw2_hud" and "fields" in data:
        # A single frame timestamps every reading. Keep unknowns, reasons and partial evidence.
        fields = {
            key: {k: v for k, v in row.items() if k not in {"captured_at", "region"}}
            for key, row in data["fields"].items()
        }
        return {**data, "fields": fields}
    if name == "grid_scan" and data.get("snapshot_id") and "occupancy" in data:
        # The occupancy matrix already names every empty cell. Never infer
        # usable space from estimates; keep explicit evidence in that case.
        omitted = set() if data.get("occupancy_estimated") else {"empty_cells"}
        if minimal:
            omitted.update(("occupancy", "footprints", "points"))
        grid = data["grid"]
        total = grid["size"] ** 2 if "size" in grid else grid["columns"] * grid["rows"]
        every_cell = len(data["changed_cells"]) == total
        if every_cell:
            omitted.add("changed_cells")
        projected = {k: v for k, v in data.items() if k not in omitted}
        if every_cell:
            projected["all_cells_changed"] = True
        return projected
    if name == "inspect_many" and leased and data.get("results"):
        rows = data["results"]
        # A failed point need not expand every successful description. Keep
        # failed rows and image evidence intact, and live details retrievable.
        if minimal or (len(rows) > 1 and data.get("effect_verified") and not data.get("retry_indices")):
            keys = ("id", "index", "usable", "owner_verified", "confirmation", "text_ref", "history_ref")
            data = {**data, "results": [
                {key: row[key] for key in keys if key in row}
                if row.get("usable") and row.get("text_ref") and "text" in row and "image_status" not in row
                else {key: value for key, value in row.items() if key not in {"item", "x", "y"}}
                if minimal and row.get("status") == "ok" and row.get("text_ref") and "image_status" not in row
                else row for row in rows
            ]}
            # Minimal clients save each page. The cumulative index remains
            # on the live operation, not repeated on every subsequent page.
            if minimal or (data.get("requested") == len(rows) and data.get("confirmed") == len(rows)
                           and all("text" in row and "image_status" not in row for row in rows)):
                for key in ("confirmed_indices", "confirmed_refs", "tool"):
                    data.pop(key, None)
    return data
