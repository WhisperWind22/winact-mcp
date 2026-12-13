# Security Policy

## Supported versions

This project is pre-alpha. Security fixes target the current `0.1.x` line.

## Reporting a vulnerability

Use the repository's private vulnerability reporting channel when enabled, or
the maintainer's published private contact. If neither is available, open an
issue requesting a private reporting channel without including exploit details.
Do not include secrets, tokens, credentials, private paths, screenshots with
sensitive data, or local account details in public reports.

## Threat boundary

`winact-mcp` is a local automation server for an unlocked Windows desktop. Treat every input, clipboard, filesystem, process, and window-control capability as local operator authority. The default supported network boundary is localhost only.

Non-loopback HTTP binding is unsupported in `0.1.1`. The runtime fails closed because no authentication plus TLS boundary is wired. Do not expose the server through LAN, tunnel, proxy, or remote bridge unless a later release documents and implements that boundary.

## Transport guards

- Stdio is available for a local client that owns the server process and protocol pipes; logs use stderr.
- Streamable HTTP `/mcp` remains the default network transport.
- SSE `/sse` is compatibility-only.
- The default bind is `127.0.0.1:8767`.
- Protected HTTP routes validate `Host` before dispatch.
- Supplied `Origin` headers must exactly match configured localhost origins.
- Missing `Origin` is allowed for native/non-browser MCP clients only after Host validation passes.
- Schemes, userinfo, paths, queries, fragments, duplicate/comma hosts or origins, malformed ports, and whitespace/control forms are rejected.

The optional semantic UIA read tools require both `--transport stdio` and
`--tool-profile observe` with `--extension semantic`. HTTP, SSE, dual serving
and other profiles reject that combination. This restriction does not prevent
the connected client or its model provider from receiving observed UI content.

## Runtime policy

Tool annotations are advisory metadata only. Authorization comes from runtime policy, extension gates, explicit allow roots, control leases, foreground guards, and destructive policy checks.

Default-deny surfaces include:

- file reads and zip bundles without allowed roots;
- screenshot, diagnostics, and template outputs outside configured output roots;
- process launch unless explicitly allowed and forced where required;
- destructive window actions unless policy permits them;
- input actions unless input is enabled and policy/lease/foreground checks pass;
- optional extensions unless explicitly enabled.

Safety-release operations such as `key_up` and `stop_all_input` must remain available for cleanup paths and should not be blocked by target mismatch.

## Native sidecar

The native sidecar is disabled by default. Enabling it requires an explicit absolute executable path. The runtime resolves that path to an existing non-UNC file and does not search the current directory or `PATH`. Probe/startup are time-bounded and public status must not expose the full configured path.

## Sensitive data handling

Committed files must not contain real credentials, private hostnames, local account names, personal paths, screenshots, logs, runtime state, or private connector/client configuration. Use placeholders in docs and examples. Put real values in environment variables or an external config file outside the repository.

Before sharing a source snapshot, run the snapshot release gates to inspect the
current files and package artifacts. Copying those files into a new repository
does not require examining the old repository's history. This check is bounded
to the selected files and artifacts; it is not a claim that previously published
history or every local file has been audited.
