"""
Canonical type definitions for the Gridwise intelligence engine.

Every module in gridwise_engine imports from here and nowhere else.
This file is the contract between all subsystems.

DESIGN PRINCIPLE:
All types should be serialisable (no class instances, no functions).
The engine must be able to persist its full state to a database and
restore it identically — this means plain dataclasses and primitives only.
Pydantic BaseModel is used throughout so every type is also a valid
FastAPI request/response schema with automatic JSON serialisation.

TIME REPRESENTATION:
All timestamps are Unix epoch milliseconds (int).
All durations are milliseconds unless otherwise noted.
All energy quantities are in kWh (float).
All power quantities are in kW (float).
All prices are in the user's local currency (€ by default), per kWh (float).
"""

from __future__ import annotations

from enum import Enum
from typing import Optional

from pydantic import BaseModel, Field


# ─────────────────────────────────────────────────────────────────────────────
# GRID
# ─────────────────────────────────────────────────────────────────────────────


class GridPriceSlot(BaseModel):
    """
    A single grid price slot — one entry in the day-ahead price schedule.

    Grid prices are published by the TSO (Transmission System Operator) one day
    ahead, typically at 13:00 CET for the following 24 hours.
    They are denominated in €/MWh at source and should be converted to €/kWh
    when stored here.
    """

    # Start of this price slot (Unix ms)
    start_ts: int
    # End of this price slot (Unix ms) — typically start_ts + 3_600_000
    end_ts: int
    # Buy price: what the household pays to import from the grid (€/kWh)
    buy_price: float
    # Sell price: what the household receives to export to the grid (€/kWh).
    # Usually lower than buy_price. May be zero or negative during curtailment events.
    sell_price: float
    # Whether this price was forecasted (True) or confirmed day-ahead (False).
    # Forecasted prices carry uncertainty; the optimizer should be more conservative.
    is_forecast: bool


class VppDispatchType(str, Enum):
    """Type of VPP dispatch instruction sent by the aggregator."""

    SHED_LOAD = "SHED_LOAD"      # reduce consumption by target_kw
    ABSORB_LOAD = "ABSORB_LOAD"  # increase consumption by target_kw (absorb surplus)
    EXPORT_POWER = "EXPORT_POWER"  # discharge battery and export target_kw


class VppDispatchInstruction(BaseModel):
    """
    A dispatch instruction from a VPP aggregator to a single household.

    Sent by the Gridwise backend when the aggregator commits the home's flexibility
    to a balancing market bid. The home must respond as instructed (within its
    physical capability and comfort constraints) for the specified window.

    INSTRUCTION TYPES:
        SHED_LOAD:    reduce consumption by target_kw for the window duration
        ABSORB_LOAD:  increase consumption by target_kw (absorb surplus renewable energy)
        EXPORT_POWER: discharge battery and export target_kw for the window duration
    """

    # Unique identifier for this dispatch event (for settlement reconciliation)
    dispatch_id: str
    # When the dispatch window begins (Unix ms)
    start_ts: int
    # When the dispatch window ends (Unix ms)
    end_ts: int
    # What the household should do
    type: VppDispatchType
    # Target power change in kW (positive value regardless of direction)
    target_kw: float
    # Price paid for activation: €/kWh of energy actually shifted/exported
    activation_price_eur_kwh: float
    # Capacity payment earned by being available: €/kW committed
    capacity_payment_eur_kw: float
    # Whether comfort constraints may be pushed slightly for higher compliance.
    # False = never sacrifice comfort, even if dispatch cannot be fully met.
    # True = user has accepted reduced comfort during dispatch windows (opt-in feature).
    allow_comfort_flex: bool


