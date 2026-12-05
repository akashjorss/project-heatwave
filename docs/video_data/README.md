# Presentation Video — Pipeline-Backed Data Pack (`docs/video_data/`)

Every file in this folder is generated directly from **ClickHouse Cloud** (`project_heatwave.source_records`), **`Timestral-209M`** (strictly causal, no future leakage), **`heatwave/physics.py`**, and **`heatwave/rules.py`** via [`scripts/generate_video_assets.py`](../../scripts/generate_video_assets.py).

---

## 1. Replay Scene (`2:07`) — Golfech, `as_of = 2022-07-18T23:00:00Z` (48h before + 48h ahead)

- **Hourly series (97 rows, `H-48` to `H+48`)**: [`scene1_replay_golfech_20220718_48h.csv`](scene1_replay_golfech_20220718_48h.csv)
  - Measured upstream Garonne `T_up` (`05152000`) for 48h **before** (`16 Jul 23:00 → 18 Jul 23:00`) AND 48h **after** ("what actually happened", `19 Jul 00:00 → 20 Jul 23:00`).
  - Real **`Timestral-209M` 48h forecast** (`q10 / q50 / q90`) for upstream `T_up` and flow `Q` (`O614001001`).
  - Real **`heatwave/physics.py`** downstream `T_down` (`q10 / q50 / q90` hourly + `24h` rolling mean) at **full power (`full_power_*`)** and under **preventive `80% @ H+12h` modulation (`mod80_*`)**, plus raw `find_optimal_schedule` (`optimizer_raw_*`).
- **Decision row & `PlantReport` JSON**: [`scene1_decision_and_plant_report.json`](scene1_decision_and_plant_report.json)
- **Important factual findings for the storyline (replaces the invented "20 July" crossing)**:
  - Measured `T_up` at origin (`18 Jul 23:00Z`): **`26.18 °C`**, flow **`70.1 m³/s`**, Golfech 2 already REMIT-derated to `300 MW` (`1 610 MW` available on site).
  - **What actually happened**: Measured `T_up` crossed `28.0 °C` on **19 July at `16:00 UTC`** and peaked at **`28.47 °C`** at **`19 July 17:00 UTC`** (`H+18`), NOT on 20 July (20 July cooled down to `23.69–26.62 °C`).
  - `Timestral-209M` predicted `T_up q50 = 28.05 °C` (`[26.06, 29.92]`) right on **`19 July 17:00 UTC`** (within `0.42 °C`, 18h ahead!).
  - At full power, hourly `T_down q90` peaks at **`31.30 °C`**, 24h rolling mean `T_down q90` hits **`28.74 °C`**, and `ΔT q90 = 1.49 °C` (`> 1.25 °C` ASN limit), giving a `34%` 24h-mean breach probability (just under the `38%` automatic curtailment trigger in `find_optimal_schedule`, so raw optimizer holds at `100%`). With the **preventive `80% @ H+12h` schedule** (`0 €` Intraday penalty vs `3.12 M€` for an immediate `50% @ H+0h` emergency cut), `ΔT q90` drops to **`1.25 °C`** and breach risk falls **`34% → 20%`**.

---

## 2. Backtest Scene (`2:27`) — July 2022 National Demand & Missed 14 July

- **Full 1–31 July 2022 hourly CSV (744 rows)**: [`scene2_backtest_july2022_demand.csv`](scene2_backtest_july2022_demand.csv)
- **Zoomed 13–15 July missed-holiday CSV (72 rows)**: [`scene2_backtest_july13_15_missed_holiday.csv`](scene2_backtest_july13_15_missed_holiday.csv)
- **Backtest scores & exact drop JSON**: [`scene2_backtest_scores.json`](scene2_backtest_scores.json)
- **Key verified figures (`Timestral-209M`, holiday feature OFF)**:
  - **Full July 2022 (744h)**: **MAE = `884.3 MW`** vs J-7 baseline **`1 677.9 MW`** (**`−47.3%` error**, `[q10, q90]` coverage **`82.7%`**).
  - **Excluding 14 July (720h)**: **MAE = `725.0 MW`** vs J-7 **`1 592.8 MW`** (**`−54.5%`**, coverage **`85.3%`**).
  - **Exact 14 July vs 7 July drop (replaces `"≈ −10 GW"`)**:
    - **Max hourly drop**: **`−8.71 GW` (`−8 715 MW`)** at **`06:00 UTC`** (`38 982 MW` vs `47 697 MW`).
    - **Daytime mean drop (`06:00–20:00 UTC`)**: **`−5.39 GW`**.
    - **Peak-to-peak drop**: **`−5.14 GW`** (`48.55 GW` vs `53.69 GW`).
    - **Timestral-209M forecast error on 14 July**: **`+9.30 GW` (`+9 298 MW`)** at `06:00 UTC` (14 July MAE = `5 663 MW`), recovering immediately to `627 MW` on 15 July.

