from __future__ import annotations

from importlib.machinery import ModuleSpec
from typing import Any

import pytest

from winact_mcp.backends import (
    AvailabilityState,
    BackendStatus,
    BackendUnavailableError,
    UnsupportedPlatformError,
)
from winact_mcp.backends.capture import (
    CaptureBackendSelector,
    CaptureBackendFactory,
    CaptureFrame,
    CaptureRegion,
    MssCaptureBackend,
    capture_frame_to_rgb_array,
    select_capture_backend,
)
from winact_mcp.extensions.native import NativeSidecarConfig


def available_spec(name: str) -> ModuleSpec:
    return ModuleSpec(name, loader=None)


def test_capture_region_validation_and_selection_are_pure() -> None:
    region = CaptureRegion.from_mapping(
        {"left": -10, "top": 4, "width": 30, "height": 20}
    )
    assert region.as_monitor() == {
        "left": -10,
        "top": 4,
        "width": 30,
        "height": 20,
    }
    with pytest.raises(ValueError, match="positive"):
        CaptureRegion.from_mapping({"width": 0, "height": 1})
    assert select_capture_backend("mss", "wgc") == "native"
    assert select_capture_backend() == "mss"


def test_capture_frame_to_rgb_array_handles_stride_and_bgra() -> None:
    frame = CaptureFrame(
        backend="native",
        width=2,
        height=1,
        stride=12,
        pixel_format="BGRA8",
        data=bytes((3, 2, 1, 255, 6, 5, 4, 255, 0, 0, 0, 0)),
    )

    assert capture_frame_to_rgb_array(frame).tolist() == [[[1, 2, 3], [4, 5, 6]]]

    invalid = CaptureFrame(
        backend="mss",
        width=1,
        height=1,
        stride=2,
        pixel_format="RGB8",
        data=b"\x00\x00",
    )
    with pytest.raises(ValueError, match="stride"):
        capture_frame_to_rgb_array(invalid)


class _CaptureBackend:
    def __init__(self, name: str) -> None:
        self.name = name
        self.requests: list[dict[str, Any]] = []

    def capture(self, **kwargs: Any) -> CaptureFrame:
        self.requests.append(kwargs)
        return CaptureFrame(
            backend=self.name,
            width=1,
            height=1,
            stride=3,
            pixel_format="RGB8",
            data=b"\x00\x01\x02",
        )

    def close(self) -> None:
        pass


def test_capture_selector_reports_requested_selected_and_declared_fallback() -> None:
    mss = _CaptureBackend("mss")
    native = _CaptureBackend("native")
    unavailable = BackendStatus(
        name="native", state=AvailabilityState.UNAVAILABLE, reason="private path"
    )

    def create(name: str) -> _CaptureBackend:
        if name == "native":
            raise BackendUnavailableError(unavailable)
        return mss

    selector = CaptureBackendSelector(
        configured_backend="wgc",
        fallback_backend="mss",
        create_backend=create,
    )
    fallback = selector.capture()
    assert (fallback.requested_backend, fallback.selected_backend) == ("wgc", "mss")
    assert fallback.fallback_used is True

    explicit = CaptureBackendSelector(
        configured_backend="mss",
        create_backend=lambda name: native if name == "native" else mss,
    ).capture(requested_backend="dxgi")
    assert (explicit.requested_backend, explicit.selected_backend) == ("dxgi", "native")
    assert explicit.fallback_used is False
    assert native.requests and native.requests[-1]["target"] is None


def test_capture_selector_rejects_unavailable_explicit_backend_without_fallback() -> None:
    unavailable = BackendStatus(
        name="native", state=AvailabilityState.UNAVAILABLE, reason="C:/private/path"
    )
    selector = CaptureBackendSelector(
        configured_backend="mss",
        fallback_backend="mss",
        create_backend=lambda _name: (_ for _ in ()).throw(BackendUnavailableError(unavailable)),
    )

    with pytest.raises(Exception) as raised:
        selector.capture(requested_backend="wgc")

    assert getattr(raised.value, "code", None) == "capture_backend_unavailable"
    assert "private" not in str(raised.value).casefold()


