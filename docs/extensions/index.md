# Optional extensions

Installing an extra makes dependencies available but does not enable tools.
Use `--extension` in `full` mode or select a [compact game profile](../usage.md#compact-profiles)
to enable just that game's tools and dependencies.

| Extension | Enable name | Compatibility alias | Public names | Default exposure | Status |
| --- | --- | --- | --- | --- | --- |
| Checked | `checked` | none | `observe`, `act_checked`, `scroll_checked`, `keypress_checked`, `type_text_checked`, `drag_checked`, `action_sequence`, `observe_regions`, `hover_scan`, `pan_checked`, `operation_status`, `operation_history`, `operation_cancel`, `operation_results` | opt-in in `full`; included in `poe2` | General window actions, no inventory tools. |
| Grid inventory | `inventory` | none | `move_verified`, `plan_inventory`, `grid_scan` | opt-in in `full`; included in `poe2` | Includes `checked`; no game-specific text parsing. |
| Path of Exile 2 | `poe2` | none | `inspect_item`, `inspect_many`, `compare_items`, `compare_loadouts` | opt-in in `full`; included in `poe2` | Includes `inventory`, not `wow`. See [item inspection](../usage.md#inspect-items-in-compact-poe-2). |
| WoW | `wow` | `game` maps to `wow` only | `wow_drag_drop`, `play_script` | hidden until `wow` is enabled | Stable names behind the `wow` gate; private profiles and account state are not migrated. |
| UFO | `ufo` | none | `ufo_run` | hidden until `ufo` is enabled | Stable name behind the `ufo` gate; injected adapter required. |
| Native sidecar | `native` | none | no standalone tool name | optional backend behavior | Augments `screenshot`, `capture_diagnostics`, and `record_region`; does not add a separate legacy MCP tool name. |
| Semantic reads | `semantic` | none | `ui_snapshot`, `ui_find`, `ui_read` | hidden until enabled with stdio and observe profile | Native COM adapter in a supervised process; experimental read-only interface with live Windows acceptance still outstanding. |

## Enablement

```bash
winact-mcp --serve --extension wow
winact-mcp --serve --extension ufo
winact-mcp --serve --extension native
winact-mcp --serve --transport stdio --tool-profile observe --extension semantic
```

Runtime TOML configures backend/policy values. CLI `--extension` selects full-mode extensions; `--tool-profile poe2` or `--tool-profile wow` selects one game with compact discovery. Keep real extension config in an external private TOML path or injected runtime context.

Semantic reads cannot be enabled in full/desktop profiles, HTTP/SSE or dual
serving. They add three tools to the ten-tool observe profile, without input
or batch. Values are retrieved only when requested; returned UI content remains
visible to the MCP client.

## Public-safe configuration

Use placeholders in committed examples. Real hosts, accounts, ports, tokens, executable paths, output roots, and profile details belong outside Git.

See:

- [WoW extension](wow.md)
- [UFO extension](ufo.md)
- [Native sidecar extension](native.md)
- [Semantic UIA contract](../semantic-uia-contract.md)
- [Configuration reference](../configuration.md)
