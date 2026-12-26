"""Data update coordinator for Shelly BLU TRV."""

from __future__ import annotations

import asyncio
import errno
import logging
import math
import time
from collections.abc import Awaitable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

import voluptuous as vol
from bleak.backends.device import BLEDevice
from bleak.exc import BleakDeviceNotFoundError, BleakError
from bleak_retry_connector import (
    BleakAbortedError,
    BleakConnectionError,
    BleakNotFoundError,
    BleakOutOfConnectionSlotsError,
)
from homeassistant.components.bluetooth import (
    BluetoothServiceInfoBleak,
    async_ble_device_from_address,
    async_scanner_devices_by_address,
)
from homeassistant.components.bluetooth.active_update_coordinator import (
    ActiveBluetoothDataUpdateCoordinator,
)
from homeassistant.components.persistent_notification import async_create as pn_create
from homeassistant.components.persistent_notification import async_dismiss as pn_dismiss
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import CONNECTION_BLUETOOTH
from homeassistant.helpers.device_registry import async_get as dr_async_get
from homeassistant.helpers.event import async_track_time_interval

from . import schedule
from .const import DOMAIN, POLL_INTERVAL
from .shelly_ble import (
    RpcRejectedError,
    ShellyBluTrvBleClient,
    ShellyBluTrvState,
    ShellyBluTrvStatus,
    parse_bthome_advertisement,
)

CONFIG_POLL_INTERVAL = 3600  # Re-fetch Trv.GetConfig at most once per hour
EXT_TEMP_MIN_INTERVAL = 60    # Minimum seconds between SetExternalTemperature BLE calls
EXT_TEMP_MIN_DELTA = 0.3      # Minimum °C change required to send a new value
EXT_TEMP_KEEPALIVE = 600      # Force resend after this many seconds even if value unchanged
                               # Prevents the TRV's ext_temp_missing timeout (~32 min observed)
TARGET_CONFIRM_MAX_AGE = 900  # Skip SetTarget if the TRV reported this target within 15 min
_LOGGER = logging.getLogger(__name__)

TARGET_TIMEOUT = 60.0
TARGET_ATTEMPTS = 4
MAX_RETRIES = 2
RETRY_DELAY = 10  # seconds between retries
DEVICE_STARTUP_TIMEOUT = 300

# How long to wait for a per-proxy semaphore slot for user-initiated commands.
# Polls wait indefinitely (see below) because skipping a poll resets the base
# class timer and delays the next attempt by a full POLL_INTERVAL.  Commands
# fail after CMD_LOCK_TIMEOUT to avoid hanging the HA UI indefinitely.
CMD_LOCK_TIMEOUT = 120.0   # seconds: fail user command if BLE is busy

# Pause after a security failure. A peer disconnect alone is not evidence of one.
AUTH_RETRY_INTERVAL = 1800  # 30 minutes

# Allow an earlier retry on the first failure after setup or a working link.
SHORT_AUTH_RETRY_INTERVAL = 300  # 5 minutes

# Per-proxy semaphore pool – serialises BLE connections through the same
# BT proxy while letting TRVs on different proxies connect in parallel.
# PROXY_SLOTS=1: all 3 TRVs share one proxy; allowing 2 concurrent
# connections caused proxy overload (20 s timeouts, cascading retries).
# 3 polls × ~3 s each = ~9 s total, well within the 5-min poll interval.
PROXY_SLOTS = 1

# Minimum gap between releasing a proxy slot and the next connection through
# that proxy.  Back-to-back connections (e.g. automations firing setTarget +
# ext temp for every TRV at :00) left the ESP32 still tearing down the previous
# link ("OPEN_EVT in unexpected state", "Timeout waiting for teardown"); an
# encryption interrupted that way preceded every permanent bond loss.
PROXY_COOLDOWN = 3.0  # seconds


class _ProxySemaphore(asyncio.Semaphore):
    """Semaphore that enforces PROXY_COOLDOWN between consecutive holders."""

    def __init__(self, value: int) -> None:
        super().__init__(value)
        self._released_at: float = 0

    async def acquire(self) -> bool:
        await super().acquire()
        try:
            wait = self._released_at + PROXY_COOLDOWN - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
        except BaseException:
            super().release()
            raise
        return True

    def release(self) -> None:
        self._released_at = time.monotonic()
        super().release()


_proxy_semaphores: dict[str, _ProxySemaphore] = {}
_fallback_semaphore = _ProxySemaphore(1)  # conservative when proxy is unknown


def _consume_task_result(task: asyncio.Task[Any]) -> None:
    """Retrieve a finished task's exception so an abandoned task doesn't log it."""
    if not task.cancelled():
        task.exception()


def _start_task(coro: Any) -> asyncio.Task[Any]:
    """Start *coro* as a task whose result may be abandoned by its caller."""
    task = asyncio.ensure_future(coro)
    task.add_done_callback(_consume_task_result)
    return task


async def _shielded(coro: Any) -> Any:
    """Run *coro* to completion even if the awaiting caller is cancelled."""
    return await asyncio.shield(_start_task(coro))


async def _wait_for_retry(wake: asyncio.Event | None) -> None:
    """Wait outside the device and proxy locks until woken or ready to retry."""
    if wake is None:
        await asyncio.sleep(RETRY_DELAY)
        return
    try:
        async with asyncio.timeout(RETRY_DELAY):
            await wake.wait()
    except TimeoutError:
        pass


def _get_proxy_semaphore(proxy_source: str | None) -> _ProxySemaphore:
    """Return the semaphore for *proxy_source*, creating it on first use."""
    if proxy_source is None:
        return _fallback_semaphore
    if proxy_source not in _proxy_semaphores:
        _proxy_semaphores[proxy_source] = _ProxySemaphore(PROXY_SLOTS)
    return _proxy_semaphores[proxy_source]


# Sentinel returned by async_rpc_command when all retries are exhausted.
# Distinct from None, which is a valid successful result for RPC methods
# that return null (e.g. TRV.SetExternalTemperature).
COMMAND_FAILED = object()


