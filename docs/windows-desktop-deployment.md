# Signed Windows desktop deployment

The repository owns the frozen entry point, PyInstaller spec, dual-transport
launcher, installer, rollback and watchdog. Build tooling needs Python 3.11+,
the Windows extra, and PyInstaller. Signing uses an existing LocalMachine
code-signing certificate and Windows SDK SignTool; it does not change UAC policy
or antivirus exclusions.

## Portable candidate and logging

The signed scheduled deployment below is separate from ordinary portable use.
The manual [release-candidate workflow](../.github/workflows/release-candidate.yml)
prepares a wheel, source distribution, unsigned Windows x64 one-folder ZIP and
checksums. It uploads build artifacts for review; it does not publish a release
or establish successful native desktop operation. Keep the extracted EXE and
its adjacent files together, and accept the exact bundle using
[W6 in the Windows validation plan](windows-validation-plan.md).

For a client-managed portable subprocess, pass
`--serve --transport stdio --tool-profile desktop` to `WinAct.exe`.
Stdio logs always use stderr so stdout remains the MCP protocol stream.
Portable HTTP/SSE and dual mode also default to stderr and do not require a
protected ProgramData directory. For these non-stdio modes,
`WINACT_MCP_FILE_LOGS=1` opts into rotation at
`%LOCALAPPDATA%\WinAct\logs\server.log` (1,000,000 bytes per file and
three backups). An unavailable or unwritable optional log location falls back
to stderr. This setting does not redirect stdio logs to a file.

The installer-provisioned dual launcher retains its protected
`%PROGRAMDATA%\WinAct\logs\server.log` when the executable is under
the versioned Program Files installation and uses the fixed installed config.
The separate privileged broker retains its own logging path. See the
[frozen entry point](../packaging/windows_desktop_entry.py) for routing and the
[smoke runbook](windows-smoke.md) for artifact verification.

## Build and install

From an elevated administrative PowerShell session, with reviewed source and an
external private TOML configuration:

```powershell
& scripts/build_windows_desktop.ps1 -SourceRoot <CHECKOUT> -Python <BUILD_PYTHON> -OutputRoot <BUILD_OUTPUT> -SourceCommit <FULL_COMMIT> -Windowless
& scripts/install_windows_desktop.ps1 -DistRoot <BUILD_OUTPUT>/dist/WinAct -ConfigPath <PRIVATE_TOML> -ProductVersion 0.1.1 -SourceCommit <FULL_COMMIT> -SourceSha256 <PACKAGE_SOURCE_SHA256> -SigningThumbprint <EXISTING_CERTIFICATE_THUMBPRINT> -EnableWow
```

The installer requires a `-Windowless` build so scheduled startup cannot take
focus by creating a console. Keep the default console build for portable stdio
clients and CLI output.

Use `-ToolProfile poe2`, `wow`, `desktop` or `diagnostics` for a
[compact profile](usage.md#compact-profiles), or `observe` for observation
only. Both listeners use the selected profile. Do not combine a non-full
profile with extension switches. Older bundles require the default `full` mode.

Pass `-EnableChecked` for [window observations and checked clicks](usage.md#checked-operations).
Use `-EnableInventory` for shared grid transfers (includes checked operations)
or `-EnablePoe2` for transfers and item inspection. `-EnableWow` is independent;
pass `-EnableWow -EnablePoe2` for both games on both transports. These switches
do not enable input.

With a newly built bundle, `-Extensions wow,poe2` is equivalent to
`-EnableWow -EnablePoe2`. Use lowercase canonical names from the bundle's
`desktop_extensions` list (`wow`, `checked`, `inventory`, `poe2`); the CLI
alias `game` and stdio-only `semantic` are not installer options. Unknown
names are rejected before signing or changing tasks. Use the existing switches
with older bundles that have no extension list.

`-ValidateOnly` checks prerequisites without mutation; `-StageOnly` signs and
stages the immutable bundle without switching tasks. The installer verifies
owned port processes before stopping them and preserves the previous task XMLs,
manifest and private config in a protected backup. The normal task runs as the
interactive owner at `Highest`; the fixed SYSTEM task invokes only
`--uac-dispatch`.

`--serve-dual` serves HTTP on loopback port 8767 and SSE on loopback port 8766
using the same context, held-input registry and lease state. Both sockets must
be available before startup. A transport failure shuts down its sibling and
releases held input. Startup errors are logged in the protected ProgramData
`WinAct/logs/server.log` with bounded rotation for the installed launcher
described above. Normal shutdown attempts tracked-input cleanup; abrupt process
termination does not run the Python cleanup sweep. Full, desktop and game CLI instances
reserve control before composing backends, so a separately launched controlling
stdio or HTTP server on the same desktop must stop before this launcher starts.

## Acceptance and rollback

Verify initialize, tool discovery and `server_info` on both transports. Compare
the runtime `build_identity` source commit/hash with the install manifest and
verify the signed EXE/bundle hashes. Exercise screenshot, guarded input and
supported UAC consent on the actual installed executable.

The installer leaves the new watchdog disabled until acceptance. Run the
protected `windows_desktop_watchdog.ps1 -HealthOnly` first; it supports stateless
HTTP initialization and checks repository build identity. Then enable
`CodexMcpServerWatchdog`. It starts a stopped, verified task only when both
server ports are free. It does not terminate a running server on a busy or
failed probe; inspect its logs and verify that no lease or input is active
before manually restarting an unresponsive server.

To restore the exact previous task/config/manifest snapshot:

```powershell
& scripts/install_windows_desktop.ps1 -RollbackBackup <PROTECTED_BACKUP_DIRECTORY>
```

Keep private paths, backup locations and account identities outside the public
repository. Source identity and a successful transport handshake alone do not
prove a native GUI operation succeeded.


## Installer and acceptance invariants

Before stopping the server task, retain and open handles to every verified owned
process. A PID or CIM record can disappear or be reused after task stop; use the
retained process object's exit wait and fallback kill. Mark the transaction as
having issued a stop before calling Stop-ScheduledTask so a partial stop enters
full rollback. Windows lifecycle regressions extract the actual PowerShell
function and exercise it without targeting the live service.

For Windows test runs, set process TEMP/TMP and pytest --basetemp consistently.
Fixture containment is measured against tempfile.gettempdir(); changing only
--basetemp produces misleading containment failures. Keep test output outside
private user-profile paths when asserting redacted diagnostics. Supply offline
wheelhouse settings to child build environments as well as the parent process.

Long interactive build/acceptance jobs launched over SSH should use a dedicated
interactive Scheduled Task: a detached Start-Process child may die with the SSH
job object. Inspect task state and existing result files before retrying. Remove
only the temporary tasks owned by that run after they finish.


The watchdog task launches `wscript.exe //B //Nologo` with the protected
`windows_desktop_watchdog_hidden.vbs` wrapper. The wrapper creates PowerShell
with window style 0, waits, and returns its exit code to Task Scheduler.
Launching PowerShell directly with `-WindowStyle Hidden` can briefly show a
console before PowerShell processes the option. Keep the wrapper in the source
distribution and protected alongside the watchdog script; do not suppress health
errors or remove the scheduled check to hide the window.
