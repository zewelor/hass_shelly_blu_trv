"""Config flow for Shelly BLU TRV integration."""

from __future__ import annotations

import logging
import re
from typing import Any

import voluptuous as vol
from homeassistant.components.bluetooth import (
    BluetoothServiceInfoBleak,
    async_discovered_service_info,
    async_scanner_devices_by_address,
)
from homeassistant.config_entries import (
    SOURCE_BLUETOOTH,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import format_mac
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)
from homeassistant.helpers.translation import async_get_translations
from homeassistant.util import dt as dt_util

from .const import (
    CONF_DEVICE_ADDRESS,
    CONF_DEVICE_FW,
    CONF_DEVICE_MODEL,
    CONF_DEVICE_NAME,
    CONF_PREFERRED_PROXY,
    DOMAIN,
    SHELLY_MANUFACTURER_ID,
)
from .coordinator import ShellyBluTrvConfigEntry
from .shelly_ble import ShellyBluTrvBleClient

_PROXY_AUTO = ""  # sentinel: let HA pick the best available proxy

_LOGGER = logging.getLogger(__name__)


async def _proxy_options(hass: HomeAssistant, address: str) -> dict[str, str]:
    """Localize the automatic choice alongside the discovered proxy names."""
    strings = await async_get_translations(
        hass, hass.config.language, "selector", [DOMAIN]
    )
    options = {
        _PROXY_AUTO: strings[f"component.{DOMAIN}.selector.preferred_proxy.options.auto"]
    }
    for device in async_scanner_devices_by_address(hass, address, connectable=True):
        source = device.scanner.source
        name = getattr(device.scanner, "name", source)
        options[source] = f"{name} ({source})"
    return options


class ShellyBluTrvConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Shelly BLU TRV."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: ShellyBluTrvConfigEntry,
    ) -> ShellyBluTrvOptionsFlow:
        """Return the options flow."""
        return ShellyBluTrvOptionsFlow()

    def __init__(self) -> None:
        """Initialize the config flow."""
        self._discovery_info: BluetoothServiceInfoBleak | None = None
        self._discovered_devices: dict[str, BluetoothServiceInfoBleak] = {}
        self._address: str | None = None
        self._name: str | None = None

    async def async_step_bluetooth(
        self, discovery_info: BluetoothServiceInfoBleak
    ) -> ConfigFlowResult:
        """Handle bluetooth discovery."""
        _LOGGER.debug(
            "Bluetooth discovery: %s (%s)",
            discovery_info.name,
            discovery_info.address,
        )

        await self.async_set_unique_id(
            discovery_info.address.replace(":", "").lower()
        )
        self._abort_if_unique_id_configured()

        self._discovery_info = discovery_info
        self._address = discovery_info.address
        self._name = discovery_info.name or f"Shelly BLU TRV {discovery_info.address}"

        self.context["title_placeholders"] = {"name": self._name}

        return await self.async_step_bluetooth_confirm()

    async def async_step_bluetooth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm bluetooth discovery."""
        if user_input is not None:
            self._name = user_input.get("name", self._name)
            return await self.async_step_pair()

        return self.async_show_form(
            step_id="bluetooth_confirm",
            data_schema=vol.Schema(
                {
                    vol.Required("name", default=self._name): str,
                }
            ),
            description_placeholders={
                "name": self._name,
                "address": self._address,
            },
        )

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle user-initiated setup (manual add)."""
        errors: dict[str, str] = {}

        if user_input is not None:
            address = format_mac(user_input[CONF_ADDRESS].strip()).upper()
            if re.fullmatch(r"(?:[0-9A-F]{2}:){5}[0-9A-F]{2}", address):
                self._address = address
                self._name = user_input.get("name", f"Shelly BLU TRV {address}")
                unique_id = address.replace(":", "").lower()
                # HA protects a discovery as soon as the user interacts with it.
                for flow in self._async_in_progress(
                    match_context={"source": SOURCE_BLUETOOTH, "unique_id": unique_id}
                ):
                    if not flow["context"].get("dismiss_protected"):
                        self.hass.config_entries.flow.async_abort(flow["flow_id"])
                await self.async_set_unique_id(unique_id)
                self._abort_if_unique_id_configured()
                return await self.async_step_pair()
            errors[CONF_ADDRESS] = "invalid_address"

        options: list[SelectOptionDict] = []
        for info in async_discovered_service_info(self.hass):
            if SHELLY_MANUFACTURER_ID in (info.manufacturer_data or {}):
                label = f"{info.name} ({info.address})" if info.name else info.address
                options.append(SelectOptionDict(value=info.address, label=label))
                self._discovered_devices[info.address] = info

        # A TRV advertising only BTHome data may be absent from the list.
        address_selector = SelectSelector(
            SelectSelectorConfig(
                options=options, custom_value=True, mode=SelectSelectorMode.DROPDOWN
            )
        )
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_ADDRESS): address_selector if options else str,
                    vol.Optional("name"): str,
                }
            ),
            errors=errors,
        )

    async def async_step_pair(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle pairing step.

        Shows a proxy selector alongside pairing instructions, then connects
        through the selected proxy and verifies communication via Shelly.GetDeviceInfo.
        The selected proxy is saved as the preferred_proxy option so the coordinator
        uses it exclusively from the first connection onward.
        """
        errors: dict[str, str] = {}

        if user_input is not None:
            selected_proxy = user_input.get(CONF_PREFERRED_PROXY, _PROXY_AUTO)
            if selected_proxy == _PROXY_AUTO:
                selected_proxy = None

            try:
                ble_device = None

                # Prefer the selected proxy's device reference
                if selected_proxy and self._address:
                    for sd in async_scanner_devices_by_address(
                        self.hass, self._address, connectable=True
                    ):
                        if sd.scanner.source != selected_proxy:
                            continue
                        device_source = sd.ble_device.details.get("source") if sd.ble_device else None
                        if device_source == selected_proxy:
                            ble_device = sd.ble_device
                            break

                # Fall back to any available device
                if ble_device is None:
                    if self._discovery_info:
                        ble_device = self._discovery_info.device
                    elif self._address and self._address in self._discovered_devices:
                        ble_device = self._discovered_devices[self._address].device
                if ble_device is None:
                    discovered = async_discovered_service_info(self.hass)
                    for info in discovered:
                        if info.address == self._address:
                            ble_device = info.device
                            break

                if ble_device is None:
                    errors["base"] = "device_not_found"
                else:
                    client = ShellyBluTrvBleClient(ble_device, self._address)
                    if selected_proxy:
                        client.set_source_hint(selected_proxy)
                    try:
                        await client.connect()
                        device_info = await client.async_get_device_info()
                    finally:
                        await client.disconnect()

                    if device_info is None:
                        errors["base"] = "cannot_connect"
                    elif device_info.get("model") != "BluTRV":
                        errors["base"] = "unsupported_device"
                    else:
                        model = device_info["model"]
                        firmware = device_info.get("fw_id", "unknown")

                        _LOGGER.info(
                            "Successfully paired with %s (%s), model: %s, fw: %s",
                            self._name,
                            self._address,
                            model,
                            firmware,
                        )

                        return self.async_create_entry(
                            title=self._name,
                            data={
                                CONF_DEVICE_ADDRESS: self._address,
                                CONF_DEVICE_NAME: self._name,
                                CONF_DEVICE_MODEL: model,
                                CONF_DEVICE_FW: firmware,
                            },
                            options={
                                CONF_PREFERRED_PROXY: selected_proxy,
                            },
                        )

            except TimeoutError:
                errors["base"] = "timeout"
            except Exception:
                _LOGGER.exception("Error during pairing")
                errors["base"] = "cannot_connect"

        proxy_options = await _proxy_options(self.hass, self._address)
        return self.async_show_form(
            step_id="pair",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        CONF_PREFERRED_PROXY, default=_PROXY_AUTO
                    ): vol.In(proxy_options),
                }
            ),
            errors=errors,
            description_placeholders={
                "name": self._name,
                "address": self._address,
            },
        )


class ShellyBluTrvOptionsFlow(OptionsFlowWithReload):
    """Handle options for Shelly BLU TRV."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the options form."""
        if user_input is not None:
            selected = user_input.get(CONF_PREFERRED_PROXY, _PROXY_AUTO)
            return self.async_create_entry(
                data={CONF_PREFERRED_PROXY: selected if selected != _PROXY_AUTO else None}
            )

        entry: ShellyBluTrvConfigEntry = self.config_entry
        address = entry.data[CONF_DEVICE_ADDRESS]
        proxy_options = await _proxy_options(self.hass, address)

        current = entry.options.get(CONF_PREFERRED_PROXY) or _PROXY_AUTO
        # A pinned proxy may not have seen the valve recently.
        proxy_options.setdefault(current, current)
        last_read = "—"
        if entry.state is ConfigEntryState.LOADED and (
            timestamp := entry.runtime_data.state.last_rpc_poll
        ):
            local = dt_util.as_local(dt_util.utc_from_timestamp(timestamp))
            last_read = local.strftime("%Y-%m-%d %H:%M:%S %Z")

        return self.async_show_form(
            step_id="init",
            description_placeholders={
                "name": entry.title,
                "last_status_read": last_read,
            },
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_PREFERRED_PROXY, default=current): vol.In(
                        proxy_options
                    ),
                }
            ),
        )