class GridSignal(BaseModel):
    """
    The full grid signal at a point in time: current prices, forecast prices,
    and any congestion or emergency signals from the TSO.
    """

    # Timestamp this signal was captured (Unix ms)
    captured_at: int
    # Current active price slot
    current: GridPriceSlot
    # Price slots for the next 48 hours, sorted by start_ts ascending
    forecast: list[GridPriceSlot]
    # Grid congestion level 0–1.
    # 0 = no congestion. 1 = emergency congestion, DSO may curtail loads.
    # Values above 0.7 may trigger demand response programs.
    congestion: float = Field(ge=0.0, le=1.0)
    # Whether a demand response event is active.
    # During DR events the household may be paid to reduce load or export energy.
    demand_response_active: bool
    # Demand response bonus price if active (€/kWh on top of normal sell price)
    demand_response_bonus: float
    # Active VPP dispatch instruction, if one is in effect.
    # None = no dispatch instruction (normal economic optimization applies).
    # When present, the optimizer treats this as a hard override constraint.
    # Safety rules in orchestrator.py still apply — comfort is never sacrificed.
    vpp_instruction: Optional[VppDispatchInstruction] = None


# ─────────────────────────────────────────────────────────────────────────────
# SOLAR
# ─────────────────────────────────────────────────────────────────────────────


class SolarForecastSlot(BaseModel):
    """
    A single hourly solar production estimate, with uncertainty bounds.

    We represent uncertainty as a P10/P50/P90 triplet (10th, 50th, 90th percentile).
    The optimizer uses P50 as the baseline and P10 as the conservative scenario
    when deciding how much battery reserve to keep.
    """

    start_ts: int
    end_ts: int
    # P10: only 10% of outcomes produce less than this (kWh)
    p10_kwh: float
    # P50: median expected production (kWh) — use this as the primary estimate
    p50_kwh: float
    # P90: only 10% of outcomes produce more than this (kWh)
    p90_kwh: float
    # Cloud cover fraction 0–1 used to derive this estimate
    cloud_cover: float = Field(ge=0.0, le=1.0)
    # Whether this slot's forecast was derived from a weather model (True)
    # or interpolated from historical averages (False — less reliable)
    from_weather_model: bool


class SolarState(BaseModel):
    """Full solar state: real-time production and 24h forecast."""

    captured_at: int
    # Current real-time production from inverter (kW)
    current_production_kw: float
    # Total production today so far (kWh)
    today_production_kwh: float
    # Forecast for the next 24–48h
    forecast: list[SolarForecastSlot]
    # Rolling forecast accuracy for the past 7 days.
    # Computed as mean absolute error (MAE) between P50 forecast and actual production.
    # The optimizer uses this to widen/narrow confidence intervals dynamically.
    # A high MAE means we should be more conservative (keep more battery reserve).
    forecast_mae_kwh: float


# ─────────────────────────────────────────────────────────────────────────────
# BATTERY
# ─────────────────────────────────────────────────────────────────────────────


class BatteryChemistry(str, Enum):
    """
    Battery chemistry type — affects the degradation model parameters.

    LFP (lithium iron phosphate): tolerates 100% SoC better, 3000–6000 cycles.
    NMC (nickel manganese cobalt): higher energy density, 1000–2000 cycles,
        more temperature-sensitive.
    LTO (lithium titanate): very long cycle life, lower energy density.
    UNKNOWN: use conservative default parameters.
    """

    LFP = "LFP"
    NMC = "NMC"
    LTO = "LTO"
    UNKNOWN = "UNKNOWN"


class BatteryConfig(BaseModel):
    """
    Physical battery configuration — set once during installation, updated if hardware changes.
    """

    # Nameplate capacity when new (kWh)
    nominal_capacity_kwh: float
    # Maximum charge rate (kW)
    max_charge_kw: float
    # Maximum discharge rate (kW)
    max_discharge_kw: float
    # Round-trip efficiency 0–1 (typically 0.90–0.95 for lithium).
    # A kWh charged costs 1/η kWh to retrieve.
    round_trip_efficiency: float = Field(ge=0.0, le=1.0)
    # Minimum SoC the battery should not go below (0–1).
    # Typically 0.05–0.10 to protect cell longevity.
    min_soc: float = Field(ge=0.0, le=1.0)
    # Maximum SoC to charge to (0–1).
    # Typically 0.90–0.95; charging to 100% degrades cells faster.
    max_soc: float = Field(ge=0.0, le=1.0)
    # Battery chemistry — affects degradation model
    chemistry: BatteryChemistry
    # Purchase cost (€) — used to compute cost-per-cycle and cost-per-kWh
    purchase_cost_eur: float
    # Estimated full-cycle lifetime (cycles at 100% DoD) from manufacturer spec
    lifetime_cycles: int


