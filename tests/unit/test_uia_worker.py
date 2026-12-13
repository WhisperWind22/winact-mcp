from __future__ import annotations

from dataclasses import dataclass, field
from types import ModuleType
import sys
import subprocess
from ctypes.wintypes import RECT
from typing import Any

import pytest
from types import SimpleNamespace

import winact_mcp.backends.uia_worker as uia_worker_module
from winact_mcp.backends.uia_worker import (
    _ComUiaAdapter,
    _CUI_AUTOMATION_CLSID,
    _create_com_uia_adapter,
    _load_comtypes_client,
    UiaSnapshotWorker,
    UiaSnapshotProcess,
)


def test_com_initialization_failure_keeps_hresult_and_fails_closed(monkeypatch):
    uninitialized = []
    ole32 = SimpleNamespace(
        CoInitializeEx=lambda _reserved, _flags: -2147417850,
        CoUninitialize=lambda: uninitialized.append(True),
    )
    monkeypatch.setattr(uia_worker_module.ctypes, "windll", SimpleNamespace(ole32=ole32), raising=False)
    with pytest.raises(OSError, match="uia_com_initialize_failed:0x80010106"):
        uia_worker_module._co_initialize()
    assert uninitialized == []


@dataclass
class FakeElement:
    handle: int
    properties: dict[str, Any]
    children: list["FakeElement"] = field(default_factory=list)


class FakeAdapter:
    def __init__(self, root_children: list[FakeElement]) -> None:
        self._elements = {element.handle: element for element in root_children}
        self.calls: list[str] = []
        self.released: list[int] = []

    def element_from_handle(self, handle: int) -> FakeElement | None:
        self.calls.append(f"element_from_handle:{handle}")
        return self._elements.get(handle)

    def children(self, element: FakeElement) -> list[FakeElement]:
        self.calls.append(f"children:{element.handle}")
        return list(element.children)

    def has_children(self, element: FakeElement) -> bool:
        self.calls.append(f"has_children:{element.handle}")
        return bool(element.children)

    def property(self, element: FakeElement, name: str) -> Any:
        self.calls.append(f"property:{element.handle}:{name}")
        return element.properties.get(name)

    def release(self, element: FakeElement) -> None:
        self.released.append(element.handle)

    def close(self) -> None:
        self.calls.append("close")


def _element(handle: int, *, children: list[FakeElement] | None = None, **overrides: Any) -> FakeElement:
    return FakeElement(
        handle=handle,
        children=children or [],
        properties={
            "control_type": 50000,
            "class_name": "\x00Dialog\n" + "x" * 140,
            "native_window_handle": handle,
            "process_id": 321,
            "bounding_rect": (-2.4, 3.9, 12.2, -6.1),
            "is_enabled": True,
            "is_offscreen": False,
            "has_keyboard_focus": False,
            # These sentinels must never be requested or leave the worker.
            "name": "PRIVATE_NAME_SENTINEL",
            "help_text": "PRIVATE_HELP_SENTINEL",
            "value": "PRIVATE_VALUE_SENTINEL",
            "provider_description": "PRIVATE_PROVIDER_SENTINEL",
            "arbitrary": {"secret": "PRIVATE_BAG_SENTINEL"},  # pragma: allowlist secret -- Synthetic private-field sentinel.
            **overrides,
        },
    )


def _worker(adapter: FakeAdapter, *, clock: Any = lambda: 0.0) -> tuple[UiaSnapshotWorker, list[str]]:
    events: list[str] = []
    worker = UiaSnapshotWorker(
        automation_factory=lambda: adapter,
        co_initialize=lambda: events.append("initialize"),
        co_uninitialize=lambda: events.append("uninitialize"),
        monotonic=clock,
    )
    return worker, events


