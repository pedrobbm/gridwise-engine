"""
THE CORE OPTIMIZATION ENGINE
════════════════════════════

This module answers the fundamental question every 15 minutes:
"Given everything we know about the next 24–48 hours, what is the cheapest
 schedule for every flexible device and the battery that still guarantees
 the user's comfort?"

─── APPROACH: MODEL PREDICTIVE CONTROL (MPC) ───────────────────────────────

We use a rolling-horizon MPC strategy. On every optimization tick:

  1. Observe current home state (HomeState)
  2. Build a 24–48h forecast horizon (prices, solar, baseload, device needs)
  3. Solve the optimization problem over that horizon
  4. Execute only the FIRST slot's decisions
  5. On the next tick, re-observe and re-optimize with fresh data

Why rolling horizon? Because forecasts are imperfect. Re-optimizing every
15 minutes means we continuously incorporate new information (a cloud rolled
in, the price just changed, the user came home early). The plan is never
stale for more than 15 minutes.

─── CURRENT IMPLEMENTATION: GREEDY CHEAPEST-SLOT ───────────────────────────

The LP/MPC formulation described below is the long-term target. The current
implementation is a greedy heuristic that produces near-optimal results in
practice for home energy scheduling:

  1. Build horizon of 96 × 15-min slots (24h)
  2. Map prices onto each slot
  3. For each device: compute energy needed, find cheapest available slots
     before the deadline, handle non-interruptible and safety constraints
  4. Build SlotDecision list + per-device explanations
  5. Compute confidence from deadline pressure

This is intentionally designed to be replaced by the full LP solver below
without changing the public interface (optimize() signature and return type).

─── LP FORMULATION (FUTURE) ─────────────────────────────────────────────────

[See original docstring for full LP formulation details]
"""

from __future__ import annotations

import logging
import math
from typing import Any

from gridwise_engine.devices.devices import (
    compute_ev_energy_needed,
    compute_heat_pump_coast_duration,
    compute_heat_pump_cop,
    compute_water_heater_energy_needed,
    get_default_flexibility_score,
)
from gridwise_engine.grid.baseline import compute_day_baseline
from gridwise_engine.models.types import (
    BatteryAction,
    DeviceAction,
    DeviceType,
    HomeState,
    OptimizationResult,
    ProbabilisticForecast,
    SlotDecision,
    UserPreferenceModel,
)

log = logging.getLogger(__name__)

# ─── Constants ────────────────────────────────────────────────────────────────

HORIZON_MS:   int   = 24 * 60 * 60 * 1000   # 24h horizon
SLOT_MS:      int   = 15 * 60 * 1000          # 15-min slots
HORIZON_SLOTS: int  = HORIZON_MS // SLOT_MS   # 96 slots

THERMAL_MASS:  float = 8.0   # kWh/°C — house thermal mass
THERMAL_TAU_HR: float = 6.0   # house time constant (hours) — from HouseProfile thermal.tau_hr

MAX_DISCOMFORT_WEIGHT:      float = 1000.0
MAE_CONSERVATIVE_THRESHOLD: float = 0.5
LEGIONELLA_MIN_C:           float = 60.0


# ─── Public entry point ───────────────────────────────────────────────────────

