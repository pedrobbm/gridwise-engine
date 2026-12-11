"""
BATTERY ECONOMICS AND PHYSICAL MODEL
═════════════════════════════════════

The battery is not just a tank of electricity — it is a depreciating asset
with a finite number of charge/discharge cycles before it reaches end-of-life.
Every kWh we push through it costs money in accelerated degradation.

This module answers three questions:
  1. What is the TRUE cost of using the battery right now? (cycle cost)
  2. Should we sell energy now, or hold it for later? (arbitrage decision)
  3. How is the battery's health evolving over time? (degradation tracking)

─── THE CYCLE COST MODEL ────────────────────────────────────────────────────

Every charge/discharge cycle wears the battery down. The cost of this wear is:

  cycle_cost_per_kwh = purchase_cost / (lifetime_cycles × nominal_capacity × η_roundtrip)

Example: A €5,000 battery with 3,000 cycles, 10 kWh, 92% round-trip efficiency:
  cycle_cost = 5000 / (3000 × 10 × 0.92) = €0.181/kWh

This means battery arbitrage is ONLY profitable if:
  sell_price - buy_price > cycle_cost_per_kwh
  i.e. the price spread must exceed €0.181/kWh in this example.

In markets with very flat tariffs (small spread), the battery should be reserved
for solar storage and grid backup, not arbitrage.

─── DEGRADATION MODEL ───────────────────────────────────────────────────────

Battery degradation (capacity fade) is caused by:
  1. Cycle aging: each charge/discharge cycle causes SEI layer growth (lithium loss)
  2. Calendar aging: time + temperature cause slow degradation even when not cycling
  3. Stress factors: deep discharges, high temperatures, and charging to 100% accelerate fade

We model capacity fade using an empirical power law:
  capacity_fade_per_cycle = k × (DoD)^α × exp(β × (T - T_ref) / T_ref)

Where:
  DoD = depth of discharge (fraction 0–1, 1.0 = full cycle)
  T = battery temperature (°C)
  T_ref = 25°C reference temperature
  k, α, β = chemistry-specific constants
    LFP:  k=0.0001, α=0.8, β=0.04  (very cycle-tolerant)
    NMC:  k=0.0003, α=1.1, β=0.06  (more sensitive to DoD and temperature)

State of Health (SoH) is updated after each cycle:
  SoH(n+1) = SoH(n) - capacity_fade_per_cycle(DoD_n, T_n)

The battery is considered end-of-life at SoH = 0.80 (20% capacity loss).

─── ARBITRAGE DECISION LOGIC ────────────────────────────────────────────────

At any moment, a kWh in the battery has three possible uses:
  A. Use it to power home loads now (avoids buying at buy_price_now)
  B. Discharge and sell to grid now (earns sell_price_now)
  C. Hold it for later (expected value = E[sell_price_future] or E[buy_price_peak])

The optimal choice is the one with the highest expected value MINUS cycle cost.

We compute the "hold value" of a kWh as:
  hold_value = max(P90_buy_price_in_next_12h, P90_sell_price_in_next_12h) × η_discharge

Using P90 (optimistic) for the hold value reflects the option value of waiting —
if a price spike occurs, we want to capture it.

Sell now if:
  sell_price_now > hold_value - cycle_cost_per_kwh
  (selling now is better than waiting for a potentially higher future price)

Charge from grid now if:
  buy_price_now + cycle_cost_per_kwh < P10_buy_price_in_next_12h × η_roundtrip
  (buying cheap now + wear cost is less than the cheapest likely future buy price)

─── PEAK SHAVING ────────────────────────────────────────────────────────────

Some tariffs include a "capacity charge" — a fee based on the household's maximum
15-minute power draw each month. In these tariffs, the battery's role is primarily
to clip demand peaks, not arbitrage.

Peak shaving strategy:
  - Estimate the current month's peak draw so far
  - Set a "peak threshold" slightly below it
  - When forecast draw > threshold: pre-discharge battery to cover the excess
  - This reduces the monthly capacity charge, which may be worth more than arbitrage

─── SOLAR COUPLING ──────────────────────────────────────────────────────────

When solar is producing surplus (production > current consumption):
  Priority cascade:
  1. Power home loads directly (free, no cycle cost)
  2. Charge battery (store for later, costs one cycle but avoids future buy)
  3. Charge EV if connected (high value per kWh stored)
  4. Export to grid (only if sell_price > battery_cycle_cost + expected_hold_value)

The battery charge rate during solar surplus should be set to:
  charge_rate = min(max_charge_kw, surplus_kw)
  (don't charge faster than the surplus — don't import from grid just to charge battery)

EXCEPTION: if tomorrow's solar forecast is low (P10 < threshold) AND grid price
tonight is cheap, it may make sense to charge from grid tonight to guarantee
energy availability tomorrow. This is handled by the optimizer module.

─── CONNECTIONS ─────────────────────────────────────────────────────────────

Used by: optimizer.py (cost_per_kwh_throughput, arbitrage thresholds)
Uses: models/types.py (BatteryState, BatteryConfig, GridSignal)
Updated by: learning.py (SoH tracking, degradation parameter calibration)
"""

