# Live Heating Costs

[![hacs](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://github.com/hacs/integration)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

A Home Assistant custom integration that compares every way a house can be
heated — wood/fuel, resistive electric, and air-source heat pumps — by the
**cost of the heat they actually deliver** (c/kWh), ranks them, and works out
which source(s) should be covering the current demand right now.

> **Status: early development.** Install as a HACS custom repository (below)
> — not yet in the HACS default store. Backed by an extensive pure-engine +
> Home-Assistant-layer test suite.

## Why

A "which heat source is cheapest right now" card sounds simple until a heat
pump is involved: its efficiency (COP) depends on outdoor temperature, on how
hard it's working, and on defrost cycling — none of which a flat number
captures. The naive shortcut (`instant_cop = modeled_capacity / max(power,
floor)`) looks fine until the pump goes idle: power collapses to near zero,
the floor takes over, and COP gets pinned to something like 20–22. That made
one real card claim delivered heat at **~0.24 c/kWh** — cheaper than doing
nothing — while the pump wasn't running at all. That bug is the reason this
integration exists: COP always comes from a manufacturer/measured curve, and
a *measured* COP is only ever blended in proportional to how much of the
sampling window the pump was actually heating. Idle → pure modeled COP.
Running flat-out → pure measured COP. No floor, no artifact.

Everything else follows the same rule: an electric source's cost is `buy
price ÷ COP`, and if either side of that is unknown, the **cost is unknown**
— never silently treated as COP = 1. There is no dashboard trick to hide a
sensor that hasn't caught up yet.

## Features

- **Three source types** — fixed-cost fuel (wood), electric with a fixed COP
  (resistive), and heat pumps modeled by COP(T)/capacity(T) curves.
- **Cost ranking + merit-order allocation** — sources are ranked cheapest
  first and the current heat demand is filled cheapest-first across whichever
  sources can dispatch it, with a demand-weighted blended cost.
- **The idle-cost fix** — modeled COP is the baseline; a measured COP
  (reconciled from metered electricity against the modeled curve) is blended
  in weighted by how much of the sampling window the pump spent actually
  heating, so idle time never fakes a bargain COP.
- **UA learning** — the house's heat-loss coefficient is seeded from a
  reasonable default and refined over time from logged daily outcomes (EWMA,
  quality-gated, with a one-time recorder backfill and a shadow accuracy
  metric).
- **24–48 h cost forecast** per source, from day-ahead electricity prices and
  hourly weather, with an optional beyond-horizon "estimated" extension and
  honest truncation when tomorrow's real prices aren't out yet.
- **Bundled Lovelace card** — a dependency-free vanilla-JS card with a "Now"
  ranking view and a "Forecast" timeline view. See [docs/card.md](docs/card.md).
- **Advisory only** — this integration never calls a `climate`/`switch`
  service. It only computes and reports; actuation (e.g. shedding a heat pump
  above a price threshold) belongs to your own automations.
- **Backs up with Home Assistant** — all runtime state (UA learner, day
  accumulator, wood log, fuel-price overrides) lives in a `Store`, included in
  HA backups.

## Source types

| Type | Config key | Typical use | Cost | Capacity |
|---|---|---|---|---|
| Fixed-cost fuel | `static` | Wood stove, fuel-fired sauna | `price ÷ (energy_density × efficiency)` — fixed, independent of electricity price | Configured kW (0 = contributes heat and feeds UA learning but is never dispatched) |
| Electric, fixed COP | `dynamic_fixed` | Resistive heater (COP 1.0), or any electric source with a known constant COP | `buy_price ÷ COP` | Configured kW |
| Heat pump (COP curve) | `curve` | Air-source heat pump | `buy_price ÷ blended COP` | Modeled `capacity(T)`; 0 below the operating limit |

## Built-in heat-pump presets

Two measured/published COP(T) and capacity(T) tables ship with the
integration (pick "Custom" in the config flow to paste your own instead):

- **Mitsubishi MSZ-FD25VA** — COP table is VTT's (the Finnish state research
  institute) real-operation measurement of this exact unit, a sliding 1 h
  mean *including defrost* (report VTT-S-09606-08). It is not monotone: it
  dips above +10 °C as the unit cycles at mild-weather part load. Operating
  limit −28 °C.
- **Mitsubishi MSZ-RW35VG** — COP table is Eurovent's EN 14825 load-following
  declared points. The −25 °C point is an **estimate** — no published data
  exists that cold for this unit. Operating limit −30 °C.

Both tables interpolate linearly between points and clamp flat beyond the
endpoints; neither is required to be monotone (see [CLAUDE.md](CLAUDE.md) for
why COP curves in general aren't).

## Entities created

One device per heat source (subentry) plus one hub device for whole-house
sensors.

### Per source

| Entity | Platform | Applies to | Unit | Meaning |
|---|---|---|---|---|
| Heat cost | `sensor` | all | c/kWh | Live delivered-heat cost. Unavailable whenever the cost can't be honestly computed. |
| Capacity | `sensor` | all | kW | Current dispatchable capacity (0 for a heat pump below its operating limit, or a fuel source configured with capacity 0 — the card shows these as "not dispatchable"). |
| COP | `sensor` | curve, dynamic_fixed | — | Current (blended) COP. Never a silent fallback to 1.0. |
| Cost forecast | `sensor` | curve, dynamic_fixed | c/kWh | Next slot's projected cost; the `forecast` attribute carries the full 24–48 h series. |
| Heating | `binary_sensor` | curve | — | Uses the current HVAC action and power. Idle, defrost and standby draw keep it off. Without either input the state is unknown. |
| Active | `binary_sensor` | static, if activity detection is enabled | — | On while the wood/fuel source is detected active. |
| Fuel price | `number` | static | €/unit | Editable per-unit fuel price; overrides the configured default and persists across restarts. |

### Hub

| Entity | Platform | Unit | Meaning |
|---|---|---|---|
| Cheapest source | `sensor` | — | State = name of the cheapest dispatchable source. Attributes carry the full ranking, exclusions, demand, coverage and blended cost, plus the entity id of each ranked/excluded source's own sensor (for the card's more-info links) — this is the card's main data source. |
| Heating demand | `sensor` | kW | Current house heat demand (internal UA model or an external entity). |
| Heat-loss coefficient | `sensor` | W/°C | Effective UA (seed blended with learned). Attributes show seed, learned value, sample count and rolling MAE. |
| Cost forecast | `sensor` | — | State = ISO timestamp of the last forecast rebuild; the `slots` attribute carries the combined per-source forecast. |
| Demand covered | `binary_sensor` | — | On when merit-order allocation fully covers the current demand. |

## UA learning

House heat demand is modeled as `E ≈ UA × degree_hours`, where `degree_hours`
is a proper time integral of `max(base_temp − outdoor_temp, 0)` and `UA`
(kW/°C) is the house's heat-loss coefficient.

- **Seed**: `UA` starts at a configured prior — the default, **140 W/°C**,
  reproduces the legacy hand-tuned heating-demand constant it replaces.
- **Learning**: once a day (at local midnight — or, if HA was down across
  it, as soon as it's back), the day's estimated delivered heat
  (Σ heat-pump `energy × COP` + resistive kWh + logged/estimated wood) and
  degree-hours are folded into an EWMA of the `delivered_kwh / degree_hours`
  ratio — α 0.15 for live days, a slower α 0.05 for backfilled ones, so bulk
  history can't dominate live learning. The learned value is clamped to
  0.3–3.0× the seed so one bad day can't run away with the model, and blends
  in linearly over the first 14 quality samples (`effective_ua` is a
  seed/learned mix until then).
- **Quality gates**: a day only teaches the model if it had a meaningful
  heating load (≥ 24 degree-hours) and its delivered heat was plausible
  (0.5–200 kWh) — guards against meter resets or a burn night nobody logged
  producing a wild ratio — and its outdoor temperature was known for at
  least 90 % of the day (heat keeps counting through a sensor outage while
  degree-hours stall). Energy spent while HA itself was down is never
  credited across long sampling gaps. Metered sources also need 90% heat
  coverage. With a thermal profile, this applies to every source. The UA
  sensor shows `last_quality_date`, sources with no heat observations today
  (`unobserved_heat_sources_today`), and the most recent day's
  `quality_reasons` and `incomplete_sources` in `last_row`. Days recorded by
  older versions may lack rejection details.
- **Idle heat sources** can count as zero on days with reliable evidence
  of non-use. Configure this per unmetered source in the hub. The heat-loss
  sensor shows today's checks and the previous day's evidence. An administrator
  can preview and recover selected rejected days from hourly history.
  See [setup, safeguards and recovery](docs/demand-model.md#idle-heat-sources).
- **Backfill**: on first setup (only once — a reload never double-imports),
  up to `backfill_days` (default 60) of recorder history for metered sources
  is replayed through the same learner, so the model doesn't start cold.
- Only new live days that pass the quality checks update the rolling mean
  absolute error in kWh. A partial heat total would distort the comparison.
- **Fuel use** can be recorded through a delivered-heat meter, the source's
  activity entity or `log_wood`. When idle monitoring is configured for a fuel
  source, a burn excludes that day and the following cooling day from learning.
  An idle check never estimates how much heat a burn supplied.

## Forecast

Each electric source gets a 24–48 h projection of its own delivered-heat
cost, plus a combined hub view:

- **Day-ahead prices**: 15-minute slots parsed from the configured day-ahead
  price entity (Nord Pool, ENTSO-e, or a compatible template — auto-detected
  format). When a market day starts after local midnight, the previous
  day's array can supply the first slots. Today's data wins on overlap.
- **Weather-driven COP**: hourly forecast temperatures (from the configured
  weather entity, cached 30 min) are linearly interpolated to each slot's
  midpoint and run through the same COP(T)/capacity(T) curve as the live
  reading. A heat-pump slot beyond the weather forecast's own horizon is
  **skipped outright** rather than extrapolated — there's nothing honest to
  say about it. A fixed-COP source has no such limit and is priced for every
  slot.
- **Estimated extension**: an optional beyond-horizon "forecast price" entity
  extends the series past the real day-ahead data (which usually only covers
  today + tomorrow); those slots are tagged `estimated: true` throughout, and
  a `has_tomorrow` attribute tells you honestly whether the real horizon
  actually reaches past ~12 h — no pretending an estimated slot is real data.
- The combined forecast keeps each price interval. A weather outage can
  leave a slot with no pump price, flagged `partial: true`. A known operating
  limit rules the pump out for that slot without making the forecast partial.

## The `log_wood` service

Manually log delivered wood heat for a static (fuel) source — as a direct
kWh figure, or as a fuel-unit count converted via that source's configured
energy density and efficiency. Feeds the same day accumulator (and therefore
the UA learner) as automatic activity detection.

```yaml
service: live_heating_costs.log_wood
data:
  energy_kwh: 12.5
  source: "Wood stove" # optional; title or subentry ID, defaults to the first static source
```

or, by fuel quantity:

```yaml
service: live_heating_costs.log_wood
data:
  units: 0.05 # e.g. 0.05 m³ of stacked wood
```

Specify exactly one of `energy_kwh` or `units` with a finite positive value.
When several hubs have fuel sources, provide the source title or subentry ID.
Use an ID for duplicate titles. A source with a delivered-heat meter rejects
manual additions. Automatic events require a real off-to-on transition, so
reconnecting a sensor while a fire is burning does not add another burn.

## Card

A bundled, dependency-free Lovelace card (`custom:live-heating-costs-card`)
with a ranked "Now" view and an SVG "Forecast" timeline, both auto-discovering
the integration's sensors:

```yaml
type: custom:live-heating-costs-card
```

The header is one row — title, demand pill, blended `mix X c/kWh`, and the
Now/Forecast toggle — and the ranked sources sit in a responsive grid (two
columns on a wide card, one on a narrow one). Every row, excluded source and
legend chip is clickable through to that source's own more-info dialog. The
Forecast view is pixel-true (sized via `ResizeObserver`, not stretched),
marks "now" and the estimated-data boundary on the timeline, and now also
plots static sources (wood, sauna) as flat cost lines so a cheap fuel source
can show up as cheapest right alongside the heat pumps.

![Now view screenshot placeholder](docs/images/card-now.png)
![Forecast view screenshot placeholder](docs/images/card-forecast.png)

See [docs/card.md](docs/card.md) for the full view breakdown, configuration
options, and the exact attribute contract it's written against.

## Installation

### HACS (custom repository)

1. HACS → ⋮ → *Custom repositories* → add
   `https://github.com/machadolucas/live-heating-costs`, category
   **Integration**.
2. Install **Live Heating Costs**, then restart Home Assistant.
3. *Settings → Devices & Services → Add Integration → Live Heating Costs.*

### Manual

Copy `custom_components/live_heating_costs` into your Home Assistant
`config/custom_components/` directory and restart.

## Configuration

1. **Add the hub**: your live all-in buy-price sensor (EUR/kWh) and an
   outdoor-temperature sensor are required; a day-ahead price sensor, a
   beyond-horizon forecast-price sensor, and a weather entity are optional
   (they unlock the forecast). Then pick the heat-demand mode — *estimate
   from outdoor temperature* (the internal UA model, default) or *measure
   from an existing sensor* — and, for the internal model, the balance-point
   temperature (default 17 °C), UA seed (default 140 W/°C), whether UA
   learning is on (default yes), and how many days of recorder history to
   backfill (default 60).
2. **Add heat sources**, one at a time, from the integration's page:
   - *Fixed-cost fuel*: fuel unit (m³/kg/kWh), price per unit, energy density
     (defaults assume birch: 1700 kWh/m³ stacked, 1000 kWh/m³ loose/thrown, 4.1 kWh/kg), combustion
     efficiency, capacity, and optional activity detection — *duration* mode
     integrates an assumed output while a switch/binary_sensor/input_boolean
     is on, *event* mode credits a fixed kWh per debounced off→on transition
     (useful for a sauna heated in discrete sessions).
   - *Electric, fixed COP*: COP (1.0 for pure resistive), capacity, and an
     optional energy counter to feed the UA learner.
   - *Heat pump (COP curve)*: first the live sensors (power, cumulative
     energy, optional climate entity for `hvac_action` gating, optional
     pump-reported or per-source-override temperature, standby watts, COP
     blend window), then the COP(T)/capacity(T) tables — pick a built-in
     preset, or "Custom" and paste `temp:value` pairs (e.g.
     `-30:1.35, -25:1.6, 7:4.2`) or a JSON list of `[temp, value]` pairs.

## FAQ / notes

- **Why is a source's cost "unknown" instead of some number?** Three
  reasons, surfaced as `unavailable_reason`: `below_operating_limit` (a heat
  pump too cold to run), `price_unavailable` (the buy-price sensor is
  down), or `temp_unavailable` (no outdoor temperature to evaluate a curve
  source). An unknown COP or price always propagates to an unknown cost —
  there is **no** fallback to COP = 1, ever.
- **c/kWh vs EUR/kWh**: every entity displays cost in **c/kWh**. Internally,
  the whole engine works in **EUR/kWh**; the single ×100 conversion happens
  once, in the sensor platform. Price entities in c/kWh, snt/kWh or EUR/MWh
  (by their `unit_of_measurement`) are scaled on input; so are meters in
  Wh/MWh or kW and temperatures in °F/K.
- **Does this control anything?** No. It's advisory-only — it computes costs,
  rankings and a forecast, and that's the whole surface. Pair it with your
  own price-triggered automations if you want actuation.

## Integration icon

Home Assistant 2026.3 and newer use the bundled icon in
[`custom_components/live_heating_costs/brand/`](custom_components/live_heating_costs/brand/).
The package contains 256 px and 512 px PNGs; the high-resolution original is
[`brands/icon-master.png`](brands/icon-master.png). Existing files under
`brands/` are retained as legacy artwork. This cosmetic update leaves the
integration's minimum Home Assistant version unchanged.

## Development

The `uv.lock` environment is for development and tests only: Python is pinned to
3.14.10, and Home Assistant 2026.11.1 is selected by an explicit uv override because
pytest-homeassistant-custom-component 0.13.375 declares HA 2026.10.4. The integration's
HACS runtime minimum in `hacs.json` is unchanged. Root conftest loads Home Assistant and
the plugin only when both are installed; otherwise pure tests remain runnable with
pytest alone. The compatibility shim for the plugin's removed logger helper raises if
called.

```bash
uv sync --locked
uv run pytest
node --test tests/test_card.mjs
uv run ruff check . && uv run ruff format --check .
```

The pure modules (`curves`, `cost_engine`, `blend`, `demand`, `ua_learner`,
`forecast`, `price_source`, `models`, `calibration`, `telemetry`, and `thermal`)
have no Home Assistant imports. Their tests load them from the integration source
under a private namespace package, so Python does not execute the HA-only
`custom_components.live_heating_costs.__init__` first. Relative imports between
these source modules still resolve normally. HA tests under `tests/ha/` continue
to import the integration by its real domain and need
`pytest-homeassistant-custom-component` in the exact HA 2026.11.1 / Python
3.14.10 development environment; the HACS runtime minimum remains in
`hacs.json`.

See [CLAUDE.md](CLAUDE.md) and [docs/architecture.md](docs/architecture.md)
for architecture and design notes.

## License

MIT © Lucas Machado

### Whole-house demand and Parmair shadow estimates

Optional [shadow-model configuration](docs/demand-model.md) adds a separate
21 °C comfort target, air/fabric temperature prediction, individual energy-meter
checks, total/continuing/remaining heat estimates, and manufacturer-based Parmair
120 ventilation estimates. Airflows remain unavailable until installation
calibration is defensible; measured bounds and reasons are published instead.
Legacy demand stays active by default. Promotion requires at least four weeks
of distributed validation, 15% better temperature MAE against both baselines,
energy consistency, and explicit calibration. All outputs remain advisory.
