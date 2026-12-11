#!/usr/bin/env python3
"""
Server Reasoning Monitor — Terminal 2
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

Shows the server's price intelligence and optimizer reasoning in real time:
  - 24h OMIE price chart (terminal sparkline)
  - Current price + peak windows
  - Per-device scheduling decisions and their economic rationale

Run from gridwise-engine/:
    ./run_monitor.sh watch_server.py
"""

import json
import math
import time
import datetime
from typing import Any

import httpx
from rich.console import Console
from rich.live import Live
from rich.table import Table
from rich.panel import Panel
from rich.text import Text
from rich.columns import Columns
from rich import box
from rich.layout import Layout
from rich.rule import Rule

ENGINE = "http://localhost:8000"
POLL_INTERVAL = 30   # prices don't change mid-hour
TICK_INTERVAL = 15   # optimizer re-runs every 15s for demo

console = Console()

# ── Seed devices (same as watch_devices.py) ───────────────────────────────────

def tomorrow_at(hour: int) -> int:
    d = datetime.datetime.now().replace(hour=hour, minute=0, second=0, microsecond=0)
    d += datetime.timedelta(days=1)
    return int(d.timestamp() * 1000)

def today_at(hour: int) -> int:
    d = datetime.datetime.now().replace(hour=hour, minute=0, second=0, microsecond=0)
    if d.timestamp() * 1000 < time.time() * 1000:
        d += datetime.timedelta(days=1)
    return int(d.timestamp() * 1000)

DEVICES = [
    {"id": "1", "name": "Tesla EV", "deviceType": "EV_CHARGER",
     "active": False, "nominalPowerKw": 7.4, "batteryCapacityKwh": 75,
     "socFraction": 0.42, "targetSocFraction": 0.80, "deadlineTs": tomorrow_at(7)},
    {"id": "2", "name": "Daikin Heat Pump", "deviceType": "HEAT_PUMP",
     "active": True, "nominalPowerKw": 1.8,
     "indoorTempC": 19.5, "targetTempC": 21.0, "outdoorTempC": 8.0, "deadlineTs": today_at(8)},
    {"id": "3", "name": "Water Heater", "deviceType": "WATER_HEATER",
     "active": False, "nominalPowerKw": 2.0, "capacityLitres": 150,
     "waterTempC": 58.0, "targetTempC": 65.0, "deadlineTs": today_at(6)},
]

BASELOAD_KW = 0.4

def current_power_kw(d: dict) -> float:
    if not d["active"]: return 0.0
    return d["nominalPowerKw"]

def build_home_state(devices: list[dict], price_slots: list[dict]) -> dict:
    now_ms = int(time.time() * 1000)
    dev_states = []
    for d in devices:
        t = d["deviceType"]
        if t == "EV_CHARGER":
            payload = {"soc_fraction": d["socFraction"], "target_soc_fraction": d["targetSocFraction"],
                       "battery_capacity_kwh": d["batteryCapacityKwh"], "estimated_full_charge_ms": 0}
            min_outcome = d["targetSocFraction"]
        elif t == "WATER_HEATER":
            payload = {"water_temp_c": d["waterTempC"], "target_temp_c": d["targetTempC"],
                       "capacity_litres": d["capacityLitres"]}
            min_outcome = d["targetTempC"]
        elif t == "HEAT_PUMP":
            payload = {"indoor_temp_c": d["indoorTempC"], "target_temp_c": d["targetTempC"],
                       "outdoor_temp_c": d["outdoorTempC"], "cop_estimate": 3.5}
            min_outcome = d["targetTempC"]
        else:
            payload = {"schedule_label": "Generic"}
            min_outcome = None
        dev_states.append({
            "id": d["id"], "type": t, "mode": "RUNNING" if d["active"] else "IDLE",
            "current_power_kw": current_power_kw(d),
            "nominal_power_kw": d["nominalPowerKw"],
            "constraints": {
                "interruptible": True, "min_run_duration_ms": 0, "min_off_duration_ms": 0,
                "deadline_ts": d.get("deadlineTs"), "minimum_outcome": min_outcome,
                "flexibility_score": 0.8,
            },
            "payload": payload,
        })
    total_kw = sum(current_power_kw(d) for d in devices) + BASELOAD_KW
    current_slot = next((s for s in price_slots if s["start_ts"] <= now_ms < s["end_ts"]), price_slots[0] if price_slots else None)
    forecast = [s for s in price_slots if s["end_ts"] > now_ms]
    return {
        "captured_at": now_ms,
        "total_consumption_kw": round(total_kw, 3),
        "baseload_kw": BASELOAD_KW,
        "grid_import_kw": round(total_kw, 3),
        "solar": {"captured_at": now_ms, "current_production_kw": 0,
                  "today_production_kwh": 0, "forecast": [], "forecast_mae_kwh": 0.5},
        "battery": {"captured_at": now_ms, "soc": 0.5, "power_kw": 0,
                    "temperature_celsius": 25, "state_of_health": 1.0,
                    "cycles_completed": 0, "estimated_remaining_cycles": 3000,
                    "cost_per_kwh_throughput": 0.08},
        "devices": dev_states,
        "grid": {
            "captured_at": now_ms,
            "current": current_slot or {"start_ts": now_ms, "end_ts": now_ms + 3600000, "buy_price": 0.10, "sell_price": 0.05, "is_forecast": True},
            "forecast": forecast,
            "congestion": 0, "demand_response_active": False, "demand_response_bonus": 0,
            "vpp_instruction": None,
        },
    }

