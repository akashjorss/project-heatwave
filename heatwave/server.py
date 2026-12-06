"""Real-time Starlette + Uvicorn SSE backend for the Project Heatwave control room.

Replaces the prototype `http.server` in `twin/server.py` with:
  - Strict localhost-only CORS (`127.0.0.1` / `localhost` — no wildcard `*`).
  - Whitelisted static mounts (`/src`, `/assets`, `/vendor`, and explicit `/data/*.json` files only).
  - Non-blocking `POST /api/runs` + `GET /api/runs/{id}/events` Server-Sent Events (SSE) progress stream
    and `POST /api/runs/{id}/cancel` for **any** replay date (including 6–18 July 2026) or `"now"`.
  - Durable SQLite WAL state (`.state/heatwave.db`) overlaying live completed cycles directly onto
    `GET /data/advisories.json`, `GET /data/forecasts.json`, and `GET /api/cycles`.
  - Append-only server-backed HITL workflow (`GET /api/decisions`, `POST /api/decisions`,
    `POST /api/decisions/{request_id}/revoke`) with cross-cycle derogation carryover, optional
    on-demand plant re-planning (`replan: true`), Langfuse scoring, and ClickHouse event mirroring.
  - Canonical `GET /api/data/demand-load` returning Energy-Charts `Load` aligned to the dashboard clock
    alongside `eco2mix-national-cons-def` offset diagnostics so charts never silently mix series.
  - Optional thread-locked `POST /api/ingest/live` incremental ClickHouse ingestion trigger.
  - `POST /api/copilot` proxying Copilotstral Q&A to Mistral Small (`COPILOT_MODEL`).

Run:
    .venv/bin/python -m heatwave.server [port]
    .venv/bin/python twin/server.py [port]
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
from typing import Any, AsyncIterator, Callable
import uuid

import httpx
import pandas as pd
from sse_starlette.sse import EventSourceResponse
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from heatwave.agents.pipeline import (
    DecisionPipeline,
    RunCancelledError,
    _iso,
    _parse_as_of,
    load_flow_config,
    replan_plant_under_derogation,
    reshape_cycle_for_dashboard,
)
from heatwave.data_store import BaseDataStore, get_data_store, load_dotenv_once
from heatwave.forecaster import MODEL_REPOS, resolve_local_weights
from heatwave.state import StateStore

ROOT = Path(__file__).resolve().parents[1]

ALLOWED_DATA_FILES = frozenset(
    {
        "replay.json",
        "national.json",
        "forecasts.json",
        "advisories.json",
        "model.json",
        "specs.json",
        "weather.json",
    }
)

REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_\-]{3,100}$")
TERMINAL_RUN_STATES = frozenset({"done", "failed", "cancelled"})

COPILOT_SYSTEM_PROMPT = (
    "You are Copilotstral, the question and answer assistant of a control-room dashboard used by duty officers "
    "and grid dispatchers during a heatwave in France. You answer questions about what the dashboard shows: "
    "nuclear plant availability, river temperature and flow, the plant's heating of the river against its limit, "
    "national electricity demand, forecasts, and the recommendations written by separate decision agents. "
    "Use only the JSON context provided below and general knowledge to explain terms. If the context does not "
    "contain the answer, say so plainly. Never invent numbers. Say whether a value is measured, forecast or "
    "simulated when it matters, and clearly distinguish Energy-Charts Load from RTE eco2mix-national-cons-def "
    "when discussing national demand. You do not take or approve decisions: the human does. "
    "Answer in the language of the question, in at most 5 short sentences, plain words, no markdown headings, "
    "no bullet lists unless asked."
)


class _NoStoreMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        response = await call_next(request)
        path = request.url.path
        if path.startswith("/api/") or path.startswith("/data/") or path.startswith("/src/"):
            response.headers["Cache-Control"] = "no-store"
        return response


def _mistral_api_key(root: Path) -> str:
    load_dotenv_once(root / ".env")
    return os.environ.get("MISTRAL_API_KEY", "").strip()


def _langfuse_configured(root: Path) -> bool:
    load_dotenv_once(root / ".env")
    return bool(os.environ.get("LANGFUSE_PUBLIC_KEY", "").strip() and os.environ.get("LANGFUSE_SECRET_KEY", "").strip())


def _clickhouse_write_configured(root: Path) -> bool:
    load_dotenv_once(root / ".env")
    return bool(
        os.environ.get("CLICKHOUSE_HOST", "").strip()
        and os.environ.get("CLICKHOUSE_USER", "").strip()
        and os.environ.get("CLICKHOUSE_PASSWORD", "").strip()
    )


def _record_langfuse_hitl_score(
    *,
    root: Path,
    trace_id: str | None,
    request_id: str,
    decision: str,
    operator: str,
    note: str,
) -> tuple[bool, str | None]:
    if not trace_id:
        return False, "no langfuse trace_id for request"
    if not _langfuse_configured(root):
        return False, "langfuse credentials not configured"
    try:
        from langfuse import Langfuse

        lf = Langfuse()
        comment = f"request={request_id}; operator={operator}; note={note}"[:500]
        lf.create_score(
            trace_id=trace_id,
            name="hitl_decision",
            value=decision,
            data_type="CATEGORICAL",
            comment=comment,
        )
        lf.flush()
        return True, None
    except Exception as err:  # pragma: no cover - external network call
        return False, str(err)[:300]


def _find_request_metadata(
    *,
    request_id: str,
    state: StateStore,
    root: Path,
) -> dict[str, Any]:
    """Resolve derogation request details + langfuse trace_id across live SQLite runs AND saved JSON files."""
    # 1. Check live SQLite runs (newest first)
    for run in state.list_runs(limit=100, include_cycle=True):
        cyc = run.get("cycle")
        if not isinstance(cyc, dict):
            continue
        reqs = (cyc.get("prescription") or {}).get("derogation_requests") or []
        for req in reqs:
            if req.get("request_id") == request_id:
                tr = cyc.get("trace") or {}
                return {
                    "request": dict(req),
                    "run_id": run.get("run_id"),
                    "as_of_utc": cyc.get("as_of_utc"),
                    "langfuse_trace_id": run.get("langfuse_trace_id") or tr.get("langfuse_trace_id") or tr.get("trace_id"),
                    "source": "sqlite_live_run",
                }

    # 2. Check twin/data/advisories.json and flow/out/advisories_raw.json
    for rel in ("twin/data/advisories.json", "flow/out/advisories_raw.json", "flow/out/advisories.json"):
        p = root / rel
        if not p.exists():
            continue
        try:
            doc = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        candidates: list[dict[str, Any]] = list(doc.get("cycles") or [])
        st = doc.get("stress_test")
        if isinstance(st, dict):
            candidates.append(st)
        for cyc in candidates:
            reqs = (cyc.get("prescription") or {}).get("derogation_requests") or []
            for req in reqs:
                if req.get("request_id") == request_id:
                    tr = cyc.get("trace") or {}
                    return {
                        "request": dict(req),
                        "run_id": None,
                        "as_of_utc": cyc.get("as_of_utc"),
                        "langfuse_trace_id": tr.get("langfuse_trace_id") or tr.get("trace_id"),
                        "source": rel,
                    }

    # 3. Fallback: check previous decision events for this request_id (useful on revoke!)
    hist = state.get_decision_history(request_id=request_id, limit=1)
    if hist:
        prev = hist[0]
        return {
            "request": {
                "request_id": request_id,
                "plant_key": prev.get("plant_key"),
                "plant_name": prev.get("plant_name"),
                "units": prev.get("units") or [],
                "from_utc": prev.get("from_utc"),
                "until_utc": prev.get("until_utc"),
                "returns_mw_at_demand_peak": prev.get("recoverable_mw_peak"),
                "max_returns_mw_72h": prev.get("max_recoverable_mw_72h"),
            },
            "run_id": prev.get("run_id"),
            "as_of_utc": prev.get("as_of_utc"),
            "langfuse_trace_id": prev.get("langfuse_trace_id"),
            "source": "decision_history",
        }
    return {}


class _ActiveRun:
    def __init__(self, run_id: str, meta: dict[str, Any]) -> None:
        self.run_id = run_id
        self.meta = dict(meta)
        self.status = "running"
        self.events: list[dict[str, Any]] = []
        self.cancel_event = threading.Event()
        self.cycle: dict[str, Any] | None = None
        self.error: str | None = None
        self.started_mono = time.perf_counter()
        self.lock = threading.Lock()

    def append_event(self, ev: dict[str, Any]) -> None:
        with self.lock:
            self.events.append(ev)

    def snapshot_events(self, start_idx: int) -> tuple[list[dict[str, Any]], str]:
        with self.lock:
            return list(self.events[start_idx:]), self.status


class RunManager:
    """Thread-safe coordinator for asynchronous real-time decision cycles with SSE streaming."""

    def __init__(
        self,
        *,
        root: Path,
        state: StateStore,
        get_store: Callable[[], BaseDataStore],
        pipeline_factory: Callable[..., DecisionPipeline] | None = None,
    ) -> None:
        self.root = root
        self.state = state
        self._get_store = get_store
        self._pipeline_factory = pipeline_factory
        self._lock = threading.Lock()
        self._active: dict[str, _ActiveRun] = {}
        self._latest_run_id: str | None = None

    def active_count(self) -> int:
        with self._lock:
            return sum(1 for r in self._active.values() if r.status == "running")

    def latest_run_id(self) -> str | None:
        with self._lock:
            return self._latest_run_id

    def start_run(
        self,
        target: str,
        *,
        run_timestral: bool = False,
        use_llm: bool = True,
        horizon_h: int = 48,
        model_size: str = "209M",
        flow_factor: float = 1.0,
        limit_override_c: float | None = None,
        precompute_approval_branches: bool = False,
        persist_forecasts: bool = False,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        asof, run_mode = _parse_as_of(target)
        asof_iso = _iso(asof)
        horizon_clamped = max(6, min(96, int(horizon_h)))
        ff = max(0.1, min(3.0, float(flow_factor)))
        if model_size not in MODEL_REPOS:
            model_size = "209M"

        if use_llm and self._pipeline_factory is None and not _mistral_api_key(self.root):
            raise ValueError(
                "MISTRAL_API_KEY is not configured; set it in .env or pass use_llm=false for deterministic physics mode."
            )

        store = self._get_store()
        run_id = f"run_{datetime.now(UTC).strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
        sess = session_id or f"heatwave-{run_mode}-{datetime.now(UTC).strftime('%Y%m%d-%H%M%S')}"
        active_derogs = self.state.get_active_derogations(asof_iso)

        db_row = self.state.create_run(
            run_id=run_id,
            as_of_utc=asof_iso,
            mode=run_mode,
            data_source=store.source_name,
            used_live_timestral=bool(run_timestral or run_mode == "live"),
            used_live_mistral=bool(use_llm),
            langfuse_session_id=sess,
        )
        active = _ActiveRun(run_id, db_row)
        active.append_event(
            {
                "event": "step",
                "step": "queued",
                "status": "running",
                "detail": (
                    f"Starting {'live' if run_mode == 'live' else 'replay'} cycle for {asof_iso} "
                    f"({'Mistral agents' if use_llm else 'deterministic physics'}, "
                    f"{'live Timestral-' + model_size if (run_timestral or run_mode == 'live') else 'cached Timestral pack'}, "
                    f"{len(active_derogs)} active carried-over derogation(s))."
                ),
                "elapsed_s": 0.0,
                "as_of_utc": asof_iso,
                "run_id": run_id,
                "data": {
                    "data_source": store.source_name,
                    "use_llm": bool(use_llm),
                    "run_timestral": bool(run_timestral or run_mode == "live"),
                    "active_derogations_count": len(active_derogs),
                },
            }
        )
        with self._lock:
            self._active[run_id] = active
            self._latest_run_id = run_id

        def _worker() -> None:
            t0 = active.started_mono

            def _on_event(ev: dict[str, Any]) -> None:
                active.append_event({"event": "step", "run_id": run_id, **ev})

            try:
                if self._pipeline_factory is not None:
                    pipe = self._pipeline_factory(store=store, use_llm=use_llm, root=self.root)
                else:
                    pipe = DecisionPipeline(
                        store=store,
                        use_llm=use_llm,
                        enable_langfuse=_langfuse_configured(self.root),
                        root=self.root,
                    )
                raw_cycle = pipe.run_cycle(
                    target,
                    run_timestral=run_timestral,
                    horizon_h=horizon_clamped,
                    model_size=model_size,
                    session_id=sess,
                    active_derogations=active_derogs,
                    flow_factor=ff,
                    limit_override_c=limit_override_c,
                    precompute_approval_branches=precompute_approval_branches,
                    persist_forecasts=persist_forecasts,
                    on_event=_on_event,
                    cancel_event=active.cancel_event,
                )
                dash_cycle = reshape_cycle_for_dashboard(raw_cycle)
                now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
                dash_cycle["origin_kind"] = "live_run"
                dash_cycle["run_id"] = run_id
                dash_cycle["run_mode"] = run_mode
                dash_cycle["data_source"] = raw_cycle.get("data_source", store.source_name)
                dash_cycle["used_live_timestral"] = bool(raw_cycle.get("used_live_timestral", run_timestral))
                dash_cycle["generated_at_utc"] = now_iso

                tr = dash_cycle.get("trace") or {}
                elapsed = round(time.perf_counter() - t0, 2)
                updated = self.state.complete_run(
                    run_id=run_id,
                    status="done",
                    elapsed_s=elapsed,
                    cycle=dash_cycle,
                    data_source=dash_cycle["data_source"],
                    used_live_timestral=dash_cycle["used_live_timestral"],
                    langfuse_trace_id=tr.get("langfuse_trace_id") or tr.get("trace_id"),
                    langfuse_url=tr.get("langfuse_url"),
                )
                with active.lock:
                    active.status = "done"
                    active.cycle = dash_cycle
                    active.meta = updated
                    active.events.append(
                        {
                            "event": "complete",
                            "step": "complete",
                            "status": "done",
                            "run_id": run_id,
                            "as_of_utc": dash_cycle["as_of_utc"],
                            "elapsed_s": elapsed,
                            "detail": dash_cycle.get("headline") or "Cycle finished.",
                            "data": {
                                "run_id": run_id,
                                "as_of_utc": dash_cycle["as_of_utc"],
                                "t_idx": dash_cycle.get("t_idx"),
                                "data_source": dash_cycle["data_source"],
                                "used_live_timestral": dash_cycle["used_live_timestral"],
                                "used_live_mistral": bool(use_llm),
                                "langfuse_url": updated.get("langfuse_url"),
                                "cycle": dash_cycle,
                            },
                        }
                    )
            except RunCancelledError as err:
                elapsed = round(time.perf_counter() - t0, 2)
                updated = self.state.complete_run(
                    run_id=run_id,
                    status="cancelled",
                    elapsed_s=elapsed,
                    error=str(err)[:300],
                )
                with active.lock:
                    active.status = "cancelled"
                    active.error = str(err)
                    active.meta = updated
                    active.events.append(
                        {
                            "event": "cancelled",
                            "step": "cancelled",
                            "status": "cancelled",
                            "run_id": run_id,
                            "as_of_utc": asof_iso,
                            "elapsed_s": elapsed,
                            "detail": str(err) or "Run cancelled.",
                            "data": {"run_id": run_id},
                        }
                    )
            except Exception as err:
                elapsed = round(time.perf_counter() - t0, 2)
                msg = f"{type(err).__name__}: {err}"[:500]
                updated = self.state.complete_run(
                    run_id=run_id,
                    status="failed",
                    elapsed_s=elapsed,
                    error=msg,
                )
                with active.lock:
                    active.status = "failed"
                    active.error = msg
                    active.meta = updated
                    active.events.append(
                        {
                            "event": "error",
                            "step": "error",
                            "status": "failed",
                            "run_id": run_id,
                            "as_of_utc": asof_iso,
                            "elapsed_s": elapsed,
                            "detail": msg,
                            "data": {"run_id": run_id, "error": msg},
                        }
                    )

        thread = threading.Thread(target=_worker, name=f"heatwave-{run_id}", daemon=True)
        thread.start()
        return {
            **db_row,
            "events_url": f"/api/runs/{run_id}/events",
            "run_url": f"/api/runs/{run_id}",
            "cancel_url": f"/api/runs/{run_id}/cancel",
        }

    def get_run(self, run_id: str, *, include_cycle: bool = False) -> dict[str, Any] | None:
        row = self.state.get_run(run_id, include_cycle=include_cycle)
        with self._lock:
            active = self._active.get(run_id)
        if row is None and active is None:
            return None
        out = dict(row or active.meta)
        if active is not None:
            evs, st = active.snapshot_events(0)
            out["status"] = st
            if st == "running":
                out["elapsed_s"] = round(time.perf_counter() - active.started_mono, 2)
            out["events"] = [
                {k: v for k, v in e.items() if k != "data"}
                | ({"data": {dk: dv for dk, dv in (e.get("data") or {}).items() if dk != "cycle"}})
                for e in evs[-50:]
            ]
            if include_cycle and active.cycle is not None:
                out["cycle"] = active.cycle
        else:
            out["events"] = []
        return out

    def cancel_run(self, run_id: str) -> dict[str, Any] | None:
        with self._lock:
            active = self._active.get(run_id)
        if active is None:
            row = self.state.get_run(run_id)
            return row
        active.cancel_event.set()
        return self.get_run(run_id)

    async def stream_events(self, run_id: str, request: Request) -> AsyncIterator[dict[str, str]]:
        with self._lock:
            active = self._active.get(run_id)
        if active is None:
            row = self.state.get_run(run_id, include_cycle=True)
            if row is None:
                yield {
                    "event": "error",
                    "data": json.dumps({"step": "error", "status": "not_found", "detail": f"Unknown run_id {run_id}"}),
                }
                return
            ev_name = "complete" if row["status"] == "done" else ("cancelled" if row["status"] == "cancelled" else "error")
            yield {
                "event": ev_name,
                "data": json.dumps(
                    {
                        "event": ev_name,
                        "step": ev_name,
                        "status": row["status"],
                        "run_id": run_id,
                        "as_of_utc": row["as_of_utc"],
                        "elapsed_s": row.get("elapsed_s") or 0,
                        "detail": row.get("error") or (row.get("cycle") or {}).get("headline") or row["status"],
                        "data": {"run_id": run_id, "cycle": row.get("cycle")} if row.get("cycle") else {"run_id": run_id},
                    },
                    ensure_ascii=False,
                ),
            }
            return

        cursor = 0
        while True:
            batch, status = active.snapshot_events(cursor)
            for ev in batch:
                cursor += 1
                ev_type = str(ev.get("event") or "step")
                yield {"event": ev_type, "data": json.dumps(ev, ensure_ascii=False)}
                if ev_type in ("complete", "error", "cancelled"):
                    return
            if status in TERMINAL_RUN_STATES:
                # Drain any final event appended concurrently with status flip
                tail, _ = active.snapshot_events(cursor)
                for ev in tail:
                    cursor += 1
                    yield {"event": str(ev.get("event") or "step"), "data": json.dumps(ev, ensure_ascii=False)}
                return
            if await request.is_disconnected():
                return
            await asyncio.sleep(0.05)


class _IngestRunner:
    """Thread-locked incremental `scripts/ingest.py live` runner."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self._lock = threading.Lock()
        self._status: dict[str, Any] = {"state": "idle"}

    def status(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._status)

    def trigger(self) -> tuple[int, dict[str, Any]]:
        if not _clickhouse_write_configured(self.root):
            return 503, {"error": "ClickHouse write credentials (CLICKHOUSE_HOST/USER/PASSWORD) are not configured."}
        script = self.root / "scripts" / "ingest.py"
        if not script.exists():
            return 404, {"error": "scripts/ingest.py not found"}
        with self._lock:
            if self._status.get("state") == "running":
                return 409, {"error": "Live ingest is already running.", **self._status}
            job_id = f"ingest_{datetime.now(UTC).strftime('%Y%m%d_%H%M%S')}"
            self._status = {
                "state": "running",
                "job_id": job_id,
                "started_at_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "tail": [],
            }

        def _run() -> None:
            t0 = time.perf_counter()
            py = self.root / ".venv" / "bin" / "python"
            exe = str(py if py.exists() else sys.executable)
            try:
                proc = subprocess.run(
                    [exe, str(script), "live"],
                    cwd=str(self.root),
                    capture_output=True,
                    text=True,
                    timeout=300,
                )
                lines = (proc.stdout + "\n" + proc.stderr).strip().splitlines()[-12:]
                with self._lock:
                    self._status.update(
                        state="done" if proc.returncode == 0 else "failed",
                        returncode=proc.returncode,
                        elapsed_s=round(time.perf_counter() - t0, 1),
                        finished_at_utc=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        tail=lines,
                    )
            except Exception as err:  # pragma: no cover
                with self._lock:
                    self._status.update(
                        state="failed",
                        error=str(err)[:300],
                        elapsed_s=round(time.perf_counter() - t0, 1),
                        finished_at_utc=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    )

        threading.Thread(target=_run, name="heatwave-ingest-live", daemon=True).start()
        return 202, self.status()


