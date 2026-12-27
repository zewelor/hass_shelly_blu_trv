"""Bluetooth diagnostics without device identifiers or raw payloads."""

from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import DOMAIN
from .coordinator import ShellyBluTrvCoordinator


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return the first pairing failure and bounded anonymous attempt timings."""
    coordinator: ShellyBluTrvCoordinator = hass.data[DOMAIN][entry.entry_id]
    return {
        "first_pair_failure": coordinator.client.first_pair_failure,
        "ble_attempts": list(coordinator.client.ble_attempts),
    }
