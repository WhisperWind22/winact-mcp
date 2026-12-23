[CmdletBinding()]
param(
    [Parameter(Mandatory=$true)][string]$SourceRoot,
    [Parameter(Mandatory=$true)][string]$Python,
    [Parameter(Mandatory=$true)][string]$OutputRoot,
    [Parameter(Mandatory=$true)][string]$SourceCommit,
    [switch]$IncludeNativeCapture,
    [switch]$Windowless
)
$ErrorActionPreference = 'Stop'
if ($SourceCommit -notmatch '^[a-fA-F0-9]{40}$') { throw 'Invalid source commit' }
$env:WINACT_SOURCE_ROOT = (Resolve-Path -LiteralPath $SourceRoot).Path
$env:PYTHONPATH = Join-Path $env:WINACT_SOURCE_ROOT 'src'
$stamp = @'
import json, sys
from pathlib import Path
from winact_mcp.extensions import DESKTOP_INSTALL_EXTENSIONS, TOOL_PROFILES
from winact_mcp.provenance import source_identity

path = Path(sys.argv[1]) / 'src/winact_mcp/data/deployment-build.json'
data = dict(source_identity(), source_commit=sys.argv[2], desktop_extensions=DESKTOP_INSTALL_EXTENSIONS,
            tool_profiles=TOOL_PROFILES, native_window_capture=sys.argv[3] == 'true')
path.write_text(json.dumps(data) + '\n', encoding='utf-8')
'@
$nativeOptIn = $IncludeNativeCapture.IsPresent.ToString().ToLowerInvariant()
& $Python -c $stamp $SourceRoot $SourceCommit $nativeOptIn
if ($LASTEXITCODE -ne 0) { throw 'Build provenance failed' }
$spec = Join-Path $SourceRoot 'packaging\WinAct.spec'
New-Item -ItemType Directory -Path $OutputRoot -Force | Out-Null
$previous = $ErrorActionPreference
$previousWindowless = $env:WINACT_WINDOWLESS
$env:WINACT_WINDOWLESS = $Windowless.IsPresent.ToString().ToLowerInvariant()
$ErrorActionPreference = 'Continue'
try {
    & $Python -m PyInstaller --noconfirm --clean --workpath (Join-Path $OutputRoot 'work') --distpath (Join-Path $OutputRoot 'dist') $spec
    $result = $LASTEXITCODE
} finally {
    $ErrorActionPreference = $previous
    $env:WINACT_WINDOWLESS = $previousWindowless
}
if ($result -ne 0) { throw "PyInstaller failed ($result)" }
$exe = Join-Path $OutputRoot 'dist\WinAct\WinAct.exe'
if (-not (Test-Path -LiteralPath $exe -PathType Leaf)) { throw 'Built executable missing' }
if ($IncludeNativeCapture) {
    $crate = Join-Path $env:WINACT_SOURCE_ROOT 'native\winact-native\Cargo.toml'
    $nativeTarget = Join-Path (Resolve-Path -LiteralPath $OutputRoot).Path 'native-target'
    $ErrorActionPreference = 'Continue'
    try {
        & cargo build --locked --release --manifest-path $crate --target-dir $nativeTarget
        $result = $LASTEXITCODE
    } finally { $ErrorActionPreference = $previous }
    if ($result -ne 0) { throw "Native window capture build failed ($result)" }
    $helper = Join-Path $nativeTarget 'release\winact-native.exe'
    if (-not (Test-Path -LiteralPath $helper -PathType Leaf)) { throw 'Native window capture executable missing' }
    Copy-Item -LiteralPath $helper -Destination (Join-Path (Split-Path -Parent $exe) 'winact-native.exe')
}
Write-Output $exe
