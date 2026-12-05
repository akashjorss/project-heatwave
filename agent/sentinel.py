"""Plant-level River Sentinel agent."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from typing import Any
from collections.abc import Mapping

from heatwave.physics import PLANTS, ForecastStep, compute_carnot_max_pct, find_optimal_schedule
from heatwave.registry import check_french_holidays
from heatwave.rules import (
    PLANT_KEY_TO_EDF_CENTRALE,
    compute_site_remit_ceiling_mw,
    is_epex_day_ahead,
    resolve_plant_rules,
)

from .connection import AgentConnections
from .regulatory_rules import RegulatoryRuleBook

SYSTEM_PROMPT = """Tu es River Sentinel, l'agent d'analyse d'un site pour Project Heatwave.
Analyse uniquement le contexte fourni et prépare un rapport factuel pour l'orchestrateur.
Le champ official_deterministic_rules (issu de heatwave/rules.py et du jeu officiel EDF/ASN)
fournit les seuils légaux résolus de façon déterministe (NORMAL et CCE, moyenne journalière 24h
ou max horaire) ainsi que les options physiques (flat Day-Ahead et modulation solaire midi).
Le champ demo_regulatory_rules contient des règles complémentaires extraites d'un fichier de
démonstration non validées par un expert ; présente-les comme des références préliminaires.
N'invente jamais de mesure, de prévision, de règle, de calcul ou de source.
Les prévisions et calculs physiques proviennent des outils déterministes; tu ne les recalcules pas.
Distingue observations, prévisions, hypothèses et résultats calculés. Vérifie les unités,
horodatages, sources et limites applicables. Si les données essentielles manquent, dis-le
clairement. Propose des options à examiner (q90 vs q50), jamais des ordres opérationnels.
Toute action exige une validation humaine."""


def _as_iso_utc(as_of: str | date | datetime) -> str:
    if isinstance(as_of, datetime):
        return as_of.isoformat()
    if isinstance(as_of, date):
        return f"{as_of.isoformat()}T00:00:00Z"
    return as_of


def _build_deterministic_plant_bundle(
    plant_key: str,
    as_of: str | date | datetime,
    plant_context: Mapping[str, Any],
) -> dict[str, Any]:
    """Resolve official EDF/ASN rules, REMIT ceiling, EPEX gate, holidays, and optional physics."""
    as_of_iso = _as_iso_utc(as_of)
    bundle: dict[str, Any] = {
        "french_holidays_next_48h": check_french_holidays(as_of_iso, horizon_h=48),
    }
    if plant_key not in PLANT_KEY_TO_EDF_CENTRALE:
        return bundle

    temp_ctx = plant_context.get("river_temperature_c") or plant_context.get("observations") or {}
    t_up = temp_ctx.get("q50") if isinstance(temp_ctx, Mapping) else None
    if t_up is None and isinstance(temp_ctx, Mapping):
        t_up = temp_ctx.get("temperature_c")
    flow = plant_context.get("flow_m3s")
    if isinstance(flow, Mapping):
        flow = flow.get("q10") or flow.get("q50")

    resolved = resolve_plant_rules(
        plant_key,
        as_of_iso,
        t_up_c=float(t_up) if t_up is not None else None,
        flow_m3s=float(flow) if flow is not None else None,
    )
    bundle["official_deterministic_rules"] = resolved.to_dict()

    as_of_dt = datetime.fromisoformat(as_of_iso.replace("Z", "+00:00"))
    bundle["epex_day_ahead_open_for_h14"] = is_epex_day_ahead(as_of_dt, as_of_dt + timedelta(hours=14))

    notices = plant_context.get("active_edf_notices")
    if isinstance(notices, list):
        bundle["remit_site_ceiling"] = compute_site_remit_ceiling_mw(plant_key, notices, as_of_iso)

    raw_steps = plant_context.get("forecast_steps")
    if raw_steps and plant_key in PLANTS:
        plant = PLANTS[plant_key]
        steps = [
            ForecastStep(
                step=int(s.get("step", i + 1)),
                h=int(s.get("h", i + 1)),
                temp_q10=float(s["temp_q10"]),
                temp_q50=float(s["temp_q50"]),
                temp_q90=float(s["temp_q90"]),
                flow_q10=float(s["flow_q10"]),
                flow_q50=float(s["flow_q50"]),
                flow_q90=float(s["flow_q90"]),
                price_q50=float(s.get("price_q50", 250.0)),
                air_temp_c=float(s.get("air_temp_c", 32.0)),
                timestamp=s.get("timestamp"),
            )
            for i, s in enumerate(raw_steps)
        ]
        avail_mw = bundle.get("remit_site_ceiling", {}).get("available_mw")
        cap0 = compute_carnot_max_pct(steps[0].temp_q50, steps[0].air_temp_c)
        phys = find_optimal_schedule(
            cur_idx=0,
            forecast=steps,
            cur_elec_pct=cap0,
            cur_therm_pct=cap0,
            cur_delay_h=0,
            cur_target_pct=100.0,
            scheduled_orders=[],
            plant=plant,
            available_mw_override=avail_mw if avail_mw else None,
            as_of_utc=as_of_iso,
        )
        bundle["physics_schedule_options"] = {k: v for k, v in phys.items() if k != "recommended_trajectory"}

    return bundle


class RiverSentinel:
    """Analyze context and attach deterministic official ASN/EDF rules + date-filtered demo rules."""

    def __init__(
        self,
        connections: AgentConnections,
        rule_book: RegulatoryRuleBook | None = None,
    ) -> None:
        self.connections = connections
        self.rule_book = rule_book or RegulatoryRuleBook()

    def analyze(self, plant_context: Mapping[str, Any]) -> str:
        plant_key = plant_context.get("plant_key")
        if not isinstance(plant_key, str) or not plant_key.strip():
            raise ValueError("plant_context doit contenir un plant_key non vide.")
        as_of = plant_context.get("as_of_utc")
        if not isinstance(as_of, (str, date, datetime)):
            raise ValueError("plant_context doit contenir un as_of_utc valide.")

        det_bundle = _build_deterministic_plant_bundle(plant_key, as_of, plant_context)
        context_with_rules = {
            **plant_context,
            **det_bundle,
            "demo_regulatory_rules": self.rule_book.for_plant(plant_key, as_of),
        }
        context_json = json.dumps(context_with_rules, ensure_ascii=False, sort_keys=True)
        with self.connections.langfuse.start_as_current_observation(
            name=f"river-sentinel.{plant_key}",
            as_type="agent",
            input=context_json,
        ) as observation:
            report = self.connections.complete(
                name="river-sentinel-analysis",
                system_prompt=SYSTEM_PROMPT,
                user_input=context_json,
            )
            observation.update(output=report)
            return report
