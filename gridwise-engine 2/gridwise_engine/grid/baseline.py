"""
Unmanaged family-of-4 baseline cost calculator.

Models what a typical family would spend without any smart energy management —
devices run on fixed daily schedules regardless of electricity price.

Baseline routine comes from the HouseProfile baseline schedules. Falls back to
hardcoded defaults if no profile is provided.

Battery is excluded — solar-only, no baseline grid charging.
"""

from __future__ import annotations

import datetime
from zoneinfo import ZoneInfo

TZ_PT = ZoneInfo("Europe/Lisbon")

# ── Fallback defaults (used when no HouseProfile is available) ────────────────

_EV_NOMINAL_KW      = 7.4
_EV_CAPACITY_KWH    = 75.0
_EV_START_SOC       = 0.42
_EV_TARGET_SOC      = 0.80

_WH_NOMINAL_KW      = 2.0
_WH_CAPACITY_LITRES = 150.0
_WH_SPECIFIC_HEAT   = 1.16
_WH_MORNING_DROP_C  = 7.0
_WH_EVENING_DROP_C  = 5.0

_HP_NOMINAL_KW      = 1.8
_WM_NOMINAL_KW      = 2.2
_WM_CYCLE_H         = 1.5
_DW_NOMINAL_KW      = 1.8
_DW_CYCLE_H         = 1.5
_DR_NOMINAL_KW      = 2.5
_DR_CYCLE_H         = 1.0


def _price_at_hour(hour: int, day_prices: list[dict]) -> float:
    for slot in day_prices:
        slot_dt = datetime.datetime.fromtimestamp(slot["start_ts"] / 1000, tz=TZ_PT)
        if slot_dt.hour == hour:
            return slot["buy_price"]
    if day_prices:
        return day_prices[0]["buy_price"]
    return 0.10


def _avg_price_hours(start_h: int, end_h: int, day_prices: list[dict]) -> float:
    prices = [_price_at_hour(h, day_prices) for h in range(start_h, end_h)]
    return sum(prices) / len(prices) if prices else 0.10


def _avg_price_float(start_h: float, duration_h: float, day_prices: list[dict]) -> float:
    """Average price over [start_h, start_h+duration_h) using float hours."""
    start_i = int(start_h)
    end_i = int(start_h + duration_h) + 1
    prices = [_price_at_hour(h, day_prices) for h in range(start_i, end_i)]
    return sum(prices) / len(prices) if prices else 0.10


def compute_day_baseline(
    day_prices: list[dict],
    sim_day_start_ms: int,
    profile: "HouseProfile | None" = None,
) -> dict:
    """
    Compute the unmanaged daily cost for each device.

    Returns:
        {
            "total_eur": float,
            "by_device": {
                "EV_CHARGER":      float,
                "WATER_HEATER":    float,
                "HEAT_PUMP":       float,
                "WASHING_MACHINE": float,
                "DISHWASHER":      float,
                "DRYER":           float,
            }
        }
    """
    if profile is None:
        try:
            from gridwise_engine.devices.device_registry import DeviceRegistry
            reg = DeviceRegistry.get()
            profile = reg._profile
        except Exception:
            profile = None

    if profile is not None:
        return _compute_from_profile(day_prices, profile)
    return _compute_hardcoded(day_prices)


def _device_profile(profile: "HouseProfile", device_type: str):
    return next((d for d in profile.devices if d.device_type == device_type), None)


