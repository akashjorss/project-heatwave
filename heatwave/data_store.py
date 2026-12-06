"""Unified, pickle-free, strictly causal data access layer for Project Heatwave.

Two interchangeable implementations share the same contract:
  - `ClickHouseDataStore`: queries ClickHouse Cloud directly using `FINAL`,
    `JSONExtract(..., 'Nullable(Float64)')`, and `argMax(..., ingested_at)` deduplication.
    Prefers read-only `CLICKHOUSE_TEAM_USER` for reads and `CLICKHOUSE_USER` for writes.
  - `LocalSnapshotStore`: reads portable, version-independent gzipped JSON snapshots under
    `data/snapshots/` plus `forecasts/` and `heatwave/edf_catalog_snapshot.json` (no Python
    `pickle` dependencies).

Every read carries explicit provenance (`store.source_name` = `"clickhouse_live"` or
`"local_snapshot"`) so downstream APIs and the dashboard never pretend local snapshot
data came from a live database query.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
import gzip
import json
import math
import os
from pathlib import Path
import re
import time
from typing import Any, Mapping, Sequence
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
PARIS_TZ = ZoneInfo("Europe/Paris")
SNAPSHOT_DIR = ROOT / "data" / "snapshots"

PLANT_PREFIX_MAP: dict[str, tuple[str, str]] = {
    "BELLEVILLE": ("belleville", "CNPE Belleville"),
    "BLAYAIS": ("blayais", "CNPE Blayais"),
    "BUGEY": ("bugey", "CNPE Bugey"),
    "CATTENOM": ("cattenom", "CNPE Cattenom"),
    "CHINON": ("chinon", "CNPE Chinon B"),
    "CHOOZ": ("chooz", "CNPE Chooz B"),
    "CIVAUX": ("civaux", "CNPE Civaux"),
    "CRUAS": ("cruas", "CNPE Cruas"),
    "DAMPIERRE": ("dampierre", "CNPE Dampierre"),
    "FLAMANVILLE": ("flamanville", "CNPE Flamanville"),
    "GOLFECH": ("golfech", "CNPE Golfech"),
    "GRAVELINES": ("gravelines", "CNPE Gravelines"),
    "NOGENT": ("nogent", "CNPE Nogent"),
    "PALUEL": ("paluel", "CNPE Paluel"),
    "PENLY": ("penly", "CNPE Penly"),
    "ST ALBAN": ("st_alban", "CNPE Saint-Alban"),
    "ST LAURENT": ("saint_laurent", "CNPE Saint-Laurent B"),
    "TRICASTIN": ("tricastin", "CNPE Tricastin"),
}

ALLOWED_WEATHER_FIELDS = frozenset(
    {
        "temperature_2m",
        "temperature_2m_previous_day1",
        "shortwave_radiation",
        "precipitation",
        "relative_humidity_2m",
        "wind_speed_10m",
    }
)


_TOKEN_KEY_SUFFIXES = ("_API_KEY", "_PUBLIC_KEY", "_SECRET_KEY", "_TOKEN")


def load_dotenv_once(env_path: Path | None = None) -> None:
    """Populate unset environment variables from `.env` (handling duplicate keys safely).

    Uses last-wins semantics for clean values, while refusing to let a malformed
    value containing internal whitespace/newlines overwrite a valid API key or token.
    """
    path = env_path or (ROOT / ".env")
    if not path.exists():
        return
    parsed: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        key = k.strip()
        val = v.strip().strip('"').strip("'").strip()
        if not key or val == "":
            continue
        is_token_key = key.endswith(_TOKEN_KEY_SUFFIXES)
        has_internal_ws = any(ch.isspace() for ch in val)
        if is_token_key and has_internal_ws:
            # Skip corrupted keychain prompt/multiline fragments on bearer/key headers
            continue
        parsed[key] = val
    for key, val in parsed.items():
        if key not in os.environ and val != "":
            os.environ[key] = val


def normalize_unit_name(name: str) -> str:
    """Normalize EDF fleet unit names to match REMIT notice unit names."""
    return (
        str(name)
        .strip()
        .upper()
        .replace("ST-LAURENT B", "ST LAURENT")
        .replace("ST-ALBAN", "ST ALBAN")
        .replace("CHINON B", "CHINON")
        .replace("CHOOZ B", "CHOOZ")
    )


def plant_from_unit(unit_name: str) -> tuple[str, str] | None:
    norm = normalize_unit_name(unit_name)
    for prefix, pair in PLANT_PREFIX_MAP.items():
        if norm.startswith(prefix + " "):
            return pair
    return None


def _to_ts(val: str | datetime | pd.Timestamp) -> pd.Timestamp:
    ts = pd.Timestamp(val)
    return ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")


def _iso_utc(val: str | datetime | pd.Timestamp) -> str:
    return _to_ts(val).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sql_str(val: str) -> str:
    """Strict safe literal quoting for ClickHouse identifiers/series keys."""
    if not re.fullmatch(r"[A-Za-z0-9_.\-: ]{1,120}", val):
        raise ValueError(f"Unsafe SQL filter literal: {val!r}")
    return "'" + val.replace("'", "\\'") + "'"


def _is_env_notice(notice: Mapping[str, Any]) -> bool:
    blob = f"{notice.get('cause') or ''} {notice.get('information_complementaire') or ''}"
    return bool(re.search(r"environnement|thermique|canicule", blob, re.I))


def _dedup_raw_notices(
    raw_notices: Sequence[Mapping[str, Any]],
    as_of_utc: pd.Timestamp,
    units: set[str] | None = None,
    fleet_keys: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Strictly causal REMIT deduplication: keep latest version published <= as_of_utc."""
    latest: dict[str, dict[str, Any]] = {}
    for raw in raw_notices:
        nom = normalize_unit_name(str(raw.get("nom") or ""))
        if fleet_keys is not None and nom not in fleet_keys:
            continue
        if units is not None and nom not in units:
            continue
        ntype = str(raw.get("type") or "")
        if ntype and ntype not in ("Planifiée", "Fortuite"):
            continue
        pub_raw = raw.get("date_de_publication") or raw.get("issued_at")
        start_raw = raw.get("date_de_debut") or raw.get("start_at")
        end_raw = raw.get("date_de_fin") or raw.get("end_at")
        if not (pub_raw and start_raw and end_raw):
            continue
        pub = _to_ts(pub_raw)
        if pub > as_of_utc:
            continue
        rid = str(raw.get("identifiant") or raw.get("remit_id") or "")
        if not rid:
            continue
        ver = int(raw.get("numero_de_version") or raw.get("version_num") or 0)
        prev = latest.get(rid)
        if prev is None or (ver, pub) > (prev["_ver"], prev["_pub"]):
            avail = raw.get("puissance_disponible_mw")
            pmax = raw.get("puissance_maximale_mw")
            latest[rid] = {
                "identifiant": rid,
                "numero_de_version": ver,
                "nom": nom,
                "status": str(raw.get("status") or ""),
                "type": ntype,
                "cause": raw.get("cause"),
                "information_complementaire": raw.get("information_complementaire"),
                "puissance_disponible_mw": float(avail) if avail is not None and not pd.isna(avail) else None,
                "puissance_maximale_mw": float(pmax) if pmax is not None and not pd.isna(pmax) else None,
                "_ver": ver,
                "_pub": pub,
                "_a": _to_ts(start_raw),
                "_b": _to_ts(end_raw),
                "_env": _is_env_notice(raw),
            }
    return [
        n
        for n in latest.values()
        if n["status"] not in ("Annulée", "Supprimée", "Cancelled", "Inactive")
        and n["puissance_disponible_mw"] is not None
    ]


