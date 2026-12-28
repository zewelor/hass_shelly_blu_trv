"""Bluetooth advertisement, proxy routing and TRV protocol contracts."""

import unittest
from unittest.mock import AsyncMock, Mock, call, patch

from habluetooth.wrappers import HaBleakClientWrapper

from custom_components.shelly_blu_trv import shelly_ble as ble
from custom_components.shelly_blu_trv.const import SHELLY_MANUFACTURER_ID


class AdvertisementTests(unittest.TestCase):
    def test_ignore_unusable_service_data_and_manufacturer_only_packets(self):
        for payload in ("40", "20 01 64", "41 01 64"):
            with self.subTest(payload=payload):
                self.assertIsNone(
                    ble.parse_bthome_advertisement({}, {"FCD2": bytes.fromhex(payload)})
                )
        self.assertIsNone(
            ble.parse_bthome_advertisement(
                {SHELLY_MANUFACTURER_ID: bytes.fromhex("40 01 64")}
            )
        )

    def test_skip_device_metadata_and_stop_at_unknown_object(self):
        packet = bytes.fromhex(
            "44 00 95 01 64 45 2800 45 c300 45 e7ff f0 0102 f1 01020304 3a 02 ff 01 00"
        )
        self.assertEqual(
            ble.parse_bthome_advertisement({}, {"FCD2": packet}, rssi=-61),
            ble.BTHomeData(
                packet_id=149,
                battery=100,
                target_temperature=4,
                current_temperature=19.5,
                external_temperature=-2.5,
                button_event=2,
                rssi=-61,
            ),
        )


class ConnectionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.device = ble.BLEDevice("AA:BB:CC:DD:EE:FF", "TRV", {"source": "hall"})
        self.client = ble.ShellyBluTrvBleClient(self.device, self.device.address)
        self.client.set_source_hint("hall")
        self.connect = self.enterContext(patch.object(ble, "establish_connection"))
        self.backend = self.connect.return_value
        self.backend._connected_scanner = Mock(source="hall")
        self.backend.mtu_size = 23
        self.backend.services = Mock()
        self.backend.services.get_characteristic.return_value.properties = ["read"]

    async def test_pinned_wrapper_never_falls_back_to_other_scanner(self):
        manager = Mock()
        hall = Mock(scanner=Mock(source="hall"), ble_device=self.device)
        kitchen = Mock(scanner=Mock(source="kitchen"))
        manager.async_scanner_devices_by_address.return_value = [kitchen, hall]
        with (
            patch.object(ble, "BleakClient", HaBleakClientWrapper),
            patch.dict(ble._pinned_client_classes, clear=True),
            patch("habluetooth.wrappers.get_manager", return_value=manager),
        ):
            await self.client.connect()
            wrapper, device, _ = self.connect.await_args.args
            client = wrapper(device)
            select = client._async_get_best_available_backend_and_device
            backend = client._async_get_backend_for_ble_device = Mock()
            self.assertIs(select(manager), backend.return_value)
            backend.assert_called_once_with(manager, hall.scanner, self.device)
            manager.async_scanner_devices_by_address.assert_called_once_with(
                self.device.address, True
            )
            backend.return_value = None
            with self.assertRaisesRegex(ble.BleakError, "no free connection slot"):
                select(manager)
            manager.async_scanner_devices_by_address.return_value = [kitchen]
            with self.assertRaisesRegex(ble.BleakError, "no recent advertisement"):
                select(manager)
            self.assertEqual(backend.call_count, 2)

    async def test_wrong_device_source_prevents_connection(self):
        self.device.details["source"] = "kitchen"
        with self.assertRaisesRegex(ConnectionError, "refusing wrong-proxy"):
            await self.client.connect()
        self.connect.assert_not_awaited()

    async def test_failed_open_is_reset_on_next_connection(self):
        self.connect.side_effect = [TimeoutError, self.backend]
        with self.assertRaises(TimeoutError):
            await self.client.connect()
        self.assertTrue(self.client.open_failed)
        await self.client.connect()
        self.assertFalse(self.client.open_failed)

    async def test_unexpected_scanner_is_disconnected_before_writes(self):
        self.backend._connected_scanner.source = "kitchen"
        with (
            self.assertLogs(ble.__name__, "WARNING"),
            self.assertRaisesRegex(ConnectionError, "went via kitchen"),
        ):
            await self.client.connect()
        self.backend.disconnect.assert_awaited_once()
        with self.assertRaisesRegex(ConnectionError, "Not connected"):
            await self.client.async_get_status()
        self.backend.write_gatt_char.assert_not_awaited()
        self.backend.pair.assert_not_awaited()

    async def test_connection_reuses_live_link_but_replaces_dropped_link(self):
        await self.client.connect()
        self.device.details["source"] = "kitchen"
        snapshot = self.connect.await_args.kwargs["ble_device_callback"]()
        self.assertEqual(snapshot.details["source"], "hall")
        self.backend.is_connected = True
        await self.client.connect()
        self.connect.assert_awaited_once()
        self.backend.is_connected = False
        self.backend.disconnect.side_effect = TimeoutError
        self.client.set_ble_device(snapshot, rssi=-60)
        await self.client.connect()
        self.backend.disconnect.assert_awaited_once()
        self.assertEqual(self.client.disconnect_error, "TimeoutError")
        self.assertEqual(self.connect.await_count, 2)

    async def test_read_requires_encryption_then_resumes_same_request(self):
        await self.client.connect()
        body = (
            b'{"id":7,"result":{"pos":100,"boost":{"started_at":123,"duration":600}}}'
        )
        self.backend.read_gatt_char.side_effect = [
            ble.BleakError("GATT error=15"),
            len(body).to_bytes(4, "big"),
            body,
        ]
        with patch.object(ble, "_next_rpc_id", return_value=7):
            status = await self.client.async_get_status()
        self.assertEqual(status.pos, 100)
        self.assertTrue(status.boost_active)
        self.assertEqual(status.boost_started_at, 123)
        self.assertEqual(status.boost_duration, 600)
        self.backend.pair.assert_awaited_once()
        self.assertTrue(self.client.link_secured_before)
        self.assertEqual(
            self.backend.read_gatt_char.await_args_list,
            [
                call(ble.SHELLY_RPC_RX_CTL_UUID),
                call(ble.SHELLY_RPC_RX_CTL_UUID),
                call(ble.SHELLY_RPC_DATA_UUID),
            ],
        )

    async def test_failed_read_after_pairing_does_not_pair_again(self):
        await self.client.connect()
        self.backend.read_gatt_char.side_effect = ble.BleakError("GATT error=15")
        with self.assertRaisesRegex(ble.BleakError, "error=15"):
            await self.client.async_get_status()
        self.backend.pair.assert_awaited_once()
        self.assertEqual(self.backend.read_gatt_char.await_count, 2)

    async def test_malformed_replies_do_not_acknowledge_reboot(self):
        await self.client.connect()
        for body, message in [
            (b"[]", "Invalid RPC response"),
            (b'{"id":7}', "Missing RPC result"),
        ]:
            with (
                self.subTest(body=body),
                patch.object(ble, "_next_rpc_id", return_value=7),
            ):
                self.backend.read_gatt_char.side_effect = [
                    len(body).to_bytes(4, "big"),
                    body,
                ]
                with self.assertRaisesRegex(ConnectionError, message):
                    await self.client.async_reboot()

    async def test_stale_handle_after_pairing_disconnects_even_if_cache_clear_fails(
        self,
    ):
        await self.client.connect()
        self.backend.write_gatt_char.side_effect = [
            ble.BleakError("GATT error=5"),
            ble.BleakError("GATT error=3"),
        ]
        self.backend.clear_cache.side_effect = OSError("proxy unavailable")
        with (
            self.assertLogs(ble.__name__, "WARNING"),
            self.assertRaisesRegex(ConnectionError, "Stale GATT cache"),
        ):
            await self.client.async_get_status()
        self.backend.pair.assert_awaited_once()
        self.backend.clear_cache.assert_awaited_once()
        self.backend.disconnect.assert_awaited_once()


class CommandTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = ble.ShellyBluTrvBleClient(Mock(), "test")
        self.client.async_rpc_call = AsyncMock(return_value=None)

    async def test_status_without_position_keeps_temperature_and_override(self):
        self.client.async_rpc_call.return_value = {
            "current_C": 18.5,
            "override": {"started_at": 1700000000, "duration": 1200},
            "errors": ["not_calibrated", "battery_low"],
        }
        with self.assertLogs(ble.__name__, "WARNING"):
            status = await self.client.async_get_status()
        self.assertEqual(
            status,
            ble.ShellyBluTrvStatus(
                current_C=18.5,
                override_active=True,
                override_started_at=1700000000,
                override_duration=1200,
                not_calibrated=True,
                battery_low=True,
            ),
        )

    async def test_device_commands_accept_null_acknowledgement(self):
        client = self.client
        commands = [
            (
                client.async_set_external_temperature,
                (0,),
                "TRV.SetExternalTemperature",
                {"id": 0, "t_C": 0},
            ),
            (
                client.async_set_external_temperature,
                (),
                "TRV.SetExternalTemperature",
                {"id": 0},
            ),
            (
                client.async_set_boost,
                (900,),
                "TRV.SetBoost",
                {"id": 0, "duration": 900},
            ),
            (client.async_clear_boost, (), "TRV.ClearBoost", {"id": 0}),
            (
                client.async_set_override,
                (19.5, 600),
                "TRV.SetOverride",
                {"id": 0, "target_C": 19.5, "duration": 600},
            ),
            (client.async_clear_override, (), "TRV.ClearOverride", {"id": 0}),
            (client.async_calibrate, (), "TRV.Calibrate", {"id": 0}),
            (client.async_set_position, (0,), "TRV.SetPosition", {"id": 0, "pos": 0}),
            (
                client.async_set_enable,
                (False,),
                "Trv.SetConfig",
                {"id": 0, "config": {"enable": False}},
            ),
            (
                client.async_show_message,
                ("0123456789abc",),
                "Trv.ShowMessage",
                {"id": 0, "msg": "0123456789"},
            ),
        ]
        for command, args, method, params in commands:
            with self.subTest(command=command.__name__, args=args):
                client.async_rpc_call.reset_mock()
                self.assertTrue(await command(*args))
                client.async_rpc_call.assert_awaited_once_with(method, params)

    async def test_clock_sync_sends_whole_utc_seconds(self):
        with patch.object(ble.time, "time", return_value=1700000000.9):
            self.assertTrue(await self.client.async_set_time())
        self.client.async_rpc_call.assert_awaited_once_with(
            "Sys.SetTime", {"unixtime": 1700000000, "tz": "UTC0"}
        )
