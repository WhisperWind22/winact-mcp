"""Local, independent visual evidence for a parsed PoE 2 clipboard item."""

from __future__ import annotations

from collections import Counter
from decimal import Decimal
import importlib
from pathlib import Path
import re
import struct
import subprocess
import sys
from threading import Timer
from typing import Any

from winact_mcp.core.tooltip import _MAX_HEIGHT, _MAX_WIDTH, _runs

_TIMEOUT = 4.0
_HEADER = struct.Struct("<HHB")

# Static Windows PowerShell 5.1 program. Only the dimensions, language selector
# and Gray8 crop travel over stdin. Neither item text nor pixels enter argv.
_WINRT = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$reader = [System.IO.BinaryReader]::new([Console]::OpenStandardInput())
$w = $reader.ReadUInt16()
$h = $reader.ReadUInt16()
$tag = if ($reader.ReadByte()) { 'ru' } else { 'en' }
$bytes = $reader.ReadBytes($w * $h)
if ($bytes.Length -ne $w * $h) { exit 1 }
$ocr = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]
$engine = $null
foreach ($language in $ocr::AvailableRecognizerLanguages) {
    if ($language.LanguageTag.Split('-')[0] -eq $tag) {
        $engine = $ocr::TryCreateFromLanguage($language)
        break
    }
}
if ($null -eq $engine) { exit 1 }
$buffer = [System.Runtime.InteropServices.WindowsRuntime.WindowsRuntimeBufferExtensions]::AsBuffer($bytes)
$bitmap = [Windows.Graphics.Imaging.SoftwareBitmap, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
$format = [Windows.Graphics.Imaging.BitmapPixelFormat, Windows.Graphics.Imaging, ContentType=WindowsRuntime]::Gray8
$alpha = [Windows.Graphics.Imaging.BitmapAlphaMode, Windows.Graphics.Imaging, ContentType=WindowsRuntime]::Ignore
$image = $bitmap::CreateCopyFromBuffer($buffer, $format, $w, $h, $alpha)
$operation = $engine.RecognizeAsync($image)
$resultType = [Windows.Media.Ocr.OcrResult, Windows.Foundation, ContentType=WindowsRuntime]
foreach ($method in [System.WindowsRuntimeSystemExtensions].GetMethods()) {
    if ($method.Name -eq 'AsTask' -and $method.GetParameters().Length -eq 1 -and
        $method.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1') {
        $task = $method.MakeGenericMethod($resultType).Invoke($null, @($operation))
        $result = $task.GetAwaiter().GetResult()
        # WinRT sometimes reads right-aligned values before their labels.
        # Pair by screen position, never by values expected from the clipboard.
        $words = foreach ($line in $result.Lines) {
            foreach ($word in $line.Words) {
                $r = $word.BoundingRect
                [PSCustomObject]@{x=$r.X; y=$r.Y+$r.Height/2; h=$r.Height; text=$word.Text}
            }
        }
        $lines = @()
        $row = @()
        foreach ($word in ($words | Sort-Object y)) {
            if ($row.Count -and $word.y - $row[0].y -gt [Math]::Max($word.h,$row[0].h)*0.55) {
                $lines += (($row | Sort-Object x).text -join ' ')
                $row = @()
            }
            $row += $word
        }
        if ($row.Count) { $lines += (($row | Sort-Object x).text -join ' ') }
        $text = $lines -join [char]10
        if (!$text -or $text.Length -gt 16384) { exit 1 }
        $out = [Text.Encoding]::UTF8.GetBytes($text)
        [Console]::OpenStandardOutput().Write($out, 0, $out.Length)
        exit 0
    }
}
exit 1
"""


def _command() -> list[str]:
    if sys.platform != "win32":
        return []
    system = Path(importlib.import_module("win32api").GetSystemDirectory())
    exe = system / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    return [str(exe), "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", _WINRT]


def _read_crop(pixels: Any, russian: bool) -> str:
    import numpy as np

    command = _command()
    if not command:
        return ""
    height, width = pixels.shape[:2]
    payload = bytearray(_HEADER.size + width * height)
    _HEADER.pack_into(payload, 0, width, height, russian)
    # Keep coloured glyphs distinct from the dark panel, then invert for OCR.
    gray = np.frombuffer(payload, np.uint8, offset=_HEADER.size).reshape(height, width)
    np.max(pixels, axis=2, out=gray)
    np.invert(gray, out=gray)
    with subprocess.Popen(
        command, cwd=Path(command[0]).parent, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ) as worker:
        # On Windows communicate(timeout=...) may block writing a full stdin
        # pipe before reaching its timed wait. Bound that write as well.
        timer = Timer(_TIMEOUT, worker.kill)
        timer.start()
        try:
            output, _ = worker.communicate(bytes(payload))
        finally:
            timer.cancel()
        return output.decode("utf-8") if worker.returncode == 0 else ""


_PUNCTUATION = str.maketrans({"’": "'", "–": "-", "−": "-"})
_TOKEN = re.compile(r"[^\W\d_]+|\d+(?:[.,]\d+)?|[^\s:]")
_ANNOTATION = re.compile(r"\s*\((?:augmented|implicit|rune|enchant)\)$", re.IGNORECASE)
_SOCKETS = re.compile(r"(?:sockets|гн[её]зда):\D*", re.IGNORECASE)


def _tokens(line: str) -> tuple[str, ...]:
    # Preserve signs, percentages, ranges, decimal points and word boundaries.
    return tuple(t.replace(",", ".") if t[0].isdecimal() else t
                 for t in _TOKEN.findall(line.casefold().translate(_PUNCTUATION)))


def _requirements(tokens: tuple[str, ...], remaining: dict[str, int]) -> bool:
    from winact_mcp.extensions.poe2 import _ATTRIBUTES

    parts = [t for t in tokens if t not in {",", "."}]
    if not parts or len(parts) % 2:
        return False
    for i in range(0, len(parts), 2):
        label, amount = parts[i:i + 2]
        if label.isdecimal():
            label, amount = amount, label
        key = _ATTRIBUTES.get(label)
        if not key or key not in remaining or str(remaining.pop(key)) != amount:
            return False
    return True


_ROLL = re.compile(r"(?<![\d.])(\d+(?:\.\d+)?)\((\d+(?:\.\d+)?)[-–](\d+(?:\.\d+)?)\)")
_IMPLICIT = re.compile(r"\{\s*(?:собственное свойство|implicit modifier)(?:\s+—\s+[^{}]+)?\s*\}", re.I)
_UNIQUE = re.compile(r"\{\s*(?:уникальное свойство|unique modifier)(?:\s+—\s+[^{}]+)?\s*\}", re.I)
_AFFIX = re.compile(r'\{\s*(?:префикс|суффикс|prefix modifier|suffix modifier)\s+"[^"]+"\s+\((?:уровень|tier):\s*\d+\).*?\}', re.I)


def _visible_properties(lines: list[str]) -> Counter[tuple[str, ...]]:
    # Advanced copies expose the contributing rolls separately. Only sum
    # single integer rolls with exactly the same signed, unit-bearing wording.
    properties: Counter[tuple[str, ...]] = Counter()
    totals: Counter[tuple[str, str]] = Counter()
    implicit = unique = False
    for index, raw in enumerate(lines):
        if _IMPLICIT.fullmatch(raw) or _UNIQUE.fullmatch(raw):
            implicit = True
            unique = bool(_UNIQUE.fullmatch(raw))
            continue
        if _AFFIX.fullmatch(raw):
            implicit = unique = False
            continue
        if _SOCKETS.fullmatch(raw):
            continue
        # A final unnumbered flavour sentence is not the tagged modifier.
        if (unique and index == len(lines) - 1 and not _UNIQUE.fullmatch(lines[index - 1])
                and raw.endswith((".", "!", "?")) and not any(c.isdecimal() for c in raw)):
            continue
        line = _ANNOTATION.sub("", raw)
        if unique:
            line = line.removesuffix(" — Неизменяемое значение").removesuffix(" — Unscalable Value")
        roll = _ROLL.search(line)
        if roll:
            prefix, suffix = line[:roll.start()], line[roll.end():]
            value, low, high = roll.groups()
            if not Decimal(low) <= Decimal(value) <= Decimal(high):
                raise ValueError("invalid_roll")
            if not any(c.isdecimal() for c in prefix + suffix):
                # Implicit stats have their own section, even when their
                # wording also occurs among the explicit affixes.
                if implicit or not value.isdecimal():
                    properties[_tokens(prefix + value + suffix)] += 1
                else:
                    totals[prefix, suffix] += int(value)
                continue
            # Multi-value stats (e.g. a damage range) retain every actual
            # number. Validate each roll before removing its hidden bounds.
            for match in _ROLL.finditer(line):
                actual, lower, upper = map(Decimal, match.groups())
                if not lower <= actual <= upper:
                    raise ValueError("invalid_roll")
            line = _ROLL.sub(r"\1", line)
        properties[_tokens(line)] += 1
    for (prefix, suffix), total in totals.items():
        properties[_tokens(f"{prefix}{total}{suffix}")] += 1
    return properties


def _matches(text: str, item: dict[str, Any]) -> bool:
    from winact_mcp.extensions.poe2 import _REQUIREMENTS

    # Windows OCR can put a right-aligned stat value on its own line.
    text = re.sub(r":[ \t]*\r?\n[ \t]*(?=[+-]?\d)", ": ", text)
    # WinRT renders a percent glyph as "0/0" on the quality line. Quality
    # is always a percentage; never reinterpret arbitrary stat fractions.
    text = re.sub(r"^((?:качество|quality)\s*:?\s*\+\s*\d+)0/0\s*$", r"\1%", text, flags=re.I | re.M)
    lines = [_tokens(line) for line in text.splitlines() if line.strip()]
    name = _tokens(item["name"])
    base = _tokens(item["base_type"]) if item["base_type"] else ()
    if not lines or not any(t.isalpha() for t in name):
        return False
    if lines[0] == name + base:
        start = 1
    elif base and lines[:2] == [name, base]:
        start = 2
    else:
        return False

    # Sockets are graphical; item level may only appear in advanced tooltips.
    # Neither alone is evidence. Require all visible properties, not a bag of
    # unrelated numbers, and consume each OCR line at most once.
    properties = _visible_properties(item["properties"])
    required = item["requirements"].copy()
    if not required and not any(
        any(t.isalpha() for t in line) and any(t[0].isdecimal() for t in line)
        for line in properties
    ):
        return False
    item_level = item["item_level"]
    in_requirements = False
    for line in lines[start:]:
        if properties[line]:
            properties[line] -= 1
        elif line[:2] in {("item", "level"), ("уровень", "предмета")}:
            if item_level is None or line[2:] != (str(item_level),):
                return False
            item_level = None
        elif line and (line[0] in _REQUIREMENTS or line[0] in {"required", "требуемый"}):
            if not required or (len(line) > 1 and not _requirements(line[1:], required)):
                return False
            in_requirements = bool(required)
        elif any(t[0].isdecimal() for t in line):
            # A standalone Level can be a gem property, not a requirement.
            if not in_requirements or not _requirements(line, required):
                return False
            in_requirements = bool(required)
    return not required and not any(properties.values())


def _card_gray(pixels: Any) -> Any:
    """Exclude overlapping key labels and orange lore below the title."""
    import numpy as np

    gray = pixels.max(axis=2)
    h, w = gray.shape
    if h < 100 or w < 128:
        return gray
    margin = w * 26 // 100
    for side in (slice(0, margin), slice(-margin, None)):
        strip = gray[100:, side]
        border = strip[:, :20] if side.start == 0 else strip[:, -20:]
        badge = next(_runs((border > 90).sum(axis=1) >= 8, 8), None)
        if badge:
            start = badge[0] + 92
            area = pixels[start:, side]
            gray[start:, side][area[..., 2].astype(np.int16) - area[..., 0] < 18] = 0
    body = pixels[78:]
    red = body[..., 0].astype(np.int16)
    gray[78:][(red - body[..., 2] > 40) & (red - body[..., 1] > 30)] = 0
    return gray


def _spaced_card(gray: Any, *, scale: float = 1.5) -> Any:
    """Separate tightly spaced glyph rows from rules on decorated item cards."""
    import numpy as np
    from PIL import Image

    height, width = gray.shape
    if width < 128 or height < 96 or (gray[0] > 80).mean() < 0.85:
        return None
    value = gray.copy()
    trim = round(width * 0.09)
    header = value[:round(width * 0.105)]
    header[:, :trim] = header[:, -trim:] = 0
    value[:8] = 0
    value[(value > 90).sum(axis=1) > width * 0.6] = 0
    # Remove long continuous underlines, which otherwise join descenders.
    for row in value[76:]:
        lit = row > 80
        if lit.sum() >= 32:
            for x, right in _runs(lit, 32):
                row[x:right] = 0
    ink = (value > 95).sum(axis=1) >= 3
    ink[1:-1] |= ink[2:] & ink[:-2]
    spans = [(start - 1, min(height, end + 1)) for start, end in _runs(ink, 6)]
    if len(spans) < 2:
        return None
    rows = sum(end - start + 24 for start, end in spans)
    if rows * scale > 4096:
        return None
    separated = np.zeros((rows, width + 20), dtype=np.uint8)
    low, high = {1.25: (60, 230), 1.5: (85, 220), 1.75: (75, 205)}[scale]
    contrast = np.clip((np.arange(256, dtype=np.float32) - low) * (255 / (high - low)), 0, 255).astype(np.uint8)
    y = 12
    for start, end in spans:
        line = value[start:end]
        line[(line > 90).sum(axis=1) > width * 0.48] = 0
        glyphs = contrast[line]
        occupied = np.flatnonzero((glyphs > 40).any(axis=0))
        if occupied.size:
            left = int(occupied[0])
            separated[y:y + len(line), 10:10 + width - left] = glyphs[:, left:]
        y += len(line) + 24
    image = Image.fromarray(separated)
    return np.asarray(image.resize((int(image.width * scale), int(rows * scale)),
                                   Image.Resampling.BILINEAR))[:, :, None]


def tooltip_matches(pixels: Any, item: dict[str, Any]) -> bool:
    """Return only a match decision; never expose OCR text or infer ownership."""
    try:
        import numpy as np

        if (not isinstance(pixels, np.ndarray) or pixels.dtype != np.uint8
                or pixels.ndim != 3 or pixels.shape[2] != 3
                or not 0 < pixels.shape[0] <= _MAX_HEIGHT or not 0 < pixels.shape[1] <= _MAX_WIDTH):
            return False
        russian = bool(re.search("[а-яё]", item["rarity"], re.IGNORECASE))
        gray = pixels.max(axis=2)
        spaced = _spaced_card(gray)
        if spaced is not None:
            # Each pass must match the entire item on its own. Never splice
            # together favourable lines from inconsistent readings.
            if _matches(_read_crop(spaced, russian), item):
                return True
            for scale, source in ((1.75, _card_gray(pixels)), (1.25, gray)):
                alternate = _spaced_card(source, scale=scale)
                if alternate is not None and _matches(_read_crop(alternate, russian), item):
                    return True
            return False
        text = _read_crop(pixels, russian)
        if not text or _matches(text, item):
            return bool(text)
        # Suppress bleed-through on translucent panels. Do not relax the
        # matcher or guess missing digits when recognition is uncertain.
        np.clip(gray, 70, 155, out=gray)
        gray -= 70
        gray *= 3
        enhanced = _read_crop(gray[:, :, None], russian)
        return bool(enhanced) and _matches(enhanced, item)
    except (ImportError, OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        return False
