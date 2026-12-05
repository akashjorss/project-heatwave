# Demo video script, open-track version: draft v2

This matches the accurate cut in `video/` (`video/out/heatwave-accurate-silent.mp4`, 3:06). The earlier cut,
`heatwave-draft-silent.mp4`, differs only in the data scene, which still shows placeholders. Each scene is its own animated
page, not a slide; the deck is kept for the live pitch. The lines below are the voice-over, word for word from
`video/script.json`. To change a line, edit it there and re-run `video/build.py`. Scenes key their animation to
words in their line, so keep those words or update the scene; the build fails loudly if a word is missing.
The Track 3 version is in `video-script.md`.

**Story:** the June 2026 heatwave and the reactors it took offline → why a river-cooled plant has to cut →
Golfech's limit and its summer of stops → it's getting worse → the cut always comes late → what we built →
how it works (forecast, physics, agents) → a replay → what we got wrong → where it's all recorded.

**Status:**
- **Silent for now.** Piper TTS didn't install here (PyPI downloads ran at about 58 KB/s), so the lines are burned
  in as captions, at 2.7 words a second. With a voice, `build.py` times every scene to the recording instead.
- The **2:07 replay is a real run** (Timestral-209M, `heatwave/physics.py`), data as of 18 July 2022 23:00 UTC,
  from `docs/video_data/` (commit fb089de). The measured river stayed inside the forecast range 44 of 48 hours
  (mean error 0.27 °C); the agent held full power at a 34 % breach risk (it cuts from 38 %) and flagged it for a person.
- The **2:33 backtest** is real data: hourly RTE demand for July 2022, the week-earlier baseline, and our first
  replay's real forecast (Timestral-209M, holiday feature off), which missed 14 July by 9.3 GW. Demand was up to
  8.7 GW below the same hour a week earlier.
- The **0:45 summer scene** draws Golfech unit 2's hourly available power reconstructed from EDF REMIT notices.
  REMIT also shows unit 1 in a planned outage (0 MW) from 8 May 2026, so the site produced nothing during stop 2.
- The **data scene** shows what was measured: 2.9 s for the database, Timestral and physics steps (LLM calls not timed),
  and asn_physics_compliance 0.70. Cost, tokens and the critic's score need one live Mistral + Langfuse run, and
  the scene says so.
- Everything in `[brackets]` is a placeholder. No placeholder number is spoken.

---

