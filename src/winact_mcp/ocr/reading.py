"""Bounded local OCR and conservative parsing for visual state readers."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import math
import re
import subprocess
import time
from typing import Any, Literal

from winact_mcp.core.timing import timed_stage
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
_DIGIT = re.compile(r'[0-9]')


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


def _glyph_ink(pixels: Any) -> Any | None:
    import numpy as np

    height, width = pixels.shape[:2]
    if min(height, width) < 6 or max(height, width) > 64:
        return None
    gray = pixels.max(axis=2)
    border = np.concatenate((gray[0], gray[-1], gray[1:-1, 0], gray[1:-1, -1]))
    background = np.median(border)
    delta = gray.astype(np.float32) - background
    # Require multiple pixels of contrast in either polarity, not a hot pixel.
    levels = np.partition(delta.ravel(), (5, delta.size - 6))
    dark, bright = -levels[5], levels[-6]
    peak = max(dark, bright)
    if peak < 32 or min(dark, bright) > max(24, peak * .4):
        return None
    if dark > bright:
        delta = -delta
    floor = max(10., float(np.percentile(np.abs(border - background), 90)) * 2)
    ys, xs = np.nonzero(delta > floor)
    if not ys.size:
        return None
    top, bottom, left, right = ys.min(), ys.max() + 1, xs.min(), xs.max() + 1
    h, w = bottom - top, right - left
    if h < 6 or w > h * 1.2 or floor >= peak:
        return None
    # Keep all foreground in the bounds; don't select components or infer a
    # character from their shape. The bounds only choose the OCR framing.
    return np.clip((delta[top:bottom, left:right] - floor) / (peak - floor), 0, 1)


def _glyph_renderings(ink: Any) -> tuple[Any, Any]:
    import numpy as np
    from PIL import Image

    def frame(levels: Any, height: int, margin: int, sampling: Image.Resampling) -> Any:
        raster = Image.fromarray((levels * 255).astype(np.uint8))
        content = raster.resize((max(1, round(raster.width * height / raster.height)), height), sampling)
        return np.pad(np.asarray(content), margin)

    return (frame(ink, 40, 14, Image.Resampling.BICUBIC),
            frame(ink ** .65, 58, 22, Image.Resampling.LANCZOS))


def _glyph_contexts(ink: Any) -> list[tuple[Any, re.Pattern[str]]]:
    import os
    from pathlib import Path

    import numpy as np
    from PIL import Image, ImageDraw, ImageFont

    directory = os.environ.get('WINDIR')
    if not directory:
        return []
    font_path = Path(directory) / 'Fonts' / 'segoeui.ttf'
    rasters = []
    for height, left, right, gap in ((20, 'Value:', 'units', 12), (30, 'Value', 'end', 18)):
        try:
            font = ImageFont.truetype(str(font_path), round(height * 1.32))
        except OSError:
            return []
        glyph = Image.fromarray((ink * 255).astype(np.uint8))
        glyph = glyph.resize((max(1, round(glyph.width * height / glyph.height)), height))
        x = 10 + round(font.getlength(left)) + gap
        width = x + glyph.width + gap + round(font.getlength(right)) + 12
        canvas = Image.new('L', (width, height + 28))
        draw = ImageDraw.Draw(canvas)
        draw.text((10, 14 + height), left, anchor='ls', font=font, fill=255)
        canvas.paste(glyph, (x, 14))
        draw.text((x + glyph.width + gap, 14 + height), right, anchor='ls', font=font, fill=255)
        rasters.append((np.asarray(canvas), re.compile(rf'{re.escape(left)} ([0-9]) {right}', re.I)))
    return rasters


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
    glyph = _glyph_ink(pixels) if kind == 'number' else None
    glyph_renderings: tuple[Any, Any] | None = None
    glyph_texts: list[str] = []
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
            if kind == 'text':
                agrees = a is not None and b is not None and (
                    _text_signature(first, preserve_lines) == _text_signature(second, preserve_lines))
            else:
                values = [value for value in (a, b) if value is not None]
                texts = [sample for sample in (first, second) if sample] if glyph is not None else []
                alternate = None
                if len(values) == 1 and source is not None:
                    alternate = source
                    if kind == 'percent' and max(source.shape) <= 830:
                        from PIL import Image

                        larger = Image.fromarray(source).resize((source.shape[1] * 3, source.shape[0] * 3),
                                                                Image.Resampling.NEAREST)
                        alternate = np.asarray(larger)
                    third = recognize(alternate, lang == 'ru')
                    if (value := parse_value(third, kind)) is not None:
                        values.append(value)
                    if glyph is not None and third:
                        texts.append(third)
                if (glyph is not None and len(texts) < 2 and all(_DIGIT.fullmatch(sample) for sample in texts)
                        and time.monotonic() < end):
                    if glyph_renderings is None:
                        glyph_renderings = _glyph_renderings(glyph)
                    for raster in glyph_renderings:
                        if any(previous is not None and np.array_equal(raster, previous)
                               for previous in (original, enhanced, alternate)):
                            continue
                        alternate_text = recognize(raster, lang == 'ru')
                        if alternate_text:
                            texts.append(alternate_text)
                            if _DIGIT.fullmatch(alternate_text):
                                values.append(int(alternate_text))
                    if len(texts) >= 2 and _DIGIT.fullmatch(texts[0]) and all(sample == texts[0] for sample in texts):
                        text = texts[0]
                agrees = len(values) >= 2 and all(value == values[0] for value in values)
                disagreements.extend(values)
                glyph_texts.extend(texts)
            if not text:
                continue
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
        if glyph is not None and _DIGIT.fullmatch(text) and any(other != text for other in glyph_texts):
            # A letter or another digit is conflicting evidence, not a
            # failed read to discard on the way to a numeric result.
            confidence = .40
        if (glyph is not None and confidence < .8 and all(_DIGIT.fullmatch(g) for g in glyph_texts)
                and time.monotonic() < end):
            # WinRT can discard isolated symbols as noise. Neutral printed
            # anchors put the observed glyph inside a line; they never supply
            # the number. Require both exact normalizations, including the
            # original frame's literal digit if either ordinary read found one.
            contextual = []
            for raster, pattern in _glyph_contexts(glyph):
                match = pattern.fullmatch(' '.join(recognize(raster, False).split()))
                if match is not None:
                    contextual.append(match[1])
            if len(contextual) == 2 and len(set((*glyph_texts, *contextual))) == 1:
                text, confidence = contextual[0], .85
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


@timed_stage("ocr")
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
