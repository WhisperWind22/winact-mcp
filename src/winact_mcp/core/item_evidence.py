"""Local, independent visual evidence for a parsed PoE 2 clipboard item."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from decimal import Decimal
import importlib
from pathlib import Path
import re
import struct
import subprocess
import sys
from threading import Timer, local
from typing import Any, Literal

from winact_mcp.core.tooltip import _MAX_HEIGHT, _MAX_WIDTH, _WEAK_CARD_CONTRAST, _runs

_TIMEOUT = 4.0
_HEADER = struct.Struct("<IHHB")
_REPLY = struct.Struct("<II")
_MAX_TEXT = 16384
_PropertyConflict = Literal["property_value", "property_label"]
_Verdict = Literal["match", "unknown", "title", "base_type", "item_level", "requirements", _PropertyConflict]

# Static Windows PowerShell 5.1 program. Only a request number, dimensions,
# language selector and Gray8 crop travel over stdin. No item text or files.
_WINRT = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$reader = [System.IO.BinaryReader]::new([Console]::OpenStandardInput())
$writer = [System.IO.BinaryWriter]::new([Console]::OpenStandardOutput())
$ocr = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]
$bitmap = [Windows.Graphics.Imaging.SoftwareBitmap, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
$format = [Windows.Graphics.Imaging.BitmapPixelFormat, Windows.Graphics.Imaging, ContentType=WindowsRuntime]::Gray8
$alpha = [Windows.Graphics.Imaging.BitmapAlphaMode, Windows.Graphics.Imaging, ContentType=WindowsRuntime]::Ignore
$resultType = [Windows.Media.Ocr.OcrResult, Windows.Foundation, ContentType=WindowsRuntime]
foreach ($method in [System.WindowsRuntimeSystemExtensions].GetMethods()) {
    if ($method.Name -eq 'AsTask' -and $method.GetParameters().Length -eq 1 -and
        $method.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1') {
        $asTask = $method.MakeGenericMethod($resultType)
        break
    }
}
if ($null -eq $asTask) { exit 1 }
$engines = @{}

# Per-request scope: retain the OCR engines, never the images or results.
function Read-Crop {
    $w = $reader.ReadUInt16()
    $h = $reader.ReadUInt16()
    $flags = $reader.ReadByte()
    $tag = if ($flags -band 1) { 'ru' } else { 'en' }
    $bytes = $reader.ReadBytes($w * $h)
    if ($bytes.Length -ne $w * $h) { exit 1 }
    if (!$engines.ContainsKey($tag)) {
        $engines[$tag] = $null
        foreach ($language in $ocr::AvailableRecognizerLanguages) {
            if ($language.LanguageTag.Split('-')[0] -eq $tag) {
                $engines[$tag] = $ocr::TryCreateFromLanguage($language)
                break
            }
        }
    }
    $engine = $engines[$tag]
    if ($null -eq $engine) { return '' }
    $buffer = [System.Runtime.InteropServices.WindowsRuntime.WindowsRuntimeBufferExtensions]::AsBuffer($bytes)
    $image = $bitmap::CreateCopyFromBuffer($buffer, $format, $w, $h, $alpha)
    try {
        $operation = $engine.RecognizeAsync($image)
        $task = $asTask.Invoke($null, @($operation))
        $result = $task.GetAwaiter().GetResult()
    } finally {
        $image.Dispose()
    }
    # Pair right-aligned values by screen position, never by clipboard text.
    function New-Line($row) {
        $text = ($row | Sort-Object x).text -join ' '
        if (!($flags -band 2)) { return $text }
        $left = ($row.x | Measure-Object -Minimum).Minimum
        $top = ($row | ForEach-Object { $_.y - $_.h/2 } | Measure-Object -Minimum).Minimum
        $right = ($row | ForEach-Object { $_.x + $_.w } | Measure-Object -Maximum).Maximum
        $bottom = ($row | ForEach-Object { $_.y + $_.h/2 } | Measure-Object -Maximum).Maximum
        return @{text=$text; left=$left; top=$top; right=$right; bottom=$bottom}
    }
    if ($flags -band 2) {
        $lines = @(foreach ($line in $result.Lines) {
            $row = @(foreach ($word in $line.Words) {
                $r = $word.BoundingRect
                [PSCustomObject]@{x=$r.X; y=$r.Y+$r.Height/2; w=$r.Width; h=$r.Height; text=$word.Text}
            })
            if ($row.Count) { New-Line $row }
        })
        return (ConvertTo-Json -InputObject $lines -Compress)
    }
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
            $lines += (New-Line $row)
            $row = @()
        }
        $row += $word
    }
    if ($row.Count) { $lines += (New-Line $row) }
    return $lines -join [char]10
}

function Write-Result([uint32]$id) {
    $text = Read-Crop
    if (!$text -or $text.Length -gt 16384) { $text = '' }
    $out = [Text.Encoding]::UTF8.GetBytes($text)
    $writer.Write($id)
    $writer.Write([int]$out.Length)
    $writer.Write($out)
    $writer.Flush()
}
while ($true) {
    Write-Result ($reader.ReadUInt32())
}
"""


