# Windows unlocked-desktop smoke and cleanup runbook

This runbook is for disposable Windows validation only. It must not publish artifacts, switch live clients, expose remote listeners, or use private production profiles.

These are instructions, not a passing Windows test report. The
[live Windows validation plan](windows-validation-plan.md) covers the complete
stdio/profile/ownership matrix, native debugging and acceptance of the opt-in
semantic reads. This shorter smoke uses the `full` profile over Streamable HTTP so its
file and held-key checks are available.

## Preconditions

- Run on a disposable or test Windows desktop session.
- The desktop is unlocked and visible.
- No sensitive windows, credentials, chats, terminals, or personal data are visible.
- Use placeholder/local config only.
- Bind to `127.0.0.1`.
- Put allowed file roots under an operator-controlled physical directory; its
  ancestor path and drive/mount mapping must not be replaceable by an untrusted
  user during the smoke.
- When pre-existing services listen on protected ports, record a sanitized
  identity fingerprint (port, address, owning PID, process start time, and
  executable identity) before the smoke and compare it after cleanup; matching
  listener counts alone are insufficient.
- Do not connect live Claude/Codex profiles; use disposable test client config if needed.

## Smoke sequence

1. Complete W0 in the [validation plan](windows-validation-plan.md): build a
   wheel and install it with the Windows extra into a separate environment.
   Work outside the checkout, with `PYTHONPATH` unset. Retain `$Server` as the
   absolute path to that environment's `winact-mcp.exe`, and record the
   source revision, wheel SHA-256, installed import path and test conditions.
   An editable installation is useful for development, but does not establish
   acceptance of a distributable artifact.

   For the portable candidate instead, extract the exact ZIP under test and
   set `$Server` to its `WinAct.exe`; retain the ZIP and executable
   SHA-256. Keep the entire one-folder bundle together. Run the checks on that
   extracted executable without falling back to an installed Python copy.

   ```powershell
   & $Server --help
   & $Server --version
   & $Server --doctor --config C:\winact-placeholder\config.local.toml --json
   if ($LASTEXITCODE -ne 0) { throw 'Resolve reported prerequisites before smoke' }
   ```

   Doctor checks configuration and installed prerequisites. Its success does
   not prove capture, UIA, input or cleanup works on the desktop.

2. Stop any previous controlling test server, then start this artifact on
   localhost. A `full`, `desktop`, `poe2` or `wow` CLI process reserves the desktop even with
   input disabled; do not bypass a controller-ownership refusal.

   ```powershell
   & $Server --serve --transport streamable-http --tool-profile full --host 127.0.0.1 --port 8767 --config C:\winact-placeholder\config.local.toml
   ```

3. In a disposable MCP client profile, connect to:

   ```text
   http://127.0.0.1:8767/mcp
   ```

4. Verify read-only tools first:

   - `server_info`
   - `screen_info`
   - `active_window`
   - `window_list`

5. Verify guarded file/output behavior with placeholder roots only:

   - `get_file` and `get_files_zip` succeed for regular files under an allowed root;
   - symlink, junction, and parent-swap strict tests pass without skips;
   - oversized or growing files are refused before a binary payload is produced;
   - output succeeds inside configured output roots;
   - output outside configured roots is refused with a policy error;
   - refusal messages do not leak private paths.

6. Verify input cleanup in a harmless target window:

   - acquire a control lease if required;
   - run a minimal coordinate input action against a disposable window and
     independently observe its effect;
   - non-empty `element_name`/`control_type` must return
     `unsupported_selector` without input; semantic clicking is not implemented;
   - call `key_up` for any held key used in the test;
   - call `stop_all_input` at the end of the test and inspect `input_status` for
     zero remaining held keys/buttons; retain any release errors as failures.

7. Optional native sidecar smoke:

   - use an operator-built sidecar executable path in local config;
   - run a bounded probe;
   - verify `screenshot`, `capture_diagnostics`, or `record_region` can use native behavior only when `native` is enabled.

Record a separate result for each artifact and transport. After a fix, rebuild
and repeat the failed case on the new installed wheel or extracted EXE, recording
its new hash. A handshake or a successful delivery receipt is not proof of the
application's final state.

## Cleanup

Always run cleanup even when a previous step fails:

1. Call `stop_all_input`.
2. Release any control lease.
3. Close the disposable test client profile.
4. Stop the server process.
5. Delete generated screenshots, diagnostics bundles, and temporary config from the disposable output directory.
6. Confirm no private screenshots, logs, config files, or client profiles were copied into the repository.
7. Recompute protected-listener identity fingerprints and require exact matches
   with the pre-smoke values.

## Blocked gate format

If the Windows smoke cannot run, record it as blocked, not passed:

```text
Gate: Windows unlocked-desktop smoke
Status: BLOCKED
Date: YYYY-MM-DD
Environment: Windows version/build or "not available"
Reason: <missing Windows host, locked desktop, unavailable disposable client, or other concrete blocker>
Commands run: <commands that were safe to run, or "none">
Evidence collected: <paths to public-safe evidence, or "none">
Cleanup performed: <yes/no and notes>
Next action: <specific unblock action>
```
