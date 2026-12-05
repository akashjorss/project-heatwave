"""Load the demo thermal-rule YAML stream and select rules by plant and date."""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from typing import Any

import yaml

RULES_PATH = Path(__file__).with_name("regles_rejets_thermiques_2026-12-05.yaml")
REQUIRED_RULE_FIELDS = {
    "rule_id",
    "variable",
    "value",
    "unit",
    "conditions",
    "measurement_point",
    "effective_from",
    "effective_to",
    "status",
    "legal_reference",
    "article_or_annex",
    "official_url",
    "evidence_excerpt",
    "confidence",
    "validation_status",
}


def _parse_date(value: str | date | datetime, field_name: str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value[:10])
        except ValueError as error:
            raise ValueError(f"{field_name} doit être une date ISO valide.") from error
    raise ValueError(f"{field_name} doit être une date ISO valide.")


class RegulatoryRuleBook:
    """Read-only view of the demo rules; source entries remain explicitly unvalidated."""

    def __init__(self, path: Path = RULES_PATH) -> None:
        self.path = path
        self._plants: dict[str, dict[str, Any]] = {}
        rule_ids: set[str] = set()

        with path.open(encoding="utf-8") as stream:
            for document in yaml.safe_load_all(stream):
                if not isinstance(document, dict):
                    raise ValueError(f"Document YAML invalide dans {path}.")
                plant_key = document.get("plant_key")
                rules = document.get("rules")
                if not isinstance(plant_key, str) or not plant_key.strip():
                    raise ValueError(f"plant_key manquant dans {path}.")
                if plant_key in self._plants:
                    raise ValueError(f"Document dupliqué pour plant_key={plant_key!r}.")
                if not isinstance(rules, list):
                    raise ValueError(f"La liste rules est absente pour {plant_key}.")

                for rule in rules:
                    if not isinstance(rule, dict):
                        raise ValueError(f"Règle invalide pour {plant_key}.")
                    missing_fields = REQUIRED_RULE_FIELDS - rule.keys()
                    if missing_fields:
                        raise ValueError(
                            f"Règle incomplète pour {plant_key}: "
                            f"{', '.join(sorted(missing_fields))}."
                        )
                    rule_id = rule["rule_id"]
                    if not isinstance(rule_id, str) or not rule_id.strip():
                        raise ValueError(f"rule_id invalide pour {plant_key}.")
                    if rule_id in rule_ids:
                        raise ValueError(f"rule_id dupliqué: {rule_id}.")
                    rule_ids.add(rule_id)

                self._plants[plant_key] = document

    def for_plant(self, plant_key: str, as_of: str | date | datetime) -> dict[str, Any]:
        """Return date-filtered rule groups without promoting unverified rules."""
        try:
            document = self._plants[plant_key]
        except KeyError as error:
            raise ValueError(f"Aucune règle de démonstration pour {plant_key!r}.") from error

        as_of_date = _parse_date(as_of, "as_of")
        applicable_rules: list[dict[str, Any]] = []
        active_derogations: list[dict[str, Any]] = []
        uncertain_rules: list[dict[str, Any]] = []
        historical_rules: list[dict[str, Any]] = []
        out_of_period_rules: list[dict[str, Any]] = []

        for rule in document["rules"]:
            effective_from = (
                _parse_date(rule["effective_from"], "effective_from")
                if rule["effective_from"] is not None
                else None
            )
            effective_to = (
                _parse_date(rule["effective_to"], "effective_to")
                if rule["effective_to"] is not None
                else None
            )
            in_period = (
                (effective_from is None or effective_from <= as_of_date)
                and (effective_to is None or as_of_date <= effective_to)
            )
            status = str(rule["status"]).casefold()

            if status == "en vigueur":
                (applicable_rules if in_period else out_of_period_rules).append(rule)
            elif status.startswith("dérogation temporaire"):
                if "expirée" in status or (effective_to is not None and as_of_date > effective_to):
                    historical_rules.append(rule)
                elif in_period:
                    active_derogations.append(rule)
                else:
                    out_of_period_rules.append(rule)
            elif status == "incertain":
                uncertain_rules.append(rule)
            else:
                uncertain_rules.append(rule)

        return {
            "plant_key": plant_key,
            "as_of_date": as_of_date.isoformat(),
            "ruleset_checked_at": document.get("checked_at"),
            "source_file": self.path.name,
            "demo_only": True,
            "human_validation_required": True,
            "applicable_rules": applicable_rules,
            "active_derogations": active_derogations,
            "uncertain_rules": uncertain_rules,
            "historical_rules": historical_rules,
            "out_of_period_rules": out_of_period_rules,
        }
