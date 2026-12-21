"""Explicit, bounded, disabled-by-default native sidecar boundary."""

from __future__ import annotations

import json
import math
import os
import queue
import re
import secrets
import struct
import subprocess
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

from winact_mcp.backends.base import (
    AvailabilityState,
    BackendStatus,
    is_windows,
    unsupported_windows_status,
)
from winact_mcp.backends.capture import _checked_capture_dimensions

SIDECAR_NAME = "native"
SIDECAR_EXECUTABLE = "winact-native"
SIDECAR_CAPABILITIES = ("desktop", "window", "wgc", "dxgi", "stdio-json")
DEFAULT_PROBE_TIMEOUT = 1.0
DEFAULT_STARTUP_TIMEOUT = 2.0
MAX_TIMEOUT = 30.0
# Native stdio frames carry compact JSON commands/responses only; 8 MiB is
# intentionally far above expected payloads while bounding allocation/read size.
MAX_FRAME_BYTES = 8 * 1024 * 1024
# A sidecar may emit only a few unsolicited responses before the generation is
# treated as compromised. This bounds server memory even for maximum-sized
# frames while preserving one in-flight command response.
MAX_RESPONSE_QUEUE_SIZE = 4
# The native sidecar uses two 4K BGRA slots (about 64 MiB in total).  Keep a
# separate, strict mapping ceiling rather than incorrectly applying the JSON
# stdio-frame bound to shared frame storage.
MAX_SHARED_MEMORY_BYTES = 80 * 1024 * 1024
MAX_SHARED_MEMORY_SLOTS = 4
LENGTH_PREFIX_BYTES = 4
HEADER_BYTES = 64
SHM_MAGIC = 0x57474D46
SHM_VERSION = 1
_SHM_NAME_RE = re.compile(r"^(?:Local\\)?[A-Za-z0-9_.-]{1,96}$")


class NativeSidecarError(RuntimeError):
    """Base class for expected sidecar protocol/runtime failures."""


class NativeSidecarTimeout(NativeSidecarError):
    """Raised when a bounded sidecar command does not complete in time."""


class NativeSidecarWindowUnavailable(NativeSidecarError):
    """WGC refused to create a capture item for the requested HWND."""


class NativeSidecarProtocolError(NativeSidecarError):
    """Raised for invalid framing, responses, or shared-memory metadata."""


def _new_response_queue() -> queue.Queue[tuple[int, dict[str, Any] | BaseException | None]]:
    """Allocate the fixed-capacity reader-to-command handoff queue."""
    return queue.Queue(maxsize=MAX_RESPONSE_QUEUE_SIZE)


@dataclass(frozen=True, slots=True)
class NativeSidecarConfig:
    """Operator-supplied sidecar settings with no machine-local defaults."""

    enabled: bool = False
    executable: Path | None = None
    probe_timeout: float = DEFAULT_PROBE_TIMEOUT
    startup_timeout: float = DEFAULT_STARTUP_TIMEOUT

    def __post_init__(self) -> None:
        executable = None if self.executable is None else Path(self.executable)
        object.__setattr__(self, "executable", executable)
        for field_name in ("probe_timeout", "startup_timeout"):
            object.__setattr__(
                self,
                field_name,
                validate_timeout(getattr(self, field_name), field_name=field_name),
            )

    @classmethod
    def from_mapping(cls, values: Mapping[str, Any] | None) -> NativeSidecarConfig:
        """Parse generic configuration values without reading the environment."""
        source = values or {}
        enabled_value = source.get("enabled", False)
        if isinstance(enabled_value, str):
            enabled = enabled_value.strip().casefold() in {"1", "true", "yes", "on"}
        else:
            enabled = bool(enabled_value)
        executable_value = source.get("executable")
        executable = (
            Path(str(executable_value).strip())
            if executable_value is not None and str(executable_value).strip()
            else None
        )
        return cls(
            enabled=enabled,
            executable=executable,
            probe_timeout=float(source.get("probe_timeout", DEFAULT_PROBE_TIMEOUT)),
            startup_timeout=float(
                source.get("startup_timeout", DEFAULT_STARTUP_TIMEOUT)
            ),
        )

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> NativeSidecarConfig:
        """Read only documented generic native-extension environment keys."""
        values = os.environ if environ is None else environ
        return cls.from_mapping(
            {
                "enabled": values.get("WINACT_MCP_NATIVE_ENABLED", "false"),
                "executable": values.get("WINACT_MCP_NATIVE_EXECUTABLE"),
                "probe_timeout": values.get(
                    "WINACT_MCP_NATIVE_PROBE_TIMEOUT", DEFAULT_PROBE_TIMEOUT
                ),
                "startup_timeout": values.get(
                    "WINACT_MCP_NATIVE_STARTUP_TIMEOUT",
                    DEFAULT_STARTUP_TIMEOUT,
                ),
            }
        )