def _command() -> list[str]:
    if sys.platform != "win32":
        return []
    system = Path(importlib.import_module("win32api").GetSystemDirectory())
    exe = system / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    return [str(exe), "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", _WINRT]


class _Session(local):
    active = False
    worker: subprocess.Popen[bytes] | None = None
    serial = 0

    def close(self) -> None:
        if self.worker is not None:
            worker, self.worker = self.worker, None
            with worker:
                worker.kill()


_session = _Session()


@contextmanager
def ocr_session() -> Iterator[None]:
    """Share one lazy recognizer within a synchronous scan, never across scans."""
    if _session.active:
        yield
        return
    _session.active = True
    try:
        yield
    finally:
        _session.active = False
        _session.close()


def _read_crop(gray: Any, russian: bool, *, geometry: bool = False, timeout: float = _TIMEOUT) -> str:
    import numpy as np

    worker = _session.worker
    if worker is None:
        command = _command()
        if not command:
            return ""
        worker = subprocess.Popen(
            command, cwd=Path(command[0]).parent, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        _session.worker = worker
        _session.serial = 0

    assert worker.stdin is not None and worker.stdout is not None
    height, width = gray.shape[:2]
    _session.serial += 1
    # On Windows a full stdin pipe can block before any timed read or wait.
    timer = Timer(timeout, worker.kill)
    complete = False
    timer.start()
    try:
        worker.stdin.write(_HEADER.pack(_session.serial, width, height, int(russian) | (int(geometry) << 1)))
        worker.stdin.write(memoryview(np.invert(gray, order="C")))
        worker.stdin.flush()
        header = worker.stdout.read(_REPLY.size)
        if len(header) != _REPLY.size:
            raise ValueError("missing_ocr_reply")
        serial, size = _REPLY.unpack(header)
        if serial != _session.serial or size > _MAX_TEXT * 4:
            raise ValueError("invalid_ocr_reply")
        output = worker.stdout.read(size)
        if len(output) != size:
            raise ValueError("short_ocr_reply")
        text = output.decode("utf-8")
        complete = True
        return text if len(text) <= _MAX_TEXT else ""
    finally:
        timer.cancel()
        # Never let a late, malformed or partial reply reach another item.
        if not complete:
            _session.close()


_PUNCTUATION = str.maketrans({"’": "'", "–": "-", "−": "-"})
_TOKEN = re.compile(r"[^\W\d_]+|\d+(?:[.,]\d+)?|[^\s:]")
_ANNOTATION = re.compile(r"\s*\((?:augmented|implicit|rune|enchant)\)$", re.IGNORECASE)
_SOCKETS = re.compile(r"(?:sockets|гн[её]зда):\D*", re.IGNORECASE)


def _tokens(line: str) -> tuple[str, ...]:
    # Preserve signs, percentages, ranges, decimal points and word boundaries.
    return tuple(t.replace(",", ".") if t[0].isdecimal() else t
                 for t in _TOKEN.findall(line.casefold().translate(_PUNCTUATION)))


def _requirements(tokens: tuple[str, ...], expected: dict[str, int],
                  remaining: dict[str, int]) -> Literal["match", "requirements", "unknown"]:
    from winact_mcp.extensions.poe2 import ITEM_ATTRIBUTES

    parts = [t for t in tokens if t not in {",", "."}]
    if not parts or len(parts) % 2:
        return "unknown"
    for i in range(0, len(parts), 2):
        label, amount = parts[i:i + 2]
        if label.isdecimal():
            label, amount = amount, label
        key = ITEM_ATTRIBUTES.get(label)
        if not key or not amount.isdecimal():
            return "unknown"
        if key not in expected or str(expected[key]) != amount:
            return "requirements"
        if key not in remaining:
            return "unknown"
        del remaining[key]
    return "match"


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


def _different_title(seen: tuple[str, ...], expected: tuple[str, ...],
                     properties: Counter[tuple[str, ...]]) -> bool:
    from winact_mcp.extensions.poe2 import ITEM_REQUIREMENTS

    # A fragment, a stat label whose value was lost, or a broken glyph
    # must not turn a missing title or base into a conflicting one.
    return (any(len(t) >= 2 and t.isalpha() for t in seen)
            and all(t.isalpha() or t in {"-", "'"} for t in seen)
            and seen[0] not in ITEM_REQUIREMENTS
            and seen not in {("item", "level"), ("уровень", "предмета"),
                             ("required", "level"), ("требуемый", "уровень")}
            and " ".join(seen) not in " ".join(expected)
            and not any(prop[:len(seen)] == seen for prop in properties))


def _stat_conflict(line: tuple[str, ...], properties: Counter[tuple[str, ...]]) -> _PropertyConflict | None:
    if line in properties or not any(t.isalpha() for t in line):
        return None
    for expected, missing in properties.items():
        if len(line) != len(expected):
            continue
        differences = [(a, b) for a, b in zip(line, expected) if a != b]
        # Compare values only with the same label, units and number of slots.
        # Losing a sign, percent glyph, range endpoint, etc. proves nothing.
        if all((a[0].isdecimal() and b[0].isdecimal()) or (a in "+-" and b in "+-")
               for a, b in differences):
            return "property_value"
        # A complete replacement label in an otherwise identical modifier
        # (e.g. "+22 to maximum Mana" for Life), not an unrelated lore line.
        if missing and len(line) > 1 and len(differences) == 1:
            seen, wanted = differences[0]
            if seen.isalpha() and wanted.isalpha() and len(seen) > 1 and seen not in wanted:
                return "property_label"
    return None


def _verdict(text: str, item: dict[str, Any]) -> _Verdict:
    from winact_mcp.extensions.poe2 import ITEM_REQUIREMENTS

    # Windows OCR can put a right-aligned stat value on its own line.
    text = re.sub(r":[ \t]*\r?\n[ \t]*(?=[+-]?\d)", ": ", text)
    # WinRT renders a percent glyph as "0/0" on the quality line. Quality
    # is always a percentage; never reinterpret arbitrary stat fractions.
    text = re.sub(r"^((?:качество|quality)\s*:?\s*\+\s*\d+)0/0\s*$", r"\1%", text, flags=re.I | re.M)
    lines = [_tokens(line) for line in text.splitlines() if line.strip()]
    name = _tokens(item["name"])
    base = _tokens(item["base_type"]) if item["base_type"] else ()
    if not lines or not any(t.isalpha() for t in name):
        return "unknown"
    properties = _visible_properties(item["properties"])
    required = item["requirements"].copy()
    start = 1
    title = lines[0] == name + base
    if not title and base and len(lines) >= 2:
        if lines[1] == base:
            if _different_title(lines[0], name, properties):
                return "title"
            title = lines[0] == name
            start = 2
        elif lines[0] == name and _different_title(lines[1], base, properties):
            return "base_type"
    # A different title with no matching base needs an independent anchor
    # below it. An isolated OCR line might not be an item header at all.
    other_title = not title and _different_title(lines[0], name + base, properties)
    if other_title and re.search(r"(?m)^[^\W\d_][^\d:\r\n]*:[ \t]*[+-]?\d", text):
        return "title"

    # Sockets are graphical; item level may only appear in advanced tooltips.
    # Neither alone is evidence. Require all visible properties, not a bag of
    # unrelated numbers, and consume each OCR line at most once.
    complete = title and (bool(required) or any(
        any(t.isalpha() for t in line) and any(t[0].isdecimal() for t in line)
        for line in properties
    ))
    item_level = item["item_level"]
    in_requirements = False
    extra = []
    for line in lines[start:]:
        if properties[line]:
            if other_title and any(t[0].isdecimal() for t in line):
                return "title"
            properties[line] -= 1
        elif line[:2] in {("item", "level"), ("уровень", "предмета")}:
            if len(line) == 3 and line[2].isdecimal() and item["item_level"] is not None:
                if line[2] != str(item["item_level"]):
                    return "item_level"
                if other_title:
                    return "title"
            if item_level is None or line[2:] != (str(item_level),):
                complete = False
            item_level = None
        else:
            heading = bool(line) and (line[0] in ITEM_REQUIREMENTS or line[0] in {"required", "требуемый"})
            numeric = any(t[0].isdecimal() for t in line)
            # A standalone Level can be a gem property, not a requirement.
            if heading or (in_requirements and numeric):
                if not required:
                    complete = False
                in_requirements = bool(required)
                if heading and len(line) == 1:
                    continue
                result = _requirements(line[1:] if heading else line, item["requirements"], required)
                if result == "requirements":
                    return result
                if result == "match":
                    if other_title:
                        return "title"
                    in_requirements = bool(required)
                    continue
                complete = False
            if numeric:
                complete = False
            extra.append(line)
    for line in extra:
        conflict = _stat_conflict(line, properties)
        if conflict is not None:
            return conflict
    return "match" if complete and not required and not any(properties.values()) else "unknown"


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


def _spaced_card(gray: Any, *, scale: float = 1.5, weak_ink: bool = False) -> Any:
    """Separate glyph rows from rules on decorated item cards."""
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
    if weak_ink:
        # Dim UI text and saturated red/blue modifiers can be well below
        # the absolute brightness threshold. Reference each scanline to its
        # dark backing, preserving RGB-max contrast without dropping hues.
        floor = np.median(gray, axis=1).astype(np.uint8)[:, None]
        np.maximum(value, floor, out=value)
        value -= floor
        # A bright band behind the card isn't an independent text witness.
        value[floor[:, 0] > 40] = 0
    ink = (value > (_WEAK_CARD_CONTRAST if weak_ink else 95)).sum(axis=1) >= 3
    ink[1:-1] |= ink[2:] & ink[:-2]
    spans = [(max(0, start - 1), min(height, end + 1))
             for start, end in _runs(ink, 4 if weak_ink else 6)]
    if len(spans) < 2:
        return None
    rows = sum(end - start + 24 for start, end in spans)
    if rows * scale > 4096:
        return None
    separated = np.zeros((rows, width + 20), dtype=np.uint8)
    low, high = (14, 52) if weak_ink else {1.25: (60, 230), 1.5: (85, 220), 1.75: (75, 205)}[scale]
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


def tooltip_verdict(pixels: Any, item: dict[str, Any]) -> _Verdict:
    """Compare a tooltip crop to a parsed item, without returning OCR text.

    Only a complete independent reading can confirm. A recognized conflict
    returns its category, without further passes. Incomplete or unavailable
    readings are inconclusive.
    """
    try:
        import numpy as np

        if (not isinstance(pixels, np.ndarray) or pixels.dtype != np.uint8
                or pixels.ndim != 3 or pixels.shape[2] != 3
                or not 0 < pixels.shape[0] <= _MAX_HEIGHT or not 0 < pixels.shape[1] <= _MAX_WIDTH):
            return "unknown"
        russian = bool(re.search("[а-яё]", item["rarity"] or item["name"], re.IGNORECASE))
        gray = pixels.max(axis=2)
        spaced = _spaced_card(gray)
        with ocr_session():
            first = _read_crop(spaced if spaced is not None else gray[:, :, None], russian)
            result = _verdict(first, item)
            if result != "unknown":
                return result
            if spaced is not None and first:
                alternate = _spaced_card(_card_gray(pixels), scale=1.75)
                if alternate is not None:
                    result = _verdict(_read_crop(alternate, russian), item)
                    if result != "unknown":
                        return result
            weak = _spaced_card(gray, weak_ink=True)
            if weak is not None:
                # This pass must independently recognize the title and every
                # required line. Partial reads do not contribute evidence.
                return _verdict(_read_crop(weak, russian), item)
            if spaced is not None or not first:
                return "unknown"
            # Suppress bleed-through. Never combine lines across passes.
            np.clip(gray, 70, 155, out=gray)
            gray -= 70
            gray *= 3
            return _verdict(_read_crop(gray[:, :, None], russian), item)
    except (ImportError, OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        return "unknown"


def tooltip_matches(pixels: Any, item: dict[str, Any]) -> bool:
    """Return only a match decision; never expose OCR text or infer ownership."""
    return tooltip_verdict(pixels, item) == "match"
