"""One sealed pending transfer, independent of the installed binary."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Annotated, Callable

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat

_LIMIT = 32 * 1024 * 1024
_Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
_Operation = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]


class RecoveryEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    version: Annotated[int, Field(ge=1, le=1)] = 1
    operation_id: _Operation
    target: tuple[int, int]
    owner: str
    credential: _Digest
    prior_credential: _Digest | None = None
    expires_at: FiniteFloat
    # None means the transfer was armed, but only its quarantine survives.
    equipment_confirmation: str | None = None


class RecoveryJournal:
    def __init__(self, path: Path, seal: Callable[[bytes], bytes], unseal: Callable[[bytes], bytes]) -> None:
        self.path, self.seal, self.unseal = path, seal, unseal

    def load(self) -> RecoveryEntry | None:
        try:
            with self.path.open("rb") as handle:
                data = handle.read(_LIMIT + 1)
        except FileNotFoundError:
            return None
        if len(data) > _LIMIT:
            raise ValueError("recovery_journal_oversize")
        try:
            return RecoveryEntry.model_validate_json(self.unseal(data))
        except Exception:
            # Decrypted content must never reach a startup diagnostic.
            raise ValueError("recovery_journal_unreadable") from None

    def save(self, entry: RecoveryEntry) -> None:
        data = self.seal(entry.model_dump_json().encode())
        if len(data) > _LIMIT:
            raise ValueError("recovery_journal_oversize")
        with NamedTemporaryFile(dir=self.path.parent, delete=False) as handle:
            tmp = Path(handle.name)
            try:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            except BaseException:
                handle.close()
                tmp.unlink(missing_ok=True)
                raise
        try:
            os.replace(tmp, self.path)
        finally:
            tmp.unlink(missing_ok=True)

    def clear(self) -> None:
        self.path.unlink(missing_ok=True)


class _DataBlob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.c_void_p)]


class _WindowsDpapi:
    def __init__(self) -> None:
        load = getattr(ctypes, "WinDLL")
        crypt = load("crypt32", use_last_error=True)
        pointer = ctypes.POINTER(_DataBlob)
        self._protect = crypt.CryptProtectData
        self._protect.argtypes = [pointer, wintypes.LPCWSTR, pointer, ctypes.c_void_p,
                                  ctypes.c_void_p, wintypes.DWORD, pointer]
        self._protect.restype = wintypes.BOOL
        self._unprotect = crypt.CryptUnprotectData
        self._unprotect.argtypes = [pointer, ctypes.POINTER(wintypes.LPWSTR), pointer, ctypes.c_void_p,
                                    ctypes.c_void_p, wintypes.DWORD, pointer]
        self._unprotect.restype = wintypes.BOOL
        self._free = load("kernel32").LocalFree
        self._free.argtypes = [ctypes.c_void_p]
        self._free.restype = ctypes.c_void_p

    def _convert(self, data: bytes, protect: bool) -> bytes:
        buffer = ctypes.create_string_buffer(data)
        source = _DataBlob(len(data), ctypes.addressof(buffer))
        result = _DataBlob()
        convert = self._protect if protect else self._unprotect
        # UI forbidden; no LOCAL_MACHINE flag. Do not use a description containing user data.
        if not convert(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(result)):
            raise getattr(ctypes, "WinError")()
        try:
            return ctypes.string_at(result.data, result.size)
        finally:
            self._free(result.data)

    def seal(self, data: bytes) -> bytes:
        return self._convert(data, True)

    def unseal(self, data: bytes) -> bytes:
        return self._convert(data, False)


class WindowsRecoveryJournal(RecoveryJournal):
    """The interactive Windows account owns the journal and its DPAPI key."""

    def __init__(self) -> None:
        from importlib import import_module

        msvcrt = import_module("msvcrt")
        dpapi = _WindowsDpapi()

        root = Path(os.environ["LOCALAPPDATA"]) / "WinAct"
        root.mkdir(mode=0o700, exist_ok=True)
        self._lock = (root / "transfer-recovery.lock").open("a+b")
        try:
            self._lock.seek(0)
            msvcrt.locking(self._lock.fileno(), msvcrt.LK_NBLCK, 1)
        except BaseException:
            self._lock.close()
            raise
        super().__init__(root / "transfer-recovery.v1", dpapi.seal, dpapi.unseal)

    def close(self) -> None:
        self._lock.close()
