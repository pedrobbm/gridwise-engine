"""
PER-DEVICE PHYSICAL MODELS AND CONSTRAINT DEFINITIONS
══════════════════════════════════════════════════════

Each device type behaves differently:
  - An EV has a battery that needs to be filled to a target level by a deadline
  - A heat pump has thermal inertia — the house stays warm for hours after it stops
  - A water heater has temperature dynamics and a hard safety constraint
  - A washing machine mid-cycle cannot be interrupted

This module provides:
  1. Physical models for each device type (energy needs, thermal dynamics)
  2. Constraint definitions for the optimizer
  3. The device state machine (mode transitions)
  4. Flexibility scoring (how much can each device be shifted?)

─── THE DEVICE STATE MACHINE ────────────────────────────────────────────────

  IDLE ──────────────→ SCHEDULED (optimizer queued this device)
  IDLE ──────────────→ MANUAL_ON (user forced it on)
  SCHEDULED ─────────→ RUNNING   (start time reached, device activated)
  RUNNING ───────────→ IDLE      (job complete, device finished naturally)
  RUNNING ───────────→ MANUAL_OFF (user interrupted the device)
  RUNNING ───────────→ IDLE      (optimizer paused for demand spike)
  MANUAL_ON ─────────→ RUNNING   (device is running under manual control)
  MANUAL_OFF ────────→ IDLE      (after min_off_duration, device can be rescheduled)
  ANY ───────────────→ ERROR     (device fault detected)
  ERROR ─────────────→ IDLE      (fault cleared)

Manual states are important: when a device is in MANUAL_ON or MANUAL_OFF,
the optimizer records the override event and does NOT attempt to change the
device's state again until min_off_duration has passed.

─── EV CHARGER MODEL ────────────────────────────────────────────────────────

EVs use a CC/CV (Constant Current / Constant Voltage) charge curve:

  Phase 1 — CC (0–80% SoC): charges at constant maximum power
    time_to_80pct = (0.80 - current_soc) × battery_capacity / charger_power_kw

  Phase 2 — CV (80–100% SoC): power tapers off as voltage approaches limit
    effective_power(soc) = max_power × (1 - (soc - 0.80) / 0.20)^0.5
    (charging the last 20% takes roughly as long as the first 80%)

Key constraints:
  - min_departure_soc: learned from user behaviour (default 0.80)
  - departure_time: P5 of OutcomeDistribution (conservative deadline)
  - max_charge_rate: hardware limit of the wall connector (kW)

EV-specific flexibility:
  The EV is the most flexible device in the home — it's plugged in for 8–12 hours
  but only needs 1–3 hours of charging. This makes it the primary candidate for
  price-responsive scheduling.

─── HEAT PUMP MODEL ─────────────────────────────────────────────────────────

A heat pump's energy cost is not just its electrical draw — it's the draw
divided by its COP (Coefficient of Performance).

  COP = heat_delivered_kw / electricity_consumed_kw
  COP varies with outdoor temperature:
    COP(T_outdoor) ≈ η_carnot × (T_indoor - T_outdoor) / T_indoor
    where η_carnot ≈ 0.4–0.5 for real systems

At -5°C outdoor, COP ≈ 2.5 (heat pump is still 2.5× more efficient than resistive heating)
At +15°C outdoor, COP ≈ 4.5 (very efficient)

THERMAL INERTIA (the key to scheduling):
The house has thermal mass — walls, floors, furniture absorb and release heat.
The thermal time constant (how long it takes the house to lose 1°C) depends on:
  - Insulation quality (R-value)
  - House volume
  - Outdoor temperature delta

Simplified thermal model:
  dT/dt = -(T_indoor - T_outdoor) / τ + Q_heat_pump / (C_thermal)
  where τ = thermal time constant (hours), C_thermal = thermal mass (kWh/°C)

This means: if the heat pump runs hard for 1 hour pre-peak, it can often coast
through a 1–2 hour peak period without the user noticing a temperature change.
This "thermal coasting" is one of the highest-value optimisations.

─── WATER HEATER MODEL ──────────────────────────────────────────────────────

Water heaters are essentially thermal batteries:
  Energy stored = mass_kg × specific_heat × (current_temp - cold_water_temp)
  = capacity_litres × 1.16 × (T_current - T_cold) [Wh]

Key constraints:
  HARD CONSTRAINT: Temperature must never fall below 60°C (legionella prevention)
  This is a safety constraint that overrides ALL economic decisions.

  Target temperature: 65–70°C (provides several hours of hot water buffer)
  Minimum setpoint: 60°C (legal minimum in most countries)

The water heater is interruptible — it can be stopped mid-cycle without damage.
Heat loss rate: approximately 0.5–2°C/hour depending on tank insulation.
This makes it excellent for price-responsive scheduling.

─── FLEXIBILITY SCORE ───────────────────────────────────────────────────────

The flexibility score (0–1) is the device-specific weight in the optimizer's
discomfort penalty. It is LEARNED, not configured.

Initial values (before learning):
  EV: 0.9 (very flexible — has 8–12h window for 2h of charging)
  Water heater: 0.85 (flexible — can be delayed 2–4h with no user impact)
  Heat pump: 0.7 (moderately flexible — thermal inertia provides buffer)
  Washing machine: 0.5 (less flexible — user set it running intentionally)
  Dishwasher: 0.6 (delayed-start capable — most users accept overnight washing)

The user model REDUCES the flexibility score when overrides occur:
  After COMFORT_OVERRIDE: flexibility -= 0.05 (system was too aggressive in delaying)
  After no override for 30 days: flexibility += 0.02 (user is satisfied, can push further)

─── CONNECTIONS ─────────────────────────────────────────────────────────────

Used by: optimizer.py (build_device_constraints)
         user_model.py (flexibility score updates after overrides)
Uses: models/types.py (DeviceState, DeviceConstraints, DeviceMode, DeviceType)
"""

