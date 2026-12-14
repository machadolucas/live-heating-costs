# Changelog

## 0.7.0 — 2026-12-14

- Allow daily heat-loss learning when configured evidence shows that unmetered fuel or electric heaters stayed idle. Check temperature, activity, heartbeat, meter readings, coverage and cooling days.
- Explain accepted and skipped days on the heat-loss sensor and in diagnostics. Preserve the day's evidence across restarts.
- Add an administrator action to preview and recover selected rejected days from hourly statistics. Applying requires the same selection and a matching preview. Repeating an accepted selection adds no samples.
- Keep automatic first-run backfill, shadow validation and device control separate. This release adds no thermostat or switch commands.

Restart Home Assistant after upgrading. Existing installations retain their settings and history. Idle monitoring is optional. See the [demand model guide](docs/demand-model.md#idle-heat-sources).

## 0.6.0 — 2026-12-14

- Keep early local price slots across market-day boundaries. Mark missing weather projections as partial and show real gaps in the chart.
- Use current power and HVAC action for heating indicators. Account for standby and defrost once when estimating delivered heat.
- Prevent duplicate fuel events on reconnect, handle midnight correctly and reject ambiguous manual entries.
- Check meter coverage, shared meters and combined branch limits. Prefer independent heat readings and expose the last accepted learning date and reasons for rejected days.
- Reuse unchanged calibration records, move storage work off the Home Assistant event loop and avoid redundant refreshes from high-frequency readings.
- Keep source names visible on narrow cards, preserve keyboard focus and update forecast readouts without redrawing the plot.

Existing entity IDs, stored learning history and advisory-only operation are preserved. No configuration migration is required. After installing, restart Home Assistant and reload any open dashboards to pick up the card.

## 0.5.1 — 2026-11-11

- Add a redesigned integration icon with bundled 256 px and 512 px PNGs for
  Home Assistant 2026.3 and newer, plus the high-resolution source artwork.
- Retain legacy artwork and document the local branding locations.
- Enable the HACS brands check now that the integration bundles its icon.
- Keep the existing Home Assistant minimum and runtime behavior unchanged.
