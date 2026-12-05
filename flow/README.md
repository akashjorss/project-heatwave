# Decision flow: plant agents, orchestrator, human approval

This folder runs one decision cycle per replay day (06:00 UTC, 14 June to 18 July 2026) and writes
`flow/out/advisories.json` for the dashboard. The window covers the June heatwave and the 14 July
public holiday, where the Timestral demand forecast is too high and the orchestrator corrects it.

## What happens in a cycle

1. **Situation (code).** `situation.py` reads the Timestral forecasts, the published day-ahead
   prices and the REMIT notices published before the cycle time. It computes the demand peak, a
   national tension level, and the derogation candidates: plants where a published environmental
   notice removes MW, counted per unit.
2. **Forecast review (Mistral Large, orchestrator; runs with `--pack` and `--simulate`).** Timestral is
   not tuned for public holidays. The orchestrator checks the calendar of the forecast days with
   the tool `get_calendar`. For a holiday or a bridge day it calls `get_day_type_effect`, which
   returns how demand on past days of that type compared with the same weekday one week before and
   after (measured on Energy-Charts load, only days before the cycle time). It then calls
   `apply_demand_correction(date, factor)`. Code rejects a factor outside the measured range. A day with fewer
   than 12 hours in the horizon is not corrected: the ratio is measured on whole days. The
   tension level and every later step use the corrected demand; the raw Timestral forecast is kept
   in `forecast_review.demand_before_review`.
3. **Plant agents (Mistral Large, one per plant in scope, same prompt).**
   - Before planning, the Saint-Laurent agent criticises the Timestral river flow forecast (with
     `--pack` and `--simulate`). Timestral sees one station and local rain, so it misses water
     arriving from upstream. The tool `check_flow_forecast` compares the forecast with measured flow
     at two upstream stations (K408001001, K418001010). If they moved by at least 3 percent in one
     day and the forecast does not contain that move, the agent calls `apply_flow_correction(shift_pct)`;
     code rejects a shift outside the measured range. Backtest of the rule on the 35 cycles, in code,
     before any agent run: day 1 to 2 error 1.48 to 1.14 m3/s, 8 cycles corrected, none made worse.
   - Saint-Laurent has a river forecast. Its agent gets the baseline (river heating if the power
     plan does not change) and a tool, `simulate_power_change(power_pct, start_hour_offset)`, that
     returns the counterfactual heating curve. It must lower power if the baseline breaks the limit,
     raise it if the plan is more conservative than needed, and verify its final choice with the
     tool. Code re-simulates the choice and rejects a setting that breaks the limit or wastes MW.
   - Plants with a published environmental reduction have no public river temperature in 2026, so
     no counterfactual is possible there. Their agent reads the plant's published rules and notices
     and states what a derogation would return.
4. **Orchestrator (Mistral Large).** It reads the demand forecast, prices, tension and plant
   reports, and decides which candidate plants get an ASN derogation request. Code only accepts
   plants from the candidate list, and none when tension is low.
5. **Human approval.** Each request is `PENDING_HUMAN_APPROVAL`. Both outcomes are precomputed:
   `branches.if_approved` re-runs the plant agents of the requested plants under the new rule,
   `branches.if_rejected` keeps the plans.
6. **Automatic checks (code).** Every number an agent writes must appear in its input or in a tool
   result; data freshness, forecast spread and the day-ahead gate are reported.

## Langfuse

- **One trace per cycle**, and one per stress test, grouped in one session per run
  (`meta.langfuse.session_id`). The trace name says what happened, for example
  `Decision cycle · 13 Jul 2026 · Timestral corrected on 2 days · 3 derogation requests`.
  Traces with a public holiday or a bridge day in the horizon carry the tag `public-holiday-in-horizon`.