# ── Server polling ────────────────────────────────────────────────────────────

def fetch_prices() -> dict | None:
    try:
        r = httpx.get(f"{ENGINE}/prices/", timeout=8)
        if r.status_code == 200:
            return r.json()
    except Exception:
        pass
    return None

def fetch_tick(price_slots: list[dict]) -> dict | None:
    try:
        state = build_home_state(DEVICES, price_slots)
        r = httpx.post(f"{ENGINE}/tick/", json=state, timeout=10)
        if r.status_code == 200:
            return r.json()
    except Exception:
        pass
    return None

# ── Price chart rendering ─────────────────────────────────────────────────────

SPARKLINE_CHARS = "▁▂▃▄▅▆▇█"

def sparkline(values: list[float], width: int = 48) -> Text:
    if not values:
        return Text("no data", style="dim")
    mn, mx = min(values), max(values)
    rng = mx - mn or 0.01
    t = Text()
    step = max(1, len(values) // width)
    sampled = values[::step][:width]
    for v in sampled:
        idx = int((v - mn) / rng * (len(SPARKLINE_CHARS) - 1))
        char = SPARKLINE_CHARS[idx]
        if idx >= 6:
            t.append(char, style="bold red")
        elif idx >= 4:
            t.append(char, style="bold yellow")
        else:
            t.append(char, style="bold green")
    return t

def price_bar_chart(slots: list[dict], peaks: list[dict], width: int = 72) -> Text:
    """Full 24h price bar chart with peak highlighting and Now marker."""
    if not slots:
        return Text("No price data — is the server running?", style="dim red")

    now_ms = int(time.time() * 1000)
    prices = [s["buy_price"] for s in slots]
    mn, mx = min(prices), max(prices)
    rng = mx - mn or 0.01

    peak_ranges = [(p["start_ts"], p["end_ts"]) for p in peaks]
    def is_peak(slot: dict) -> bool:
        return any(ps <= slot["start_ts"] < pe for ps, pe in peak_ranges)

    def is_now(slot: dict) -> bool:
        return slot["start_ts"] <= now_ms < slot["end_ts"]

    # Show up to `width` slots
    display = slots[:width]
    t = Text()
    for slot in display:
        p = slot["buy_price"]
        idx = int((p - mn) / rng * (len(SPARKLINE_CHARS) - 1))
        char = SPARKLINE_CHARS[idx]
        if is_now(slot):
            t.append("┃", style="bold white")
        elif is_peak(slot):
            t.append(char, style="bold red")
        else:
            t.append(char, style="bold green")

    return t

def render_price_panel(prices_data: dict | None) -> Panel:
    if not prices_data:
        return Panel(
            Text("⚠ Cannot reach engine at localhost:8000\n\nStart with:\n  uvicorn gridwise_engine.api.main:app --reload --port 8000",
                 style="yellow"),
            title=" [bold red]● PRICES — ENGINE OFFLINE[/] ",
            border_style="red",
        )

    slots = prices_data.get("slots", [])
    peaks = prices_data.get("peaks", [])
    buy = prices_data.get("current_buy_price_eur_kwh", 0)
    sell = prices_data.get("current_sell_price_eur_kwh", 0)
    source = prices_data.get("source", "")
    date_range = prices_data.get("date_range", {})

    if not slots:
        return Panel(Text("No slots in response", style="dim"), title=" Prices ")

    prices_list = [s["buy_price"] for s in slots]
    mn, mx = min(prices_list), max(prices_list)
    avg = sum(prices_list) / len(prices_list)

    # Find current slot
    now_ms = int(time.time() * 1000)
    cur = next((s for s in slots if s["start_ts"] <= now_ms < s["end_ts"]), slots[0])
    cur_time = datetime.datetime.fromtimestamp(cur["start_ts"] / 1000)
    cur_end = datetime.datetime.fromtimestamp(cur["end_ts"] / 1000)

    content = Text()

    # Current price big display
    content.append(f"  NOW  {cur_time.strftime('%H:%M')}–{cur_end.strftime('%H:%M')}  ", style="dim")
    content.append(f"€{buy:.5f}", style="bold white")
    content.append("/kWh buy  ", style="dim")
    content.append(f"€{sell:.5f}", style="cyan")
    content.append("/kWh sell\n\n", style="dim")

    # 24h chart
    content.append("  24h OMIE prices (", style="dim")
    content.append("green=cheap", style="bold green")
    content.append("  ", style="dim")
    content.append("red=peak", style="bold red")
    content.append("  ┃=now", style="bold white")
    content.append(")\n  ", style="dim")
    content.append_text(price_bar_chart(slots, peaks, 70))
    content.append("\n")

    # X-axis labels
    content.append("  ", style="dim")
    label_slots = [s for s in slots if datetime.datetime.fromtimestamp(s["start_ts"] / 1000).minute == 0
                   and datetime.datetime.fromtimestamp(s["start_ts"] / 1000).hour % 6 == 0]
    prev_pos = 0
    for ls in label_slots[:5]:
        h = datetime.datetime.fromtimestamp(ls["start_ts"] / 1000).hour
        pos = slots.index(ls) if ls in slots else 0
        content.append(" " * max(0, pos - prev_pos - 2))
        content.append(f"{h:02d}h", style="dim")
        prev_pos = pos + 3
    content.append("\n\n")

    # Stats
    content.append(f"  Min: ", style="dim")
    content.append(f"€{mn:.5f}", style="bold green")
    content.append(f"  Max: ", style="dim")
    content.append(f"€{mx:.5f}", style="bold red")
    content.append(f"  Avg: ", style="dim")
    content.append(f"€{avg:.5f}", style="bold white")
    content.append(f"  Slots: {len(slots)}  Source: {source}\n", style="dim")

    # Peak windows
    if peaks:
        content.append("  Peaks: ", style="dim")
        for pk in peaks:
            ps = datetime.datetime.fromtimestamp(pk["start_ts"] / 1000).strftime("%H:%M")
            pe = datetime.datetime.fromtimestamp(pk["end_ts"] / 1000).strftime("%H:%M")
            content.append(f"[{ps}–{pe}] ", style="bold red")
        content.append("\n")

    return Panel(
        content,
        title=f" [bold green]● OMIE PRICES — {date_range.get('from', '')} to {date_range.get('to', '')}[/] ",
        border_style="green",
        padding=(0, 0),
    )

# ── Optimizer reasoning panel ─────────────────────────────────────────────────

DEVICE_COLORS = {"1": "bright_blue", "2": "bright_yellow", "3": "bright_magenta"}
DEVICE_ICONS  = {"1": "⚡", "2": "🌀", "3": "🌡"}

def render_reasoning_panel(tick: dict | None, prices_data: dict | None) -> Panel:
    if tick is None:
        msg = Text()
        msg.append("Waiting for optimizer response...\n\n", style="dim")
        if prices_data is None:
            msg.append("Engine is offline. Start it with:\n", style="yellow")
            msg.append("  uvicorn gridwise_engine.api.main:app --reload --port 8000\n", style="bold")
        return Panel(msg, title=" [dim]OPTIMIZER REASONING[/] ", border_style="dim")

    content = Text()

    # Summary
    saving = tick.get("total_predicted_saving_eur", 0)
    conf = tick.get("confidence", 0)
    computed = tick.get("computed_at", int(time.time() * 1000))
    computed_str = datetime.datetime.fromtimestamp(computed / 1000).strftime("%H:%M:%S")
    primary = tick.get("primary_explanation", "")

    content.append(f"  Computed at {computed_str}  |  ", style="dim")
    content.append(f"Predicted saving: ", style="dim")
    content.append(f"€{saving:.4f}", style="bold green")
    content.append(f"  |  Confidence: ", style="dim")
    conf_color = "bold green" if conf >= 0.7 else "bold yellow" if conf >= 0.4 else "bold red"
    content.append(f"{conf * 100:.0f}%", style=conf_color)
    content.append("\n\n")

    if primary:
        content.append("  Primary decision: ", style="dim")
        content.append(primary[:120], style="italic white")
        content.append("\n\n")

    # Per-device reasoning
    explanations = tick.get("explanations", {})
    schedule = tick.get("schedule", [])
    now_ms = int(time.time() * 1000)

    for d in DEVICES:
        did = d["id"]
        color = DEVICE_COLORS.get(did, "white")
        icon = DEVICE_ICONS.get(did, "•")
        name = d["name"]
        exp = explanations.get(did, "No explanation available")

        content.append(f"  {icon} ", style=color)
        content.append(f"{name:22}", style=f"bold {color}")
        content.append("  ", style="dim")

        # Find all scheduled ON windows for this device
        windows = []
        win_start = None
        win_end = None
        for slot in schedule:
            for act in slot.get("device_actions", []):
                if act["device_id"] == did:
                    if act["on"]:
                        if win_start is None:
                            win_start = slot["slot_start_ts"]
                        win_end = slot["slot_end_ts"]
                        # grab price for this slot
                    else:
                        if win_start is not None:
                            windows.append((win_start, win_end))
                            win_start = None
        if win_start is not None:
            windows.append((win_start, win_end))

        if windows:
            for i, (ws, we) in enumerate(windows[:4]):
                is_current = ws <= now_ms < we
                st = datetime.datetime.fromtimestamp(ws / 1000).strftime("%H:%M")
                et = datetime.datetime.fromtimestamp(we / 1000).strftime("%H:%M")
                style = f"bold {color}" if is_current else color
                prefix = "▶ " if is_current else ""
                content.append(f"{prefix}{st}–{et}", style=style)
                if i < len(windows) - 1:
                    content.append("  ")
        else:
            content.append("no slots scheduled", style="dim")
        content.append("\n")

        # Explanation
        content.append(f"    └ ", style="dim")
        content.append(exp[:110] + ("…" if len(exp) > 110 else ""), style="dim italic")
        content.append("\n\n")

    # Cost breakdown table
    if schedule:
        total_cost = sum(s.get("predicted_cost_eur", 0) for s in schedule)
        next_slots = [s for s in schedule if s["slot_start_ts"] >= now_ms][:4]
        if next_slots:
            content.append("  Next 4 slots:\n", style="dim")
            for slot in next_slots:
                st = datetime.datetime.fromtimestamp(slot["slot_start_ts"] / 1000).strftime("%H:%M")
                on_devs = [a["device_id"] for a in slot.get("device_actions", []) if a["on"]]
                names = " + ".join(d["name"] for d in DEVICES if d["id"] in on_devs) or "baseload only"
                cost = slot.get("predicted_cost_eur", 0)
                content.append(f"    {st}  {names[:40]:42}", style="dim")
                content.append(f"  €{cost:.5f}\n", style="cyan")

    return Panel(
        content,
        title=" [bold cyan]● OPTIMIZER REASONING[/] ",
        border_style="cyan",
        padding=(0, 0),
    )

# ── Main layout ───────────────────────────────────────────────────────────────

def render_screen(prices_data: dict | None, tick: dict | None,
                  server_ok: bool, next_price_refresh: float, next_tick: float) -> Layout:
    layout = Layout()
    layout.split_column(
        Layout(name="header", size=3),
        Layout(name="prices", size=14),
        Layout(name="reasoning"),
        Layout(name="footer", size=3),
    )

    now_str = datetime.datetime.now().strftime("%H:%M:%S")
    server_badge = "[bold green]● ENGINE ONLINE[/]" if server_ok else "[bold red]○ ENGINE OFFLINE[/]"
    layout["header"].update(Panel(
        f"[bold white]GRIDWISE SERVER REASONING[/]  {now_str}  |  "
        f"{server_badge}  |  "
        f"Price refresh in [dim]{next_price_refresh:.0f}s[/]  |  "
        f"Optimizer tick in [dim]{next_tick:.0f}s[/]",
        border_style="bright_black", padding=(0, 1)
    ))

    layout["prices"].update(render_price_panel(prices_data))
    layout["reasoning"].update(render_reasoning_panel(tick, prices_data))

    layout["footer"].update(Panel(
        "[dim]Press Ctrl+C to stop  |  "
        "Prices cached 30s  |  "
        "Optimizer re-runs every 15s  |  "
        "POST /tick ← HomeState → OptimizationResult[/]",
        border_style="bright_black", padding=(0, 1)
    ))

    return layout

# ── Main loop ─────────────────────────────────────────────────────────────────

def main():
    console.clear()
    prices_data: dict | None = None
    tick_result: dict | None = None
    server_ok = False
    last_price_fetch = time.time() - POLL_INTERVAL
    last_tick_fetch  = time.time() - TICK_INTERVAL

    with Live(console=console, refresh_per_second=2, screen=True) as live:
        while True:
            now = time.time()

            if now - last_price_fetch >= POLL_INTERVAL:
                prices_data = fetch_prices()
                server_ok = prices_data is not None
                last_price_fetch = now

            if now - last_tick_fetch >= TICK_INTERVAL:
                slots = prices_data.get("slots", []) if prices_data else []
                tick_result = fetch_tick(slots)
                server_ok = tick_result is not None or server_ok
                last_tick_fetch = now

            next_price = max(0, POLL_INTERVAL - (now - last_price_fetch))
            next_tick = max(0, TICK_INTERVAL - (now - last_tick_fetch))

            live.update(render_screen(prices_data, tick_result, server_ok, next_price, next_tick))
            time.sleep(0.5)

if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        console.print("\n[dim]Stopped.[/]")
