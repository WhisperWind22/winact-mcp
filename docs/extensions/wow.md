# WoW extension

The optional `wow` extension exposes `wow_drag_drop` and `play_script` only when the `wow` gate is enabled. `game` is accepted only as a compatibility alias for `wow`; do not use it in primary examples.

## Enablement

```bash
winact-mcp --serve --extension wow
```

This adds WoW tools to `full`. For [compact discovery](../usage.md#compact-profiles)
use `winact-mcp --serve --tool-profile wow` instead. Use `tool_help` with
`{"name":"play_script"}` for advanced settings; for example, pass
`"options":{"tick_ms":50}` alongside `steps`. Installing `.[wow]` does not
enable tools by itself.

## Configuration boundary

The public package does not include private profiles, account state, addon state, character data, screenshots, or machine-local paths. Handlers read public-safe values from runtime context keys such as `wow.output_root`, `wow.output_roots`, `expected_app`, and `expected_window` when supplied by the operator.

Use placeholders in committed examples and keep real values in external private config.

## Policy boundaries

- Tool annotations are advisory only.
- Foreground/app guards, force policy, and control leases protect input actions.
- Use `stop_all_input` for emergency cleanup. The standalone `key_up` tool is available in `full`, not the compact WoW profile.
- `play_script` enforces macro bounds, per-step validation, timeout handling, and release-on-error cleanup.
- `wow_drag_drop` must release held mouse/buttons on failure paths.
- Output files must stay under configured output roots.

## Compatibility status

| Legacy behavior | Status |
| --- | --- |
| `wow_drag_drop` | Stable public name behind the `wow` gate. |
| `play_script` | Stable public name behind the `wow` gate. |
| `game` naming | Alias only; `wow` is canonical. |
| Private profiles | Not migrated. Operators may connect personal workflows through external private config or runtime injection. |
| Windows-live validation | Must be run in a disposable unlocked Windows environment before release. |