class BatteryState(BaseModel):
    """Real-time battery state — updated every measurement cycle."""

    captured_at: int
    # State of charge 0–1 (fraction of current usable capacity)
    soc: float = Field(ge=0.0, le=1.0)
    # Current power flow: positive = charging (kW), negative = discharging (kW)
    power_kw: float
    # Temperature (°C) — affects charge rate limits and degradation
    temperature_celsius: float
    # State of health 0–1.
    # SoH = current_usable_capacity / nominal_capacity.
    # A new battery is SoH = 1.0. At SoH = 0.80 most manufacturers consider end-of-life.
    # SoH degrades with cycles, temperature extremes, and deep discharges.
    state_of_health: float = Field(ge=0.0, le=1.0)
    # Total equivalent full cycles completed so far
    cycles_completed: float
    # Estimated remaining lifetime in equivalent full cycles.
    # = (lifetime_cycles × SoH_degradation_curve) - cycles_completed
    estimated_remaining_cycles: float
    # Cost per kWh of throughput (€/kWh).
    # = purchase_cost_eur / (lifetime_cycles × nominal_capacity_kwh × round_trip_efficiency)
    # This is the minimum price spread required for battery arbitrage to be profitable.
    # If (sell_price - buy_price) < cost_per_kwh_throughput, arbitrage is not worth it.
    cost_per_kwh_throughput: float


# ─────────────────────────────────────────────────────────────────────────────
# DEVICES
# ─────────────────────────────────────────────────────────────────────────────


class DeviceType(str, Enum):
    """Device types the engine has explicit models for."""

    EV_CHARGER = "EV_CHARGER"
    HEAT_PUMP = "HEAT_PUMP"
    WATER_HEATER = "WATER_HEATER"
    WASHING_MACHINE = "WASHING_MACHINE"
    DISHWASHER = "DISHWASHER"
    DRYER = "DRYER"
    BATTERY = "BATTERY"
    GENERIC = "GENERIC"


class DeviceMode(str, Enum):
    """
    Device operating modes — a state machine.

    Transitions:
        IDLE → SCHEDULED (optimizer queued it)
        IDLE → MANUAL_ON (user turned it on)
        SCHEDULED → RUNNING (start time reached)
        RUNNING → IDLE (cycle complete)
        RUNNING → MANUAL_OFF (user interrupted)
        RUNNING → MANUAL_ON (confirms running — no state change)
        ANY → ERROR (device fault)
        ERROR → IDLE (fault cleared)
    """

    IDLE = "IDLE"
    RUNNING = "RUNNING"
    SCHEDULED = "SCHEDULED"
    MANUAL_ON = "MANUAL_ON"
    MANUAL_OFF = "MANUAL_OFF"
    ERROR = "ERROR"


class DeviceConstraints(BaseModel):
    """
    Per-device constraints used by the optimizer.
    These are partially static (from device spec) and partially learned (from user behavior).
    """

    # Whether this device can be interrupted mid-cycle without damage or user annoyance.
    # EV: True. Heat pump: True (with thermal inertia buffer). Washing machine mid-cycle: False.
    interruptible: bool
    # Minimum run duration before the device can be paused (ms).
    # Heat pumps need ~5 min to reach steady state. Set to 0 for fully interruptible.
    min_run_duration_ms: int
    # Minimum idle duration after a stop before restarting (ms).
    # Compressors need a rest period to protect the motor (typically 3–5 min for heat pumps).
    min_off_duration_ms: int
    # Deadline by which the device must have completed its job.
    # For EV: departure time. For water heater: first morning use time.
    # None = no hard deadline.
    deadline_ts: Optional[int] = None
    # Minimum acceptable outcome at the deadline.
    # For EV: minimum SoC fraction (e.g. 0.80). For water heater: minimum temperature (°C).
    # None = no minimum (just run the device whenever cheap).
    minimum_outcome: Optional[float] = None
    # Flexibility score 0–1: how much can this device be shifted without the user noticing?
    # 1.0 = perfectly flexible. 0.0 = not flexible at all.
    # The user model updates this score based on observed override behavior.
    flexibility_score: float = Field(ge=0.0, le=1.0)


