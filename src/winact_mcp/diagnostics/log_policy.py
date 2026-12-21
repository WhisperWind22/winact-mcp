"""Keep raw transport diagnostics out of WinAct-owned process logs."""

from collections.abc import Iterator
from contextlib import contextmanager
import logging


# These sources log whole requests, responses, or opaque session IDs. Their
# messages aren't a structured redaction boundary. WinAct's action audit is.
_WIRE_LOGGERS = (
    "mcp.server.sse",
    "mcp.server.streamable_http",
    "mcp.server.streamable_http_manager",
    "mcp.server.transport_security",
    "mcp.server.lowlevel.server",
    "mcp.client.sse",
    "mcp.client.streamable_http",
    "client",  # MCP ClientSession's logger name.
    "sse_starlette.sse",
    "httpx",
    "httpcore.http11",
    "httpcore.http2",
    "uvicorn.access",  # Request targets include the SSE session ID.
)


class _TransportFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if record.name in _WIRE_LOGGERS:
            return False
        if record.name == "uvicorn.error":
            return record.exc_info is None
        # MCP logs failed request validation using the root logger directly.
        source = record.pathname.replace("\\", "/")
        return not source.endswith("/mcp/shared/session.py")


@contextmanager
def private_transport_logs() -> Iterator[None]:
    """Scope wire-log suppression to a launcher or diagnostic exchange."""
    guard = _TransportFilter()
    loggers = [
        logging.getLogger(name)
        for name in (*_WIRE_LOGGERS, "uvicorn.error", "root")
    ]
    for logger in loggers:
        logger.addFilter(guard)
    try:
        yield
    finally:
        for logger in loggers:
            logger.removeFilter(guard)
