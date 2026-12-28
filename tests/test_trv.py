"""Regression tests for BLE transactions and the Home Assistant climate entity."""

import asyncio
import errno
import json
import unittest
from datetime import datetime
from unittest.mock import AsyncMock, Mock, patch

from bleak_retry_connector import BleakConnectionError, BleakOutOfConnectionSlotsError
from homeassistant.components.climate import HVACMode
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.util.unit_system import METRIC_SYSTEM

from custom_components.shelly_blu_trv import coordinator as co
from custom_components.shelly_blu_trv import shelly_ble as ble
from custom_components.shelly_blu_trv.climate import ShellyBluTrvClimate
from custom_components.shelly_blu_trv.coordinator import COMMAND_FAILED
from custom_components.shelly_blu_trv.diagnostics import (
    async_get_config_entry_diagnostics,
)


class RpcTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = ble.ShellyBluTrvBleClient(Mock(), "test")
        self.client._client = AsyncMock()
        self.client._connected = True
        self.client._mtu = 247
        self.client._client.services = Mock()
        self.client._client.services.get_characteristic.return_value.properties = [
            "read"
        ]
        self.enterContext(patch.object(ble, "_next_rpc_id", return_value=7))

    def responses(self, *frames):
        chunks = []
        for frame in frames:
            body = json.dumps(frame).encode()
            chunks.extend([len(body).to_bytes(4, "big"), body[:8], body[8:]])
        self.client._client.read_gatt_char.side_effect = chunks

    async def test_first_pair_failure_survives_retries_in_diagnostics(self):
        entry = Mock(runtime_data=Mock(client=self.client))
        backend = self.client._client
        backend.is_connected = True
        backend.pair.side_effect = [
            ble.BleakError("private address: Pairing failed due to error: 80"),
            ble.BleakError("private address is not connected"),
            TimeoutError(),
            TimeoutError(),
        ]
        with patch.object(ble, "PAIR_RETRY_DELAY", 0):
            for code in (5, 15):
                self.client._pair_attempted = False  # Fresh connection
                denied = ble.BleakError(f"private GATT error={code}")
                self.assertFalse(await self.client._async_secure_link(denied))
        data = await async_get_config_entry_diagnostics(Mock(), entry)
        failure = data["first_pair_failure"]
        self.assertEqual(failure["gatt_error"], 5)
        self.assertEqual(failure["pairing_error"], 80)
        self.assertIsNotNone(datetime.fromisoformat(failure["time_utc"]).tzinfo)
        self.assertNotIn("private", json.dumps(data))
        self.assertEqual(backend.pair.await_count, 4)

    async def test_pair_retry_on_live_link_can_recover_without_a_failure_record(self):
        backend = self.client._client
        backend.is_connected = True
        backend.pair.side_effect = [ble.BleakError("Pairing failed due to error: 80"), None]
        with patch.object(ble, "PAIR_RETRY_DELAY", 0):
            self.assertTrue(await self.client._async_secure_link(ble.BleakError("error=15")))
        self.assertEqual(backend.pair.await_count, 2)
        self.assertIsNone(self.client.first_pair_failure)

    async def test_status_without_pairing_ends_the_failure_series(self):
        backend = self.client._client
        backend.is_connected = False
        backend.pair.side_effect = [ble.BleakError("Pairing failed due to error: 80"), TimeoutError()]
        self.assertFalse(await self.client._async_secure_link(ble.BleakError("error=5")))
        self.client._pair_attempted = False
        backend.is_connected = True
        self.responses({"id": 7, "result": {"pos": 25}})
        self.assertEqual((await self.client.async_get_status()).pos, 25)
        backend.pair.assert_awaited_once()
        self.assertEqual(self.client.first_pair_failure["pairing_error"], 80)
        self.assertIn("recovered_at_utc", self.client.first_pair_failure)

        backend.is_connected = False
        self.assertFalse(await self.client._async_secure_link(ble.BleakError("error=15")))
        self.assertNotIn("recovered_at_utc", self.client.first_pair_failure)
        self.assertEqual(self.client.first_pair_failure["gatt_error"], 15)
        self.assertEqual(self.client.first_pair_failure["error_type"], "TimeoutError")
        self.assertIsNone(self.client.first_pair_failure["pairing_error"])

    async def test_cancelling_a_pair_retry_preserves_the_original_denial(self):
        backend = self.client._client
        backend.is_connected = True
        retrying = asyncio.Event()

        async def pair():
            if backend.pair.await_count == 1:
                raise ble.BleakError("Pairing failed due to error: 80")
            retrying.set()
            await asyncio.Future()

        backend.pair.side_effect = pair
        with patch.object(ble, "PAIR_RETRY_DELAY", 0):
            task = asyncio.create_task(self.client._async_secure_link(ble.BleakError("error=5")))
            await asyncio.wait_for(retrying.wait(), timeout=1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertIsNotNone(self.client.first_pair_failure)
        self.assertEqual(self.client.first_pair_failure["pairing_error"], 80)

    async def test_disconnect_during_pair_retry_delay(self):
        backend = self.client._client
        backend.is_connected = True
        denied = ble.BleakError(
            "Bluetooth GATT Error handle=88 error=5 description=Insufficient authentication"
        )
        backend.write_gatt_char.side_effect = [None, denied]

        async def fail_pair():
            asyncio.get_running_loop().call_soon(setattr, backend, "is_connected", False)
            raise ble.BleakError("Pairing failed due to error: 80")

        backend.pair.side_effect = fail_pair
        with (
            patch.object(ble, "PAIR_RETRY_DELAY", 0),
            self.assertRaises(ble.BleakError) as raised,
        ):
            await self.client.async_get_status()
        self.assertIs(raised.exception, denied)
        backend.pair.assert_awaited_once()
        self.assertEqual(self.client.first_pair_failure["pairing_error"], 80)
        self.assertEqual(backend.write_gatt_char.await_count, 2)
        self.assertEqual(backend.write_gatt_char.await_args.args[0], ble.SHELLY_RPC_DATA_UUID)

    async def test_notifications_wake_two_calls_on_one_link(self):
        backend = self.client._client
        backend.services.get_characteristic.return_value.properties = ["notify"]
        self.responses(
            {"id": 7, "result": {"pos": 0}}, {"id": 7, "result": {"enable": True}}
        )

        async def write(uuid, data, **kwargs):
            if uuid == ble.SHELLY_RPC_DATA_UUID:
                callback = backend.start_notify.await_args.args[1]
                callback(None, b"\x00\x00\x00\x20")

        backend.write_gatt_char.side_effect = write
        async with asyncio.timeout(0.3):
            self.assertEqual((await self.client.async_get_status()).pos, 0)
            self.assertTrue((await self.client.async_get_config())["enable"])
        backend.start_notify.assert_awaited_once()
        self.assertEqual(
            backend.start_notify.await_args.args[0], ble.SHELLY_RPC_RX_CTL_UUID
        )

    async def test_notification_unavailable_or_lost(self):
        backend = self.client._client
        backend.services.get_characteristic.return_value.properties = ["indicate"]
        self.responses({"id": 7, "result": {"pos": 12}})
        backend.start_notify.side_effect = ble.BleakError("unsupported")
        self.assertEqual((await self.client.async_get_status()).pos, 12)
        backend.start_notify.assert_awaited_once()

    async def test_encrypted_tx_control_precedes_protected_subscription(self):
        backend = self.client._client
        backend.services.get_characteristic.return_value.properties = ["notify"]
        self.responses({"id": 7, "result": {"pos": 21}})
        protected = ble.BleakError("error=15 description=Insufficient encryption")
        backend.write_gatt_char.side_effect = [protected, None, None]

        async def subscribe(uuid, callback):
            if not backend.pair.await_count:
                self.fail("subscription before pairing")

        backend.start_notify.side_effect = subscribe
        self.assertEqual((await self.client.async_get_status()).pos, 21)
        backend.pair.assert_awaited_once()
        self.assertEqual(backend.start_notify.await_count, 1)

    async def test_silent_subscription_polls_without_resending(self):
        backend = self.client._client
        backend.services.get_characteristic.return_value.properties = ["notify"]
        self.responses({"id": 7, "result": {"pos": 21}})
        self.assertEqual((await self.client.async_get_status()).pos, 21)
        backend.start_notify.assert_awaited_once()
        self.assertEqual(backend.write_gatt_char.await_count, 2)

    async def test_stale_then_current(self):
        self.responses(
            {"id": 6, "result": {"pos": 42}},
            {"id": 7, "result": {"pos": 0, "target_C": 4.0}},
        )
        status = await self.client.async_get_status()
        self.assertEqual((status.pos, status.target_C), (0, 4.0))

    async def test_missing_id_does_not_acknowledge_write(self):
        self.responses({"result": None})
        with self.assertRaises(TimeoutError):
            await self.client.async_rpc_call(
                "TRV.SetTarget", {"id": 0, "target_C": 4}, timeout=0.8
            )

    async def test_truncated_json(self):
        body = b'{"id":7,"result":'
        self.client._client.read_gatt_char.side_effect = [
            len(body).to_bytes(4, "big"),
            body,
        ]
        with self.assertRaises(json.JSONDecodeError):
            await self.client.async_get_status()

    async def test_empty_data_is_bounded(self):
        async def read(uuid):
            await asyncio.sleep(0.01)
            return (
                bytes.fromhex("00000020") if uuid == ble.SHELLY_RPC_RX_CTL_UUID else b""
            )

        self.client._client.read_gatt_char.side_effect = read
        async with asyncio.timeout(2):
            with self.assertRaises(TimeoutError):
                await self.client.async_rpc_call("TRV.GetStatus", timeout=0.8)

    async def test_null_write_success(self):
        self.responses({"id": 7, "result": None})
        self.assertTrue(await self.client.async_set_target_temperature(4.5))

    async def test_error_is_not_write_success(self):
        self.responses({"id": 7, "error": {"code": 400, "message": "invalid"}})
        with self.assertRaises(ConnectionError):
            await self.client.async_set_target_temperature(4.5)

    async def test_missing_status_is_not_fresh(self):
        self.responses({"id": 7, "result": None})
        with self.assertRaises(ConnectionError):
            await self.client.async_get_status()


class ClimateTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.coordinator = Mock(
            state=ble.ShellyBluTrvState(), base_unique_id="test", device_name="test"
        )
        self.entity = ShellyBluTrvClimate(self.coordinator)
        self.entity.async_write_ha_state = Mock()

    async def test_failed_verification_preserves_target(self):
        self.coordinator.state.status.target_C = 4
        self.coordinator.async_set_target_verified = AsyncMock(return_value=False)
        with self.assertRaises(HomeAssistantError):
            await self.entity.async_set_temperature(temperature=4.5)
        self.assertEqual(self.coordinator.state.status.target_C, 4)
        self.assertIsNone(self.coordinator.state.bthome.target_temperature)

    async def test_failed_boost_preserves_state(self):
        self.coordinator.async_write_command = AsyncMock(
            side_effect=HomeAssistantError("failed")
        )
        with self.assertRaises(HomeAssistantError):
            await self.entity.async_set_preset_mode("boost")
        self.assertFalse(self.coordinator.state.status.boost_active)

    async def test_config_limits(self):
        status = self.coordinator.state.status
        status.min_target_C, status.max_target_C = 4, 28
        self.entity._update_attrs()
        self.assertEqual((self.entity.min_temp, self.entity.max_temp), (4, 28))


class CoordinatorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(
            patch(
                "homeassistant.components.bluetooth.update_coordinator.async_address_present",
                return_value=True,
            )
        )
        self.enterContext(patch.object(co, "_fallback_queue", co._ProxyQueue()))
        self.enterContext(patch.object(co, "PROXY_COOLDOWN", 0))
        if hasattr(co.bluetooth, "async_register_advertisement_callback"):
            self.enterContext(patch.object(co.bluetooth, "async_register_advertisement_callback"))
        self.enterContext(patch.object(co, "RETRY_DELAY", 0))
        self.enterContext(patch.object(co, "MAX_RETRIES", 2))
        self.c = co.ShellyBluTrvCoordinator(
            Mock(data={}), Mock(), "test", "test", config_entry=Mock(entry_id="entry")
        )
        self.c.config_entry.runtime_data = self.c
        self.enterContext(patch.object(ir, "IssueRegistryStore"))
        self.issues = ir.async_get(self.c.hass).issues
        self.c._refresh_ble_device = Mock()
        self.c._resolve_proxy_source = Mock(return_value=None)
        self.c.async_update_listeners = Mock()
        self.client = self.c.client
        self.client.connect = AsyncMock()
        self.client.disconnect = AsyncMock()

    def mock_schedule_poll(self, revision):
        status = ble.ShellyBluTrvStatus(target_C=20, schedule_rev=revision)
        self.client.async_get_status = AsyncMock(return_value=status)
        self.client.async_get_config = AsyncMock(return_value={"min_valve_position": 0})
        self.client.async_get_device_info = AsyncMock(return_value={})
        return status

    async def test_unchanged_status_does_not_repeat_mismatched_schedule_read(self):
        self.mock_schedule_poll(1)
        self.client.async_rpc_call = AsyncMock(
            return_value={"schedule_rev": 2, "rules": []}
        )
        await self.c._async_update(None)
        await self.c._async_update(None)
        self.client.async_rpc_call.assert_awaited_once_with(
            "Trv.ListScheduleRules", {"id": 0}
        )

    async def test_schedule_retry_is_limited_to_one_follow_up_poll(self):
        status = self.mock_schedule_poll(0)
        rpc = self.client.async_rpc_call = AsyncMock(
            side_effect=[
                TimeoutError(),
                TimeoutError(),
                {"schedule_rev": 1, "rules": []},
            ]
        )
        for expected in (1, 2, 2):
            await self.c._async_update(None)
            self.assertEqual(rpc.await_count, expected)
            self.assertIsNone(self.c.schedule_rules)
        status.schedule_rev = 1
        await self.c._async_update(None)
        self.assertEqual(self.c.schedule_rules, {})
        self.assertEqual(self.client.connect.await_count, 4)

    async def test_schedule_rejection_does_not_queue_another_read(self):
        self.mock_schedule_poll(1)
        rpc = self.client.async_rpc_call = AsyncMock(
            side_effect=ble.RpcRejectedError("unknown method")
        )
        await self.c._async_update(None)
        await self.c._async_update(None)
        rpc.assert_awaited_once_with("Trv.ListScheduleRules", {"id": 0})

    async def test_lost_schedule_write_reply_refreshes_only_the_list(self):
        self.c.state.status.schedule_rev = 0
        self.mock_schedule_poll(0)
        rpc = self.client.async_rpc_call = AsyncMock(
            side_effect=[TimeoutError(), {"schedule_rev": 0, "rules": []}]
        )
        result = await self.c.async_rpc_command(
            "Trv.RemoveScheduleRule", {"id": 0, "rule_id": 1}
        )
        self.assertIs(result, COMMAND_FAILED)
        await self.c._async_update(None)
        await self.c._async_update(None)
        self.assertEqual(self.c.schedule_rules, {})
        self.assertEqual(
            [call.args[0] for call in rpc.await_args_list],
            ["Trv.RemoveScheduleRule", "Trv.ListScheduleRules"],
        )

    async def test_status_rejection_is_not_a_bond_failure(self):
        self.client.async_get_status = AsyncMock(
            side_effect=ble.RpcRejectedError("unauthorized")
        )
        self.c._notify_bond_failure = Mock()
        await self.c._async_update(None)
        self.client.connect.assert_awaited_once()
        self.c._notify_bond_failure.assert_not_called()
        self.assertEqual(self.c._auth_failed_at, 0)
        self.assertEqual(self.c.state.last_rpc_poll, 0)

    async def test_first_auth_failure_after_restart_recovers_without_notice(self):
        self.client.async_get_status = AsyncMock(
            side_effect=[ble.BleakError("Insufficient encryption"), ble.ShellyBluTrvStatus(pos=42)]
        )
        self.client.async_get_config = AsyncMock(return_value={})
        self.client.async_get_device_info = AsyncMock(return_value={})
        with self.assertRaises(HomeAssistantError):
            await self.c.async_poll_status()
        with self.assertRaises(HomeAssistantError):
            await self.c.async_poll_status()
        self.client.connect.assert_awaited_once()
        self.assertFalse(self.issues)

        self.c._auth_failed_at -= 300
        await self.c.async_poll_status()
        self.assertEqual(self.c.state.status.pos, 42)
        self.assertFalse(self.issues)

    async def test_queued_requests_respect_startup_auth_pause(self):
        async def denied():
            await asyncio.sleep(0)  # Let the other requests queue behind this poll.
            raise ble.BleakError("Insufficient encryption")

        self.client.async_get_status = AsyncMock(side_effect=denied)
        self.client.async_rpc_call = AsyncMock()
        failed, paused, result = await asyncio.gather(
            self.c.async_poll_status(),
            self.c.async_poll_status(),
            self.c.async_rpc_command("TRV.GetStatus", {"id": 0}),
            return_exceptions=True,
        )
        self.assertIsInstance(failed, HomeAssistantError)
        self.assertIsInstance(paused, HomeAssistantError)
        self.client.connect.assert_awaited_once()
        self.assertIs(result, COMMAND_FAILED)
        self.assertFalse(self.issues)

    async def test_startup_probe_leaves_proxy_free_while_waiting_for_device(self):
        self.client.async_set_time = AsyncMock()
        # A manual refresh holds the device lock and still needs the proxy.
        async with self.c._device_lock:
            probe = asyncio.create_task(self.c._async_startup_probe_impl())
            await asyncio.sleep(0)  # Run the probe until it waits for the device.
            self.assertTrue(self.c._probe_in_progress)
            self.client.connect.assert_not_awaited()
            proxy_busy = co._fallback_queue.locked()

        await asyncio.wait_for(probe, timeout=1)
        self.assertFalse(proxy_busy)
        self.client.async_set_time.assert_awaited_once()

    async def test_failed_probe_preserves_auth_pause(self):
        denied = ble.BleakError("Insufficient encryption")
        self.client.async_get_status = AsyncMock(side_effect=denied)
        self.client.async_set_time = AsyncMock(side_effect=denied)
        with self.assertRaises(HomeAssistantError):
            await self.c.async_poll_status()
        await self.c.async_startup_probe()
        with self.assertRaises(HomeAssistantError):
            await self.c.async_poll_status()
        self.client.async_get_status.assert_awaited_once()

    async def test_failed_reconnect_leaves_ordinary_requests_paused(self):
        self.c._auth_failed_at = co.time.time()
        self.client.async_get_status = AsyncMock(side_effect=ConnectionError("link dropped"))
        self.client.async_rpc_call = AsyncMock()
        with self.assertRaises(HomeAssistantError) as caught:
            await self.c.async_reconnect()
        self.assertEqual(caught.exception.translation_key, "reconnect_failed")
        with self.assertRaises(HomeAssistantError):
            await self.c.async_poll_status()
        result = await self.c.async_rpc_command("TRV.GetStatus", {"id": 0})
        self.assertIs(result, COMMAND_FAILED)
        self.client.connect.assert_awaited_once()
        self.client.disconnect.assert_awaited_once()
        self.client.async_rpc_call.assert_not_awaited()

    async def test_reconnect_respects_preferred_proxy(self):
        self.c._refresh_ble_device.side_effect = ConnectionError("wrong proxy")
        with self.assertRaises(HomeAssistantError) as caught:
            await self.c.async_reconnect()
        self.assertEqual(caught.exception.translation_placeholders, {"name": "test"})
        self.client.connect.assert_not_awaited()

    async def test_dropped_link_retries_the_read_without_an_auth_notice(self):
        for error in (
            OSError(errno.ENODEV, "No such device"),
            BleakConnectionError("ESP_GATT_CONN_TERMINATE_PEER_USER"),
            ble.BleakError(
                "Peripheral test changed connection status while waiting for "
                "BluetoothGATTErrorResponse: Unknown error (19)"
            ),
            ble.BleakError("Bluetooth GATT Error handle=88 error=259 description=Unknown error"),
        ):
            with (
                self.subTest(error=error),
                patch.object(self.c, "_auth_failed_at", 0),
                patch.object(ir, "async_create_issue") as create,
            ):
                self.client.async_rpc_call = AsyncMock(side_effect=[error, {"pos": 0}])
                result = await self.c.async_rpc_command("TRV.GetStatus", {"id": 0})
                self.assertEqual(result, {"pos": 0})
                self.assertEqual(self.client.async_rpc_call.await_count, 2)
                create.assert_not_called()

    async def test_lost_reply_does_not_replay_settings_or_flags(self):
        for method in ("Trv.SetConfig", "TRV.SetFlag", "TRV.ClearFlag"):
            with self.subTest(method=method):
                self.client.async_rpc_call = AsyncMock(
                    side_effect=[ble.BleakError("ESP_GATT_CONN_TERMINATE_PEER_USER"), None]
                )
                self.assertIs(await self.c.async_rpc_command(method), COMMAND_FAILED)
                self.client.async_rpc_call.assert_awaited_once()

    async def test_new_mode_supersedes_failed_connection_before_retry(self):
        climate = ShellyBluTrvClimate(self.c)
        climate.async_write_ha_state = Mock()
        failed = asyncio.Event()

        async def connect():
            if not failed.is_set():
                failed.set()
                raise BleakConnectionError("timeout")

        self.client.connect.side_effect = connect
        rpc = self.client.async_rpc_call = AsyncMock(return_value=None)
        self.enterContext(patch.object(co, "RETRY_DELAY", 10))
        async with asyncio.timeout(1):
            older = asyncio.create_task(climate.async_set_hvac_mode(HVACMode.HEAT))
            await failed.wait()
            await climate.async_set_hvac_mode(HVACMode.OFF)
            with self.assertRaises(HomeAssistantError):
                await older
        rpc.assert_awaited_once_with(
            "Trv.SetConfig", {"id": 0, "config": {"enable": False}}
        )
        self.assertEqual(climate.hvac_mode, HVACMode.OFF)

    async def test_boost_cancel_while_connecting_prevents_late_start(self):
        climate = ShellyBluTrvClimate(self.c)
        climate.async_write_ha_state = Mock()
        connecting = asyncio.Event()
        release = asyncio.Event()

        async def connect():
            connecting.set()
            await release.wait()

        self.client.connect.side_effect = connect
        rpc = self.client.async_rpc_call = AsyncMock(return_value=None)
        start = asyncio.create_task(climate.async_set_preset_mode("boost"))
        await asyncio.wait_for(connecting.wait(), 1)
        asyncio.get_running_loop().call_soon(release.set)
        await climate.async_set_preset_mode("none")
        with self.assertRaises(HomeAssistantError):
            await start
        self.assertFalse(self.c.state.status.boost_active)
        self.assertNotIn("TRV.SetBoost", [call.args[0] for call in rpc.await_args_list])

    async def test_clear_boost_after_caller_cancelled_during_write(self):
        climate = ShellyBluTrvClimate(self.c)
        climate.async_write_ha_state = Mock()
        sent = asyncio.Event()
        release = asyncio.Event()
        disconnected = asyncio.Event()

        async def send(method, params):
            sent.set()
            await release.wait()

        rpc = self.client.async_rpc_call = AsyncMock(side_effect=send)
        self.client.disconnect.side_effect = disconnected.set
        start = asyncio.create_task(climate.async_set_preset_mode("boost"))
        await asyncio.wait_for(sent.wait(), 1)
        start.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await start
        release.set()
        await asyncio.wait_for(disconnected.wait(), 1)
        await climate.async_set_preset_mode("none")
        self.assertEqual(
            [call.args[0] for call in rpc.await_args_list],
            ["TRV.SetBoost", "TRV.ClearBoost"],
        )

    async def test_unrelated_setting_does_not_cancel_heat_retry(self):
        self.client.connect.side_effect = [TimeoutError(), None, None]
        rpc = self.client.async_rpc_call = AsyncMock(return_value=None)
        heat = {"id": 0, "config": {"enable": True}}
        position = {"id": 0, "config": {"min_valve_position": 5}}
        await asyncio.gather(
            self.c.async_write_command("Trv.SetConfig", heat),
            self.c.async_write_command("Trv.SetConfig", position),
        )
        self.assertCountEqual(
            [call.args[1] for call in rpc.await_args_list], [position, heat]
        )

    async def test_unload_stops_pending_mode_without_writing(self):
        with (
            patch.object(co.ActiveBluetoothDataUpdateCoordinator, "async_start"),
            patch.object(co, "async_track_time_interval"),
        ):
            unload = self.c.async_start()
        self.client.connect.side_effect = unload
        rpc = self.client.async_rpc_call = AsyncMock(return_value=None)
        with self.assertRaises(HomeAssistantError):
            await self.c.async_write_command(
                "Trv.SetConfig", {"id": 0, "config": {"enable": True}}
            )
        rpc.assert_not_awaited()
        self.client.disconnect.assert_awaited_once()

    async def test_opposite_flag_commands_share_only_their_own_setting(self):
        rpc = self.client.async_rpc_call = AsyncMock(return_value=None)
        silent = {"id": 0, "flag": "silent_mode"}
        floor = {"id": 0, "flag": "floor_heating"}
        results = await asyncio.gather(
            self.c.async_rpc_command("TRV.SetFlag", silent),
            self.c.async_rpc_command("TRV.SetFlag", floor),
            self.c.async_rpc_command("TRV.ClearFlag", silent),
        )
        self.assertEqual(results, [COMMAND_FAILED, None, None])
        self.assertEqual(
            [call.args for call in rpc.await_args_list],
            [("TRV.SetFlag", floor), ("TRV.ClearFlag", silent)],
        )

    async def test_gatt_security_errors_pause_commands(self):
        for code, reason in (
            (5, "Insufficient authentication"),
            (8, "Insufficient authorization"),
            (12, "Insufficient key size"),
            (137, "Auth fail"),
            (142, "Not encrypted"),
        ):
            error = ble.BleakError(
                f"Bluetooth GATT Error handle=88 error={code} description={reason}"
            )
            with self.subTest(code=code), patch.object(self.c, "_auth_failed_at", 0):
                self.client.async_get_status = AsyncMock(side_effect=error)
                with self.assertRaises(HomeAssistantError):
                    await self.c.async_poll_status()
                with self.assertRaises(HomeAssistantError):
                    await self.c.async_poll_status()
                self.client.async_get_status.assert_awaited_once()

    async def test_auth_notice_uses_actual_pause_and_avoids_guessing_the_cause(self):
        error = ble.BleakError("error=15 description=Insufficient encryption")
        self.client._link_secured_before = True
        self.client.async_get_status = AsyncMock(side_effect=error)
        await self.c._async_update(None)
        (issue,) = self.issues.values()
        self.assertEqual(issue.translation_key, "pairing_failed")
        self.assertEqual(
            issue.translation_placeholders,
            {"name": "test", "address": "test", "minutes": "5"},
        )

    async def test_auth_notice_clears_on_status_then_can_recur(self):
        denied = ble.BleakError("Insufficient encryption")
        self.client.async_get_status = AsyncMock(
            side_effect=[denied, denied, ble.ShellyBluTrvStatus(pos=0), denied]
        )
        self.client.async_get_config = AsyncMock(return_value={})
        self.client.async_get_device_info = AsyncMock(return_value={})
        await self.c._async_update(None)
        self.assertFalse(self.issues)
        self.c._auth_failed_at -= 300
        await self.c._async_update(None)
        (issue,) = self.issues.values()
        self.assertEqual(issue.translation_placeholders["minutes"], "30")
        self.c._auth_failed_at -= co.AUTH_RETRY_INTERVAL
        await self.c._async_update(None)
        self.assertEqual(self.c.state.status.pos, 0)
        self.assertFalse(self.issues)
        await self.c._async_update(None)
        (new_issue,) = self.issues.values()
        self.assertEqual(new_issue.issue_id, issue.issue_id)
        self.assertEqual(new_issue.translation_placeholders["minutes"], "5")

    async def test_late_status_during_unload_cannot_clear_auth_notice(self):
        with (
            patch.object(co.ActiveBluetoothDataUpdateCoordinator, "async_start"),
            patch.object(co, "async_track_time_interval"),
        ):
            stop = self.c.async_start()
        self.c._notify_bond_failure()
        (issue,) = self.issues.values()

        async def late_status():
            # HA runs the stop callback before removing runtime_data.
            stop()
            return ble.ShellyBluTrvStatus(pos=25)

        self.client.async_get_status = AsyncMock(side_effect=late_status)
        await self.c.async_reconnect()
        self.client.async_get_status.assert_awaited_once()
        self.assertEqual(list(self.issues.values()), [issue])

    async def test_old_coordinator_cannot_change_reloaded_entry_notice(self):
        denied = ble.BleakError("Insufficient encryption")
        old = self.c
        current = co.ShellyBluTrvCoordinator(
            old.hass, Mock(), "test", "test", config_entry=old.config_entry
        )
        old.config_entry.runtime_data = current
        current._retry_transport_error(denied)
        current._auth_failed_at -= 300
        current._retry_transport_error(denied)
        (issue,) = self.issues.values()
        old._apply_status(ble.ShellyBluTrvStatus(pos=0))
        old._retry_transport_error(denied)
        self.assertEqual(list(self.issues.values()), [issue])
        current._apply_status(ble.ShellyBluTrvStatus(pos=0))
        self.assertFalse(self.issues)

    async def test_advertisement_during_metadata_survives(self):
        async def config():
            info = Mock(
                device=None,
                rssi=-74,
                manufacturer_data={},
                service_data={
                    "fcd2": bytes.fromhex("440095016445c80045ce00540428000300")
                },
            )
            with patch.object(
                co.ActiveBluetoothDataUpdateCoordinator, "_async_handle_bluetooth_event"
            ):
                self.c._async_handle_bluetooth_event(info, None)
            return {"enable": True}

        self.client.async_get_status = AsyncMock(
            return_value=ble.ShellyBluTrvStatus(target_C=4, current_C=19)
        )
        self.client.async_get_config = AsyncMock(side_effect=config)
        self.client.async_get_device_info = AsyncMock(return_value={})
        await self.c._async_update(None)
        self.assertEqual(self.c.state.bthome.target_temperature, 20)
        self.assertEqual(self.c.state.bthome.current_temperature, 20.6)
        self.assertEqual(self.c._confirmed_target, 20)

    async def test_failed_entity_writes_do_not_update_state(self):
        from custom_components.shelly_blu_trv.button import _identify
        from custom_components.shelly_blu_trv.number import (
            ShellyBluTrvExternalTemp,
            ShellyBluTrvMinValvePosition,
        )
        from custom_components.shelly_blu_trv.switch import (
            SWITCH_DESCRIPTIONS,
            ShellyBluTrvSwitch,
        )

        self.c.async_rpc_command = AsyncMock(return_value=COMMAND_FAILED)
        self.c.state.status.floor_heating = False
        self.c.state.status.min_valve_position = 3
        switch = ShellyBluTrvSwitch(self.c, SWITCH_DESCRIPTIONS[0])
        number = ShellyBluTrvMinValvePosition(self.c)
        external = ShellyBluTrvExternalTemp(self.c)
        for entity in (switch, number, external):
            entity.async_write_ha_state = Mock()
        for call in (
            switch.async_turn_on(),
            number.async_set_native_value(10),
            external.async_set_native_value(21),
            _identify(self.c),
        ):
            with self.subTest(call=call), self.assertRaises(HomeAssistantError):
                await call
        self.assertFalse(self.c.state.status.floor_heating)
        self.assertEqual(self.c.state.status.min_valve_position, 3)
        external.async_write_ha_state.assert_not_called()

    async def test_device_rejection_not_retried(self):
        self.enterContext(patch.object(ble, "_next_rpc_id", return_value=7))
        self.client._connected = True
        self.client._client = AsyncMock()
        self.client._client.services = Mock()
        self.client._client.services.get_characteristic.return_value.properties = [
            "read"
        ]
        self.client._mtu = 247
        body = b'{"id":7,"error":{"code":400,"message":"invalid"}}'
        self.client._client.read_gatt_char.side_effect = [
            len(body).to_bytes(4, "big"),
            body,
        ] * 2
        result = await self.c.async_rpc_command("TRV.SetBoost", {"id": 0})
        self.assertIs(result, COMMAND_FAILED)
        self.client.connect.assert_awaited_once()

    async def test_unload_stops_pending_target(self):
        with patch.object(co.ActiveBluetoothDataUpdateCoordinator, "async_start"), patch.object(
            co, "async_track_time_interval"
        ):
            unload = self.c.async_start()
        failed = asyncio.Event()

        async def connect():
            if not failed.is_set():
                failed.set()
                raise TimeoutError

        self.client.connect.side_effect = connect
        self.client.async_rpc_call = AsyncMock()
        self.client.async_get_status = AsyncMock(return_value=ble.ShellyBluTrvStatus(target_C=22))
        request = asyncio.create_task(self.c.async_set_target_verified(22, 0))
        await failed.wait()
        unload()
        self.assertIs(await request, False)
        self.client.async_rpc_call.assert_not_awaited()

    async def test_deadline_during_gatt_discovery_cleanup(self):
        del self.client.connect, self.client.disconnect
        self.client._ble_device = ble.BLEDevice("test", "valve", {})
        backend = Mock(mtu_size=247)
        backend.services.get_characteristic.return_value = None
        backend.clear_cache = AsyncMock()
        release = asyncio.Event()
        backend.disconnect = AsyncMock(side_effect=release.wait)
        with (
            patch.object(ble, "establish_connection", AsyncMock(return_value=backend)),
            patch.object(co, "TARGET_TIMEOUT", 0.05),
        ):
            try:
                self.assertFalse(await self.c.async_set_target_verified(22, 0))
                backend.disconnect.assert_awaited_once()
                await asyncio.sleep(0.01)
                self.assertTrue(co._fallback_queue.locked())
                self.assertTrue(self.c._device_lock.locked())
            finally:
                release.set()
                async with asyncio.timeout(0.5):
                    async with self.c._device_lock:
                        self.assertFalse(co._fallback_queue.locked())
        self.assertEqual(self.client.ble_attempts[-1]["deadline_stage"], "disconnect")

    async def test_stale_gatt_write_times_the_internal_disconnect_separately(self):
        del self.client.connect, self.client.disconnect
        self.client._ble_device = ble.BLEDevice("test", "valve", {})
        clock = Mock(return_value=1000.0)

        async def close():
            clock.return_value += 6

        backend = Mock(mtu_size=247)
        backend.write_gatt_char = AsyncMock(side_effect=ble.BleakError("error=3"))
        backend.clear_cache = AsyncMock()
        backend.disconnect = AsyncMock(side_effect=close)
        with (
            patch.object(ble, "establish_connection", AsyncMock(return_value=backend)),
            patch.object(co, "monotonic", clock),
        ):
            result = await self.c.async_rpc_command("TRV.ClearBoost", {"id": 0})
        self.assertIs(result, co.COMMAND_FAILED)
        backend.disconnect.assert_awaited_once()
        record = self.client.ble_attempts[-1]
        self.assertEqual(record["failed_stage"], "response")
        self.assertEqual(record["ms"]["disconnect"], 6000)
        self.assertEqual(record["ms"]["response"], 0)
        self.assertEqual(record["total_ms"], 6000)

    async def test_confirmed_target_deadline_during_disconnect(self):
        self.client.async_rpc_call = AsyncMock()
        self.client.async_get_status = AsyncMock(return_value=ble.ShellyBluTrvStatus(target_C=22))
        release = asyncio.Event()
        self.client.disconnect.side_effect = release.wait
        try:
            with patch.object(co, "TARGET_TIMEOUT", 0.05):
                result = await asyncio.wait_for(self.c.async_set_target_verified(22, 0), 0.5)
            self.client.disconnect.assert_awaited_once()
            self.assertTrue(co._fallback_queue.locked())
            self.assertTrue(self.c._device_lock.locked())
            self.assertTrue(result)
        finally:
            release.set()
            await asyncio.sleep(0)
        self.assertFalse(co._fallback_queue.locked())

    async def test_verify_after_delay_on_same_connection(self):
        self.client.async_rpc_call = AsyncMock()
        self.client.async_get_status = AsyncMock(return_value=ble.ShellyBluTrvStatus(target_C=22))
        with patch.object(asyncio, "sleep", new_callable=AsyncMock) as sleep:
            self.assertTrue(await self.c.async_set_target_verified(22))
        sleep.assert_awaited_once_with(2.0)
        self.client.connect.assert_awaited_once()
        self.client.disconnect.assert_awaited_once()
        self.assertEqual(self.c.state.status.target_C, 22)

    async def test_lost_ack_and_failed_read_do_not_duplicate_write(self):
        self.client.async_rpc_call = AsyncMock(side_effect=ble.BleakError("Disconnected"))
        self.client.async_get_status = AsyncMock(
            side_effect=[TimeoutError(), ble.ShellyBluTrvStatus(target_C=22)]
        )
        states = []
        self.c.async_update_listeners.side_effect = lambda: states.append(self.c.status_available)
        self.assertTrue(await self.c.async_set_target_verified(22, 0))
        self.client.async_rpc_call.assert_awaited_once()
        self.assertEqual(self.client.connect.await_count, 3)
        self.assertEqual(states, [True])

    async def test_lost_ack_resends_only_after_confirmed_mismatch(self):
        self.client.async_rpc_call = AsyncMock(side_effect=[TimeoutError(), None])
        self.client.async_get_status = AsyncMock(
            side_effect=[ble.ShellyBluTrvStatus(target_C=t) for t in (20, 22)]
        )
        self.assertTrue(await self.c.async_set_target_verified(22, 0))
        self.assertEqual(self.client.async_rpc_call.await_count, 2)
        self.assertEqual(self.client.connect.await_count, 2)

    async def test_fresh_advertisement_wakes_retry_without_holding_proxy(self):
        self.enterContext(patch.object(co, "RETRY_DELAY", 10))
        self.enterContext(
            patch.object(co.ActiveBluetoothDataUpdateCoordinator, "_async_handle_bluetooth_event")
        )
        info = Mock(device=None, rssi=-75, manufacturer_data={}, service_data={})
        self.c._async_handle_bluetooth_event(info, None)
        failed = asyncio.Event()

        async def connect():
            if not failed.is_set():
                failed.set()
                raise BleakOutOfConnectionSlotsError("no connection slot")

        self.client.connect.side_effect = connect
        self.client.async_rpc_call = AsyncMock()
        self.client.async_get_status = AsyncMock(return_value=ble.ShellyBluTrvStatus(target_C=22))
        request = asyncio.create_task(self.c.async_set_target_verified(22, 0))
        await failed.wait()
        await asyncio.sleep(0)
        self.assertFalse(co._fallback_queue.locked())
        self.assertFalse(self.c._device_lock.locked())
        self.client.connect.assert_awaited_once()
        self.c._async_handle_bluetooth_event(info, None)
        self.assertTrue(await asyncio.wait_for(request, 0.5))

    async def test_temperature_during_auth_pause_explains_immediate_failure(self):
        climate = ShellyBluTrvClimate(self.c)
        climate.async_write_ha_state = Mock()
        self.client.connect.side_effect = ble.BleakError("Insufficient encryption")
        for requested in (20, 20.5):
            with self.assertRaises(HomeAssistantError) as caught:
                await climate.async_set_temperature(temperature=requested)
            self.assertEqual(caught.exception.translation_key, "authentication_failed")
            self.assertEqual(caught.exception.translation_placeholders["minutes"], "5")
        self.client.connect.assert_awaited_once()
        climate.async_write_ha_state.assert_not_called()

    async def test_only_latest_failed_temperature_step_raises(self):
        climate = ShellyBluTrvClimate(self.c)
        climate.async_write_ha_state = Mock()
        self.c.state.status.target_C = 19
        rpc = self.client.async_rpc_call = AsyncMock(
            side_effect=ble.RpcRejectedError("rejected")
        )
        earlier, duplicate, latest = await asyncio.gather(
            climate.async_set_temperature(temperature=19.5),
            climate.async_set_temperature(temperature=19.5),
            climate.async_set_temperature(temperature=20),
            return_exceptions=True,
        )
        rpc.assert_awaited_once_with("TRV.SetTarget", {"id": 0, "target_C": 20})
        self.assertIsInstance(latest, HomeAssistantError)
        self.assertEqual(latest.translation_placeholders, {"temperature": "20"})
        self.assertIsNone(earlier)
        self.assertIsNone(duplicate)
        self.assertEqual(self.c.state.status.target_C, 19)
        climate.async_write_ha_state.assert_not_called()

    async def test_superseded_verification_fails_while_next_target_is_paused(self):
        reading, resume = asyncio.Event(), asyncio.Event()

        async def fail_read():
            reading.set()
            await resume.wait()
            raise ble.BleakError("Insufficient encryption")

        self.client.async_rpc_call = AsyncMock(return_value=None)
        self.client.async_get_status = AsyncMock(side_effect=fail_read)
        async with asyncio.timeout(2):
            first = asyncio.create_task(self.c.async_set_target_verified(21, 0))
            await reading.wait()
            last = asyncio.create_task(self.c.async_set_target_verified(22, 0))
            resume.set()
            self.assertIsNone(await first)
            with self.assertRaises(HomeAssistantError):
                await last
        self.client.async_rpc_call.assert_awaited_once_with(
            "TRV.SetTarget", {"id": 0, "target_C": 21}
        )
        self.client.async_get_status.assert_awaited_once()
        self.assertFalse(self.c.status_available)

    async def test_new_target_supersedes_connecting_write_even_if_cached(self):
        self.c._record_confirmed_target(20)
        started, resume = asyncio.Event(), asyncio.Event()

        async def connect():
            started.set()
            await resume.wait()

        self.client.connect.side_effect = connect
        self.client.async_rpc_call = AsyncMock()
        self.client.async_get_status = AsyncMock(return_value=ble.ShellyBluTrvStatus(target_C=22))
        older = asyncio.create_task(self.c.async_set_target_verified(22, 0))
        await started.wait()
        latest = asyncio.create_task(self.c.async_set_target_verified(20, 0))
        await asyncio.sleep(0)
        resume.set()
        self.assertIsNone(await older)
        self.assertTrue(await latest)
        self.client.async_rpc_call.assert_not_awaited()

    async def test_target_deadline_includes_connect(self):
        with patch.object(co, "TARGET_TIMEOUT", 0.03):
            self.client.connect.side_effect = asyncio.Event().wait
            result = await asyncio.wait_for(self.c.async_set_target_verified(22, 0), 0.5)
            self.assertIs(result, False)
        self.client.disconnect.assert_awaited_once()
        self.assertFalse(co._fallback_queue.locked())

    async def test_connect_returning_after_timeout_cannot_write(self):
        async def late_connect():
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return

        self.client.connect.side_effect = late_connect
        self.client.async_rpc_call = AsyncMock()
        self.client.async_get_status = AsyncMock(return_value=ble.ShellyBluTrvStatus(target_C=22))
        with patch.object(co, "TARGET_TIMEOUT", 0.03):
            self.assertFalse(await self.c.async_set_target_verified(22, 0))
        await asyncio.sleep(0)
        self.client.async_rpc_call.assert_not_awaited()
        self.client.disconnect.assert_awaited_once()

    async def test_deadline_does_not_wait_for_slow_disconnect_or_free_proxy_early(self):
        release = asyncio.Event()
        self.client.connect.side_effect = asyncio.Event().wait
        self.client.disconnect.side_effect = release.wait
        try:
            with patch.object(co, "TARGET_TIMEOUT", 0.03):
                self.assertFalse(
                    await asyncio.wait_for(self.c.async_set_target_verified(22, 0), 0.5)
                )
            self.assertTrue(co._fallback_queue.locked())
        finally:
            release.set()
            await asyncio.sleep(0)
        self.assertFalse(co._fallback_queue.locked())

    async def test_old_report_during_lost_write_cannot_suppress_new_target(self):
        started, resume = asyncio.Event(), asyncio.Event()

        async def write(method, params):
            if params["target_C"] == 22:
                started.set()
                await resume.wait()
                raise TimeoutError

        self.client.async_rpc_call = AsyncMock(side_effect=write)
        self.client.async_get_status = AsyncMock(return_value=ble.ShellyBluTrvStatus(target_C=20))
        older = asyncio.create_task(self.c.async_set_target_verified(22, 0))
        await started.wait()
        self.c._record_confirmed_target(20)
        latest = asyncio.create_task(self.c.async_set_target_verified(20, 0))
        await asyncio.sleep(0)
        resume.set()
        self.assertIsNone(await older)
        self.assertTrue(await latest)
        self.client.async_rpc_call.assert_awaited_with("TRV.SetTarget", {"id": 0, "target_C": 20})

    async def test_permanent_poll_and_metadata_errors_do_not_reconnect(self):
        self.client.async_get_status = AsyncMock(side_effect=ValueError("invalid"))
        await self.c._async_update(None)
        self.client.connect.assert_awaited_once()
        self.client.async_get_status = AsyncMock(return_value=ble.ShellyBluTrvStatus(pos=17))
        self.client.async_get_config = AsyncMock(side_effect=ValueError("invalid"))
        self.c.async_rpc_command = AsyncMock()
        await self.c._async_update(None)
        self.c.async_rpc_command.assert_not_awaited()

    async def test_retry_safe_command_only_retries_transient_transport_errors(self):
        self.client.async_rpc_call = AsyncMock(
            side_effect=[OSError(errno.EHOSTUNREACH, "host unreachable"), None]
        )
        self.assertIsNone(await self.c.async_rpc_command("TRV.SetExternalTemperature"))
        self.assertEqual(self.client.async_rpc_call.await_count, 2)
        self.client.async_rpc_call = AsyncMock(side_effect=PermissionError())
        self.assertIs(await self.c.async_rpc_command("Trv.GetConfig"), COMMAND_FAILED)
        self.client.async_rpc_call.assert_awaited_once()

    async def test_permanent_errors_stop_immediately(self):
        for error in (
            ValueError("invalid"),
            ble.BleakError("Not supported"),
            ble.RpcRejectedError("unauthorized"),
            PermissionError(),
        ):
            with self.subTest(error=error):
                self.client.connect.reset_mock()
                self.client.async_rpc_call = AsyncMock(side_effect=error)
                self.assertFalse(await self.c.async_set_target_verified(22, 0))
                self.client.connect.assert_awaited_once()
                self.assertEqual(self.c._auth_failed_at, 0)

    async def test_boost_retries_connect_but_never_replays_uncertain_write(self):
        self.client.connect.side_effect = [BleakConnectionError("timeout"), None]
        self.client.async_rpc_call = AsyncMock(side_effect=TimeoutError)
        self.assertIs(await self.c.async_rpc_command("TRV.SetBoost"), COMMAND_FAILED)
        self.assertEqual(self.client.connect.await_count, 2)
        self.client.connect.side_effect = None
        self.client.async_rpc_call.reset_mock()
        self.assertIs(await self.c.async_rpc_command("TRV.SetBoost"), COMMAND_FAILED)
        self.client.async_rpc_call.assert_awaited_once()

    async def test_uncertain_write_invalidates_previous_confirmation(self):
        self.c._record_confirmed_target(20)
        self.client.async_rpc_call = AsyncMock(return_value=None)
        self.client.async_get_status = AsyncMock(side_effect=TimeoutError)
        self.assertFalse(await self.c.async_set_target_verified(22, 0))
        self.client.async_get_status.side_effect = None
        self.client.async_get_status.return_value = ble.ShellyBluTrvStatus(target_C=20)
        self.assertTrue(await self.c.async_set_target_verified(20, 0))
        self.client.async_rpc_call.assert_awaited_with(
            "TRV.SetTarget", {"id": 0, "target_C": 20}
        )

    async def test_poll_supersedes_stale_advertisement(self):
        self.c.state.bthome.target_temperature = 20
        self.c.state.bthome.current_temperature = 19
        self.client.async_get_status = AsyncMock(
            return_value=ble.ShellyBluTrvStatus(target_C=4, current_C=18)
        )
        self.client.async_get_config = AsyncMock(
            return_value={
                "min_target_C": 4,
                "max_target_C": 30,
                "enable": False,
                "min_valve_position": 0,
            }
        )
        self.client.async_get_device_info = AsyncMock(return_value={})
        self.c.async_rpc_command = AsyncMock()
        await self.c._async_update(None)
        self.client.connect.assert_awaited_once()
        self.client.disconnect.assert_awaited_once()
        self.client.async_get_device_info.assert_awaited_once()
        self.c.async_rpc_command.assert_not_awaited()
        await self.c._async_update(None)
        self.client.async_get_config.assert_awaited_once()
        self.client.async_get_device_info.assert_awaited_once()
        entity = ShellyBluTrvClimate(self.c)
        entity.hass = self.c.hass
        entity.hass.config.units = METRIC_SYSTEM
        entity._update_attrs()
        attributes = entity.state_attributes
        self.assertEqual(attributes["temperature"], 4)
        self.assertEqual(attributes["current_temperature"], 18)
        self.assertEqual(entity.min_temp, 4)
        self.assertEqual(entity.hvac_mode, "off")

    async def test_metadata_rejection_does_not_trigger_bond_recovery(self):
        self.client.async_get_status = AsyncMock(
            return_value=ble.ShellyBluTrvStatus(pos=17)
        )
        self.client.async_get_config = AsyncMock(
            side_effect=ble.RpcRejectedError("unauthorized")
        )
        self.client.async_get_device_info = AsyncMock(return_value={})
        self.c._notify_bond_failure = Mock()
        self.c.async_rpc_command = AsyncMock()
        await self.c._async_update(None)
        self.c._notify_bond_failure.assert_not_called()
        self.assertEqual(self.c._auth_failed_at, 0)
        self.client.async_get_device_info.assert_awaited_once()
        self.c.async_rpc_command.assert_not_awaited()

    async def test_device_info_rejection_preserves_config(self):
        self.client.async_get_status = AsyncMock(
            return_value=ble.ShellyBluTrvStatus(pos=17)
        )
        self.client.async_get_config = AsyncMock(return_value={"min_target_C": 4})
        self.client.async_get_device_info = AsyncMock(
            side_effect=ble.RpcRejectedError("invalid")
        )
        self.c.async_rpc_command = AsyncMock()
        await self.c._async_update(None)
        self.assertEqual(self.c.state.status.min_target_C, 4)
        self.c.async_rpc_command.assert_not_awaited()

    async def test_config_error_keeps_status_and_retries_only_reads(self):
        self.client.async_get_status = AsyncMock(
            return_value=ble.ShellyBluTrvStatus(pos=17)
        )
        self.client.async_get_config = AsyncMock(side_effect=TimeoutError)
        self.client.async_get_device_info = AsyncMock()
        self.c.async_rpc_command = AsyncMock(side_effect=[{"min_target_C": 4}, {}])
        await self.c._async_update(None)
        self.client.async_get_config.assert_awaited_once()
        self.client.async_get_device_info.assert_not_awaited()
        self.client.async_get_status.assert_awaited_once()
        self.assertEqual(self.c.state.status.pos, 17)
        self.assertEqual(self.c.state.status.min_target_C, 4)
        self.client.disconnect.assert_awaited_once()

    async def test_fallback_poll_waits_for_probe_and_skips_recent_poll(self):
        self.mock_schedule_poll(None)
        self.client.async_set_time = AsyncMock()
        info = Mock(device=None, rssi=-75)
        with (
            patch.object(co.ActiveBluetoothDataUpdateCoordinator, "async_start"),
            patch.object(co, "async_track_time_interval") as track,
            patch.object(co, "time") as clock,
        ):
            clock.time.return_value = 10_000
            self.addCleanup(self.c.async_start())
            tick = track.call_args.args[1]
            create = self.c.hass.async_create_task
            tick(None)
            self.assertFalse(self.c._needs_poll(info, None))
            await self.c.async_startup_probe()
            self.assertTrue(self.c._needs_poll(info, None))
            await self.c._async_update(info)
            self.assertFalse(self.c._needs_poll(info, None))
            tick(None)
            create.assert_not_called()
            clock.time.return_value += co.POLL_INTERVAL
            self.assertFalse(self.c._needs_poll(info, co.POLL_INTERVAL - 1))
            self.assertTrue(self.c._needs_poll(info, co.POLL_INTERVAL))
            tick(None)
            await create.call_args.args[0]
            self.assertEqual(self.client.async_get_status.await_count, 2)

    async def test_poll_failure_preserves_flags_and_timestamp(self):
        self.c.state.status.not_mounted = True
        self.c.state.last_rpc_poll = 123
        self.client.async_get_status = AsyncMock(side_effect=TimeoutError)
        await self.c._async_update(None)
        self.assertTrue(self.c.state.status.not_mounted)
        self.assertEqual(self.c.state.last_rpc_poll, 123)
        self.c.async_update_listeners.assert_called_once()

    async def test_interrupted_poll_does_not_hide_newer_reconnect(self):
        self.client.async_get_status = AsyncMock(
            side_effect=[TimeoutError(), ble.ShellyBluTrvStatus(pos=40)]
        )

        async def recover_then_pause(job, retry):
            await self.c.async_reconnect()
            self.c._auth_failed_at = co.time.time()

        self.c._wait_for_poll_retry = recover_then_pause
        with self.assertRaises(HomeAssistantError):
            await self.c.async_poll_status()
        self.assertEqual(self.c.state.status.pos, 40)
        self.assertTrue(self.c.status_available)

    async def test_poll_outage_logged_once_until_target_verification(self):
        self.client.async_get_status = AsyncMock(side_effect=TimeoutError("no response"))
        self.client.async_rpc_call = AsyncMock(return_value=None)
        with self.assertLogs(co.__name__, level="INFO") as logs:
            await self.c._async_update(None)
            await self.c._async_update(None)
            self.c.async_update_listeners.assert_called_once()
            self.client.async_get_status.side_effect = None
            self.client.async_get_status.return_value = ble.ShellyBluTrvStatus(target_C=22)
            self.assertTrue(await self.c.async_set_target_verified(22, 0))
            await self.c.async_reconnect()
        self.assertEqual(len(logs.records), 2)
        self.assertIn("unavailable", logs.output[0])
        self.assertIn("recovered", logs.output[1])

    async def test_bluetooth_loss_logged_once_until_next_advertisement(self):
        info = Mock(device=None, rssi=-75, manufacturer_data={}, service_data={}, time=10)
        with self.assertLogs(co.__name__, level="INFO") as logs:
            self.c._async_handle_unavailable(info)
            self.c._async_handle_unavailable(info)
            self.assertFalse(self.c.available)
            self.c._async_handle_bluetooth_event(info, None)
            self.c._async_handle_bluetooth_event(info, None)
            self.assertTrue(self.c.available)
        self.assertEqual(len(logs.records), 2)
        self.assertIn("unavailable", logs.output[0])
        self.assertIn("recovered", logs.output[1])


class AdvertisementTests(unittest.TestCase):
    # Captured BLU TRV v2 (1.5.2) service data up to the raw object.
    prefix = bytes.fromhex("44 00 95 01 64 45 2800 45 c300")

    def parse(self, suffix):
        return ble.parse_bthome_advertisement(
            {},
            {
                "0000fcd2-0000-1000-8000-00805f9b34fb": self.prefix
                + bytes.fromhex(suffix)
            },
        )

    def test_raw_object_boundaries(self):
        for raw in ("54 04 f0ff0200", "54 01 00", "54 00", "54 03 3a0100"):
            with self.subTest(raw=raw):
                # The trailing event is synthetic.
                data = self.parse(raw + " 3a 02")
                self.assertEqual(data.button_event, 2)
                self.assertEqual(
                    (data.target_temperature, data.current_temperature), (4.0, 19.5)
                )

    def test_truncated_raw_preserves_previous_objects(self):
        for raw in ("54", "54 04 f0 3a 01"):
            with self.subTest(raw=raw):
                data = self.parse(raw)
                self.assertIsNone(data.button_event)
                self.assertEqual(data.current_temperature, 19.5)
