# Data exploration: what to use, what to avoid

Status: 5 Dec 2026, 14:00 Paris. All numbers come from queries on the `project_heatwave`
ClickHouse database and from Timestral-209M runs on summer 2026. France only.

How far each result was checked:
- River temperature and day-1 demand were re-run by an independent script. The independent
  river pipeline passed a leak test (future values shifted by +10 C, forecast unchanged).
- Price, flow, the extra weather inputs, context length and the RTE input are single runs.

## 1. Where the data is

Everything from the public APIs is in one table, `source_records`:
`source` (dataset name), `series_key` (location or zone), `observed_at` (UTC), `issued_at`,
`payload` (JSON string with the values), `ingested_at`. Three more tables hold full archives:
`edf_remit_archive_full`, `rte_national_archive_full`, `rte_regional_archive_full`.
The 67 `chronos_*` benchmark tables (656 GiB, no French series) were dropped.

Rules for every query:
- Put `FINAL` after the table name (duplicate rows exist).
- Read numbers with `JSONExtract(payload, 'field', 'Nullable(Float64)')`.
  `JSONExtractFloat` turns missing values into 0.
- In `eco2mix-national-tr` and `eco2mix-regional-tr`, several snapshot rows exist per
  timestamp and `FINAL` does not merge them: keep the newest with `argMax(value, ingested_at)`.
- All times are UTC.

## 2. Series for Timestral

| # | Target | Source and field | Known-future input | Horizon | Result (summer 2026) |
|---|---|---|---|---|---|
| 1 | Loire temperature near Saint-Laurent, hourly | `hubeau_river_temperature`, station `04051850`, field `resultat` | Air temperature forecast as published (`open_meteo_archived`, `edf_st_laurent_des_eaux_b`, `temperature_2m`) | 7 days | Daily-mean error 0.28 / 0.66 / 1.13 C at day 1 / 3 / 7 on 50 issue times. Persistence: 0.70 / 1.70 / 2.62. Without the air forecast: 0.42 / 1.41 / 2.18. The leak-tested re-run on 12 issue times gave 0.25 / 0.71 / 1.04 |
| 2 | National demand, hourly | `energy_charts_public_power`, `FR`, field `Load` | Mean of `temperature_2m_previous_day1` over paris, lyon, toulouse, bordeaux, orleans, golfech (`open_meteo_previous_runs`) | Day 1 | Error 747 MW (855 without temperature). RTE's own forecast: 771. Same hour last week: 2368 |
| 3 | Day-ahead price, hourly | `energy_charts_price`, `FR`, field `price` | None | D+1 and D+2 | Error 20.5 and 26.2 EUR/MWh. Best naive: 25.9 and 35.3 |
| 4 (optional) | Loire flow at Orleans, daily | `hubeau_river_flow`, station `K435001010`, field `resultat_obs_elab` / 1000 | Precipitation forecast as published at Dampierre and Belleville | 7 days | With precipitation: 0.9 / 2.5 / 3.8 m3/s at day 1 / 3 / 7. Persistence: 1.0 / 3.5 / 5.8. Without precipitation it only ties persistence |

Settings that were tested: one forecast per day at 00 UTC, context strictly before the issue
time, model Timestral-209M on CPU (about 1 to 5 s per forecast).
- River: context 8192 h. A context of 2048 h is about as good. 720 h is worse at day 7
  during the heatwave. Shorter contexts were not tested.
- Demand and price: context 4096 h.

Optional extra inputs for the river forecast: adding shortwave radiation, humidity and wind
from the same weather run gave a small gain at day 3 and day 7 (0.66 and 1.06 C against
0.77 and 1.18 C on 20 issue times). River flow as an input adds nothing.

Limits of these results:
- River: the 50-issue-time figures come from a first pipeline that included the reading at
  the issue hour itself (a one-hour slip). The leak-tested re-run matched it within 0.04 C on
  the shared issue times.
- Demand: Timestral ties RTE on day 1 and is worse on the daily peak. Do not claim it beats RTE.
  No published weather forecast for day 2 is loaded, so day 2 is much worse (about 1200 MW).
  Feeding RTE's forecast into Timestral gave no gain.
- Price: it misses the heatwave spikes, and its 80% band is too narrow (covers about 74%).
- River: in the 18 to 27 June heat window the air forecast helps from day 3 on, not at day 1.
  Without the air forecast the 80% band covers only about 60% at day 4 to 6 in that window.
- Flow test assumes yesterday's daily flow is known at 00 UTC, and uses validated data.

## 3. Weather: how to get the forecast as it was known

`open_meteo_archived` holds ECMWF runs. `issued_at` is when the model run started; it is
published about 6 hours later. For an issue time t0, use only runs with
`issued_at <= t0 - 6 hours`, and per valid hour take the newest such run with a value:

```sql
WITH toDateTime64('2026-06-24 00:00:00', 3, 'UTC') AS t0
SELECT observed_at AS t,
       argMaxIf(JSONExtract(payload, 'temperature_2m', 'Nullable(Float64)'), issued_at,
                JSONExtract(payload, 'temperature_2m', 'Nullable(Float64)') IS NOT NULL) AS air_temp_fc_c
FROM project_heatwave.source_records FINAL
WHERE source = 'open_meteo_archived'
  AND series_key = 'edf_st_laurent_des_eaux_b'
  AND issued_at <= t0 - INTERVAL 6 HOUR
  AND observed_at >= t0 AND observed_at < t0 + INTERVAL 168 HOUR
GROUP BY t ORDER BY t
```

- 7-day runs (240 h) exist only for Saint-Laurent, Dampierre and Belleville, 1 May to
  30 Sep 2026. The city points have 48 h runs for June to August 2026 only.
