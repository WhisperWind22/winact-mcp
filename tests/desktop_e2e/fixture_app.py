"""Disposable, test-only Windows GUI fixture for desktop E2E evidence.

This module is deliberately kept under :mod:`tests`.  It is never imported by
the MCP runtime, registry, package entry points, or server configuration.  The
control server exposes only bounded facts about a known fixture window; it
never serializes window content, desktop pixels, clipboard data, identities,
paths, raw token information, or exception details.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import Enum
import hashlib
import hmac
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from queue import Empty, Queue
import secrets
from threading import Event, Lock, Thread
import tempfile
from typing import Any, TypeAlias
import re


FIXTURE_VERSION = "desktop-e2e-fixture/v1"
CONTROL_HEALTH = "/desktop-e2e-fixture/v1/health"
CONTROL_RESET = "/desktop-e2e-fixture/v1/reset"
CONTROL_OBSERVE = "/desktop-e2e-fixture/v1/observe"
CONTROL_FAULT = "/desktop-e2e-fixture/v1/fault"
_CONTROL_HOST = "127.0.0.1"
_FAULT_BUDGET = 4
_GUI_CALL_TIMEOUT_SECONDS = 2.0
_CLOSE_TIMEOUT_SECONDS = 2.0
_CONTROL_READ_TIMEOUT_SECONDS = 0.5
_MAX_CONTROL_BODY_BYTES = 16_384
_TEXT_HASH_RE = re.compile(r"[0-9a-f]{16}\Z")

SCENARIO_IDS = frozenset(
    {
        "transport-streamable-http-discovery",
        "transport-sse-discovery",
        "input-click",
        "input-generic-drag",
        "input-unicode-bmp",
        "input-unicode-supplementary",
        "uia-snapshot",
        "capture-explicit",
        "clipboard-lifecycle",
        "sidecar-timeout-reset",
        "coordinates-mixed-dpi-negative-origin",
        "topology-change-unavailable",
        "state-normal",
        "state-elevated",
        "state-locked",
        "state-rdp",
        "state-unavailable",
        "recovery-injected-failure",
    }
)


class FixtureFault(str, Enum):
    """Fixed fault classes accepted by the test control protocol."""

    PARTIAL_INPUT = "partial_input"
    OBSERVATION_FAILURE = "observation_failure"
    SIDECAR_TIMEOUT_RESET = "sidecar_timeout_reset"
    TOPOLOGY_CHANGE = "topology_change"


@dataclass(frozen=True, slots=True)
class FixtureObservation:
    """Strictly bounded facts from the fixture's known generic controls."""

    foreground: str
    target_integrity: str
    text_length: int
    text_hash: str
    toggle: str
    target: str
    coordinate: str
    uia: str
    capture: str
    topology: str

    def to_dict(self) -> dict[str, str | int]:
        return {
            "foreground": self.foreground,
            "target_integrity": self.target_integrity,
            "text_length": self.text_length,
            "text_hash": self.text_hash,
            "toggle": self.toggle,
            "target": self.target,
            "coordinate": self.coordinate,
            "uia": self.uia,
            "capture": self.capture,
            "topology": self.topology,
        }


GuiCallback: TypeAlias = Callable[[], dict[str, str | int] | None]
IntegrityProbe: TypeAlias = Callable[[], int]


@dataclass(slots=True)
class _GuiRequest:
    callback: GuiCallback
    completed: Event = field(default_factory=Event)
    result: dict[str, str | int] | None = None
    failed: bool = False


def _is_loopback_host(value: str) -> bool:
    return value == _CONTROL_HOST


def safe_integrity_class(raw_rid: int | None) -> str:
    """Map transient Windows token data to the only persisted-safe classes."""
    if not isinstance(raw_rid, int):
        raise ValueError("fixture_integrity_unavailable")
    if raw_rid >= 0x3000:
        return "elevated"
    if raw_rid >= 0x2000:
        return "normal"
    raise ValueError("fixture_integrity_unavailable")


