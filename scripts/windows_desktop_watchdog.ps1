param(
    [string]$ManifestPath = "$env:ProgramData\WinAct\install-manifest.json",
    [string]$Endpoint = "http://127.0.0.1:8767/mcp",
    [string]$TaskName = "CodexMcpServer",
    [string]$LogPath = "$env:LOCALAPPDATA\WinAct\logs\watchdog.log",
    [switch]$HealthOnly
)

$ErrorActionPreference = "Stop"
$script:LastMcpError = "none"

function ConvertFrom-McpResponse {
    param([string]$Content)
    $trimmed = $Content.Trim()
    if ($trimmed.StartsWith("{")) {
        return $trimmed | ConvertFrom-Json
    }
    $data = @($Content -split "`r?`n" | Where-Object { $_ -like "data:*" })
    if ($data.Count -eq 0) { throw "MCP response did not contain JSON data" }
    return $data[-1].Substring(5).Trim() | ConvertFrom-Json
}

function Invoke-McpPost {
    param([hashtable]$Payload, [string]$SessionId = "")
    $headers = @{ Accept = "application/json, text/event-stream" }
    if ($SessionId) { $headers["mcp-session-id"] = $SessionId }
    return Invoke-WebRequest -UseBasicParsing -Method Post -Uri $Endpoint `
        -Headers $headers -ContentType "application/json" `
        -Body ($Payload | ConvertTo-Json -Depth 10 -Compress) -TimeoutSec 8
}