def test_default_com_factory_uses_the_registered_cuiautomation_clsid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created: list[tuple[str, object]] = []
    uninitialized: list[bool] = []
    interface = object()

    class CacheRequest:
        def AddProperty(self, _property_id: int) -> None:
            pass

    class Automation:
        def CreateTrueCondition(self) -> object:
            return object()

        def CreateTreeWalker(self, _condition: object) -> object:
            return object()

        def CreateCacheRequest(self) -> CacheRequest:
            return CacheRequest()

    def create_object(class_id: str, *, interface: object) -> Automation:
        created.append((class_id, interface))
        return Automation()

    client = ModuleType("comtypes.client")
    client.CreateObject = create_object  # type: ignore[attr-defined]
    type_library = ModuleType("winact_mcp._generated.uiautomation")
    type_library.IUIAutomation = interface  # type: ignore[attr-defined]
    package = ModuleType("comtypes")
    package.client = client  # type: ignore[attr-defined]

    def co_uninitialize() -> None:
        uninitialized.append(True)

    package.CoUninitialize = co_uninitialize  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "comtypes", package)
    monkeypatch.setitem(sys.modules, "comtypes.client", client)
    monkeypatch.setitem(
        sys.modules,
        "winact_mcp._generated.uiautomation",
        type_library,
    )

    _create_com_uia_adapter()

    assert created == [(_CUI_AUTOMATION_CLSID, interface)]
    assert uninitialized == []


def test_com_adapter_never_manually_releases_comtypes_owned_pointers() -> None:
    released: list[bool] = []

    class Pointer:
        def Release(self) -> None:
            released.append(True)

    _ComUiaAdapter.release(Pointer())

    assert released == []


def test_com_adapter_resolves_the_requested_window_handle_directly() -> None:
    observed: list[int | None] = []
    cached_properties: list[int] = []
    element = object()

    class CacheRequest:
        def AddProperty(self, property_id: int) -> None:
            cached_properties.append(property_id)

    class Automation:
        def CreateTrueCondition(self) -> object:
            return object()

        def CreateTreeWalker(self, _condition: object) -> object:
            return object()

        def CreateCacheRequest(self) -> CacheRequest:
            return CacheRequest()

        def ElementFromHandleBuildCache(
            self, handle: object, _cache_request: CacheRequest
        ) -> object:
            observed.append(getattr(handle, "value", None))
            return element

    adapter = _ComUiaAdapter(Automation())

    assert adapter.element_from_handle(0x1234) is element
    assert observed == [0x1234]
    assert cached_properties == [30003, 30012, 30020, 30002, 30001, 30010, 30022, 30008]


def test_com_adapter_reports_provider_failure_instead_of_a_complete_partial_tree() -> None:
    first = object()

    class CacheRequest:
        def AddProperty(self, _property_id: int) -> None:
            pass

    class Walker:
        def GetFirstChildElementBuildCache(
            self, _element: object, _cache_request: CacheRequest
        ) -> object:
            return first

        def GetNextSiblingElementBuildCache(
            self, _element: object, _cache_request: CacheRequest
        ) -> object:
            raise RuntimeError(-2147467261, "Invalid pointer")

    class Automation:
        def CreateTrueCondition(self) -> object:
            return object()

        def CreateTreeWalker(self, _condition: object) -> Walker:
            return Walker()

        def CreateCacheRequest(self) -> CacheRequest:
            return CacheRequest()

    adapter = _ComUiaAdapter(Automation())

    with pytest.raises(RuntimeError, match="Invalid pointer"):
        list(adapter.children(object()))


def test_real_com_rectangle_uses_edges_with_nonzero_and_negative_origins() -> None:
    assert UiaSnapshotWorker._bounding_rect(RECT(100, 200, 450, 500)) == {
        "left": 100, "top": 200, "width": 350, "height": 300,
    }
    assert UiaSnapshotWorker._bounding_rect(RECT(-450, -200, -100, 100)) == {
        "left": -450, "top": -200, "width": 350, "height": 300,
    }


def test_com_adapter_rejects_typed_null_child_pointers() -> None:
    class NullPointer:
        def __bool__(self) -> bool:
            return False

    class CacheRequest:
        def AddProperty(self, _property_id: int) -> None:
            pass

    class Walker:
        def GetFirstChildElementBuildCache(
            self, _element: object, _cache_request: CacheRequest
        ) -> NullPointer:
            return NullPointer()

    class Automation:
        def CreateTrueCondition(self) -> object:
            return object()

        def CreateTreeWalker(self, _condition: object) -> Walker:
            return Walker()

        def CreateCacheRequest(self) -> CacheRequest:
            return CacheRequest()

    adapter = _ComUiaAdapter(Automation())

    assert list(adapter.children(object())) == []
    assert adapter.has_children(object()) is False