class DeviceState(BaseModel):
    """Real-time state of a single device."""

    id: str
    type: DeviceType
    mode: DeviceMode
    # Current power draw (kW). 0 if idle.
    current_power_kw: float
    # Nominal full-power draw (kW) from device spec
    nominal_power_kw: float
    constraints: DeviceConstraints
    # Device-specific state payload — varies by type.
    # EV: {"soc_fraction": 0.6, "target_soc_fraction": 0.8, "estimated_full_charge_ms": 3600000}
    # Heat pump: {"indoor_temp_c": 20.5, "target_temp_c": 21.0, "outdoor_temp_c": 8.0, "cop_estimate": 3.8}
    # Water heater: {"water_temp_c": 58.0, "target_temp_c": 65.0, "capacity_litres": 200.0}
    payload: dict[str, float | str | bool]


# ─────────────────────────────────────────────────────────────────────────────
# HOME STATE
# ─────────────────────────────────────────────────────────────────────────────


class HomeState(BaseModel):
    """
    A complete snapshot of the home's energy state at a point in time.
    This is the primary input to the optimizer on every tick.
    """

    captured_at: int
    # Total household power consumption right now (kW), including all devices and baseload
    total_consumption_kw: float
    # Baseload: non-flexible background consumption (kW).
    # = total_consumption_kw - sum of all managed device draws.
    # Includes always-on loads: fridge, standby electronics, lighting, etc.
    baseload_kw: float
    # Current net grid import (kW). Positive = importing. Negative = exporting.
    grid_import_kw: float
    solar: SolarState
    battery: BatteryState
    devices: list[DeviceState]
    grid: GridSignal


# ─────────────────────────────────────────────────────────────────────────────
# OPTIMIZER OUTPUT
# ─────────────────────────────────────────────────────────────────────────────


class DeviceAction(BaseModel):
    """A single action for one device in one time slot."""

    device_id: str
    # Whether the device should be on (True) or off (False) in this slot
    on: bool
    # Target power setpoint (kW) — for variable-power devices like heat pumps
    power_setpoint_kw: Optional[float] = None


class BatteryAction(BaseModel):
    """Battery command for one time slot."""

    # Power command (kW).
    # Positive = charge from grid/solar.
    # Negative = discharge to home/grid.
    # Zero = hold current SoC.
    power_kw: float
    # Whether excess discharge should go to the grid (True) or only to home loads (False)
    export_to_grid: bool


class SlotDecision(BaseModel):
    """The optimizer's decision for a single 15-minute time slot."""

    slot_start_ts: int
    slot_end_ts: int
    device_actions: list[DeviceAction]
    battery_action: BatteryAction
    # Predicted cost for this slot given these actions (€)
    predicted_cost_eur: float
    # Predicted saving vs. the naive "run everything now" baseline (€)
    predicted_saving_eur: float


class OptimizationResult(BaseModel):
    """The full optimization result: a plan covering the next 24–48 hours."""

    computed_at: int
    # The 24–48h schedule, one SlotDecision per 15-min slot
    schedule: list[SlotDecision]
    # Total predicted saving over the horizon vs. unmanaged baseline (€)
    total_predicted_saving_eur: float
    # Confidence 0–1 in this plan.
    # Derived from forecast uncertainty. Low confidence = optimizer was forced to
    # be conservative due to uncertain solar or price forecasts.
    confidence: float = Field(ge=0.0, le=1.0)
    # Human-readable explanation of the most important decision in this plan.
    # Example: "Delaying EV charge to 01:00 — price drops from €0.40 to €0.18/kWh"
    primary_explanation: str
    # Any comfort risks — cases where the optimizer is cutting it close on a deadline
    # and a forecast error could cause a shortfall.
    comfort_risks: list[dict[str, str]]


# ─────────────────────────────────────────────────────────────────────────────
# USER MODEL
# ─────────────────────────────────────────────────────────────────────────────


