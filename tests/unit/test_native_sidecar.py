from __future__ import annotations

import io
import json
import mmap
import queue
import struct
import subprocess
import sys
import threading
import time

import pytest
from pathlib import Path
from typing import Any

from winact_mcp.backends import AvailabilityState
from winact_mcp.extensions.native.sidecar import (
    HEADER_BYTES,
    MAX_FRAME_BYTES,
    MAX_RESPONSE_QUEUE_SIZE,
    MAX_SHARED_MEMORY_BYTES,
    SHM_MAGIC,
    SHM_VERSION,
    NativeSidecarClient,
    NativeSidecarConfig,
    NativeSidecarError,
    NativeSidecarProtocolError,
    NativeSidecarTimeout,
    NativeSidecarWindowUnavailable,
    encode_message,
    probe_sidecar,
    read_message,
    resolve_sidecar_executable,
)


def fail_if_called(*args: Any, **kwargs: Any) -> Any:
    raise AssertionError(f"unexpected call: {args!r} {kwargs!r}")


def test_disabled_and_unsupported_probe_have_no_discovery_or_process_side_effects() -> (
    None
):
    disabled = probe_sidecar(
        NativeSidecarConfig(),
        platform_name="Windows",
        run=fail_if_called,
    )
    assert disabled.state is AvailabilityState.DISABLED
    unsupported = probe_sidecar(
        NativeSidecarConfig(enabled=True, executable=Path("winact-native")),
        platform_name="Darwin",
        run=fail_if_called,
    )
    assert unsupported.state is AvailabilityState.UNSUPPORTED_PLATFORM


def test_sidecar_resolution_requires_explicit_absolute_canonical_file(
    tmp_path: Path,
) -> None:
    executable = tmp_path / "bin" / "winact-native.exe"
    executable.parent.mkdir()
    executable.write_text("stub")
    explicit = NativeSidecarConfig(enabled=True, executable=executable)
    assert resolve_sidecar_executable(explicit) == executable.resolve()

    assert resolve_sidecar_executable(NativeSidecarConfig(enabled=True)) is None
    assert (
        resolve_sidecar_executable(
            NativeSidecarConfig(enabled=True, executable=Path("winact-native.exe"))
        )
        is None
    )
    assert (
        resolve_sidecar_executable(
            NativeSidecarConfig(enabled=True, executable=tmp_path / "missing.exe")
        )
        is None
    )
    assert (
        resolve_sidecar_executable(
            NativeSidecarConfig(enabled=True, executable=executable.parent)
        )
        is None
    )
    assert (
        resolve_sidecar_executable(
            NativeSidecarConfig(enabled=True, executable=Path(r"\\server\share\winact-native.exe"))
        )
        is None
    )

    link = tmp_path / "linked.exe"
    try:
        link.symlink_to(executable)
    except OSError:
        return
    assert resolve_sidecar_executable(NativeSidecarConfig(enabled=True, executable=link)) == executable.resolve()

    broken = tmp_path / "broken.exe"
    try:
        broken.symlink_to(tmp_path / "absent.exe")
    except OSError:
        return
    assert resolve_sidecar_executable(NativeSidecarConfig(enabled=True, executable=broken)) is None