def _merge_advisories(twin_data: Path, state: StateStore) -> dict[str, Any]:
    """Overlay persisted SQLite live cycles onto baseline `twin/data/advisories.json`."""
    adv_path = twin_data / "advisories.json"
    if adv_path.exists():
        doc = json.loads(adv_path.read_text(encoding="utf-8"))
    else:
        doc = {"meta": {}, "cycles": []}

    live_map = state.get_latest_live_cycles()
    merged: list[dict[str, Any]] = []
    seen_asof: set[str] = set()

    for base_cyc in doc.get("cycles") or []:
        asof = str(base_cyc.get("as_of_utc") or "")
        seen_asof.add(asof)
        if asof in live_map:
            live_cyc = dict(live_map[asof])
            live_cyc["saved_cycle_summary"] = {
                "headline": base_cyc.get("headline"),
                "risk_level": base_cyc.get("risk_level"),
                "tension_level": (base_cyc.get("tension") or {}).get("level"),
                "request_ids": [
                    r.get("request_id")
                    for r in ((base_cyc.get("prescription") or {}).get("derogation_requests") or [])
                ],
                "session_id": (base_cyc.get("trace") or {}).get("session_id"),
            }
            merged.append(live_cyc)
        else:
            c = dict(base_cyc)
            c.setdefault("origin_kind", "cached_replay")
            merged.append(c)

    for asof, live_cyc in live_map.items():
        if asof not in seen_asof:
            merged.append(dict(live_cyc))

    merged.sort(key=lambda c: (int(c.get("t_idx") or 0), str(c.get("as_of_utc") or "")))
    meta = dict(doc.get("meta") or {})
    meta["live_runs_count"] = len(live_map)
    meta["live_as_of_utc"] = sorted(live_map.keys())
    doc["meta"] = meta
    doc["cycles"] = merged
    return doc


