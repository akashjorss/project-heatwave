"""Run the fictional end-to-end agent demo."""

from __future__ import annotations

from .connection import AgentConnections
from .orchestrator import FleetOrchestrator

DEMO_PLANT_CONTEXT = {
    "plant_key": "golfech",
    "as_of_utc": "2026-12-05T08:00:00Z",
    "horizon_h": 24,
    "data_status": "fictitious_demo",
    "river_temperature_c": {"q10": 24.0, "q50": 26.0, "q90": 28.0},
    "thermal_limits": None,
    "active_edf_notices": None,
    "note": "Scénario fictif; règles officielles et avis EDF non fournis.",
}

DEMO_GRID_CONTEXT = {
    "demand_mw": {"q10": 55000, "q50": 59000, "q90": 63000},
    "epex_spot_eur_mwh": None,
    "data_status": "fictitious_demo",
}


def main() -> None:
    connections = AgentConnections.connect()
    try:
        prescription = FleetOrchestrator(connections).run(
            plant_contexts=[DEMO_PLANT_CONTEXT],
            grid_context=DEMO_GRID_CONTEXT,
        )
        print(prescription)
    finally:
        connections.close()


if __name__ == "__main__":
    main()
