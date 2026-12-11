"""
Device Registry — singleton live device instances.

This is the single source of truth for device state in the server process.
The watch script and the API routes both read from and write to these instances.

Architecture:
  - Each physical device is represented by a DeviceInstance (dataclass).
  - Physics are delegated to the pure functions in devices.py.
  - DeviceRegistry.get() returns the process-wide singleton.
  - watch_devices.py imports this to drive the accelerated simulation.
  - tick.py receives HomeState FROM the client, but also queries the registry
    when the watch script is the client (same process).

Device instances are seeded at startup with realistic defaults.
The client (Next.js or watch_devices.py) sends the authoritative state each tick;
the registry updates accordingly so the server and client stay coherent.
"""

from __future__ import annotations

import datetime
import math
import threading
from dataclasses import dataclass, field
from typing import Any
from zoneinfo import ZoneInfo

from gridwise_engine.devices.devices import (
    compute_ev_charge_rate,
    compute_ev_energy_needed,
    compute_heat_pump_cop,
    compute_water_cooldown_rate,
    compute_water_heater_energy_needed,
    get_default_flexibility_score,
)
from gridwise_engine.models.types import (
    DeviceConstraints,
    DeviceMode,
    DeviceState,
    DeviceType,
)

TZ_PT = ZoneInfo("Europe/Lisbon")

# ─── Physics constants (mirror simulation.ts) ────────────────────────────────

EV_CV_START        = 0.80
THERMAL_TAU_HR     = 6.0       # kWh/°C·hr — house thermal time constant (from profile)
THERMAL_MASS       = 8.0       # kWh/°C
WATER_SH           = 1.16      # Wh/(L·°C)
WATER_INSULATION_R = 8.0       # °C·hr/kWh — typical modern tank
BASELOAD_KW        = 0.40      # always-on background consumption (overridden by profile)


# ─── Device instance dataclasses ─────────────────────────────────────────────

@dataclass
class EvDevice:
    id: str
    name: str
    icon: str
    active: bool
    nominal_power_kw: float
    battery_capacity_kwh: float
    soc_fraction: float
    target_soc_fraction: float
    deadline_ts: int
    outdoor_temp_c: float = 8.0
    availability_windows: list[tuple[float, float]] = field(default_factory=list)

    @property
    def device_type(self) -> DeviceType:
        return DeviceType.EV_CHARGER

    def step(self, dt_sec: float) -> None:
        if not self.active or self.soc_fraction >= self.target_soc_fraction:
            return
        rate_kw = compute_ev_charge_rate(self.soc_fraction, self.nominal_power_kw)
        delta_soc = (rate_kw * dt_sec / 3600.0) / self.battery_capacity_kwh
        self.soc_fraction = min(1.0, self.soc_fraction + delta_soc)
        if self.soc_fraction >= self.target_soc_fraction:
            self.active = False

    @property
    def current_power_kw(self) -> float:
        if not self.active or self.soc_fraction >= 1.0:
            return 0.0
        return compute_ev_charge_rate(self.soc_fraction, self.nominal_power_kw)

    def to_device_state(self) -> DeviceState:
        ev_info = compute_ev_energy_needed(
            self.soc_fraction, self.target_soc_fraction,
            self.battery_capacity_kwh, self.nominal_power_kw,
            self.deadline_ts, int(datetime.datetime.now(TZ_PT).timestamp() * 1000),
        )
        return DeviceState(
            id=self.id,
            type=self.device_type,
            mode=DeviceMode.RUNNING if self.active else DeviceMode.IDLE,
            current_power_kw=self.current_power_kw,
            nominal_power_kw=self.nominal_power_kw,
            constraints=DeviceConstraints(
                interruptible=True,
                min_run_duration_ms=0,
                min_off_duration_ms=0,
                deadline_ts=self.deadline_ts,
                minimum_outcome=self.target_soc_fraction,
                flexibility_score=get_default_flexibility_score(self.device_type),
            ),
            payload={
                "soc_fraction": self.soc_fraction,
                "target_soc_fraction": self.target_soc_fraction,
                "battery_capacity_kwh": self.battery_capacity_kwh,
                "kwh_needed": ev_info["kwh_needed"],
                "is_at_risk": ev_info["is_at_risk"],
            },
        )

    def apply_from_dict(self, d: dict) -> None:
        self.active = d.get("active", self.active)
        self.soc_fraction = d.get("socFraction", self.soc_fraction)
        self.target_soc_fraction = d.get("targetSocFraction", self.target_soc_fraction)
        self.deadline_ts = d.get("deadlineTs", self.deadline_ts)


