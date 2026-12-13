"""Portable tripwires for the privileged installer; Windows smoke remains required."""
from pathlib import Path


SCRIPT = (Path(__file__).resolve().parents[2] / "scripts/install_windows_desktop.ps1").read_text()


def test_installer_requires_existing_timestamped_certificate():
    assert "Cert:\\LocalMachine\\My\\$SigningThumbprint" in SCRIPT
    assert "New-SelfSignedCertificate" not in SCRIPT
    assert "/tr $TimestampServer /td SHA256" in SCRIPT
    assert "$signature.Status -ne 'Valid'" in SCRIPT
    assert "$signature.TimeStamperCertificate" in SCRIPT


def test_listener_stop_is_manifest_and_path_guarded():
    stop = SCRIPT[SCRIPT.index("function Get-VerifiedListeners"):SCRIPT.index("function Restore-Installation")]
    assert "$process.ExecutablePath -ne $Manifest.installed_exe" in stop
    assert "$Manifest.sha256" in stop
    assert stop.index("Get-VerifiedListeners $Manifest") < stop.index("$owned.Handle") < stop.index("$owned.Kill()")
    assert "Stop-Process -Id" not in stop
    assert "$switched -or $script:serverStopIssued" in SCRIPT
    assert "-like" not in stop
    assert "Assert-Protected $manifestPath" in SCRIPT


def test_backup_precedes_task_changes_and_preserves_absence():
    backup = SCRIPT.index("$present = @()")
    switch = SCRIPT.index("$switched = $false")
    assert backup < switch
    assert "config_present=$configPresent; manifest_present=$manifestPresent" in SCRIPT
    for task in ("CodexMcpServer", "CodexMcpUacBroker", "CodexMcpServerWatchdog"):
        assert task in SCRIPT
    assert "Export-ScheduledTask -TaskName $name" in SCRIPT
    assert "Restore-Installation $backup $candidate" in SCRIPT
    assert "Register-ScheduledTask -TaskName $name -Xml" in SCRIPT
    assert "Assert-Protected $Backup" in SCRIPT


def test_privileged_roles_and_private_state_are_fixed():
    assert "-Argument '--uac-dispatch'" in SCRIPT
    assert "-LogonType ServiceAccount -RunLevel Highest" in SCRIPT
    assert "-LogonType Interactive -RunLevel Highest" in SCRIPT
    assert "--serve-dual --config" in SCRIPT
    assert "'S-1-5-18', 'S-1-5-32-544'" in SCRIPT
    assert "Reparse point rejected" in SCRIPT
    assert "Protect-Tree $ipcRoot" in SCRIPT
    assert "Remove-Item -LiteralPath $entry.FullName -Force" in SCRIPT
    assert "Set-ItemProperty" not in SCRIPT
    assert "Add-MpPreference" not in SCRIPT
    assert "Disable-ScheduledTask -TaskName CodexMcpServerWatchdog" in SCRIPT
    assert "normal_arguments=$arguments" in SCRIPT


def test_watchdog_uses_protected_windowless_launcher():
    assert "System32\\wscript.exe" in SCRIPT
    assert "windows_desktop_watchdog_hidden.vbs" in SCRIPT
    assert "Protect-Path $watchdogLauncherPath" in SCRIPT
    assert "-Argument ('//B //Nologo" in SCRIPT
