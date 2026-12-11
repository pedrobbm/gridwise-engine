"""
GRID SIGNAL MODULE
══════════════════

This module bridges the OMIE Iberian electricity market data with the
optimization engine. It answers: "What is the grid doing right now, and
what will it do over the next 24–36 hours?"

─── OMIE MARKET STRUCTURE ──────────────────────────────────────────────────

OMIE (Operador del Mercado Ibérico de Energía) is the Iberian spot market.
It sets the day-ahead electricity price for Spain and Portugal.

Key characteristics:
  - Prices are published for the NEXT day at ~13:00–15:00 CET
  - Prices are per hour (not per 15-min slot), in €/MWh
  - Portugal-specific price: concept='PRICE_PT' in the OMIE dataset
  - File-based API: no REST endpoint — download CSV files via OMIEData library
    pip install OMIEData
    from OMIEData.Enums.omie_enum import DataTypeNameOMIE
    from OMIEData.DataImport.omie_data_importer import OMIEDataImporter
  - Today's data (intraday corrections): available from ~11:00 CET
  - Yesterday's settlement prices: available early morning

Data acquisition strategy:
  1. At 00:01 local time: download today's confirmed day-ahead prices (already settled)
  2. At ~14:00 local time: download tomorrow's day-ahead prices (just published)
  3. For the current day after publication: use confirmed prices
  4. For hours before publication or for tomorrow if not yet out: use forecast prices

─── DEMAND RESPONSE (DR) INTEGRATION ──────────────────────────────────────

Beyond passive price response (charging when prices are low), the system
can participate in active demand response programmes:

  SIMPLE PRICE RESPONSE:
    Observe real-time prices from OMIE and shift loads to low-price windows.
    No explicit enrolment needed. Available to any smart meter household.

  BALANCING RESERVE SERVICES (REN, Portugal):
    REN operates Portugal's transmission grid and buys reserves from aggregators.
    Service types:
      - FCR (Frequency Containment Reserve): symmetric ±0.5% of portfolio, <30s response
      - aFRR (automatic Frequency Restoration Reserve): <30s, 15min activation minimum
      - mFRR (manual Frequency Restoration Reserve): <12.5min response, 1h+ activation
    Qualification: minimum 1 MW bid → requires ~200+ homes with batteries

  CAPACITY MARKETS:
    REN may procure capacity to ensure adequacy in peak demand periods.
    Seasonal (winter/summer) auctions. Revenue = €/MW/month regardless of activation.

  CONGESTION MANAGEMENT:
    DSO (EDP Distribuição in Portugal) may issue local signals to reduce
    congestion in specific grid areas. Lower voltage (11kV, 0.4kV distribution).
    Signal: usually a price spike or explicit curtailment request.

─── VPP (VIRTUAL POWER PLANT) CAPABILITY ────────────────────────────────────

When Gridwise aggregates thousands of homes, the combined flexibility becomes
a dispatchable grid resource — effectively a virtual power plant (VPP).

HOW IT WORKS:
  1. A grid operator (REN, DSO) or energy trading company contracts Gridwise
     to provide a certain MW of flexibility within a contracted time window.
  2. Gridwise issues VppDispatchInstructions to individual households:
     - SHED_LOAD: turn off flexible devices (EV, water heater, heat pump)
     - ABSORB_LOAD: charge batteries / EVs faster (grid has surplus)
     - EXPORT_POWER: discharge batteries to grid (grid needs power)
  3. Each household participates only up to its available flexibility
     (respecting its comfort constraints and battery health).
  4. Gridwise aggregates responses, reports to the grid operator.
  5. Revenue is shared: 70% household, 30% Gridwise.

FLEET SCALE REQUIREMENTS:
  - 1 MW bid = ~200 homes with 5 kW average flexibility each
  - Minimum fleet: VPP_MIN_FLEET_SIZE_FOR_1MW homes
  - Response times:
      FFR: < 1 second (batteries only, pre-contracted)
      aFRR: < 30 seconds (batteries + EVs)
      mFRR: < 12.5 minutes (all flexible loads)

HOUSEHOLD PARTICIPATION ELIGIBILITY:
  A home is eligible for VPP dispatch if:
    - Battery SoC > 20% for EXPORT_POWER dispatch
    - Battery SoC < 90% for ABSORB_LOAD dispatch
    - Device deadline is > 2 hours away (no urgent comfort constraints)
    - No active MANUAL_ON/MANUAL_OFF overrides
    - User has not opted out of VPP participation (user_preference flag)

REVENUE CALCULATION:
  Capacity payment: contracted MW × €/MW/h × hours contracted
  Activation payment: activated MWh × €/MWh × activation_price
  Household share: (capacity_revenue + activation_revenue) × VPP_HOUSEHOLD_REVENUE_SHARE

─── PEAK DETECTION ALGORITHM ──────────────────────────────────────────────

Purpose: identify which price slots are "peaks" (expensive) vs. "valleys"
(cheap), so the optimizer can schedule loads accordingly.

Algorithm:
  1. Compute daily P80 price threshold (PEAK_PERCENTILE = 0.80)
  2. Mark any slot above threshold as a raw peak candidate
  3. Merge adjacent candidates within PEAK_ADJACENCY_THRESHOLD × (max - min)
     price range (handles price plateaus near the peak)
  4. Return peak windows as [start_ts, end_ts] ranges

Why P80? Targeting the top 20% of price hours captures the daily morning
(8–10am) and evening (18–21pm) demand peaks in Portugal without being overly
conservative. Adjust per tariff type.

─── CONNECTIONS ──────────────────────────────────────────────────────────

Inputs:
  - OMIE CSV data (via OMIEData library or file download)
  - REN balancing reserve signals (TODO: API integration)
  - HomeState.gridSignal (previous signal for continuity)

Outputs:
  - GridSignal (current grid state + forecasted prices + optional VPP instruction)
  - Consumed by optimizer.py as price_forecast_eur_kwh per slot
"""