def _derogation_covers(derog: Mapping[str, Any], unit: str, t0: pd.Timestamp, t1: pd.Timestamp) -> bool:
    units = {normalize_unit_name(u) for u in (derog.get("units") or [])}
    if unit not in units:
        return False
    f_raw = derog.get("from_utc")
    u_raw = derog.get("until_utc")
    start = _to_ts(f_raw) if f_raw else pd.Timestamp.min.tz_localize("UTC")
    end = _to_ts(u_raw) if (u_raw and u_raw != "beyond 72 h") else pd.Timestamp.max.tz_localize("UTC")
    return start < t1 and end > t0


def _unit_avail_hour(
    notices: Sequence[Mapping[str, Any]],
    fleet: Mapping[str, float],
    unit: str,
    t0: pd.Timestamp,
    t1: pd.Timestamp,
    active_derogations: Sequence[Mapping[str, Any]] = (),
    ignore_env: bool = False,
) -> float:
    cap = fleet[unit]
    avail = cap
    env_lifted = ignore_env or any(_derogation_covers(d, unit, t0, t1) for d in active_derogations)
    for n in notices:
        if n["nom"] != unit:
            continue
        if env_lifted and n["_env"]:
            continue
        if n["_a"] < t1 and n["_b"] > t0:
            avail = min(avail, float(n["puissance_disponible_mw"]))
    return max(0.0, avail)


@dataclass
class WeatherForecastResult:
    series: pd.Series
    run_issued_utc: str | None
    source: str
    missing_hours: int


