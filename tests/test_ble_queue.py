"""Cross-valve scheduling and retry tests using the real coordinator locks."""

import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from homeassistant.components import bluetooth

from custom_components.shelly_blu_trv import coordinator as co
from custom_components.shelly_blu_trv import shelly_ble as ble
from custom_components.shelly_blu_trv.diagnostics import (
    async_get_config_entry_diagnostics,
)


class QueueTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(
            patch(
                "homeassistant.components.bluetooth.update_coordinator.async_address_present",
                return_value=True,
            )
        )
        self.enterContext(patch.object(co, "_proxy_queues", {}))
        self.enterContext(patch.object(co, "PROXY_COOLDOWN", 0))
        self.enterContext(patch.object(co.ir, "IssueRegistryStore"))
        self.hass = Mock(data={})
        self.opens = []
        self.a, self.b, self.c, self.d = [self.valve(label) for label in "ABCD"]

    def valve(self, label, source="proxy"):
        device = ble.BLEDevice(label, "private", {"source": source})
        c = co.ShellyBluTrvCoordinator(
            self.hass,
            device,
            label,
            "private",
            preferred_proxy=source,
            config_entry=SimpleNamespace(entry_id=label),
        )
        c.config_entry.runtime_data = c
        c._refresh_ble_device = Mock()
        c.async_update_listeners = Mock()
        c.client.connect = AsyncMock(side_effect=lambda: self.opens.append(label))
        c.client.disconnect = AsyncMock()
        c.client.async_rpc_call = AsyncMock(return_value=None)
        c.client.async_get_status = AsyncMock(
            return_value=ble.ShellyBluTrvStatus(pos=17, target_C=20)
        )
        c.client.async_get_config = AsyncMock(return_value={})
        c.client.async_get_device_info = AsyncMock(return_value={})
        return c

    async def enqueue(self, action):
        task = asyncio.create_task(action)
        # Each public call starts a shielded worker before it queues.
        for _ in range(5):
            await asyncio.sleep(0)
        return task

    async def hold_first(self):
        entered = asyncio.Event()
        release = asyncio.Event()

        async def hold():
            entered.set()
            await release.wait()

        self.a.client.disconnect.side_effect = hold
        first = asyncio.create_task(self.a._async_update(None))
        await asyncio.wait_for(entered.wait(), 1)
        self.addCleanup(release.set)
        return first, release

    async def test_one_target_passes_then_oldest_poll_runs(self):
        first, release = await self.hold_first()
        poll = await self.enqueue(self.b._async_update(None))
        change = await self.enqueue(self.c.async_set_target_verified(20, 0))
        another = await self.enqueue(self.d.async_set_target_verified(20, 0))
        self.assertEqual(self.opens, ["A"])
        release.set()
        results = await asyncio.wait_for(
            asyncio.gather(first, poll, change, another), 1
        )
        self.assertEqual(self.opens, ["A", "C", "B", "D"])
        self.assertEqual(results, [None, None, True, True])

    async def test_confirmed_target_skips_unrelated_queued_command(self):
        first, release = await self.hold_first()
        finish = asyncio.Event()
        self.b.client.disconnect.side_effect = finish.wait
        command = await self.enqueue(
            self.b.async_rpc_command("TRV.ClearBoost", {"id": 0})
        )
        try:
            with patch.object(co, "TARGET_TIMEOUT", 0.1):
                target = await self.enqueue(self.a.async_set_target_verified(20, 0))
                release.set()
                self.assertTrue(await asyncio.wait_for(target, 0.5))
            self.assertFalse(command.done())
            self.a.client.connect.assert_awaited_once()
            self.a.client.async_rpc_call.assert_not_awaited()
        finally:
            finish.set()
            await asyncio.gather(first, command)

    async def test_busy_valve_does_not_reserve_its_new_proxy(self):
        self.a._preferred_proxy = None
        self.a._resolve_proxy_source = Mock(return_value="proxy")
        first, release = await self.hold_first()
        self.a._resolve_proxy_source.return_value = "other"
        pending = await self.enqueue(self.a.async_reconnect())
        other = self.valve("X", "other")
        try:
            with patch.object(co, "TARGET_TIMEOUT", 0.1):
                self.assertTrue(await other.async_set_target_verified(20, 0))
            self.a.client.connect.assert_awaited_once()
        finally:
            release.set()
            await asyncio.wait_for(asyncio.gather(first, pending), 1)
        self.assertEqual(self.opens, ["A", "X", "A"])

    async def test_queued_reconnect_confirms_target_before_next_write_finishes(self):
        first, release = await self.hold_first()
        reconnect = await self.enqueue(self.b.async_reconnect())
        finish = asyncio.Event()
        self.c.client.disconnect.side_effect = finish.wait
        command = await self.enqueue(
            self.c.async_rpc_command("TRV.ClearBoost", {"id": 0})
        )
        try:
            with patch.object(co, "TARGET_TIMEOUT", 0.15):
                target = await self.enqueue(self.b.async_set_target_verified(20, 0))
                release.set()
                await reconnect
                self.assertTrue(await asyncio.wait_for(target, 0.5))
            self.assertFalse(command.done())
            self.b.client.connect.assert_awaited_once()
            self.b.client.async_rpc_call.assert_not_awaited()
        finally:
            finish.set()
            await asyncio.gather(first, command)

    async def test_auto_target_does_not_pay_the_old_proxys_cooldown(self):
        first, release = await self.hold_first()
        self.b._preferred_proxy = None
        self.b._resolve_proxy_source = Mock(return_value="proxy")
        with (
            patch.object(co, "PROXY_COOLDOWN", 0.3),
            patch.object(co, "TARGET_TIMEOUT", 0.15),
        ):
            change = await self.enqueue(self.b.async_set_target_verified(20, 0))
            self.b._resolve_proxy_source.return_value = "other"
            release.set()
            await first
            self.assertTrue(await asyncio.wait_for(change, 0.5))
        self.b.client.connect.assert_awaited_once()
        self.assertEqual(len(self.b.client.ble_attempts), 1)

    async def test_unload_during_connect_prevents_calibration(self):
        self.a.client.connect.side_effect = self.start()
        result = await self.a.async_rpc_command("TRV.Calibrate", {"id": 0})
        self.assertIs(result, co.COMMAND_FAILED)
        self.a.client.async_rpc_call.assert_not_awaited()
        self.a.client.disconnect.assert_awaited_once()

    async def test_auth_pause_does_not_wait_behind_unrelated_work(self):
        first, release = await self.hold_first()
        self.b._auth_failed_at = co.time.time()
        self.b._record_confirmed_target(20)
        try:
            self.assertTrue(await self.b.async_set_target_verified(20, 0))
            with self.assertRaises(co.HomeAssistantError) as caught:
                await asyncio.wait_for(self.b.async_set_target_verified(21, 0), 0.2)
            self.assertEqual(caught.exception.translation_key, "authentication_failed")
        finally:
            release.set()
            await first
        self.b.client.connect.assert_not_awaited()

    async def test_single_attempt_operations_follow_the_new_queue(self):
        first, release = await self.hold_first()
        self.b.client.async_set_time = AsyncMock()
        routes = {"B": "proxy", "C": "proxy"}

        def scanners(hass, address, connectable):
            source = routes[address]
            return [
                SimpleNamespace(
                    scanner=SimpleNamespace(source=source),
                    ble_device=ble.BLEDevice(address, "private", {"source": source}),
                )
            ]

        self.enterContext(
            patch.object(co, "async_scanner_devices_by_address", scanners)
        )
        # HA's combined history can still contain the previous scanner's device.
        self.enterContext(
            patch.object(
                co,
                "async_ble_device_from_address",
                side_effect=lambda hass, address, connectable: ble.BLEDevice(
                    address, "private", {"source": "proxy"}
                ),
            )
        )
        for valve in (self.b, self.c):
            valve._preferred_proxy = None
            del valve._refresh_ble_device
        probe = await self.enqueue(self.b.async_startup_probe())
        reconnect = await self.enqueue(self.c.async_reconnect())
        routes.update(B="other", C="other")
        blocker = self.valve("X", "other")
        finish = asyncio.Event()
        blocker.client.disconnect.side_effect = finish.wait
        busy = await self.enqueue(blocker.async_poll_status())
        release.set()
        try:
            await first
            await asyncio.sleep(0)
            self.b.client.connect.assert_not_awaited()
            self.c.client.connect.assert_not_awaited()
        finally:
            finish.set()
            await asyncio.wait_for(asyncio.gather(busy, probe, reconnect), 1)
        self.b.client.async_set_time.assert_awaited_once()
        self.c.client.async_get_status.assert_awaited_once()
        for valve in (self.b, self.c):
            valve.client.connect.assert_awaited_once()
            self.assertEqual(valve.client.ble_device_source, "other")
            self.assertEqual(len(valve.client.ble_attempts), 1)

    async def test_queued_advertisement_retry_keeps_deadline_on_new_route(self):
        self.start()
        self.a._preferred_proxy = None
        self.a._resolve_proxy_source = Mock(return_value="proxy")
        self.raw(self.packet(b"A"))
        self.fail_open_once()
        release = asyncio.Event()
        self.b.client.disconnect.side_effect = release.wait
        with patch.object(co, "RETRY_DELAY", 0.12):
            started = asyncio.get_running_loop().time()
            poll = await self.enqueue(self.a.async_poll_status())
            blocker = await self.enqueue(self.b.async_poll_status())
            self.b.client.disconnect.assert_awaited_once()
            self.raw(self.packet(b"B"))
            await asyncio.sleep(0.01)
            self.a._resolve_proxy_source.return_value = "other"
            release.set()
            await blocker
            await asyncio.sleep(0.02)
            self.a.client.connect.assert_awaited_once()
            other = self.valve("X", "other")
            await other.async_poll_status()
            await asyncio.wait_for(poll, 0.5)
        self.a.client.async_get_status.assert_awaited_once()
        self.assertEqual(self.a.client.connect.await_count, 2)
        self.assertEqual(len(self.a.client.ble_attempts), 2)
        self.assertGreaterEqual(asyncio.get_running_loop().time() - started, 0.119)

    async def test_same_device_poll_waiting_for_proxy_allows_target_first(self):
        first, release = await self.hold_first()
        poll = await self.enqueue(self.b._async_update(None))
        change = await self.enqueue(self.b.async_set_target_verified(21, 0))
        self.b.client.async_get_status.side_effect = [
            ble.ShellyBluTrvStatus(target_C=21),
            ble.ShellyBluTrvStatus(target_C=21),
        ]
        sequence = Mock()
        sequence.attach_mock(self.b.client.async_rpc_call, "write")
        sequence.attach_mock(self.b.client.async_get_status, "read")
        release.set()
        await asyncio.wait_for(asyncio.gather(first, poll, change), 1)
        self.assertEqual(
            [call[0] for call in sequence.mock_calls], ["write", "read", "read"]
        )

    async def test_deadline_in_queue_does_not_skip_the_next_poll(self):
        first, release = await self.hold_first()
        poll = await self.enqueue(self.b._async_update(None))
        with patch.object(co, "TARGET_TIMEOUT", 0.02):
            self.assertFalse(await self.c.async_set_target_verified(20, 0))
        independent = self.valve("X", "other")
        self.assertTrue(
            await asyncio.wait_for(independent.async_set_target_verified(20, 0), 0.2)
        )
        release.set()
        await asyncio.wait_for(asyncio.gather(first, poll), 1)
        self.assertEqual(self.opens, ["A", "X", "B"])
        self.c.client.async_rpc_call.assert_not_awaited()

    def start(self):
        with (
            patch.object(co.ActiveBluetoothDataUpdateCoordinator, "async_start"),
            patch.object(co, "async_track_time_interval"),
            # Simulate the optional raw packet API even on HA 2026.3.
            patch.object(
                bluetooth, "async_register_advertisement_callback", create=True
            ) as register,
        ):
            cancel = self.a.async_start()
        register.assert_called_once()
        self.raw = register.call_args.args[1]
        self.unregister = register.return_value
        self.addCleanup(cancel)
        return cancel

    def packet(self, data, source="proxy", address="A", age=0, device_source="proxy"):
        return SimpleNamespace(
            address=address,
            raw=data,
            source=source,
            rssi=-71,
            manufacturer_data={},
            service_data={},
            time=asyncio.get_running_loop().time() - age,
            device=ble.BLEDevice(address, "private", {"source": device_source}),
        )

    def fail_open_once(self):
        # Use the real opening boundary, not a failure during service discovery.
        async def connect():
            if self.a.client.connect.await_count == 1:
                with patch.object(
                    ble, "establish_connection", side_effect=TimeoutError("private")
                ):
                    await ble.ShellyBluTrvBleClient.connect(self.a.client)

        self.a.client.connect.side_effect = connect

    async def test_changed_packet_during_disconnect_survives_cooldown(self):
        self.start()
        self.raw(self.packet(b"A"))
        self.fail_open_once()
        release = []

        def cleanup():
            if not release:
                self.raw(self.packet(b"B"))
                release.append(asyncio.get_running_loop().time())

        self.a.client.disconnect.side_effect = cleanup
        with patch.object(co, "PROXY_COOLDOWN", 0.035):
            await asyncio.wait_for(self.a._async_update(None), 0.5)
        self.assertGreaterEqual(asyncio.get_running_loop().time() - release[0], 0.033)
        self.assertEqual(self.a.client.connect.await_count, 2)
        self.a.client.async_get_status.assert_awaited_once()

    async def test_only_new_changed_packet_for_same_address_and_source_wakes_poll(self):
        self.start()
        self.raw(self.packet(b"A"))
        self.raw(self.packet(b"B"))
        self.raw(self.packet(b"A"))
        self.fail_open_once()
        poll = await self.enqueue(self.a._async_update(None))
        self.a.client.disconnect.assert_awaited_once()
        for packet in (
            self.packet(b"B", source="other"),
            self.packet(b"B", device_source="other"),
            self.packet(b"B", address="B"),
            self.packet(b"B", age=40),
            self.packet(None),
            self.packet(b""),
            self.packet(b"A"),
            self.packet(b"A"),
        ):
            self.raw(packet)
        await asyncio.sleep(0.01)
        self.a.client.connect.assert_awaited_once()
        self.assertFalse(self.a._device_lock.locked())
        self.assertTrue(
            await asyncio.wait_for(self.b.async_set_target_verified(20, 0), 0.2)
        )
        self.raw(self.packet(b"B"))
        self.raw(self.packet(b"B"))
        await asyncio.wait_for(poll, 0.5)
        self.assertEqual(self.a.client.connect.await_count, 2)
        self.a.client.async_get_status.assert_awaited_once()

    async def test_unload_during_retry_removes_listener_and_prevents_late_open(self):
        stop = self.start()
        self.raw(self.packet(b"A"))
        self.fail_open_once()
        poll = await self.enqueue(self.a._async_update(None))
        stop()
        self.unregister.assert_called_once()
        await asyncio.wait_for(poll, 0.5)
        self.a.client.connect.assert_awaited_once()

    async def test_post_open_failure_keeps_timer_even_with_new_packet(self):
        self.start()
        self.raw(self.packet(b"A"))
        self.a.client.async_get_status.side_effect = [
            TimeoutError(),
            ble.ShellyBluTrvStatus(pos=9),
        ]
        with patch.object(co, "RETRY_DELAY", 0.06):
            task = await self.enqueue(self.a._async_update(None))
            self.raw(self.packet(b"B"))
            await asyncio.sleep(0.01)
            self.a.client.connect.assert_awaited_once()
            await asyncio.wait_for(task, 0.3)
        self.assertEqual(self.a.client.connect.await_count, 2)

    async def test_timing_separates_write_read_and_slow_cleanup_without_payload(self):
        clock = Mock(return_value=1000.0)

        def advance(delta, result=None):
            clock.return_value += delta
            return result

        self.a.client.connect.side_effect = lambda: advance(0.125)
        self.a.client.async_rpc_call.side_effect = lambda *_: advance(0.025)
        self.a.client.async_get_status.side_effect = lambda: advance(
            0.050, ble.ShellyBluTrvStatus(target_C=20)
        )
        self.a.client.disconnect.side_effect = lambda: advance(1.0)
        with patch.object(co, "monotonic", clock, create=True):
            self.assertTrue(await self.a.async_set_target_verified(20, 0))
        info = await async_get_config_entry_diagnostics(self.hass, self.a.config_entry)
        last = info["ble_attempts"][-1]
        self.assertEqual(last["ms"]["connect"], 125)
        self.assertEqual(last["ms"]["response"], 25)
        self.assertEqual(last["ms"]["verify"], 50)
        self.assertEqual(last["ms"]["disconnect"], 1000)
        self.assertEqual(last["total_ms"], 1200)
        self.assertEqual(sum(last["ms"].values()), 1200)
        self.assertNotIn("private", json.dumps(info))
        self.assertNotIn("target_C", json.dumps(info))

    async def test_superseded_target_does_not_spend_the_priority_turn(self):
        first, release = await self.hold_first()
        poll = await self.enqueue(self.b._async_update(None))
        old = await self.enqueue(self.c.async_set_target_verified(19, 0))
        current = await self.enqueue(self.c.async_set_target_verified(20, 0))
        release.set()
        results = await asyncio.wait_for(asyncio.gather(first, poll, old, current), 1)
        self.assertEqual(self.opens, ["A", "C", "B"])
        self.assertEqual(results, [None, None, None, True])
        self.c.client.async_rpc_call.assert_awaited_once_with(
            "TRV.SetTarget", {"id": 0, "target_C": 20}
        )

    async def test_confirmed_target_does_not_wait_for_busy_proxy(self):
        first, release = await self.hold_first()
        self.c._record_confirmed_target(20)
        with patch.object(co, "TARGET_TIMEOUT", 0.03):
            result = await self.c.async_set_target_verified(20, 0)
        release.set()
        await first
        self.assertTrue(result)
        self.assertEqual(self.opens, ["A"])

    async def test_unload_does_not_reopen_for_supplementary_reads(self):
        stop = self.start()
        self.a.client.async_get_config.side_effect = TimeoutError()
        self.a.client.disconnect.side_effect = stop
        await self.a._async_update(None)
        self.a.client.connect.assert_awaited_once()
        self.a.client.async_rpc_call.assert_not_awaited()

    async def test_target_deadline_during_retry_is_not_reported_as_success(self):
        self.a.client.connect.side_effect = TimeoutError("private")
        with patch.object(co, "TARGET_TIMEOUT", 0.035):
            self.assertFalse(await self.a.async_set_target_verified(20, 0))
        record = self.a.client.ble_attempts[-1]
        self.assertEqual(record["deadline_stage"], "retry_wait")
        self.assertEqual(record["failed_stage"], "connect")
        self.assertNotIn("private", json.dumps(record))

    async def test_source_change_after_signal_cannot_accelerate_another_proxy(self):
        self.start()
        self.a._preferred_proxy = None
        self.a._resolve_proxy_source = Mock(return_value="proxy")
        self.raw(self.packet(b"A"))
        self.fail_open_once()
        with patch.object(co, "RETRY_DELAY", 0.065):
            poll = await self.enqueue(self.a._async_update(None))
            self.raw(self.packet(b"B"))
            self.a._resolve_proxy_source.return_value = "other"
            await asyncio.sleep(0.015)
            self.a.client.connect.assert_awaited_once()
            await asyncio.wait_for(poll, 0.3)
        self.assertEqual(self.a.client.connect.await_count, 2)
        self.assertEqual(self.a.client.ble_attempts[0]["retry"]["reason"], "timer")

    async def test_no_raw_payload_keeps_timer_and_counts_missing_frames(self):
        self.start()
        self.raw(self.packet(b"A"))
        self.fail_open_once()
        with patch.object(co, "RETRY_DELAY", 0.055):
            poll = await self.enqueue(self.a._async_update(None))
            self.raw(self.packet(None))
            await asyncio.wait_for(poll, 0.3)
        record = self.a.client.ble_attempts[0]
        self.assertEqual(record["failed_stage"], "connect")
        self.assertEqual(record["retry"]["missing_raw"], 1)
        self.assertGreaterEqual(record["retry"]["wait_ms"], 50)
        self.assertIsNone(record["retry"]["changed_ms"])
        self.assertEqual(self.a.client.connect.await_count, 2)

    async def test_passive_timing_observes_changed_frame_without_advancing_retry(self):
        self.start()
        self.raw(self.packet(b"A"))
        self.fail_open_once()
        with (
            patch.object(co, "RETRY_DELAY", 0.06),
            patch.object(co, "EARLY_POLL_RETRY", False, create=True),
            patch.object(
                co.ActiveBluetoothDataUpdateCoordinator, "_async_handle_bluetooth_event"
            ),
        ):
            poll = await self.enqueue(self.a._async_update(None))
            duplicate = self.packet(b"A")
            duplicate.rssi += 8
            self.raw(duplicate)
            self.a._async_handle_bluetooth_event(duplicate, None)
            self.raw(self.packet(b"B"))
            self.raw(self.packet(b"A"))
            await asyncio.wait_for(poll, 0.3)
        record = self.a.client.ble_attempts[0]
        self.assertEqual(record["retry"]["reason"], "timer")
        self.assertGreaterEqual(record["retry"]["wait_ms"], 55)
        self.assertEqual(record["retry"]["packets"], 3)
        self.assertEqual(record["retry"]["callbacks"], 1)
        self.assertIsNotNone(record["retry"]["changed_ms"])
        self.assertEqual(self.a.client.connect.await_count, 2)

    async def test_retry_just_either_side_of_three_seconds_uses_only_remaining_gap(
        self,
    ):
        for elapsed in (2.99, 3.01):
            with self.subTest(elapsed=elapsed):
                self.a = self.valve("A", source="proxy")
                self.start()
                self.fail_open_once()
                clock = Mock(return_value=1000.0)
                sleep = asyncio.sleep

                async def advance(seconds, clock=clock, sleep=sleep):
                    if seconds > 0:
                        clock.return_value += seconds
                    await sleep(0)

                with (
                    patch.object(co, "_proxy_queues", {}),
                    patch.object(co, "monotonic", clock),
                    patch.object(co, "PROXY_COOLDOWN", 3.0),
                    patch.object(asyncio, "sleep", advance),
                ):
                    frame = self.packet(b"A")
                    frame.time = 999.0
                    self.raw(frame)
                    poll = await self.enqueue(self.a._async_update(None))
                    clock.return_value += elapsed
                    frame = self.packet(b"B")
                    frame.time = clock.return_value
                    self.raw(frame)
                    await asyncio.wait_for(poll, 0.3)
                failure, success = self.a.client.ble_attempts
                self.assertEqual(failure["retry"]["reason"], "advertisement")
                self.assertEqual(failure["retry"]["changed_ms"], round(elapsed * 1000))
                self.assertEqual(success["ms"]["cooldown"], 10 if elapsed < 3 else 0)
                self.assertEqual(self.a.client.connect.await_count, 2)

    async def test_cancelled_retry_releases_observer_and_records_elapsed_time(self):
        self.start()
        self.fail_open_once()
        clock = Mock(return_value=1000.0)
        with patch.object(co, "monotonic", clock):
            worker = await self.enqueue(self.a._async_update_impl(None))
            self.assertTrue(self.a._poll_retries)
            clock.return_value += 1.25
            worker.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await worker
        self.assertFalse(self.a._poll_retries)
        self.a.client.connect.assert_awaited_once()
        retry = self.a.client.ble_attempts[0]["retry"]
        self.assertEqual(retry["reason"], "cancelled")
        self.assertEqual(retry["wait_ms"], 1250)

    async def test_rejection_after_open_is_distinct_from_unknown_write(self):
        self.a.client.async_rpc_call.side_effect = co.RpcRejectedError("private")
        self.b.client.async_rpc_call.side_effect = TimeoutError("private")
        with patch.object(co, "TARGET_ATTEMPTS", 1):
            self.assertFalse(await self.a.async_set_target_verified(21, 0))
            self.assertFalse(await self.b.async_set_target_verified(21, 0))
        denied = self.a.client.ble_attempts[-1]
        uncertain = self.b.client.ble_attempts[-1]
        self.assertEqual(denied["result"], "rejected")
        self.assertEqual(uncertain["result"], "write_unconfirmed")
        self.assertEqual(uncertain["failed_stage"], "response")
        self.assertNotIn("private", json.dumps([denied, uncertain]))

    async def test_auth_failure_does_not_wake_on_packet_or_retry(self):
        self.start()
        self.raw(self.packet(b"A"))
        self.a.client.async_get_status.side_effect = ble.BleakError(
            "insufficient encryption"
        )
        self.a.client.disconnect.side_effect = lambda: self.raw(self.packet(b"B"))
        await asyncio.wait_for(self.a._async_update(None), 0.3)
        self.a.client.connect.assert_awaited_once()
        self.assertTrue(self.a._auth_paused())
        self.assertEqual(self.a.client.ble_attempts[0]["result"], "authentication")
        self.assertFalse(self.a._poll_retries)

    async def test_cancelled_cooldown_does_not_restart_the_protection_window(self):
        clock = Mock(return_value=1000.0)
        started = asyncio.Event()
        sleep = asyncio.sleep
        gaps = []

        async def advance(seconds):
            if seconds <= 0:
                await sleep(0)
                return
            gaps.append(seconds)
            if len(gaps) == 1:
                clock.return_value += 2
                started.set()
                await asyncio.Event().wait()
            clock.return_value += seconds

        with (
            patch.object(co, "PROXY_COOLDOWN", 3.0),
            patch.object(co, "monotonic", clock),
            patch.object(asyncio, "sleep", advance),
        ):
            await self.a._async_update(None)
            waiting = asyncio.create_task(self.b._async_update_impl(None))
            await asyncio.wait_for(started.wait(), 1)
            waiting.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await waiting
            await asyncio.wait_for(self.c._async_update(None), 1)
        self.assertEqual(self.opens, ["A", "C"])
        self.assertEqual(gaps, [3, 1])
        cancelled = self.b.client.ble_attempts[-1]
        self.assertEqual(cancelled["result"], "cancelled")
        self.assertEqual(cancelled["failed_stage"], "cooldown")
        self.assertEqual(cancelled["ms"]["cooldown"], 2000)

    async def test_cleanup_after_the_deadline_is_visible_separately(self):
        clock = Mock(return_value=1000.0)
        release = asyncio.Event()
        self.a.client.disconnect.side_effect = release.wait
        with (
            patch.object(co, "monotonic", clock),
            patch.object(co, "TARGET_TIMEOUT", 0.03),
        ):
            try:
                self.assertTrue(await self.a.async_set_target_verified(20, 0))
                self.assertTrue(self.a._device_lock.locked())
                clock.return_value += 2.5
            finally:
                release.set()
                await asyncio.sleep(0)
        record = self.a.client.ble_attempts[-1]
        self.assertEqual(record["deadline_stage"], "disconnect")
        self.assertTrue(record["verified_at_deadline"])
        self.assertEqual(record["after_deadline_ms"], 2500)
        self.assertEqual(record["ms"]["disconnect"], 2500)

    async def test_continuous_requests_cannot_starve_two_older_polls(self):
        first, release = await self.hold_first()
        polls = [await self.enqueue(c._async_update(None)) for c in (self.b, self.c)]
        changes = [
            await self.enqueue(self.valve(name).async_set_target_verified(20, 0))
            for name in "EFGHIJ"
        ]
        release.set()
        await asyncio.wait_for(asyncio.gather(first, *polls, *changes), 1)
        self.assertEqual(self.opens, list("AEBFCGHIJ"))

    async def test_target_cannot_jump_an_earlier_write(self):
        first, release = await self.hold_first()
        poll = await self.enqueue(self.b._async_update(None))
        command = await self.enqueue(
            self.c.async_rpc_command("TRV.ClearBoost", {"id": 0})
        )
        target = await self.enqueue(self.d.async_set_target_verified(20, 0))
        release.set()
        await asyncio.wait_for(asyncio.gather(first, poll, command, target), 1)
        self.assertEqual(self.opens, list("ABCD"))

    async def test_queued_write_keeps_its_place_while_same_valve_reconnects(self):
        first, release = await self.hold_first()
        finish = asyncio.Event()
        self.b.client.disconnect.side_effect = finish.wait
        read = await self.enqueue(self.b.async_reconnect())
        write = await self.enqueue(
            self.b.async_rpc_command("TRV.ClearBoost", {"id": 0})
        )
        later = await self.enqueue(self.c.async_set_target_verified(20, 0))
        release.set()
        await first
        await asyncio.sleep(0)
        finish.set()
        await asyncio.wait_for(asyncio.gather(read, write, later), 1)
        self.assertEqual(self.opens, list("ABBC"))
