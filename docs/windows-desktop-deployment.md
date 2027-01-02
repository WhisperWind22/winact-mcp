# Signed Windows desktop deployment

Keep the Windows user profile and its WinAct transfer journal across
updates. Do not update or roll back while a transfer is pending; verify a
free lease, empty input queue and no pending recovery before switching.
A journal-capable server preserves the confirmation-only barrier on a
compatible restart. See [equipment recovery](usage.md#recover-an-equipment-move-after-a-frame-or-lease-expires).

The repository owns the frozen entry point, PyInstaller spec, dual-transport
launcher, installer, rollback and watchdog. Build tooling needs Python 3.11+,
the Windows extra, and PyInstaller. Bundling the optional window capture helper
also needs the Rust toolchain and Cargo. Signing uses an existing LocalMachine
code-signing certificate and Windows SDK SignTool; it does not change UAC policy
or antivirus exclusions.

## Portable candidate and logging

For the public **unsigned** preview, follow the
[download and checksum instructions](../README.md#portable-windows-x64).
The ZIP runs as a folder; it does not install scheduled tasks or a watchdog.
The signed scheduled deployment below is a separate procedure.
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

To enable [multi-window `observe_regions`](usage.md#checked-operations) in the
signed installation, add `-IncludeNativeCapture` to the **build** command
above. It builds the bundled helper with `cargo build --locked --release` and
places `winact-native.exe` next to `WinAct.exe` in `dist/WinAct`. The same
install command signs and timestamps both executables and stages them together.
The installed launcher uses only the helper in its own protected, versioned
bundle when the build opted in. No TOML change or global `native` extension is
needed. A build without the flag does not bundle the helper; the ordinary
single-window call is unchanged. For portable use, see the
[explicit operator path rules](extensions/native.md#multi-window-observe_regions).

Use `-ToolProfile poe2`, `gw2`, `wow`, `desktop` or `diagnostics` for a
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
`desktop_extensions` list (`wow`, `checked`, `inventory`, `poe2`, `gw2`); the CLI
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
verify the signed EXE/bundle hashes. Reconnect clients and refresh `tools/list`.
Check only tools exposed by the selected profile. For `poe2`, verify that
`tool_help` describes `inspect_many` on both transports and that `play_script`
is absent. With permission, follow the [inventory example](usage.md#inspect-items-in-compact-poe-2)
on one transport from lease acquisition through release. Check that a summary
can be expanded without new input. Test screenshot, guarded input or UAC consent
only where available and explicitly authorized.

For a bundle built with `-IncludeNativeCapture`, verify both executable
signatures and timestamps. Where read-only window capture is authorized,
verify `observe_regions` with two known visible HWND/PID pairs and confirm that
an unavailable target returns a reason without contributing pixels or changing
focus. A transport handshake is not a Windows Graphics Capture test.

After both listeners start, installation requires a new successful run of
`CodexMcpServerWatchdog` for this installation. A stale task result is not a
receipt. The check verifies the protected configuration, processes, build
identity and HTTP MCP discovery, including the full `tool_help` contract for
PoE 2. A failed switch restores the protected snapshot. Verify SSE separately.
The watchdog starts a stopped, verified task only when both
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
