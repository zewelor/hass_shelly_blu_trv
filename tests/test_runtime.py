"""Load a real HA config entry and its entity platforms with the radio mocked."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import voluptuous as vol
from homeassistant import bootstrap, config_entries, loader
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.service import _load_services_file
from homeassistant.util.unit_system import METRIC_SYSTEM

from custom_components import shelly_blu_trv as trv
from custom_components.shelly_blu_trv import config_flow as cf
from custom_components.shelly_blu_trv.shelly_ble import (
    RpcRejectedError,
    ShellyBluTrvStatus,
)


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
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
        self.hass = hass
        self.entry = entry
        self.coordinator = coordinator

    async def test_setup_poll_and_unload(self):
        hass, entry, coordinator = self.hass, self.entry, self.coordinator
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

    async def action(self, name, **data):
        data.setdefault("config_entry_id", self.entry.entry_id)
        return await self.hass.services.async_call(
            trv.DOMAIN,
            name,
            data,
            blocking=True,
            return_response=name in ("list_schedule_rules", "add_schedule_rule"),
        )

    async def test_schedule_actions_and_unload(self):
        rpc = self.coordinator.client.async_rpc_call = AsyncMock()
        integration = await loader.async_get_integration(self.hass, trv.DOMAIN)
        actions = await self.hass.async_add_executor_job(
            _load_services_file, integration
        )
        self.assertEqual(
            set(actions), set(self.hass.services.async_services()[trv.DOMAIN])
        )
        for action in actions.values():
            self.assertIn("config_entry_id", action["fields"])
        spec = "0 30 7 * * MON-FRI"
        rule = {"timespec": spec, "target_C": 20.5, "enable": False}
        rpc.return_value = {"rule_id": 0}
        self.assertEqual(
            await self.action(
                "add_schedule_rule", timespec=spec, target_c=20.5, enable=False
            ),
            {"rule_id": 0},
        )
        rpc.assert_awaited_with("Trv.AddScheduleRule", {"id": 0, "rule": rule})
        rpc.return_value = {"schedule_rev": 1, "rules": [{"rule_id": 0, **rule}]}
        self.assertEqual(await self.action("list_schedule_rules"), rpc.return_value)
        rpc.assert_awaited_with("Trv.ListScheduleRules", {"id": 0})
        rpc.return_value = None
        for changes in ({"enable": False}, {"pos": 0}):
            await self.action("update_schedule_rule", rule_id=0, **changes)
            rpc.assert_awaited_with(
                "Trv.UpdateScheduleRule", {"id": 0, "rule_id": 0, "rule": changes}
            )
        await self.action("remove_schedule_rule", rule_id=0)
        rpc.assert_awaited_with("Trv.RemoveScheduleRule", {"id": 0, "rule_id": 0})
        with self.assertRaises(ServiceValidationError):
            await self.action("list_schedule_rules", config_entry_id="unknown")
        self.assertTrue(
            await self.hass.config_entries.async_unload(self.entry.entry_id)
        )
        with self.assertRaises(ServiceValidationError):
            await self.action("list_schedule_rules")
        self.assertTrue(await self.hass.config_entries.async_setup(self.entry.entry_id))
        current = self.hass.data[trv.DOMAIN][self.entry.entry_id]
        current.async_rpc_command = AsyncMock(
            return_value={"schedule_rev": 2, "rules": []}
        )
        self.assertEqual((await self.action("list_schedule_rules"))["schedule_rev"], 2)
        self.assertEqual(rpc.await_count, 5)

    async def test_invalid_schedule_fields_never_reach_radio(self):
        spec = "0 0 8 * * *"
        for data in (
            {"pos": 10},
            {"timespec": spec},
            {"timespec": spec, "target_c": 20, "pos": 1},
            {"timespec": "0 0 08 * * *", "pos": 0},
            {"timespec": "bad", "pos": 1},
            {"timespec": "0 0 24 * * *", "pos": 0},
            {"timespec": spec, "pos": 101},
            {"timespec": spec, "target_c": 31},
            {"timespec": spec, "target_c": True},
        ):
            with self.subTest(data=data), self.assertRaises(vol.Invalid):
                await self.action("add_schedule_rule", **data)
        for data in (
            {"rule_id": 1},
            {"rule_id": -1, "enable": True},
            {"rule_id": 1.5, "pos": 0},
            {"rule_id": 1, "pos": 0, "target_c": 20},
        ):
            with self.subTest(data=data), self.assertRaises(vol.Invalid):
                await self.action("update_schedule_rule", **data)
        self.coordinator.client.connect.assert_not_awaited()

    async def test_schedule_writes_are_not_replayed_after_timeout(self):
        rpc = self.coordinator.client.async_rpc_call = AsyncMock()
        self.enterContext(
            patch("custom_components.shelly_blu_trv.coordinator.RETRY_DELAY", 0)
        )
        for action, data in (
            ("add_schedule_rule", {"timespec": "0 0 8 * * *", "pos": 100}),
            ("update_schedule_rule", {"rule_id": 0, "target_c": 25}),
            ("remove_schedule_rule", {"rule_id": 0}),
        ):
            with self.subTest(action=action):
                rpc.reset_mock()
                rpc.side_effect = [TimeoutError, None]
                with self.assertRaisesRegex(HomeAssistantError, "list_schedule_rules"):
                    await self.action(action, **data)
                rpc.assert_awaited_once()
        listing = {"schedule_rev": 1, "rules": []}
        rpc.side_effect = [TimeoutError, listing]
        self.assertEqual(await self.action("list_schedule_rules"), listing)

    async def test_list_rejects_malformed_schedule_rules(self):
        rpc = self.coordinator.client.async_rpc_call = AsyncMock()
        base = {"rule_id": 0, "timespec": "0 0 8 * * *", "enable": False}
        valid = {**base, "pos": 0}
        for bad in (
            None,
            base,
            {**valid, "rule_id": -1},
            {**valid, "pos": 120},
            {**valid, "enable": 1},
            {**valid, "timespec": ""},
            {**valid, "target_C": 20},
            {**base, "target_C": True},
        ):
            rpc.return_value = {"schedule_rev": 1, "rules": [valid, bad]}
            with self.subTest(bad=bad), self.assertRaises(HomeAssistantError):
                await self.action("list_schedule_rules")
        rpc.return_value = {"schedule_rev": 1, "rules": [valid]}
        self.assertEqual(await self.action("list_schedule_rules"), rpc.return_value)

    async def test_schedule_failures(self):
        rpc = self.coordinator.client.async_rpc_call = AsyncMock()
        rpc.side_effect = RpcRejectedError("unknown rule")
        with self.assertRaises(HomeAssistantError):
            await self.action("remove_schedule_rule", rule_id=1)
        rpc.side_effect = None
        rpc.return_value = {}
        with self.assertRaises(HomeAssistantError):
            await self.action("list_schedule_rules")
        with self.assertRaises(HomeAssistantError):
            await self.action("add_schedule_rule", timespec="0 0 8 * * *", pos=0)

    async def test_schedule_switches_follow_revision_and_confirm_writes(self):
        c = self.coordinator
        rule = {
            "rule_id": 0,
            "enable": True,
            "timespec": "0 30 5 * * *",
            "target_C": 21.5,
        }
        listing = {"schedule_rev": 0, "rules": [rule]}
        status = {"target_C": 20, "pos": 30}
        c.client.async_get_config = AsyncMock(return_value={"min_valve_position": 0})
        c.client.async_get_device_info = AsyncMock(return_value={})

        def reply(method, params):
            if method == "TRV.GetStatus":
                return status
            if method == "Trv.ListScheduleRules":
                return listing
            if method == "Trv.AddScheduleRule":
                return {"rule_id": 0}
            if method == "Trv.UpdateScheduleRule":
                return None
            self.fail(method)

        rpc = c.client.async_rpc_call = AsyncMock(side_effect=reply)

        async def poll():
            await c._async_update(None)
            await self.hass.async_block_till_done()

        def switches():
            return [
                s
                for s in self.hass.states.async_all("switch")
                if "rule_id" in s.attributes
            ]

        for revision in (None, False, -1):
            status["schedule_rev"] = revision
            await poll()
        self.assertEqual(switches(), [])
        self.assertEqual(rpc.await_count, 3)
        status["schedule_rev"] = 0
        await poll()
        (switch,) = switches()
        self.assertEqual(switch.state, "on")
        self.assertTrue(switch.entity_id.endswith("_schedule_0"), switch.entity_id)
        self.assertIn("05:30", switch.name)
        self.assertIn("21.5", switch.name)
        self.assertEqual(c.client.connect.await_count, 4)
        rpc.reset_mock()
        await poll()
        c.async_update_listeners()
        rpc.assert_awaited_once_with("TRV.GetStatus", {"id": 0})

        listing = {"schedule_rev": 1, "rules": [{**rule, "enable": False}]}
        await self.hass.services.async_call(
            "switch", "turn_off", {"entity_id": switch.entity_id}, blocking=True
        )
        self.assertEqual(
            rpc.await_args_list[-2].args,
            (
                "Trv.UpdateScheduleRule",
                {"id": 0, "rule_id": 0, "rule": {"enable": False}},
            ),
        )
        self.assertEqual(self.hass.states.get(switch.entity_id).state, "off")
        status["schedule_rev"] = 1
        rpc.reset_mock()
        await poll()
        rpc.assert_awaited_once_with("TRV.GetStatus", {"id": 0})

        rpc.side_effect = TimeoutError
        with self.assertRaises(HomeAssistantError):
            await self.hass.services.async_call(
                "switch", "turn_on", {"entity_id": switch.entity_id}, blocking=True
            )
        self.assertEqual(self.hass.states.get(switch.entity_id).state, "unavailable")
        rpc.side_effect = reply
        status["schedule_rev"] = 2
        listing = {"schedule_rev": 2, "rules": [None]}
        await poll()
        self.assertEqual(self.hass.states.get(switch.entity_id).state, "unavailable")
        rpc.reset_mock()
        await poll()
        rpc.assert_awaited_once_with("TRV.GetStatus", {"id": 0})
        listing = {"schedule_rev": 2, "rules": [{**rule, "target_C": 19}]}
        await self.action("list_schedule_rules")
        self.assertIn("19", self.hass.states.get(switch.entity_id).name)
        status["schedule_rev"] = 3
        listing = {"schedule_rev": 3, "rules": []}
        await poll()
        self.assertIsNone(self.hass.states.get(switch.entity_id))
        listing = {"schedule_rev": 4, "rules": [rule]}
        await self.action("add_schedule_rule", timespec=rule["timespec"], target_c=21.5)
        await self.hass.async_block_till_done()
        self.assertEqual([s.entity_id for s in switches()], [switch.entity_id])
        status.pop("schedule_rev")
        rpc.reset_mock()
        await poll()
        rpc.assert_awaited_once_with("TRV.GetStatus", {"id": 0})
        self.assertEqual(self.hass.states.get(switch.entity_id).state, "unavailable")
        self.assertTrue(
            await self.hass.config_entries.async_unload(self.entry.entry_id)
        )
        c.async_update_listeners()
        await self.hass.async_block_till_done()
        self.assertEqual(switches(), [])
