"""
Mock OMIE Price Generator
═════════════════════════

Generates synthetic Portugal day-ahead electricity prices that statistically
match real OMIE historical data WITHOUT taxes (wholesale spot only):

  Annual mean spot price : €0.0663 / kWh  (OMIE wholesale, no taxes)
  Daily mean range       : €0.0976 / kWh  (mean of daily max−min spread)
  Max single-day range   : €0.2233 / kWh  (most volatile day in a year)
  Min single-day range   : €0.0120 / kWh  (flattest day in a year)

Model: mean-reverting Ornstein–Uhlenbeck process on top of a deterministic
intraday shape, with seasonal drift and stochastic daily volatility.

  price(h) = μ_season × shape(h) × σ_day + OU_noise(h)

  σ_day ~ LogNormal(μ_ln, s_ln)   — daily volatility scale
  μ_season = ANNUAL_MEAN × (1 + 0.20 × cos(2π(doy−15)/365))  — peaks January

Calibrated constants (determined by grid-search against annual_stats_check()):
  ANNUAL_MEAN_SPOT = 0.063   → annual mean ≈ 0.0663 after seasonal + clip bias
  DAILY_MEAN_SIGMA = 0.027   → log-normal mean σ_day (not the daily range itself)
  SIGMA_LN         = 0.80    → log-normal shape param (controls quiet vs. spike days)
  SHAPE_WEIGHT     = 2.0     → amplitude of intraday shape relative to σ_day
  OU_WEIGHT        = 0.50    → amplitude of OU noise relative to σ_day
  SIGMA_CAP        = 0.12    → hard cap on σ_day (prevents extreme outliers)

This module is self-contained — no external data download, no network calls.
It is seeded deterministically per calendar date so:
  - The same simulated day always produces the same prices (reproducible).
  - Consecutive simulated days vary naturally.

Usage:
    from gridwise_engine.grid.mock_prices import generate_slots
    slots = generate_slots(sim_ts_ms=1_700_000_000_000, hours=48)
    # returns list[GridPriceSlot] for the next `hours` starting at sim_ts_ms
"""

from __future__ import annotations

import datetime as dt
import hashlib
import math
import struct
from zoneinfo import ZoneInfo

from gridwise_engine.models.types import GridPriceSlot

# ── Market constants (WITHOUT taxes — wholesale OMIE only) ────────────────────

DISTRIBUTOR_MARGIN   = 0.0690   # €/kWh  (added on buy side only, constant)
SELL_FRACTION        = 0.90     # export price = spot × 0.90 (no margin)

# ── Calibrated model parameters ───────────────────────────────────────────────
# Grid-searched to reproduce OMIE statistics (see docstring for targets).

ANNUAL_MEAN_SPOT     = 0.063    # €/kWh  base annual mean fed to seasonal model
DAILY_MEAN_SIGMA     = 0.027    # log-normal mean of daily volatility σ_day
SIGMA_LN             = 0.80     # log-normal shape (higher → more quiet/spike days)
SHAPE_WEIGHT         = 2.0      # intraday shape amplitude multiplier
OU_WEIGHT            = 0.50     # OU noise amplitude multiplier
SIGMA_CAP            = 0.12     # hard cap on σ_day to prevent extreme outliers

# ── Intraday shape (normalised — sums to ≈ 0 across 24h) ─────────────────────
# Derived from average OMIE PT hourly patterns:
#   cheap: 01–06h (overnight)
#   peak1: 09–11h (morning industry)
#   valley: 14–16h (midday solar glut)
#   peak2: 19–21h (evening demand)
_RAW_SHAPE = [
    -0.55, -0.70, -0.80, -0.85, -0.82, -0.65,  # 00–05  overnight trough
    -0.30, +0.10, +0.55, +0.90, +1.00, +0.80,  # 06–11  morning ramp + peak
    +0.50, +0.20, -0.10, -0.20, +0.10, +0.45,  # 12–17  solar valley + recovery
    +0.85, +1.00, +0.95, +0.70, +0.30, -0.10,  # 18–23  evening peak + decline
]
_shape_mean = sum(_RAW_SHAPE) / 24
INTRADAY_SHAPE = [v - _shape_mean for v in _RAW_SHAPE]  # zero-mean