from __future__ import annotations

import datetime as dt
import logging
import os
import statistics
from pathlib import Path
from zoneinfo import ZoneInfo

from gridwise_engine.models.types import (
    GridPriceSlot,
    GridSignal,
    HomeState,
    VppDispatchInstruction,
)

log = logging.getLogger(__name__)

# Portugal / Iberia timezone (used by OMIE for all timestamps)
TZ_CET = ZoneInfo("Europe/Madrid")
TZ_PT = ZoneInfo("Europe/Lisbon")

# OMIE publishes net-metering sell rates at a discount to spot price.
# Portuguese regulation (SERUP / DL 153/2014) typically sets sell rate at
# 75–90% of spot. Default to 0.90 until a specific contract is loaded.
DEFAULT_SELL_PRICE_FRACTION = 0.90

# Distributor margin and taxes added on top of the OMIE commodity price.
# Portugal: IVA 23% + CIEG levy ~€0.024/kWh + access tariff ~€0.045/kWh.
# These are fixed costs that don't affect optimization decisions (constant offset),
# but we include them so the displayed price matches the user's bill.
# TODO: make these configurable per household contract.
DEFAULT_DISTRIBUTOR_MARGIN_EUR_KWH = 0.069  # ~€0.069/kWh all-in fixed component

# ─── Constants ────────────────────────────────────────────────────────────────

# Maximum price difference (as fraction of range) between adjacent slots
# to still consider them part of the same peak window.
PEAK_ADJACENCY_THRESHOLD: float = 0.15

# Percentile above which a price slot is classified as a "peak."
# P80 = top 20% of prices in the day are peaks.
PEAK_PERCENTILE: float = 0.80

# Price at or below which the grid is paying us to consume (export-first mode).
NEGATIVE_PRICE_THRESHOLD: float = 0.0

# Minimum fleet size of homes required to place a credible 1 MW bid in reserve markets.
VPP_MIN_FLEET_SIZE_FOR_1MW: int = 200

# Maximum response latency in seconds per VPP service type.
# FFR requires pre-contracted battery response; mFRR allows slower thermal loads.
VPP_RESPONSE_TIMES_SECONDS: dict[str, int] = {
    "FFR": 1,
    "aFRR": 30,
    "mFRR": 750,  # 12.5 minutes
}

# Share of VPP revenue that goes to the participating household (remainder to Gridwise).
VPP_HOUSEHOLD_REVENUE_SHARE: float = 0.70


# ─── Data ingestion ──────────────────────────────────────────────────────────


