"""Deterministic, platform-neutral WinAct primitives.

Importing this package never imports or initializes a GUI backend.
"""

from .action_engine import ActionContext, TargetGuard, evaluate_mismatch

__all__ = ["ActionContext", "TargetGuard", "evaluate_mismatch"]
