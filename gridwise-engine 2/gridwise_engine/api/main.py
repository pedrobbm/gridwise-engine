"""
Gridwise Engine — FastAPI application entry point.

Start the server:
    uvicorn gridwise_engine.api.main:app --reload --port 8000

The Next.js app calls these endpoints:
    GET  /health            — liveness check
    POST /tick              — run one optimization cycle, returns decisions + explanations
    POST /override          — record a user override event, returns updated schedule
    GET  /state             — current home state for UI display
    GET  /prices            — current and forecast OMIE electricity prices (Portugal)
    GET  /summary/weekly    — weekly savings summary for the Insights page
"""

import logging
import logging.config

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from gridwise_engine.api.routes import override, prices, tick, house_profile

# Structured log format — each line parseable by watch_engine.py
logging.config.dictConfig({
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "gridwise": {
            "format": "%(asctime)s.%(msecs)03d [%(name)s] %(levelname)s %(message)s",
            "datefmt": "%H:%M:%S",
        }
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "gridwise",
            "stream": "ext://sys.stderr",
        }
    },
    "root": {"handlers": ["console"], "level": "INFO"},
    "loggers": {
        "gridwise_engine": {"level": "DEBUG"},
        "uvicorn.access": {"level": "WARNING"},  # suppress per-request noise
    },
})

app = FastAPI(
    title="Gridwise Engine",
    description=(
        "Home energy optimization engine — MPC optimization, adaptive learning, "
        "OMIE grid price intelligence, and VPP aggregation."
    ),
    version="0.1.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:3000"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(prices.router, prefix="/prices", tags=["prices"])
app.include_router(tick.router, prefix="/tick", tags=["tick"])
app.include_router(override.router, prefix="/override", tags=["override"])
app.include_router(house_profile.router, prefix="/house-profile", tags=["house-profile"])


@app.get("/health")
async def health() -> dict:
    return {"status": "ok"}
