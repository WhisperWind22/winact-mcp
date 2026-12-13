from __future__ import annotations

import copy
import sys
from pathlib import Path
import threading
import time
import types
import unittest
from unittest.mock import patch
import weakref

from winact_mcp.backends import uac_broker as broker


def request(**changes):
    return {"op": "inspect", "nonce": "a" * 64, "deadline": 120,
            "session_id": 1, "user_sid": "S-1-5-21-1-2-3-1001", **changes}


class BrokerTests(unittest.TestCase):
    def tearDown(self):
        broker._PROMPTS.clear()

    def test_fixed_operations_only(self):
        self.assertEqual(broker.validate_request(request(), now=100)["op"], "inspect")
        for changes in ({"op": "shell"}, {"command": "calc.exe"}, {"path": "C:\\Windows"}):
            with self.assertRaises(ValueError):
                broker.validate_request(request(**changes), now=100)

    def test_expired_future_and_malformed_requests_refused(self):
        for changes in ({"deadline": 99}, {"deadline": 131}, {"deadline": True},
                        {"nonce": "../../evil"}, {"session_id": 0}, {"session_id": True},
                        {"user_sid": "S-1-5-18"}):
            with self.assertRaises(ValueError):
                broker.validate_request(request(**changes), now=100)

    def test_response_requires_exact_decision_and_fingerprint(self):
        for changes in ({"decision": "enter"}, {"fingerprint": "bad"}):
            with self.assertRaises(ValueError):
                broker.validate_request(request(op="respond", **changes), now=100)

    def test_fingerprint_changes_on_replaced_prompt(self):
        identity = {"pid": 12, "created": 100, "session_id": 1, "hwnd": 33}
        controls = [{"name": "Yes", "type": "Button", "id": "1"}]
        original = broker.prompt_fingerprint(identity, controls)
        for key in identity:
            changed = {**identity, key: identity[key] + 1}
            self.assertNotEqual(original, broker.prompt_fingerprint(changed, controls))
        modified = copy.deepcopy(controls)
        modified[0]["name"] = "No"
        self.assertNotEqual(original, broker.prompt_fingerprint(identity, modified))

    def test_disabled_does_not_run_task(self):
        with patch.object(broker, "_request") as call:
            self.assertEqual(broker.inspect_prompt(enabled=False)["status"], "UAC_DISABLED")
            self.assertEqual(broker.respond("id", "approve", enabled=False)["status"], "UAC_DISABLED")
            call.assert_not_called()

    def test_token_single_use_even_on_ambiguous_failure(self):
        identity = {"session_id": 1, "user_sid": "S-1-5-21-1-2-3-1001"}
        fake = types.SimpleNamespace(process_identity=lambda: identity)
        with patch.dict(sys.modules, {"winact_mcp.backends.desktop_security": fake}), patch.object(broker, "_request") as call:
            call.return_value = {"status": "UAC_PROMPT", "fingerprint": "f" * 64}
            token = broker.inspect_prompt(enabled=True)["prompt_id"]
            call.side_effect = TimeoutError("uncertain outcome")
            with self.assertRaises(TimeoutError):
                broker.respond(token, "approve", enabled=True)
            self.assertEqual(broker.respond(token, "approve", enabled=True)["status"], "UAC_PROMPT_EXPIRED")
            self.assertEqual(call.call_count, 2)

    def test_cross_session_and_expired_token_never_dispatch(self):
        fake = types.SimpleNamespace(process_identity=lambda: {"session_id": 2})
        with patch.dict(sys.modules, {"winact_mcp.backends.desktop_security": fake}), patch.object(broker, "_request") as call:
            broker._PROMPTS["id"] = {"identity": {"session_id": 1}, "expires": float("inf")}
            self.assertEqual(broker.respond("id", "deny", enabled=True)["status"], "UAC_SESSION_CHANGED")
            broker._PROMPTS["old"] = {"expires": 0}
            self.assertEqual(broker.respond("old", "deny", enabled=True)["status"], "UAC_PROMPT_EXPIRED")
            call.assert_not_called()

    def test_worker_rechecks_prompt_before_invocation(self):
        req = request(op="respond", decision="approve", fingerprint="a" * 64)
        button = unittest.mock.Mock()
        snapshots = [("a" * 64, [], {"approve": button}, None),
                     ("b" * 64, [], {"approve": button}, None)]
        with patch.object(broker, "_require_system"), patch.object(broker, "_read_request", return_value=req), \
             patch.object(broker, "_consent_snapshot", side_effect=snapshots), \
             patch.object(broker, "_write_response") as write, \
             patch.object(broker, "validate_request"), patch.object(broker, "_check_session"), \
             patch.object(Path, "unlink"), \
             patch("winact_mcp.backends.uia_worker._co_initialize"), \
             patch("winact_mcp.backends.uia_worker._co_uninitialize"):
            self.assertEqual(broker.worker(), 1)
            button.invoke.assert_not_called()
            self.assertIn("changed", write.call_args.args[0]["error"])

    def test_raw_enumeration_and_credentials_fail_closed(self):
        class BrokenArray:
            Length = 1
            def GetElement(self, index):
                raise RuntimeError("COM element unavailable")
        with self.assertRaisesRegex(RuntimeError, "unavailable"):
            broker.read_consent_controls(BrokenArray(), 12)
        credential = types.SimpleNamespace(CurrentControlType=50004, CurrentProcessId=12)
        raw = types.SimpleNamespace(Length=1, GetElement=lambda _: credential)
        with self.assertRaisesRegex(PermissionError, "credential"):
            broker.read_consent_controls(raw, 12)

    def test_unknown_or_foreign_layout_is_rejected(self):
        with self.assertRaisesRegex(PermissionError, "Yes/No"):
            broker.read_consent_controls(types.SimpleNamespace(Length=0), 12)
        foreign = types.SimpleNamespace(CurrentControlType=50000, CurrentProcessId=13)
        with self.assertRaisesRegex(PermissionError, "foreign"):
            broker.read_consent_controls(types.SimpleNamespace(Length=1, GetElement=lambda _: foreign), 12)

    def test_worker_releases_com_after_refusal(self):
        with patch.object(broker, "_require_system"), patch.object(broker, "_read_request", return_value=request()), \
             patch("winact_mcp.backends.uia_worker._co_initialize") as initialize, \
             patch("winact_mcp.backends.uia_worker._co_uninitialize") as uninitialize, \
             patch.object(broker, "_consent_snapshot", side_effect=PermissionError("refused")), \
             patch.object(broker, "_write_response"):
            self.assertEqual(broker.worker(), 1)
            initialize.assert_called_once()
            uninitialize.assert_called_once()

    def test_worker_owns_mta_and_consent_objects_on_fresh_thread(self):
        main_thread = threading.get_ident()
        events = []
        references = []

        class Button:
            pass

        def initialize():
            if threading.get_ident() == main_thread:
                raise OSError("RPC_E_CHANGED_MODE: entry thread already STA")
            events.append(("initialize", threading.get_ident()))

        def snapshot(_):
            events.append(("snapshot", threading.get_ident()))
            button = Button()
            references.append(weakref.ref(button))
            return "a" * 64, [], {"approve": button}, None

        def invoke(button):
            self.assertIsInstance(button, Button)
            events.append(("invoke", threading.get_ident()))

        def uninitialize():
            # No COM proxy may survive apartment teardown or reach the caller.
            self.assertTrue(all(reference() is None for reference in references))
            events.append(("uninitialize", threading.get_ident()))

        req = request(op="respond", decision="approve", fingerprint="a" * 64,
                      deadline=time.time() + 20)
        with patch.object(broker, "_require_system"), patch.object(broker, "_read_request", return_value=req), \
             patch.object(broker, "_consent_snapshot", side_effect=snapshot), \
             patch.object(broker, "_invoke", new=invoke), \
             patch.object(broker, "_write_response") as write, \
             patch.object(broker, "_check_session"), patch.object(Path, "unlink"), \
             patch("winact_mcp.backends.uia_worker._co_initialize", side_effect=initialize), \
             patch("winact_mcp.backends.uia_worker._co_uninitialize", side_effect=uninitialize):
            with self.assertRaisesRegex(OSError, "RPC_E_CHANGED_MODE"):
                initialize()
            self.assertEqual(broker.worker(), 0)
            self.assertEqual(write.call_args.args[0]["status"], "UAC_RESPONSE_SENT")

        self.assertEqual([name for name, _ in events],
                         ["initialize", "snapshot", "snapshot", "invoke", "uninitialize"])
        self.assertEqual(len({thread_id for _, thread_id in events}), 1)
        self.assertNotEqual(events[0][1], main_thread)

    def test_worker_failure_to_publish_refusal_still_returns_failure(self):
        with patch.object(broker, "_require_system"), patch.object(broker, "_read_request", return_value=request()), \
             patch("winact_mcp.backends.uia_worker._co_initialize"), \
             patch("winact_mcp.backends.uia_worker._co_uninitialize") as uninitialize, \
             patch.object(broker, "_consent_snapshot", side_effect=PermissionError("refused")), \
             patch.object(broker, "_write_response", side_effect=OSError("IPC unavailable")), \
             patch.object(broker, "_invoke") as invoke:
            self.assertEqual(broker.worker(), 1)
            invoke.assert_not_called()
            uninitialize.assert_called_once()

    def test_worker_configures_dpi_before_com_and_snapshots_for_both_operations(self):
        for operation in ("inspect", "respond"):
            with self.subTest(operation=operation):
                events = []

                def configure():
                    events.append("dpi")
                    return True

                def initialize():
                    self.assertEqual(events, ["dpi"])
                    events.append("com")

                def snapshot(_):
                    self.assertEqual(events[:2], ["dpi", "com"])
                    events.append("snapshot")
                    return "a" * 64, [], {"approve": object()}, types.SimpleNamespace(
                        left=0, top=0, right=1, bottom=1)

                capture = unittest.mock.MagicMock()
                capture.__enter__.return_value = capture
                capture.grab.return_value = types.SimpleNamespace(size=(1, 1), rgb=b"\0\0\0")
                fake_mss = types.SimpleNamespace(mss=lambda: capture)
                req = request(op=operation, decision="approve", fingerprint="a" * 64,
                              deadline=time.time() + 20)
                with patch.object(broker, "_require_system"), \
                     patch.object(broker, "_read_request", return_value=req), \
                     patch("winact_mcp.backends.win32.configure_dpi_awareness", side_effect=configure), \
                     patch("winact_mcp.backends.uia_worker._co_initialize", side_effect=initialize), \
                     patch("winact_mcp.backends.uia_worker._co_uninitialize"), \
                     patch.object(broker, "_consent_snapshot", side_effect=snapshot), \
                     patch.object(broker, "_write_response"), patch.object(broker, "_check_session"), \
                     patch.object(broker, "_invoke"), patch.object(Path, "unlink"), \
                     patch.dict(sys.modules, {"mss": fake_mss}):
                    self.assertEqual(broker.worker(), 0)
                self.assertEqual(events, ["dpi", "com", "snapshot", "snapshot"])