@dataclass(frozen=True, slots=True)
class NativeSidecarFrame:
    """Raw BGRA frame read from the sidecar's named shared memory."""

    width: int
    height: int
    stride: int
    pixel_format: str
    data: bytes
    sequence: int
    slot: int


def validate_timeout(value: float | int, *, field_name: str = "timeout") -> float:
    """Return a finite sidecar timeout within the public strict bound."""
    timeout = float(value)
    if not math.isfinite(timeout) or not 0.0 < timeout <= MAX_TIMEOUT:
        raise ValueError(f"{field_name} must be finite, greater than 0, and at most 30")
    return timeout


def encode_message(value: Mapping[str, Any]) -> bytes:
    """Encode one bounded length-prefixed UTF-8 JSON request."""
    body = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(body) > MAX_FRAME_BYTES:
        raise NativeSidecarProtocolError("sidecar request frame exceeds maximum size")
    return struct.pack("<I", len(body)) + body


def _read_exact(stream: IO[bytes], length: int) -> bytes | None:
    chunks: list[bytes] = []
    remaining = int(length)
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            return None
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def read_message(stream: IO[bytes]) -> dict[str, Any] | None:
    """Read one length-prefixed response, returning ``None`` on clean EOF."""
    prefix = _read_exact(stream, LENGTH_PREFIX_BYTES)
    if prefix is None:
        return None
    (length,) = struct.unpack("<I", prefix)
    if length > MAX_FRAME_BYTES:
        raise NativeSidecarProtocolError("sidecar response frame exceeds maximum size")
    body = _read_exact(stream, length)
    if body is None:
        raise NativeSidecarProtocolError("sidecar closed during a response")
    try:
        decoded = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise NativeSidecarProtocolError("sidecar returned invalid JSON") from exc
    if not isinstance(decoded, dict):
        raise NativeSidecarProtocolError("sidecar response must be an object")
    return {str(key): value for key, value in decoded.items()}


def _validated_shared_memory_metadata(source: Mapping[str, Any]) -> tuple[str, int, int, int]:
    """Validate sidecar-controlled mapping metadata before opening it."""
    shm_name = source.get("shm_name")
    slot_count = source.get("slot_count")
    slot_bytes = source.get("slot_bytes")
    header_bytes = source.get("header_bytes", HEADER_BYTES)
    if (
        not isinstance(shm_name, str)
        or _SHM_NAME_RE.fullmatch(shm_name) is None
        or isinstance(slot_count, bool)
        or not isinstance(slot_count, int)
        or isinstance(slot_bytes, bool)
        or not isinstance(slot_bytes, int)
        or isinstance(header_bytes, bool)
        or not isinstance(header_bytes, int)
        or slot_count < 1
        or slot_count > MAX_SHARED_MEMORY_SLOTS
        or slot_bytes < 1
        or header_bytes != HEADER_BYTES
    ):
        raise NativeSidecarProtocolError("native sidecar shared-memory metadata is invalid")
    total = header_bytes + slot_count * slot_bytes
    if slot_bytes > MAX_SHARED_MEMORY_BYTES - header_bytes or total > MAX_SHARED_MEMORY_BYTES:
        raise NativeSidecarProtocolError("native sidecar shared-memory mapping is too large")
    return shm_name, slot_count, slot_bytes, header_bytes


def _is_unc_path(path: Path) -> bool:
    raw = str(path)
    return raw.startswith("\\\\") or raw.startswith("//")


