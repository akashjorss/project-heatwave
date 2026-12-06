"""Causal Timestral probabilistic forecaster, live cycle forecasting, and backtest metrics.

Key post-hackathon fixes:
  - Resolves local cached weights (`TIMESTRAL_WEIGHTS` / `~/.cache/timestral/Timestral-{size}`)
    first so live offline inference works reliably without HuggingFace network calls.
  - Enforces **strict causality** on context (`< origin_at`, never including `origin_at`!) and
    known-future covariates (only archived weather runs issued `<= origin_at - 6h`, or
    `open_meteo_live` strictly when running near `now()`; NEVER plain `shortwave_radiation`
    or observed `temperature_2m` past `origin_at`, NEVER bidirectional backfill!).
  - Adds **real daily Timestral river-flow forecasting** (`forecast_live_cycle`) instead of
    fabricated `+/- 10%` persistence bands.
  - Exposes pure input-assembly helpers (`build_causal_series_context`, `build_causal_weather_cov`)
    tested directly by future-perturbation causality tests (`tests/test_causality.py`).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import math
import os
from pathlib import Path
import threading
import time
from typing import Any, Sequence
import uuid

import numpy as np
import pandas as pd

MODEL_REPOS: dict[str, str] = {
    "5M": "mistralai/Timestral-5M",
    "28M": "mistralai/Timestral-28M",
    "123M": "mistralai/Timestral-123M",
    "209M": "mistralai/Timestral-209M",
}

_MODEL_CACHE: dict[tuple[str, str], "HeatwaveForecaster"] = {}
_MODEL_LOCK = threading.Lock()
REPLAY_EPOCH_UTC = pd.Timestamp("2026-06-14T00:00:00Z")


def resolve_local_weights(model_size: str) -> str | None:
    """Return local weights directory path if cached on disk, else None."""
    env_path = os.getenv("TIMESTRAL_WEIGHTS", "").strip()
    if env_path and model_size in env_path:
        expanded = Path(os.path.expanduser(env_path))
        if expanded.exists():
            return str(expanded)
    default_dir = Path(os.path.expanduser(f"~/.cache/timestral/Timestral-{model_size}"))
    if default_dir.exists():
        return str(default_dir)
    return None


def forward_fill_only(arr: np.ndarray) -> np.ndarray:
    """Strictly causal forward-fill: NEVER fills missing slots from future values."""
    out = np.asarray(arr, dtype=np.float32).copy()
    last = np.nan
    for i in range(len(out)):
        if np.isfinite(out[i]):
            last = out[i]
        elif np.isfinite(last):
            out[i] = last
    return out


def build_causal_series_context(
    series: pd.Series,
    origin_utc: pd.Timestamp | datetime | str,
    context_steps: int,
    freq: str = "1h",
) -> np.ndarray:
    """Slice `context_steps` values **strictly before** `origin_utc` (`index < origin_utc`).

    Shifting or modifying any entry in `series` at timestamp `>= origin_utc` is guaranteed
    to leave the returned array bit-identical.
    """
    t0 = pd.Timestamp(origin_utc)
    t0 = t0.tz_localize("UTC") if t0.tzinfo is None else t0.tz_convert("UTC")
    step_delta = pd.Timedelta(hours=1) if freq == "1h" else pd.Timedelta(days=1)
    idx = pd.date_range(t0 - step_delta * context_steps, periods=context_steps, freq=freq, tz="UTC")
    assert idx[-1] < t0, "Causality invariant violated: context must end strictly before origin_utc"
    if series.empty:
        return np.full(context_steps, np.nan, dtype=np.float32)
    s = series.copy()
    s.index = pd.DatetimeIndex(s.index).tz_localize("UTC") if s.index.tz is None else pd.DatetimeIndex(s.index).tz_convert("UTC")
    s_past = s[s.index < t0]
    if s_past.index.has_duplicates:
        s_past = s_past.groupby(level=0).mean()
    return s_past.reindex(idx).to_numpy(dtype=np.float32)


def build_causal_weather_cov(
    hist_series: pd.Series,
    forecast_series: pd.Series,
    origin_utc: pd.Timestamp | datetime | str,
    context_steps: int,
    horizon_steps: int,
    freq: str = "1h",
) -> np.ndarray | None:
    """Stitch strictly past near-observations (`< origin_utc`) with causal forecasts (`>= origin_utc`).

    Never backfills future forecast values into missing past slots, and returns `None` if
    the future forecast slice is completely empty (forcing univariate/calendar-only fallback
    rather than leaking observed weather).
    """
    t0 = pd.Timestamp(origin_utc)
    t0 = t0.tz_localize("UTC") if t0.tzinfo is None else t0.tz_convert("UTC")
    hist = build_causal_series_context(hist_series, t0, context_steps, freq=freq)
    fut_idx = pd.date_range(t0, periods=horizon_steps, freq=freq, tz="UTC")
    if forecast_series.empty:
        return None
    fs = forecast_series.copy()
    fs.index = pd.DatetimeIndex(fs.index).tz_localize("UTC") if fs.index.tz is None else pd.DatetimeIndex(fs.index).tz_convert("UTC")
    fut = fs.reindex(fut_idx).to_numpy(dtype=np.float32)
    if not np.isfinite(fut).any():
        return None
    # Forward-fill strictly within the future forecast slice (no backfill across t0!)
    if np.isfinite(hist).any():
        hist = forward_fill_only(hist)
    fut_filled = forward_fill_only(fut)
    return np.concatenate([hist, fut_filled]).astype(np.float32)


@dataclass
class QuantileForecastResult:
    forecast_id: str
    created_at: datetime
    model_size: str
    target_name: str
    series_key: str
    origin_at: datetime
    horizon_h: int
    timestamps: list[datetime]
    q10: np.ndarray
    q25: np.ndarray
    q50: np.ndarray
    q75: np.ndarray
    q90: np.ndarray
    latency_ms: float

    def to_clickhouse_rows(
        self,
        plant_key: str,
        actuals: Sequence[float | None] | None = None,
    ) -> list[tuple[Any, ...]]:
        rows = []
        for idx, ts in enumerate(self.timestamps):
            act = None
            if actuals is not None and idx < len(actuals) and actuals[idx] is not None:
                val = float(actuals[idx])
                act = val if math.isfinite(val) else None
            rows.append(
                (
                    self.forecast_id,
                    self.created_at,
                    self.model_size,
                    plant_key,
                    self.target_name,
                    self.series_key,
                    self.origin_at,
                    idx + 1,
                    ts,
                    float(self.q10[idx]),
                    float(self.q25[idx]),
                    float(self.q50[idx]),
                    float(self.q75[idx]),
                    float(self.q90[idx]),
                    act,
                    float(self.latency_ms),
                )
            )
        return rows


class HeatwaveForecaster:
    """Wrapper around Mistral Timestral with strict causal covariate alignment."""

    def __init__(self, model_size: str = "209M", device: str = "cpu", num_threads: int = 4) -> None:
        if model_size not in MODEL_REPOS:
            raise ValueError(f"Unknown model_size={model_size!r}; choose from {list(MODEL_REPOS)}")
        import torch
        from timestral import TimestralForecaster

        torch.set_num_threads(max(1, int(num_threads)))
        self.model_size = model_size
        self.repo_id = MODEL_REPOS[model_size]
        local_dir = resolve_local_weights(model_size)
        if local_dir:
            self.forecaster = TimestralForecaster.from_pretrained(local_dir, device=device, local_files_only=True)
            self.weights_source = local_dir
        else:
            try:
                self.forecaster = TimestralForecaster.from_pretrained(self.repo_id, device=device, local_files_only=True)
                self.weights_source = f"hf_cache:{self.repo_id}"
            except Exception:
                self.forecaster = TimestralForecaster.from_pretrained(self.repo_id, device=device, local_files_only=False)
                self.weights_source = f"hf_hub:{self.repo_id}"

    @classmethod
    def get_cached(cls, model_size: str = "209M", device: str = "cpu") -> "HeatwaveForecaster":
        key = (model_size, device)
        with _MODEL_LOCK:
            if key not in _MODEL_CACHE:
                _MODEL_CACHE[key] = cls(model_size=model_size, device=device)
            return _MODEL_CACHE[key]

    def forecast_series(
        self,
        context: np.ndarray,
        timestamps_future: Sequence[datetime],
        target_name: str,
        series_key: str,
        origin_at: datetime,
        known_covariates: np.ndarray | None = None,
        past_covariates: np.ndarray | None = None,
        clip_nonnegative: bool = True,
    ) -> QuantileForecastResult:
        """Run strictly causal probabilistic forecast over `len(timestamps_future)` steps."""
        import torch

        horizon = len(timestamps_future)
        ctx = np.asarray(context, dtype=np.float32)
        if ctx.ndim != 1:
            raise ValueError(f"Expected 1D context, got shape {ctx.shape}")

        kc = None
        if known_covariates is not None and self.forecaster.supports_known_covariates:
            arr = np.asarray(known_covariates, dtype=np.float32)
            if arr.ndim == 2:
                arr = arr[None, :, :]
            kc = arr

        pc = None
        if past_covariates is not None and self.forecaster.supports_covariates:
            arr = np.asarray(past_covariates, dtype=np.float32)
            if arr.ndim == 2:
                arr = arr[None, :, :]
            pc = arr

        t0 = time.perf_counter()
        with torch.no_grad():
            out = self.forecaster.forecast(
                context=ctx,
                prediction_length=horizon,
                past_covariates=pc,
                known_covariates=kc,
                symmetric_averaging=True,
                clip_nonnegative=clip_nonnegative,
            )
        latency_ms = (time.perf_counter() - t0) * 1000.0

        def _q(level: float) -> np.ndarray:
            arr = np.atleast_1d(out.quantile(level).squeeze().detach().cpu().numpy().astype(np.float64))
            return arr[:horizon]

        q10, q25, q50, q75, q90 = _q(0.1), _q(0.25), _q(0.5), _q(0.75), _q(0.9)
        # Ensure quantile monotonicity
        q25 = np.maximum(q10, q25)
        q50 = np.maximum(q25, q50)
        q75 = np.maximum(q50, q75)
        q90 = np.maximum(q75, q90)

        return QuantileForecastResult(
            forecast_id=str(uuid.uuid4()),
            created_at=datetime.now(UTC),
            model_size=f"Timestral-{self.model_size}",
            target_name=target_name,
            series_key=series_key,
            origin_at=origin_at,
            horizon_h=horizon,
            timestamps=list(timestamps_future),
            q10=q10,
            q25=q25,
            q50=q50,
            q75=q75,
            q90=q90,
            latency_ms=latency_ms,
        )


def build_calendar_covariates(index: pd.DatetimeIndex) -> np.ndarray:
    """Known-future cyclical hour-of-day, weekend, and French public holiday covariates `(4, N)`."""
    from heatwave.rules import PARIS_TZ, is_french_holiday

    hours = index.hour.to_numpy(dtype=np.float32)
    hour_sin = np.sin(2.0 * np.pi * hours / 24.0)
    hour_cos = np.cos(2.0 * np.pi * hours / 24.0)
    is_weekend = (index.day_of_week.to_numpy(dtype=np.float32) >= 5).astype(np.float32)
    paris_dates = (
        index.tz_convert(PARIS_TZ).date if index.tz is not None else index.tz_localize("UTC").tz_convert(PARIS_TZ).date
    )
    is_holiday = np.array([1.0 if is_french_holiday(d) else 0.0 for d in paris_dates], dtype=np.float32)
    return np.vstack([hour_sin, hour_cos, is_weekend, is_holiday])


def forecast_live_cycle(
    store: Any,
    as_of_utc: str | datetime,
    *,
    plant_key: str = "saint_laurent",
    horizon_h: int = 48,
    model_size: str = "209M",
    context_h: int = 1024,
    flow_context_days: int = 730,
    allow_live_weather: bool = False,
    persist_to_store: bool = False,
    forecaster: HeatwaveForecaster | None = None,
) -> dict[str, Any]:
    """Run real, live, strictly causal Timestral forecasts for one decision cycle.

    Forecasts:
      1. `river_temp_c` (hourly, station resolved via `heatwave.registry`, with causal air temp if available)
      2. `river_flow_m3s` (daily QmnJ repeated across UTC day — REAL Timestral quantiles, no +/-10% fake!)
      3. `national_demand_mw` (hourly Energy-Charts `Load` + calendar incl. French public holidays)
      4. `day_ahead_price_eur_mwh` (hourly EPEX SPOT FR strictly after published delivery day)

    Returns a normalized cycle dictionary matching the unified agent & dashboard contract.
    """
    from heatwave.registry import PLANT_REGISTRY, resolve_temp_station

    if plant_key not in PLANT_REGISTRY:
        raise ValueError(f"Unknown plant_key={plant_key!r}")
    binding = PLANT_REGISTRY[plant_key]
    asof = pd.Timestamp(as_of_utc)
    asof = asof.tz_localize("UTC") if asof.tzinfo is None else asof.tz_convert("UTC")
    asof_iso = asof.strftime("%Y-%m-%dT%H:%M:%SZ")
    station = resolve_temp_station(plant_key, asof_iso)

    hf = forecaster or HeatwaveForecaster.get_cached(model_size=model_size)
    t_steps = [asof + pd.Timedelta(hours=k + 1) for k in range(horizon_h)]
    t_idx = [int((t - REPLAY_EPOCH_UTC) / pd.Timedelta(hours=1)) for t in t_steps]
    ts_iso = [t.strftime("%Y-%m-%dT%H:%M:%SZ") for t in t_steps]
    fut_dt = [t.to_pydatetime() for t in t_steps]

    ctx_start = asof - pd.Timedelta(hours=context_h + 24)
    full_idx = pd.date_range(asof - pd.Timedelta(hours=context_h), periods=context_h + horizon_h, freq="1h", tz="UTC")
    cal_all = build_calendar_covariates(full_idx)
    latencies: dict[str, float] = {}
    covariates_used: dict[str, list[str]] = {}
    ch_rows: list[tuple[Any, ...]] = []

    # 1. River temperature (hourly, strictly < asof)
    rt_hist = store.get_river_temp(station.station_id, ctx_start, asof)
    rt_ctx = build_causal_series_context(rt_hist, asof, context_h, freq="1h")
    if np.isfinite(rt_ctx).sum() < 24:
        raise RuntimeError(f"Insufficient river temperature history (<24h) before {asof_iso} for station {station.station_id}")
    air_hist = store.get_weather_history([binding.weather_series_key], "temperature_2m", ctx_start, asof)
    air_fc = store.get_weather_forecast(
        [binding.weather_series_key], "temperature_2m", asof, horizon_h, lead_lag_h=6, allow_live_api_table=allow_live_weather
    )
    air_cov = build_causal_weather_cov(air_hist, air_fc.series, asof, context_h, horizon_h, freq="1h")
    rt_kc = np.vstack([cal_all[:2], air_cov[None, :]]) if air_cov is not None else cal_all[:2]
    covariates_used["river_temp_c"] = ["hour_sin_cos"] + ([f"air_temp({air_fc.source})"] if air_cov is not None else [])
    rt_res = hf.forecast_series(rt_ctx, fut_dt, "river_temp_c", station.station_id, asof.to_pydatetime(), known_covariates=rt_kc, clip_nonnegative=True)
    latencies["river_temp_c"] = round(rt_res.latency_ms, 1)
    ch_rows.extend(rt_res.to_clickhouse_rows(plant_key))

    # 2. River flow (REAL daily Timestral forecast, strictly < asof.normalize())
    horizon_days = max(2, math.ceil((horizon_h + asof.hour + 1) / 24.0))
    fl_start = (asof.normalize() - pd.Timedelta(days=flow_context_days + 5)).date()
    fl_hist = store.get_river_flow_daily(binding.flow_station_id, fl_start, asof.normalize().date())
    fl_ctx = build_causal_series_context(fl_hist, asof.normalize(), flow_context_days, freq="1D")
    fl_days = [asof.normalize() + pd.Timedelta(days=d) for d in range(horizon_days)]
    if np.isfinite(fl_ctx).sum() >= 30:
        fl_res = hf.forecast_series(
            fl_ctx, [d.to_pydatetime() for d in fl_days], "flow_m3s", binding.flow_station_id, asof.to_pydatetime(), clip_nonnegative=True
        )
        latencies["river_flow_m3s"] = round(fl_res.latency_ms, 1)
        covariates_used["river_flow_m3s"] = ["timestral_daily_univariate"]
        day_to_q = {
            fl_days[d].date(): (max(0.5, float(fl_res.q10[d])), max(0.5, float(fl_res.q50[d])), max(0.5, float(fl_res.q90[d])))
            for d in range(horizon_days)
        }
        flow_source = f"Timestral-{model_size} (daily)"
        ch_rows.extend(fl_res.to_clickhouse_rows(plant_key))
    else:
        raise RuntimeError(f"Insufficient daily flow history (<30d) before {asof_iso} for station {binding.flow_station_id}")

    fl_q10 = [round(day_to_q[t.date()][0], 2) for t in t_steps]
    fl_q50 = [round(day_to_q[t.date()][1], 2) for t in t_steps]
    fl_q90 = [round(day_to_q[t.date()][2], 2) for t in t_steps]

    # 3. National demand (canonical Energy-Charts Load, strictly < asof, with holiday calendar covariates)
    dem_hist = store.get_national_load(ctx_start, asof)
    dem_ctx = build_causal_series_context(dem_hist, asof, context_h, freq="1h")
    if np.isfinite(dem_ctx).sum() < 48:
        raise RuntimeError(f"Insufficient national load history (<48h) before {asof_iso}")
    covariates_used["national_demand_mw"] = ["hour_sin_cos", "is_weekend", "is_french_holiday"]
    dem_res = hf.forecast_series(
        dem_ctx, fut_dt, "demand_mw", "FR", asof.to_pydatetime(), known_covariates=cal_all, clip_nonnegative=True
    )
    latencies["national_demand_mw"] = round(dem_res.latency_ms, 1)
    ch_rows.extend(dem_res.to_clickhouse_rows("FR"))

    # 4. Day-ahead electricity price (EPEX SPOT FR; optional if short history)
    pr_hist = store.get_day_ahead_prices(ctx_start, asof)
    pr_ctx = build_causal_series_context(pr_hist, asof, min(context_h, 720), freq="1h")
    pr_block: dict[str, Any] | None = None
    if np.isfinite(pr_ctx).sum() >= 72:
        pr_res = hf.forecast_series(
            pr_ctx, fut_dt, "epex_spot_eur", "FR", asof.to_pydatetime(), clip_nonnegative=False
        )
        latencies["day_ahead_price_eur_mwh"] = round(pr_res.latency_ms, 1)
        covariates_used["day_ahead_price_eur_mwh"] = ["univariate"]
        pr_block = {
            "t_idx": t_idx,
            "timestamps_utc": ts_iso,
            "q10": [round(float(x), 2) for x in pr_res.q10],
            "q50": [round(float(x), 2) for x in pr_res.q50],
            "q90": [round(float(x), 2) for x in pr_res.q90],
        }
        ch_rows.extend(pr_res.to_clickhouse_rows("FR"))

    persisted = bool(persist_to_store and store.save_forecast_rows(ch_rows))
    air_list = (
        [None if not np.isfinite(x) else round(float(x), 2) for x in air_fc.series.reindex(t_steps).to_numpy()]
        if air_cov is not None
        else [None] * horizon_h
    )

    return {
        "as_of_utc": asof_iso,
        "issued_utc": asof_iso,
        "t_idx": int((asof - REPLAY_EPOCH_UTC) / pd.Timedelta(hours=1)),
        "horizon_h": horizon_h,
        "timestamps_utc": ts_iso,
        "model": f"Timestral-{model_size}",
        "forecast_mode": "live_timestral",
        "demand_series": "energy_charts_public_power.Load",
        "flow_source": flow_source,
        "data_source": store.source_name,
        "weather_run_used_utc": air_fc.run_issued_utc,
        "covariates_used": covariates_used,
        "inference_latency_ms": latencies,
        "persisted_to_clickhouse": persisted,
        "air_temp_c": air_list,
        "national_demand_mw": {
            "t_idx": t_idx,
            "timestamps_utc": ts_iso,
            "horizon_h": horizon_h,
            "q10": [round(float(x), 1) for x in dem_res.q10],
            "q50": [round(float(x), 1) for x in dem_res.q50],
            "q90": [round(float(x), 1) for x in dem_res.q90],
        },
        plant_key: {
            "river_temp_c": {
                "t_idx": t_idx,
                "timestamps_utc": ts_iso,
                "station_id": station.station_id,
                "q10": [round(float(x), 3) for x in rt_res.q10],
                "q50": [round(float(x), 3) for x in rt_res.q50],
                "q90": [round(float(x), 3) for x in rt_res.q90],
            },
            "river_flow_m3s": {
                "t_idx": t_idx,
                "timestamps_utc": ts_iso,
                "station_id": binding.flow_station_id,
                "q10": fl_q10,
                "q50": fl_q50,
                "q90": fl_q90,
            },
        },
        "day_ahead_price_eur_mwh": pr_block,
    }


def pinball_loss(y_true: np.ndarray, y_pred: np.ndarray, q: float) -> float:
    diff = y_true - y_pred
    return float(np.nanmean(np.maximum(q * diff, (q - 1.0) * diff)))


def compute_backtest_metrics(
    actuals: np.ndarray,
    q10: np.ndarray,
    q50: np.ndarray,
    q90: np.ndarray,
    baseline_pred: np.ndarray | None = None,
) -> dict[str, float | None]:
    """Compute MAE, RMSE, [q10, q90] empirical coverage, pinball loss, and baseline comparison."""
    mask = np.isfinite(actuals) & np.isfinite(q50)
    if not mask.any():
        return {"n": 0}
    y = actuals[mask]
    m = q50[mask]
    lo = q10[mask]
    hi = q90[mask]

    err = y - m
    mae = float(np.mean(np.abs(err)))
    rmse = float(np.sqrt(np.mean(err ** 2)))
    cov80 = float(np.mean((y >= lo) & (y <= hi)))
    q90_exceed = float(np.mean(y > hi))
    pb_mean = float(np.mean([pinball_loss(y, lo, 0.1), pinball_loss(y, m, 0.5), pinball_loss(y, hi, 0.9)]))
    max_abs_err = float(np.max(np.abs(err)))

    res: dict[str, float | None] = {
        "n": int(mask.sum()),
        "mae": round(mae, 3),
        "rmse": round(rmse, 3),
        "coverage_q10_q90_pct": round(cov80 * 100.0, 1),
        "exceed_q90_pct": round(q90_exceed * 100.0, 1),
        "pinball_loss": round(pb_mean, 3),
        "max_abs_err": round(max_abs_err, 3),
        "baseline_mae": None,
        "mae_improvement_pct": None,
    }
    if baseline_pred is not None:
        bmask = mask & np.isfinite(baseline_pred)
        if bmask.any():
            b_mae = float(np.mean(np.abs(actuals[bmask] - baseline_pred[bmask])))
            res["baseline_mae"] = round(b_mae, 3)
            if b_mae > 1e-9:
                res["mae_improvement_pct"] = round((1.0 - mae / b_mae) * 100.0, 1)
    return res
