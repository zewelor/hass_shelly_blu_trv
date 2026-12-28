"""Read-only firmware notifications for Shelly BLU TRV."""

from __future__ import annotations

import logging
import re
from datetime import timedelta
from functools import partial

from aiohttp import ClientTimeout
from homeassistant.components.update import UpdateDeviceClass, UpdateEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import DOMAIN
from .coordinator import ShellyBluTrvConfigEntry, ShellyBluTrvCoordinator
from .entity import ShellyBluTrvEntity

PARALLEL_UPDATES = 0  # The coordinator queues BLE operations per valve and proxy.

# Default version file used by BluTrv.CheckForUpdates on the BLU Gateway Gen3.
_VERSION_URL = "https://repo.shelly.cloud/firmware/BLE_DEVICES/SBTR-001AEU.txt"
DATA_FIRMWARE = f"{DOMAIN}_firmware"
_VERSION = re.compile(r"(?:\d{8}-\d{6}/)?v?(\d+\.\d+\.\d+)(?:@[0-9a-f]+\+?)?")


def _version(fw_id: str | None) -> str | None:
    """Accept released build IDs and plain versions reported by older devices."""
    match = _VERSION.fullmatch((fw_id or "").strip())
    return match[1] if match else None


async def _async_fetch_version(hass: HomeAssistant) -> str:
    """Read only the public version identifier, never the firmware image."""
    session = async_get_clientsession(hass)
    async with session.get(_VERSION_URL, timeout=ClientTimeout(total=10)) as response:
        response.raise_for_status()
        version = _version(await response.text(errors="replace"))
    if version is None:
        raise UpdateFailed(translation_domain=DOMAIN, translation_key="invalid_firmware")
    return version


def setup_firmware(hass: HomeAssistant) -> None:
    """Create one coordinator outside the lifetime of any individual valve."""
    hass.data[DATA_FIRMWARE] = DataUpdateCoordinator(
        hass,
        logging.getLogger(__name__),
        name="Shelly BLU TRV firmware",
        update_method=partial(_async_fetch_version, hass),
        update_interval=timedelta(days=1),
    )


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ShellyBluTrvConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Add the firmware notification for this valve."""
    async_add_entities([ShellyBluTrvUpdate(entry.runtime_data)])


class ShellyBluTrvUpdate(ShellyBluTrvEntity, UpdateEntity):
    """Report newer firmware without offering installation over Bluetooth."""

    _requires_status = False
    _attr_device_class = UpdateDeviceClass.FIRMWARE
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: ShellyBluTrvCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.base_unique_id}-firmware"
        self._firmware: DataUpdateCoordinator[str] = coordinator.hass.data[
            DATA_FIRMWARE
        ]

    async def async_added_to_hass(self) -> None:
        """Start the shared check when the first enabled entity is added."""
        await super().async_added_to_hass()
        first = not any(self._firmware.async_contexts())
        self.async_on_remove(
            self._firmware.async_add_listener(self.async_write_ha_state, self.unique_id)
        )
        if first:
            self.hass.async_create_task(self._firmware.async_refresh())

    @property
    def available(self) -> bool:
        """Require both the valve and a successful firmware service check."""
        return super().available and self._firmware.last_update_success

    @property
    def installed_version(self) -> str | None:
        """Return the version from the existing Bluetooth device info poll."""
        return _version(self.coordinator.state.firmware)

    @property
    def latest_version(self) -> str | None:
        """Avoid reporting a stale update if the latest check failed."""
        return self._firmware.data if self._firmware.last_update_success else None
