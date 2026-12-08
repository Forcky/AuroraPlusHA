"""Diagnostics for Aurora Energy: when the sign-in and tokens expire (#35).

Holds times and flags only. Token values and account identifiers are never
included.
"""
from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import DOMAIN


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return the session and token expiry state for this entry."""
    runtime = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if runtime is None:
        return {"loaded": False}
    return {"loaded": True, "auth": runtime["client"].auth_info()}
