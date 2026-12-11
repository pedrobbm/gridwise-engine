"""
USER PREFERENCE LEARNING — THE COMFORT INTELLIGENCE LAYER
══════════════════════════════════════════════════════════

This is the most critical module for user satisfaction.
An optimizer that ignores user preferences is just an energy arbitrage bot.
This module is what makes Gridwise feel like it "knows you."

The fundamental insight: USER CONVENIENCE IS ABOUT ACCURATE PREDICTION.
The system only ever annoys a user when it fails to predict what they need.
Therefore, the solution to "always convenient" is "always accurate prediction."

─── THE COMFORT ENVELOPE CONCEPT ────────────────────────────────────────────

We do NOT use hard schedules ("EV must be at 80% by 7:00am").
Hard schedules are brittle: the user sleeps in on Saturday and now the
system charged the EV from midnight to 4am for nothing.

Instead we model a PROBABILITY DISTRIBUTION of when the user needs each outcome.

Example for a working professional:
  "When do they need the EV charged?"

  Monday distribution:
    P5:  06:45 (earliest departure, e.g. early meeting)
    P50: 07:30 (typical departure)
    P95: 08:45 (latest departure before they consider it late)

  The optimizer uses P5 as the deadline:
    "Guarantee 80% SoC by 06:45 on Mondays"

  This means on 95% of Mondays, the car is ready before they leave.
  On 5% of days, a very early departure might catch the car at 75% SoC.
  If this happens and the user overrides, the P5 shifts earlier.

  WHY P5 AND NOT P1?
  Using P1 (nearly worst-case) is too conservative — it would charge the EV
  from midnight "just in case" even when prices are high.
  P5 is a reasonable balance: 95% reliability while still allowing optimisation.
  The user can configure their risk tolerance (95% vs 99%) in the UI.

─── LEARNING FROM OVERRIDES ─────────────────────────────────────────────────

Every time the user manually changes a device's state, it's a training signal.

TAXONOMY OF OVERRIDE EVENTS:

  COMFORT_OVERRIDE: User turned a device ON that the system had OFF.
    Signal: "System was too conservative. Either deadline was too late,
             or minimum outcome was too low."
    Action:
      - Record (timestamp, device, current_outcome) as a new sample
      - Shift the P5 deadline earlier by the gap between the deadline and this event
      - Reduce device's flexibility_score by COMFORT_OVERRIDE_PENALTY

  CANCEL_OVERRIDE: User turned a device OFF that the system had ON.
    Signal: "System ran the device when the user didn't want it."
    Possible causes:
      a) Device ran at an inconvenient time (noise, thermal comfort)
      b) User doesn't need the outcome today (EV isn't going anywhere)
    Action:
      - Record the cancellation context (time of day, day of week)
      - If repeated: add a "do not run" window to the device's constraints
      - Increase flexibility_score (user willing to delay further)

  MANUAL_SCHEDULE: User explicitly set a schedule.
    Signal: Strong preference — use this time.
    Action:
      - Treat as a high-confidence sample for the distribution
      - Weight this sample 3× more than inferred samples

  MANUAL_SETPOINT: User changed a target (e.g. raised EV target from 80% to 95%).
    Signal: User's minimum outcome is higher than we assumed.
    Action: Update minimum outcome target for this device

─── BAYESIAN UPDATE MECHANISM ────────────────────────────────────────────────

We model each device's outcome distribution as a Gaussian over time-of-day.
  Prior: normal distribution centred on the initial default (e.g. 7:30am)
  with a wide standard deviation (±2h) during cold start.

Each new sample (observed departure time, observed usage time) is incorporated:

  Bayesian update for Gaussian mean:
    μ_posterior = (σ²_likelihood × μ_prior + σ²_prior × x_observed)
                / (σ²_prior + σ²_likelihood)
    σ²_posterior = (σ²_prior × σ²_likelihood) / (σ²_prior + σ²_likelihood)

Where σ²_likelihood = assumed measurement noise (~15 min² for EV departure times)

RECENCY WEIGHTING: samples decay with age.
  weight(sample) = exp(-λ × days_since_sample)
  λ = 0.05 → half-weight after ~14 days

This means recent behaviour matters more than old behaviour.
If a user changes jobs and starts commuting at 6:30am instead of 8:00am,
the model adapts in 2–3 weeks, not months.

SEPARATE DISTRIBUTIONS PER DAY OF WEEK:
Weekend departures are completely different from weekday departures.
We maintain 7 separate distributions (Monday–Sunday) per device.
Early on (few samples), weekend distributions share weight from weekday distributions.

─── IMPLICIT CONFIRMATION SIGNALS ───────────────────────────────────────────

We don't just learn from overrides (negative feedback).
We also learn from the ABSENCE of overrides (positive feedback).

If the system scheduled the EV to charge from 01:00–04:00, and the user
left at 07:30 with 83% SoC and did NOT override anything:
  → This is a confirmation: the system's prediction was correct.
  → Add 07:30 as a departure time sample (inferred from plug-out event).
  → Slightly increase flexibility_score (system can be more aggressive next time).

Implicit signals are weighted 0.5× compared to explicit overrides,
because the absence of an override could mean the user was satisfied,
or simply didn't notice / didn't bother.

─── COLD START PROBLEM ───────────────────────────────────────────────────────

A new user has zero historical data. The system must default to safe behaviours.

COLD START PROTOCOL (first MIN_CALIBRATION_DAYS days):
  1. Use conservative defaults for all deadlines (P1 instead of P5)
  2. Use minimum flexibility scores (prioritise running devices when needed)
  3. Present "learning mode" UI: show the user what the system is learning
  4. Ask for explicit input on key parameters (EV departure time, home temperature preference)
     These explicit inputs are treated as high-confidence priors.
  5. After MIN_CALIBRATION_DAYS, transition to normal operation
     (exit cold start, switch from P1 to P5 deadlines)

MIN_CALIBRATION_DAYS = 14 (two weeks)
  After 14 days, there are at least 2 samples per day-of-week pattern.
  Distributions aren't perfect but are much better than defaults.

─── LIFESTYLE CLUSTERING ─────────────────────────────────────────────────────

Beyond individual device preferences, we learn lifestyle patterns:

  OCCUPANCY PATTERN: when is the home occupied?
    Derived from: device activity, EV plug events, HVAC thermostat changes
    If house is empty 09:00–17:00: more aggressive optimisation possible (less comfort risk)

  WEEKEND PATTERN: does behaviour change on weekends?
    Detected from: weekend vs weekday departure times, TV/appliance usage

  HOLIDAY DETECTION: is this a holiday period?
    Heuristic: if weekday behaviour matches weekend pattern for 2+ days → holiday mode
    In holiday mode: use weekend distributions, be more conservative

─── COMFORT BUDGET ───────────────────────────────────────────────────────────

Not every optimisation decision is noticed by the user. Most aren't.
But if we make multiple imperfect decisions per day, the accumulated
annoyance can cause the user to distrust the system.

COMFORT BUDGET: the maximum "annoyance events" per week the system targets.
Estimated from: weekly_overrides / total_decisions × 100 (override rate %)

Target: override_rate < 2% (less than 1 override per 50 optimizer actions)

If override_rate > 5%: the system is being too aggressive. Automatically:
  - Reduce all flexibility scores by 10%
  - Send a learning signal to the learning module (acceleration trigger)
  - Optionally notify the user: "Still learning your preferences — we'll improve."

─── CONNECTIONS ─────────────────────────────────────────────────────────────

Used by: optimizer.py (deadlines, min outcomes, flexibility scores)
         learning.py (override events feed back here)
Uses: models/types.py (UserPreferenceModel, OutcomeDistribution, OverrideEvent)
"""