def test_sidecar_probe_reports_missing_timeout_and_available(tmp_path: Path) -> None:
    exe = tmp_path / "winact-native.exe"
    exe.write_text("stub")
    config = NativeSidecarConfig(
        enabled=True, executable=exe, probe_timeout=0.2
    )
    missing = probe_sidecar(
        NativeSidecarConfig(enabled=True, executable=tmp_path / "missing.exe"),
        platform_name="Windows",
    )
    assert missing.state is AvailabilityState.UNAVAILABLE
    assert missing.reason == "native sidecar executable is unavailable"

    def timeout(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        del args, kwargs
        raise subprocess.TimeoutExpired("winact-native", timeout=0.2)

    timed_out = probe_sidecar(
        config,
        platform_name="Windows",
        run=timeout,
    )
    assert timed_out.reason == "native sidecar probe timed out"

    payload = {
        "available": True,
        "state": "available",
        "capabilities": ["stdio-json", "wgc"],
    }
    ready = probe_sidecar(
        config,
        platform_name="Windows",
        run=lambda *args, **kwargs: subprocess.CompletedProcess(
            args[0], 0, json.dumps(payload), ""
        ),
    )
    assert ready.state is AvailabilityState.AVAILABLE
    assert ready.capabilities == ("stdio-json", "wgc")


def test_config_parsing_uses_only_generic_explicit_values() -> None:
    config = NativeSidecarConfig.from_env(
        {
            "WINACT_MCP_NATIVE_ENABLED": "true",
            "WINACT_MCP_NATIVE_EXECUTABLE": "bin/winact-native.exe",
            "WINACT_MCP_NATIVE_PROBE_TIMEOUT": "0.5",
            "WINACT_MCP_NATIVE_STARTUP_TIMEOUT": "1.5",
        }
    )
    assert config.enabled is True
    assert config.executable == Path("bin/winact-native.exe")
    assert config.probe_timeout == 0.5
    assert config.startup_timeout == 1.5


def test_framing_round_trip() -> None:
    framed = encode_message({"cmd": "ping", "id": 3})
    assert read_message(io.BytesIO(framed)) == {"cmd": "ping", "id": 3}


def test_client_start_is_usable_without_capability_handshake_and_later_command_is_correlated(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    class ControlledStdout:
        def __init__(self) -> None:
            self._buffer = bytearray()
            self._closed = False
            self._condition = threading.Condition()

        def read(self, size: int = -1) -> bytes:
            with self._condition:
                while not self._buffer and not self._closed:
                    self._condition.wait()
                if not self._buffer:
                    return b""
                take = len(self._buffer) if size < 0 else size
                chunk = bytes(self._buffer[:take])
                del self._buffer[:take]
                return chunk

        def send(self, value: bytes) -> None:
            with self._condition:
                self._buffer.extend(value)
                self._condition.notify_all()

        def close(self) -> None:
            with self._condition:
                self._closed = True
                self._condition.notify_all()

    class FakeProcess:
        def __init__(self) -> None:
            self.stdin = io.BytesIO()
            self.stdout = ControlledStdout()
            self.returncode: int | None = None

        def poll(self) -> int | None:
            return self.returncode

        def wait(self, timeout: float | None = None) -> int:
            del timeout
            self.returncode = 0
            return 0

        def terminate(self) -> None:
            self.returncode = 0

        def kill(self) -> None:
            self.returncode = -9

    process = FakeProcess()
    monkeypatch.setattr(
        "winact_mcp.extensions.native.sidecar.secrets.token_urlsafe",
        lambda size: "opaque-request-id",
    )
    executable = tmp_path / "operator-bin" / "winact-native.exe"
    executable.parent.mkdir()
    executable.write_text("stub")
    client = NativeSidecarClient(
        NativeSidecarConfig(enabled=True, startup_timeout=0.01),
        executable,
        popen=lambda *args, **kwargs: process,  # type: ignore[arg-type]
    )
    assert client.start() == {"version": None, "backends": []}
    assert process.stdin.getvalue() == b""

    process.stdout.send(
        encode_message({"id": "opaque-request-id", "status": "ok", "pong": True})
    )
    assert client.command({"cmd": "ping"}) == {
        "id": "opaque-request-id",
        "status": "ok",
        "pong": True,
    }
    request = read_message(io.BytesIO(process.stdin.getvalue()))
    assert request is not None
    assert request["cmd"] == "ping"
    assert request["id"] == "opaque-request-id"
    assert request["generation"] == client.generation
    client.close()


class _BlockingStdout:
    def __init__(self) -> None:
        self._closed = threading.Event()

    def read(self, size: int = -1) -> bytes:
        del size
        self._closed.wait()
        return b""

    def close(self) -> None:
        self._closed.set()


class _ManagedProcess:
    def __init__(self) -> None:
        self.stdin = io.BytesIO()
        self.stdout = _BlockingStdout()
        self.returncode: int | None = None
        self.wait_calls: list[float | None] = []

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        self.wait_calls.append(timeout)
        self.returncode = 0
        return 0

    def terminate(self) -> None:
        self.returncode = 0

    def kill(self) -> None:
        self.returncode = -9


def _client_with_response(
    response: tuple[int, dict[str, Any] | BaseException | None],
) -> tuple[NativeSidecarClient, _ManagedProcess]:
    client = object.__new__(NativeSidecarClient)
    client._config = NativeSidecarConfig(enabled=True, startup_timeout=0.01)
    client._lock = threading.Lock()
    client._quarantine_lock = threading.Lock()
    client._responses = queue.Queue(maxsize=MAX_RESPONSE_QUEUE_SIZE)
    client._generation = 7
    client._quarantined = False
    client._reader_overflow = False
    client._counters = {"starts": 1, "commands": 0, "quarantines": 0, "resets": 0}
    client._capabilities = {}
    client._version = None
    process = _ManagedProcess()
    client._process = process  # type: ignore[assignment]
    client._responses.put(response)
    return client, process


def test_command_accepts_only_exact_id_and_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "winact_mcp.extensions.native.sidecar.secrets.token_urlsafe",
        lambda size: "exact-id",
    )
    client, process = _client_with_response(
        (7, {"id": "exact-id", "status": "ok", "value": "safe"})
    )

    assert client.command({"cmd": "ping"}) == {
        "id": "exact-id",
        "status": "ok",
        "value": "safe",
    }
    request = read_message(io.BytesIO(process.stdin.getvalue()))
    assert request == {"cmd": "ping", "id": "exact-id", "generation": 7}


@pytest.mark.parametrize(
    "response, expected",
    [
        ((6, {"id": "exact-id", "status": "ok"}), NativeSidecarProtocolError),
        ((7, {"id": "stale-id", "status": "ok"}), NativeSidecarProtocolError),
        ((7, {"status": "ok"}), NativeSidecarProtocolError),
        ((7, RuntimeError("private reader traceback")), NativeSidecarProtocolError),
        ((7, None), NativeSidecarError),
    ],
)
def test_unsafe_response_conditions_terminally_quarantine_and_refuse_reuse(
    monkeypatch: pytest.MonkeyPatch,
    response: tuple[int, dict[str, Any] | BaseException | None],
    expected: type[Exception],
) -> None:
    monkeypatch.setattr(
        "winact_mcp.extensions.native.sidecar.secrets.token_urlsafe",
        lambda size: "exact-id",
    )
    client, process = _client_with_response(response)

    with pytest.raises(expected):
        client.command({"cmd": "ping"})

    assert client.health()["state"] == "quarantined"
    assert process.wait_calls == [0.5]
    with pytest.raises(NativeSidecarError, match="quarantined"):
        client.command({"cmd": "ping"})


def test_timeout_quarantines_discards_response_channel_and_reset_isolates_generation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    first, second = _ManagedProcess(), _ManagedProcess()
    executable = tmp_path / "operator-bin" / "winact-native.exe"
    executable.parent.mkdir()
    executable.write_text("stub")
    client = NativeSidecarClient(
        NativeSidecarConfig(enabled=True, startup_timeout=0.01),
        executable,
        popen=lambda *args, **kwargs: second,  # type: ignore[arg-type]
    )
    client._process = first  # type: ignore[assignment]
    client._generation = 4
    client._quarantined = False
    client._counters = {"starts": 1, "commands": 0, "quarantines": 0, "resets": 0}
    prior_responses = client._responses

    with pytest.raises(NativeSidecarTimeout):
        client.command({"cmd": "ping"}, timeout=0.01)

    assert client.health()["state"] == "quarantined"
    assert client._responses is not prior_responses
    client.reset()
    assert client.generation == 5
    assert client._responses.empty()
    assert client.health()["state"] == "up"


def test_reader_queue_overflow_quarantines_once_and_wakes_pending_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "winact_mcp.extensions.native.sidecar.secrets.token_urlsafe",
        lambda _: "exact-id",
    )
    client, process = _client_with_response((7, {"id": "stale", "status": "ok"}))
    responses = client._responses
    for _ in range(MAX_RESPONSE_QUEUE_SIZE - 1):
        assert client._enqueue_reader_response(
            responses, 7, {"id": "stale", "status": "ok"}
        )

    assert not client._enqueue_reader_response(
        responses, 7, {"id": "overflow", "status": "ok"}
    )
    assert responses.qsize() == MAX_RESPONSE_QUEUE_SIZE
    assert responses.maxsize == MAX_RESPONSE_QUEUE_SIZE
    assert client.health()["state"] == "quarantined"
    assert client.health()["counters"]["quarantines"] == 1
    assert process.wait_calls == [0.5]

    with pytest.raises(NativeSidecarProtocolError, match="queue overflow"):
        client.command({"cmd": "ping"})
    with pytest.raises(NativeSidecarError, match="quarantined"):
        client.command({"cmd": "ping"})

    replacement = _ManagedProcess()
    client._popen = lambda *_args, **_kwargs: replacement  # type: ignore[method-assign]
    client._executable = Path("operator-bin/winact-native.exe")
    client.reset()
    assert client.health()["state"] == "up"
    assert client._responses.empty()
    client.close()


