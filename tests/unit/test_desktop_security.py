#!/usr/bin/env python3
from __future__ import annotations

import copy
import unittest
from unittest.mock import patch

from winact_mcp.backends import desktop_security


class DesktopSecurityTests(unittest.TestCase):
    def setUp(self):
        self.state = {
            "supported": True, "elevated": True, "integrity_rid": 0x3000,
            "session_id": 1, "user_sid": "S-1-5-21-1",
            "input_desktop": "Default", "input_desktop_accessible": True,
            "target": {"elevated": True, "integrity_rid": 0x3000,
                       "session_id": 1, "user_sid": "S-1-5-21-1"},
        }

    def test_elevated_server_can_control_elevated_target(self):
        desktop_security.evaluate_input_state(self.state)

    def test_medium_server_can_control_medium_target(self):
        self.state.update(elevated=False, integrity_rid=0x2000)
        self.state["target"].update(elevated=False, integrity_rid=0x2000)
        desktop_security.evaluate_input_state(self.state)

    def test_higher_integrity_is_refused(self):
        self.state.update(elevated=False, integrity_rid=0x2000)
        with self.assertRaisesRegex(PermissionError, "INPUT_INTEGRITY_MISMATCH"):
            desktop_security.evaluate_input_state(self.state)

    def test_locked_or_inaccessible_desktop_uses_broker(self):
        for update in ({"input_desktop": "Winlogon"}, {"input_desktop": "Disconnect"},
                       {"input_desktop_accessible": False}, {"input_desktop": None}):
            with self.subTest(update=update):
                state = {**self.state, **update}
                with self.assertRaisesRegex(PermissionError, "SECURE_DESKTOP_UNAVAILABLE"):
                    desktop_security.evaluate_input_state(state)

    def test_missing_identity_is_fail_closed(self):
        for side in ("own", "target"):
            for field in ("elevated", "integrity_rid", "session_id", "user_sid"):
                with self.subTest(side=side, field=field):
                    state = copy.deepcopy(self.state)
                    (state if side == "own" else state["target"]).pop(field)
                    with self.assertRaisesRegex(PermissionError, "INPUT_SECURITY_STATE_UNKNOWN"):
                        desktop_security.evaluate_input_state(state)

    def test_error_is_fail_closed(self):
        self.state["error"] = "process token access denied"
        with self.assertRaisesRegex(PermissionError, "INPUT_SECURITY_STATE_UNKNOWN"):
            desktop_security.evaluate_input_state(self.state)

    def test_different_session_is_refused(self):
        self.state["target"]["session_id"] = 2
        with self.assertRaisesRegex(PermissionError, "INPUT_SECURITY_STATE_UNKNOWN"):
            desktop_security.evaluate_input_state(self.state)

    def test_guard_uses_explicit_target(self):
        with patch.object(desktop_security, "snapshot", return_value=self.state) as provider:
            desktop_security.assert_input_allowed(123)
        provider.assert_called_once_with(123)

    def test_non_windows_is_noop_without_win32_imports(self):
        with patch.object(desktop_security.sys, "platform", "darwin"):
            self.assertEqual(desktop_security.snapshot(), {"supported": False})
            self.assertEqual(desktop_security.process_identity(), {"supported": False})
            desktop_security.assert_input_allowed()


if __name__ == "__main__":
    unittest.main()


def test_tool_fallback_refuses_input_but_keeps_releases_available() -> None:
    from winact_mcp.tools.context import ToolContext
    from winact_mcp.tools.input import click, key_up, stop_all_input
    from winact_mcp.core.action_engine import InputSecurityError

    class Backend:
        name = "fake"

        def key_up(self, key: str) -> None:
            calls.append(key)

    calls: list[str] = []

    def refuse() -> None:
        raise InputSecurityError("SECURE_DESKTOP_UNAVAILABLE")

    context = ToolContext(backends={"input_preflight": refuse, "input": Backend()})
    result = click(context, x=10, y=20, force=True)
    assert result.data["status"] == "SECURE_DESKTOP_UNAVAILABLE"
    assert calls == []
    key_up(context, "ctrl")
    stop_all_input(context, release_common=False)
    assert calls == ["ctrl"]


def test_bad_probe_refuses_tool_without_exposing_backend_details() -> None:
    from winact_mcp.tools.context import ToolContext
    from winact_mcp.tools.input import click

    def failed() -> None:
        raise OSError("private backend detail")

    result = click(ToolContext(backends={"input_preflight": failed}), x=10, y=20)
    assert result.data["status"] == "INPUT_SECURITY_STATE_UNKNOWN"
    assert "private" not in repr(result)
