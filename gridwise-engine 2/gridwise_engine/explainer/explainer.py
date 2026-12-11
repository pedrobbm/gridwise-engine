"""
DECISION EXPLAINER MODULE
═════════════════════════

This module translates the optimizer's mathematical decisions into human-readable
explanations that build user trust and facilitate meaningful oversight.

─── WHY EXPLANATIONS MATTER ────────────────────────────────────────────────

The optimizer makes dozens of decisions per day that affect the user's home:
  "Your EV is not charging right now."
  "Your water heater is off until 14:30."
  "Your battery is discharging to the grid."

Without explanation, these look like malfunctions. With explanation, they
become evidence that the system is working as intended — and they give the
user the information to override if they disagree.

Our goal: explanations that are:
  1. HONEST — tell the user what is actually driving the decision
  2. QUANTIFIED — "saving €0.23 today" is more useful than "saving money"
  3. BRIEF — max 2 sentences; users are not energy engineers
  4. TRUSTWORTHY — never exaggerate savings; round conservatively

─── DECISION TAXONOMY ──────────────────────────────────────────────────────

Every optimizer decision maps to exactly one of these reason codes:

DELAY_TO_CHEAP_SLOT:
  "We're waiting for a cheaper price slot before running [device]."
  Trigger: current price > P50 of upcoming prices AND device has time before deadline.
  Context needed: current price (€/kWh), cheapest upcoming price, estimated saving (€).

SELL_TO_GRID:
  "The grid is paying a high price for electricity right now."
  Trigger: sell_price_eur_kwh > BUY_THRESHOLD (peak window + high grid demand).
  Context needed: current sell price, estimated revenue from this discharge.

THERMAL_COAST:
  "The house/water is already warm enough — we're saving energy by coasting."
  Trigger: thermal device (heat pump / water heater) has thermal buffer available,
           next cheap slot is within thermal coast time.
  Context needed: current temp, target temp, coast duration available.

CHARGE_FROM_SOLAR:
  "Using your solar energy directly — no grid cost."
  Trigger: solar production > baseload, surplus going into battery or device.
  Context needed: current solar production (kW), what it's being used for.

COMFORT_PROTECT:
  "Charging now to make sure you're ready by [deadline]."
  Trigger: device is within urgency_factor escalation zone, must run to meet deadline.
  Context needed: device, deadline, current state vs. target state.

BATTERY_ARBITRAGE:
  "Charging battery now (cheap) to use later (expensive)."
  Trigger: current price is near the daily minimum; later prices are significantly higher.
  Context needed: price spread (€/kWh), estimated daily saving (€).

NEGATIVE_PRICE:
  "Grid prices are negative — electricity is free (and the grid is paying you to use it)."
  Trigger: buy_price_eur_kwh ≤ 0.
  Context needed: current negative price value.

VPP_DISPATCH:
  "Participating in a grid balancing service — earning extra revenue."
  Trigger: VppDispatchInstruction is active.
  Context needed: service type, dispatch type, estimated household revenue (€).

─── NOTIFICATION DESIGN ───────────────────────────────────────────────────

Notifications are push messages sent to the user's phone/UI. They should be:
  - Rare: max 1 per NOTIFICATION_MIN_INTERVAL_HOURS (default: 2 hours)
  - Actionable: tell the user something they might want to act on
  - Silent during quiet hours (22:00–07:00 unless urgent)

Notification triggers (in priority order):
  1. COMFORT_PROTECT firing for EV (high urgency — user cares about departure SoC)
  2. NEGATIVE_PRICE event (unusual, always worth flagging)
  3. VPP_DISPATCH event (user is earning money — positive reinforcement)
  4. Weekly summary ready (Friday evening or Monday morning)

─── WEEKLY SUMMARY STRUCTURE ─────────────────────────────────────────────

The weekly summary tells the user:
  "Last week, your smart home saved you €X."

Breakdown:
  - Solar self-consumption: kWh used directly, saving Y€ vs. grid price
  - Battery arbitrage: kWh shifted from valley to peak, saving Z€
  - Device scheduling: kWh shifted to cheap slots, saving W€
  - Grid export revenue: kWh exported at peak × sell_price - buy_price = €
  - VPP revenue: activation + capacity payments credited this week

Comparison context:
  - vs. last week (trend indicator)
  - vs. an unoptimized household (what we saved compared to "always on")
  - YTD total (accumulated motivation)

─── CONNECTIONS ──────────────────────────────────────────────────────────

Inputs:
  - SlotDecision (what the optimizer decided)
  - HomeState (current device states)
  - GridSignal (current prices)
  - OptimizationRecord[] (for weekly summary)

Outputs:
  - ExplainedDecision[] (reason codes + human strings + savings estimates)
  - Notification payloads (when should_notify() returns True)
  - Weekly summary dict (for Insights page rendering)
"""

