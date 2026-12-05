# Project Heatwave

Mistral × ClickHouse hackathon project (*Ahead of Time — Forecast, then prescribe*). Replay a French heatwave causally, forecast the next 24–48 hours of electricity demand and river temperatures with Timestral, detect when peak demand coincides with thermal nuclear generation constraints, and prescribe actionable operator decisions with human-in-the-loop approval.

## Python setup

Use Python 3.11 and Git. From the repository root, create a virtual environment and install the dependencies.

```bash
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

The Python client connects to a native ClickHouse server or a shared ClickHouse Cloud instance.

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
         |  Demand (MW) & river temp (°C)  |
         |  quantiles: q10 / q50 / q90     |
         +----------------+----------------+
                          |
                          v
         Mistral Large 4 (Orchestrator)
    +-----------+-----------+-----------+-----------+
    | Data      | Forecast  | Critic    | Drafter   |
    | Agent     | Agent     | Agent     | Agent     |
    | (SQL)     | (Timestral| (risk &   | (operator |
    |           |  via SQL) |  HITL)    |  order)   |
    +-----------+-----------+-----------+-----------+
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
| Predicted | Hourly electricity demand (MW) and river temperature (°C), with `q10 / q50 / q90` uncertainty bands |
| Reported events | Heat-related generation reductions from EDF notices, shown as published |
| Prescribed action | Concrete operator move (e.g., Day-Ahead modulation, reserve activation, or ASN derogation prep) with `q90` vs `q50` trade-off, awaiting human sign-off |

For the replay, use only measurements, forecasts, and notices available at the time. Compare Timestral with a naive baseline (demand and river temperature at the same hour one week earlier). Reported EDF generation notices are used as published; pairing Timestral's continuous river-temperature forecasts with known ASN thermal limits (e.g., `28.0 °C` downstream / `ΔT ≤ 1.25 °C`) flags upcoming thermal curtailment risk alongside peak demand without relying on sparse historical outage events alone.

## Multi-agent prescription & HITL

- **Orchestrator (Mistral Large 4):** plans the investigation on each replay step or injected incident, delegates to specialist agents, and produces the final prescription with explicit uncertainty bounds (`q90` vs `q50`).
- **Data Agent:** runs ClickHouse SQL queries over causal observations, multi-station river data, archived weather forecasts, and published EDF notices.
- **Forecast Agent:** invokes Timestral from ClickHouse SQL (logging `created_at`, `model_size`, and quantiles in ClickHouse) and compares against the weekly baseline.
- **Critic Agent:** checks forecast uncertainty spread (`q90 - q10`), validates physical/regulatory constraints (ASN limits, active EDF notices, data freshness), and stops to require **human-in-the-loop (HITL)** approval before any risky action.
- **Drafter Agent:** drafts the actionable operator schedule/order (e.g., Day-Ahead vs Intraday dispatch adjustment or grid tension alert) into a sandbox for human approval.

## Backtest, ClickHouse & Langfuse evaluation

- **ClickHouse at scale:** stores multi-station/national historical series, every Timestral forecast (`created_at`, `model_size`, quantiles), every agent output, and SQL views for held-out backtest metrics.
- **Honest backtest:** evaluate Timestral on an unseen heatwave window against the 1-week-prior baseline (MAE, `[q10, q90]` interval coverage, lead time before peaks, and documented misses).
- **Langfuse observability & evals:** every agent run is traced end-to-end with latency and cost per run, plus scored evaluations (deterministic forecast calibration / threshold compliance and LLM-as-a-Judge scoring of prescription quality and uncertainty handling).

## Public data

The demo uses public data sources that can be accessed without API keys.

- **Weather** from live or archived Open-Meteo forecasts. The free endpoint is for non-commercial use and has rate limits. Credit Open-Meteo when using its CC BY 4.0 data. [Forecast archives](https://open-meteo.com/en/docs/previous-runs-api) · [Access terms](https://open-meteo.com/en/pricing)
- **River temperature** from Hub’Eau monitoring stations. [Hub’Eau temperature API](https://www.data.gouv.fr/dataservices/hubeau-temperature-des-cours-deau)
- **Electricity demand** from RTE éCO₂mix historical downloads. [RTE archives](https://www.rte-france.com/donnees-publications/eco2mix-donnees-temps-reel/telecharger-indicateurs)
- **Generation reductions** from public EDF availability notices. [EDF downloads and feeds](https://doaat.edf.fr/sites/default/files/doaat-indispo-helpline/Note_explicative_publication_EDF_FR_v0.pdf)

## Credentials

| Service | What we need |
| --- | --- |
| Mistral Large | `MISTRAL_API_KEY` from Mistral Studio. [Mistral setup](https://docs.mistral.ai/inference/quickstarts/send-your-first-request) |
| Langfuse | `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`, and `LANGFUSE_BASE_URL` for the project instance. [Langfuse setup](https://langfuse.com/docs/evaluation/get-started/offline) |
| ClickHouse | SQL endpoint and any database credentials required by the server. [ClickHouse connection setup](https://clickhouse.com/integrations/clickhouse_client) |
| Timestral | Local inference with public model weights needs no API key. [Timestral setup](https://github.com/mistralai/timestral) |

Keep credentials in local environment variables or an untracked `.env` file.
