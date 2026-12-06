# Project Heatwave

Mistral × ClickHouse hackathon project (*Ahead of Time — Forecast, then prescribe*). Replay a French heatwave causally, forecast the next 24–48 hours of electricity demand and river temperatures with Timestral, detect when peak demand coincides with thermal nuclear generation constraints, and prescribe actionable operator decisions with human-in-the-loop approval.

## Open the demo

The demo is the "Heatwave control room" dashboard in `twin/`. It replays 14 June to 18 July 2026 as if live.

**Quickest, nothing to install.** Open `twin/dist/heatwave-control-room.html` in Chrome or Safari (double-click the file). Everything runs offline except the Copilotstral chat and the recording of approvals.

**Full real-time control room (Starlette + SSE, live runs, HITL SQLite, Copilotstral).** From the repository root:

```bash
.venv/bin/python twin/server.py [port]          # default 8777 on 127.0.0.1
# or explicitly offline using portable data/snapshots/*.json.gz:
.venv/bin/python -m heatwave.server 8777 --data-mode local
```

Then open `http://127.0.0.1:8777/`. The UI auto-detects `/api/health` and exposes live-run controls (with `Timestral` and `LLM` toggles, **Server-Sent Events** progress streaming, `Cancel`, and instant UI hot-swap) for **any** replay date — including 6–18 July — or `"now"` when ClickHouse is reachable. Deterministic physics mode runs without `MISTRAL_API_KEY`; live Mistral agents and Copilotstral read `MISTRAL_API_KEY` from `.env` (see `.env.example`). Operator Approve / Reject / Revoke decisions persist in `.state/heatwave.db` (SQLite WAL) + `.state/decisions.jsonl`, carry over active derogations across cycles, trigger on-demand re-planning when no precomputed branch exists, and mirror to Langfuse/ClickHouse when configured.

### Post-hackathon refactor highlights (`refactor/unified-realtime`)

- **Causal, pickle-free data layer (`heatwave/data_store.py`, `data/snapshots/*.json.gz`):** live ClickHouse Cloud queries (`FINAL` + `Nullable(Float64)` + `argMax`, read-only `CLICKHOUSE_TEAM_USER` by default) or cross-version portable `.json.gz` snapshots (688 KB vs 4.8 MB pandas-3.1.2 pickles). Separate columns for Energy-Charts `Load` vs RTE `eco2mix-national-cons-def` (`+902 MW` mean offset, exposed via `GET /api/data/demand-load`).
- **Unified physics & real causal Timestral forecasting (`heatwave/physics.py`, `heatwave/forecaster.py`):** single thermal + PWR ramp/inertia engine with Europe/Paris 24h daily means, independent `q90` and `q50` optimal schedules, local `Timestral-209M` weights resolution, forward-fill-only preprocessing, and real daily probabilistic `river_flow_m3s` forecasting (replacing fabricated `±10%` bands). Removed observed `shortwave_radiation` / `rain_mm` leakage in `scripts/check_timestral_reliability.py` and `scripts/backtest.py`.
- **Honest agent pipeline & strict guards (`heatwave/agents/`):** zero coercion retries forcing agents to apply deterministic heuristics; residual upstream Loire flow estimator preventing double-shifts (`2026-07-05`); dynamic `is_french_holiday()` calendar flags; strict sign-aware number grounding (no `0..31` integer exemption, skips opaque IDs); leak-free deterministic prose rubric + optional separate `JUDGE_MODEL`; hard R1–R6 critic running on parsed actions (not empty `[]`); strict Langfuse session verification in `flow/verify_langfuse.py`.
- **Python 3.11 FastMCP fix (`heatwave/physics_mcp_server.py`):** uses `typing_extensions.TypedDict`.
- **Secure Starlette + SSE API (`heatwave/server.py`):** localhost-only CORS, whitelisted static mounts (blocks `twin/tools/*.py`, `.env`, `.state/`), `POST /api/runs`, `GET /api/runs/{id}/events`, `POST /api/runs/{id}/cancel`, `GET/POST /api/decisions`, `POST /api/decisions/{id}/revoke`, `POST /api/ingest/live`.