def optimize(
    state: HomeState,
    preferences: UserPreferenceModel | None = None,
    forecasts: list[ProbabilisticForecast] | None = None,
) -> tuple[OptimizationResult, dict[str, str], dict[str, Any]]:
    """
    Main entry point. Called every 15 minutes by the orchestrator.

    Returns:
        (OptimizationResult, explanations_by_device_id, trace_info)

    trace_info contains structured data for the day report server trace:
        {
            "horizon_slots": int,
            "device_constraints": list[dict],   # per-device energy/deadline
            "slot_decisions_summary": list[dict],
        }
    """
    now_ms = state.captured_at

    horizon = build_horizon(now_ms)
    forecast_matrix = build_forecast_matrix(horizon, state, forecasts or [], conservatism_level=0.0)

    # Merge prices from forecast_matrix into horizon dicts
    for slot, fm in zip(horizon, forecast_matrix):
        slot["buy_price"]  = fm["buy_price"]
        slot["sell_price"] = fm["sell_price"]

    device_constraints = build_device_constraints(horizon, state, preferences)

    device_schedules: dict[str, dict[str, bool]] = {}
    explanations:     dict[str, str]              = {}
    trace_devices:    list[dict[str, Any]]        = []

    for device in state.devices:
        schedule, explanation, trace = _schedule_device(device, horizon, now_ms)
        device_schedules[device.id] = schedule
        explanations[device.id]    = explanation
        trace_devices.append({"id": device.id, "type": device.type.value, **trace})
        on_count = sum(1 for v in schedule.values() if v)
        log.info(
            "OPT_DEVICE | id=%s | type=%s | on_slots=%d | explanation=%s",
            device.id, device.type.value, on_count, explanation,
        )

    # Battery+solar dispatch — get physical limits from live registry
    from gridwise_engine.devices.device_registry import DeviceRegistry
    device_map = {d.id: d for d in state.devices}
    bat_device = DeviceRegistry.get().get_battery()
    battery_schedule, battery_exp, grid_sell_eur = _schedule_battery(
        horizon, forecast_matrix, state.battery, bat_device, device_schedules, device_map,
    )
    if state.battery:
        explanations["battery"] = battery_exp
        log.info("OPT_BATTERY | %s", battery_exp)

    decisions = _build_slot_decisions(horizon, device_schedules, state.devices, battery_schedule)

    # Baseline: what the family would spend without optimization, using today's prices
    baseline = compute_day_baseline(
        day_prices=[{"start_ts": s["start_ts"], "end_ts": s["end_ts"],
                     "buy_price": s["buy_price"], "sell_price": s["sell_price"]}
                    for s in horizon],
        sim_day_start_ms=now_ms,
    )
    decisions  = _compute_savings(decisions, horizon, device_schedules, device_map,
                                  baseline["by_device"])

    total_saving = sum(d.predicted_saving_eur for d in decisions)
    total_cost   = sum(d.predicted_cost_eur   for d in decisions)

    # Current-slot figures
    current_decision = next(
        (d for d in decisions if d.slot_start_ts <= now_ms < d.slot_end_ts),
        decisions[0] if decisions else None,
    )
    current_slot_cost   = round(current_decision.predicted_cost_eur,   6) if current_decision else 0.0
    current_slot_saving = round(current_decision.predicted_saving_eur, 6) if current_decision else 0.0

    primary = max(explanations.items(), key=lambda kv: len(kv[1]), default=("", "No devices"))[1]

    confidence = compute_confidence(state, forecasts or [], preferences, decisions)

    log.info(
        "OPT_COMPLETE | saving=€%.4f | cost=€%.4f | confidence=%.2f | slots=%d",
        total_saving, total_cost, confidence, len(decisions),
    )

    result = OptimizationResult(
        computed_at=now_ms,
        schedule=decisions,
        total_predicted_saving_eur=round(total_saving, 4),
        confidence=confidence,
        primary_explanation=primary,
        comfort_risks=[],
    )

    trace_info = {
        "horizon_slots":    len(horizon),
        "device_constraints": trace_devices,
        "current_slot_cost_eur":   current_slot_cost,
        "current_slot_saving_eur": current_slot_saving,
        "total_cost_eur":   round(total_cost, 4),
        "grid_sell_eur":    round(grid_sell_eur, 4),
    }

    return result, explanations, trace_info


# ─── Horizon builder ─────────────────────────────────────────────────────────

