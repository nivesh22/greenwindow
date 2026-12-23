"""Forecaster interface, output contract, and the origin-safe runner (spec 6.2)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

import numpy as np
import pandas as pd

# wind_cf (power-curve capacity factor) replaces raw wind100 speed: closer to what drives the fuel mix.
COVARIATES = ["temp_c", "wind_cf", "solar_wm2", "is_bank_holiday"]
TARGET = "ci_actual"
CROSSING_TOL = 1e-6


class ForecastContractError(ValueError):
    pass


class Forecaster(Protocol):
    name: str
    label: str
    family: str  # "benchmark" | "classical" | "foundation"
    uses_covariates: bool

    def forecast(
        self,
        history: pd.DataFrame,
        future_covariates: pd.DataFrame | None,
        horizon: int,
        quantiles: Sequence[float],
    ) -> pd.DataFrame:
        """Index: the `horizon` hours after history ends. Columns: 'mean' and 'q<tau>' per quantile."""
        ...


def qcol(tau: float) -> str:
    return f"q{tau:g}"


def future_index(origin: pd.Timestamp, horizon: int) -> pd.DatetimeIndex:
    return pd.date_range(origin, periods=horizon, freq="1h", name="ts_utc")


MIN_HISTORY_H = 14 * 24  # shortest post-gap segment a model may train on (two weekly cycles)


def prepare_history(
    history: pd.DataFrame, window_hours: int, max_gap_h: int, min_hours: int = MIN_HISTORY_H
) -> pd.DataFrame:
    """Last `window_hours` rows with gaps of <= max_gap_h interpolated (spec 9).

    A longer gap (e.g. a multi-day NESO outage) does not poison the whole window: training falls back to
    the clean segment after the last long gap, provided at least `min_hours` of it remain. Raises if the
    post-gap segment is too short, so the caller can skip that model with a reason.
    """
    h = history.iloc[-window_hours:].copy()
    numeric = [c for c in h.columns if c != "is_bank_holiday"]
    for col in numeric:
        h[col] = h[col].interpolate(limit=max_gap_h, limit_area="inside")
    if h[numeric].isna().any().any():
        bad_rows = h[numeric].isna().any(axis=1).to_numpy()
        after_gap = h.iloc[int(bad_rows.nonzero()[0][-1]) + 1 :]
        if len(after_gap) >= min_hours and not after_gap[numeric].isna().any().any():
            return after_gap
        bad = h[numeric].isna().sum()
        raise ValueError(
            f"history has gaps longer than {max_gap_h}h: {bad[bad > 0].to_dict()}; "
            f"only {len(after_gap)}h of clean history since the last gap (need {min_hours}h)"
        )
    return h


def validate_forecast(fc: pd.DataFrame, origin: pd.Timestamp, horizon: int, quantiles: Sequence[float]) -> pd.DataFrame:
    """Spec 6.2/9 contract. Sorts quantiles only if crossings are tiny; otherwise raises."""
    expected = future_index(origin, horizon)
    cols = ["mean", *(qcol(t) for t in quantiles)]
    if list(fc.columns) != cols:
        raise ForecastContractError(f"columns {list(fc.columns)} != {cols}")
    if not fc.index.equals(expected):
        raise ForecastContractError("index is not the next `horizon` hours after the origin")
    if fc.isna().any().any() or not np.isfinite(fc.to_numpy()).all():
        raise ForecastContractError("forecast contains NaN or inf")
    q = fc[cols[1:]].to_numpy()
    worst = float(np.max(-np.diff(q, axis=1), initial=0.0))
    if worst > CROSSING_TOL:
        raise ForecastContractError(f"quantiles cross by {worst:.3g}")
    if worst > 0:
        fc = fc.copy()
        fc[cols[1:]] = np.sort(q, axis=1)
    return fc


def forecast_at(
    model: Forecaster,
    observations: pd.DataFrame,
    origin: pd.Timestamp,
    future_covariates: pd.DataFrame | None,
    horizon: int,
    quantiles: Sequence[float],
) -> pd.DataFrame:
    """Run `model` at `origin`, passing only rows strictly before it (rule 4: no leakage)."""
    history = observations.loc[observations.index < origin, [TARGET, *COVARIATES]]
    fut = None
    if model.uses_covariates:
        if future_covariates is None:
            raise ValueError(f"{model.name} needs future covariates")
        fut = future_covariates.reindex(future_index(origin, horizon))[COVARIATES]
        if fut.isna().any().any():
            raise ValueError(f"{model.name}: future covariates incomplete for the {horizon}h horizon")
    fc = model.forecast(history, fut, horizon, quantiles)
    return validate_forecast(fc, origin, horizon, quantiles)