@dataclass
class HeatPumpDevice:
    id: str
    name: str
    icon: str
    active: bool
    nominal_power_kw: float
    indoor_temp_c: float
    min_temp_c: float
    max_temp_c: float
    outdoor_temp_c: float
    deadline_ts: int
    availability_windows: list[tuple[float, float]] = field(default_factory=list)

    @property
    def device_type(self) -> DeviceType:
        return DeviceType.HEAT_PUMP

    @property
    def target_temp_c(self) -> float:
        return self.max_temp_c

    @property
    def cop(self) -> float:
        return compute_heat_pump_cop(self.max_temp_c, self.outdoor_temp_c)

    def step(self, dt_sec: float) -> None:
        slot_hr = dt_sec / 3600.0
        if self.active:
            heat_kwh = self.nominal_power_kw * self.cop * slot_hr
        else:
            heat_kwh = 0.0
        loss_kwh = (self.indoor_temp_c - self.outdoor_temp_c) / THERMAL_TAU_HR * slot_hr
        self.indoor_temp_c += (heat_kwh - loss_kwh) / THERMAL_MASS
        if self.active and self.indoor_temp_c >= self.max_temp_c:
            self.active = False

    @property
    def current_power_kw(self) -> float:
        return self.nominal_power_kw if self.active else 0.0

    def to_device_state(self) -> DeviceState:
        return DeviceState(
            id=self.id,
            type=self.device_type,
            mode=DeviceMode.RUNNING if self.active else DeviceMode.IDLE,
            current_power_kw=self.current_power_kw,
            nominal_power_kw=self.nominal_power_kw,
            constraints=DeviceConstraints(
                interruptible=True,
                min_run_duration_ms=0,
                min_off_duration_ms=0,
                deadline_ts=self.deadline_ts,
                minimum_outcome=self.max_temp_c,
                flexibility_score=get_default_flexibility_score(self.device_type),
            ),
            payload={
                "indoor_temp_c":  self.indoor_temp_c,
                "min_temp_c":     self.min_temp_c,
                "max_temp_c":     self.max_temp_c,
                "target_temp_c":  self.max_temp_c,  # kept for legacy readers
                "outdoor_temp_c": self.outdoor_temp_c,
                "cop_estimate":   self.cop,
            },
        )

    def apply_from_dict(self, d: dict) -> None:
        self.active = d.get("active", self.active)
        self.indoor_temp_c = d.get("indoorTempC", self.indoor_temp_c)
        # accept band updates but don't let the client widen them
        self.min_temp_c     = d.get("minTempC",    self.min_temp_c)
        self.max_temp_c     = d.get("maxTempC",    self.max_temp_c)
        self.outdoor_temp_c = d.get("outdoorTempC", self.outdoor_temp_c)
        self.deadline_ts    = d.get("deadlineTs",   self.deadline_ts)