def _current_process_integrity_rid() -> int:
    """Read the local process token's mandatory-integrity RID on Windows only."""
    import ctypes
    from ctypes import wintypes

    if not hasattr(ctypes, "windll"):
        raise ValueError("fixture_integrity_unavailable")

    class SidAndAttributes(ctypes.Structure):
        _fields_ = [("Sid", wintypes.LPVOID), ("Attributes", wintypes.DWORD)]

    class TokenMandatoryLabel(ctypes.Structure):
        _fields_ = [("Label", SidAndAttributes)]

    token_query = 0x0008
    token_integrity_level = 25
    handle = wintypes.HANDLE()
    kernel32 = ctypes.windll.kernel32
    advapi32 = ctypes.windll.advapi32
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    advapi32.OpenProcessToken.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    ]
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.GetTokenInformation.restype = wintypes.BOOL
    advapi32.GetSidSubAuthorityCount.argtypes = [wintypes.LPVOID]
    advapi32.GetSidSubAuthorityCount.restype = ctypes.POINTER(ctypes.c_ubyte)
    advapi32.GetSidSubAuthority.argtypes = [wintypes.LPVOID, wintypes.DWORD]
    advapi32.GetSidSubAuthority.restype = ctypes.POINTER(wintypes.DWORD)
    process = kernel32.GetCurrentProcess()
    if not advapi32.OpenProcessToken(process, token_query, ctypes.byref(handle)):
        raise ValueError("fixture_integrity_unavailable")
    try:
        needed = wintypes.DWORD()
        advapi32.GetTokenInformation(
            handle, token_integrity_level, None, 0, ctypes.byref(needed)
        )
        if needed.value <= 0:
            raise ValueError("fixture_integrity_unavailable")
        buffer = ctypes.create_string_buffer(needed.value)
        if not advapi32.GetTokenInformation(
            handle,
            token_integrity_level,
            buffer,
            needed.value,
            ctypes.byref(needed),
        ):
            raise ValueError("fixture_integrity_unavailable")
        label = ctypes.cast(buffer, ctypes.POINTER(TokenMandatoryLabel)).contents
        subauthority_count = advapi32.GetSidSubAuthorityCount(label.Label.Sid)
        if not subauthority_count or subauthority_count.contents.value == 0:
            raise ValueError("fixture_integrity_unavailable")
        index = subauthority_count.contents.value - 1
        subauthority = advapi32.GetSidSubAuthority(label.Label.Sid, index)
        if not subauthority:
            raise ValueError("fixture_integrity_unavailable")
        return int(subauthority.contents.value)
    finally:
        kernel32.CloseHandle(handle)


