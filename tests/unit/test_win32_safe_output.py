from __future__ import annotations

import importlib
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from winact_mcp.core.safe_output import PreparedOutput, SafeOutputError

_STRICT_WINDOWS_GATE_ENV = "WINACT_MCP_STRICT_WINDOWS_GATE"


class FakeWindowsApi:
    def __init__(self, *, reparse_name: str | None = None) -> None:
        self.reparse_name = reparse_name
        self.calls: list[tuple[Any, ...]] = []
        self.existing: dict[str, str] = {}
        self.closed: list[object] = []
        self.close_attempts: list[object] = []
        self.fail_close: set[object] = set()
        self.fail_delete = False
        self.inspect_result: object | None = None

    def open_root(self, path: Path) -> object:
        self.calls.append(("open_root", path))
        return "root"

    def validate_local_filesystem(self, handle: object, path: Path) -> None:
        self.calls.append(("validate_local_filesystem", handle, path))

    def open_directory(self, parent: object, name: str) -> object:
        self.calls.append(("open_directory", parent, name))
        return f"dir:{name}"

    def inspect(self, handle: object) -> tuple[bool, bool]:
        if self.inspect_result is not None:
            return self.inspect_result  # type: ignore[return-value]
        name = str(handle).split(":")[-1]
        return (str(handle).startswith("dir") or handle == "root", name == self.reparse_name)

    def open_leaf(self, parent: object, name: str) -> object | None:
        self.calls.append(("open_leaf", parent, name))
        kind = self.existing.get(name)
        return None if kind is None else f"leaf:{name}:{kind}"

    def inspect_leaf(self, handle: object) -> tuple[bool, bool]:
        kind = str(handle).rsplit(":", 1)[-1]
        return kind == "regular", kind == "reparse"

    def create_stage(self, parent: object, name: str) -> object:
        self.calls.append(("create_stage", parent, name))
        return f"stage:{name}"

    def write_all(self, handle: object, payload: memoryview) -> None:
        self.calls.append(("write_all", handle, bytes(payload)))

    def flush(self, handle: object) -> None:
        self.calls.append(("flush", handle))

    def rename(
        self, handle: object, parent: object, destination: str, *, replace: bool
    ) -> None:
        self.calls.append(("rename", handle, parent, destination, replace))

    def delete(self, handle: object) -> None:
        self.calls.append(("delete", handle))
        if self.fail_delete:
            raise OSError("delete failed")

    def close(self, handle: object) -> None:
        self.close_attempts.append(handle)
        if handle in self.fail_close:
            raise OSError("close failed")
        self.closed.append(handle)


def _prepare(
    tmp_path: Path, api: FakeWindowsApi, *, replace: bool = False
) -> Any:
    module = importlib.import_module("winact_mcp.core._win32_safe_output")
    backend = module.prepare_windows_output(
        tmp_path, ("nested", "result.bin"), replace=replace, api=api
    )
    return PreparedOutput(tmp_path / "nested" / "result.bin", backend)


def test_windows_module_import_does_not_load_native_libraries_off_windows() -> None:
    if os.name == "nt":
        pytest.skip("non-Windows import-safety assertion")
    sys.modules.pop("winact_mcp.core._win32_safe_output", None)
    before = set(sys.modules)

    importlib.import_module("winact_mcp.core._win32_safe_output")

    loaded = set(sys.modules) - before
    assert not any(name.endswith(("ntdll", "kernel32")) for name in loaded)


def test_windows_module_import_never_calls_windll_off_windows() -> None:
    if os.name == "nt":
        pytest.skip("non-Windows WinDLL guard assertion")
    script = (
        "import ctypes,sys; calls=[]; "
        "ctypes.WinDLL=lambda *a,**k: calls.append((a,k)); "
        "sys.path.insert(0, 'src'); "
        "import winact_mcp.core._win32_safe_output; "
        "assert calls == [], calls"
    )
    subprocess.run(
        [sys.executable, "-I", "-c", script],
        check=True,
        cwd=Path(__file__).parents[2],
    )


def test_safe_output_dispatch_does_not_import_windows_backend_off_windows() -> None:
    if os.name == "nt":
        pytest.skip("non-Windows lazy-dispatch assertion")
    completed = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            (
                "import sys; sys.path.insert(0, 'src'); "
                "import winact_mcp.core.safe_output; "
                "assert 'winact_mcp.core._win32_safe_output' not in sys.modules"
            ),
        ],
        check=True,
        cwd=Path(__file__).parents[2],
    )
    assert completed.returncode == 0