def test_reader_overflow_atomically_wins_a_race_with_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "winact_mcp.extensions.native.sidecar.secrets.token_urlsafe",
        lambda _: "exact-id",
    )
    client, process = _client_with_response((7, {"id": "stale", "status": "ok"}))
    responses = client._responses
    responses.get_nowait()
    overflow_check = threading.Event()
    release_overflow_check = threading.Event()
    original_consume = client._consume_reader_overflow

    def gate_overflow_check(**kwargs: object) -> bool:
        overflow_check.set()
        assert release_overflow_check.wait(timeout=1.0)
        return original_consume(**kwargs)

    monkeypatch.setattr(client, "_consume_reader_overflow", gate_overflow_check)
    raised: list[BaseException] = []

    def invoke() -> None:
        try:
            client.command({"cmd": "ping"}, timeout=0.01)
        except BaseException as exc:
            raised.append(exc)

    thread = threading.Thread(target=invoke)
    thread.start()
    # The response wait has expired and the command is paused immediately
    # before its lock-coordinated terminal decision.  Overflowing the captured
    # queue here must beat a timeout, even though the command has no response.
    assert overflow_check.wait(timeout=1.0)
    for _ in range(MAX_RESPONSE_QUEUE_SIZE):
        assert client._enqueue_reader_response(responses, 7, {"id": "stale", "status": "ok"})
    assert not client._enqueue_reader_response(
        responses, 7, {"id": "overflow", "status": "ok"}
    )
    release_overflow_check.set()
    thread.join(timeout=1.0)

    assert not thread.is_alive()
    assert len(raised) == 1
    assert isinstance(raised[0], NativeSidecarProtocolError)
    assert "queue overflow" in str(raised[0])
    with pytest.raises(NativeSidecarError, match="quarantined"):
        client.command({"cmd": "ping"})