from __future__ import annotations

from gridwise_engine.models.types import (
    OutcomeDistribution,
    OverrideEvent,
    UserPreferenceModel,
)

# ─── Constants ───────────────────────────────────────────────────────────────

# Days of data required before exiting cold start
MIN_CALIBRATION_DAYS: int = 14

# Confidence percentile used for device deadline (5 = P5 = conservative deadline)
DEFAULT_DEADLINE_PERCENTILE: int = 5

# Sample recency decay constant (larger = faster decay = more recency bias)
RECENCY_DECAY_LAMBDA: float = 0.05

# Weight of explicit override samples vs implicit confirmation samples
EXPLICIT_SAMPLE_WEIGHT: float = 1.0
IMPLICIT_SAMPLE_WEIGHT: float = 0.5

# Override penalty applied to flexibility score after COMFORT_OVERRIDE
COMFORT_OVERRIDE_PENALTY: float = 0.05

# Weekly override rate above which the system auto-reduces aggressiveness
OVERRIDE_RATE_ALERT_THRESHOLD: float = 0.05

# ─── Model initialisation ─────────────────────────────────────────────────────


def create_initial_user_model(
    household_id: str,
    device_ids: list[str],
) -> UserPreferenceModel:
    """
    Create a new UserPreferenceModel for a household with no history.

    Sets is_in_cold_start = True, populates conservative defaults for all devices,
    and initialises empty OutcomeDistributions for each device × day-of-week.

    The cold start prior for EV departure time is a Gaussian centred on 08:00
    with σ = 120 min (very wide — we know almost nothing).
    As samples accumulate, σ narrows and the mean shifts to the learned value.
    """
    raise NotImplementedError


