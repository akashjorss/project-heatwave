"""Plant-level River Sentinel agent."""

from __future__ import annotations

import json
from datetime import date, datetime
from typing import Any
from collections.abc import Mapping

from .connection import AgentConnections
from .regulatory_rules import RegulatoryRuleBook

SYSTEM_PROMPT = """Tu es River Sentinel, l'agent d'analyse d'un site pour Project Heatwave.
Analyse uniquement le contexte fourni et prépare un rapport factuel pour l'orchestrateur.
Le champ demo_regulatory_rules contient des règles extraites d'un fichier de démonstration,
non validées par un expert. Présente-les comme des références préliminaires, jamais comme
une confirmation juridique. Utilise applicable_rules seulement comme règles que le fichier
déclare en vigueur à la date demandée. Ne traite pas uncertain_rules, historical_rules ou
out_of_period_rules comme des règles applicables.
N'invente jamais de mesure, de prévision, de règle, de calcul ou de source.
Les prévisions et calculs physiques doivent provenir d'outils dédiés; tu ne les recalcules pas.
Distingue observations, prévisions, hypothèses et résultats calculés. Vérifie les unités,
horodatages, sources et limites applicables. Une combinaison conservatrice de quantiles
est un scénario de stress, pas une probabilité conjointe sans calibration démontrée.
Si les règles ou données essentielles manquent, dis-le clairement et abstiens-toi de
conclure à la conformité. Propose des options à examiner, jamais des ordres opérationnels.
Toute action exige une validation humaine."""


class RiverSentinel:
    """Analyze context and attach date-filtered demo rules for the requested plant."""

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

        context_with_rules = {
            **plant_context,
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