from __future__ import annotations

from typing import Literal

from gridwise_engine.models.types import BatteryConfig, BatteryState, GridSignal

# ─── Constants ───────────────────────────────────────────────────────────────

# Battery chemistry degradation parameters: k, alpha (α), beta (β)
# k: base fade rate per cycle
# alpha: depth-of-discharge exponent (higher = more sensitive to deep cycles)
# beta: temperature sensitivity coefficient
DEGRADATION_PARAMS: dict[str, dict[str, float]] = {
    "LFP":     {"k": 0.0001,  "alpha": 0.8, "beta": 0.04},
    "NMC":     {"k": 0.0003,  "alpha": 1.1, "beta": 0.06},
    "LTO":     {"k": 0.00005, "alpha": 0.7, "beta": 0.03},
    "UNKNOWN": {"k": 0.0002,  "alpha": 1.0, "beta": 0.05},
}

# Reference temperature for the degradation model (°C)
T_REF: float = 25.0

# SoH threshold at which end-of-life warning is triggered
SOH_END_OF_LIFE: float = 0.80

# Price horizon for hold-value computation (ms)
HOLD_VALUE_HORIZON_MS: int = 12 * 60 * 60 * 1000

# ─── Cost model ──────────────────────────────────────────────────────────────


def compute_cycle_cost(config: BatteryConfig, state: BatteryState) -> float:
    """
    Compute the cost per kWh of battery throughput (€/kWh).

    This is the minimum price spread required for arbitrage to be worth it.
    Formula: purchase_cost / (lifetime_cycles × nominal_capacity × round_trip_efficiency)

    The result is stored on BatteryState.cost_per_kwh_throughput and passed to
    the optimizer to correctly penalise battery usage in the objective function.

    NOTE: as the battery degrades (SoH falls), the remaining value we can extract
    from it decreases, which effectively increases the marginal cycle cost.
    We account for this by scaling: effective_cycle_cost = base_cost / SoH
    """
    raise NotImplementedError


# ─── Degradation ─────────────────────────────────────────────────────────────


def compute_capacity_fade_per_cycle(
    config: BatteryConfig,
    dod: float,
    temperature_celsius: float,
) -> float:
    """
    Compute the capacity fade for a single charge/discharge cycle.

    Uses the empirical power law model:
      fade = k × DoD^α × exp(β × (T - T_ref) / T_ref)

    Parameters k, α, β are chemistry-specific (from DEGRADATION_PARAMS).

    dod: depth of discharge for this cycle (0–1). A partial cycle (e.g. 0.5)
      causes less wear than a full cycle. We track equivalent full cycles:
      equivalent_full_cycles += dod

    temperature_celsius: battery temperature during the cycle. Higher temperature
      accelerates degradation exponentially.

    Returns: fractional capacity fade (e.g. 0.00008 = 0.008% fade per cycle).
    This is subtracted from SoH after each cycle.
    """
    raise NotImplementedError


def update_state_of_health(
    config: BatteryConfig,
    state: BatteryState,
    cycle_dod: float,
    cycle_temperature_celsius: float,
) -> BatteryState:
    """
    Update the battery's State of Health after a completed cycle.

    ALGORITHM:
      1. Compute capacity fade for this cycle (compute_capacity_fade_per_cycle)
      2. Subtract from current SoH
      3. Update cycles_completed (add dod as equivalent full cycle fraction)
      4. Recompute cost_per_kwh_throughput (compute_cycle_cost)
      5. If SoH < SOH_END_OF_LIFE: flag for user notification

    IMPORTANT: This should be called once per charge/discharge cycle, not per
    tick. A "cycle" is complete when the battery returns to the same SoC it
    started at (full cycle) or has completed a discharge-then-charge sequence.
    """
    raise NotImplementedError


