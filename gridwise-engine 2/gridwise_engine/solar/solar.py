"""
SOLAR PRODUCTION FORECASTING AND SURPLUS MANAGEMENT
════════════════════════════════════════════════════

Solar production is the most uncertain input in the optimization problem.
A forecast error of 30% on a cloudy day can be the difference between
the battery being full or empty when prices peak in the evening.

This module has two jobs:
  1. Produce accurate probabilistic forecasts of solar production for the next 24–48h
  2. Manage real-time surplus (when production > consumption) optimally

─── THE SOLAR PRODUCTION MODEL ─────────────────────────────────────────────

Real-time production from the inverter API is ground truth.
For forecasting, we model production from first principles:

  production(t) = irradiance(t) × panel_area × η_panel × η_inverter × (1 - T_loss)

Where:
  irradiance(t) = W/m² of solar radiation reaching the panels at time t
                 Derived from: weather forecast (cloud cover, solar elevation angle)
  panel_area = total panel surface area (m²) — from installation config
  η_panel = panel efficiency (typically 0.17–0.22 for modern monocrystalline)
  η_inverter = inverter efficiency (typically 0.95–0.97)
  T_loss = temperature-related power loss factor
            = max(0, (T_panel - 25) × temperature_coefficient)
            temperature_coefficient ≈ -0.004/°C for silicon panels
            (panels lose ~0.4% efficiency per °C above 25°C)

─── IRRADIANCE MODEL ────────────────────────────────────────────────────────

Irradiance is computed from:
  1. Solar elevation angle: function of latitude, longitude, date, and time
     elevation = f(lat, lon, datetime)  — standard astronomical formula
     When elevation < 0°: night, production = 0
     When elevation 0–10°: morning/evening ramp, significant horizon shading possible

  2. Clear-sky irradiance: irradiance without clouds
     GHI_clear(t) = 1361 × cos(zenith_angle) × atmospheric_transmission
     atmospheric_transmission ≈ 0.7^(1/cos(zenith)) — simple Bouguer-Lambert model

  3. Cloud cover adjustment:
     GHI_actual(t) = GHI_clear(t) × (1 - 0.75 × cloud_fraction^3.4)
     (Empirical formula — cloud_fraction from weather API)
     The cubic term reflects that partial cloud cover (0.5) causes less than 50% reduction
     while thick overcast (0.9+) causes 90%+ reduction.

─── PROBABILISTIC FORECAST CONSTRUCTION ────────────────────────────────────

Rather than a single point estimate, we output P10/P50/P90 bounds.

Sources of uncertainty:
  1. Weather forecast uncertainty: cloud cover forecasts degrade beyond ~12h
     We quantify this using historical forecast error for the local weather station.
  2. Panel variability: soiling, shading, and degradation affect real vs. modelled production
     We calibrate by comparing model predictions to actual inverter data over 30+ days.

ALGORITHM for constructing P10/P50/P90:
  1. Compute P50 = model prediction using P50 cloud cover forecast
  2. Compute P10 = model prediction using P90 cloud cover (more clouds = less solar)
  3. Compute P90 = model prediction using P10 cloud cover (less clouds = more solar)
  4. Apply a calibration correction: multiply P10/P50/P90 by the ratio
     (mean_actual_last_30_days / mean_predicted_last_30_days) to correct systematic bias

─── FORECAST ACCURACY TRACKING ─────────────────────────────────────────────

After each day, compare forecast to actual production:
  hourly_error[h] = actual_kwh[h] - predicted_p50_kwh[h]
  MAE = mean(|hourly_error|) over all hours in trailing 7 days

MAE feeds into:
  - Optimizer conservatism level (high MAE → use P10 in optimisation)
  - Confidence score of OptimizationResult
  - Learning module: if MAE is increasing, trigger recalibration of panel parameters

─── SURPLUS CASCADE LOGIC ───────────────────────────────────────────────────

Every 15 minutes, when solar production > home consumption (surplus exists):

Priority cascade (in order):

  1. POWER HOME LOADS DIRECTLY
     Free energy. No cycle cost. Always prioritise.
     Surplus after direct use = production - direct_home_load

  2. CHARGE BATTERY
     Store surplus for peak hours or nighttime.
     Worth doing when: battery SoC < soc_max AND expected_hold_value > sell_price
     Charge rate = min(surplus, max_charge_rate, (soc_max - soc) × capacity / Δt)

  3. CHARGE EV
     High value per kWh (displaces expensive petrol/diesel equivalent).
     Worth doing when: EV is connected AND EV SoC < target_soc
     EV charging rate follows CC/CV curve (see devices.py)

  4. EXPORT TO GRID
     Last resort — only when battery is full and EV is full or not connected.
     Worth doing when: sell_price_now > 0 (always export rather than curtail)
     EXCEPTION: if sell_price_now < battery_cycle_cost AND battery is NOT full:
       continue charging battery even at low sell prices — we can always use
       the battery energy later, but we can't uncurtail wasted solar.

─── RAMP-AWARE SCHEDULING ───────────────────────────────────────────────────

A common mistake: schedule a high-draw device (water heater, 3 kW) to start at
10:00 because solar is forecast to peak then — but the forecast doesn't show
that a cloud band is passing through 10:00–11:00.

Ramp-aware scheduling looks at the P10 solar forecast to ensure:
  if scheduled_device_draw > P10_solar_next_2h + battery_discharge_headroom:
    delay device start until solar ramp is confirmed by real-time production

The "confirm before start" window is:
  - 0 min for devices with long run time (starting 10 min late is fine)
  - Up to 30 min for short-cycle devices

─── CONNECTIONS ─────────────────────────────────────────────────────────────

Used by: optimizer.py (solar forecast in build_forecast_matrix)
         battery.py (solar surplus for charging decisions)
Uses: models/types.py (SolarState, SolarForecastSlot, ProbabilisticForecast)
Updated by: learning.py (MAE tracking, panel calibration)
"""

