"""Explicit recovery through WinAct's own HWND-bound confirmation window."""
from __future__ import annotations

from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass
import secrets
import time
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt

from winact_mcp.backends.capture import CaptureRegion
from winact_mcp.backends.focus_preview import FocusPreview, Window
from winact_mcp.backends.task_view import (
    desktop_idle, open_task_view, select_preview_on_taskbar, task_tile, task_view_transition,
)
from winact_mcp.backends.win32 import _WindowUnavailable
from winact_mcp.core import input_service as inputs
from winact_mcp.core.action_engine import InputSecurityError
from winact_mcp.core.frame_target import FrameTarget
from winact_mcp.core.operation_cancel import check_cancelled
from winact_mcp.policy import public_redacted
from winact_mcp.schemas import ToolResultEnvelope
from winact_mcp.state.control_state import ControlLeaseExpiredError
from winact_mcp.state.frames import Frame, FrameRefusal, Rectangle
from winact_mcp.tools.context import ToolContext
from winact_mcp.tools.observe import _capture_frame

_TOOL = "window_activate"
_TTL = 45
_SHELL = ("explorer.exe", "Task View", "Windows.UI.Core.CoreWindow")


class FocusRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    step: Literal["start", "preview", "select"]
    pid: StrictInt = Field(gt=0)
    process: str = Field(min_length=1, max_length=180)
    title: str = Field(min_length=1, max_length=256)
    prior_input: Literal["not_sent", "possibly_sent"]
    ticket: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    image_ref: str | None = Field(default=None, pattern=r"^image:[0-9a-f]{32}$")
    visual_confirmed: StrictBool = False


@dataclass(slots=True)
class _Pending:
    ticket: str
    lease_generation: str
    target: Window
    original_foreground: Window
    verify_prior: bool
    expires: float
    dialog: FocusPreview | None = None
    screen: CaptureRegion | None = None
    topology: int | None = None
    scope_image: str | None = None
    image_expires: float = 0


def _identity(row: dict[str, Any]) -> Window:
    return row["hwnd"], row["process_id"], row.get("process", "").casefold(), row["title"]


def tile_bounds(region: Rectangle) -> Rectangle:
    return Rectangle(left=0, top=0, width=region.width, height=region.height)


def _is_task_view(row: dict[str, Any]) -> bool:
    return (row.get("process", "").casefold(), row.get("title"), row.get("class_name")) == _SHELL


def focus_diagnostic(backend: Any, hwnd: int, reason: str) -> dict[str, Any]:
    """A follow-up observation, never proof of where any previous input went."""
    route: dict[str, Any] = {"status": "unavailable"}
    sample = getattr(backend, "window_routing", None)
    if callable(sample):
        try:
            route = public_redacted({"status": "sampled", **sample(hwnd)})
        except Exception:
            # Focus recovery must preserve its original failure.
            pass
    instruction = "Check active_window. If needed, select the exact requested window through Windows."
    if reason == "window_minimized" or route.get("target_status") == "minimized":
        instruction = "Restore the target through Windows and confirm it is foreground."
    elif route.get("same_pid_different_hwnd"):
        instruction = (
            "The foreground HWND differs even though the PID matches. If this is a replacement window, "
            "release the old lease and acquire a new lease for the confirmed HWND/PID."
        )
    elif reason == "held_input":
        instruction = "Release held inputs and confirm control is idle before resuming."
    elif reason == "desktop_busy":
        instruction = "Stop other desktop input before attempting focus recovery."
    elif reason == "focus_ticket_unavailable":
        instruction = "Recheck the lease and exact HWND/PID before starting a new focus recovery."
    return {
        "routing": route,
        "next_step": f"{instruction} Take a fresh observe. Do not retry the original input.",
    }