# ─── Arbitrage ───────────────────────────────────────────────────────────────


def compute_hold_value(
    state: BatteryState,
    config: BatteryConfig,
    grid: GridSignal,
) -> float:
    """
    Compute the "hold value" of a kWh currently stored in the battery.

    The hold value is the maximum expected value of keeping this kWh for later use,
    considering the discharge efficiency loss.

    ALGORITHM:
      1. Get all price slots in the next HOLD_VALUE_HORIZON_MS
      2. Find the P90 maximum price (optimistic — captures upside option value)
      3. Multiply by discharge efficiency: hold_value = P90_max_price × η_discharge

    The hold value is compared to the current sell price + cycle cost to decide
    whether to export now or wait.

    Why P90? Because the hold value represents an option — we don't have to sell
    in the future, but we can if the price is good. Using P90 correctly prices
    this optionality. Using P50 would systematically undervalue holding.
    """
    raise NotImplementedError


def compute_instant_battery_action(
    state: BatteryState,
    config: BatteryConfig,
    grid: GridSignal,
    solar_surplus_kw: float,
) -> dict[str, float | str | bool]:
    """
    Decide the optimal battery action for the current moment.

    Returns a dict with keys: action, power_kw, export_to_grid
      action: 'CHARGE' | 'DISCHARGE' | 'HOLD'
      power_kw: magnitude of the power command (kW, always positive)
      export_to_grid: whether discharge goes to the grid or only to home loads

    DECISION LOGIC:

      if solar_surplus > 0:
        charge at min(surplus, max_charge_rate) — always prefer free solar

      elif sell_price_now > hold_value - cycle_cost:
        discharge at optimal rate — selling now beats holding
        export_to_grid = True

      elif buy_price_now + cycle_cost < min_expected_price_next_12h × η_roundtrip:
        charge from grid — cheap now, will be expensive later
        export_to_grid = False

      else:
        hold — neither selling nor charging from grid makes economic sense

    NOTE: This is a greedy single-step decision. The optimizer module uses
    a full horizon plan that will override this for scheduled actions.
    This function is used as a fallback when the optimizer hasn't produced
    a fresh plan (e.g. first tick after startup, or optimizer error).
    """
    raise NotImplementedError


# ─── State tracking ──────────────────────────────────────────────────────────


def project_soc_trajectory(
    config: BatteryConfig,
    state: BatteryState,
    charge_schedule_kw: list[float],
    discharge_schedule_kw: list[float],
    slot_duration_hours: float,
) -> list[float]:
    """
    Project the battery's SoC forward in time given a charging schedule.

    Used by the optimizer to verify that a proposed schedule doesn't violate
    soc_min or soc_max at any point in the horizon.

    ALGORITHM:
      soc[0] = current_soc
      for each slot t:
        net_kwh = (charge_rate[t] × η_charge - discharge_rate[t] / η_discharge) × Δt_hours
        soc[t+1] = clamp(soc[t] + net_kwh / usable_capacity, soc_min, soc_max)
      return soc[]

    usable_capacity = nominal_capacity × SoH
    """
    raise NotImplementedError


def validate_battery_schedule(
    config: BatteryConfig,
    state: BatteryState,
    charge_schedule_kw: list[float],
    discharge_schedule_kw: list[float],
    slot_duration_hours: float,
) -> list[dict[str, str | int | float]]:
    """
    Check whether a proposed battery schedule violates any physical constraints.

    Returns a list of violation dicts (empty list = schedule is feasible).
    Each violation dict has keys: type, slot_index, value.

    Violation types:
      SOC_BELOW_MIN: battery would go below soc_min at slot_index
      SOC_ABOVE_MAX: battery would exceed soc_max at slot_index
      CHARGE_RATE_EXCEEDED: charge rate exceeds max_charge_kw at slot_index
      DISCHARGE_RATE_EXCEEDED: discharge rate exceeds max_discharge_kw at slot_index
      SIMULTANEOUS_CHARGE_DISCHARGE: both nonzero at same slot_index (physically impossible)
    """
    raise NotImplementedError
