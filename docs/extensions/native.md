# Native sidecar extension

The optional `native` extension provides backend behavior for existing capture tools. It does not add a standalone legacy MCP tool name.

## Enablement

```bash
winact-mcp --serve --extension native
```

Runtime sidecar config uses the `[native]` TOML section or `NativeSidecarConfig.from_env()` helper keys.

```toml
[native]
enabled = false
executable = ""
probe_timeout = 1.0
startup_timeout = 2.0
```

## Operator path rules

For the optional `native` extension, the sidecar uses only an operator-supplied
absolute executable path. The path must be non-UNC and resolve to an existing
canonical file before probe or startup. The runtime does not search the current
directory or `PATH`. There is no machine-specific default.

## Multi-window `observe_regions`

The [`targets` mode](../usage.md#checked-operations) uses the helper for
HWND-bound Windows Graphics Capture only. It does not enable the `native`
extension or change the default screenshot backend.

- A [signed desktop installation](../windows-desktop-deployment.md#build-and-install)
  opted in at build time with `-IncludeNativeCapture` uses only its own
  `winact-native.exe` beside `WinAct.exe` in the protected, versioned Program Files
  directory. It needs no `[native]` change and does not fall back to a path in
  `[native]` if that bundled helper is missing or untrusted.
- Outside that installation, including portable use, configure
  `[native] enabled = true` and an explicit absolute, non-UNC `executable`
  path to an existing helper. An adjacent executable alone is not accepted;
  no current-directory or `PATH` lookup is performed.

If no eligible helper is available, the target reports
`window_sidecar_unavailable`. Windows Graphics Capture can reject some visible
windows, including tool windows (`WS_EX_TOOLWINDOW`). If it refuses to create
the capture item for such a target, `wgc_window_item_unavailable` is returned
without pixels. There is no desktop screenshot fallback. The single-foreground-window
`hwnd`/`regions` mode does not require this helper.

## Runtime constraints

- Probe and startup timeouts are positive and at most 30 seconds.
- Stdio frames are length-prefixed and size-bounded.
- Shared-memory capture is Windows-only.
- `screenshot`, `capture_diagnostics`, and `record_region` remain read/diagnostic tools, but file-backed outputs must stay under configured output roots.
- Native availability does not bypass file, diagnostics, process, input, Host, Origin, or destructive-action policy.

## Compatibility status

| Legacy behavior | Status |
| --- | --- |
| `screenshot` native backend | Optional behavior behind `native`; tool name remains `screenshot`. |
| `capture_diagnostics` native backend | Optional behavior behind `native`; tool name remains `capture_diagnostics`. |
| `record_region` native backend | Optional behavior behind `native`; tool name remains `record_region`. |
| Standalone native legacy tool | Explicit exception: no standalone legacy MCP tool name is promised. |
| Operator executable path | Placeholder-only docs; real values stay outside Git. |
| Windows-live validation | Must be run in a disposable unlocked Windows environment before release. |