class OverrideType(str, Enum):
    """
    COMFORT_OVERRIDE: user turned device ON — system was too conservative
    CANCEL_OVERRIDE:  user turned device OFF — system ran it when user didn't want it
    MANUAL_SCHEDULE:  user explicitly set a time — strong positive preference signal
    MANUAL_SETPOINT:  user changed a setpoint (temp, charge level) — recalibrate target
    """

    COMFORT_OVERRIDE = "COMFORT_OVERRIDE"
    CANCEL_OVERRIDE = "CANCEL_OVERRIDE"
    MANUAL_SCHEDULE = "MANUAL_SCHEDULE"
    MANUAL_SETPOINT = "MANUAL_SETPOINT"


class OverrideEvent(BaseModel):
    """
    An override event: the user manually changed a device's state.
    This is the primary training signal for the user model.
    """

    id: str
    ts: int
    device_id: str
    type: OverrideType
    # What the system had decided at this moment
    system_decision: DeviceAction
    # What the user actually wanted (inferred from their action)
    user_desired_action: dict[str, float | str | bool]
    # Timestamp and key metrics at the time of override (lightweight snapshot)
    context_captured_at: int
    context_total_consumption_kw: float
    context_grid_import_kw: float


class OutcomeDistribution(BaseModel):
    """
    A learned distribution of when the user needs a device's outcome.
    Rather than a single deadline, we model the full distribution.

    Example for EV departure times on Monday:
        device_id = "ev-1"
        day_of_week = 1
        mean_minute_of_day = 450   # 7:30am average
        std_dev_minutes = 22       # ±22 min
        percentile_5 = 420         # 7:00am — 95% of days they leave after this
        percentile_95 = 510        # 8:30am
    """

    device_id: str
    day_of_week: int = Field(ge=0, le=6)
    # Raw sample history (capped at last N days to handle drift)
    samples: list[dict[str, float | int]]
    mean_minute_of_day: float
    std_dev_minutes: float
    # 5th percentile — use as the conservative deadline for the optimizer
    percentile_5_minute_of_day: float
    # 95th percentile
    percentile_95_minute_of_day: float
    sample_count: int
    # Whether this distribution has enough data to be trusted
    is_calibrated: bool


class LifestyleProfile(BaseModel):
    """Lifestyle flags learned from usage patterns."""

    # User appears to have a regular weekday schedule (low variance in departure times)
    has_regular_weekday_schedule: bool
    # User appears to be home most days
    is_typically_home: bool
    # Estimated times when house occupancy is low (nobody home — can optimize more aggressively)
    low_occupancy_windows: list[dict[str, int]]


class UserPreferenceModel(BaseModel):
    """The full learned preference model for a household."""

    household_id: str
    updated_at: int
    # Per-device, per-day-of-week outcome distributions
    outcome_distributions: list[OutcomeDistribution]
    # Max overrides per week the user has historically tolerated.
    # The optimizer should aim to stay well under this rate.
    weekly_override_budget: int
    # Whether the model is in "cold start" mode (not yet enough data).
    # During cold start: use conservative defaults, prioritise comfort over savings.
    # Exits cold start after MIN_CALIBRATION_DAYS of data.
    is_in_cold_start: bool
    lifestyle: LifestyleProfile


# ─────────────────────────────────────────────────────────────────────────────
# LEARNING / FEEDBACK
# ─────────────────────────────────────────────────────────────────────────────


class ActualOutcome(BaseModel):
    """Actual outcomes for a completed optimization horizon — filled in after the fact."""

    recorded_at: int
    actual_cost_eur: float
    # The "perfect hindsight" cost — what a clairvoyant optimizer would have achieved
    oracle_cost_eur: float
    # Regret = actual_cost - oracle_cost. Lower is better.
    regret_eur: float
    actual_solar_kwh: float
    actual_grid_import_kwh: float
    actual_grid_export_kwh: float
    overrides_triggered: list[OverrideEvent]


class OptimizationRecord(BaseModel):
    """
    A record of one optimization cycle's predicted vs. actual outcome.
    Stored persistently to train the learning system.
    """

    id: str
    optimized_at: int
    home_state_at_optimization: HomeState
    plan: OptimizationResult
    # Filled in after the horizon elapses
    actual_outcome: Optional[ActualOutcome] = None