def test_injected_api_walks_components_and_commits_handle_relative(
    tmp_path: Path,
) -> None:
    api = FakeWindowsApi()
    reservation = _prepare(tmp_path, api, replace=True)

    reservation.commit_bytes(b"payload")

    assert ("open_directory", "root", "nested") in api.calls
    rename = next(call for call in api.calls if call[0] == "rename")
    assert rename[2:] == ("dir:nested", "result.bin", True)
    assert any(call[0] == "flush" for call in api.calls)
    assert "root" in api.closed
    assert "dir:nested" in api.closed


def test_injected_api_rejects_reparse_parent_and_closes_handles(
    tmp_path: Path,
) -> None:
    api = FakeWindowsApi(reparse_name="nested")

    with pytest.raises(SafeOutputError) as raised:
        _prepare(tmp_path, api)

    assert raised.value.reason == "unsafe_output_component"
    assert "root" in api.closed
    assert "dir:nested" in api.closed


def test_injected_preparation_preserves_primary_and_attempts_every_close(
    tmp_path: Path,
) -> None:
    api = FakeWindowsApi(reparse_name="nested")
    api.fail_close.add("dir:nested")

    with pytest.raises(SafeOutputError) as raised:
        _prepare(tmp_path, api)

    assert raised.value.reason == "unsafe_output_component"
    assert api.close_attempts == ["dir:nested", "root"]


def test_injected_unknown_inspection_result_fails_closed(tmp_path: Path) -> None:
    api = FakeWindowsApi()
    api.inspect_result = "unknown"

    with pytest.raises(SafeOutputError) as raised:
        _prepare(tmp_path, api)

    assert raised.value.reason == "unsupported_safe_output"
    assert api.close_attempts == ["root"]


@pytest.mark.parametrize("kind", ["reparse", "directory", "other"])
def test_injected_api_rejects_unsafe_existing_leaf(
    tmp_path: Path, kind: str
) -> None:
    api = FakeWindowsApi()
    api.existing["result.bin"] = kind

    with pytest.raises(SafeOutputError) as raised:
        _prepare(tmp_path, api, replace=True)

    assert raised.value.reason == "unsafe_destination"


def test_injected_create_new_rejects_existing_regular_leaf(tmp_path: Path) -> None:
    api = FakeWindowsApi()
    api.existing["result.bin"] = "regular"

    with pytest.raises(SafeOutputError) as raised:
        _prepare(tmp_path, api, replace=False)

    assert raised.value.reason == "destination_exists"


def test_injected_commit_failure_deletes_stage_and_closes_handles(
    tmp_path: Path,
) -> None:
    class FailingApi(FakeWindowsApi):
        def rename(
            self, handle: object, parent: object, destination: str, *, replace: bool
        ) -> None:
            raise OSError("rename failed")

    api = FailingApi()
    reservation = _prepare(tmp_path, api)

    with pytest.raises(SafeOutputError) as raised:
        reservation.commit_bytes(b"payload")

    assert raised.value.reason == "output_commit_failed"
    assert any(call[0] == "delete" for call in api.calls)
    assert "root" in api.closed
    assert "dir:nested" in api.closed


def test_injected_primary_commit_error_survives_all_cleanup_failures(
    tmp_path: Path,
) -> None:
    class FailingApi(FakeWindowsApi):
        def rename(
            self, handle: object, parent: object, destination: str, *, replace: bool
        ) -> None:
            raise OSError("rename failed")

    api = FailingApi()
    reservation = _prepare(tmp_path, api)
    api.fail_delete = True
    api.fail_close.update({"root", "dir:nested"})

    with pytest.raises(SafeOutputError) as raised:
        reservation.commit_bytes(b"payload")

    assert raised.value.reason == "output_commit_failed"
    stage_name = next(call[2] for call in api.calls if call[0] == "create_stage")
    stage = f"stage:{stage_name}"
    assert ("delete", stage) in api.calls
    assert stage in api.close_attempts
    assert "dir:nested" in api.close_attempts
    assert "root" in api.close_attempts


def test_injected_post_rename_close_failure_is_sanitized_and_published(
    tmp_path: Path,
) -> None:
    class PublishedCloseFailApi(FakeWindowsApi):
        def close(self, handle: object) -> None:
            self.close_attempts.append(handle)
            if str(handle).startswith("stage:"):
                raise OSError("published handle close failed")
            self.closed.append(handle)

    api = PublishedCloseFailApi()
    reservation = _prepare(tmp_path, api)

    with pytest.raises(SafeOutputError) as raised:
        reservation.commit_bytes(b"payload")

    assert raised.value.reason == "output_cleanup_failed"
    assert raised.value.published is True
    assert not any(call[0] == "delete" for call in api.calls)
    assert "dir:nested" in api.close_attempts
    assert "root" in api.close_attempts