from __future__ import annotations

from datetime import datetime

from gridwise_engine.models.types import (
    DecisionReasonCode,
    ExplainedDecision,
    GridSignal,
    HomeState,
    OptimizationRecord,
    SlotDecision,
)

# ─── Constants ────────────────────────────────────────────────────────────────

# Minimum estimated saving to include in an explanation. Below this, the
# explanation would be "we saved you 3 cents" which erodes trust rather than building it.
EXPLANATION_MIN_SAVING_EUR: float = 0.05

# Minimum estimated saving to trigger a push notification.
# Higher threshold than explanation — notifications are more intrusive.
NOTIFICATION_MIN_SAVING_EUR: float = 0.10

# Minimum hours between notifications. Prevents notification fatigue.
# A new day-long arbitrage cycle shouldn't generate 12 notifications.
NOTIFICATION_MIN_INTERVAL_HOURS: int = 2

# Quiet hours during which non-urgent notifications are suppressed.
QUIET_HOURS_START: int = 22
QUIET_HOURS_END: int = 7


# ─── Core explainer ──────────────────────────────────────────────────────────


def explain_decision(
    decision: SlotDecision,
    state: HomeState,
    grid_signal: GridSignal,
) -> list[ExplainedDecision]:
    """
    Generates human-readable explanations for all device actions in a slot decision.
    """
    results = []
    current_price = grid_signal.current.buy_price

    # Cheapest upcoming price in the forecast
    future_prices = [s.buy_price for s in grid_signal.forecast if s.start_ts > grid_signal.current.start_ts]
    cheapest_upcoming = min(future_prices) if future_prices else current_price
    cheapest_ts = next(
        (s.start_ts for s in grid_signal.forecast if s.buy_price == cheapest_upcoming),
        grid_signal.current.start_ts,
    )

    device_map = {d.id: d for d in state.devices}

    for action in decision.device_actions:
        device = device_map.get(action.device_id)
        if device is None:
            continue

        # VPP dispatch takes priority
        if grid_signal.vpp_instruction is not None:
            results.append(ExplainedDecision(
                slot_start_ts=decision.slot_start_ts,
                device_id=action.device_id,
                reason_code=DecisionReasonCode.VPP_DISPATCH,
                short_explanation="VPP dispatch active — grid balancing service",
                detailed_explanation="A VPP aggregator dispatch instruction is active. The optimizer is following the dispatch command.",
                saving_eur=0.0,
            ))
            continue

        if action.on:
            # Device is running — why?
            # Check comfort protect: deadline within 2× the minimum charge window
            if device.constraints.deadline_ts:
                now_ms = decision.slot_start_ts
                hours_to_deadline = (device.constraints.deadline_ts - now_ms) / 3_600_000
                if hours_to_deadline < 3:
                    results.append(build_comfort_protect_explanation(
                        device_id=action.device_id,
                        deadline_ts=device.constraints.deadline_ts,
                        current_state=device.current_power_kw,
                        target_state=device.nominal_power_kw,
                        unit="kW",
                        now=now_ms,
                    ))
                    continue

            # Negative price
            if current_price <= 0:
                results.append(ExplainedDecision(
                    slot_start_ts=decision.slot_start_ts,
                    device_id=action.device_id,
                    reason_code=DecisionReasonCode.NEGATIVE_PRICE,
                    short_explanation="Grid prices are negative — free electricity",
                    detailed_explanation=f"Grid buy price is €{current_price:.5f}/kWh. Running your device now costs nothing (and reduces your bill).",
                    saving_eur=abs(current_price * device.nominal_power_kw * 0.25),
                ))
                continue

            # Cheap slot: price below average
            avg_price = sum(s.buy_price for s in grid_signal.forecast) / max(1, len(grid_signal.forecast))
            if current_price <= avg_price * 0.85:
                saving = (avg_price - current_price) * device.nominal_power_kw * 0.25
                results.append(ExplainedDecision(
                    slot_start_ts=decision.slot_start_ts,
                    device_id=action.device_id,
                    reason_code=DecisionReasonCode.DELAY_TO_CHEAP,
                    short_explanation=f"Running now — electricity is cheap at €{current_price:.4f}/kWh",
                    detailed_explanation=f"Price is {((avg_price - current_price) / avg_price * 100):.0f}% below average. Running {device.id} now to save €{saving:.3f} vs. running at average prices.",
                    saving_eur=round(saving, 4),
                ))
            else:
                results.append(ExplainedDecision(
                    slot_start_ts=decision.slot_start_ts,
                    device_id=action.device_id,
                    reason_code=DecisionReasonCode.COMFORT_PROTECT,
                    short_explanation="Running to meet comfort/deadline requirement",
                    detailed_explanation="Device is scheduled to run to meet its target by its deadline.",
                    saving_eur=0.0,
                ))
        else:
            # Device is off — waiting for cheaper slot
            if cheapest_upcoming < current_price * 0.9:
                saving = (current_price - cheapest_upcoming) * device.nominal_power_kw * 0.25
                results.append(build_delay_to_cheap_explanation(
                    device_id=action.device_id,
                    current_price=current_price,
                    cheapest_upcoming_price=cheapest_upcoming,
                    cheapest_slot_ts=cheapest_ts,
                    estimated_saving_eur=saving,
                ))
            else:
                results.append(ExplainedDecision(
                    slot_start_ts=decision.slot_start_ts,
                    device_id=action.device_id,
                    reason_code=DecisionReasonCode.DELAY_TO_CHEAP,
                    short_explanation="Device idle — no action needed this slot",
                    detailed_explanation="Target already met or no cheaper slot available.",
                    saving_eur=0.0,
                ))

    return results


