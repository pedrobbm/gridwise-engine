#!/usr/bin/env python3
"""
Device Simulation Monitor
━━━━━━━━━━━━━━━━━━━━━━━━
Accelerated simulation clock + pure display.

Runs a sim clock at SPEED× real time. Every 15 simulated minutes it calls
POST /tick with the current HomeState and displays what the server returns.
All physics and optimization live in the server; this script is display-only.

Run from gridwise-engine/:
    .venv/bin/python watch_devices.py           # 60× speed (full day ~24 min)
    .venv/bin/python watch_devices.py --speed 120
    .venv/bin/python watch_devices.py --speed 1     # real-time
"""

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
import datetime
from zoneinfo import ZoneInfo

import httpx
from rich.console import Console
from rich.live import Live
from rich.table import Table
from rich.panel import Panel
from rich.columns import Columns
from rich.text import Text
from rich import box
from rich.layout import Layout
from rich.console import Group

# ── device registry & house (server-side singletons) ─────────────────────────
from gridwise_engine.devices.device_registry import DeviceRegistry
from gridwise_engine.house.house import House
from gridwise_engine.grid.baseline import compute_day_baseline

# ── CLI args ──────────────────────────────────────────────────────────────────

parser = argparse.ArgumentParser(description="Gridwise device simulation monitor")
parser.add_argument("--speed", type=float, default=60.0,
                    help="Simulation speed multiplier (default 60 = 1 real s = 1 sim min)")
args = parser.parse_args()

SPEED: float = max(0.1, args.speed)

ENGINE         = "http://localhost:8000"
SIM_STEP_SEC   = 1          # real seconds between each physics tick
TICK_SIM_SEC   = 15 * 60    # simulated seconds between optimizer ticks
TZ_PT          = ZoneInfo("Europe/Lisbon")

# ── Debug logging — tail -f /tmp/gridwise_debug.log in a second terminal ──────
DEBUG_LOG = "/tmp/gridwise_debug.log"
_debug_fh = open(DEBUG_LOG, "a", buffering=1)

def _dbg(*args):
    print(*args, file=_debug_fh)

console = Console()

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PYTHON     = os.path.join(SCRIPT_DIR, ".venv", "bin", "python")


# ─────────────────────────────────────────────────────────────────────────────
# Server polling
# ─────────────────────────────────────────────────────────────────────────────

def fetch_prices(sim_now_ms: int) -> list[dict]:
    try:
        r = httpx.get(f"{ENGINE}/prices/", params={"t": sim_now_ms}, timeout=6)
        if r.status_code == 200:
            return r.json().get("slots", [])
    except Exception:
        pass
    return []


def fetch_tick(sim_now_ms: int) -> dict | None:
    """Build HomeState from server-side House singleton and POST to /tick."""
    try:
        state = House.get().build_home_state(sim_now_ms)
        r = httpx.post(f"{ENGINE}/tick/", json=state.model_dump(), timeout=15)
        if r.status_code == 200:
            return r.json()
    except Exception:
        pass
    return None


# ─────────────────────────────────────────────────────────────────────────────
# Rendering helpers
# ─────────────────────────────────────────────────────────────────────────────

DEVICE_COLORS = {
    "EV_CHARGER":      "bright_blue",
    "WATER_HEATER":    "bright_magenta",
    "HEAT_PUMP":       "bright_yellow",
    "WASHING_MACHINE": "bright_green",
    "DISHWASHER":      "cyan",
    "DRYER":           "bright_cyan",
    "BATTERY":         "yellow",
    "GENERIC":         "bright_white",
}


def spawn_day_report(
    date_label: str,
    day_ticks: list[dict],
    day_prices: list[dict],
    day_cost_eur: float,
    day_saving_eur: float,
    day_baseline_eur: float,
) -> None:
    """Write report data to a temp file and open day_report.py in a new Terminal window."""
    registry = DeviceRegistry.get()
    data = {
        "date_label":       date_label,
        "day_ticks":        day_ticks,
        "day_prices":       day_prices,
        "day_cost_eur":     day_cost_eur,
        "day_saving_eur":   day_saving_eur,
        "day_baseline_eur": day_baseline_eur,
        "devices":          registry.to_display_dicts(),
    }
    tmp = tempfile.NamedTemporaryFile(
        mode="w", suffix=".json", prefix="gridwise_day_", delete=False
    )
    json.dump(data, tmp)
    tmp.close()

    report_script = os.path.join(SCRIPT_DIR, "day_report.py")
    apple_script = (
        f'tell application "Terminal" to do script '
        f'"{PYTHON} {report_script} {tmp.name}"'
    )
    subprocess.Popen(["osascript", "-e", apple_script])


def bar(value: float, max_val: float, width: int = 18, color: str = "green") -> Text:
    if max_val <= 0:
        filled = 0
    else:
        filled = max(0, min(width, int(round(value / max_val * width))))
    t = Text()
    t.append("█" * filled, style=color)
    t.append("░" * (width - filled), style="dim")
    return t


def _fmt_ts(ms: int) -> str:
    return datetime.datetime.fromtimestamp(ms / 1000, tz=TZ_PT).strftime("%H:%M")