# ── Seasonal drift — prices peak in winter (higher heating demand) ────────────
# Expressed as fraction of annual mean: ranges ±20%
def _seasonal_factor(day_of_year: int) -> float:
    """Returns a multiplier 0.80–1.20 based on month (peaks Jan, trough Jul)."""
    # Cosine with period 365 days, peak at day 15 (mid-January)
    angle = 2 * math.pi * (day_of_year - 15) / 365
    return 1.0 + 0.20 * math.cos(angle)


# ── Deterministic pseudo-random from date seed ───────────────────────────────

def _day_rng(date: dt.date, extra_seed: int = 0) -> "SimpleRng":
    """Returns a seeded RNG for a specific date, reproducible across runs."""
    raw = f"{date.isoformat()}-{extra_seed}".encode()
    seed_bytes = hashlib.sha256(raw).digest()[:8]
    seed_int = struct.unpack("<Q", seed_bytes)[0]
    return SimpleRng(seed_int)


class SimpleRng:
    """
    Fast, deterministic pseudo-random number generator (xorshift64).
    Does not use Python's global random state — fully isolated.
    """
    __slots__ = ("_s",)

    def __init__(self, seed: int) -> None:
        self._s = seed ^ 0x9E3779B97F4A7C15

    def _next(self) -> int:
        x = self._s
        x ^= (x << 13) & 0xFFFF_FFFF_FFFF_FFFF
        x ^= (x >> 7)
        x ^= (x << 17) & 0xFFFF_FFFF_FFFF_FFFF
        self._s = x & 0xFFFF_FFFF_FFFF_FFFF
        return self._s

    def uniform(self, lo: float = 0.0, hi: float = 1.0) -> float:
        return lo + (self._next() / 0xFFFF_FFFF_FFFF_FFFF) * (hi - lo)

    def normal(self, mu: float = 0.0, sigma: float = 1.0) -> float:
        """Box–Muller transform."""
        u1 = max(1e-15, self.uniform())
        u2 = self.uniform()
        z = math.sqrt(-2.0 * math.log(u1)) * math.cos(2 * math.pi * u2)
        return mu + sigma * z


# ── Daily volatility sampler ──────────────────────────────────────────────────

def _daily_sigma(date: dt.date) -> float:
    """
    Sample the intraday volatility scale σ_day for a given date.
    Follows LogNormal(μ_ln, SIGMA_LN) with mean = DAILY_MEAN_SIGMA.
    Wide spread (SIGMA_LN=0.80) produces realistic mix of quiet/volatile days.
    """
    mu_ln = math.log(DAILY_MEAN_SIGMA) - 0.5 * SIGMA_LN ** 2
    rng = _day_rng(date, extra_seed=1)
    raw = math.exp(mu_ln + SIGMA_LN * rng.normal())
    return max(0.001, min(SIGMA_CAP, raw))


# ── OU noise for hourly auto-correlation ─────────────────────────────────────

def _ou_process(n: int, theta: float, sigma_ou: float, rng: SimpleRng) -> list[float]:
    """
    Ornstein–Uhlenbeck process: dX = -θ X dt + σ dW
    Discretised at dt=1 (one hour).
    theta ≈ 0.4 gives ~2–3h auto-correlation length.
    """
    x = 0.0
    result = []
    for _ in range(n):
        x = x * math.exp(-theta) + sigma_ou * rng.normal()
        result.append(x)
    return result


# ── Core price generator for one day ─────────────────────────────────────────

