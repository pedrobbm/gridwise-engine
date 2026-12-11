# Gridwise Engine

A Python/FastAPI backend that optimizes home energy use for a Portuguese household. Every 15 minutes it takes a snapshot of the home (devices, battery, solar, grid prices) and returns a schedule that shifts flexible loads to the cheapest slots. Each decision comes with a short human-readable explanation.

It is designed to be called by a Next.js frontend, and it ships with a terminal-based simulator for developing without real hardware.

> **Status: early development.** The tick loop, the greedy scheduler, the device physics, mock prices and the house profile work end to end. Several modules are still skeletons (see [Implementation status](#implementation-status)).

## Features

- **Rolling-horizon scheduling.** Each tick builds a 24 h horizon of 15-minute slots and schedules each device in its cheapest feasible slots before its deadline. A greedy heuristic is in place now, and an LP/MPC solver is the planned replacement behind the same interface.
- **Per-device models.** EV charger, heat pump, water heater, washing machine, dishwasher and dryer, each with its own physical model and constraints.
- **Explanations.** Every decision maps to a reason code and a brief, quantified explanation.
- **Manual overrides.** `POST /override` locks a device out of optimization for 30 minutes.
- **Mock OMIE prices.** A deterministic generator produces synthetic Portuguese day-ahead prices calibrated to real market statistics, so no network access is needed.
- **Configurable house.** Devices, solar, battery, grid limits and each device's unmanaged baseline routine are defined in YAML.
- **Savings baseline.** Costs are compared against an unmanaged "family of 4" baseline, in which devices run on fixed schedules regardless of price.

## Requirements

- Python 3.11+
- macOS or Linux (the helper scripts use `zsh`)

## Quick start

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
pip install pyyaml rich      # used by the code but not yet declared in pyproject.toml
cp .env.example .env         # optional, see Configuration

./start_server.sh            # uvicorn on http://localhost:8000 with --reload
```

`start_server.sh` expects the virtualenv at `.venv/`. Without it, run
`uvicorn gridwise_engine.api.main:app --reload --port 8000`.

Check that it works:

```bash
curl http://localhost:8000/health        # {"status":"ok"}
curl http://localhost:8000/prices/today
```

Interactive API docs are at <http://localhost:8000/docs>.

## Running the simulation

The server is passive. It computes a schedule when it receives a `HomeState`. The monitor scripts drive and visualize it in the terminal. Start the server first, then, in separate terminals:

| Command | What it does |
|---|---|
| `./run_monitor.sh watch_devices.py` | Runs an accelerated simulation clock, posts a `HomeState` to `/tick` every 15 simulated minutes and displays the results. Spawns `day_report.py` at each simulated midnight. |
| `./run_monitor.sh watch_server.py` | Shows the 24 h price chart, peak windows and per-device scheduling rationale. |
| `./run_monitor.sh watch_engine.py` | Shows a live log of server-side processing steps. |

`watch_devices.py` takes `--speed N` for the simulation speed. The default is 60×, so a full day takes about 24 minutes. Run it directly with `.venv/bin/python watch_devices.py --speed 120`, or use `--speed 1` for real time.

## API

| Method | Path | Description |
|---|---|---|
| `GET` | `/health` | Liveness check |
| `POST` | `/tick/` | Run one optimization cycle for a `HomeState`. Returns the schedule, per-slot cost and saving, and explanations. |
| `GET` | `/tick/state` | Most recent tick result, for passive UI polling |
| `POST` | `/override/` | Record a manual override (`OverrideEvent`) and lock out the device for 30 minutes |
| `GET` | `/prices/` | 48 h of price slots, peak windows and current buy and sell price |
| `GET` | `/prices/today` | 24 h of prices from local midnight |
| `GET` | `/prices/tomorrow` | 24 h of prices for the next day |
| `GET` | `/prices/stats` | Calibration statistics for the mock price generator (mock mode only) |
| `GET` | `/house-profile/` | The house profile as JSON. Accepts `?house_id=`. |

The price endpoints accept `?t=<unix_ms>` to serve prices for a simulated clock. All request and response models live in `gridwise_engine/models/types.py`.

## Configuration

### Environment

| Variable | Default | Notes |
|---|---|---|
| `USE_MOCK_PRICES` | `true` | Read directly from the process environment. Live OMIE fetching is currently disabled in `routes/prices.py`, so setting this to `false` makes the price endpoints return `503`. |

`.env.example` also lists settings for later integrations (OMIE cache, Open-Meteo, e-redes, inverter, database). Nothing loads `.env` yet, so export variables in your shell if you need them. The CORS origin is currently hard-coded to `http://localhost:3000` in `api/main.py`.

### House profile

`config/houses/house_default.yaml` describes the simulated home:

- **solar**: peak kW, sunrise and sunset, cloud cover
- **grid**: baseload and import/export limits
- **battery**: capacity, power limits, round-trip efficiency, SoC bounds, throughput cost
- **thermal**: building thermal mass and time constant
- **devices**: for each device, its type, nominal power, availability windows (a window can cross midnight), deadline, device-specific `specs`, and the unmanaged `baseline` routine used for savings comparison

To add a house, create `config/houses/<house_id>.yaml` and request it with `GET /house-profile/?house_id=<house_id>`.

## Project layout

```
gridwise_engine/
  api/            FastAPI app (main.py) and routes: prices, tick, override, house_profile
  orchestrator/   tick() — the single entry point that wires all modules together
  optimizer/      Rolling-horizon scheduler (greedy now, LP/MPC planned)
  devices/        Physical models and constraints (devices.py), live device instances (device_registry.py)
  house/          Server-side home model: builds HomeState, solar model, cost accumulators
  grid/           Price signals: mock_prices.py (synthetic OMIE), baseline.py (unmanaged cost), grid.py (OMIE/VPP, planned)
  battery/        Battery economics and degradation model
  solar/          Solar forecasting and surplus logic
  forecaster/     Probabilistic (P10/P50/P90) forecasting
  user_model/     Comfort envelopes and preference learning
  learning/       Adaptive learning loop and regret tracking
  explainer/      Decision → human-readable explanation
  config/         House profile loader (Pydantic models over YAML)
  models/         Shared Pydantic models and enums (types.py)
config/houses/    House profile YAML files
watch_*.py        Terminal monitors and simulator
day_report.py     End-of-day report viewer spawned by watch_devices.py
```

The application layer should only import from `orchestrator`. The other modules are internal.

## Implementation status

| Module | State |
|---|---|
| `api`, `orchestrator`, `optimizer` (greedy), `devices`, `house`, `explainer`, `config` | Working |
| `grid/mock_prices.py`, `grid/baseline.py` | Working |
| `grid/grid.py` (live OMIE via `OMIEData`, demand response/VPP) | Documented, with stubs |
| `solar`, `battery`, `forecaster`, `user_model`, `learning` | Documented design, with stubs (`NotImplementedError`) |

Planned: live OMIE day-ahead prices (Portuguese prices are `PRICE_PT`, published around 13:00–15:00 CET), Open-Meteo solar forecasts, smart meter and inverter integrations, the LP/MPC optimizer, and adaptive learning.

## Development

```bash
ruff check .
ruff format .
mypy gridwise_engine      # strict mode, with the pydantic plugin
pytest                    # no tests exist yet
```

Tooling is configured in `pyproject.toml` (ruff: Python 3.11 target, line length 100).
