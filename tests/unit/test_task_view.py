"""Process boundary outcomes must never repeat a shell selection."""
import subprocess
import sys
from threading import Thread
import time
from types import SimpleNamespace

import pytest

from winact_mcp.backends import task_view
from winact_mcp.core.operation_cancel import OperationCancellation, operation_cancelled
from winact_mcp.state.frames import FrameRefusal


@pytest.mark.parametrize("invoke,reason", [(False, "task_view_timeout"), (True, "selection_uncertain")])
def test_task_view_timeout_is_not_replayed(monkeypatch, invoke, reason):
    attempts = []

    def run(entry, args):
        attempts.append((entry, args))
        raise subprocess.TimeoutExpired(entry, 3)

    monkeypatch.setattr(task_view, "_child_reply", run)
    with pytest.raises(FrameRefusal, match=f"^{reason}$"):
        task_view.task_tile((100, 101), (200, 201, "app.exe", "Title"), {"rect": []} if invoke else None)
    assert len(attempts) == 1


@pytest.mark.parametrize("remaining,expected", [(0.06, 100.06), (15, 103.0)])
def test_child_receives_an_absolute_deadline_without_extending_the_caller_budget(monkeypatch, remaining, expected):
    monkeypatch.setattr(task_view.time, "monotonic", lambda: 100)
    sent = []

    def run(entry, args):
        sent.append(args[-1])
        return b'{"runtime_id":[42,1]}'

    monkeypatch.setattr(task_view, "_child_reply", run)
    task_view.task_tile((100, 101), (200, 201, "app.exe", "WinAct focus tile"), deadline=100 + remaining)
    assert sent == [expected]


@pytest.mark.parametrize("changed", ["foreground", "idle", "cancelled", "expired"])
def test_shell_open_has_a_checkpoint_after_resolving_the_shell_object(changed):
    current = {"hwnd": 100, "process_id": 101, "process": "Test.exe", "title": "Title"}
    target = [100, 101, "test.exe", "Title"]
    opened = []

    def create(*args, **kwargs):
        if changed == "foreground":
            current["hwnd"] = 999
        return SimpleNamespace(WindowSwitcher=lambda: opened.append(True))

    def check_stop():
        if changed != "foreground":
            raise FrameRefusal(changed)

    error = "task_view_changed" if changed == "foreground" else changed
    with pytest.raises(FrameRefusal, match=f"^{error}$"):
        task_view._open_shell(lambda: SimpleNamespace(CreateObject=create), lambda: current, target, check_stop)
    assert not opened


@pytest.mark.parametrize("fault,expected", [("cancelled", "cancelled"),
                                           ("exception in WindowSwitcher", "selection_uncertain")])
def test_shell_proxy_is_released_before_com_uninitialization_on_error(fault, expected):
    events = []
    row = {"hwnd": 7, "process_id": 4, "process": "App.exe", "title": "Window"}

    class Proxy:
        def __del__(self):
            events.append("released")

        def WindowSwitcher(self):
            events.append("WindowSwitcher")
            raise OSError(fault)

    def create(*args, **kwargs):
        events.append("created")
        return Proxy()

    def check_stop():
        if fault == "cancelled":
            raise FrameRefusal(fault)

    def open_shell():
        return task_view._open_shell(lambda: SimpleNamespace(CreateObject=create), lambda: row,
                                     [7, 4, "app.exe", "Window"], check_stop)

    result = task_view._in_com(lambda: events.append("initialized"), lambda: events.append("uninitialized"),
                              open_shell, "selection_uncertain")
    assert result == {"error": expected}
    native = [] if fault == "cancelled" else ["WindowSwitcher"]
    assert events == ["initialized", "created", *native, "released", "uninitialized"]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows inherited pipe contract")
def test_reply_crosses_explicit_pipe_even_without_standard_output():
    code = ("import msvcrt,os,sys; "
            "fd=msvcrt.open_osfhandle(int(sys.argv[2]),os.O_WRONLY|os.O_BINARY); "
            "os.write(fd,b'{\"rect\":[0,0,100,70]}'); os.close(fd)")
    assert task_view._child_reply([sys.executable, "-c", code], []) == b'{"rect":[0,0,100,70]}'


@pytest.mark.skipif(sys.platform != "win32", reason="Windows inherited cancellation event contract")
def test_native_child_inherits_live_cancellation_signal(monkeypatch):
    cancellation = OperationCancellation()
    original = task_view.subprocess.run

    def run(*args, **kwargs):
        # The relay is installed by the time the native process is dispatched.
        thread = Thread(target=cancellation.set)
        thread.start()
        try:
            return original(*args, **kwargs)
        finally:
            thread.join()

    monkeypatch.setattr(task_view.subprocess, "run", run)
    code = ("import ctypes,json,msvcrt,os,sys; "
            "fd=msvcrt.open_osfhandle(int(sys.argv[2]),os.O_WRONLY|os.O_BINARY); "
            "handle=ctypes.c_void_p(json.loads(sys.argv[3])[4]); "
            "result=ctypes.windll.kernel32.WaitForSingleObject(handle,1500); "
            "os.write(fd,str(result).encode()); os.close(fd)")
    token = operation_cancelled.set(cancellation)
    try:
        assert task_view._child_reply([sys.executable, "-c", code], [[], [], {}, time.monotonic() + 3]) == b"0"
    finally:
        operation_cancelled.reset(token)


