#!/usr/bin/env python3
"""
Day report viewer — spawned by watch_devices.py at each simulated midnight.
Receives report data as a JSON file path (first argument).
Stays open until the user closes the terminal.
"""
import json
import math
import sys
import datetime
from zoneinfo import ZoneInfo

from rich.console import Console
from rich.panel import Panel
from rich.text import Text
from rich.live import Live

TZ_PT = ZoneInfo("Europe/Lisbon")
console = Console()


def _fmt_ts(ms: int) -> str:
    return datetime.datetime.fromtimestamp(ms / 1000, tz=TZ_PT).strftime("%H:%M")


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


DEVICE_COLORS = {
    "EV_CHARGER":      "bright_blue",
    "HEAT_PUMP":       "bright_red",
    "WATER_HEATER":    "bright_magenta",
    "WASHING_MACHINE": "bright_green",
    "BATTERY":         "bright_yellow",
    "GENERIC":         "white",
}


def build_report(data: dict) -> Panel:
    date_label    = data["date_label"]
    day_ticks     = data["day_ticks"]
    day_prices    = data["day_prices"]
    day_cost_eur  = data["day_cost_eur"]
    day_saving_eur = data["day_saving_eur"]
    day_baseline_eur = data.get("day_baseline_eur", 0.0)
    devices       = data["devices"]

    t = Text()
    t.append(f"\n  DAY REPORT — {date_label}\n\n", style="bold white")

    # ── Price curve ───────────────────────────────────────────────────────────
    t.append("  ELECTRICITY PRICES (buy, €/kWh)\n", style="bold bright_yellow")
    if day_prices:
        lo  = min(s["buy_price"] for s in day_prices)
        hi  = max(s["buy_price"] for s in day_prices)
        avg = sum(s["buy_price"] for s in day_prices) / len(day_prices)
        t.append(f"  low €{lo:.4f}  avg €{avg:.4f}  high €{hi:.4f}\n", style="dim")
        t.append_text(_price_bar_chart(day_prices))
    else:
        t.append("  no price data\n", style="dim")

    # ── Per-device breakdown ──────────────────────────────────────────────────
    t.append("\n  OPTIMIZER DECISIONS\n", style="bold bright_cyan")

    best_explanations: dict[str, str] = {}
    best_schedule: dict[str, list[dict]] = {}

    for tr in day_ticks:
        for did, exp in tr.get("explanations", {}).items():
            if exp:
                best_explanations[did] = exp
        for slot in tr.get("schedule", []):
            for act in slot.get("device_actions", []):
                if act["on"]:
                    did = act["device_id"]
                    best_schedule.setdefault(did, [])
                    if not any(s["slot_start_ts"] == slot["slot_start_ts"] for s in best_schedule[did]):
                        best_schedule[did].append(slot)

    safety_overrides: list[str] = []
    for tr in day_ticks:
        for exp in tr.get("explanations", {}).values():
            if any(kw in exp.lower() for kw in ("safety", "legionella", "immediately", "override")):
                if exp not in safety_overrides:
                    safety_overrides.append(exp)

    for d in devices:
        if d["deviceType"] == "BATTERY":
            continue
        did   = d["id"]
        dtype = d["deviceType"]
        color = DEVICE_COLORS.get(dtype, "white")
        exp   = best_explanations.get(did, "no optimizer decision recorded")
        slots = best_schedule.get(did, [])

        t.append(f"\n  {d.get('icon','•')} ", style=color)
        t.append(f"{d['name']}", style=f"bold {color}")
        t.append(f" [{dtype}]\n", style="dim")

        if slots:
            sorted_slots = sorted(slots, key=lambda s: s["slot_start_ts"])
            windows: list[tuple[int, int]] = []
            ws = we = None
            for s in sorted_slots:
                if ws is None:
                    ws, we = s["slot_start_ts"], s["slot_end_ts"]
                elif s["slot_start_ts"] <= we + 60_000:
                    we = s["slot_end_ts"]
                else:
                    windows.append((ws, we))
                    ws, we = s["slot_start_ts"], s["slot_end_ts"]
            if ws is not None:
                windows.append((ws, we))

            slot_hours = 15 / 60
            kwh = len(slots) * d["nominalPowerKw"] * slot_hours
            total_cost_dev = sum(
                d["nominalPowerKw"] * slot_hours * next(
                    (p["buy_price"] for p in day_prices
                     if p["start_ts"] <= s["slot_start_ts"] < p["end_ts"]),
                    0.10
                )
                for s in slots
            )
            t.append(f"    Windows: ", style="dim")
            t.append("  ".join(f"{_fmt_ts(ws)}–{_fmt_ts(we)}" for ws, we in windows[:8]), style=f"bold {color}")
            if len(windows) > 8:
                t.append(f" +{len(windows)-8} more", style="dim")
            t.append(f"\n    {len(slots)} slots · {kwh:.2f} kWh · €{total_cost_dev:.4f}\n", style="dim")
        else:
            t.append("    No slots scheduled today\n", style="dim")

        t.append(f"    Reason: ", style="dim")
        t.append(f"{exp}\n", style="italic")

    # ── Safety overrides ──────────────────────────────────────────────────────
    if safety_overrides:
        t.append("\n  SAFETY OVERRIDES\n", style="bold red")
        for o in safety_overrides:
            t.append(f"  ⚠  {o}\n", style="red")

    # ── Server trace ──────────────────────────────────────────────────────────
    t.append("\n  SERVER TRACE\n", style="bold bright_cyan")
    t.append("  What the server did on each tick:\n\n", style="dim")

    for i, tr in enumerate(day_ticks):
        computed_at = tr.get("computed_at", 0)
        ts_str = _fmt_ts(computed_at) if computed_at else f"tick {i+1}"
        trace = tr.get("server_trace", {})
        slot_cost   = tr.get("current_slot_cost_eur", 0.0)
        slot_saving = tr.get("current_slot_saving_eur", 0.0)
        confidence  = tr.get("confidence", 0.0) * 100
        n_slots     = len(tr.get("schedule", []))

        t.append(f"  {ts_str}  ", style="bold bright_cyan")

        if trace:
            t.append(f"{trace.get('received_at', '')}  →  ", style="dim")
            t.append(f"{trace.get('orchestrator', '')}\n", style="dim")
            t.append(f"         optimizer: {trace.get('optimizer', '')}\n", style="dim")
            t.append(f"         explainer: {trace.get('explainer', '')}\n", style="dim")
            horizon = trace.get("horizon_slots", 0)
            if horizon:
                t.append(f"         horizon: {horizon} slots", style="dim")
            constraints = trace.get("device_constraints", [])
            if constraints:
                parts = []
                # device_constraints is a list[dict] from the optimizer
                for c in (constraints if isinstance(constraints, list) else []):
                    did_c = c.get("id") or c.get("device_id", "?")
                    kwh = c.get("kwh_needed", 0.0)
                    n   = c.get("n_slots", 0)
                    parts.append(f"{did_c}: {kwh:.2f}kWh/{n}slots")
                if parts:
                    t.append(f"  [{', '.join(parts[:4])}]", style="dim")
            t.append("\n")
        else:
            t.append("(no server trace in this tick)\n", style="dim")

        # Per-device decisions in this tick
        explanations = tr.get("explanations", {})
        for did, exp in explanations.items():
            on_slots = [
                s for s in tr.get("schedule", [])
                for a in s.get("device_actions", [])
                if a["device_id"] == did and a["on"]
            ]
            dev = next((d for d in devices if d["id"] == did), None)
            name = dev["name"] if dev else f"device-{did}"
            color = DEVICE_COLORS.get(dev["deviceType"] if dev else "", "white")
            n_on  = len(on_slots)
            kwh   = n_on * (dev["nominalPowerKw"] if dev else 0.0) * (15 / 60)
            short_exp = (exp[:60] + "…") if len(exp) > 60 else exp
            t.append(f"         {name}: ", style=f"dim {color}")
            t.append(f"{n_on}slots/{kwh:.2f}kWh — {short_exp}\n", style="dim")

        # Slot-level cost/saving + raw consumption
        t.append(
            f"         cost €{slot_cost:.4f}  saving €{slot_saving:.4f}  "
            f"confidence {confidence:.0f}%  schedule-slots {n_slots}\n",
            style="dim"
        )

    # ── Day totals ────────────────────────────────────────────────────────────
    t.append("\n  DAY TOTALS\n", style="bold white")
    if day_baseline_eur > 0:
        saving_vs_baseline = max(0.0, day_baseline_eur - day_cost_eur)
        pct = saving_vs_baseline / day_baseline_eur * 100 if day_baseline_eur > 0 else 0.0
        t.append(
            f"  [dim]€{day_baseline_eur:.3f}[/] original  →  "
            f"[bold red]€{day_cost_eur:.3f}[/] managed  "
            f"saved [bold green]€{saving_vs_baseline:.3f}[/] ({pct:.1f}%)\n"
        )
    else:
        t.append(f"  Managed cost  [bold red]€{day_cost_eur:.3f}[/]\n")
        t.append(f"  Saving        [bold green]€{day_saving_eur:.3f}[/]\n")
    t.append(f"  Ticks processed  {len(day_ticks)}\n", style="dim")
    t.append("\n  [dim]Close this window when done.[/]\n")

    return Panel(
        t,
        title=f" [bold white]END OF DAY REPORT — {date_label}[/] ",
        border_style="bright_yellow",
        padding=(0, 1),
    )


if __name__ == "__main__":
    if len(sys.argv) < 2:
        console.print("[red]Usage: day_report.py <data.json>[/]")
        sys.exit(1)

    with open(sys.argv[1]) as f:
        data = json.load(f)

    panel = build_report(data)
    console.print(panel)

    # Keep window open until user closes it
    try:
        while True:
            import time
            time.sleep(3600)
    except KeyboardInterrupt:
        pass
