"""Runner-owned fault server bootstrap executed from an external temp copy.

The script imports the installed wheel from its clean virtual environment, then
replaces exactly one backend for a declared failure row. It is test
infrastructure and is never packaged with :mod:`winact_mcp`.
"""

from __future__ import annotations

import argparse
from typing import Any


class PartialDragInputBackend:
    """Delegate real input, then fail once after the button-down was delivered."""

    def __init__(self, backend: Any) -> None:
        self._backend = backend
        self.name = str(getattr(backend, "name", "input"))
        self.unicode_available = bool(getattr(backend, "unicode_available", True))
        self._button_down = False
        self._failed = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._backend, name)

    def move_to(self, x: int, y: int, duration: float = 0.0) -> None:
        if self._button_down and not self._failed:
            from winact_mcp.core.action_engine import ActionDeliveryError

            self._failed = True
            raise ActionDeliveryError(
                "INPUT_PARTIAL",
                requested=1,
                inserted=0,
                stage="drag",
            )
        self._backend.move_to(x, y, duration)

    def mouse_down(
        self,
        x: int | None = None,
        y: int | None = None,
        *,
        button: str = "left",
    ) -> None:
        self._backend.mouse_down(x, y, button=button)
        self._button_down = True

    def mouse_up(
        self,
        x: int | None = None,
        y: int | None = None,
        *,
        button: str = "left",
    ) -> None:
        try:
            self._backend.mouse_up(x, y, button=button)
        finally:
            self._button_down = False


class SidecarTimeoutCaptureBackend:
    """Portable exception-mapping probe, not native process lifecycle evidence.

    No child is launched, stalled, quarantined, or restarted by this adapter.
    The host matrix must keep its native lifecycle row unavailable.
    """

    name = "native"

    @staticmethod
    def _timeout() -> None:
        from winact_mcp.extensions.native.sidecar import NativeSidecarTimeout

        raise NativeSidecarTimeout("injected runner-owned sidecar timeout")

    def diagnostics(self, **_kwargs: object) -> dict[str, object]:
        self._timeout()
        raise AssertionError("unreachable")

    def capture(self, **_kwargs: object) -> object:
        self._timeout()
        raise AssertionError("unreachable")


def inject_fault(context: Any, fault: str) -> None:
    """Attach one bounded test adapter without changing production factories."""

    if fault == "partial-input":
        backend = context.backends.get("input")
        if backend is None:
            raise RuntimeError("fault_input_backend_unavailable")
        wrapped = PartialDragInputBackend(backend)
        context.backends["input"] = wrapped
        context.backends["input_backend"] = wrapped
        return
    if fault == "sidecar-timeout":
        backend = SidecarTimeoutCaptureBackend()
        context.backends["capture"] = backend
        context.backends["capture_backends"] = {"native": backend}
        context.backends.pop("capture_selector", None)
        return
    raise ValueError("fault_kind_invalid")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="desktop-e2e-fault-server")
    parser.add_argument(
        "--fault", choices=("partial-input", "sidecar-timeout"), required=True
    )
    parser.add_argument(
        "--transport", choices=("streamable-http", "sse"), required=True
    )
    parser.add_argument("--host", required=True)
    parser.add_argument("--port", type=int, required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)

    from winact_mcp.runtime import build_tool_context
    from winact_mcp.server import AppConfig, create_app

    context = build_tool_context(host=args.host, port=args.port)
    inject_fault(context, args.fault)
    app = create_app(
        AppConfig(
            transport=args.transport,
            host=args.host,
            port=args.port,
        ),
        context=context,
    )
    app.run(transport=args.transport)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
