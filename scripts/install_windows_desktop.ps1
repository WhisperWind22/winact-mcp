# Requires an elevated Windows PowerShell session. Does not change UAC policy.
[CmdletBinding()]
param(
    [string]$DistRoot,
    [string]$ConfigPath,
    [string]$ProductVersion,
    [string]$SourceCommit,
    [string]$SourceSha256,
    [string]$SigningThumbprint,
    [string]$TimestampServer = 'http://timestamp.sectigo.com',
    [switch]$EnableWow,
    [switch]$EnableChecked,
    [switch]$EnableInventory,
    [switch]$EnablePoe2,
    [switch]$ValidateOnly,
    [switch]$StageOnly,
    [string]$RollbackBackup,
    [string[]]$Extensions = @(),
    [ValidateSet('full','desktop','observe','poe2','gw2','wow','diagnostics')]
    [string]$ToolProfile = 'full'
)
$ErrorActionPreference = 'Stop'
$stateRoot = Join-Path $env:ProgramData 'WinAct'
$installBase = Join-Path $env:ProgramFiles 'WinAct'
$manifestPath = Join-Path $stateRoot 'install-manifest.json'
$configRoot = Join-Path $stateRoot 'config'
$taskNames = @('CodexMcpServer', 'CodexMcpUacBroker', 'CodexMcpServerWatchdog')

function Assert-WindowlessExecutable([string]$Path) {
    $reader = [IO.BinaryReader]::new([IO.File]::OpenRead($Path))
    try {
        $stream = $reader.BaseStream
        if ($stream.Length -lt 64 -or $reader.ReadUInt16() -ne 0x5A4D) { throw 'Expected a Windows executable' }
        $stream.Position = 60
        $pe = $reader.ReadUInt32()
        if ($pe -lt 64 -or $pe + 94 -gt $stream.Length) { throw 'Invalid PE header' }
        $stream.Position = $pe
        if ($reader.ReadUInt32() -ne 0x4550) { throw 'Invalid PE signature' }
        $stream.Position = $pe + 20
        if ($reader.ReadUInt16() -lt 70) { throw 'Invalid PE optional header' }
        $stream.Position = $pe + 24
        if ($reader.ReadUInt16() -notin 0x10B,0x20B) { throw 'Invalid PE optional header' }
        $stream.Position = $pe + 92
        if ($reader.ReadUInt16() -ne 2) { throw 'Scheduled WinAct requires a windowless (-Windowless) build' }
    } finally { $reader.Dispose() }
}

function Get-DesktopExtensionArguments([string[]]$Names, [string]$BuildStamp) {
    # Existing switches also work with bundles predating the extension catalog.
    $requested = @()
    if ($EnableWow) { $requested += 'wow' }
    if ($EnableChecked) { $requested += 'checked' }
    if ($EnableInventory) { $requested += 'inventory' }
    if ($EnablePoe2) { $requested += 'poe2' }
    if ($ToolProfile -and $ToolProfile -ne 'full') {
        if ($requested.Count -or $Names.Count) { throw 'Select a profile or full-mode extensions, not both' }
        $profileName = $ToolProfile.ToLowerInvariant()
        $build = Get-Content -LiteralPath $BuildStamp -Raw -Encoding UTF8 | ConvertFrom-Json
        if ($build.tool_profiles -isnot [array] -or $build.tool_profiles -cnotcontains $profileName) {
            throw 'Unsupported tool profile for this bundle'
        }
        return " --tool-profile $profileName"
    }
    if ($Names.Count -gt 0) {
        if ($Names.Count -gt 32) { throw 'Too many desktop extensions' }
        $build = Get-Content -LiteralPath $BuildStamp -Raw -Encoding UTF8 | ConvertFrom-Json
        $allowed = $build.desktop_extensions
        if ($allowed -isnot [array]) { throw 'Bundle has no desktop extension catalog' }
        foreach ($name in $Names) {
            if ($name -cnotmatch '\A[a-z][a-z0-9_]{0,31}\z' -or [array]::IndexOf($allowed, $name) -lt 0) {
                throw 'Invalid or unsupported desktop extension'
            }
            if ($requested -cnotcontains $name) { $requested += $name }
        }
    }
    $arguments = ''
    foreach ($name in $requested) { $arguments += " --extension $name" }
    return $arguments
}