def test_health_is_an_allowlist_without_private_process_sentinels() -> None:
    client, _ = _client_with_response((7, {"id": "unused", "status": "ok"}))
    client._capabilities = {
        "shm_name": "private-shared-memory-name",
        "stderr": "operator traceback",
        "argv": ["/private/operator/bin/winact-native.exe"],
    }
    client._version = "1.2.3"

    health = client.health()
    assert set(health) == {"state", "version", "counters"}
    assert set(health["counters"]) == {"starts", "commands", "quarantines", "resets"}
    assert "/private/operator" not in json.dumps(health)
    assert "traceback" not in json.dumps(health)


def test_read_message_rejects_oversized_prefix_before_body_read() -> None:
    class RejectBodyRead(io.RawIOBase):
        def __init__(self) -> None:
            self._prefix = (MAX_FRAME_BYTES + 1).to_bytes(4, "little")
            self._offset = 0
            self.requests: list[int] = []

        def read(self, size: int = -1) -> bytes:
            self.requests.append(size)
            if self._offset < len(self._prefix):
                chunk = self._prefix[self._offset : self._offset + size]
                self._offset += len(chunk)
                return chunk
            raise AssertionError(f"body read should not be attempted: {size}")

    stream = RejectBodyRead()
    with pytest.raises(NativeSidecarProtocolError, match="maximum size"):
        read_message(stream)  # type: ignore[arg-type]
    assert stream.requests == [4]