def _merge_forecasts(twin_data: Path, state: StateStore) -> dict[str, Any]:
    """Overlay live Timestral forecast curves from completed runs onto `twin/data/forecasts.json`."""
    fc_path = twin_data / "forecasts.json"
    if not fc_path.exists():
        return {"meta": {}, "cycles": []}
    doc = json.loads(fc_path.read_text(encoding="utf-8"))
    live_map = state.get_latest_live_cycles()
    if not live_map:
        return doc

    by_asof = {str(c.get("as_of_utc") or ""): dict(c) for c in (doc.get("cycles") or [])}
    added = 0
    for asof, lcyc in live_map.items():
        if not lcyc.get("used_live_timestral"):
            continue
        dem = lcyc.get("demand_forecast_used")
        rt = lcyc.get("river_temp_forecast_used")
        fl = lcyc.get("river_flow_forecast_used")
        if not (dem and rt and fl):
            continue
        sl_rep = next((p for p in (lcyc.get("plant_reports") or []) if p.get("plant_key") == "saint_laurent"), {})
        curves = sl_rep.get("curves") or {}
        by_asof[asof] = {
            "t_idx": lcyc.get("t_idx"),
            "as_of_utc": asof,
            "origin_kind": "live_run",
            "model": sl_rep.get("forecast_model") or "Timestral-209M",
            "national_demand_mw": dem,
            "saint_laurent": {
                "river_temp_c": rt,
                "river_flow_m3s": fl,
                "heating_c": {
                    "t_idx": rt.get("t_idx") or dem.get("t_idx") or [],
                    "q10": curves.get("heating_q10_c") or curves.get("baseline_heating_q10_c") or [],
                    "q50": curves.get("heating_q50_c") or curves.get("baseline_heating_q50_c") or [],
                    "q90": curves.get("heating_q90_c") or curves.get("baseline_heating_q90_c") or [],
                },
            },
        }
        added += 1
    if added:
        doc["cycles"] = sorted(by_asof.values(), key=lambda c: (int(c.get("t_idx") or 0), str(c.get("as_of_utc") or "")))
        doc.setdefault("meta", {})["live_forecast_cycles"] = added
    return doc