def test_capture_selector_closes_only_owned_lazy_backends_once() -> None:
    from unittest.mock import Mock
    borrowed = _CaptureBackend("mss")
    borrowed.close = Mock()  # type: ignore[method-assign]
    owned = _CaptureBackend("native")
    owned.close = Mock()  # type: ignore[method-assign]
    selector = CaptureBackendSelector(
        configured_backend="mss", backends={"mss": borrowed},
        create_backend=lambda _name: owned,
    )
    selector.capture(requested_backend="native")
    selector.close()
    selector.close()
    owned.close.assert_called_once_with()
    borrowed.close.assert_not_called()
    with pytest.raises(Exception) as raised:
        selector.capture()
    assert getattr(raised.value, "code", None) == "capture_backend_unavailable"


def test_capture_selector_closes_remaining_owned_backends_after_failure() -> None:
    from unittest.mock import Mock
    first = _CaptureBackend("mss")
    first.close = Mock(side_effect=OSError("close failed"))  # type: ignore[method-assign]
    second = _CaptureBackend("native")
    second.close = Mock()  # type: ignore[method-assign]
    selector = CaptureBackendSelector(
        configured_backend="mss",
        create_backend=lambda name: first if name == "mss" else second,
    )
    selector.capture()
    selector.capture(requested_backend="native")
    with pytest.raises(OSError):
        selector.close()
    second.close.assert_called_once_with()
    selector.close()
    first.close.assert_called_once_with()


@pytest.mark.parametrize(
    ("width", "height"),
    [
        pytest.param(16_385, 1, id="width"),
        pytest.param(1, 16_385, id="height"),
        pytest.param(4_001, 4_000, id="pixel-area"),
        pytest.param(100_000_000, 100_000_000, id="huge-square"),
        pytest.param(2**63, 1, id="int64-width"),
        pytest.param(1, 2**63, id="int64-height"),
    ],
)
@pytest.mark.parametrize("constructor", ["direct", "from-mapping"])
def test_capture_region_rejects_dimensions_above_capture_bounds(
    width: int,
    height: int,
    constructor: str,
) -> None:
    with pytest.raises(ValueError):
        if constructor == "direct":
            CaptureRegion(left=0, top=0, width=width, height=height)
        else:
            CaptureRegion.from_mapping({"width": width, "height": height})


@pytest.mark.parametrize(
    ("width", "height"),
    [
        pytest.param(16_384, 1, id="exact-width"),
        pytest.param(1, 16_384, id="exact-height"),
        pytest.param(4_000, 4_000, id="exact-pixel-area"),
    ],
)
def test_capture_region_accepts_dimensions_at_capture_bounds(
    width: int,
    height: int,
) -> None:
    direct = CaptureRegion(left=0, top=0, width=width, height=height)
    mapped = CaptureRegion.from_mapping({"width": width, "height": height})

    assert (direct.width, direct.height) == (width, height)
    assert mapped == direct


@pytest.mark.parametrize(
    ("width", "height"),
    [
        pytest.param(16_385, 1, id="width"),
        pytest.param(1, 16_385, id="height"),
        pytest.param(4_001, 4_000, id="pixel-area"),
    ],
)
def test_mss_rejects_oversized_monitor_mapping_before_grab(
    width: int,
    height: int,
) -> None:
    class Context:
        monitors = [{"left": 0, "top": 0, "width": width, "height": height}]

        def __init__(self) -> None:
            self.grabs: list[Any] = []

        def grab(self, target: Any) -> Any:
            self.grabs.append(target)
            raise AssertionError("grab must not run for an oversized monitor")

    context = Context()

    class MssModule:
        @staticmethod
        def mss() -> Context:
            return context

    backend = MssCaptureBackend(module_loader=lambda _name: MssModule())

    with pytest.raises(ValueError):
        backend.capture(monitor=0)

    assert context.grabs == []