from __future__ import annotations

from gridwise_engine.models.types import (
    HomeState,
    ProbabilisticForecast,
    SolarForecastSlot,
    SolarState,
)

# ─── Constants ───────────────────────────────────────────────────────────────

# Solar constant (W/m²) — energy from sun at top of atmosphere
SOLAR_CONSTANT: float = 1361.0

# Default panel temperature coefficient (fractional power loss per °C above 25°C)
DEFAULT_TEMP_COEFFICIENT: float = 0.004

# Minimum solar elevation angle for meaningful production (degrees)
MIN_ELEVATION_DEGREES: float = 5.0

# ─── Forecasting ─────────────────────────────────────────────────────────────


def generate_solar_forecast(
    latitude: float,
    longitude: float,
    panel_area_m2: float,
    panel_efficiency: float,
    inverter_efficiency: float,
    weather_forecast: list[dict[str, float | int]],
    historical_forecast_error: list[dict[str, float]] | None = None,
) -> ProbabilisticForecast:
    """
    Generate a probabilistic 48h solar production forecast.

    INPUTS:
      latitude, longitude: for solar position calculation
      panel_area_m2: total panel area (from installation config)
      panel_efficiency: fraction 0–1 (e.g. 0.20)
      inverter_efficiency: fraction 0–1 (e.g. 0.96)
      weather_forecast: list of hourly dicts with keys:
        ts (Unix ms), cloud_cover (0–1), temperature_celsius
      historical_forecast_error: past 30 days of dicts with keys:
        forecast_kwh, actual_kwh — used for calibration correction

    ALGORITHM:
      for each hour in horizon:
        1. Compute solar elevation angle from lat/lon/datetime
        2. If elevation < MIN_ELEVATION_DEGREES: p10=p50=p90=0, continue
        3. Compute clear-sky GHI (W/m²)
        4. Apply cloud cover for P10, P50, P90 scenarios
        5. Compute production for each scenario from the production model
        6. Apply calibration correction factor from historical_forecast_error
      return ProbabilisticForecast with hourly P10/P50/P90
    """
    raise NotImplementedError


def compute_solar_elevation(latitude: float, longitude: float, ts: int) -> float:
    """
    Compute the solar elevation angle in degrees for a given location and time.

    Uses the standard astronomical formula:
      sin(elevation) = sin(lat) × sin(declination)
                     + cos(lat) × cos(declination) × cos(hour_angle)

    Where:
      declination = 23.45° × sin(360/365 × (day_of_year - 81)) — earth's axial tilt
      hour_angle  = 15° × (solar_time_hours - 12) — sun's position relative to solar noon
      solar_time  = local_time + equation_of_time_correction + longitude_correction

    Returns elevation in degrees. Negative = sun is below horizon.
    """
    raise NotImplementedError