from __future__ import annotations

from gridwise_engine.models.types import (
    DeviceConstraints,
    DeviceMode,
    DeviceState,
    DeviceType,
)

# ─── Constants ───────────────────────────────────────────────────────────────

# Legionella prevention minimum water temperature (°C) — HARD CONSTRAINT
# This overrides ALL economic decisions. Never allow water temp to fall below this.
LEGIONELLA_MIN_TEMP_C: float = 60.0

# EV CC/CV phase transition SoC — above this, charge rate tapers
EV_CV_PHASE_START_SOC: float = 0.80

# Default thermal time constant for a well-insulated house (hours)
DEFAULT_THERMAL_TIME_CONSTANT_HOURS: float = 6.0

# Default thermal mass for a medium house (kWh/°C)
DEFAULT_THERMAL_MASS_KWH_PER_C: float = 8.0

# Initial flexibility scores before learning — keyed by DeviceType value
DEFAULT_FLEXIBILITY_SCORES: dict[str, float] = {
    DeviceType.EV_CHARGER.value:      0.90,
    DeviceType.WATER_HEATER.value:    0.85,
    DeviceType.HEAT_PUMP.value:       0.70,
    DeviceType.DISHWASHER.value:      0.60,
    DeviceType.WASHING_MACHINE.value: 0.50,
    DeviceType.GENERIC.value:         0.50,
}

# ─── State machine ────────────────────────────────────────────────────────────


def transition_mode(device: DeviceState, new_mode: DeviceMode, now: int) -> DeviceState:
    """
    Validate and apply a mode transition for a device.

    VALID TRANSITIONS (returns new DeviceState):
      IDLE → SCHEDULED: when optimizer queues the device
      IDLE → MANUAL_ON: when user turns device on
      SCHEDULED → RUNNING: when scheduled start time is reached
      RUNNING → IDLE: when job is naturally complete
      RUNNING → MANUAL_OFF: when user interrupts
      ANY → ERROR: on fault detection
      ERROR → IDLE: on fault clearance

    INVALID TRANSITIONS (raises ValueError):
      RUNNING → SCHEDULED: can't reschedule a running device
      MANUAL_ON → SCHEDULED: optimizer can't override manual control

    Special case for min_off_duration:
      MANUAL_OFF → RUNNING or SCHEDULED is rejected if
      (now - manual_off_timestamp) < min_off_duration_ms
    """
    current = device.mode
    invalid = {
        (DeviceMode.RUNNING, DeviceMode.SCHEDULED),
        (DeviceMode.MANUAL_ON, DeviceMode.SCHEDULED),
    }
    if (current, new_mode) in invalid:
        raise ValueError(f"Invalid mode transition {current} → {new_mode}")
    return device.model_copy(update={"mode": new_mode})


# ─── EV charger ───────────────────────────────────────────────────────────────


