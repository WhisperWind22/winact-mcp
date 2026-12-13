from __future__ import annotations

import importlib
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from winact_mcp.core.safe_input import SafeInputError, read_absolute_file

_STRICT_WINDOWS_GATE_ENV = "WINACT_MCP_STRICT_WINDOWS_GATE"


class FakeWindowsReadApi:
    def __init__(
        self,
        payload: bytes = b"payload",
        *,
        reparse_name: str | None = None,
        reported_size: int | None = None,
        leaf_inspect_result: tuple[bool, bool] | None = None,
    ) -> None:
        self.payload = payload
        self.reparse_name = reparse_name
        self.reported_size = len(payload) if reported_size is None else reported_size
        self.leaf_inspect_result = leaf_inspect_result
        self.calls: list[tuple[Any, ...]] = []
        self.closed: list[object] = []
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
        return True, name == self.reparse_name

    def open_read_leaf(self, parent: object, name: str) -> object:
        self.calls.append(("open_read_leaf", parent, name))
        return f"leaf:{name}"

    def inspect_leaf(self, handle: object) -> tuple[bool, bool]:
        if self.leaf_inspect_result is not None:
            return self.leaf_inspect_result
        name = str(handle).split(":")[-1]
        return True, name == self.reparse_name

    def file_size(self, handle: object) -> int:
        self.calls.append(("file_size", handle))
        return self.reported_size

    def read_bounded(self, handle: object, max_bytes: int) -> bytes:
        self.calls.append(("read_bounded", handle, max_bytes))
        return self.payload[: max_bytes + 1]

    def close(self, handle: object) -> None:
        self.closed.append(handle)


def _read(
    tmp_path: Path, api: FakeWindowsReadApi, *, max_bytes: int = 16
) -> tuple[bytes, int]:
    module = importlib.import_module("winact_mcp.core._win32_safe_input")
    return module.read_windows_file(
        tmp_path, ("nested", "data.bin"), max_bytes=max_bytes, api=api
    )


def test_windows_safe_input_import_has_no_native_side_effects_off_windows() -> None:
    if os.name == "nt":
        pytest.skip("non-Windows import-safety assertion")
    sys.modules.pop("winact_mcp.core._win32_safe_input", None)
    before = set(sys.modules)

    importlib.import_module("winact_mcp.core._win32_safe_input")

    loaded = set(sys.modules) - before
    assert not any(name.endswith(("ntdll", "kernel32")) for name in loaded)


def test_safe_input_dispatch_is_lazy_off_windows() -> None:
    if os.name == "nt":
        pytest.skip("non-Windows lazy-dispatch assertion")
    subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            (
                "import sys; sys.path.insert(0, 'src'); "
                "import winact_mcp.core.safe_input; "
                "assert 'winact_mcp.core._win32_safe_input' not in sys.modules"
            ),
        ],
        check=True,
        cwd=Path(__file__).parents[2],
    )


def test_injected_windows_api_walks_handles_and_reads_once(tmp_path: Path) -> None:
    api = FakeWindowsReadApi()

    data, stat_size = _read(tmp_path, api)

    assert data == b"payload"
    assert stat_size == 7
    assert ("open_directory", "root", "nested") in api.calls
    assert ("open_read_leaf", "dir:nested", "data.bin") in api.calls
    assert [call for call in api.calls if call[0] == "read_bounded"] == [
        ("read_bounded", "leaf:data.bin", 16)
    ]
    assert api.closed == ["leaf:data.bin", "dir:nested", "root"]


@pytest.mark.parametrize("reparse_name", ["nested", "data.bin"])
def test_injected_windows_api_rejects_reparse_components(
    tmp_path: Path, reparse_name: str
) -> None:
    api = FakeWindowsReadApi(reparse_name=reparse_name)

    with pytest.raises(SafeInputError) as raised:
        _read(tmp_path, api)

    assert raised.value.reason in {"unsafe_input_component", "unsafe_input_leaf"}
    assert "root" in api.closed


def test_injected_windows_api_bounds_growth_after_size_check(tmp_path: Path) -> None:
    api = FakeWindowsReadApi(b"12345", reported_size=4)

    with pytest.raises(SafeInputError) as raised:
        _read(tmp_path, api, max_bytes=4)

    assert raised.value.reason == "too_large"
    assert raised.value.observed_bytes == 5


def test_injected_windows_api_rejects_directory_leaf_as_not_file(
    tmp_path: Path,
) -> None:
    api = FakeWindowsReadApi(leaf_inspect_result=(False, False))

    with pytest.raises(SafeInputError) as raised:
        _read(tmp_path, api)

    assert raised.value.reason == "not_file"