function Test-McpProtocolHealth {
    $sessionId = ""
    $stage = "initialize"
    try {
        $initialize = Invoke-McpPost -Payload @{
            jsonrpc = "2.0"; id = 1; method = "initialize"
            params = @{
                protocolVersion = "2025-06-18"; capabilities = @{}
                clientInfo = @{ name = "winact-mcp-watchdog"; version = "1" }
            }
        }
        $sessionId = [string]$initialize.Headers["mcp-session-id"]
        # Package HTTP is stateless; a session header is optional.
        $initializeJson = ConvertFrom-McpResponse -Content $initialize.Content
        if (-not $initializeJson.result.serverInfo) { throw "MCP initialize did not return serverInfo" }

        $stage = "initialized-notification"
        [void](Invoke-McpPost -SessionId $sessionId -Payload @{
            jsonrpc = "2.0"; method = "notifications/initialized"; params = @{}
        })
        $stage = "tools-list"
        $tools = Invoke-McpPost -SessionId $sessionId -Payload @{
            jsonrpc = "2.0"; id = 2; method = "tools/list"; params = @{}
        }
        $toolsJson = ConvertFrom-McpResponse -Content $tools.Content
        $toolNames = @($toolsJson.result.tools | ForEach-Object { $_.name })
        if ($toolNames -notcontains "server_info") { throw "MCP tool registry did not contain server_info" }

        $stage = "server-info"
        $serverInfo = Invoke-McpPost -SessionId $sessionId -Payload @{
            jsonrpc = "2.0"; id = 3; method = "tools/call"
            params = @{ name = "server_info"; arguments = @{} }
        }
        $serverInfoJson = ConvertFrom-McpResponse -Content $serverInfo.Content
        if ($serverInfoJson.result.structuredContent.error -eq "desktop_busy") { throw "desktop_busy" }
        $text = [string](@($serverInfoJson.result.content | Where-Object { $_.type -eq "text" })[0].text)
        $info = $serverInfoJson.result.structuredContent.data
        if (-not $info -and $text) { $info = $text | ConvertFrom-Json }
        $manifest = Get-Content -LiteralPath $ManifestPath -Raw | ConvertFrom-Json
        if (-not $info.server_version -or $info.server_version -ne $manifest.product_version -or
            $info.build_identity.source_commit -ne $manifest.source_commit -or
            $info.build_identity.source_sha256 -ne $manifest.source_sha256) {
            throw "server_info repository build identity mismatch"
        }
        $script:LastMcpError = "none"
        return $true
    } catch {
        $message = ("{0}: {1}" -f $_.Exception.GetType().Name, $_.Exception.Message) -replace "[`r`n]+", " "
        $script:LastMcpError = ("{0}: {1}" -f $stage, $message).Substring(0, [Math]::Min(240, ("{0}: {1}" -f $stage, $message).Length))
        return $false
    } finally {
        if ($sessionId) {
            try {
                [void](Invoke-WebRequest -UseBasicParsing -Method Delete -Uri $Endpoint `
                    -Headers @{ "mcp-session-id" = $sessionId } -TimeoutSec 3)
            } catch {
                # Session cleanup must not turn a successful health check into a failure.
            }
        }
    }
}

function Test-SignedRuntimeIdentity {
    param([switch]$TaskOnly)
    $manifestPath = $ManifestPath
    if (-not (Test-Path $manifestPath -PathType Leaf)) {
        return $false  # packaged deployment never falls back to Python
    }
    try {
        $manifest = Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json
        $expected = [string]$manifest.installed_exe
        $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction Stop
        $taskExe = [string]$task.Actions[0].Execute
        $expectedCwd = Split-Path -Parent $expected
        $taskUserId = [string]$task.Principal.UserId
        $taskOwnerSid = if ($taskUserId -like 'S-1-*') { $taskUserId } else {
            ([System.Security.Principal.NTAccount]::new($taskUserId)).Translate([System.Security.Principal.SecurityIdentifier]).Value
        }
        if (-not $manifest.owner_sid -or $taskOwnerSid -ne [string]$manifest.owner_sid -or
            $task.Actions[0].WorkingDirectory -ne $expectedCwd) { throw "task principal or working directory mismatch" }
        if (@($task.Actions).Count -ne 1 -or $taskExe -ne $expected -or
            [string]$task.Actions[0].Arguments -ne [string]$manifest.normal_arguments -or $task.Principal.RunLevel -ne 'Highest' -or
            $task.Principal.LogonType -ne 'Interactive') { throw "task identity mismatch" }
        $broker = Get-ScheduledTask -TaskName 'CodexMcpUacBroker' -ErrorAction Stop
        $brokerUserId = [string]$broker.Principal.UserId
        $brokerOwnerSid = if ($brokerUserId -like 'S-1-*') { $brokerUserId } else {
            ([System.Security.Principal.NTAccount]::new($brokerUserId)).Translate([System.Security.Principal.SecurityIdentifier]).Value
        }
        if (@($broker.Actions).Count -ne 1 -or $broker.Actions[0].Execute -ne $expected -or
            $broker.Actions[0].Arguments -ne '--uac-dispatch' -or
            $broker.Actions[0].WorkingDirectory -ne $expectedCwd -or
            $brokerOwnerSid -ne 'S-1-5-18' -or
            $broker.Principal.LogonType -ne 'ServiceAccount' -or
            $broker.Principal.RunLevel -ne 'Highest' -or @($broker.Triggers | Where-Object { $null -ne $_ }).Count -ne 0 -or
            $broker.Settings.ExecutionTimeLimit -ne 'PT30S' -or
            $broker.Settings.MultipleInstances -ne 'IgnoreNew') { throw "broker task identity mismatch" }
        if (-not $TaskOnly) {
            $pids = @(Get-NetTCPConnection -LocalPort 8766,8767 -State Listen -ErrorAction Stop |
                Select-Object -ExpandProperty OwningProcess -Unique)
            if ($pids.Count -ne 1) { throw "listener identity mismatch" }
            $process = Get-CimInstance Win32_Process -Filter "ProcessId=$($pids[0])"
            if ($process.ExecutablePath -ne $expected) { throw "listener executable mismatch" }
        }
        $signature = Get-AuthenticodeSignature $expected
        if ($signature.Status -ne "Valid" -or
            $signature.SignerCertificate.Thumbprint -ne [string]$manifest.signer_thumbprint) {
            throw "Authenticode identity mismatch"
        }
        if ((Get-FileHash -LiteralPath $expected -Algorithm SHA256).Hash -ne [string]$manifest.sha256) {
            throw "signed executable hash mismatch"
        }
        $installRoot = Split-Path -Parent $expected
        $bundleLines = Get-ChildItem -LiteralPath $installRoot -File -Recurse |
            Sort-Object FullName | ForEach-Object {
                $relative = $_.FullName.Substring($installRoot.TrimEnd('\').Length).TrimStart('\')
                "$relative`:$((Get-FileHash -LiteralPath $_.FullName -Algorithm SHA256).Hash)"
            }
        $hasher = [System.Security.Cryptography.SHA256]::Create()
        try {
            $bytes = [System.Text.Encoding]::UTF8.GetBytes(($bundleLines -join "`n"))
            $bundleHash = ([System.BitConverter]::ToString($hasher.ComputeHash($bytes))).Replace('-', '')
        } finally { $hasher.Dispose() }
        if ($bundleHash -ne [string]$manifest.bundle_sha256) { throw "signed bundle hash mismatch" }
        return $true
    } catch {
        $script:LastMcpError = "runtime-identity: $($_.Exception.Message)"
        return $false
    }
}

function Write-WatchdogLog {
    param([string]$Message)
    $directory = Split-Path -Parent $LogPath
    New-Item -ItemType Directory -Path $directory -Force | Out-Null
    if ((Test-Path $LogPath) -and (Get-Item $LogPath).Length -gt 1MB) {
        Move-Item -LiteralPath $LogPath -Destination "$LogPath.1" -Force
    }
    Add-Content -LiteralPath $LogPath -Encoding UTF8 -Value ("{0:o} {1}" -f (Get-Date), $Message)
}

# Installation verifies the candidate signature/hash itself before publishing its manifest.
if ($HealthOnly) {
    if (Test-McpProtocolHealth) { exit 0 }
    Write-WatchdogLog "candidate unhealthy ($script:LastMcpError)"
    exit 1
}
if ((Test-SignedRuntimeIdentity) -and (Test-McpProtocolHealth)) {
    Write-WatchdogLog "healthy"
    exit 0
}

Write-WatchdogLog "unhealthy ($script:LastMcpError)"
$task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if (-not $task) {
    Write-WatchdogLog "start refused: task missing"
    exit 1
}
# Busy desktop dispatch and transport timeouts do not prove the runtime died
# or that its in-memory lease and input recovery are idle. Never stop it here.
if ($task.State -ne 'Ready') {
    Write-WatchdogLog "start deferred: server task is $($task.State)"
    exit 1
}
if (-not (Test-SignedRuntimeIdentity -TaskOnly)) {
    Write-WatchdogLog "start refused ($script:LastMcpError)"
    exit 1
}
try {
    $listeners = @(Get-NetTCPConnection -State Listen -ErrorAction Stop |
        Where-Object { $_.LocalPort -in 8766,8767 })
} catch {
    Write-WatchdogLog "start deferred: listener status unavailable"
    exit 1
}
if ($listeners.Count -ne 0) {
    Write-WatchdogLog "start deferred: a server port is already listening"
    exit 1
}
Write-WatchdogLog "starting stopped task $TaskName"
Start-ScheduledTask -TaskName $TaskName

foreach ($attempt in 1..5) {
    Start-Sleep -Seconds 2
    if ((Test-SignedRuntimeIdentity) -and (Test-McpProtocolHealth)) {
        Write-WatchdogLog "recovered on attempt $attempt"
        exit 0
    }
}

Write-WatchdogLog "restart failed; protocol health still unavailable ($script:LastMcpError)"
exit 1