- **Inside a trace, six numbered steps:**
  `1 · Situation (code): demand, prices, outages`,
  `2 · Orchestrator criticises the Timestral demand forecast` (the name ends with
  `CORRECTED 13 Jul x 0.944, 14 Jul x 0.9` and the step is flagged Warning when a correction is made,
  or with `nothing to correct`),
  `3 · Plant agents report (one per plant, same agent)`,
  `4 · Orchestrator decides on derogation requests`,
  `5 · If the operator approves: plant agents re-plan`,
  `6 · Evaluation by a Mistral judge`.
  Repeated Mistral calls of one agent share one name (`Mistral Large · orchestrator as forecast critic`,
  `Mistral Large · plant agent`), tools are named `Tool · get_calendar`, `Tool · get_day_type_effect`,
  `Tool · apply_demand_correction · 2026-07-14 x 0.9`, `Tool · simulate_power_change`; arguments and
  results are in each span's input and output.
- **The trace output** tells the cycle in order: forecast critique, grid situation, Saint-Laurent,
  the orchestrator's decision, what waits for the operator.
- **Prompts** are stored in Langfuse prompt management (`heatwave-plant-agent-counterfactual`,
  `heatwave-plant-agent-notices`, `heatwave-orchestrator`, `heatwave-orchestrator-review`, `heatwave-plant-agent-flow-review`, `heatwave-judge`); a changed prompt text
  creates a new version at the next run.
- **Scores on every cycle trace:**

  | Score | How it is computed |
  |---|---|
  | `asn_physics_compliance` | code re-simulates the Saint-Laurent setpoint: 1 if it meets the heating limit at q90 |
  | `numbers_grounded` | 1 if every number in agent text appears in its input or a tool result |
  | `derogation_requests_valid` | 1 if requests are only for candidate plants, and none when tension is low |
  | `setpoint_decided_by_agent` | 0 if code had to set the setpoint after the agent failed validation |
  | `demand_band_coverage_24h`, `river_temp_band_coverage_24h` | hindsight: share of the next 24 hourly actuals inside the Timestral q10 to q90 band |
  | `forecast_corrections_by_orchestrator` | number of days the orchestrator corrected in the forecast review |
  | `demand_error_before_review_mw`, `demand_error_after_review_mw` | hindsight: mean absolute error of the demand median on the corrected days, before and after the review |
  | `forecast_review_gain_pct` | hindsight: share of that error removed by the review (negative if the review made it worse) |
  | `flow_error_before_review_m3s`, `flow_error_after_review_m3s` | hindsight: mean absolute error of the flow median before and after the plant agent's correction, on cycles with a correction |
  | `uncertainty_tradeoff_score` | Mistral Large as judge, 0.25 per criterion: cites q50 and q90, quantifies the stakes, states unknowns, defers to a human |

- **Human decision:** `flow/record_decision.py --request-id <id> --decision approved|rejected` writes
  the score `hitl_decision` on the cycle's trace and a line in `flow/out/decisions.jsonl`.
- **Each cycle's output** carries `trace.langfuse_url`, a direct link for the dashboard.
- **Check it:** `.venv/bin/python flow/verify_langfuse.py` fetches every trace of the last run and
  checks structure, tokens, prompts and scores.
- **Cost** is not shown: the Langfuse project has no price set for `mistral-large-4`. Tokens and
  latency are recorded.

## Run

```bash
.venv/bin/python flow/run_flow.py --simulate 2026-07-13  # one live simulation with forecast review (about 2.5 min)
.venv/bin/python flow/run_flow.py --pack --from 2026-06-14 --to 2026-07-18 --stress   # full replay with forecast review
.venv/bin/python flow/run_flow.py --days 2026-06-24      # one cycle from the dashboard forecast file, no review
.venv/bin/python flow/to_dashboard.py                    # reshape the raw output for the dashboard
.venv/bin/python flow/situation.py                       # code-only table, no Mistral call
```