def test_process_details_closes_query_handle(monkeypatch):
    import ctypes
    from datetime import datetime, timezone
    process = unittest.mock.MagicMock()
    process.__int__.return_value = 123
    api = types.SimpleNamespace(OpenProcess=unittest.mock.Mock(return_value=process))
    native = types.SimpleNamespace(
        GetProcessTimes=unittest.mock.Mock(return_value={"CreationTime": datetime(2026, 1, 1, tzinfo=timezone.utc)}),
    )
    def query(handle, flags, buffer, size):
        assert handle == 123
        assert flags == 0
        assert size._obj.value == 32768
        buffer.value = r"C:\Windows\System32\consent.exe"
        return True
    query_call = unittest.mock.Mock(side_effect=query)
    library = unittest.mock.Mock(return_value=types.SimpleNamespace(QueryFullProcessImageNameW=query_call))
    monkeypatch.setattr(ctypes, "WinDLL", library, raising=False)
    monkeypatch.setattr(ctypes, "WinError", lambda: OSError("native query failed"), raising=False)
    monkeypatch.setitem(sys.modules, "win32api", api)
    monkeypatch.setitem(sys.modules, "win32process", native)
    path, created = broker._process_details(42)
    assert path == r"C:\Windows\System32\consent.exe"
    assert created == 1767225600.0
    library.assert_called_once_with("kernel32", use_last_error=True)
    api.OpenProcess.assert_called_once_with(0x1000, False, 42)
    process.Close.assert_called_once()
    native.GetProcessTimes.side_effect = OSError("gone")
    with unittest.TestCase().assertRaises(OSError):
        broker._process_details(42)
    assert process.Close.call_count == 2
    native.GetProcessTimes.reset_mock(side_effect=True)
    query_call.side_effect = None
    query_call.return_value = False
    with unittest.TestCase().assertRaisesRegex(OSError, "native query failed"):
        broker._process_details(42)
    native.GetProcessTimes.assert_not_called()
    assert process.Close.call_count == 3


