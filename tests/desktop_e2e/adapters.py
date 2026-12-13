"""Privacy-safe public MCP transport adapters for the serial host runner."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urlsplit

from desktop_e2e import ensure_loopback_url
from tests.desktop_e2e.models import ScenarioObservation


Exchange = Callable[[str, str, str, Mapping[str, object] | None], Mapping[str, object]]


@dataclass(frozen=True, slots=True)
class CleanupCounts:
    """The only input/control lifecycle values admitted to matrix evidence."""

    held_keys: int
    held_buttons: int
    active_leases: int


class PublicSession(Protocol):
    """A fresh public transport session with no reportable protocol material."""

    transport: str
    endpoint: str

    def execute(
        self, *, tool_name: str = "server_info", arguments: Mapping[str, object] | None = None
    ) -> tuple[bool, bool, str, str]: ...


class _TransportUnavailable(Exception):
    pass


class _ProtocolInvalid(Exception):
    pass


def _ok(value: object) -> bool:
    return isinstance(value, Mapping) and value.get("state") == "ok"


def _call_result(value: object) -> tuple[str, str]:
    if not _ok(value):
        raise _ProtocolInvalid
    assert isinstance(value, Mapping)
    fixture = value.get("fixture")
    product = value.get("product")
    result_code = value.get("result_code")
    if fixture not in {"matches", "mismatch"} or product not in {"passed", "failed"}:
        raise _ProtocolInvalid
    if result_code != "ok":
        raise _ProtocolInvalid
    return str(fixture), str(product)


def _list_result(value: object) -> bool:
    if not _ok(value):
        raise _ProtocolInvalid
    assert isinstance(value, Mapping)
    count = value.get("tool_count")
    if not isinstance(count, int) or isinstance(count, bool) or not 1 <= count <= 1000:
        raise _ProtocolInvalid
    return value.get("manifest") == "matched"


def _post(
    exchange: Exchange,
    endpoint: str,
    path: str,
    method: str,
    *,
    params: Mapping[str, object] | None = None,
) -> Mapping[str, object]:
    try:
        request: dict[str, object] = {"method": method}
        if params is not None:
            request["params"] = dict(params)
        return exchange(endpoint, "POST", path, request)
    except Exception as exc:
        raise _TransportUnavailable from exc


def _payload(response: Mapping[str, object], error: str) -> Mapping[str, object]:
    """Select one structured public envelope without retaining its text form."""

    if not isinstance(response, Mapping):
        raise ValueError(error)
    nested = response.get("data")
    return nested if isinstance(nested, Mapping) else response


def _count(value: object, error: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= 1_000_000:
        raise ValueError(error)
    return value


def call_input_status(response: Mapping[str, object]) -> tuple[int, int]:
    """Reduce public input status to counts before matrix evidence can form."""

    payload = _payload(response, "cleanup_input_status")
    if payload.get("status") != "ok":
        raise ValueError("cleanup_input_status")
    held_inputs = payload.get("held_inputs")
    if not isinstance(held_inputs, Mapping):
        raise ValueError("cleanup_input_status")
    counts = held_inputs.get("counts")
    if not isinstance(counts, Mapping) or set(counts) != {"keys", "buttons"}:
        raise ValueError("cleanup_input_status")
    return (
        _count(counts.get("keys"), "cleanup_input_status"),
        _count(counts.get("buttons"), "cleanup_input_status"),
    )


def call_control_lease_status(response: Mapping[str, object]) -> int:
    """Reduce control lease status to zero-or-one active lease count."""

    payload = _payload(response, "cleanup_control_lease")
    if payload.get("status") != "ok":
        raise ValueError("cleanup_control_lease")
    lease = payload.get("control_lease")
    if not isinstance(lease, Mapping) or not isinstance(lease.get("active"), bool):
        raise ValueError("cleanup_control_lease")
    return 1 if lease["active"] else 0


def reduce_sidecar_status(response: Mapping[str, object]) -> tuple[bool, bool]:
    """Retain only closed sidecar lifecycle facts; never an executable or PID."""

    payload = _payload(response, "cleanup_sidecar")
    state = payload.get("state")
    if state not in {"up", "down", "quarantined"}:
        raise ValueError("cleanup_sidecar")
    return state == "up", state == "quarantined"


class StreamableHttpSession:
    """One fresh Streamable HTTP lifecycle rooted at the protected ``/mcp`` path."""

    transport = "streamable_http"

    def __init__(self, endpoint: str, exchange: Exchange) -> None:
        safe_endpoint = ensure_loopback_url(endpoint)
        if urlsplit(safe_endpoint).path != "/mcp":
            raise ValueError("streamable_http_endpoint")
        self.endpoint = safe_endpoint
        self._exchange = exchange

    def execute(
        self, *, tool_name: str = "server_info", arguments: Mapping[str, object] | None = None
    ) -> tuple[bool, bool, str, str]:
        initialized = _post(self._exchange, self.endpoint, "/mcp", "initialize")
        if not _ok(initialized):
            raise _ProtocolInvalid
        listed = _list_result(_post(self._exchange, self.endpoint, "/mcp", "tools/list"))
        fixture, product = _call_result(
            _post(
                self._exchange,
                self.endpoint,
                "/mcp",
                "tools/call",
                params={"name": tool_name, "arguments": dict(arguments or {})},
            )
        )
        return True, listed, fixture, product


class LegacySseSession:
    """One fresh SSE lifecycle using only its negotiated ``/messages`` route."""

    transport = "sse"

    def __init__(self, endpoint: str, exchange: Exchange) -> None:
        safe_endpoint = ensure_loopback_url(endpoint)
        if urlsplit(safe_endpoint).path != "/sse":
            raise ValueError("sse_endpoint")
        self.endpoint = safe_endpoint
        self._exchange = exchange

    def _message_path(self) -> str:
        try:
            response = self._exchange(self.endpoint, "GET", "/sse", None)
        except Exception as exc:
            raise _TransportUnavailable from exc
        if not _ok(response):
            raise _ProtocolInvalid
        assert isinstance(response, Mapping)
        route = response.get("message_path")
        if not isinstance(route, str):
            raise _ProtocolInvalid
        parsed = urlsplit(route)
        if parsed.scheme or parsed.netloc or parsed.path != "/messages" or not parsed.query:
            raise _ProtocolInvalid
        return route

    def execute(
        self, *, tool_name: str = "server_info", arguments: Mapping[str, object] | None = None
    ) -> tuple[bool, bool, str, str]:
        route = self._message_path()
        if not _ok(_post(self._exchange, self.endpoint, route, "initialize")):
            raise _ProtocolInvalid
        if not _ok(
            _post(self._exchange, self.endpoint, route, "notifications/initialized")
        ):
            raise _ProtocolInvalid
        listed = _list_result(_post(self._exchange, self.endpoint, route, "tools/list"))
        fixture, product = _call_result(
            _post(
                self._exchange,
                self.endpoint,
                route,
                "tools/call",
                params={"name": tool_name, "arguments": dict(arguments or {})},
            )
        )
        return True, listed, fixture, product


class PublicMcpAdapter:
    """Reduce a complete public transport lifecycle to one declared observation."""

    # Exchange-backed sessions are a portable contract seam.  They can prove
    # reducer behavior, but never runner-owned installed-wheel wire evidence.
    evidence_kind = "portable_non_attesting"

    def __init__(self, session: PublicSession) -> None:
        self._session = session

    def observe(
        self,
        scenario_id: str,
        *,
        tool_name: str = "server_info",
        arguments: Mapping[str, object] | None = None,
    ) -> ScenarioObservation:
        try:
            initialized, listed, fixture, product = self._session.execute(
                tool_name=tool_name, arguments=arguments
            )
        except _TransportUnavailable:
            return ScenarioObservation(
                scenario_id=scenario_id,
                delivery="not_started",
                schema_contract="not_applicable",
                fixture_observation="not_applicable",
                product_behavior="not_applicable",
                comparison="not_applicable",
            )
        except _ProtocolInvalid:
            return ScenarioObservation(
                scenario_id=scenario_id,
                delivery="not_started",
                schema_contract="invalid",
                fixture_observation="not_applicable",
                product_behavior="not_applicable",
                comparison="not_applicable",
            )
        return ScenarioObservation(
            scenario_id=scenario_id,
            delivery="verified" if initialized else "not_started",
            schema_contract="valid" if listed else "invalid",
            fixture_observation=fixture,
            product_behavior=product,
            comparison="matches" if fixture == "matches" else "mismatch",
        )


class LegacyTranslation(Protocol):
    """Host-local conversion from one generic row to an oracle request."""

    def __call__(
        self,
        scenario_id: str,
        *,
        tool_name: str,
        arguments: Mapping[str, object],
    ) -> tuple[str, Mapping[str, object]]: ...


@dataclass(frozen=True, slots=True)
class LegacyScenarioTranslator:
    """Host-local generic-row translator with no legacy discovery surface."""

    _translate: LegacyTranslation

    def translate(
        self,
        scenario_id: str,
        *,
        tool_name: str,
        arguments: Mapping[str, object],
    ) -> tuple[str, Mapping[str, object]]:
        translated_tool, translated_arguments = self._translate(
            scenario_id, tool_name=tool_name, arguments=dict(arguments)
        )
        if (
            not isinstance(translated_tool, str)
            or not translated_tool
            or not isinstance(translated_arguments, Mapping)
        ):
            raise ValueError("legacy_translation_invalid")
        return translated_tool, dict(translated_arguments)


class LegacyOracleAdapter:
    """Call a loopback oracle only through a generic scenario translation."""

    def __init__(
        self,
        endpoint: str,
        session: PublicSession,
        translator: LegacyScenarioTranslator,
    ) -> None:
        self._endpoint = ensure_loopback_url(endpoint)
        if getattr(session, "endpoint", None) != self._endpoint:
            raise ValueError("legacy_oracle_endpoint")
        self._session = session
        self._translator = translator

    def observe(
        self,
        scenario_id: str,
        *,
        tool_name: str = "server_info",
        arguments: Mapping[str, object] | None = None,
    ) -> ScenarioObservation:
        translated_tool, translated_arguments = self._translator.translate(
            scenario_id,
            tool_name=tool_name,
            arguments=arguments or {},
        )
        return PublicMcpAdapter(self._session).observe(
            scenario_id,
            tool_name=translated_tool,
            arguments=translated_arguments,
        )
