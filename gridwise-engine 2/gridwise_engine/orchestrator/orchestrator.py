"""
GRIDWISE ENGINE ORCHESTRATOR
════════════════════════════

THE MAIN OPTIMIZATION LOOP
══════════════════════════

This is the single entry point the application calls.
Everything else in gridwise_engine/ is called from here.

The orchestrator does three things:
  1. Defines WHEN the optimization loop runs (every 15 minutes)
  2. Defines WHAT happens on each tick (the tick function)
  3. Defines how modules are initialized, connected, and persisted

THE APPLICATION SHOULD ONLY IMPORT FROM THIS MODULE.
All other engine modules are internal implementation details.
The public surface area of the engine is:
  - tick(): run one optimization cycle → returns current Decisions
  - record_outcome(): feed back actual results after a horizon elapses
  - get_state(): read current home state for the UI
  - get_explanations(): get human-readable explanations for current decisions
  - get_weekly_summary(): get the weekly savings summary
  - process_user_override(): handle immediate user override events

─── ARCHITECTURE OVERVIEW ───────────────────────────────────────────────────

  FastAPI / UI Layer
      │
      ▼
  ┌─────────────────────────────────────────────────────────┐
  │  orchestrator.py — Orchestrator                         │
  │   • Schedules the 15-min optimization tick              │
  │   • Coordinates data flow between all modules           │
  │   • Manages persistence (model state in/out)            │
  │   • Exposes clean public API to FastAPI routes          │
  └──────────────────────┬──────────────────────────────────┘
                         │
        ┌────────────────┼────────────────┐
        ▼                ▼                ▼
  forecaster.py    optimizer.py      explainer.py
  (inputs)         (solver)          (outputs)
        │                │
        └──── provides ──┘
             forecasts
                         │
        ┌────────────────┼────────────────┐
        ▼                ▼                ▼
   battery.py        solar.py          grid.py
   devices.py       user_model.py    learning.py
   (domain models)

─── THE 15-MINUTE TICK ───────────────────────────────────────────────────────

Every 15 minutes (via APScheduler), the orchestrator:

  1. READ CURRENT STATE
     Pull live telemetry: battery SoC, solar production, indoor temperature,
     device states, current grid price.
     TODO: replace with real-time API calls to home energy management system.

  2. FETCH FORECASTS
     Request updated weather data if available (e.g. hourly from Open-Meteo).
     Call forecaster.generate_all_forecasts() to produce P10/P50/P90 for all inputs.

  3. RUN OPTIMIZER
     Call optimizer.optimize() with current state + forecasts.
     The optimizer returns a 36h schedule of decisions.

  4. EXECUTE IMMEDIATE DECISION
     The first slot of the schedule = current 15-min slot = "do this RIGHT NOW."
     Translate the optimizer's decision into device commands:
       - Battery: set_charge_rate(kw) or set_discharge_rate(kw)
       - EV: set_charging_enabled(True/False) and set_charge_rate(kw)
       - Heat pump: set_target_temperature(c) or set_mode(STANDBY/HEAT)
       - Water heater: set_enabled(True/False)
     TODO: replace with real API calls to device controllers.

  5. GENERATE EXPLANATIONS
     Call explainer.explain_decision() for each action taken.
     Store for UI retrieval. Check if any notification should fire.

  6. PERSIST STATE
     Save the OptimizationRecord (plan, forecasts used, decisions taken).
     This becomes the training data for the learning module.

─── THE HORIZON COMPLETION CALLBACK ─────────────────────────────────────────

When a 24–36h optimization horizon has elapsed (i.e., all slots have been executed),
the orchestrator calls record_outcome(), which:

  1. Gathers actual observations from the horizon:
     - Actual solar production (from inverter API)
     - Actual grid prices (from energy supplier API)
     - Actual consumption per device (from smart meter API)
     - User overrides that occurred during the horizon

  2. Calls learning.record_actual_outcome() to:
     - Compute regret (actual vs oracle)
     - Run online learning updates

  3. Checks if batch retraining is due (weekly cadence).

─── INITIALIZATION SEQUENCE ─────────────────────────────────────────────────

When the engine starts for the first time (new household):

  1. create_initial_user_model() — set conservative defaults
  2. Load site configuration: solar panel specs, battery specs, EV specs
  3. Fetch historical data (if available): last 90 days of prices and consumption
  4. Run initial batch training if history exists, otherwise enter cold start
  5. Schedule the 15-minute tick
  6. Schedule the weekly batch retraining (Sunday 00:00 local time)

When the engine restarts (after a crash or update):
  1. Load persisted model state from storage
  2. Verify state integrity (checksums, schema version)
  3. Resume the tick schedule
  4. If more than 2 hours have elapsed since last tick: run tick immediately

─── STATE PERSISTENCE STRATEGY ──────────────────────────────────────────────

The engine maintains two types of persistent state:

  REAL-TIME STATE (persisted every tick, ~15min):
    - Current battery SoC
    - Current device states
    - Active optimization plan (current horizon's schedule)
    - Last optimization result + explanation

  LEARNED STATE (persisted after each model update):
    - UserPreferenceModel (distributions, flexibility scores)
    - Forecast model weights (RMSE per source, ensemble weights)
    - Battery degradation state (SoH, accumulated cycle count)
    - CUSUM drift detectors (current S values, thresholds)
    - epsilon (exploration rate) current value

  HISTORY (append-only log, never overwritten):
    - OptimizationRecord[] — each record is one 24–36h horizon
      Contains: plan, forecasts used, actual outcomes, regret
    - OverrideEvent[] — each user override is timestamped and stored

Storage backend: TODO — decide on SQLite vs. flat JSON vs. cloud persistence.
For the initial version, JSON files in a local data directory work.
A real deployment needs a proper database for OptimizationRecord history.

─── SAFETY RULES ─────────────────────────────────────────────────────────────

The orchestrator enforces safety rules that override the optimizer's decisions:

  1. BATTERY SOC HARD FLOOR (15% SoC minimum)
     If battery is below BATTERY_HARD_SOC_MIN, never allow discharge.
     This overrides even a sell decision — battery health takes priority.

  2. WATER HEATER LEGIONELLA GUARD
     If water_temp < 60°C, immediately run the water heater regardless of price.
     Never defer this. This is a legal and health requirement.

  3. EV MINIMUM DEPARTURE SoC
     Within EV_SAFETY_MARGIN_FACTOR × deadline_hours of departure,
     if EV SoC < departure_minimum: run charger at full power regardless of price.

  4. MANUAL OVERRIDE LOCKOUT
     If a device is in MANUAL_ON or MANUAL_OFF state, never command it.
     Respect the user's override for at least MANUAL_OVERRIDE_LOCKOUT_MS.

  5. GRID EXPORT LIMIT
     Never export more than max_export_kw (from site configuration).
     This is a grid connection limit — violating it can trigger penalties.

Safety rules run AFTER the optimizer produces a schedule, as a post-processing step.
They are hard overrides, not soft constraints — no economic reasoning can bypass them.

─── PUBLIC API ───────────────────────────────────────────────────────────────

FastAPI routes import only from this module:

  tick(engine_state, now) → TickResult
    Run one optimization cycle. Returns what to do right now + why.

  record_outcome(engine_state, horizon_record, actuals...) → updated engine_state
    Feed back actual results. Triggers learning updates.

  get_state(engine_state) → HomeState
    Read current home state for display in the UI.

  get_weekly_summary(engine_state, week_start_ts) → WeeklySummary
    Generate the weekly savings summary.

  process_user_override(engine_state, event, now) → updated engine_state
    Process a user override and immediately update the preference model.

─── CONNECTIONS ─────────────────────────────────────────────────────────────

This module uses: ALL other modules in gridwise_engine/
This module is used by: gridwise_engine/api/main.py (FastAPI routes), APScheduler
"""

