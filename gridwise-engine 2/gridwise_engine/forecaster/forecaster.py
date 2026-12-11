"""
PROBABILISTIC FORECAST ENGINE
══════════════════════════════

This module generates P10/P50/P90 forecasts for all uncertain inputs to the optimizer:
  - Solar production (kWh per 15-min slot)
  - Household baseload (kWh per 15-min slot, excluding optimized devices)
  - EV availability (probability the EV is connected at each slot)
  - Grid buy/sell price (€/kWh per slot — handled primarily by grid.py)

─── WHY PROBABILISTIC? ──────────────────────────────────────────────────────

Point forecasts ("tomorrow's solar will be 12 kWh") are dangerous for
real-time energy decisions because:
  1. They give the optimizer false precision
  2. They provide no signal for when to be conservative

Probabilistic forecasts (P10/P50/P90) let the optimizer reason about
worst-case scenarios:
  - P10 solar = "only 10% of similar days had less solar than this"
  - P90 baseload = "only 10% of days had higher baseload than this"
  - Conservative mode: use P10 solar + P90 baseload → hedge against bad outcomes

─── FORECAST SOURCES ────────────────────────────────────────────────────────

SOLAR (PV production):
  Source 1: Open-Meteo GHI (Global Horizontal Irradiance) forecast
    - Free, no API key required for basic use
    - 7-day forecast, hourly resolution
    - URL: https://api.open-meteo.com/v1/forecast?latitude=...&longitude=...
            &hourly=shortwave_radiation&forecast_days=7
  Source 2: SolarEdge inverter production history (if available via API)
    - Historical actuals for ensemble weight calibration
  Source 3: Heuristic clearsky model
    - Based on lat/lon, day of year, time of day
    - Useful as a fallback if weather API is unavailable

  Ensemble: weighted average of sources, weights from rolling RMSE.
  Confidence intervals: derived from ensemble spread + GHI forecast uncertainty.

BASELOAD (non-optimized household consumption):
  "Baseload" = total consumption minus the loads we can control
    (EV, battery, water heater, heat pump). Everything else: fridge, lights, TV.

  Source 1: Rolling 14-day hourly average, by day-of-week
    - Monday baseload looks different from Sunday baseload
  Source 2: Online regression on recent 7 days
    - Adapts quickly to changes in household occupancy
  Confidence intervals: based on historical MAE per hour-of-day

EV AVAILABILITY:
  Source: learned from OverrideEvent and actual telemetry history
  Model: for each 15-min slot, P(EV is connected) = Gaussian smoothed
    histogram from past 30 days of observed connection state.
  Fallback: 70% probability connected on weekday evenings, 30% during work hours.
  This is used by the optimizer to handle the uncertainty of departure time.

─── ENSEMBLE WEIGHTING ──────────────────────────────────────────────────────

The engine maintains multiple forecast sources for solar and baseload.
At each retraining cycle, ensemble weights are updated using inverse RMSE:

  weight_i = (1 / (RMSE_i + WEIGHT_EPSILON)) / Σ_j (1 / (RMSE_j + WEIGHT_EPSILON))

Where RMSE_i is the recent 30-day RMSE for source i.
WEIGHT_EPSILON prevents division by zero and bounds weights for bad forecasters.

The combined forecast is the weighted average of source forecasts.

─── CONFIDENCE DECAY ────────────────────────────────────────────────────────

Forecast confidence decreases with horizon distance. The P10–P90 spread
widens exponentially as we look further ahead.

Decay rates (per hour of horizon, applied to the confidence interval width):
  SOLAR:      0.05 (forecast deteriorates quickly beyond 24h)
  BASELOAD:   0.02 (household patterns are more predictable)
  EV_AVAIL:   0.08 (highly uncertain beyond the next 6–8 hours)
  PRICE:      0.03 (day-ahead prices confirmed; uncertainty in 2-day-ahead)

At horizon hour h: confidence_interval_width *= exp(decay_rate × h)

─── CONNECTIONS ─────────────────────────────────────────────────────────────

Inputs:
  - HomeState (current solar output, battery SoC, device states)
  - Weather API response (Open-Meteo GHI forecast)
  - Historical OptimizationRecord[] (for ensemble weight calibration)

Outputs:
  - ProbabilisticForecast[] (one per quantity: SOLAR_KW, BASELOAD_KW, EV_AVAILABLE)
  - Consumed by optimizer.build_forecast_matrix()
"""