- The 23 June 2026 00Z run is empty; the query above falls back to the previous run.
- `open_meteo_previous_runs` (24 French locations, 2022 to today): only
  `temperature_2m_previous_day1` is a real forecast, made 24 hours ahead. The plain fields
  (`temperature_2m`, `shortwave_radiation`, `precipitation`, ...) are near-observations and
  must not be used after the issue time.
- `wind_speed_10m` is in km/h.

## 4. What the data says about the plants

- Saint-Laurent has no heat or environment outage notice in any year (2015 to Dec 2026).
  Through 22 to 28 June 2026 both units ran, with tests and dips of 0.5 to 2 hours.
- Its rule (EDF open data) only limits how much the plant heats the Loire: at most 1 C as a
  daily mean (under 1.5 C when flow is under 100 m3/s and upstream water is under 15 C).
  There is no downstream temperature cap. The other Loire plants have the same rule.
- Station `04051850` is about 7 km downstream of the plant. No upstream Loire temperature
  station has 2026 data, so the heating cannot be measured from public data.
- The 33.3 C reading on 24 June 2026 matches Hub'Eau's API hour by hour, with 41.9 C air and
  34 m3/s flow. Hub'Eau marks it "not validated", and it is 5 C above any 2022 to 2025 summer.
- June to August 2026: 23 units at 9 plants published notices with "Causes externes liées à
  l'environnement" (Golfech from 22 June, then Bugey, Nogent, Saint-Alban, Blayais, Chooz,
  Tricastin, Cattenom, Gravelines). The label is generic. None of these plants has main-river
  temperature for summer 2026 in Hub'Eau (873 stations checked).
- Where river temperature and real environment notices both exist:
  Tricastin, summer 2025 (station `06121500`, 29 km downstream, all 92 days; notices on
  Tricastin 4 from 10 Aug 2025 and Tricastin 1 from 15 Aug 2025), and Golfech, summers 2022
  and 2023 (stations `05152000` and `05154250`, upstream). For those years only 1-day-ahead
  weather forecasts are loaded.
- Heatwave of 22 to 27 June 2026 in the grid data: demand peaks of 58 to 60 GW, price up to
  313 EUR/MWh on 24 June, national nuclear output down about 5 GW, Occitanie (Golfech) at zero.
  Centre-Val de Loire, Saint-Laurent's region, shows no cut.

## 5. Sources: keep or not

| Source | Verdict | Note |
|---|---|---|
| `hubeau_river_temperature` | Keep stations `04051850`, `06121500`, `05152000`, `05154250`, `06092000` | The 12 other stations are small tributaries. `06117220` and `06121500` (autumn 2023) have sensor spikes above 45 C |
| `hubeau_river_flow` | Keep | Chooz and Saint-Alban are mostly empty |
| `open_meteo_archived` | Keep | Only source with 7-day forecasts |
| `open_meteo_previous_runs` | Keep | Observed-weather stand-in and 1-day-ahead forecast |
| `energy_charts_public_power`, `energy_charts_price` | Keep | Price has no data on 21 Nov 2026 |
| `eco2mix-national-cons-def`, `-tr` | Keep | RTE forecast `prevision_j1`, nuclear output. `consommation` in cons-def exists only at :00 and :30 and sits about 2.2% above real-time demand (up to 6% at midday) |
| `eco2mix-regional-cons-def`, `-tr` | Keep | Regional nuclear output; `series_key` is the INSEE region code (24 = Centre-Val de Loire) |
| `edf_remit_archive_full`, `edf_remit_live` | Keep | Notices since 2015; live adds those published after 7 Sep 2026 |
| `edf_nuclear_fleet`, `edf_thermal_limits` | Keep | 57 units; 51 rules |
| `open_meteo_live`, `hubeau_river_flow_live` | Live demo only | |
| `rte_national_archive_full`, `rte_regional_archive_full` | Not needed | Near-duplicates of eco2mix from 2022 on |
| `edf_remit_history` | Not needed | Contained in `edf_remit_archive_full` |

## 6. Notes on the code in this repo

- `heatwave/physics.py`, Saint-Laurent: the heating factor is calibrated on EDF's reported 2025
  peak heating (`thermal_coeff_k = 0.00863`, that is 15.8 / 1830), the absolute downstream cap
  is switched off because EDF's rules for this plant only limit the heating
  (`downstream_cap_applies = False`), and the temperature station is marked downstream
  (`temp_station_position = "downstream"`). With the Timestral forecasts in `forecasts/`, the
  plant stays within its 1 C heating limit on all 45 days from 10 June to 24 July 2026 (at
  most 0.63 C), which matches the absence of any environmental outage notice. Golfech and
  Tricastin are unchanged.
- `scripts/schema.sql` is not applied yet in ClickHouse. When applying it, read numbers with
  `JSONExtract(..., 'Nullable(Float64)')`: with `JSONExtractFloat`, `v_grid_hourly` averages
  the empty :15 and :45 rows of the consolidated demand as zeros (30,008 MW instead of
  60,017 MW in the hour checked).
- In a replay, the plain weather fields of the Previous Runs API (`shortwave_radiation`,
  `precipitation`, `temperature_2m`) are near-observations. For hours after the issue time,
  use the published forecasts (section 3) so the replay sees what an operator would have seen.
- Persistence is the fair baseline for river temperature (0.63 C at day 1); "same hour a week
  earlier" is about 3 C.

## 7. Gaps

- No 7-day weather forecasts for the demand cities, for the other plants, or for 2022 to 2025.
- No upstream Loire temperature, so river heating at Saint-Laurent stays simulated.
- No real-time demand series for summer 2026 other than Energy-Charts `Load`.