### Running the test suite

```bash
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/python -m unittest agent/test_heatwave_agent.py heatwave/test_physics_mcp_server.py -v
```

**What to show.**

1. The France map opens first. Space plays or pauses; drag the dotted line under the chart to move in time.
2. Go straight to a key moment by adding one of these to the address:
   - `?i=250`: 24 June, heatwave, derogation requests waiting for approval.
   - `?i=372`: 29 June, the Saint-Laurent agent corrects the river flow forecast.
   - `?i=710`: 13 July, the orchestrator lowers the demand forecast for the Bastille Day bridge and holiday.
3. Bottom right, "What the orchestrator did" lists its four steps for the current day. "Review requests" opens the agent log, where each derogation request has Approve and Reject.
4. "Copilotstral" in the top bar answers questions about what is on screen.
5. Click Saint-Laurent on the map (centre of France, on the Loire; hovering it says so) to open the 3D plant view with its temperature and flow charts. Move the "What if" slider to see the effect of a lower output. Escape goes back to France.

Details and data notes: [`twin/README.md`](twin/README.md). Spoken script: [`docs/demo_script.md`](docs/demo_script.md).

## Python setup

Use Python 3.11 and Git. From the repository root, create a virtual environment and install the dependencies.

```bash
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

The Python client connects to a native ClickHouse server or a shared ClickHouse Cloud instance.

## Load the data

Set the ClickHouse connection variables from `.env.example` in your local `.env`. From the repository root, run a date-bounded backfill, fetch a live snapshot, or load a complete Chronos subset.

```bash
python scripts/ingest.py backfill --start 2026-06-01 --end 2026-09-01
python scripts/ingest.py live
python scripts/ingest.py site-weather --start 2026-06-01 --end 2026-09-01
python scripts/ingest.py chronos --subset monash_electricity_hourly
```

The backfill end date is exclusive. Use `--weather previous` for older periods that need Open-Meteo's fixed lead-time GFS archive. `live` fetches one snapshot per run. `site-weather` uses coordinates from the loaded EDF fleet catalog and fetches a live forecast when run without dates.

The `source_records` table keeps each source payload, its URL, and its observation and issue times when available. Use `FINAL` when you need repeat imports deduplicated before background merges finish. Open-Meteo archived issue times are model initialization times. Chronos tables preserve the original arrays, with one row per time series.

The full EDF REMIT and national and regional RTE archives use their own tables. Run [`scripts/import_archives.sql`](scripts/import_archives.sql) using an account that can read external URLs. Use a SQL client with a long query timeout for the full regional export.

To mirror all 67 Chronos subsets, run `python scripts/import_chronos_collection.py` with a database user that can read external URLs. ClickHouse reads the pinned Hugging Face revision directly. The importer verifies source file row counts and resumes incomplete tables when rerun.

## System overview

```text
Public weather, river, demand, and generation notice data
                          |
                          v
                     ClickHouse
   Raw observations, issue times, versioned forecasts,
            SQL backtests, and agent outputs
                          |
         +----------------+----------------+
         |  Timestral (called from SQL)    |
         |  Demand, EPEX SPOT, T_up & Q    |
         |  quantiles: q10 / q50 / q90     |
         +----------------+----------------+
                          |
                          v
     +--------------------+--------------------+
     | Plant Compliance Agents (1 per CNPE)    |
     | Golfech | Saint-Laurent | Tricastin ... |
     | SQL + Timestral + heatwave/physics.py   |
     +--------------------+--------------------+
                          | PlantReports
                          v
     +-----------------------------------------+
     | National Grid Coordinator (Large 4)     |
     | Demand, EPEX SPOT, REMIT outages,       |
     | cross-plant dispatch & derogation trade |
     +--------------------+--------------------+
                          |
                          v
     +-----------------------------------------+
     | Critic / Safety Gatekeeper (Large 4)    |
     | Uncertainty, holidays/REMIT, PWR checks |
     +--------------------+--------------------+
                          |
                          v
         Human-in-the-Loop Operator Approval
         (sandboxed order — never unsupervised)

