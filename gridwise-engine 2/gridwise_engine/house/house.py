"""
House — singleton representing the physical home.

Builds HomeState snapshots for POST /tick, tracks day/month cost and saving
accumulators, models solar production, and constructs the GridSignal from
mock prices. This is the server-side mirror of the client's home model.

The client sends a HomeState on every tick; the server stores it here as
`current_home_state` and makes it available via `get_state()`.
"""

from __future__ import annotations

import datetime
import math
import threading
from typing import Any
from zoneinfo import ZoneInfo

from gridwise_engine.devices.device_registry import DeviceRegistry
from gridwise_engine.grid.mock_prices import generate_slots
from gridwise_engine.models.types import (
    BatteryConfig,
    BatteryState,
    GridPriceSlot,
    GridSignal,
    HomeState,
    SolarForecastSlot,
    SolarState,
)

TZ_PT = ZoneInfo("Europe/Lisbon")

# ─── Solar model constants — overridden by HouseProfile at init ───────────────

SOLAR_PEAK_KW      = 4.0
SOLAR_CLOUD_COVER  = 0.20
SOLAR_RISE_HOUR    = 7.0
SOLAR_SET_HOUR     = 19.0
SOLAR_PEAK_HOUR    = 13.0


def _solar_kw(sim_ts_ms: int, tz: ZoneInfo = TZ_PT,
              peak_kw: float = SOLAR_PEAK_KW,
              cloud_cover: float = SOLAR_CLOUD_COVER,
              rise_h: float = SOLAR_RISE_HOUR,
              set_h: float = SOLAR_SET_HOUR) -> float:
    dt = datetime.datetime.fromtimestamp(sim_ts_ms / 1000, tz=tz)
    hour = dt.hour + dt.minute / 60.0
    if hour < rise_h or hour >= set_h:
        return 0.0
    angle = math.pi * (hour - rise_h) / (set_h - rise_h)
    raw = peak_kw * math.sin(angle)
    return round(raw * (1.0 - cloud_cover), 3)


def _build_solar_state(sim_ts_ms: int, tz: ZoneInfo = TZ_PT,
                       peak_kw: float = SOLAR_PEAK_KW,
                       cloud_cover: float = SOLAR_CLOUD_COVER,
                       rise_h: float = SOLAR_RISE_HOUR,
                       set_h: float = SOLAR_SET_HOUR) -> SolarState:
    current_kw = _solar_kw(sim_ts_ms, tz=tz, peak_kw=peak_kw,
                           cloud_cover=cloud_cover, rise_h=rise_h, set_h=set_h)
    forecast: list[SolarForecastSlot] = []
    for h in range(24):
        slot_ms = sim_ts_ms + h * 3_600_000
        p50 = _solar_kw(slot_ms, tz=tz, peak_kw=peak_kw,
                        cloud_cover=cloud_cover, rise_h=rise_h, set_h=set_h)
        forecast.append(SolarForecastSlot(
            start_ts=slot_ms,
            end_ts=slot_ms + 3_600_000,
            p10_kwh=round(p50 * 0.7, 3),
            p50_kwh=p50,
            p90_kwh=round(p50 * 1.15, 3),
            cloud_cover=cloud_cover,
            from_weather_model=False,
        ))
    return SolarState(
        captured_at=sim_ts_ms,
        current_production_kw=current_kw,
        today_production_kwh=0.0,
        forecast=forecast,
        forecast_mae_kwh=0.1,
    )


def _build_battery_state(sim_ts_ms: int) -> BatteryState:
    bat = DeviceRegistry.get().get_battery()
    if bat is None:
        return BatteryState(
            captured_at=sim_ts_ms,
            soc=0.30, power_kw=0.0,
            temperature_celsius=22.0, state_of_health=0.95,
            cycles_completed=0, estimated_remaining_cycles=4000,
            cost_per_kwh_throughput=0.05,
        )
    return BatteryState(
        captured_at=sim_ts_ms,
        soc=bat.soc,
        power_kw=bat.power_kw,
        temperature_celsius=22.0,
        state_of_health=0.95,
        cycles_completed=0,
        estimated_remaining_cycles=4000,
        cost_per_kwh_throughput=bat.cost_per_kwh_throughput,
    )


def _build_grid_signal(sim_ts_ms: int) -> GridSignal:
    slots = generate_slots(sim_ts_ms=sim_ts_ms, hours=48)
    current_slot = next(
        (s for s in slots if s.start_ts <= sim_ts_ms < s.end_ts),
        slots[0],
    )
    return GridSignal(
        captured_at=sim_ts_ms,
        current=current_slot,
        forecast=slots,
        congestion=0.0,
        demand_response_active=False,
        demand_response_bonus=0.0,
        vpp_instruction=None,
    )


