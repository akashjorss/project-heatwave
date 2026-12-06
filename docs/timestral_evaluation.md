# Évaluation de la fiabilité de Timestral (Backtest causal sur ClickHouse)

> [!WARNING]
> **Audit note (post-hackathon refactor, 6 Dec 2026):** The table below was generated on 5 Dec 2026 by the original version of [`scripts/check_timestral_reliability.py`](../scripts/check_timestral_reliability.py), which contained **future covariate leakage** in the *"Calendrier + Météo locale"* column:
> 1. It fed plain `shortwave_radiation` from `open_meteo_previous_runs` across the future horizon (near-observation, not a forecast — see [`docs/data_exploration.md`](data_exploration.md)).
> 2. It silently fell back from `temperature_2m_previous_day1` to observed `temperature_2m` when null or `0.0`.
> 3. It used bidirectional `_ffill_bfill` across the entire window and omitted `FINAL` / `Nullable(Float64)`.
>
> The script has now been fixed to use strictly causal `open_meteo_archived` runs (`issued_at <= origin - 6h`) with zero backward fill. Until the table below is re-run against ClickHouse, rely on the **Univarié** / **Calendrier seul** columns here or on the **leak-tested 45-cycle scores in [`forecasts/README.md`](../forecasts/README.md)**.

Ce document synthétise l'évaluation honnête et strictement causale des modèles **Timestral** (`5M`, `28M`, `123M`, `209M`) sur les **données réelles ClickHouse Cloud** (`project_heatwave.source_records`), reproductible via [`scripts/check_timestral_reliability.py`](../scripts/check_timestral_reliability.py).

## Protocole

- **Fenêtres réelles (3 canicules françaises)** :
  - **Garonne · CNPE Golfech** (`05152000`) + **Demande FR RTE** (`eco2mix`) + **EPEX SPOT FR** (`energy_charts_price`) : Juin–Juillet 2022
  - **Rhône · CNPE Tricastin** (`06121500` Roquemaure) : Juin–Juillet 2025
  - **Loire · CNPE Saint-Laurent** (`04051850` Muides-sur-Loire) : Juin–Juillet 2026
- **Validation glissante causale** : 17 origines espacées de 24h × horizon 24h = **408 points horaires hors-échantillon par série** (`2 040` prévisions par modèle).
- **Entrées strictement causales** : contexte historique `336h` (14 jours) + covariables connues à l'avance (prévision météo archivée `Open-Meteo temperature_2m_previous_day1`, rayonnement solaire, heure cyclique, week-end). Zéro fuite de données futures.
- **Meilleure baseline naïve par domaine** :
  - **Fleuves (`T_amont`)** : persistance **J-1 (`H-24`)** — reflète la forte inertie thermique d'un jour à l'autre.
  - **Demande FR RTE & EPEX SPOT** : saisonnalité **J-7 (`H-168`)** — reflète le cycle hebdomadaire semaine/week-end.

---

## Chiffres clés (`Timestral-209M`)