@dataclass(slots=True)
class DesktopFixtureApp:
    """A serial Windows Tk fixture with a closed, facts-only state boundary."""

    fixture_token: str
    platform_name: str
    working_directory: Path
    _integrity_probe: IntegrityProbe = field(
        default=_current_process_integrity_rid, repr=False
    )
    _control_server: FixtureControlServer | None = field(default=None, init=False, repr=False)
    _gui_requests: Queue[_GuiRequest] = field(default_factory=Queue, init=False, repr=False)
    _gui_ready: Event = field(default_factory=Event, init=False, repr=False)
    _gui_stop: Event = field(default_factory=Event, init=False, repr=False)
    _gui_thread: Thread | None = field(default=None, init=False, repr=False)
    _gui_actions: dict[str, GuiCallback] = field(default_factory=dict, init=False, repr=False)
    _gui_running: bool = field(default=False, init=False, repr=False)
    _gui_failed: bool = field(default=False, init=False, repr=False)
    _window_handle: int | None = field(default=None, init=False, repr=False)
    _fault: FixtureFault | None = field(default=None, init=False, repr=False)
    _fault_budget_remaining: int = field(default=_FAULT_BUDGET, init=False, repr=False)
    _lock: Lock = field(default_factory=Lock, init=False, repr=False)

    def __init__(
        self,
        *,
        fixture_token: str,
        platform_name: str,
        working_directory: Path,
        integrity_probe: IntegrityProbe | None = None,
    ) -> None:
        token = str(fixture_token)
        if len(token) < 16:
            raise ValueError("fixture_token_required")
        temporary_root = Path(tempfile.gettempdir()).resolve()
        resolved_working_directory = Path(working_directory).resolve()
        if not resolved_working_directory.is_relative_to(temporary_root):
            raise ValueError("fixture_working_directory_must_be_temporary")
        self.fixture_token = token
        self.platform_name = str(platform_name)
        self.working_directory = resolved_working_directory
        self._integrity_probe = integrity_probe or _current_process_integrity_rid
        self._control_server = None
        self._gui_requests = Queue()
        self._gui_ready = Event()
        self._gui_stop = Event()
        self._gui_thread = None
        self._gui_actions = {}
        self._gui_running = False
        self._gui_failed = False
        self._window_handle = None
        self._fault = None
        self._fault_budget_remaining = _FAULT_BUDGET
        self._lock = Lock()

    @property
    def is_windows(self) -> bool:
        return self.platform_name.casefold() in {"windows", "nt"}

    @property
    def delivery_attested(self) -> bool:
        return self.is_windows and self._known_window_is_foreground()

    @property
    def observed_target_integrity(self) -> str:
        if not self.is_windows:
            return "unavailable"
        try:
            return safe_integrity_class(self._integrity_probe())
        except (OSError, ValueError):
            return "unavailable"

    def health(self) -> dict[str, object]:
        if not self.is_windows:
            return {"version": FIXTURE_VERSION, "ready": "unavailable", "capabilities": []}
        ready = "ready" if self.start() else "unavailable"
        capabilities = (
            ["fault", "observe", "reset"]
            if ready == "ready" and self.observed_target_integrity != "unavailable"
            else []
        )
        return {"version": FIXTURE_VERSION, "ready": ready, "capabilities": capabilities}

    def assert_profile(
        self, requested_profile: str, *, operator_approved: bool = False
    ) -> dict[str, str]:
        """Expose only the assertion result, never a resolver-owned terminal pair."""
        observed = self.observed_target_integrity
        if observed == "unavailable":
            match = "unavailable"
        elif (
            requested_profile == "normal"
            and hmac.compare_digest(requested_profile, observed)
        ):
            match = "matches"
        elif (
            requested_profile == "elevated"
            and operator_approved is True
            and hmac.compare_digest(requested_profile, observed)
        ):
            match = "matches"
        else:
            match = "mismatch"
        return {"target_integrity": observed, "profile_match": match}

    def start(self) -> bool:
        """Start a known real Tk window on the interactive Windows desktop."""
        if not self.is_windows:
            return False
        with self._lock:
            if self._gui_running:
                return True
            if self._gui_failed:
                return False
            self.working_directory.mkdir(parents=True, exist_ok=True)
            self._gui_thread = Thread(target=self._run_gui, daemon=True)
            self._gui_thread.start()
        self._gui_ready.wait(timeout=_GUI_CALL_TIMEOUT_SECONDS)
        return self._gui_running and not self._gui_failed

    def reset(self, scenario: str) -> dict[str, object]:
        self._validate_scenario(scenario)
        with self._lock:
            self._fault = None
            self._fault_budget_remaining = _FAULT_BUDGET
        reset_class = "unavailable"
        if self.start():
            reset_class = "completed" if self._run_gui_reset() else "unavailable"
        return {
            "version": FIXTURE_VERSION,
            "scenario": scenario,
            "reset": reset_class,
            "cleanup": {"fixture_state": reset_class, "fault_budget_remaining": self._fault_budget_remaining},
        }

    def observe(self, scenario: str) -> FixtureObservation:
        self._validate_scenario(scenario)
        if not self.start():
            return self._unavailable_observation()
        with self._lock:
            fault = self._fault
        if fault is FixtureFault.OBSERVATION_FAILURE:
            return self._unavailable_observation()
        snapshot = self._run_gui_snapshot()
        if snapshot is None:
            return self._unavailable_observation()
        if fault is FixtureFault.TOPOLOGY_CHANGE:
            snapshot["topology"] = "changed"
        if fault is FixtureFault.PARTIAL_INPUT:
            snapshot["target"] = "partial"
        if fault is FixtureFault.SIDECAR_TIMEOUT_RESET:
            snapshot["capture"] = "reset_required"
        snapshot["foreground"] = (
            "fixture" if self._known_window_is_foreground() else "not_fixture"
        )
        snapshot["target_integrity"] = self.observed_target_integrity
        return FixtureObservation(
            foreground=str(snapshot["foreground"]),
            target_integrity=str(snapshot["target_integrity"]),
            text_length=int(snapshot["text_length"]),
            text_hash=str(snapshot["text_hash"]),
            toggle=str(snapshot["toggle"]),
            target=str(snapshot["target"]),
            coordinate=str(snapshot["coordinate"]),
            uia=str(snapshot["uia"]),
            capture=str(snapshot["capture"]),
            topology=str(snapshot["topology"]),
        )

    def inject_fault(self, scenario: str, fault: str) -> dict[str, object]:
        self._validate_scenario(scenario)
        try:
            selected = FixtureFault(fault)
        except ValueError as exc:
            raise ValueError("fixture_unknown_fault") from exc
        with self._lock:
            if self._fault_budget_remaining <= 0:
                raise ValueError("fixture_fault_budget_exhausted")
            self._fault = selected
            self._fault_budget_remaining -= 1
            remaining = self._fault_budget_remaining
        return {
            "version": FIXTURE_VERSION,
            "scenario": scenario,
            "fault": "accepted",
            "cleanup": {"fixture_state": "bounded", "fault_budget_remaining": remaining},
        }

    def control_observation(self, scenario: str) -> dict[str, object]:
        observation = self.observe(scenario)
        return {
            "version": FIXTURE_VERSION,
            "scenario": scenario,
            "attestation": "verified" if self.delivery_attested else "unavailable",
            "observation": observation.to_dict(),
            "cleanup": {
                "fixture_state": "completed" if self._gui_running else "unavailable",
                "fault_budget_remaining": self._fault_budget_remaining,
            },
        }

    def close(self) -> None:
        """Bound teardown of the loopback control server and GUI thread."""
        if self._control_server is not None:
            self._control_server.close()
            self._control_server = None
        self._gui_stop.set()
        thread = self._gui_thread
        if thread is not None:
            thread.join(timeout=_CLOSE_TIMEOUT_SECONDS)
            if thread.is_alive():
                raise RuntimeError("fixture_gui_termination_incomplete")
        self._gui_running = False
        self._window_handle = None

    def _validate_scenario(self, scenario: str) -> None:
        if not isinstance(scenario, str) or scenario not in SCENARIO_IDS:
            raise ValueError("fixture_unknown_scenario")

    @staticmethod
    def _unavailable_observation() -> FixtureObservation:
        return FixtureObservation(
            foreground="unavailable",
            target_integrity="unavailable",
            text_length=0,
            text_hash="empty",
            toggle="unavailable",
            target="unavailable",
            coordinate="unavailable",
            uia="unavailable",
            capture="unavailable",
            topology="unavailable",
        )

    def _run_gui(self) -> None:
        root: Any | None = None
        try:
            import tkinter as tk
            from tkinter import ttk

            root = tk.Tk()
            root.title("Desktop E2E Fixture")
            root.geometry("640x420+0+0")
            root.resizable(False, False)

            def activate() -> None:
                root.deiconify()
                root.lift()
                root.focus_force()
                root.update_idletasks()
                root.update()

            activate()
            text = tk.StringVar(value="")
            toggled = tk.BooleanVar(value=False)
            selected_target = tk.StringVar(value="primary")
            topology_changed = tk.BooleanVar(value=False)
            frame = ttk.Frame(root, padding=12)
            frame.grid(sticky="nsew")
            ttk.Label(frame, text="Input").grid(row=0, column=0, sticky="w")
            entry = ttk.Entry(frame, textvariable=text, width=36)
            entry.grid(row=0, column=1, sticky="ew")
            ttk.Checkbutton(frame, text="Toggle", variable=toggled).grid(
                row=1, column=0, sticky="w"
            )
            ttk.Button(
                frame, text="Target", command=lambda: selected_target.set("primary")
            ).grid(row=1, column=1, sticky="w")
            listbox = tk.Listbox(frame, height=3, exportselection=False)
            for label in ("one", "two", "three"):
                listbox.insert(tk.END, label)
            listbox.selection_set(0)
            listbox.grid(row=2, column=0, sticky="w")
            tree = ttk.Treeview(frame, columns=("state",), show="headings", height=3)
            tree.heading("state", text="State")
            tree.insert("", "end", values=("ready",))
            tree.grid(row=2, column=1, sticky="ew")
            grid_frame = ttk.Frame(frame)
            grid_frame.grid(row=3, column=0, columnspan=2, pady=8, sticky="w")
            for row in range(3):
                for column in range(3):
                    ttk.Button(grid_frame, text=f"{row},{column}").grid(
                        row=row, column=column, padx=1, pady=1
                    )
            ttk.Button(
                frame,
                text="Topology prompt",
                command=lambda: topology_changed.set(True),
            ).grid(row=4, column=0, sticky="w")
            ttk.Label(frame, text="Clipboard target").grid(row=4, column=1, sticky="w")
            interaction = tk.Canvas(
                root,
                width=224,
                height=224,
                background="#f3f4f6",
                highlightthickness=1,
            )
            interaction.place(x=24, y=24)
            drag_origin: list[tuple[int, int] | None] = [None]

            def paint_interaction_idle() -> None:
                interaction.configure(background="#f3f4f6")
                interaction.delete("all")
                interaction.create_text(112, 112, text="Input target")

            def interaction_press(event: Any) -> None:
                drag_origin[0] = (int(event.x), int(event.y))

            def interaction_release(event: Any) -> None:
                origin = drag_origin[0]
                drag_origin[0] = None
                if origin is None:
                    return
                moved = abs(int(event.x) - origin[0]) + abs(int(event.y) - origin[1])
                if moved >= 16:
                    selected_target.set("dragged")
                    interaction.create_oval(
                        int(event.x) - 12,
                        int(event.y) - 12,
                        int(event.x) + 12,
                        int(event.y) + 12,
                        fill="#2563eb",
                    )
                else:
                    toggled.set(True)
                    interaction.configure(background="#bbf7d0")
                    interaction.delete("all")
                    interaction.create_text(112, 112, text="Clicked")

            interaction.bind("<ButtonPress-1>", interaction_press)
            interaction.bind("<ButtonRelease-1>", interaction_release)
            paint_interaction_idle()

            def focus_entry() -> None:
                entry.focus_force()
                root.update_idletasks()
                root.update()

            focus_entry()
            self._window_handle = int(root.winfo_id())
            self._gui_running = True

            def reset() -> dict[str, str | int]:
                text.set("")
                toggled.set(False)
                selected_target.set("primary")
                topology_changed.set(False)
                drag_origin[0] = None
                paint_interaction_idle()
                listbox.selection_clear(0, tk.END)
                listbox.selection_set(0)
                activate()
                focus_entry()
                return {"reset": "completed"}

            def snapshot() -> dict[str, str | int]:
                # Text is reduced inside the GUI thread before it can cross the boundary.
                text_value = text.get()
                text_digest = hashlib.sha256(text_value.encode("utf-8")).hexdigest()[:16]
                return {
                    "text_length": len(text_value),
                    "text_hash": "empty" if not text_value else text_digest,
                    "toggle": "on" if toggled.get() else "off",
                    "target": "primary" if selected_target.get() == "primary" else "other",
                    "coordinate": "grid",
                    "uia": "structural",
                    "capture": "dimensions",
                    "topology": "changed" if topology_changed.get() else "stable",
                }

            self._gui_actions = {"reset": reset, "snapshot": snapshot}
            # ``start()`` may return as soon as this event is set.  Publish
            # readiness only after every control action is callable.
            self._gui_ready.set()

            while not self._gui_stop.is_set():
                try:
                    request = self._gui_requests.get(timeout=0.03)
                except Empty:
                    root.update_idletasks()
                    root.update()
                    continue
                try:
                    request.result = request.callback()
                except Exception:  # GUI failures never cross the facts-only boundary.
                    request.failed = True
                finally:
                    request.completed.set()
                root.update_idletasks()
                root.update()
            root.destroy()
        except Exception:  # A desktop/GUI failure is an unavailable fixture fact.
            self._gui_failed = True
            self._gui_running = False
            self._gui_ready.set()
            if root is not None:
                try:
                    root.destroy()
                except Exception:
                    pass
        finally:
            self._gui_running = False
            self._gui_actions = {}
            self._window_handle = None

    def _run_gui_reset(self) -> bool:
        return self._call_gui_action("reset") is not None

    def _run_gui_snapshot(self) -> dict[str, str | int] | None:
        return self._call_gui_action("snapshot")

    def _call_gui_action(self, action: str) -> dict[str, str | int] | None:
        callback = self._gui_actions.get(action)
        return self._call_gui(callback) if callback is not None else None

    def _call_gui(self, callback: GuiCallback) -> dict[str, str | int] | None:
        if not self._gui_running:
            return None
        request = _GuiRequest(callback=callback)
        self._gui_requests.put(request)
        if not request.completed.wait(timeout=_GUI_CALL_TIMEOUT_SECONDS) or request.failed:
            return None
        return request.result

    def _known_window_is_foreground(self) -> bool:
        if not self.is_windows or self._window_handle is None:
            return False
        try:
            import ctypes

            windows_api = getattr(ctypes, "windll", None)
            if windows_api is None:
                return False
            foreground = int(windows_api.user32.GetForegroundWindow())
            get_ancestor = windows_api.user32.GetAncestor
            fixture_root = int(get_ancestor(self._window_handle, 2)) or self._window_handle
            foreground_root = int(get_ancestor(foreground, 2)) or foreground
            return fixture_root == foreground_root
        except (AttributeError, OSError):
            return False