Langfuse traces every prompt, tool call, SQL query, and forecast,
tracks cost/latency per run, and runs scored evaluations.
```

### State at each forecast time

| | Data |
| --- | --- |
| Observed so far | Electricity demand, air temperature, and river temperature where measured |
| Available for the next 24–48 hours | Weather forecasts issued by the forecast time and calendar features |
| Predicted | Hourly electricity demand (MW), EPEX SPOT price (€/MWh), and **upstream** river temperature (°C) & flow `Q` (m³/s), with `q10 / q50 / q90` uncertainty bands |
| Reported events | Heat-related generation reductions from EDF notices, shown as published |
| Prescribed action | Concrete operator move (e.g., Day-Ahead modulation, reserve activation, or ASN derogation prep) with `q90` vs `q50` trade-off, awaiting human sign-off |

For the replay, use only measurements, forecasts, and notices available at the time. Compare Timestral with a naive baseline (demand and river temperature at the same hour one week earlier). Reported EDF generation notices are used as published; pairing Timestral's upstream river forecasts with our deterministic plant physics model computes the regulated downstream temperature (`T_down`) and upcoming thermal curtailment risk alongside peak demand without relying on sparse historical outage events alone.

## Upstream-to-downstream physics & plant operations

ASN limits (`edf_thermal_limits` in ClickHouse) regulate the **downstream** river temperature `T_down` and river heating `ΔT = T_down - T_up` — which depend directly on our own reactor power schedule `P(t)`. Rather than predicting `T_down` with a black-box model, **Timestral forecasts the uncontrolled upstream boundary conditions (`T_up`, flow `Q`, demand, EPEX SPOT)** and a **deterministic physics engine** (exposed as a tool to the agents) computes `T_down` quantile cones (`T_up,q90` paired with `Q_q10` for tail risk) for any candidate power schedule:

- **Coupled thermal rejection:** distinguishes **closed-circuit cooling towers** (e.g., Golfech, Saint-Laurent, Dampierre — small `ΔT`, air-temp efficiency loss above `33 °C`) from **open-circuit plants** (e.g., Tricastin, Bugey, Saint-Alban — higher allowed `ΔT`, stronger flow sensitivity).
- **French PWR (REP) constraints:** summer Carnot condenser-vacuum derating + 1.5% RTE frequency reserve (~94–96.5% ceiling), ~1h dispatch lag, asymmetric linear ramps (`-25%/h` load-following down vs. `+6.5%/h` IPG-constrained ramp-up), thermal rejection inertia (`τ_th ≈ 2h`), continuous modulation down to unit technical minimum (~20% Pn, below which `0%` shutdown triggers a Xenon-135 restart lockout), and maneuver sobriety (~24h cooldown to avoid boron/thermal-fatigue cycling).
- **Market arbitrage (Day-Ahead vs. Intraday):** scheduling power reductions ahead of the J-1 Day-Ahead gate (≥ 12h notice) incurs `0 €` imbalance penalty, whereas unplanned Intraday curtailment (< 12h) triggers costly emergency buybacks during heatwave price spikes.

See [docs/physics_and_operations.md](docs/physics_and_operations.md) for the full equations, calibration parameters, and ASN derogation mechanics.

## Multi-agent prescription & HITL

- **Plant Compliance Agents (1 per CNPE — Golfech, Saint-Laurent, Tricastin…):** each plant agent queries its own official ASN limits and river history from ClickHouse, forecasts upstream `T_up` and `Q` with Timestral, runs `heatwave/physics.py` to compute downstream `T_down` quantile cones (`q50 / q90`) and Day-Ahead vs. Intraday options, and reports local compliance margins upward.
- **National Grid & Fleet Coordinator (Mistral Large 4):** queries national demand, EPEX SPOT prices, French holidays, and all published EDF REMIT maintenance/outage notices from ClickHouse, runs Timestral for national demand and price forecasts, and arbitrates across plants (balancing Day-Ahead cuts, peak-hour grid security, and temporary ASN derogation prep).
- **Critic / Safety Gatekeeper (Mistral Large 4):** checks uncertainty spread (`q90 - q10`), data freshness, missed contextual signals (e.g., French public holidays like July 14, newly published REMIT notices, Day-Ahead gate `< 12h`), and physical PWR constraints before requiring **human-in-the-loop (HITL)** approval in a sandbox.

See [docs/agents_architecture.md](docs/agents_architecture.md) for the full agent handoff flow, JSON schemas (`PlantReport`, `NationalDispatchPrescription`, `CriticVerdict`), and Langfuse tracing/evals specification.

### Agent code prototype

Run the fictional Mistral/Langfuse demo from the repository root with `python -m agent.heatwave_agent`. The code is split into `agent/connection.py` (Mistral, Langfuse, and optional ClickHouse clients), `agent/sentinel.py` (per-site analysis and date-filtered demo rules), and `agent/orchestrator.py` (national synthesis). The Sentinel reads the multi-document `agent/regles_rejets_thermiques_2026-12-05.yaml` file and explicitly marks its rules as demo-only pending human validation.

The deterministic physics engine is exposed as a stdio MCP server: run `python -m heatwave.physics_mcp_server` from the repository root. It provides `list_supported_plants` and `evaluate_plant_schedules`; the latter returns candidate schedules and never executes a setpoint. It uses the built-in `PlantSpec` values in `heatwave/physics.py`; it does not yet interpret the YAML rule file. Inputs to the Mistral demo remain fictional, and live ClickHouse context retrieval and Timestral forecasts are not yet wired into the agent classes.

## Backtest, ClickHouse & Langfuse evaluation

- **ClickHouse at scale:** stores multi-station/national historical series, every Timestral forecast (`created_at`, `model_size`, quantiles), every agent output, and SQL views for held-out backtest metrics.
- **Honest backtest:** evaluate Timestral on an unseen heatwave window against the 1-week-prior baseline (MAE, `[q10, q90]` interval coverage, lead time before peaks, and documented misses).
- **Langfuse observability & evals:** every agent run is traced end-to-end with latency and cost per run, plus scored evaluations (deterministic forecast calibration / threshold compliance and LLM-as-a-Judge scoring of prescription quality and uncertainty handling).

## Public data

All sources below are real public French datasets verified live **without API keys**, ready to ingest into ClickHouse across multiple nuclear plants (Garonne, Rhône, and Loire basins):

- **EDF Nuclear Fleet & Official Thermal Limits (Data-Fair REST/CSV API):**
  - Nuclear units catalog (57 units: GPS, `puissance_installee`, `puissance_minimum_de_conception`): [`centrales-de-production-nucleaire-edf`](https://opendata.edf.fr/data-fair/api/v1/datasets/centrales-de-production-nucleaire-edf/lines?size=100)
  - Official ASN/EDF river thermal discharge limits per plant (51 rules: `T_aval max`, `ΔT max`, flow thresholds): [`seuils-et-limites-des-rejets-thermiques-aux-abords-des-centrales-nucleaires-d-edf-sa`](https://opendata.edf.fr/data-fair/api/v1/datasets/seuils-et-limites-des-rejets-thermiques-aux-abords-des-centrales-nucleaires-d-edf-sa/lines?size=100)
  - Historical REMIT outage notices since 2015 (413k rows, with causal `date_de_publication` issue times): [`historique-des-indisponibilites-des-moyens-de-production-de-edf-sa-depuis-2015`](https://opendata.edf.fr/data-fair/api/v1/datasets/historique-des-indisponibilites-des-moyens-de-production-de-edf-sa-depuis-2015/lines?size=100)
  - Recent & live REMIT outage notices (updated live daily, 2025–2026): [`indisponibilites-des-moyens-de-production-edf-sa`](https://opendata.edf.fr/data-fair/api/v1/datasets/indisponibilites-des-moyens-de-production-edf-sa/lines?size=100) · [EDF explanatory note](https://doaat.edf.fr/sites/default/files/doaat-indispo-helpline/Note_explicative_publication_EDF_FR_v0.pdf)
- **Weather (Causal Archived Runs & Live Forecasts):** Open-Meteo Previous Runs API (`temperature_2m`, `temperature_2m_previous_day1`, `shortwave_radiation`, `precipitation`, `wind_speed_10m` — verified non-null from 2022 through 2026) and live Forecast API. Credit Open-Meteo when using CC BY 4.0 data. [Previous Runs API](https://open-meteo.com/en/docs/previous-runs-api) · [Live Forecast API](https://api.open-meteo.com/v1/forecast?latitude=44.106&longitude=0.845&hourly=temperature_2m&forecast_days=2) · [Access terms](https://open-meteo.com/en/pricing)
- **River Temperature (Hourly, Hub’Eau):** [`hubeau.eaufrance.fr/api/v1/temperature/chronique`](https://hubeau.eaufrance.fr/api/v1/temperature/chronique) · [Dataset docs](https://www.data.gouv.fr/dataservices/hubeau-temperature-des-cours-deau). Note: published with an OFB lag (no same-day live stream), so coverage depends on station/year:
  - **Summer 2022 (full multi-basin):** Golfech / Garonne (`05152000` St-Aignan, `05154250` Bourret, `05174000` amont Ariège), Saint-Laurent / Loire (`04051850` Muides-sur-Loire), Rhône tributaries (`06092000` Ain / Bugey, `06580437` Drôme / Cruas, `06115700` Ardèche / Tricastin).
  - **Summer 2025:** Tricastin / Rhône main stem (`06121500` Rhône à Roquemaure, up to `27.1 °C`), plus tributaries near Cruas/Bugey/Dampierre/Chinon (`06115080`, `06069650`, `04049625`, `04072150`).
  - **Summer 2026:** Saint-Laurent / Loire main stem (`04051850` Loire à Muides-sur-Loire, hourly through Oct 2026, up to `28.0 °C`), plus tributaries near Bugey/Cruas/Dampierre/Chinon/Civaux (`06069650`, `06117220`, `03057000`, `04072150`, `04096430`).
- **River Flow `Q` (Historical Daily & Live 5-min, Hub’Eau Hydrométrie):**
  - Historical daily flow `QmnJ` (L/s ÷ 1000 = m³/s): [`obs_elab`](https://hubeau.eaufrance.fr/api/v2/hydrometrie/obs_elab) — verified stations: Golfech/Garonne (`O614001001` Lamagistère), Bugey/Rhône (`V163002001` Lagnieu), Saint-Alban/Rhône (`V303002001` Ternay), Belleville/Loire (`K408001001` Saint-Satur), Dampierre/Loire (`K418001010` Gien).
  - Live real-time flow (5-min updates today): [`observations_tr`](https://hubeau.eaufrance.fr/api/v2/hydrometrie/observations_tr?code_entite=O614001001&grandeur_hydro=Q&size=10) (verified live for `O614001001` Garonne and `K408001001` Loire).
- **Electricity Demand & Generation Mix (National & Regional, ODRE / RTE):**
  - Consolidated 30-min national & regional series (up to 2024): [`eco2mix-national-cons-def`](https://odre.opendatasoft.com/api/explore/v2.1/catalog/datasets/eco2mix-national-cons-def/records?limit=10) · [`eco2mix-regional-cons-def`](https://odre.opendatasoft.com/api/explore/v2.1/catalog/datasets/eco2mix-regional-cons-def/records?limit=10) · [RTE archives](https://www.rte-france.com/donnees-publications/eco2mix-donnees-temps-reel/telecharger-indicateurs)
  - Real-time series (recent weeks & live): [`eco2mix-national-tr`](https://odre.opendatasoft.com/api/explore/v2.1/catalog/datasets/eco2mix-national-tr/records?limit=10) · [`eco2mix-regional-tr`](https://odre.opendatasoft.com/api/explore/v2.1/catalog/datasets/eco2mix-regional-tr/records?limit=10)
- **Day-Ahead Electricity Prices & Hourly Mix (France EPEX SPOT, Energy-Charts):**
  - Hourly/15-min Day-Ahead prices (`EUR/MWh`, verified for 2022, 2025, 2026 & live today; cache responses due to low rate limits): [`api.energy-charts.info/price?bzn=FR`](https://api.energy-charts.info/price?bzn=FR&start=2022-07-01&end=2022-07-31)
  - Hourly generation mix by source (including 2025–2026): [`api.energy-charts.info/public_power?country=fr`](https://api.energy-charts.info/public_power?country=fr&start=2025-07-01&end=2025-07-05)

### Plant-by-plant forecasting coverage

Electricity demand, EPEX SPOT prices, weather forecasts, and EDF REMIT notices are available **up to live today (`2026-12-05`)** for all plants. Thermal river-risk forecasting depends on Hub’Eau water temperature coverage:

| Tier | Plant (River) | Hub’Eau Water Temp Station | Temp Coverage Through | Hub’Eau Flow `Q` Station | Best Heatwave Windows |
| --- | --- | --- | --- | --- | --- |
| **Tier 1 (main river)** | **Saint-Laurent** (Loire) | `04051850` Loire à Muides-sur-Loire | **2026-10-16** | `K435001010` (**LIVE**) | 2022–2026 |
| **Tier 1 (main river)** | **Tricastin** (Rhône) | `06121500` Rhône à Roquemaure | **2026-03-26** | `V453001002` (**LIVE**) | 2022–2025 |
| **Tier 1 (main river)** | **Golfech** (Garonne) | `05152000` Garonne à St-Aignan (`05154250` Bourret) | **2024-03-16** | `O614001001` (**LIVE**) | 2022–2023 |
| **Tier 2 (tributary proxy)** | **Bugey** (Rhône) | `06800000` / `06069650` (Ain `06092000` in 2022) | **2026-09-10** | `V163002002` (**LIVE**) | 2022–2026 |
| **Tier 2 (tributary proxy)** | **Cruas** (Rhône) | `06594900` La Baume / `06117220` Le Lez | **2026-03 to 07** | `V401001002` (**LIVE**) | 2022–2026 |
| **Tier 2 (tributary proxy)** | **Belleville** (Loire) | `04068550` Petite Sauldre | **2026-09-22** | `K408001001` (**LIVE**) | 2022–2026 |
| **Tier 2 (tributary proxy)** | **Dampierre** (Loire) | `04049625` Bec d’Able / `03057000` Ouanne | **2026-09-26** | `K418001010` (**LIVE**) | 2022–2026 |
| **Tier 2 (tributary proxy)** | **Chinon** (Loire) | `04072150` La Roumer | **Summer 2026** | `K683002001` (**LIVE**) | 2022–2026 |
| **Tier 2 (tributary proxy)** | **Civaux** (Vienne) | `04096430` L’Anglin | **2026-09-24** | `L140061001` (**LIVE**) | 2022–2026 |
| **Tier 3 (flow/EDF only)** | **Saint-Alban**, **Chooz**, **Cattenom**, **Nogent** | No recent main-river temp (ended 2010–2019) | Historical only | Live on Rhône/Meuse/Moselle (`V303002002`, `B700001002`, `A793061002`) | Grid/outage/flow only |

## Credentials

| Service | What we need |
| --- | --- |
| Mistral Large | `MISTRAL_API_KEY` from Mistral Studio. [Mistral setup](https://docs.mistral.ai/inference/quickstarts/send-your-first-request) |
| Langfuse | `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`, and `LANGFUSE_BASE_URL` for the project instance. [Langfuse setup](https://langfuse.com/docs/evaluation/get-started/offline) |
| ClickHouse | SQL endpoint and any database credentials required by the server. [ClickHouse connection setup](https://clickhouse.com/integrations/clickhouse_client) |
| Timestral | Local inference with public model weights needs no API key. [Timestral setup](https://github.com/mistralai/timestral) |

Keep credentials in local environment variables or an untracked `.env` file.