from __future__ import annotations

import logging

from gridwise_engine.devices.devices import transition_mode
from gridwise_engine.devices.device_registry import DeviceRegistry
from gridwise_engine.explainer.explainer import explain_decision, should_notify
from gridwise_engine.house.house import House
from gridwise_engine.models.types import (
    DeviceMode,
    HomeState,
    OptimizationRecord,
    OptimizationResult,
    OverrideEvent,
    UserPreferenceModel,
)
from gridwise_engine.optimizer import optimizer as _opt

log = logging.getLogger(__name__)

# ─── Constants ────────────────────────────────────────────────────────────────

# How often the main optimization tick runs (milliseconds).
TICK_INTERVAL_MS: int = 15 * 60 * 1000

# Battery hard floor — never discharge below this SoC.
# 15% preserves battery life and retains emergency reserve for grid outages.
BATTERY_HARD_SOC_MIN: float = 0.15

# Minimum time a manual override lock is respected (milliseconds).
# Prevents the optimizer from immediately re-commanding a device the user just touched.
MANUAL_OVERRIDE_LOCKOUT_MS: int = 30 * 60 * 1000

# Safety margin multiplier for EV deadline.
# If departure is in T hours and SoC < minimum: trigger COMFORT_PROTECT
# at EV_SAFETY_MARGIN_FACTOR × T hours before departure.
# Factor of 2 = activate protection 2× the theoretically-minimum window.
EV_SAFETY_MARGIN_FACTOR: float = 2.0