@dataclass
class WaterHeaterDevice:
    id: str
    name: str
    icon: str
    active: bool
    nominal_power_kw: float
    capacity_litres: float
    water_temp_c: float
    target_temp_c: float
    deadline_ts: int
    outdoor_temp_c: float = 20.0
    availability_windows: list[tuple[float, float]] = field(default_factory=list)

    @property
    def device_type(self) -> DeviceType:
        return DeviceType.WATER_HEATER

    def step(self, dt_sec: float) -> None:
        slot_hr = dt_sec / 3600.0
        if self.active:
            delta_t = (self.nominal_power_kw * 1000.0 * slot_hr) / (self.capacity_litres * WATER_SH)
            self.water_temp_c = min(self.target_temp_c + 5.0, self.water_temp_c + delta_t)
            if self.water_temp_c >= self.target_temp_c:
                self.active = False
        else:
            cooldown = compute_water_cooldown_rate(
                self.water_temp_c, self.outdoor_temp_c, WATER_INSULATION_R
            )
            self.water_temp_c = max(self.outdoor_temp_c, self.water_temp_c - cooldown * slot_hr)

    @property
    def current_power_kw(self) -> float:
        return self.nominal_power_kw if self.active else 0.0

    def to_device_state(self) -> DeviceState:
        wh_info = compute_water_heater_energy_needed(
            self.water_temp_c, self.target_temp_c, self.capacity_litres
        )
        return DeviceState(
            id=self.id,
            type=self.device_type,
            mode=DeviceMode.RUNNING if self.active else DeviceMode.IDLE,
            current_power_kw=self.current_power_kw,
            nominal_power_kw=self.nominal_power_kw,
            constraints=DeviceConstraints(
                interruptible=True,
                min_run_duration_ms=0,
                min_off_duration_ms=0,
                deadline_ts=self.deadline_ts,
                minimum_outcome=self.target_temp_c,
                flexibility_score=get_default_flexibility_score(self.device_type),
            ),
            payload={
                "water_temp_c": self.water_temp_c,
                "target_temp_c": self.target_temp_c,
                "capacity_litres": self.capacity_litres,
                "kwh_needed": wh_info["kwh_needed"],
                "is_safety_critical": wh_info["is_safety_critical"],
            },
        )

    def apply_from_dict(self, d: dict) -> None:
        self.active = d.get("active", self.active)
        self.water_temp_c = d.get("waterTempC", self.water_temp_c)
        self.target_temp_c = d.get("targetTempC", self.target_temp_c)
        self.deadline_ts = d.get("deadlineTs", self.deadline_ts)


@dataclass
class WashingMachineDevice:
    id: str
    name: str
    icon: str
    active: bool
    nominal_power_kw: float
    cycle_duration_h: float
    cycle_running: bool = False
    cycle_progress_h: float = 0.0
    cycle_done: bool = False
    deadline_ts: int = 0
    outdoor_temp_c: float = 20.0
    availability_windows: list[tuple[float, float]] = field(default_factory=list)

    @property
    def device_type(self) -> DeviceType:
        return DeviceType.WASHING_MACHINE

    def step(self, dt_sec: float) -> None:
        if self.active and self.cycle_running:
            self.cycle_progress_h += dt_sec / 3600.0
            if self.cycle_progress_h >= self.cycle_duration_h:
                self.active = False
                self.cycle_running = False
                self.cycle_progress_h = 0.0
                self.cycle_done = True
        elif self.active and not self.cycle_running:
            self.cycle_running = True

    @property
    def current_power_kw(self) -> float:
        return self.nominal_power_kw if (self.active and self.cycle_running) else 0.0

    def to_device_state(self) -> DeviceState:
        return DeviceState(
            id=self.id,
            type=self.device_type,
            mode=DeviceMode.RUNNING if self.active else DeviceMode.IDLE,
            current_power_kw=self.current_power_kw,
            nominal_power_kw=self.nominal_power_kw,
            constraints=DeviceConstraints(
                interruptible=False,
                min_run_duration_ms=int(self.cycle_duration_h * 3_600_000),
                min_off_duration_ms=0,
                deadline_ts=self.deadline_ts if self.deadline_ts else None,
                minimum_outcome=None,
                flexibility_score=get_default_flexibility_score(self.device_type),
            ),
            payload={
                "cycle_duration_h": self.cycle_duration_h,
                "cycle_progress_h": self.cycle_progress_h,
                "cycle_running":    self.cycle_running,
                "cycle_done":       self.cycle_done,
            },
        )

    def apply_from_dict(self, d: dict) -> None:
        self.active = d.get("active", self.active)
        self.cycle_running = d.get("cycleRunning", self.cycle_running)
        self.cycle_progress_h = d.get("cycleProgressH", self.cycle_progress_h)
        self.deadline_ts = d.get("deadlineTs", self.deadline_ts)



