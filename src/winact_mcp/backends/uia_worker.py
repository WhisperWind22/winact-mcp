"""Bounded, MTA-owned UI Automation tree snapshots.

All COM objects remain on one worker thread.  Callers receive only copied,
structural dictionaries so a UIA provider cannot leak text, patterns, or COM
proxies across the backend boundary.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from dataclasses import asdict, dataclass
import ctypes
import importlib
import json
import queue
import subprocess
import sys
import threading
import time
import unicodedata
from typing import Any, Final


MAX_PENDING_REQUESTS: Final = 8
MAX_DEPTH: Final = 10
MAX_NODES: Final = 500
MAX_STARTUP_SECONDS: Final = 2.0
MAX_TRAVERSAL_SECONDS: Final = 6.0
MAX_CLASS_NAME_LENGTH: Final = 128
_TRUNCATION_REASONS: Final = frozenset({"depth_limit", "node_limit", "deadline"})
_CUI_AUTOMATION_CLSID: Final = "{FF48DBA4-60EF-4201-AA87-54103EEF594E}"
_COMTYPES_IMPORT_LOCK = threading.Lock()
_PROPERTY_IDS: Final = (30003, 30012, 30020, 30002, 30001, 30010, 30022, 30008)
_CONTROL_TYPES: Final = {
    50000: "button", 50001: "calendar", 50002: "checkbox", 50003: "combobox",
    50004: "edit", 50005: "hyperlink", 50006: "image", 50007: "list_item",
    50008: "list", 50009: "menu", 50010: "menu_bar", 50011: "menu_item",
    50012: "progress_bar", 50013: "radio_button", 50014: "scroll_bar",
    50015: "slider", 50016: "spinner", 50017: "status_bar", 50018: "tab",
    50019: "tab_item", 50020: "text", 50021: "toolbar", 50022: "tooltip",
    50023: "tree", 50024: "tree_item", 50025: "custom", 50026: "group",
    50027: "thumb", 50028: "data_grid", 50029: "data_item", 50030: "document",
    50031: "split_button", 50032: "window", 50033: "pane", 50034: "header",
    50035: "header_item", 50036: "table", 50037: "title_bar", 50038: "separator",
}


@dataclass(frozen=True, slots=True)
class UiaSnapshotRequest:
    """Data-only request consumed by the dedicated MTA worker."""

    target_handle: int
    depth: int
    deadline: float


@dataclass(frozen=True, slots=True)
class UiaSnapshotResult:
    """Copied UIA tree or a stable unavailable result."""

    available: bool
    code: str | None
    trees: tuple[dict[str, Any], ...] = ()


class UiaSnapshotUnavailableError(RuntimeError):
    """Expected UIA failure with an outward-safe, stable code."""

    def __init__(self, code: str) -> None:
        self.public_code = code
        super().__init__(code)


_WORKER_MODE: Final = "--uia-snapshot-worker"
_PROCESS_TIMEOUT: Final = MAX_STARTUP_SECONDS + MAX_TRAVERSAL_SECONDS + 4.0


class UiaSnapshotProcess:
    """Run each structural snapshot in a disposable process with a hard timeout."""

    def __init__(self) -> None:
        self._slot = threading.Lock()

    def snapshot(self, *, target_handle: int, depth: int) -> UiaSnapshotResult:
        if not self._slot.acquire(blocking=False):
            return UiaSnapshotResult(False, "uia_queue_saturated")
        try:
            return self._snapshot(target_handle, depth)
        finally:
            self._slot.release()

    @staticmethod
    def _snapshot(target_handle: int, depth: int) -> UiaSnapshotResult:
        entry = [sys.executable]
        if not getattr(sys, "frozen", False):
            entry.extend(("-I", "-m", "winact_mcp"))
        try:
            result = subprocess.run(
                [*entry, _WORKER_MODE, str(target_handle), str(depth)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                timeout=_PROCESS_TIMEOUT,
                check=True,
            )
            payload = json.loads(result.stdout)
            return UiaSnapshotResult(
                payload["available"], payload["code"], tuple(payload["trees"])
            )
        except subprocess.TimeoutExpired:
            return UiaSnapshotResult(False, "uia_deadline")
        except (OSError, subprocess.CalledProcessError, ValueError, KeyError, TypeError):
            return UiaSnapshotResult(False, "uia_unavailable")


def run_snapshot_child(arguments: list[str]) -> int:
    if sys.platform != "win32" or len(arguments) != 2:
        return 2
    try:
        handle, depth = map(int, arguments)
    except ValueError:
        return 2
    if not 0 < handle < 2 ** (ctypes.sizeof(ctypes.c_void_p) * 8):
        return 2
    worker = UiaSnapshotWorker()
    try:
        result = worker.snapshot(target_handle=handle, depth=depth)
    finally:
        worker.close()
    print(json.dumps(asdict(result)))
    return 0


class _ComUiaAdapter:
    """Small COM adapter kept entirely behind the worker-thread boundary."""

    def __init__(self, automation: Any) -> None:
        self._automation = automation
        self._walker = automation.CreateTreeWalker(automation.CreateTrueCondition())
        self._cache_request = automation.CreateCacheRequest()
        for property_id in _PROPERTY_IDS:
            self._cache_request.AddProperty(property_id)

    def element_from_handle(self, handle: int) -> Any:
        return self._automation.ElementFromHandleBuildCache(
            ctypes.c_void_p(handle), self._cache_request
        )

    def children(self, element: Any) -> Iterator[Any]:
        child = self._walker.GetFirstChildElementBuildCache(element, self._cache_request)
        while _has_com_value(child):
            yield child
            child = self._walker.GetNextSiblingElementBuildCache(
                child, self._cache_request
            )

    def has_children(self, element: Any) -> bool:
        return _has_com_value(
            self._walker.GetFirstChildElementBuildCache(element, self._cache_request)
        )

    def property(self, element: Any, name: str) -> Any:
        names = {
            "control_type": "CachedControlType",
            "class_name": "CachedClassName",
            "native_window_handle": "CachedNativeWindowHandle",
            "process_id": "CachedProcessId",
            "bounding_rect": "CachedBoundingRectangle",
            "is_enabled": "CachedIsEnabled",
            "is_offscreen": "CachedIsOffscreen",
            "has_keyboard_focus": "CachedHasKeyboardFocus",
        }
        return getattr(element, names[name])

    @staticmethod
    def release(value: Any) -> None:
        # comtypes pointers own their reference counts. Dropping the final
        # Python reference on this worker thread releases the COM interface;
        # calling Release() manually would make the pointer release twice.
        del value

    def close(self) -> None:
        self._cache_request = None
        self._walker = None
        self._automation = None


def _co_initialize() -> None:
    windll = getattr(ctypes, "windll")
    result = int(windll.ole32.CoInitializeEx(None, 0))
    if result not in (0, 1):
        raise OSError(f"uia_com_initialize_failed:0x{result & 0xFFFFFFFF:08X}")


def _co_uninitialize() -> None:
    getattr(ctypes, "windll").ole32.CoUninitialize()


def _has_com_value(value: Any) -> bool:
    if value is None:
        return False
    try:
        return bool(value)
    except Exception:
        return True


def _load_comtypes_client() -> Any:
    """Import comtypes without changing the worker's MTA ownership."""
    with _COMTYPES_IMPORT_LOCK:
        first_import = "comtypes" not in sys.modules
        missing = object()
        previous_flags = getattr(sys, "coinit_flags", missing)
        if first_import:
            setattr(sys, "coinit_flags", 0)
        try:
            client = importlib.import_module("comtypes.client")
        finally:
            if first_import:
                if previous_flags is missing:
                    delattr(sys, "coinit_flags")
                else:
                    setattr(sys, "coinit_flags", previous_flags)

        if first_import:
            # comtypes initializes COM once as a side effect of its first
            # import. Balance that reference so the worker's explicit
            # CoInitializeEx/CoUninitialize pair remains the sole owner.
            comtypes_module = sys.modules.get("comtypes")
            co_uninitialize = getattr(comtypes_module, "CoUninitialize", None)
            if callable(co_uninitialize):
                co_uninitialize()
        return client