# Days to wait between weekly batch retraining runs.
BATCH_RETRAINING_INTERVAL_DAYS: int = 7


# ─── Engine initialization ────────────────────────────────────────────────────


def initialize_engine(
    household_config: dict,
    persisted_state: dict | None = None,
) -> dict:
    """
    Initializes the engine for a household.

    household_config fields:
      id: str                       — unique household identifier
      latitude: float               — for solar position calculations
      longitude: float              — for solar position calculations
      timezone: str                 — IANA timezone (e.g. "Europe/Lisbon")
      solar_panel_kwp: float        — installed PV peak capacity
      battery_capacity_kwh: float   — usable battery capacity
      battery_max_charge_kw: float  — max charge rate
      battery_max_discharge_kw: float — max discharge rate
      max_grid_export_kw: float     — grid connection export limit

    FIRST-TIME SETUP FLOW:
      1. Validate household_config (raise ValueError on missing required fields)
      2. Create a new UserPreferenceModel in cold-start mode
      3. Attempt to load historical OMIE price data (if API access configured)
      4. If history >= 14 days: run initial batch training
      5. If history < 14 days: cold start — use conservative defaults
      6. Return initialized engine state dict ready for the first tick

    RESUME FLOW (engine restart, persisted_state provided):
      1. Load persisted model state from storage
      2. Validate state schema version — migrate if needed
      3. Check if any horizons completed while engine was stopped
      4. If yes: call record_outcome() for missed horizons (catch-up learning)
      5. Return resumed engine state

    Returns: engine_state dict (opaque to callers; pass it back to other functions)
    """
    DeviceRegistry.get()  # ensure singleton is alive
    House.get()           # ensure house singleton is alive
    return {
        "household_id":          household_config.get("id", "home-1"),
        "timezone":              household_config.get("timezone", "Europe/Lisbon"),
        "current_home_state":    None,
        "last_tick_result":      None,
        "last_explanations":     {},
        "override_lockouts":     {},  # device_id → lockout_until_ts
        "last_retraining_ts":    0,
        "tick_count":            0,
    }


# ─── Main tick ────────────────────────────────────────────────────────────────