from __future__ import annotations

from gridwise_engine.models.types import (
    ForecastQuantity,
    HomeState,
    ProbabilisticForecast,
)

# ─── Constants ────────────────────────────────────────────────────────────────

# Forecast horizon in milliseconds. 48h gives sufficient look-ahead for day-ahead prices.
FORECAST_HORIZON_MS: int = 48 * 60 * 60 * 1000

# Forecast slot resolution in milliseconds. Matches the optimizer's slot size.
FORECAST_SLOT_MS: int = 15 * 60 * 1000

# Confidence decay rates per hour of horizon, per forecast quantity.
# Higher rate = wider P10–P90 band at longer horizons.
CONFIDENCE_DECAY_RATES: dict[str, float] = {
    "SOLAR_KW": 0.05,
    "BASELOAD_KW": 0.02,
    "EV_AVAILABLE": 0.08,
    "PRICE_EUR_KWH": 0.03,
}

# Small constant added to RMSE before taking the reciprocal.
# Prevents division by zero; also bounds the weight of a near-perfect forecaster
# to avoid over-relying on a single source that happened to have a lucky streak.
WEIGHT_EPSILON: float = 0.001


# ─── Main entry point ─────────────────────────────────────────────────────────


def generate_all_forecasts(
    state: HomeState,
    weather_api_response: dict | None,
    historical_rmse: dict[str, dict[str, float]],
) -> list[ProbabilisticForecast]:
    """
    Generates P10/P50/P90 forecasts for all uncertain optimizer inputs.

    Called once per tick. Returns one ProbabilisticForecast per quantity:
      - SOLAR_KW: PV production in 15-min increments
      - BASELOAD_KW: non-optimized household consumption
      - EV_AVAILABLE: probability (0–1) that EV is connected per slot

    ORCHESTRATION:
      1. forecast_solar() using weather_api_response + historical actuals
      2. forecast_baseload() using historical consumption patterns
      3. forecast_ev_availability() using historical connection patterns
      4. For each, apply_confidence_decay() to widen P10–P90 at longer horizons
      5. Return list of ProbabilisticForecast

    historical_rmse: dict[quantity][source_name] → RMSE (€/kWh or kWh/slot)
    Used by compute_ensemble_weights() to weight each forecast source.
    """
    raise NotImplementedError


# ─── Individual quantity forecasters ─────────────────────────────────────────


def forecast_baseload(
    state: HomeState,
    historical_rmse: dict[str, float],
) -> ProbabilisticForecast:
    """
    Generates a baseload consumption forecast (kWh per 15-min slot).

    "Baseload" = household consumption excluding optimized loads
    (EV, battery, water heater, heat pump). Includes: lighting, appliances,
    plug loads, cooking, entertainment, etc.

    MODELLING APPROACH:
      Feature vector: [hour_of_day, day_of_week, is_holiday, outdoor_temp]

      Source 1: Day-of-week rolling average
        - Compute mean consumption per [hour, day_of_week] over last 14 days
        - Simple but captures "Sunday 11am is different from Monday 11am"

      Source 2: Recent-trend regression
        - Linear regression on last 7 days' consumption
        - Captures slow drift (household occupancy changes, seasonal habits)
        - Feature: hour_of_day only (fast to compute, few parameters)

      Confidence intervals: standard deviation of historical residuals per hour-of-day.
      Wide at uncertain times (meal times, occupancy transitions);
      narrow at predictable times (sleeping hours, early morning).

    Returns ProbabilisticForecast for BASELOAD_KW quantity.
    """
    raise NotImplementedError


def forecast_ev_availability(
    state: HomeState,
    historical_rmse: dict[str, float],
) -> ProbabilisticForecast:
    """
    Generates a per-slot EV connectivity probability forecast.

    Output: for each 15-min slot in the forecast horizon, P(EV is connected).

    MODEL:
      Use a nonparametric histogram approach:
        - For each 15-min slot of the day (0..95), compute the fraction of
          historical days where the EV was connected at that slot.
        - Apply Gaussian smoothing (σ = 2 slots = 30 min) to avoid abrupt transitions.
        - Result: smooth probability curve 0–1 over the day.

      Day-of-week split: weekday vs. weekend (different commute patterns).

      Cold start: if < 7 days of history, use prior:
        - Connected: 80% probability 18:00–08:00
        - Disconnected: 80% probability 08:00–18:00

    The EV availability forecast is used by the optimizer when formulating
    the EV charging constraint — it can't schedule charging in slots where
    the EV is likely disconnected.

    Returns ProbabilisticForecast for EV_AVAILABLE quantity.
    """
    raise NotImplementedError


