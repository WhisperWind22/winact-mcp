"""Bounded local OCR and conservative parsing for visual state readers."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import math
import re
import subprocess
import time
from typing import Any, Literal

from winact_mcp.tools.context import ToolContext

Language = Literal['auto', 'en', 'ru']
ReadKind = Literal['text', 'number', 'percent', 'fraction']
ReadValue = str | int | float | dict[str, int]
ReadStatus = Literal['confirmed', 'uncertain', 'unavailable']

_MAX_PIXELS = 10_000_000
_MAX_CHARS = 16_384
_NUMBER = r'[+−-]?(?:[0-9]{1,3}(?: [0-9]{3})+|[0-9]+)(?:[.,][0-9]+)?'
_FRACTION = re.compile(r'([0-9]{1,9})\s*/\s*([0-9]{1,9})')


@dataclass(frozen=True, slots=True)
class OCRReading:
    text: str | None
    value: ReadValue | None
    confidence: float | None
    status: ReadStatus
    backend: str | None


def normalize_text(text: str) -> str:
    return ' '.join(text.casefold().split())


def parse_value(text: str, kind: ReadKind) -> ReadValue | None:
    if kind == 'text':
        return text or None
    text = ' '.join(text.strip().split())
    if len(text) > 32:
        return None
    if kind == 'fraction':
        match = _FRACTION.fullmatch(text)
        if match is None or not (denominator := int(match[2])):
            return None
        return {'numerator': int(match[1]), 'denominator': denominator}
    if kind == 'percent':
        if not text.endswith('%'):
            return None
        text = text[:-1].rstrip()
    if re.fullmatch(_NUMBER, text) is None:
        return None
    number = Decimal(text.replace(' ', '').replace(',', '.').replace('−', '-'))
    return int(number) if number == number.to_integral_value() else float(number)


def _native(pixels: Any, language: Language, kind: ReadKind, deadline: float | None) -> dict[str, Any]:
    import numpy as np
    from PIL import Image

    from winact_mcp.core.item_evidence import _read_crop, ocr_session

    end = deadline if deadline is not None else time.monotonic() + 4.0

    def recognize(gray: Any, russian: bool) -> str:
        remaining = end - time.monotonic()
        if remaining <= 0:
            return ''
        return _read_crop(gray, russian, timeout=min(4., remaining)).strip()

    gray = pixels.max(axis=2)
    height, width = gray.shape
    # Keep color highlights on dark translucent panels. A second rendering
    # suppresses bleed-through and enlarges glyphs when the engine allows it.
    contrast = np.clip((gray.astype(np.int16) - 55) * 2, 0, 255).astype(np.uint8)
    if max(height, width) <= 1600 and height * width <= 1_500_000:
        contrast = np.asarray(Image.fromarray(contrast).resize((width * 2, height * 2), Image.Resampling.BILINEAR))
    candidates: list[tuple[str, float]] = []
    languages = [language] if language != 'auto' else ['en', 'ru']
    with ocr_session():
        for lang in languages:
            first = recognize(gray, lang == 'ru')
            second = recognize(contrast, lang == 'ru')
            text = first or second
            if not text:
                continue
            a, b = parse_value(first, kind), parse_value(second, kind)
            agrees = (normalize_text(first) == normalize_text(second) if kind == 'text' else a == b)
            # WinRT does not expose probabilities. This is a repeatability
            # score, not a probability; weak readings always carry a crop.
            confidence = .85 if a is not None and b is not None and agrees else .40
            candidates.append((text, confidence))
    if not candidates:
        return {'backend': 'windows_ocr', 'available': True}
    text, confidence = max(candidates, key=lambda pair: pair[1])
    if any(score == confidence and (
        normalize_text(candidate) != normalize_text(text) if kind == 'text'
        else parse_value(candidate, kind) != parse_value(text, kind)
    ) for candidate, score in candidates):
        confidence = .40
    return {'available': True, 'backend': 'windows_ocr', 'text': text, 'confidence': confidence}


def read_crop(context: ToolContext, pixels: Any, *, language: Language = 'auto',
              kind: ReadKind = 'text', min_confidence: float = .8, deadline: float | None = None) -> OCRReading:
    """Recognize one RGB crop. Unconfirmed values are always null, never zero-filled."""
    import numpy as np
    import sys

    unavailable = OCRReading(None, None, None, 'unavailable', None)
    if (not isinstance(pixels, np.ndarray) or pixels.dtype != np.uint8 or pixels.ndim != 3
            or pixels.shape[2] != 3 or not 0 < pixels.shape[0] * pixels.shape[1] <= _MAX_PIXELS
            or max(pixels.shape[:2]) > 4096):
        return unavailable
    backend = context.backends.get('region_ocr')
    try:
        if callable(backend):
            row = backend(pixels, language=language, kind=kind)
        elif sys.platform == 'win32':
            row = _native(pixels, language, kind, deadline)
        else:
            return unavailable
    except (ImportError, OSError, RuntimeError, subprocess.SubprocessError, ValueError):
        return unavailable
    if not isinstance(row, dict) or not row.get('available'):
        return unavailable
    engine = row.get('backend')
    text = row.get('text')
    text = text.strip() if isinstance(text, str) and len(text) <= _MAX_CHARS else None
    confidence = row.get('confidence')
    if (not isinstance(confidence, (int, float)) or isinstance(confidence, bool)
            or not math.isfinite(confidence) or not 0 <= confidence <= 1):
        confidence = None
    value = parse_value(text, kind) if text else None
    confirmed = value is not None and confidence is not None and confidence >= min_confidence
    return OCRReading(text, value if confirmed else None, confidence,
                      'confirmed' if confirmed else 'uncertain', engine if isinstance(engine, str) else None)
