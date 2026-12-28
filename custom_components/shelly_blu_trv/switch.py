"""Switch entities for Shelly BLU TRV."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import schedule
from .const import DOMAIN
from .coordinator import ShellyBluTrvConfigEntry, ShellyBluTrvCoordinator
from .entity import ShellyBluTrvEntity
from .shelly_ble import ShellyBluTrvState

PARALLEL_UPDATES = 0  # The coordinator queues BLE operations per valve and proxy.


@dataclass(frozen=True, kw_only=True)
class ShellyBluTrvSwitchDescription(SwitchEntityDescription):
    """Switch entity description for Shelly BLU TRV."""

    value_fn: Callable[[ShellyBluTrvState], bool | None]
    config_key: str


SWITCH_DESCRIPTIONS: list[ShellyBluTrvSwitchDescription] = [
    ShellyBluTrvSwitchDescription(
        key="floor_heating",
        translation_key="floor_heating",
        entity_category=EntityCategory.CONFIG,
        value_fn=lambda state: state.status.floor_heating,
        config_key="floor_heating",
    ),
    ShellyBluTrvSwitchDescription(
        key="silent_mode",
        translation_key="silent_mode",
        entity_category=EntityCategory.CONFIG,
        value_fn=lambda state: state.status.silent_mode,
        config_key="silent_mode",
    ),
]


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ShellyBluTrvConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Shelly BLU TRV switches."""
    coordinator = entry.runtime_data
    async_add_entities(
        ShellyBluTrvSwitch(coordinator, description)
        for description in SWITCH_DESCRIPTIONS
    )

    registry = er.async_get(hass)
    prefix = f"{coordinator.base_unique_id}-schedule-"
    known = {
        item.unique_id
        for item in er.async_entries_for_config_entry(registry, entry.entry_id)
        if item.domain == "switch" and item.unique_id.startswith(prefix)
    }
    added: set[str] = set()

    @callback
    def sync_rules() -> None:
        rules = coordinator.schedule_rules
        if rules is None:
            return
        current = {f"{prefix}{key}": key for key in rules}
        for uid in known - current.keys():
            if entity_id := registry.async_get_entity_id("switch", DOMAIN, uid):
                registry.async_remove(entity_id)
            added.discard(uid)
        if new := current.keys() - added:
            async_add_entities(
                ScheduleSwitch(coordinator, current[uid], uid) for uid in sorted(new)
            )
            added.update(new)
        known.clear()
        known.update(current)

    entry.async_on_unload(coordinator.async_add_listener(sync_rules))
    sync_rules()


class ScheduleSwitch(ShellyBluTrvEntity, SwitchEntity):
    """Enable one cached rule without polling the valve from the dashboard."""

    _attr_translation_key = "schedule_rule"

    def __init__(
        self, coordinator: ShellyBluTrvCoordinator, rule_id: int, uid: str
    ) -> None:
        super().__init__(coordinator)
        self._rule_id = rule_id
        self._attr_unique_id = uid
        self._update_rule()

    @property
    def suggested_object_id(self) -> str:
        """Keep entity IDs independent of editable times and targets."""
        return f"schedule_{self._rule_id}"

    def _update_rule(self) -> None:
        rule = (self.coordinator.schedule_rules or {}).get(self._rule_id)
        self._attr_is_on = None if rule is None else rule["enable"]
        if rule is None:
            return
        self._attr_extra_state_attributes = rule
        target = f"{rule['target_C']} °C" if "target_C" in rule else f"{rule['pos']}%"
        when = rule["timespec"]
        fields = when.split()
        if (
            len(fields) == 6
            and fields[0] == "0"
            and fields[1].isdigit()
            and fields[2].isdigit()
            and fields[3:5] == ["*", "*"]
        ):
            when = f"{fields[2].zfill(2)}:{fields[1].zfill(2)}"
            if fields[5] != "*":
                when += f" {fields[5]}"
        self._attr_translation_placeholders = {
            "rule_id": str(self._rule_id), "when": when, "target": target
        }
        # Changing placeholders alone does not invalidate HA's cached name.
        self.__dict__.pop("name", None)

    @property
    def available(self) -> bool:
        return super().available and self.is_on is not None

    @callback
    def _handle_coordinator_update(self) -> None:
        self._update_rule()
        self.async_write_ha_state()

    async def _set_enabled(self, enabled: bool) -> None:
        if self.is_on is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="schedule_unavailable"
            )
        result = await self.coordinator.async_rpc_command(
            schedule.UPDATE,
            {"id": 0, "rule_id": self._rule_id, "rule": {"enable": enabled}},
        )
        if result is not None or self.is_on != enabled:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="schedule_unconfirmed",
                translation_placeholders={"method": schedule.UPDATE},
            )

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._set_enabled(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._set_enabled(False)


class ShellyBluTrvSwitch(ShellyBluTrvEntity, SwitchEntity):
    """Switch entity for Shelly BLU TRV."""

    entity_description: ShellyBluTrvSwitchDescription

    def __init__(
        self,
        coordinator: ShellyBluTrvCoordinator,
        description: ShellyBluTrvSwitchDescription,
    ) -> None:
        """Initialize the switch."""
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{coordinator.base_unique_id}-{description.key}"

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        value = self.entity_description.value_fn(self.coordinator.state)
        self._attr_is_on = value
        self._attr_available = value is not None
        self.async_write_ha_state()

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Enable the feature."""
        await self.coordinator.async_write_command(
            "TRV.SetFlag", {"id": 0, "flag": self.entity_description.config_key}
        )
        setattr(self.coordinator.state.status, self.entity_description.config_key, True)
        self._handle_coordinator_update()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Disable the feature."""
        await self.coordinator.async_write_command(
            "TRV.ClearFlag", {"id": 0, "flag": self.entity_description.config_key}
        )
        setattr(
            self.coordinator.state.status, self.entity_description.config_key, False
        )
        self._handle_coordinator_update()
