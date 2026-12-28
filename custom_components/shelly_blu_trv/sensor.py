"""Sensor entities for Shelly BLU TRV."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import ShellyBluTrvConfigEntry, ShellyBluTrvCoordinator
from .entity import ShellyBluTrvEntity
from .shelly_ble import ShellyBluTrvState

PARALLEL_UPDATES = 0  # The coordinator queues BLE operations per valve and proxy.

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, kw_only=True)
class ShellyBluTrvSensorDescription(SensorEntityDescription):
    """Sensor entity description for Shelly BLU TRV."""

    value_fn: Callable[[ShellyBluTrvState], float | int | str | datetime | None]


SENSOR_DESCRIPTIONS: list[ShellyBluTrvSensorDescription] = [
    ShellyBluTrvSensorDescription(
        key="battery",
        device_class=SensorDeviceClass.BATTERY,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        value_fn=lambda state: state.bthome.battery,
    ),
    ShellyBluTrvSensorDescription(
        key="current_temperature",
        translation_key="current_temperature",
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        value_fn=lambda state: (
            state.bthome.current_temperature
            if state.bthome.current_temperature is not None
            else state.status.current_C
        ),
    ),
    ShellyBluTrvSensorDescription(
        key="target_temperature",
        translation_key="target_temperature",
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        value_fn=lambda state: (
            state.bthome.target_temperature
            if state.bthome.target_temperature is not None
            else state.status.target_C
        ),
    ),
    ShellyBluTrvSensorDescription(
        key="external_temperature",
        translation_key="external_temperature",
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        value_fn=lambda state: state.bthome.external_temperature,
    ),
    ShellyBluTrvSensorDescription(
        key="valve_position",
        translation_key="valve_position",
        icon="mdi:valve",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        value_fn=lambda state: state.status.pos,
    ),
    ShellyBluTrvSensorDescription(
        key="last_status_read",
        translation_key="last_status_read",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda state: (
            datetime.fromtimestamp(state.last_rpc_poll, UTC)
            if state.last_rpc_poll
            else None
        ),
    ),
    ShellyBluTrvSensorDescription(
        key="rssi",
        device_class=SensorDeviceClass.SIGNAL_STRENGTH,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda state: state.bthome.rssi,
    ),
]


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ShellyBluTrvConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Shelly BLU TRV sensors."""
    coordinator = entry.runtime_data
    async_add_entities(
        ShellyBluTrvSensor(coordinator, description)
        for description in SENSOR_DESCRIPTIONS
    )


class ShellyBluTrvSensor(ShellyBluTrvEntity, SensorEntity):
    """Sensor entity for Shelly BLU TRV."""

    entity_description: ShellyBluTrvSensorDescription

    def __init__(
        self,
        coordinator: ShellyBluTrvCoordinator,
        description: ShellyBluTrvSensorDescription,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        self.entity_description = description
        self._requires_status = description.key == "valve_position"
        self._attr_unique_id = f"{coordinator.base_unique_id}-{description.key}"

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        state = self.coordinator.state
        if self.entity_description.key == "current_temperature":
            self._requires_status = state.bthome.current_temperature is None
        elif self.entity_description.key == "target_temperature":
            self._requires_status = state.bthome.target_temperature is None
        self._attr_native_value = self.entity_description.value_fn(state)
        self.async_write_ha_state()