@dataclass
class DishwasherDevice:
    id: str
    name: str
    icon: str
    active: bool
    nominal_power_kw: float
    cycle_duration_h: float
    cycle_running: bool = False
    cycle_progress_h: float = 0.0
    cycle_done: bool = False
    deadline_ts: int = 0
    outdoor_temp_c: float = 20.0
    availability_windows: list[tuple[float, float]] = field(default_factory=list)

    @property
    def device_type(self) -> DeviceType:
        return DeviceType.DISHWASHER

    def step(self, dt_sec: float) -> None:
        if self.active and self.cycle_running:
            self.cycle_progress_h += dt_sec / 3600.0
            if self.cycle_progress_h >= self.cycle_duration_h:
                self.active = False
                self.cycle_running = False
                self.cycle_progress_h = 0.0
                self.cycle_done = True
        elif self.active and not self.cycle_running:
            self.cycle_running = True

    @property
    def current_power_kw(self) -> float:
        return self.nominal_power_kw if (self.active and self.cycle_running) else 0.0

    def to_device_state(self) -> DeviceState:
        return DeviceState(
            id=self.id,
            type=self.device_type,
            mode=DeviceMode.RUNNING if self.active else DeviceMode.IDLE,
            current_power_kw=self.current_power_kw,
            nominal_power_kw=self.nominal_power_kw,
            constraints=DeviceConstraints(
                interruptible=False,
                min_run_duration_ms=int(self.cycle_duration_h * 3_600_000),
                min_off_duration_ms=0,
                deadline_ts=self.deadline_ts if self.deadline_ts else None,
                minimum_outcome=None,
                flexibility_score=get_default_flexibility_score(DeviceType.WASHING_MACHINE),
            ),
            payload={
                "cycle_duration_h": self.cycle_duration_h,
                "cycle_progress_h": self.cycle_progress_h,
                "cycle_running":    self.cycle_running,
                "cycle_done":       self.cycle_done,
            },
        )

    def apply_from_dict(self, d: dict) -> None:
        self.active = d.get("active", self.active)
        self.cycle_running = d.get("cycleRunning", self.cycle_running)
        self.cycle_progress_h = d.get("cycleProgressH", self.cycle_progress_h)
        self.deadline_ts = d.get("deadlineTs", self.deadline_ts)