def fetch_omie_prices(
    date_ini: dt.date,
    date_end: dt.date,
    cache_dir: str | None = None,
) -> list[GridPriceSlot]:
    """
    Fetches Portugal day-ahead prices from OMIE for a date range.

    Uses the OMIEData library (pip install OMIEData) which downloads files from:
    https://www.omie.es/en/file-download?parents=marginalpdbcpt&filename=marginalpdbcpt_YYYYMMDD.1

    OMIE DataFrame structure:
      - Columns: DATE, CONCEPT, H1–H24 (H25 exists for DST fall-back day, usually NaN)
      - DATE: datetime.date object representing the delivery date
      - CONCEPT: 'PRICE_PT' for Portugal (€/MWh), 'PRICE_SP' for Spain
      - H1 = 00:00–01:00 CET, H2 = 01:00–02:00 CET, ..., H24 = 23:00–00:00 CET
      - Prices in €/MWh — divide by 1000 to get €/kWh

    Returns a flat list of GridPriceSlot, one per hour, sorted by start_ts ascending.
    """
    try:
        from OMIEData.DataImport.omie_marginalprice_importer import OMIEMarginalPriceFileImporter
    except ImportError as e:
        raise ImportError("OMIEData not installed. Run: pip install OMIEData") from e

    import pandas as pd  # OMIEData requires pandas

    df = OMIEMarginalPriceFileImporter(
        date_ini=date_ini,
        date_end=date_end,
    ).read_to_dataframe(verbose=False)

    pt_rows = df[df["CONCEPT"] == "PRICE_PT"].copy()
    if pt_rows.empty:
        log.warning("OMIE returned no PRICE_PT rows for %s – %s", date_ini, date_end)
        return []

    slots: list[GridPriceSlot] = []

    for _, row in pt_rows.iterrows():
        delivery_date: dt.date = row["DATE"]

        # H1 corresponds to hour 0 (midnight), H24 to hour 23
        for h in range(1, 25):
            col = f"H{h}"
            price_eur_mwh = row.get(col)

            # H25 is only valid on DST fall-back day (25-hour day) — skip if NaN
            if price_eur_mwh is None or (hasattr(price_eur_mwh, "__float__") and pd.isna(price_eur_mwh)):
                continue

            hour_of_day = h - 1  # H1 → hour 0, H24 → hour 23

            # Build the slot start as a timezone-aware CET datetime, then convert to UTC ms
            slot_start_cet = dt.datetime(
                delivery_date.year,
                delivery_date.month,
                delivery_date.day,
                hour_of_day,
                0,
                0,
                tzinfo=TZ_CET,
            )
            slot_end_cet = slot_start_cet + dt.timedelta(hours=1)

            start_ts = int(slot_start_cet.timestamp() * 1000)
            end_ts = int(slot_end_cet.timestamp() * 1000)

            price_eur_kwh = float(price_eur_mwh) / 1000.0
            buy_price = price_eur_kwh + DEFAULT_DISTRIBUTOR_MARGIN_EUR_KWH
            sell_price = price_eur_kwh * DEFAULT_SELL_PRICE_FRACTION

            slots.append(GridPriceSlot(
                start_ts=start_ts,
                end_ts=end_ts,
                buy_price=round(buy_price, 6),
                sell_price=round(sell_price, 6),
                is_forecast=False,
            ))

    slots.sort(key=lambda s: s.start_ts)
    log.info("Fetched %d OMIE price slots for PT (%s – %s)", len(slots), date_ini, date_end)
    return slots


def parse_price_data(raw_omie_data: list[dict]) -> list[GridPriceSlot]:
    """
    Parses raw OMIE CSV data into GridPriceSlot records.

    INPUT FORMAT (from OMIEData library):
      Each row has: CONCEPT, DATETIME, VALUE
      Filter to CONCEPT == 'PRICE_PT' for Portugal-specific prices.
      OMIE prices are in €/MWh; convert to €/kWh by dividing by 1000.
      OMIE prices are hourly; interpolate to 15-min slots.

    EDGE CASES:
      - Negative prices: valid, pass them through. Optimizer handles them.
      - Missing hours: fill with the adjacent hour's price (forward fill).
      - DST transitions: OMIE uses CET — handle 23h and 25h days correctly.
      - sell_price_eur_kwh: in Portugal, the net metering rate is typically
        75–90% of the spot price. Apply a discount factor unless a specific
        sell contract is loaded.
    """
    raise NotImplementedError


