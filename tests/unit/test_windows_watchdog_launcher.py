"""Exercise watchdog behavior without touching the real tasks or listeners."""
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


@pytest.mark.parametrize("case,code,log", [
    ("busy", 1, "server-info: RuntimeException: desktop_busy"),
    ("timeout", 1, "start deferred: server task is Running"),
    ("occupied", 1, "start deferred: a server port is already listening"),
    ("unknown", 1, "start deferred: listener status unavailable"),
    ("stopped", 0, "recovered on attempt 1"),
    ("healthy", 0, "healthy"),
    ("replaced_config", 1, "installed configuration identity mismatch"),
    ("old_pid", 1, "server_info listener PID mismatch"),
    ("wrong_args", 1, "listener command line mismatch"),
    ("single_port", 1, "dual loopback listener identity mismatch"),
    ("compact_schema", 1, "full inspect_many schema unavailable"),
    ("exposed_script", 1, "PoE2 tool registry mismatch"),
])
def test_watchdog_only_starts_stopped_server_with_free_ports(tmp_path, case, code, log):
    powershell = shutil.which("powershell.exe") or shutil.which("pwsh")
    if not powershell:
        pytest.skip("PowerShell unavailable")
    watchdog = Path(__file__).resolve().parents[2] / "scripts/windows_desktop_watchdog.ps1"
    harness = tmp_path / "watchdog-test.ps1"
    harness.write_text(r"""
param([string]$Watchdog, [string]$Scenario)
$ErrorActionPreference = 'Stop'
$exe = Join-Path $PSScriptRoot 'bundle\WinAct.exe'
New-Item -ItemType Directory (Split-Path -Parent $exe) | Out-Null
Set-Content -LiteralPath $exe -Value 'disposable fixture'
$sha = (Get-FileHash -LiteralPath $exe).Hash
$hasher = [Security.Cryptography.SHA256]::Create()
try {
    $bytes = [Text.Encoding]::UTF8.GetBytes("WinAct.exe:$sha")
    $bundle = [BitConverter]::ToString($hasher.ComputeHash($bytes)).Replace('-', '')
} finally { $hasher.Dispose() }
$config = Join-Path $PSScriptRoot 'config.local.toml'
Set-Content -LiteralPath $config -Value '# disposable config'
$manifest = @{
    installed_exe=$exe; sha256=$sha; bundle_sha256=$bundle; signer_thumbprint='fixture'
    owner_sid='S-1-5-21-99-99-99-1000'; normal_arguments="--serve-dual --config `"$config`" --tool-profile poe2"
    source_commit='revision'; source_sha256='source-hash'; product_version='0.1.1'
    schema_version=3; install_id='candidate'; tool_profile='poe2'
    config_path=$config; config_sha256=(Get-FileHash -LiteralPath $config).Hash
}
$path = Join-Path $PSScriptRoot 'manifest.json'
$manifest | ConvertTo-Json | Set-Content -LiteralPath $path
if ($Scenario -eq 'replaced_config') { Add-Content -LiteralPath $config -Value '# another config' }
New-Item -ItemType Directory (Join-Path $PSScriptRoot 'logs') | Out-Null
Set-Content -LiteralPath (Join-Path $PSScriptRoot 'logs\watchdog-accepted') -Value 'previous'
function Get-ScheduledTask($TaskName) {
    $broker = $TaskName -eq 'CodexMcpUacBroker'
    $sid = if ($broker) { 'S-1-5-18' } else { $manifest.owner_sid }
    $kind = if ($broker) { 'ServiceAccount' } else { 'Interactive' }
    $argsForTask = if ($broker) { '--uac-dispatch' } else { $manifest.normal_arguments }
    $state = if ($Scenario -notin 'occupied','unknown','stopped' -or $script:started) { 'Running' } else { 'Ready' }
    [pscustomobject]@{
        State=$state; Actions=@(@{Execute=$exe; Arguments=$argsForTask; WorkingDirectory=(Split-Path -Parent $exe)})
        Principal=@{UserId=$sid; LogonType=$kind; RunLevel='Highest'}
        Settings=@{ExecutionTimeLimit='PT30S'; MultipleInstances='IgnoreNew'}
    }
}
function Get-AuthenticodeSignature($Path) {
    @{Status='Valid'; SignerCertificate=@{Thumbprint='fixture'}}
}
function Get-CimInstance($Class, $Filter) {
    $command = if ($Scenario -eq 'wrong_args') { "`"$exe`" --serve-dual" } else { "`"$exe`" $($manifest.normal_arguments)" }
    @{ExecutablePath=$exe; CommandLine=$command}
}
function Get-NetTCPConnection($LocalPort, $State, $ErrorAction) {
    if ($LocalPort -and $Scenario -in 'occupied','unknown','stopped' -and !$script:started) {
        if ($ErrorAction -eq 'Stop') { throw 'two-port identity unavailable' }
        return
    }
    if (!$LocalPort -and $Scenario -eq 'unknown') { throw 'listener status unavailable' }
    if (!$LocalPort) { [pscustomobject]@{LocalPort=80; OwningProcess=1} }
    if ($Scenario -ne 'stopped' -or $script:started) {
        [pscustomobject]@{LocalPort=8767; OwningProcess=123; LocalAddress='127.0.0.1'}
        if ($Scenario -ne 'single_port') {
            [pscustomobject]@{LocalPort=8766; OwningProcess=123; LocalAddress='127.0.0.1'}
        }
    }
}
function Invoke-WebRequest([switch]$UseBasicParsing, $Method, $Uri, $Headers, $ContentType, $Body, $TimeoutSec) {
    $request = $Body | ConvertFrom-Json
    $reply = switch ($request.method) {
        'initialize' { @{serverInfo=@{name='WinAct'}} }
        'tools/list' {
            $tools = @(@{name='server_info'}, @{name='tool_help'}, @{name='inspect_many'})
            if ($Scenario -eq 'exposed_script') { $tools += @{name='play_script'} }
            @{tools=$tools}
        }
        'tools/call' {
            if ($request.params.name -eq 'tool_help') {
                if ($request.params.arguments.name -ne 'inspect_many') { throw 'unexpected help request' }
                $options = if ($Scenario -eq 'compact_schema') { @{type='object'} } else {
                    @{type='object'; properties=@{limit=@{type='integer'}}}
                }
                @{structuredContent=@{data=@{
                    name='inspect_many'; inputSchema=@{properties=@{options=$options}}
                }}}
            }
            elseif ($Scenario -eq 'timeout') { throw 'transport timeout' }
            elseif ($Scenario -eq 'busy') { @{structuredContent=@{error='desktop_busy'}; content=@()} }
            else {
                $serverPid = if ($Scenario -eq 'old_pid') { 124 } else { 123 }
                @{structuredContent=@{data=@{
                    pid=$serverPid; server_version=$manifest.product_version; manifest=@{profile='poe2'}
                    build_identity=@{source_commit=$manifest.source_commit; source_sha256=$manifest.source_sha256}
                }}; content=@()}
            }
        }
        default { @{} }
    }
    @{Headers=@{}; Content=(@{result=$reply} | ConvertTo-Json -Depth 12 -Compress)}
}
function Stop-ScheduledTask($TaskName) { throw 'watchdog attempted to stop the server' }
function Start-ScheduledTask($TaskName) {
    $script:started = $true
    Add-Content -LiteralPath (Join-Path $PSScriptRoot 'started.txt') -Value $TaskName
}
function Start-Sleep($Seconds) {}
& $Watchdog -ManifestPath $path -LogPath (Join-Path $PSScriptRoot 'watchdog.log')
exit $LASTEXITCODE
""", encoding="ascii")
    result = subprocess.run(
        [powershell, "-NoProfile", "-NonInteractive", "-File", str(harness),
         "-Watchdog", str(watchdog), "-Scenario", case],
        capture_output=True, timeout=20, check=False,
    )
    assert result.returncode == code and not result.stderr, result.stderr
    assert log in (tmp_path / "watchdog.log").read_text(encoding="utf-8-sig")
    starts = tmp_path / "started.txt"
    if case == "stopped":
        assert starts.read_text().splitlines() == ["CodexMcpServer"]
    else:
        assert not starts.exists()
    receipt = (tmp_path / "logs/watchdog-accepted").read_text().strip()
    assert receipt == ("candidate" if code == 0 else "previous")