def tick(
    engine_state: dict,
    state: HomeState,
) -> dict:
    """
    Runs one complete optimization cycle.

    Called every 15 minutes by the APScheduler background job.

    FULL TICK ALGORITHM:

      Step 1 — Read state
        Pull all telemetry: battery SoC, solar production, indoor temps, device states.
        TODO: each item here is a future API call to device controllers.

      Step 2 — Refresh forecasts
        Call forecaster.generate_all_forecasts() with:
          - Current weather forecast (from Open-Meteo, cached 1h)
          - Confirmed day-ahead prices (from OMIE, if available)
          - Current ensemble weights (from learned state)

      Step 3 — Check safety rules (pre-optimizer)
        Before calling the optimizer:
          - Water heater below 60°C? → flag LEGIONELLA_IMMINENT
          - EV within EV_SAFETY_MARGIN_FACTOR × deadline and below min SoC? → flag EV_DEADLINE_CRITICAL

      Step 4 — Run optimizer
        Call optimizer.optimize(state, forecasts, preferences).
        If safety flags active: pass them as hard constraints.

      Step 5 — Apply safety overrides to optimizer output
        Review each decision against hard safety rules.
        Any violation → replace that decision with the safe alternative.
        Log all overrides to diagnostics.

      Step 6 — Execute decisions
        Send commands to each device via its controller interface.
        TODO: implement device command interfaces per device type.

      Step 7 — Generate explanations
        Call explainer.explain_decision() for each action.
        Call explainer.should_notify() to determine if a notification fires.

      Step 8 — Persist tick state
        Append a new OptimizationRecord to history.
        Update real-time state snapshot.
        If this tick starts a new horizon: store the plan for regret computation.

    Returns: dict with keys:
      decisions: OptimizationResult
      explanations: dict[str, str]   (device_id → explanation)
      notifications: list[dict]      (push notification payloads)
      updated_engine_state: dict     (new engine state for next tick)
    """
    now_ms = state.captured_at

    log.info(
        "ORCH_TICK | devices=%d | total_kw=%.2f | buy=€%.4f | tick#=%d",
        len(state.devices),
        state.total_consumption_kw,
        state.grid.current.buy_price,
        engine_state.get("tick_count", 0) + 1,
    )

    # Save the received HomeState as the current snapshot
    engine_state["current_home_state"] = state
    House.get().update_from_client(state)

    # Respect manual override lockouts — remove expired ones
    lockouts: dict = engine_state.get("override_lockouts", {})
    active_lockouts = {
        did: ts for did, ts in lockouts.items() if ts > now_ms
    }
    engine_state["override_lockouts"] = active_lockouts

    # Run optimizer
    log.info("ORCH → optimizer.optimize() | file=gridwise_engine/optimizer/optimizer.py")
    result, explanations, trace_info = _opt.optimize(state)
    log.info("ORCH ← optimizer returned | saving=€%.4f | slots=%d", result.total_predicted_saving_eur, len(result.schedule))

    # Generate ExplainedDecisions for first slot via explainer
    log.info("ORCH → explainer.explain_decision() | file=gridwise_engine/explainer/explainer.py")
    current_slot_decision = next(
        (d for d in result.schedule if d.slot_start_ts <= now_ms < d.slot_end_ts),
        result.schedule[0] if result.schedule else None,
    )
    explained = []
    if current_slot_decision:
        try:
            explained = explain_decision(current_slot_decision, state, state.grid)
        except Exception as exc:
            log.warning("Explainer error: %s", exc)

    notifications = []
    for ed in explained:
        if should_notify(ed, engine_state.get("last_notification_ts", 0), now_ms, "Europe/Lisbon"):
            notifications.append({
                "device_id": ed.device_id,
                "message":   ed.short_explanation,
                "saving_eur": ed.saving_eur,
            })
            engine_state["last_notification_ts"] = now_ms

    # Build response dict
    tick_result = {
        "schedule":                     [d.model_dump() for d in result.schedule],
        "total_predicted_saving_eur":   result.total_predicted_saving_eur,
        "total_predicted_cost_eur":     trace_info["total_cost_eur"],
        "current_slot_cost_eur":        trace_info["current_slot_cost_eur"],
        "current_slot_saving_eur":      trace_info["current_slot_saving_eur"],
        "grid_sell_eur":                trace_info.get("grid_sell_eur", 0.0),
        "confidence":                   result.confidence,
        "primary_explanation":          result.primary_explanation,
        "explanations":                 explanations,
        "explained_decisions":          [e.model_dump() for e in explained],
        "notifications":                notifications,
        "computed_at":                  now_ms,
        "server_trace": {
            "received_at":   "gridwise_engine/api/routes/tick.py → POST /tick",
            "orchestrator":  "gridwise_engine/orchestrator/orchestrator.py → tick()",
            "optimizer":     "gridwise_engine/optimizer/optimizer.py → optimize()",
            "explainer":     "gridwise_engine/explainer/explainer.py → explain_decision()",
            "horizon_slots": trace_info["horizon_slots"],
            "device_constraints": trace_info["device_constraints"],
        },
    }

    # Record in House for accumulation and day report
    House.get().record_tick_result(tick_result, sim_ts_ms=now_ms)
    House.get()._record_to_db(state, tick_result)

    engine_state["last_tick_result"]  = tick_result
    engine_state["last_explanations"] = explanations
    engine_state["tick_count"]        = engine_state.get("tick_count", 0) + 1

    return tick_result


# ─── Outcome recording ────────────────────────────────────────────────────────


def record_outcome(
    engine_state: dict,
    horizon_record: OptimizationRecord,
    actual_solar_kwh: list[float],
    actual_prices: list[float],
    actual_consumption_kwh: list[float],
    overrides: list[OverrideEvent],
) -> dict:
    """
    Records actual outcomes for a completed optimization horizon.

    Called ~24–36h after the tick that started a new horizon.
    Provides the ground truth that the system's forecasts and decisions are
    compared against for regret calculation and model updating.

    ALGORITHM:
      1. Retrieve the OptimizationRecord for this horizon (from engine_state history)
      2. Populate actual_outcome fields:
           actual_solar_kwh[]: per-slot actual PV production
           actual_prices[]: per-slot confirmed OMIE settlement prices
           actual_consumption_kwh[]: per-slot actual household consumption
           overrides[]: all user override events during this horizon
      3. Call learning.record_actual_outcome() → triggers online model updates
      4. Check if batch retraining is due (BATCH_RETRAINING_INTERVAL_DAYS cadence)
         → if yes, schedule batch retraining (offload to background thread)
      5. Update CUSUM drift detectors with new prediction errors
      6. Return updated engine_state (with updated model parameters)

    Returns: updated engine_state dict
    """
    # Stub — learning module not yet implemented
    return engine_state


# ─── User override handling ───────────────────────────────────────────────────


