"""Boundary tests for the disposable Phase 5 Windows desktop fixture."""

from __future__ import annotations

from dataclasses import fields
import json
import os
from pathlib import Path
import socket
import sys
import time
from types import ModuleType

import pytest

from tests.desktop_e2e.fixture_app import (
    CONTROL_FAULT,
    CONTROL_HEALTH,
    CONTROL_OBSERVE,
    CONTROL_RESET,
    FIXTURE_VERSION,
    DesktopFixtureApp,
    FixtureControlServer,
    FixtureFault,
    FixtureObservation,
    safe_integrity_class,
    validate_fixture_response,
)
from winact_mcp.registry import build_tool_specs
from winact_mcp.runtime import RuntimeConfig


@pytest.fixture
def portable_fixture(tmp_path: Path) -> DesktopFixtureApp:
    return DesktopFixtureApp(
        fixture_token="opaque-fixture-token",
        platform_name="Darwin",
        working_directory=tmp_path,
    )


def _control(fixture: DesktopFixtureApp) -> FixtureControlServer:
    return FixtureControlServer(fixture)


def _request(
    fixture: DesktopFixtureApp,
    command: str,
    scenario: str = "input-click",
    **extra: object,
) -> dict[str, object]:
    return {
        "version": FIXTURE_VERSION,
        "token": fixture.fixture_token,
        "scenario": scenario,
        **extra,
    }


def _assert_facts_only(value: object) -> None:
    forbidden = {
        "text",
        "clipboard",
        "pixels",
        "screenshot",
        "image",
        "window_title",
        "handle",
        "hwnd",
        "pid",
        "process_id",
        "path",
        "environment",
        "token",
        "exception",
        "error",
        "message",
        "status",
        "reason",
    }
    if isinstance(value, dict):
        assert not (set(value) & forbidden)
        for nested in value.values():
            _assert_facts_only(nested)
    elif isinstance(value, list):
        for nested in value:
            _assert_facts_only(nested)


def test_control_is_loopback_token_protected_and_exact_key_validated(
    portable_fixture: DesktopFixtureApp,
) -> None:
    control = _control(portable_fixture)

    assert control.handle_control(
        method="GET",
        path=CONTROL_HEALTH,
        peer_host="127.0.0.1",
    ) == {
        "version": FIXTURE_VERSION,
        "ready": "unavailable",
        "capabilities": [],
    }

    for path, command, extra in (
        (CONTROL_RESET, "reset", {}),
        (CONTROL_OBSERVE, "observe", {}),
        (CONTROL_FAULT, "fault", {"fault": FixtureFault.PARTIAL_INPUT.value}),
    ):
        response = control.handle_control(
            method="POST",
            path=path,
            peer_host="127.0.0.1",
            payload=_request(portable_fixture, command, **extra),
        )
        _assert_facts_only(response)
        assert response["version"] == FIXTURE_VERSION

    for peer_host in ("localhost", "::1", "127.0.0.2", "192.0.2.1"):
        with pytest.raises(ValueError, match="fixture_peer_not_loopback"):
            control.handle_control(
                method="GET", path=CONTROL_HEALTH, peer_host=peer_host
            )
    with pytest.raises(ValueError, match="fixture_control_must_be_loopback"):
        control.start(host="::1")
    with pytest.raises(ValueError, match="fixture_request_keys_invalid"):
        control.handle_control(
            method="POST",
            path=CONTROL_RESET,
            peer_host="127.0.0.1",
            payload={**_request(portable_fixture, "reset"), "unknown": "value"},
        )
    with pytest.raises(ValueError, match="fixture_token_or_version_invalid"):
        control.handle_control(
            method="POST",
            path=CONTROL_RESET,
            peer_host="127.0.0.1",
            payload={**_request(portable_fixture, "reset"), "token": "other-token"},
        )


def test_fixture_close_refuses_to_report_gui_cleanup_until_the_thread_stops(
    portable_fixture: DesktopFixtureApp,
) -> None:
    class _HangingThread:
        def join(self, *, timeout: float) -> None:
            assert timeout > 0

        def is_alive(self) -> bool:
            return True

    portable_fixture._gui_thread = _HangingThread()  # type: ignore[assignment]
    portable_fixture._gui_running = True

    with pytest.raises(RuntimeError, match="fixture_gui_termination_incomplete"):
        portable_fixture.close()

    assert portable_fixture._gui_running is True


