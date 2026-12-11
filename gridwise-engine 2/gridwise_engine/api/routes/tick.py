"""
POST /tick — thin route delegating to the orchestrator.
GET  /tick/state — last tick result for passive UI polling.

The orchestrator owns all optimization logic. This route is intentionally
minimal: receive HomeState, call orchestrator.tick(), return the result.
The simulation is driven entirely by watch_devices.py; the web UI polls
/tick/state to display whatever the sim last computed.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter

from gridwise_engine.models.types import HomeState
from gridwise_engine.orchestrator import orchestrator
from gridwise_engine.orchestrator.orchestrator import initialize_engine

log = logging.getLogger(__name__)

router = APIRouter()

# Module-level engine state initialized once at import time.
# The orchestrator is stateless across calls; state is carried here.
_engine_state: dict = initialize_engine({})

# Last tick result — written by POST /tick, read by GET /state.
_last_tick_result: dict[str, Any] | None = None


@router.post("/")
async def tick_route(state: HomeState) -> dict:
    """
    Run one optimization cycle and return decisions + explanations.

    Accepts a full HomeState snapshot from the client.
    Returns schedule, per-slot cost/saving, explanations, and server trace.
    """
    global _engine_state, _last_tick_result
    result = orchestrator.tick(_engine_state, state)
    # Embed home_state so GET /state can serve device info to the web UI
    _last_tick_result = {**result, "home_state": state.model_dump()}
    return result


@router.get("/state")
async def state_route() -> dict:
    """
    Return the most recent tick result for passive UI display.

    The web UI polls this endpoint; watch_devices.py drives POST /tick.
    Returns 204-style empty dict when no tick has run yet.
    """
    if _last_tick_result is None:
        return {"status": "no_tick_yet"}
    return _last_tick_result