def _build_demand_load_payload(twin_data: Path, store: BaseDataStore) -> dict[str, Any]:
    """Return canonical Energy-Charts `Load` aligned to `national.json['t']` plus `cons-def` bias stats."""
    nat_path = twin_data / "national.json"
    if not nat_path.exists():
        return {"error": "national.json not found", "t": [], "load_mw": []}
    nat = json.loads(nat_path.read_text(encoding="utf-8"))
    ts_list: list[str] = nat.get("t") or []
    if not ts_list:
        return {"t": [], "load_mw": [], "series": "energy_charts_public_power.Load"}

    t0 = pd.Timestamp(ts_list[0]).tz_convert("UTC")
    t1 = pd.Timestamp(ts_list[-1]).tz_convert("UTC") + pd.Timedelta(hours=1)
    load_s = store.get_national_load(t0, t1)
    idx = pd.to_datetime(ts_list, utc=True)
    aligned = load_s.reindex(idx) if not load_s.empty else pd.Series(math.nan, index=idx)
    load_vals = [None if pd.isna(v) else round(float(v), 1) for v in aligned.to_numpy()]

    cons_def = (nat.get("national") or {}).get("demand_mw") or []
    diffs: list[float] = []
    for c_val, l_val in zip(cons_def, load_vals):
        if c_val is not None and l_val is not None:
            diffs.append(float(c_val) - float(l_val))
    bias_stats: dict[str, Any] = {}
    if diffs:
        bias_stats = {
            "n_overlap_hours": len(diffs),
            "mean_cons_def_minus_load_mw": round(sum(diffs) / len(diffs), 1),
            "max_abs_diff_mw": round(max(abs(x) for x in diffs), 1),
            "note": (
                "Timestral demand forecasts are trained on Energy-Charts public_power Load. "
                "RTE eco2mix-national-cons-def sits systematically higher by this offset."
            ),
        }
    return {
        "series": "energy_charts_public_power.Load",
        "data_source": store.source_name,
        "t": ts_list,
        "load_mw": load_vals,
        "cons_def_offset": bias_stats,
    }


