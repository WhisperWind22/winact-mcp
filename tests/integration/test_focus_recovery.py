"""Public focus recovery with a deterministic foreground and exact shell tile."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import AsyncExitStack
from threading import Event
from types import SimpleNamespace

import numpy as np
import pytest
from mcp import ClientSession
from mcp.client.sse import sse_client
from mcp.client.streamable_http import streamable_http_client

from tests.integration.test_checked_tools import Desktop, rect, run
from winact_mcp.backends.win32 import ForegroundRequestRefused, _WindowUnavailable
from winact_mcp import deployment
from winact_mcp.core.operation_cancel import OperationCancellation, operation_cancelled
from winact_mcp.desktop_dispatch import DesktopDispatch
from winact_mcp.server import AppConfig
from winact_mcp.state.frames import FrameRefusal
from winact_mcp.tools import focus, windows


class FocusDesktop(Desktop):
    tool_profile = "poe2"

    def __init__(self):
        super().__init__()
        self.lease.release(token=self.token)
        self.game = self.window | {"title": "Path of Exile 2", "rect": rect(-40, 0, 160, 100)}
        self.chrome = self.game | {"hwnd": 21, "process_id": 61, "process": "chrome.exe", "title": "Chrome"}
        self.shell = self.game | {"hwnd": 30, "process_id": 62, "process": "explorer.exe", "title": "Task View",
                                  "class_name": "Windows.UI.Core.CoreWindow"}
        self.proxy = self.game | {"hwnd": 40, "process_id": 63, "process": "winact.exe", "title": "WinAct focus fake"}
        self.window = self.chrome
        self.rows = [self.game, self.chrome, self.shell, self.proxy]
        self.pixels = np.zeros((100, 160, 3), dtype=np.uint8)
        self.idle = True
        self.native_accept = False
        self.native = []
        self.invoked = []
        self.mode = "normal"
        self.tile = {"runtime_id": [1, 62, 3], "rect": [0, 16, 80, 80]}
        self.closed_previews = 0
        self.preview_deadline = None
        self.temporary_no_foreground = False
        self.extra_backends = {"focus_desktop_idle": lambda: self.idle, "focus_task_tile": self.query,
                               "focus_open_task_view": self.open_shell, "focus_preview_factory": self.make_preview,
                               "focus_select_taskbar_proxy": self.select_taskbar_proxy}
        self.sleep_after = False

    def list_windows(self, **kwargs):
        return self.rows

    def regions_unoccluded(self, hwnd, regions):
        return self.obstruction is None or not any(
            r.left <= self.obstruction[0] < r.left + r.width and r.top <= self.obstruction[1] < r.top + r.height
            for r in regions
        )

    def window_state(self, hwnd):
        return {"hwnd": hwnd, "exists": True, "visible": True, "minimized": False,
                "maximized": False, "foreground": self.window["hwnd"] == hwnd}

    def window_op(self, hwnd, **kwargs):
        self.native.append(hwnd)
        if not self.native_accept:
            raise ForegroundRequestRefused("foreground_request_refused")
        self.window = self.game
        return self.window_state(hwnd)

    def open_shell(self, foreground, deadline):
        assert foreground == focus._identity(self.chrome)
        self.window = self.shell

    def select_taskbar_proxy(self, foreground, proxy, deadline):
        assert foreground == focus._identity(self.chrome) and proxy == focus._identity(self.proxy)
        if self.mode == "taskbar":
            self.window = self.proxy
        else:
            raise FrameRefusal("selection_uncertain" if self.mode == "taskbar_uncertain"
                               else "taskbar_button_unavailable")

    def make_preview(self, target, deadline, live):
        assert target == focus._identity(self.game) and live()
        return SimpleNamespace(window=focus._identity(self.proxy), region=focus.Rectangle(left=40, top=16, width=80, height=64),
                               close=self.close_preview, select=self.select_game)

    def close_preview(self):
        self.closed_previews += 1

    def active_window(self):
        if self.temporary_no_foreground:
            self.temporary_no_foreground = False
            raise _WindowUnavailable("no_foreground")
        return super().active_window()

    def select_game(self, deadline):
        self.preview_deadline = deadline
        self.invoked.append((40, 63))
        if self.mode == "timeout":
            raise FrameRefusal("focus_selection_uncertain")
        self.window = self.game
        self.temporary_no_foreground = self.mode == "transition"
        self.sleep_after = True

    def query(self, shell, target, expected=None, *, deadline=None):
        assert shell == (30, 62) and target == focus._identity(self.proxy)
        if expected is not None:
            assert deadline is not None and expected == self.tile
            self.window = self.proxy
        return self.tile

    def sleep(self, seconds):
        self.now += seconds
        if self.sleep_after and self.mode == "lost_again":
            self.window = self.chrome

    async def assign(self, call):
        queued, _ = await call("control_lease_acquire", enqueue=True, target_hwnd=10, target_pid=51)
        acquired, _ = await call("control_lease_acquire", claim_token=queued["data"]["queue"]["token"])
        self.token = acquired["data"]["lease"]["token"]

    async def request(self, call, step, **options):
        params = {"step": step, "pid": 51, "process": "PathOfExile.exe", "title": "Path of Exile 2",
                  "prior_input": "possibly_sent", **options}
        result, blocks = await call("window_activate", hwnd=10, control_lease_token=self.token, recovery=params)
        assert not blocks and result["data"]["original_input_replayed"] is False
        assert result["data"]["verify_prior_result"] and result["data"]["fresh_observe_required"]
        return result

    async def preview(self, call):
        started = await self.request(call, "start")
        assert started["data"]["focus_recovery"] == "preview_required"
        ticket = started["data"]["ticket"]
        preview = await self.request(call, "preview", ticket=ticket)
        assert preview["data"]["focus_recovery"] == "verify_preview", preview
        result, blocks = await call("observe", hwnd=preview["data"]["preview_hwnd"],
                                    region=preview["data"]["region"], capture_mode="overview")
        assert result["status"] == "ok" and len(blocks) == 1 and blocks[0].type == "image", result
        return ticket, result["data"]["image_ref"]


@pytest.mark.parametrize("uncertain", [False, True])
def test_taskbar_selects_only_proxy_and_does_not_repeat_uncertain_invoke(uncertain):
    desktop = FocusDesktop()
    desktop.mode = "taskbar_uncertain" if uncertain else "taskbar"

    async def scenario(_, call):
        await desktop.assign(call)
        start = await desktop.request(call, "start")
        preview = await desktop.request(call, "preview", ticket=start["data"]["ticket"])
        assert preview["data"]["preview_route"] == "taskbar_button"
        if uncertain:
            assert preview["error"] == "selection_uncertain"
            assert desktop.window == desktop.chrome and not desktop.invoked and desktop.closed_previews == 1
            return
        assert preview["data"]["focus_recovery"] == "verify_preview" and desktop.window == desktop.proxy
        observed, blocks = await call("observe", hwnd=preview["data"]["preview_hwnd"],
                                      region=preview["data"]["region"], capture_mode="overview")
        assert len(blocks) == 1 and blocks[0].type == "image"
        result = await desktop.request(call, "select", ticket=start["data"]["ticket"],
                                       image_ref=observed["data"]["image_ref"], visual_confirmed=True)
        assert result["data"]["focus_recovery"] == "restored" and desktop.window == desktop.game
        assert desktop.invoked == [(40, 63)]

    run(desktop, scenario, "poe2")


@pytest.mark.parametrize("mode", ["already_active", "native", "desktop_busy", "held", "wrong_target"])
def test_native_focus_only_attempted_after_bound_identity_and_idle(mode):
    desktop = FocusDesktop()

    async def scenario(_, call):
        await desktop.assign(call)
        if mode == "already_active":
            desktop.window = desktop.game
            desktop.idle = False
        elif mode == "native":
            desktop.native_accept = True
        elif mode == "desktop_busy":
            desktop.idle = False
        elif mode == "held":
            # Use the registry of the actual app via its injected context.
            desktop.app_context.backends["input_registry"].key_down("a", "test")
        elif mode == "wrong_target":
            desktop.game["title"] = "A different window"
        result = await desktop.request(call, "start")
        if mode in {"already_active", "native"}:
            assert result["data"]["focus_recovery"] == ("already_active" if mode == "already_active" else "activated")
        else:
            assert result["error"] == {"held": "held_input", "wrong_target": "target_mismatch"}.get(mode, mode)
        assert desktop.native == ([10] if mode == "native" else []) and not desktop.events

    original = desktop.context
    desktop.context = lambda: desktop.app_context
    desktop.app_context = original()
    run(desktop, scenario, "poe2")


@pytest.mark.parametrize("arrives", [False, True])
def test_hidden_foreground_can_refuse_shell_open_or_yield_to_the_exact_target(arrives):
    desktop = FocusDesktop()
    desktop.chrome.update(process="pythonw.exe", title="Loot overlay", class_name="TkTopLevel", visible=False)
    shell_calls = []
    desktop.extra_backends["focus_open_task_view"] = lambda identity, deadline: shell_calls.append(identity)

    def wait(seconds):
        desktop.now += seconds
        if arrives and desktop.now >= 0.1:
            desktop.window = desktop.game

    desktop.sleep = wait

    async def scenario(_, call):
        await desktop.assign(call)
        first = await desktop.request(call, "start")
        result = await desktop.request(call, "preview", ticket=first["data"]["ticket"])
        if arrives:
            assert result["data"]["focus_recovery"] == "already_active"
            assert "preview_hwnd" not in result["data"]
        else:
            assert result["error"] == "task_view_unavailable"
            assert "Check active_window" in result["data"]["next_step"]
            assert desktop.window is desktop.chrome
        assert shell_calls == [focus._identity(desktop.chrome)]
        assert desktop.closed_previews == 1 and not desktop.invoked and desktop.native == [10]
        assert not desktop.events

    run(desktop, scenario, "poe2")


@pytest.mark.parametrize("fault,error", [
    ("none", None), ("transition", None), ("bad_ref", "visual_confirmation_required"),
    ("geometry", "focus_preview_changed"),
    ("shell_changed", "visual_confirmation_required"), ("target_changed", "target_mismatch"), ("idle", "desktop_busy"),
    ("same_pid_new_hwnd", "target_mismatch"), ("minimized", "window_minimized"),
    ("obscured", "occluded"),
    ("lost_again", "focus_lost_again"), ("timeout", "focus_selection_uncertain"), ("expired", "focus_ticket_unavailable"),
])
def test_shell_continuation_is_visual_bound_and_consumed_on_every_select(fault, error, monkeypatch):
    desktop = FocusDesktop()
    clock = SimpleNamespace(offset=0, monotonic=lambda: __import__("time").monotonic() + clock.offset)
    monkeypatch.setattr(focus, "time", clock)

    async def scenario(observe, call):
        await desktop.assign(call)
        ticket, image = await desktop.preview(call)
        if fault == "bad_ref":
            image = "image:" + "0" * 32
        elif fault == "geometry":
            desktop.proxy["rect"] = desktop.proxy["rect"] | {"left": -38}
        elif fault == "obscured":
            desktop.obstruction = (79, 44)  # Between the old sparse checks.
        elif fault == "shell_changed":
            desktop.window = desktop.chrome
        elif fault == "target_changed":
            desktop.game["title"] = "Replaced"
        elif fault == "same_pid_new_hwnd":
            desktop.game["hwnd"] = 12
        elif fault == "minimized":
            desktop.game["minimized"] = True
        elif fault == "idle":
            desktop.idle = False
        elif fault == "expired":
            clock.offset = 46
        elif fault in {"lost_again", "timeout"}:
            desktop.mode = fault
        args = dict(ticket=ticket, image_ref=image, visual_confirmed=True)
        result = await desktop.request(call, "select", **args)
        if error is None:
            assert result["data"]["focus_recovery"] == "restored", result
            active, _ = await call("active_window")
            assert active["data"]["window"]["hwnd"] == 10
            assert (await observe())["process_id"] == 51
        else:
            assert result["error"] == error, result
            assert result["data"]["focus_step"] == "select"
            if fault == "minimized":
                assert "Restore" in result["data"]["next_step"]
        retry = await desktop.request(call, "select", **args)
        assert retry["error"] == "focus_ticket_unavailable" and desktop.native == [10]
        assert len(desktop.invoked) == (1 if fault in {"none", "transition", "lost_again", "timeout"} else 0)
        assert desktop.closed_previews == 1
        assert not desktop.events

    run(desktop, scenario, "poe2")


def test_recovery_preview_does_not_reuse_an_identical_ordinary_overview():
    desktop = FocusDesktop()

    async def scenario(_, call):
        await desktop.assign(call)
        desktop.window = desktop.proxy
        args = dict(hwnd=40, region=rect(40, 16, 80, 64), capture_mode="overview")
        first, blocks = await call("observe", **args)
        assert len(blocks) == 1
        desktop.window = desktop.chrome
        ticket, ref = await desktop.preview(call)
        assert ref != first["data"]["image_ref"]
        selected = await desktop.request(call, "select", ticket=ticket, image_ref=ref, visual_confirmed=True)
        assert selected["data"]["focus_recovery"] == "restored" and len(desktop.invoked) == 1

    run(desktop, scenario, "poe2")


def test_obscured_preview_does_not_send_pixels_or_enable_selection():
    desktop = FocusDesktop()

    async def scenario(_, call):
        await desktop.assign(call)
        started = await desktop.request(call, "start")
        ticket = started["data"]["ticket"]
        preview = await desktop.request(call, "preview", ticket=ticket)
        desktop.obstruction = (79, 44)
        result, blocks = await call("observe", hwnd=40, region=preview["data"]["region"], capture_mode="overview")
        assert result["error"] == "occluded" and not blocks
        refused = await desktop.request(call, "select", ticket=ticket,
                                        image_ref="image:" + "0" * 32, visual_confirmed=True)
        assert refused["error"] == "focus_ticket_unavailable" and not desktop.invoked

    run(desktop, scenario, "poe2")


@pytest.mark.parametrize("limiter", ["lease", "ticket", "frame"])
def test_select_preserves_the_earliest_expiry(limiter):
    desktop = FocusDesktop()
    context = desktop.context()
    desk_lease = desktop.lease
    desk_lease.release(token=desktop.token)
    current = focus.time.monotonic()
    queued = desk_lease.enqueue(owner="test", ttl_ms=1500 if limiter == "lease" else 20000,
                                target=(10, 51), queue_ttl_ms=30000)
    granted = desk_lease.claim_request(queued["queue"]["token"], lambda *_: True, lambda: True)["lease"]
    desktop.token = granted["token"]
    owner = granted["input_owner"]
    state = focus._Pending("f" * 32, owner, focus._identity(desktop.game), focus._identity(desktop.chrome),
                           True, current + (1.5 if limiter == "ticket" else 10))
    manager = focus.recovery_state(context)
    manager.pending = state
    state.dialog = desktop.make_preview(state.target, state.expires, lambda: True)
    state.topology = context.backends["display_topology"].snapshot().generation
    state.screen = focus.CaptureRegion(0, 16, 80, 64)
    state.scope_image = "image:" + "f" * 32
    state.image_expires = current + (1.5 if limiter == "frame" else 10)
    desktop.window = desktop.proxy
    request = focus.FocusRequest(step="select", pid=51, process="PathOfExile.exe", title="Path of Exile 2",
                                 prior_input="possibly_sent", ticket=state.ticket,
                                 image_ref=state.scope_image, visual_confirmed=True)
    try:
        result = windows.window_activate(context, 10, desktop.token, request)
        assert result.data["focus_recovery"] == "restored"
        assert desktop.preview_deadline == pytest.approx(current + 1.5, abs=.03, rel=0)
    finally:
        desk_lease.close()


@pytest.mark.parametrize("changed", ["origin", "display"])
def test_shifted_preview_is_rejected_before_an_image_or_image_ref(changed):
    desktop = FocusDesktop()

    async def scenario(_, call):
        await desktop.assign(call)
        first = await desktop.request(call, "start")
        preview = await desktop.request(call, "preview", ticket=first["data"]["ticket"])
        wrong, blocks = await call("observe", hwnd=40)
        assert wrong["error"] == "focus_preview_requires_exact_png" and not blocks
        if changed == "origin":
            desktop.proxy["rect"] = desktop.proxy["rect"] | {"left": -38}
        else:
            desktop.dpi = 120
        result, blocks = await call("observe", hwnd=40, region=preview["data"]["region"], capture_mode="overview")
        assert result["error"] == "focus_preview_changed" and not blocks and "image_ref" not in result["data"]
        assert desktop.closed_previews == 1 and not desktop.invoked

    run(desktop, scenario, "poe2")


@pytest.mark.parametrize("transport", ["streamable-http", "sse"])
def test_single_listener_relays_stop_across_a_suspended_focus_select(monkeypatch, transport):
    desktop = FocusDesktop()
    context = desktop.context()
    entered = Event()
    servers = []
    original = deployment._Server

    def capture_server(*args, **kwargs):
        server = original(*args, **kwargs)
        servers.append(server)
        return server

    def blocked_select(deadline):
        cancel = operation_cancelled.get()
        assert isinstance(cancel, OperationCancellation)
        entered.set()
        assert cancel.wait(2)
        raise FrameRefusal("cancelled")

    desktop.select_game = blocked_select
    monkeypatch.setattr(deployment, "_Server", capture_server)

    async def clients():
        async with asyncio.timeout(5):
            while not servers or not servers[0].started:
                await asyncio.sleep(.01)
        port = servers[0].servers[0].sockets[0].getsockname()[1]
        connect = streamable_http_client if transport == "streamable-http" else sse_client
        endpoint = "mcp" if transport == "streamable-http" else "sse"
        async with AsyncExitStack() as stack:
            streams = [await stack.enter_async_context(connect(f"http://127.0.0.1:{port}/{endpoint}"))
                       for _ in range(2)]
            client, other = [await stack.enter_async_context(ClientSession(*s[:2])) for s in streams]
            await client.initialize()
            await other.initialize()

            async def call(tool, **args):
                result = await client.call_tool(tool, args)
                return result.structuredContent, result.content

            await desktop.assign(call)
            ticket, ref = await desktop.preview(call)
            pending = asyncio.create_task(desktop.request(call, "select", ticket=ticket,
                                                          image_ref=ref, visual_confirmed=True))
            assert await asyncio.to_thread(entered.wait, 2)
            stop = await other.call_tool("stop_all_input", {"release_common": False})
            assert stop.structuredContent["data"]["status"] == "released"
            assert (await pending)["error"] == "cancelled"
            assert desktop.closed_previews == 1 and not desktop.invoked

    async def scenario():
        server = asyncio.create_task(deployment.serve_single(context, AppConfig(port=0, transport=transport,
                                                                               tool_profile="poe2")))
        try:
            await asyncio.to_thread(lambda: asyncio.run(clients()))
        finally:
            server.cancel()
            await asyncio.gather(server, return_exceptions=True)

    asyncio.run(scenario())


@pytest.mark.parametrize("interrupt", ["cancel", "stop", "release"])
def test_interrupt_during_blocked_enum_prevents_native_activation(interrupt):
    desktop = FocusDesktop()
    context = desktop.context()
    queued = desktop.lease.enqueue(owner="test", ttl_ms=30000, target=(10, 51), queue_ttl_ms=5000)
    token = desktop.lease.claim_request(queued["queue"]["token"], lambda *_: True,
                                        lambda: True)["lease"]["token"]
    request = focus.FocusRequest(step="start", pid=51, process="PathOfExile.exe", title="Path of Exile 2",
                                 prior_input="not_sent")
    entered = Event()
    enumerated = 0

    def long_enum(**kwargs):
        nonlocal enumerated
        enumerated += 1
        if enumerated == 3:
            entered.set()
            cancellation = operation_cancelled.get()
            assert cancellation is not None and cancellation.wait(2)
        return desktop.rows

    desktop.list_windows = long_enum

    async def scenario():
        dispatch = DesktopDispatch(context)

        async def exercise():
            start = dispatch.wrap("window_activate", lambda: windows.window_activate(context, 10, token, request))
            pending = asyncio.create_task(start())
            try:
                assert await asyncio.to_thread(entered.wait, 2)
                if interrupt == "cancel":
                    pending.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await pending
                else:
                    from winact_mcp.tools import input as input_tools

                    if interrupt == "stop":
                        stop = dispatch.wrap("stop_all_input", lambda: input_tools.stop_all_input(context, release_common=False))
                        await stop()
                    else:
                        release = dispatch.wrap("control_lease_release", lambda **kw: input_tools.control_lease_release(context, **kw))
                        assert (await release(token=token)).data["status"] == "released"
                    assert (await pending).error == "cancelled"
                assert not desktop.native and not desktop.events
            finally:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)

        await asyncio.to_thread(lambda: asyncio.run(exercise()))

    try:
        asyncio.run(scenario())
    finally:
        desktop.lease.close()


def test_concurrent_start_cannot_repeat_native_activation():
    desktop = FocusDesktop()
    context = desktop.context()
    queued = desktop.lease.enqueue(owner="test", ttl_ms=30000, target=(10, 51), queue_ttl_ms=5000)
    claimed = desktop.lease.claim_request(queued["queue"]["token"], lambda *_: True, lambda: True)
    token = claimed["lease"]["token"]
    request = focus.FocusRequest(step="start", pid=51, process="PathOfExile.exe", title="Path of Exile 2",
                                 prior_input="not_sent")
    entered, other = Event(), Event()
    native = desktop.window_op

    def deliver(*args, **kwargs):
        entered.set()
        assert other.wait(2)
        return native(*args, **kwargs)

    desktop.window_op = deliver

    def second():
        other.set()
        return windows.window_activate(context, 10, token, request)

    try:
        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(windows.window_activate, context, 10, token, request)
            assert entered.wait(2)
            follow = pool.submit(second)
            assert first.result(timeout=2).data["focus_recovery"] == "preview_required"
            assert follow.result(timeout=2).error == "focus_recovery_in_progress"
        assert desktop.native == [10]
    finally:
        desktop.lease.close()