class BaseDataStore:
    """Shared causal fleet calculations built on top of abstract series/REMIT fetchers."""

    source_name: str = "base"

    def ping(self) -> tuple[bool, str]:
        raise NotImplementedError

    def get_river_temp(self, station_id: str, start_utc: str | datetime, end_utc: str | datetime) -> pd.Series:
        """Hourly river temperature in [start_utc, end_utc) (strictly < end_utc)."""
        raise NotImplementedError

    def get_river_flow_daily(self, station_id: str, start_date: str | date, end_date: str | date) -> pd.Series:
        """Daily mean river flow (m3/s) with UTC midnight index in [start_date, end_date) (< end_date)."""
        raise NotImplementedError

    def get_upstream_flows(
        self, station_ids: Sequence[str], start_date: str | date, end_date: str | date
    ) -> dict[str, pd.Series]:
        return {sid: self.get_river_flow_daily(sid, start_date, end_date) for sid in station_ids}

    def get_national_load(self, start_utc: str | datetime, end_utc: str | datetime) -> pd.Series:
        """Canonical hourly national load (MW) from Energy-Charts `Load` in [start_utc, end_utc)."""
        raise NotImplementedError

    def get_national_demand_cons_def(self, start_utc: str | datetime, end_utc: str | datetime) -> pd.Series:
        """Separate consolidated RTE éCO2mix demand (MW) — never mixed silently with `Load`."""
        raise NotImplementedError

    def get_day_ahead_prices(self, start_utc: str | datetime, end_utc: str | datetime) -> pd.Series:
        """Hourly EPEX SPOT France day-ahead prices (EUR/MWh) in [start_utc, end_utc)."""
        raise NotImplementedError

    def get_weather_history(
        self, series_keys: Sequence[str], field: str, start_utc: str | datetime, end_utc: str | datetime
    ) -> pd.Series:
        """Near-observation hourly weather mean across `series_keys`, strictly < end_utc."""
        raise NotImplementedError

    def get_weather_forecast(
        self,
        series_keys: Sequence[str],
        field: str,
        issue_utc: str | datetime,
        horizon_h: int,
        lead_lag_h: int = 6,
        allow_live_api_table: bool = False,
    ) -> WeatherForecastResult:
        """Strictly causal weather forecast published at or before `issue_utc - lead_lag_h`."""
        raise NotImplementedError

    def get_fleet_units(self) -> dict[str, float]:
        """Normalized unit name -> installed capacity (MW)."""
        raise NotImplementedError

    def get_remit_notices(
        self, as_of_utc: str | datetime, units: Sequence[str] | None = None
    ) -> list[dict[str, Any]]:
        """Deduplicated active REMIT notices published at or before `as_of_utc`."""
        raise NotImplementedError

    def get_thermal_limits(self, plant_key: str | None = None) -> dict[str, list[dict[str, Any]]]:
        lim_path = ROOT / "flow" / "data" / "limits.json"
        if lim_path.exists():
            data = json.loads(lim_path.read_text(encoding="utf-8"))
            if plant_key is not None:
                return {plant_key: data.get(plant_key, [])}
            return data
        return {}

    def get_published_day_ahead_summary(self, as_of_utc: str | datetime) -> dict[str, Any] | None:
        """Day-ahead prices known at `as_of_utc` (delivery day D in Europe/Paris, published D-1 ~12:45)."""
        asof = _to_ts(as_of_utc)
        paris_day = asof.tz_convert(PARIS_TZ).date()
        # Local day D ends at local midnight of D+1; inclusive last hour starts 1h earlier.
        day_end_utc = pd.Timestamp(datetime(paris_day.year, paris_day.month, paris_day.day, tzinfo=PARIS_TZ) + timedelta(days=1)).tz_convert("UTC")
        # If after 13:00 Paris time, D+1 day-ahead prices are also published.
        if asof.tz_convert(PARIS_TZ).hour >= 13:
            day_end_utc = pd.Timestamp(datetime(paris_day.year, paris_day.month, paris_day.day, tzinfo=PARIS_TZ) + timedelta(days=2)).tz_convert("UTC")
        series = self.get_day_ahead_prices(asof, day_end_utc).dropna()
        if series.empty:
            return None
        return {
            "window_utc": f"{_iso_utc(asof)} to {_iso_utc(series.index[-1])}",
            "peak_eur_mwh": round(float(series.max()), 2),
            "peak_hour_utc": series.idxmax().strftime("%H:%M"),
            "min_eur_mwh": round(float(series.min()), 2),
            "min_hour_utc": series.idxmin().strftime("%H:%M"),
            "mean_eur_mwh": round(float(series.mean()), 2),
            "hours_at_or_below_zero": int((series <= 0).sum()),
        }

    def hourly_availability(
        self,
        as_of_utc: str | datetime,
        units: Sequence[str],
        hours: Sequence[pd.Timestamp],
        active_derogations: Sequence[Mapping[str, Any]] = (),
    ) -> tuple[dict[str, list[float]], list[dict[str, Any]]]:
        fleet = self.get_fleet_units()
        norm_units = [normalize_unit_name(u) for u in units]
        notices = self.get_remit_notices(as_of_utc, units=norm_units)
        h1 = pd.Timedelta(hours=1)
        out = {
            u: [_unit_avail_hour(notices, fleet, u, h, h + h1, active_derogations=active_derogations) for h in hours]
            for u in norm_units
        }
        return out, notices

    def compute_national_state(
        self,
        as_of_utc: str | datetime,
        active_derogations: Sequence[Mapping[str, Any]] = (),
        horizon_h: int = 72,
    ) -> dict[str, Any]:
        asof = _to_ts(as_of_utc)
        fleet = self.get_fleet_units()
        notices = self.get_remit_notices(asof)
        h1 = pd.Timedelta(hours=1)
        hours = [asof + pd.Timedelta(hours=i) for i in range(horizon_h + 1)]

        def offline_at(t: pd.Timestamp, ignore_env: bool = False) -> float:
            return sum(
                fleet[u]
                - _unit_avail_hour(notices, fleet, u, t, t + h1, active_derogations=active_derogations, ignore_env=ignore_env)
                for u in fleet
            )

        off = [offline_at(t, ignore_env=False) for t in hours]
        env_now = off[0] - offline_at(asof, ignore_env=True)
        env_max = max(offline_at(t, ignore_env=False) - offline_at(t, ignore_env=True) for t in hours[::3])

        plants_map: dict[str, dict[str, Any]] = {}
        horizon_end = asof + pd.Timedelta(hours=horizon_h)
        for n in notices:
            if n["_a"] < horizon_end and n["_b"] > asof and float(n["puissance_disponible_mw"]) < fleet[n["nom"]]:
                pair = plant_from_unit(n["nom"])
                if not pair:
                    continue
                pk, pn = pair
                plants_map.setdefault(pk, {"plant_key": pk, "plant_name": pn, "notices": []})["notices"].append(n)

        out_plants: list[dict[str, Any]] = []
        for pk, p in plants_map.items():
            p_units = sorted(u for u in fleet if (plant_from_unit(u) or ("", ""))[0] == pk)
            now_mw = sum(_unit_avail_hour(notices, fleet, u, asof, asof + h1, active_derogations=active_derogations) for u in p_units)
            d24_mw = sum(
                _unit_avail_hour(notices, fleet, u, asof + pd.Timedelta(hours=24), asof + pd.Timedelta(hours=25), active_derogations=active_derogations)
                for u in p_units
            )
            mn_mw = min(
                sum(_unit_avail_hour(notices, fleet, u, t, t + h1, active_derogations=active_derogations) for u in p_units)
                for t in hours
            )
            has_active_derog = any(d.get("plant_key") == pk for d in active_derogations)
            out_plants.append(
                {
                    "plant_key": pk,
                    "plant_name": p["plant_name"],
                    "installed_mw": round(sum(fleet[u] for u in p_units)),
                    "available_mw_now": round(now_mw),
                    "available_mw_24h": round(d24_mw),
                    "min_available_mw_72h": round(mn_mw),
                    "environmental_constraint": any(n["_env"] for n in p["notices"]),
                    "under_active_derogation": has_active_derog,
                    "notices": p["notices"],
                }
            )
        return {
            "fleet_installed_mw": round(sum(fleet.values())),
            "offline_now_mw": round(off[0]),
            "offline_24h_mw": round(off[min(24, len(off) - 1)]),
            "offline_max_72h_mw": round(max(off)),
            "offline_env_now_mw": round(max(0.0, env_now)),
            "offline_env_max_72h_mw": round(max(0.0, env_max)),
            "plants": sorted(out_plants, key=lambda p: p["available_mw_now"] - p["installed_mw"]),
        }

    def compute_env_recoverable(
        self,
        as_of_utc: str | datetime,
        hours: Sequence[pd.Timestamp],
        active_derogations: Sequence[Mapping[str, Any]] = (),
    ) -> dict[str, dict[str, Any]]:
        """Per-plant MW removable by a NEW ASN derogation (excludes maintenance & already-approved derogations)."""
        asof = _to_ts(as_of_utc)
        fleet = self.get_fleet_units()
        notices = self.get_remit_notices(asof)
        h1 = pd.Timedelta(hours=1)
        out: dict[str, dict[str, Any]] = {}
        for u in sorted(fleet):
            rec = [
                max(
                    0.0,
                    _unit_avail_hour(notices, fleet, u, t, t + h1, active_derogations=active_derogations, ignore_env=True)
                    - _unit_avail_hour(notices, fleet, u, t, t + h1, active_derogations=active_derogations, ignore_env=False),
                )
                for t in hours
            ]
            if max(rec) <= 0.0:
                continue
            pair = plant_from_unit(u)
            if not pair:
                continue
            pk, pn = pair
            entry = out.setdefault(pk, {"plant_key": pk, "plant_name": pn, "units": {}, "notices": []})
            entry["units"][u] = rec
            for n in notices:
                if n["_env"] and n["nom"] == u and n["_a"] < hours[-1] + h1 and n["_b"] > hours[0]:
                    entry["notices"].append(n)
        return out

    def save_forecast_rows(self, rows: Sequence[tuple[Any, ...]]) -> bool:
        return False

    def save_decision_event(self, event: Mapping[str, Any]) -> bool:
        return False