def build_grid_signal(
    current_prices: list[GridPriceSlot],
    forecasted_prices: list[GridPriceSlot],
    state: HomeState,
    vpp_instruction: VppDispatchInstruction | None = None,
) -> GridSignal:
    """
    Assembles the current GridSignal from available price data and state.

    The GridSignal is the optimizer's view of the grid: current price,
    upcoming prices, whether there's a demand response event, and any VPP dispatch.
    """
    now_ms = int(dt.datetime.now(tz=dt.timezone.utc).timestamp() * 1000)

    # Merge confirmed and forecasted prices into a single sorted timeline
    all_prices = sorted(current_prices + forecasted_prices, key=lambda s: s.start_ts)

    # Find the slot that contains right now
    current_slot = next(
        (s for s in all_prices if s.start_ts <= now_ms < s.end_ts),
        all_prices[0] if all_prices else None,
    )

    if current_slot is None:
        raise ValueError("No price slot covers the current time — cannot build GridSignal")

    # Upcoming = all slots from now onwards (inclusive of current)
    upcoming = [s for s in all_prices if s.end_ts > now_ms]

    return GridSignal(
        captured_at=now_ms,
        current=current_slot,
        forecast=upcoming,
        congestion=0.0,           # TODO: integrate REN congestion signal
        demand_response_active=False,   # TODO: integrate REN DR signal
        demand_response_bonus=0.0,
        vpp_instruction=vpp_instruction,
    )


# ─── Price forecasting ───────────────────────────────────────────────────────


def forecast_prices(
    confirmed_prices: list[GridPriceSlot],
    horizon_end_ts: int,
) -> list[GridPriceSlot]:
    """
    Extends confirmed price data with a statistical forecast to fill the
    36-hour optimization horizon.

    APPROACH:
      1. Use confirmed day-ahead prices where available (exact OMIE values).
      2. For the remaining horizon (tomorrow if today's prices are yesterday's,
         or after tomorrow's cut-off), use a historical pattern forecast:
         - Compute the average price profile for the day of week
         - Scale by a 7-day moving average of the base price level
         - Add a seasonal adjustment (summer vs. winter demand profile)
      3. Mark forecasted slots with is_confirmed=False.

    Portugal price patterns:
      - Morning peak: 08:00–10:00 (high demand, low solar)
      - Midday valley: 12:00–15:00 (peak solar production)
      - Evening peak: 18:00–21:00 (demand spike, solar declining)
      - Night valley: 23:00–07:00 (lowest demand)

    Historical OMIE data shows strong day-of-week and seasonal patterns,
    so a simple statistical model is sufficient for 12–24h ahead forecasting.
    Beyond 24h, uncertainty grows rapidly — the optimizer should handle this
    via conservative mode (see optimizer.py).
    """
    raise NotImplementedError


# ─── Peak detection ──────────────────────────────────────────────────────────


def detect_peak_windows(prices: list[GridPriceSlot]) -> list[dict[str, int]]:
    """
    Identifies peak price windows in the upcoming price schedule.

    ALGORITHM:
      1. Compute price_threshold = percentile(prices, PEAK_PERCENTILE)
      2. Mark all slots with buy_price > threshold as candidates
      3. Group adjacent candidates:
         Two candidates are "adjacent" if their prices differ by less than
         PEAK_ADJACENCY_THRESHOLD × (max_price - min_price).
         This prevents fragmenting a single broad peak into many small ones.
      4. Return list of {start_ts, end_ts} for each merged peak window.

    Returns: list of {"start_ts": int, "end_ts": int}
    """
    if not prices:
        return []

    all_prices_sorted = sorted(p.buy_price for p in prices)
    n = len(all_prices_sorted)
    threshold_idx = int(PEAK_PERCENTILE * n)
    threshold = all_prices_sorted[min(threshold_idx, n - 1)]

    price_range = all_prices_sorted[-1] - all_prices_sorted[0]
    adjacency_gap = PEAK_ADJACENCY_THRESHOLD * price_range

    candidates = [s for s in sorted(prices, key=lambda x: x.start_ts) if s.buy_price >= threshold]

    if not candidates:
        return []

    # Merge adjacent candidates into contiguous windows
    windows: list[dict[str, int]] = []
    window_start = candidates[0].start_ts
    window_end = candidates[0].end_ts
    prev_price = candidates[0].buy_price

    for slot in candidates[1:]:
        # Adjacent if no gap in time AND price doesn't drop sharply between them
        is_contiguous = slot.start_ts <= window_end
        is_close_in_price = abs(slot.buy_price - prev_price) <= adjacency_gap

        if is_contiguous and is_close_in_price:
            window_end = slot.end_ts
        else:
            windows.append({"start_ts": window_start, "end_ts": window_end})
            window_start = slot.start_ts
            window_end = slot.end_ts

        prev_price = slot.buy_price

    windows.append({"start_ts": window_start, "end_ts": window_end})
    return windows