# ─── Distribution inference ───────────────────────────────────────────────────


def get_device_deadline(
    model: UserPreferenceModel,
    device_id: str,
    day_of_week: int,
    now: int,
) -> dict[str, float | int]:
    """
    Derive the optimizer deadline for a device on a given day of week.

    Returns a dict with keys: deadline_ts (int), confidence (float 0–1)

    ALGORITHM:
      1. Find OutcomeDistribution for (device_id, day_of_week)
      2. If is_calibrated: return percentile(samples, DEFAULT_DEADLINE_PERCENTILE)
      3. If not calibrated: interpolate from related distributions:
         - Weight weekday distributions by recency and similarity
         - Use μ - 2σ as cold-start conservative estimate
    """
    raise NotImplementedError


def get_minimum_outcome(
    model: UserPreferenceModel,
    device_id: str,
    device_type: str,
) -> float:
    """
    Get the learned minimum acceptable outcome for a device.

    For EV: minimum SoC fraction (e.g. 0.80)
    For water heater: minimum temperature (°C)

    During cold start: returns conservative default (EV: 0.80, water: 65°C)
    After learning: returns the P10 of observed outcomes
      (user was satisfied with this outcome 90% of the time — safe minimum)
    """
    raise NotImplementedError


# ─── Learning from observations ───────────────────────────────────────────────


def process_override_event(
    model: UserPreferenceModel,
    event: OverrideEvent,
) -> UserPreferenceModel:
    """
    Process an override event and update the user model.

    This is the primary learning signal.

    ALGORITHM:
      1. Classify override type (COMFORT_OVERRIDE / CANCEL_OVERRIDE / etc.)
      2. If COMFORT_OVERRIDE:
         a. The user needed the device at override_time with the current outcome level
         b. Add (override_time, current_outcome) as a high-weight sample
         c. Shift P5 deadline earlier: new_p5 = min(old_p5, override_time - DEADLINE_BUFFER)
         d. Reduce flexibility_score by COMFORT_OVERRIDE_PENALTY
      3. If CANCEL_OVERRIDE:
         a. Record context (time, day, device state) as a "do not run here" sample
         b. Increase flexibility_score
      4. Recompute distribution statistics (mean, stddev, percentiles)
      5. Check if cold start should be exited (sample_count >= MIN_CALIBRATION_DAYS × 1)
    """
    raise NotImplementedError