class ClickHouseDataStore(BaseDataStore):
    """Live ClickHouse Cloud data store using strictly causal, NULL-safe SQL queries."""

    source_name = "clickhouse_live"

    def __init__(self, timeout_s: int = 30) -> None:
        load_dotenv_once()
        self.host = os.getenv("CLICKHOUSE_HOST", "").strip()
        if not self.host:
            raise RuntimeError("CLICKHOUSE_HOST is not configured")
        self.port = int(os.getenv("CLICKHOUSE_PORT", "8443").strip())
        self.database = os.getenv("CLICKHOUSE_DATABASE", "project_heatwave").strip()
        self.secure = os.getenv("CLICKHOUSE_SECURE", "true").strip().lower() != "false"
        # Prefer read-only team credentials for queries; keep read-write credentials for inserts.
        self.read_user = (os.getenv("CLICKHOUSE_TEAM_USER") or os.getenv("CLICKHOUSE_USER") or "default").strip()
        self.read_password = (os.getenv("CLICKHOUSE_TEAM_PASSWORD") or os.getenv("CLICKHOUSE_PASSWORD") or "").strip()
        self.write_user = os.getenv("CLICKHOUSE_USER", "").strip()
        self.write_password = os.getenv("CLICKHOUSE_PASSWORD", "").strip()
        self.timeout_s = timeout_s
        self._fleet_cache: dict[str, float] | None = None

    def query_json(self, sql: str, timeout: int | None = None) -> tuple[list[dict[str, Any]], float]:
        scheme = "https" if self.secure else "http"
        qs = urllib.parse.urlencode({"database": self.database, "default_format": "JSON"})
        url = f"{scheme}://{self.host}:{self.port}/?{qs}"
        auth = base64.b64encode(f"{self.read_user}:{self.read_password}".encode("utf-8")).decode("ascii")
        req = urllib.request.Request(
            url,
            data=sql.encode("utf-8"),
            headers={"Authorization": f"Basic {auth}", "Content-Type": "text/plain; charset=utf-8"},
            method="POST",
        )
        t0 = time.perf_counter()
        with urllib.request.urlopen(req, timeout=timeout or self.timeout_s) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        return payload.get("data", []), round((time.perf_counter() - t0) * 1000.0, 1)

    def ping(self) -> tuple[bool, str]:
        try:
            rows, ms = self.query_json("SELECT 1 AS ok", timeout=5)
            return (bool(rows and rows[0].get("ok") == 1), f"ok ({ms} ms)")
        except Exception as exc:
            return (False, str(exc)[:180])

    @staticmethod
    def _rows_to_hourly_series(rows: list[dict[str, Any]], ts_col: str, val_col: str) -> pd.Series:
        if not rows:
            return pd.Series(dtype=float, index=pd.DatetimeIndex([], tz="UTC"))
        idx = pd.to_datetime([r[ts_col] for r in rows], utc=True)
        vals = [float(r[val_col]) if r.get(val_col) is not None else math.nan for r in rows]
        return pd.Series(vals, index=idx, dtype=float).sort_index().resample("1h").mean()

    def get_river_temp(self, station_id: str, start_utc: str | datetime, end_utc: str | datetime) -> pd.Series:
        s0 = _to_ts(start_utc).strftime("%Y-%m-%d %H:%M:%S")
        s1 = _to_ts(end_utc).strftime("%Y-%m-%d %H:%M:%S")
        rows, _ = self.query_json(
            f"""
            SELECT observed_at AS ts,
                   argMax(JSONExtract(payload, 'resultat', 'Nullable(Float64)'), ingested_at) AS v
            FROM source_records FINAL
            WHERE source = 'hubeau_river_temperature'
              AND series_key = {_sql_str(station_id)}
              AND observed_at >= toDateTime64('{s0}', 3, 'UTC')
              AND observed_at < toDateTime64('{s1}', 3, 'UTC')
            GROUP BY ts
            HAVING v IS NOT NULL AND v BETWEEN 0.0 AND 45.0
            ORDER BY ts
            """
        )
        return self._rows_to_hourly_series(rows, "ts", "v")

    def get_river_flow_daily(self, station_id: str, start_date: str | date, end_date: str | date) -> pd.Series:
        s0 = pd.Timestamp(start_date).strftime("%Y-%m-%d")
        s1 = pd.Timestamp(end_date).strftime("%Y-%m-%d")
        rows, _ = self.query_json(
            f"""
            SELECT toDate(observed_at) AS d,
                   argMax(JSONExtract(payload, 'resultat_obs_elab', 'Nullable(Float64)'), ingested_at) / 1000.0 AS v
            FROM source_records FINAL
            WHERE source = 'hubeau_river_flow'
              AND series_key = {_sql_str(station_id)}
              AND toDate(observed_at) >= toDate('{s0}')
              AND toDate(observed_at) < toDate('{s1}')
            GROUP BY d
            HAVING v IS NOT NULL AND v > 0.0
            ORDER BY d
            """
        )
        if not rows:
            return pd.Series(dtype=float, index=pd.DatetimeIndex([], tz="UTC"))
        idx = pd.to_datetime([r["d"] for r in rows], utc=True)
        vals = [float(r["v"]) for r in rows]
        return pd.Series(vals, index=idx, dtype=float).sort_index()

    def get_river_flow_live_latest(self, station_id: str, as_of_utc: str | datetime, lookback_hours: int = 48) -> float | None:
        end = _to_ts(as_of_utc)
        start = end - pd.Timedelta(hours=lookback_hours)
        rows, _ = self.query_json(
            f"""
            SELECT argMax(JSONExtract(payload, 'resultat_obs', 'Nullable(Float64)'), observed_at) / 1000.0 AS v
            FROM source_records FINAL
            WHERE source = 'hubeau_river_flow_live'
              AND series_key = {_sql_str(station_id)}
              AND observed_at >= toDateTime64('{start.strftime("%Y-%m-%d %H:%M:%S")}', 3, 'UTC')
              AND observed_at < toDateTime64('{end.strftime("%Y-%m-%d %H:%M:%S")}', 3, 'UTC')
            """
        )
        if rows and rows[0].get("v") is not None and float(rows[0]["v"]) > 0:
            return float(rows[0]["v"])
        return None

    def get_national_load(self, start_utc: str | datetime, end_utc: str | datetime) -> pd.Series:
        s0 = _to_ts(start_utc).strftime("%Y-%m-%d %H:%M:%S")
        s1 = _to_ts(end_utc).strftime("%Y-%m-%d %H:%M:%S")
        rows, _ = self.query_json(
            f"""
            SELECT observed_at AS ts,
                   argMax(JSONExtract(payload, 'Load', 'Nullable(Float64)'), ingested_at) AS v
            FROM source_records FINAL
            WHERE source = 'energy_charts_public_power'
              AND series_key = 'FR'
              AND observed_at >= toDateTime64('{s0}', 3, 'UTC')
              AND observed_at < toDateTime64('{s1}', 3, 'UTC')
            GROUP BY ts
            HAVING v IS NOT NULL AND v > 1000.0
            ORDER BY ts
            """
        )
        return self._rows_to_hourly_series(rows, "ts", "v")

    def get_national_demand_cons_def(self, start_utc: str | datetime, end_utc: str | datetime) -> pd.Series:
        s0 = _to_ts(start_utc).strftime("%Y-%m-%d %H:%M:%S")
        s1 = _to_ts(end_utc).strftime("%Y-%m-%d %H:%M:%S")
        rows, _ = self.query_json(
            f"""
            SELECT observed_at AS ts,
                   argMax(JSONExtract(payload, 'consommation', 'Nullable(Float64)'), ingested_at) AS v
            FROM source_records FINAL
            WHERE source = 'eco2mix-national-cons-def'
              AND observed_at >= toDateTime64('{s0}', 3, 'UTC')
              AND observed_at < toDateTime64('{s1}', 3, 'UTC')
            GROUP BY ts
            HAVING v IS NOT NULL AND v > 1000.0
            ORDER BY ts
            """
        )
        return self._rows_to_hourly_series(rows, "ts", "v")

    def get_day_ahead_prices(self, start_utc: str | datetime, end_utc: str | datetime) -> pd.Series:
        s0 = _to_ts(start_utc).strftime("%Y-%m-%d %H:%M:%S")
        s1 = _to_ts(end_utc).strftime("%Y-%m-%d %H:%M:%S")
        rows, _ = self.query_json(
            f"""
            SELECT observed_at AS ts,
                   argMax(JSONExtract(payload, 'price', 'Nullable(Float64)'), ingested_at) AS v
            FROM source_records FINAL
            WHERE source = 'energy_charts_price'
              AND series_key = 'FR'
              AND observed_at >= toDateTime64('{s0}', 3, 'UTC')
              AND observed_at < toDateTime64('{s1}', 3, 'UTC')
            GROUP BY ts
            HAVING v IS NOT NULL
            ORDER BY ts
            """
        )
        return self._rows_to_hourly_series(rows, "ts", "v")

    def get_weather_history(
        self, series_keys: Sequence[str], field: str, start_utc: str | datetime, end_utc: str | datetime
    ) -> pd.Series:
        if field not in ALLOWED_WEATHER_FIELDS:
            raise ValueError(f"Unsupported weather field: {field!r}")
        inl = ",".join(_sql_str(k) for k in series_keys)
        s0 = _to_ts(start_utc).strftime("%Y-%m-%d %H:%M:%S")
        s1 = _to_ts(end_utc).strftime("%Y-%m-%d %H:%M:%S")
        rows, _ = self.query_json(
            f"""
            WITH dedup AS (
                SELECT series_key, observed_at,
                       argMax(JSONExtract(payload, '{field}', 'Nullable(Float64)'), ingested_at) AS v
                FROM source_records FINAL
                WHERE source = 'open_meteo_previous_runs'
                  AND series_key IN ({inl})
                  AND observed_at >= toDateTime64('{s0}', 3, 'UTC')
                  AND observed_at < toDateTime64('{s1}', 3, 'UTC')
                GROUP BY series_key, observed_at
            )
            SELECT observed_at AS ts, avg(v) AS v
            FROM dedup
            WHERE v IS NOT NULL
            GROUP BY ts
            ORDER BY ts
            """
        )
        return self._rows_to_hourly_series(rows, "ts", "v")

    def get_weather_forecast(
        self,
        series_keys: Sequence[str],
        field: str,
        issue_utc: str | datetime,
        horizon_h: int,
        lead_lag_h: int = 6,
        allow_live_api_table: bool = False,
    ) -> WeatherForecastResult:
        """Causal archived ECMWF run (`issued_at <= issue_utc - lead_lag_h`), never leaking observations."""
        if field not in ALLOWED_WEATHER_FIELDS:
            raise ValueError(f"Unsupported weather field: {field!r}")
        t0 = _to_ts(issue_utc)
        cutoff = t0 - pd.Timedelta(hours=lead_lag_h)
        t1 = t0 + pd.Timedelta(hours=horizon_h)
        grid = pd.date_range(t0, periods=horizon_h, freq="1h", tz="UTC")
        inl = ",".join(_sql_str(k) for k in series_keys)

        rows, _ = self.query_json(
            f"""
            WITH per_site AS (
                SELECT series_key, observed_at,
                       argMaxIf(JSONExtract(payload, '{field}', 'Nullable(Float64)'), issued_at,
                                JSONExtract(payload, '{field}', 'Nullable(Float64)') IS NOT NULL) AS v,
                       maxIf(issued_at, JSONExtract(payload, '{field}', 'Nullable(Float64)') IS NOT NULL) AS run_ts
                FROM source_records FINAL
                WHERE source = 'open_meteo_archived'
                  AND series_key IN ({inl})
                  AND issued_at IS NOT NULL
                  AND issued_at <= toDateTime64('{cutoff.strftime("%Y-%m-%d %H:%M:%S")}', 3, 'UTC')
                  AND observed_at >= toDateTime64('{t0.strftime("%Y-%m-%d %H:%M:%S")}', 3, 'UTC')
                  AND observed_at < toDateTime64('{t1.strftime("%Y-%m-%d %H:%M:%S")}', 3, 'UTC')
                GROUP BY series_key, observed_at
            )
            SELECT observed_at AS ts, avg(v) AS v, max(run_ts) AS run_ts
            FROM per_site
            WHERE v IS NOT NULL
            GROUP BY ts
            ORDER BY ts
            """
        )
        if rows:
            s = self._rows_to_hourly_series(rows, "ts", "v").reindex(grid)
            run_ts = max((_to_ts(r["run_ts"]) for r in rows if r.get("run_ts")), default=None)
            return WeatherForecastResult(
                series=s,
                run_issued_utc=_iso_utc(run_ts) if run_ts is not None else None,
                source="open_meteo_archived",
                missing_hours=int(s.isna().sum()),
            )

        # Only allow `open_meteo_live` when running near real time (`now()`)!
        if allow_live_api_table and abs((pd.Timestamp.now(tz="UTC") - t0).total_seconds()) <= 36 * 3600:
            lrows, _ = self.query_json(
                f"""
                WITH per_site AS (
                    SELECT series_key, observed_at,
                           argMax(JSONExtract(payload, '{field}', 'Nullable(Float64)'), ingested_at) AS v
                    FROM source_records FINAL
                    WHERE source = 'open_meteo_live'
                      AND series_key IN ({inl})
                      AND observed_at >= toDateTime64('{t0.strftime("%Y-%m-%d %H:%M:%S")}', 3, 'UTC')
                      AND observed_at < toDateTime64('{t1.strftime("%Y-%m-%d %H:%M:%S")}', 3, 'UTC')
                    GROUP BY series_key, observed_at
                )
                SELECT observed_at AS ts, avg(v) AS v
                FROM per_site
                WHERE v IS NOT NULL
                GROUP BY ts
                ORDER BY ts
                """
            )
            if lrows:
                s = self._rows_to_hourly_series(lrows, "ts", "v").reindex(grid)
                return WeatherForecastResult(
                    series=s,
                    run_issued_utc=_iso_utc(t0),
                    source="open_meteo_live",
                    missing_hours=int(s.isna().sum()),
                )

        # Never fall back to plain observed weather past t0!
        empty = pd.Series(math.nan, index=grid, dtype=float)
        return WeatherForecastResult(series=empty, run_issued_utc=None, source="unavailable_causal", missing_hours=horizon_h)

    def get_fleet_units(self) -> dict[str, float]:
        if self._fleet_cache is not None:
            return dict(self._fleet_cache)
        rows, _ = self.query_json(
            """
            SELECT JSONExtractString(payload, 'tranche') AS tranche,
                   argMax(JSONExtract(payload, 'puissance_installee', 'Nullable(Float64)'), ingested_at) AS mw
            FROM source_records FINAL
            WHERE source = 'edf_nuclear_fleet'
            GROUP BY tranche
            HAVING tranche != '' AND mw IS NOT NULL AND mw > 0
            """
        )
        self._fleet_cache = {normalize_unit_name(r["tranche"]): float(r["mw"]) for r in rows}
        return dict(self._fleet_cache)

    def get_remit_notices(
        self, as_of_utc: str | datetime, units: Sequence[str] | None = None
    ) -> list[dict[str, Any]]:
        asof = _to_ts(as_of_utc)
        w0 = (asof - pd.Timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
        w1 = (asof + pd.Timedelta(days=5)).strftime("%Y-%m-%d %H:%M:%S")
        asof_s = asof.strftime("%Y-%m-%d %H:%M:%S")
        rows, _ = self.query_json(
            f"""
            SELECT payload
            FROM source_records FINAL
            WHERE source IN ('edf_remit_history', 'edf_remit_live')
              AND JSONExtractString(payload, 'filiere') = 'Nucléaire'
              AND JSONExtractString(payload, 'type') IN ('Planifiée', 'Fortuite')
              AND parseDateTime64BestEffortOrNull(JSONExtractString(payload, 'date_de_publication'), 3, 'UTC') <= toDateTime64('{asof_s}', 3, 'UTC')
              AND parseDateTime64BestEffortOrNull(JSONExtractString(payload, 'date_de_fin'), 3, 'UTC') > toDateTime64('{w0}', 3, 'UTC')
              AND parseDateTime64BestEffortOrNull(JSONExtractString(payload, 'date_de_debut'), 3, 'UTC') < toDateTime64('{w1}', 3, 'UTC')
            """
        )
        parsed = [json.loads(r["payload"]) for r in rows if r.get("payload")]
        fleet = self.get_fleet_units()
        unit_set = {normalize_unit_name(u) for u in units} if units else None
        return _dedup_raw_notices(parsed, asof, units=unit_set, fleet_keys=set(fleet))

    def save_forecast_rows(self, rows: Sequence[tuple[Any, ...]]) -> bool:
        if not rows or not self.write_user or not self.write_password:
            return False
        try:
            import clickhouse_connect

            client = clickhouse_connect.get_client(
                host=self.host,
                port=self.port,
                database=self.database,
                username=self.write_user,
                password=self.write_password,
                secure=self.secure,
                connect_timeout=8,
                send_receive_timeout=20,
            )
            cols = (
                "forecast_id", "created_at", "model_size", "plant_key", "target_name",
                "series_key", "origin_at", "horizon_h", "target_at",
                "q10", "q25", "q50", "q75", "q90", "actual_value", "latency_ms",
            )
            client.insert("timestral_forecasts", list(rows), column_names=cols)
            return True
        except Exception:
            return False

    def save_decision_event(self, event: Mapping[str, Any]) -> bool:
        if not self.write_user or not self.write_password:
            return False
        try:
            import clickhouse_connect

            client = clickhouse_connect.get_client(
                host=self.host,
                port=self.port,
                database=self.database,
                username=self.write_user,
                password=self.write_password,
                secure=self.secure,
                connect_timeout=8,
                send_receive_timeout=15,
            )
            row = (
                str(event.get("event_id") or ""),
                _to_ts(event["recorded_at_utc"]).to_pydatetime(),
                str(event.get("request_id") or ""),
                str(event.get("run_id") or ""),
                _to_ts(event["as_of_utc"]).to_pydatetime() if event.get("as_of_utc") else datetime.now(UTC),
                str(event.get("plant_key") or ""),
                str(event.get("decision") or ""),
                str(event.get("operator") or "operator"),
                str(event.get("note") or ""),
                str(event.get("langfuse_trace_id") or ""),
                _to_ts(event["from_utc"]).to_pydatetime() if event.get("from_utc") else None,
                _to_ts(event["until_utc"]).to_pydatetime()
                if (event.get("until_utc") and event.get("until_utc") != "beyond 72 h")
                else None,
                float(event.get("recoverable_mw_peak") or 0.0),
            )
            cols = (
                "event_id", "recorded_at", "request_id", "run_id", "as_of_utc",
                "plant_key", "decision", "operator", "note", "langfuse_trace_id",
                "from_utc", "until_utc", "recoverable_mw_peak",
            )
            client.insert("hitl_decision_events", [row], column_names=cols)
            return True
        except Exception:
            return False


class LocalSnapshotStore(BaseDataStore):
    """Portable, pickle-free local snapshot data store backed by `data/snapshots/*.json.gz`."""

    source_name = "local_snapshot"

    def __init__(self, snapshot_dir: str | Path | None = None, root: str | Path | None = None) -> None:
        self.root = Path(root) if root is not None else ROOT
        self.snapshot_dir = Path(snapshot_dir) if snapshot_dir is not None else (self.root / "data" / "snapshots")
        self._series: dict[str, pd.Series] | None = None
        self._upstream: dict[str, pd.Series] | None = None
        self._remit_raw: list[dict[str, Any]] | None = None
        self._fleet: dict[str, float] | None = None

    def ping(self) -> tuple[bool, str]:
        ok = (self.snapshot_dir / "series.json.gz").exists() and (self.snapshot_dir / "remit.json.gz").exists()
        return (ok, f"snapshots at {self.snapshot_dir}" if ok else "snapshots missing; run heatwave/data_store.py --export-pickles")

    @staticmethod
    def _read_gz_json(path: Path) -> Any:
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            return json.load(fh)

    def _load_series(self) -> dict[str, pd.Series]:
        if self._series is None:
            raw = self._read_gz_json(self.snapshot_dir / "series.json.gz")
            out: dict[str, pd.Series] = {}
            for key, blob in raw.items():
                idx = pd.to_datetime(blob["t"], utc=True)
                vals = [float(v) if v is not None else math.nan for v in blob["v"]]
                out[key] = pd.Series(vals, index=idx, dtype=float).sort_index()
            self._series = out
        return self._series

    def _load_upstream(self) -> dict[str, pd.Series]:
        if self._upstream is None:
            p = self.snapshot_dir / "upstream_flow.json.gz"
            if not p.exists():
                self._upstream = {}
            else:
                raw = self._read_gz_json(p)
                idx = pd.to_datetime(raw["dates"], utc=True)
                self._upstream = {
                    k: pd.Series([float(v) if v is not None else math.nan for v in vals], index=idx, dtype=float).sort_index()
                    for k, vals in raw["stations"].items()
                }
        return self._upstream

    def _load_remit(self) -> tuple[list[dict[str, Any]], dict[str, float]]:
        if self._remit_raw is None or self._fleet is None:
            raw = self._read_gz_json(self.snapshot_dir / "remit.json.gz")
            self._remit_raw = raw["notices"]
            self._fleet = {normalize_unit_name(k): float(v) for k, v in raw["fleet"].items()}
        return self._remit_raw, self._fleet

    @staticmethod
    def _slice_strict(series: pd.Series, start_utc: str | datetime, end_utc: str | datetime) -> pd.Series:
        t0, t1 = _to_ts(start_utc), _to_ts(end_utc)
        return series[(series.index >= t0) & (series.index < t1)].copy()

    def get_river_temp(self, station_id: str, start_utc: str | datetime, end_utc: str | datetime) -> pd.Series:
        if station_id != "04051850":
            return pd.Series(dtype=float, index=pd.DatetimeIndex([], tz="UTC"))
        return self._slice_strict(self._load_series()["rt"], start_utc, end_utc)

    def get_river_flow_daily(self, station_id: str, start_date: str | date, end_date: str | date) -> pd.Series:
        t0 = _to_ts(pd.Timestamp(start_date).strftime("%Y-%m-%dT00:00:00Z"))
        t1 = _to_ts(pd.Timestamp(end_date).strftime("%Y-%m-%dT00:00:00Z"))
        up = self._load_upstream()
        if station_id in up:
            s = up[station_id]
            return s[(s.index >= t0) & (s.index < t1)].copy()
        if station_id == "K435001010":
            s = self._load_series()["flow"]
            return s[(s.index >= t0) & (s.index < t1)].copy()
        return pd.Series(dtype=float, index=pd.DatetimeIndex([], tz="UTC"))

    def get_national_load(self, start_utc: str | datetime, end_utc: str | datetime) -> pd.Series:
        return self._slice_strict(self._load_series()["load"], start_utc, end_utc)

    def get_national_demand_cons_def(self, start_utc: str | datetime, end_utc: str | datetime) -> pd.Series:
        return self._slice_strict(self._load_series()["dem"], start_utc, end_utc)

    def get_day_ahead_prices(self, start_utc: str | datetime, end_utc: str | datetime) -> pd.Series:
        return self._slice_strict(self._load_series()["price"], start_utc, end_utc)

    def get_weather_history(
        self, series_keys: Sequence[str], field: str, start_utc: str | datetime, end_utc: str | datetime
    ) -> pd.Series:
        # Local snapshot stores historical river air temp inside twin/data/replay.json (for 14 Jun - 5 Jul)
        if field == "temperature_2m" and any("laurent" in k for k in series_keys):
            rp_path = self.root / "twin" / "data" / "replay.json"
            if rp_path.exists():
                rp = json.loads(rp_path.read_text(encoding="utf-8"))
                idx = pd.to_datetime(rp["t"], utc=True)
                vals = [float(v) if v is not None else math.nan for v in rp.get("air_temp_c", [])]
                if len(vals) == len(idx):
                    return self._slice_strict(pd.Series(vals, index=idx, dtype=float), start_utc, end_utc)
        return pd.Series(dtype=float, index=pd.DatetimeIndex([], tz="UTC"))

    def get_weather_forecast(
        self,
        series_keys: Sequence[str],
        field: str,
        issue_utc: str | datetime,
        horizon_h: int,
        lead_lag_h: int = 6,
        allow_live_api_table: bool = False,
    ) -> WeatherForecastResult:
        """Read saved causal forecast covariates from `forecasts/*.json` if matching `issue_utc` date."""
        t0 = _to_ts(issue_utc)
        origin_key = t0.normalize().strftime("%Y-%m-%dT00:00:00Z")
        grid = pd.date_range(t0, periods=horizon_h, freq="1h", tz="UTC")
        if field == "temperature_2m" and any("laurent" in k for k in series_keys):
            p = self.root / "forecasts" / "river_temp_c.json"
            if p.exists():
                doc = json.loads(p.read_text(encoding="utf-8"))
                cyc = next((c for c in doc.get("cycles", []) if c["origin_utc"] == origin_key), None)
                if cyc and cyc.get("input_air_temp_fc_c"):
                    c_idx = pd.date_range(_to_ts(cyc["target_start_utc"]), periods=len(cyc["input_air_temp_fc_c"]), freq="1h", tz="UTC")
                    s = pd.Series(cyc["input_air_temp_fc_c"], index=c_idx, dtype=float).reindex(grid)
                    return WeatherForecastResult(
                        series=s,
                        run_issued_utc=cyc.get("weather_run_used_utc"),
                        source="local_snapshot:river_temp_c.json",
                        missing_hours=int(s.isna().sum()),
                    )
        if field in ("temperature_2m", "temperature_2m_previous_day1"):
            p = self.root / "forecasts" / "demand_mw.json"
            if p.exists():
                doc = json.loads(p.read_text(encoding="utf-8"))
                cyc = next((c for c in doc.get("cycles", []) if c["origin_utc"] == origin_key), None)
                if cyc and cyc.get("input_temp_fc_c"):
                    c_idx = pd.date_range(_to_ts(cyc["target_start_utc"]), periods=len(cyc["input_temp_fc_c"]), freq="1h", tz="UTC")
                    s = pd.Series(cyc["input_temp_fc_c"], index=c_idx, dtype=float).reindex(grid)
                    return WeatherForecastResult(
                        series=s,
                        run_issued_utc=origin_key,
                        source="local_snapshot:demand_mw.json",
                        missing_hours=int(s.isna().sum()),
                    )
        return WeatherForecastResult(
            series=pd.Series(math.nan, index=grid, dtype=float),
            run_issued_utc=None,
            source="unavailable_local",
            missing_hours=horizon_h,
        )

    def get_fleet_units(self) -> dict[str, float]:
        _, fleet = self._load_remit()
        return dict(fleet)

    def get_remit_notices(
        self, as_of_utc: str | datetime, units: Sequence[str] | None = None
    ) -> list[dict[str, Any]]:
        notices, fleet = self._load_remit()
        unit_set = {normalize_unit_name(u) for u in units} if units else None
        return _dedup_raw_notices(notices, _to_ts(as_of_utc), units=unit_set, fleet_keys=set(fleet))


def get_data_store(mode: str | None = None, root: Path | None = None) -> BaseDataStore:
    """Return a ClickHouseDataStore or LocalSnapshotStore based on `mode` (`auto|clickhouse|local`)."""
    load_dotenv_once((root or ROOT) / ".env")
    chosen = (mode or os.getenv("HEATWAVE_DATA_MODE", "auto")).strip().lower()
    if chosen == "clickhouse":
        return ClickHouseDataStore()
    if chosen == "auto" and os.getenv("CLICKHOUSE_HOST", "").strip():
        try:
            ch = ClickHouseDataStore()
            ok, _ = ch.ping()
            if ok:
                return ch
        except Exception:
            pass
    return LocalSnapshotStore(root=root)


def export_pickles_to_snapshots(flow_data_dir: Path | None = None, out_dir: Path | None = None) -> dict[str, int]:
    """One-time migration converting legacy pandas `flow/data/*.pkl` to portable `.json.gz`."""
    import pickle

    src = flow_data_dir or (ROOT / "flow" / "data")
    dst = out_dir or SNAPSHOT_DIR
    dst.mkdir(parents=True, exist_ok=True)
    counts: dict[str, int] = {}

    series_pkl = src / "series.pkl"
    if series_pkl.exists():
        raw_s = pickle.load(series_pkl.open("rb"))
        payload: dict[str, dict[str, list[Any]]] = {}
        for k, s in raw_s.items():
            s = s.dropna().sort_index()
            idx = pd.DatetimeIndex(s.index)
            idx = idx.tz_localize("UTC") if idx.tz is None else idx.tz_convert("UTC")
            nd = 3 if k in ("rt", "flow") else 2
            payload[k] = {
                "t": [ts.strftime("%Y-%m-%dT%H:%M:%SZ") for ts in idx],
                "v": [round(float(v), nd) for v in s.to_numpy()],
            }
            counts[f"series.{k}"] = len(s)
        with gzip.open(dst / "series.json.gz", "wt", encoding="utf-8", compresslevel=6) as fh:
            json.dump(payload, fh, separators=(",", ":"))

    remit_pkl = src / "remit.pkl"
    if remit_pkl.exists():
        raw_r = pickle.load(remit_pkl.open("rb"))
        fleet = {normalize_unit_name(f["tranche"]): float(f["puissance_installee"]) for f in raw_r["fleet"]}
        keep_keys = (
            "identifiant", "numero_de_version", "nom", "status", "type", "cause",
            "information_complementaire", "date_de_publication", "date_de_debut",
            "date_de_fin", "puissance_disponible_mw", "puissance_maximale_mw", "filiere",
        )
        notices = [{k: n.get(k) for k in keep_keys} for n in raw_r["notices"]]
        counts["remit.notices"] = len(notices)
        counts["remit.fleet"] = len(fleet)
        with gzip.open(dst / "remit.json.gz", "wt", encoding="utf-8", compresslevel=6) as fh:
            json.dump({"fleet": fleet, "notices": notices}, fh, ensure_ascii=False, separators=(",", ":"))

    up_pkl = src / "upstream_flow.pkl"
    if up_pkl.exists():
        df = pickle.load(up_pkl.open("rb")).sort_index()
        dates = [pd.Timestamp(d).strftime("%Y-%m-%d") for d in df.index]
        stations = {
            str(col): [None if pd.isna(v) else round(float(v), 3) for v in df[col].to_numpy()]
            for col in df.columns
        }
        counts["upstream_flow.days"] = len(dates)
        with gzip.open(dst / "upstream_flow.json.gz", "wt", encoding="utf-8", compresslevel=6) as fh:
            json.dump({"dates": dates, "stations": stations}, fh, separators=(",", ":"))

    grid_pkl = src / "grid.pkl"
    if grid_pkl.exists():
        gdf = pickle.load(grid_pkl.open("rb")).sort_index()
        idx = pd.DatetimeIndex(gdf.index)
        idx = idx.tz_localize("UTC") if idx.tz is None else idx.tz_convert("UTC")
        g_payload = {
            "t": [ts.strftime("%Y-%m-%dT%H:%M:%SZ") for ts in idx],
            "columns": {
                str(col): [None if pd.isna(v) else round(float(v), 1) for v in gdf[col].to_numpy()]
                for col in gdf.columns
            },
        }
        counts["grid.rows"] = len(gdf)
        with gzip.open(dst / "grid.json.gz", "wt", encoding="utf-8", compresslevel=6) as fh:
            json.dump(g_payload, fh, separators=(",", ":"))

    return counts


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="Inspect or export Project Heatwave data snapshots.")
    ap.add_argument("--export-pickles", action="store_true", help="Convert flow/data/*.pkl to portable data/snapshots/*.json.gz")
    ap.add_argument("--mode", choices=("auto", "clickhouse", "local"), default="auto")
    args = ap.parse_args()
    if args.export_pickles:
        print(json.dumps(export_pickles_to_snapshots(), indent=2))
    else:
        st = get_data_store(args.mode)
        ok, msg = st.ping()
        print(json.dumps({"source": st.source_name, "ok": ok, "detail": msg}))