def compute_charge_threshold(prices: list[GridPriceSlot]) -> float:
    """
    Computes the price threshold below which charging from the grid is economic.

    The threshold is derived from the forecast price distribution:
      threshold = P30 of upcoming prices × (1 + round_trip_efficiency_loss)

    Where round_trip_efficiency_loss accounts for the energy lost charging
    and discharging the battery (typically 10–15% total).

    Only charge from grid when buy_price < threshold — otherwise the grid
    energy costs more than it would save at discharge time.

    Returns: threshold price in €/kWh
    """
    if not prices:
        return 0.0

    buy_prices = sorted(p.buy_price for p in prices)
    n = len(buy_prices)
    p30_idx = max(0, int(0.30 * n) - 1)
    p30 = buy_prices[p30_idx]

    # Account for ~10% round-trip efficiency loss (charge loses ~5%, discharge loses ~5%)
    round_trip_loss_factor = 1.10
    return p30 * round_trip_loss_factor


def should_charge_from_grid(
    current_price: float,
    charge_threshold: float,
    battery_soc: float,
    soc_max: float,
) -> bool:
    """
    Returns True if the current conditions favour charging the battery from the grid.

    Conditions:
      1. Current price is below the computed charge threshold
      2. Battery SoC is below soc_max (has room to charge)
      3. No negative price event (negative price triggers export, not import)

    This is the basic grid arbitrage decision. The full optimizer considers
    this across the entire horizon simultaneously.
    """
    has_room = battery_soc < soc_max - 0.01  # 1% hysteresis to avoid constant toggling
    price_is_cheap = current_price < charge_threshold
    not_negative = current_price >= NEGATIVE_PRICE_THRESHOLD
    return has_room and price_is_cheap and not_negative


def compute_optimal_export_rate(
    current_sell_price: float,
    battery_soc: float,
    soc_min: float,
    max_discharge_kw: float,
    prices: list[GridPriceSlot],
) -> float:
    """
    Computes the optimal battery discharge rate for grid export (€-maximising).

    STRATEGY:
      1. If current price is a peak (above PEAK_PERCENTILE): export at max rate
      2. If current price is above tomorrow's forecasted average: partial export
      3. If current price will be exceeded tomorrow: hold battery for later
      4. Never discharge below soc_min

    Returns: export rate in kW (0 = don't export)
    """
    if battery_soc <= soc_min + 0.02 or not prices:
        return 0.0

    future_buy_prices = [p.buy_price for p in prices]
    if not future_buy_prices:
        return 0.0

    avg_future_price = statistics.mean(future_buy_prices)
    max_future_price = max(future_buy_prices)

    # Don't export if a better price is coming — hold the battery
    if max_future_price > current_sell_price * 1.05:
        return 0.0

    # Current price is at or near the best expected — export proportionally
    if current_sell_price >= avg_future_price:
        price_advantage = (current_sell_price - avg_future_price) / (avg_future_price + 1e-6)
        export_fraction = min(1.0, price_advantage * 5)  # scale: 20% advantage → full rate
        return round(max_discharge_kw * export_fraction, 2)

    return 0.0


def is_negative_price_event(grid_signal: GridSignal) -> bool:
    """
    Returns True if the grid is currently experiencing negative prices.

    During negative price events:
      - Grid operators are PAYING consumers to use electricity
      - Maximize consumption: charge battery, heat water, pre-cool house
      - Do NOT export (you'd be paying the grid to take your power)

    Negative prices occur in high-renewable, low-demand periods
    (e.g. Sunday night with high wind output in Iberia).
    """
    return grid_signal.current.buy_price < NEGATIVE_PRICE_THRESHOLD


