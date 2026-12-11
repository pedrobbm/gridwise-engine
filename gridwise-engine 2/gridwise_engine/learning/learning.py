"""
THE ADAPTIVE LEARNING SYSTEM
══════════════════════════════

This is the module that makes Gridwise smarter over time.
Every prediction the system makes, every decision it takes,
every time the user overrides it — all of this is recorded and
used to continuously improve future decisions.

The core philosophy: EVERY ERROR IS INFORMATION.
A system that doesn't learn from its mistakes will make the same mistake forever.
A system that learns from mistakes compounds its improvements over time.

─── THE LEARNING LOOP ───────────────────────────────────────────────────────

The learning loop runs continuously:

  PREDICT → ACT → OBSERVE → COMPUTE REGRET → UPDATE MODEL → PREDICT...

In detail:

  1. PREDICT (optimizer.py)
     Given current state and forecasts, produce a 24–48h schedule.
     Record the prediction as an OptimizationRecord with plan.

  2. ACT (orchestrator executes the schedule)
     Devices are commanded. Battery is charged/discharged. Energy flows.

  3. OBSERVE (after the horizon elapses)
     Record actual outcomes: solar kWh, grid import/export kWh, total cost,
     user overrides, device actual run times.

  4. COMPUTE REGRET
     Regret = actual_cost - oracle_cost
     oracle_cost = what a perfect clairvoyant optimizer would have achieved
                   (computed in hindsight using actual solar and prices)

  5. UPDATE MODEL
     a. Solar forecast model: adjust calibration factors based on forecast error
     b. Price forecast model: update weights based on price prediction error
     c. Baseload model: update daily profile based on actual consumption
     d. User model: process override events (delegated to user_model.py)
     e. Device models: update thermal constants from observed behaviour

─── REGRET MINIMISATION ─────────────────────────────────────────────────────

"Regret" is a formal concept from online learning theory.
It measures how much worse our decisions were compared to the optimal decision
we would have made with perfect hindsight knowledge.

COMPUTING ORACLE COST:
The oracle optimizer is run AFTER the fact with actual (not forecasted) values:
  - Actual solar production (from inverter logs)
  - Actual grid prices (from confirmed settlement data)
  - Actual household consumption (from smart meter)
  - No comfort violations (oracle assumed perfect knowledge of user schedule)

oracle_cost = run_optimizer(actual_solar, actual_prices, actual_consumption)

This gives us a lower bound on achievable cost for that day.
Our regret = actual_cost - oracle_cost.

TARGET: regret < 10% of oracle cost on a rolling 30-day average.
(We're within 10% of the perfect decision on average.)

HIGH REGRET TRIGGERS:
  If regret > 20% for 3 consecutive days: something is systematically wrong.
  Likely cause: poor solar forecast, changed user behaviour, battery degradation.
  Action: trigger accelerated learning, flag for review.

─── ONLINE LEARNING (continuous, per-event) ─────────────────────────────────

Small model updates happen immediately when data arrives.
Uses stochastic gradient descent (SGD) style updates.

SOLAR CALIBRATION (online):
  calibration_factor += learning_rate × (actual_kwh - forecast_kwh) / forecast_kwh
  learning_rate = 0.01 (small, prevents overreaction to single data points)

BASELOAD PROFILE (online):
  For each hour h and day-of-week d:
  baseload_profile[d][h] += α × (actual_baseload - baseload_profile[d][h])
  α = 0.05 (exponential moving average, fast enough to track gradual changes)

PRICE FORECAST (online):
  The price forecast model's feature weights are updated using gradient descent
  on the squared prediction error:
  w_i += learning_rate × error × feature_i

─── BATCH RETRAINING (weekly, full history) ─────────────────────────────────

Once per week (Sunday midnight local time), a full retraining pass is run on the
complete history window (last 90 days).

This is more expensive but finds systematic patterns the online updater might miss:
  - Seasonal trends (summer solar is higher, winter evenings are expensive)
  - User behaviour shifts (new job, new family member, new device)
  - Battery degradation trend (gradual SoH decline)

BATCH RETRAINING PROCEDURE:
  1. Pull all OptimizationRecord[] from the last 90 days
  2. For each record with actual_outcome filled:
     a. Recompute oracle cost
     b. Extract features and targets for all forecast types
  3. Fit new model parameters using least-squares regression
  4. Validate on held-out last 7 days (shouldn't be in training set)
  5. If validation RMSE < current model RMSE: replace model
  6. If validation RMSE > current RMSE × 1.2: something is wrong, keep old model and flag

─── EXPLORATION VS EXPLOITATION ─────────────────────────────────────────────

A learning system that always exploits its current best model will never
discover if there's a better strategy. We use ε-greedy exploration:

  With probability ε: try a slightly different schedule (exploration)
  With probability (1 - ε): use the current optimal schedule (exploitation)

ε starts at 0.10 (10% exploration) and decays over time:
  ε(t) = max(ε_min, ε_0 × decay_rate^t_weeks)
  ε_0 = 0.10, decay_rate = 0.95, ε_min = 0.01
  → After 6 months (~26 weeks): ε ≈ 0.02 (nearly always exploiting)

EXPLORATION CONSTRAINTS:
  1. Never explore with critical safety constraints (legionella temp, min EV SoC)
  2. Exploration variations must stay within the comfort envelope
  3. Only explore one device per day (don't make everything suboptimal at once)
  4. Prefer exploration during low-cost hours (exploration mistakes cost less)

WHAT TO EXPLORE:
  - Try a device start time 30 min earlier or later than optimal
  - Try a different battery charge/discharge rate
  - Try a slightly different export threshold

─── DRIFT DETECTION ─────────────────────────────────────────────────────────

The environment changes over time. A model trained 3 months ago may be
wrong today if:
  - User's schedule changed (new job, new baby, etc.)
  - Battery degraded significantly
  - Solar panels are now partially shaded (tree grew, building constructed)
  - Grid tariff structure changed

DRIFT DETECTION ALGORITHM (CUSUM — Cumulative Sum):

  For each forecast type (solar, price, baseload):
    e_t = actual_t - forecast_t  (prediction error at time t)
    S_t = max(0, S_{t-1} + e_t - k)  (CUSUM statistic)
    where k = allowable slack (typically 0.5 × historical_std)

  If S_t > threshold_h: DRIFT DETECTED
    (S has accumulated enough consecutive errors to indicate a systematic shift)

RESPONSE TO DRIFT:
  MILD drift (S_t between h and 2h): accelerate online learning (double α)
  SEVERE drift (S_t > 2h): reset the affected model's prior, retrain from last 30 days only
  UNKNOWN drift (multiple systems drift simultaneously): flag for user review
    ("Something has changed significantly in your home's energy behaviour.
     Gridwise is recalibrating. It may be less optimal for the next 3–5 days.")

─── FEATURE IMPORTANCE TRACKING ─────────────────────────────────────────────

Different homes have different dominant sources of uncertainty:
  Home A: large solar array → solar forecast accuracy is the #1 driver of performance
  Home B: small solar, big EV → EV schedule is the #1 driver
  Home C: industrial location → grid price spikes dominate

We track feature importance using permutation importance:
  For each feature f:
    importance(f) = increase in regret when feature f is shuffled
  (A feature is important if randomly shuffling it makes the model much worse)

This runs during batch retraining. Results are:
  1. Used to allocate learning effort (spend more on high-importance features)
  2. Shown in the Insights UI ("For your home, solar forecast accuracy matters most")
  3. Used to prioritise which API integrations to recommend

─── MODEL INTERPRETABILITY ───────────────────────────────────────────────────

Every learned parameter should be explainable.

EXAMPLES:
  "We've learned you leave on weekdays between 07:15 and 07:45, most often at 07:30."
  "Your heat pump is 3.8× more efficient than resistive heating at current temperatures."
  "Your solar forecast has been accurate to within 0.8 kWh per hour this week."
  "Your battery costs €0.12/kWh to use — grid arbitrage is profitable when the
   peak/off-peak price difference exceeds this."

The explainer module (explainer.py) translates model state into these sentences.

─── CONNECTIONS ─────────────────────────────────────────────────────────────

Used by: orchestrator.py (triggers online update on each tick)
         orchestrator.py (triggers batch retraining weekly)
Uses: models/types.py (OptimizationRecord, DriftSignal, OverrideEvent)
      user_model.py (process_override_event, add_implicit_confirmation)
      solar.py (update_forecast_accuracy)
"""

