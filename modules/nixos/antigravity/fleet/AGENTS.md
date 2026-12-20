# Fleet Operations Routing (`phoenix86`)

- For live inspection, troubleshooting, service/container restarts (`dispatcharr`), hardware/telemetry/WD Elements/pstore checks, Nintendo Switch controller/metadata actions, or **Home Assistant** queries/control/editing on **`phoenix86`**, delegate to the **`phoenix86-ops`** subagent via `invoke_subagent`.
- Do not call `ha-phoenix86` or `fleet` MCP tools directly from the main agent when delegating to `phoenix86-ops` keeps context cleaner; handle declarative `nixos-config` edits in the main agent after reviewing `phoenix86-ops`'s findings.
- Only `phoenix86` is currently enrolled in `fleet-ops`. Do not attempt to dispatch `box-office`, `antoinette`, or Oracle hosts through `fleet`.