---

## 3. Data Scene (`2:44`) & Trace Strip (`1:47`) — Spans & Scores

- **Measured deterministic span waterfall**: [`scene3_trace_spans_local.json`](scene3_trace_spans_local.json)
  - Contains real measured timings (`ms`) for all 5 ClickHouse SQL queries (`1 951 ms` total), all 4 `Timestral-209M` forecasts (`976 ms` total), and `physics.py` + `rules.py` (`3.2 ms`), totaling **`2 930.3 ms`**.
  - **Note on Langfuse / LLM fields**: `MISTRAL_API_KEY` and `LANGFUSE_SECRET_KEY` are not set in `.env` on this machine, so `langfuse_trace_id`, Mistral token/USD totals, and LLM-as-a-Judge `uncertainty_tradeoff_score` are left `null` and require one live `agent/orchestrator.py` run with keys to populate.

---

## 4. Golfech Summer 2026 Scene (`0:45`) — Unit 2 Real REMIT Timeline

- **Deduplicated real outages (21 `Planifiée`/`Fortuite` notices, `Chronique aFRR`/`PMIN` excluded)**: [`scene4_golfech_summer2026_remit_notices.csv`](scene4_golfech_summer2026_remit_notices.csv)
- **Hourly reconstructed Unit 2 available MW (`2026-06-15 → 2026-08-15`)**: [`scene4_golfech_unit2_hourly_availability_2026.csv`](scene4_golfech_unit2_hourly_availability_2026.csv)
- **Real Unit 2 stops, partial deratings & post-30 July events** (not flat!):
  - **22 Jun 21:45 → 29 Jun 22:00 UTC**: `0 MW` — *Causes externes liées à l'environnement* (heatwave)
  - **29 Jun 22:00 → 2 Jul 17:00 UTC**: `0 MW` — *Maintenance prévisionnelle*
  - **2 Jul 17:00 → 3 Jul 13:30 UTC**: `947 MW` step-up ramp
  - **9 Jul 08:30 → 26 Jul 00:30 UTC**: `0 MW` — *Causes externes liées à l'environnement* (+ overlapping `18–24 Jul` forced failure)
  - **26 Jul 01:30 → 26 Jul 23:00 UTC**: `1 000 MW` step-up ramp
  - **27 Jul 15:10 → 29 Jul 15:00 UTC**: **`955 MW` partial derating** (*Défaillance fortuite*) → **`1 177 MW`** (`29 Jul 17:10–20:50 UTC`)
  - **29 Jul 21:45 → 1 Aug 13:39 UTC**: `0 MW` — *Causes externes liées à l'environnement*
  - **What happened after 30 July**: forced failure `0 MW` (`31 Jul 09:20 → 7 Aug 10:00`), brief `960 MW` ramp (`7–8 Aug`), then another **12-day environmental stop `0 MW` (`8 Aug 17:30 → 20 Aug 05:18`)** before entering long outage on 22 August!

---

## 5. `29 vs 30 °C` Conflict (Settled)

- **Detail JSON**: [`item5_golfech_29_vs_30c_resolution.json`](item5_golfech_29_vs_30c_resolution.json)
- **Answer**: **`30.0 °C` is the legal exceptional (CCE) daily-mean downstream cap** per *Arrêté du 18 septembre 2006 (Art. 22, JORF n° 254 du 01/11/2006)* and EDF's published `edf_thermal_limits` row in ClickHouse (`≤ 30 °C`, `ΔT ≤ 1.25 °C`). **`29.0 °C`** (`GOL-06`) is the intermediate threshold triggering mandatory **`3 m³/s` support water releases** (Saint-Peyres / Ariège / Lunax reservoirs + prefect consultation between `29` and `30 °C`). `heatwave/physics.py` is **already fixed** (`exceptional_max_downstream_c = 30.0`).

---

## Optional Scenes

- **Pipeline Scene (`1:32`)**: [`optional_pipeline_1m32_4series_48h.csv`](optional_pipeline_1m32_4series_48h.csv) — all 4 real `Timestral-209M` 48h forecasts (`T_up`, `Q`, `demand_mw`, `epex_spot_eur`) + actuals from `2022-07-18T23:00:00Z`.
- **Heat Scene (24 June 2026 Météo-France red alert)**: **`58` of 96 departments** on red alert on **Wednesday 24 June 2026** (peaking at **`72` departments** the next day, 25 June 2026 — Météo-France).
