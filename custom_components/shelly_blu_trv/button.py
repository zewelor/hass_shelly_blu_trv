"""Button entities for Shelly BLU TRV."""

from __future__ import annotations

from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from typing import Any

from homeassistant.components.button import ButtonEntity, ButtonEntityDescription
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import ShellyBluTrvConfigEntry, ShellyBluTrvCoordinator
from .entity import ShellyBluTrvEntity

PARALLEL_UPDATES = 0  # The coordinator queues BLE operations per valve and proxy.


@dataclass(frozen=True, kw_only=True)
class ShellyBluTrvButtonDescription(ButtonEntityDescription):
    """Button entity description for Shelly BLU TRV."""

    press_fn: Callable[[ShellyBluTrvCoordinator], Coroutine[Any, Any, Any]]


async def _calibrate(coordinator: ShellyBluTrvCoordinator) -> None:
    await coordinator.async_write_command("TRV.Calibrate", {"id": 0})


async def _sync_time(coordinator: ShellyBluTrvCoordinator) -> None:
    import time
    utc_now = int(time.time())
    await coordinator.async_write_command("Sys.SetTime", {"unixtime": utc_now, "tz": "UTC0"})


async def _identify(coordinator: ShellyBluTrvCoordinator) -> None:
    await coordinator.async_write_command("Trv.ShowMessage", {"id": 0, "msg": "HELLO"})


async def _poll_status(coordinator: ShellyBluTrvCoordinator) -> None:
    await coordinator.async_poll_status()


async def _reconnect(coordinator: ShellyBluTrvCoordinator) -> None:
    await coordinator.async_reconnect()


BUTTON_DESCRIPTIONS: list[ShellyBluTrvButtonDescription] = [
    ShellyBluTrvButtonDescription(
        key="calibrate",
        translation_key="calibrate",
        icon="mdi:tune-vertical",
        entity_category=EntityCategory.CONFIG,
        press_fn=_calibrate,
    ),
    ShellyBluTrvButtonDescription(
        key="sync_time",
        translation_key="sync_time",
        icon="mdi:clock-sync",
        entity_category=EntityCategory.CONFIG,
        press_fn=_sync_time,
    ),
    ShellyBluTrvButtonDescription(
        key="identify",
        translation_key="identify",
        icon="mdi:eye",
        press_fn=_identify,
    ),
    ShellyBluTrvButtonDescription(
        key="poll_status",
        translation_key="poll_status",
        icon="mdi:refresh",
        entity_category=EntityCategory.DIAGNOSTIC,
        press_fn=_poll_status,
    ),
    ShellyBluTrvButtonDescription(
        key="reconnect",
        translation_key="reconnect",
        icon="mdi:bluetooth-connect",
        entity_category=EntityCategory.DIAGNOSTIC,
        press_fn=_reconnect,
    ),
]


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ShellyBluTrvConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Shelly BLU TRV buttons."""
    coordinator = entry.runtime_data
    async_add_entities(
        ShellyBluTrvButton(coordinator, description)
        for description in BUTTON_DESCRIPTIONS
    )


class ShellyBluTrvButton(ShellyBluTrvEntity, ButtonEntity):
    """Button entity for Shelly BLU TRV."""

    _requires_status = False
    entity_description: ShellyBluTrvButtonDescription

    def __init__(
        self,
        coordinator: ShellyBluTrvCoordinator,
        description: ShellyBluTrvButtonDescription,
    ) -> None:
        """Initialize the button."""
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{coordinator.base_unique_id}-{description.key}"

    async def async_press(self) -> None:
        """Handle button press."""
        await self.entity_description.press_fn(self.coordinator)
