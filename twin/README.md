# Heatwave control room (dashboard and plant twin)

One page with two views, built for the demo:

- **France map**: 12 regions coloured by their balance (production minus demand), main rivers, the 18 nuclear sites with their available share of installed power, and transfers from surplus to deficit regions. Click Saint-Laurent to open its twin.
- **Saint-Laurent B twin**: a 3D model of the plant on the Loire. A slider answers "what if the plant runs at X%".
- **Grouped by site**: the plant view carries small collapsed sections about that site (recommendation, regulation, EDF notices, checks, audit trail). Nothing sits on the right of the map.
- **Agent log** (top bar): every decision cycle with its inputs, actions by site, checks and trace, so decisions can be audited. Approval is asked only when a cycle requests a new change to plant output.
- **Live run** (off by default; open the page with `?live=1` to show "Run the agents live now" in the orchestrator strip): runs one real decision cycle for the day on screen through `flow/run_flow.py` (about 80 s, real Mistral calls) and links to its Langfuse session, where the trace appears while it runs. Needs the server and the `.venv`. The replay itself shows saved runs.
- **Copilotstral** (top bar): a question and answer chat on a small Mistral model (`mistral-small-latest`). It reads the same data as the screen at the current replay time. It is separate from the decision agents and takes no decisions.
- **Charts**: measured values stop at "now"; the Timestral forecast band runs ahead of it. The plant view shows the downstream temperature against the highest temperature the rule allows (upstream + 1.0 °C), the same forecast with the plant at a chosen output, and the Loire flow with rain upstream.

## Run

```bash
python3 twin/server.py
```

Open `http://127.0.0.1:8777/`. The server is plain Python (no packages): it serves the page and the Copilotstral endpoint (`/api/copilot`), and reads `MISTRAL_API_KEY` from the repository's `.env`. Or open the single offline file `dist/heatwave-control-room.html` (no server, no network). Rebuild it after any change:

```bash
python3 tools/build_html.py
```

Data sync (advisories from `flow/out/`, replay window and Timestral forecasts to 18 July, then the offline build): `.venv/bin/python twin/tools/sync_flow.py` from the repository root. `POST /api/decision` records Approve or Reject on a derogation request with `flow/record_decision.py` (Langfuse score and `flow/out/decisions.jsonl`).

Keys: space plays or pauses, Escape goes back to France, Shift+R clears the recorded decisions. URL options: `?view=twin`, `?i=250` (hour of the replay).

## What is measured, forecast, simulated

| Shown | Origin | Kind |
|---|---|---|
| Loire temperature | Hub'Eau station 04051850, Muides, about 6 km downstream | measured |
| Loire flow | Hub'Eau K435001010, Orléans, daily mean | measured |
| Regional and national demand, production | RTE éCO2mix | measured |
| Available power per plant | EDF outage notices as known at each hour (latest version published by then, cancelled ones dropped) | declared by EDF |
| Forecast bands | Timestral-209M, one cycle per day at 06:00 UTC, 72 h (`data/forecasts.json`) | forecast |
| River heating by the plant | `data/model.json`: 15.8 x (available MW / 1830) / flow, set to EDF's reported 2025 peak | simulated |
| Transfers between regions | surplus to nearest deficit regions, from the regional balance | simulated |
| Plume shape, outfall position, building heights | typical values, see `data/specs.json` (each entry says sourced or estimate) | illustrative |

Saint-Laurent's limit in EDF's open data is on river heating (1.0 °C daily mean), not on absolute temperature.

## Files

- `src/`: `index.html`, `style.css`, `app.js` (3D twin), `dash.js` (map, prescription, timeline).
- `tools/build_site.py`: OpenStreetMap footprints and the IGN orthophoto to `assets/site.json` and `assets/ground.jpg` (IGN pixelates the plant, so that area is synthesised).
- `tools/build_html.py`: bundles everything into `dist/heatwave-control-room.html`.
- `data/`: `replay.json`, `national.json`, `forecasts.json`, `advisories.json`, `model.json`, `specs.json`.
- `ref/`: reference photos with credits.

Design: the scene (map or 3D plant) fills the screen and dark glass panels float over it. The map is static on purpose; in the plant view only steam and water move.

Credits: map data © OpenStreetMap contributors (ODbL); orthophoto © IGN (Licence Ouverte 2.0); regions from france-geojson; rivers from Natural Earth; three.js (MIT).