def _energy_source(device_kw: float, solar_kw: float, battery_power_kw: float, solar_consumed_so_far: float) -> str:
    """
    Determine which energy source is powering this device right now.
    Solar fills devices first (cheapest), then battery discharge, then grid.
    Returns 'solar', 'battery', or 'grid'.
    """
    if device_kw <= 0:
        return "grid"
    remaining_solar = max(0.0, solar_kw - solar_consumed_so_far)
    if remaining_solar >= device_kw - 0.001:
        return "solar"
    if battery_power_kw < -0.001:  # battery is discharging
        remaining_battery = abs(battery_power_kw) - max(0.0, solar_consumed_so_far - solar_kw)
        if remaining_battery >= device_kw - 0.001:
            return "battery"
    return "grid"


def device_panel(d: dict, tick: dict | None, sim_now_ms: int,
                 solar_kw: float = 0.0, battery_power_kw: float = 0.0,
                 solar_consumed_kw: float = 0.0) -> Panel:
    t     = d["deviceType"]
    icon  = d.get("icon", "•")
    color = DEVICE_COLORS.get(t, "white")
    kw    = d.get("nominalPowerKw", 0.0) if d.get("active") else 0.0

    explanation = ""
    if tick:
        explanation = tick.get("explanations", {}).get(d["id"], "")

    windows: list[tuple[int, int]] = []
    if tick:
        win_start = win_end = None
        for slot in tick.get("schedule", []):
            for act in slot.get("device_actions", []):
                if act["device_id"] == d["id"]:
                    if act["on"]:
                        if win_start is None:
                            win_start = slot["slot_start_ts"]
                        win_end = slot["slot_end_ts"]
                    else:
                        if win_start is not None:
                            windows.append((win_start, win_end))
                            win_start = win_end = None
        if win_start is not None:
            windows.append((win_start, win_end))

    lines = Text()

    if d["active"]:
        src = _energy_source(kw, solar_kw, battery_power_kw, solar_consumed_kw)
        lines.append("● ", style=f"bold {color}")
        lines.append("RUNNING", style=f"bold {color}")
        lines.append(f"  {kw:.2f} kW  ", style="bold white")
        if src == "solar":
            lines.append("☀ solar", style="bold yellow")
        elif src == "battery":
            lines.append("🔋 battery", style="bold cyan")
        else:
            lines.append("⚡ grid", style="dim")
        lines.append("\n")
    else:
        lines.append("○ IDLE  0.00 kW\n", style="dim")

    if t == "EV_CHARGER":
        soc = d["socFraction"] * 100
        tgt = d["targetSocFraction"] * 100
        lines.append("  SoC    ")
        lines.append_text(bar(soc, 100, 18, color))
        lines.append(f"  {soc:.1f}% → {tgt:.0f}%\n")
        dl = _fmt_ts(d["deadlineTs"])
        lines.append(f"  Deadline {dl}", style="dim")
        if d["active"] and d["socFraction"] < d["targetSocFraction"]:
            rem = d["batteryCapacityKwh"] * (d["targetSocFraction"] - d["socFraction"])
            eta_ms = sim_now_ms + int(rem / max(0.01, kw) * 3_600_000)
            eta_str = datetime.datetime.fromtimestamp(eta_ms / 1000, tz=TZ_PT).strftime("%H:%M")
            lines.append(f"  ETA {eta_str} ({rem:.1f} kWh)", style="cyan")
        lines.append("\n")

    elif t == "WATER_HEATER":
        temp   = d["waterTempC"]
        target = d["targetTempC"]
        safety = temp < 60.0
        bcolor = "red" if safety else color
        lines.append("  Temp   ")
        lines.append_text(bar(temp - 20, target - 20, 18, bcolor))
        lines.append(f"  {temp:.1f}°C → {target:.0f}°C\n")
        if safety:
            lines.append("  ⚠  BELOW LEGIONELLA MIN (60°C) — safety override!\n", style="bold red")
        dl = _fmt_ts(d["deadlineTs"])
        lines.append(f"  Deadline {dl}\n", style="dim")

    elif t == "HEAT_PUMP":
        indoor  = d["indoorTempC"]
        min_t   = d.get("minTempC", 20.5)
        max_t   = d.get("maxTempC", 23.0)
        outdoor = d["outdoorTempC"]
        c       = d.get("_copEstimate", 3.5)
        # bar spans [outdoor, max_t], with markers at min_t and max_t
        bar_color = "red" if indoor < min_t else ("bright_green" if indoor >= max_t - 0.3 else color)
        lines.append("  Indoor ")
        lines.append_text(bar(indoor - outdoor, max_t - outdoor + 1, 18, bar_color))
        band_str = f"[{min_t:.1f}–{max_t:.0f}°C]"
        status = "⚠ BELOW FLOOR" if indoor < min_t else ("▲ AT CEILING" if indoor >= max_t - 0.1 else "")
        lines.append(f"  {indoor:.1f}°C  {band_str}")
        if status:
            lines.append(f"  {status}", style="bold red" if indoor < min_t else "dim green")
        lines.append("\n")
        lines.append(f"  COP {c:.2f}  ({kw:.2f} kW → {kw * c:.2f} kW heat)\n", style="cyan")
        dl = _fmt_ts(d["deadlineTs"])
        lines.append(f"  Outdoor {outdoor:.0f}°C  Deadline {dl}\n", style="dim")

    elif t in ("WASHING_MACHINE", "DISHWASHER", "DRYER"):
        prog = d["cycleProgressH"]
        dur  = d["cycleDurationH"]
        pct  = prog / dur * 100 if dur > 0 else 0
        lines.append("  Cycle  ")
        lines.append_text(bar(prog, dur, 18, color))
        lines.append(f"  {pct:.0f}%  ({prog:.2f}/{dur:.1f}h)\n")
        if not d["active"]:
            lines.append(f"  {dur:.1f}h cycle · idle\n", style="dim")

    elif t == "BATTERY":
        soc = d["socFraction"] * 100
        cap = d.get("capacityKwh", 10.0)
        kwh = d["socFraction"] * cap
        power_kw = d.get("powerKw", 0.0)

        # SoC bar
        lines.append("  SoC    ")
        lines.append_text(bar(soc, 100, 18, color))
        lines.append(f"  {soc:.1f}%  {kwh:.1f}/{cap:.0f} kWh\n")

        # Solar routing breakdown for this slot
        house = House.get()
        state = house.build_home_state(sim_now_ms)
        solar_kw   = state.solar.current_production_kw
        baseload_kw = state.baseload_kw

        # What devices are consuming right now
        device_kw = sum(
            s.current_power_kw for s in state.devices
        )
        total_load_kw = device_kw + baseload_kw
        net_kw = solar_kw - total_load_kw   # + surplus, - deficit

        lines.append(f"  Solar  [bold yellow]{solar_kw:.2f} kW[/] produced\n")

        if solar_kw > 0.01:
            # How much solar covers devices vs baseload vs battery vs grid sell
            to_load = min(solar_kw, total_load_kw)
            remaining = solar_kw - to_load
            to_battery = max(0.0, power_kw) if power_kw > 0 else 0.0
            to_grid = max(0.0, remaining - to_battery)
            lines.append(f"  ├─ Devices   {to_load:.2f} kW  (load {total_load_kw:.2f} kW)\n", style="dim")
            if to_battery > 0.01:
                lines.append(f"  ├─ Battery   +{to_battery:.2f} kW charging\n", style="bright_green")
            if to_grid > 0.01:
                lines.append(f"  └─ Grid sell {to_grid:.2f} kW → export\n", style="bright_cyan")
            if to_battery < 0.01 and to_grid < 0.01 and remaining > 0.01:
                lines.append(f"  └─ Surplus   {remaining:.2f} kW (hold)\n", style="dim")
        else:
            lines.append(f"  No solar production\n", style="dim")

        # Battery charge/discharge status
        if abs(power_kw) > 0.01:
            if power_kw > 0:
                lines.append(f"  Battery  [bold green]+{power_kw:.2f} kW charging from solar[/]\n")
            else:
                # Discharging: show which devices it's covering
                lines.append(f"  Battery  [bold yellow]{power_kw:.2f} kW discharging → covering load[/]\n")
                grid_import = max(0.0, total_load_kw - solar_kw - abs(power_kw))
                if grid_import > 0.01:
                    lines.append(f"  Grid still imports {grid_import:.2f} kW\n", style="dim")
                else:
                    lines.append(f"  Grid import avoided ✓\n", style="dim")
        else:
            if net_kw < -0.01:
                grid_import = abs(net_kw)
                lines.append(f"  Battery  [dim]hold — grid imports {grid_import:.2f} kW[/]\n")
            else:
                lines.append(f"  Battery  [dim]hold[/]\n")

    else:
        lines.append(f"  {kw:.2f} kW\n")

    if windows:
        lines.append("  Sched  ", style="dim")
        for i, (ws, we) in enumerate(windows[:3]):
            lines.append(f"{_fmt_ts(ws)}–{_fmt_ts(we)}", style=f"bold {color}")
            if i < len(windows) - 1:
                lines.append("  ")
        lines.append("\n")
    elif tick and t != "BATTERY":
        lines.append("  Sched  no action needed\n", style="dim")

    if explanation:
        truncated = (explanation[:76] + "…") if len(explanation) > 76 else explanation
        lines.append(f"  Reason ", style="dim")
        lines.append(truncated + "\n", style="italic dim")

    title = Text()
    title.append(f" {icon} {d['name']} ", style=f"bold {color}")
    return Panel(lines, title=title, border_style=color if d["active"] else "dim", padding=(0, 1))


