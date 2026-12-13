"""Strict Windows handle-relative backend for prepared output.

Native libraries are loaded only when ``_CtypesWindowsApi`` is instantiated on
Windows.  Importing this module on another platform has no native side effects.
"""

from __future__ import annotations

import os
import secrets
from pathlib import Path
from typing import Any, Protocol

from winact_mcp.core.safe_output import SafeOutputError

_FILE_ATTRIBUTE_DIRECTORY = 0x10
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
_STAGE_PREFIX = ".safe-output-"


class _WindowsApiProtocol(Protocol):
    def open_root(self, path: Path) -> object: ...

    def validate_local_filesystem(self, handle: object, path: Path) -> None: ...

    def open_directory(self, parent: object, name: str) -> object: ...

    def inspect(self, handle: object) -> tuple[bool, bool]: ...

    def open_leaf(self, parent: object, name: str) -> object | None: ...

    def inspect_leaf(self, handle: object) -> tuple[bool, bool]: ...

    def create_stage(self, parent: object, name: str) -> object: ...

    def write_all(self, handle: object, payload: memoryview) -> None: ...

    def flush(self, handle: object) -> None: ...

    def rename(
        self, handle: object, parent: object, destination: str, *, replace: bool
    ) -> None: ...

    def delete(self, handle: object) -> None: ...

    def close(self, handle: object) -> None: ...


def _error_status(error: BaseException) -> int | None:
    winerror = getattr(error, "winerror", None)
    if isinstance(winerror, int):
        return winerror
    errno = getattr(error, "errno", None)
    return errno if isinstance(errno, int) else None


def _cleanup_error(error: BaseException, *, published: bool) -> SafeOutputError:
    return SafeOutputError(
        "output_cleanup_failed",
        status=_error_status(error),
        published=published,
    )


def _add_cleanup_note(primary: BaseException, cleanup: BaseException) -> None:
    primary.add_note(f"secondary safe-output cleanup failure: {cleanup}")


def _inspection_result(result: object) -> tuple[bool, bool]:
    if (
        not isinstance(result, tuple)
        or len(result) != 2
        or type(result[0]) is not bool
        or type(result[1]) is not bool
    ):
        raise SafeOutputError("unsupported_safe_output")
    return result


def _close_handles(
    api: _WindowsApiProtocol,
    handles: list[object],
    *,
    published: bool,
) -> SafeOutputError | None:
    first_error: SafeOutputError | None = None
    while handles:
        handle = handles.pop()
        try:
            api.close(handle)
        except Exception as exc:
            cleanup = _cleanup_error(exc, published=published)
            if first_error is None:
                first_error = cleanup
            else:
                _add_cleanup_note(first_error, cleanup)
    return first_error