class FixtureControlServer:
    """Loopback-only HTTP control facade for one disposable fixture run."""

    def __init__(self, fixture: DesktopFixtureApp) -> None:
        self._fixture = fixture
        self._server: ThreadingHTTPServer | None = None
        self._thread: Thread | None = None

    def handle_control(
        self,
        *,
        method: str,
        path: str,
        peer_host: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, object]:
        if not _is_loopback_host(peer_host):
            raise ValueError("fixture_peer_not_loopback")
        if method == "GET" and path == CONTROL_HEALTH and payload is None:
            return self._fixture.health()
        if method != "POST" or not isinstance(payload, dict):
            raise ValueError("fixture_unknown_route")
        expected_keys = {"version", "token", "scenario"}
        if path == CONTROL_FAULT:
            expected_keys.add("fault")
        if path not in {CONTROL_RESET, CONTROL_OBSERVE, CONTROL_FAULT}:
            raise ValueError("fixture_unknown_route")
        if set(payload) != expected_keys:
            raise ValueError("fixture_request_keys_invalid")
        token = payload.get("token")
        if not isinstance(token, str) or not hmac.compare_digest(
            token, self._fixture.fixture_token
        ):
            raise ValueError("fixture_token_or_version_invalid")
        if payload.get("version") != FIXTURE_VERSION:
            raise ValueError("fixture_token_or_version_invalid")
        scenario = payload.get("scenario")
        if not isinstance(scenario, str):
            raise ValueError("fixture_unknown_scenario")
        if path == CONTROL_RESET:
            return self._fixture.reset(scenario)
        if path == CONTROL_OBSERVE:
            return self._fixture.control_observation(scenario)
        fault = payload.get("fault")
        if not isinstance(fault, str):
            raise ValueError("fixture_unknown_fault")
        return self._fixture.inject_fault(scenario, fault)

    def start(self, *, host: str = _CONTROL_HOST, port: int = 0) -> str:
        if not _is_loopback_host(host):
            raise ValueError("fixture_control_must_be_loopback")
        if self._server is not None:
            return self.url
        control = self

        class BoundedThreadingHTTPServer(ThreadingHTTPServer):
            daemon_threads = True
            block_on_close = False

        class Handler(BaseHTTPRequestHandler):
            def setup(self) -> None:
                super().setup()
                self.connection.settimeout(_CONTROL_READ_TIMEOUT_SECONDS)

            def do_GET(self) -> None:  # noqa: N802
                self._respond(None)

            def do_POST(self) -> None:  # noqa: N802
                try:
                    content_length = self.headers.get("content-length")
                    if (
                        content_length is None
                        or not content_length.isascii()
                        or not content_length.isdecimal()
                    ):
                        raise ValueError("fixture_content_length_invalid")
                    size = int(content_length)
                    if size > _MAX_CONTROL_BODY_BYTES:
                        raise ValueError("fixture_content_length_invalid")
                    encoded = self.rfile.read(size)
                    if len(encoded) != size:
                        raise ValueError("fixture_content_length_invalid")
                    payload = json.loads(encoded.decode("utf-8"))
                except (OSError, UnicodeDecodeError, ValueError, json.JSONDecodeError):
                    self._safe_error(400)
                    return
                self._respond(payload)

            def _safe_error(self, status: int) -> None:
                try:
                    self.send_error(status)
                except OSError:
                    return

            def _respond(self, payload: dict[str, Any] | None) -> None:
                try:
                    body = control.handle_control(
                        method=self.command,
                        path=self.path,
                        peer_host=self.client_address[0],
                        payload=payload,
                    )
                except ValueError:
                    self._safe_error(403)
                    return
                encoded = json.dumps(body, separators=(",", ":")).encode("utf-8")
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def log_message(self, _format: str, *args: object) -> None:
                del args

        self._server = BoundedThreadingHTTPServer((host, int(port)), Handler)
        self._thread = Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self.url

    @property
    def url(self) -> str:
        if self._server is None:
            raise ValueError("fixture_control_not_started")
        host, port = self._server.server_address[:2]
        host_text = host.decode("ascii") if isinstance(host, bytes) else str(host)
        return f"http://{host_text}:{port}"

    def close(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            thread = self._thread
            thread.join(timeout=_CLOSE_TIMEOUT_SECONDS)
            self._thread = None
            if thread.is_alive():
                raise RuntimeError("fixture_control_termination_incomplete")


def validate_fixture_response(response: Mapping[str, object]) -> None:
    """Reject response mappings that exceed the fixture's facts-only protocol."""
    if not isinstance(response, Mapping):
        raise ValueError("fixture_response_type_invalid")
    response_keys = set(response)
    if response_keys == {"version", "ready", "capabilities"}:
        _validate_health_response(response)
        return
    if response_keys == {"version", "scenario", "reset", "cleanup"}:
        _validate_reset_response(response)
        return
    if response_keys == {
        "version",
        "scenario",
        "attestation",
        "observation",
        "cleanup",
    }:
        _validate_observe_response(response)
        return
    if response_keys == {"version", "scenario", "fault", "cleanup"}:
        _validate_fault_response(response)
        return
    raise ValueError("fixture_response_keys_invalid")


def _validate_health_response(response: Mapping[str, object]) -> None:
    if response.get("version") != FIXTURE_VERSION:
        raise ValueError("fixture_response_version_invalid")
    if response.get("ready") not in {"ready", "unavailable"}:
        raise ValueError("fixture_response_ready_invalid")
    capabilities = response.get("capabilities")
    if (
        not isinstance(capabilities, list)
        or any(item not in {"fault", "observe", "reset"} for item in capabilities)
        or len(set(capabilities)) != len(capabilities)
    ):
        raise ValueError("fixture_response_capabilities_invalid")


def _validate_reset_response(response: Mapping[str, object]) -> None:
    _validate_version_and_scenario(response)
    if response.get("reset") not in {"completed", "unavailable"}:
        raise ValueError("fixture_response_reset_invalid")
    _validate_cleanup(response.get("cleanup"), {"completed", "unavailable"})


def _validate_observe_response(response: Mapping[str, object]) -> None:
    _validate_version_and_scenario(response)
    if response.get("attestation") not in {"verified", "unavailable"}:
        raise ValueError("fixture_response_attestation_invalid")
    observation = response.get("observation")
    if not isinstance(observation, Mapping) or set(observation) != set(
        FixtureObservation.__dataclass_fields__
    ):
        raise ValueError("fixture_response_observation_invalid")
    _validate_observation_facts(observation)
    _validate_cleanup(response.get("cleanup"), {"completed", "unavailable"})


def _validate_fault_response(response: Mapping[str, object]) -> None:
    _validate_version_and_scenario(response)
    if response.get("fault") != "accepted":
        raise ValueError("fixture_response_fault_invalid")
    _validate_cleanup(response.get("cleanup"), {"bounded"})


def _validate_version_and_scenario(response: Mapping[str, object]) -> None:
    if response.get("version") != FIXTURE_VERSION:
        raise ValueError("fixture_response_version_invalid")
    scenario = response.get("scenario")
    if not isinstance(scenario, str) or scenario not in SCENARIO_IDS:
        raise ValueError("fixture_response_scenario_invalid")


def _validate_cleanup(value: object, allowed_states: set[str]) -> None:
    if not isinstance(value, Mapping) or set(value) != {
        "fixture_state",
        "fault_budget_remaining",
    }:
        raise ValueError("fixture_response_cleanup_invalid")
    if value.get("fixture_state") not in allowed_states:
        raise ValueError("fixture_response_cleanup_invalid")
    remaining = value.get("fault_budget_remaining")
    if (
        not isinstance(remaining, int)
        or isinstance(remaining, bool)
        or not 0 <= remaining <= _FAULT_BUDGET
    ):
        raise ValueError("fixture_response_cleanup_invalid")


def _validate_observation_facts(observation: Mapping[str, object]) -> None:
    allowed = {
        "foreground": {"fixture", "not_fixture", "unavailable"},
        "target_integrity": {"normal", "elevated", "unavailable"},
        "toggle": {"on", "off", "unavailable"},
        "target": {"primary", "other", "partial", "unavailable"},
        "coordinate": {"grid", "unavailable"},
        "uia": {"structural", "unavailable"},
        "capture": {"dimensions", "reset_required", "unavailable"},
        "topology": {"stable", "changed", "unavailable"},
    }
    for key, values in allowed.items():
        if observation.get(key) not in values:
            raise ValueError("fixture_response_observation_invalid")
    text_length = observation.get("text_length")
    if (
        not isinstance(text_length, int)
        or isinstance(text_length, bool)
        or not 0 <= text_length <= 1_000_000
    ):
        raise ValueError("fixture_response_observation_invalid")
    text_hash = observation.get("text_hash")
    if text_hash != "empty" and (
        not isinstance(text_hash, str) or _TEXT_HASH_RE.fullmatch(text_hash) is None
    ):
        raise ValueError("fixture_response_observation_invalid")


def launch_fixture(
    *,
    working_directory: Path,
    platform_name: str,
    host: str = _CONTROL_HOST,
    port: int = 0,
    fixture_token: str | None = None,
    integrity_probe: IntegrityProbe | None = None,
) -> tuple[DesktopFixtureApp, FixtureControlServer]:
    """Create one fresh token-protected fixture/control-server lifecycle."""
    fixture = DesktopFixtureApp(
        fixture_token=fixture_token or secrets.token_urlsafe(32),
        platform_name=platform_name,
        working_directory=working_directory,
        integrity_probe=integrity_probe,
    )
    control = FixtureControlServer(fixture)
    fixture._control_server = control
    control.start(host=host, port=port)
    return fixture, control
