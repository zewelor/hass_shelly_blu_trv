"""Load a real HA config entry and its entity platforms with the radio mocked."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from homeassistant import bootstrap, config_entries, loader
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import HomeAssistant
from homeassistant.util.unit_system import METRIC_SYSTEM

from custom_components import shelly_blu_trv as trv
from custom_components.shelly_blu_trv import config_flow as cf
from custom_components.shelly_blu_trv.shelly_ble import ShellyBluTrvStatus


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_setup_poll_and_unload(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (directory / "custom_components").symlink_to(
            Path(trv.__file__).resolve().parents[1]
        )
        hass = HomeAssistant(str(directory))
        loader.async_setup(hass)
        hass.config.skip_pip = True
        hass.config_entries = config_entries.ConfigEntries(hass, {})
        await loader.async_get_custom_components(hass)
        self.assertTrue(await bootstrap.async_load_base_functionality(hass))
        self.addAsyncCleanup(hass.async_stop, force=True)
        hass.config.components.add("bluetooth_adapters")
        hass.config.components.add("bluetooth")
        hass.config.units = METRIC_SYSTEM
        address = "02:00:00:00:AB:CD"
        device = Mock(address=address, details={})
        info = Mock(address=address, device=device, manufacturer_data={})
        for module, name, result in (
            (cf, "async_discovered_service_info", [info]),
            (cf, "async_scanner_devices_by_address", []),
            (trv, "async_ble_device_from_address", device),
            (trv.ShellyBluTrvCoordinator, "async_start", lambda: None),
        ):
            self.enterContext(patch.object(module, name, return_value=result))
        self.enterContext(
            patch(
                "homeassistant.components.bluetooth.update_coordinator.async_address_present",
                return_value=True,
            )
        )
        self.enterContext(
            patch.object(
                trv.ShellyBluTrvCoordinator,
                "async_startup_probe",
                new_callable=AsyncMock,
            )
        )
        client = self.enterContext(
            patch.object(cf, "ShellyBluTrvBleClient", autospec=True)
        ).return_value
        client.async_get_device_info.return_value = {
            "model": "BluTRV",
            "fw_id": "1.5.2",
        }
        flow = hass.config_entries.flow
        step = await flow.async_init(trv.DOMAIN, context={"source": "user"})
        step = await flow.async_configure(
            step["flow_id"], {CONF_ADDRESS: address, "name": "Office"}
        )
        result = await flow.async_configure(step["flow_id"], {})
        await hass.async_block_till_done()
        entry = result["result"]
        self.assertEqual(entry.state, config_entries.ConfigEntryState.LOADED)
        coordinator = hass.data[trv.DOMAIN][entry.entry_id]
        coordinator._refresh_ble_device = Mock()
        coordinator._resolve_proxy_source = Mock(return_value=None)
        coordinator.client.connect = AsyncMock()
        coordinator.client.disconnect = AsyncMock()
        coordinator.client.async_get_status = AsyncMock(
            return_value=ShellyBluTrvStatus(target_C=20, current_C=19, pos=30)
        )
        coordinator.client.async_get_config = AsyncMock(
            return_value={"enable": True, "min_target_C": 4, "max_target_C": 30}
        )
        coordinator.client.async_get_device_info = AsyncMock(
            return_value={"fw_id": "1.5.2"}
        )
        await coordinator._async_update(None)
        await hass.async_block_till_done()
        (climate,) = hass.states.async_all("climate")
        self.assertEqual(climate.attributes["temperature"], 20)
        self.assertEqual(climate.attributes["current_temperature"], 19)
        self.assertTrue(await hass.config_entries.async_unload(entry.entry_id))
        self.assertNotIn(entry.entry_id, hass.data[trv.DOMAIN])