def test_untrusted_or_wrong_session_process_cannot_be_inspected(monkeypatch):
    from winact_mcp.backends import desktop_security
    monkeypatch.setenv("SystemRoot", r"C:\Windows")
    fake_gui = types.SimpleNamespace(EnumWindows=unittest.mock.Mock())
    monkeypatch.setitem(sys.modules, "win32gui", fake_gui)
    monkeypatch.setitem(sys.modules, "win32process", types.SimpleNamespace(EnumProcesses=lambda: [0, 41, 42]))
    monkeypatch.setitem(sys.modules, "pywintypes", types.SimpleNamespace(error=OSError))
    monkeypatch.setattr(broker, "_check_session", lambda _: None)
    monkeypatch.setattr(desktop_security, "desktop_name", lambda: "Winlogon")
    monkeypatch.setattr(desktop_security, "process_identity", lambda _: {"session_id": 2, "user_sid": "S-1-5-18"})
    # Use the same platform normalization as the implementation on this host.
    expected = broker.os.path.join(r"C:\Windows", "System32", "consent.exe")
    monkeypatch.setattr(broker, "_process_details", lambda pid: (expected if pid == 42 else "untrusted.exe", 10.0))
    with unittest.TestCase().assertRaisesRegex(PermissionError, "exactly one trusted"):
        broker._consent_snapshot(request())
    fake_gui.EnumWindows.assert_not_called()


