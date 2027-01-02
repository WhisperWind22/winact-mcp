"""Execute the installer stop function with fake processes, never a real stop."""
from __future__ import annotations

import base64
import json
from pathlib import Path
import shutil
import struct
import subprocess
import sys

import pytest

from winact_mcp.extensions import DESKTOP_INSTALL_EXTENSIONS, TOOL_PROFILES


def test_desktop_extension_arguments_are_bounded_and_bundle_checked(tmp_path):
    powershell = shutil.which("powershell.exe") or shutil.which("pwsh")
    if not powershell:
        pytest.skip("PowerShell unavailable")
    installer = Path(__file__).resolve().parents[2] / "scripts/install_windows_desktop.ps1"
    stamp = tmp_path / "deployment-build.json"
    stamp.write_text(json.dumps({"desktop_extensions": DESKTOP_INSTALL_EXTENSIONS,
                                 "tool_profiles": TOOL_PROFILES}), encoding="utf-8")
    source = r"""
$ErrorActionPreference='Stop'
$tokens=$null;$errors=$null
$ast=[System.Management.Automation.Language.Parser]::ParseFile('INSTALLER',[ref]$tokens,[ref]$errors)
if($errors.Count){throw 'installer parse failed'}
$function=$ast.Find({param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq 'Get-DesktopExtensionArguments'},$false)
Invoke-Expression $function.Extent.Text
$EnableWow=$true
if((Get-DesktopExtensionArguments @() 'missing') -cne ' --extension wow'){throw 'legacy switch failed'}
$stamp='STAMP'
if((Get-DesktopExtensionArguments @('poe2','wow','poe2') $stamp) -cne ' --extension wow --extension poe2'){throw 'combined switches failed'}
foreach($name in @('semantic','game','unknown','wow --uac-worker','wow"', "wow`n",'')){
    $failed=$false
    try {Get-DesktopExtensionArguments @($name) $stamp} catch {$failed=$true}
    if(-not $failed){throw 'unsupported name accepted'}
}
$ToolProfile='poe2'
$failed=$false
try {Get-DesktopExtensionArguments @() $stamp} catch {$failed=$true}
if(-not $failed){throw 'unexpected extension and profile mix'}
$EnableWow=$false
foreach($ToolProfile in @('poe2','gw2','desktop','diagnostics','wow','observe')){
    if((Get-DesktopExtensionArguments @() $stamp) -cne " --tool-profile $ToolProfile"){throw 'wrong profile'}
}
$ToolProfile='full'
if((Get-DesktopExtensionArguments @('gw2') $stamp) -cne ' --extension gw2'){throw 'GW2 extension not accepted'}
# Even a malformed bundle catalog must not permit multiple command-line arguments.
'{"desktop_extensions":["wow --uac-worker"]}' | Set-Content -LiteralPath $stamp -Encoding UTF8
$failed=$false
try {Get-DesktopExtensionArguments @('wow --uac-worker') $stamp} catch {$failed=$true}
if(-not $failed){throw 'unsafe name accepted'}
""".replace("INSTALLER", str(installer).replace("'", "''")).replace("STAMP", str(stamp).replace("'", "''"))
    encoded = base64.b64encode(source.encode("utf-16le")).decode("ascii")
    result = subprocess.run(
        [powershell, "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
        capture_output=True, text=True, timeout=15, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("subsystem,error", [(2, ""), (3, "requires a windowless"), (None, "Invalid PE header")])
def test_installer_rejects_console_and_malformed_scheduled_launchers(tmp_path, subsystem, error):
    powershell = shutil.which("powershell.exe") or shutil.which("pwsh")
    if not powershell:
        pytest.skip("PowerShell unavailable")
    installer = Path(__file__).resolve().parents[2] / "scripts/install_windows_desktop.ps1"
    image = tmp_path / "WinAct.exe"
    # Only header bytes are read; no executable is created or run.
    header = bytearray(256 if subsystem is not None else 64)
    struct.pack_into("<H", header, 0, 0x5A4D)
    struct.pack_into("<I", header, 60, 64)
    if subsystem is not None:
        struct.pack_into("<I", header, 64, 0x4550)
        struct.pack_into("<H", header, 84, 160)
        struct.pack_into("<H", header, 88, 0x20B)
        struct.pack_into("<H", header, 156, subsystem)
    image.write_bytes(header)
    source = r"""
$ErrorActionPreference='Stop'
$tokens=$null;$errors=$null
$ast=[System.Management.Automation.Language.Parser]::ParseFile('INSTALLER',[ref]$tokens,[ref]$errors)
if($errors.Count){throw 'installer parse failed'}
$function=$ast.Find({param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq 'Assert-WindowlessExecutable'},$false)
Invoke-Expression $function.Extent.Text
Assert-WindowlessExecutable 'IMAGE'
""".replace("INSTALLER", str(installer).replace("'", "''")).replace("IMAGE", str(image).replace("'", "''"))
    encoded = base64.b64encode(source.encode("utf-16le")).decode("ascii")
    result = subprocess.run(
        [powershell, "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
        capture_output=True, text=True, timeout=15, check=False,
    )
    if error:
        assert result.returncode != 0 and error in result.stderr, result.stderr
    else:
        assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("mode, error", [
    ("fresh", ""),
    ("failed", "Fresh watchdog check failed"),
    ("stale_receipt", "Fresh watchdog did not verify this installation"),
])
def test_installer_waits_for_fresh_watchdog_result_and_receipt(tmp_path, mode, error):
    powershell = shutil.which("powershell.exe") or shutil.which("pwsh")
    if not powershell:
        pytest.skip("PowerShell unavailable")
    installer = Path(__file__).resolve().parents[2] / "scripts/install_windows_desktop.ps1"
    harness = tmp_path / "receipt-test.ps1"
    harness.write_text(r"""
param($Installer, $Mode)
$ErrorActionPreference = 'Stop'
$tokens = $null; $errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($Installer, [ref]$tokens, [ref]$errors)
if ($errors.Count) { throw ($errors | Out-String) }
$function = $ast.Find({
    param($n)
    $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq 'Wait-FreshWatchdog'
}, $false)
Invoke-Expression $function.Extent.Text
$old = (Get-Date).AddMinutes(-5)
$receipt = Join-Path $PSScriptRoot 'receipt'
$id = if ($Mode -eq 'stale_receipt') { 'previous' } else { 'candidate' }
Set-Content -LiteralPath $receipt -Value $id
$script:reads = 0
$script:started = $false
function Get-ScheduledTaskInfo($TaskName) {
    $script:reads++
    if ($script:reads -le 2) { return @{LastRunTime=$old; LastTaskResult=0} }
    if (-not $script:started -or $script:reads -gt 3) { throw 'unexpected scheduler polling' }
    $result = if ($Mode -eq 'failed') { 1 } else { 0 }
    @{LastRunTime=(Get-Date); LastTaskResult=$result}
}
function Get-ScheduledTask($TaskName) { @{State='Ready'} }
function Get-NetTCPConnection($LocalPort, $State, $ErrorAction) {
    [pscustomobject]@{LocalPort=8766}
    [pscustomobject]@{LocalPort=8767}
}
function Enable-ScheduledTask($TaskName) {}
function Start-ScheduledTask($TaskName) { $script:started = $true }
function Start-Sleep($Milliseconds) {}
Wait-FreshWatchdog $receipt 'candidate'
if ($script:reads -ne 3) { throw 'stale task result was accepted' }
""", encoding="ascii")
    result = subprocess.run(
        [powershell, "-NoProfile", "-NonInteractive", "-File", str(harness),
         "-Installer", str(installer), "-Mode", mode],
        capture_output=True, text=True, timeout=10, check=False,
    )
    if error:
        assert result.returncode != 0 and error in result.stderr, result.stderr
    else:
        assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.skipif(sys.platform != "win32", reason="PowerShell lifecycle regression")
@pytest.mark.parametrize("mode", [
    "exited", "terminating", "fallback", "fallback_no_task", "late_exit", "kill_denied", "foreign", "stop_throws",
])
def test_installer_stop_uses_verified_pinned_process_and_marks_partial_stop(mode):
    installer = Path(__file__).resolve().parents[2] / "scripts/install_windows_desktop.ps1"
    source = r"""
$ErrorActionPreference='Stop'
$script:mode='MODE'
$script:stopped=0;$script:killed=0;$script:disposed=0;$script:handles=0
$script:serverStopIssued=$false
$expected='C:\Program Files\WinAct\known\WinAct.exe'
$manifest=[pscustomobject]@{installed_exe=$expected;sha256='knownhash'}
$script:fake=[pscustomobject]@{Exited=$false;MainModule=[pscustomobject]@{FileName=$expected}}
if($script:mode -eq 'foreign'){$script:fake.MainModule.FileName='C:\foreign.exe'}
$script:fake|Add-Member ScriptProperty Handle {$script:handles++;return 123}
$script:fake|Add-Member ScriptProperty HasExited {return $this.Exited}
$script:fake|Add-Member ScriptMethod WaitForExit {
    param($timeout)
    if($script:mode -eq 'terminating' -and $script:stopped -eq 1 -and $timeout -ge 5000){$this.Exited=$true}
    if($script:mode -eq 'late_exit' -and $script:killed -eq 1 -and $timeout -gt 0){$this.Exited=$true}
    return $this.Exited
}
$script:fake|Add-Member ScriptMethod Dispose {$script:disposed++}
$script:fake|Add-Member ScriptMethod Kill {
    if(-not [object]::ReferenceEquals($this,$script:fake)){throw 'must kill the pinned object'}
    $script:killed++
    if($script:mode -in @('terminating','late_exit','kill_denied')){throw 'Access is denied'}
    $this.Exited=$true
}
function Get-VerifiedListeners($Manifest){return 41}
function Get-ScheduledTask {param($TaskName);if($script:mode -eq 'fallback_no_task'){return $null};return [pscustomobject]@{Actions=@([pscustomobject]@{Execute=$expected})}}
function Get-Process {param($Id);return $script:fake}
function Get-FileHash {param($LiteralPath,$Algorithm);return [pscustomobject]@{Hash='knownhash'}}
function Assert-NoLinks($Path){}
function Get-CimInstance {param($ClassName,$Filter);return [pscustomobject]@{ExecutablePath=$null}}
function Stop-ScheduledTask {
    param($TaskName)
    $script:stopped++
    if($script:mode -eq 'exited'){$script:fake.Exited=$true}
    if($script:mode -eq 'stop_throws'){throw 'partial stop failure'}
}
function Stop-Process {
    param($InputObject,$Id,[switch]$Force)
    if($null -ne $Id -or -not [object]::ReferenceEquals($InputObject,$script:fake)){throw 'must stop the pinned object'}
    $script:killed++;$InputObject.Exited=$true
}
$tokens=$null;$errors=$null
$ast=[System.Management.Automation.Language.Parser]::ParseFile('INSTALLER',[ref]$tokens,[ref]$errors)
if($errors.Count){throw 'installer parse failed'}
$function=$ast.Find({param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq 'Stop-VerifiedServer'},$false)
Invoke-Expression $function.Extent.Text
$failed=$false
try {Stop-VerifiedServer $manifest} catch {$failed=$true}
if($script:mode -eq 'foreign'){
    if(-not $failed -or $script:stopped -ne 0 -or $script:killed -ne 0 -or $script:serverStopIssued){throw 'foreign process was not refused before effect'}
} elseif($script:mode -eq 'stop_throws'){
    if(-not $failed -or $script:stopped -ne 1 -or -not $script:serverStopIssued){throw 'partial stop was not marked for rollback'}
} elseif($script:mode -eq 'kill_denied'){
    if(-not $failed -or $script:stopped -ne 1 -or $script:killed -ne 1 -or -not $script:serverStopIssued){throw 'unconfirmed kill did not fail closed'}
} else {
    $expectedStops=if($script:mode -eq 'fallback_no_task'){0}else{1}
    if($failed -or $script:stopped -ne $expectedStops -or -not $script:serverStopIssued){throw 'verified stop failed'}
    if($script:mode -in @('exited','terminating') -and $script:killed -ne 0){throw 'exiting process was killed'}
    if($script:mode -in @('fallback','fallback_no_task','late_exit') -and $script:killed -ne 1){throw 'running process was not stopped through its handle'}
}
if($script:handles -ne 1 -or $script:disposed -ne 1){throw 'process handle lifecycle mismatch'}
Write-Output 'lifecycle regression passed'
""".replace("MODE", mode).replace("INSTALLER", str(installer).replace("'", "''"))
    encoded = base64.b64encode(source.encode("utf-16le")).decode("ascii")
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
        capture_output=True, text=True, timeout=15, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "lifecycle regression passed" in result.stdout
