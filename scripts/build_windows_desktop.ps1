[CmdletBinding()]
param(
    [Parameter(Mandatory=$true)][string]$SourceRoot,
    [Parameter(Mandatory=$true)][string]$Python,
    [Parameter(Mandatory=$true)][string]$OutputRoot,
    [Parameter(Mandatory=$true)][string]$SourceCommit
)
$ErrorActionPreference = 'Stop'
if ($SourceCommit -notmatch '^[a-fA-F0-9]{40}$') { throw 'Invalid source commit' }
$env:WINACT_SOURCE_ROOT = (Resolve-Path -LiteralPath $SourceRoot).Path
$env:PYTHONPATH = Join-Path $env:WINACT_SOURCE_ROOT 'src'
& $Python -c "import json,sys; from pathlib import Path; from winact_mcp.provenance import source_identity; p=Path(sys.argv[1])/'src/winact_mcp/data/deployment-build.json'; p.write_text(json.dumps(dict(source_identity(), source_commit=sys.argv[2]))+'\n',encoding='utf-8')" $SourceRoot $SourceCommit
if ($LASTEXITCODE -ne 0) { throw 'Build provenance failed' }
$spec = Join-Path $SourceRoot 'packaging\WinAct.spec'
New-Item -ItemType Directory -Path $OutputRoot -Force | Out-Null
$previous = $ErrorActionPreference
$ErrorActionPreference = 'Continue'
try {
    & $Python -m PyInstaller --noconfirm --clean --workpath (Join-Path $OutputRoot 'work') --distpath (Join-Path $OutputRoot 'dist') $spec
    $result = $LASTEXITCODE
} finally { $ErrorActionPreference = $previous }
if ($result -ne 0) { throw "PyInstaller failed ($result)" }
$exe = Join-Path $OutputRoot 'dist\WinAct\WinAct.exe'
if (-not (Test-Path -LiteralPath $exe -PathType Leaf)) { throw 'Built executable missing' }
Write-Output $exe
