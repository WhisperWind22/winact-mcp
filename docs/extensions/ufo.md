# UFO extension

The optional `ufo` extension exposes `ufo_run` only when the `ufo` gate is enabled.

## Enablement

```bash
winact-mcp --serve --extension ufo
```

Installing `.[ufo]` does not enable tools by itself.

## Adapter requirement

`ufo_run` requires an operator-supplied adapter or factory injected at runtime. The public package must not embed private hosts, accounts, ports, tokens, deployment paths, SSH aliases, proxy values, or workflow state.

## Policy boundaries

- Tool annotations are advisory only.
- Remote/runtime access requires explicit operator configuration.
- No default host, account, port, path, token, or secret may be bundled.
- Inputs, process launch, and file output remain policy-gated.
- Adapter stdout/stderr and errors are redacted and size-bounded.
- Timeouts are bounded.

## Compatibility status

| Legacy behavior | Status |
| --- | --- |
| `ufo_run` | Stable public name behind the `ufo` gate. |
| Embedded private remote defaults | Not migrated. Adapter injection is required. |
| Personal workflow config | External private config or runtime injection only. |
| Windows-live validation | Must be run in a disposable unlocked Windows environment before release. |