@pytest.mark.parametrize("reason", ["cancelled", "desktop_busy", "task_view_changed", "focus_budget_expired", "occluded"])
def test_worker_revalidates_after_last_uia_property_call(reason):
    invoked = []
    rect = SimpleNamespace(left=0, top=0, right=100, bottom=70)
    guard_changed = False

    class Tile:
        CurrentProcessId = 101
        CurrentIsOffscreen = False
        CurrentIsEnabled = True
        CurrentName = "Title"

        @property
        def CurrentBoundingRectangle(self):
            return rect

        def GetRuntimeId(self):
            return (42, 100, 1)

        def GetCurrentPattern(self, _pattern):
            return SimpleNamespace(QueryInterface=lambda _: SimpleNamespace(Invoke=lambda: invoked.append(True)))

    class PendingTile(Tile):
        @property
        def CurrentBoundingRectangle(self):
            nonlocal guard_changed
            if verified:
                guard_changed = True  # Slow provider call returned after the state changed.
            return rect

    tile = PendingTile()
    root = SimpleNamespace(CurrentProcessId=101, FindAll=lambda *_: SimpleNamespace(Length=1, GetElement=lambda _: tile))
    automation = SimpleNamespace(ElementFromHandle=lambda _: root, CreatePropertyCondition=lambda *a: a,
                                 CreateAndCondition=lambda *a: a)
    api = SimpleNamespace(UIA_NamePropertyId=1, UIA_ControlTypePropertyId=2, UIA_ListItemControlTypeId=3,
                          UIA_ClassNamePropertyId=4, TreeScope_Descendants=5, UIA_InvokePatternId=6,
                          IUIAutomationInvokePattern=object())
    verified = False

    def verify():
        nonlocal verified
        verified = True

    def fast_guard():
        if guard_changed:
            raise FrameRefusal(reason)

    with pytest.raises(FrameRefusal, match=f"^{reason}$"):
        task_view._ole_query(lambda: (automation, api), [100, 101], "Title", verify, fast_guard,
                             {"rect": [0, 0, 100, 70], "runtime_id": [42, 100, 1]})
    assert not invoked


@pytest.mark.parametrize("process,pid,cls,expected", [
    ("Explorer.exe", 42, "ForegroundStaging", True),
    ("Explorer.exe", 54, "ForegroundStaging", False),
    ("Application.exe", 42, "ForegroundStaging", False),
    ("Explorer.exe", 42, "WorkerW", False),
])
def test_only_the_real_shell_staging_window_is_a_task_view_transition(monkeypatch, process, pid, cls, expected):
    monkeypatch.setattr(task_view, "_shell_pid", lambda: 42)
    assert task_view.task_view_transition({"process": process, "process_id": pid, "class_name": cls}) is expected


@pytest.mark.parametrize("mutation,error", [
    (None, None), ("wrong_owner", "taskbar_button_unavailable"),
    ("duplicate", "taskbar_button_unavailable"), ("foreign_title", "taskbar_button_unavailable"),
    ("runtime_changed", "taskbar_button_changed"), ("foreground_changed", "task_view_changed"),
])
def test_taskbar_invoke_requires_unique_live_nonce_button(mutation, error):
    title = "WinAct focus " + "1" * 32
    invoked = []
    queries = 0
    guards = 0

    def guard():
        nonlocal guards
        guards += 1
        if guards == 2 and mutation == "foreground_changed":
            raise FrameRefusal("task_view_changed")

    def tiles(*_):
        nonlocal queries
        queries += 1
        item = SimpleNamespace(
            CurrentProcessId=61 if mutation == "wrong_owner" else 51,
            CurrentName=f"Foreign {title} - 1 window" if mutation == "foreign_title" else f"{title} - 1 window",
            CurrentIsOffscreen=False, CurrentIsEnabled=True,
            GetRuntimeId=lambda: [1, queries if mutation == "runtime_changed" else 5],
            GetCurrentPattern=lambda _: SimpleNamespace(QueryInterface=lambda _:
                                                       SimpleNamespace(Invoke=lambda: invoked.append(True))))
        return SimpleNamespace(Length=2 if mutation == "duplicate" else 1, GetElement=lambda _: item)

    root = SimpleNamespace(CurrentProcessId=51, FindAll=tiles)
    automation = SimpleNamespace(ElementFromHandle=lambda _: root, CreatePropertyCondition=lambda *a: a,
                                 CreatePropertyConditionEx=lambda *a: a, CreateAndCondition=lambda *a: a)
    api = SimpleNamespace(UIA_NamePropertyId=1, UIA_ControlTypePropertyId=2, UIA_ButtonControlTypeId=3,
                          TreeScope_Descendants=4, UIA_InvokePatternId=5, IUIAutomationInvokePattern=object())
    if error is None:
        assert task_view._invoke_taskbar_proxy(lambda: (automation, api), (11, 51), title, guard)["invoked"]
        assert invoked == [True]
    else:
        with pytest.raises(FrameRefusal, match=f"^{error}$"):
            task_view._invoke_taskbar_proxy(lambda: (automation, api), (11, 51), title, guard)
        assert not invoked


def test_worker_refusal_does_not_masquerade_as_selection(monkeypatch):
    monkeypatch.setattr(task_view, "_child_reply", lambda *args: b'{"error":"tile_changed"}')
    with pytest.raises(FrameRefusal, match="^tile_changed$"):
        task_view.task_tile((100, 101), (200, 201, "app.exe", "Title"), {"rect": [0, 0, 100, 80]})