@pytest.mark.parametrize(
    ("width", "height"),
    [
        pytest.param(16_385, 1, id="width"),
        pytest.param(1, 16_385, id="height"),
        pytest.param(4_001, 4_000, id="pixel-area"),
    ],
)
def test_mss_rejects_oversized_returned_dimensions_before_rgb_access(
    width: int,
    height: int,
) -> None:
    class Shot:
        def __init__(self) -> None:
            self.width = width
            self.height = height
            self.rgb_accesses = 0

        @property
        def rgb(self) -> bytes:
            self.rgb_accesses += 1
            raise AssertionError("rgb must not be accessed for oversized dimensions")

    shot = Shot()

    class Context:
        monitors = [{"left": 0, "top": 0, "width": 1, "height": 1}]

        def __init__(self) -> None:
            self.grabs: list[Any] = []

        def grab(self, target: Any) -> Shot:
            self.grabs.append(target)
            return shot

    context = Context()

    class MssModule:
        @staticmethod
        def mss() -> Context:
            return context

    backend = MssCaptureBackend(module_loader=lambda _name: MssModule())

    with pytest.raises(RuntimeError):
        backend.capture(monitor=0)

    assert len(context.grabs) == 1
    assert shot.rgb_accesses == 0


def test_probe_does_not_import_or_initialize_mss() -> None:
    imports: list[str] = []
    factory = CaptureBackendFactory(
        finder=available_spec,
        module_loader=lambda name: imports.append(name),
    )
    status = factory.probe("mss", platform_name="Windows")
    assert status.state is AvailabilityState.AVAILABLE
    assert imports == []


def test_capture_probe_is_deterministic_when_unsupported_or_missing() -> None:
    finder_calls: list[str] = []

    def finder(name: str) -> None:
        finder_calls.append(name)
        return None

    factory = CaptureBackendFactory(finder=finder)
    unsupported = factory.probe("mss", platform_name="Linux")
    assert unsupported.state is AvailabilityState.UNSUPPORTED_PLATFORM
    assert finder_calls == []
    missing = factory.probe("mss", platform_name="Windows")
    assert missing.state is AvailabilityState.UNAVAILABLE
    assert missing.reason == "mss is not installed"
    assert finder_calls == ["mss"]
    with pytest.raises(UnsupportedPlatformError, match="requires Windows"):
        factory.create("mss", platform_name="Linux")


def test_explicit_mss_creation_and_capture_use_injected_module() -> None:
    class Shot:
        width = 2
        height = 1
        rgb = b"\x01\x02\x03\x04\x05\x06"

    class Context:
        monitors = [
            {"left": 0, "top": 0, "width": 4, "height": 2},
            {"left": 0, "top": 0, "width": 2, "height": 1},
        ]

        def __init__(self) -> None:
            self.grabs: list[Any] = []
            self.closed = False

        def grab(self, target: Any) -> Shot:
            self.grabs.append(target)
            return Shot()

        def close(self) -> None:
            self.closed = True

    context = Context()

    class MssModule:
        @staticmethod
        def mss() -> Context:
            return context

    imports: list[str] = []

    def loader(name: str) -> MssModule:
        imports.append(name)
        return MssModule()

    factory = CaptureBackendFactory(finder=available_spec, module_loader=loader)
    backend = factory.create("mss", platform_name="Windows")
    assert imports == ["mss"]
    frame = backend.capture()
    assert frame.backend == "mss"
    assert (frame.width, frame.height, frame.stride) == (2, 1, 6)
    assert frame.pixel_format == "RGB8"
    assert frame.data == Shot.rgb
    backend.close()
    assert context.closed is True


def test_native_capture_is_disabled_by_default() -> None:
    for platform_name in ("Windows", "Linux"):
        status = CaptureBackendFactory().probe(
            "native",
            platform_name=platform_name,
            native_config=NativeSidecarConfig(),
        )
        assert status.state is AvailabilityState.DISABLED
        assert status.reason == "native sidecar is disabled"