from __future__ import annotations

# TODO: pip install numpy scipy scikit-learn
# import numpy as np
# from sklearn.linear_model import Ridge

from gridwise_engine.models.types import (
    DriftSignal,
    HomeState,
    OptimizationRecord,
    OptimizationResult,
    OverrideEvent,
    UserPreferenceModel,
)

# ─── Constants ───────────────────────────────────────────────────────────────

# Online learning rate for solar calibration factor
SOLAR_LEARNING_RATE: float = 0.01

# Online learning rate for baseload exponential moving average
BASELOAD_EMA_ALPHA: float = 0.05

# Online learning rate for price forecast weights
PRICE_LEARNING_RATE: float = 0.005

# Initial exploration rate
EPSILON_INITIAL: float = 0.10

# Exploration rate minimum (never go fully greedy)
EPSILON_MIN: float = 0.01

# Weekly decay factor for exploration rate
EPSILON_DECAY: float = 0.95

# CUSUM allowable slack (multiples of historical std)
CUSUM_SLACK_MULTIPLIER: float = 0.5

# CUSUM threshold for mild drift detection
CUSUM_MILD_THRESHOLD: float = 4.0

# CUSUM threshold for severe drift detection
CUSUM_SEVERE_THRESHOLD: float = 8.0

# Target maximum regret as fraction of oracle cost (rolling 30-day)
TARGET_MAX_REGRET_FRACTION: float = 0.10