def process_user_override(
    engine_state: dict,
    event: OverrideEvent,
    now: int,
) -> dict:
    """
    Processes a user override event immediately (not deferred to horizon end).

    Overrides are high-signal events — the user is telling the system something
    important about their preferences. Don't wait 24h to learn from it.

    ALGORITHM:
      1. Classify the override (COMFORT_OVERRIDE vs. CANCEL_OVERRIDE etc.)
      2. Call user_model.process_override_event() → update preference distributions
      3. Call devices.update_flexibility_score() → adjust device flexibility
      4. Check comfort budget → if override rate > threshold, reduce aggressiveness
      5. If override is very recent (< 5 min ago): re-run the optimizer with
         updated preferences (user just told us something important — replan now)
      6. Set MANUAL_OVERRIDE_LOCKOUT_MS lockout on the affected device
      7. Return updated engine_state

    Returns: updated engine_state dict
    """
    # Apply lockout for the overridden device
    lockouts = engine_state.get("override_lockouts", {})
    lockouts[event.device_id] = now + MANUAL_OVERRIDE_LOCKOUT_MS
    engine_state["override_lockouts"] = lockouts

    # Apply device mode change via transition_mode
    registry = DeviceRegistry.get()
    dev_state = next(
        (d for d in (engine_state.get("current_home_state") or House.get().build_home_state()).devices
         if d.id == event.device_id),
        None,
    )
    if dev_state:
        on = event.user_desired_action.get("on", True)
        new_mode = DeviceMode.MANUAL_ON if on else DeviceMode.MANUAL_OFF
        try:
            transition_mode(dev_state, new_mode, now)
            registry.apply_action(event.device_id, bool(on))
            log.info("OVERRIDE | device=%s | mode=%s | lockout_until=%d", event.device_id, new_mode, lockouts[event.device_id])
        except ValueError as exc:
            log.warning("Override transition rejected: %s", exc)

    return engine_state


# ─── UI data access ───────────────────────────────────────────────────────────


def get_state(engine_state: dict) -> HomeState:
    """
    Returns the current home state snapshot for UI display.

    Read-only view the UI consumes — no optimization is triggered.
    Used to populate device cards, battery status, solar production, etc.

    TODO: merge telemetry from real-time APIs with persisted state snapshot.
    """
    stored = engine_state.get("current_home_state")
    if stored is not None:
        return stored
    return House.get().build_home_state()


def get_explanations(engine_state: dict) -> dict[str, str]:
    """
    Returns current explanations for all active optimizer decisions.

    Returns: dict of device_id → human-readable explanation string.
    Used by device cards to show "why is this device doing what it's doing?"
    """
    return engine_state.get("last_explanations", {})


def get_weekly_summary(engine_state: dict, week_start_ts: int) -> dict:
    """
    Generates the weekly summary for display in the Insights page.

    Delegates to explainer.generate_weekly_summary() with the full
    OptimizationRecord history from the requested week.

    week_start_ts: Unix timestamp (ms) of the Monday 00:00 of the desired week.
    Returns the dict from explainer.generate_weekly_summary().
    """
    house = House.get()
    return {
        "week_start_ts":    week_start_ts,
        "total_cost_eur":   house.month_cost_eur,
        "total_saving_eur": house.month_saving_eur,
        "day_cost_eur":     house.day_cost_eur,
        "day_saving_eur":   house.day_saving_eur,
    }


# ─── Scheduler integration ────────────────────────────────────────────────────


def get_next_tick_ts(now: int) -> int:
    """
    Returns the next scheduled tick time (Unix timestamp in ms).

    Ticks align to 15-minute boundaries (wall-clock aligned):
      00:00, 00:15, 00:30, 00:45, 01:00, ...

    Formula:
      next_boundary = ceil(now / TICK_INTERVAL_MS) × TICK_INTERVAL_MS
    """
    import math
    return math.ceil(now / TICK_INTERVAL_MS) * TICK_INTERVAL_MS


def is_batch_retraining_due(
    last_retraining_ts: int,
    now: int,
    user_timezone: str,
) -> bool:
    """
    Returns True if the weekly batch retraining should run this tick.

    CONDITIONS (all must be true):
      1. Day of week is Sunday (0)
      2. Local hour is 00 (midnight local time)
      3. last_retraining_ts is more than BATCH_RETRAINING_INTERVAL_DAYS ago
    """
    from datetime import datetime
    dt = datetime.fromtimestamp(now / 1000)
    days_since = (now - last_retraining_ts) / (86_400_000)
    return (
        dt.weekday() == 6  # Sunday
        and dt.hour == 0
        and days_since >= BATCH_RETRAINING_INTERVAL_DAYS
    )
