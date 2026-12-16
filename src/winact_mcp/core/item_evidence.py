"""Local, independent visual evidence for a parsed PoE 2 clipboard item."""

from __future__ import annotations

from collections import Counter
import importlib
from pathlib import Path
import re
import struct
import subprocess
import sys
from threading import Timer
from typing import Any

from winact_mcp.core.tooltip import _MAX_HEIGHT, _MAX_WIDTH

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
        $lines = foreach ($line in $result.Lines) { $line.Text }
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


def _matches(text: str, item: dict[str, Any]) -> bool:
    from winact_mcp.extensions.poe2 import _REQUIREMENTS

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
    properties = Counter(_tokens(_ANNOTATION.sub("", line)) for line in item["properties"]
                         if not _SOCKETS.fullmatch(line))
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


def tooltip_matches(pixels: Any, item: dict[str, Any]) -> bool:
    """Return only a match decision; never expose OCR text or infer ownership."""
    try:
        import numpy as np

        if (not isinstance(pixels, np.ndarray) or pixels.dtype != np.uint8
                or pixels.ndim != 3 or pixels.shape[2] != 3
                or not 0 < pixels.shape[0] <= _MAX_HEIGHT or not 0 < pixels.shape[1] <= _MAX_WIDTH):
            return False
        russian = bool(re.search("[а-яё]", item["rarity"], re.IGNORECASE))
        text = _read_crop(pixels, russian)
        return bool(text) and _matches(text, item)
    except (ImportError, OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        return False