class House:
    """
    Process-wide singleton for home-level state and accumulators.

    The server stores the last HomeState received from the client here.
    The watch script calls build_home_state() to construct a HomeState
    from current device instances + mock prices.
    """

    _instance: "House | None" = None
    _lock: threading.Lock = threading.Lock()

    def __init__(self, profile: "HouseProfile | None" = None) -> None:
        from gridwise_engine.config.house_profile import HouseProfile as _HP
        self._profile = profile or _HP.default()
        self._tz = ZoneInfo(self._profile.solar.timezone)

        self.current_home_state: HomeState | None = None

        # Accumulators (reset by orchestrator on day/month boundary)
        self.day_cost_eur: float = 0.0
        self.day_saving_eur: float = 0.0
        self.month_cost_eur: float = 0.0
        self.month_saving_eur: float = 0.0

        # Last tick result for get_explanations()
        self.last_tick_result: dict[str, Any] = {}

        # Log of all ticks today (for day report)
        self.day_ticks: list[dict[str, Any]] = []
        self.day_prices: list[dict[str, Any]] = []

    @classmethod
    def initialize(cls, profile: "HouseProfile") -> "House":
        with cls._lock:
            cls._instance = cls(profile)
        return cls._instance

    @classmethod
    def get(cls) -> "House":
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = cls()
        return cls._instance

    @classmethod
    def reset(cls) -> None:
        with cls._lock:
            cls._instance = None

    def build_home_state(self, sim_ts_ms: int | None = None) -> HomeState:
        """
        Build a HomeState from current device registry + mock prices.
        Used by watch_devices.py and the tick route when no client state is provided.
        """
        now_ms = sim_ts_ms if sim_ts_ms is not None else int(
            datetime.datetime.now(self._tz).timestamp() * 1000
        )
        registry = DeviceRegistry.get()
        device_states = registry.to_device_states()
        baseload_kw = registry.baseload_kw

        s = self._profile.solar
        total_kw = sum(ds.current_power_kw for ds in device_states) + baseload_kw
        grid = _build_grid_signal(now_ms)
        solar = _build_solar_state(now_ms, tz=self._tz, peak_kw=s.peak_kw,
                                   cloud_cover=s.cloud_cover, rise_h=s.rise_h, set_h=s.set_h)
        solar_kw = solar.current_production_kw
        grid_import_kw = max(0.0, total_kw - solar_kw)

        return HomeState(
            captured_at=now_ms,
            total_consumption_kw=round(total_kw, 3),
            baseload_kw=baseload_kw,
            grid_import_kw=round(grid_import_kw, 3),
            solar=solar,
            battery=_build_battery_state(now_ms),
            devices=device_states,
            grid=grid,
        )

    def update_from_client(self, state: HomeState) -> None:
        """
        Store the HomeState sent by the client as the current home state.
        Also updates the device registry to stay coherent.
        """
        self.current_home_state = state
        DeviceRegistry.get().update_from_home_state(state.devices)

    def record_tick_result(self, result: dict[str, Any], sim_ts_ms: int | None = None) -> None:
        """Record tick result for accumulation and day report."""
        now_ms = sim_ts_ms if sim_ts_ms is not None else int(
            datetime.datetime.now(TZ_PT).timestamp() * 1000
        )
        self.last_tick_result = result
        self.day_ticks.append(result)

        slot_cost   = result.get("current_slot_cost_eur", 0.0)
        slot_saving = result.get("current_slot_saving_eur", 0.0)
        self.day_cost_eur   += slot_cost
        self.day_saving_eur += slot_saving

    def roll_day(self) -> None:
        """Call at simulated midnight: flush day totals into month, reset day."""
        self.month_cost_eur   += self.day_cost_eur
        self.month_saving_eur += self.day_saving_eur
        self.day_cost_eur   = 0.0
        self.day_saving_eur = 0.0
        self.day_ticks      = []
        self.day_prices     = []

    def roll_month(self) -> None:
        """Call at simulated month boundary: reset month totals."""
        self.month_cost_eur   = 0.0
        self.month_saving_eur = 0.0

    def record_price_slots(self, slots: list[dict[str, Any]], sim_ts_ms: int) -> None:
        """Accumulate today's price slots for the day report (deduplicates by start_ts)."""
        today = datetime.datetime.fromtimestamp(sim_ts_ms / 1000, tz=TZ_PT).date()
        for s in slots:
            slot_date = datetime.datetime.fromtimestamp(
                s["start_ts"] / 1000, tz=TZ_PT
            ).date()
            if slot_date == today:
                if not any(p["start_ts"] == s["start_ts"] for p in self.day_prices):
                    self.day_prices.append(s)

    # ── DB stub ───────────────────────────────────────────────────────────────

    def _record_to_db(
        self,
        home_state: HomeState,
        result: dict[str, Any],
    ) -> None:
        """
        Placeholder for future database persistence.
        Will store: HomeState snapshot, tick decisions, prices, savings.
        Not implemented — no-op.
        """
        pass
