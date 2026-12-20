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
_COUNT = r'(?:[0-9]{1,9}|[0-9]{1,3}(?: [0-9]{3}){1,2})'
_FRACTION = re.compile(rf'({_COUNT})\s*/\s*({_COUNT})')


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
        if match is None or not (denominator := int(match[2].replace(' ', ''))):
            return None
        return {'numerator': int(match[1].replace(' ', '')), 'denominator': denominator}
    if kind == 'percent':
        if not text.endswith('%'):
            return None
        text = text[:-1].rstrip()
    if re.fullmatch(_NUMBER, text) is None:
        return None
    number = Decimal(text.replace(' ', '').replace(',', '.').replace('−', '-'))
    return int(number) if number == number.to_integral_value() else float(number)


def _renderings(pixels: Any, *, dark_text: bool = False) -> tuple[Any, Any, Any | None]:
    import numpy as np
    from PIL import Image

    gray = pixels.max(axis=2)
    height, width = gray.shape
    # Give tight regions a quiet border and enlarge the original strokes as
    # well as the contrast rendering. An unscaled glyph is not a useful
    # corroborator when WinRT misses it on every small crop.
    if height * width <= 600_000 and max(height, width) <= 1200:
        low, high = np.percentile(gray, (50, 98))
        source = np.pad(gray, 5, constant_values=int(low))
        shape = (source.shape[1] * 2, source.shape[0] * 2)
        original = np.asarray(Image.fromarray(source).resize(shape, Image.Resampling.BICUBIC))
        # Preserve thin antialiased strokes; do not turn percent signs into
        # guessed digits when the alternative reading lacks the symbol.
        if dark_text and 12 <= height <= 110 and low >= 155 and high - np.percentile(gray, 5) >= 70:
            # Dark ink on a light, textured plaque needs a different
            # polarity. Raising contrast in the original polarity can
            # erase the strokes and leave only the ornament.
            negative = 255 - gray
            floor = np.percentile(negative, 65)
            contrast = np.clip((negative.astype(np.float32) - floor) * 3, 0, 255).astype(np.uint8)
            framed = Image.fromarray(np.pad(contrast, 6))
            enhanced = np.asarray(framed.resize((framed.width * 2, framed.height * 2), Image.Resampling.BICUBIC))
        else:
            floor = low + min(24., (high - low) * .12)
            contrast = np.clip((source.astype(np.float32) - floor) * 2, 0, 255).astype(np.uint8)
            resampling = Image.Resampling.LANCZOS if np.array_equal(source, contrast) else Image.Resampling.BICUBIC
            enhanced = np.asarray(Image.fromarray(contrast).resize(shape, resampling))
        return original, enhanced, source
    contrast = np.clip((gray.astype(np.int16) - 55) * 2, 0, 255).astype(np.uint8)
    return gray, contrast, None


def _text_signature(text: str, preserve_lines: bool) -> str:
    if preserve_lines:
        return '\n'.join(normalize_text(line) for line in text.splitlines() if line.strip())
    return normalize_text(text)


def _native(pixels: Any, language: Language, kind: ReadKind, deadline: float | None,
            *, preserve_lines: bool = False) -> dict[str, Any]:
    import numpy as np

    from winact_mcp.core.item_evidence import _read_crop, ocr_session

    end = deadline if deadline is not None else time.monotonic() + 4.0

    def recognize(gray: Any, russian: bool) -> str:
        remaining = end - time.monotonic()
        if remaining <= 0:
            return ''
        return _read_crop(gray, russian, timeout=min(4., remaining)).strip()

    original, enhanced, source = _renderings(pixels, dark_text=kind == 'text')
    distinct = not np.array_equal(original, enhanced)
    candidates: list[tuple[str, float]] = []
    # Some WinRT language models consistently split a percent sign into
    # digits. A percent field is language-neutral: try a second model, but
    # insist on reading the literal sign rather than repairing those digits.
    languages = ['en', 'ru'] if language == 'auto' or (kind == 'percent' and language == 'ru') else [language]
    disagreements: list[ReadValue] = []
    with ocr_session():
        for lang in languages:
            first = recognize(original, lang == 'ru')
            second = recognize(enhanced, lang == 'ru') if distinct else ''
            a, b = parse_value(first, kind), parse_value(second, kind)
            text = first if a is not None else second if b is not None else first or second
            if not text:
                continue
            if kind == 'text':
                agrees = a is not None and b is not None and (
                    _text_signature(first, preserve_lines) == _text_signature(second, preserve_lines))
            else:
                values = [value for value in (a, b) if value is not None]
                if len(values) == 1 and source is not None:
                    alternate = source
                    if kind == 'percent' and max(source.shape) <= 830:
                        from PIL import Image

                        larger = Image.fromarray(source).resize((source.shape[1] * 3, source.shape[0] * 3),
                                                                Image.Resampling.NEAREST)
                        alternate = np.asarray(larger)
                    third = parse_value(recognize(alternate, lang == 'ru'), kind)
                    if third is not None:
                        values.append(third)
                agrees = len(values) >= 2 and all(value == values[0] for value in values)
                disagreements.extend(values)
            # WinRT does not expose probabilities. This is a repeatability
            # score, not a probability; weak readings always carry a crop.
            candidates.append((text, .85 if agrees else .40))
        text, confidence = max(candidates, key=lambda pair: pair[1], default=('', .40))
        value = parse_value(text, kind)
        if any(score == confidence and (
            _text_signature(candidate, preserve_lines) != _text_signature(text, preserve_lines) if kind == 'text'
            else parse_value(candidate, kind) != value
        ) for candidate, score in candidates) or any(other != value for other in disagreements):
            confidence = .40
        if kind == 'percent' and confidence < .8 and time.monotonic() < end:
            from winact_mcp.ocr.percent_glyph import percent_boundary

            # OCR cannot supply the unit if it misreads the glyph. Prove the
            # symbol geometrically and reread only the prefix as a number.
            boundary = percent_boundary(pixels)
            if boundary is not None:
                prefix = _native(pixels[:, :boundary], language, 'number', end)
                number = prefix.get('text', '')
                value = parse_value(number, 'number')
                if prefix.get('confidence', 0) >= .8 and all(other == value for other in disagreements):
                    text, confidence = number + '%', .85
    return {'available': True, 'backend': 'windows_ocr', 'text': text, 'confidence': confidence}


def read_crop(context: ToolContext, pixels: Any, *, language: Language = 'auto',
              kind: ReadKind = 'text', min_confidence: float = .8, deadline: float | None = None,
              preserve_lines: bool = False) -> OCRReading:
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
            row = _native(pixels, language, kind, deadline, preserve_lines=preserve_lines)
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
