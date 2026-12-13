"""Optional OCR backend detection and execution with lazy imports."""

from __future__ import annotations

import importlib.util
from typing import Any

OCR_CANDIDATES = ("pytesseract", "easyocr", "winocr")


def detect_backends() -> dict[str, Any]:
    """Report backend availability without importing an OCR engine."""
    found: dict[str, bool] = {}
    for name in OCR_CANDIDATES:
        try:
            found[name] = importlib.util.find_spec(name) is not None
        except (ImportError, AttributeError, ValueError):
            found[name] = False
    default = next((name for name in OCR_CANDIDATES if found[name]), None)
    return {
        "available": default is not None,
        "backends": found,
        "default": default,
        "candidates": list(OCR_CANDIDATES),
    }


def _to_pil(image: Any) -> Any:
    if hasattr(image, "save"):
        return image
    import numpy as np
    from PIL import Image

    array = np.asarray(image)
    if array.ndim == 3 and array.shape[2] >= 3:
        return Image.fromarray(array[:, :, :3].astype("uint8"), mode="RGB")
    return Image.fromarray(array.astype("uint8"))


def run_ocr(image: Any, backend: str | None = None) -> dict[str, Any]:
    """Run an explicitly selected or first available OCR engine; never raise."""
    detected = detect_backends()
    chosen = str(backend).strip().lower() if backend else detected["default"]
    if chosen and chosen not in OCR_CANDIDATES:
        return {
            "available": False,
            "text": None,
            "confidence": None,
            "backend": chosen,
            "reason": f"unsupported backend {chosen!r}",
        }
    if not chosen or not detected["backends"].get(chosen, False):
        return {
            "available": False,
            "text": None,
            "confidence": None,
            "backend": chosen,
            "reason": "no configured OCR engine is importable",
        }
    try:
        if chosen == "pytesseract":
            return _run_pytesseract(image)
        if chosen == "easyocr":
            return _run_easyocr(image)
        return _run_winocr(image)
    except Exception as exc:
        return {
            "available": False,
            "text": None,
            "confidence": None,
            "backend": chosen,
            "reason": f"ocr_failed: {exc!r}",
        }


def _run_pytesseract(image: Any) -> dict[str, Any]:
    import pytesseract  # type: ignore[import-not-found, import-untyped]

    pil_image = _to_pil(image)
    text = pytesseract.image_to_string(pil_image)
    confidence = None
    try:
        data = pytesseract.image_to_data(
            pil_image, output_type=pytesseract.Output.DICT
        )
        values = [
            float(value)
            for value in data.get("conf", [])
            if str(value) not in {"-1", ""}
        ]
        if values:
            confidence = round(sum(values) / len(values) / 100.0, 4)
    except Exception:
        pass
    return {
        "available": True,
        "text": text.strip(),
        "confidence": confidence,
        "backend": "pytesseract",
        "reason": None,
    }


def _run_easyocr(image: Any) -> dict[str, Any]:
    import easyocr  # type: ignore[import-not-found, import-untyped]
    import numpy as np

    reader = easyocr.Reader(["en"], gpu=False)
    results = reader.readtext(np.asarray(_to_pil(image)))
    text = " ".join(result[1] for result in results)
    confidences = [float(result[2]) for result in results if len(result) > 2]
    return {
        "available": True,
        "text": text.strip(),
        "confidence": round(sum(confidences) / len(confidences), 4)
        if confidences
        else None,
        "backend": "easyocr",
        "reason": None,
    }


def _run_winocr(image: Any) -> dict[str, Any]:
    import concurrent.futures
    import winocr  # type: ignore[import-not-found, import-untyped]

    pil_image = _to_pil(image)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
        result = executor.submit(winocr.recognize_pil_sync, pil_image).result(timeout=15)
    text = result.get("text") if isinstance(result, dict) else getattr(result, "text", None)
    return {
        "available": True,
        "text": (text or "").strip(),
        "confidence": None,
        "backend": "winocr",
        "reason": None,
    }


__all__ = ["OCR_CANDIDATES", "detect_backends", "run_ocr"]