def _is_auth_error(err: Exception) -> bool:
    """Only explicit security failures warrant an authentication pause."""
    msg = str(err).lower()
    # aioesphomeapi also formats disconnect reasons using its GATT error table.
    # Only an actual GATT response has an ATT status.
    if "changed connection status" in msg:
        return False
    if msg.startswith("bluetooth gatt error "):
        return msg.endswith(
            (
                "insufficient authentication",
                "insufficient authorization",
                "insufficient key size",
                "insufficient encryption",
                "auth fail",
                "not encrypted",
            )
        )
    return (
        "authentication" in msg
        or "unauthoriz" in msg
        or "insufficient encryption" in msg
    )


def _is_transient(err: Exception) -> bool:
    """Recognize transport failures without retrying arbitrary GATT errors."""
    if isinstance(err, ConnectionError):
        # The client also uses ConnectionError for malformed protocol replies.
        return not str(err).startswith(
            ("Invalid RPC response", "Missing RPC result", "TRV.GetStatus returned")
        )
    if isinstance(
        err,
        (
            TimeoutError,
            BleakConnectionError,
            BleakAbortedError,
            BleakNotFoundError,
            BleakDeviceNotFoundError,
            BleakOutOfConnectionSlotsError,
        ),
    ):
        return True
    if isinstance(err, OSError):
        return err.errno in {
            errno.EBUSY,
            errno.EAGAIN,
            errno.ENODEV,
            errno.ENETDOWN,
            errno.ENETUNREACH,
            errno.EHOSTUNREACH,
            errno.ENOTCONN,
        }
    if isinstance(err, BleakError):
        message = str(err).lower()
        # Bluedroid can return ESP_ERR_INVALID_STATE if the link is already gone.
        if "error=259" in message.split():
            return True
        return any(
            marker in message
            for marker in (
                "disconnected",
                "not connected",
                "changed connection status",
                "connection slot",
                "no recent advertisement",
                "timed out",
                "esp_gatt_error",
                "esp_gatt_conn_timeout",
                "esp_gatt_conn_fail_establish",
                "esp_gatt_conn_terminate_local_host",
                "esp_gatt_conn_terminate_peer_user",
                "unknown error (19)",
                "esp_gatt_conn_conn_cancel",
            )
        )
    return False


@dataclass
class _TargetRequest:
    """State shared by a single target transaction and its deadline handler."""

    wake: asyncio.Event = field(default_factory=asyncio.Event)
    verified: bool = False