def test_first_comtypes_import_matches_mta_and_balances_automatic_initialization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed_flags: list[int] = []
    uninitialized: list[bool] = []
    client = ModuleType("comtypes.client")
    package = ModuleType("comtypes")
    package.client = client  # type: ignore[attr-defined]

    def co_uninitialize() -> None:
        uninitialized.append(True)

    package.CoUninitialize = co_uninitialize  # type: ignore[attr-defined]

    def import_module(name: str) -> ModuleType:
        assert name == "comtypes.client"
        observed_flags.append(getattr(sys, "coinit_flags"))
        sys.modules["comtypes"] = package
        sys.modules["comtypes.client"] = client
        return client

    monkeypatch.delitem(sys.modules, "comtypes", raising=False)
    monkeypatch.delitem(sys.modules, "comtypes.client", raising=False)
    monkeypatch.setattr(uia_worker_module.importlib, "import_module", import_module)
    monkeypatch.setattr(sys, "coinit_flags", 2, raising=False)

    loaded = _load_comtypes_client()

    assert loaded is client
    assert observed_flags == [0]
    assert uninitialized == [True]
    assert getattr(sys, "coinit_flags") == 2


def test_worker_owns_mta_lifecycle_selects_handle_directly_and_copies_only_allowlisted_properties() -> None:
    selected_child = _element(202)
    selected = _element(101, children=[selected_child])
    other = _element(303, children=[_element(404)])
    adapter = FakeAdapter([other, selected])
    worker, events = _worker(adapter)

    result = worker.snapshot(target_handle=101, depth=3)
    worker.close()

    assert result.available is True
    assert result.code is None
    assert events == ["initialize", "uninitialize"]
    assert adapter.calls[0] == "element_from_handle:101"
    assert "children:101" in adapter.calls
    assert "children:303" not in adapter.calls
    assert set(adapter.released) == {101, 202}
    assert adapter.calls[-1] == "close"

    node = result.trees[0]
    assert set(node) == {
        "control_type", "class_name", "native_window_handle", "process_id",
        "bounding_rect", "is_enabled", "is_offscreen", "has_keyboard_focus",
        "children", "truncated", "truncation_reasons",
    }
    assert node["control_type"] == "button"
    assert node["class_name"] == "Dialog" + "x" * 122
    assert len(node["class_name"]) == 128
    assert node["bounding_rect"] == {"left": -2, "top": 3, "width": 12, "height": 0}
    assert all(isinstance(value, int) for value in node["bounding_rect"].values())
    assert "PRIVATE" not in repr(result.trees)
    forbidden = {"name", "help_text", "value", "provider_description", "arbitrary"}
    assert not any(call.rsplit(":", 1)[-1] in forbidden for call in adapter.calls if call.startswith("property:"))


def test_worker_uses_stable_unavailable_codes_for_com_failure_and_saturated_queue() -> None:
    unavailable = UiaSnapshotWorker(
        automation_factory=lambda: (_ for _ in ()).throw(RuntimeError("private COM failure")),
        co_initialize=lambda: None,
        co_uninitialize=lambda: None,
    )
    failure = unavailable.snapshot(target_handle=1, depth=1)
    unavailable.close()
    assert (failure.available, failure.code, failure.trees) == (False, "uia_unavailable", ())

    worker, _ = _worker(FakeAdapter([_element(1)]))
    worker._thread = object()  # type: ignore[assignment]
    worker._startup_ready.set()  # type: ignore[attr-defined]
    assert worker.request_capacity == 8
    worker._requests.put_nowait(object())  # type: ignore[attr-defined]
    for _ in range(7):
        worker._requests.put_nowait(object())  # type: ignore[attr-defined]
    saturated = worker.snapshot(target_handle=1, depth=1)
    assert (saturated.available, saturated.code, saturated.trees) == (False, "uia_queue_saturated", ())


def test_worker_starts_traversal_deadline_after_lazy_com_startup() -> None:
    now = [0.0]
    adapter = FakeAdapter([_element(1)])

    def delayed_factory() -> FakeAdapter:
        now[0] = 10.0
        return adapter

    worker = UiaSnapshotWorker(
        automation_factory=delayed_factory,
        co_initialize=lambda: None,
        co_uninitialize=lambda: None,
        monotonic=lambda: now[0],
    )

    result = worker.snapshot(target_handle=1, depth=0)
    worker.close()

    assert result.available is True