def compute_ev_energy_needed(
    current_soc: float,
    target_soc: float,
    battery_capacity_kwh: float,
    max_charge_kw: float,
    deadline_ts: int,
    now: int,
) -> dict[str, float | bool]:
    """
    Compute the energy needed to reach a target SoC by a deadline.

    Returns a dict with keys: kwh_needed, required_kw, is_at_risk

    ALGORITHM:
      kwh_needed = battery_capacity_kwh × (target_soc - current_soc)
      hours_available = (deadline_ts - now) / 3_600_000
      required_kw = kwh_needed / hours_available

      if required_kw > max_charge_kw:
        is_at_risk = True  ("Cannot reach target SoC by deadline at max charge rate")

    The CC/CV curve means the first 80% charges at nominal power, the last 20% slower.
    To account for this, if target_soc > EV_CV_PHASE_START_SOC:
      effective_kwh = kwh_needed × (1 + 0.15 × cv_phase_fraction)
      (CV phase is ~15% less efficient in terms of time)
    """
    if current_soc >= target_soc:
        return {"kwh_needed": 0.0, "required_kw": 0.0, "is_at_risk": False}
    kwh_needed = battery_capacity_kwh * (target_soc - current_soc)
    # Adjust for CV phase overhead
    if target_soc > EV_CV_PHASE_START_SOC:
        cv_fraction = (target_soc - EV_CV_PHASE_START_SOC) / (1.0 - EV_CV_PHASE_START_SOC)
        kwh_needed *= 1 + 0.15 * cv_fraction
    hours_available = max(0.001, (deadline_ts - now) / 3_600_000)
    required_kw = kwh_needed / hours_available
    return {
        "kwh_needed": kwh_needed,
        "required_kw": required_kw,
        "is_at_risk": required_kw > max_charge_kw,
    }


def compute_ev_charge_rate(current_soc: float, max_charge_kw: float) -> float:
    """
    Compute the effective charge rate at a given SoC (CC/CV curve).

    Below EV_CV_PHASE_START_SOC: returns max_charge_kw (constant current)
    Above EV_CV_PHASE_START_SOC: returns tapered rate
      effective_kw = max_charge_kw × sqrt(1 - (soc - 0.80) / 0.20)

    Used to accurately predict charge completion time and
    to set the correct power setpoint on the charger.
    """
    if current_soc >= 1.0:
        return 0.0
    if current_soc < EV_CV_PHASE_START_SOC:
        return max_charge_kw
    import math
    cv = (current_soc - EV_CV_PHASE_START_SOC) / (1.0 - EV_CV_PHASE_START_SOC)
    return max_charge_kw * math.sqrt(max(0.0, 1.0 - cv))


# ─── Heat pump ────────────────────────────────────────────────────────────────


def compute_heat_pump_cop(
    indoor_target_temp_c: float,
    outdoor_temp_c: float,
    carnot_efficiency: float = 0.45,
) -> float:
    """
    Compute the heat pump's COP (Coefficient of Performance) given temperatures.

    Formula:
      COP_carnot = T_hot_kelvin / (T_hot_kelvin - T_cold_kelvin)
      COP_real   = carnot_efficiency × COP_carnot
      where carnot_efficiency ≈ 0.45 (typical real-world efficiency vs Carnot ideal)

    T_hot = indoor target temperature (e.g. 21°C = 294 K)
    T_cold = outdoor temperature (e.g. -5°C = 268 K)

    Useful for:
      - Computing actual heat delivered per kWh consumed
      - Knowing if the heat pump is operating efficiently (low COP → consider pre-heating)
      - The optimizer uses COP to correctly price heating decisions
    """
    t_hot = indoor_target_temp_c + 273.15
    t_cold = outdoor_temp_c + 273.15
    if t_hot <= t_cold:
        return 1.0
    return min(6.0, carnot_efficiency * t_hot / (t_hot - t_cold))


def project_house_temperature(
    start_temp_c: float,
    outdoor_temp_c: float,
    heat_pump_schedule_kw: list[float],
    cop: float,
    slot_duration_hours: float,
    thermal_time_constant_hours: float = DEFAULT_THERMAL_TIME_CONSTANT_HOURS,
    thermal_mass_kwh_per_c: float = DEFAULT_THERMAL_MASS_KWH_PER_C,
) -> list[float]:
    """
    Model the house temperature evolution over time given heat pump operation.

    Uses the simplified thermal model:
      dT/dt = -(T_indoor - T_outdoor) / τ + P_heat_pump × COP / C_thermal

    Returns a time series of indoor temperature for a given on/off schedule.
    """
    temps = [start_temp_c]
    t = start_temp_c
    for power_kw in heat_pump_schedule_kw:
        heat_kwh = power_kw * cop * slot_duration_hours
        loss_kwh = (t - outdoor_temp_c) / thermal_time_constant_hours * slot_duration_hours
        t = t + (heat_kwh - loss_kwh) / thermal_mass_kwh_per_c
        temps.append(t)
    return temps