# Retraining history window (days)
RETRAINING_WINDOW_DAYS: int = 90

# ─── Regret computation ───────────────────────────────────────────────────────


def record_actual_outcome(
    record: OptimizationRecord,
    actual_solar_kwh: list[float],
    actual_prices: list[float],
    actual_consumption_kwh: list[float],
    overrides: list[OverrideEvent],
) -> OptimizationRecord:
    """
    Record the actual outcome of an optimisation plan after the horizon has elapsed.

    Called once per optimisation horizon (every 24–36h) when actual data is available.

    ALGORITHM:
      1. Retrieve the OptimizationRecord for this plan
      2. Pull actual solar, prices, and consumption from telemetry logs
      3. Run the oracle optimizer with these actual values
      4. Compute regret = actual_cost - oracle_cost
      5. Store actual_outcome on the record
      6. Trigger online learning updates

    The oracle optimizer call reuses the same optimizer module but with:
      - actual_solar instead of forecasted_solar
      - actual_prices instead of forecasted_prices
      - actual_baseload instead of forecasted_baseload
      - actual_user_events instead of predicted deadlines
    """
    raise NotImplementedError


def compute_oracle_cost(
    state: HomeState,
    actual_solar: list[float],
    actual_prices: list[float],
    actual_baseload: list[float],
) -> float:
    """
    Compute the oracle cost: what the best possible plan would have achieved
    with perfect hindsight knowledge.

    This is the lower bound on cost — no real system can achieve this in practice
    because it requires knowing the future perfectly.

    Used purely as a reference point for measuring regret.

    ALGORITHM:
      Run optimize() with:
        - actual solar values (no uncertainty)
        - actual prices (no uncertainty)
        - actual baseload (no uncertainty)
        - all comfort constraints satisfied (oracle knew user schedule perfectly)
      Return the resulting total cost.
    """
    raise NotImplementedError


# ─── Online learning ──────────────────────────────────────────────────────────


def perform_online_update(
    record: OptimizationRecord,
    current_models: dict[str, object],
) -> dict[str, object]:
    """
    Perform an online update to all model parameters after each optimisation horizon.

    Called after record_actual_outcome() fills in the actual data.

    UPDATES PERFORMED:
      1. Solar calibration: SOLAR_LEARNING_RATE × (actual - forecast) / forecast
      2. Baseload profile: EMA update for each hour × day_of_week cell
      3. Price forecast weights: gradient step on squared error
      4. Device thermal parameters: if HVAC, compare actual vs predicted indoor temp

    All updates are small (bounded by learning rates) to prevent instability.
    """
    raise NotImplementedError


# ─── Batch retraining ─────────────────────────────────────────────────────────


def perform_batch_retraining(
    records: list[OptimizationRecord],
) -> dict[str, object]:
    """
    Perform full batch retraining on the last RETRAINING_WINDOW_DAYS of history.

    Scheduled weekly (Sunday midnight local time).

    ALGORITHM:
      1. Load all OptimizationRecord[] with actual_outcome in the last 90 days
      2. Split into train (first 83 days) and validation (last 7 days)
      3. For each model type:
         a. Extract features and targets from training records
         b. Fit new parameters using least-squares (or gradient boosting for price forecast)
         c. Evaluate on validation set → compute RMSE
         d. If validation_RMSE < current_model_RMSE: replace model
         e. If validation_RMSE > current_RMSE × 1.2: flag as degraded, keep old
      4. Recompute feature importance via permutation importance
      5. Return updated models + retraining report as a dict with keys:
         updated_models, validation_rmse, feature_importance, report
    """
    raise NotImplementedError


# ─── Exploration ──────────────────────────────────────────────────────────────


