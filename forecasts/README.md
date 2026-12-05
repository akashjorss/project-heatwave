# Timestral forecasts (final pack)

Generated 5 Dec 2026 with Timestral-209M. One forecast per day, issued at 00:00 UTC, from
10 June to 24 July 2026 (45 cycles per series). Plant: Saint-Laurent (Loire).
Every pack passed a perturbation test: changing all values that were not yet known at the
issue time leaves the forecasts identical.

## Files to hand over

| File | For | Content |
|---|---|---|
| `forecast_steps_saint_laurent.json` | Mistral agents and `heatwave/physics.py` | 45 cycles, 47 hourly steps each, in the `forecast_steps` shape of `heatwave/tools.py` (temp, flow, demand, price quantiles, air temperature) |
| `dashboard_forecasts_v2.json` | Dashboard (`twin/`) | Same shape as `twin/data/forecasts.json`: 22 cycles at 06:00 UTC, 14 June to 5 July, plus `day_ahead_price_eur_mwh` |

Source packs (one per series, with q10, q25, q50, q75, q90, the measured values, the baseline
and the inputs used): `river_temp_c.json`, `flow_m3s.json`, `demand_mw.json`,
`price_eur_mwh_v2.json`. `price_eur_mwh.json` is the earlier price version without inputs.

## Scores over the 45 cycles

| Series | Input known in advance | Timestral | Baseline |
|---|---|---|---|
| Loire temperature, daily mean, day 1 / 3 / 7 | Published air forecast | 0.28 / 0.68 / 1.02 C | 0.63 / 1.60 / 3.03 C (last 24 h) |
| Loire flow, day 1 / 3 / 7 | Published rain forecast | 1.2 / 2.1 / 3.5 m3/s | 1.6 / 4.1 / 7.2 m3/s (last value) |
| National demand, day 1 / day 2 | Temperature forecast | 623 / 1165 MW | 2999 / 3029 MW (week earlier) |
| National demand, hours where RTE's forecast was published in time | | 634 MW | 668 MW (RTE) |
| Day-ahead price, D+1 / D+2 | Temperature, sunshine, announced nuclear capacity | 15.4 / 21.4 EUR/MWh | 22.9 / 34.3 EUR/MWh (same hour on day D) |

80% band coverage: river 0.75 to 0.93, flow 0.80 to 0.93, demand 0.87 and 0.82, price 0.80.

## Limits

- Price misses heatwave spikes: for 24 June 2026 the forecast peaks at 163 EUR/MWh against
  313 actual. Do not use it as a reliable cost on heatwave days.
- Demand ties RTE's own day-ahead forecast; it does not beat it. Hours 25 to 48 reuse the
  day-1 temperature forecast.
- River: station 04051850 is about 7 km downstream of the plant, so its readings already
  include the plant's heating.
- River day-1 band is slightly narrow (covers 75%).
- Flow is daily; the handoff files repeat each daily value over its 24 hours.
- In `forecast_steps_saint_laurent.json`, `price_is_published = true` marks hours whose price
  was already published at the issue time; the three price quantiles are then equal.
- Demand: the temperature input is the forecast made 24 hours before each hour. For the last
  hours of day 1 it was not checked that this forecast was published before 00:00 UTC.
- Flow assumes yesterday's daily value is already known at 00:00 UTC.
- The scores cover 10 June to 24 July 2026. Earlier test figures (for example 747 MW for
  demand) were measured on other days of the same summer.
- `minimal_river_temp_2026-06-22.json` and `minimal_price_2026-06-22.json` are single-cycle
  examples in a simpler layout, not part of the pack.

## Regenerate

From the repo root, with the project environment:

- `.venv/bin/python forecasts/make_river_flow.py` (river and flow)
- `.venv/bin/python forecasts/make_demand_price.py` (demand, and price without inputs)
- `.venv/bin/python forecasts/make_price_v2.py` (price with inputs)
- `python3 forecasts/build_handoff.py` (the two handoff files; no model run)

The three `make_*` scripts read the read-only ClickHouse login from `.env` and load the model
from `~/.cache/timestral/Timestral-209M`. The final runs were computed on the Mac mini through
each script's remote option; a full local run was not repeated afterwards.