class DriftType(str, Enum):
    """Which metric triggered drift detection."""

    FORECAST_ERROR = "FORECAST_ERROR"          # solar or price forecast error jumped
    OVERRIDE_RATE = "OVERRIDE_RATE"            # user override rate jumped (behavioral change)
    CONSUMPTION_SHIFT = "CONSUMPTION_SHIFT"    # baseload pattern changed significantly
    BATTERY_DEGRADATION = "BATTERY_DEGRADATION"  # SoH dropped noticeably


class DriftRecommendation(str, Enum):
    ACCELERATE_LEARNING = "ACCELERATE_LEARNING"
    RESET_PRIOR = "RESET_PRIOR"
    FLAG_FOR_REVIEW = "FLAG_FOR_REVIEW"


class DriftSignal(BaseModel):
    """
    A drift detection signal — used to detect when the environment has changed
    significantly enough to warrant faster relearning.
    """

    detected_at: int
    type: DriftType
    # Statistical measure of how severe the drift is (z-score or CUSUM statistic)
    magnitude: float
    recommended_action: DriftRecommendation


# ─────────────────────────────────────────────────────────────────────────────
# FORECASTER
# ─────────────────────────────────────────────────────────────────────────────


class ForecastQuantity(str, Enum):
    """Quantities the forecaster produces probabilistic estimates for."""

    SOLAR_KWH = "SOLAR_KWH"
    BASELOAD_KW = "BASELOAD_KW"
    EV_AVAILABILITY = "EV_AVAILABILITY"
    GRID_PRICE = "GRID_PRICE"


class ForecastHorizonSlot(BaseModel):
    """A single time slot in a probabilistic forecast."""

    start_ts: int
    end_ts: int
    p10: float
    p50: float
    p90: float


class ProbabilisticForecast(BaseModel):
    """
    A probabilistic forecast for any scalar quantity over time.
    Reused for solar, baseload, EV availability, grid price, etc.
    """

    quantity: ForecastQuantity
    generated_at: int
    horizon: list[ForecastHorizonSlot]
    # Rolling RMSE of this forecast type over the past 7 days (in the quantity's unit)
    historical_rmse: float


# ─────────────────────────────────────────────────────────────────────────────
# EXPLAINER
# ─────────────────────────────────────────────────────────────────────────────


class DecisionReasonCode(str, Enum):
    """Taxonomy of reasons the optimizer makes a decision."""

    DELAY_TO_CHEAP = "DELAY_TO_CHEAP"            # waiting for a lower price window
    CHARGE_FROM_SOLAR = "CHARGE_FROM_SOLAR"      # using free solar production
    SELL_TO_GRID = "SELL_TO_GRID"                # exporting stored/solar energy at a good price
    THERMAL_COAST = "THERMAL_COAST"              # letting thermal inertia carry the house
    COMFORT_PROTECT = "COMFORT_PROTECT"          # running early to guarantee a user deadline
    BATTERY_ARBITRAGE = "BATTERY_ARBITRAGE"      # charging cheap now to use/sell during peak
    DEMAND_RESPONSE = "DEMAND_RESPONSE"          # responding to a grid demand response event
    BATTERY_PRESERVE = "BATTERY_PRESERVE"        # avoiding discharge to protect battery life
    FORECAST_UNCERTAINTY = "FORECAST_UNCERTAINTY"  # being conservative due to uncertain forecasts
    NEGATIVE_PRICE = "NEGATIVE_PRICE"            # grid is paying us to consume
    VPP_DISPATCH = "VPP_DISPATCH"                # VPP aggregator dispatch instruction


class ExplainedDecision(BaseModel):
    """A human-readable explanation for one optimizer decision."""

    slot_start_ts: int
    device_id: str  # device id, "battery", or "grid"
    reason_code: DecisionReasonCode
    # Short sentence for the UI (max 80 chars)
    short_explanation: str
    # Longer explanation with numbers, for expanded view
    detailed_explanation: str
    # Predicted saving from this specific decision (€)
    saving_eur: float