def server_steps_panel(tick: dict | None, devices: list[dict], prices: list[dict], sim_now_ms: int) -> Panel:
    content = Text()

    if not tick:
        content.append("Waiting for first optimizer response…\n", style="dim")
        content.append("Make sure the server is running: ./start_server.sh\n", style="dim")
        return Panel(content, title=" [bold white]SERVER — STEP BY STEP[/] ", border_style="bright_cyan", padding=(0, 1))

    schedule = tick.get("schedule", [])
    explanations = tick.get("explanations", {})
    non_battery = [d for d in devices if d["deviceType"] != "BATTERY"]

    # ── Step 1 ────────────────────────────────────────────────────────────────
    content.append("STEP 1 ", style="bold bright_cyan")
    content.append("HomeState received\n", style="bright_cyan")
    house = House.get()
    state = house.build_home_state(sim_now_ms)
    total_kw = state.total_consumption_kw
    buy = state.grid.current.buy_price
    content.append(
        f"  {len(non_battery)} devices  |  {total_kw:.2f} kW total load  |  "
        f"{len(prices)} price slots  |  current buy €{buy:.4f}/kWh\n",
        style="dim"
    )

    # ── Step 2 ────────────────────────────────────────────────────────────────
    content.append("\nSTEP 2 ", style="bold bright_yellow")
    content.append("Per-device scheduling\n", style="bright_yellow")

    for d in non_battery:
        did   = d["id"]
        dtype = d["deviceType"]
        exp   = explanations.get(did, "")
        color = DEVICE_COLORS.get(dtype, "white")

        on_slots = [
            slot for slot in schedule
            for act in slot.get("device_actions", [])
            if act["device_id"] == did and act["on"]
        ]
        n_on = len(on_slots)
        slot_h = 15 / 60
        energy_kwh = n_on * d["nominalPowerKw"] * slot_h

        content.append(f"  {d.get('icon', '•')} ", style=color)
        content.append(f"{d['name']}", style=f"bold {color}")
        content.append(f" [{dtype}]\n", style="dim")

        if dtype == "EV_CHARGER":
            soc = d["socFraction"]; tgt = d["targetSocFraction"]
            need_kwh = d["batteryCapacityKwh"] * max(0.0, tgt - soc)
            hrs = max(0.0, (d["deadlineTs"] - sim_now_ms) / 3_600_000)
            content.append(f"    need {need_kwh:.1f} kWh  ({soc*100:.0f}% → {tgt*100:.0f}%)  {hrs:.1f}h to deadline\n", style="dim")
        elif dtype == "WATER_HEATER":
            temp = d["waterTempC"]; tgt = d["targetTempC"]
            need_kwh = d["capacityLitres"] * 1.16 * max(0.0, tgt - temp) / 1000
            if temp < 60.0:
                content.append(f"    {temp:.1f}°C < 60°C → SAFETY OVERRIDE: run immediately\n", style="bold red")
            else:
                content.append(f"    need {need_kwh:.2f} kWh  ({temp:.1f}°C → {tgt:.0f}°C)\n", style="dim")
        elif dtype == "HEAT_PUMP":
            indoor  = d["indoorTempC"]
            min_t   = d.get("minTempC", 20.5)
            max_t   = d.get("maxTempC", 23.0)
            outdoor = d["outdoorTempC"]
            c = d.get("_copEstimate", 3.5)
            need_kwh = 8.0 * max(0.0, max_t - indoor) / c if c > 0 else 0.0
            status = " ⚠ BELOW FLOOR — force run" if indoor < min_t else ""
            content.append(
                f"    {indoor:.1f}°C in [{min_t:.1f}–{max_t:.0f}°C]  "
                f"need {need_kwh:.2f} kWh to ceiling  COP {c:.2f}{status}\n",
                style="bold red" if indoor < min_t else "dim"
            )
        elif dtype == "WASHING_MACHINE":
            need_kwh = d["nominalPowerKw"] * d["cycleDurationH"]
            content.append(f"    need {need_kwh:.1f} kWh  ({d['cycleDurationH']:.1f}h cycle)\n", style="dim")

        if n_on == 0:
            content.append("    → no action needed\n", style="dim")
        else:
            def _slot_price(slot: dict) -> float:
                ts = slot.get("slot_start_ts", 0)
                best = min(prices, key=lambda p: abs(p["start_ts"] - ts)) if prices else None
                return best["buy_price"] if best else 0.0

            windows_str: list[str] = []
            win_start = win_end = None
            for slot in schedule:
                for act in slot.get("device_actions", []):
                    if act["device_id"] == did:
                        if act["on"]:
                            if win_start is None: win_start = slot["slot_start_ts"]
                            win_end = slot["slot_end_ts"]
                        elif win_start is not None:
                            windows_str.append(f"{_fmt_ts(win_start)}–{_fmt_ts(win_end)}")
                            win_start = win_end = None
            if win_start is not None:
                windows_str.append(f"{_fmt_ts(win_start)}–{_fmt_ts(win_end)}")

            cheapest = min(on_slots, key=_slot_price) if on_slots else None
            dearest  = max(on_slots, key=_slot_price) if on_slots else None
            content.append(f"    → {n_on} slots  {energy_kwh:.2f} kWh  ", style="dim")
            content.append("  ".join(windows_str[:4]), style=f"bold {color}")
            content.append("\n")
            if cheapest:
                content.append(
                    f"       cheapest €{_slot_price(cheapest):.4f}  dearest €{_slot_price(dearest):.4f}\n",
                    style="dim"
                )

        if exp:
            short = (exp[:90] + "…") if len(exp) > 90 else exp
            content.append(f"    reason: ", style="dim")
            content.append(short + "\n", style="italic dim")

    # ── Step 3: Solar + battery routing ──────────────────────────────────────
    content.append("\nSTEP 3 ", style="bold bright_yellow")
    content.append("Solar & battery routing\n", style="bright_yellow")

    state = house.build_home_state(sim_now_ms)
    solar_kw    = state.solar.current_production_kw
    baseload_kw = state.baseload_kw
    device_kw   = sum(s.current_power_kw for s in state.devices)
    total_load  = device_kw + baseload_kw
    bat_state   = state.battery
    bat_power   = bat_state.power_kw if bat_state else 0.0

    content.append(f"  Solar {solar_kw:.2f} kW  |  Load {total_load:.2f} kW  |  Net {solar_kw - total_load:+.2f} kW\n", style="dim")

    if solar_kw > 0.01:
        to_load    = min(solar_kw, total_load)
        surplus    = max(0.0, solar_kw - total_load)
        to_battery = bat_power if bat_power > 0 else 0.0
        to_grid    = max(0.0, surplus - to_battery)

        content.append(f"  Solar → ", style="dim")
        content.append(f"devices {to_load:.2f} kW", style="bright_white")
        if to_battery > 0.01:
            content.append(f"  +  battery +{to_battery:.2f} kW", style="bright_green")
        if to_grid > 0.01:
            content.append(f"  +  grid export {to_grid:.2f} kW", style="bright_cyan")
        content.append("\n")

        if total_load > solar_kw:
            shortfall = total_load - solar_kw
            if bat_power < -0.01:
                covered_by_bat = min(abs(bat_power), shortfall)
                grid_import    = max(0.0, shortfall - covered_by_bat)
                content.append(f"  Shortfall {shortfall:.2f} kW → battery {covered_by_bat:.2f} kW", style="bright_yellow")
                if grid_import > 0.01:
                    content.append(f"  +  grid {grid_import:.2f} kW", style="dim")
                content.append("\n")
            else:
                content.append(f"  Shortfall {shortfall:.2f} kW → grid import\n", style="dim")
    else:
        content.append("  No solar production — all load from grid", style="dim")
        if bat_power < -0.01:
            content.append(f" + battery {bat_power:.2f} kW", style="bright_yellow")
        content.append("\n")

    bat_exp = tick.get("explanations", {}).get("battery", "")
    if bat_exp:
        short = (bat_exp[:100] + "…") if len(bat_exp) > 100 else bat_exp
        content.append(f"  Optimizer: ", style="dim")
        content.append(short + "\n", style="italic dim")

    # ── Step 4: Safety overrides ──────────────────────────────────────────────
    wh = next((d for d in non_battery if d["deviceType"] == "WATER_HEATER"), None)
    if wh and wh["waterTempC"] < 60.0:
        content.append("\nSTEP 4 ", style="bold red")
        content.append("Safety override fired\n", style="red")
        content.append(
            f"  Water heater at {wh['waterTempC']:.1f}°C < 60°C legionella minimum\n"
            "  → Overriding price optimization: scheduled immediately\n",
            style="red"
        )
    else:
        content.append("\nSTEP 4 ", style="bold dim")
        content.append("No safety overrides\n", style="dim")

    # ── Step 5 ────────────────────────────────────────────────────────────────
    saving    = tick.get("total_predicted_saving_eur", 0.0)
    conf      = tick.get("confidence", 0.0) * 100
    total_cost = tick.get("total_predicted_cost_eur", 0.0)
    primary   = tick.get("primary_explanation", "")

    content.append("\nSTEP 5 ", style="bold bright_green")
    content.append("Plan complete\n", style="bright_green")
    content.append(
        f"  Predicted saving: €{saving:.4f}  |  "
        f"Predicted cost: €{total_cost:.4f}  |  "
        f"Confidence: {conf:.0f}%\n",
        style="dim"
    )
    if primary:
        short = (primary[:110] + "…") if len(primary) > 110 else primary
        content.append(f"  ↳ {short}\n", style="italic dim")

    return Panel(
        content,
        title=" [bold white]SERVER — STEP BY STEP[/] ",
        border_style="bright_cyan",
        padding=(0, 1),
    )


