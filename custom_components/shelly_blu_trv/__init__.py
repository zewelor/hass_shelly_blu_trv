"""Shelly BLU TRV integration for Home Assistant."""

from __future__ import annotations

import logging

from homeassistant.components.bluetooth import (
    async_ble_device_from_address,
    async_scanner_devices_by_address,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.typing import ConfigType

from .const import (
    CONF_DEVICE_ADDRESS,
    CONF_DEVICE_FW,
    CONF_DEVICE_MODEL,
    CONF_DEVICE_NAME,
    CONF_PREFERRED_PROXY,
    DOMAIN,
    PLATFORMS,
)
from .coordinator import (
    SUPPORTS_ENTRY_ISSUES,
    ShellyBluTrvConfigEntry,
    ShellyBluTrvCoordinator,
    pairing_issue_id,
)
from .services import async_setup_services
from .update import setup_firmware

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

_LOGGER = logging.getLogger(__name__)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register actions and firmware checks independently of entry reloads."""
    async_setup_services(hass)
    setup_firmware(hass)
    return True


async def async_setup_entry(
    hass: HomeAssistant, entry: ShellyBluTrvConfigEntry
) -> bool:
    """Set up Shelly BLU TRV from a config entry."""
    address = entry.data[CONF_DEVICE_ADDRESS]
    device_name = entry.data[CONF_DEVICE_NAME]
    model = entry.data.get(CONF_DEVICE_MODEL)
    firmware = entry.data.get(CONF_DEVICE_FW)
    # The config entry contains the pairing-time version. Subsequent BLE polls
    # record the latest observed version in HA's device registry.
    connection = (dr.CONNECTION_BLUETOOTH, address)
    for device in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id):
        if connection in device.connections and device.sw_version:
            firmware = device.sw_version
            break

    _LOGGER.debug("Setting up Shelly BLU TRV: %s (%s)", device_name, address)

    # Find the BLE device, preferring the configured preferred proxy so that
    # the initial device reference already points at the correct proxy rather
    # than whatever proxy most recently cached an advertisement.
    preferred_proxy = entry.options.get(CONF_PREFERRED_PROXY)
    ble_device = None
    if preferred_proxy:
        for sd in async_scanner_devices_by_address(hass, address, connectable=True):
            if sd.scanner.source == preferred_proxy:
                ble_device = sd.ble_device
                break
    if ble_device is None:
        if preferred_proxy:
            # Preferred proxy hasn't seen this device recently (TRV asleep or
            # just reloading after options save).  Fall back to any cached
            # BLEDevice so the coordinator can start; the wrong-proxy guards in
            # _refresh_ble_device() and connect() will prevent any actual
            # connection through the wrong proxy.  The startup probe will fire
            # once a device from the correct proxy appears.
            _LOGGER.debug(
                "Preferred proxy %s has no recent advertisement for %s (%s); "
                "starting with any available device reference",
                preferred_proxy,
                device_name,
                address,
            )
        ble_device = async_ble_device_from_address(hass, address, connectable=True)
    if ble_device is None:
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="device_unavailable",
            translation_placeholders={"name": device_name, "address": address},
        )

    coordinator = ShellyBluTrvCoordinator(
        hass=hass,
        ble_device=ble_device,
        address=address,
        device_name=device_name,
        model=model,
        firmware=firmware,
        preferred_proxy=preferred_proxy,
        config_entry=entry,
    )

    entry.runtime_data = coordinator

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    entry.async_on_unload(coordinator.async_start())

    # Fire an immediate connection attempt so that BLE bonding can complete
    # within the TRV's 30-second pairing window without waiting for the first
    # advertisement-triggered poll (which can take 60-90 s).
    hass.async_create_task(coordinator.async_startup_probe())

    return True


async def async_unload_entry(
    hass: HomeAssistant, entry: ShellyBluTrvConfigEntry
) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: ShellyBluTrvConfigEntry) -> None:
    """Clear the repair on versions without automatic config entry cleanup."""
    if not SUPPORTS_ENTRY_ISSUES:
        ir.async_delete_issue(hass, DOMAIN, pairing_issue_id(entry.entry_id))