| Time | Scene (page) | Screen | Voice-over |
|---|---|---|---|
| 0:00 | heat | "June 2026" and the 24 June record; the red-alert gauge passes half of 96 departments; France warms, three rivers turn warm, and Nogent-sur-Seine, Bugey and Golfech go OFFLINE as each river is named | June 2026. A record heatwave hits France. On the twenty-fourth, the country has its hottest day on record, and more than half of it is on red alert. Rivers warm, and reactors go offline: on the Seine, on the Rhône, on the Garonne. |
| 0:19 | opener | The physics drawing draws itself: river, site and towers in close-up, pull back to the plan and the ΔT formula, the model stack lifts, then the full sheet | Each of these plants is cooled by a river: it takes water in and gives it back warmer. How much warmer depends on its power, and on how much water the river carries. |
| 0:33 | limit | The Garonne flows past Golfech; the plume warms the river; 28 °C counts up; the ΔT ≤ 1.25 °C dimension draws | Downstream of Golfech, on the Garonne, the river must stay under twenty-eight degrees. And the plant may warm it by one and a quarter degrees, at most. |
| 0:45 | summer | Golfech unit 2's real hourly available power (EDF REMIT), 15 June – early August 2026, a playhead counts the stops; stop 2 isolated, site output 0 MW | At Golfech, unit two stopped three times in five weeks to stay under that limit. During the second stop, the whole site produced nothing. |
| 0:56 | climate | 40 summers around Golfech wipe in with a year counter; the 1979–88 and 2009–18 means and +2.0 °C | And this is not a one-off. Around Golfech, summers are about two degrees warmer than in the nineteen-eighties. |
| 1:05 | physicsB | Camera pushes into Detail B, which redraws: dispatch lag, ramp-down, thermal lag | And the cut always comes late. An order takes an hour to start, power comes down over hours, and the river lags behind. Wait until it reads twenty-eight degrees, and you are already late. |
| 1:20 | title | The Heatwave mark builds, steps up; a forecast range opens and crosses 28 °C; power steps down a day ahead and the range drops under the line | We're team Heatwave. We forecast French rivers a day or two ahead, so a plant can plan its power cut before the river passes the limit. |
| 1:32 | pipeline | Four series draw as they're named and open into ranges together; the physics engine takes temperature and flow; schedules A, B, C each recompute the downstream range against 28 °C | Timestral forecasts what nobody controls: the river's temperature and flow upstream, national demand, and prices, each with a range. A physics engine works out the temperature downstream, for any power schedule we try. |
| 1:47 | agents | Three plants arrive on their rivers; SQL, Timestral and Physics light up on their words; PlantReports travel to the coordinator; demand and price feed in; the critic ticks its checks; a cursor clicks Approve; a Langfuse trace records each step underneath | One agent per plant watches its own river: it queries ClickHouse, calls Timestral, and runs the physics. A national coordinator on Mistral Large 4 weighs their reports against demand and prices. A critic looks for what could be wrong. And nothing happens until a person approves. |
| 2:07 | run | **Real run.** 18 July 2022, 23:00 UTC: the future is hatched; the PlantReport types in; Timestral's 48 h range opens; what really happened draws over it (inside 44 h of 48); downstream at full power against the 28 °C daily-mean limit; the agent holds 100 % and flags it for a person | A real replay: Golfech, the eighteenth of July 2022, using only what was known that night. Timestral forecasts the river for two days, and what really happened stayed inside its range for forty-four hours out of forty-eight. Downstream, the daily mean sits right at the limit, a one-in-three risk. The agent holds full power, flags it, and leaves the call to a person. |
| 2:33 | backtest | **Real RTE data.** July 2022 hourly demand against the week-earlier baseline; our first replay's real forecast; the camera pushes in on 14 July and the 9.3 GW miss; it pulls back as the critic's calendar check ticks | We replay the whole heatwave against a baseline, the same hour a week earlier, and we keep our misses. On Bastille Day, demand fell by up to nine gigawatts, and our first replay missed it. Now the critic checks the calendar. |
| 2:51 | stack | ClickHouse tables with rows streaming in (the forecast and decision tables light up on their words); the Langfuse trace of one run; measured time 2.9 s; asn_physics_compliance 0.70, the critic's score marked as needing a live run | Every forecast and every decision lands in ClickHouse, and every run is traced in Langfuse, step by step, and scored. |
| 3:01 | end | The wave draws in under the bar; "See the river coming." | Heatwave. See the river coming. |

Once the backtest has real numbers, the 2:27 line can carry one of them, for example "it flagged [__] of [__] hours
over 28 °C, [__] hours ahead".

## Sources on screen

- Heat scene: Météo-France and EDF, via [Euronews, 25 June 2026](https://www.euronews.com/2026/06/25/france-takes-nuclear-reactors-offline-amid-record-heatwave).
- Summer scene: EDF REMIT notices for Golfech units 1 and 2 (`docs/video_data/`), AFP via Connaissance des énergies
  (27 and 30 July 2026) and Euronews (13 July 2026).
- Heat scene map: Natural Earth (public domain), 1:50m countries and 1:10m rivers.
- Backtest scene: RTE éCO2mix national consumption (`eco2mix-national-cons-def`), hourly, Paris time.
- Climate scene: our query on `weatherbench_hourly` (2 m temperature, cell centred at 42.2° N 0° E).

---

## Before the final cut

- [ ] Optional: a screen capture of the live control room for the replay.
- [ ] Fill every `[bracket]` from that run and the backtest (the replay's power and the stack scene's cost, latency, tokens and scores).
- [ ] Record the voice: a team member, or Piper once it installs (`video/README.md`). Then drop the captions by building without `--silent`.
- [ ] Say what was built before the event and what was built today (rule 6), in the voice-over or on screen.
- [ ] Check the facts in the hook (the 24 June record, more than half of 96 departments on red alert, the three plants, the 28 °C and 1.25 °C limits, the three stops in summer 2026) against the sources above.
