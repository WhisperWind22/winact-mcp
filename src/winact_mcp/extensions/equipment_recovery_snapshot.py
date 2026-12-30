"""Versioned input for equipment confirmation only; never a continuation."""

from __future__ import annotations

from base64 import b64decode, b64encode
from dataclasses import astuple, replace
import zlib
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from winact_mcp.core.checked_action import CheckedAction
from winact_mcp.extensions.equipment_motion import EquipmentMotion, EquipmentRecovery, MotionProof
from winact_mcp.state.frames import FrameRefusal, Rectangle
from winact_mcp.state.uia_refs import StaleReference, WindowIdentity

_MAX_PIXELS = 8_388_608


class _Evidence(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    process_start: int
    process: str
    capture: tuple[int, int, int, int]
    bounds: tuple[int, int, int, int]
    endpoint: Literal["source", "destination"]
    layout: EquipmentMotion
    regions: tuple[Rectangle, Rectangle, Rectangle, Rectangle]
    controls: tuple[Rectangle, ...]
    fingerprint: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    pixels: str


def _window(op: CheckedAction) -> WindowIdentity:
    window = op.frame.window
    identify = op.context.backends.get("recovery_window_identity")
    if not callable(identify):
        raise FrameRefusal("equipment_recovery_process_unavailable")
    try:
        stamp = identify(window.hwnd)
    except (OSError, StaleReference) as exc:
        raise FrameRefusal("equipment_recovery_process_unavailable") from exc
    if not isinstance(stamp, WindowIdentity) or (stamp.hwnd, stamp.pid) != (window.hwnd, window.pid):
        raise FrameRefusal("equipment_recovery_process_changed")
    if stamp.process_start <= 0:
        raise FrameRefusal("equipment_recovery_process_unavailable")
    return stamp


def encode_confirmation(op: CheckedAction, record: EquipmentRecovery) -> str:
    stamp = _window(op)
    proof = record.proof
    original = proof.original
    width, height = original.region.width, original.region.height
    if not (0 < width * height <= _MAX_PIXELS and original.pixels.shape == (height, width, 3)
            and original.pixels.dtype.name == "uint8"):
        raise FrameRefusal("equipment_recovery_capture_unsupported")
    return _Evidence(
        process_start=stamp.process_start, process=original.window.process,
        capture=astuple(original.region), bounds=astuple(original.window.bounds), endpoint=proof.endpoint,
        layout=proof.layout, regions=record.regions, controls=proof.controls, fingerprint=record.fingerprint,
        pixels=b64encode(zlib.compress(original.pixels.tobytes(), level=1)).decode("ascii"),
    ).model_dump_json()


def decode_confirmation(op: CheckedAction, payload: str) -> EquipmentRecovery:
    import numpy as np

    stamp = _window(op)
    fresh = op.frame
    try:
        evidence = _Evidence.model_validate_json(payload)
        if (stamp.process_start != evidence.process_start or fresh.window.process != evidence.process
                or astuple(fresh.window.bounds) != evidence.bounds):
            raise FrameRefusal("equipment_recovery_process_changed")
        if astuple(fresh.region) != evidence.capture:
            raise FrameRefusal("equipment_recovery_geometry_changed")
        width, height = fresh.region.width, fresh.region.height
        if not 0 < width * height <= _MAX_PIXELS:
            raise ValueError("invalid recovery capture")
        size = width * height * 3
        decoder = zlib.decompressobj()
        raw = decoder.decompress(b64decode(evidence.pixels, validate=True), size + 1)
        if len(raw) != size or not decoder.eof or decoder.unused_data:
            raise ValueError("invalid recovery pixels")
        original = replace(fresh, pixels=np.frombuffer(raw, dtype=np.uint8).reshape(height, width, 3))
    except (ValidationError, ValueError, zlib.error):
        raise FrameRefusal("equipment_recovery_evidence_invalid") from None
    proof = MotionProof(evidence.layout, evidence.endpoint, evidence.controls, original, placement_may_have_run=True)
    return EquipmentRecovery(proof, evidence.regions, evidence.fingerprint)