def test_secure_worker_requires_frozen_system_identity(monkeypatch):
    from winact_mcp.backends import desktop_security
    monkeypatch.setattr(desktop_security, "process_identity", lambda: {"user_sid": "S-1-5-18"})
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    with unittest.TestCase().assertRaisesRegex(PermissionError, "signed executable"):
        broker._require_system()
    monkeypatch.setattr(sys, "frozen", True)
    broker._require_system()
    monkeypatch.setattr(desktop_security, "process_identity", lambda: {"user_sid": "S-1-5-21-1"})
    with unittest.TestCase().assertRaisesRegex(PermissionError, "requires SYSTEM"):
        broker._require_system()


def test_automation_loads_comtypes_before_generated_bindings(monkeypatch):
    import builtins
    from winact_mcp.backends import uia_worker

    events = []
    interface = object()
    automation = object()
    create = unittest.mock.Mock(return_value=automation)

    def load_client():
        events.append("comtypes")
        return types.SimpleNamespace(CreateObject=create)

    original_import = builtins.__import__

    def import_module(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "winact_mcp._generated" and "uiautomation" in fromlist:
            assert events == ["comtypes"]
            events.append("bindings")
            return types.SimpleNamespace(uiautomation=types.SimpleNamespace(IUIAutomation=interface))
        return original_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(uia_worker, "_load_comtypes_client", load_client)
    monkeypatch.setattr(builtins, "__import__", import_module)
    assert broker._create_automation() is automation
    assert events == ["comtypes", "bindings"]
    create.assert_called_once_with(uia_worker._CUI_AUTOMATION_CLSID, interface=interface)