def test_close_is_bounded_when_a_stalled_worker_has_saturated_its_queue() -> None:
    worker, _ = _worker(FakeAdapter([_element(1)]))

    class Thread:
        joined_with: float | None = None

        def join(self, timeout: float | None = None) -> None:
            self.joined_with = timeout

    thread = Thread()
    worker._thread = thread  # type: ignore[assignment]
    for _ in range(worker.request_capacity):
        worker._requests.put_nowait(object())  # type: ignore[attr-defined]

    worker.close()

    assert worker._closed is True  # type: ignore[attr-defined]
    assert thread.joined_with is not None


def test_worker_marks_depth_node_and_deadline_truncation_on_partial_copied_tree() -> None:
    deep = _element(1, children=[_element(2, children=[_element(3)])])
    adapter = FakeAdapter([deep])
    worker, _ = _worker(adapter)
    depth_result = worker.snapshot(target_handle=1, depth=1)
    worker.close()
    assert depth_result.trees[0]["children"][0]["truncated"] is True
    assert depth_result.trees[0]["children"][0]["truncation_reasons"] == ["depth_limit"]
    assert "has_children:2" in adapter.calls
    assert "children:2" not in adapter.calls

    wide = _element(1, children=[_element(2), _element(3)])
    node_worker, _ = _worker(FakeAdapter([wide]))
    node_worker.max_nodes = 2
    node_result = node_worker.snapshot(target_handle=1, depth=3)
    node_worker.close()
    assert node_result.trees[0]["truncated"] is True
    assert node_result.trees[0]["truncation_reasons"] == ["node_limit"]

    now = [0.0]

    class DeadlineAdapter(FakeAdapter):
        def children(self, element: FakeElement) -> list[FakeElement]:
            value = super().children(element)
            if element.handle == 1:
                now[0] = 7.0
            return value

    deadline_worker, _ = _worker(
        DeadlineAdapter([_element(1, children=[_element(2)])]), clock=lambda: now[0]
    )
    deadline_result = deadline_worker.snapshot(target_handle=1, depth=3)
    deadline_worker.close()
    assert deadline_result.trees[0]["truncated"] is True
    assert deadline_result.trees[0]["truncation_reasons"] == ["deadline"]


def test_snapshot_does_not_enumerate_siblings_past_the_node_budget() -> None:
    class WideAdapter(FakeAdapter):
        def children(self, element):
            if element.handle == 1:
                yield _element(2)
                yield _element(3)
                pytest.fail("queried another sibling after detecting truncation")

    adapter = WideAdapter([_element(1)])
    worker, _ = _worker(adapter)
    worker.max_nodes = 2
    try:
        result = worker.snapshot(target_handle=1, depth=3)
    finally:
        worker.close()

    assert result.available
    assert len(result.trees[0]["children"]) == 1
    assert result.trees[0]["truncation_reasons"] == ["node_limit"]
    assert sorted(adapter.released) == [1, 2, 3]


def test_snapshot_does_not_request_a_sibling_after_deadline() -> None:
    now = [0.0]

    class SlowChildAdapter(FakeAdapter):
        def children(self, element):
            if element.handle == 1:
                yield _element(2)
                pytest.fail("requested another sibling after the deadline")

        def property(self, element, name):
            if element.handle == 2:
                now[0] = uia_worker_module.MAX_TRAVERSAL_SECONDS
            return super().property(element, name)

    worker, _ = _worker(SlowChildAdapter([_element(1)]), clock=lambda: now[0])
    try:
        result = worker.snapshot(target_handle=1, depth=3)
    finally:
        worker.close()

    assert result.available
    assert result.trees[0]["truncation_reasons"] == ["deadline"]


def test_snapshot_process_recovers_after_a_hung_child(monkeypatch) -> None:
    run = subprocess.run
    commands = iter((
        "import time; time.sleep(30)",
        'print(\'{"available": true, "code": null, "trees": [{"children": []}]}\')',
    ))

    def run_child(_command, **kwargs):
        return run([sys.executable, "-I", "-c", next(commands)], **kwargs)

    monkeypatch.setattr(uia_worker_module.subprocess, "run", run_child)
    monkeypatch.setattr(uia_worker_module, "_PROCESS_TIMEOUT", 0.5)
    worker = UiaSnapshotProcess()
    assert worker.snapshot(target_handle=1, depth=1).code == "uia_deadline"
    monkeypatch.setattr(uia_worker_module, "_PROCESS_TIMEOUT", 5)
    result = worker.snapshot(target_handle=1, depth=1)
    assert result.available
    assert result.trees == ({"children": []},)