# ─── VPP (Virtual Power Plant) ───────────────────────────────────────────────


def apply_vpp_dispatch(
    instruction: VppDispatchInstruction,
    state: HomeState,
) -> HomeState:
    """
    Applies a VPP dispatch instruction to the home's device and battery state.

    DISPATCH TYPES:
      SHED_LOAD:
        - Identify eligible deferrable devices (EV, water heater, heat pump in non-urgent mode)
        - Turn off in order of lowest discomfort impact
        - Stop when target kW reduction is achieved or no more deferrable loads
        - Battery is NOT discharged during load shedding (save for FCR/aFRR)

      ABSORB_LOAD:
        - Increase battery charge rate to max_charge_kw (absorb surplus grid power)
        - If EV is connected and SoC < target: increase EV charge rate
        - Warm up water heater (pre-heat ahead of next dispatch window)

      EXPORT_POWER:
        - Discharge battery at min(max_discharge_kw, target_kw)
        - Only if SoC > soc_min + EXPORT_SAFETY_BUFFER (leave emergency reserve)
        - Update battery state with new discharge commitment

    SAFETY CHECKS (all dispatch types):
      - Never violate water_temp < 60°C (legionella guard always takes priority)
      - Never discharge below BATTERY_HARD_SOC_MIN (15%)
      - Never override a device in MANUAL_ON or MANUAL_OFF mode
      - Device must have deadline > 2 hours away (is_eligible_for_dispatch check)

    Returns updated HomeState with applied dispatch decisions.
    """
    raise NotImplementedError


def compute_household_flexibility(state: HomeState) -> dict[str, float]:
    """
    Computes the available flexibility (kW) for each VPP service type.

    Returns a dict of service_type → available_kw for the current household:
      - "FFR": battery_max_discharge_kw × (1 if soc > 0.20 else 0)
      - "aFRR": battery_max_discharge_kw + eligible_ev_charge_kw
      - "mFRR": aFRR + eligible_sheddable_load_kw
      - "ABSORB": min(battery_max_charge_kw × (1 if soc < 0.90 else 0), available_solar_headroom)

    "Eligible" = device is on, deferrable, deadline > response_time_required.

    This value is reported to the Gridwise fleet aggregator, which uses it
    to size its bids in the reserve markets.
    """
    raise NotImplementedError


def compute_dispatch_revenue(
    instruction: VppDispatchInstruction,
    activated_kw: float,
    duration_hours: float,
) -> dict[str, float]:
    """
    Computes the revenue breakdown for a VPP dispatch event.

    REVENUE COMPONENTS:
      capacity_payment_eur:
        = instruction.capacity_payment_eur_kw × contracted_kw × duration_hours
        Paid for being available (pre-contracted), regardless of actual activation.

      activation_payment_eur:
        = instruction.activation_price_eur_kwh × activated_kw × duration_hours
        Paid only for energy actually delivered (shed or exported).

      household_share_eur:
        = (capacity_payment_eur + activation_payment_eur) × VPP_HOUSEHOLD_REVENUE_SHARE
        The household's 70% share.

    Returns: {"capacity": float, "activation": float, "household_total": float}
    """
    raise NotImplementedError


def is_eligible_for_dispatch(
    state: HomeState,
    instruction: VppDispatchInstruction,
) -> bool:
    """
    Returns True if this household can participate in the given VPP dispatch.

    ELIGIBILITY CRITERIA:
      EXPORT_POWER:
        - battery_soc > soc_min + 0.05 (some headroom above absolute minimum)
        - No active MANUAL_OFF on battery
        - Not currently in a critical EV deadline window

      ABSORB_LOAD:
        - battery_soc < soc_max - 0.05
        - Battery not at full charge
        - EV connected, or heat pump in a mode where pre-heating makes sense

      SHED_LOAD:
        - At least one device is ON that has a deadline > 2 hours away
        - Water heater temperature > 62°C (room to coast before legionella risk)
        - User has not opted out of VPP (user preference flag)

    If allowComfortFlex is False on the instruction, additional comfort
    restrictions apply: only shed loads that have max flexibility_score.
    """
    raise NotImplementedError
