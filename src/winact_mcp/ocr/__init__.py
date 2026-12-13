"""Lazy optional OCR backend selection."""

from .backend import OCR_CANDIDATES, detect_backends, run_ocr

__all__ = ["OCR_CANDIDATES", "detect_backends", "run_ocr"]
