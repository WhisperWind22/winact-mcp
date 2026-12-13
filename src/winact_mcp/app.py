"""Compatibility import for the public FastMCP app factory."""

from .server import AppConfig, create_app, register_tool_specs

__all__ = ["AppConfig", "create_app", "register_tool_specs"]