def add_implicit_confirmation(
    model: UserPreferenceModel,
    device_id: str,
    outcome_time_ts: int,
    outcome_value: float,
) -> UserPreferenceModel:
    """
    Add an implicit confirmation sample — the user did NOT override, and we
    infer their satisfaction from the outcome.

    Called when:
      - EV was unplugged (infer departure time from plug-out event)
      - Heating cycle completed and user didn't adjust temperature
      - Hot water was used and user didn't reduce thermostat

    ALGORITHM:
      1. Infer the outcome at the relevant timestamp
         (EV: SoC at plug-out time; HVAC: indoor temp at wake-up)
      2. Add as a sample with weight = IMPLICIT_SAMPLE_WEIGHT
      3. Recompute distribution statistics

    Over time, implicit confirmations are the primary driver of model refinement
    because they occur far more often than overrides.
    """
    raise NotImplementedError


def recompute_distribution_stats(
    dist: OutcomeDistribution,
    now: int,
) -> OutcomeDistribution:
    """
    Recompute the statistics for an OutcomeDistribution from its samples.

    ALGORITHM:
      1. Apply recency weights: w_i = exp(-λ × days_since_sample_i)
      2. Normalise weights to sum to 1
      3. Compute weighted mean: μ = Σ(w_i × x_i)
      4. Compute weighted variance: σ² = Σ(w_i × (x_i - μ)²)
      5. Compute P5 and P95 by sorting weighted samples and interpolating
      6. Update is_calibrated: True if effective sample count ≥ 7
         (effective_n = (Σ w_i)² / Σ w_i² — standard formula for weighted samples)
    """
    raise NotImplementedError


# ─── Lifestyle inference ──────────────────────────────────────────────────────


def detect_holiday_mode(
    model: UserPreferenceModel,
    recent_activity_pattern: list[float],
) -> bool:
    """
    Detect whether the household is currently in holiday mode.

    HEURISTIC:
      holiday = (weekday_behaviour_matches_weekend_pattern for 2+ consecutive weekdays)

    Comparison metric: compare today's device activity pattern to the learned
    weekend pattern using cosine similarity on the hourly usage vector.

    If similarity > 0.85 for 2+ consecutive weekdays: holiday mode active.

    During holiday mode:
      - Use weekend OutcomeDistributions instead of weekday
      - Increase conservatism (user may have atypical schedule)
    """
    raise NotImplementedError


def infer_low_occupancy_windows(
    model: UserPreferenceModel,
    recent_events: list[dict[str, int | str]],
) -> list[dict[str, int]]:
    """
    Identify low-occupancy windows from device activity history.

    LOW OCCUPANCY HEURISTICS:
      - EV plugged out and not yet returned
      - No thermostat adjustments for > 4h during daytime
      - No device activity matching typical home-occupancy patterns

    Returns list of dicts with keys: day_of_week, start_minute, end_minute
    representing time windows where optimisation can be more aggressive
    (no one is home to be affected by thermal coast, noise, etc.)
    """
    raise NotImplementedError


# ─── Comfort budget monitoring ────────────────────────────────────────────────


def check_comfort_budget(
    model: UserPreferenceModel,
    recent_overrides: list[OverrideEvent],
    recent_decision_count: int,
) -> dict[str, float | bool | str]:
    """
    Compute the current override rate and determine if the system is too aggressive.

    override_rate = (overrides in last 7 days) / (optimizer decisions in last 7 days)

    Returns a dict with keys:
      override_rate (float)
      is_alert (bool): True if override_rate > OVERRIDE_RATE_ALERT_THRESHOLD
      is_trending_better (bool): True if override rate is declining
      recommended_action (str): 'REDUCE_AGGRESSIVENESS' | 'NO_ACTION' | 'REQUEST_USER_FEEDBACK'

    If override_rate > OVERRIDE_RATE_ALERT_THRESHOLD:
      Return is_alert = True, recommended_action = 'REDUCE_AGGRESSIVENESS'

    Also checks: is the override rate improving (trending down)?
      If yes: model is learning, no action needed
      If no (flat or increasing): escalate, may need user intervention
    """
    raise NotImplementedError