Needs `MISTRAL_API_KEY`, the `LANGFUSE_*` keys and the ClickHouse team login in `.env`.
Existing cycles in the output file are kept and replaced one by one, so a partial rerun is safe.

## Output: what is new compared with the first advisories file

All earlier keys are kept (`plant_reports`, `prescription`, `critic`, `headline`, `risk_level`,
`trace`). New keys per cycle:

| Key | Content |
|---|---|
| `forecast_review` | the orchestrator's review of the demand forecast: `calendar`, `corrections` (date, factor, evidence), `demand_before_review`, `hindsight` (error before and after), `summary` |
| `flow_forecast_review` | the Saint-Laurent agent's check of the river flow forecast: `verdict`, `correction` (shift in percent, or null), `evidence` (flows at the forecast station and upstream), `flow_before_review`, `hindsight` |
| `demand_forecast_used` | the hourly demand quantiles after the review, used by every later step |
| `trace.langfuse_url` | direct link to the cycle's trace |
| `tension` | level (LOW, ELEVATED, HIGH), the demand and price figures behind it, MW offline for environmental reasons |
| `derogation_candidates` | per plant: units, MW that would return now, at the demand peak and at most over 72 h, notice ids |
| `prescription.derogation_requests` | the orchestrator's requests: plant, units, `recoverable_mw` (most MW returned within 72 h), `recoverable_mw_at_demand_peak`, window, rationale, status |
| `branches.<request_id>` | `if_approved` and `if_rejected`, each with a headline, the plant action and the plant agent's report |
| `approval_summary` | effect if every request is approved |
| `plant_reports[0].decision` | Saint-Laurent setpoint chosen by its agent, verified by code |
| `plant_reports[0].counterfactuals_tested` | each simulation the agent ran |
| `plant_reports[0].curves` | hourly power, heating and downstream temperature for the baseline and the decision |
| `critic` | now automatic checks by code, same shape as before |
| top-level `stress_test` | labelled what-if for Saint-Laurent (flow at 40 percent): the agent cuts power, then raises it under a granted derogation |

## Project choices (all in `config.yaml`)

- **Tension rule.** Thresholds on the published day-ahead peak price and the forecast q90 demand
  peak, chosen on this replay window. Not regulatory.
- **Heat balance at Saint-Laurent.** `heating = 15.8 x (MW / 1830) / flow`, calibrated on EDF's
  reported 2025 peak heating; simulated, not verified. The limit, 1.0 degC as a daily mean, is from
  EDF open data.
- **Stress test.** Flow factor 0.4 and a relaxed limit of 1.5 degC are illustrative.

## What the real data shows

Saint-Laurent stays within its limit in every cycle (about 0.5 degC of heating against 1.0), so its
agent keeps full power. The derogation requests concern other plants, where EDF published
environmental reductions from 22 June 2026 (Golfech, Bugey, Saint-Alban, Nogent, Chooz).

On 13 July 2026 (a bridge day before Bastille Day) Timestral's demand median is about 3,000 MW too
high for 13 July and about 4,400 MW too high for 14 July. In the simulation of that day the
orchestrator scaled the two days by 0.944 and 0.9, and the error on those days fell from 3,846 MW
to 1,574 MW.

## Files

- `run_flow.py`: the flow. `forecast_review.py`: French calendar, the review tools, and cycles built from
  the forecast pack in `forecasts/`. `to_dashboard.py`: reshapes its raw output. `record_decision.py`, `verify_langfuse.py`: see Langfuse.
  `situation.py`: tension and candidates. `national.py`: fleet
  availability from REMIT notices as known at a given time.
- `data/upstream_flow.pkl`: daily flow at the forecast station and the two upstream stations (Hub'Eau, from ClickHouse).
- `load_data.py`, `load_nuclear.py`, `load_limits.py`: rebuild `data/` from ClickHouse (series and REMIT
  notices to the end of July 2026, fleet, thermal limits).
- `config.yaml`: thresholds, constants, model settings.