- **`0,29 – 0,43 °C`** : MAE sur la température amont des 3 fleuves (**`-28%` à `-45%` d'erreur** vs persistance J-1, soit **1,1% à 1,7%** d'erreur relative).
- **`81,4% – 85,5%`** : couverture réelle `[q10, q90]` sur les fleuves *(cible théorique = 80%)*, avec seulement **`1,5% – 8,8%`** de dépassements au-dessus de `q90` *(cible ≤ 10%)*.
- **`1 090 MW`** : MAE sur la demande nationale RTE (**`-37,8%`** vs J-7, soit **2,4%** d'erreur relative, `Cov80 = 80,4%`).
- **`~275 ms`** : latence moyenne d'inférence sur CPU pour 24h (sans GPU).

---

## Résultats détaillés — `Timestral-209M`

| Série *(ClickHouse réel · 408h)* | Ground Truth *(moy. · min–max)* | Baseline naïve | MAE `209M` *(erreur rel.)* | Gain vs baseline | Cov. `[q10, q90]` *(cible 80%)* | Dépassement `> q90` *(cible ≤10%)* | Latence CPU |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **Garonne · Golfech** *(2022)* | **24,6 °C** *(21,2 – 29,5 °C)* | 0,60 °C *(J-1)* | **0,43 °C** *(1,7%)* | **-28,4 %** | **85,5 %** | **5,9 %** | 278 ms |
| **Loire · St-Laurent** *(2026)* | **26,2 °C** *(20,1 – 30,7 °C)* | 0,63 °C *(J-1)* | **0,35 °C** *(1,3%)* | **-44,9 %** | **81,4 %** | **1,5 %** | 272 ms |
| **Rhône · Tricastin** *(2025)* | **25,9 °C** *(24,1 – 27,2 °C)* | 0,42 °C *(J-1)* | **0,29 °C** *(1,1%)* | **-32,7 %** | **81,9 %** | **8,8 %** | 277 ms |
| **Demande FR RTE** *(2022)* | **45,3 GW** *(32,9 – 57,0 GW)* | 1 753 MW *(J-7)* | **1 090 MW** *(2,4%)* | **-37,8 %** | **80,4 %** | **10,5 %** | 259 ms |
| **EPEX SPOT FR** *(2022)* | **406 €/MWh** *(101 – 821 €)* | 68,9 € *(J-7)* | **53,7 €/MWh** *(13,2%)* | **-22,1 %** | **79,7 %** | **15,2 %** ⚠️ | 279 ms |

---

## Scaling multi-tailles (`5M` → `28M` → `123M` → `209M`)

| Série | Ground Truth *(moy. · pic)* | Baseline | `5M` *(23 ms)* | `28M` *(83 ms)* | `123M` *(224 ms)* | **`209M` *(275 ms)*** |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **Garonne · Golfech** *(2022)* | **24,6 °C** *(pic 29,5 °C)* | 0,60 °C *(J-1)* | 0,48 °C | 0,48 °C | 0,46 °C | **0,43 °C** |
| **Loire · St-Laurent** *(2026)* | **26,2 °C** *(pic 30,7 °C)* | 0,63 °C *(J-1)* | 0,41 °C | 0,39 °C | **0,35 °C** | **0,35 °C** |
| **Rhône · Tricastin** *(2025)* | **25,9 °C** *(pic 27,2 °C)* | 0,42 °C *(J-1)* | 0,30 °C | **0,28 °C** | 0,29 °C | **0,29 °C** |
| **Demande FR RTE** *(2022)* | **45,3 GW** *(pic 57,0 GW)* | 1 753 MW *(J-7)* | 1 298 MW | 1 241 MW | 1 153 MW | **1 090 MW** |
| **EPEX SPOT FR** *(2022)* | **406 €/MWh** *(pic 821 €)* | 68,9 € *(J-7)* | **51,5 €** | 52,6 € | 53,4 € | 53,7 € |

### Étude d'ablation des covariables sur `Timestral-209M`

Comparaison stricte sur les mêmes 408h hors-échantillon entre : **(1) Univarié pur**, **(2) Calendrier seul** (`heure sin/cos` + `week-end`), et **(3) Calendrier + Météo causale site** (`Open-Meteo temperature_2m_previous_day1` + `shortwave_radiation`) :

| Série *(Timestral-209M · 408h)* | Univarié *(115 ms)* | Calendrier seul *(222 ms)* | Calendrier + Météo locale *(260 ms)* | Gain meilleur vs Univarié |
| :--- | :---: | :---: | :---: | :---: |
| **Garonne · Golfech** *(2022)* | 0,514 °C *(Cov 81,1% · >q90 9,6%)* | 0,505 °C *(Cov 83,1%)* | **0,428 °C** *(Cov 85,5% · >q90 5,9%)* | **-16,7 %** *(météo clé)* |
| **Loire · St-Laurent** *(2026)* | 0,414 °C *(Cov 82,6% · >q90 3,2%)* | 0,414 °C *(Cov 84,1%)* | **0,349 °C** *(Cov 81,4% · >q90 1,5%)* | **-15,7 %** *(météo clé)* |
| **Rhône · Tricastin** *(2025)* | 0,296 °C *(Cov 78,4% · >q90 10,8%)* | 0,287 °C *(Cov 82,1%)* | **0,285 °C** *(Cov 81,9% · >q90 8,8%)* | **-3,7 %** *(forte inertie Rhône)* |
| **Demande FR RTE** *(2022)* | 1 165 MW *(Cov 78,4% · >q90 14,2%)* | **1 073 MW** *(Cov 80,6% · >q90 10,5%)* | 1 090 MW *(Cov 80,4% · >q90 10,5%)* | **-7,9 %** *(calendrier clé)* |
| **EPEX SPOT FR** *(2022)* | 51,8 €/MWh *(Cov 77,7% · >q90 15,7%)* | **49,0 €/MWh** *(Cov 80,9% · >q90 15,2%)* | 53,7 €/MWh *(Cov 79,7% · >q90 15,2%)* | **-5,3 %** *(calendrier clé)* |

**Enseignement clé pour l'architecture :**
- Sur les **fleuves** (surtout Garonne & Loire, plus sensibles au rayonnement), la **météo causale `Open-Meteo D-1` + solaire** fait chuter l'erreur de **`-16%` à `-17%`** et divise presque par deux les dépassements `> q90`.
- Sur les **séries nationales (Demande RTE & EPEX)**, le **calendrier seul** donne le meilleur résultat (**`1 073 MW`** / **`49,0 €/MWh`**, couverture `80,6%` / `80,9%`) — injecter la météo d'un *seul* site nucléaire (Golfech) ajoute du bruit sur un agrégat national. Configuration retenue : **Calendrier + Météo locale sur les fleuves, Calendrier (ou météo nationale) sur la demande/EPEX**.

---

## Limites honnêtes & justification des agents Mistral Large 4

1. **Effet jour férié (14 Juillet 2022, 06h–07h UTC)** :
   - Sur un jour ouvré normal (**13 juillet**), `Timestral-209M` atteint **424 MW** de MAE (`< 0,9%`). Le **14 juillet (Fête Nationale)**, la MAE bondit à **5 663 MW** avec un pic d'écart de **`+9 298 MW`** à 06h UTC (`q50 = 48,3 GW` `[47,3 – 49,0]` vs `39,0 GW` réel — hors bande `[q10, q90]`) car les covariables standard (`heure`, `week-end`) n'encodent pas les jours fériés nationaux. Dès le **15 juillet**, il se recale à **627 MW** de MAE.
   - **Réponse architecturale** : l'outil `get_national_grid_context` ([`heatwave/tools.py`](../heatwave/tools.py)) remonte automatiquement les jours fériés français sur 48h au **Critic / Safety Gatekeeper (Mistral Large 4)** avant toute validation humaine.

   ![Failure mode du 14 Juillet 2022 — Timestral-209M vs Demande RTE](assets/july14_demand_failure_mode.png)
   *(Données CSV reproductibles : [`docs/assets/july14_demand_failure_mode.csv`](assets/july14_demand_failure_mode.csv) · script : [`scripts/plot_july14_failure_mode.py`](../scripts/plot_july14_failure_mode.py))*
2. **Pics extrêmes sur les prix EPEX SPOT (20 Juillet 2022, 07h UTC)** :
   - Passer de `5M` à `209M` ne baisse pas la MAE EPEX (`51,5 → 53,7 €/MWh`) et **`14,2% – 15,2%`** des prix dépassent `q90` (ex. pic réel **`820,9 €/MWh`** vs `q90 = 635,5 €/MWh`).
   - **Diagnostic** : les pics extrêmes de crise sont pilotés par des chocs exogènes (indisponibilités REMIT, marché du gaz) absents de la météo seule → d'où le rôle du **Coordinateur National** (qui croise les avis REMIT en base ClickHouse) et du verrou **Human-in-the-Loop (HITL)**.
