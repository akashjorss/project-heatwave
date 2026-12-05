"""Causal Timestral probabilistic forecaster, backtest metrics, and ClickHouse persistence."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
import math
import time
from typing import Any, Sequence
import uuid

import numpy as np
import pandas as pd
from timestral import TimestralForecaster


MODEL_REPOS: dict[str, str] = {
    "5M": "mistralai/Timestral-5M",
    "28M": "mistralai/Timestral-28M",
    "123M": "mistralai/Timestral-123M",
    "209M": "mistralai/Timestral-209M",
}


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
    """Wrapper around Mistral Timestral with causal covariate alignment."""

    def __init__(self, model_size: str = "28M", device: str = "cpu") -> None:
        if model_size not in MODEL_REPOS:
            raise ValueError(f"Unknown model_size={model_size!r}; choose from {list(MODEL_REPOS)}")
        self.model_size = model_size
        self.repo_id = MODEL_REPOS[model_size]
        try:
            self.forecaster = TimestralForecaster.from_pretrained(
                self.repo_id, device=device, local_files_only=True
            )
        except Exception:
            self.forecaster = TimestralForecaster.from_pretrained(
                self.repo_id, device=device, local_files_only=False
            )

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
        """Run strictly causal probabilistic forecast over `len(timestamps_future)` steps.

        Args:
            context: 1D array `(T,)` containing strictly past/observed values (<= origin_at).
            known_covariates: Optional 2D array `(C, T + H)` of known-future covariates
                (e.g., archived weather forecast issued at/before origin_at + calendar features).
            past_covariates: Optional 2D array `(C, T)` of past-only covariates.
        """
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
        out = self.forecaster.forecast(
            context=ctx,
            prediction_length=horizon,
            past_covariates=pc,
            known_covariates=kc,
            symmetric_averaging=True,
            clip_nonnegative=clip_nonnegative,
        )
        latency_ms = (time.perf_counter() - t0) * 1000.0

        return QuantileForecastResult(
            forecast_id=str(uuid.uuid4()),
            created_at=datetime.now(UTC),
            model_size=f"Timestral-{self.model_size}",
            target_name=target_name,
            series_key=series_key,
            origin_at=origin_at,
            horizon_h=horizon,
            timestamps=list(timestamps_future),
            q10=out.quantile(0.1).squeeze().cpu().numpy().astype(np.float64),
            q25=out.quantile(0.25).squeeze().cpu().numpy().astype(np.float64),
            q50=out.median.squeeze().cpu().numpy().astype(np.float64),
            q75=out.quantile(0.75).squeeze().cpu().numpy().astype(np.float64),
            q90=out.quantile(0.9).squeeze().cpu().numpy().astype(np.float64),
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