class _WindowsReservation:
    __slots__ = (
        "_api",
        "_handles",
        "_parent",
        "_leaf",
        "_replace",
        "_stage",
        "_published",
    )

    def __init__(
        self,
        api: _WindowsApiProtocol,
        handles: list[object],
        parent: object,
        leaf: str,
        *,
        replace: bool,
    ) -> None:
        self._api = api
        self._handles = handles
        self._parent = parent
        self._leaf = leaf
        self._replace = replace
        self._stage: object | None = None
        self._published = False

    def commit_bytes(self, payload: bytes | bytearray | memoryview) -> int:
        try:
            view = memoryview(payload).cast("B")
        except (TypeError, ValueError) as exc:
            raise SafeOutputError("invalid_output_payload") from exc
        try:
            for _ in range(32):
                stage_name = f"{_STAGE_PREFIX}{secrets.token_hex(12)}"
                try:
                    self._stage = self._api.create_stage(self._parent, stage_name)
                    break
                except FileExistsError:
                    continue
            if self._stage is None:
                raise SafeOutputError("output_stage_failed")
            self._api.write_all(self._stage, view)
            self._api.flush(self._stage)
            current_leaf = self._api.open_leaf(self._parent, self._leaf)
            if current_leaf is not None:
                primary: BaseException | None = None
                try:
                    is_regular, is_reparse = _inspection_result(
                        self._api.inspect_leaf(current_leaf)
                    )
                    if not is_regular or is_reparse:
                        raise SafeOutputError("unsafe_destination")
                    if not self._replace:
                        raise SafeOutputError("destination_exists")
                except BaseException as caught:
                    primary = caught
                try:
                    self._api.close(current_leaf)
                except Exception as exc:
                    cleanup = _cleanup_error(exc, published=False)
                    if primary is None:
                        primary = cleanup
                    else:
                        _add_cleanup_note(primary, cleanup)
                if primary is not None:
                    raise primary
            self._api.rename(
                self._stage, self._parent, self._leaf, replace=self._replace
            )
            self._published = True
            published_handle = self._stage
            self._stage = None
            self._handles.append(published_handle)
            try:
                self._api.close(published_handle)
            except Exception:
                pass
            else:
                self._handles.pop()
            return len(view)
        except SafeOutputError:
            raise
        except Exception as exc:
            raise SafeOutputError(
                "output_commit_failed", status=_error_status(exc)
            ) from exc

    def abort(self) -> None:
        first_error: SafeOutputError | None = None
        if self._stage is not None:
            stage = self._stage
            try:
                self._api.delete(stage)
            except Exception as exc:
                first_error = _cleanup_error(exc, published=self._published)
            try:
                self._api.close(stage)
            except Exception as exc:
                cleanup = _cleanup_error(exc, published=self._published)
                if first_error is None:
                    first_error = cleanup
                else:
                    _add_cleanup_note(first_error, cleanup)
            self._stage = None
        handles_error = _close_handles(
            self._api, self._handles, published=self._published
        )
        if first_error is None:
            first_error = handles_error
        elif handles_error is not None:
            _add_cleanup_note(first_error, handles_error)
        if first_error is not None:
            raise first_error


def _reject_path_form(path: Path) -> None:
    raw = str(path)
    if raw.startswith(("\\\\", "//", "\\?\\", "\\.\\")):
        raise SafeOutputError("unsupported_output_root")


def prepare_windows_output(
    root: Path,
    components: tuple[str, ...],
    *,
    replace: bool,
    api: _WindowsApiProtocol | None = None,
) -> _WindowsReservation:
    _reject_path_form(root)
    selected_api = api if api is not None else _CtypesWindowsApi()
    handles: list[object] = []
    try:
        current = selected_api.open_root(root)
        handles.append(current)
        selected_api.validate_local_filesystem(current, root)
        is_directory, is_reparse = _inspection_result(selected_api.inspect(current))
        if not is_directory or is_reparse:
            raise SafeOutputError("unsafe_output_root")
        for component in components[:-1]:
            try:
                current = selected_api.open_directory(current, component)
            except FileNotFoundError as exc:
                raise SafeOutputError("missing_output_parent") from exc
            handles.append(current)
            is_directory, is_reparse = _inspection_result(
                selected_api.inspect(current)
            )
            if not is_directory or is_reparse:
                raise SafeOutputError("unsafe_output_component")

        leaf = selected_api.open_leaf(current, components[-1])
        if leaf is not None:
            handles.append(leaf)
            is_regular, is_reparse = _inspection_result(
                selected_api.inspect_leaf(leaf)
            )
            if not is_regular or is_reparse:
                raise SafeOutputError("unsafe_destination")
            if not replace:
                raise SafeOutputError("destination_exists")
            leaf_handle = handles.pop()
            try:
                selected_api.close(leaf_handle)
            except Exception as exc:
                raise _cleanup_error(exc, published=False) from exc
        return _WindowsReservation(
            selected_api, handles, current, components[-1], replace=replace
        )
    except BaseException as caught:
        if isinstance(caught, SafeOutputError) or not isinstance(caught, Exception):
            primary = caught
        else:
            primary = SafeOutputError(
                "output_inspection_failed", status=_error_status(caught)
            )
            primary.__cause__ = caught
        cleanup = _close_handles(selected_api, handles, published=False)
        if cleanup is not None:
            _add_cleanup_note(primary, cleanup)
        raise primary


