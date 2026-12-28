"""Bluetooth diagnostics without device identifiers or raw payloads."""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant

from .coordinator import ShellyBluTrvConfigEntry


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ShellyBluTrvConfigEntry
) -> dict[str, Any]:
    """Return the first pairing failure and bounded anonymous attempt timings."""
    if (coordinator := getattr(entry, "runtime_data", None)) is None:
        return {"first_pair_failure": None, "ble_attempts": []}
    return {
        "first_pair_failure": coordinator.client.first_pair_failure,
        "ble_attempts": list(coordinator.client.ble_attempts),
    }
