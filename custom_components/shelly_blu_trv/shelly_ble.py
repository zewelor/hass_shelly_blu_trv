"""BLE communication layer for Shelly BLU TRV devices.

Handles RPC-over-BLE protocol (JSON-RPC 2.0) and BTHome advertisement parsing.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import struct
import time
from collections import deque
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from bleak import BleakClient
from bleak.backends.device import BLEDevice
from bleak.exc import BleakError
from bleak_retry_connector import establish_connection

from .const import (
    BTHOME_BATTERY,
    BTHOME_BUTTON_EVENT,
    BTHOME_PACKET_ID,
    BTHOME_TEMPERATURE,
    DEFAULT_BOOST_DURATION,
    SHELLY_RPC_DATA_UUID,
    SHELLY_RPC_RX_CTL_UUID,
    SHELLY_RPC_TX_CTL_UUID,
)

_LOGGER = logging.getLogger(__name__)

# GATT/ATT errors returned when a secured characteristic is written over a link
# that is not encrypted: 0x05 Insufficient Authentication, 0x0F Insufficient
# Encryption.  ESPHome proxies report them as "... error=15 description=...".
_INSUFFICIENT_SECURITY_RE = re.compile(r"\berror=(5|15)\b")
_PAIR_ERROR_RE = re.compile(r"\bPairing failed due to error: (-?\d+)\b")

# ATT 0x03 "Write not permitted": the cached GATT handle points at a different
# characteristic after a firmware update.
_STALE_HANDLE_RE = re.compile(r"\berror=3\b")

# Pause before the single retry of a failed pair() on the same connection.
PAIR_RETRY_DELAY = 1.0

# Consecutive failed pair() calls (across connections) still treated as
# transient on a TRV whose link was secured earlier in this session.
MAX_TRANSIENT_PAIR_FAILURES = 3

# RPC request ID counter
_rpc_id_counter = 0


_pinned_client_classes: dict[str, type[BleakClient]] = {}


def _pinned_client_class(source: str) -> type[BleakClient]:
    """Return a BleakClient class that only connects via proxy *source*.

    HA replaces bleak.BleakClient with HaBleakClientWrapper, which picks the
    scanner with the best RSSI/connection score and ignores
    BLEDevice.details["source"].  The subclass overrides that (private)
    selection so the connection is only ever made through *source*, where
    the TRV's bond lives.  Falls back to the plain class if the wrapper's
    internals are missing; the post-connect check in connect() still guards.
    """
    if not hasattr(BleakClient, "_async_get_best_available_backend_and_device"):
        return BleakClient
    if (cls := _pinned_client_classes.get(source)) is not None:
        return cls

    class _PinnedBleakClient(BleakClient):  # type: ignore[misc,valid-type]
        def __init__(self, address_or_ble_device: Any, *args: Any, **kwargs: Any) -> None:
            super().__init__(address_or_ble_device, *args, **kwargs)
            self._pinned_address = (
                address_or_ble_device.address
                if isinstance(address_or_ble_device, BLEDevice)
                else str(address_or_ble_device)
            )

        def _async_get_best_available_backend_and_device(self, manager: Any) -> Any:
            for device in manager.async_scanner_devices_by_address(self._pinned_address, True):
                if device.scanner.source != source:
                    continue
                if backend := self._async_get_backend_for_ble_device(
                    manager, device.scanner, device.ble_device
                ):
                    return backend
                raise BleakError(
                    f"Preferred proxy {source} has no free connection slot "
                    f"for {self._pinned_address}"
                )
            raise BleakError(
                f"Preferred proxy {source} has no recent advertisement "
                f"from {self._pinned_address}"
            )

    _pinned_client_classes[source] = _PinnedBleakClient
    return _PinnedBleakClient


class RpcRejectedError(ConnectionError):
    """The TRV explicitly rejected a request. Repeating it will not help."""


def _next_rpc_id() -> int:
    """Get next RPC request ID."""
    global _rpc_id_counter
    _rpc_id_counter += 1
    return _rpc_id_counter


@dataclass
class ShellyBluTrvStatus:
    """Parsed TRV status from RPC response."""

    pos: int | None = None  # valve position 0-100%
    current_C: float | None = None
    target_C: float | None = None
    schedule_rev: int | None = None
    steps: int | None = None
    not_calibrated: bool = False
    not_mounted: bool = False
    battery_low: bool = False
    ext_temp_missing: bool = False
    boost_active: bool = False
    boost_started_at: float | None = None
    boost_duration: int | None = None
    override_active: bool = False
    override_started_at: float | None = None
    override_duration: int | None = None
    # Config fields (populated by Trv.GetConfig poll)
    min_target_C: float | None = None
    max_target_C: float | None = None
    enable: bool | None = None
    min_valve_position: int | None = None
    floor_heating: bool | None = None
    silent_mode: bool | None = None


@dataclass
class BTHomeData:
    """Parsed BTHome advertisement data."""

    packet_id: int | None = None
    battery: int | None = None
    target_temperature: float | None = None
    current_temperature: float | None = None
    external_temperature: float | None = None
    button_event: int | None = None
    rssi: int | None = None


@dataclass
class ShellyBluTrvState:
    """Combined device state from advertisements and RPC."""

    # From BTHome advertisements
    bthome: BTHomeData = field(default_factory=BTHomeData)
    # From RPC status
    status: ShellyBluTrvStatus = field(default_factory=ShellyBluTrvStatus)
    # Device info
    model: str | None = None
    firmware: str | None = None
    mac: str | None = None
    # Timestamps
    last_advertisement: float = 0
    last_rpc_poll: float = 0


def parse_bthome_advertisement(
    manufacturer_data: dict[int, bytes],
    service_data: dict[str, bytes] | None = None,
    rssi: int | None = None,
) -> BTHomeData | None:
    """Parse BTHome v2 advertisement data from Shelly BLU TRV.

    The BTHome payload contains sequential object entries:
    - 0x00 (uint8): packet_id
    - 0x01 (uint8): battery percentage
    - 0x45 (sint16, scale 0.1): temperature (appears 3 times: target, current, external)
    - 0x3A (uint8): button event
    """
    data = BTHomeData(rssi=rssi)

    # Try service data first (BTHome UUID d0611e78-bbb4-4591-a5f8-487910ae4366)
    raw: bytes | None = None
    if service_data:
        for uuid, payload in service_data.items():
            if "fcd2" in uuid.lower() or "d0611e78" in uuid.lower():
                raw = payload
                break

    # Also check manufacturer data for Shelly-specific format
    if raw is None and manufacturer_data:
        from .const import SHELLY_MANUFACTURER_ID

        raw_mfr = manufacturer_data.get(SHELLY_MANUFACTURER_ID)
        if raw_mfr is not None:
            # Shelly manufacturer data may contain BTHome-like payload
            # but primary BTHome data is in service data
            pass

    if raw is None:
        return None

    # BTHome v2 format: first byte is device info (version + encryption flag)
    if len(raw) < 2:
        return None

    device_info = raw[0]
    version = (device_info >> 5) & 0x07
    encrypted = bool(device_info & 0x01)

    if version != 2:
        _LOGGER.debug("Unsupported BTHome version: %d", version)
        return None

    if encrypted:
        _LOGGER.debug("Encrypted BTHome data not yet supported")
        return None

    # Parse objects starting after device info byte
    pos = 1
    temp_index = 0

    while pos < len(raw):
        if pos >= len(raw):
            break

        obj_id = raw[pos]
        pos += 1

        if obj_id == BTHOME_PACKET_ID:
            # uint8
            if pos < len(raw):
                data.packet_id = raw[pos]
                pos += 1

        elif obj_id == BTHOME_BATTERY:
            # uint8, percentage
            if pos < len(raw):
                data.battery = raw[pos]
                pos += 1

        elif obj_id == BTHOME_TEMPERATURE:
            # sint16, scale factor 0.01 (BTHome v2)
            if pos + 1 < len(raw):
                raw_temp = struct.unpack_from("<h", raw, pos)[0]
                temp = raw_temp / 10.0
                pos += 2

                # Temperatures appear in order: target, current, external
                if temp_index == 0:
                    data.target_temperature = temp
                elif temp_index == 1:
                    data.current_temperature = temp
                elif temp_index == 2:
                    data.external_temperature = temp
                temp_index += 1

        elif obj_id == BTHOME_BUTTON_EVENT:
            # uint8
            if pos < len(raw):
                data.button_event = raw[pos]
                pos += 1

        elif obj_id == 0x54:
            # BTHome raw data has a one-byte length followed by that many bytes.
            if pos >= len(raw):
                break
            size = raw[pos]
            pos += 1
            if pos + size > len(raw):
                break
            pos += size

        elif obj_id == 0xF0:
            # Device type identifier
            if pos + 1 < len(raw):
                pos += 2

        elif obj_id == 0xF1:
            # Firmware version
            if pos + 3 < len(raw):
                pos += 4

        else:
            # Unknown object ID - try to skip
            _LOGGER.debug("Unknown BTHome object ID: 0x%02X at position %d", obj_id, pos)
            break

    return data


class ShellyBluTrvBleClient:
    """BLE client for Shelly BLU TRV RPC communication."""

    def __init__(
        self,
        ble_device: BLEDevice,
        address: str,
    ) -> None:
        """Initialize the BLE client."""
        self._ble_device = ble_device
        self._address = address
        self._client: BleakClient | None = None
        self._lock = asyncio.Lock()
        self._rx_ready: asyncio.Event | None = None
        self._connected = False
        self._mtu: int = 20  # Conservative default, will negotiate higher
        self._source_hint: str | None = None  # Set by coordinator before each connect
        self._connected_source: str | None = None  # Proxy HA actually connected via
        self._rssi: int | None = None  # Last advertisement RSSI from coordinator
        self._pair_attempted = False  # pair() tried on the current connection
        self._last_pair_failed = False  # pair() failed on the current connection
        self._link_secured_before = False  # pair() has succeeded this session
        self._pair_failures_in_a_row = 0
        self.ble_attempts: deque[dict[str, Any]] = deque(maxlen=20)
        self.open_failed = False
        self.disconnect_error: str | None = None
        self.disconnect_timer: Callable[[], AbstractContextManager[None]] = nullcontext
        self.first_pair_failure: dict[str, int | str | None] | None = None

    @property
    def address(self) -> str:
        """Return the BLE address."""
        return self._address

    @property
    def ble_device(self) -> BLEDevice | None:
        """Return the current BLE device reference."""
        return self._ble_device

    @property
    def ble_device_source(self) -> str | None:
        """Return the source (proxy address) of the current BLE device reference."""
        if self._ble_device is None:
            return None
        return self._ble_device.details.get("source")

    def set_ble_device(self, ble_device: BLEDevice, rssi: int | None = None) -> None:
        """Update the BLE device reference and last known advertisement RSSI."""
        self._ble_device = ble_device
        if rssi is not None:
            self._rssi = rssi

    def set_source_hint(self, source: str | None) -> None:
        """Set the BT proxy/scanner source used in log messages.

        Called by the coordinator (which has reliable proxy info via
        _resolve_proxy_source()) before every connect attempt so that
        all BLE log lines show which proxy is being used.
        """
        self._source_hint = source

    def _proxy_source(self) -> str:
        """Return the proxy source for log messages."""
        return self._connected_source or self._source_hint or "?"

    def _client_scanner_source(self) -> str | None:
        """Return the source of the proxy HA actually connected through.

        HaBleakClientWrapper keeps the scanner it connected via in the private
        _connected_scanner attribute; None if it is missing (other HA versions).
        """
        scanner = getattr(self._client, "_connected_scanner", None)
        return getattr(scanner, "source", None)

    async def connect(self) -> None:
        """Establish BLE connection."""
        self.open_failed = False
        self.disconnect_error = None
        if self._connected and self._client:
            if self._client.is_connected:
                return
            # Connection was silently dropped by the peripheral or left over
            # from an aborted transaction.  Close it properly so the proxy
            # doesn't keep a half-open link to the TRV, then reconnect.
            _LOGGER.debug(
                "Stale BLE connection detected for %s via %s, reconnecting",
                self._address,
                self._proxy_source(),
            )
            await self.disconnect()

        _LOGGER.debug("Connecting to %s via %s", self._address, self._proxy_source())

        # Fail fast if the BLE device's source disagrees with the configured
        # proxy hint.  service_info.device in HA's BT stack can be a merged
        # "best device" object whose details["source"] points at a different
        # proxy than the one that actually triggered the callback.  If that
        # slips through our coordinator filtering we'd waste 8–20 s on a
        # connection that will either time out or fail authentication.
        device_source = self._ble_device.details.get("source") if self._ble_device else None
        if self._source_hint and device_source != self._source_hint:
            raise ConnectionError(
                f"BLE device for {self._address} has source {device_source} "
                f"but proxy hint is {self._source_hint} — refusing wrong-proxy connection"
            )

        # Create a copy of the BLEDevice with the details dict snapshotted and
        # "source" set to self._source_hint.  HA's BT stack mutates
        # BLEDevice.details in-place as new advertisements arrive.  The copy
        # alone does NOT pin the proxy (HA's wrapper ignores details["source"]);
        # _pinned_client_class() does, and the actual proxy is still checked
        # after connecting (below) in case the pinning is unavailable.
        _details = dict(self._ble_device.details) if isinstance(self._ble_device.details, dict) else self._ble_device.details
        if self._source_hint and isinstance(_details, dict):
            _details["source"] = self._source_hint
        _device = BLEDevice(
            self._ble_device.address,
            self._ble_device.name,
            _details,
        )
        connect_started = time.monotonic()
        try:
            self._client = await establish_connection(
                _pinned_client_class(self._source_hint) if self._source_hint else BleakClient,
                _device,
                self._address,
                max_attempts=1,
                ble_device_callback=lambda: _device,
            )
        except Exception:
            self.open_failed = True
            raise
        connect_time = time.monotonic() - connect_started
        self._connected = True
        self._rx_ready = None
        self._pair_attempted = False
        self._last_pair_failed = False
        self._connected_source = self._client_scanner_source()

        # HA may have routed the connection through another proxy (e.g.
        # tempsensor-wz when its RSSI beats bt-proxy-3).  The TRV has no bond
        # with it, so drop the link before any write or pair() can happen.
        if (
            self._source_hint
            and self._connected_source
            and self._connected_source != self._source_hint
        ):
            wrong_source = self._connected_source
            _LOGGER.warning(
                "HA connected to %s via %s instead of preferred proxy %s - "
                "disconnecting before any write",
                self._address,
                wrong_source,
                self._source_hint,
            )
            await self.disconnect()
            raise ConnectionError(
                f"Connection to {self._address} went via {wrong_source} "
                f"instead of preferred proxy {self._source_hint}"
            )

        # Get negotiated MTU (minus 3 bytes for ATT header)
        self._mtu = min(self._client.mtu_size - 3, 512) if self._client.mtu_size else 20

        _LOGGER.debug(
            "Connected to %s via %s, MTU: %d, RSSI: %s dBm, connect: %.0f ms",
            self._address,
            self._proxy_source(),
            self._mtu,
            self._rssi if self._rssi is not None else "?",
            connect_time * 1000,
        )

        # Verify the RPC characteristics are present in the GATT table.
        # If service discovery failed or is incomplete the writes will fail
        # with "Characteristic not found"; catching it here lets the retry
        # loop reconnect instead of burning a write attempt.
        for char_uuid in (SHELLY_RPC_TX_CTL_UUID, SHELLY_RPC_DATA_UUID, SHELLY_RPC_RX_CTL_UUID):
            if self._client.services.get_characteristic(char_uuid) is None:
                # A stale cached table can also lack the characteristics.
                await self._async_clear_gatt_cache()
                await self.disconnect()
                raise ConnectionError(
                    f"RPC characteristic {char_uuid} not found on {self._address} "
                    "(GATT service discovery incomplete)"
                )

    async def disconnect(self) -> None:
        """Close BLE connection."""
        if self._client and self._connected:
            _LOGGER.debug("Disconnecting from %s via %s", self._address, self._proxy_source())
            # Keep the caller's device and proxy locks until the backend closes,
            # even if a command deadline expires during GATT discovery cleanup.
            with self.disconnect_timer():
                closing = asyncio.create_task(self._close_connection(self._client))
                try:
                    await asyncio.shield(closing)
                except asyncio.CancelledError:
                    await closing
                    raise
                finally:
                    self._connected = False
                    self._client = None
                    self._connected_source = None

    async def _close_connection(self, client: BleakClient) -> None:
        try:
            await asyncio.wait_for(client.disconnect(), timeout=10.0)
        except Exception as err:
            self.disconnect_error = type(err).__name__
            _LOGGER.debug("Error during disconnect from %s", self._address, exc_info=True)

    async def _subscribe_rx(self, ready: asyncio.Event) -> None:
        """Subscribe once per connection. Bleak removes callbacks on disconnect."""
        char = self._client.services.get_characteristic(SHELLY_RPC_RX_CTL_UUID)
        if char is None or not {"notify", "indicate"}.intersection(char.properties):
            return
        try:
            async with asyncio.timeout(3):
                await self._client.start_notify(
                    SHELLY_RPC_RX_CTL_UUID, lambda _sender, _data: ready.set()
                )
        except (BleakError, OSError, NotImplementedError) as err:
            _LOGGER.debug("RX_CTL subscription unavailable on %s: %s", self._address, err)
            return
        _LOGGER.debug("Subscribed to RX_CTL on %s", self._address)

    async def async_rpc_call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        timeout: float = 30.0,
    ) -> dict[str, Any] | None:
        """Send an RPC request and wait for the response.

        Protocol:
        1. Write payload length (4-byte big-endian) to TX control characteristic
        2. Write JSON payload (chunked to MTU) to data characteristic
        3. Wait for RX control and read the response length
        4. Read response from data characteristic in chunks
        5. Parse and return JSON response

        Notifications wake the reader early. Periodic reads cover proxies
        that cannot subscribe or lose a notification.
        """
        async with self._lock:
            if not self._client or not self._connected:
                raise ConnectionError("Not connected to device")

            request_id = _next_rpc_id()
            request = {
                "id": request_id,
                "src": "hass_shelly_blu_trv",
                "method": method,
            }
            if params:
                request["params"] = params

            payload = json.dumps(request, separators=(",", ":")).encode("utf-8")
            payload_length = len(payload)

            _LOGGER.debug(
                "RPC call to %s via %s: %s (payload: %d bytes)",
                self._address,
                self._proxy_source(),
                method,
                payload_length,
            )

            # Step 1: Write payload length to TX control
            length_bytes = struct.pack(">I", payload_length)
            await self._async_write(SHELLY_RPC_TX_CTL_UUID, length_bytes)

            # Some TRVs require encryption for both TX_CTL and the RX_CTL
            # descriptor. Secure the link on TX_CTL before subscribing, but
            # install the callback before DATA can trigger a response.
            if self._rx_ready is None:
                self._rx_ready = asyncio.Event()
                await self._subscribe_rx(self._rx_ready)
            ready = self._rx_ready
            ready.clear()

            # Step 2: Write payload to data characteristic (chunked)
            offset = 0
            while offset < payload_length:
                chunk_size = min(self._mtu, payload_length - offset)
                chunk = payload[offset : offset + chunk_size]
                await self._async_write(SHELLY_RPC_DATA_UUID, chunk)
                offset += chunk_size

            # One deadline for all frames, including stale replies and empty reads.
            async with asyncio.timeout(timeout):
                while True:
                    try:
                        async with asyncio.timeout(0.5):
                            await ready.wait()
                    except TimeoutError:
                        _LOGGER.debug("Polling RX_CTL after missing notification")
                    ready.clear()
                    control = await self._async_read(SHELLY_RPC_RX_CTL_UUID)
                    if len(control) < 4:
                        continue
                    length = struct.unpack_from(">I", control)[0]
                    if not length:
                        continue

                    data = bytearray()
                    while len(data) < length:
                        chunk = await self._async_read(SHELLY_RPC_DATA_UUID)
                        if chunk:
                            data.extend(chunk)
                        else:
                            await asyncio.sleep(0.05)

                    response = json.loads(data[:length])
                    if not isinstance(response, dict):
                        raise ConnectionError(f"Invalid RPC response for {method}")
                    if response.get("id") != request_id:
                        _LOGGER.debug(
                            "Skipping response id=%r while waiting for %s id=%d",
                            response.get("id"), method, request_id,
                        )
                        continue
                    if "error" in response:
                        raise RpcRejectedError(f"{method} failed: {response['error']}")
                    if "result" not in response:
                        raise ConnectionError(f"Missing RPC result for {method}")
                    # A matching null result acknowledges a successful write.
                    return response["result"]

    async def _async_write(self, char_uuid: str, data: bytes) -> None:
        """Write a characteristic, securing the link once if it is rejected.

        Firmware 1.5.x no longer sends a security request, so the link stays
        unencrypted unless the central encrypts it.  Which characteristic is
        rejected first varies (in pairing mode the TX control write can pass
        and the data write fail), so every RPC write and read goes through
        here or _async_read.
        """
        try:
            await self._client.write_gatt_char(char_uuid, data, response=True)
        except Exception as err:
            await self._async_raise_if_stale_cache(err)
            if not await self._async_secure_link(err):
                raise
            try:
                await self._client.write_gatt_char(char_uuid, data, response=True)
            except Exception as retry_err:
                await self._async_raise_if_stale_cache(retry_err)
                raise

    async def _async_read(self, char_uuid: str) -> bytearray:
        """Read a characteristic, securing the link once if it is rejected."""
        try:
            return await self._client.read_gatt_char(char_uuid)
        except Exception as err:
            await self._async_raise_if_stale_cache(err)
            if not await self._async_secure_link(err):
                raise
            try:
                return await self._client.read_gatt_char(char_uuid)
            except Exception as retry_err:
                await self._async_raise_if_stale_cache(retry_err)
                raise

    async def _async_clear_gatt_cache(self) -> None:
        """Drop the cached GATT table (HA memory + ESPHome proxy NVS).

        Must be called while connected.  The next connection then runs a
        fresh service discovery.
        """
        try:
            await asyncio.wait_for(self._client.clear_cache(), timeout=10.0)
            _LOGGER.debug(
                "Cleared GATT cache for %s via %s", self._address, self._proxy_source()
            )
        except Exception as err:
            _LOGGER.debug(
                "Clearing GATT cache for %s via %s failed: %s",
                self._address,
                self._proxy_source(),
                err,
            )

    async def _async_raise_if_stale_cache(self, err: Exception) -> None:
        """Handle a write to a characteristic handle that no longer exists.

        A TRV firmware update can rearrange the GATT table (1.4.x -> 1.5.x
        can move the RPC data characteristic from handle 38 to 88).  ESPHome
        proxies connect with the cached table, so writes keep going to the
        old handle and fail with ATT 0x03 "Write not permitted".  Clear the
        cache, disconnect and raise ConnectionError so the caller's retry
        reconnects with a fresh service discovery.
        """
        if not _STALE_HANDLE_RE.search(str(err)):
            return
        _LOGGER.warning(
            "GATT table of %s looks stale (%s) - clearing cache and reconnecting "
            "(expected once after a TRV firmware update)",
            self._address,
            err,
        )
        await self._async_clear_gatt_cache()
        await self.disconnect()
        raise ConnectionError(
            f"Stale GATT cache for {self._address}; cleared, retry with fresh discovery"
        ) from err

    async def _async_secure_link(self, err: Exception) -> bool:
        """Encrypt the link after a write/read was rejected for lack of security.

        TRV firmware up to 1.4.x sends an SMP security request, so the proxy
        encrypts (or, in pairing mode, pairs) on its own.  Firmware 1.5.x does
        not: the central must start it.  pair() on an ESPHome proxy calls
        esp_ble_set_encryption(), which reuses a stored bond if there is one
        and otherwise pairs - only accepted while the TRV is in pairing mode.

        Tried once per connection, with one retry after PAIR_RETRY_DELAY: an
        occasional attempt fails within ~100 ms ("error: 80") although the
        bond is fine and the next attempt succeeds.  Returns True if the
        caller should retry the operation.
        """
        security_error = _INSUFFICIENT_SECURITY_RE.search(str(err))
        if self._pair_attempted or not security_error:
            return False
        self._pair_attempted = True
        _LOGGER.debug(
            "GATT operation on %s via %s rejected (%s) - requesting encryption/pairing",
            self._address,
            self._proxy_source(),
            err,
        )
        previous_failure = self.first_pair_failure
        for attempt in (1, 2):
            try:
                # The ESPHome backend returns None and raises BleakError when
                # the proxy reports the pairing as failed.
                await asyncio.wait_for(self._client.pair(), timeout=20.0)
            except Exception as pair_err:
                _LOGGER.debug(
                    "Encryption/pairing with %s via %s failed (attempt %d/2): %s",
                    self._address,
                    self._proxy_source(),
                    attempt,
                    pair_err,
                )
                # Save before waiting: the caller's deadline can cancel the retry.
                if attempt == 1 and (
                    previous_failure is None or "recovered_at_utc" in previous_failure
                ):
                    code = _PAIR_ERROR_RE.search(str(pair_err))
                    self.first_pair_failure = {
                        "time_utc": datetime.now(UTC).isoformat(timespec="seconds"),
                        "gatt_error": int(security_error[1]),
                        "pairing_error": int(code[1]) if code else None,
                        "error_type": type(pair_err).__name__,
                    }
                if attempt == 1 and self._client.is_connected:
                    await asyncio.sleep(PAIR_RETRY_DELAY)
                    if self._client.is_connected:
                        continue
                self._last_pair_failed = True
                self._pair_failures_in_a_row += 1
                return False
            _LOGGER.debug(
                "Encryption/pairing with %s via %s succeeded",
                self._address,
                self._proxy_source(),
            )
            self._link_secured_before = True
            self._pair_failures_in_a_row = 0
            # A successful same-link retry is not a new failure series.
            self.first_pair_failure = previous_failure
            self._record_recovery()
            return True
        return False

    def _record_recovery(self) -> None:
        """Close the diagnostic record independently of the retry counters."""
        if self.first_pair_failure is not None:
            self.first_pair_failure.setdefault(
                "recovered_at_utc", datetime.now(UTC).isoformat(timespec="seconds")
            )

    @property
    def transient_pair_failure(self) -> bool:
        """True if the last error came from a one-off failed pair() on a TRV
        whose link was already secured successfully in this session.

        The bond is evidently fine, so the coordinator retries normally
        instead of entering the bond-protection backoff, for up to
        MAX_TRANSIENT_PAIR_FAILURES failures in a row.
        """
        return (
            self._last_pair_failed
            and self._link_secured_before
            and self._pair_failures_in_a_row <= MAX_TRANSIENT_PAIR_FAILURES
        )

    @property
    def link_secured_before(self) -> bool:
        """True once pair() has succeeded on this TRV in this session."""
        return self._link_secured_before

    # --- High-level TRV commands ---

    async def async_get_device_info(self) -> dict[str, Any] | None:
        """Get device info (model, firmware, MAC, etc.)."""
        return await self.async_rpc_call("Shelly.GetDeviceInfo")

    async def async_get_status(self) -> ShellyBluTrvStatus:
        """Get TRV status (valve position, temperatures, flags)."""
        result = await self.async_rpc_call("TRV.GetStatus", {"id": 0})
        status = ShellyBluTrvStatus()

        if not isinstance(result, dict) or not any(
            result.get(key) is not None for key in ("pos", "current_C", "target_C")
        ):
            raise ConnectionError("TRV.GetStatus returned no usable status")

        status.pos = result.get("pos")
        if status.pos is None:
            _LOGGER.warning(
                "TRV.GetStatus from %s succeeded but 'pos' is missing/null — "
                "full response: %s",
                self._address,
                result,
            )
        status.current_C = result.get("current_C")
        status.target_C = result.get("target_C")
        status.steps = result.get("steps")
        revision = result.get("schedule_rev")
        if type(revision) is int and revision >= 0:
            status.schedule_rev = revision
        errors = result.get("errors", [])
        status.not_calibrated = "not_calibrated" in errors
        status.not_mounted = "not_mounted" in errors
        status.battery_low = "battery_low" in errors
        status.ext_temp_missing = "ext_temp_missing" in errors

        boost = result.get("boost")
        if boost:
            status.boost_active = True
            status.boost_started_at = boost.get("started_at")
            status.boost_duration = boost.get("duration")

        override = result.get("override")
        if override:
            status.override_active = True
            status.override_started_at = override.get("started_at")
            status.override_duration = override.get("duration")

        # A bonded proxy can return status without calling pair() at all.
        self._record_recovery()
        return status

    async def async_set_target_temperature(self, target_c: float) -> bool:
        """Set target temperature."""
        await self.async_rpc_call(
            "TRV.SetTarget", {"id": 0, "target_C": target_c}
        )
        return True

    async def async_set_external_temperature(
        self, temp_c: float | None = None
    ) -> bool:
        """Set or clear external temperature sensor value."""
        params: dict[str, Any] = {"id": 0}
        if temp_c is not None:
            params["t_C"] = temp_c
        await self.async_rpc_call("TRV.SetExternalTemperature", params)
        # A null result indicates success for this command
        return True

    async def async_set_boost(
        self, duration: int = DEFAULT_BOOST_DURATION
    ) -> bool:
        """Start boost mode (valve 100% open)."""
        await self.async_rpc_call("TRV.SetBoost", {"id": 0, "duration": duration})
        return True

    async def async_clear_boost(self) -> bool:
        """Stop boost mode."""
        await self.async_rpc_call("TRV.ClearBoost", {"id": 0})
        return True

    async def async_set_override(
        self, target_c: float, duration: int = 3600
    ) -> bool:
        """Set temporary target temperature override."""
        await self.async_rpc_call(
            "TRV.SetOverride",
            {"id": 0, "target_C": target_c, "duration": duration},
        )
        return True

    async def async_clear_override(self) -> bool:
        """Clear target temperature override."""
        await self.async_rpc_call("TRV.ClearOverride", {"id": 0})
        return True

    async def async_calibrate(self) -> bool:
        """Run stepper motor calibration."""
        await self.async_rpc_call("TRV.Calibrate", {"id": 0})
        return True

    async def async_set_position(self, pos: int) -> bool:
        """Set manual valve position (disables thermostat)."""
        await self.async_rpc_call("TRV.SetPosition", {"id": 0, "pos": pos})
        return True

    async def async_get_config(self) -> dict[str, Any] | None:
        """Get TRV configuration."""
        return await self.async_rpc_call("Trv.GetConfig", {"id": 0})

    async def async_set_config(self, config: dict[str, Any]) -> bool:
        """Set TRV configuration."""
        params = {"id": 0, "config": config}
        await self.async_rpc_call("Trv.SetConfig", params)
        return True

    async def async_set_enable(self, enable: bool) -> bool:
        """Enable or disable the thermostat."""
        return await self.async_set_config({"enable": enable})

    async def async_set_time(self) -> bool:
        """Sync device time to current UTC."""
        utc_now = int(time.time())
        await self.async_rpc_call(
            "Sys.SetTime", {"unixtime": utc_now, "tz": "UTC0"}
        )
        return True

    async def async_show_message(self, message: str) -> bool:
        """Display a message on the TRV screen (max 10 chars)."""
        await self.async_rpc_call(
            "Trv.ShowMessage", {"id": 0, "msg": message[:10]}
        )
        return True

    async def async_reboot(self) -> bool:
        """Reboot the device."""
        await self.async_rpc_call("Shelly.Reboot")
        return True