# ─── Ensemble methods ─────────────────────────────────────────────────────────


def compute_ensemble_weights(
    historical_rmse: dict[str, float],
) -> dict[str, float]:
    """
    Computes inverse-RMSE ensemble weights for a set of forecast sources.

    INPUT: dict of source_name → recent_30day_RMSE (in native units: kWh or probability)
    OUTPUT: dict of source_name → weight (values sum to 1.0)

    FORMULA: weight_i = (1 / (RMSE_i + WEIGHT_EPSILON)) / Σ_j (1 / (RMSE_j + WEIGHT_EPSILON))

    Example:
      sources = {"open_meteo": 0.8, "historical_avg": 1.2, "clearsky": 2.5}
      raw_weights = {1/(0.8+0.001), 1/(1.2+0.001), 1/(2.5+0.001)} = {1.248, 0.833, 0.400}
      total = 2.481
      weights = {0.503, 0.336, 0.161}

    WEIGHT_EPSILON is critical: without it, a source with RMSE=0 would get infinite weight.
    With ε=0.001, a perfect forecaster gets weight ≈ 1/(0.001) = 1000 — dominant but finite.
    """
    raise NotImplementedError


def combine_forecasts(
    forecasts_by_source: dict[str, ProbabilisticForecast],
    weights: dict[str, float],
) -> ProbabilisticForecast:
    """
    Combines multiple probabilistic forecasts into a single ensemble forecast.

    For the P50 (median) forecast:
      Combined P50 = Σ_i weight_i × P50_i (weighted average)

    For the P10/P90 (confidence intervals):
      Combined spread = Σ_i weight_i × (P90_i - P10_i)
      Combined P10 = Combined P50 - Combined spread / 2
      Combined P90 = Combined P50 + Combined spread / 2

    Note: combining confidence intervals this way is an approximation.
    The correct approach (pooling distributions) is more complex and not
    justified for home energy scheduling accuracy requirements.
    """
    raise NotImplementedError


# ─── Confidence decay ─────────────────────────────────────────────────────────


def apply_confidence_decay(
    forecast: ProbabilisticForecast,
    now: int,
) -> ProbabilisticForecast:
    """
    Widens the P10–P90 confidence interval for each slot proportional to
    how far ahead that slot is from now.

    FORMULA (per slot at horizon hour h):
      current_spread = p90[slot] - p10[slot]
      decay_factor = exp(CONFIDENCE_DECAY_RATES[quantity] × h)
      new_spread = current_spread × decay_factor
      p10[slot] = p50[slot] - new_spread / 2
      p90[slot] = p50[slot] + new_spread / 2

    The P50 (median forecast) is NOT adjusted — only the uncertainty band widens.

    This reflects the physical reality: the P50 solar forecast for tomorrow is
    our best guess and doesn't change based on horizon, but we should be less
    confident that the actual value will be close to that guess.

    Clamps p10 to ≥ 0 for non-negative quantities (solar production, consumption).
    """
    raise NotImplementedError


# ─── Interpolation ────────────────────────────────────────────────────────────


def interpolate_to_fifteen_min(
    hourly_values: list[float],
    start_ts: int,
) -> list[dict[str, float]]:
    """
    Interpolates hourly forecast values to 15-minute resolution.

    INPUT: list of hourly values (e.g. from Open-Meteo's hourly GHI output)
    OUTPUT: list of dicts {"ts": int, "value": float} at 15-min boundaries

    INTERPOLATION METHOD:
      - For most quantities (baseload, price): linear interpolation between hours
      - For solar GHI: piecewise constant within the hour (irradiance is effectively
        constant at 15-min timescales, and interpolating sunrise/sunset creates
        unphysical negative values)

    start_ts: Unix timestamp (ms) of the first hourly value.
    """
    raise NotImplementedError