def build_horizon(now: int) -> list[dict[str, Any]]:
    """
    Build 96 × 15-min slots aligned to 15-min boundaries starting from the
    current slot (the one that contains `now`), not the next one.
    Each slot: {start_ts, end_ts, buy_price, sell_price}
    Prices are filled by build_forecast_matrix / _merge_prices.
    """
    start = (now // SLOT_MS) * SLOT_MS  # floor to current boundary
    return [
        {
            "start_ts":  start + i * SLOT_MS,
            "end_ts":    start + (i + 1) * SLOT_MS,
            "buy_price":  0.10,
            "sell_price": 0.05,
        }
        for i in range(HORIZON_SLOTS)
    ]


# ─── Forecast matrix ─────────────────────────────────────────────────────────

def build_forecast_matrix(
    horizon: list[dict[str, Any]],
    state: HomeState,
    forecasts: list[ProbabilisticForecast],
    conservatism_level: float,
) -> list[dict[str, float]]:
    """
    Map buy/sell prices and solar onto each horizon slot.
    Uses state.grid.forecast (hourly) → each 15-min slot takes the enclosing hour's price.
    """
    price_slots = state.grid.forecast  # list[GridPriceSlot]
    solar_forecast = state.solar.forecast

    def _price_for(ts: int) -> tuple[float, float]:
        # Find the price slot that contains this timestamp
        for s in reversed(price_slots):
            if s.start_ts <= ts:
                return s.buy_price, s.sell_price
        if price_slots:
            return price_slots[0].buy_price, price_slots[0].sell_price
        return state.grid.current.buy_price, state.grid.current.sell_price

    def _solar_for(ts: int) -> float:
        for s in solar_forecast:
            if s.start_ts <= ts < s.end_ts:
                # Use P10 in conservative mode, P50 otherwise
                return s.p10_kwh if conservatism_level > 0.5 else s.p50_kwh
        return 0.0

    result = []
    slot_hours = SLOT_MS / 3_600_000.0
    for slot in horizon:
        buy, sell = _price_for(slot["start_ts"])
        solar = _solar_for(slot["start_ts"])
        result.append({
            "buy_price":  buy,
            "sell_price": sell,
            "solar_kw":   solar,
            "baseload_kw": state.baseload_kw,
        })

    # Slot 0 = now — use live reading instead of forecast
    if result:
        result[0]["solar_kw"] = state.solar.current_production_kw

    return result


# ─── Device constraints ───────────────────────────────────────────────────────

def build_device_constraints(
    horizon: list[dict[str, Any]],
    state: HomeState,
    preferences: UserPreferenceModel | None,
) -> list[dict[str, Any]]:
    """
    Derive per-device energy and deadline constraints using devices.py physics functions.
    """
    now_ms = state.captured_at
    slot_hours = SLOT_MS / 3_600_000.0
    constraints = []

    for device in state.devices:
        dtype   = device.type.value
        payload = device.payload or {}
        dl_ts   = device.constraints.deadline_ts

        if dtype == DeviceType.EV_CHARGER.value:
            info = compute_ev_energy_needed(
                current_soc           = float(payload.get("soc_fraction", 0.5)),
                target_soc            = float(payload.get("target_soc_fraction", 0.8)),
                battery_capacity_kwh  = float(payload.get("battery_capacity_kwh", 75)),
                max_charge_kw         = device.nominal_power_kw,
                deadline_ts           = dl_ts or now_ms + 86_400_000,
                now                   = now_ms,
            )
            constraints.append({
                "device_id":       device.id,
                "type":            dtype,
                "kwh_needed":      info["kwh_needed"],
                "is_at_risk":      info["is_at_risk"],
                "deadline_ts":     dl_ts,
                "is_interruptible": True,
            })

        elif dtype == DeviceType.WATER_HEATER.value:
            info = compute_water_heater_energy_needed(
                current_temp_c  = float(payload.get("water_temp_c", 55.0)),
                target_temp_c   = float(payload.get("target_temp_c", 65.0)),
                capacity_litres = float(payload.get("capacity_litres", 150.0)),
            )
            constraints.append({
                "device_id":         device.id,
                "type":              dtype,
                "kwh_needed":        info["kwh_needed"],
                "is_safety_critical": info["is_safety_critical"],
                "deadline_ts":       dl_ts,
                "is_interruptible":  True,
            })

        elif dtype == DeviceType.HEAT_PUMP.value:
            indoor  = float(payload.get("indoor_temp_c", 20.5))
            min_t   = float(payload.get("min_temp_c",    20.5))
            max_t   = float(payload.get("max_temp_c",    23.0))
            outdoor = float(payload.get("outdoor_temp_c", 8.0))
            cop     = compute_heat_pump_cop(max_t, outdoor)
            coast_min = compute_heat_pump_coast_duration(indoor, outdoor, min_t)
            below_floor = indoor < min_t
            thermal_need = max(0.0, max_t - indoor) * 8.0
            kwh_needed   = thermal_need / cop if cop > 0 else 0.0
            constraints.append({
                "device_id":        device.id,
                "type":             dtype,
                "kwh_needed":       kwh_needed,
                "cop":              cop,
                "coast_min":        coast_min,
                "indoor_temp_c":    indoor,
                "min_temp_c":       min_t,
                "max_temp_c":       max_t,
                "outdoor_temp_c":   outdoor,
                "below_floor":      below_floor,
                "deadline_ts":      dl_ts,
                "is_interruptible": True,
            })

        elif dtype in (DeviceType.WASHING_MACHINE.value, DeviceType.DISHWASHER.value, DeviceType.DRYER.value):
            cycle_h = float(payload.get("cycle_duration_h", 1.5))
            constraints.append({
                "device_id":       device.id,
                "type":            dtype,
                "kwh_needed":      device.nominal_power_kw * cycle_h,
                "cycle_h":         cycle_h,
                "deadline_ts":     dl_ts,
                "is_interruptible": False,
            })

        else:  # GENERIC
            constraints.append({
                "device_id":       device.id,
                "type":            dtype,
                "kwh_needed":      device.nominal_power_kw * 1.0,
                "deadline_ts":     dl_ts,
                "is_interruptible": True,
            })

    return constraints


# ─── Per-device greedy scheduler ─────────────────────────────────────────────

def _schedule_device(
    device: Any,
    horizon: list[dict[str, Any]],
    now_ms: int,
) -> tuple[dict[str, bool], str, dict[str, Any]]:
    """
    Greedy cheapest-slot schedule for a single device.
    Returns (schedule_dict, explanation, trace_dict).
    """
    dtype      = device.type.value
    deadline   = device.constraints.deadline_ts
    nom_kw     = device.nominal_power_kw
    slot_hours = SLOT_MS / 3_600_000.0
    payload    = device.payload or {}

    # Fetch availability windows from registry
    from gridwise_engine.devices.device_registry import DeviceRegistry
    reg_dev = DeviceRegistry.get().get_device(device.id)
    windows: list[tuple[float, float]] = getattr(reg_dev, "availability_windows", []) if reg_dev else []

    # ── EV Charger ────────────────────────────────────────────────────────────
    if dtype == DeviceType.EV_CHARGER.value:
        info = compute_ev_energy_needed(
            float(payload.get("soc_fraction", 0.5)),
            float(payload.get("target_soc_fraction", 0.8)),
            float(payload.get("battery_capacity_kwh", 75)),
            nom_kw,
            deadline or now_ms + 86_400_000,
            now_ms,
        )
        kwh_needed  = info["kwh_needed"]
        is_at_risk  = info["is_at_risk"]
        risk_note   = " ⚠ at risk of missing deadline" if is_at_risk else ""
        explanation = f"EV needs {kwh_needed:.1f} kWh to reach target SoC{risk_note}"

        if kwh_needed <= 0.001:
            return {}, "EV target SoC already met — no action needed", {"kwh_needed": 0}

        eligible  = _eligible_slots(horizon, deadline, now_ms, windows)
        slots_needed = max(1, math.ceil(kwh_needed / (nom_kw * slot_hours)))
        hrs_to_dl = max(0.0, ((deadline or now_ms + 86_400_000) - now_ms) / 3_600_000)

        # Prefer ≥1h contiguous block if enough time
        if hrs_to_dl >= 4.0 and slots_needed >= 4:
            time_sorted  = sorted(eligible, key=lambda s: s["start_ts"])
            best_start, best_cost = 0, float("inf")
            for i in range(max(1, len(time_sorted) - 3)):
                cost = sum(s["buy_price"] for s in time_sorted[i:i + 4])
                if cost < best_cost:
                    best_cost, best_start = cost, i
            required = {str(s["start_ts"]): True for s in time_sorted[best_start:best_start + 4]}
            remaining = kwh_needed - nom_kw * 4 * slot_hours
            for slot in sorted(
                [s for s in eligible if str(s["start_ts"]) not in required],
                key=lambda s: s["buy_price"]
            ):
                if remaining <= 0:
                    break
                required[str(slot["start_ts"])] = True
                remaining -= nom_kw * slot_hours
            ts_str = _fmt_ts_hhmm(time_sorted[best_start]["start_ts"])
            avg_p  = best_cost / 4
            exp    = f"{explanation} — 60min block at {ts_str} (€{avg_p:.4f}/kWh avg)"
            return required, exp, {"kwh_needed": kwh_needed, "slots_needed": slots_needed, "strategy": "contiguous_block"}

        schedule = _cheapest_slots(eligible, kwh_needed, nom_kw, slot_hours)
        cheapest = min(eligible, key=lambda s: s["buy_price"]) if eligible else None
        ts_str   = _fmt_ts_hhmm(cheapest["start_ts"]) if cheapest else "now"
        exp      = f"{explanation} — cheapest window at {ts_str} (€{cheapest['buy_price']:.4f}/kWh)"
        return schedule, exp, {"kwh_needed": kwh_needed, "strategy": "cheapest_scatter"}

    # ── Water Heater ──────────────────────────────────────────────────────────
    elif dtype == DeviceType.WATER_HEATER.value:
        info = compute_water_heater_energy_needed(
            float(payload.get("water_temp_c", 55.0)),
            float(payload.get("target_temp_c", 65.0)),
            float(payload.get("capacity_litres", 150.0)),
        )
        kwh_needed   = info["kwh_needed"]
        is_safety    = info["is_safety_critical"]

        if kwh_needed <= 0.001 and not is_safety:
            return {}, "Water at target temperature — no action needed", {"kwh_needed": 0}

        if is_safety:
            schedule: dict[str, bool] = {}
            remaining = kwh_needed
            for slot in horizon:
                if remaining <= 0:
                    break
                schedule[str(slot["start_ts"])] = True
                remaining -= nom_kw * slot_hours
            log.warning("SAFETY OVERRIDE: water heater below legionella minimum — scheduling immediately")
            exp = "Water below 60°C — running immediately (legionella safety)"
            return schedule, exp, {"kwh_needed": kwh_needed, "strategy": "safety_immediate"}

        eligible = _eligible_slots(horizon, deadline, now_ms, windows)
        schedule = _cheapest_slots(eligible, kwh_needed, nom_kw, slot_hours)
        cheapest = min(eligible, key=lambda s: s["buy_price"]) if eligible else None
        ts_str   = _fmt_ts_hhmm(cheapest["start_ts"]) if cheapest else "now"
        exp = f"Water heater needs {kwh_needed:.2f} kWh — cheapest window at {ts_str} (€{cheapest['buy_price']:.4f}/kWh)"
        return schedule, exp, {"kwh_needed": kwh_needed, "strategy": "cheapest"}

    # ── Heat Pump ─────────────────────────────────────────────────────────────
    elif dtype == DeviceType.HEAT_PUMP.value:
        indoor  = float(payload.get("indoor_temp_c", 20.5))
        min_t   = float(payload.get("min_temp_c",    20.5))
        max_t   = float(payload.get("max_temp_c",    23.0))
        outdoor = float(payload.get("outdoor_temp_c", 8.0))
        cop     = compute_heat_pump_cop(max_t, outdoor)
        slot_hours = SLOT_MS / 3_600_000.0

        # ── Force-run: below comfort floor — ignore prices ────────────────────
        if indoor < min_t:
            thermal_need = (min_t - indoor) * THERMAL_MASS
            kwh_needed   = thermal_need / cop if cop > 0 else 0.0
            slots_needed = max(1, math.ceil(kwh_needed / (nom_kw * slot_hours)))
            now_slots    = sorted(
                [s for s in horizon if s["end_ts"] > now_ms],  # include current slot
                key=lambda s: s["start_ts"]
            )[:slots_needed]
            schedule = {str(s["start_ts"]): True for s in now_slots}
            exp = (
                f"OVERRIDE: indoor {indoor:.1f}°C below comfort floor {min_t}°C "
                f"— heating immediately regardless of price ({kwh_needed:.2f} kWh, COP {cop:.2f})"
            )
            return schedule, exp, {"kwh_needed": kwh_needed, "cop": cop, "strategy": "force_min"}

        # ── Already at ceiling — do nothing ──────────────────────────────────
        if indoor >= max_t:
            return {}, f"Heat pump idle — indoor {indoor:.1f}°C at ceiling {max_t:.0f}°C", \
                   {"kwh_needed": 0, "strategy": "coast_max"}

        # ── Band management: price-aware pre-heat toward ceiling ──────────────
        passive_loss_per_hr = (indoor - outdoor) / THERMAL_TAU_HR
        heat_per_slot_c     = (nom_kw * cop * slot_hours) / THERMAL_MASS
        loss_per_slot_c     = passive_loss_per_hr * slot_hours

        future_slots = sorted(
            [s for s in horizon if s["end_ts"] > now_ms],
            key=lambda s: s["start_ts"]
        )
        if windows:
            windowed = [s for s in future_slots if _slot_in_windows(s["start_ts"], windows)]
            if windowed:
                future_slots = windowed

        # Simulate temperature forward with a "heat when needed, coast when possible" strategy.
        # Pass 1: find must-run slots (greedy — heat only when temp would drop below floor).
        # Pass 2: optionally pre-heat into cheap slots to push temp toward ceiling.
        must_slots: list[dict] = []
        temp = indoor
        for slot in future_slots:
            temp -= loss_per_slot_c
            if temp < min_t:
                must_slots.append(slot)
                temp = min(max_t, temp + heat_per_slot_c)

        optional_slots = [s for s in future_slots if s not in must_slots]

        # Pre-heat during cheap slots (below median price) to reduce future must-slots
        all_prices   = [s["buy_price"] for s in future_slots]
        price_median = sorted(all_prices)[len(all_prices) // 2] if all_prices else 0.10

        # Only schedule pre-heating if there's actual headroom and slots are cheap
        headroom_c   = max_t - indoor
        cop_heat_per_slot = nom_kw * cop * slot_hours  # kWh heat per slot
        heat_c_per_slot   = cop_heat_per_slot / THERMAL_MASS
        preheat_slots_needed = max(0, math.floor(headroom_c / heat_c_per_slot))

        cheap_optional = sorted(
            [s for s in optional_slots if s["buy_price"] <= price_median],
            key=lambda s: s["buy_price"]
        )
        cheap_to_run = cheap_optional[:preheat_slots_needed]

        schedule = {str(s["start_ts"]): True for s in must_slots + cheap_to_run}

        # Build explanation
        n_must   = len(must_slots)
        n_cheap  = len(cheap_to_run)
        cheapest = min(cheap_to_run, key=lambda s: s["buy_price"]) if cheap_to_run else None
        if n_must and n_cheap:
            exp = (
                f"Heat pump: {n_must} forced slot(s) to stay above {min_t}°C + "
                f"{n_cheap} cheap pre-heat slot(s) toward {max_t:.0f}°C "
                f"(best €{cheapest['buy_price']:.4f}/kWh, COP {cop:.2f})"
            )
        elif n_must:
            exp = (
                f"Heat pump: {n_must} forced slot(s) — temperature would drop below "
                f"comfort floor {min_t}°C (currently {indoor:.1f}°C, COP {cop:.2f})"
            )
        elif n_cheap:
            exp = (
                f"Heat pump: pre-heating to {max_t:.0f}°C ceiling during "
                f"{n_cheap} cheap slot(s) at €{cheapest['buy_price']:.4f}/kWh "
                f"(COP {cop:.2f}) — coasting through expensive windows"
            )
        else:
            exp = (
                f"Heat pump coasting — {indoor:.1f}°C in comfort band "
                f"[{min_t}–{max_t}°C], no cheap slots available"
            )

        return schedule, exp, {
            "kwh_needed": (len(must_slots) + len(cheap_to_run)) * nom_kw * slot_hours,
            "cop": cop,
            "strategy": "band",
            "must_slots": n_must,
            "cheap_slots": n_cheap,
        }

    # ── Washing Machine / Dryer ───────────────────────────────────────────────
    elif dtype in (DeviceType.WASHING_MACHINE.value, DeviceType.DISHWASHER.value, DeviceType.DRYER.value):
        cycle_h       = float(payload.get("cycle_duration_h", 1.5))
        cycle_progress = float(payload.get("cycle_progress_h", 0.0))
        cycle_running  = bool(payload.get("cycle_running", False))
        cycle_kwh      = nom_kw * cycle_h
        # Always 1.5h = 6 slots — never fewer, never split
        slots_total   = max(1, math.ceil(cycle_h / slot_hours))

        # Skip if cycle already completed today
        if payload.get("cycle_done", False):
            return {}, "Washing cycle already done today", {"kwh_needed": 0}

        # Mid-cycle: lock the remaining slots — never interrupt
        if cycle_running:
            remaining_h     = max(0.0, cycle_h - cycle_progress)
            remaining_slots = max(1, math.ceil(remaining_h / slot_hours))
            # Mark the next N slots from now as on=True
            next_slots = sorted(
                [s for s in horizon if s["end_ts"] > now_ms],
                key=lambda s: s["start_ts"]
            )[:remaining_slots]
            schedule = {str(s["start_ts"]): True for s in next_slots}
            exp = (
                f"Wash cycle running — {cycle_progress:.2f}/{cycle_h:.1f}h complete "
                f"({remaining_slots} slots remaining, cannot interrupt)"
            )
            return schedule, exp, {"kwh_needed": nom_kw * remaining_h, "strategy": "locked"}

        # Not yet started: find cheapest contiguous window
        future_slots = sorted(
            [s for s in horizon if s["end_ts"] > now_ms],
            key=lambda s: s["start_ts"]
        )
        if deadline and deadline > now_ms:
            future_slots = [s for s in future_slots if s["start_ts"] < deadline]
        if windows:
            windowed = [s for s in future_slots if _slot_in_windows(s["start_ts"], windows)]
            if windowed:
                future_slots = windowed
        if not future_slots:
            future_slots = sorted(horizon, key=lambda s: s["start_ts"])
        if len(future_slots) < slots_total:
            future_slots = sorted(horizon, key=lambda s: s["start_ts"])

        best_idx, best_cost = 0, float("inf")
        for i in range(max(1, len(future_slots) - slots_total + 1)):
            cost = sum(s["buy_price"] for s in future_slots[i:i + slots_total])
            if cost < best_cost:
                best_cost, best_idx = cost, i

        contiguous = {str(s["start_ts"]): True for s in future_slots[best_idx:best_idx + slots_total]}
        ts_str = _fmt_ts_hhmm(future_slots[best_idx]["start_ts"])
        avg_p  = best_cost / slots_total
        exp = f"Wash cycle ({cycle_h:.1f}h, {cycle_kwh:.1f} kWh) — best window starts {ts_str} (€{avg_p:.4f}/kWh avg)"
        return contiguous, exp, {"kwh_needed": cycle_kwh, "slots_needed": slots_total, "strategy": "contiguous"}

    # ── Generic ────────────────────────────────────────────────────────────────
    else:
        from gridwise_engine.models.types import DeviceMode
        if device.mode.value not in ("RUNNING", "MANUAL_ON", "SCHEDULED"):
            return {}, "Generic device is not active — no scheduling needed", {"kwh_needed": 0}
        kwh_needed = nom_kw * 1.0
        eligible   = _eligible_slots(horizon, deadline, now_ms)
        schedule   = _cheapest_slots(eligible, kwh_needed, nom_kw, slot_hours)
        exp = "Generic device scheduled for 1h in cheapest window"
        return schedule, exp, {"kwh_needed": kwh_needed, "strategy": "generic_cheapest"}


# ─── Greedy helpers ───────────────────────────────────────────────────────────

def _slot_in_windows(slot_ts: int, windows: list[tuple[float, float]]) -> bool:
    """Return True if slot_ts falls within any of the device's availability windows.
    Empty windows list means always available. to_h < from_h means crosses midnight."""
    if not windows:
        return True
    import datetime
    from zoneinfo import ZoneInfo
    dt = datetime.datetime.fromtimestamp(slot_ts / 1000, tz=ZoneInfo("Europe/Lisbon"))
    hour = dt.hour + dt.minute / 60.0
    for from_h, to_h in windows:
        if from_h <= to_h:
            if from_h <= hour < to_h:
                return True
        else:  # crosses midnight
            if hour >= from_h or hour < to_h:
                return True
    return False


def _eligible_slots(
    horizon: list[dict[str, Any]],
    deadline_ts: int | None,
    now_ms: int,
    windows: list[tuple[float, float]] | None = None,
) -> list[dict[str, Any]]:
    """Return slots that are within the deadline and inside availability windows.
    Falls back to full horizon if no slots pass (prevents device lockout)."""
    if deadline_ts is None or deadline_ts <= now_ms:
        candidates = horizon
    else:
        candidates = [s for s in horizon if s["start_ts"] < deadline_ts] or horizon

    if windows:
        windowed = [s for s in candidates if _slot_in_windows(s["start_ts"], windows)]
        return windowed or candidates  # fallback to unwindowed if all filtered out

    return candidates


def _cheapest_slots(
    eligible: list[dict[str, Any]],
    kwh_needed: float,
    nom_kw: float,
    slot_hours: float,
) -> dict[str, bool]:
    schedule: dict[str, bool] = {}
    remaining = kwh_needed
    for slot in sorted(eligible, key=lambda s: s["buy_price"]):
        if remaining <= 0:
            break
        schedule[str(slot["start_ts"])] = True
        remaining -= nom_kw * slot_hours
    return schedule


# ─── Slot decision builder ────────────────────────────────────────────────────

def _build_slot_decisions(
    horizon: list[dict[str, Any]],
    device_schedules: dict[str, dict[str, bool]],
    devices: list[Any],
    battery_schedule: dict[str, float] | None = None,
) -> list[SlotDecision]:
    device_map = {d.id: d for d in devices}
    decisions  = []
    slot_hours = SLOT_MS / 3_600_000.0

    for slot in horizon:
        ts_key  = str(slot["start_ts"])
        actions = []
        for did, schedule in device_schedules.items():
            on  = schedule.get(ts_key, False)
            dev = device_map.get(did)
            actions.append(DeviceAction(
                device_id=did,
                on=on,
                power_setpoint_kw=dev.nominal_power_kw if (on and dev) else None,
            ))

        total_on_kw = sum(
            device_map[did].nominal_power_kw
            for did, sched in device_schedules.items()
            if did in device_map and sched.get(ts_key, False)
        )
        cost = total_on_kw * slot_hours * slot["buy_price"]

        bat_power = (battery_schedule or {}).get(ts_key, 0.0)
        # Negative power means discharging (exporting to devices), not selling to grid
        export_to_grid = bat_power == 0.0 and slot.get("sell_price", 0) > 0.06

        decisions.append(SlotDecision(
            slot_start_ts=slot["start_ts"],
            slot_end_ts=slot["end_ts"],
            device_actions=actions,
            battery_action=BatteryAction(power_kw=bat_power, export_to_grid=False),
            predicted_cost_eur=round(cost, 6),
            predicted_saving_eur=0.0,
        ))
    return decisions


# ─── Savings computation ──────────────────────────────────────────────────────

def _compute_savings(
    decisions: list[SlotDecision],
    horizon: list[dict[str, Any]],
    device_schedules: dict[str, dict[str, bool]],
    device_map: dict[str, Any],
    baseline_by_device_type: dict[str, float],
) -> list[SlotDecision]:
    """
    Savings = unmanaged family baseline cost − optimizer managed cost.

    Baseline cost per device comes from compute_day_baseline() — what the family
    would spend running devices at their normal fixed times regardless of price.
    Managed cost = actual kWh × price of the scheduled slots.

    Saving is distributed evenly across the device's active slots so each
    SlotDecision shows a meaningful per-slot figure.
    """
    slot_hours = SLOT_MS / 3_600_000.0
    device_savings: dict[str, float] = {}

    for did, schedule in device_schedules.items():
        dev = device_map.get(did)
        if not dev:
            continue
        on_slots = [s for s in horizon if schedule.get(str(s["start_ts"]), False)]
        if not on_slots:
            device_savings[did] = 0.0
            continue

        # What the optimizer actually costs for this device
        managed_cost = sum(dev.nominal_power_kw * slot_hours * s["buy_price"] for s in on_slots)

        # What the unmanaged routine would cost (keyed by device type string)
        dtype = dev.type.value if hasattr(dev, "type") else str(dev)
        baseline_cost = baseline_by_device_type.get(dtype, 0.0)

        device_savings[did] = max(0.0, baseline_cost - managed_cost)

    for decision in decisions:
        slot_saving = 0.0
        for act in decision.device_actions:
            if act.on:
                on_count = sum(1 for v in device_schedules.get(act.device_id, {}).values() if v)
                if on_count > 0:
                    slot_saving += device_savings.get(act.device_id, 0.0) / on_count
        decision.predicted_saving_eur = round(slot_saving, 6)

    return decisions


# ─── Confidence ───────────────────────────────────────────────────────────────

def compute_confidence(
    state: HomeState,
    forecasts: list[ProbabilisticForecast],
    preferences: UserPreferenceModel | None,
    schedule: list[SlotDecision],
) -> float:
    """
    Confidence 0–1.
    Mock prices → 0.75 base.
    Reduced by deadline pressure: if any device is at risk, drop to 0.60.
    """
    base = 0.75
    now_ms = state.captured_at
    for device in state.devices:
        dl = device.constraints.deadline_ts
        if dl and (dl - now_ms) < 2 * 60 * 60 * 1000:  # < 2h to deadline
            base = min(base, 0.60)
    return round(base, 2)


# ─── Utility ─────────────────────────────────────────────────────────────────

def _fmt_ts_hhmm(ms: int) -> str:
    import datetime
    from zoneinfo import ZoneInfo
    return datetime.datetime.fromtimestamp(ms / 1000, tz=ZoneInfo("Europe/Lisbon")).strftime("%H:%M")


def _schedule_battery(
    horizon: list[dict[str, Any]],
    forecast_matrix: list[dict[str, float]],
    bat_state: Any,
    bat_device: Any,
    device_schedules: dict[str, dict[str, bool]],
    device_map: dict[str, Any],
) -> tuple[dict[str, float], str]:
    """
    Battery + solar dispatch with explicit priority tiers:

    SOLAR ALLOCATION ORDER (highest priority first):
      1. Baseload (always-on, 0.4 kW) — covered first
      2. Battery charging — if soc < CHARGE_TARGET, solar goes to battery
         before any device gets solar credit. If soc < PRIORITY_CHARGE (fully
         depleted), battery claims ALL available solar.
      3. Active devices — remaining solar covers scheduled device load
      4. Sell to grid — only if battery >= CHARGE_TARGET and surplus remains

    BATTERY DISCHARGE:
      - Only if soc > PRIORITY_CHARGE (don't discharge from a nearly-empty battery)
      - Only if buy_price > wear_cost (otherwise grid is cheaper)
      - Covers device load not met by solar

    Returns:
        battery_schedule: dict[str_slot_ts → power_kw]  (+charge, -discharge)
        explanation: str
    """
    if bat_state is None or bat_device is None:
        return {}, "No battery installed"

    CHARGE_TARGET_SOC  = 0.80   # top priority charge target — charge battery up to here before giving solar to devices
    PRIORITY_CHARGE_SOC = 0.30  # below this: battery is in full priority charge — no discharge allowed

    soc          = bat_state.soc
    capacity_kwh = bat_device.capacity_kwh
    max_charge_kw = bat_device.max_charge_kw
    max_dis_kw   = bat_device.max_discharge_kw
    eta          = bat_device.round_trip_efficiency
    min_soc      = bat_device.min_soc
    max_soc      = bat_device.max_soc
    wear_cost    = bat_state.cost_per_kwh_throughput

    slot_hours = SLOT_MS / 3_600_000.0
    battery_schedule: dict[str, float] = {}

    charged_kwh    = 0.0
    discharged_kwh = 0.0
    grid_sell_kwh  = 0.0
    grid_sell_eur  = 0.0

    for slot, fm in zip(horizon, forecast_matrix):
        ts_key     = str(slot["start_ts"])
        buy_price  = fm["buy_price"]
        sell_price = fm["sell_price"]
        solar_kw   = fm.get("solar_kw", 0.0)
        baseload   = fm.get("baseload_kw", 0.4)

        # Device load this slot
        device_kw = sum(
            device_map[did].nominal_power_kw
            for did, sched in device_schedules.items()
            if did in device_map and sched.get(ts_key, False)
        )

        # Solar remaining after covering baseload
        solar_after_baseload = max(0.0, solar_kw - baseload)

        # ── PRIORITY 1: charge battery from solar ─────────────────────────────
        bat_charge_kw = 0.0
        if solar_after_baseload > 0.001 and soc < max_soc - 0.001:
            headroom_kwh = (max_soc - soc) * capacity_kwh
            # Full priority charge: take ALL solar if soc < PRIORITY_CHARGE_SOC
            if soc < PRIORITY_CHARGE_SOC:
                bat_charge_kw = min(max_charge_kw, solar_after_baseload, headroom_kwh / slot_hours)
            elif soc < CHARGE_TARGET_SOC:
                # Charge battery first, devices get what's left
                bat_charge_kw = min(max_charge_kw, solar_after_baseload, headroom_kwh / slot_hours)
            # else: soc >= CHARGE_TARGET — battery doesn't claim solar until devices satisfied

        # Solar remaining after battery charge
        solar_after_battery = max(0.0, solar_after_baseload - bat_charge_kw)

        # ── PRIORITY 2: solar covers device load ──────────────────────────────
        solar_to_devices = min(solar_after_battery, device_kw)
        solar_surplus    = max(0.0, solar_after_battery - device_kw)

        # If battery above CHARGE_TARGET and surplus exists, try to sell or charge more
        if solar_surplus > 0.001 and soc < max_soc - 0.001 and bat_charge_kw == 0.0:
            headroom_kwh = (max_soc - soc) * capacity_kwh
            extra_charge = min(max_charge_kw, solar_surplus, headroom_kwh / slot_hours)
            if sell_price <= wear_cost:
                # Selling isn't worth it — charge battery with surplus instead
                bat_charge_kw = extra_charge
                solar_surplus = max(0.0, solar_surplus - extra_charge)

        # ── PRIORITY 3: sell surplus to grid ──────────────────────────────────
        if solar_surplus > 0.001 and sell_price > 0:
            slot_sell_eur = solar_surplus * slot_hours * sell_price
            grid_sell_kwh += solar_surplus * slot_hours
            grid_sell_eur += slot_sell_eur

        # ── Apply charge to SoC ────────────────────────────────────────────────
        if bat_charge_kw > 0.001:
            charge_kwh = bat_charge_kw * slot_hours
            soc = min(max_soc, soc + charge_kwh * eta / capacity_kwh)
            charged_kwh += charge_kwh
            battery_schedule[ts_key] = bat_charge_kw
            continue

        # ── DISCHARGE: cover device load not met by solar ─────────────────────
        device_shortfall = max(0.0, device_kw + baseload - solar_kw)
        if (device_shortfall > 0.001
                and soc > PRIORITY_CHARGE_SOC + 0.01
                and buy_price > wear_cost):
            usable_kwh = (soc - min_soc) * capacity_kwh
            dis_kw     = min(max_dis_kw, device_shortfall, usable_kwh / slot_hours)
            dis_kwh    = dis_kw * slot_hours
            soc        = max(min_soc, soc - dis_kwh / capacity_kwh)
            discharged_kwh += dis_kwh
            battery_schedule[ts_key] = -dis_kw
        else:
            battery_schedule[ts_key] = 0.0

    parts = []
    if charged_kwh > 0.01:
        parts.append(f"charged {charged_kwh:.2f} kWh from solar")
    if discharged_kwh > 0.01:
        parts.append(f"discharged {discharged_kwh:.2f} kWh to cover load")
    if grid_sell_kwh > 0.01:
        parts.append(f"sold {grid_sell_kwh:.2f} kWh surplus to grid")
    exp = "Battery: " + (", ".join(parts) if parts else "hold — no surplus or dispatch needed")
    return battery_schedule, exp, grid_sell_eur



def round_and_repair(
    relaxed_solution: dict[str, list[float]],
    device_constraints: list[dict[str, Any]],
    forecast_matrix: list[dict[str, float]],
) -> dict[str, list[float]]:
    """
    Rounds LP relaxation results and repairs constraint violations.
    Currently: identity pass (greedy schedule is already integer).
    """
    return relaxed_solution
