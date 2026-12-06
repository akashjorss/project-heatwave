"""National Fleet Orchestrator for site reports and grid context."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from heatwave.physics import PLANTS
from heatwave.registry import check_french_holidays
from heatwave.rules import DeterministicCriticResult, run_deterministic_critic

from .connection import AgentConnections
from .sentinel import RiverSentinel

SYSTEM_PROMPT = """Tu es Fleet Orchestrator, l'orchestrateur national de Project Heatwave.
À partir des rapports River Sentinel, des règles officielles EDF/ASN résolues de façon
déterministe et du contexte réseau fournis, prépare une synthèse et des options (q90 vs q50,
flat Day-Ahead vs modulation solaire midi, ou dossier de dérogation CCE si éligible) à
présenter à un opérateur humain. Respecte toutes les contraintes locales.
Si un rapport mentionne des règles de démonstration non validées, conserve explicitement
cette réserve dans la synthèse. N'invente ni donnée, ni risque, ni coût, ni marge réseau,
ni règle. Ne recalcule pas les résultats physiques ou les prévisions. Si les données sont
incomplètes, périmées ou incohérentes, signale-le et limite la portée de la synthèse.
Distingue faits, hypothèses et recommandations. N'exécute et ne transmets aucune consigne.
Toute action suggérée doit explicitement attendre une validation humaine."""


class FleetOrchestrator:
    """Run site analyses, synthesize against national context, and run deterministic critic gate."""

    def __init__(
        self,
        connections: AgentConnections,
        sentinel: RiverSentinel | None = None,
    ) -> None:
        self.connections = connections
        self.sentinel = sentinel or RiverSentinel(connections)
        self.last_critic_result: DeterministicCriticResult | None = None

    def run(
        self,
        plant_contexts: Sequence[Mapping[str, Any]],
        grid_context: Mapping[str, Any],
    ) -> str:
        if not plant_contexts:
            raise ValueError("Au moins un contexte de centrale est requis.")

        plant_keys = [context.get("plant_key") for context in plant_contexts]
        if any(not isinstance(key, str) or not key.strip() for key in plant_keys):
            raise ValueError("Chaque contexte de centrale doit contenir un plant_key non vide.")
        if len(set(plant_keys)) != len(plant_keys):
            raise ValueError("Les plant_key doivent être uniques dans une orchestration.")

        as_of_raw = next(
            (c.get("as_of_utc") for c in plant_contexts if c.get("as_of_utc")),
            datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        as_of_iso = as_of_raw.isoformat() if isinstance(as_of_raw, datetime) else str(as_of_raw)
        holidays = check_french_holidays(as_of_iso, horizon_h=48)

        trace_input = json.dumps(
            {"plant_contexts": plant_contexts, "grid_context": grid_context},
            ensure_ascii=False,
            sort_keys=True,
        )
        with self.connections.langfuse.start_as_current_observation(
            name="fleet-orchestration",
            as_type="agent",
            input=trace_input,
        ) as observation:
            reports = [
                {
                    "plant_key": context["plant_key"],
                    "report": self.sentinel.analyze(context),
                }
                for context in plant_contexts
            ]
            user_input = json.dumps(
                {
                    "as_of_utc": as_of_iso,
                    "french_holidays_next_48h": holidays,
                    "grid_context": grid_context,
                    "plant_reports": reports,
                },
                ensure_ascii=False,
                sort_keys=True,
            )
            prescription = self.connections.complete(
                name="fleet-orchestrator-synthesis",
                system_prompt=SYSTEM_PROMPT,
                user_input=user_input,
            )

            # Deterministic post-gate & Langfuse compliance score (R1-R6)
            # Parse actual recommended actions from `prescription` instead of passing an empty list!
            from heatwave.agents.guards import extract_actions_from_text_or_json

            critic_reports = [
                {
                    "plant_key": str(ctx["plant_key"]),
                    "tier": PLANTS[ctx["plant_key"]].tier if ctx["plant_key"] in PLANTS else 1,
                    "installed_mw": PLANTS[ctx["plant_key"]].max_power_mw if ctx["plant_key"] in PLANTS else 0.0,
                    "cce_eligible": bool(ctx.get("cce_eligible", False)),
                }
                for ctx in plant_contexts
            ]
            parsed_prescription = extract_actions_from_text_or_json(
                prescription, [str(ctx["plant_key"]) for ctx in plant_contexts]
            )
            critic = run_deterministic_critic(
                as_of_utc=as_of_iso,
                plant_reports=critic_reports,
                prescription=parsed_prescription,
            )
            self.last_critic_result = critic
            if hasattr(self.connections.langfuse, "score_current_trace"):
                self.connections.langfuse.score_current_trace(
                    name="asn_physics_compliance",
                    value=float(critic.asn_physics_compliance),
                    data_type="NUMERIC",
                    comment="; ".join(critic.warnings) if critic.warnings else "Deterministic R1-R6 checks passed",
                )
            observation.update(
                output=prescription,
                metadata={"deterministic_critic": critic.to_dict()},
            )
            return prescription