class _CtypesWindowsApi:
    """Small lazy binding around NT handle-relative file operations."""

    def __init__(self) -> None:
        if os.name != "nt":
            raise SafeOutputError("unsupported_safe_output")

        import ctypes as ctypes_module
        from ctypes import wintypes as wintypes_module

        self.ctypes: Any = ctypes_module
        self.wintypes: Any = wintypes_module
        self.kernel32 = self.ctypes.WinDLL("kernel32", use_last_error=True)
        self.ntdll = self.ctypes.WinDLL("ntdll")
        self._define_types()
        self._bind()

    def _define_types(self) -> None:
        ctypes = self.ctypes
        wintypes = self.wintypes

        class UNICODE_STRING(ctypes.Structure):  # type: ignore[name-defined, misc]
            _fields_ = [
                ("Length", wintypes.USHORT),
                ("MaximumLength", wintypes.USHORT),
                ("Buffer", wintypes.LPWSTR),
            ]

        class OBJECT_ATTRIBUTES(ctypes.Structure):  # type: ignore[name-defined, misc]
            _fields_ = [
                ("Length", wintypes.ULONG),
                ("RootDirectory", wintypes.HANDLE),
                ("ObjectName", ctypes.POINTER(UNICODE_STRING)),
                ("Attributes", wintypes.ULONG),
                ("SecurityDescriptor", wintypes.LPVOID),
                ("SecurityQualityOfService", wintypes.LPVOID),
            ]

        class IO_STATUS_BLOCK(ctypes.Structure):  # type: ignore[name-defined, misc]
            _fields_ = [("Status", ctypes.c_ssize_t), ("Information", ctypes.c_size_t)]

        class BY_HANDLE_FILE_INFORMATION(ctypes.Structure):  # type: ignore[name-defined, misc]
            _fields_ = [
                ("dwFileAttributes", wintypes.DWORD),
                ("ftCreationTime", wintypes.FILETIME),
                ("ftLastAccessTime", wintypes.FILETIME),
                ("ftLastWriteTime", wintypes.FILETIME),
                ("dwVolumeSerialNumber", wintypes.DWORD),
                ("nFileSizeHigh", wintypes.DWORD),
                ("nFileSizeLow", wintypes.DWORD),
                ("nNumberOfLinks", wintypes.DWORD),
                ("nFileIndexHigh", wintypes.DWORD),
                ("nFileIndexLow", wintypes.DWORD),
            ]

        self.UNICODE_STRING = UNICODE_STRING
        self.OBJECT_ATTRIBUTES = OBJECT_ATTRIBUTES
        self.IO_STATUS_BLOCK = IO_STATUS_BLOCK
        self.BY_HANDLE_FILE_INFORMATION = BY_HANDLE_FILE_INFORMATION

    def _bind(self) -> None:
        ctypes = self.ctypes
        wintypes = self.wintypes
        self.CreateFileW = self.kernel32.CreateFileW
        self.CreateFileW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        ]
        self.CreateFileW.restype = wintypes.HANDLE
        self.CloseHandle = self.kernel32.CloseHandle
        self.CloseHandle.argtypes = [wintypes.HANDLE]
        self.CloseHandle.restype = wintypes.BOOL
        self.GetFileInformationByHandle = self.kernel32.GetFileInformationByHandle
        self.GetFileInformationByHandle.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(self.BY_HANDLE_FILE_INFORMATION),
        ]
        self.GetFileInformationByHandle.restype = wintypes.BOOL
        self.GetFileType = self.kernel32.GetFileType
        self.GetFileType.argtypes = [wintypes.HANDLE]
        self.GetFileType.restype = wintypes.DWORD
        self.WriteFile = self.kernel32.WriteFile
        self.WriteFile.argtypes = [
            wintypes.HANDLE,
            wintypes.LPCVOID,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            wintypes.LPVOID,
        ]
        self.WriteFile.restype = wintypes.BOOL
        self.ReadFile = self.kernel32.ReadFile
        self.ReadFile.argtypes = [
            wintypes.HANDLE,
            wintypes.LPVOID,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            wintypes.LPVOID,
        ]
        self.ReadFile.restype = wintypes.BOOL
        self.FlushFileBuffers = self.kernel32.FlushFileBuffers
        self.FlushFileBuffers.argtypes = [wintypes.HANDLE]
        self.FlushFileBuffers.restype = wintypes.BOOL
        self.GetVolumeInformationByHandleW = getattr(
            self.kernel32, "GetVolumeInformationByHandleW", None
        )
        if self.GetVolumeInformationByHandleW is not None:
            self.GetVolumeInformationByHandleW.argtypes = [
                wintypes.HANDLE,
                wintypes.LPWSTR,
                wintypes.DWORD,
                ctypes.POINTER(wintypes.DWORD),
                ctypes.POINTER(wintypes.DWORD),
                ctypes.POINTER(wintypes.DWORD),
                wintypes.LPWSTR,
                wintypes.DWORD,
            ]
            self.GetVolumeInformationByHandleW.restype = wintypes.BOOL
        self.GetVolumePathNameW = self.kernel32.GetVolumePathNameW
        self.GetVolumePathNameW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.LPWSTR,
            wintypes.DWORD,
        ]
        self.GetVolumePathNameW.restype = wintypes.BOOL
        self.GetDriveTypeW = self.kernel32.GetDriveTypeW
        self.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
        self.GetDriveTypeW.restype = wintypes.UINT

        self.NtCreateFile = self.ntdll.NtCreateFile
        self.NtCreateFile.argtypes = [
            ctypes.POINTER(wintypes.HANDLE),
            wintypes.ULONG,
            ctypes.POINTER(self.OBJECT_ATTRIBUTES),
            ctypes.POINTER(self.IO_STATUS_BLOCK),
            wintypes.LPVOID,
            wintypes.ULONG,
            wintypes.ULONG,
            wintypes.ULONG,
            wintypes.ULONG,
            wintypes.LPVOID,
            wintypes.ULONG,
        ]
        self.NtCreateFile.restype = ctypes.c_long
        self.NtSetInformationFile = self.ntdll.NtSetInformationFile
        self.NtSetInformationFile.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(self.IO_STATUS_BLOCK),
            wintypes.LPVOID,
            wintypes.ULONG,
            wintypes.ULONG,
        ]
        self.NtSetInformationFile.restype = ctypes.c_long
        self.RtlNtStatusToDosError = self.ntdll.RtlNtStatusToDosError
        self.RtlNtStatusToDosError.argtypes = [ctypes.c_long]
        self.RtlNtStatusToDosError.restype = wintypes.ULONG

    def _win_error(self) -> OSError:
        return self.ctypes.WinError(self.ctypes.get_last_error())

    def _raise_status(self, status: int) -> None:
        code = int(self.RtlNtStatusToDosError(status))
        error = OSError(code, "native safe-output operation failed")
        error.winerror = code  # type: ignore[attr-defined]
        raise error

    def open_root(self, path: Path) -> object:
        handle = self.CreateFileW(
            str(path),
            0x00000001 | 0x00000080,
            0x1 | 0x2 | 0x4,
            None,
            3,
            0x02000000 | 0x00200000,
            None,
        )
        if handle == self.wintypes.HANDLE(-1).value:
            raise self._win_error()
        return handle

    def validate_local_filesystem(self, handle: object, path: Path) -> None:
        if self.GetFileType(handle) != 1:
            raise SafeOutputError("unsupported_safe_output")
        volume_path = self.ctypes.create_unicode_buffer(32768)
        if not self.GetVolumePathNameW(str(path), volume_path, len(volume_path)):
            raise SafeOutputError("unsupported_safe_output")
        if self.GetDriveTypeW(volume_path.value) == 4:
            raise SafeOutputError("unsupported_output_root")
        getter = self.GetVolumeInformationByHandleW
        if getter is None:
            raise SafeOutputError("unsupported_safe_output")
        fs_name = self.ctypes.create_unicode_buffer(32)
        ok = getter(handle, None, 0, None, None, None, fs_name, len(fs_name))
        if not ok or fs_name.value.upper() not in {"NTFS", "REFS"}:
            raise SafeOutputError("unsupported_safe_output")

    def _relative_open(
        self,
        parent: object,
        name: str,
        *,
        disposition: int,
        directory: bool | None,
        write: bool = False,
        read: bool = False,
    ) -> object:
        ctypes = self.ctypes
        buffer = ctypes.create_unicode_buffer(name)
        encoded_length = len(name.encode("utf-16-le"))
        unicode_name = self.UNICODE_STRING(
            encoded_length, encoded_length + 2, ctypes.cast(buffer, self.wintypes.LPWSTR)
        )
        attributes = self.OBJECT_ATTRIBUTES(
            ctypes.sizeof(self.OBJECT_ATTRIBUTES),
            parent,
            ctypes.pointer(unicode_name),
            0x40,
            None,
            None,
        )
        result = self.wintypes.HANDLE()
        io_status = self.IO_STATUS_BLOCK()
        desired = 0x00000080 | 0x00100000
        if write:
            desired |= 0x00000002 | 0x00000100 | 0x00010000
        if read:
            desired |= 0x00000001
        options = 0x00200000 | 0x00000020
        if directory is True:
            options |= 0x00000001
        elif directory is False:
            options |= 0x00000040
        status = self.NtCreateFile(
            ctypes.byref(result),
            desired,
            ctypes.byref(attributes),
            ctypes.byref(io_status),
            None,
            0x80,
            0x1 | 0x2 | 0x4,
            disposition,
            options,
            None,
            0,
        )
        if status < 0:
            code = int(self.RtlNtStatusToDosError(status))
            if code in {2, 3}:
                raise FileNotFoundError(code, "safe-output entry not found")
            if code in {80, 183} and disposition == 2:
                raise FileExistsError(code, "safe-output stage collision")
            self._raise_status(status)
        return result

    def open_directory(self, parent: object, name: str) -> object:
        return self._relative_open(parent, name, disposition=1, directory=True)

    def open_leaf(self, parent: object, name: str) -> object | None:
        try:
            return self._relative_open(parent, name, disposition=1, directory=None)
        except FileNotFoundError:
            return None

    def open_read_leaf(self, parent: object, name: str) -> object:
        return self._relative_open(
            parent,
            name,
            disposition=1,
            directory=None,
            read=True,
        )

    def create_stage(self, parent: object, name: str) -> object:
        return self._relative_open(
            parent, name, disposition=2, directory=False, write=True
        )

    def _attributes(self, handle: object) -> int:
        info = self.BY_HANDLE_FILE_INFORMATION()
        if not self.GetFileInformationByHandle(handle, self.ctypes.byref(info)):
            raise self._win_error()
        return int(info.dwFileAttributes)

    def inspect(self, handle: object) -> tuple[bool, bool]:
        attrs = self._attributes(handle)
        return bool(attrs & _FILE_ATTRIBUTE_DIRECTORY), bool(
            attrs & _FILE_ATTRIBUTE_REPARSE_POINT
        )

    def inspect_leaf(self, handle: object) -> tuple[bool, bool]:
        attrs = self._attributes(handle)
        return not bool(attrs & _FILE_ATTRIBUTE_DIRECTORY), bool(
            attrs & _FILE_ATTRIBUTE_REPARSE_POINT
        )

    def file_size(self, handle: object) -> int:
        info = self.BY_HANDLE_FILE_INFORMATION()
        if not self.GetFileInformationByHandle(handle, self.ctypes.byref(info)):
            raise self._win_error()
        return (int(info.nFileSizeHigh) << 32) | int(info.nFileSizeLow)

    def read_bounded(self, handle: object, max_bytes: int) -> bytes:
        chunks: list[bytes] = []
        total = 0
        while total <= max_bytes:
            request = min(1024 * 1024, max_bytes + 1 - total)
            buffer = self.ctypes.create_string_buffer(request)
            bytes_read = self.wintypes.DWORD()
            if not self.ReadFile(
                handle,
                buffer,
                request,
                self.ctypes.byref(bytes_read),
                None,
            ):
                if self.ctypes.get_last_error() == 38:
                    break
                raise self._win_error()
            if bytes_read.value == 0:
                break
            chunk = bytes(buffer.raw[: int(bytes_read.value)])
            chunks.append(chunk)
            total += len(chunk)
            if total > max_bytes:
                break
        return b"".join(chunks)

    def write_all(self, handle: object, payload: memoryview) -> None:
        offset = 0
        while offset < len(payload):
            chunk = payload[offset : offset + 1024 * 1024]
            data = self.ctypes.create_string_buffer(bytes(chunk))
            written = self.wintypes.DWORD()
            if not self.WriteFile(
                handle,
                data,
                len(chunk),
                self.ctypes.byref(written),
                None,
            ):
                raise self._win_error()
            if written.value == 0:
                raise OSError(5, "short safe-output write")
            offset += int(written.value)

    def flush(self, handle: object) -> None:
        if not self.FlushFileBuffers(handle):
            raise self._win_error()

    def rename(
        self, handle: object, parent: object, destination: str, *, replace: bool
    ) -> None:
        ctypes = self.ctypes
        name_bytes = destination.encode("utf-16-le")
        pointer_size = ctypes.sizeof(self.wintypes.HANDLE)
        name_offset = 1
        name_offset = (name_offset + pointer_size - 1) & ~(pointer_size - 1)
        name_offset += pointer_size + ctypes.sizeof(self.wintypes.ULONG)
        buffer = ctypes.create_string_buffer(name_offset + len(name_bytes))
        ctypes.c_ubyte.from_buffer(buffer).value = 1 if replace else 0
        ctypes.cast(
            ctypes.addressof(buffer) + ((1 + pointer_size - 1) & ~(pointer_size - 1)),
            ctypes.POINTER(self.wintypes.HANDLE),
        )[0] = parent
        ctypes.cast(
            ctypes.addressof(buffer) + name_offset - ctypes.sizeof(self.wintypes.ULONG),
            ctypes.POINTER(self.wintypes.ULONG),
        )[0] = len(name_bytes)
        ctypes.memmove(ctypes.addressof(buffer) + name_offset, name_bytes, len(name_bytes))
        io_status = self.IO_STATUS_BLOCK()
        status = self.NtSetInformationFile(
            handle,
            ctypes.byref(io_status),
            buffer,
            len(buffer),
            10,
        )
        if status < 0:
            code = int(self.RtlNtStatusToDosError(status))
            if not replace and code in {80, 183}:
                raise SafeOutputError("destination_exists", status=code)
            self._raise_status(status)

    def delete(self, handle: object) -> None:
        flag = self.ctypes.c_ubyte(1)
        io_status = self.IO_STATUS_BLOCK()
        status = self.NtSetInformationFile(
            handle,
            self.ctypes.byref(io_status),
            self.ctypes.byref(flag),
            self.ctypes.sizeof(flag),
            13,
        )
        if status < 0:
            self._raise_status(status)

    def close(self, handle: object) -> None:
        if not self.CloseHandle(handle):
            raise self._win_error()


__all__ = ["prepare_windows_output"]