def _canonical_sidecar_executable(executable: Path | str | None) -> Path | None:
    """Return a strict canonical executable identity or ``None`` if unsafe."""
    if executable is None:
        return None
    candidate = Path(executable)
    if not candidate.is_absolute() or _is_unc_path(candidate):
        return None
    try:
        resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return None
    if _is_unc_path(resolved) or not resolved.is_file():
        return None
    return resolved


def resolve_sidecar_executable(
    config: NativeSidecarConfig,
) -> Path | None:
    """Resolve only an explicit absolute executable to its canonical identity."""
    return _canonical_sidecar_executable(config.executable)


def probe_sidecar(
    config: NativeSidecarConfig,
    *,
    platform_name: str | None = None,
    run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> BackendStatus:
    """Run a bounded one-shot probe only after explicit enablement."""
    if not config.enabled:
        return BackendStatus(
            name=SIDECAR_NAME,
            state=AvailabilityState.DISABLED,
            reason="native sidecar is disabled",
            capabilities=SIDECAR_CAPABILITIES,
        )
    if not is_windows(platform_name):
        return unsupported_windows_status(
            SIDECAR_NAME,
            value=platform_name,
            capabilities=SIDECAR_CAPABILITIES,
        )
    executable = resolve_sidecar_executable(config)
    if executable is None:
        return BackendStatus(
            name=SIDECAR_NAME,
            state=AvailabilityState.UNAVAILABLE,
            reason="native sidecar executable is unavailable",
            capabilities=SIDECAR_CAPABILITIES,
        )
    try:
        completed = run(
            [str(executable), "--probe"],
            capture_output=True,
            text=True,
            timeout=config.probe_timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return BackendStatus(
            name=SIDECAR_NAME,
            state=AvailabilityState.UNAVAILABLE,
            reason="native sidecar probe timed out",
            capabilities=SIDECAR_CAPABILITIES,
        )
    except OSError as exc:
        return BackendStatus(
            name=SIDECAR_NAME,
            state=AvailabilityState.UNAVAILABLE,
            reason=f"native sidecar probe failed ({type(exc).__name__})",
            capabilities=SIDECAR_CAPABILITIES,
        )
    if completed.returncode != 0:
        return BackendStatus(
            name=SIDECAR_NAME,
            state=AvailabilityState.UNAVAILABLE,
            reason="native sidecar probe returned an error",
            capabilities=SIDECAR_CAPABILITIES,
        )
    try:
        line = completed.stdout.strip().splitlines()[-1]
        payload = json.loads(line)
    except (IndexError, json.JSONDecodeError):
        return BackendStatus(
            name=SIDECAR_NAME,
            state=AvailabilityState.UNAVAILABLE,
            reason="native sidecar probe returned invalid output",
            capabilities=SIDECAR_CAPABILITIES,
        )
    if not isinstance(payload, dict) or payload.get("available") is not True:
        return BackendStatus(
            name=SIDECAR_NAME,
            state=AvailabilityState.UNAVAILABLE,
            reason="native sidecar probe reported unavailable",
            capabilities=SIDECAR_CAPABILITIES,
        )
    reported = payload.get("capabilities")
    capabilities = (
        tuple(str(item) for item in reported if isinstance(item, str))
        if isinstance(reported, list)
        else SIDECAR_CAPABILITIES
    )
    return BackendStatus(
        name=SIDECAR_NAME,
        state=AvailabilityState.AVAILABLE,
        reason="native sidecar is available",
        capabilities=capabilities,
    )


class NativeSidecarClient:
    """Bounded stdio client for one explicitly configured sidecar process."""

    name = SIDECAR_NAME

    def __init__(
        self,
        config: NativeSidecarConfig,
        executable: Path,
        *,
        popen: Callable[..., subprocess.Popen[bytes]] = subprocess.Popen,
    ) -> None:
        self._config = config
        canonical = _canonical_sidecar_executable(executable)
        if canonical is None:
            raise NativeSidecarError("native sidecar executable is unavailable")
        self._executable = canonical
        self._popen = popen
        self._process: subprocess.Popen[bytes] | None = None
        self._responses = _new_response_queue()
        self._reader: threading.Thread | None = None
        self._lock = threading.Lock()
        self._quarantine_lock = threading.Lock()
        self._generation = 0
        self._quarantined = False
        self._reader_overflow = False
        self._counters = {"starts": 0, "commands": 0, "quarantines": 0, "resets": 0}
        self._capabilities: dict[str, Any] = {}
        self._version: str | None = None

    @property
    def started(self) -> bool:
        """Return whether the child process is currently alive."""
        return (
            not self._quarantined
            and self._process is not None
            and self._process.poll() is None
        )

    @property
    def generation(self) -> int:
        """Return the active process lifecycle generation."""
        return self._generation

    @property
    def capabilities(self) -> dict[str, Any]:
        """Return bounded observability metadata without private frame details."""
        backends = self._capabilities.get("backends", ())
        return {
            "version": self._version,
            "backends": list(backends) if isinstance(backends, tuple) else [],
        }

    def start(self) -> dict[str, Any]:
        """Start a process; successful spawn is usable without a handshake."""
        if self._quarantined:
            raise NativeSidecarError("native sidecar is quarantined; reset is required")
        if self.started:
            return self.capabilities
        try:
            process = self._popen(
                [str(self._executable)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                bufsize=0,
            )
        except OSError as exc:
            raise NativeSidecarError(
                f"native sidecar startup failed ({type(exc).__name__})"
            ) from None
        if process.stdin is None or process.stdout is None:
            process.kill()
            raise NativeSidecarError("native sidecar did not expose stdio")
        with self._lock:
            self._generation += 1
            generation = self._generation
            responses = _new_response_queue()
            self._process = process
            self._responses = responses
            self._capabilities = {}
            self._version = None
            self._reader_overflow = False
            self._counters["starts"] += 1
        self._reader = threading.Thread(
            target=self._read_loop,
            args=(process, generation, responses),
            name="winact-mcp-native-reader",
            daemon=True,
        )
        self._reader.start()
        return self.capabilities

    def _observe_capabilities(self) -> None:
        """Load optional frame metadata only when a frame operation needs it."""
        if self._capabilities:
            return
        response = self.command(
            {"cmd": "capabilities"}, timeout=self._config.startup_timeout
        )
        if response.get("status") != "ok":
            self._quarantine()
            raise NativeSidecarProtocolError("native sidecar capability response is invalid")
        backends = response.get("backends")
        if not isinstance(backends, list) or any(
            not isinstance(value, str) or len(value) > 64 for value in backends
        ):
            self._quarantine()
            raise NativeSidecarProtocolError("native sidecar capability response is invalid")
        try:
            shm_name, slot_count, slot_bytes, header_bytes = _validated_shared_memory_metadata(response)
        except NativeSidecarProtocolError:
            self._quarantine()
            raise
        self._capabilities = {
            "shm_name": shm_name,
            "slot_count": slot_count,
            "slot_bytes": slot_bytes,
            "header_bytes": header_bytes,
            "backends": tuple(backends),
        }
        version = response.get("version")
        self._version = (
            version
            if isinstance(version, str)
            and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", version)
            else None
        )

    def _read_loop(
        self,
        process: subprocess.Popen[bytes],
        generation: int,
        responses: queue.Queue[tuple[int, dict[str, Any] | BaseException | None]],
    ) -> None:
        if process.stdout is None:
            self._enqueue_reader_response(responses, generation, None)
            return
        try:
            while True:
                response = read_message(process.stdout)
                if response is None:
                    self._enqueue_reader_response(responses, generation, None)
                    return
                if not self._enqueue_reader_response(responses, generation, response):
                    return
        except BaseException as exc:  # reader faults must wake a pending request
            self._enqueue_reader_response(responses, generation, exc)

    def _enqueue_reader_response(
        self,
        responses: queue.Queue[tuple[int, dict[str, Any] | BaseException | None]],
        generation: int,
        response: dict[str, Any] | BaseException | None,
    ) -> bool:
        """Hand off one frame without allowing a sidecar to grow server memory."""
        try:
            responses.put_nowait((generation, response))
        except queue.Full:
            self._quarantine(
                reader_overflow=True,
                expected_generation=generation,
                expected_responses=responses,
            )
            return False
        return True

    def _quarantine(
        self,
        *,
        reader_overflow: bool = False,
        expected_generation: int | None = None,
        expected_responses: queue.Queue[
            tuple[int, dict[str, Any] | BaseException | None]
        ] | None = None,
    ) -> bool:
        """Terminally discard a process generation after unsafe IPC state."""
        with self._quarantine_lock:
            return self._quarantine_unlocked(
                reader_overflow=reader_overflow,
                expected_generation=expected_generation,
                expected_responses=expected_responses,
            )

    def _quarantine_unlocked(
        self,
        *,
        reader_overflow: bool = False,
        expected_generation: int | None = None,
        expected_responses: queue.Queue[
            tuple[int, dict[str, Any] | BaseException | None]
        ] | None = None,
    ) -> bool:
        """Quarantine while ``_quarantine_lock`` already serializes the outcome."""
        if (
            expected_generation is not None
            and expected_generation != self._generation
        ) or (
            expected_responses is not None
            and expected_responses is not self._responses
        ):
            return False
        if self._quarantined:
            return False
        self._quarantined = True
        self._reader_overflow = reader_overflow
        self._counters["quarantines"] += 1
        self._responses = _new_response_queue()
        self._close_process()
        return True

    def _consume_reader_overflow(
        self,
        *,
        generation: int | None = None,
        responses: queue.Queue[
            tuple[int, dict[str, Any] | BaseException | None]
        ] | None = None,
        quarantine_if_absent: bool = False,
    ) -> bool:
        """Atomically claim overflow or quarantine a timed-out command queue."""
        with self._quarantine_lock:
            if not self._reader_overflow:
                if quarantine_if_absent:
                    self._quarantine_unlocked()
                return False
            if generation is None or (
                generation == self._generation and responses is not self._responses
            ):
                self._reader_overflow = False
                return True
            if quarantine_if_absent:
                self._quarantine_unlocked()
            return False

    def _close_process(self) -> None:
        """Boundedly dispose the active process without changing quarantine state."""
        process = self._process
        self._process = None
        self._reader = None
        self._capabilities = {}
        self._version = None
        if process is None:
            return
        # A writer may be blocked in a pipe (or hold a buffered stream lock).
        # Closing its stdin first can deadlock; child exit releases both I/O
        # directions before any Python stream is closed.
        if process.poll() is None:
            process.terminate()
        try:
            process.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=0.5)
        for stream in (process.stdin, process.stdout):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass

    def _write_request(
        self,
        process: subprocess.Popen[bytes],
        payload: Mapping[str, Any],
        *,
        deadline: float,
        generation: int,
        responses: queue.Queue[tuple[int, dict[str, Any] | BaseException | None]],
    ) -> None:
        """Interrupt a blocked cross-platform pipe write by disposing its child.

        Only one command owns the writer. The watchdog is cancelled and joined
        before releasing that ownership, so completed calls leave no timers and
        an old timeout cannot terminate a reset generation.
        """
        timed_out = threading.Event()

        def expire() -> None:
            timed_out.set()
            self._quarantine(
                expected_generation=generation, expected_responses=responses
            )

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            expire()
            raise NativeSidecarTimeout("native sidecar command timed out")
        watchdog = threading.Timer(remaining, expire)
        watchdog.name = "winact-mcp-native-write-deadline"
        watchdog.daemon = True
        watchdog.start()
        try:
            if process.stdin is None:
                raise OSError("native sidecar stdin is unavailable")
            frame = memoryview(encode_message(payload))
            while frame:
                written = process.stdin.write(frame)
                if not written:
                    raise OSError("native sidecar input channel closed")
                frame = frame[written:]
            process.stdin.flush()
        except (OSError, ValueError):
            if timed_out.is_set() or time.monotonic() >= deadline:
                self._quarantine()
                raise NativeSidecarTimeout("native sidecar command timed out") from None
            self._quarantine()
            raise NativeSidecarError("native sidecar input channel closed") from None
        finally:
            watchdog.cancel()
            watchdog.join()
        if timed_out.is_set() or time.monotonic() >= deadline:
            self._quarantine()
            raise NativeSidecarTimeout("native sidecar command timed out")

    def command(
        self, request: Mapping[str, Any], *, timeout: float | None = None
    ) -> dict[str, Any]:
        """Send one request and wait for one response within a strict bound."""
        effective_timeout = validate_timeout(
            self._config.startup_timeout if timeout is None else timeout
        )
        deadline = time.monotonic() + effective_timeout
        if not self._lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
            # No request was sent: leave the active command's generation alone.
            raise NativeSidecarTimeout("native sidecar command lock timed out")
        try:
            if self._quarantined:
                if self._consume_reader_overflow():
                    raise NativeSidecarProtocolError(
                        "native sidecar response queue overflow"
                    )
                raise NativeSidecarError(
                    "native sidecar is quarantined; reset is required"
                )
            process = self._process
            if process is None or process.poll() is not None or process.stdin is None:
                self._quarantine()
                raise NativeSidecarError("native sidecar is not running")
            payload = dict(request)
            correlation_id = secrets.token_urlsafe(32)
            generation = self._generation
            # Retain this generation's queue before writing.  The reader can
            # quarantine and replace ``self._responses`` concurrently on
            # overflow; waiting on the replacement would turn that stable
            # protocol failure into a command timeout.
            responses = self._responses
            payload["id"] = correlation_id
            payload["generation"] = generation
            self._write_request(
                process, payload, deadline=deadline, generation=generation,
                responses=responses,
            )
            self._counters["commands"] += 1
            try:
                response = responses.get(timeout=max(0.0, deadline - time.monotonic()))
            except queue.Empty:
                if self._consume_reader_overflow(
                    generation=generation,
                    responses=responses,
                    quarantine_if_absent=True,
                ):
                    raise NativeSidecarProtocolError(
                        "native sidecar response queue overflow"
                    ) from None
                raise NativeSidecarTimeout("native sidecar command timed out") from None
            if self._consume_reader_overflow(generation=generation, responses=responses):
                raise NativeSidecarProtocolError(
                    "native sidecar response queue overflow"
                )
            if not isinstance(response, tuple) or len(response) != 2:
                self._quarantine()
                raise NativeSidecarProtocolError("native sidecar response is invalid")
            response_generation, response_value = response
            if response_generation != generation:
                self._quarantine()
                raise NativeSidecarProtocolError("native sidecar response generation mismatched")
            if response_value is None:
                self._quarantine()
                raise NativeSidecarError("native sidecar output channel closed")
            if isinstance(response_value, BaseException):
                self._quarantine()
                raise NativeSidecarProtocolError(
                    "native sidecar reader failed"
                ) from response_value
            if response_value.get("id") != correlation_id:
                self._quarantine()
                raise NativeSidecarProtocolError("native sidecar response id mismatched")
            return response_value

        finally:
            self._lock.release()

    def capture(
        self,
        target: str | Mapping[str, Any] = "monitor",
        *,
        backend: str = "auto",
    ) -> NativeSidecarFrame:
        """Capture and copy the published BGRA frame from shared memory."""
        self._observe_capabilities()
        response = self.command(
            {"cmd": "capture", "target": target, "backend": backend}
        )
        if response.get("status") != "ok":
            if (backend == "wgc" and isinstance(target, Mapping) and "hwnd" in target
                    and response.get("error") == "wgc_window_item_unavailable"):
                raise NativeSidecarWindowUnavailable("wgc_window_item_unavailable")
            raise NativeSidecarError("native sidecar capture failed")
        try:
            return self._read_shared_frame(response)
        except NativeSidecarProtocolError:
            self._quarantine()
            raise
        except (OSError, ValueError) as exc:
            self._quarantine()
            raise NativeSidecarProtocolError("native shared-memory frame could not be read") from exc

    def _read_shared_frame(self, response: Mapping[str, Any]) -> NativeSidecarFrame:
        if not is_windows():
            raise NativeSidecarError("native shared-memory capture requires Windows")
        import mmap

        shm_name, slot_count, slot_bytes, header_bytes = _validated_shared_memory_metadata(
            self._capabilities
        )
        total = header_bytes + slot_count * slot_bytes
        mmap_factory: Any = mmap.mmap
        mapping = mmap_factory(
            -1, total, tagname=shm_name, access=mmap.ACCESS_READ
        )
        try:
            header = bytes(mapping[:HEADER_BYTES])
            values = struct.unpack_from("<10I", header)
            magic, version, _, _, _, sequence, width, height, stride, pixel_format = (
                values
            )
            expected_sequence = int(response.get("seq") or -1)
            slot = int(response.get("slot") or 0)
            if magic != SHM_MAGIC or version != SHM_VERSION:
                raise NativeSidecarProtocolError(
                    "native shared-memory header is invalid"
                )
            if sequence != expected_sequence:
                raise NativeSidecarProtocolError(
                    "native frame sequence changed during read"
                )
            if slot < 0 or slot >= slot_count:
                raise NativeSidecarProtocolError("native frame slot is invalid")
            try:
                checked_width, checked_height = _checked_capture_dimensions(
                    width, height
                )
            except ValueError as exc:
                raise NativeSidecarProtocolError(
                    f"native frame dimensions are invalid: {exc}"
                ) from None
            if stride < checked_width * 4:
                raise NativeSidecarProtocolError("native frame stride is invalid")
            byte_count = int(stride) * checked_height
            if byte_count <= 0 or byte_count > slot_bytes:
                raise NativeSidecarProtocolError("native frame size is invalid")
            offset = header_bytes + slot * slot_bytes
            data = bytes(mapping[offset : offset + byte_count])
        finally:
            mapping.close()
        return NativeSidecarFrame(
            width=int(width),
            height=int(height),
            stride=int(stride),
            pixel_format="BGRA8" if pixel_format == 0 else f"FORMAT_{pixel_format}",
            data=data,
            sequence=int(sequence),
            slot=slot,
        )

    def health(self) -> dict[str, Any]:
        """Return a strict public allowlist without process diagnostics."""
        state = "quarantined" if self._quarantined else "up" if self.started else "down"
        return {
            "state": state,
            "version": self._version,
            "counters": {
                key: min(value, 1_000_000) for key, value in self._counters.items()
            },
        }

    def close(self) -> None:
        """Bounded best-effort shutdown that never leaves a child intentionally."""
        self._close_process()
        self._responses = _new_response_queue()

    def reset(self) -> dict[str, Any]:
        """Discard quarantined state and start an isolated process generation."""
        with self._lock:
            self._close_process()
            self._responses = _new_response_queue()
            self._quarantined = False
            self._reader_overflow = False
            self._counters["resets"] += 1
        return self.start()

    def __enter__(self) -> NativeSidecarClient:
        self.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


class NativeSidecarFactory:
    """Status-first factory for the optional sidecar process."""

    def __init__(self, config: NativeSidecarConfig | None = None) -> None:
        self.config = config or NativeSidecarConfig()

    def probe(self, *, platform_name: str | None = None) -> BackendStatus:
        """Return disabled/unavailable/unsupported/available deterministically."""
        return probe_sidecar(self.config, platform_name=platform_name)

    def create(self, *, platform_name: str | None = None) -> NativeSidecarClient:
        """Explicitly probe and start the sidecar without a command handshake."""
        status = self.probe(platform_name=platform_name)
        status.require_available()
        executable = resolve_sidecar_executable(self.config)
        if executable is None:  # guarded by probe; protects races/removal
            raise NativeSidecarError("native sidecar executable became unavailable")
        client = NativeSidecarClient(self.config, executable)
        client.start()
        return client


__all__ = [
    "DEFAULT_PROBE_TIMEOUT",
    "DEFAULT_STARTUP_TIMEOUT",
    "MAX_FRAME_BYTES",
    "MAX_TIMEOUT",
    "NativeSidecarClient",
    "NativeSidecarConfig",
    "NativeSidecarError",
    "NativeSidecarFactory",
    "NativeSidecarFrame",
    "NativeSidecarProtocolError",
    "NativeSidecarTimeout",
    "encode_message",
    "probe_sidecar",
    "read_message",
    "resolve_sidecar_executable",
    "validate_timeout",
]