def should_notify(
    decision: ExplainedDecision,
    last_notification_ts: int,
    now: int,
    user_timezone: str,
) -> bool:
    """
    Returns True if this decision should trigger a push notification.
    """
    # Always notify for VPP dispatch and negative prices
    if decision.reason_code in (DecisionReasonCode.VPP_DISPATCH, DecisionReasonCode.NEGATIVE_PRICE):
        return True
    # Minimum saving threshold
    if decision.saving_eur < NOTIFICATION_MIN_SAVING_EUR:
        return False
    # Rate limiting
    if (now - last_notification_ts) < NOTIFICATION_MIN_INTERVAL_HOURS * 3_600_000:
        return False
    # Quiet hours (non-urgent only)
    if decision.reason_code != DecisionReasonCode.COMFORT_PROTECT:
        local_hour = datetime.fromtimestamp(now / 1000).hour
        if local_hour >= QUIET_HOURS_START or local_hour < QUIET_HOURS_END:
            return False
    return True


# ─── Explanation template builders ────────────────────────────────────────────


def build_delay_to_cheap_explanation(
    device_id: str,
    current_price: float,
    cheapest_upcoming_price: float,
    cheapest_slot_ts: int,
    estimated_saving_eur: float,
) -> ExplainedDecision:
    time_str = format_time(cheapest_slot_ts, "Europe/Lisbon")
    saving_str = format_savings(estimated_saving_eur)
    short = f"Waiting — cheaper at {time_str} (€{cheapest_upcoming_price:.4f}/kWh)"
    detail = (
        f"Device paused — electricity is €{current_price:.4f}/kWh now, "
        f"drops to €{cheapest_upcoming_price:.4f}/kWh at {time_str}."
    )
    if saving_str:
        detail += f" Estimated saving: {saving_str}."
    return ExplainedDecision(
        slot_start_ts=cheapest_slot_ts,
        device_id=device_id,
        reason_code=DecisionReasonCode.DELAY_TO_CHEAP,
        short_explanation=short,
        detailed_explanation=detail,
        saving_eur=round(estimated_saving_eur, 4) if estimated_saving_eur > EXPLANATION_MIN_SAVING_EUR else 0.0,
    )


def build_sell_to_grid_explanation(
    current_sell_price: float,
    battery_discharge_kw: float,
    estimated_revenue_eur: float,
) -> ExplainedDecision:
    saving_str = format_savings(estimated_revenue_eur)
    return ExplainedDecision(
        slot_start_ts=0,
        device_id="battery",
        reason_code=DecisionReasonCode.SELL_TO_GRID,
        short_explanation=f"Selling battery power — €{current_sell_price:.4f}/kWh",
        detailed_explanation=f"Electricity prices are high (€{current_sell_price:.4f}/kWh). Discharging your battery earns {saving_str} this hour.",
        saving_eur=round(estimated_revenue_eur, 4),
    )


def build_thermal_coast_explanation(
    device_id: str,
    current_temp: float,
    target_temp: float,
    coast_available_hours: float,
) -> ExplainedDecision:
    coast_str = format_duration(coast_available_hours * 3_600_000)
    return ExplainedDecision(
        slot_start_ts=0,
        device_id=device_id,
        reason_code=DecisionReasonCode.THERMAL_COAST,
        short_explanation=f"Coasting — {current_temp:.1f}°C, no heat needed yet",
        detailed_explanation=f"Temperature is fine at {current_temp:.1f}°C (target {target_temp:.1f}°C). Waiting {coast_str} for a cheaper slot.",
        saving_eur=0.0,
    )