def should_explore(
    weeks_since_start: int,
    last_exploration_ts: int,
    now: int,
    safety_constraints_tight: bool,
) -> bool:
    """
    Determine whether this optimisation tick should be an exploration tick.

    Uses ε-greedy policy:
      ε(t) = max(EPSILON_MIN, EPSILON_INITIAL × EPSILON_DECAY^weeks_since_start)
      explore = random() < ε

    ADDITIONAL CONSTRAINTS:
      Never explore if: safety constraint is tight (EV at risk of not meeting deadline)
      Never explore if: last exploration was < 24h ago (limit exploration rate)
      Only explore: during low-price off-peak hours (reduce cost of mistakes)
    """
    raise NotImplementedError


def generate_exploration_variant(
    base_schedule: OptimizationResult,
    exploration_budget_minutes: int,
) -> OptimizationResult:
    """
    Generate an exploration variant of the current optimal schedule.

    Creates a small perturbation from the optimizer's recommended schedule:
      - Pick one non-critical device
      - Shift its start time by ±1–2 slots (15–30 min)
      - Record the perturbation type in the OptimizationRecord
        so learning can compare outcomes

    CONSTRAINTS:
      - Perturbation must not violate any comfort constraint
      - Only one device perturbed per exploration tick
      - Prefer to explore devices with high uncertainty in their distribution
    """
    raise NotImplementedError


# ─── Drift detection ──────────────────────────────────────────────────────────


def update_cusum_detector(
    previous_s: float,
    new_error: float,
    historical_std: float,
) -> dict[str, float | str]:
    """
    Update the CUSUM drift detector for a given forecast type.

    Called after each observation with the new prediction error.

    ALGORITHM:
      slack = CUSUM_SLACK_MULTIPLIER × historical_std
      S_t = max(0, S_{t-1} + |error_t| - slack)

      if S_t > CUSUM_SEVERE_THRESHOLD: severe drift
      elif S_t > CUSUM_MILD_THRESHOLD: mild drift
      else: no drift

    Returns a dict with keys:
      new_s (float): updated CUSUM statistic
      drift_level (str): 'NONE' | 'MILD' | 'SEVERE'
    """
    raise NotImplementedError


def respond_to_drift(signal: DriftSignal) -> dict[str, object]:
    """
    Respond to a detected drift event.

    MILD drift response:
      - Double online learning rates for the drifting component (temporary)
      - Log for monitoring

    SEVERE drift response:
      - Reset the affected model's prior to weakly informative defaults
      - Retrain from last 30 days only (not 90 — most recent data is most relevant)
      - Increase conservatism for 7 days (use P10 instead of P50 for the affected forecast)
      - Notify the explainer module to generate a user-facing explanation

    MULTIPLE SIMULTANEOUS DRIFTS (e.g. solar + baseload + user behaviour):
      - Strong signal that the household has changed significantly
      - Trigger full cold-start re-onboarding for the affected models
      - Surface a notification to the user: "We've noticed significant changes..."

    Returns a dict with keys:
      action (str): 'ACCELERATE_LEARNING' | 'RESET_PRIOR' | 'FULL_RECALIBRATION'
      affected_models (list[str])
      conservatism_duration_days (int)
    """
    raise NotImplementedError


# ─── Performance monitoring ───────────────────────────────────────────────────


def compute_rolling_regret(
    records: list[OptimizationRecord],
) -> dict[str, float | bool | str]:
    """
    Compute rolling 30-day average regret as a fraction of oracle cost.

    rolling_regret = mean(record.actual_outcome.regret_eur /
                          record.actual_outcome.oracle_cost_eur) over last 30 days

    Returns a dict with keys:
      regret_fraction (float)
      is_target_met (bool): regret_fraction < TARGET_MAX_REGRET_FRACTION
      trend (str): 'IMPROVING' | 'STABLE' | 'DEGRADING'

    Trend is computed by comparing last 7-day average to 30-day average.
    """
    raise NotImplementedError


def compute_feature_importance(
    records: list[OptimizationRecord],
    feature_names: list[str],
) -> dict[str, float]:
    """
    Compute permutation feature importance for a given model.

    ALGORITHM:
      baseline_rmse = RMSE of model on validation set
      for each feature f:
        shuffled_rmse = RMSE when feature f values are randomly shuffled
        importance(f) = shuffled_rmse - baseline_rmse
      normalise: importance(f) /= sum(all importances)

    A feature with high importance means the model relies heavily on it.
    A feature with near-zero importance means the model ignores it —
    it may be safe to drop that feature to simplify the model.

    Returns a dict mapping feature_name → importance score (0–1, sums to 1).
    """
    raise NotImplementedError