def test_control_server_partial_body_does_not_block_bounded_close(
    portable_fixture: DesktopFixtureApp,
) -> None:
    control = _control(portable_fixture)
    control.start()
    server = control._server
    assert server is not None
    host, port = server.server_address[:2]
    client = socket.create_connection((host, port), timeout=1)
    try:
        client.sendall(
            (
                f"POST {CONTROL_OBSERVE} HTTP/1.1\r\n"
                f"Host: {host}:{port}\r\n"
                "Content-Length: 64\r\n"
                "\r\n"
                "{}"
            ).encode("ascii")
        )
        started = time.monotonic()
        control.close()
        assert time.monotonic() - started < 1.5
    finally:
        client.close()


def test_gui_readiness_is_not_published_before_reset_and_snapshot_are_callable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Hold the GUI thread at readiness and inspect its callable boundary."""

    class _Widget:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            pass

        def grid(self, **_kwargs: object) -> None:
            return None

        def place(self, **_kwargs: object) -> None:
            return None

        def bind(self, *_args: object) -> None:
            return None

        def configure(self, **_kwargs: object) -> None:
            return None

        def delete(self, *_args: object) -> None:
            return None

        def create_text(self, *_args: object, **_kwargs: object) -> None:
            return None

        def create_oval(self, *_args: object, **_kwargs: object) -> None:
            return None

        def focus_set(self) -> None:
            return None

        def focus_force(self) -> None:
            return None

    class _Variable:
        def __init__(self, *, value: object) -> None:
            self.value = value

        def get(self) -> object:
            return self.value

        def set(self, value: object) -> None:
            self.value = value

    class _Listbox(_Widget):
        def insert(self, *_args: object) -> None:
            return None

        def selection_set(self, *_args: object) -> None:
            return None

        def selection_clear(self, *_args: object) -> None:
            return None

    class _Tree(_Widget):
        def heading(self, *_args: object, **_kwargs: object) -> None:
            return None

        def insert(self, *_args: object, **_kwargs: object) -> None:
            return None

    class _Root(_Widget):
        def title(self, _value: str) -> None:
            return None

        def geometry(self, _value: str) -> None:
            return None

        def resizable(self, _width: bool, _height: bool) -> None:
            return None

        def deiconify(self) -> None:
            return None

        def lift(self) -> None:
            return None

        def focus_force(self) -> None:
            return None

        def update_idletasks(self) -> None:
            return None

        def update(self) -> None:
            return None

        def winfo_id(self) -> int:
            return 7

        def destroy(self) -> None:
            return None

    fixture = DesktopFixtureApp(
        fixture_token="opaque-fixture-token",
        platform_name="Windows",
        working_directory=tmp_path,
    )

    class _ReadyBoundary:
        def set(self) -> None:
            assert set(fixture._gui_actions) == {"reset", "snapshot"}
            assert fixture._gui_actions["reset"]() == {"reset": "completed"}
            assert fixture._gui_actions["snapshot"]()["text_length"] == 0
            fixture._gui_stop.set()

    fake_tk = ModuleType("tkinter")
    fake_tk.Tk = _Root  # type: ignore[attr-defined]
    fake_tk.StringVar = _Variable  # type: ignore[attr-defined]
    fake_tk.BooleanVar = _Variable  # type: ignore[attr-defined]
    fake_tk.Listbox = _Listbox  # type: ignore[attr-defined]
    fake_tk.Canvas = _Widget  # type: ignore[attr-defined]
    fake_tk.END = "end"  # type: ignore[attr-defined]
    fake_ttk = ModuleType("tkinter.ttk")
    fake_ttk.Frame = _Widget  # type: ignore[attr-defined]
    fake_ttk.Label = _Widget  # type: ignore[attr-defined]
    fake_ttk.Entry = _Widget  # type: ignore[attr-defined]
    fake_ttk.Checkbutton = _Widget  # type: ignore[attr-defined]
    fake_ttk.Button = _Widget  # type: ignore[attr-defined]
    fake_ttk.Treeview = _Tree  # type: ignore[attr-defined]
    fake_tk.ttk = fake_ttk  # type: ignore[attr-defined]
    fixture._gui_ready = _ReadyBoundary()  # type: ignore[assignment]
    monkeypatch.setitem(sys.modules, "tkinter", fake_tk)
    monkeypatch.setitem(sys.modules, "tkinter.ttk", fake_ttk)

    fixture._run_gui()


def test_portable_fixture_is_explicitly_unavailable_not_real_delivery(
    portable_fixture: DesktopFixtureApp,
) -> None:
    observation = portable_fixture.observe("input-click")

    assert observation.to_dict() == {
        "foreground": "unavailable",
        "target_integrity": "unavailable",
        "text_length": 0,
        "text_hash": "empty",
        "toggle": "unavailable",
        "target": "unavailable",
        "coordinate": "unavailable",
        "uia": "unavailable",
        "capture": "unavailable",
        "topology": "unavailable",
    }
    assert portable_fixture.delivery_attested is False
    assert portable_fixture.assert_profile("normal") == {
        "target_integrity": "unavailable",
        "profile_match": "unavailable",
    }


def test_integrity_mapper_reduces_raw_probe_without_persisting_token_data(
    tmp_path: Path,
) -> None:
    assert safe_integrity_class(0x2000) == "normal"
    assert safe_integrity_class(0x3000) == "elevated"
    with pytest.raises(ValueError, match="fixture_integrity_unavailable"):
        safe_integrity_class(None)

    fixture = DesktopFixtureApp(
        fixture_token="opaque-fixture-token",
        platform_name="Windows",
        working_directory=tmp_path,
        integrity_probe=lambda: 0x2000,
    )
    assert fixture.assert_profile("normal") == {
        "target_integrity": "normal",
        "profile_match": "matches",
    }
    assert fixture.assert_profile("elevated") == {
        "target_integrity": "normal",
        "profile_match": "mismatch",
    }
    assert "status" not in fixture.assert_profile("elevated")
    assert "reason" not in fixture.assert_profile("elevated")
    assert "integrity_probe" not in {field.name for field in fields(fixture)}


def test_observation_and_control_responses_do_not_disclose_private_material(
    portable_fixture: DesktopFixtureApp,
) -> None:
    response = _control(portable_fixture).handle_control(
        method="POST",
        path=CONTROL_OBSERVE,
        peer_host="127.0.0.1",
        payload=_request(portable_fixture, "observe"),
    )

    _assert_facts_only(response)
    rendered = json.dumps(response, sort_keys=True)
    assert portable_fixture.fixture_token not in rendered
    assert "opaque-fixture-token" not in rendered
    assert set(FixtureObservation.__dataclass_fields__) == {
        "foreground",
        "target_integrity",
        "text_length",
        "text_hash",
        "toggle",
        "target",
        "coordinate",
        "uia",
        "capture",
        "topology",
    }


def test_fixture_is_absent_from_public_runtime_and_frozen_tool_contract() -> None:
    assert all("fixture" not in spec.name for spec in build_tool_specs())
    assert all("fixture" not in name for name in RuntimeConfig.__dataclass_fields__)
    source_root = Path(__file__).parents[2] / "src" / "winact_mcp"
    assert all("fixture_app" not in path.read_text(encoding="utf-8") for path in source_root.rglob("*.py"))


def test_protocol_responses_are_exact_facts_and_reject_mutated_private_fields(
    portable_fixture: DesktopFixtureApp,
) -> None:
    control = _control(portable_fixture)
    responses = (
        control.handle_control(
            method="GET", path=CONTROL_HEALTH, peer_host="127.0.0.1"
        ),
        control.handle_control(
            method="POST",
            path=CONTROL_RESET,
            peer_host="127.0.0.1",
            payload=_request(portable_fixture, "reset"),
        ),
        control.handle_control(
            method="POST",
            path=CONTROL_OBSERVE,
            peer_host="127.0.0.1",
            payload=_request(portable_fixture, "observe"),
        ),
        control.handle_control(
            method="POST",
            path=CONTROL_FAULT,
            peer_host="127.0.0.1",
            payload=_request(
                portable_fixture,
                "fault",
                fault=FixtureFault.OBSERVATION_FAILURE.value,
            ),
        ),
    )

    for response in responses:
        validate_fixture_response(response)
        _assert_facts_only(response)
        unsafe = dict(response)
        unsafe["clipboard"] = "private-value"
        with pytest.raises(ValueError, match="fixture_response_keys_invalid"):
            validate_fixture_response(unsafe)


def test_fixture_observation_accepts_empty_and_bounded_nonempty_text_hashes(
    portable_fixture: DesktopFixtureApp,
) -> None:
    response = _control(portable_fixture).handle_control(
        method="POST",
        path=CONTROL_OBSERVE,
        peer_host="127.0.0.1",
        payload=_request(portable_fixture, "observe"),
    )

    validate_fixture_response(response)
    observation = response["observation"]
    assert isinstance(observation, dict)
    observation.update({"text_length": 1, "text_hash": "559aead08264d579"})  # pragma: allowlist secret -- Fixed fixture text hash.
    validate_fixture_response(response)


def test_reset_makes_fault_state_deterministic_and_bounded(
    portable_fixture: DesktopFixtureApp,
) -> None:
    control = _control(portable_fixture)

    for fault in FixtureFault:
        reset = control.handle_control(
            method="POST",
            path=CONTROL_RESET,
            peer_host="127.0.0.1",
            payload=_request(portable_fixture, "reset"),
        )
        assert reset["cleanup"] == {
            "fixture_state": "unavailable",
            "fault_budget_remaining": 4,
        }
        accepted = control.handle_control(
            method="POST",
            path=CONTROL_FAULT,
            peer_host="127.0.0.1",
            payload=_request(portable_fixture, "fault", fault=fault.value),
        )
        assert accepted["fault"] == "accepted"
        assert accepted["cleanup"] == {
            "fixture_state": "bounded",
            "fault_budget_remaining": 3,
        }
        observed = control.handle_control(
            method="POST",
            path=CONTROL_OBSERVE,
            peer_host="127.0.0.1",
            payload=_request(portable_fixture, "observe"),
        )
        assert observed["attestation"] == "unavailable"
        validate_fixture_response(observed)


def test_elevated_profile_requires_operator_approval_and_fresh_safe_probe(
    tmp_path: Path,
) -> None:
    elevated_fixture = DesktopFixtureApp(
        fixture_token="opaque-fixture-token",
        platform_name="Windows",
        working_directory=tmp_path,
        integrity_probe=lambda: 0x3000,
    )

    assert elevated_fixture.assert_profile("elevated") == {
        "target_integrity": "elevated",
        "profile_match": "mismatch",
    }
    assert elevated_fixture.assert_profile(
        "elevated", operator_approved=True
    ) == {"target_integrity": "elevated", "profile_match": "matches"}
    assert elevated_fixture.assert_profile("normal") == {
        "target_integrity": "elevated",
        "profile_match": "mismatch",
    }


@pytest.mark.skipif(
    sys.platform != "win32" or os.environ.get("WINACT_MCP_REAL_HOST") != "1",
    reason="requires an unlocked Windows interactive desktop; portable runs cannot certify delivery",
)
def test_real_windows_fixture_foreground_and_integrity_are_live_backstops(
    tmp_path: Path,
) -> None:
    fixture = DesktopFixtureApp(
        fixture_token="opaque-fixture-token",
        platform_name="Windows",
        working_directory=tmp_path,
    )
    try:
        assert fixture.start() is True
        assert fixture.delivery_attested is True
        observation = fixture.observe("input-click")
        assert observation.foreground == "fixture"
        assert observation.target_integrity in {"normal", "elevated"}
        assert fixture.assert_profile(
            observation.target_integrity,
            operator_approved=observation.target_integrity == "elevated",
        )["profile_match"] == "matches"
    finally:
        fixture.close()