def _create_com_automation() -> tuple[Any, Any]:
    client = _load_comtypes_client()
    type_library = importlib.import_module("winact_mcp._generated.uiautomation")
    automation = client.CreateObject(
        _CUI_AUTOMATION_CLSID,
        interface=type_library.IUIAutomation,
    )
    return automation, type_library


def _create_com_uia_adapter() -> _ComUiaAdapter:
    automation, _ = _create_com_automation()
    return _ComUiaAdapter(automation)


class UiaSnapshotWorker:
    """One lazily started MTA worker for bounded copied UIA snapshots."""

    def __init__(
        self,
        *,
        automation_factory: Callable[[], Any] = _create_com_uia_adapter,
        co_initialize: Callable[[], None] = _co_initialize,
        co_uninitialize: Callable[[], None] = _co_uninitialize,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._automation_factory = automation_factory
        self._co_initialize = co_initialize
        self._co_uninitialize = co_uninitialize
        self._monotonic = monotonic
        self._requests: queue.Queue[Any] = queue.Queue(maxsize=MAX_PENDING_REQUESTS)
        self._thread: threading.Thread | None = None
        self._thread_lock = threading.Lock()
        self._startup_ready = threading.Event()
        self._startup_failed = False
        self._closed = False
        # This is intentionally only reducible in tests; requests are always
        # clamped to the public hard maximum below.
        self.max_nodes = MAX_NODES

    @property
    def request_capacity(self) -> int:
        return MAX_PENDING_REQUESTS

    def snapshot(self, *, target_handle: int, depth: int) -> UiaSnapshotResult:
        """Request one bounded snapshot without exposing worker-owned objects."""
        if self._closed:
            return UiaSnapshotResult(False, "uia_unavailable")
        self._ensure_started()
        if not self._startup_ready.wait(timeout=MAX_STARTUP_SECONDS):
            return UiaSnapshotResult(False, "uia_deadline")
        if self._startup_failed:
            return UiaSnapshotResult(False, "uia_unavailable")
        deadline = self._monotonic() + MAX_TRAVERSAL_SECONDS
        response: queue.Queue[UiaSnapshotResult] = queue.Queue(maxsize=1)
        request = UiaSnapshotRequest(
            target_handle=int(target_handle),
            depth=max(0, min(int(depth), MAX_DEPTH)),
            deadline=deadline,
        )
        try:
            self._requests.put_nowait((request, response))
        except queue.Full:
            return UiaSnapshotResult(False, "uia_queue_saturated")
        remaining = max(0.0, deadline - self._monotonic())
        try:
            return response.get(timeout=remaining)
        except queue.Empty:
            return UiaSnapshotResult(False, "uia_deadline")

    def close(self) -> None:
        """Stop the worker after its current request and release all COM state."""
        self._closed = True
        thread = self._thread
        if thread is None:
            return
        try:
            self._requests.put_nowait(None)
        except queue.Full:
            # A stalled COM call can leave the bounded queue full.  Do not let
            # shutdown wait for a sentinel slot; queued requests already have
            # deadlines and the daemon worker will observe closure when it can.
            pass
        thread.join(timeout=MAX_TRAVERSAL_SECONDS)

    def _ensure_started(self) -> None:
        with self._thread_lock:
            if self._thread is not None:
                return
            self._thread = threading.Thread(
                target=self._run,
                name="winact-mcp-uia-mta",
                daemon=True,
            )
            self._thread.start()

    def _run(self) -> None:
        adapter: Any | None = None
        initialized = False
        try:
            self._co_initialize()
            initialized = True
            adapter = self._automation_factory()
            self._startup_ready.set()
            while True:
                item = self._requests.get()
                if item is None:
                    return
                request, response = item
                try:
                    response.put_nowait(self._snapshot(adapter, request))
                except Exception:
                    response.put_nowait(UiaSnapshotResult(False, "uia_unavailable"))
        except Exception:
            if not self._startup_ready.is_set():
                self._startup_failed = True
                self._startup_ready.set()
            # Requests already queued before a COM failure are completed with
            # the same stable code; no raw COM/library diagnostics are retained.
            while True:
                try:
                    item = self._requests.get_nowait()
                except queue.Empty:
                    break
                if item is not None:
                    _, response = item
                    response.put_nowait(UiaSnapshotResult(False, "uia_unavailable"))
        finally:
            if adapter is not None:
                close = getattr(adapter, "close", None)
                if callable(close):
                    try:
                        close()
                    except Exception:
                        pass
            if initialized:
                try:
                    self._co_uninitialize()
                except Exception:
                    pass

    def _snapshot(self, adapter: Any, request: UiaSnapshotRequest) -> UiaSnapshotResult:
        if self._monotonic() >= request.deadline:
            return UiaSnapshotResult(False, "uia_deadline")
        selected = adapter.element_from_handle(request.target_handle)
        if not _has_com_value(selected):
            return UiaSnapshotResult(False, "uia_target_unavailable")
        node_count = [0]
        tree = self._copy_node(adapter, selected, request, 0, node_count)
        return UiaSnapshotResult(True, None, (tree,))

    def _copy_node(
        self,
        adapter: Any,
        element: Any,
        request: UiaSnapshotRequest,
        current_depth: int,
        node_count: list[int],
    ) -> dict[str, Any]:
        node_count[0] += 1
        try:
            node = self._copied_properties(adapter, element)
            reasons: list[str] = []
            copied_children: list[dict[str, Any]] = []
            if self._monotonic() >= request.deadline:
                reasons.append("deadline")
            elif current_depth >= request.depth:
                if adapter.has_children(element):
                    reasons.append("depth_limit")
            else:
                limit = min(max(1, int(self.max_nodes)), MAX_NODES)
                for child in adapter.children(element):
                    if self._monotonic() >= request.deadline:
                        self._release(adapter, child)
                        reasons.append("deadline")
                        break
                    if node_count[0] >= limit:
                        # Look ahead by one to distinguish truncation from an exact fit.
                        self._release(adapter, child)
                        reasons.append("node_limit")
                        break
                    copied_children.append(
                        self._copy_node(adapter, child, request, current_depth + 1, node_count)
                    )
                    if self._monotonic() >= request.deadline:
                        reasons.append("deadline")
                        break
            node["children"] = copied_children
            node["truncated"] = bool(reasons)
            node["truncation_reasons"] = [reason for reason in reasons if reason in _TRUNCATION_REASONS]
            return node
        finally:
            self._release(adapter, element)

    @staticmethod
    def _release(adapter: Any, element: Any) -> None:
        try:
            adapter.release(element)
        except Exception:
            pass

    @staticmethod
    def _copied_properties(adapter: Any, element: Any) -> dict[str, Any]:
        rect = UiaSnapshotWorker._bounding_rect(adapter.property(element, "bounding_rect"))
        return {
            "control_type": UiaSnapshotWorker._control_type(adapter.property(element, "control_type")),
            "class_name": UiaSnapshotWorker._class_name(adapter.property(element, "class_name")),
            "native_window_handle": UiaSnapshotWorker._integer(adapter.property(element, "native_window_handle")),
            "process_id": UiaSnapshotWorker._integer(adapter.property(element, "process_id")),
            "bounding_rect": rect,
            "is_enabled": bool(adapter.property(element, "is_enabled")),
            "is_offscreen": bool(adapter.property(element, "is_offscreen")),
            "has_keyboard_focus": bool(adapter.property(element, "has_keyboard_focus")),
        }

    @staticmethod
    def _control_type(value: Any) -> str:
        try:
            return _CONTROL_TYPES.get(int(value), "unknown")
        except (TypeError, ValueError):
            return "unknown"

    @staticmethod
    def _class_name(value: Any) -> str:
        text = unicodedata.normalize("NFKC", str(value or ""))
        return "".join(character for character in text if character.isprintable())[:MAX_CLASS_NAME_LENGTH]

    @staticmethod
    def _integer(value: Any) -> int:
        try:
            return int(value)
        except (TypeError, ValueError, OverflowError):
            return 0

    @staticmethod
    def _bounding_rect(value: Any) -> dict[str, int]:
        if isinstance(value, dict):
            left, top = value.get("left", 0), value.get("top", 0)
            width, height = value.get("width", 0), value.get("height", 0)
        elif isinstance(value, Iterable) and not isinstance(value, (str, bytes)):
            values = list(value)
            left, top, width, height = (values + [0, 0, 0, 0])[:4]
        else:
            left = getattr(value, "left", 0)
            top = getattr(value, "top", 0)
            if hasattr(value, "right") and hasattr(value, "bottom"):
                # COM's tagRECT carries edges, unlike tuple/dict dimensions.
                width = UiaSnapshotWorker._integer(value.right) - UiaSnapshotWorker._integer(left)
                height = UiaSnapshotWorker._integer(value.bottom) - UiaSnapshotWorker._integer(top)
            else:
                width = getattr(value, "width", 0)
                height = getattr(value, "height", 0)
        return {
            "left": UiaSnapshotWorker._integer(left),
            "top": UiaSnapshotWorker._integer(top),
            "width": max(0, UiaSnapshotWorker._integer(width)),
            "height": max(0, UiaSnapshotWorker._integer(height)),
        }


__all__ = [
    "MAX_CLASS_NAME_LENGTH",
    "MAX_DEPTH",
    "MAX_NODES",
    "MAX_PENDING_REQUESTS",
    "MAX_STARTUP_SECONDS",
    "MAX_TRAVERSAL_SECONDS",
    "UiaSnapshotRequest",
    "UiaSnapshotResult",
    "UiaSnapshotUnavailableError",
    "UiaSnapshotWorker",
]