def test_encode_message_rejects_oversized_body() -> None:
    with pytest.raises(NativeSidecarProtocolError, match="maximum size"):
        encode_message({"payload": "x" * MAX_FRAME_BYTES})


def test_command_timeout_override_is_strictly_bounded() -> None:
    class IdleProcess:
        def __init__(self) -> None:
            self.stdin = io.BytesIO()

        def poll(self) -> int | None:
            return None

    client = object.__new__(NativeSidecarClient)
    client._config = NativeSidecarConfig(enabled=True)
    client._lock = threading.Lock()
    client._quarantine_lock = threading.Lock()
    client._generation = 1
    client._quarantined = False
    client._reader_overflow = False
    client._counters = {"starts": 0, "commands": 0, "quarantines": 0, "resets": 0}
    client._responses = queue.Queue(maxsize=MAX_RESPONSE_QUEUE_SIZE)
    client._process = IdleProcess()  # type: ignore[assignment]
    for invalid in (0, -1, 30.1, float("inf"), float("nan"), 30000.0):
        with pytest.raises(ValueError):
            client.command({"cmd": "ping"}, timeout=invalid)


def test_command_deadline_includes_a_full_real_stdin_pipe() -> None:
    processes: list[subprocess.Popen[bytes]] = []

    def spawn(*_args: Any, **kwargs: Any) -> subprocess.Popen[bytes]:
        process = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"], **kwargs
        )
        processes.append(process)
        return process

    client = NativeSidecarClient(
        NativeSidecarConfig(enabled=True), Path(sys.executable), popen=spawn
    )
    client.start()
    reader = client._reader
    failures: list[BaseException] = []
    completed = threading.Event()

    def invoke() -> None:
        try:
            client.command({"cmd": "capture", "target": "x" * 1_000_000}, timeout=.05)
        except BaseException as exc:
            failures.append(exc)
        finally:
            completed.set()

    command_thread = threading.Thread(target=invoke, daemon=True)
    began = time.monotonic()
    command_thread.start()
    bounded = completed.wait(1.5)
    try:
        assert bounded, "a blocked stdin write escaped the command deadline"
        assert len(failures) == 1
        assert isinstance(failures[0], NativeSidecarTimeout)
        assert time.monotonic() - began < 1.5
        assert client.health()["state"] == "quarantined"
        assert processes[0].poll() is not None
        if reader is not None:
            reader.join(timeout=.5)
            assert not reader.is_alive()
        assert not any(
            thread.name == "winact-mcp-native-write-deadline"
            for thread in threading.enumerate()
        )
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=2)
        command_thread.join(timeout=2)
        client.close()


def test_command_deadline_includes_wait_for_another_command_lock() -> None:
    client, process = _client_with_response((7, {"id": "unused", "status": "ok"}))
    client._lock.acquire()
    completed = threading.Event()
    failures: list[BaseException] = []

    def invoke() -> None:
        try:
            client.command({"cmd": "ping"}, timeout=.02)
        except BaseException as exc:
            failures.append(exc)
        finally:
            completed.set()

    command_thread = threading.Thread(target=invoke, daemon=True)
    command_thread.start()
    bounded = completed.wait(.5)
    client._lock.release()
    command_thread.join(timeout=1)
    try:
        assert bounded, "lock acquisition escaped the command deadline"
        assert len(failures) == 1
        assert isinstance(failures[0], NativeSidecarTimeout)
        assert process.stdin.getvalue() == b""
    finally:
        client.close()


def test_command_sends_the_complete_frame_after_partial_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "winact_mcp.extensions.native.sidecar.secrets.token_urlsafe",
        lambda _: "exact-id",
    )
    client, process = _client_with_response((7, {"id": "exact-id", "status": "ok"}))

    class PartialStdin(io.BytesIO):
        def write(self, payload: Any) -> int:
            return super().write(payload[:3])

    process.stdin = PartialStdin()
    try:
        assert client.command({"cmd": "ping"})["status"] == "ok"
        assert read_message(io.BytesIO(process.stdin.getvalue())) == {
            "cmd": "ping", "id": "exact-id", "generation": 7,
        }
    finally:
        client.close()