def test_windows_read_leaf_defers_type_rejection_to_handle_inspection() -> None:
    module = importlib.import_module("winact_mcp.core._win32_safe_input")
    calls: list[tuple[object, str, dict[str, object]]] = []

    class RelativeOpenSpy:
        def _relative_open(self, parent: object, name: str, **kwargs: object) -> object:
            calls.append((parent, name, kwargs))
            return "leaf"

    result = module._CtypesWindowsReadApi.open_read_leaf(
        RelativeOpenSpy(), "parent", "candidate"
    )

    assert result == "leaf"
    assert calls == [
        (
            "parent",
            "candidate",
            {"disposition": 1, "directory": None, "read": True},
        )
    ]


def test_injected_unknown_inspection_result_fails_closed(tmp_path: Path) -> None:
    api = FakeWindowsReadApi()
    api.inspect_result = "unknown"

    with pytest.raises(SafeInputError) as raised:
        _read(tmp_path, api)

    assert raised.value.reason == "unsupported_safe_input"
    assert api.closed == ["root"]


def _capability_unavailable(reason: str) -> None:
    if os.environ.get(_STRICT_WINDOWS_GATE_ENV) == "1":
        pytest.fail(reason)
    pytest.skip(reason)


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
def test_real_windows_safe_input_rejects_leaf_symlink(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"outside")
    link = root / "data.bin"
    try:
        link.symlink_to(outside)
    except OSError as exc:
        _capability_unavailable(
            f"symlink creation privilege unavailable: {getattr(exc, 'winerror', None)}"
        )

    with pytest.raises(SafeInputError) as raised:
        read_absolute_file([root], link, max_bytes=16)
    assert raised.value.reason == "unsafe_input_leaf"


@pytest.mark.skipif(os.name != "nt", reason="requires real Windows reparse APIs")
def test_real_windows_safe_input_rejects_parent_junction(tmp_path: Path) -> None:
    root = tmp_path / "root"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (outside / "data.bin").write_bytes(b"outside")
    junction = root / "nested"
    _create_junction(junction, outside)

    try:
        with pytest.raises(SafeInputError) as raised:
            read_absolute_file([root], junction / "data.bin", max_bytes=16)
        assert raised.value.reason == "unsafe_input_component"
    finally:
        if junction.exists():
            junction.rmdir()


@pytest.mark.skipif(os.name != "nt", reason="requires real Windows handle APIs")
def test_real_windows_parent_handle_survives_parent_swap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    parent = root / "nested"
    retained = root / "retained"
    outside = tmp_path / "outside"
    parent.mkdir(parents=True)
    outside.mkdir()
    (parent / "data.bin").write_bytes(b"inside")
    (outside / "data.bin").write_bytes(b"outside")

    module = importlib.import_module("winact_mcp.core._win32_safe_input")
    api_type = module._CtypesWindowsReadApi
    original = api_type.open_read_leaf
    swapped = False

    def swap_then_open(self, handle: object, name: str) -> object:
        nonlocal swapped
        if not swapped:
            parent.rename(retained)
            _create_junction(parent, outside)
            swapped = True
        return original(self, handle, name)

    monkeypatch.setattr(api_type, "open_read_leaf", swap_then_open)
    try:
        result = read_absolute_file([root], parent / "data.bin", max_bytes=16)
        assert result.data == b"inside"
        assert swapped is True
    finally:
        if parent.exists():
            parent.rmdir()


@pytest.mark.skipif(os.name != "nt", reason="requires real Windows handle APIs")
def test_real_windows_leaf_handle_survives_leaf_swap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    target = root / "data.bin"
    retained = root / "retained.bin"
    outside = tmp_path / "outside.bin"
    target.write_bytes(b"inside")
    outside.write_bytes(b"outside")

    module = importlib.import_module("winact_mcp.core._win32_safe_input")
    api_type = module._CtypesWindowsReadApi
    original = api_type.read_bounded
    swapped = False

    def swap_then_read(self, handle: object, max_bytes: int) -> bytes:
        nonlocal swapped
        if not swapped:
            target.rename(retained)
            try:
                target.symlink_to(outside)
            except OSError as exc:
                _capability_unavailable(
                    "symlink creation privilege unavailable: "
                    f"{getattr(exc, 'winerror', None)}"
                )
            swapped = True
        return original(self, handle, max_bytes)

    monkeypatch.setattr(api_type, "read_bounded", swap_then_read)
    try:
        result = read_absolute_file([root], target, max_bytes=16)
        assert result.data == b"inside"
        assert swapped is True
    finally:
        if target.is_symlink():
            target.unlink()