def compute_clear_sky_ghi(elevation_degrees: float) -> float:
    """
    Compute clear-sky global horizontal irradiance (GHI) in W/m².

    Uses Bouguer-Lambert atmospheric transmission model:
      GHI = SOLAR_CONSTANT × cos(zenith_angle) × 0.7^(1/cos(zenith_angle))

    zenith_angle = 90° - elevation_angle

    This is a simplified model. A more accurate model would account for:
      - Aerosol optical depth (air quality)
      - Water vapour content
      - Altitude above sea level
    For home energy optimisation, this simplified model is sufficient.
    """
    raise NotImplementedError


def apply_cloud_cover(clear_sky_ghi: float, cloud_fraction: float) -> float:
    """
    Apply cloud cover to reduce clear-sky GHI.

    Uses empirical formula: GHI_actual = GHI_clear × (1 - 0.75 × cloud_fraction^3.4)

    The 3.4 exponent means:
      cloud_fraction=0.1 →  7.5% reduction (thin cirrus barely matters)
      cloud_fraction=0.5 → 40%  reduction (partly cloudy)
      cloud_fraction=0.9 → 70%  reduction (overcast)
      cloud_fraction=1.0 → 75%  reduction (maximum overcast; diffuse light remains)
    """
    raise NotImplementedError


def update_forecast_accuracy(
    state: SolarState,
    forecasted_p50_kwh: float,
    actual_kwh: float,
) -> SolarState:
    """
    Track forecast accuracy and compute the rolling 7-day MAE.

    Called once per hour after actual production data arrives from the inverter.

    ALGORITHM:
      1. Store (forecast_p50, actual) pair for this hour
      2. Trim history to last 7 days
      3. Compute MAE = mean(|forecast_p50 - actual|) over all stored pairs
      4. Update SolarState.forecast_mae_kwh

    HIGH MAE ACTION:
      If MAE > 2× historical baseline:
        - Signal learning.py to recalibrate panel model parameters
        - Could indicate: panel soiling, new shading obstacle, panel degradation
    """
    raise NotImplementedError


# ─── Real-time surplus management ────────────────────────────────────────────


def compute_real_time_surplus(state: HomeState) -> float:
    """
    Compute the real-time solar surplus (production minus current home consumption).

    surplus = current_production_kw - home_baseload_kw - sum(device_draws_kw)

    Positive surplus means more energy than the house is consuming right now.
    Negative means the house is drawing more than solar produces.

    Note: this is instantaneous. The optimizer handles the hour-ahead planning.
    This function is for real-time reactive decisions.
    """
    raise NotImplementedError


def allocate_solar_surplus(
    surplus_kw: float,
    state: HomeState,
    hold_value: float,
) -> dict[str, float]:
    """
    Determine the optimal allocation of solar surplus using the priority cascade.

    Returns a dict with keys: battery_charge_kw, ev_charge_kw, grid_export_kw

    ALGORITHM:
      remaining = surplus_kw

      // Step 1: Battery (if not full and hold value >= sell price)
      battery_allocation = min(remaining, max_charge_kw, (soc_max - soc) × capacity / Δt)
      if hold_value >= sell_price: charge_battery = battery_allocation
      remaining -= charge_battery

      // Step 2: EV (if connected and not full)
      ev_allocation = min(remaining, ev_max_charge_kw, ev_remaining_capacity)
      remaining -= ev_allocation

      // Step 3: Grid export (remaining surplus)
      grid_export = max(0, remaining)

    Note: if sell_price > hold_value (rare: grid is paying very well right now),
    export is prioritised over battery storage.
    """
    raise NotImplementedError


def should_delay_for_solar_confirmation(
    device_power_kw: float,
    state: HomeState,
    solar_forecast: list[SolarForecastSlot],
) -> bool:
    """
    Determine if a scheduled device start should be delayed due to uncertain solar.

    Used for ramp-aware scheduling.

    Returns True if the device should wait for solar confirmation.

    LOGIC:
      required_kw = device_nominal_power_kw + current_baseload_kw
      p10_solar_next_slot = P10 of solar forecast for next time slot
      battery_headroom = (soc - soc_min) × capacity × η_discharge / slot_duration_hours
      available_without_grid = p10_solar_next_slot + battery_headroom

      if available_without_grid < required_kw:
        // Starting this device would require grid import — is that ok?
        if buy_price_now > P50_buy_price_in_2h:
          return True   # wait — might be cheaper to wait for better solar
        else:
          return False  # start now — price won't improve
    """
    raise NotImplementedError
