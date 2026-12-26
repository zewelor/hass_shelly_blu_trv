# Shelly BLU TRV Integration for Home Assistant

[![hacs_badge](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://github.com/hacs/integration)

A custom Home Assistant integration for **Shelly BLU TRV** (Thermostatic Radiator Valve) devices. Communicates directly via Bluetooth using Home Assistant's built-in Bluetooth proxy support — no Shelly cloud or gateway required.

## Features

- **Climate entity** — set target temperature, switch between heat/off modes, activate boost preset
- **Sensor entities** — battery level, current temperature, target temperature, external temperature, valve position, RSSI
- **Binary sensor entities** — battery low, not calibrated, not mounted, boost active, override active
- **Button entities** — calibrate valve, sync time, identify, refresh status and reconnect Bluetooth
- **Local schedules** — manage rules with actions and toggle them on valves reporting a schedule revision
- **External temperature feed** — number entity to push room temperature from an external sensor to the TRV for more accurate regulation
- **BTHome advertisements** — passive sensor updates every ~8 seconds without connecting
- **RPC-over-BLE** — active polling and commands via JSON-RPC 2.0 over GATT
- **Multi-device support** — each TRV is a separate config entry, connections are serialized to avoid overwhelming the BT proxy

### Firmware notifications

Home Assistant shows a firmware update for each valve when a newer release is
available. Install it manually with Shelly BLE Debug. The next successful device
information poll picks up the new version, normally within an hour.

While at least one Firmware entity is enabled, the integration checks Shelly's
[BLU TRV version file](https://repo.shelly.cloud/firmware/BLE_DEVICES/SBTR-001AEU.txt)
at startup and once a day. All valves share the request. It sends no device
identifiers and adds no Bluetooth traffic. If the check fails, the firmware
update status is unknown and local heating controls keep working. Disable the
Firmware entity on every valve to turn off these checks.

## Requirements

- Home Assistant 2024.1.0 or newer
- At least one **Bluetooth Proxy** in range of your TRV(s) (e.g. a ESPHome ESP32 bluetooth proxy)
  - Other Shelly devices (1PM Pro, Plus, etc.) only forward BTHome advertisements — they cannot proxy active BLE connections
  - HA's built-in Bluetooth adapter also works if the machine running HA has one

## Installation

### Home Assistant Marketplace

1. Open **Settings → Marketplace → Add from link**. Connect GitHub if prompted.
2. Enter `https://github.com/zewelor/hass_shelly_blu_trv` and select **Add**.
3. On the repository page, open the three-dot menu and select **Install another version**.
   Choose the tagged beta you want. The default branch may be older than the beta.
4. Restart Home Assistant after updating. Keep your existing valve entries.
5. For future betas, open the repository device under **Settings → Devices & services
   → Marketplace**. Enable the **Pre-release** entity and turn on its switch.

Marketplace updates the integration. The Firmware entities report updates for
the valves themselves. See the [Marketplace guide](https://www.home-assistant.io/integrations/marketplace/).

### Beta from this fork

Download the integration ZIP from [Releases](https://github.com/zewelor/hass_shelly_blu_trv/releases).
Extract the archive into your Home Assistant configuration directory. The manifest
should be at `custom_components/shelly_blu_trv/manifest.json`. Restart Home Assistant.
Keep only one copy of this integration. Back up any existing installation before replacing it.

The beta uses RX_CTL notifications with a polling fallback. It shares one connection for
status and scheduled configuration and device information reads.

When you set a target temperature, the integration waits two seconds for the
valve to apply it, then checks the target on the same connection. If the reply
is lost, it reads the target after reconnecting before deciding whether to resend.
Identical requests share an operation. When you tap several times, a new target
replaces pending temperature steps without reporting each skipped step as a
failure. Home Assistant still reports an error if it cannot verify the final
target. During a Bluetooth authentication pause, the error shows how many
minutes to wait before trying again. For manual recovery while the valve is
in pairing mode, see [Bluetooth authentication failed](#bluetooth-authentication-failed).

For heat/off, boost, minimum valve position, silent mode and floor heating, a
new request replaces an unsent command for the same setting on that valve.
Home Assistant reports the superseded call as failed. A command that has
already reached the valve cannot be recalled. Explicitly clearing boost always
sends a command because the local state can be stale after a lost reply.

On a weak link, the integration makes up to four attempts within 60 seconds,
including time spent waiting for the proxy and connecting. Between attempts it
releases the proxy and waits for a new Bluetooth advertisement or ten seconds,
whichever comes first. If a boost or calibration command loses its reply, the
integration reports failure and leaves it to you to check whether it ran.

### HACS

1. Open HACS in Home Assistant
2. Click the three dots menu (top right) → **Custom repositories**
3. Add `https://github.com/zewelor/hass_shelly_blu_trv` as an **Integration**
4. Search for "Shelly BLU TRV" and install
5. Restart Home Assistant

### Manual

1. Copy `custom_components/shelly_blu_trv/` to your Home Assistant `config/custom_components/` directory
2. Restart Home Assistant

## Setup

### Pairing

If the TRV is already paired with the selected proxy, skip pairing. Otherwise, when prompted during setup:

1. On the TRV, turn the knob **4 times clockwise/ccw back/forth** within 10 seconds to enter the menu and then turn the knob to enter BLE pairing mode (the display will show "bLe" blinking)
2. The TRV stays in pairing mode for ~30 seconds

### Adding a device

1. Go to **Settings → Devices & Services → Add Integration**
2. Search for **Shelly BLU TRV**
3. Select your discovered TRV or type its Bluetooth MAC address, even if other Shelly devices appear in the list.
4. Enter a device name
5. Select the Bluetooth proxy paired with the valve. The integration verifies the device model before creating the entry.

### Schedules stored on the valve

In **Developer Tools → Actions**, select a Shelly BLU TRV action and choose
one Shelly BLU TRV climate entity. Ignored discoveries have no climate entity
and stay out of this list. In YAML, use `valve` with the climate entity ID.
Existing actions using `config_entry_id` still work. Supply only one of these fields.
For example, set 20.5 °C at 07:30 on weekdays and capture the new rule ID:

```yaml
action: shelly_blu_trv.add_schedule_rule
data:
  valve: climate.office
  timespec: "0 30 7 * * MON-FRI"
  target_c: 20.5
response_variable: created
```

| Action under `shelly_blu_trv` | Additional fields | Response |
| --- | --- | --- |
| `list_schedule_rules` | None | Required. `schedule_rev` and `rules` with `rule_id`, `enable`, `timespec` and `target_C` or `pos` |
| `add_schedule_rule` | `timespec` and either `target_c` (5–30 °C) or integer `pos` (0–100%). Optional `enable` defaults to true on the valve | Optional. `created.rule_id` in the example |
| `update_schedule_rule` | `rule_id` and at least one changed field from add. Use only one target per call | None |
| `remove_schedule_rule` | `rule_id` from list or add | None |

To pause a single rule, use its ID from `list_schedule_rules`. Set `enable`
to `true` to resume it. The time and target stay unchanged.

```yaml
action: shelly_blu_trv.update_schedule_rule
data:
  valve: climate.office
  rule_id: 0
  enable: false
```

Use six [Shelly cron](https://github.com/mongoose-os-libs/cron) fields
(seconds, minutes, hours, day, month, weekday) without leading zeros.
Lists, ascending ranges, wildcard intervals and uppercase three-letter month
and weekday names are supported. The [TRV API](https://shelly-api-docs.shelly.cloud/docs-ble/Devices/BLU_ZB/trv/#trvaddschedulerule)
documents ten slots. If a change is unconfirmed, **list rules before retrying**.
The valve may have applied the change even if its reply was lost. The integration
retries schedule reads automatically, but sends each change only once. If any returned
rule is malformed, the list action fails instead of returning a partial schedule.

#### Schedule switches on a dashboard

When `TRV.GetStatus` reports a non-negative integer `schedule_rev` (including
zero), the integration creates a switch for each rule. The name shows the rule
ID, time and target. Add the switches to a native Entities card using the
entity IDs from your valve. For example:

```yaml
type: entities
title: Office schedules
show_header_toggle: false
entities:
  - switch.office_schedule_0
  - switch.office_schedule_1
```

The card reads the in-memory cache. There is no separate polling timer.
The first supported status and subsequent revision changes trigger a list
read on the existing BLE connection. Schedule writes also refresh the list on
that connection. Changes made elsewhere appear after a status poll reports
the new revision. If a refresh fails, switches become unavailable. After a
temporary Bluetooth failure or a lost write reply, the integration tries one
list read on the next successful status poll. This uses the open connection
and never repeats the write. If the read fails again, run
`list_schedule_rules` to refresh manually without waiting for a new revision.
Valves without a revision still have the actions, with no automatic list reads.

Hardware verification is pending. Shelly describes scheduling with a BLU
Gateway. Direct BLE firmware support, clock accuracy, local time and daylight
saving behavior, and execution of position rules in the current thermostat
mode remain unverified. These actions do not set the valve clock.

### External temperature feed

The TRV has a built-in temperature sensor, but it reads higher than actual room temperature due to proximity to the radiator. You can feed a more accurate room temperature from an external sensor using an automation:

```yaml
alias: Push room temperature to TRV
description: Send room temperature to TRVs every 5 minutes
triggers:
  - trigger: time_pattern
    minutes: /5
conditions:
  - condition: not
    conditions:
      - condition: state
        entity_id: sensor.tempsensor_wohnzimmer_temperature
        state: unavailable
actions:
  - action: number.set_value
    target:
      entity_id:
        - number.shelly_blu_trv_wz1_external_temperature
    data:
      value: "{{ states('sensor.tempsensor_wohnzimmer_temperature') | float }}"
mode: single
```

## Architecture

```
BTHome Advertisements (passive, every ~8s)
  TRV → ESPHome BT Proxy → HA Bluetooth → Coordinator → Entities

RPC Commands (active, on-demand + 5min poll)
  HA → Coordinator → BLE Client → ESPHome BT Proxy → TRV
```

- **Passive path**: BTHome v2 advertisements are received through any Bluetooth adapter/proxy without connecting. These provide battery, temperatures, and button events.
- **Active path**: RPC commands (set temperature, get full status, calibrate, etc.) require a BLE connection through a bonded proxy. A global lock serializes connections across all TRV instances to avoid overwhelming the proxy.

## Troubleshooting

### Slow BLE connections on Ethernet proxies

On an ESP32 Ethernet proxy using Bluedroid, try this ESPHome build flag and reflash the proxy.
It extended the connection scan window from 30/60 to 60/60 ms in our test.

```yaml
esphome:
  build_flags:
    - "-DBTM_BLE_SCAN_FAST_WIN=BTM_BLE_SCAN_FAST_INT"
```

### Bluetooth authentication failed

After a Home Assistant restart or entry reload, the first authentication failure
before a successful pairing or status read pauses Bluetooth requests for 5 minutes
without a notification. If authentication fails again before either succeeds,
the integration notifies you and pauses requests for 30 minutes.

If control still fails, open the valve's device page in Home Assistant and
put that valve in [BLE pairing mode](#pairing). While `bLE` flashes, press
**Reconnect Bluetooth** once under **Diagnostic**. This requests one status
read through the selected proxy, even during a pause. A valid reply updates
the valve state and clears the pause. The button leaves the clock, target
temperature and schedules alone. There is no need to reload the entry.
Keep **Refresh status** for routine use. It respects the pause.

To investigate a failure, choose **Download diagnostics** on the integration
entry before reloading it or restarting Home Assistant. The `first_pair_failure`
field records the first failed pairing attempt in the latest series of failed
connections. It includes the UTC time, GATT code, exception type and pairing
code when available. After a successful pairing or status read it stays in
memory with a recovery timestamp until the next failure. A successful retry
on the same link produces no new record. A disconnect alone does not show
whether either device deleted its pairing.

### TRV supports max 4 bonded peers

If you have multiple BT proxies, each TRV needs to be paired with each proxy that might be used to send commands. The TRV supports up to 4 bonded devices.

### Valve position shows "unknown"

The valve position is only available through active RPC polling (every 5 minutes by default). If the connection fails, the last known value is preserved. The position will update on the next successful poll.

## Running the tests

Use Python 3.14.2 or later in the 3.14 series on Linux. From the repository
root, run these commands to test Home Assistant with a simulated BLE radio.

```sh
python3.14 -m venv .venv
.venv/bin/python -m pip install -r requirements-test.txt
.venv/bin/python -m unittest discover -s tests -v
```

## License

MIT
