"""
OMIE price route — GET /prices

Returns current and forecast electricity prices for Portugal.

When USE_MOCK_PRICES=true (env var), serves synthetic prices from mock_prices.py
instead of fetching live OMIE data. The mock endpoint accepts an optional `?t=`
query param (Unix ms) to serve prices for an accelerated simulation clock.

When USE_MOCK_PRICES=false (default), fetches real OMIE day-ahead data.
OMIE data source:
    Day-ahead prices published daily ~13:00–15:00 CET for the following 24 hours.
    Portuguese prices: CONCEPT == 'PRICE_PT', units €/MWh → converted to €/kWh.
    Library: OMIEData (pip install OMIEData)
"""

from __future__ import annotations

import datetime as dt
import logging
import os

from fastapi import APIRouter, HTTPException, Query
from zoneinfo import ZoneInfo

# from gridwise_engine.grid.grid import fetch_omie_prices, build_grid_signal, detect_peak_windows
from gridwise_engine.grid.mock_prices import generate_slots, annual_stats_check
from gridwise_engine.models.types import GridPriceSlot

log = logging.getLogger(__name__)

TZ_CET = ZoneInfo("Europe/Madrid")
TZ_PT  = ZoneInfo("Europe/Lisbon")

USE_MOCK_PRICES: bool = os.getenv("USE_MOCK_PRICES", "true").lower() in ("true", "1", "yes")

router = APIRouter()


def _today_and_tomorrow() -> tuple[dt.date, dt.date]:
    today = dt.datetime.now(tz=TZ_CET).date()
    return today, today + dt.timedelta(days=1)


def _detect_peak_windows(slots: list[GridPriceSlot]) -> list[dict]:
    if not slots:
        return []
    buy_prices = [s.buy_price for s in slots]
    threshold = sorted(buy_prices)[int(len(buy_prices) * 0.75)]  # 75th percentile
    peaks = []
    i = 0
    while i < len(slots):
        if slots[i].buy_price >= threshold:
            start = slots[i].start_ts
            while i < len(slots) and slots[i].buy_price >= threshold:
                i += 1
            peaks.append({"start_ts": start, "end_ts": slots[i - 1].end_ts})
        else:
            i += 1
    return peaks


@router.get("/")
async def get_prices(
    t: int | None = Query(default=None, description="Simulated time Unix ms (accelerated clock)")
) -> dict:
    """
    Returns 48 hours of price slots starting from now (or simulated time `t`).

    When USE_MOCK_PRICES=true, serves deterministic synthetic OMIE-like prices.
    Pass ?t=<unix_ms> to serve prices for a specific simulated timestamp (accelerated mode).
    """
    now_ms = t if t is not None else int(dt.datetime.now(tz=dt.timezone.utc).timestamp() * 1000)

    if USE_MOCK_PRICES:
        slots = generate_slots(sim_ts_ms=now_ms, hours=48)
        source = "MOCK_OMIE"
    else:
        # ── Live OMIE fetch (commented out during mock testing) ──────────────
        # today, tomorrow = _today_and_tomorrow()
        # try:
        #     slots = fetch_omie_prices(date_ini=today, date_end=tomorrow)
        # except Exception as exc:
        #     log.error("OMIE fetch failed: %s", exc)
        #     raise HTTPException(status_code=502, detail=f"Failed to fetch OMIE prices: {exc}") from exc
        # if not slots:
        #     raise HTTPException(status_code=503, detail="OMIE returned no price data for today")
        # source = "OMIE_CONFIRMED"
        raise HTTPException(status_code=503, detail="Live OMIE fetch disabled — set USE_MOCK_PRICES=true")

    peaks = _detect_peak_windows(slots)
    current_slot = next(
        (s for s in slots if s.start_ts <= now_ms < s.end_ts),
        slots[0],
    )

    return {
        "server_timestamp": now_ms,
        "slots": [s.model_dump() for s in slots],
        "peaks": peaks,
        "current_buy_price_eur_kwh": current_slot.buy_price,
        "current_sell_price_eur_kwh": current_slot.sell_price,
        "total_slots": len(slots),
        "source": source,
    }


@router.get("/today")
async def get_today_prices(
    t: int | None = Query(default=None, description="Simulated time Unix ms")
) -> dict:
    """Returns 24 hours of prices starting from the current day's midnight."""
    now_ms = t if t is not None else int(dt.datetime.now(tz=dt.timezone.utc).timestamp() * 1000)

    if USE_MOCK_PRICES:
        # Align to today's midnight in Lisbon time
        sim_dt = dt.datetime.fromtimestamp(now_ms / 1000, tz=TZ_PT)
        midnight = sim_dt.replace(hour=0, minute=0, second=0, microsecond=0)
        slots = generate_slots(sim_ts_ms=int(midnight.timestamp() * 1000), hours=24)
    else:
        raise HTTPException(status_code=503, detail="Live OMIE fetch disabled — set USE_MOCK_PRICES=true")

    peaks = _detect_peak_windows(slots)
    return {
        "date": str(dt.datetime.fromtimestamp(now_ms / 1000, tz=TZ_PT).date()),
        "slots": [s.model_dump() for s in slots],
        "peaks": peaks,
        "min_buy_price": min(s.buy_price for s in slots) if slots else None,
        "max_buy_price": max(s.buy_price for s in slots) if slots else None,
        "avg_buy_price": round(sum(s.buy_price for s in slots) / len(slots), 6) if slots else None,
        "source": "MOCK_OMIE" if USE_MOCK_PRICES else "OMIE_CONFIRMED",
    }


@router.get("/tomorrow")
async def get_tomorrow_prices(
    t: int | None = Query(default=None, description="Simulated time Unix ms")
) -> dict:
    """Returns 24 hours of prices for the next calendar day."""
    now_ms = t if t is not None else int(dt.datetime.now(tz=dt.timezone.utc).timestamp() * 1000)

    if USE_MOCK_PRICES:
        sim_dt = dt.datetime.fromtimestamp(now_ms / 1000, tz=TZ_PT)
        tomorrow_midnight = (sim_dt + dt.timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        slots = generate_slots(sim_ts_ms=int(tomorrow_midnight.timestamp() * 1000), hours=24)
    else:
        raise HTTPException(status_code=503, detail="Live OMIE fetch disabled — set USE_MOCK_PRICES=true")

    peaks = _detect_peak_windows(slots)
    return {
        "date": str((dt.datetime.fromtimestamp(now_ms / 1000, tz=TZ_PT) + dt.timedelta(days=1)).date()),
        "slots": [s.model_dump() for s in slots],
        "peaks": peaks,
        "min_buy_price": min(s.buy_price for s in slots) if slots else None,
        "max_buy_price": max(s.buy_price for s in slots) if slots else None,
        "avg_buy_price": round(sum(s.buy_price for s in slots) / len(slots), 6) if slots else None,
        "source": "MOCK_OMIE",
    }


@router.get("/stats")
async def get_mock_price_stats() -> dict:
    """Returns annual calibration statistics for the mock price generator."""
    if not USE_MOCK_PRICES:
        raise HTTPException(status_code=400, detail="Only available when USE_MOCK_PRICES=true")
    return {
        "targets": {
            "annual_mean_spot": 0.0663,
            "daily_range_mean": 0.0976,
            "daily_range_max": 0.2233,
            "daily_range_min": 0.0120,
        },
        "actual": annual_stats_check(),
    }
