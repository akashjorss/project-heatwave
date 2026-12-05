# Project Heatwave

Mistral × ClickHouse hackathon project. Replay a French heatwave, forecast the next 24 hours of electricity demand, and show when peak demand coincides with publicly reported heat-related reductions in nuclear generation.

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
        Store observations, issue times, and results
                          |
                          v
                     Timestral
        Forecast hourly demand and uncertainty bands
                          |
                          v
                   Mistral Large <--- EDF notices from ClickHouse
        Summarize the forecast alongside reported reductions

Langfuse traces the ClickHouse queries and both model calls.
```

### State at each forecast time

| | Data |
| --- | --- |
| Observed so far | Electricity demand, air temperature, and river temperature where measured |
| Available for the next 24 hours | Weather forecasts issued by the forecast time and calendar features |
| Predicted | Hourly electricity demand in MW, with a median and uncertainty band |
| Reported events | Heat-related generation reductions from EDF notices, shown as published |

For the replay, use only measurements, forecasts, and notices available at the time. Compare Timestral with demand at the same hour one week earlier. The first demo uses reported generation reductions. A reduction forecast depends on finding enough historical events with matching river measurements.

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