class ShellyBluTrvCoordinator(ActiveBluetoothDataUpdateCoordinator):
    """Coordinator for Shelly BLU TRV device data."""

    def __init__(
        self,
        hass: HomeAssistant,
        ble_device: BLEDevice,
        address: str,
        device_name: str,
        model: str | None = None,
        firmware: str | None = None,
        preferred_proxy: str | None = None,
        config_entry_id: str | None = None,
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass=hass,
            logger=_LOGGER,
            address=address,
            needs_poll_method=self._needs_poll,
            poll_method=self._async_update,
            mode=1,  # PASSIVE
            connectable=True,
        )

        self.ble_device = ble_device
        self.device_name = device_name
        self.config_entry_id = config_entry_id
        self.base_unique_id = address.replace(":", "").lower()

        self.state = ShellyBluTrvState()
        # None means unknown. Only a confirmed empty list removes all switches.
        self.schedule_rules: dict[int, dict[str, Any]] | None = None
        self._listed_revision: int | None = None
        self._retry_schedule = False
        self.state.model = model
        self.state.firmware = firmware
        self.state.mac = address

        self._client = ShellyBluTrvBleClient(ble_device, address)
        self._device_lock = asyncio.Lock()  # serialises all BLE ops on this TRV
        self._last_poll_time: float = 0
        self._last_config_poll: float = 0
        self._preferred_proxy: str | None = preferred_proxy
        self._last_ext_temp_sent: float | None = None
        self._last_ext_temp_time: float = 0
        # Target as last reported by the TRV itself (poll, advertisement or
        # verified set). Invalidate it before sending a different target.
        self._confirmed_target: float | None = None
        self._confirmed_target_at: float = 0
        self._auth_failed_at: float = 0  # epoch time of last auth failure; 0 = never
        self._auth_retry_interval: int = AUTH_RETRY_INTERVAL  # set per failure
        self._bond_notification_id = f"shelly_blu_trv_bond_{self.base_unique_id}"
        self._bond_failure_notified = False
        self._probe_in_progress: bool = True  # True until startup probe completes,
        # blocking polls from firing before the probe has had a chance to run.
        # Set back to False in async_startup_probe() finally block.
        self._poll_timer_unsub: callback | None = None  # cancels the fallback timer
        self._target_request = _TargetRequest()
        self._pending_settings: dict[str, asyncio.Event] = {}
        # (target, task) of the SetTarget currently in flight, for coalescing
        self._set_target_inflight: tuple[float, asyncio.Task[bool]] | None = None

    @property
    def client(self) -> ShellyBluTrvBleClient:
        """Return the BLE client."""
        return self._client

    @callback
    def async_start(self) -> callback:
        """Start the coordinator and register the fallback poll timer."""
        cancel_super = super().async_start()

        @callback
        def _timer_poll(_now: Any) -> None:
            """Periodic fallback poll — fires even without BLE advertisements."""
            if self._probe_in_progress:
                return
            now = time.time()
            if (now - self._last_poll_time) < POLL_INTERVAL:
                return
            _LOGGER.debug(
                "Fallback timer poll for %s (no advertisement in >%ds)",
                self.device_name,
                POLL_INTERVAL,
            )
            self.hass.async_create_task(self._async_update(None))

        self._poll_timer_unsub = async_track_time_interval(
            self.hass,
            _timer_poll,
            timedelta(seconds=POLL_INTERVAL),
        )

        @callback
        def _cancel_all() -> None:
            # No delayed setting from the old entry may run after a reload.
            self._target_request.wake.set()
            self._target_request = _TargetRequest()
            for superseded in self._pending_settings.values():
                superseded.set()
            if self._poll_timer_unsub:
                self._poll_timer_unsub()
                self._poll_timer_unsub = None
            cancel_super()

        return _cancel_all

    @callback
    def _needs_poll(
        self,
        service_info: BluetoothServiceInfoBleak,
        seconds_since_last_poll: float | None,
    ) -> bool:
        """Determine if we need to poll the device for full status."""
        if self._probe_in_progress:
            return False  # don't race with the startup probe for _device_lock
        if time.time() - self._last_poll_time < POLL_INTERVAL:
            # A poll already started (possibly still waiting for the proxy).
            # The base class only records poll time when a poll finishes, so
            # advertisements arriving mid-poll would otherwise queue a second
            # poll that its debouncer runs ~10 s later.
            return False
        if seconds_since_last_poll is None:
            return True
        return seconds_since_last_poll >= POLL_INTERVAL

    # --- Cancellation-safe entry points ---
    #
    # A BLE transaction (connect, write, read, disconnect) must never be cut
    # off half-way: a caller cancelled mid-write (e.g. a re-triggered
    # automation) used to leave an unencrypted link open on the proxy, and
    # the next connection on top of it cost WZ2 its bond (2026-10-31 23:00).
    # Each entry point therefore runs its work in a task the caller's
    # cancellation cannot reach; the caller stops waiting, the task finishes.

    async def _async_update(
        self,
        service_info: BluetoothServiceInfoBleak | None,
    ) -> None:
        """Poll the device for full status via RPC (cancellation-safe)."""
        await _shielded(self._async_update_impl(service_info))

    async def async_startup_probe(self) -> None:
        """Run the startup probe (cancellation-safe)."""
        await _shielded(self._async_startup_probe_impl())

    async def async_set_target_verified(
        self,
        target_c: float,
        verify_delay: float = 2.0,
    ) -> bool | None:
        """Set and verify the target temperature (cancellation-safe).

        An identical request already in flight is joined instead of opening
        a second connection to the TRV. Return None for a step replaced by
        a newer temperature, False for a failed verification of the final step.
        """
        inflight = self._set_target_inflight
        if (
            inflight is not None
            and not inflight[1].done()
            and abs(inflight[0] - target_c) < 0.1
        ):
            _LOGGER.debug(
                "Set target %.1f°C for %s already in progress, waiting for it",
                target_c,
                self.device_name,
            )
        else:
            self._target_request.wake.set()
            self._target_request = _TargetRequest()
            task = _start_task(
                self._async_set_target_verified_impl(
                    target_c, verify_delay, self._target_request
                )
            )
            inflight = (target_c, task)
            self._set_target_inflight = inflight

        verified = await asyncio.shield(inflight[1])
        # A timeout or unload invalidates _target_request too. Only a new
        # temperature request replaces the in-flight transaction.
        if self._set_target_inflight is not inflight:
            return None
        if not verified and self._auth_failed_at:
            remaining = self._auth_failed_at + self._auth_retry_interval - time.time()
            if remaining > 0:
                raise HomeAssistantError(
                    f"Bluetooth authentication failed for {self.device_name}. "
                    f"Try again in {math.ceil(remaining / 60)} min."
                )
        return verified

    async def async_rpc_command(
        self,
        method: str,
        params: dict[str, Any] | None = None,
    ) -> Any:
        """Execute an RPC command with retries (cancellation-safe)."""
        # Only replace writes to the same setting. Never coalesce actions such
        # as adding a schedule rule or calibrating the valve.
        match method, params:
            case "Trv.SetConfig", {"config": config} if len(config) == 1:
                key = next(iter(config))
            case ("TRV.SetFlag" | "TRV.ClearFlag"), {"flag": flag}:
                key = flag
            case ("TRV.SetBoost" | "TRV.ClearBoost"), _:
                key = "boost"
            case _:
                return await _shielded(self._async_rpc_command_impl(method, params))

        if previous := self._pending_settings.get(key):
            previous.set()
        superseded = self._pending_settings[key] = asyncio.Event()

        async def write_setting() -> Any:
            try:
                return await self._async_rpc_command_impl(method, params, superseded)
            finally:
                # The caller can be cancelled while the shielded write continues.
                if self._pending_settings.get(key) is superseded:
                    del self._pending_settings[key]

        return await _shielded(write_setting())

    async def async_write_command(self, method: str, params: dict[str, Any]) -> None:
        """Surface failed entity commands while accepting a null acknowledgement."""
        if await self.async_rpc_command(method, params) is COMMAND_FAILED:
            raise HomeAssistantError(f"{method} failed")

    @callback
    def _apply_status(self, status: ShellyBluTrvStatus) -> None:
        """Apply the reply before any await can deliver a newer advertisement."""
        # Merge new values into existing status, preserving previous
        # values for any fields that came back as None
        old = self.state.status
        if status.pos is not None:
            old.pos = status.pos
        if status.current_C is not None:
            old.current_C = status.current_C
            self.state.bthome.current_temperature = status.current_C
        if status.target_C is not None:
            old.target_C = status.target_C
            self.state.bthome.target_temperature = status.target_C
            self._record_confirmed_target(status.target_C)
        if status.steps is not None:
            old.steps = status.steps
        old.not_calibrated = status.not_calibrated
        old.not_mounted = status.not_mounted
        old.battery_low = status.battery_low
        old.ext_temp_missing = status.ext_temp_missing
        if status.ext_temp_missing:
            # TRV has dropped the external temperature — reset the
            # keepalive timer so the next automation invocation
            # bypasses the delta check and resends immediately.
            _LOGGER.debug(
                "ext_temp_missing detected for %s — resetting ext temp timer",
                self.device_name,
            )
            self._last_ext_temp_time = 0
        old.boost_active = status.boost_active
        old.boost_started_at = status.boost_started_at
        old.boost_duration = status.boost_duration
        old.override_active = status.override_active
        old.override_started_at = status.override_started_at
        old.override_duration = status.override_duration

        # A previous coordinator may have raised the notice before an entry reload.
        if self._is_current_entry():
            pn_dismiss(self.hass, self._bond_notification_id)
            self._bond_failure_notified = False
        self.state.last_rpc_poll = time.time()
        _LOGGER.debug(
            "Poll result for %s: target=%.1f, current=%.1f, pos=%s",
            self.device_name,
            old.target_C or 0,
            old.current_C or 0,
            old.pos,
        )

    def _cache_schedule(self, result: Any) -> None:
        """Publish only complete snapshots, while holding the device lock."""
        listing = schedule.LIST_RESPONSE(result)
        rules = {rule["rule_id"]: rule for rule in listing["rules"]}
        if len(rules) != len(listing["rules"]):
            raise vol.Invalid("Duplicate schedule rule ID")
        self._listed_revision = listing["schedule_rev"]
        self.schedule_rules = rules
        self._retry_schedule = False

    async def _read_schedule(self, *, retry: bool = False) -> None:
        """Use the current connection and defer one transient failure to a poll."""
        try:
            result = await self._client.async_rpc_call(schedule.LIST, {"id": 0})
            self._cache_schedule(result)
        except (BleakError, OSError, ValueError, vol.Invalid) as err:
            self.schedule_rules = None
            self._retry_schedule = (
                not retry
                and not isinstance(err, RpcRejectedError)
                and not _is_auth_error(err)
                and _is_transient(err)
            )
            _LOGGER.warning("Cannot refresh schedules for %s: %s", self.device_name, err)

    async def _sync_schedule(self, revision: int | None) -> None:
        """Refresh on a new revision or one pending recovery read."""
        if revision == self.state.status.schedule_rev:
            if revision is not None and self._retry_schedule:
                await self._read_schedule(retry=True)
            return
        self.state.status.schedule_rev = revision
        self._retry_schedule = False
        if revision is None:
            self.schedule_rules = None
        elif self.schedule_rules is None or revision != self._listed_revision:
            await self._read_schedule()

    async def _read_metadata(self) -> tuple[dict | None, dict | None]:
        """Reserve None for reads that still need a fresh connection."""
        async def read(request: Awaitable[dict | None]) -> dict:
            try:
                return await request or {}
            except RpcRejectedError as err:
                _LOGGER.debug("Metadata read rejected by %s: %s", self.device_name, err)
                return {}

        config = None
        try:
            config = await read(self._client.async_get_config())
            return config, await read(self._client.async_get_device_info())
        except Exception as err:
            _LOGGER.debug("Supplementary read failed for %s: %s", self.device_name, err)
            if self._retry_transport_error(err):
                return config, None
            return config or {}, {}

    async def _async_update_impl(
        self,
        service_info: BluetoothServiceInfoBleak | None,
    ) -> None:
        """Poll the device for full status via RPC."""
        _LOGGER.debug("Polling %s for full status", self.device_name)
        # Lets the fallback timer skip when an advertisement-triggered poll ran recently
        self._last_poll_time = time.time()

        # Update BLE device reference — but only when no preferred proxy is
        # configured.  service_info.device reflects whichever proxy triggered
        # the advertisement (could be the wrong one for bonded devices).
        # _refresh_ble_device() called inside the retry loop handles the
        # preferred-proxy case correctly.
        # service_info is None when called from the fallback timer.
        if not self._preferred_proxy and service_info is not None:
            self.ble_device = service_info.device
            self._client.set_ble_device(service_info.device, rssi=service_info.rssi)

        # --- Status poll (TRV.GetStatus) ---
        last_error = None
        for attempt in range(1, MAX_RETRIES + 1):
            # Always refresh the BLE device reference before each attempt.
            # When a preferred proxy is set, service_info.device is intentionally
            # not applied (it may be from the wrong proxy), so _refresh_ble_device
            # is the only place the correct proxy device gets set.
            # _refresh_ble_device raises ConnectionError when the current device
            # reference points at the wrong proxy — skip the attempt in that case
            # rather than waste time on a connection that will fail auth.
            try:
                self._refresh_ble_device()
            except ConnectionError as err:
                last_error = err
                _LOGGER.debug(
                    "Poll attempt %d/%d skipped for %s: %s",
                    attempt,
                    MAX_RETRIES,
                    self.device_name,
                    err,
                )
            else:
                # Wait indefinitely for the per-proxy semaphore.  Skipping a poll
                # (returning early) resets the base class poll timer, which would
                # delay the next attempt by a full POLL_INTERVAL – causing the
                # valve position to stay empty.  Waiting is safe: the disconnect
                # timeout in shelly_ble.py bounds the worst-case lock hold time.
                async with self._device_lock:
                    if self._auth_paused():
                        _LOGGER.debug(
                            "Skipping poll for %s: auth failure %.0f min ago, retrying after %d min "
                            "(press Reconnect Bluetooth while bLE is flashing to retry now)",
                            self.device_name,
                            (time.time() - self._auth_failed_at) / 60,
                            self._auth_retry_interval // 60,
                        )
                        return

                    try:
                        async with _get_proxy_semaphore(self._resolve_proxy_source()):
                            try:
                                await self._client.connect()
                                status = await self._client.async_get_status()
                                self._apply_status(status)
                                now = self.state.last_rpc_poll
                                self._auth_failed_at = 0
                                needs_config = (
                                    self.state.status.min_valve_position is None
                                    or now - self._last_config_poll >= CONFIG_POLL_INTERVAL
                                )
                                if needs_config:
                                    config, device_info = await self._read_metadata()
                                await self._sync_schedule(status.schedule_rev)
                            finally:
                                await self._client.disconnect()

                        break  # Status poll succeeded
                    except RpcRejectedError as err:
                        _LOGGER.warning("Status request rejected by %s: %s", self.device_name, err)
                        return
                    except Exception as err:
                        last_error = err
                        _LOGGER.debug(
                            "Poll attempt %d/%d failed for %s: %s",
                            attempt,
                            MAX_RETRIES,
                            self.device_name,
                            err,
                        )
                        if not self._retry_transport_error(err):
                            return

            if attempt < MAX_RETRIES:
                await asyncio.sleep(RETRY_DELAY)
        else:
            _LOGGER.warning(
                "Failed to poll %s after %d attempts: %s",
                self.device_name,
                MAX_RETRIES,
                last_error,
            )
            return

        if needs_config:
            # Retry only the missing reads, outside both locks on a fresh link.
            if config is None:
                config = await self.async_rpc_command("Trv.GetConfig", {"id": 0})
            _LOGGER.debug("Trv.GetConfig result for %s: %s", self.device_name, config)
            if config and isinstance(config, dict):
                old = self.state.status
                old.min_target_C = config.get("min_target_C")
                old.max_target_C = config.get("max_target_C")
                old.enable = config.get("enable")
                if config.get("min_valve_position") is not None:
                    old.min_valve_position = config["min_valve_position"]
                # Flags can come back as either:
                #   list of active flag name strings: ["floor_heating", "anticlog"]
                #   list with one dict (as per older docs): [{"floor_heating": true, ...}]
                flags_raw = config.get("flags", [])
                if isinstance(flags_raw, list) and flags_raw and isinstance(flags_raw[0], dict):
                    # Dict style: [{"floor_heating": true, "silent_mode": false, ...}]
                    flags_dict = flags_raw[0]
                    old.floor_heating = flags_dict.get("floor_heating", False)
                    old.silent_mode = flags_dict.get("silent_mode", False)
                elif isinstance(flags_raw, list):
                    # String list style: ["floor_heating", "anticlog"] — active flags only
                    old.floor_heating = "floor_heating" in flags_raw
                    old.silent_mode = "silent_mode" in flags_raw
                else:
                    _LOGGER.debug(
                        "Unexpected flags format in Trv.GetConfig for %s: %r",
                        self.device_name,
                        flags_raw,
                    )
                self._last_config_poll = now

            if device_info is None:
                device_info = await self.async_rpc_command("Shelly.GetDeviceInfo")
            if device_info and isinstance(device_info, dict):
                fw = device_info.get("fw_id")
                if fw and fw != self.state.firmware:
                    _LOGGER.debug(
                        "Firmware version updated for %s: %s → %s",
                        self.device_name,
                        self.state.firmware,
                        fw,
                    )
                    self.state.firmware = fw
                    dr = dr_async_get(self.hass)
                    connection = (CONNECTION_BLUETOOTH, self.state.mac)
                    if self.config_entry_id and hasattr(dr, "async_get_device_by_connection"):
                        dev = dr.async_get_device_by_connection(
                            connection, self.config_entry_id
                        )
                    else:
                        # HA before 2026.x has no per-config-entry lookup
                        dev = dr.async_get_device(connections={connection})
                    if dev:
                        dr.async_update_device(dev.id, sw_version=fw)

        # Notify entities after every successful poll so that sensors update
        # even when no BTHome advertisement arrives (e.g. power_save TRVs).
        self.async_update_listeners()

    @callback
    def _async_handle_bluetooth_event(
        self,
        service_info: BluetoothServiceInfoBleak,
        change: Any,
    ) -> None:
        """Handle a bluetooth event (advertisement received)."""
        # Only update the device reference when this advertisement arrived via
        # the preferred proxy (or when no preferred proxy is configured).
        # Guard also on service_info.device.details["source"]: HA may supply a
        # "merged/best" BLEDevice whose source differs from service_info.source
        # (the scanner that actually received the ad).  Updating _ble_device with
        # such a merged device silently corrupts our proxy reference.
        if not self._preferred_proxy or service_info.source == self._preferred_proxy:
            device = service_info.device
            device_source = device.details.get("source") if device else None
            if not self._preferred_proxy or device_source == self._preferred_proxy:
                self.ble_device = device
                self._client.set_ble_device(device, rssi=service_info.rssi)
                self._target_request.wake.set()

        # Parse BTHome advertisement data
        bthome = parse_bthome_advertisement(
            manufacturer_data=service_info.manufacturer_data,
            service_data=service_info.service_data,
            rssi=service_info.rssi,
        )

        if bthome:
            # Update state from advertisement
            old = self.state.bthome
            if bthome.packet_id is not None:
                old.packet_id = bthome.packet_id
            if bthome.battery is not None:
                old.battery = bthome.battery
            if bthome.target_temperature is not None:
                old.target_temperature = bthome.target_temperature
                self._record_confirmed_target(bthome.target_temperature)
            if bthome.current_temperature is not None:
                old.current_temperature = bthome.current_temperature
            if bthome.external_temperature is not None:
                old.external_temperature = bthome.external_temperature
            if bthome.rssi is not None:
                old.rssi = bthome.rssi
            if bthome.button_event is not None:
                old.button_event = bthome.button_event

            self.state.last_advertisement = time.time()

        super()._async_handle_bluetooth_event(service_info, change)

    def set_preferred_proxy(self, proxy_source: str | None) -> None:
        """Update the preferred BT proxy at runtime (called from options listener).

        Also resets the auth-failure backoff so that saving integration options
        serves as a "retry now" trigger after re-pairing — no restart required.
        """
        self._preferred_proxy = proxy_source
        if self._auth_failed_at:
            _LOGGER.debug(
                "Auth failure backoff cleared for %s (options saved)",
                self.device_name,
            )
            self._auth_failed_at = 0
        self._bond_failure_notified = False
        _LOGGER.debug(
            "Preferred proxy for %s set to: %s",
            self.device_name,
            proxy_source or "auto",
        )

    def _is_current_entry(self) -> bool:
        """A shielded BLE operation can finish after the entry was reloaded."""
        return self.hass.data.get(DOMAIN, {}).get(self.config_entry_id) is self

    def _notify_bond_failure(self) -> None:
        """Notify once until the TRV returns a valid status."""
        if self._bond_failure_notified or not self._is_current_entry():
            return
        pn_create(
            self.hass,
            (
                f"**{self.device_name}** could not establish a secure Bluetooth connection. "
                f"The integration waits {self._auth_retry_interval // 60} min before retrying.\n\n"
                "If this persists, put this TRV in BLE pairing mode and press "
                "**Reconnect Bluetooth** on its device page while bLE is flashing."
            ),
            title=f"Shelly BLU TRV: Bluetooth authentication failed ({self.device_name})",
            notification_id=self._bond_notification_id,
        )
        self._bond_failure_notified = True

    def _auth_paused(self) -> bool:
        """Check under the device lock so queued requests see the latest failure."""
        return self._auth_failed_at > 0 and (
            time.time() - self._auth_failed_at < self._auth_retry_interval
        )

    def _retry_transport_error(self, err: Exception) -> bool:
        """Retry transient errors and pause on persistent authentication failures."""
        if isinstance(err, RpcRejectedError):
            return False
        if not _is_auth_error(err):
            return _is_transient(err)
        if self._client.transient_pair_failure:
            _LOGGER.debug(
                "One-off encryption failure for %s (bond worked earlier this "
                "session) - retrying without backoff: %s",
                self.device_name,
                err,
            )
            return True
        # A bonded proxy can read status without calling pair() again.
        link_worked = self._client.link_secured_before or self.state.last_rpc_poll > 0
        first_startup_failure = not link_worked and not self._auth_failed_at
        self._auth_retry_interval = (
            SHORT_AUTH_RETRY_INTERVAL
            if link_worked or first_startup_failure
            else AUTH_RETRY_INTERVAL
        )
        _LOGGER.warning(
            "BLE authentication failed for %s, backing off for %ds: %s",
            self.device_name,
            self._auth_retry_interval,
            err,
        )
        self._auth_failed_at = time.time()
        if not first_startup_failure:
            self._notify_bond_failure()
        return False

    async def async_poll_status(self) -> None:
        """Manually trigger a full status poll and notify entities."""
        await self._async_update(None)
        self.async_update_listeners()

    async def async_reconnect(self) -> None:
        """Allow one explicit status read during the TRV's pairing window."""
        await _shielded(self._async_reconnect_impl())

    async def _async_reconnect_impl(self) -> None:
        """Keep the authentication pause in effect until status is confirmed."""
        async with self._device_lock:
            try:
                self._refresh_ble_device()
                async with _get_proxy_semaphore(self._resolve_proxy_source()):
                    try:
                        await self._client.connect()
                        status = await self._client.async_get_status()
                        self._apply_status(status)
                        self._auth_failed_at = 0
                    finally:
                        await self._client.disconnect()
            except Exception as err:
                self._retry_transport_error(err)
                raise HomeAssistantError(
                    f"Could not read {self.device_name} over Bluetooth. Check the proxy "
                    "and press Reconnect Bluetooth while bLE is flashing on the valve."
                ) from err
            self.async_update_listeners()

    async def _async_startup_probe_impl(self) -> None:
        """Attempt a single BLE connection immediately after setup.

        Gives the TRV a chance to complete bonding within its 30-second pairing
        window.  Uses self._client.connect() under _device_lock so that all proxy
        source guards (source-hint check, _refresh_ble_device) are applied — this
        prevents bleak-retry-connector from internally falling back to the wrong
        proxy (e.g. tempsensor-wz) when the raw establish_connection path was used.

        _probe_in_progress suppresses advertisement-triggered polls while the
        probe holds _device_lock, so there is no deadlock or race condition.

        Does NOT set _auth_failed_at on failure so a concurrent poll can still
        succeed (e.g. TRV bonds during the poll window instead of the probe).

        Pairing flow:
          1. Put TRV in pairing mode (30 s window).
          2. Save integration options → probe fires within ~2 s.
          3. Bonding completes; subsequent polls work normally.
        """
        self._probe_in_progress = True
        _LOGGER.debug("Startup probe: attempting connection to %s", self.device_name)
        try:
            # Acquire the per-proxy semaphore so simultaneous startup probes from
            # multiple TRVs on the same proxy don't overwhelm the ESP32 BLE stack.
            # _probe_in_progress suppresses advertisement-triggered polls while we
            # hold _device_lock, so there is no deadlock risk.
            proxy_source = self._resolve_proxy_source()
            semaphore = _get_proxy_semaphore(proxy_source)
            try:
                async with self._device_lock, semaphore:
                    # _refresh_ble_device() sets the source hint and updates
                    # the BLE device reference to the preferred proxy.  It
                    # raises ConnectionError if no valid device is available,
                    # which is caught below.  connect() then enforces the
                    # source-hint guard before calling establish_connection,
                    # preventing bleak-retry-connector from falling back to
                    # the wrong proxy (e.g. tempsensor-wz).
                    self._refresh_ble_device()
                    # Hard timeout on connect: bleak-retry-connector retries
                    # aggressively for fast failures (TERMINATE_PEER_USER)
                    # and can spend 80+ seconds on 9 internal attempts, blowing
                    # past the TRV's 30-second pairing window.  25 s gives one
                    # real connection attempt with GATT discovery headroom.
                    await asyncio.wait_for(self._client.connect(), timeout=25.0)
                    try:
                        # A GATT write is required to trigger BLE bonding.
                        # A bare connect+disconnect only does service
                        # discovery, which works without authentication and
                        # never triggers the pairing handshake.  The TRV's
                        # 30-second pairing window waits for a secured write.
                        # Sys.SetTime is the call Shelly documents for the
                        # pairing flow and also syncs the TRV clock as a
                        # useful side effect.
                        await asyncio.wait_for(
                            self._client.async_set_time(), timeout=10.0
                        )
                        self._auth_failed_at = 0
                        _LOGGER.debug(
                            "Startup probe RPC succeeded for %s — bonding confirmed",
                            self.device_name,
                        )
                    except Exception as rpc_err:
                        # A failed startup RPC does not prove a lost bond.
                        # Let the normal status poll try again.
                        _LOGGER.debug(
                            "Startup probe RPC failed for %s: %s",
                            self.device_name,
                            rpc_err,
                        )
                    finally:
                        await self._client.disconnect()
            except ConnectionError as err:
                _LOGGER.debug("Startup probe skipped for %s: %s", self.device_name, err)
            except Exception as err:
                _LOGGER.debug("Startup probe failed for %s: %s", self.device_name, err)
        finally:
            self._probe_in_progress = False

    def _resolve_proxy_source(self) -> str | None:
        """Return the BT proxy source string used for semaphore selection.

        Uses the preferred proxy when configured.  Falls back to whichever
        scanner currently sees the device so that TRVs without a preferred
        proxy can still benefit from per-proxy parallelism.
        """
        if self._preferred_proxy:
            return self._preferred_proxy
        for sd in async_scanner_devices_by_address(
            self.hass, self._client.address, connectable=True
        ):
            return sd.scanner.source
        return None

    def _refresh_ble_device(self) -> None:
        """Fetch a fresh BLE device reference from HA's bluetooth stack and
        update the BLE client's proxy source hint for log messages.

        If a preferred proxy is configured, use it exclusively — never fall
        back to a different proxy.  TRVs are BLE-bonded to a specific proxy
        hardware; connecting through any other proxy will fail authentication.
        If the preferred proxy has not seen a recent advertisement, keep the
        existing device reference so the next connection attempt still targets
        the correct proxy rather than silently switching to the wrong one.
        """
        # Always keep the proxy source hint in sync so BLE log messages show
        # which proxy is being used for this attempt.
        self._client.set_source_hint(self._resolve_proxy_source())

        if self._preferred_proxy:
            for sd in async_scanner_devices_by_address(
                self.hass, self._client.address, connectable=True
            ):
                if sd.scanner.source != self._preferred_proxy:
                    continue
                # Also verify the BLEDevice itself points at the right proxy.
                # HA may supply a merged/cached BLEDevice whose details["source"]
                # differs from the scanner source — using it would route through
                # the wrong proxy and fail auth.
                device_source = sd.ble_device.details.get("source") if sd.ble_device else None
                if device_source != self._preferred_proxy:
                    _LOGGER.debug(
                        "Skipping sd from %s: ble_device.details['source']=%s (merged/stale)",
                        sd.scanner.source,
                        device_source,
                    )
                    continue
                self.ble_device = sd.ble_device
                self._client.set_ble_device(sd.ble_device)
                return
            # Preferred proxy has no recent advertisement for this device.
            # Only attempt a connection if the current device reference already
            # points at the correct proxy; raise ConnectionError otherwise.
            # A merged device (source=None) from async_ble_device_from_address
            # lacks the ESPHome routing details needed to reach the correct proxy,
            # so treating it the same as a wrong-proxy device is the safest option.
            current_source = self._client.ble_device_source
            if current_source is None or current_source != self._preferred_proxy:
                raise ConnectionError(
                    f"Preferred proxy {self._preferred_proxy} has no recent "
                    f"advertisement for {self.device_name} and current device "
                    f"reference is from {current_source} — skipping attempt to "
                    f"avoid wrong-proxy connection"
                )
            else:
                _LOGGER.debug(
                    "Preferred proxy %s has no recent advertisement for %s "
                    "— keeping existing device reference",
                    self._preferred_proxy,
                    self.device_name,
                )
            return

        fresh = async_ble_device_from_address(
            self.hass, self._client.address, connectable=True
        )
        if fresh:
            self.ble_device = fresh
            self._client.set_ble_device(fresh)

    def _record_confirmed_target(self, target_c: float) -> None:
        """Remember a target value reported by the TRV itself."""
        self._confirmed_target = target_c
        self._confirmed_target_at = time.time()

    async def _read_target(self) -> float | None:
        status = await self._client.async_get_status()
        self._apply_status(status)
        self.async_update_listeners()
        return status.target_C

    async def _async_set_target_verified_impl(
        self, target_c: float, verify_delay: float, request: _TargetRequest
    ) -> bool:
        """Bound the entire transaction, including queueing and connecting."""
        # On expiry, stop BLE work but let its finally block finish disconnecting
        # under both locks without making the caller wait for proxy teardown.
        worker = _start_task(self._set_target_with_retries(target_c, verify_delay, request))
        done, _ = await asyncio.wait({worker}, timeout=TARGET_TIMEOUT)
        if done:
            return worker.result()
        # A backend may finish connecting despite cancellation. Invalidate this
        # request before cancelling, without touching a newer caller's event.
        if request is self._target_request:
            self._target_request = _TargetRequest()
        # disconnect() has its own timeout. Leave both locks with the worker
        # until teardown finishes, even if the BLE deadline expires first.
        if request.verified:
            return True
        worker.cancel()
        _LOGGER.warning("Target verification timed out for %s", self.device_name)
        return False

    async def _set_target_with_retries(
        self, target_c: float, verify_delay: float, request: _TargetRequest
    ) -> bool:
        uncertain = False
        for attempt in range(TARGET_ATTEMPTS):
            if request is not self._target_request:
                return False
            try:
                async with self._device_lock:
                    if request is not self._target_request:
                        return False
                    if (
                        not uncertain
                        and self._confirmed_target is not None
                        and abs(self._confirmed_target - target_c) < 0.1
                        and time.time() - self._confirmed_target_at < TARGET_CONFIRM_MAX_AGE
                    ):
                        return True
                    if self._auth_paused():
                        return False
                    self._refresh_ble_device()
                    async with _get_proxy_semaphore(self._resolve_proxy_source()):
                        if request is not self._target_request:
                            return False
                        try:
                            await self._client.connect()
                            if request is not self._target_request:
                                return False
                            if uncertain:
                                # A missing reply does not imply a failed write.
                                actual = await self._read_target()
                                if actual is None:
                                    return False
                                if abs(actual - target_c) < 0.1:
                                    request.verified = True
                                    return True
                                if request is not self._target_request:
                                    return False
                            self._confirmed_target = None
                            uncertain = True
                            await self._client.async_rpc_call(
                                "TRV.SetTarget", {"id": 0, "target_C": target_c}
                            )
                            await asyncio.sleep(verify_delay)
                            actual = await self._read_target()
                            uncertain = actual is None
                            if actual is not None and abs(actual - target_c) < 0.1:
                                request.verified = True
                                return True
                        finally:
                            # A report during the write may predate its application.
                            if uncertain:
                                self._confirmed_target = None
                            await self._client.disconnect()
            except Exception as err:
                _LOGGER.warning(
                    "SetTarget attempt %d for %s failed: %r", attempt + 1, self.device_name, err
                )
                if not self._retry_transport_error(err):
                    return False

            if attempt + 1 < TARGET_ATTEMPTS and request is self._target_request:
                request.wake.clear()
                await _wait_for_retry(request.wake)
        return False

    async def async_set_external_temperature(self, temp_c: float) -> bool:
        """Push external temperature to the TRV, with debouncing and keepalive.

        The TRV is often in a low-power sleep state between advertisements
        and rejects connections when bombarded with repeated requests.
        Automations that feed an external sensor can fire every 30-60 s, so
        we gate BLE calls to at most once per EXT_TEMP_MIN_INTERVAL seconds
        and only when the value has shifted by more than EXT_TEMP_MIN_DELTA.

        Additionally, even if the value is stable we force a resend every
        EXT_TEMP_KEEPALIVE seconds to refresh the TRV's internal expiry
        timer and prevent it from entering ext_temp_missing state.
        """
        now = time.time()
        time_since_last = now - self._last_ext_temp_time
        keepalive_due = time_since_last >= EXT_TEMP_KEEPALIVE

        if not keepalive_due and (
            self._last_ext_temp_sent is not None
            and abs(self._last_ext_temp_sent - temp_c) < EXT_TEMP_MIN_DELTA
        ):
            _LOGGER.debug(
                "External temp %.1f°C unchanged (last: %.1f°C, delta < %.1f°C), skipping BLE for %s",
                temp_c,
                self._last_ext_temp_sent,
                EXT_TEMP_MIN_DELTA,
                self.device_name,
            )
            return False

        if time_since_last < EXT_TEMP_MIN_INTERVAL:
            _LOGGER.debug(
                "External temp update too recent (%.0fs ago, min %ds), skipping BLE for %s",
                time_since_last,
                EXT_TEMP_MIN_INTERVAL,
                self.device_name,
            )
            return False

        if keepalive_due and self._last_ext_temp_sent is not None:
            _LOGGER.debug(
                "External temp keepalive for %s: resending %.1f°C after %.0fs",
                self.device_name,
                temp_c,
                time_since_last,
            )

        # Pre-update tracking so rapid back-to-back invocations are gated
        # even if the first call is still in-flight.  If the call ultimately
        # fails we revert _last_ext_temp_sent to the previously confirmed
        # value so future calls compare against what the TRV actually has,
        # not a value that was never delivered.
        prev_sent = self._last_ext_temp_sent
        self._last_ext_temp_sent = temp_c
        self._last_ext_temp_time = now

        result = await self.async_rpc_command(
            "TRV.SetExternalTemperature", {"id": 0, "t_C": temp_c}
        )

        if result is COMMAND_FAILED:
            _LOGGER.warning(
                "Failed to deliver external temp %.1f°C to %s — "
                "reverting debounce state so next call will retry",
                temp_c,
                self.device_name,
            )
            self._last_ext_temp_sent = prev_sent
            self._last_ext_temp_time = 0  # don't rate-limit the retry
            raise HomeAssistantError("TRV.SetExternalTemperature failed")
        return True

    async def _async_rpc_command_impl(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        superseded: asyncio.Event | None = None,
    ) -> Any:
        """Execute an RPC command with retries (connect, send, disconnect).

        Uses a per-proxy semaphore (PROXY_SLOTS slots) to limit concurrent
        BLE connections through the same BT proxy while allowing TRVs on
        different proxies to proceed in parallel.
        Connection failures are logged but not raised for non-critical
        commands to avoid crashing the websocket API.
        """
        # A newer mode or flag command can run during the retry delay. Do not
        # replay an older setting. External temperature updates are rate-limited.
        replay_safe = method in {
            "Trv.GetConfig", "Shelly.GetDeviceInfo", "TRV.GetStatus", schedule.LIST,
            "TRV.SetExternalTemperature",
        }
        for attempt in range(1, MAX_RETRIES + 1):
            dispatched = False
            try:
                async with self._device_lock:
                    if self._auth_paused():
                        _LOGGER.warning(
                            "Cannot execute RPC %s for %s: "
                            "auth failure %.0f min ago, retrying after %d min "
                            "(press Reconnect Bluetooth while bLE is flashing to retry now)",
                            method,
                            self.device_name,
                            (time.time() - self._auth_failed_at) / 60,
                            self._auth_retry_interval // 60,
                        )
                        return COMMAND_FAILED

                    if superseded and superseded.is_set():
                        return COMMAND_FAILED
                    self._refresh_ble_device()
                    proxy_sem = _get_proxy_semaphore(self._resolve_proxy_source())
                    try:
                        await asyncio.wait_for(proxy_sem.acquire(), timeout=CMD_LOCK_TIMEOUT)
                    except TimeoutError:
                        _LOGGER.warning("BLE proxy busy for %s", self.device_name)
                        return COMMAND_FAILED
                    try:
                        if superseded and superseded.is_set():
                            return COMMAND_FAILED
                        await self._client.connect()
                        if superseded and superseded.is_set():
                            return COMMAND_FAILED
                        dispatched = True
                        result = await self._client.async_rpc_call(method, params)
                        if self.state.status.schedule_rev is not None:
                            if method == schedule.LIST:
                                self._cache_schedule(result)
                                self.async_update_listeners()
                            elif method in schedule.WRITES:
                                await self._read_schedule()
                                self.async_update_listeners()
                        return result
                    finally:
                        try:
                            await self._client.disconnect()
                        finally:
                            proxy_sem.release()
            except Exception as err:
                _LOGGER.warning(
                    "RPC %s attempt %d for %s failed: %r", method, attempt, self.device_name, err
                )
                transient = self._retry_transport_error(err)
                if dispatched and method in schedule.WRITES and not isinstance(err, RpcRejectedError):
                    self.schedule_rules = None
                    self._retry_schedule = transient and self.state.status.schedule_rev is not None
                    self.async_update_listeners()
                if not transient or (dispatched and not replay_safe):
                    return COMMAND_FAILED
            if attempt < MAX_RETRIES:
                await _wait_for_retry(superseded)
                if superseded and superseded.is_set():
                    return COMMAND_FAILED
        return COMMAND_FAILED