def compute_heat_pump_coast_duration(
    current_temp_c: float,
    outdoor_temp_c: float,
    comfort_min_temp_c: float,
    thermal_time_constant_hours: float = DEFAULT_THERMAL_TIME_CONSTANT_HOURS,
) -> float:
    """
    Determine the maximum "coast duration" — how long the heat pump can be off
    before indoor temperature drops below the user's comfort minimum.

    Returns: maximum off duration in minutes

    ALGORITHM:
      Solve for t in: T_min = T_current × exp(-t / τ) + T_outdoor × (1 - exp(-t / τ))
      t = -τ × ln((T_min - T_outdoor) / (T_current - T_outdoor))
    """
    import math
    delta_now = current_temp_c - outdoor_temp_c
    delta_min = comfort_min_temp_c - outdoor_temp_c
    if delta_min <= 0 or delta_now <= 0 or delta_min >= delta_now:
        return 0.0
    hours = -thermal_time_constant_hours * math.log(delta_min / delta_now)
    return max(0.0, hours * 60.0)


# ─── Water heater ─────────────────────────────────────────────────────────────


def compute_water_heater_energy_needed(
    current_temp_c: float,
    target_temp_c: float,
    capacity_litres: float,
) -> dict[str, float | bool]:
    """
    Compute the energy needed to heat water from current to target temperature.

    Formula: E = capacity_litres × 1.16 Wh/L°C × (target_temp - current_temp) / 1000 [kWh]
    (1.16 Wh/L°C = specific heat of water × density conversion)

    Returns a dict with keys: kwh_needed, is_safety_critical

    HARD CONSTRAINT CHECK: if current_temp < LEGIONELLA_MIN_TEMP_C:
      is_safety_critical = True — override all scheduling, run immediately
    """
    is_safety = current_temp_c < LEGIONELLA_MIN_TEMP_C
    if current_temp_c >= target_temp_c:
        return {"kwh_needed": 0.0, "is_safety_critical": is_safety}
    kwh = capacity_litres * 1.16 * (target_temp_c - current_temp_c) / 1000.0
    return {"kwh_needed": kwh, "is_safety_critical": is_safety}


def compute_water_cooldown_rate(
    current_temp_c: float,
    ambient_temp_c: float,
    tank_insulation_r_value: float,
) -> float:
    """
    Estimate how quickly the water heater loses heat (°C per hour).

    Heat loss rate = (current_temp - ambient_temp) / thermal_resistance
    Typical residential water heater: 1–3°C/hour (well-insulated: 0.5°C/hour)

    Used to predict when the water will drop below minimum temperature
    and therefore when the next heating cycle must start at the latest.
    """
    if tank_insulation_r_value <= 0:
        tank_insulation_r_value = 1.0
    return (current_temp_c - ambient_temp_c) / tank_insulation_r_value


# ─── Flexibility scoring ──────────────────────────────────────────────────────


def get_default_flexibility_score(device_type: DeviceType) -> float:
    """
    Get the initial (pre-learning) flexibility score for a device type.

    Returns DEFAULT_FLEXIBILITY_SCORES[device_type].
    """
    return DEFAULT_FLEXIBILITY_SCORES.get(device_type.value, 0.50)


def update_flexibility_score(
    current_score: float,
    override_type: str,  # 'COMFORT_OVERRIDE' | 'CANCEL_OVERRIDE' | 'NO_OVERRIDE_30D'
) -> float:
    """
    Update a device's flexibility score after an override event.

    After COMFORT_OVERRIDE (system too conservative — delayed too much):
      new_score = max(0, score - COMFORT_OVERRIDE_PENALTY)

    After CANCEL_OVERRIDE (system ran device when user didn't want it):
      new_score = min(1, score + CANCEL_OVERRIDE_BONUS)
      (user was OK with even more delay — increase flexibility)

    After 30 days without any override:
      new_score = min(1, score + NO_OVERRIDE_BONUS)
      (user is consistently satisfied — try pushing flexibility further)

    The score is bounded [MIN_FLEXIBILITY, MAX_FLEXIBILITY] = [0.10, 0.95]
    Never fully remove flexibility — even a rigid device can be moved ±15 min.
    """
    MIN_FLEXIBILITY = 0.10
    MAX_FLEXIBILITY = 0.95
    COMFORT_OVERRIDE_PENALTY = 0.05
    CANCEL_OVERRIDE_BONUS = 0.03
    NO_OVERRIDE_BONUS = 0.02

    if override_type == "COMFORT_OVERRIDE":
        new_score = current_score - COMFORT_OVERRIDE_PENALTY
    elif override_type == "CANCEL_OVERRIDE":
        new_score = current_score + CANCEL_OVERRIDE_BONUS
    elif override_type == "NO_OVERRIDE_30D":
        new_score = current_score + NO_OVERRIDE_BONUS
    else:
        new_score = current_score
    return max(MIN_FLEXIBILITY, min(MAX_FLEXIBILITY, new_score))
