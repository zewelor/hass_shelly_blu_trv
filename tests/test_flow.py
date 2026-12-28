"""Exercise setup and pairing through Home Assistant's config flow manager."""

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from homeassistant import bootstrap, config_entries, loader
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from custom_components.shelly_blu_trv import config_flow as cf


class ConfigFlowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (directory / "custom_components").symlink_to(
            Path(cf.__file__).resolve().parents[1]
        )
        hass = HomeAssistant(str(directory))
        loader.async_setup(hass)
        hass.config.skip_pip = True
        hass.config_entries = config_entries.ConfigEntries(hass, {})
        await loader.async_get_custom_components(hass)
        self.assertTrue(await bootstrap.async_load_base_functionality(hass))
        self.addAsyncCleanup(hass.async_stop, force=True)
        hass.config.components.update({"bluetooth_adapters", "bluetooth"})
        self.entries = hass.config_entries
        self.flow = self.entries.flow
        # RuntimeTests exercises platform setup after entry creation.
        self.enterContext(patch.object(self.entries, "async_setup", return_value=True))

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
        self.scanners = self.enterContext(
            patch.object(cf, "async_scanner_devices_by_address", return_value=[])
        )
        self.client_cls = self.enterContext(
            patch.object(cf, "ShellyBluTrvBleClient", autospec=True)
        )
        self.client = self.client_cls.return_value
        self.client.async_get_device_info.return_value = {
            "model": "BluTRV",
            "fw_id": "1.5.2",
        }

    async def start_manual(self):
        form = await self.flow.async_init(cf.DOMAIN, context={"source": "user"})
        self.assertEqual(form["step_id"], "user")
        return form

    def assert_pair_error(self, result, error):
        self.assertEqual(result["step_id"], "pair")
        self.assertEqual(result["errors"], {"base": error})
        self.assertFalse(self.entries.async_entries(cf.DOMAIN))

    def assert_trv_entry(self, result, name, proxy=None):
        self.assertEqual(result["type"], FlowResultType.CREATE_ENTRY)
        entry = result["result"]
        self.assertEqual(entry.unique_id, "02000000abcd")
        self.assertEqual(entry.title, name)
        self.assertEqual(
            entry.data,
            {
                cf.CONF_DEVICE_ADDRESS: self.trv.address,
                cf.CONF_DEVICE_NAME: name,
                cf.CONF_DEVICE_MODEL: "BluTRV",
                cf.CONF_DEVICE_FW: "1.5.2",
            },
        )
        self.assertEqual(entry.options, {cf.CONF_PREFERRED_PROXY: proxy})

    async def test_manual_mac_with_other_shelly_in_range(self):
        form = await self.start_manual()
        selector = form["data_schema"].schema[CONF_ADDRESS]
        self.assertEqual(
            [option["value"] for option in selector.config["options"]],
            [self.other.address],
        )
        pair = await self.flow.async_configure(
            form["flow_id"], {CONF_ADDRESS: " 02000000abcd ", "name": "Office"}
        )
        self.assertEqual(pair["step_id"], "pair")
        result = await self.flow.async_configure(pair["flow_id"], {})
        self.client_cls.assert_called_once_with(self.trv.device, self.trv.address)
        self.client.set_source_hint.assert_not_called()
        self.client.disconnect.assert_awaited_once()
        self.assert_trv_entry(result, "Office")

    async def test_manual_setup_finishes_pending_bluetooth_discovery(self):
        discovery = await self.flow.async_init(
            cf.DOMAIN, context={"source": "bluetooth"}, data=self.trv
        )
        self.assertEqual(discovery["step_id"], "bluetooth_confirm")
        manual = await self.start_manual()
        pair = await self.flow.async_configure(
            manual["flow_id"], {CONF_ADDRESS: "02000000abcd", "name": "Office"}
        )
        self.assertEqual(pair.get("step_id"), "pair", pair)
        result = await self.flow.async_configure(pair["flow_id"], {})
        self.assert_trv_entry(result, "Office")
        self.assertEqual(self.entries.async_entries(cf.DOMAIN), [result["result"]])
        self.assertFalse(self.flow.async_progress())
        self.client.connect.assert_awaited_once()

    async def test_manual_setup_cannot_replace_active_bluetooth_pairing(self):
        proxy = "02:00:00:00:00:01"
        self.scanners.return_value = [
            Mock(scanner=Mock(source=proxy), ble_device=Mock(details={"source": proxy}))
        ]
        discovery = await self.flow.async_init(
            cf.DOMAIN, context={"source": "bluetooth"}, data=self.trv
        )
        pair = await self.flow.async_configure(discovery["flow_id"], {"name": "Office"})
        connecting = asyncio.Event()
        resume = asyncio.Event()

        async def connect():
            connecting.set()
            await resume.wait()

        self.client.connect.side_effect = connect
        pairing = asyncio.create_task(
            self.flow.async_configure(pair["flow_id"], {cf.CONF_PREFERRED_PROXY: proxy})
        )
        try:
            await asyncio.wait_for(connecting.wait(), 5)
            manual = await self.start_manual()
            duplicate = await self.flow.async_configure(
                manual["flow_id"], {CONF_ADDRESS: "02000000abcd"}
            )
        finally:
            resume.set()
            result = await pairing

        self.assertEqual(duplicate["type"], FlowResultType.ABORT)
        self.assertEqual(duplicate["reason"], "already_in_progress")
        self.assert_trv_entry(result, "Office", proxy)
        self.client.connect.assert_awaited_once()

    async def test_invalid_mac_then_device_comes_into_range(self):
        self.discovered.return_value = []
        form = await self.start_manual()
        invalid = await self.flow.async_configure(
            form["flow_id"], {CONF_ADDRESS: "02:00:00:00:AB:ZZ"}
        )
        self.assertEqual(invalid["step_id"], "user")
        self.assertEqual(invalid["errors"], {CONF_ADDRESS: "invalid_address"})
        self.assertIsNone(
            self.flow.async_get(form["flow_id"])["context"].get("unique_id")
        )
        pair = await self.flow.async_configure(
            form["flow_id"], {CONF_ADDRESS: self.trv.address}
        )
        missing = await self.flow.async_configure(pair["flow_id"], {})
        self.assert_pair_error(missing, "device_not_found")
        self.client_cls.assert_not_called()
        self.discovered.return_value = [self.trv]
        result = await self.flow.async_configure(pair["flow_id"], {})
        self.assert_trv_entry(result, f"Shelly BLU TRV {self.trv.address}")

    async def test_discovered_device_must_identify_as_trv(self):
        form = await self.start_manual()
        pair = await self.flow.async_configure(
            form["flow_id"], {CONF_ADDRESS: self.other.address}
        )
        self.discovered.return_value = []
        for info, error in (
            ({"model": "BluButton1"}, "unsupported_device"),
            ({}, "unsupported_device"),
            (None, "cannot_connect"),
        ):
            with self.subTest(info=info):
                self.client.async_get_device_info.return_value = info
                result = await self.flow.async_configure(pair["flow_id"], {})
                self.assert_pair_error(result, error)
        self.client.async_get_device_info.return_value = {"model": "BluTRV"}
        result = await self.flow.async_configure(pair["flow_id"], {})
        self.client_cls.assert_called_with(self.other.device, self.other.address)
        self.assertEqual(result["result"].unique_id, "001122334455")
        self.assertEqual(result["result"].data[cf.CONF_DEVICE_FW], "unknown")

    async def test_bluetooth_confirmation_retry_and_duplicate_protection(self):
        self.trv.name = "Shelly BLU TRV"
        self.trv.manufacturer_data = {2985: b"123"}
        self.discovered.return_value = []

        async def discover():
            return await self.flow.async_init(
                cf.DOMAIN, context={"source": "bluetooth"}, data=self.trv
            )

        confirm = await discover()
        self.assertEqual(confirm["step_id"], "bluetooth_confirm")
        self.assertEqual(confirm["data_schema"]({}), {"name": self.trv.name})
        self.assertEqual(
            confirm["description_placeholders"],
            {"name": self.trv.name, "address": self.trv.address},
        )
        pair = await self.flow.async_configure(confirm["flow_id"], {"name": "Hall"})
        self.client.connect.side_effect = [TimeoutError, None]
        failure = await self.flow.async_configure(pair["flow_id"], {})
        self.assert_pair_error(failure, "timeout")
        self.client.disconnect.assert_awaited_once()
        self.client.async_get_device_info.assert_not_awaited()
        result = await self.flow.async_configure(pair["flow_id"], {})
        self.client_cls.assert_called_with(self.trv.device, self.trv.address)
        self.assert_trv_entry(result, "Hall")

        manual = await self.start_manual()
        duplicate = await self.flow.async_configure(
            manual["flow_id"], {CONF_ADDRESS: "02000000abcd"}
        )
        for aborted in (duplicate, await discover()):
            self.assertEqual(aborted["type"], FlowResultType.ABORT)
            self.assertEqual(aborted["reason"], "already_configured")
        self.assertEqual(self.entries.async_entries(cf.DOMAIN), [result["result"]])

    async def test_selected_proxy_used_for_pairing_and_saved_after_retry(self):
        proxy = "02:00:00:00:00:01"
        device = Mock(details={"source": proxy})
        self.scanners.return_value = [
            Mock(scanner=Mock(source="other"), ble_device=self.trv.device),
            Mock(scanner=Mock(source=proxy), ble_device=device),
        ]
        form = await self.start_manual()
        pair = await self.flow.async_configure(
            form["flow_id"], {CONF_ADDRESS: self.trv.address, "name": "Office"}
        )
        selection = {cf.CONF_PREFERRED_PROXY: proxy}
        self.client.async_get_device_info.side_effect = ConnectionError("disconnected")
        with self.assertLogs(cf.__name__, level="ERROR"):
            failure = await self.flow.async_configure(pair["flow_id"], selection)
        self.assert_pair_error(failure, "cannot_connect")
        self.client.disconnect.assert_awaited_once()
        self.client.async_get_device_info.side_effect = None
        result = await self.flow.async_configure(pair["flow_id"], selection)
        self.client_cls.assert_called_with(device, self.trv.address)
        # Both attempts must pin the proxy before opening the Bluetooth link.
        self.client.assert_has_calls(
            [
                call.set_source_hint(proxy),
                call.connect(),
                call.async_get_device_info(),
                call.disconnect(),
            ]
            * 2
        )
        self.assert_trv_entry(result, "Office", proxy)