def _price_bar_chart(day_prices: list[dict]) -> Text:
    if not day_prices:
        return Text("no price data", style="dim")
    hourly: list[float] = []
    seen_hours: set[int] = set()
    for s in sorted(day_prices, key=lambda x: x["start_ts"]):
        h = datetime.datetime.fromtimestamp(s["start_ts"] / 1000, tz=TZ_PT).hour
        if h not in seen_hours:
            seen_hours.add(h)
            hourly.append(s["buy_price"])
        if len(hourly) == 24:
            break
    while len(hourly) < 24:
        hourly.append(hourly[-1] if hourly else 0.10)

    lo, hi = min(hourly), max(hourly)
    span = hi - lo or 0.001
    BAR_H = 8
    cols: list[list[str]] = []
    for p in hourly:
        filled = round((p - lo) / span * BAR_H)
        col = []
        for row in range(BAR_H, 0, -1):
            col.append("█" if filled >= row else " ")
        cols.append(col)

    t = Text()
    t.append(f"  €{hi:.4f} ┐\n", style="dim")
    for row in range(BAR_H):
        t.append("         │")
        for col in cols:
            frac = (BAR_H - row) / BAR_H
            price_at = lo + frac * span
            if col[row] == "█":
                color = "red" if price_at > lo + 0.7 * span else ("yellow" if price_at > lo + 0.35 * span else "green")
                t.append("█", style=color)
            else:
                t.append(" ")
        t.append("\n")
    t.append(f"  €{lo:.4f} └" + "─" * 24 + "\n", style="dim")
    t.append("           " + "".join(str(h % 10) for h in range(24)) + "\n", style="dim")
    t.append("           00              12              23\n", style="dim")
    return t