@dataclass
class DryerDevice:
    id: str
    name: str
    icon: str
    active: bool
    nominal_power_kw: float
    cycle_duration_h: float
    cycle_running: bool = False
    cycle_progress_h: float = 0.0
    cycle_done: bool = False
    deadline_ts: int = 0
    outdoor_temp_c: float = 20.0
    availability_windows: list[tuple[float, float]] = field(default_factory=list)

    @property
    def device_type(self) -> DeviceType:
        return DeviceType.DRYER

    def step(self, dt_sec: float) -> None:
        if self.active and self.cycle_running:
            self.cycle_progress_h += dt_sec / 3600.0
            if self.cycle_progress_h >= self.cycle_duration_h:
                self.active = False
                self.cycle_running = False
                self.cycle_progress_h = 0.0
                self.cycle_done = True
        elif self.active and not self.cycle_running:
            self.cycle_running = True

    @property
    def current_power_kw(self) -> float:
        return self.nominal_power_kw if (self.active and self.cycle_running) else 0.0

    def to_device_state(self) -> DeviceState:
        return DeviceState(
            id=self.id,
            type=self.device_type,
            mode=DeviceMode.RUNNING if self.active else DeviceMode.IDLE,
            current_power_kw=self.current_power_kw,
            nominal_power_kw=self.nominal_power_kw,
            constraints=DeviceConstraints(
                interruptible=False,
                min_run_duration_ms=int(self.cycle_duration_h * 3_600_000),
                min_off_duration_ms=0,
                deadline_ts=self.deadline_ts if self.deadline_ts else None,
                minimum_outcome=None,
                flexibility_score=get_default_flexibility_score(DeviceType.WASHING_MACHINE),
            ),
            payload={
                "cycle_duration_h": self.cycle_duration_h,
                "cycle_progress_h": self.cycle_progress_h,
                "cycle_running":    self.cycle_running,
                "cycle_done":       self.cycle_done,
            },
        )

    def apply_from_dict(self, d: dict) -> None:
        self.active = d.get("active", self.active)
        self.cycle_running = d.get("cycleRunning", self.cycle_running)
        self.cycle_progress_h = d.get("cycleProgressH", self.cycle_progress_h)
        self.deadline_ts = d.get("deadlineTs", self.deadline_ts)


@dataclass
class BatteryDevice:
    id: str
    name: str
    icon: str
    # SoC 0–1 (fraction of usable capacity)
    soc: float
    capacity_kwh: float
    max_charge_kw: float
    max_discharge_kw: float
    round_trip_efficiency: float   # η: charge efficiency (discharge = 1/η applied to SoC)
    min_soc: float
    max_soc: float
    cost_per_kwh_throughput: float  # wear cost (€/kWh discharged)
    # Current commanded power: >0 charge, <0 discharge, 0 hold
    power_kw: float = 0.0

    @property
    def device_type(self) -> DeviceType:
        return DeviceType.BATTERY

    def step(self, dt_sec: float) -> None:
        """Advance SoC based on current power_kw command."""
        if abs(self.power_kw) < 0.001:
            return
        slot_hr = dt_sec / 3600.0
        if self.power_kw > 0:
            # Charging: apply round-trip efficiency
            delta = self.power_kw * self.round_trip_efficiency * slot_hr / self.capacity_kwh
            self.soc = min(self.max_soc, self.soc + delta)
        else:
            # Discharging: SoC drops by raw energy drawn
            delta = abs(self.power_kw) * slot_hr / self.capacity_kwh
            self.soc = max(self.min_soc, self.soc - delta)

    @property
    def usable_kwh(self) -> float:
        return (self.soc - self.min_soc) * self.capacity_kwh

    @property
    def headroom_kwh(self) -> float:
        return (self.max_soc - self.soc) * self.capacity_kwh

    @property
    def active(self) -> bool:
        return abs(self.power_kw) > 0.001

    @property
    def current_power_kw(self) -> float:
        return self.power_kw

    @property
    def nominal_power_kw(self) -> float:
        return self.max_charge_kw


DeviceInstance = EvDevice | HeatPumpDevice | WaterHeaterDevice | WashingMachineDevice | DishwasherDevice | DryerDevice | BatteryDevice


# ─── Timestamp helpers ────────────────────────────────────────────────────────

def _tomorrow_at(hour: int, minute: int = 0, sim_now_ms: int | None = None) -> int:
    base_ms = sim_now_ms if sim_now_ms is not None else int(datetime.datetime.now(TZ_PT).timestamp() * 1000)
    d = datetime.datetime.fromtimestamp(base_ms / 1000, tz=TZ_PT)
    tomorrow = (d + datetime.timedelta(days=1)).replace(
        hour=hour, minute=minute, second=0, microsecond=0
    )
    return int(tomorrow.timestamp() * 1000)


# ─── Registry ────────────────────────────────────────────────────────────────

