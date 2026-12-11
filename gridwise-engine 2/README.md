# Gridwise Engine

Python FastAPI backend for the Gridwise home energy optimization system.

## Structure

```
gridwise_engine/
  models/        — shared Pydantic models and enums (types.py)
  optimizer/     — LP/MPC rolling horizon solver
  battery/       — battery economics and degradation model
  solar/         — solar forecasting and surplus logic
  grid/          — OMIE price ingestion, VPP, export strategy
  devices/       — per-device physical models and constraints
  user_model/    — comfort envelope and preference learning
  learning/      — adaptive learning loop and regret minimization
  forecaster/    — unified probabilistic forecasting
  explainer/     — decision → human-readable explanation
  orchestrator/  — main optimization loop (entry point for tick)
  api/
    main.py      — FastAPI app
    routes/      — one file per endpoint group
```

## Quick start

```bash
cd /Users/I777733/Documents/gridwise-engine
python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env
uvicorn gridwise_engine.api.main:app --reload --port 8000
```

## OMIE price data (Portugal)

Day-ahead prices for the Iberian market (MIBEL) are fetched from OMIE:
- Published daily ~13:00–15:00 CET for the following 24 hours
- Portuguese prices: `CONCEPT == 'PRICE_PT'`, units €/MWh → convert to €/kWh
- Library: `OMIEData` (`pip install OMIEData`)
- See `gridwise_engine/grid/grid.py` → `fetch_omie_prices()`

## Architecture

This server is called by the Next.js frontend app (`/Documents/energy`).

```
Next.js App (localhost:3000)
        │
        │  HTTP / REST
        ▼
FastAPI Engine (localhost:8000)
        │
        ├── OMIE (day-ahead prices)
        ├── Open-Meteo (weather forecast)
        ├── Solar inverter (local API)
        └── e-redes / smart meter (consumption)
```

## Implementation order (suggested)

1. `grid/grid.py` → `fetch_omie_prices()` — first working data integration
2. `api/routes/prices.py` — expose prices to the frontend
3. `solar/solar.py` → `generate_solar_forecast()` with Open-Meteo
4. `battery/battery.py` → `compute_cycle_cost()` and `compute_hold_value()`
5. `optimizer/optimizer.py` → `optimize()` — the core LP solver
6. `orchestrator/orchestrator.py` → `tick()` — wire everything together
7. `learning/` — adaptive learning layer (after optimizer is working)
8. `user_model/` — preference learning (after learning layer)
