# Elevated input and UAC

The maintained implementation lives in this repository's
`src/winact_mcp/` package. Change and test that package when fixing desktop
automation. A running legacy monolith or a separately installed executable is
not evidence that this package contains or executes the same changes.

`server_info` identifies the repository, package implementation and SHA-256 of
the actual packaged Python source files. Compare that digest with the checkout
before attributing a source-based deployment to it. A frozen build without source
files reports `source_sha256=unavailable`; validate its signed bundle manifest
instead. Neither a repository URL nor a version string proves a deployment.

## Normal input

Run the normal interactive desktop process with the Task Scheduler `Highest`
run level when controlling elevated applications. Input preflight checks its
token, session, active input desktop and foreground process integrity before
observation and each delivery/retry. Unknown state, secure desktops and higher
integrity targets fail closed. Key release and held-input cleanup remain available.

## Consent tools

`uac_inspect` and `uac_respond` are additive tools, separate from the historical
52-row migration matrix. Ordinary full-profile exposure has 51 tools, including
the two disabled/guarded consent tools, or 54 with the non-semantic extensions.
The separate semantic observe profile does not expose consent tools.

Opt in through an external private configuration:

```toml
[security]
enable_uac_broker = true
destructive_policy = "require_force"
```

Consent also requires a separately provisioned, signed frozen executable and the
fixed `CodexMcpUacBroker` SYSTEM scheduled task invoking that executable with only
`--uac-dispatch`. Provision the `WinAct/uac-ipc` directory beneath ProgramData
with protected Administrators/SYSTEM access, protect its parent against replacement,
and preserve a non-writable signed install directory. The repository-owned
[desktop installer](windows-desktop-deployment.md) provisions this boundary;
enabling the config flag alone does not provision the broker.

Inspect the prompt first. Respond with the returned expiring, single-use
`prompt_id`, `decision="approve"` or `"deny"`, and `force=true`, only within the
user's authorized operation. A timeout can follow a successful response: never
blindly retry. Only supported Yes/No consent is accepted; credential entry,
lock screens, arbitrary commands and raw secure-desktop input are refused.
Keep Windows UAC registry policies unchanged.

## Maintenance invariants

Privileged command-line dispatch must run before runtime, configuration, GUI and
network initialization. SYSTEM must never start the normal MCP listener. Use the
packaged generated COM interfaces rather than machine-local generated modules.
Portable mocked tests cover refusal, expiry, replay, dispatch and cleanup; a
Windows signed-build test is still required after changing Win32 or COM adapters.

Separately installed legacy runtimes and this package are distinct. Keep their
live validation separate from this package's portable checks.


## Live validation boundaries

Validate denial and approval of an actual secure-desktop Yes/No prompt on the
exact signed build being distributed. Historical checks of a different artifact
do not establish current acceptance. Launch consent tests from a measured
limited-token interactive process: an already
elevated launcher may create no prompt. Require an administrator-token child
receipt after approval and absence of that receipt after denial; a successful
uac_respond response alone does not prove elevated execution.

The current broker requires the requesting session to match the active console
session. A distinct RDP session fails that session gate. Report the measured WTS
client protocol and actual fixture delivery when assessing RDP; console consent
success and an enabled RDP service do not establish RDP acceptance.
