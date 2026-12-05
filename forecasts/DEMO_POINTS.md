# Demo points: what Timestral did on the June 2026 heatwave

All figures are measured on real data (ClickHouse, 10 June to 24 July 2026, 45 daily
forecasts per series, nothing from the future used). Files: this folder.

## The headline results

1. **Four days of warning.** On 17 June, Timestral gave a 72% chance that the Loire would pass
   28 C on 21 June (forecast 28.9 C, band 26.8 to 30.7). It did: 28.2 C.
2. **Clean alerts.** Next-day alerts for "Loire above 28 C" caught 7 of 7 hot days with zero
   false alarms over 45 days. Two days ahead: still 7 of 7, with 4 false alarms.
3. **The peak day, called early.** Forecasts issued 20, 21 and 22 June all put the peak on
   25 June, which is when it happened (30.4 C daily mean, 33.3 C hourly).
4. **Three times better than the naive forecast at one week.** River error 1.0 C against
   3.0 C at day 7, and 0.28 C against 0.63 C at day 1.
5. **National demand peaks within 0.2 to 3.1% through the heatwave.** 24 June: 57.6 GW
   forecast, 58.6 GW actual. On par with RTE's operational forecast (634 MW against 668 MW
   on the same hours).
6. **Price a third better than naive.** 15.4 against 22.9 EUR/MWh for the next day. Feeding
   it the outages EDF had announced improves heatwave days by 25%.
7. **River flow at half the naive error.** 3.5 against 7.2 m3/s at day 7.

## The Saint-Laurent call

During the heatwave the Loire reached 33 C. The system's verdict for Saint-Laurent: keep
running. Its rule limits how much the plant heats the river (1 C), and the forecast heating
was 0.5 C. That is what EDF did: Saint-Laurent stayed online, while Golfech, which has an
absolute 28 C river cap, stopped on 22 June.

A blanket 28 C rule would have taken Saint-Laurent's 1,830 MW offline for the 7 days the
Loire was above 28 C: about 307 GWh, worth about 35 million EUR at day-ahead prices, in the
week prices peaked at 313 EUR/MWh.

## Stress scenario (a what-if, to show the prescription at work)

Same heatwave, half the river flow: Saint-Laurent breaches its heating limit on 22 of the
45 days and the physics engine prescribes power cuts for a human to approve. Present it as a
scenario, not as what happened.

## Known limits

- Demand: Timestral matches RTE's operational forecast; it does not beat it.
- Price: the forecast does not catch the 313 EUR/MWh peak of 24 June.