function Assert-NoLinks([string]$Path) {
    $full = [IO.Path]::GetFullPath($Path)
    $cursor = $full
    while ($cursor) {
        if (Test-Path -LiteralPath $cursor) {
            $item = Get-Item -LiteralPath $cursor -Force
            if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw "Reparse point rejected: $cursor" }
        }
        $parent = Split-Path -Parent $cursor
        if ($parent -eq $cursor) { break }
        $cursor = $parent
    }
    if (Test-Path -LiteralPath $full -PathType Container) {
        foreach ($entry in Get-ChildItem -LiteralPath $full -Force -Recurse) {
            if ($entry.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw "Reparse point rejected: $($entry.FullName)" }
        }
    }
}
function Protect-Path([string]$Path, [bool]$PublicRead = $false) {
    Assert-NoLinks $Path
    $item = Get-Item -LiteralPath $Path -Force
    $acl = if ($item.PSIsContainer) { [Security.AccessControl.DirectorySecurity]::new() } else { [Security.AccessControl.FileSecurity]::new() }
    $acl.SetAccessRuleProtection($true, $false)
    $sids = @('S-1-5-18', 'S-1-5-32-544')
    if ($PublicRead) { $sids += 'S-1-5-32-545' }
    foreach ($value in $sids) {
        $sid = [Security.Principal.SecurityIdentifier]::new($value)
        $rights = if ($value -eq 'S-1-5-32-545') { 'ReadAndExecute' } else { 'FullControl' }
        $rule = if ($item.PSIsContainer) {
            [Security.AccessControl.FileSystemAccessRule]::new($sid, $rights, 'ContainerInherit,ObjectInherit', 'None', 'Allow')
        } else { [Security.AccessControl.FileSystemAccessRule]::new($sid, $rights, 'Allow') }
        $acl.AddAccessRule($rule)
    }
    $acl.SetOwner([Security.Principal.SecurityIdentifier]::new('S-1-5-32-544'))
    Set-Acl -LiteralPath $Path -AclObject $acl
}
function Protect-Tree([string]$Path, [bool]$PublicRead = $false) {
    Protect-Path $Path $PublicRead
    foreach ($entry in Get-ChildItem -LiteralPath $Path -Recurse -Force) { Protect-Path $entry.FullName $PublicRead }
}
function Assert-Protected([string]$Path) {
    Assert-NoLinks $Path
    $acl = Get-Acl -LiteralPath $Path
    $owner = $acl.GetOwner([Security.Principal.SecurityIdentifier]).Value
    if ($owner -notin @('S-1-5-18', 'S-1-5-32-544') -or -not $acl.AreAccessRulesProtected) { throw 'Unprotected installer state' }
    $writeRights = [Security.AccessControl.FileSystemRights]::Write -bor [Security.AccessControl.FileSystemRights]::Delete -bor [Security.AccessControl.FileSystemRights]::ChangePermissions -bor [Security.AccessControl.FileSystemRights]::TakeOwnership
    foreach ($rule in $acl.GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier])) {
        if ($rule.AccessControlType -eq 'Allow' -and ($rule.FileSystemRights -band $writeRights) -and $rule.IdentityReference.Value -notin @('S-1-5-18', 'S-1-5-32-544')) { throw 'Untrusted write grant on installer state' }
    }
}
function Get-BundleHash([string]$Root) {
    $rootPath = (Resolve-Path -LiteralPath $Root).Path.TrimEnd('\')
    $lines = @(Get-ChildItem -LiteralPath $rootPath -File -Recurse | Sort-Object FullName | ForEach-Object {
        "$($_.FullName.Substring($rootPath.Length).TrimStart('\'))`:$((Get-FileHash -LiteralPath $_.FullName -Algorithm SHA256).Hash)"
    })
    $hasher = [Security.Cryptography.SHA256]::Create()
    try { return ([BitConverter]::ToString($hasher.ComputeHash([Text.Encoding]::UTF8.GetBytes(($lines -join "`n"))))).Replace('-', '') }
    finally { $hasher.Dispose() }
}
function Read-Manifest {
    if (Test-Path -LiteralPath $manifestPath) {
        Assert-Protected $manifestPath
        return Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json
    }
    return $null
}
function Get-VerifiedListeners($Manifest) {
    $ids = @(Get-NetTCPConnection -LocalPort 8766,8767 -State Listen -ErrorAction SilentlyContinue | Select-Object -ExpandProperty OwningProcess -Unique)
    foreach ($processId in $ids) {
        $process = Get-CimInstance Win32_Process -Filter "ProcessId=$processId"
        if (-not $Manifest -or -not $process -or $process.ExecutablePath -ne $Manifest.installed_exe) { throw "Unverified process owns MCP port: PID $processId" }
        Assert-NoLinks $process.ExecutablePath
        if ((Get-FileHash -LiteralPath $process.ExecutablePath -Algorithm SHA256).Hash -ne $Manifest.sha256) { throw 'Previous executable hash mismatch' }
    }
    return $ids
}
function Stop-VerifiedServer($Manifest) {
    $ids = @(Get-VerifiedListeners $Manifest)
    $ownedProcesses = @()
    try {
        foreach ($processId in $ids) {
            $owned = Get-Process -Id $processId -ErrorAction Stop
            $ownedProcesses += $owned
            # Open and retain the kernel handle before stopping the task. CIM
            # may expose an empty path during exit; a PID may later be reused.
            $null = $owned.Handle
            $image = $null
            if (-not $owned.HasExited) {
                try { $image = $owned.MainModule.FileName }
                catch { if (-not $owned.HasExited) { throw } }
                if (-not $owned.HasExited -and $image -ne $Manifest.installed_exe) { throw 'Process identity changed before stop' }
            }
        }
        $task = Get-ScheduledTask -TaskName CodexMcpServer -ErrorAction SilentlyContinue
        if ($task) {
            if (-not $Manifest -or @($task.Actions).Count -ne 1 -or $task.Actions[0].Execute -ne $Manifest.installed_exe) { throw 'Server task does not match installed manifest' }
            $script:serverStopIssued = $true
            Stop-ScheduledTask -TaskName CodexMcpServer
        }
        foreach ($owned in $ownedProcesses) {
            # The task can report stopped before its process handle is signalled.
            # Give Windows time to finish teardown before forcing a termination.
            $stopWait = if ($task) { 10000 } else { 1000 }
            if ($owned.WaitForExit($stopWait)) { continue }
            $script:serverStopIssued = $true
            try { $owned.Kill() }
            catch {
                # Kill can be denied while an already-terminating process exits.
                if ($owned.WaitForExit(2000)) { continue }
                throw
            }
            if (-not $owned.WaitForExit(2000)) { throw 'Verified server did not exit' }
        }
    } finally {
        foreach ($owned in $ownedProcesses) { $owned.Dispose() }
    }
}
function Wait-FreshWatchdog([string]$ReceiptPath, [string]$InstallId) {
    $watchdogName = 'CodexMcpServerWatchdog'
    $startup = [Diagnostics.Stopwatch]::StartNew()
    do {
        $listeners = @(Get-NetTCPConnection -LocalPort 8766,8767 -State Listen -ErrorAction SilentlyContinue)
        if (($listeners.LocalPort -contains 8766) -and ($listeners.LocalPort -contains 8767)) { break }
        if ($startup.Elapsed.TotalSeconds -ge 20) { throw 'Installed server did not open both service ports' }
        Start-Sleep -Milliseconds 500
    } while ($true)

    $previousRun = (Get-ScheduledTaskInfo -TaskName $watchdogName).LastRunTime
    # Scheduler records its last run at whole-second resolution.
    $requested = (Get-Date).AddMilliseconds(-999)
    Enable-ScheduledTask -TaskName $watchdogName | Out-Null
    Start-ScheduledTask -TaskName $watchdogName
    $probe = [Diagnostics.Stopwatch]::StartNew()
    do {
        Start-Sleep -Milliseconds 500
        $info = Get-ScheduledTaskInfo -TaskName $watchdogName
        if ($info.LastRunTime -gt $previousRun -and $info.LastRunTime -ge $requested -and
            (Get-ScheduledTask -TaskName $watchdogName).State -eq 'Ready') {
            if ($info.LastTaskResult -ne 0) { throw "Fresh watchdog check failed (task result $($info.LastTaskResult))" }
            if (-not (Test-Path -LiteralPath $ReceiptPath -PathType Leaf) -or
                (Get-Content -LiteralPath $ReceiptPath -Raw).Trim() -cne $InstallId) { throw 'Fresh watchdog did not verify this installation' }
            return
        }
    } while ($probe.Elapsed.TotalSeconds -lt 125)
    throw 'Fresh watchdog check did not complete'
}

function Stop-InstalledWatchdog {
    $name = 'CodexMcpServerWatchdog'
    $task = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
    if ($task) {
        Disable-ScheduledTask -TaskName $name | Out-Null
        Stop-ScheduledTask -TaskName $name
    }
}

function Restore-Installation([string]$Backup, $Candidate = $null) {
    # Restore only installer-owned snapshots under the protected state directory.
    if ([IO.Path]::GetFullPath($Backup).TrimEnd('\') -notlike "$stateRoot\backups\*") { throw 'Backup must be in the protected backup directory' }
    Assert-Protected $Backup
    $record = Get-Content -LiteralPath (Join-Path $Backup 'backup.json') -Raw | ConvertFrom-Json
    $active = Read-Manifest
    $activeTask = Get-ScheduledTask -TaskName CodexMcpServer -ErrorAction SilentlyContinue
    if ($Candidate -and $activeTask -and $activeTask.Actions[0].Execute -eq $Candidate.installed_exe) { $active = $Candidate }
    Stop-InstalledWatchdog
    Stop-VerifiedServer $active
    foreach ($name in @('CodexMcpServer','CodexMcpUacBroker')) {
        $task = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
        if ($task) { Disable-ScheduledTask -TaskName $name | Out-Null; Stop-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue }
    }
    if (Test-Path -LiteralPath $configRoot) { Assert-NoLinks $configRoot; Remove-Item -LiteralPath $configRoot -Recurse -Force }
    if ($record.config_present) { Copy-Item -LiteralPath (Join-Path $Backup 'config') -Destination $configRoot -Recurse; Protect-Tree $configRoot }
    if ($record.manifest_present) { Copy-Item -LiteralPath (Join-Path $Backup 'install-manifest.json') -Destination $manifestPath -Force; Protect-Path $manifestPath }
    elseif (Test-Path -LiteralPath $manifestPath) { Remove-Item -LiteralPath $manifestPath -Force }
    foreach ($name in $taskNames) {
        if ($record.tasks -contains $name) {
            Register-ScheduledTask -TaskName $name -Xml (Get-Content -LiteralPath (Join-Path $Backup "$name.xml") -Raw) -Force | Out-Null
        } else { Unregister-ScheduledTask -TaskName $name -Confirm:$false -ErrorAction SilentlyContinue }
    }
    if ($record.tasks -contains 'CodexMcpServer') {
        $restored = Get-ScheduledTask -TaskName CodexMcpServer
        if ($restored.Settings.Enabled) { Start-ScheduledTask -TaskName CodexMcpServer }
    }
    Write-Output "Restored installation from $Backup"
}

$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = [Security.Principal.WindowsPrincipal]::new($identity)
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) { throw 'Run in an elevated administrator session' }
foreach ($path in @($stateRoot, $installBase, $configRoot, $manifestPath)) { Assert-NoLinks $path }
if ($RollbackBackup) { Restore-Installation $RollbackBackup; exit 0 }
foreach ($name in @('DistRoot','ConfigPath','ProductVersion','SourceCommit','SourceSha256','SigningThumbprint')) {
    if (-not (Get-Variable -Name $name -ValueOnly)) { throw "Missing parameter: $name" }
}
if ($ProductVersion -notmatch '^[0-9A-Za-z][0-9A-Za-z._-]*$' -or $SourceCommit -notmatch '^[a-fA-F0-9]{40}$' -or $SourceSha256 -notmatch '^[a-fA-F0-9]{64}$' -or $SigningThumbprint -notmatch '^[a-fA-F0-9]{40}$') { throw 'Invalid provenance or signing parameter' }
Assert-NoLinks $DistRoot
Assert-NoLinks $ConfigPath
$sourceExe = Join-Path $DistRoot 'WinAct.exe'
$stampPath = Join-Path $DistRoot '_internal\winact_mcp\data\deployment-build.json'
$extensionArguments = Get-DesktopExtensionArguments $Extensions $stampPath
if (-not (Test-Path -LiteralPath $sourceExe -PathType Leaf) -or -not (Test-Path -LiteralPath $ConfigPath -PathType Leaf)) { throw 'Executable or private config missing' }
if (Test-Path -LiteralPath $stampPath -PathType Leaf) {
    $build = Get-Content -LiteralPath $stampPath -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($build.source_commit -ne $SourceCommit -or $build.source_sha256 -ne $SourceSha256 -or
        ($build.product_version -and $build.product_version -cne $ProductVersion)) { throw 'Bundle provenance or version mismatch' }
    if ($null -ne $build.native_window_capture -and
        ([bool]$build.native_window_capture -ne (Test-Path -LiteralPath (Join-Path $DistRoot 'winact-native.exe') -PathType Leaf))) {
        throw 'Native capture helper does not match bundle declaration'
    }
}
Assert-WindowlessExecutable $sourceExe
$cert = Get-Item "Cert:\LocalMachine\My\$SigningThumbprint" -ErrorAction Stop
if (-not $cert.HasPrivateKey -or $cert.NotAfter -le (Get-Date)) { throw 'Existing signing certificate unavailable or expired' }
$signtool = Get-ChildItem "${env:ProgramFiles(x86)}\Windows Kits\10\bin\*\x64\signtool.exe" -ErrorAction SilentlyContinue | Sort-Object FullName -Descending | Select-Object -First 1
if (-not $signtool) { throw 'Windows SDK SignTool missing' }
$previous = Read-Manifest
$null = @(Get-VerifiedListeners $previous)
if ($ValidateOnly) { Write-Output 'Installer prerequisites validated; no changes made'; exit 0 }
foreach ($target in @($sourceExe, (Join-Path $DistRoot 'winact-native.exe'))) {
    if (-not (Test-Path -LiteralPath $target)) { continue }
    $existing = Get-AuthenticodeSignature -LiteralPath $target
    if ($existing.Status -eq 'Valid' -and $existing.SignerCertificate.Thumbprint -eq $SigningThumbprint -and $existing.TimeStamperCertificate) { continue }
    & $signtool.FullName sign /sm /s My /sha1 $SigningThumbprint /fd SHA256 /tr $TimestampServer /td SHA256 $target | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'Code signing failed' }
    $signature = Get-AuthenticodeSignature -LiteralPath $target
    if ($signature.Status -ne 'Valid' -or $signature.SignerCertificate.Thumbprint -ne $SigningThumbprint -or -not $signature.TimeStamperCertificate) { throw 'Signature or RFC3161 timestamp verification failed' }
}
$bundleHash = Get-BundleHash $DistRoot
$hash = (Get-FileHash -LiteralPath $sourceExe -Algorithm SHA256).Hash
$version = "$ProductVersion-$($bundleHash.Substring(0,8).ToLowerInvariant())"
$installRoot = Join-Path $installBase $version
New-Item -ItemType Directory -Path $installBase -Force | Out-Null
Protect-Path $installBase $true
if (-not (Test-Path -LiteralPath $installRoot)) { Copy-Item -LiteralPath $DistRoot -Destination $installRoot -Recurse }
Protect-Tree $installRoot $true
if ((Get-BundleHash $installRoot) -ne $bundleHash) { throw 'Installed bundle hash mismatch' }
$installedExe = Join-Path $installRoot 'WinAct.exe'
if ($StageOnly) { Write-Output "Staged signed bundle: $installRoot"; exit 0 }
New-Item -ItemType Directory -Path $stateRoot -Force | Out-Null
Protect-Path $stateRoot $true
$backupBase = Join-Path $stateRoot 'backups'
Assert-NoLinks $backupBase
New-Item -ItemType Directory -Path $backupBase -Force | Out-Null
Protect-Tree $backupBase
$backup = Join-Path $backupBase ((Get-Date -Format 'yyyyMMdd-HHmmss') + '-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $backup | Out-Null
Protect-Path $backup
$present = @()
foreach ($name in $taskNames) {
    if (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue) {
        Export-ScheduledTask -TaskName $name | Set-Content -LiteralPath (Join-Path $backup "$name.xml") -Encoding Unicode
        $present += $name
    }
}
$configPresent = Test-Path -LiteralPath $configRoot
$manifestPresent = Test-Path -LiteralPath $manifestPath
if ($configPresent) { Copy-Item -LiteralPath $configRoot -Destination (Join-Path $backup 'config') -Recurse }
if ($manifestPresent) { Copy-Item -LiteralPath $manifestPath -Destination (Join-Path $backup 'install-manifest.json') }
@{ tasks=$present; config_present=$configPresent; manifest_present=$manifestPresent } | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $backup 'backup.json') -Encoding UTF8
Protect-Tree $backup
$candidate = [pscustomobject]@{ installed_exe=$installedExe; sha256=$hash }
$switched = $false
$script:serverStopIssued = $false
try {
    Stop-InstalledWatchdog
    Stop-VerifiedServer $previous
    $switched = $true
    New-Item -ItemType Directory -Path $configRoot -Force | Out-Null
    Protect-Tree $configRoot
    $logsRoot = Join-Path $stateRoot 'logs'
    New-Item -ItemType Directory -Path $logsRoot -Force | Out-Null
    Protect-Tree $logsRoot
    $runtimeConfigPath = Join-Path $configRoot 'config.local.toml'
    if ([IO.Path]::GetFullPath($ConfigPath) -ne [IO.Path]::GetFullPath($runtimeConfigPath)) {
        Copy-Item -LiteralPath $ConfigPath -Destination $runtimeConfigPath -Force
    }
    Protect-Path $runtimeConfigPath
    $watchdogSource = Join-Path $PSScriptRoot 'windows_desktop_watchdog.ps1'
    if (-not (Test-Path -LiteralPath $watchdogSource -PathType Leaf)) { throw 'Repository watchdog script missing' }
    Assert-NoLinks $watchdogSource
    $watchdogPath = Join-Path $configRoot 'windows_desktop_watchdog.ps1'
    Copy-Item -LiteralPath $watchdogSource -Destination $watchdogPath -Force
    Protect-Path $watchdogPath
    $watchdogLauncherSource = Join-Path $PSScriptRoot 'windows_desktop_watchdog_hidden.vbs'
    if (-not (Test-Path -LiteralPath $watchdogLauncherSource -PathType Leaf)) { throw 'Repository watchdog launcher missing' }
    Assert-NoLinks $watchdogLauncherSource
    $watchdogLauncherPath = Join-Path $configRoot 'windows_desktop_watchdog_hidden.vbs'
    Copy-Item -LiteralPath $watchdogLauncherSource -Destination $watchdogLauncherPath -Force
    Protect-Path $watchdogLauncherPath
    $ipcRoot = Join-Path $stateRoot 'uac-ipc'
    Assert-NoLinks $ipcRoot
    New-Item -ItemType Directory -Path $ipcRoot -Force | Out-Null
    Protect-Tree $ipcRoot
    foreach ($entry in Get-ChildItem -LiteralPath $ipcRoot -Force) {
        if ($entry.PSIsContainer) { throw 'Unexpected IPC directory' }
        Remove-Item -LiteralPath $entry.FullName -Force
    }
    $ownerSid = $identity.User.Value
    if ($previous -and $previous.owner_sid) { $ownerSid = $previous.owner_sid }
    if ($ownerSid -eq 'S-1-5-18') { throw 'Normal server owner must be an interactive user' }
    $arguments = '--serve-dual --config "' + $runtimeConfigPath + '"' + $extensionArguments
    $action = New-ScheduledTaskAction -Execute $installedExe -Argument $arguments -WorkingDirectory $installRoot
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User $ownerSid
    $serverPrincipal = New-ScheduledTaskPrincipal -UserId $ownerSid -LogonType Interactive -RunLevel Highest
    $settings = New-ScheduledTaskSettingsSet -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero)
    Register-ScheduledTask -TaskName CodexMcpServer -Action $action -Trigger $trigger -Principal $serverPrincipal -Settings $settings -Force | Out-Null
    $brokerAction = New-ScheduledTaskAction -Execute $installedExe -Argument '--uac-dispatch' -WorkingDirectory $installRoot
    $brokerPrincipal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
    $brokerSettings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Seconds 30) -MultipleInstances IgnoreNew -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
    Register-ScheduledTask -TaskName CodexMcpUacBroker -Action $brokerAction -Principal $brokerPrincipal -Settings $brokerSettings -Force | Out-Null
    $watchdogAction = New-ScheduledTaskAction -Execute (Join-Path $env:SystemRoot 'System32\wscript.exe') -Argument ('//B //Nologo "' + $watchdogLauncherPath + '"')
    $watchdogTrigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 1)
    $watchdogSettings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Minutes 2) -MultipleInstances IgnoreNew -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
    Register-ScheduledTask -TaskName CodexMcpServerWatchdog -Action $watchdogAction -Trigger $watchdogTrigger -Principal $serverPrincipal -Settings $watchdogSettings -Force | Out-Null
    Disable-ScheduledTask -TaskName CodexMcpServerWatchdog | Out-Null
    $signature = Get-AuthenticodeSignature -LiteralPath $installedExe
    $manifest = [ordered]@{
        schema_version=3; install_id=[guid]::NewGuid().ToString('N')
        owner_sid=$ownerSid; version=$version; product_version=$ProductVersion; installed_exe=$installedExe
        sha256=$hash; bundle_sha256=$bundleHash; signer=$signature.SignerCertificate.Subject
        signer_thumbprint=$SigningThumbprint; signature_status=[string]$signature.Status
        timestamp_signer=$signature.TimeStamperCertificate.Subject; installed_at=(Get-Date).ToString('o')
        child_process_trust=$false; source_commit=$SourceCommit; source_sha256=$SourceSha256
        config_path=$runtimeConfigPath; config_sha256=(Get-FileHash -LiteralPath $runtimeConfigPath -Algorithm SHA256).Hash
        tool_profile=$ToolProfile.ToLowerInvariant(); normal_arguments=$arguments; rollback_backup=$backup; watchdog_enabled=$true
    }
    $manifest | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $manifestPath -Encoding UTF8
    Protect-Path $manifestPath
    $rollback = "powershell.exe -NoProfile -File `"$PSCommandPath`" -RollbackBackup `"$backup`""
    Start-ScheduledTask -TaskName CodexMcpServer
    Wait-FreshWatchdog (Join-Path $logsRoot 'watchdog-accepted') $manifest.install_id
    Write-Output "Installed $version; fresh watchdog check passed (HTTP MCP, both service listeners)."
    Write-Output "Rollback: $rollback"
} catch {
    $failure = $_
    try {
        if ($switched -or $script:serverStopIssued) { Restore-Installation $backup $candidate }
        else {
            foreach ($name in $present) { Register-ScheduledTask -TaskName $name -Xml (Get-Content -LiteralPath (Join-Path $backup "$name.xml") -Raw) -Force | Out-Null }
        }
    } catch {
        throw "Installation failed: $failure. Rollback failed: $_. Protected backup: $backup"
    }
    throw $failure
}