class FocusRecovery:
    """One pending operation in the shared desktop context, under lease.operation()."""

    def __init__(self, context: ToolContext) -> None:
        self.context = context
        self.pending: _Pending | None = None

    def close(self) -> None:
        state, self.pending = self.pending, None
        if state is not None and state.dialog is not None:
            state.dialog.close()

    def preview_for(self, hwnd: int) -> Rectangle | None:
        state = self.pending
        dialog = state.dialog if state else None
        if dialog and dialog.window and hwnd == dialog.window[0]:
            return dialog.region
        return None

    def verify_preview(self, frame: Frame | None = None) -> None:
        state = self.pending
        if (state is None or state.expires <= time.monotonic() or state.dialog is None or state.screen is None
                or state.lease_generation != inputs.lease(self.context).active_generation()):
            self.close()
            raise FrameRefusal("focus_ticket_unavailable")
        if frame is not None and (
            frame.region != state.screen
            or frame.window.generation != state.topology
            or (frame.window.hwnd, frame.window.pid, frame.window.process.casefold(), frame.window.title) != state.dialog.window
        ):
            self.close()
            raise FrameRefusal("focus_preview_changed")
        windows = self.context.backends["windows"].list_windows(visible_only=False, limit=512)
        if not any(_identity(row) == state.target and row.get("visible") and not row.get("minimized")
                   for row in windows):
            self.close()
            raise FrameRefusal("target_mismatch")
        check_cancelled()

    def remember_preview(self, frame: Frame, image_ref: str) -> None:
        self.verify_preview(frame)
        state = self.pending
        assert state is not None
        state.scope_image = image_ref
        state.image_expires = frame.expires

    def _foreground_preview(self, state: _Pending, active: Callable[[], dict[str, Any]],
                            guard: Callable[[], None], deadline: float, data: dict[str, Any]) -> dict[str, Any]:
        assert state.dialog is not None and state.dialog.window is not None
        proxy = state.dialog.window
        row = active()
        if _identity(row) in (proxy, state.target):
            return row
        if not _is_task_view(row):
            if _identity(row) != state.original_foreground:
                raise FrameRefusal("foreground_changed")
            guard()
            data["preview_route"] = "taskbar_button"
            select = self.context.backends.get("focus_select_taskbar_proxy", select_preview_on_taskbar)
            try:
                select(_identity(row), proxy, deadline)
            except FrameRefusal as exc:
                if str(exc) != "taskbar_button_unavailable":
                    raise
            else:
                return self._wait_foreground(active, proxy, _identity(row), deadline)
            data["preview_route"] = "task_view_open"
            self.context.backends.get("focus_open_task_view", open_task_view)(_identity(row), deadline)
            transitioning = self.context.backends.get("focus_task_view_transition", task_view_transition)
            for _ in range(12):
                if time.monotonic() >= deadline:
                    raise FrameRefusal("focus_budget_expired")
                try:
                    row = active()
                except _WindowUnavailable as exc:
                    if exc.public_code not in {"no_foreground", "foreground_changed"}:
                        raise
                else:
                    if _identity(row) in (proxy, state.target):
                        return row
                    if _is_task_view(row):
                        break
                    if _identity(row) != state.original_foreground and not transitioning(row):
                        raise FrameRefusal("foreground_changed")
                inputs.sleep(self.context, 0.05)
            else:
                raise FrameRefusal("task_view_unavailable")
        shell = _identity(row)
        data["preview_route"] = "task_view_tile"
        query = self.context.backends.get("focus_task_tile", task_tile)
        tile = query(shell[:2], proxy, deadline=deadline)
        guard()
        if _identity(active()) != shell:
            raise FrameRefusal("task_view_changed")
        query(shell[:2], proxy, tile, deadline=deadline)
        return self._wait_foreground(active, proxy, shell, deadline)

    def _wait_foreground(self, active: Callable[[], dict[str, Any]], target: Window,
                         before: Window, deadline: float) -> dict[str, Any]:
        for _ in range(14):
            if time.monotonic() >= deadline:
                break
            try:
                row = active()
            except _WindowUnavailable as exc:
                if exc.public_code not in {"no_foreground", "foreground_changed"}:
                    break
            else:
                seen = _identity(row)
                if seen == target:
                    inputs.sleep(self.context, 0.05)
                    try:
                        confirmed = active()
                        stable = (_identity(confirmed) == target and confirmed.get("visible")
                                  and not confirmed.get("minimized"))
                    except _WindowUnavailable:
                        stable = False
                    if not stable:
                        raise FrameRefusal("focus_lost_again")
                    if time.monotonic() >= deadline:
                        break
                    return row
                if seen != before:
                    break
            inputs.sleep(self.context, 0.05)
        raise FrameRefusal("focus_not_confirmed")

    def run(self, hwnd: int, token: str | None, request: FocusRequest,
            ordinary: Callable[[Callable[[], None]], ToolResultEnvelope],
            *, active: Callable[[], dict[str, Any]], windows: Callable[..., list[dict[str, Any]]]) -> ToolResultEnvelope:
        manager = inputs.lease(self.context)
        target = (hwnd, request.pid, request.process.casefold(), request.title)
        verify_prior = request.prior_input == "possibly_sent"
        data: dict[str, Any] = {"original_input_replayed": False, "verify_prior_result": verify_prior,
                                "fresh_observe_required": True, "focus_step": request.step}
        authorized = False
        owned: _Pending | None = None
        completed_preview = False

        def reply(status: str, error: str | None = None) -> ToolResultEnvelope:
            if authorized and (error or status == "preview_required"):
                if "routing" not in data:
                    data.update(focus_diagnostic(self.context.backends["windows"], hwnd, error or status))
            if status == "preview_required":
                data["next_step"] = (
                    "Request recovery preview with this ticket, or select the exact target through Windows. "
                    "Take a fresh observe before input. Do not retry the original input."
                )
            return ToolResultEnvelope(tool=_TOOL, status="unavailable" if error else "ok", text="",
                                      data={**data, "focus_recovery": status}, error=error)

        def guard(*, idle: bool = True) -> None:
            check_cancelled()
            manager.check_expiry()
            if not manager.validate(token=token)["ok"] or manager.target() != target[:2]:
                raise FrameRefusal("control_lease_required")
            if manager.recovery_pending():
                raise FrameRefusal("recovery_pending")
            if any(inputs.registry(self.context).snapshot()["counts"].values()):
                raise FrameRefusal("held_input")
            if idle and not self.context.backends.get("focus_desktop_idle", desktop_idle)():
                raise FrameRefusal("desktop_busy")
            inputs.check_input_security(self.context)
            manager.check_expiry()
            check_cancelled()

        events = self.context.backends.get("foreground_events")
        journal = getattr(events, "journal", None)

        def check_target() -> None:
            row = next((row for row in windows(visible_only=False, limit=512) if _identity(row) == target), None)
            if row is not None and row.get("minimized"):
                raise FrameRefusal("window_minimized")
            if row is None or not row.get("visible"):
                raise FrameRefusal("target_mismatch")

        def deadline_for(*limits: float) -> float:
            sampled = time.monotonic()
            validation = manager.validate(token=token)
            if not validation["ok"]:
                raise FrameRefusal("control_lease_required")
            deadline = min(sampled + validation["lease"]["expires_at"] - validation["now"], *limits)
            if deadline <= time.monotonic():
                raise FrameRefusal("focus_budget_expired")
            return deadline

        try:
            if not self.context.check_policy(_TOOL, {"hwnd": hwnd}):
                raise FrameRefusal("policy_denied")
            if not token or not manager.validate(token=token)["ok"]:
                raise FrameRefusal("control_lease_required")
            if hwnd <= 0 or hwnd == 0xFFFF or manager.target() != target[:2]:
                raise FrameRefusal("target_mismatch")
            authorized = True
            generation = manager.active_generation()
            assert generation is not None
            state = self.pending
            if state is not None and (state.expires <= time.monotonic() or state.lease_generation != generation):
                self.close()
                state = None
            if request.step != "start":
                if (state is None or request.ticket != state.ticket or state.target != target
                        or state.verify_prior != verify_prior):
                    raise FrameRefusal("focus_ticket_unavailable")
                owned = state
                if request.step == "select":
                    self.pending = None
            elif request.ticket is not None or request.image_ref is not None or request.visual_confirmed:
                raise FrameRefusal("invalid_focus_options")
            check_target()
            foreground = _identity(active())
            guard(idle=False)
            if foreground == target:
                self.close()
                manager.invalidate_frames()
                return reply("already_active")
            if request.step == "start":
                if state is not None:
                    raise FrameRefusal("focus_recovery_in_progress")
                guard()

                def gate() -> None:
                    check_target()
                    guard()
                    if _identity(active()) != foreground:
                        raise FrameRefusal("foreground_changed")
                    manager.check_expiry()
                    check_cancelled()

                with journal.attempt(target[:2], "native") if journal else nullcontext() as attempt:
                    result = ordinary(gate)
                    guard(idle=False)
                    observed = _identity(active())
                    if attempt is not None and observed == target and result.error is None:
                        attempt.verified = True
                if observed == target:
                    manager.invalidate_frames()
                    return reply("activated")
                if observed != foreground:
                    raise FrameRefusal("foreground_changed")
                if result.error != "foreground_request_refused":
                    return reply("not_confirmed", result.error or "focus_not_confirmed")
                if "routing" in result.data:
                    data["routing"] = result.data["routing"]
                self.pending = _Pending(secrets.token_hex(16), generation, target, foreground,
                                        verify_prior, time.monotonic() + _TTL)
                data.update(ticket=self.pending.ticket, expires_in_ms=_TTL * 1000)
                return reply("preview_required")

            assert state is not None
            guard()
            if request.step == "preview":
                if request.image_ref is not None or request.visual_confirmed or state.dialog is not None:
                    raise FrameRefusal("invalid_focus_options")
                now_deadline = deadline_for(state.expires)
                factory = self.context.backends.get("focus_preview_factory", FocusPreview)
                state.dialog = factory(target, now_deadline, lambda: (
                    manager.operation_generation() == generation and manager.remaining_ms() > 0
                ))
                row = self._foreground_preview(state, active, guard, now_deadline, data)
                if _identity(row) == target:
                    guard(idle=False)
                    self._wait_foreground(active, target, target, now_deadline)
                    manager.invalidate_frames()
                    return reply("already_active")
                box, proxy = state.dialog.region, state.dialog.window
                assert box is not None and proxy is not None
                state.screen = CaptureRegion(row["rect"]["left"] + box.left, row["rect"]["top"] + box.top,
                                             box.width, box.height)
                state.topology = self.context.backends["display_topology"].snapshot().generation
                data.update(ticket=state.ticket, preview_hwnd=proxy[0], region=box.model_dump())
                completed_preview = True
                return reply("verify_preview")

            if (state.dialog is None or state.dialog.window != foreground or state.dialog.region is None
                    or not request.visual_confirmed or state.scope_image is None or request.image_ref != state.scope_image
                    or time.monotonic() >= state.image_expires):
                raise FrameRefusal("visual_confirmation_required")
            if not all(self.context.check_policy(name, {}) for name in ("observe", "screenshot")):
                raise FrameRefusal("policy_denied")
            check = FrameTarget(self.context.backends, lambda r: _capture_frame(self.context, region=r.as_monitor()))
            region = state.dialog.region
            current = check.observe(foreground[0], region, actionable=False, visible_regions=(tile_bounds(region),))
            if current.region != state.screen or current.window.generation != state.topology:
                raise FrameRefusal("focus_preview_changed")
            check_target()
            guard()
            if _identity(active()) != foreground:
                raise FrameRefusal("focus_preview_changed")
            deadline = deadline_for(state.expires, state.image_expires)
            manager.invalidate_frames()
            check_cancelled()
            with journal.attempt(target[:2], "confirmed_preview") if journal else nullcontext() as attempt:
                state.dialog.select(deadline)
                data["preview_selection_requested"] = True
                self._wait_foreground(active, target, foreground, deadline)
                if attempt is not None:
                    attempt.verified = True
            manager.check_expiry()
            manager.invalidate_frames()
            return reply("restored")
        except FrameRefusal as exc:
            return reply("not_confirmed", str(exc))
        except ControlLeaseExpiredError:
            return reply("not_confirmed", "control_lease_expired")
        except _WindowUnavailable as exc:
            return reply("not_confirmed", exc.public_code)
        except InputSecurityError as exc:
            return reply("not_confirmed", exc.status.lower())
        except Exception:
            return reply("not_confirmed", "focus_recovery_unavailable")
        finally:
            if owned is not None and not completed_preview:
                if self.pending is owned:
                    self.pending = None
                if owned.dialog is not None:
                    owned.dialog.close()


def recovery_state(context: ToolContext) -> FocusRecovery:
    if "_focus_recovery" not in context.backends:
        context.backends["_focus_recovery"] = FocusRecovery(context)
    return context.backends["_focus_recovery"]
