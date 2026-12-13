"""Exercise the actual windowless launcher with a disposable PowerShell stub."""
from pathlib import Path
import json
import os
import shutil
import subprocess
import sys

import pytest


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Script Host required")
def test_watchdog_launcher_hides_console_waits_and_propagates_exit(tmp_path):
    config = tmp_path / "config with spaces"
    config.mkdir()
    launcher = config / "windows_desktop_watchdog_hidden.vbs"
    shutil.copyfile(
        Path(__file__).resolve().parents[2] / "scripts" / launcher.name, launcher,
    )
    # No service, task, or network operations: observe this child's own window.
    (config / "windows_desktop_watchdog.ps1").write_text(r'''
param([string]$ManifestPath)
$ErrorActionPreference='Stop'
Add-Type @'
using System;
using System.Runtime.InteropServices;
public static class WindowProbe {
 [DllImport("kernel32.dll")] public static extern IntPtr GetConsoleWindow();
 [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr h);
}
'@
$window=[WindowProbe]::GetConsoleWindow()
@{visible=($window -ne [IntPtr]::Zero -and [WindowProbe]::IsWindowVisible($window));
  manifest=$ManifestPath}|ConvertTo-Json|Set-Content (Join-Path $PSScriptRoot 'receipt.json')
exit 23
''', encoding="utf-8")
    result = subprocess.run(
        [str(Path(os.environ["SystemRoot"]) / "System32/wscript.exe"),
         "//B", "//Nologo", str(launcher)],
        capture_output=True, timeout=20, check=False,
    )
    assert result.returncode == 23
    receipt = json.loads((config / "receipt.json").read_text(encoding="utf-8-sig"))
    assert receipt["visible"] is False
    assert Path(receipt["manifest"]).resolve() == tmp_path / "install-manifest.json"