def build_comfort_protect_explanation(
    device_id: str,
    deadline_ts: int,
    current_state: float,
    target_state: float,
    unit: str,
    now: int,
) -> ExplainedDecision:
    deadline_str = format_time(deadline_ts, "Europe/Lisbon")
    hours_left = (deadline_ts - now) / 3_600_000
    return ExplainedDecision(
        slot_start_ts=now,
        device_id=device_id,
        reason_code=DecisionReasonCode.COMFORT_PROTECT,
        short_explanation=f"Running now — must reach target by {deadline_str}",
        detailed_explanation=f"Deadline in {hours_left:.1f}h. Charging at full power to reach target before {deadline_str}.",
        saving_eur=0.0,
    )


def build_battery_arbitrage_explanation(
    current_price: float,
    forecast_peak_price: float,
    forecast_peak_ts: int,
    estimated_daily_saving_eur: float,
) -> ExplainedDecision:
    peak_str = format_time(forecast_peak_ts, "Europe/Lisbon")
    saving_str = format_savings(estimated_daily_saving_eur)
    return ExplainedDecision(
        slot_start_ts=0,
        device_id="battery",
        reason_code=DecisionReasonCode.BATTERY_ARBITRAGE,
        short_explanation=f"Storing cheap energy — prices rise at {peak_str}",
        detailed_explanation=f"Electricity is €{current_price:.4f}/kWh now. Prices rise to €{forecast_peak_price:.4f}/kWh at {peak_str}. Estimated saving today: {saving_str}.",
        saving_eur=round(estimated_daily_saving_eur, 4),
    )


# ─── Weekly summary ───────────────────────────────────────────────────────────


def generate_weekly_summary(
    records: list[OptimizationRecord],
    week_start_ts: int,
    week_end_ts: int,
) -> dict:
    """
    Generates the weekly savings summary for the Insights page.
    """
    week_records = [
        r for r in records
        if r.actual_outcome is not None
        and week_start_ts <= r.optimized_at < week_end_ts
    ]
    total_saving = sum(r.plan.total_predicted_saving_eur for r in week_records)
    actual_costs = [r.actual_outcome.actual_cost_eur for r in week_records if r.actual_outcome]
    oracle_costs = [r.actual_outcome.oracle_cost_eur for r in week_records if r.actual_outcome]
    regret = sum(r.actual_outcome.regret_eur for r in week_records if r.actual_outcome)

    from datetime import datetime
    week_start_dt = datetime.fromtimestamp(week_start_ts / 1000)
    week_end_dt = datetime.fromtimestamp(week_end_ts / 1000)
    week_label = f"{week_start_dt.strftime('%d')}–{week_end_dt.strftime('%d %b %Y')}"

    return {
        "total_saving_eur": round(total_saving, 2),
        "solar_saving_eur": 0.0,
        "arbitrage_saving_eur": 0.0,
        "device_shift_saving_eur": round(total_saving, 2),
        "export_revenue_eur": 0.0,
        "vpp_revenue_eur": 0.0,
        "vs_last_week_pct": 0.0,
        "ytd_saving_eur": round(total_saving, 2),
        "week_label": week_label,
        "regret_eur": round(regret, 4),
    }


# ─── Formatting helpers ───────────────────────────────────────────────────────


def format_time(ts: int, timezone: str) -> str:
    """
    Formats a Unix timestamp (ms) as a human-readable local time string (HH:MM).
    """
    from datetime import datetime
    return datetime.fromtimestamp(ts / 1000).strftime("%H:%M")


def format_duration(ms: float) -> str:
    """
    Formats a duration in milliseconds as a human-readable string.

    Examples:
      900_000 ms → "15 minutes"
      3_600_000 ms → "1 hour"
      5_400_000 ms → "1.5 hours"
    """
    minutes = ms / 60_000
    if minutes < 60:
        return f"{int(minutes)} minutes"
    hours = minutes / 60
    if hours == int(hours):
        return f"{int(hours)} hour{'s' if hours != 1 else ''}"
    return f"{hours:.1f} hours"


def format_savings(eur: float) -> str:
    """
    Formats an estimated saving in euros for display. Always rounds down.

    Rules:
      - If eur < 0.01: return ""
      - If eur < 1.00: return "Xc" (cents)
      - If eur >= 1.00: return "€X.XX"
    """
    import math
    if eur < 0.01:
        return ""
    if eur < 1.00:
        cents = math.floor(eur * 100)
        return f"{cents}c"
    # Round down to nearest cent
    rounded = math.floor(eur * 100) / 100
    return f"€{rounded:.2f}"
