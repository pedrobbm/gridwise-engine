from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field


class AvailabilityWindow(BaseModel):
    from_h: float  # hour 0–23.999; to_h < from_h means crosses midnight
    to_h: float


class BaselineSchedule(BaseModel):
    start_h: float
    duration_h: float
    power_kw: float


class DeviceProfile(BaseModel):
    id: str
    name: str
    device_type: str
    nominal_power_kw: float
    availability_windows: list[AvailabilityWindow] = []
    deadline_h: float | None = None
    specs: dict[str, Any] = {}
    baseline: BaselineSchedule | None = None


class SolarConfig(BaseModel):
    peak_kw: float = 4.0
    rise_h: float = 7.0
    set_h: float = 19.0
    cloud_cover: float = Field(0.20, ge=0.0, le=1.0)
    peak_hour: float = 13.0
    timezone: str = "Europe/Lisbon"


class GridConfig(BaseModel):
    baseload_kw: float = 0.40
    max_import_kw: float = 15.0
    max_export_kw: float = 5.0


class BatteryProfileConfig(BaseModel):
    capacity_kwh: float = 10.0
    max_charge_kw: float = 3.0
    max_discharge_kw: float = 3.0
    round_trip_efficiency: float = Field(0.92, ge=0.0, le=1.0)
    min_soc: float = Field(0.10, ge=0.0, le=1.0)
    max_soc: float = Field(0.95, ge=0.0, le=1.0)
    cost_per_kwh_throughput: float = 0.05
    initial_soc: float = 0.30


class ThermalConfig(BaseModel):
    mass_kwh_per_c: float = 8.0
    tau_hr: float = 6.0


class HouseProfile(BaseModel):
    house_id: str
    solar: SolarConfig = Field(default_factory=SolarConfig)
    grid: GridConfig = Field(default_factory=GridConfig)
    battery: BatteryProfileConfig = Field(default_factory=BatteryProfileConfig)
    thermal: ThermalConfig = Field(default_factory=ThermalConfig)
    devices: list[DeviceProfile] = []

    @classmethod
    def from_yaml(cls, path: str | Path) -> "HouseProfile":
        with open(path) as f:
            data = yaml.safe_load(f)
        return cls.model_validate(data)

    @classmethod
    def default(cls) -> "HouseProfile":
        base = Path(__file__).parent.parent.parent
        return cls.from_yaml(base / "config" / "houses" / "house_default.yaml")
