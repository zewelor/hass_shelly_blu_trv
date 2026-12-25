"""Regression tests for manual setup and device identification."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from homeassistant.const import CONF_ADDRESS

from custom_components.shelly_blu_trv import config_flow as cf


class ConfigFlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.flow = cf.ShellyBluTrvConfigFlow()
        self.flow.hass = Mock()
        self.flow.context = {}
        self.flow.async_set_unique_id = AsyncMock()
        self.flow._abort_if_unique_id_configured = Mock()
        self.trv = SimpleNamespace(
            name=None,
            address="02:00:00:00:AB:CD",
            manufacturer_data={},
            device=Mock(),
            service_data={
                "0000fcd2-0000-1000-8000-00805f9b34fb": bytes.fromhex(
                    "440095016445280045c3005404f0ff0200"
                )
            },
        )
        self.other = SimpleNamespace(
            name="Other Shelly",
            address="00:11:22:33:44:55",
            manufacturer_data={2985: b"123"},
            device=Mock(),
        )
        self.discovered = self.enterContext(
            patch.object(
                cf, "async_discovered_service_info", return_value=[self.trv, self.other]
            )
        )
        self.enterContext(
            patch.object(cf, "async_scanner_devices_by_address", return_value=[])
        )
        self.client_cls = self.enterContext(
            patch.object(cf, "ShellyBluTrvBleClient", autospec=True)
        )
        self.client = self.client_cls.return_value

    async def test_manual_mac_with_other_shelly_in_range(self):
        form = await self.flow.async_step_user()
        data = form["data_schema"]({CONF_ADDRESS: " 02000000abcd ", "name": "Office"})
        pair = await self.flow.async_step_user(data)
        self.assertEqual(pair["step_id"], "pair")
        self.flow.async_set_unique_id.assert_awaited_once_with("02000000abcd")
        self.client.async_get_device_info.return_value = {
            "model": "BluTRV",
            "fw_id": "1.5.2",
        }
        result = await self.flow.async_step_pair(pair["data_schema"]({}))
        self.client_cls.assert_called_once_with(self.trv.device, self.trv.address)
        self.assertEqual(result["title"], "Office")
        self.assertEqual(result["data"][cf.CONF_DEVICE_ADDRESS], self.trv.address)
        self.client.disconnect.assert_awaited_once()

    async def test_discovered_non_trv_is_rejected(self):
        form = await self.flow.async_step_user()
        selector = form["data_schema"].schema[CONF_ADDRESS]
        self.assertEqual(
            [option["value"] for option in selector.config["options"]],
            [self.other.address],
        )
        data = form["data_schema"]({CONF_ADDRESS: self.other.address})
        pair = await self.flow.async_step_user(data)
        for info in ({"model": "BluButton1"}, {}):
            with self.subTest(info=info):
                self.client.async_get_device_info.return_value = info
                result = await self.flow.async_step_pair(pair["data_schema"]({}))
                self.assertEqual(result["errors"], {"base": "unsupported_device"})

    async def test_invalid_mac_without_shelly_discoveries(self):
        self.discovered.return_value = [self.trv]
        form = await self.flow.async_step_user()
        data = form["data_schema"]({CONF_ADDRESS: "02:00:00:00:AB:ZZ"})
        result = await self.flow.async_step_user(data)
        self.assertEqual(result["errors"], {CONF_ADDRESS: "invalid_address"})
        self.flow.async_set_unique_id.assert_not_awaited()