def render(devices: list[dict], tick: dict | None, prices: list[dict],
           server_ok: bool, elapsed_real: float, sim_now_ms: int,
           sim_day: int, day_cost_eur: float, day_saving_eur: float,
           day_baseline_eur: float, day_grid_sell_eur: float,
           month_baseline_eur: float, month_managed_eur: float,
           month_grid_sell_eur: float,
           tick_slot_cost_eur: float, tick_slot_saving_eur: float) -> Layout:
    sim_dt   = datetime.datetime.fromtimestamp(sim_now_ms / 1000, tz=TZ_PT)
    sim_str  = sim_dt.strftime("%Y-%m-%d %H:%M:%S")
    real_str = datetime.datetime.now().strftime("%H:%M:%S")
    badge    = "[bold green]● ENGINE ONLINE[/]" if server_ok else "[bold red]○ ENGINE OFFLINE[/]"
    next_tick_sim_sec = max(0, TICK_SIM_SEC - elapsed_real * SPEED)

    house     = House.get()
    state     = house.build_home_state(sim_now_ms)
    total_kw  = state.total_consumption_kw
    solar_now = state.solar.current_production_kw
    bat_power = state.battery.power_kw if state.battery else 0.0
    buy_price = state.grid.current.buy_price

    # Compute energy source for each non-battery device in order
    solar_consumed = 0.0
    device_solar_kw: dict[str, float] = {}
    for d in devices:
        if d["deviceType"] == "BATTERY":
            continue
        dkw = d.get("nominalPowerKw", 0.0) if d.get("active") else 0.0
        src = _energy_source(dkw, solar_now, bat_power, solar_consumed)
        device_solar_kw[d["id"]] = solar_consumed
        if src == "solar":
            solar_consumed += dkw

    layout = Layout()
    layout.split_column(
        Layout(name="header", size=5),
        Layout(name="body"),
        Layout(name="footer", size=3),
    )

    scheduling_saving = max(0.0, day_baseline_eur - day_cost_eur)
    net_day_saving = scheduling_saving + day_grid_sell_eur
    month_scheduling_saving = max(0.0, month_baseline_eur - month_managed_eur)
    net_month_saving = month_scheduling_saving + month_grid_sell_eur

    layout["header"].update(Panel(
        f"[bold white]GRIDWISE DEVICE SIMULATION[/]  "
        f"Sim [bold cyan]{sim_str}[/]  (real {real_str})  "
        f"[dim]{SPEED:.0f}×[/]  {badge}\n"
        f"Load [bold cyan]{total_kw:.2f} kW[/]  |  "
        f"Solar [bold yellow]{solar_now:.2f} kW[/]  |  "
        f"Battery [bold cyan]{bat_power:+.2f} kW[/]  |  "
        f"Buy [bold white]€{buy_price:.4f}/kWh[/]  |  "
        f"Next tick [dim]~{next_tick_sim_sec/60:.1f} sim-min[/]\n"
        f"Day {sim_day}  "
        f"Baseline [dim]€{day_baseline_eur:.3f}[/]  "
        f"Managed [bold red]€{day_cost_eur:.3f}[/]  "
        f"Saved [bold green]€{scheduling_saving:.3f}[/]  "
        f"Grid sell [bold yellow]+€{day_grid_sell_eur:.3f}[/]  "
        f"Net [bold bright_green]€{net_day_saving:.3f}[/]  |  "
        f"Month  Baseline [dim]€{month_baseline_eur:.2f}[/]  "
        f"Managed [red]€{month_managed_eur:.2f}[/]  "
        f"Saved [green]€{month_scheduling_saving:.2f}[/]  "
        f"Grid sell [yellow]+€{month_grid_sell_eur:.2f}[/]  "
        f"Net [bright_green]€{net_month_saving:.2f}[/]",
        border_style="bright_black", padding=(0, 1)
    ))

    panels = []
    solar_consumed = 0.0
    for d in devices:
        if d["deviceType"] == "BATTERY":
            panels.append(device_panel(d, tick, sim_now_ms, solar_now, bat_power, solar_consumed))
            continue
        dkw = d.get("nominalPowerKw", 0.0) if d.get("active") else 0.0
        panels.append(device_panel(d, tick, sim_now_ms, solar_now, bat_power, solar_consumed))
        src = _energy_source(dkw, solar_now, bat_power, solar_consumed)
        if src == "solar":
            solar_consumed += dkw

    if len(panels) % 2 != 0:
        panels.append(Panel("", border_style="dim"))

    # Build stable 2-column grid using a Table — prevents panels from jumping
    from rich.table import Table as _Table
    grid = _Table.grid(expand=True, padding=0)
    grid.add_column(ratio=1)
    grid.add_column(ratio=1)
    for i in range(0, len(panels), 2):
        grid.add_row(panels[i], panels[i + 1])

    layout["body"].split_row(
        Layout(name="devices", ratio=3),
        Layout(name="steps",   ratio=2),
    )
    layout["body"]["devices"].update(grid)
    layout["body"]["steps"].update(server_steps_panel(tick, devices, prices, sim_now_ms))

    if tick:
        conf   = tick.get("confidence", 0)
        footer = (
            f"[bold]Optimizer:[/] "
            f"This slot cost [bold red]€{tick_slot_cost_eur:.4f}[/]  "
            f"Saving [bold green]€{tick_slot_saving_eur:.4f}[/]  |  "
            f"Confidence [bold cyan]{conf*100:.0f}%[/]  |  "
            f"[dim]{tick.get('primary_explanation', '')[:100]}[/]"
        )
    else:
        footer = "[dim]Waiting for optimizer — make sure ./start_server.sh is running[/]"
    layout["footer"].update(Panel(footer, border_style="bright_black", padding=(0, 1)))

    return layout


