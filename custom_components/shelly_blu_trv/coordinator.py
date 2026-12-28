"""Data update coordinator for Shelly BLU TRV."""

from __future__ import annotations

import asyncio
import errno
import logging
import math
import time
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import timedelta
from time import monotonic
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
from homeassistant.components import bluetooth
from homeassistant.components.bluetooth import (
    BluetoothServiceInfoBleak,
    async_ble_device_from_address,
    async_scanner_devices_by_address,
)
from homeassistant.components.bluetooth.active_update_coordinator import (
    ActiveBluetoothDataUpdateCoordinator,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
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

# Earlier Home Assistant versions cannot link issues to config entries.
SUPPORTS_ENTRY_ISSUES = hasattr(ir.IssueRegistry, "async_clear_config_entry")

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
EARLY_POLL_RETRY = True  # False retains passive measurements with the fixed delay.
DEVICE_STARTUP_TIMEOUT = 300

# How long to wait for a per-proxy slot for user-initiated commands.
# Polls wait indefinitely (see below) because skipping a poll resets the base
# class timer and delays the next attempt by a full POLL_INTERVAL.  Commands
# fail after CMD_LOCK_TIMEOUT to avoid hanging the HA UI indefinitely.
CMD_LOCK_TIMEOUT = 120.0   # seconds: fail user command if BLE is busy

# Pause after a security failure. A peer disconnect alone is not evidence of one.
AUTH_RETRY_INTERVAL = 1800  # 30 minutes

# Allow an earlier retry on the first failure after setup or a working link.
SHORT_AUTH_RETRY_INTERVAL = 300  # 5 minutes

# One connection per proxy. Two simultaneous connections through one ESP32
# caused 20 s timeouts and cascading retries. Separate proxies are independent.
# Minimum gap between releasing a proxy slot and the next connection through
# that proxy.  Back-to-back connections (e.g. automations firing setTarget +
# ext temp for every TRV at :00) left the ESP32 still tearing down the previous
# link ("OPEN_EVT in unexpected state", "Timeout waiting for teardown"); an
# encryption interrupted that way preceded every permanent bond loss.
PROXY_COOLDOWN = 3.0  # seconds


def pairing_issue_id(entry_id: str) -> str:
    """Identify a valve's repair across reloads."""
    return f"pairing_failed_{entry_id}"


class _Attempt:
    """One anonymous timing record. Stages are sequential, including cleanup."""

    def __init__(self, operation: str, attempt: int) -> None:
        self.started = self.since = monotonic()
        self.stage = "prepare"
        self.source: str | None = None  # Routing only, never included in diagnostics.
        self.used_slot = False
        self.deadline_at: float | None = None
        self.ms: dict[str, int] = {}
        self.data: dict[str, Any] = {
            "operation": operation, "attempt": attempt, "ms": self.ms,
        }

    def start(self, stage: str) -> None:
        now = monotonic()
        self.ms[self.stage] = self.ms.get(self.stage, 0) + round((now - self.since) * 1000)
        self.stage = stage
        self.since = now

    @contextmanager
    def disconnecting(self) -> Iterator[None]:
        """Charge internal teardown to disconnect, retaining the failing RPC stage."""
        previous = self.stage
        self.start("disconnect")
        try:
            yield
        except BaseException as err:
            self.failed(err)
            raise
        finally:
            self.start(previous)

    def failed(self, err: BaseException) -> None:
        # Keep the original failure even if the following disconnect also fails.
        if "failed_stage" in self.data:
            return
        self.data["failed_stage"] = self.stage
        self.data["error"] = type(err).__name__
        if isinstance(err, asyncio.CancelledError):
            result = "cancelled"
        elif isinstance(err, RpcRejectedError):
            result = "rejected"
        elif isinstance(err, Exception) and _is_auth_error(err):
            result = "authentication"
        elif self.data.get("write_attempted") and self.stage in ("response", "verify"):
            result = "write_unconfirmed"
        else:
            result = "failed"
        self.data["result"] = result


class _ProxyQueue:
    """A single proxy slot. A target can pass polls once, then FIFO wins."""

    def __init__(self) -> None:
        self._changed = asyncio.Condition()
        self._waiting: deque[_Attempt] = deque()
        self._busy = False
        self._oldest_next = False
        self._released_at = 0.0

    def locked(self) -> bool:
        return self._busy

    def _next(self) -> _Attempt:
        oldest = self._waiting[0]
        if not self._oldest_next:
            for job in self._waiting:
                if job.data["operation"] == "target":
                    return job
                if job.data["operation"] != "poll":
                    break  # Never pass another write, startup probe or reconnect.
        return oldest

    @asynccontextmanager
    async def slot(self, job: _Attempt, obsolete: Callable[[], bool]) -> AsyncIterator[bool]:
        """Return to the caller for re-evaluation if a queued job becomes obsolete."""
        job.start("proxy_wait")
        async with self._changed:
            self._waiting.append(job)
            try:
                await self._changed.wait_for(
                    lambda: (not self._busy and self._next() is job) or obsolete()
                )
                acquired = not obsolete()
                bypassed = self._waiting[0] is not job
            finally:
                self._waiting.remove(job)
                self._changed.notify_all()
            if acquired:
                self._busy = True
        if not acquired:
            yield False
            return
        try:
            job.start("cooldown")
            wait = self._released_at + PROXY_COOLDOWN - monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            yield True
        finally:
            async with self._changed:
                # A cancelled or superseded waiter never spent a turn on the radio.
                if job.used_slot:
                    self._oldest_next = bypassed
                    self._released_at = monotonic()
                self._busy = False
                self._changed.notify_all()


_proxy_queues: dict[str, _ProxyQueue] = {}
_fallback_queue = _ProxyQueue()  # conservative when proxy is unknown


@dataclass(eq=False)
class _PollRetry:
    """Listen only after an opening failure, even while the old link is closing."""

    source: str | None = None
    after: float = 0
    deadline: float = 0
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    packets: int = 0
    missing_raw: int = 0
    callbacks: int = 0
    changed_ms: int | None = None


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


async def _wait_for_retry(job: _Attempt, wake: asyncio.Event | None) -> None:
    """Wait outside both locks. Keep this interval separate from the attempt."""
    before = monotonic()
    reason = "cancelled"
    try:
        if wake is None:
            await asyncio.sleep(RETRY_DELAY)
        else:
            async with asyncio.timeout(RETRY_DELAY):
                await wake.wait()
        reason = "signal" if wake is not None else "timer"
    except TimeoutError:
        reason = "timer"
    finally:
        job.data["retry"] = {
            "wait_ms": round((monotonic() - before) * 1000),
            "reason": reason,
        }
        _LOGGER.debug("BLE command retry %s", job.data["retry"])


def _get_proxy_queue(proxy_source: str | None) -> _ProxyQueue:
    """Return the queue for *proxy_source*, creating it on first use."""
    if proxy_source is None:
        return _fallback_queue
    if proxy_source not in _proxy_queues:
        _proxy_queues[proxy_source] = _ProxyQueue()
    return _proxy_queues[proxy_source]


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
    attempt: _Attempt | None = None
    unanswered_read_after: float | None = None


type ShellyBluTrvConfigEntry = ConfigEntry[ShellyBluTrvCoordinator]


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
        *,
        config_entry: ShellyBluTrvConfigEntry,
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
        self.config_entry = config_entry
        self.base_unique_id = address.replace(":", "").lower()

        self.state = ShellyBluTrvState()
        # HA tracks advertisement presence separately and treats a handled poll
        # failure as a successful callback. Only a status reply ends an outage.
        self.status_available = True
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
        self._probe_in_progress: bool = True  # True until startup probe completes,
        # blocking polls from firing before the probe has had a chance to run.
        # Set back to False in async_startup_probe() finally block.
        self._poll_timer_unsub: callback | None = None  # cancels the fallback timer
        self._last_packet: dict[str, tuple[float, bytes]] = {}
        self._poll_retries: set[_PollRetry] = set()
        self._stopped = False
        self._target_request = _TargetRequest()
        self._pending_settings: dict[str, asyncio.Event] = {}
        # (target, task) of the SetTarget currently in flight, for coalescing
        self._set_target_inflight: tuple[float, asyncio.Task[bool]] | None = None

    @contextmanager
    def _attempt(self, operation: str, number: int = 1) -> Iterator[_Attempt]:
        job = _Attempt(operation, number)
        try:
            yield job
        except BaseException as err:
            job.failed(err)
            raise
        finally:
            job.data.setdefault("result", "ok")
            job.start("done")
            job.data["total_ms"] = round((job.since - job.started) * 1000)
            if job.deadline_at is not None:
                # This time is already part of total_ms and the corresponding stages.
                job.data["after_deadline_ms"] = round((job.since - job.deadline_at) * 1000)
            self._client.ble_attempts.append(job.data)
            _LOGGER.debug("BLE attempt %s", job.data)

    @asynccontextmanager
    async def _slot(
        self, job: _Attempt, retry: _PollRetry | None = None, *,
        skip_if: Callable[[], bool] | None = None,
    ) -> AsyncIterator[bool]:
        """Yield under the device lock, with a proxy slot only if still needed."""

        def obsolete() -> bool:
            # A different operation may have confirmed this target while both
            # were queued. Recheck under the device lock before reporting success.
            # A busy valve alone must not send an older write to the back.
            return self._resolve_proxy_source() != job.source or (
                skip_if is not None and not self._device_lock.locked() and skip_if()
            )

        while True:
            job.start("device_wait")
            async with self._device_lock:
                if skip_if is not None and skip_if():
                    yield False
                    return
                job.source = self._resolve_proxy_source()
            if retry and retry.wake.is_set() and job.source != retry.source and not self._stopped:
                # The route changed after a packet woke this poll, while queued.
                # The new proxy cannot use the old proxy's early wakeup.
                job.start("retry_wait")
                retry.wake.clear()
                self._poll_retries.add(retry)
                try:
                    async with asyncio.timeout(retry.deadline - monotonic()):
                        await retry.wake.wait()
                except TimeoutError:
                    pass
                continue
            async with _get_proxy_queue(job.source).slot(job, obsolete) as acquired:
                # The route and device can also change during the cooldown.
                if not acquired or self._device_lock.locked():
                    continue
                async with self._device_lock:
                    if self._resolve_proxy_source() != job.source:
                        continue
                    job.start("prepare")
                    yield skip_if is None or not skip_if()
                    return

    @asynccontextmanager
    async def _connection(
        self, job: _Attempt, retry: _PollRetry | None = None
    ) -> AsyncIterator[None]:
        source = job.source
        self._refresh_ble_device(source)
        job.used_slot = True
        job.start("connect")
        self._client.disconnect_timer = job.disconnecting
        try:
            try:
                if job.data["operation"] == "startup":
                    await asyncio.wait_for(self._client.connect(), timeout=25.0)
                else:
                    await self._client.connect()
            except Exception as err:
                if (
                    retry is not None and source and self._client.open_failed
                    and _is_transient(err) and not _is_auth_error(err)
                ):
                    retry.source = source
                    retry.after = monotonic()
                    self._poll_retries.add(retry)
                raise
            job.start("response")
            yield
        except BaseException as err:
            job.failed(err)
            raise
        finally:
            self._client.disconnect_timer = nullcontext
            job.start("disconnect")
            await self._client.disconnect()
            if self._client.disconnect_error:
                job.data["disconnect_error"] = self._client.disconnect_error
            job.start("finish")

    @callback
    def _async_raw_advertisement(self, info: BluetoothServiceInfoBleak) -> None:
        """Observe individual frames. Merged HA fields and RSSI are not payloads."""
        source = info.source
        if (
            info.address != self.address or not source
            or (self._preferred_proxy and source != self._preferred_proxy)
            or not info.device or not isinstance(info.device.details, dict)
            or info.device.details.get("source") != source
        ):
            return
        previous = self._last_packet.get(source)
        if previous is not None and info.time <= previous[0]:
            return
        raw = getattr(info, "raw", None)
        if raw:
            self._last_packet[source] = (info.time, bytes(raw))
        for retry in self._poll_retries:
            if source != retry.source or info.time <= retry.after:
                continue
            retry.packets += 1
            if not raw:
                retry.missing_raw += 1
            elif previous is not None and previous[1] != raw and retry.changed_ms is None:
                retry.changed_ms = round((info.time - retry.after) * 1000)
                if EARLY_POLL_RETRY:
                    retry.wake.set()

    @property
    def client(self) -> ShellyBluTrvBleClient:
        """Return the BLE client."""
        return self._client

    @callback
    def async_start(self) -> callback:
        """Start the coordinator and register the fallback poll timer."""
        cancel_super = super().async_start()
        register = getattr(bluetooth, "async_register_advertisement_callback", None)
        cancel_raw = (
            register(self.hass, self._async_raw_advertisement, self.address)
            if register else None
        )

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
            if self._stopped:
                return
            self._stopped = True
            if cancel_raw:
                cancel_raw()
            self._last_packet.clear()
            for retry in self._poll_retries:
                retry.wake.set()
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
                    translation_domain=DOMAIN,
                    translation_key="authentication_failed",
                    translation_placeholders={
                        "name": self.device_name,
                        "minutes": str(math.ceil(remaining / 60)),
                    },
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
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_failed",
                translation_placeholders={"method": method},
            )

    @callback
    def _status_failed(self, reason: str) -> None:
        """Publish the loss once until a successful status read."""
        if self.status_available and not self._stopped:
            self.status_available = False
            _LOGGER.info("Status unavailable for %s: %s", self.device_name, reason)
            self.async_update_listeners()

    @callback
    def _apply_status(self, status: ShellyBluTrvStatus) -> None:
        """Apply the reply before any await can deliver a newer advertisement."""
        old = self.state.status
        # A status value supersedes earlier broadcasts. Keep the sources
        # separate so a failed poll can still expose newer broadcasts.
        old.pos = status.pos
        old.current_C = status.current_C
        old.target_C = status.target_C
        if status.current_C is not None:
            self.state.bthome.current_temperature = None
        if status.target_C is not None:
            self.state.bthome.target_temperature = None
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
            ir.async_delete_issue(
                self.hass, DOMAIN, pairing_issue_id(self.config_entry.entry_id)
            )
        self.state.last_rpc_poll = time.time()
        if not self.status_available and not self._stopped:
            self.status_available = True
            _LOGGER.info("Status recovered for %s", self.device_name)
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

    async def _wait_for_poll_retry(self, job: _Attempt, retry: _PollRetry) -> None:
        """A changed frame may shorten one delay, only on the failed route."""
        before = monotonic()
        retry.deadline = before + RETRY_DELAY
        reason = "cancelled"
        try:
            async with asyncio.timeout(RETRY_DELAY):
                await retry.wake.wait()
                if not self._stopped and self._resolve_proxy_source() != retry.source:
                    # Keep the original deadline when the selected route changed.
                    retry.wake.clear()
                    await retry.wake.wait()
                reason = "unload" if self._stopped else "advertisement"
        except TimeoutError:
            reason = "timer"
        finally:
            job.data["retry"] = {
                "wait_ms": round((monotonic() - before) * 1000),
                "changed_ms": retry.changed_ms,
                "packets": retry.packets,
                "missing_raw": retry.missing_raw,
                "callbacks": retry.callbacks,
                "reason": reason,
            }
            _LOGGER.debug("BLE poll retry %s", job.data["retry"])

    async def _async_update_impl(
        self,
        service_info: BluetoothServiceInfoBleak | None,
    ) -> bool:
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
        retry = _PollRetry()
        failed_read: tuple[float, str] | None = None

        def skip_poll() -> bool:
            if not self._stopped and not self._auth_paused():
                return False
            # Another command can pause authentication during the retry delay.
            if failed_read is not None and self.state.last_rpc_poll == failed_read[0]:
                self._status_failed(failed_read[1])
            return True

        for attempt in range(1, MAX_RETRIES + 1):
            if skip_poll():
                return False
            try:
                with self._attempt("poll", attempt) as job:
                    async with self._slot(job, retry):
                        if skip_poll():
                            job.data["result"] = "skipped"
                            return False
                        async with self._connection(
                            job, retry if attempt < MAX_RETRIES else None
                        ):
                            status = await self._client.async_get_status()
                            job.start("supplementary")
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
                break
            except Exception as err:
                if not self._retry_transport_error(err) or attempt == MAX_RETRIES:
                    self._status_failed(repr(err))
                    return False
                failed_read = (self.state.last_rpc_poll, repr(err))
                if not self._stopped:
                    self._poll_retries.add(retry)
                    await self._wait_for_poll_retry(job, retry)
            finally:
                self._poll_retries.discard(retry)

        if self._stopped:
            return True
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
                if not self._is_current_entry():
                    return True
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
                    if hasattr(dr, "async_get_device_by_connection"):
                        dev = dr.async_get_device_by_connection(
                            connection, self.config_entry.entry_id
                        )
                    else:
                        # Older HA versions lack the per-entry lookup.
                        dev = dr.async_get_device(connections={connection})
                    if dev:
                        dr.async_update_device(dev.id, sw_version=fw)

        # Notify entities after every successful poll so that sensors update
        # even when no BTHome advertisement arrives (e.g. power_save TRVs).
        self.async_update_listeners()
        return True

    @callback
    def _async_handle_unavailable(self, service_info: BluetoothServiceInfoBleak) -> None:
        """Report loss of the broadcasts independently of active reads."""
        if self.available:
            _LOGGER.info("Bluetooth unavailable for %s", self.device_name)
        super()._async_handle_unavailable(service_info)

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
                for retry in self._poll_retries:
                    if retry.source == service_info.source and service_info.time > retry.after:
                        retry.callbacks += 1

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

        if not self.available and self._last_unavailable_time:
            _LOGGER.info("Bluetooth recovered for %s", self.device_name)
        super()._async_handle_bluetooth_event(service_info, change)

    def _is_current_entry(self) -> bool:
        """HA stops the coordinator before clearing or replacing runtime_data."""
        return (
            not self._stopped
            and getattr(self.config_entry, "runtime_data", None) is self
        )

    def _notify_bond_failure(self, *, update_only: bool = False) -> None:
        """Update one repair until the valve returns a valid status."""
        if not self._is_current_entry():
            return
        entry_id = self.config_entry.entry_id
        issue_id = pairing_issue_id(entry_id)
        if update_only:
            # A repair can survive a reload even though the retry delay resets.
            issue = ir.async_get(self.hass).async_get_issue(DOMAIN, issue_id)
            if issue is None or not issue.active:
                return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="pairing_failed",
            translation_placeholders={
                "name": self.device_name,
                "address": self.address,
                "minutes": str(self._auth_retry_interval // 60),
            },
            **({"config_entry_id": entry_id} if SUPPORTS_ENTRY_ISSUES else {}),
        )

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
        _LOGGER.debug(
            "BLE authentication failed for %s, backing off for %ds: %s",
            self.device_name,
            self._auth_retry_interval,
            err,
        )
        self._auth_failed_at = time.time()
        self._notify_bond_failure(update_only=first_startup_failure)
        return False

    async def async_poll_status(self) -> None:
        """Surface failed or paused reads to the user who requested them."""
        if not await _shielded(self._async_update_impl(None)):
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="refresh_failed",
                translation_placeholders={"name": self.device_name},
            )

    async def async_reconnect(self) -> None:
        """Allow one explicit status read during the TRV's pairing window."""
        await _shielded(self._async_reconnect_impl())

    async def _async_reconnect_impl(self) -> None:
        """Keep the authentication pause in effect until status is confirmed."""
        try:
            with self._attempt("reconnect") as job:
                async with self._slot(job):
                    if self._stopped:
                        job.data["result"] = "skipped"
                        return
                    async with self._connection(job):
                        status = await self._client.async_get_status()
                        self._apply_status(status)
                        self._auth_failed_at = 0
        except Exception as err:
            self._retry_transport_error(err)
            self._status_failed(repr(err))
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="reconnect_failed",
                translation_placeholders={"name": self.device_name},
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

        To retry pairing without reloading the entry, put the TRV in pairing
        mode and press Reconnect Bluetooth.
        """
        self._probe_in_progress = True
        _LOGGER.debug("Startup probe: attempting connection to %s", self.device_name)
        try:
            with self._attempt("startup") as job:
                async with self._slot(job):
                    if self._stopped:
                        job.data["result"] = "skipped"
                        return
                    async with self._connection(job):
                        # A real GATT write is necessary to trigger bonding.
                        await asyncio.wait_for(self._client.async_set_time(), timeout=10.0)
                        self._auth_failed_at = 0
        except Exception as err:
            # One failed probe does not establish that a bond was lost.
            _LOGGER.debug("Startup probe failed for %s: %s", self.device_name, err)
        finally:
            self._probe_in_progress = False

    def _resolve_proxy_source(self) -> str | None:
        """Return the BT proxy source string used for queue selection.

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

    def _refresh_ble_device(self, source: str | None) -> None:
        """Use the device from the scanner whose queue we actually acquired."""
        self._client.set_source_hint(source)
        if source is None:
            fresh = async_ble_device_from_address(
                self.hass, self._client.address, connectable=True
            )
            if fresh:
                self.ble_device = fresh
                self._client.set_ble_device(fresh)
            return

        # In Auto mode HA's combined history may still point to the old route.
        # Apply the same source check to both automatic and pinned routes.
        for sd in async_scanner_devices_by_address(
            self.hass, self._client.address, connectable=True
        ):
            if sd.scanner.source != source:
                continue
            device = sd.ble_device
            if device and device.details.get("source") == source:
                self.ble_device = device
                self._client.set_ble_device(device)
                return
        # A previous reference on the same proxy is still usable during a scan gap.
        if self._client.ble_device_source != source:
            raise ConnectionError(
                f"No matching device for {self.device_name} on proxy {source}"
            )

    def _record_confirmed_target(self, target_c: float) -> None:
        """Remember a target value reported by the TRV itself."""
        self._confirmed_target = target_c
        self._confirmed_target_at = time.time()

    def _target_is_current(self, target_c: float) -> bool:
        return (
            self._confirmed_target is not None
            and abs(self._confirmed_target - target_c) < 0.1
            and time.time() - self._confirmed_target_at < TARGET_CONFIRM_MAX_AGE
        )

    async def _read_target(self, request: _TargetRequest) -> float | None:
        request.unanswered_read_after = self.state.last_rpc_poll
        status = await self._client.async_get_status()
        request.unanswered_read_after = None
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
        # A newer request can replace this write without getting a reply.
        # Only a successful status read supersedes an unanswered read.
        if request.unanswered_read_after == self.state.last_rpc_poll:
            self._status_failed("target verification failed")
        if done:
            return worker.result()
        # A backend may finish connecting despite cancellation. Invalidate this
        # request before cancelling, without touching a newer caller's event.
        if request is self._target_request:
            self._target_request = _TargetRequest()
        # disconnect() has its own timeout. Leave both locks with the worker
        # until teardown finishes, even if the BLE deadline expires first.
        if request.attempt is not None:
            stage = request.attempt.stage
            request.attempt.deadline_at = monotonic()
            request.attempt.data["deadline_stage"] = "retry_wait" if stage == "done" else stage
            request.attempt.data["verified_at_deadline"] = request.verified
        if request.verified:
            return True
        worker.cancel()
        _LOGGER.warning("Target verification timed out for %s", self.device_name)
        return False

    async def _set_target_with_retries(
        self, target_c: float, verify_delay: float, request: _TargetRequest
    ) -> bool:
        uncertain = False

        def confirmed() -> bool:
            # A lost write reply requires a fresh read even if the cache matches.
            return not uncertain and self._target_is_current(target_c)

        def skip_target() -> bool:
            return request is not self._target_request or confirmed() or self._auth_paused()

        for attempt in range(TARGET_ATTEMPTS):
            if self._stopped or request is not self._target_request:
                return False
            try:
                with self._attempt("target", attempt + 1) as job:
                    request.attempt = job
                    async with self._slot(job, skip_if=skip_target) as needed:
                        if not needed:
                            ok = request is self._target_request and confirmed()
                            job.data["result"] = "already_confirmed" if ok else "skipped"
                            return ok
                        async with self._connection(job):
                            try:
                                if request is not self._target_request:
                                    job.data["result"] = "superseded"
                                    return False
                                if uncertain:
                                    job.start("read_before_retry")
                                    actual = await self._read_target(request)
                                    if actual is None:
                                        job.data["result"] = "unknown"
                                        return False
                                    if abs(actual - target_c) < 0.1:
                                        request.verified = True
                                        return True
                                    if request is not self._target_request:
                                        job.data["result"] = "superseded"
                                        return False
                                    job.start("response")
                                self._confirmed_target = None
                                uncertain = True
                                job.data["write_attempted"] = True
                                await self._client.async_rpc_call(
                                    "TRV.SetTarget", {"id": 0, "target_C": target_c}
                                )
                                job.start("verify_delay")
                                await asyncio.sleep(verify_delay)
                                job.start("verify")
                                actual = await self._read_target(request)
                                uncertain = actual is None
                                if actual is not None and abs(actual - target_c) < 0.1:
                                    request.verified = True
                                    return True
                                job.data["result"] = "unknown" if uncertain else "mismatch"
                            finally:
                                # Reports during a write may predate its application.
                                if uncertain:
                                    self._confirmed_target = None
            except Exception as err:
                _LOGGER.warning(
                    "SetTarget attempt %d for %s failed: %r", attempt + 1, self.device_name, err
                )
                if not self._retry_transport_error(err):
                    return False

            if attempt + 1 < TARGET_ATTEMPTS and request is self._target_request:
                request.wake.clear()
                await _wait_for_retry(job, request.wake)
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
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_failed",
                translation_placeholders={"method": "TRV.SetExternalTemperature"},
            )
        return True

    async def _async_rpc_command_impl(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        superseded: asyncio.Event | None = None,
    ) -> Any:
        """Execute an RPC command with retries (connect, send, disconnect).

        Shares one connection slot per proxy with all other operations.
        Connection failures are logged but not raised for non-critical
        commands to avoid crashing the websocket API.
        """
        # A newer mode or flag command can run during the retry delay. Do not
        # replay an older setting. External temperature updates are rate-limited.
        read_only = method in {
            "Trv.GetConfig", "Shelly.GetDeviceInfo", "TRV.GetStatus", schedule.LIST,
        }
        replay_safe = read_only or method == "TRV.SetExternalTemperature"
        for attempt in range(1, MAX_RETRIES + 1):
            dispatched = False
            try:
                if self._stopped or self._auth_paused() or (superseded and superseded.is_set()):
                    return COMMAND_FAILED
                with self._attempt("command", attempt) as job:
                    async with asyncio.timeout(CMD_LOCK_TIMEOUT) as limit:
                        async with self._slot(job):
                            limit.reschedule(None)
                            if self._stopped or self._auth_paused() or (superseded and superseded.is_set()):
                                job.data["result"] = "skipped"
                                return COMMAND_FAILED
                            async with self._connection(job):
                                if self._stopped or (superseded and superseded.is_set()):
                                    job.data["result"] = "superseded"
                                    return COMMAND_FAILED
                                dispatched = True
                                if not read_only:
                                    job.data["write_attempted"] = True
                                result = await self._client.async_rpc_call(method, params)
                                job.start("supplementary")
                                if self.state.status.schedule_rev is not None:
                                    if method == schedule.LIST:
                                        self._cache_schedule(result)
                                        self.async_update_listeners()
                                    elif method in schedule.WRITES:
                                        await self._read_schedule()
                                        self.async_update_listeners()
                                return result
            except Exception as err:
                _LOGGER.warning(
                    "RPC %s attempt %d for %s failed: %r", method, attempt, self.device_name, err
                )
                if isinstance(err, TimeoutError) and limit.expired():
                    return COMMAND_FAILED
                transient = self._retry_transport_error(err)
                if dispatched and method in schedule.WRITES and not isinstance(err, RpcRejectedError):
                    self.schedule_rules = None
                    self._retry_schedule = transient and self.state.status.schedule_rev is not None
                    self.async_update_listeners()
                if not transient or (dispatched and not replay_safe):
                    return COMMAND_FAILED
            if attempt < MAX_RETRIES:
                await _wait_for_retry(job, superseded)
                if superseded and superseded.is_set():
                    return COMMAND_FAILED
        return COMMAND_FAILED
