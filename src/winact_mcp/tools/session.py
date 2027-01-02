"""In-memory transport accounting. Never retain arguments, pixels or item text."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import asdict, dataclass
from hashlib import sha256
from threading import Lock
from time import monotonic
from typing import Any

from pydantic_core import to_json

from ..extensions import SEMANTIC_MUTATIONS
from ..schemas import ToolResultEnvelope
from .context import ToolContext
from .contracts import ToolHandler, bind_tool_handler


@dataclass(slots=True)
class Counts:
    calls: int = 0
    input_bytes: int = 0
    output_bytes: int = 0
    images: int = 0
    image_bytes: int = 0
    pixels: int = 0
    elapsed_us: int = 0
    capture_us: int = 0
    ocr_us: int = 0
    input_us: int = 0
    errors: int = 0
    unverified: int = 0
    repeated_observations: int = 0
    estimated_text_tokens: int = 0


class SessionMetrics:
    def __init__(self) -> None:
        self.lock = Lock()
        self.by_tool: dict[str, Counts] = {}
        self.previous: bytes | None = None
        self.receipts: OrderedDict[str, tuple[float, bytes, dict[str, Any]]] = OrderedDict()

    def record(self, name: str, arguments: dict[str, Any], result: Any, elapsed_us: int,
               stages_ns: dict[str, int] | None = None) -> None:
        request = to_json({'name': name, 'arguments': arguments})
        if isinstance(result, tuple):
            blocks, body = result
            error = False
        else:
            blocks = getattr(result, 'content', [])
            body = getattr(result, 'structuredContent', None) or {}
            error = getattr(result, 'isError', False)
        content = []
        encoded = image_bytes = images = 0
        for block in blocks:
            if block.type == 'image':
                # Base64 is ASCII without JSON escapes. Avoid serializing large images twice.
                images += 1
                encoded += len(block.data)
                image_bytes += len(block.data) // 4 * 3 - (2 if block.data.endswith('==') else int(block.data.endswith('=')))
                content.append({**block.model_dump(by_alias=True, exclude_none=True, exclude={'data'}), 'data': ''})
            else:
                content.append(block.model_dump(by_alias=True, exclude_none=True))
        reply = to_json({'content': content, 'structuredContent': body, 'isError': error})
        image = body.get('image') or {}
        data = body.get('data') or {}
        pixels = (image.get('width') or 0) * (image.get('height') or 0)
        if images and not pixels and name == 'read_regions':
            pixels = sum(r.get('image_width', 0) * r.get('image_height', 0) for r in data.get('regions', []))
        observation = sha256(request).digest() if name in {'observe', 'observe_regions', 'screenshot', 'read_regions'} else None
        with self.lock:
            row = self.by_tool.get(name)
            if row is None:
                row = self.by_tool[name] = Counts()
            row.calls += 1
            row.input_bytes += len(request)
            row.output_bytes += len(reply) + encoded
            row.images += images
            row.image_bytes += image_bytes
            row.pixels += pixels
            row.elapsed_us += elapsed_us
            if stages_ns:
                row.capture_us += stages_ns.get("capture", 0) // 1000
                row.ocr_us += stages_ns.get("ocr", 0) // 1000
                row.input_us += stages_ns.get("input", 0) // 1000
            row.errors += int(error or body.get('status', 'ok') != 'ok')
            if name in SEMANTIC_MUTATIONS:
                row.unverified += int('dispatched' in data and data['dispatched'] is not False and data.get('verified') is not True)
            else:
                row.unverified += int('input_sent' in data and data.get('input_sent') is not False and data.get('effect_verified') is not True)
            row.repeated_observations += int(observation is not None and observation == self.previous)
            if observation is not None:
                self.previous = observation
            row.estimated_text_tokens += (len(request) + len(reply) + 3) // 4

    def remember(self, operation_id: str, token: str, details: dict[str, Any]) -> None:
        # Only public-safe bounded action receipts; never cache a complete tool payload.
        with self.lock:
            self.receipts[operation_id] = monotonic() + 300, sha256(token.encode()).digest(), details
            if len(self.receipts) > 64:
                self.receipts.popitem(last=False)

    def report(self) -> dict[str, Any]:
        with self.lock:
            rows = {name: asdict(row) for name, row in self.by_tool.items()}
        return {'scope': 'runtime', 'tools': rows,
                'totals': {key: sum(row[key] for row in rows.values()) for key in asdict(Counts())},
                'token_estimator': 'utf8_json_bytes_div_4_excluding_image_data', 'client_tokens': None}


def session_metrics(context: ToolContext, operation_id: str | None = None,
                    control_lease_token: str | None = None) -> ToolResultEnvelope:
    from ..core.input_service import lease

    if not context.check_policy('session_metrics', {}):
        return ToolResultEnvelope(tool='session_metrics', status='policy_denied', text='policy_denied')
    metrics: SessionMetrics = context.backends['session_metrics']
    if operation_id is None:
        data = metrics.report()
    else:
        with metrics.lock:
            entry = metrics.receipts.get(operation_id)
        if (not entry or not control_lease_token or entry[0] <= monotonic()
                or entry[1] != sha256(control_lease_token.encode()).digest()
                or not lease(context).validate(token=control_lease_token)['ok']):
            return ToolResultEnvelope(tool='session_metrics', status='error', error='unknown_operation', text='unknown_operation')
        data = {'operation_id': operation_id, **entry[2]}
    return ToolResultEnvelope(tool='session_metrics', status='ok', text='ok', data=data)


def tool_handlers(context: ToolContext) -> dict[str, ToolHandler]:
    if 'session_metrics' not in context.backends:
        context.backends['session_metrics'] = SessionMetrics()
    return {'session_metrics': bind_tool_handler(session_metrics, context)}