# ─────────────────────────────────────────────────────────────────────────────
# Main loop
# ─────────────────────────────────────────────────────────────────────────────

def main():
    from gridwise_engine.config.house_profile import HouseProfile
    _profile = HouseProfile.default()
    DeviceRegistry.initialize(_profile)
    House.initialize(_profile)

    registry = DeviceRegistry.get()
    house    = House.get()

    sim_clock_ms: int      = int(time.time() * 1000)
    real_last_tick: float  = time.time() - (TICK_SIM_SEC / SPEED)  # trigger immediately
    real_last_price: float = time.time() - 999                      # trigger immediately

    prices:      list[dict]  = []
    tick_result: dict | None = None
    server_ok:   bool        = False

    sim_day:        int   = 1
    last_sim_day:   int   = datetime.datetime.fromtimestamp(sim_clock_ms / 1000, tz=TZ_PT).day
    last_sim_month: int   = datetime.datetime.fromtimestamp(sim_clock_ms / 1000, tz=TZ_PT).month
    ev_plugged_in_today: bool = False
    day_cost_eur:          float = 0.0
    day_saving_eur:        float = 0.0
    day_baseline_eur:      float = 0.0
    day_grid_sell_eur:     float = 0.0
    month_baseline_eur:    float = 0.0
    month_managed_eur:     float = 0.0
    month_grid_sell_eur:   float = 0.0
    tick_slot_cost_eur:   float = 0.0
    tick_slot_saving_eur: float = 0.0
    day_ticks:  list[dict] = []
    day_prices: list[dict] = []

    with Live(console=console, refresh_per_second=4, screen=True) as live:
        while True:
            real_now = time.time()

            # Advance simulated clock
            sim_clock_ms += int(SIM_STEP_SEC * SPEED * 1000)
            sim_dt_now = datetime.datetime.fromtimestamp(sim_clock_ms / 1000, tz=TZ_PT)

            # Day / month transitions
            if sim_dt_now.day != last_sim_day:
                closing_date = (sim_dt_now - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
                spawn_day_report(
                    closing_date, day_ticks, day_prices,
                    day_cost_eur, day_saving_eur, day_baseline_eur,
                )
                house.roll_day()

                last_sim_day = sim_dt_now.day
                sim_day += 1
                month_baseline_eur    += day_baseline_eur
                month_managed_eur     += day_cost_eur
                month_grid_sell_eur   += day_grid_sell_eur
                day_cost_eur          = 0.0
                day_saving_eur        = 0.0
                day_baseline_eur      = 0.0
                day_grid_sell_eur     = 0.0
                day_ticks             = []
                day_prices            = []
                ev_plugged_in_today = False
                registry.reset_deadlines(sim_clock_ms)

            if sim_dt_now.month != last_sim_month:
                last_sim_month           = sim_dt_now.month
                month_baseline_eur       = 0.0
                month_managed_eur        = 0.0
                month_solar_saved_eur    = 0.0
                month_battery_saved_eur  = 0.0
                house.roll_month()

            # EV plug-in at 18:00 each simulated day — owner comes home, connects car
            if sim_dt_now.hour >= 18 and not ev_plugged_in_today:
                ev = next((d for d in registry._devices if hasattr(d, "soc_fraction")), None)
                if ev is not None:
                    import random as _rng
                    # Realistic depleted SoC after a day of driving: 20–50%
                    ev.soc_fraction = round(_rng.uniform(0.20, 0.50), 2)
                    ev.target_soc_fraction = 0.80
                    ev.active = False
                    # Deadline: next morning at 07:00 sim time
                    next_morning = (sim_dt_now + datetime.timedelta(days=1)).replace(
                        hour=7, minute=0, second=0, microsecond=0
                    )
                    ev.deadline_ts = int(next_morning.timestamp() * 1000)
                ev_plugged_in_today = True

            # Refresh prices every 60 real seconds
            if real_now - real_last_price >= 60:
                prices = fetch_prices(sim_clock_ms)
                real_last_price = real_now
                if prices:
                    today_date = sim_dt_now.date()
                    new_day_prices: list[dict] = []
                    for s in prices:
                        slot_date = datetime.datetime.fromtimestamp(s["start_ts"] / 1000, tz=TZ_PT).date()
                        if slot_date == today_date:
                            if not any(p["start_ts"] == s["start_ts"] for p in day_prices):
                                day_prices.append(s)
                                new_day_prices.append(s)
                    # Recompute baseline whenever today's price slots grow
                    if day_prices and day_baseline_eur == 0.0:
                        # Compute midnight of today as the day start
                        today_midnight = datetime.datetime.combine(
                            today_date, datetime.time.min, tzinfo=TZ_PT
                        )
                        day_baseline_eur = compute_day_baseline(
                            day_prices=[
                                {"start_ts": s["start_ts"], "end_ts": s["end_ts"],
                                 "buy_price": s["buy_price"], "sell_price": s["sell_price"]}
                                for s in day_prices
                            ],
                            sim_day_start_ms=int(today_midnight.timestamp() * 1000),
                        )["total_eur"]

            # Optimizer tick every TICK_SIM_SEC of simulated time
            elapsed_real = real_now - real_last_tick
            if elapsed_real * SPEED >= TICK_SIM_SEC:
                tick_result = fetch_tick(sim_clock_ms)
                server_ok   = tick_result is not None
                if tick_result:
                    day_ticks.append(tick_result)
                    slot_cost   = tick_result.get("current_slot_cost_eur", 0.0)
                    slot_saving = tick_result.get("current_slot_saving_eur", 0.0)
                    day_cost_eur      += slot_cost
                    day_saving_eur    += slot_saving
                    day_grid_sell_eur += tick_result.get("grid_sell_eur", 0.0)
                    tick_slot_cost_eur   = slot_cost
                    tick_slot_saving_eur = slot_saving

                    # Apply device actions from current-slot decision
                    current_slot = next(
                        (s for s in tick_result.get("schedule", [])
                         if s["slot_start_ts"] <= sim_clock_ms < s["slot_end_ts"]),
                        None,
                    )
                    if current_slot:
                        for act in current_slot.get("device_actions", []):
                            registry.apply_action(act["device_id"], act["on"])
                        bat_act = current_slot.get("battery_action")
                        if bat_act and isinstance(bat_act, dict):
                            registry.apply_battery_action(bat_act.get("power_kw", 0.0))
                        elif bat_act and hasattr(bat_act, "power_kw"):
                            registry.apply_battery_action(bat_act.power_kw)
                real_last_tick = real_now

                # ── Debug log — view with: tail -f /tmp/gridwise_debug.log ─────
                # Logs the HomeState the CLIENT sent (embedded in tick_result by the server)
                sim_dt = datetime.datetime.fromtimestamp(sim_clock_ms / 1000, tz=TZ_PT)
                _dbg(f"\n{'='*70}")
                _dbg(f"SIM {sim_dt.strftime('%Y-%m-%d %H:%M')}  speed={SPEED}×")
                if tick_result:
                    home_state = tick_result.get("home_state", {})
                    _dbg("--- CLIENT HOME STATE (sent to engine) ---")
                    solar = home_state.get("solar", {})
                    battery = home_state.get("battery", {})
                    grid = home_state.get("grid", {})
                    _dbg(f"  solar.current_production_kw = {solar.get('current_production_kw', 0):.3f}")
                    _dbg(f"  battery.soc = {battery.get('soc', 0):.3f}  power_kw = {battery.get('power_kw', 0):.3f}")
                    buy = grid.get("current", {}).get("buy_price", 0)
                    _dbg(f"  grid.buy_price = {buy:.4f}")
                    _dbg("  devices:")
                    for ds in home_state.get("devices", []):
                        payload = ds.get("payload", {})
                        _dbg(f"    id={ds.get('id')} type={ds.get('type')} mode={ds.get('mode')} "
                             f"power={ds.get('current_power_kw', 0):.2f}kW payload={payload}")
                    _dbg("--- TICK RESULT (current slot) ---")
                    current_slot_dbg = next(
                        (s for s in tick_result.get("schedule", [])
                         if s["slot_start_ts"] <= sim_clock_ms < s["slot_end_ts"]),
                        None,
                    )
                    if current_slot_dbg:
                        _dbg(f"  battery_action = {current_slot_dbg.get('battery_action')}")
                        _dbg(f"  device_actions = {current_slot_dbg.get('device_actions')}")
                    _dbg(f"  explanation = {tick_result.get('primary_explanation', '')[:120]}")
                else:
                    _dbg("  [no tick result yet]")

            # Physics simulation step — advance registry by SPEED × SIM_STEP_SEC sim-seconds
            registry.step_all(SIM_STEP_SEC * SPEED)

            # Build display dict from registry for rendering
            DEVICES = registry.to_display_dicts()
            bat_dict = registry.battery_display_dict()
            if bat_dict:
                DEVICES.append(bat_dict)

            live.update(render(
                DEVICES, tick_result, prices, server_ok,
                time.time() - real_last_tick,
                sim_clock_ms, sim_day, day_cost_eur, day_saving_eur,
                day_baseline_eur, day_grid_sell_eur,
                month_baseline_eur, month_managed_eur, month_grid_sell_eur,
                tick_slot_cost_eur, tick_slot_saving_eur,
            ))
            time.sleep(SIM_STEP_SEC)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        console.print("\n[dim]Stopped.[/]")