def test_write_time_is_not_added_to_the_response_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "winact_mcp.extensions.native.sidecar.secrets.token_urlsafe",
        lambda _: "exact-id",
    )
    client, process = _client_with_response((7, {"id": "exact-id", "status": "ok"}))
    responses = client._responses
    response = responses.get_nowait()

    class SlowStdin(io.BytesIO):
        def write(self, payload: Any) -> int:
            time.sleep(.08)
            return super().write(payload)

    process.stdin = SlowStdin()
    late_response = threading.Timer(.18, lambda: responses.put_nowait(response))
    late_response.start()
    try:
        # A fresh .15 s response timeout after the .08 s write would accept
        # the response at .18 s. The whole request must expire at .15 s.
        with pytest.raises(NativeSidecarTimeout):
            client.command({"cmd": "ping"}, timeout=.15)
        assert client.health()["state"] == "quarantined"
    finally:
        late_response.cancel()
        late_response.join()
        client.close()


def test_close_interrupts_a_real_blocked_write_before_closing_streams() -> None:
    process = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        bufsize=0,
    )
    client = NativeSidecarClient(
        NativeSidecarConfig(enabled=True), Path(sys.executable),
        popen=lambda *_args, **_kwargs: process,
    )
    client.start()
    failures: list[BaseException] = []

    def invoke() -> None:
        try:
            client.command({"target": "x" * 1_000_000}, timeout=5)
        except BaseException as exc:
            failures.append(exc)

    command_thread = threading.Thread(target=invoke, daemon=True)
    command_thread.start()
    try:
        time.sleep(.05)
        began = time.monotonic()
        client.close()
        command_thread.join(timeout=1)
        assert time.monotonic() - began < 1.5
        assert not command_thread.is_alive()
        assert len(failures) == 1
        assert isinstance(failures[0], NativeSidecarError)
        assert process.poll() is not None
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=2)
        command_thread.join(timeout=2)
        client.close()


@pytest.mark.parametrize(
    ("width", "height", "stride", "slot_bytes"),
    [
        pytest.param(16_385, 1, 16_385 * 4, 16_385 * 4, id="width"),
        pytest.param(1, 16_385, 4, 16_385 * 4, id="height"),
        pytest.param(4_001, 4_000, 4_001 * 4, 4_001 * 4 * 4_000, id="pixel-area"),
        pytest.param(2, 1, 4, 8, id="stride-smaller-than-row"),
        pytest.param(1, 1, 0, 4, id="zero-stride"),
        pytest.param(1, 2, 4, 7, id="payload-exceeds-slot"),
    ],
)
def test_malformed_shared_frame_header_is_rejected_before_python_payload_copy(
    monkeypatch: pytest.MonkeyPatch,
    width: int,
    height: int,
    stride: int,
    slot_bytes: int,
) -> None:
    header = struct.pack(
        "<10I",
        SHM_MAGIC,
        SHM_VERSION,
        0,
        0,
        0,
        7,
        width,
        height,
        stride,
        0,
    ).ljust(HEADER_BYTES, b"\0")

    class HeaderOnlyMapping:
        def __init__(self) -> None:
            self.payload_slices: list[slice] = []
            self.closed = False

        def __getitem__(self, key: slice) -> bytes:
            if key == slice(None, HEADER_BYTES, None):
                return header
            self.payload_slices.append(key)
            raise AssertionError("Python payload copy must not be attempted")

        def close(self) -> None:
            self.closed = True

    mapping = HeaderOnlyMapping()
    monkeypatch.setattr(
        "winact_mcp.extensions.native.sidecar.is_windows", lambda: True
    )
    monkeypatch.setattr(mmap, "mmap", lambda *args, **kwargs: mapping)

    client = object.__new__(NativeSidecarClient)
    client._capabilities = {
        "shm_name": "test-frame",
        "slot_count": 1,
        "slot_bytes": slot_bytes,
        "header_bytes": HEADER_BYTES,
    }

    with pytest.raises(NativeSidecarProtocolError):
        client._read_shared_frame({"seq": 7, "slot": 0})

    assert mapping.payload_slices == []
    assert mapping.closed is True


