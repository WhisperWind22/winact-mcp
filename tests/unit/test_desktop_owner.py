import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import Mock

import pytest


def test_mutex_scope_is_opaque_and_canonical():
    from winact_mcp.backends.desktop_owner import mutex_name

    scope = ("S-1-5-21-123", 4, "WinSta0", "Default")
    name = mutex_name(*scope)
    assert name.startswith("Local\\")
    assert all(
        raw.casefold() not in name.casefold() for raw in (scope[0], scope[2], scope[3])
    )
    assert name == mutex_name(scope[0], 4, "WINSTA0", "default")
    for different in [
        ("S-1-5-21-456", *scope[1:]),
        (scope[0], 5, *scope[2:]),
        (*scope[:2], "other", scope[3]),
        (*scope[:3], "other"),
    ]:
        assert name != mutex_name(*different)


@pytest.mark.parametrize(
    "scope",
    [
        ("unknown", 4, "station", "desktop"),
        ("S-1-5-21-123", False, "station", "desktop"),
        ("S-1-5-21-123", 0, "", "desktop"),
        ("S-1-5-21-123", 0, "station", None),
    ],
)
def test_unverified_scope_fails_closed(scope):
    from winact_mcp.backends.desktop_owner import DesktopOwnerError, mutex_name

    with pytest.raises(DesktopOwnerError, match="^desktop_owner_unavailable$"):
        mutex_name(*scope)


def test_close_drops_only_acquirers_handle_once():
    from winact_mcp.backends.desktop_owner import acquire_desktop_owner

    api = Mock()
    api.scope.return_value = ("S-1-5-21-123", 4, "station", "desktop")
    api.create.return_value = (23, False)
    with acquire_desktop_owner(api) as owner:
        api.close.assert_not_called()
    owner.close()
    api.close.assert_called_once_with(23)


def test_collision_closes_reference_without_acquiring_or_releasing_mutex():
    from winact_mcp.backends.desktop_owner import (
        DesktopOwnerError,
        acquire_desktop_owner,
    )

    api = Mock()
    api.scope.return_value = ("S-1-5-21-123", 4, "station", "desktop")
    api.create.return_value = (81, True)
    with pytest.raises(DesktopOwnerError, match="^desktop_owner_busy$"):
        acquire_desktop_owner(api)
    api.close.assert_called_once_with(81)
    assert [call[0] for call in api.method_calls] == ["scope", "create", "close"]


@pytest.mark.parametrize("failure", ["scope", "create", "close"])
def test_os_errors_have_stable_data_free_text(failure):
    from winact_mcp.backends.desktop_owner import (
        DesktopOwnerError,
        acquire_desktop_owner,
    )

    api = Mock()
    api.scope.return_value = ("S-1-5-21-123", 4, "station", "desktop")
    api.create.return_value = (3, False)
    getattr(api, failure).side_effect = OSError("PRIVATE")
    with pytest.raises(DesktopOwnerError, match="^desktop_owner_unavailable$"):
        with acquire_desktop_owner(api):
            pass
    if failure != "close":
        api.close.assert_not_called()


@pytest.mark.skipif(
    sys.platform != "win32", reason="requires Windows named kernel objects"
)
def test_windows_other_process_refused_then_allowed_after_close():
    from winact_mcp.backends.desktop_owner import acquire_desktop_owner

    code = """
from winact_mcp.backends.desktop_owner import DesktopOwnerError, acquire_desktop_owner
try:
    with acquire_desktop_owner():
        pass
except DesktopOwnerError as exc:
    print(str(exc))
    raise SystemExit(2)
"""
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[2] / "src"))

    def contender():
        return subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            timeout=20,
            env=env,
        )

    with acquire_desktop_owner():
        blocked = contender()
        assert (blocked.returncode, blocked.stdout.strip()) == (2, "desktop_owner_busy")
    available = contender()
    assert available.returncode == 0, available.stderr


@pytest.mark.parametrize("error,existing", [(0, False), (183, True), (6, None)])
def test_win32_create_checks_result_and_last_error(error, existing):
    from winact_mcp.backends.desktop_owner import (
        DesktopOwnerError,
        _WindowsMutexAPI,
    )

    api = _WindowsMutexAPI.__new__(_WindowsMutexAPI)
    api._ctypes = Mock()
    api._ctypes.get_last_error.return_value = error
    api._create = Mock(return_value=91)
    api._close = Mock(return_value=True)
    if existing is None:
        with pytest.raises(DesktopOwnerError, match="^desktop_owner_unavailable$"):
            api.create("scope")
        api._close.assert_called_once_with(91)
    else:
        assert api.create("scope") == (91, existing)
        api._close.assert_not_called()
    api._ctypes.set_last_error.assert_called_once_with(0)
    api._create.assert_called_once_with(None, False, "scope")
