from __future__ import annotations

from winact_mcp.ocr import backend as ocr_backend


def unavailable() -> dict:
    return {
        "available": False,
        "backends": {name: False for name in ocr_backend.OCR_CANDIDATES},
        "default": None,
        "candidates": list(ocr_backend.OCR_CANDIDATES),
    }


def test_backend_detection_does_not_import_engines(monkeypatch) -> None:
    calls: list[str] = []

    def fake_find_spec(name: str) -> object | None:
        calls.append(name)
        return object() if name == "pytesseract" else None

    monkeypatch.setattr(
        ocr_backend.importlib.util,
        "find_spec",
        fake_find_spec,
    )
    detected = ocr_backend.detect_backends()
    assert calls == list(ocr_backend.OCR_CANDIDATES)
    assert detected["default"] == "pytesseract"


def test_no_backend_and_unknown_backend_fail_gracefully(monkeypatch) -> None:
    monkeypatch.setattr(ocr_backend, "detect_backends", unavailable)
    result = ocr_backend.run_ocr(object())
    assert result["available"] is False
    assert result["backend"] is None
    unknown = ocr_backend.run_ocr(object(), backend="unknown")
    assert unknown["reason"] == "unsupported backend 'unknown'"


def test_engine_failure_is_returned_not_raised(monkeypatch) -> None:
    detected = unavailable()
    detected["available"] = True
    detected["backends"]["pytesseract"] = True
    detected["default"] = "pytesseract"
    monkeypatch.setattr(ocr_backend, "detect_backends", lambda: detected)
    monkeypatch.setattr(
        ocr_backend,
        "_run_pytesseract",
        lambda image: (_ for _ in ()).throw(RuntimeError("engine unavailable")),
    )
    result = ocr_backend.run_ocr(object())
    assert result["available"] is False
    assert result["reason"].startswith("ocr_failed:")
