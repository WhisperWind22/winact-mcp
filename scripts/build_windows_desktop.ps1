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
$source = (Resolve-Path -LiteralPath $SourceRoot).Path
$spec = Join-Path $source 'packaging\WinAct.spec'
New-Item -ItemType Directory -Path $OutputRoot -Force | Out-Null
$output = (Resolve-Path -LiteralPath $OutputRoot).Path
$stage = Join-Path $output ([guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $stage | Out-Null
$previousEnv = @{}
foreach ($name in @('WINACT_SOURCE_ROOT','WINACT_WINDOWLESS','WINACT_BUILD_STAMP','PYTHONPATH')) {
    $previousEnv[$name] = [Environment]::GetEnvironmentVariable($name)
}
$env:WINACT_SOURCE_ROOT = $source
$env:WINACT_WINDOWLESS = $Windowless.IsPresent.ToString().ToLowerInvariant()
$env:PYTHONPATH = Join-Path $source 'src'
$env:WINACT_BUILD_STAMP = Join-Path $stage 'deployment-build.json'
$stamp = @'
import json, os, sys
from pathlib import Path
from winact_mcp import __version__
from winact_mcp.extensions import DESKTOP_INSTALL_EXTENSIONS, TOOL_PROFILES
from winact_mcp.provenance import source_identity

path = Path(os.environ["WINACT_BUILD_STAMP"])
data = dict(source_identity(), source_commit=sys.argv[1].lower(), product_version=__version__,
            desktop_extensions=DESKTOP_INSTALL_EXTENSIONS, tool_profiles=TOOL_PROFILES,
            native_window_capture=sys.argv[2] == 'true')
path.write_text(json.dumps(data) + '\n', encoding='utf-8')
'@
$previous = $ErrorActionPreference
$preserveStage = $false
try {
    $nativeOptIn = $IncludeNativeCapture.IsPresent.ToString().ToLowerInvariant()
    & $Python -c $stamp $SourceCommit $nativeOptIn
    if ($LASTEXITCODE -ne 0) { throw 'Build provenance failed' }
    $ErrorActionPreference = 'Continue'  # Native tools write progress to stderr.
    & $Python -m PyInstaller --noconfirm --clean --workpath (Join-Path $output 'work') --distpath $stage $spec | Out-Host
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed ($LASTEXITCODE)" }
    if ($IncludeNativeCapture) {
        $crate = Join-Path $source 'native\winact-native\Cargo.toml'
        $nativeTarget = Join-Path $output 'native-target'
        & cargo build --locked --release --manifest-path $crate --target-dir $nativeTarget | Out-Host
        if ($LASTEXITCODE -ne 0) { throw "Native window capture build failed ($LASTEXITCODE)" }
    }
    $ErrorActionPreference = $previous
    $bundle = Join-Path $stage 'WinAct'
    if (-not (Test-Path -LiteralPath (Join-Path $bundle 'WinAct.exe') -PathType Leaf)) { throw 'Built executable missing' }
    if ($IncludeNativeCapture) {
        Copy-Item -LiteralPath (Join-Path $nativeTarget 'release\winact-native.exe') -Destination $bundle
    }
    $dist = Join-Path $output 'dist'
    New-Item -ItemType Directory -Path $dist -Force | Out-Null
    $destination = Join-Path $dist 'WinAct'
    if (Test-Path -LiteralPath $destination) {
        Move-Item -LiteralPath $destination -Destination (Join-Path $stage 'previous')
    }
    try { Move-Item -LiteralPath $bundle -Destination $destination }
    catch {
        $old = Join-Path $stage 'previous'
        if (Test-Path -LiteralPath $old) {
            try { Move-Item -LiteralPath $old -Destination $destination }
            catch {
                # Preserve the previous bundle if restoring its location also failed.
                $preserveStage = $true
                throw "Could not restore the previous bundle; recover it from $old"
            }
        }
        throw
    }
    Write-Output (Join-Path $destination 'WinAct.exe')
} finally {
    $ErrorActionPreference = $previous
    foreach ($name in $previousEnv.Keys) {
        [Environment]::SetEnvironmentVariable($name, $previousEnv[$name])
    }
    if (-not $preserveStage) { Remove-Item -LiteralPath $stage -Recurse -Force }
}
