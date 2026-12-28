"""Load a real HA config entry and its entity platforms with the radio mocked."""

import asyncio
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from aiohttp import ClientResponse
from homeassistant import bootstrap, config_entries, loader
from homeassistant.const import CONF_ADDRESS, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.service import _load_services_file
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_system import METRIC_SYSTEM
from voluptuous import Invalid

from custom_components import shelly_blu_trv as trv
from custom_components.shelly_blu_trv import config_flow as cf
from custom_components.shelly_blu_trv import diagnostics, update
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
            "fw_id": "20261001-124000/v1.5.1@abcdef01",
        }
        self.session = self.enterContext(
            patch.object(update, "async_get_clientsession")
        ).return_value
        response = Mock(spec=ClientResponse)
        self.session.get.return_value.__aenter__.return_value = response
        response.text = AsyncMock(return_value="20261118-081429/v1.5.2@1cf4e423\n")
        flow = hass.config_entries.flow
        step = await flow.async_init(trv.DOMAIN, context={"source": "user"})
        step = await flow.async_configure(
            step["flow_id"], {CONF_ADDRESS: address, "name": "Office"}
        )
        result = await flow.async_configure(step["flow_id"], {})
        await hass.async_block_till_done()
        entry = result["result"]
        self.assertEqual(entry.state, config_entries.ConfigEntryState.LOADED)
        self.hass = hass
        self.entry = entry
        self.coordinator = self.mock_radio()
        (climate,) = hass.states.async_all("climate")
        self.valve = climate.entity_id

    def mock_radio(self):
        coordinator = self.entry.runtime_data
        coordinator._refresh_ble_device = Mock()
        coordinator._resolve_proxy_source = Mock(return_value=None)
        coordinator.client.connect = AsyncMock()
        coordinator.client.disconnect = AsyncMock()
        return coordinator

    async def test_setup_poll_and_unload(self):
        hass, entry, coordinator = self.hass, self.entry, self.coordinator
        (firmware,) = hass.states.async_all("update")
        self.assertEqual(firmware.state, "on")
        self.assertEqual(firmware.attributes["installed_version"], "1.5.1")
        self.assertEqual(firmware.attributes["latest_version"], "1.5.2")
        self.assertEqual(firmware.attributes["supported_features"], 0)
        self.assertEqual(
            self.session.get.call_args.args[0],
            "https://repo.shelly.cloud/firmware/BLE_DEVICES/SBTR-001AEU.txt",
        )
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
        last_read = "sensor.office_last_successful_status_read"
        self.assertIsNone(hass.states.get(last_read))
        self.assertEqual(hass.states.get(firmware.entity_id).state, "off")
        self.session.get.assert_called_once()
        self.assertTrue(await hass.config_entries.async_unload(entry.entry_id))
        self.assertFalse(hasattr(entry, "runtime_data"))
        self.assertTrue(await hass.config_entries.async_setup(entry.entry_id))
        await hass.async_block_till_done()
        reloaded = hass.states.get(firmware.entity_id)
        self.assertEqual(reloaded.attributes["installed_version"], "1.5.2")
        self.assertEqual(reloaded.state, "off")
        self.assertIsNone(hass.states.get(last_read))

    async def test_late_firmware_retry_cannot_overwrite_reloaded_device(self):
        registry = dr.async_get(self.hass)
        (device,) = dr.async_entries_for_config_entry(registry, self.entry.entry_id)
        original = device.sw_version
        client = self.coordinator.client
        client.async_get_status = AsyncMock(return_value=ShellyBluTrvStatus(pos=25))
        client.async_get_config = AsyncMock(return_value={})
        client.async_get_device_info = AsyncMock(side_effect=TimeoutError)

        async def late_reply(method, params):
            await self.hass.config_entries.async_reload(self.entry.entry_id)
            return {"fw_id": "1.0.0"}

        client.async_rpc_call = AsyncMock(side_effect=late_reply)
        await self.coordinator.async_poll_status()
        client.async_rpc_call.assert_awaited_once_with("Shelly.GetDeviceInfo", None)
        self.assertIsNot(self.entry.runtime_data, self.coordinator)
        self.assertEqual(registry.async_get(device.id).sw_version, original)

    async def test_options_show_last_read_without_enabling_the_sensor_or_polling(self):
        hass, coordinator = self.hass, self.coordinator
        hall = await self.add_hall_valve()
        self.addCleanup(dt_util.set_default_time_zone, dt_util.get_default_time_zone())
        await hass.config.async_set_time_zone("Europe/Warsaw")
        options = hass.config_entries.options

        async def open_options(entry):
            form = await options.async_init(entry.entry_id)
            self.assertEqual(form["data_schema"]({}), {cf.CONF_PREFERRED_PROXY: ""})
            options.async_abort(form["flow_id"])
            return form["description_placeholders"]

        self.assertEqual(
            await open_options(self.entry), {"name": "Office", "last_status_read": "—"}
        )
        coordinator.client.connect.assert_not_awaited()
        coordinator.client.async_get_status = AsyncMock(
            return_value=ShellyBluTrvStatus(pos=25)
        )
        with patch("custom_components.shelly_blu_trv.coordinator.time") as clock:
            clock.time.return_value = 1735689600
            await coordinator.async_reconnect()

        self.assertEqual(
            await open_options(self.entry),
            {"name": "Office", "last_status_read": "2025-01-01 01:00:00 CET"},
        )
        self.assertEqual(
            await open_options(hall), {"name": "Hall", "last_status_read": "—"}
        )
        coordinator.client.connect.assert_awaited_once()
        coordinator.client.async_get_status.assert_awaited_once()
        self.assertIsNone(hass.states.get("sensor.office_last_successful_status_read"))
        self.assertTrue(await hass.config_entries.async_unload(self.entry.entry_id))
        self.assertEqual((await open_options(self.entry))["last_status_read"], "—")

    async def test_unloaded_diagnostics_have_no_bluetooth_history(self):
        self.assertTrue(await self.hass.config_entries.async_unload(self.entry.entry_id))
        self.assertEqual(
            await diagnostics.async_get_config_entry_diagnostics(self.hass, self.entry),
            {"first_pair_failure": None, "ble_attempts": []},
        )

    async def test_renaming_entry_does_not_restart_bluetooth(self):
        probe = trv.ShellyBluTrvCoordinator.async_startup_probe
        probe.reset_mock()
        self.hass.config_entries.async_update_entry(self.entry, title="Study")
        await self.hass.async_block_till_done()
        probe.assert_not_awaited()
        self.assertIs(self.entry.runtime_data, self.coordinator)

    async def test_proxy_changes_only_restart_the_selected_valve_once(self):
        hall = await self.add_hall_valve()
        hall_coordinator = hall.runtime_data
        probe = trv.ShellyBluTrvCoordinator.async_startup_probe
        probe.reset_mock()
        options = self.hass.config_entries.options
        proxy = "02:00:00:00:00:01"
        scanner = Mock(source=proxy)
        device = Mock(
            address=self.entry.data[trv.CONF_DEVICE_ADDRESS], details={"source": proxy}
        )
        devices = [Mock(scanner=scanner, ble_device=device)]
        cf.async_scanner_devices_by_address.return_value = devices

        async def save(source):
            form = await options.async_init(self.entry.entry_id)
            await options.async_configure(
                form["flow_id"], {cf.CONF_PREFERRED_PROXY: source}
            )
            await self.hass.async_block_till_done()
            self.assertEqual(
                self.entry.options[cf.CONF_PREFERRED_PROXY], source or None
            )
            self.assertIs(hall.runtime_data, hall_coordinator)
            return self.entry.runtime_data

        with patch.object(
            trv, "async_scanner_devices_by_address", return_value=devices
        ):
            selected = await save(proxy)
            probe.assert_awaited_once()
            self.assertIsNot(selected, self.coordinator)
            self.assertIs(selected.ble_device, device)
            self.assertIs(await save(proxy), selected)
            probe.assert_awaited_once()
            automatic = await save("")
            self.assertIsNot(automatic, selected)
            self.assertIsNot(automatic.ble_device, device)
            self.assertEqual(probe.await_count, 2)

    async def test_last_status_read_is_diagnostic_and_specific_to_each_valve(self):
        hass = self.hass
        hall_entry = await self.add_hall_valve()
        registry = er.async_get(hass)
        office = "sensor.office_last_successful_status_read"
        hall = "sensor.hall_last_successful_status_read"
        entity = registry.async_get(office)
        self.assertIsNotNone(entity)
        self.assertEqual(entity.entity_category, EntityCategory.DIAGNOSTIC)
        self.assertEqual(entity.device_id, registry.async_get(self.valve).device_id)
        for sensor, entry in ((office, self.entry), (hall, hall_entry)):
            self.assertEqual(
                registry.async_get(sensor).disabled_by,
                er.RegistryEntryDisabler.INTEGRATION,
            )
            self.assertIsNone(hass.states.get(sensor))
            registry.async_update_entity(sensor, disabled_by=None)
            self.assertTrue(await hass.config_entries.async_reload(entry.entry_id))
        await hass.async_block_till_done()
        coordinator = self.mock_radio()
        self.assertEqual(
            hass.states.get(office).attributes["device_class"], "timestamp"
        )
        self.assertEqual(hass.states.get(office).state, "unknown")

        status = ShellyBluTrvStatus(pos=25)
        coordinator.client.async_get_status = AsyncMock(
            side_effect=[status, RpcRejectedError("busy"), status]
        )
        coordinator.client.async_get_config = AsyncMock(return_value={})
        coordinator.client.async_get_device_info = AsyncMock(return_value={})
        with patch("custom_components.shelly_blu_trv.coordinator.time") as clock:
            clock.time.return_value = 1735689600
            await coordinator.async_reconnect()
            self.assertEqual(hass.states.get(office).state, "2025-01-01T00:00:00+00:00")
            self.assertEqual(hass.states.get(hall).state, "unknown")

            clock.time.return_value += 60
            coordinator._async_handle_bluetooth_event(
                Mock(
                    device=None,
                    rssi=-75,
                    manufacturer_data={},
                    service_data={"fcd2": bytes.fromhex("440095016445c80045ce00")},
                ),
                None,
            )
            self.assertEqual(hass.states.get(self.valve).attributes["temperature"], 20)
            coordinator.client.connect.assert_awaited_once()
            self.assertEqual(hass.states.get(office).state, "2025-01-01T00:00:00+00:00")
            await coordinator.async_poll_status()
            self.assertEqual(coordinator.client.async_get_status.await_count, 2)
            self.assertEqual(hass.states.get(office).state, "2025-01-01T00:00:00+00:00")

            # A normal poll advances the timestamp even if the valve didn't move.
            await coordinator._async_update(None)
            self.assertEqual(hass.states.get(office).state, "2025-01-01T00:01:00+00:00")
            self.assertEqual(hass.states.get(hall).state, "unknown")

        self.assertTrue(await hass.config_entries.async_reload(self.entry.entry_id))
        await hass.async_block_till_done()
        self.assertEqual(hass.states.get(office).state, "unknown")

    async def test_reconnect_button_reads_status_during_pause_without_writes(self):
        hass, coordinator = self.hass, self.coordinator
        client = coordinator.client
        client.async_get_status = AsyncMock(side_effect=ConnectionError("Insufficient encryption"))
        client.async_rpc_call = AsyncMock()
        await coordinator.async_poll_status()
        self.assertTrue(coordinator._auth_paused())

        async def press(key):
            entity_id = er.async_get(hass).async_get_entity_id(
                "button", trv.DOMAIN, f"{coordinator.base_unique_id}-{key}"
            )
            self.assertIsNotNone(entity_id, key)
            await hass.services.async_call(
                "button", "press", {"entity_id": entity_id}, blocking=True
            )

        await press("poll_status")
        client.connect.assert_awaited_once()
        client.async_get_status.side_effect = None
        client.async_get_status.return_value = ShellyBluTrvStatus(pos=25, target_C=21)
        await press("reconnect")
        self.assertFalse(coordinator._auth_paused())
        self.assertEqual(hass.states.get(self.valve).attributes["temperature"], 21)
        self.assertEqual(client.async_get_status.await_count, 2)
        self.assertEqual(client.disconnect.await_count, 2)
        client.async_rpc_call.assert_not_awaited()
        self.assertIs(self.entry.runtime_data, coordinator)

    async def test_quick_temperature_steps_only_verify_the_last_target(self):
        client = self.coordinator.client
        target = 19.0
        connecting = asyncio.Event()
        resume = asyncio.Event()

        async def connect():
            connecting.set()
            await resume.wait()

        async def write(method, params):
            nonlocal target
            target = params["target_C"]

        client.connect.side_effect = connect
        client.async_rpc_call = AsyncMock(side_effect=write)
        client.async_get_status = AsyncMock(
            side_effect=lambda: ShellyBluTrvStatus(target_C=target)
        )

        async def set_temperature(value):
            await self.hass.services.async_call(
                "climate",
                "set_temperature",
                {"entity_id": self.valve, "temperature": value},
                blocking=True,
            )

        async with asyncio.timeout(15):
            first = asyncio.create_task(set_temperature(19.5))
            try:
                await connecting.wait()
                previous = self.coordinator._target_request
                last = asyncio.create_task(set_temperature(20))
                await previous.wake.wait()
            finally:
                resume.set()
            results = await asyncio.gather(first, last, return_exceptions=True)

        client.async_rpc_call.assert_awaited_once_with(
            "TRV.SetTarget", {"id": 0, "target_C": 20}
        )
        client.async_get_status.assert_awaited_once()
        self.assertEqual(self.hass.states.get(self.valve).attributes["temperature"], 20)
        self.assertEqual(results, [None, None])

    async def test_firmware_repository_failure_and_recovery(self):
        hass = self.hass
        check = hass.data[update.DATA_FIRMWARE]
        self.assertEqual(check.update_interval, timedelta(days=1))
        (firmware,) = hass.states.async_all("update")
        response = self.session.get.return_value.__aenter__.return_value
        response.text.side_effect = [TimeoutError(), "<html>error</html>", "1.5.0"]
        with self.assertLogs(update.__name__, level="ERROR"):
            for _ in range(2):
                await check.async_refresh()
                self.assertEqual(hass.states.get(firmware.entity_id).state, "unknown")
        await check.async_refresh()
        self.assertEqual(hass.states.get(firmware.entity_id).state, "off")
        self.coordinator.client.connect.assert_not_awaited()

    async def add_hall_valve(self):
        hass = self.hass
        address = "02:00:00:00:AB:CE"
        device = Mock(address=address, details={})
        info = Mock(address=address, device=device, manufacturer_data={})
        with (
            patch.object(cf, "async_discovered_service_info", return_value=[info]),
            patch.object(trv, "async_ble_device_from_address", return_value=device),
        ):
            flow = hass.config_entries.flow
            step = await flow.async_init(trv.DOMAIN, context={"source": "user"})
            step = await flow.async_configure(
                step["flow_id"], {CONF_ADDRESS: address, "name": "Hall"}
            )
            result = await flow.async_configure(step["flow_id"], {})
            await hass.async_block_till_done()
        return result["result"]

    async def test_shared_firmware_check_survives_first_valve_unload(self):
        hass = self.hass
        (first,) = hass.states.async_all("update")
        hall = await self.add_hall_valve()
        self.assertEqual(len(hass.states.async_all("update")), 2)
        self.session.get.assert_called_once()
        self.assertTrue(await hass.config_entries.async_unload(self.entry.entry_id))
        check = hass.data[update.DATA_FIRMWARE]
        response = self.session.get.return_value.__aenter__.return_value
        response.text.return_value = "20261201-120000/v1.5.10@abcd1234"
        await check.async_refresh()
        (remaining,) = (
            state
            for state in hass.states.async_all("update")
            if state.entity_id != first.entity_id
        )
        self.assertEqual(remaining.state, "on")
        self.assertEqual(remaining.attributes["latest_version"], "1.5.10")
        self.assertTrue(await hass.config_entries.async_unload(hall.entry_id))
        self.assertFalse(list(check.async_contexts()))

    async def action(self, name, **data):
        if "config_entry_id" not in data:
            data.setdefault("valve", self.valve)
        return await self.hass.services.async_call(
            trv.DOMAIN,
            name,
            data,
            blocking=True,
            return_response=name in ("list_schedule_rules", "add_schedule_rule"),
        )

    async def test_schedule_picker_only_offers_trv_climates(self):
        integration = await loader.async_get_integration(self.hass, trv.DOMAIN)
        actions = await self.hass.async_add_executor_job(
            _load_services_file, integration
        )
        self.assertEqual(
            set(actions), set(self.hass.services.async_services()[trv.DOMAIN])
        )
        for action in actions.values():
            self.assertNotIn("config_entry_id", action["fields"])
            valve = action["fields"]["valve"]
            self.assertTrue(valve["required"])
            selector = valve["selector"]["entity"]
            self.assertFalse(selector.get("multiple", False))
            self.assertEqual(
                selector["filter"], [{"domain": ["climate"], "integration": trv.DOMAIN}]
            )

    async def test_schedule_write_only_reaches_selected_valve(self):
        hall = await self.add_hall_valve()
        office_rpc = self.coordinator.async_rpc_command = AsyncMock()
        coordinator = hall.runtime_data
        hall_rpc = coordinator.async_rpc_command = AsyncMock(return_value=None)
        await self.action(
            "update_schedule_rule", valve="climate.hall", rule_id=0, enable=False
        )
        hall_rpc.assert_awaited_once_with(
            "Trv.UpdateScheduleRule", {"id": 0, "rule_id": 0, "rule": {"enable": False}}
        )
        office_rpc.assert_not_awaited()

    async def test_schedule_target_validation_and_legacy_yaml(self):
        rpc = self.coordinator.async_rpc_command = AsyncMock(
            return_value={"schedule_rev": 1, "rules": []}
        )
        other = er.async_get(self.hass).async_get_or_create("climate", "demo", "other")
        for data in (
            {},
            {"valve": "climate.unknown"},
            {"valve": other.entity_id},
            {"valve": self.hass.states.async_all("sensor")[0].entity_id},
            {"valve": self.valve, "config_entry_id": self.entry.entry_id},
        ):
            with (
                self.subTest(data=data),
                self.assertRaises((Invalid, ServiceValidationError)),
            ):
                await self.hass.services.async_call(
                    trv.DOMAIN,
                    "remove_schedule_rule",
                    {"rule_id": 0, **data},
                    blocking=True,
                )
        rpc.assert_not_awaited()
        self.assertEqual(
            await self.action(
                "list_schedule_rules", config_entry_id=self.entry.entry_id
            ),
            rpc.return_value,
        )

    async def test_schedule_actions_and_unload(self):
        rpc = self.coordinator.client.async_rpc_call = AsyncMock()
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
        current = self.entry.runtime_data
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
            with self.subTest(data=data), self.assertRaises(Invalid):
                await self.action("add_schedule_rule", **data)
        for data in (
            {"rule_id": 1},
            {"rule_id": -1, "enable": True},
            {"rule_id": 1.5, "pos": 0},
            {"rule_id": 1, "pos": 0, "target_c": 20},
        ):
            with self.subTest(data=data), self.assertRaises(Invalid):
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

    async def test_schedule_switch_recovers_on_next_poll_without_another_write(self):
        client = self.coordinator.client
        client.async_get_status = AsyncMock(
            return_value=ShellyBluTrvStatus(target_C=20, schedule_rev=0)
        )
        client.async_get_config = AsyncMock(return_value={"min_valve_position": 0})
        client.async_get_device_info = AsyncMock(return_value={})
        rule = {"rule_id": 0, "timespec": "0 30 5 * * *", "target_C": 21.5}
        rpc = client.async_rpc_call = AsyncMock(
            side_effect=[
                TimeoutError(),
                {"schedule_rev": 0, "rules": [{**rule, "enable": True}]},
                None,
                TimeoutError(),
                {"schedule_rev": 1, "rules": [{**rule, "enable": False}]},
            ]
        )

        async def poll():
            await self.coordinator._async_update(None)
            await self.hass.async_block_till_done()

        await poll()
        self.assertEqual(client.connect.await_count, 1)
        self.assertEqual(rpc.await_count, 1)
        await poll()
        (switch,) = [
            s for s in self.hass.states.async_all("switch") if "rule_id" in s.attributes
        ]
        self.assertEqual(switch.state, "on")
        with self.assertRaises(HomeAssistantError):
            await self.hass.services.async_call(
                "switch", "turn_off", {"entity_id": switch.entity_id}, blocking=True
            )
        self.assertEqual(self.hass.states.get(switch.entity_id).state, "unavailable")
        await poll()
        self.assertEqual(self.hass.states.get(switch.entity_id).state, "off")
        await poll()
        self.assertEqual(client.connect.await_count, 5)
        self.assertEqual(
            [call.args[0] for call in rpc.await_args_list],
            ["Trv.ListScheduleRules"] * 2
            + ["Trv.UpdateScheduleRule"]
            + ["Trv.ListScheduleRules"] * 2,
        )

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