class DeviceRegistry:
    """
    Process-wide singleton holding all device instances.

    Usage:
        registry = DeviceRegistry.get()
        registry.step_all(dt_sec=1.0)
        states = registry.to_device_states()
    """

    _instance: "DeviceRegistry | None" = None
    _lock: threading.Lock = threading.Lock()

    def __init__(self, profile: "HouseProfile | None" = None) -> None:
        from gridwise_engine.config.house_profile import HouseProfile as _HP
        self._profile = profile or _HP.default()
        now_ms = int(datetime.datetime.now(TZ_PT).timestamp() * 1000)
        self._devices: list[DeviceInstance] = self._seed_from_profile(self._profile, now_ms)

    @classmethod
    def initialize(cls, profile: "HouseProfile") -> "DeviceRegistry":
        with cls._lock:
            cls._instance = cls(profile)
        return cls._instance

    @classmethod
    def get(cls) -> "DeviceRegistry":
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = cls()
        return cls._instance

    @classmethod
    def reset(cls) -> None:
        with cls._lock:
            cls._instance = None

    @property
    def baseload_kw(self) -> float:
        return self._profile.grid.baseload_kw

    def _seed_from_profile(self, profile: "HouseProfile", now_ms: int) -> list[DeviceInstance]:
        devices: list[DeviceInstance] = []
        windows_map: dict[str, list[tuple[float, float]]] = {}
        deadline_ms_map: dict[str, int] = {}

        for dp in profile.devices:
            wins = [(w.from_h, w.to_h) for w in dp.availability_windows]
            windows_map[dp.id] = wins
            if dp.deadline_h is not None:
                h = int(dp.deadline_h)
                m = int(round((dp.deadline_h - h) * 60))
                deadline_ms_map[dp.id] = _tomorrow_at(h, m, sim_now_ms=now_ms)

        for dp in profile.devices:
            wins = windows_map.get(dp.id, [])
            dl = deadline_ms_map.get(dp.id, _tomorrow_at(8, sim_now_ms=now_ms))
            s = dp.specs

            if dp.device_type == "EV_CHARGER":
                devices.append(EvDevice(
                    id=dp.id, name=dp.name, icon="⚡", active=False,
                    nominal_power_kw=dp.nominal_power_kw,
                    battery_capacity_kwh=float(s.get("battery_capacity_kwh", 75.0)),
                    soc_fraction=float(s.get("initial_soc", 0.42)),
                    target_soc_fraction=float(s.get("target_soc", 0.80)),
                    deadline_ts=dl,
                    availability_windows=wins,
                ))
            elif dp.device_type == "HEAT_PUMP":
                devices.append(HeatPumpDevice(
                    id=dp.id, name=dp.name, icon="🌀", active=False,
                    nominal_power_kw=dp.nominal_power_kw,
                    indoor_temp_c=float(s.get("indoor_temp_c", 20.0)),
                    min_temp_c=float(s.get("min_temp_c", 20.5)),
                    max_temp_c=float(s.get("max_temp_c", 23.0)),
                    outdoor_temp_c=float(s.get("outdoor_temp_c", 8.0)),
                    deadline_ts=dl,
                    availability_windows=wins,
                ))
            elif dp.device_type == "WATER_HEATER":
                devices.append(WaterHeaterDevice(
                    id=dp.id, name=dp.name, icon="🌡", active=False,
                    nominal_power_kw=dp.nominal_power_kw,
                    capacity_litres=float(s.get("capacity_litres", 150.0)),
                    water_temp_c=float(s.get("initial_temp_c", 58.0)),
                    target_temp_c=float(s.get("target_temp_c", 65.0)),
                    deadline_ts=dl,
                    availability_windows=wins,
                ))
            elif dp.device_type == "WASHING_MACHINE":
                devices.append(WashingMachineDevice(
                    id=dp.id, name=dp.name, icon="🫧", active=False,
                    nominal_power_kw=dp.nominal_power_kw,
                    cycle_duration_h=float(s.get("cycle_duration_h", 1.5)),
                    deadline_ts=dl,
                    availability_windows=wins,
                ))
            elif dp.device_type == "DISHWASHER":
                devices.append(DishwasherDevice(
                    id=dp.id, name=dp.name, icon="🍽", active=False,
                    nominal_power_kw=dp.nominal_power_kw,
                    cycle_duration_h=float(s.get("cycle_duration_h", 1.5)),
                    deadline_ts=dl,
                    availability_windows=wins,
                ))
            elif dp.device_type == "DRYER":
                devices.append(DryerDevice(
                    id=dp.id, name=dp.name, icon="💨", active=False,
                    nominal_power_kw=dp.nominal_power_kw,
                    cycle_duration_h=float(s.get("cycle_duration_h", 1.0)),
                    deadline_ts=dl,
                    availability_windows=wins,
                ))

        # Battery is always seeded from profile.battery
        b = profile.battery
        devices.append(BatteryDevice(
            id="5", name="Home Battery", icon="🔋",
            soc=b.initial_soc,
            capacity_kwh=b.capacity_kwh,
            max_charge_kw=b.max_charge_kw,
            max_discharge_kw=b.max_discharge_kw,
            round_trip_efficiency=b.round_trip_efficiency,
            min_soc=b.min_soc,
            max_soc=b.max_soc,
            cost_per_kwh_throughput=b.cost_per_kwh_throughput,
        ))
        return devices

    def get_devices(self) -> list[DeviceInstance]:
        return list(self._devices)

    def get_device(self, device_id: str) -> DeviceInstance | None:
        return next((d for d in self._devices if d.id == device_id), None)

    def get_battery(self) -> BatteryDevice | None:
        return next((d for d in self._devices if isinstance(d, BatteryDevice)), None)

    def apply_battery_action(self, power_kw: float) -> None:
        bat = self.get_battery()
        if bat is None:
            return
        bat.power_kw = max(-bat.max_discharge_kw, min(bat.max_charge_kw, power_kw))

    def apply_action(self, device_id: str, on: bool) -> None:
        dev = self.get_device(device_id)
        if dev is None:
            return
        if isinstance(dev, (WashingMachineDevice, DishwasherDevice, DryerDevice)):
            if dev.cycle_running:
                dev.active = True
            elif on:
                dev.active = True
                dev.cycle_running = True
            else:
                dev.active = False
        else:
            dev.active = on

    def step_all(self, dt_sec: float) -> None:
        for dev in self._devices:
            dev.step(dt_sec)

    def reset_deadlines(self, sim_now_ms: int) -> None:
        for dp in self._profile.devices:
            if dp.deadline_h is None:
                continue
            h = int(dp.deadline_h)
            m = int(round((dp.deadline_h - h) * 60))
            dl = _tomorrow_at(h, m, sim_now_ms=sim_now_ms)
            dev = self.get_device(dp.id)
            if dev is not None and hasattr(dev, "deadline_ts"):
                dev.deadline_ts = dl
        for dev in self._devices:
            if isinstance(dev, (WashingMachineDevice, DishwasherDevice, DryerDevice)):
                dev.cycle_done = False
                dev.cycle_progress_h = 0.0
                dev.cycle_running = False
                dev.active = False

    def to_device_states(self) -> list[DeviceState]:
        return [d.to_device_state() for d in self._devices if not isinstance(d, BatteryDevice)]

    def to_display_dicts(self) -> list[dict]:
        """Returns plain dicts in the format expected by watch_devices.py rendering."""
        result = []
        for d in self._devices:
            if isinstance(d, BatteryDevice):
                # Battery panel is rendered separately from device list
                continue
            base = {
                "id": d.id,
                "name": d.name,
                "icon": d.icon,
                "active": d.active,
                "nominalPowerKw": d.nominal_power_kw,
                "deviceType": d.device_type.value,
                "deadlineTs": d.deadline_ts,
            }
            if isinstance(d, EvDevice):
                base.update({
                    "socFraction": d.soc_fraction,
                    "targetSocFraction": d.target_soc_fraction,
                    "batteryCapacityKwh": d.battery_capacity_kwh,
                })
            elif isinstance(d, HeatPumpDevice):
                base.update({
                    "indoorTempC":  d.indoor_temp_c,
                    "minTempC":     d.min_temp_c,
                    "maxTempC":     d.max_temp_c,
                    "targetTempC":  d.max_temp_c,   # legacy display compat
                    "outdoorTempC": d.outdoor_temp_c,
                    "_copEstimate": d.cop,
                })
            elif isinstance(d, WaterHeaterDevice):
                base.update({
                    "waterTempC": d.water_temp_c,
                    "targetTempC": d.target_temp_c,
                    "capacityLitres": d.capacity_litres,
                })
            elif isinstance(d, (WashingMachineDevice, DishwasherDevice, DryerDevice)):
                base.update({
                    "cycleDurationH": d.cycle_duration_h,
                    "cycleRunning": d.cycle_running,
                    "cycleProgressH": d.cycle_progress_h,
                })
            result.append(base)
        return result

    def battery_display_dict(self) -> dict | None:
        """Returns battery display dict for the dedicated battery panel in watch_devices.py."""
        bat = self.get_battery()
        if bat is None:
            return None
        return {
            "id": bat.id,
            "name": bat.name,
            "icon": bat.icon,
            "active": abs(bat.power_kw) > 0.001,
            "nominalPowerKw": bat.max_charge_kw,
            "deviceType": "BATTERY",
            "socFraction": bat.soc,
            "capacityKwh": bat.capacity_kwh,
            "powerKw": bat.power_kw,
            "minSoc": bat.min_soc,
            "maxSoc": bat.max_soc,
        }

    def update_from_home_state(self, devices: list[Any]) -> None:
        """
        Update registry instances from a list of DeviceState objects (received from client).
        Keeps the registry coherent with what the client reports.
        """
        for ds in devices:
            dev = self.get_device(ds.id)
            if dev is None:
                continue
            dev.active = ds.mode in (DeviceMode.RUNNING, DeviceMode.MANUAL_ON)
            payload = ds.payload or {}
            if isinstance(dev, EvDevice):
                dev.soc_fraction = float(payload.get("soc_fraction", dev.soc_fraction))
                dev.target_soc_fraction = float(payload.get("target_soc_fraction", dev.target_soc_fraction))
                if ds.constraints.deadline_ts:
                    dev.deadline_ts = ds.constraints.deadline_ts
            elif isinstance(dev, HeatPumpDevice):
                dev.indoor_temp_c  = float(payload.get("indoor_temp_c",  dev.indoor_temp_c))
                dev.min_temp_c     = float(payload.get("min_temp_c",     dev.min_temp_c))
                dev.max_temp_c     = float(payload.get("max_temp_c",     dev.max_temp_c))
                dev.outdoor_temp_c = float(payload.get("outdoor_temp_c", dev.outdoor_temp_c))
                if ds.constraints.deadline_ts:
                    dev.deadline_ts = ds.constraints.deadline_ts
            elif isinstance(dev, WaterHeaterDevice):
                dev.water_temp_c = float(payload.get("water_temp_c", dev.water_temp_c))
                dev.target_temp_c = float(payload.get("target_temp_c", dev.target_temp_c))
                if ds.constraints.deadline_ts:
                    dev.deadline_ts = ds.constraints.deadline_ts
            elif isinstance(dev, (WashingMachineDevice, DishwasherDevice, DryerDevice)):
                dev.cycle_running = bool(payload.get("cycle_running", dev.cycle_running))
                dev.cycle_progress_h = float(payload.get("cycle_progress_h", dev.cycle_progress_h))
                if ds.constraints.deadline_ts:
                    dev.deadline_ts = ds.constraints.deadline_ts
