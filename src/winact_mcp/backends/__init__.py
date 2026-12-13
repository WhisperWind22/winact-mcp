"""Public import-safe runtime backend boundaries."""

from .base import (
    AvailabilityState,
    BackendDisabledError,
    BackendError,
    BackendStatus,
    BackendUnavailableError,
    UnsupportedPlatformError,
)
from .capture import (
    CaptureBackend,
    CaptureBackendFactory,
    CaptureFrame,
    CaptureRegion,
)
from .input import InputBackend, InputBackendFactory

__all__ = [
    "AvailabilityState",
    "BackendDisabledError",
    "BackendError",
    "BackendStatus",
    "BackendUnavailableError",
    "CaptureBackend",
    "CaptureBackendFactory",
    "CaptureFrame",
    "CaptureRegion",
    "InputBackend",
    "InputBackendFactory",
    "UnsupportedPlatformError",
]
