"""Private, bounded IPC for one generation of semantic UIA references."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import asdict
import json
from queue import Empty, Queue
import subprocess
import sys
from threading import Lock, Thread
from typing import Any, get_args

from winact_mcp.core.semantic_uia import (
    MAX_RESULT_BYTES,
    ActionError,
    SemanticResult,
    UiaUnavailable,
)
from winact_mcp.state.uia_refs import StaleReference

WORKER_MODE = "--semantic-uia-worker"
MAX_REQUEST_BYTES = 64 * 1024  # Includes MAX_VALUE non-BMP characters escaped as JSON.
TIMEOUT_SECONDS = 10.0
_ACTIONS = frozenset({"inspect", "mutate"})
_OPERATIONS = frozenset({"snapshot", "find", "read"}) | _ACTIONS
_ACTION_ERRORS = get_args(ActionError)


def _action_response(message: dict[str, Any]) -> dict[str, Any]:
    result = message.get("result")
    if type(result) is dict and message.keys() == {"result"}:
        if (
            result.keys() == {"ok", "satisfied", "dispatched"}
            and result["ok"] is True
            and type(result["satisfied"]) is bool
            and type(result["dispatched"]) is bool
        ):
            return result
        if (
            result.keys() == {"ok", "error"}
            and result["ok"] is False
            and type(result["error"]) is str
            and result["error"] in _ACTION_ERRORS
        ):
            return result
    raise ValueError("invalid_uia_response")


class SemanticProcess:
    """Serialize requests; a timeout ends the generation and all of its refs."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._child: subprocess.Popen[bytes] | None = None
        self._stopping = False
        self._closed = False

    def request(
        self, operation: str, arguments: Mapping[str, Any], *, timeout: float | None = None
    ) -> dict[str, Any]:
        if operation not in _OPERATIONS:
            raise ValueError("invalid_uia_operation")
        try:
            if timeout is not None and (
                type(timeout) not in (int, float) or not 0 < timeout < float("inf")
            ):
                raise ValueError("invalid_uia_timeout")
            encoded = json.dumps([operation, dict(arguments)], allow_nan=False).encode() + b"\n"
            if len(encoded) > MAX_REQUEST_BYTES:
                raise ValueError("uia_request_too_large")
        except (TypeError, ValueError, RecursionError):
            if operation in _ACTIONS:
                return {"ok": False, "error": "invalid_uia_request"}
            raise
        if not self._lock.acquire(blocking=False):
            if operation in _ACTIONS:
                return {"ok": False, "error": "uia_unavailable"}
            raise UiaUnavailable()
        try:
            if self._closed:
                if operation in _ACTIONS:
                    return {"ok": False, "error": "uia_unavailable"}
                raise UiaUnavailable()
            budget = TIMEOUT_SECONDS if timeout is None else min(TIMEOUT_SECONDS, timeout)
            return self._request(operation, encoded, budget)
        finally:
            self._lock.release()

    def _request(self, operation: str, encoded: bytes, timeout: float) -> dict[str, Any]:
        exchange_started = False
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
            exchange_started = True
            line = responses.get(timeout=timeout)
            if not line.endswith(b"\n") or len(line) > MAX_RESULT_BYTES:
                raise ValueError("invalid_uia_response")
            data = json.loads(line)
            if type(data) is not dict:
                raise ValueError("invalid_uia_response")
            if operation in _ACTIONS:
                return _action_response(data)
        except (OSError, ValueError, RuntimeError, Empty):
            if not self._stopping:
                try:
                    self._stop()
                except UiaUnavailable:
                    pass  # Never resume IPC on this generation, even if reaping failed.
            if operation in _ACTIONS:
                return {
                    "ok": False,
                    "error": (
                        "dispatch_unknown" if operation == "mutate" and exchange_started
                        else "uia_unavailable"
                    ),
                }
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
            if not self._stopping and child is not None and child.stdin is not None:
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
            actions = {"inspect": owner.inspect, "mutate": owner.mutate}
            while line := sys.stdin.buffer.readline(MAX_REQUEST_BYTES + 1):
                if not line.endswith(b"\n") or len(line) > MAX_REQUEST_BYTES:
                    return 2
                result: dict[str, Any]
                operation = None
                try:
                    operation, arguments = json.loads(line)
                    if operation in actions:
                        # Bind arguments before handing control to the mutation path.
                        if type(arguments) is not dict or arguments.keys() != {
                            "hwnd", "pid", "ref", "pattern", "value",
                        }:
                            result = {"result": {"ok": False, "error": "invalid_uia_request"}}
                        else:
                            result = {"result": actions[operation](**arguments)}
                    else:
                        result = {"result": asdict(handlers[operation](**arguments))}
                except Exception as exc:
                    if operation == "mutate" or operation == "inspect":
                        error = "dispatch_unknown" if operation == "mutate" else "uia_unavailable"
                        result = {"result": {"ok": False, "error": error}}
                    elif isinstance(exc, StaleReference):
                        result = {"error": "stale_uia_ref"}
                    elif isinstance(exc, (TypeError, ValueError, KeyError)):
                        result = {"error": "invalid_uia_request"}
                    else:
                        result = {"error": "uia_unavailable"}
                encoded = json.dumps(result).encode() + b"\n"
                if len(encoded) > MAX_RESULT_BYTES:
                    return 2
                sys.stdout.buffer.write(encoded)
                sys.stdout.buffer.flush()
    except Exception:
        return 2
    return 0
