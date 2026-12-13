from __future__ import annotations

import os
import subprocess
import sys
import textwrap


def run_isolated(script: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        item for item in sys.path if item and "site-packages" not in item
    )
    return subprocess.run(
        [sys.executable, "-I", "-c", script],
        check=True,
        text=True,
        capture_output=True,
        env=env,
    )


def test_pure_imports_with_windows_and_optional_packages_blocked() -> None:
    package_root = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..", "..", "src")
    )
    script = textwrap.dedent(
        f"""
        import builtins
        import sys
        sys.path.insert(0, {package_root!r})
        blocked = {{
            'mcp',
            'win32api', 'win32con', 'win32gui', 'win32process', 'win32clipboard',
            'pywinauto', 'pyautogui', 'pydirectinput', 'mss', 'comtypes',
            'numpy', 'PIL', 'cv2', 'pytesseract', 'easyocr', 'winocr'
        }}
        original = builtins.__import__
        def guarded(name, globals=None, locals=None, fromlist=(), level=0):
            if name.split('.')[0] in blocked:
                raise ModuleNotFoundError(name)
            return original(name, globals, locals, fromlist, level)
        builtins.__import__ = guarded
        import winact_mcp
        import winact_mcp.config
        import winact_mcp.core
        import winact_mcp.core.verification as verification
        import winact_mcp.schemas
        import winact_mcp.state
        import winact_mcp.diagnostics
        import winact_mcp.ocr
        import winact_mcp.backends
        import winact_mcp.backends.capture
        import winact_mcp.backends.input
        import winact_mcp.backends.win32
        import winact_mcp.extensions.native
        import winact_mcp.registry
        import winact_mcp.server
        import winact_mcp.tools
        import winact_mcp.tools.context
        import winact_mcp.tools.contracts
        import winact_mcp.runtime
        assert verification.classify_change(0.1, change_threshold=0.01)['changed']
        assert verification.pixel_diff_ratio(b'bad', b'bad') == 0.0
        assert not any(name.split('.')[0] in blocked for name in sys.modules)
        print('ok')
        """
    )
    assert run_isolated(script).stdout.strip() == "ok"


def test_public_compatibility_imports_resolve_to_new_hierarchy() -> None:
    from winact_mcp import profiles, verify

    assert verify.classify_change(0.1, change_threshold=0.01)["changed"] is True
    assert profiles.get_profile("safe")["verify"] is True