@pytest.mark.parametrize(
    "metadata",
    [
        {"slot_count": 0, "slot_bytes": 4, "header_bytes": HEADER_BYTES},
        {"slot_count": 5, "slot_bytes": 4, "header_bytes": HEADER_BYTES},
        {"slot_count": 1, "slot_bytes": MAX_SHARED_MEMORY_BYTES, "header_bytes": HEADER_BYTES},
        {"slot_count": 2, "slot_bytes": MAX_SHARED_MEMORY_BYTES // 2, "header_bytes": HEADER_BYTES},
        {"slot_count": 1, "slot_bytes": 4, "header_bytes": HEADER_BYTES - 1},
    ],
)
def test_invalid_shared_memory_metadata_quarantines_before_mapping(
    metadata: dict[str, int],
) -> None:
    client, _ = _client_with_response((7, {"id": "unused", "status": "ok"}))
    response = {
        "status": "ok",
        "shm_name": "Local\\winact_frame_1",
        "backends": ["wgc"],
    } | metadata
    client.command = lambda *_args, **_kwargs: response  # type: ignore[method-assign]

    with pytest.raises(NativeSidecarProtocolError):
        client._observe_capabilities()

    assert client.health()["state"] == "quarantined"
    assert client.health()["counters"]["quarantines"] == 1


@pytest.mark.parametrize(
    ("target", "backend", "reply_error", "exception", "message"),
    [
        ({"hwnd": 17}, "wgc", "wgc_window_item_unavailable",
         NativeSidecarWindowUnavailable, "wgc_window_item_unavailable"),
        ({"hwnd": 17}, "wgc", "private driver message",
         NativeSidecarError, "native sidecar capture failed"),
        ("monitor", "wgc", "wgc_window_item_unavailable",
         NativeSidecarError, "native sidecar capture failed"),
    ],
)
def test_wgc_window_item_refusal_never_reads_another_surface(
    monkeypatch: pytest.MonkeyPatch,
    target: str | dict[str, int],
    backend: str,
    reply_error: str,
    exception: type[NativeSidecarError],
    message: str,
) -> None:
    monkeypatch.setattr("winact_mcp.extensions.native.sidecar.secrets.token_urlsafe", lambda _: "capture-id")
    client, _ = _client_with_response((7, {"id": "capture-id", "status": "error", "error": reply_error}))
    monkeypatch.setattr(client, "_observe_capabilities", lambda: None)
    monkeypatch.setattr(client, "_read_shared_frame", fail_if_called)

    with pytest.raises(exception, match=f"^{message}$"):
        client.capture(target, backend=backend)

    assert client.health()["counters"]["commands"] == 1


def test_malformed_shared_frame_quarantines_and_refuses_any_later_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "winact_mcp.extensions.native.sidecar.secrets.token_urlsafe",
        lambda _: "capture-id",
    )
    monkeypatch.setattr(
        "winact_mcp.extensions.native.sidecar.is_windows", lambda: True
    )
    header = struct.pack("<10I", 0, SHM_VERSION, 0, 0, 0, 7, 1, 1, 4, 0).ljust(
        HEADER_BYTES, b"\0"
    )

    class Mapping:
        def __getitem__(self, key: slice) -> bytes:
            assert key == slice(None, HEADER_BYTES, None)
            return header

        def close(self) -> None:
            pass

    monkeypatch.setattr(mmap, "mmap", lambda *args, **kwargs: Mapping())
    client, _ = _client_with_response(
        (7, {"id": "capture-id", "status": "ok", "seq": 7, "slot": 0})
    )
    client._capabilities = {
        "shm_name": "Local\\winact_frame_1",
        "slot_count": 1,
        "slot_bytes": 4,
        "header_bytes": HEADER_BYTES,
    }
    client._observe_capabilities = lambda: None  # type: ignore[method-assign]

    with pytest.raises(NativeSidecarProtocolError):
        client.capture()

    assert client.health()["state"] == "quarantined"
    assert client.health()["counters"]["quarantines"] == 1
    with pytest.raises(NativeSidecarError, match="quarantined"):
        client.command({"cmd": "capture"})