def _compute_from_profile(day_prices: list[dict], profile: "HouseProfile") -> dict:
    costs: dict[str, float] = {}

    # EV
    ev_dp = _device_profile(profile, "EV_CHARGER")
    if ev_dp and ev_dp.baseline:
        bl = ev_dp.baseline
        s = ev_dp.specs
        ev_kwh = float(s.get("battery_capacity_kwh", _EV_CAPACITY_KWH)) * (
            float(s.get("target_soc", _EV_TARGET_SOC)) - float(s.get("initial_soc", _EV_START_SOC))
        )
        costs["EV_CHARGER"] = round(ev_kwh * _avg_price_float(bl.start_h, ev_kwh / bl.power_kw, day_prices), 4)
    else:
        ev_kwh = _EV_CAPACITY_KWH * (_EV_TARGET_SOC - _EV_START_SOC)
        costs["EV_CHARGER"] = round(ev_kwh * _avg_price_hours(18, 22, day_prices), 4)

    # Water heater — uses two baseline windows (morning + evening)
    wh_dp = _device_profile(profile, "WATER_HEATER")
    if wh_dp and wh_dp.baseline:
        bl = wh_dp.baseline
        s = wh_dp.specs
        cap = float(s.get("capacity_litres", _WH_CAPACITY_LITRES))
        # morning: morning drop recharge
        wh_morning_kwh = (_WH_MORNING_DROP_C * cap * _WH_SPECIFIC_HEAT) / 1000.0
        wh_morning_p = _price_at_hour(int(bl.start_h), day_prices)
        # evening: from availability_windows if second window exists, else 21:00
        wh_evening_start = 21
        if len(wh_dp.availability_windows) >= 2:
            wh_evening_start = int(wh_dp.availability_windows[1].from_h)
        wh_evening_kwh = (_WH_EVENING_DROP_C * cap * _WH_SPECIFIC_HEAT) / 1000.0
        wh_evening_p = _price_at_hour(wh_evening_start, day_prices)
        costs["WATER_HEATER"] = round(wh_morning_kwh * wh_morning_p + wh_evening_kwh * wh_evening_p, 4)
    else:
        wh_morning_kwh = (_WH_MORNING_DROP_C * _WH_CAPACITY_LITRES * _WH_SPECIFIC_HEAT) / 1000.0
        wh_evening_kwh = (_WH_EVENING_DROP_C * _WH_CAPACITY_LITRES * _WH_SPECIFIC_HEAT) / 1000.0
        costs["WATER_HEATER"] = round(
            wh_morning_kwh * _price_at_hour(6, day_prices) +
            wh_evening_kwh * _price_at_hour(21, day_prices), 4
        )

    # Heat pump — morning 07:00-09:00 and evening 17:00-22:00
    hp_dp = _device_profile(profile, "HEAT_PUMP")
    if hp_dp and hp_dp.baseline:
        bl = hp_dp.baseline
        hp_morning_kwh = hp_dp.nominal_power_kw * 2.0
        hp_morning_p = _avg_price_hours(int(bl.start_h), int(bl.start_h) + 2, day_prices)
        hp_evening_kwh = hp_dp.nominal_power_kw * 5.0
        hp_evening_p = _avg_price_hours(17, 22, day_prices)
        costs["HEAT_PUMP"] = round(hp_morning_kwh * hp_morning_p + hp_evening_kwh * hp_evening_p, 4)
    else:
        costs["HEAT_PUMP"] = round(
            _HP_NOMINAL_KW * 2.0 * _avg_price_hours(7, 9, day_prices) +
            _HP_NOMINAL_KW * 5.0 * _avg_price_hours(17, 22, day_prices), 4
        )

    # Washing machine
    wm_dp = _device_profile(profile, "WASHING_MACHINE")
    if wm_dp and wm_dp.baseline:
        bl = wm_dp.baseline
        kwh = wm_dp.nominal_power_kw * float(wm_dp.specs.get("cycle_duration_h", bl.duration_h))
        p = _avg_price_float(bl.start_h, bl.duration_h, day_prices)
        costs["WASHING_MACHINE"] = round(kwh * p, 4)
    else:
        costs["WASHING_MACHINE"] = round(_WM_NOMINAL_KW * _WM_CYCLE_H * _avg_price_hours(10, 12, day_prices), 4)

    # Dishwasher
    dw_dp = _device_profile(profile, "DISHWASHER")
    if dw_dp and dw_dp.baseline:
        bl = dw_dp.baseline
        kwh = dw_dp.nominal_power_kw * float(dw_dp.specs.get("cycle_duration_h", bl.duration_h))
        p = _avg_price_float(bl.start_h, bl.duration_h, day_prices)
        costs["DISHWASHER"] = round(kwh * p, 4)
    else:
        costs["DISHWASHER"] = round(_DW_NOMINAL_KW * _DW_CYCLE_H * _avg_price_hours(20, 22, day_prices), 4)

    # Dryer
    dr_dp = _device_profile(profile, "DRYER")
    if dr_dp and dr_dp.baseline:
        bl = dr_dp.baseline
        kwh = dr_dp.nominal_power_kw * float(dr_dp.specs.get("cycle_duration_h", bl.duration_h))
        p = _avg_price_float(bl.start_h, bl.duration_h, day_prices)
        costs["DRYER"] = round(kwh * p, 4)
    else:
        costs["DRYER"] = round(_DR_NOMINAL_KW * _DR_CYCLE_H * _avg_price_hours(21, 23, day_prices), 4)

    total = round(sum(costs.values()), 4)
    return {"total_eur": total, "by_device": costs}


def _compute_hardcoded(day_prices: list[dict]) -> dict:
    """Fallback: hardcoded baseline (used when no profile available)."""
    costs: dict[str, float] = {}

    ev_kwh = _EV_CAPACITY_KWH * (_EV_TARGET_SOC - _EV_START_SOC)
    ev_hours = ev_kwh / _EV_NOMINAL_KW
    ev_end_h = min(24, 18 + int(ev_hours) + 1)
    costs["EV_CHARGER"] = round(ev_kwh * _avg_price_hours(18, ev_end_h, day_prices), 4)

    wh_morning_kwh = (_WH_MORNING_DROP_C * _WH_CAPACITY_LITRES * _WH_SPECIFIC_HEAT) / 1000.0
    wh_evening_kwh = (_WH_EVENING_DROP_C * _WH_CAPACITY_LITRES * _WH_SPECIFIC_HEAT) / 1000.0
    costs["WATER_HEATER"] = round(
        wh_morning_kwh * _price_at_hour(6, day_prices) +
        wh_evening_kwh * _price_at_hour(21, day_prices), 4
    )

    costs["HEAT_PUMP"] = round(
        _HP_NOMINAL_KW * 2.0 * _avg_price_hours(7, 9, day_prices) +
        _HP_NOMINAL_KW * 5.0 * _avg_price_hours(17, 22, day_prices), 4
    )
    costs["WASHING_MACHINE"] = round(_WM_NOMINAL_KW * _WM_CYCLE_H * _avg_price_hours(10, 12, day_prices), 4)
    costs["DISHWASHER"] = round(_DW_NOMINAL_KW * _DW_CYCLE_H * _avg_price_hours(20, 22, day_prices), 4)
    costs["DRYER"] = round(_DR_NOMINAL_KW * _DR_CYCLE_H * _avg_price_hours(21, 23, day_prices), 4)

    total = round(sum(costs.values()), 4)
    return {"total_eur": total, "by_device": costs}
