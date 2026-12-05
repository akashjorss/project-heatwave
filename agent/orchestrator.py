"""National Fleet Orchestrator for site reports and grid context."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from .connection import AgentConnections
from .sentinel import RiverSentinel

SYSTEM_PROMPT = """Tu es Fleet Orchestrator, l'orchestrateur national de Project Heatwave.
À partir des rapports River Sentinel et du contexte réseau fournis, prépare une synthèse
et des options à présenter à un opérateur humain. Respecte toutes les contraintes locales.
Si un rapport mentionne des règles de démonstration non validées, conserve explicitement
cette réserve dans la synthèse et ne présente pas la conformité réglementaire comme établie.
N'invente ni donnée, ni risque, ni coût, ni marge réseau, ni règle. Ne recalcule pas les
résultats physiques ou les prévisions. Si les données sont incomplètes, périmées ou
incohérentes, signale-le et limite la portée de la synthèse. Distingue faits, hypothèses
et recommandations. N'exécute et ne transmets aucune consigne. Toute action suggérée
doit explicitement attendre une validation humaine."""


class FleetOrchestrator:
    """Run site analyses, then synthesize reports against supplied national context."""

    def __init__(
        self,
        connections: AgentConnections,
        sentinel: RiverSentinel | None = None,
    ) -> None:
        self.connections = connections
        self.sentinel = sentinel or RiverSentinel(connections)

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
                {"grid_context": grid_context, "plant_reports": reports},
                ensure_ascii=False,
                sort_keys=True,
            )
            prescription = self.connections.complete(
                name="fleet-orchestrator-synthesis",
                system_prompt=SYSTEM_PROMPT,
                user_input=user_input,
            )
            observation.update(output=prescription)
            return prescription