def _hourly_spot_prices(date: dt.date) -> list[float]:
    """
    Returns 24 hourly OMIE spot prices (€/kWh, no taxes) for the given date.
    Prices are always ≥ 0 (OMIE can go slightly negative but we floor at 0).
    """
    doy = date.timetuple().tm_yday
    season = _seasonal_factor(doy)
    mu_today = ANNUAL_MEAN_SPOT * season         # today's mean level
    sigma_today = _daily_sigma(date)             # today's σ_day scale

    rng = _day_rng(date, extra_seed=0)
    ou = _ou_process(24, theta=0.5, sigma_ou=sigma_today * OU_WEIGHT, rng=rng)

    prices = []
    for h in range(24):
        shape_contrib = INTRADAY_SHAPE[h] * sigma_today * SHAPE_WEIGHT
        spot = mu_today + shape_contrib + ou[h]
        # Floor at 0, cap at 4× annual mean (extreme spike protection)
        spot = max(0.0, min(ANNUAL_MEAN_SPOT * 4.0, spot))
        prices.append(round(spot, 6))

    return prices


# ── Public API ────────────────────────────────────────────────────────────────

TZ_PT = ZoneInfo("Europe/Lisbon")


def generate_slots(sim_ts_ms: int, hours: int = 48) -> list[GridPriceSlot]:
    """
    Generate `hours` hourly price slots starting from the wall-clock hour
    that contains sim_ts_ms.

    Args:
        sim_ts_ms: Simulated current time (Unix ms).  The caller controls this —
                   in accelerated mode the watch script passes a fast-moving clock.
        hours:     How many hourly slots to generate (default 48 = 2 days ahead).

    Returns:
        list[GridPriceSlot] sorted by start_ts ascending.  Each slot is 1 hour.
        buy_price  = spot + DISTRIBUTOR_MARGIN
        sell_price = spot × SELL_FRACTION
    """
    # Align to the start of the current hour in Lisbon local time
    sim_dt = dt.datetime.fromtimestamp(sim_ts_ms / 1000, tz=TZ_PT)
    hour_start = sim_dt.replace(minute=0, second=0, microsecond=0)

    # Pre-compute spot prices for any dates we'll need (up to 3 days)
    spot_cache: dict[dt.date, list[float]] = {}

    def _spot_for(d: dt.date) -> list[float]:
        if d not in spot_cache:
            spot_cache[d] = _hourly_spot_prices(d)
        return spot_cache[d]

    slots: list[GridPriceSlot] = []
    for i in range(hours):
        slot_start_dt = hour_start + dt.timedelta(hours=i)
        slot_end_dt   = slot_start_dt + dt.timedelta(hours=1)
        date          = slot_start_dt.date()
        hour_idx      = slot_start_dt.hour   # 0–23

        spot = _spot_for(date)[hour_idx]
        buy  = round(spot + DISTRIBUTOR_MARGIN, 6)
        sell = round(spot * SELL_FRACTION, 6)

        start_ts = int(slot_start_dt.timestamp() * 1000)
        end_ts   = int(slot_end_dt.timestamp()   * 1000)

        slots.append(GridPriceSlot(
            start_ts=start_ts,
            end_ts=end_ts,
            buy_price=buy,
            sell_price=sell,
            is_forecast=False,
        ))

    return slots


def annual_stats_check() -> dict:
    """
    Compute actual statistics across a full simulated year.
    Useful to verify calibration. Call once from a script, not in hot path.

    Targets:
      annual_mean_spot  ≈ 0.0663  €/kWh
      daily_range_mean  ≈ 0.0976  €/kWh  (mean of daily max−min spread)
      daily_range_max   ≈ 0.2233  €/kWh  (worst day in year)
      daily_range_min   ≈ 0.0120  €/kWh  (flattest day in year)
    """
    import statistics
    base = dt.date(2025, 1, 1)
    all_spots: list[float] = []
    daily_stds: list[float] = []
    daily_ranges: list[float] = []

    for d in range(365):
        date = base + dt.timedelta(days=d)
        prices = _hourly_spot_prices(date)
        all_spots.extend(prices)
        daily_stds.append(statistics.stdev(prices))
        daily_ranges.append(max(prices) - min(prices))

    return {
        "annual_mean_spot": round(statistics.mean(all_spots), 5),
        "annual_std_spot":  round(statistics.stdev(all_spots), 5),
        "daily_range_mean": round(statistics.mean(daily_ranges), 5),
        "daily_range_max":  round(max(daily_ranges), 5),
        "daily_range_min":  round(min(daily_ranges), 5),
        "daily_vol_mean":   round(statistics.mean(daily_stds), 5),
    }