def test_injected_commit_rejects_leaf_changed_to_reparse(tmp_path: Path) -> None:
    api = FakeWindowsApi()
    reservation = _prepare(tmp_path, api, replace=True)
    api.existing["result.bin"] = "reparse"

    with pytest.raises(SafeOutputError) as raised:
        reservation.commit_bytes(b"payload")

    assert raised.value.reason == "unsafe_destination"
    assert not any(call[0] == "rename" for call in api.calls)
    assert any(call[0] == "delete" for call in api.calls)


def _capability_unavailable(reason: str) -> None:
    if os.environ.get(_STRICT_WINDOWS_GATE_ENV) == "1":
        pytest.fail(reason)
    pytest.skip(reason)


def test_strict_windows_gate_turns_capability_skip_into_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(_STRICT_WINDOWS_GATE_ENV, "1")
    with pytest.raises(pytest.fail.Exception):
        _capability_unavailable("injected capability failure")


def test_default_windows_gate_capability_failure_skips(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(_STRICT_WINDOWS_GATE_ENV, raising=False)
    with pytest.raises(pytest.skip.Exception):
        _capability_unavailable("injected capability failure")


def test_strict_windows_gate_fails_junction_setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FailedCommand:
        returncode = 1

    monkeypatch.setenv(_STRICT_WINDOWS_GATE_ENV, "1")
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: FailedCommand())

    with pytest.raises(pytest.fail.Exception):
        _create_junction(tmp_path / "junction", tmp_path / "target")


@pytest.mark.skipif(os.name != "nt", reason="requires real Windows reparse APIs")
def test_real_windows_target_symlink_is_rejected(tmp_path: Path) -> None:
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"safe")
    link = tmp_path / "result.bin"
    try:
        link.symlink_to(outside)
    except OSError as exc:
        _capability_unavailable(
            f"symlink creation privilege unavailable: {getattr(exc, 'winerror', None)}"
        )

    from winact_mcp.core.safe_output import (
        OutputMode,
        prepare_relative_output,
    )

    with pytest.raises(SafeOutputError):
        prepare_relative_output(tmp_path, "result.bin", OutputMode.UPSERT_REGULAR)
    assert outside.read_bytes() == b"safe"


def _create_junction(link: Path, target: Path) -> None:
    try:
        completed = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            text=True,
            capture_output=True,
        )
    except OSError as exc:
        _capability_unavailable(f"junction setup unavailable: {exc}")
        return
    if completed.returncode != 0:
        _capability_unavailable("junction creation capability unavailable")


@pytest.mark.skipif(os.name != "nt", reason="requires real Windows reparse APIs")
def test_real_windows_parent_junction_is_rejected(tmp_path: Path) -> None:
    root = tmp_path / "root"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    junction = root / "nested"
    _create_junction(junction, outside)

    from winact_mcp.core.safe_output import OutputMode, prepare_relative_output

    try:
        with pytest.raises(SafeOutputError) as raised:
            prepare_relative_output(
                root, "nested/result.bin", OutputMode.CREATE_NEW
            )
        assert raised.value.reason == "unsafe_output_component"
    finally:
        if junction.exists():
            junction.rmdir()


@pytest.mark.skipif(os.name != "nt", reason="requires real Windows reparse APIs")
@pytest.mark.parametrize("mode", ["create_new", "upsert_regular"])
def test_real_windows_parent_swap_remains_handle_confined(
    tmp_path: Path, mode: str
) -> None:
    root = tmp_path / "root"
    parent = root / "nested"
    retained = root / "retained"
    outside = tmp_path / "outside"
    parent.mkdir(parents=True)
    outside.mkdir()

    from winact_mcp.core.safe_output import OutputMode, prepare_relative_output

    selected_mode = OutputMode(mode)
    if selected_mode is OutputMode.UPSERT_REGULAR:
        (parent / "result.bin").write_bytes(b"old")
    reservation = None
    try:
        reservation = prepare_relative_output(root, "nested/result.bin", selected_mode)
        parent.rename(retained)
        _create_junction(parent, outside)
        reservation.commit_bytes(b"anchored")
        assert (retained / "result.bin").read_bytes() == b"anchored"
        assert not (outside / "result.bin").exists()
    finally:
        if reservation is not None:
            reservation.abort()
        if parent.exists():
            parent.rmdir()
