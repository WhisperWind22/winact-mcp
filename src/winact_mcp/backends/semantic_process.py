"""Private, bounded IPC for one generation of semantic UIA references."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import asdict
import json
from queue import Empty, Queue
import subprocess
import sys
from threading import Lock, Thread
from typing import Any

from winact_mcp.core.semantic_uia import MAX_RESULT_BYTES, SemanticResult, UiaUnavailable
from winact_mcp.state.uia_refs import StaleReference

WORKER_MODE = "--semantic-uia-worker"
MAX_REQUEST_BYTES = 8192
TIMEOUT_SECONDS = 10.0
_OPERATIONS = frozenset({"snapshot", "find", "read"})


class SemanticProcess:
    """Serialize requests; a timeout ends the generation and all of its refs."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._child: subprocess.Popen[bytes] | None = None
        self._stopping = False
        self._closed = False

    def request(self, operation: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        if operation not in _OPERATIONS:
            raise ValueError("invalid_uia_operation")
        encoded = json.dumps([operation, dict(arguments)], allow_nan=False).encode() + b"\n"
        if len(encoded) > MAX_REQUEST_BYTES:
            raise ValueError("uia_request_too_large")
        if not self._lock.acquire(blocking=False):
            raise UiaUnavailable()
        try:
            if self._closed:
                raise UiaUnavailable()
            return self._request(encoded)
        finally:
            self._lock.release()

    def _request(self, encoded: bytes) -> dict[str, Any]:
        try:
            if self._stopping or self._child is None or self._child.poll() is not None:
                self._stop()
                argv = [sys.executable]
                if not getattr(sys, "frozen", False):
                    argv.extend(("-I", "-m", "winact_mcp"))
                self._child = subprocess.Popen(
                    [*argv, WORKER_MODE], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            child = self._child
            responses: Queue[bytes] = Queue(maxsize=1)

            def exchange() -> None:
                line = b""
                try:
                    assert child.stdin is not None and child.stdout is not None
                    child.stdin.write(encoded)
                    child.stdin.flush()
                    line = child.stdout.readline(MAX_RESULT_BYTES + 1)
                except (OSError, ValueError):
                    pass
                finally:
                    responses.put_nowait(line)

            thread = Thread(target=exchange, daemon=True)
            thread.start()
            try:
                line = responses.get(timeout=TIMEOUT_SECONDS)
            except Empty:
                self._stop()
                thread.join(timeout=1)
                raise UiaUnavailable() from None
            if not line.endswith(b"\n") or len(line) > MAX_RESULT_BYTES:
                raise ValueError("invalid_uia_response")
            data = json.loads(line)
            if type(data) is not dict:
                raise ValueError("invalid_uia_response")
        except (OSError, ValueError):
            self._stop()
            raise UiaUnavailable() from None
        if data.get("error") == "stale_uia_ref":
            raise StaleReference()
        if data.get("error") == "invalid_uia_request":
            raise ValueError("invalid_uia_request")
        if type(data.get("result")) is not dict:
            raise UiaUnavailable()
        return data["result"]

    def _stop(self) -> None:
        child = self._child
        if child is None:
            return
        # Retire this generation before trying to terminate it. A failed reap
        # retains the handle, but must never make the child usable again. The
        # next request retries this stop before it can exchange data or spawn.
        self._stopping = True
        try:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=1)
        except (OSError, subprocess.TimeoutExpired):
            raise UiaUnavailable() from None
        self._child = None
        self._stopping = False
        for stream in (child.stdin, child.stdout):
            if stream is not None:
                try:
                    stream.close()
                except (OSError, ValueError):
                    pass  # The child is reaped; pipe errors cannot revive it.

    def close(self) -> None:
        with self._lock:
            self._closed = True
            child = self._child
            if child is not None and child.stdin is not None:
                try:
                    child.stdin.close()
                    child.wait(timeout=1)
                except (OSError, subprocess.TimeoutExpired):
                    pass
            self._stop()


def run_semantic_child() -> int:
    if sys.platform != "win32":
        return 2
    status = 2

    def run() -> None:
        nonlocal status
        status = _serve_child()

    # Frozen startup hooks may initialize COM on the main thread in STA mode.
    owner = Thread(target=run, name="semantic-uia-mta")
    owner.start()
    owner.join()
    return status


def _serve_child() -> int:
    from winact_mcp.backends.semantic_uia import semantic_owner

    try:
        with semantic_owner() as owner:
            handlers: dict[str, Callable[..., SemanticResult]] = {
                "snapshot": owner.snapshot, "find": owner.find, "read": owner.read,
            }
            while line := sys.stdin.buffer.readline(MAX_REQUEST_BYTES + 1):
                if not line.endswith(b"\n") or len(line) > MAX_REQUEST_BYTES:
                    return 2
                result: dict[str, Any]
                try:
                    operation, arguments = json.loads(line)
                    result = {"result": asdict(handlers[operation](**arguments))}
                except StaleReference:
                    result = {"error": "stale_uia_ref"}
                except (TypeError, ValueError, KeyError):
                    result = {"error": "invalid_uia_request"}
                except Exception:
                    result = {"error": "uia_unavailable"}
                encoded = json.dumps(result).encode() + b"\n"
                if len(encoded) > MAX_RESULT_BYTES:
                    return 2
                sys.stdout.buffer.write(encoded)
                sys.stdout.buffer.flush()
    except Exception:
        return 2
    return 0
