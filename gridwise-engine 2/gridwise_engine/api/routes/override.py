"""
POST /override — Record a user override event.

When the user manually changes a device's state (turns it on/off against
the optimizer's decision), the client sends an OverrideEvent here.

For now this stores the event in-memory and returns a lockout timestamp.
The optimizer tick route respects the lockout when scheduling that device.
"""

from __future__ import annotations

import datetime as dt
import logging

from fastapi import APIRouter

from gridwise_engine.models.types import OverrideEvent
from gridwise_engine.orchestrator.orchestrator import MANUAL_OVERRIDE_LOCKOUT_MS

log = logging.getLogger(__name__)

router = APIRouter()

# In-memory store of active lockouts: device_id → lockout_until_ts
_active_lockouts: dict[str, int] = {}


def get_lockout(device_id: str) -> int | None:
    """Return lockout_until_ts for a device if an active lockout exists."""
    now_ms = int(dt.datetime.now(tz=dt.timezone.utc).timestamp() * 1000)
    lockout = _active_lockouts.get(device_id)
    if lockout and lockout > now_ms:
        return lockout
    return None


@router.post("/")
async def override(event: OverrideEvent) -> dict:
    """
    Record a user override event and set a lockout on the affected device.

    The optimizer will not command this device until the lockout expires
    (MANUAL_OVERRIDE_LOCKOUT_MS = 30 minutes by default).
    """
    now_ms = int(dt.datetime.now(tz=dt.timezone.utc).timestamp() * 1000)
    lockout_until = now_ms + MANUAL_OVERRIDE_LOCKOUT_MS

    _active_lockouts[event.device_id] = lockout_until

    log.info(
        "Override recorded: device=%s type=%s lockout_until=%s",
        event.device_id,
        event.type.value,
        dt.datetime.fromtimestamp(lockout_until / 1000, tz=dt.timezone.utc).isoformat(),
    )

    return {
        "acknowledged": True,
        "device_id": event.device_id,
        "override_type": event.type.value,
        "lockout_until_ts": lockout_until,
    }
