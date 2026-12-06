"""Durable local state store for live runs and Human-in-the-Loop (HITL) decisions.

Uses SQLite (WAL mode) inside `.state/heatwave.db` so:
  - Live agent runs persist across page reloads and immediately override/augment saved replay cycles.
  - Operator Approve / Reject / Revoke actions form an append-only audit log (also mirrored to JSONL).
  - Active approved derogations carry forward automatically to subsequent decision cycles while
    their validity window [from_utc, until_utc) covers the new cycle timestamp.
  - Undo/Revoke propagates cleanly to both local state and optional Langfuse scoring.
"""

from __future__ import annotations

from datetime import UTC, datetime
import json
from pathlib import Path
import sqlite3
import threading
from typing import Any
import uuid


def _utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts or ts == "beyond 72 h":
        return None
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    except ValueError:
        return None


class StateStore:
    """Thread-safe SQLite store for agent runs and append-only HITL decision events."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.jsonl_path = self.db_path.parent / "decisions.jsonl"
        self._lock = threading.Lock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY,
                    as_of_utc TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    data_source TEXT NOT NULL,
                    used_live_timestral INTEGER NOT NULL DEFAULT 0,
                    used_live_mistral INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL,
                    started_at_utc TEXT NOT NULL,
                    finished_at_utc TEXT,
                    elapsed_s REAL,
                    langfuse_trace_id TEXT,
                    langfuse_session_id TEXT,
                    langfuse_url TEXT,
                    error TEXT,
                    cycle_json TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_runs_asof ON runs(as_of_utc, started_at_utc DESC);

                CREATE TABLE IF NOT EXISTS decision_events (
                    event_id TEXT PRIMARY KEY,
                    recorded_at_utc TEXT NOT NULL,
                    request_id TEXT NOT NULL,
                    run_id TEXT,
                    as_of_utc TEXT,
                    plant_key TEXT,
                    plant_name TEXT,
                    units_json TEXT,
                    from_utc TEXT,
                    until_utc TEXT,
                    recoverable_mw_peak REAL,
                    max_recoverable_mw_72h REAL,
                    decision TEXT NOT NULL CHECK (decision IN ('approved', 'rejected', 'revoked')),
                    operator TEXT NOT NULL,
                    note TEXT NOT NULL,
                    langfuse_trace_id TEXT,
                    langfuse_synced INTEGER NOT NULL DEFAULT 0,
                    langfuse_error TEXT,
                    replan_json TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_dec_req ON decision_events(request_id, recorded_at_utc DESC);
                """
            )

    # ------------------------------------------------------------------ runs
    def create_run(
        self,
        *,
        run_id: str,
        as_of_utc: str,
        mode: str = "replay",
        data_source: str = "local_snapshot",
        used_live_timestral: bool = False,
        used_live_mistral: bool = True,
        langfuse_session_id: str | None = None,
    ) -> dict[str, Any]:
        started = _utc_now_iso()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO runs (
                    run_id, as_of_utc, mode, data_source, used_live_timestral,
                    used_live_mistral, status, started_at_utc, langfuse_session_id
                ) VALUES (?, ?, ?, ?, ?, ?, 'running', ?, ?)
                """,
                (
                    run_id,
                    as_of_utc,
                    mode,
                    data_source,
                    int(used_live_timestral),
                    int(used_live_mistral),
                    started,
                    langfuse_session_id,
                ),
            )
        return self.get_run(run_id) or {}

    def complete_run(
        self,
        *,
        run_id: str,
        status: str,
        elapsed_s: float,
        cycle: dict[str, Any] | None = None,
        data_source: str | None = None,
        used_live_timestral: bool | None = None,
        langfuse_trace_id: str | None = None,
        langfuse_url: str | None = None,
        error: str | None = None,
    ) -> dict[str, Any]:
        finished = _utc_now_iso()
        cycle_str = json.dumps(cycle, ensure_ascii=False, separators=(",", ":")) if cycle is not None else None
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT data_source, used_live_timestral FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            ds = data_source if data_source is not None else (row["data_source"] if row else "local_snapshot")
            lt = int(used_live_timestral) if used_live_timestral is not None else (row["used_live_timestral"] if row else 0)
            conn.execute(
                """
                UPDATE runs
                SET status = ?, finished_at_utc = ?, elapsed_s = ?, data_source = ?,
                    used_live_timestral = ?, langfuse_trace_id = COALESCE(?, langfuse_trace_id),
                    langfuse_url = COALESCE(?, langfuse_url), error = ?, cycle_json = COALESCE(?, cycle_json)
                WHERE run_id = ?
                """,
                (status, finished, round(float(elapsed_s), 2), ds, lt, langfuse_trace_id, langfuse_url, error, cycle_str, run_id),
            )
        return self.get_run(run_id) or {}

    def get_run(self, run_id: str, include_cycle: bool = False) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        return self._row_to_run(row, include_cycle=include_cycle) if row else None

    def list_runs(self, limit: int = 50, include_cycle: bool = False) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM runs ORDER BY started_at_utc DESC LIMIT ?",
                (max(1, min(500, int(limit))),),
            ).fetchall()
        return [self._row_to_run(r, include_cycle=include_cycle) for r in rows]

    def get_latest_live_cycles(self) -> dict[str, dict[str, Any]]:
        """Return the newest completed live cycle keyed by `as_of_utc`."""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT run_id, as_of_utc, mode, data_source, used_live_timestral, finished_at_utc, cycle_json
                FROM runs
                WHERE status = 'done' AND cycle_json IS NOT NULL
                ORDER BY started_at_utc ASC
                """
            ).fetchall()
        latest: dict[str, dict[str, Any]] = {}
        for r in rows:
            cyc = json.loads(r["cycle_json"])
            cyc["origin_kind"] = "live_run"
            cyc["run_id"] = r["run_id"]
            cyc["run_mode"] = r["mode"]
            cyc["data_source"] = r["data_source"]
            cyc["used_live_timestral"] = bool(r["used_live_timestral"])
            cyc["generated_at_utc"] = r["finished_at_utc"]
            latest[r["as_of_utc"]] = cyc
        return latest

    @staticmethod
    def _row_to_run(row: sqlite3.Row, include_cycle: bool = False) -> dict[str, Any]:
        out: dict[str, Any] = {
            "run_id": row["run_id"],
            "as_of_utc": row["as_of_utc"],
            "mode": row["mode"],
            "data_source": row["data_source"],
            "used_live_timestral": bool(row["used_live_timestral"]),
            "used_live_mistral": bool(row["used_live_mistral"]),
            "status": row["status"],
            "started_at_utc": row["started_at_utc"],
            "finished_at_utc": row["finished_at_utc"],
            "elapsed_s": row["elapsed_s"],
            "langfuse_trace_id": row["langfuse_trace_id"],
            "langfuse_session_id": row["langfuse_session_id"],
            "langfuse_url": row["langfuse_url"],
            "error": row["error"],
        }
        if include_cycle and row["cycle_json"]:
            out["cycle"] = json.loads(row["cycle_json"])
        return out

    # ------------------------------------------------------------------ HITL decisions
    def record_decision(
        self,
        *,
        request_id: str,
        decision: str,
        operator: str = "duty officer",
        note: str = "",
        run_id: str | None = None,
        as_of_utc: str | None = None,
        plant_key: str | None = None,
        plant_name: str | None = None,
        units: list[str] | None = None,
        from_utc: str | None = None,
        until_utc: str | None = None,
        recoverable_mw_peak: float | None = None,
        max_recoverable_mw_72h: float | None = None,
        langfuse_trace_id: str | None = None,
        langfuse_synced: bool = False,
        langfuse_error: str | None = None,
        replan: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if decision not in ("approved", "rejected", "revoked"):
            raise ValueError(f"Invalid decision={decision!r}; must be approved, rejected, or revoked")
        event_id = f"ev_{uuid.uuid4().hex[:12]}"
        now = _utc_now_iso()
        units_json = json.dumps(list(units or []), ensure_ascii=False)
        replan_json = json.dumps(replan, ensure_ascii=False, separators=(",", ":")) if replan is not None else None
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO decision_events (
                    event_id, recorded_at_utc, request_id, run_id, as_of_utc,
                    plant_key, plant_name, units_json, from_utc, until_utc,
                    recoverable_mw_peak, max_recoverable_mw_72h, decision,
                    operator, note, langfuse_trace_id, langfuse_synced, langfuse_error, replan_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event_id,
                    now,
                    request_id,
                    run_id,
                    as_of_utc,
                    plant_key,
                    plant_name,
                    units_json,
                    from_utc,
                    until_utc,
                    recoverable_mw_peak,
                    max_recoverable_mw_72h,
                    decision,
                    operator[:80],
                    note[:500],
                    langfuse_trace_id,
                    int(langfuse_synced),
                    langfuse_error,
                    replan_json,
                ),
            )
        rec = {
            "event_id": event_id,
            "recorded_at_utc": now,
            "request_id": request_id,
            "run_id": run_id,
            "as_of_utc": as_of_utc,
            "plant_key": plant_key,
            "plant_name": plant_name,
            "units": list(units or []),
            "from_utc": from_utc,
            "until_utc": until_utc,
            "recoverable_mw_peak": recoverable_mw_peak,
            "max_recoverable_mw_72h": max_recoverable_mw_72h,
            "decision": decision,
            "operator": operator[:80],
            "note": note[:500],
            "langfuse_trace_id": langfuse_trace_id,
            "langfuse_synced": bool(langfuse_synced),
            "langfuse_error": langfuse_error,
            "replan": replan,
        }
        with self._lock, self.jsonl_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({k: v for k, v in rec.items() if k != "replan"}, ensure_ascii=False) + "\n")
        return rec

    def get_decision_history(self, request_id: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            if request_id:
                rows = conn.execute(
                    "SELECT * FROM decision_events WHERE request_id = ? ORDER BY recorded_at_utc DESC, rowid DESC LIMIT ?",
                    (request_id, max(1, min(1000, int(limit)))),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM decision_events ORDER BY recorded_at_utc DESC, rowid DESC LIMIT ?",
                    (max(1, min(1000, int(limit))),),
                ).fetchall()
        return [self._row_to_decision(r) for r in rows]

    def get_current_decisions(self) -> dict[str, dict[str, Any]]:
        """Return the latest non-revoked decision for every request_id."""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM decision_events ORDER BY recorded_at_utc ASC, rowid ASC"
            ).fetchall()
        latest: dict[str, dict[str, Any]] = {}
        for r in rows:
            d = self._row_to_decision(r)
            if d["decision"] == "revoked":
                latest.pop(d["request_id"], None)
            else:
                latest[d["request_id"]] = d
        return latest

    def get_active_derogations(self, as_of_utc: str | datetime) -> list[dict[str, Any]]:
        """Return approved, non-revoked derogations active at `as_of_utc` for cross-cycle carryover."""
        target = _parse_iso(as_of_utc) if isinstance(as_of_utc, str) else as_of_utc.astimezone(UTC)
        if target is None:
            return []
        active: list[dict[str, Any]] = []
        for dec in self.get_current_decisions().values():
            if dec["decision"] != "approved":
                continue
            dec_asof = _parse_iso(dec.get("as_of_utc"))
            if dec_asof and dec_asof > target:
                continue  # strictly causal: never carry a future decision backward in replay!
            start = _parse_iso(dec.get("from_utc")) or dec_asof
            end = _parse_iso(dec.get("until_utc"))
            if start and target < start:
                # Approved slightly ahead of window start (within 72h): still active for planning!
                if (start - target).total_seconds() > 72 * 3600:
                    continue
            if end and target >= end:
                continue
            active.append(
                {
                    "request_id": dec["request_id"],
                    "plant_key": dec["plant_key"],
                    "plant_name": dec["plant_name"],
                    "units": dec["units"],
                    "from_utc": dec["from_utc"],
                    "until_utc": dec["until_utc"],
                    "recoverable_mw_peak": dec["recoverable_mw_peak"],
                    "max_recoverable_mw_72h": dec["max_recoverable_mw_72h"],
                    "approved_at_utc": dec["recorded_at_utc"],
                    "approved_by": dec["operator"],
                    "source_cycle_utc": dec["as_of_utc"],
                    "note": dec["note"],
                }
            )
        return sorted(active, key=lambda x: (str(x.get("plant_key") or ""), str(x.get("request_id") or "")))

    @staticmethod
    def _row_to_decision(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "event_id": row["event_id"],
            "recorded_at_utc": row["recorded_at_utc"],
            "request_id": row["request_id"],
            "run_id": row["run_id"],
            "as_of_utc": row["as_of_utc"],
            "plant_key": row["plant_key"],
            "plant_name": row["plant_name"],
            "units": json.loads(row["units_json"]) if row["units_json"] else [],
            "from_utc": row["from_utc"],
            "until_utc": row["until_utc"],
            "recoverable_mw_peak": row["recoverable_mw_peak"],
            "max_recoverable_mw_72h": row["max_recoverable_mw_72h"],
            "decision": row["decision"],
            "operator": row["operator"],
            "note": row["note"],
            "langfuse_trace_id": row["langfuse_trace_id"],
            "langfuse_synced": bool(row["langfuse_synced"]),
            "langfuse_error": row["langfuse_error"],
            "replan": json.loads(row["replan_json"]) if row["replan_json"] else None,
        }