def create_app(
    *,
    root: str | Path | None = None,
    data_mode: str | None = None,
    state_db: str | Path | None = None,
    store: BaseDataStore | None = None,
    pipeline_factory: Callable[..., DecisionPipeline] | None = None,
) -> Starlette:
    """Create the configured Starlette ASGI app (injectable for offline TestClient tests)."""
    repo_root = Path(root) if root is not None else ROOT
    load_dotenv_once(repo_root / ".env")
    twin_dir = repo_root / "twin"
    twin_data = twin_dir / "data"
    db_path = Path(state_db) if state_db is not None else (repo_root / ".state" / "heatwave.db")
    state = StateStore(db_path)

    store_lock = threading.Lock()
    store_holder: dict[str, BaseDataStore | None] = {"store": store}

    def get_store() -> BaseDataStore:
        with store_lock:
            if store_holder["store"] is None:
                store_holder["store"] = get_data_store(mode=data_mode, root=repo_root)
            return store_holder["store"]  # type: ignore[return-value]

    runs = RunManager(root=repo_root, state=state, get_store=get_store, pipeline_factory=pipeline_factory)
    ingest = _IngestRunner(repo_root)

    # ------------------------------------------------------------------ routes
    async def index(request: Request) -> Response:
        qs = request.url.query
        url = f"/src/index.html?{qs}" if qs else "/src/index.html"
        return RedirectResponse(url=url, status_code=302)

    async def get_data_file(request: Request) -> Response:
        name = request.path_params.get("name", "")
        if name not in ALLOWED_DATA_FILES:
            return JSONResponse({"error": "not found"}, status_code=404)
        if name == "advisories.json":
            return JSONResponse(_merge_advisories(twin_data, state))
        if name == "forecasts.json":
            return JSONResponse(_merge_forecasts(twin_data, state))
        target = (twin_data / name).resolve()
        if not target.is_file() or target.parent != twin_data.resolve():
            return JSONResponse({"error": "not found"}, status_code=404)
        return FileResponse(target, media_type="application/json")

    async def api_health(_request: Request) -> Response:
        st = get_store()
        ok_store, detail = st.ping()
        w_path = resolve_local_weights("209M")
        return JSONResponse(
            {
                "ok": True,
                "server": "heatwave-starlette-sse",
                "data_mode": (data_mode or os.environ.get("HEATWAVE_DATA_MODE", "auto")).lower(),
                "data_source": st.source_name,
                "store_ok": ok_store,
                "store_detail": detail,
                "clickhouse_ok": ok_store and st.source_name == "clickhouse",
                "clickhouse_write_configured": _clickhouse_write_configured(repo_root),
                "mistral_configured": bool(_mistral_api_key(repo_root)),
                "langfuse_configured": _langfuse_configured(repo_root),
                "timestral_cached": w_path is not None,
                "timestral_model": "Timestral-209M" if w_path is not None else None,
                "copilot_model": os.environ.get("COPILOT_MODEL", "mistral-small-latest"),
                "agent_model": os.environ.get("AGENT_MODEL", "").strip() or (load_flow_config(repo_root / "flow" / "config.yaml").get("mistral") or {}).get("model", "mistral-large-4"),
                "judge_model": os.environ.get("JUDGE_MODEL", "").strip() or None,
                "active_runs": runs.active_count(),
                "total_live_cycles": len(state.get_latest_live_cycles()),
                "total_decisions": len(state.get_current_decisions()),
            }
        )

    async def api_cycles(_request: Request) -> Response:
        return JSONResponse(_merge_advisories(twin_data, state))

    async def api_demand_load(_request: Request) -> Response:
        return JSONResponse(_build_demand_load_payload(twin_data, get_store()))

    async def api_create_run(request: Request) -> Response:
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "invalid JSON body"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "JSON body must be an object"}, status_code=400)

        target = str(body.get("target") or body.get("date") or body.get("as_of_utc") or "").strip()
        if not target:
            return JSONResponse({"error": "missing 'target' (YYYY-MM-DD, ISO-8601 UTC, or 'now')"}, status_code=400)

        try:
            rec = runs.start_run(
                target,
                run_timestral=bool(body.get("run_timestral", False)),
                use_llm=bool(body.get("use_llm", True)),
                horizon_h=int(body.get("horizon_h", 48)),
                model_size=str(body.get("model_size", "209M")),
                flow_factor=float(body.get("flow_factor", 1.0)),
                limit_override_c=(
                    float(body["limit_override_c"]) if body.get("limit_override_c") is not None else None
                ),
                precompute_approval_branches=bool(body.get("precompute_branches", False)),
                persist_forecasts=bool(body.get("persist_forecasts", False)),
                session_id=(str(body["session_id"]).strip()[:120] if body.get("session_id") else None),
            )
        except ValueError as err:
            return JSONResponse({"error": str(err)}, status_code=400)
        return JSONResponse(rec, status_code=202)

    async def api_list_runs(request: Request) -> Response:
        limit = int(request.query_params.get("limit", "30"))
        include_cycle = request.query_params.get("include_cycle", "0") in ("1", "true", "yes")
        return JSONResponse({"runs": state.list_runs(limit=limit, include_cycle=include_cycle)})

    async def api_get_run(request: Request) -> Response:
        run_id = request.path_params["run_id"]
        include_cycle = request.query_params.get("include_cycle", "0") in ("1", "true", "yes")
        row = runs.get_run(run_id, include_cycle=include_cycle)
        if row is None:
            return JSONResponse({"error": f"run_id {run_id!r} not found"}, status_code=404)
        return JSONResponse(row)

    async def api_run_events(request: Request) -> Response:
        run_id = request.path_params["run_id"]
        return EventSourceResponse(runs.stream_events(run_id, request), ping=15)

    async def api_cancel_run(request: Request) -> Response:
        run_id = request.path_params["run_id"]
        row = runs.cancel_run(run_id)
        if row is None:
            return JSONResponse({"error": f"run_id {run_id!r} not found"}, status_code=404)
        return JSONResponse({"ok": True, "run": row})

    # Legacy alias `/api/live` mapped cleanly onto RunManager (zero FD leak, supports 6-18 July + 'now')
    async def api_live_get(_request: Request) -> Response:
        rid = runs.latest_run_id()
        if not rid:
            recent = state.list_runs(limit=1)
            if not recent:
                return JSONResponse({"state": "idle"})
            row = recent[0]
            return JSONResponse(
                {
                    "state": row["status"],
                    "run_id": row["run_id"],
                    "date": str(row["as_of_utc"])[:10],
                    "session": row.get("langfuse_session_id"),
                    "elapsed_s": int(row.get("elapsed_s") or 0),
                    "trace_url": row.get("langfuse_url"),
                    "log": [],
                }
            )
        row = runs.get_run(rid) or {}
        return JSONResponse(
            {
                "state": row.get("status", "idle"),
                "run_id": rid,
                "date": str(row.get("as_of_utc") or "")[:10],
                "session": row.get("langfuse_session_id"),
                "elapsed_s": int(row.get("elapsed_s") or 0),
                "trace_url": row.get("langfuse_url"),
                "log": [e.get("detail", "") for e in (row.get("events") or [])[-3:]],
            }
        )

    async def api_live_post(request: Request) -> Response:
        try:
            body = await request.json()
        except Exception:
            body = {}
        target = str(body.get("target") or body.get("date") or "").strip()
        if not target:
            return JSONResponse({"error": "bad date"}, status_code=400)
        try:
            use_llm_default = bool(_mistral_api_key(repo_root))
            rec = runs.start_run(
                target,
                run_timestral=bool(body.get("run_timestral", False)),
                use_llm=bool(body.get("use_llm", use_llm_default)),
            )
        except ValueError as err:
            return JSONResponse({"error": str(err)}, status_code=400)
        return JSONResponse(
            {
                "state": "running",
                "run_id": rec["run_id"],
                "date": str(rec["as_of_utc"])[:10],
                "session": rec.get("langfuse_session_id"),
                "elapsed_s": 0,
                "events_url": rec["events_url"],
                "log": [],
            },
            status_code=202,
        )

    # ------------------------------------------------------------------ HITL decisions
    async def api_get_decisions(request: Request) -> Response:
        req_id = request.query_params.get("request_id")
        as_of = request.query_params.get("as_of_utc")
        limit = int(request.query_params.get("limit", "200"))
        active = state.get_active_derogations(as_of) if as_of else [
            d for d in state.get_current_decisions().values() if d["decision"] == "approved"
        ]
        return JSONResponse(
            {
                "current": state.get_current_decisions(),
                "history": state.get_decision_history(request_id=req_id, limit=limit),
                "active_derogations": active,
            }
        )

    async def api_post_decision(request: Request) -> Response:
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "invalid JSON body"}, status_code=400)
        rid = str(body.get("request_id", "")).strip()
        dec = str(body.get("decision", "")).strip().lower()
        note = str(body.get("note", ""))[:500]
        operator = str(body.get("operator", "duty officer")).strip()[:80] or "duty officer"
        do_replan = bool(body.get("replan", False))

        if not REQUEST_ID_RE.fullmatch(rid) or dec not in ("approved", "rejected"):
            return JSONResponse({"error": "request_id or decision not valid (expected approved|rejected)"}, status_code=400)

        meta = _find_request_metadata(request_id=rid, state=state, root=repo_root)
        req_obj = dict(meta.get("request") or {})
        as_of_utc = body.get("as_of_utc") or meta.get("as_of_utc")
        plant_key = body.get("plant_key") or req_obj.get("plant_key")
        plant_name = body.get("plant_name") or req_obj.get("plant_name")
        units = body.get("units") or req_obj.get("units") or []
        from_utc = body.get("from_utc") or req_obj.get("from_utc")
        until_utc = body.get("until_utc") or req_obj.get("until_utc")
        rec_peak = body.get("recoverable_mw_peak", req_obj.get("returns_mw_at_demand_peak"))
        rec_max = body.get("max_recoverable_mw_72h", req_obj.get("max_returns_mw_72h"))
        trace_id = meta.get("langfuse_trace_id")

        replan_report: dict[str, Any] | None = None
        replan_error: str | None = None
        if dec == "approved" and do_replan and plant_key and as_of_utc:
            req_for_replan = {
                "request_id": rid,
                "plant_key": plant_key,
                "plant_name": plant_name or plant_key,
                "units": list(units),
                "from_utc": from_utc,
                "until_utc": until_utc,
                "returns_mw_at_demand_peak": rec_peak,
                "max_returns_mw_72h": rec_max,
            }
            use_llm_replan = bool(body.get("use_llm", False)) and bool(_mistral_api_key(repo_root))
            try:
                replan_report = await asyncio.to_thread(
                    replan_plant_under_derogation,
                    request_obj=req_for_replan,
                    as_of_utc=str(as_of_utc),
                    store=get_store(),
                    use_llm=use_llm_replan,
                    root=repo_root,
                )
            except Exception as err:
                replan_error = f"{type(err).__name__}: {err}"[:300]
                if use_llm_replan:
                    try:
                        replan_report = await asyncio.to_thread(
                            replan_plant_under_derogation,
                            request_obj=req_for_replan,
                            as_of_utc=str(as_of_utc),
                            store=get_store(),
                            use_llm=False,
                            root=repo_root,
                        )
                    except Exception:
                        replan_report = None

        lf_ok, lf_err = await asyncio.to_thread(
            _record_langfuse_hitl_score,
            root=repo_root,
            trace_id=trace_id,
            request_id=rid,
            decision=dec,
            operator=operator,
            note=note,
        )
        rec = state.record_decision(
            request_id=rid,
            decision=dec,
            operator=operator,
            note=note,
            run_id=meta.get("run_id"),
            as_of_utc=str(as_of_utc) if as_of_utc else None,
            plant_key=str(plant_key) if plant_key else None,
            plant_name=str(plant_name) if plant_name else None,
            units=list(units),
            from_utc=str(from_utc) if from_utc else None,
            until_utc=str(until_utc) if until_utc else None,
            recoverable_mw_peak=float(rec_peak) if rec_peak is not None else None,
            max_recoverable_mw_72h=float(rec_max) if rec_max is not None else None,
            langfuse_trace_id=trace_id,
            langfuse_synced=lf_ok,
            langfuse_error=lf_err,
            replan=replan_report,
        )

        # Best-effort mirror to ClickHouse hitl_decision_events when write credentials exist
        ch_mirrored = False
        st = get_store()
        try:
            ch_mirrored = bool(await asyncio.to_thread(st.save_decision_event, rec))
        except Exception:
            ch_mirrored = False

        return JSONResponse(
            {
                "ok": True,
                "recorded": rec,
                "replan": replan_report,
                **({"replan_error": replan_error} if replan_error else {}),
                "clickhouse_mirrored": ch_mirrored,
                "current": state.get_current_decisions(),
                "active_derogations": state.get_active_derogations(str(as_of_utc)) if as_of_utc else [],
            }
        )

    async def api_revoke_decision(request: Request) -> Response:
        rid = request.path_params.get("request_id", "").strip()
        if not REQUEST_ID_RE.fullmatch(rid):
            return JSONResponse({"error": "invalid request_id"}, status_code=400)
        try:
            raw = await request.body()
            body = json.loads(raw) if raw else {}
        except Exception:
            body = {}
        note = str(body.get("note", "revoked by operator"))[:500]
        operator = str(body.get("operator", "duty officer")).strip()[:80] or "duty officer"

        meta = _find_request_metadata(request_id=rid, state=state, root=repo_root)
        req_obj = dict(meta.get("request") or {})
        trace_id = meta.get("langfuse_trace_id")
        as_of_utc = body.get("as_of_utc") or meta.get("as_of_utc")

        lf_ok, lf_err = await asyncio.to_thread(
            _record_langfuse_hitl_score,
            root=repo_root,
            trace_id=trace_id,
            request_id=rid,
            decision="revoked",
            operator=operator,
            note=note,
        )
        rec = state.record_decision(
            request_id=rid,
            decision="revoked",
            operator=operator,
            note=note,
            run_id=meta.get("run_id"),
            as_of_utc=str(as_of_utc) if as_of_utc else None,
            plant_key=req_obj.get("plant_key"),
            plant_name=req_obj.get("plant_name"),
            units=list(req_obj.get("units") or []),
            from_utc=req_obj.get("from_utc"),
            until_utc=req_obj.get("until_utc"),
            recoverable_mw_peak=req_obj.get("returns_mw_at_demand_peak"),
            max_recoverable_mw_72h=req_obj.get("max_returns_mw_72h"),
            langfuse_trace_id=trace_id,
            langfuse_synced=lf_ok,
            langfuse_error=lf_err,
        )
        try:
            await asyncio.to_thread(get_store().save_decision_event, rec)
        except Exception:
            pass
        return JSONResponse(
            {
                "ok": True,
                "recorded": rec,
                "current": state.get_current_decisions(),
                "active_derogations": state.get_active_derogations(str(as_of_utc)) if as_of_utc else [],
            }
        )

    # ------------------------------------------------------------------ live ingest trigger
    async def api_ingest_status(_request: Request) -> Response:
        return JSONResponse(ingest.status())

    async def api_ingest_trigger(_request: Request) -> Response:
        code, payload = ingest.trigger()
        return JSONResponse(payload, status_code=code)

    # ------------------------------------------------------------------ copilot
    async def api_copilot_health(_request: Request) -> Response:
        model = os.environ.get("COPILOT_MODEL", "mistral-small-latest")
        return JSONResponse({"ok": bool(_mistral_api_key(repo_root)), "model": model})

    async def api_copilot(request: Request) -> Response:
        key = _mistral_api_key(repo_root)
        model = os.environ.get("COPILOT_MODEL", "mistral-small-latest")
        if not key:
            return JSONResponse({"error": "MISTRAL_API_KEY is not set in .env"}, status_code=503)
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "invalid JSON body"}, status_code=400)
        msgs = [
            {"role": m["role"], "content": m["content"]}
            for m in (body.get("messages") or [])
            if isinstance(m, dict) and m.get("role") in ("user", "assistant") and isinstance(m.get("content"), str)
        ][-12:]
        if not msgs:
            return JSONResponse({"error": "messages list is empty"}, status_code=400)
        ctx = json.dumps(body.get("context", {}), ensure_ascii=False)[:14000]
        payload = {
            "model": model,
            "temperature": 0.2,
            "max_tokens": 400,
            "messages": [{"role": "system", "content": COPILOT_SYSTEM_PROMPT + "\n\nDashboard context (JSON):\n" + ctx}] + msgs,
        }
        t0 = time.perf_counter()
        try:
            async with httpx.AsyncClient(timeout=45.0) as client:
                resp = await client.post(
                    "https://api.mistral.ai/v1/chat/completions",
                    json=payload,
                    headers={"Authorization": f"Bearer {key}", "Accept": "application/json"},
                )
            if resp.status_code >= 400:
                return JSONResponse(
                    {"error": f"Mistral API error {resp.status_code}: {resp.text[:300]}"},
                    status_code=502,
                )
            out = resp.json()
            content = out["choices"][0]["message"]["content"]
            if isinstance(content, list):
                content = "".join(c.get("text", "") for c in content if isinstance(c, dict))
            return JSONResponse(
                {
                    "reply": str(content).strip(),
                    "model": out.get("model", model),
                    "latency_ms": int((time.perf_counter() - t0) * 1000),
                    "usage": out.get("usage"),
                }
            )
        except Exception as err:  # pragma: no cover - external network call
            return JSONResponse({"error": str(err)[:300]}, status_code=502)

    routes: list[Any] = [
        Route("/", index, methods=["GET"]),
        Route("/data/{name:str}", get_data_file, methods=["GET"]),
        Route("/api/health", api_health, methods=["GET"]),
        Route("/api/cycles", api_cycles, methods=["GET"]),
        Route("/api/data/demand-load", api_demand_load, methods=["GET"]),
        Route("/api/runs", api_create_run, methods=["POST"]),
        Route("/api/runs", api_list_runs, methods=["GET"]),
        Route("/api/runs/{run_id:str}", api_get_run, methods=["GET"]),
        Route("/api/runs/{run_id:str}/events", api_run_events, methods=["GET"]),
        Route("/api/runs/{run_id:str}/cancel", api_cancel_run, methods=["POST"]),
        Route("/api/live", api_live_get, methods=["GET"]),
        Route("/api/live", api_live_post, methods=["POST"]),
        Route("/api/decisions", api_get_decisions, methods=["GET"]),
        Route("/api/decisions", api_post_decision, methods=["POST"]),
        Route("/api/decisions/{request_id:str}/revoke", api_revoke_decision, methods=["POST"]),
        Route("/api/decision", api_post_decision, methods=["POST"]),
        Route("/api/ingest/live", api_ingest_status, methods=["GET"]),
        Route("/api/ingest/live", api_ingest_trigger, methods=["POST"]),
        Route("/api/copilot/health", api_copilot_health, methods=["GET"]),
        Route("/api/copilot", api_copilot, methods=["POST"]),
    ]

    # Strict static mounts ONLY (never expose twin/tools/, README.md, .env, or .state/)
    for mount_path, sub in (("/src", "src"), ("/assets", "assets"), ("/vendor", "vendor")):
        directory = twin_dir / sub
        if directory.is_dir():
            routes.append(Mount(mount_path, app=StaticFiles(directory=str(directory)), name=sub))

    middleware = [
        Middleware(
            CORSMiddleware,
            allow_origin_regex=r"^https?://(127\.0\.0\.1|localhost)(:\d+)?$",
            allow_methods=["GET", "POST", "OPTIONS"],
            allow_headers=["Content-Type"],
        ),
        Middleware(_NoStoreMiddleware),
    ]
    app = Starlette(debug=False, routes=routes, middleware=middleware)
    app.state.heatwave_state = state
    app.state.heatwave_runs = runs
    app.state.get_store = get_store
    return app


def main(argv: list[str] | None = None) -> None:
    import argparse
    import uvicorn

    ap = argparse.ArgumentParser(description="Run Project Heatwave control-room Starlette + SSE server.")
    ap.add_argument("port", nargs="?", type=int, default=8777, help="TCP port on 127.0.0.1 (default: 8777)")
    ap.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    ap.add_argument("--data-mode", choices=("auto", "clickhouse", "local"), default=None, help="Override HEATWAVE_DATA_MODE")
    args = ap.parse_args(argv)

    app = create_app(data_mode=args.data_mode)
    st = app.state.get_store()
    has_key = bool(_mistral_api_key(ROOT))
    print(
        f"Project Heatwave control room → http://{args.host}:{args.port}  "
        f"(data: {st.source_name}, mistral key: {'found' if has_key else 'MISSING — deterministic mode available'})"
    )
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
