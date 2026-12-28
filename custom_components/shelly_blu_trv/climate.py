"""Climate entity for Shelly BLU TRV."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.climate import (
    ClimateEntity,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    DEFAULT_BOOST_DURATION,
    DOMAIN,
    TRV_MAX_TEMP,
    TRV_MIN_TEMP,
    TRV_TEMP_STEP,
)
from .coordinator import ShellyBluTrvConfigEntry, ShellyBluTrvCoordinator
from .entity import ShellyBluTrvEntity

PARALLEL_UPDATES = 0  # The coordinator queues BLE operations per valve and proxy.

_LOGGER = logging.getLogger(__name__)

PRESET_BOOST = "boost"
PRESET_NONE = "none"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ShellyBluTrvConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the Shelly BLU TRV climate entity."""
    async_add_entities([ShellyBluTrvClimate(entry.runtime_data)])


class ShellyBluTrvClimate(ShellyBluTrvEntity, ClimateEntity):
    """Climate entity for Shelly BLU TRV."""

    _attr_name = None  # Use device name
    if hasattr(ClimateEntity, "native_temperature_unit"):
        _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    else:
        _attr_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_min_temp = TRV_MIN_TEMP
    _attr_max_temp = TRV_MAX_TEMP
    _attr_target_temperature_step = TRV_TEMP_STEP
    _attr_hvac_modes = [HVACMode.HEAT, HVACMode.OFF]
    _attr_supported_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE
        | ClimateEntityFeature.PRESET_MODE
    )
    _attr_preset_modes = [PRESET_NONE, PRESET_BOOST]
    _attr_hvac_mode = HVACMode.HEAT
    _attr_preset_mode = PRESET_NONE

    def __init__(self, coordinator: ShellyBluTrvCoordinator) -> None:
        """Initialize the climate entity."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.base_unique_id}-climate"

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self._update_attrs()
        self.async_write_ha_state()

    @callback
    def _update_attrs(self) -> None:
        """Update entity attributes from coordinator state."""
        state = self.coordinator.state

        self._attr_min_temp = state.status.min_target_C or TRV_MIN_TEMP
        self._attr_max_temp = state.status.max_target_C or TRV_MAX_TEMP

        current = state.bthome.current_temperature
        target = state.bthome.target_temperature
        if current is None:
            current = state.status.current_C
        if target is None:
            target = state.status.target_C
        if hasattr(ClimateEntity, "native_temperature_unit"):
            self._attr_native_current_temperature = current
            self._attr_native_target_temperature = target
        else:
            self._attr_current_temperature = current
            self._attr_target_temperature = target

        self._attr_hvac_mode = HVACMode.OFF if state.status.enable is False else HVACMode.HEAT
        if self._attr_hvac_mode == HVACMode.OFF:
            self._attr_hvac_action = HVACAction.OFF
        elif state.status.pos is not None:
            if state.status.pos > 0:
                self._attr_hvac_action = HVACAction.HEATING
            else:
                self._attr_hvac_action = HVACAction.IDLE
        else:
            self._attr_hvac_action = None

        # Preset mode
        if state.status.boost_active:
            self._attr_preset_mode = PRESET_BOOST
        else:
            self._attr_preset_mode = PRESET_NONE

    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Set target temperature with verification."""
        temperature = kwargs.get(ATTR_TEMPERATURE)
        if temperature is None:
            return

        _LOGGER.debug(
            "Setting target temperature for %s to %.1f",
            self.coordinator.device_name,
            temperature,
        )

        verified = await self.coordinator.async_set_target_verified(temperature)

        if verified is None:
            # A later click owns the final state and any verification error.
            return
        if not verified:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="target_unconfirmed",
                translation_placeholders={"temperature": str(temperature)},
            )

        self.async_write_ha_state()

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Set HVAC mode."""
        enable = hvac_mode == HVACMode.HEAT
        await self.coordinator.async_write_command("Trv.SetConfig", {"id": 0, "config": {"enable": enable}})
        self.coordinator.state.status.enable = enable
        self._handle_coordinator_update()

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        """Set preset mode."""
        if preset_mode == PRESET_BOOST:
            await self.coordinator.async_write_command(
                "TRV.SetBoost", {"id": 0, "duration": DEFAULT_BOOST_DURATION}
            )
            self.coordinator.state.status.boost_active = True
        elif preset_mode == PRESET_NONE:
            # A cancelled caller or lost reply can leave the local flag stale.
            await self.coordinator.async_write_command("TRV.ClearBoost", {"id": 0})
            self.coordinator.state.status.boost_active = False

        self._handle_coordinator_update()
