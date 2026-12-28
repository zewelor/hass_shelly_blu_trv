# Shelly BLU TRV for Home Assistant

Control radiator valves locally over Bluetooth. Set the temperature, turn heating
on or off, use boost and manage schedules stored on the valve. You need Home Assistant
2026.3 or later and a Bluetooth adapter or proxy in range that supports **active connections**.
You can use an ESPHome Bluetooth proxy without a Shelly gateway.

## Supported devices and limitations

This integration supports the **Shelly BLU TRV** (`SBTR-001AEU`). Setup checks
that the valve reports model `BluTRV`, even when you enter an address manually.
Other Shelly devices, including Wi-Fi radiator valves, are unsupported.

A passive Bluetooth scanner can receive broadcasts but cannot pair, read
full status or send commands. Local heating control works without internet
access. Firmware checks need internet access and only report new versions.

## Installation

1. Open **Settings → Marketplace → Add from link** and add
   `https://github.com/zewelor/hass_shelly_blu_trv`.
2. Install **Shelly BLU TRV**. For a specific beta, choose **⋮ → Install another version**.
3. Restart Home Assistant after an update. Keep your existing valve entries.

For future betas, enable the **Pre-release** entity on the repository’s
[Marketplace](https://www.home-assistant.io/integrations/marketplace/) device
and turn it on.

Alternatively, add the same URL to [HACS](https://www.hacs.xyz/docs/faq/custom_repositories/)
as an integration, or copy `custom_components/shelly_blu_trv` into your
configuration’s `custom_components/` directory. Install only one copy.

## Pairing

1. Go to **Settings → Devices & services → Add integration → Shelly BLU TRV**.
2. Under **Device or MAC address**, select the valve or enter its Bluetooth
   address, such as `02:00:00:00:AB:CD`. If Home Assistant discovered the valve
   automatically, confirm the address shown. **Device name** is the label for
   this valve. You can keep the suggested name or enter a room name.
3. Choose a **Preferred Bluetooth proxy**. **Auto (best available)** lets the
   integration choose a connection and change it as availability changes.
   Selecting a specific proxy keeps active connections on that proxy. If it
   goes offline, the integration will wait for it instead of switching proxies.
4. If the valve is already paired with that proxy, continue setup. Otherwise,
   [press the valve’s button once](https://kb.shelly.cloud/knowledge-base/shelly-blu-trv)
   and confirm setup while `bLE` flashes. Do not hold the button.

To change the preferred proxy, open the valve’s options under **Settings →
Devices & services → Shelly BLU TRV**. Changing the preferred proxy reloads
only that valve’s entry. The Bluetooth adapter or proxy stores the pairing
keys. There’s no password to update in Home Assistant. A different proxy
may need to pair with the valve.

## Removing the integration

1. Open **Settings → Devices & services → Integrations → Shelly BLU TRV**.
2. Next to the valve entry you want to remove, select **⋮ → Delete** and confirm.
3. Repeat for each remaining valve to remove the integration from Home Assistant.

Removing an entry does not send an unpair command or delete schedules on the
valve. If you want to delete rules, [remove them](#remove-a-rule) before
deleting the entry.

## Entities and updates

Each valve has its own device page. Use **Identify** to display `HELLO` on
the valve if you’re unsure which radiator you’ve selected.

| Entity type | What you can do or read |
| --- | --- |
| Climate | Select Heat or Off, set a target in 0.5 °C steps, or choose `boost` for 30 minutes and `none` to cancel. The valve supplies the target limits, which default to 5–30 °C. |
| Sensor | Battery percentage, current temperature, target temperature, external temperature and valve position. Bluetooth signal strength and Last successful status read are disabled by default. |
| Binary sensor | Battery low, Not calibrated, Not mounted, Boost active and Override active. |
| Number | Send an external temperature (−40 to 60 °C) or set the minimum valve position (0–100%). |
| Switch | Toggle Floor heating mode and Silent mode, or pause and resume individual schedule rules when the valve reports a schedule revision. |
| Button | Calibrate, Sync time, Identify, Refresh status and Reconnect Bluetooth. |
| Update | Compare the installed firmware with the latest version. Install firmware separately. |

Bluetooth broadcasts update battery, temperatures and signal strength as
they arrive. The integration requests full status about every five minutes
and normally reads configuration and device information hourly. Commands
to valves on the same proxy run one at a time, so reads can be delayed.
Rapid temperature changes replace pending requests. Home Assistant reports
an error if it cannot verify the final target within 60 seconds.

Enabled firmware entities share a check of
[Shelly’s version file](https://repo.shelly.cloud/firmware/BLE_DEVICES/SBTR-001AEU.txt)
when the first one loads and daily thereafter.

## Schedules stored on the valve

When the valve reports a schedule revision, each rule gets a switch showing
its ID, time and target. Turn a switch off to pause a rule without deleting
it. After an edit on the valve, the next full status read detects the changed
revision and refreshes the switches. Use **Refresh status** to check sooner.
If the valve omits the revision, use the actions below to manage rules.

In **Developer Tools → Actions**, choose a Shelly BLU TRV action and select
one valve. In the script examples below, replace `climate.office` with that
valve’s climate entity. All four actions require `valve`. Existing YAML can
use `config_entry_id` instead. Supply only one of these fields.
See the [action definitions](custom_components/shelly_blu_trv/services.yaml)
for the selectors shown in Home Assistant.

### List rules

`shelly_blu_trv.list_schedule_rules` needs only `valve`. Scripts must set
`response_variable` to capture the schedule revision (`schedule_rev`) and
the list of `rules`. Each rule includes `rule_id`, `enable`, `timespec` and
either `target_C` or `pos`. Note the uppercase C in the response.

```yaml
action: shelly_blu_trv.list_schedule_rules
data:
  valve: climate.office
response_variable: schedule
```

### Add a rule

`shelly_blu_trv.add_schedule_rule` requires `valve`, `timespec` and exactly
one of `target_c` or `pos`. The same fields can be used when updating a rule.

| Field | Value |
| --- | --- |
| `timespec` | Shelly cron expression in seconds, minutes, hours, day of month, month and day of week order. Omit leading zeros. |
| `target_c` | Target temperature from 5 to 30 °C. |
| `pos` | Valve position from 0 to 100%, as a whole number. |
| `enable` | Optional. Use `true` to enable the rule or `false` to pause it. |

This example requests 20.5 °C at 07:30 on weekdays by the valve’s clock.
Each time the valve entry loads, the integration attempts to set the valve’s
clock and time zone to UTC. **Sync time** does the same on demand. Account
for your local offset and daylight saving time when choosing a rule. The optional
`response_variable` saves the new rule’s ID as `created.rule_id`.

```yaml
action: shelly_blu_trv.add_schedule_rule
data:
  valve: climate.office
  timespec: "0 30 7 * * MON-FRI"
  target_c: 20.5
response_variable: created
```

### Update a rule

`shelly_blu_trv.update_schedule_rule` requires `valve`, `rule_id` and at least
one of `timespec`, `target_c`, `pos` or `enable`. Choose at most one of
`target_c` and `pos`. The action returns no response data.

To pause a rule, replace `3` with its nonnegative integer ID from list or add.

```yaml
action: shelly_blu_trv.update_schedule_rule
data:
  valve: climate.office
  rule_id: 3
  enable: false
```

### Remove a rule

`shelly_blu_trv.remove_schedule_rule` requires `valve` and `rule_id`. Replace
`3` with the nonnegative integer ID of the rule you want to delete. The action
returns no response data.

```yaml
action: shelly_blu_trv.remove_schedule_rule
data:
  valve: climate.office
  rule_id: 3
```

**If a change times out or a switch cannot confirm it, [list the rules](#list-rules)
before retrying.** The valve may have applied the change. Compare the returned
IDs and settings with what you requested to avoid creating a duplicate rule.
Check the valve’s clock and confirm that the rule runs as expected.
The [automated tests](tests/test_runtime.py) simulate Bluetooth.

## Automation examples

Paste each example into a separate automation’s YAML editor and replace the
example entity IDs with your own.

### Use a room thermometer

If the radiator warms the valve’s built-in sensor, send readings from a
thermometer elsewhere in the room. Use the valve’s **External temperature**
number as the destination. The sensor of the same name shows what the valve
broadcasts. This example assumes both entities use °C and skips missing or
out-of-range readings.

```yaml
alias: Send office temperature to the radiator valve
triggers:
  - trigger: time_pattern
    minutes: "/2"
variables:
  reading: "{{ states('sensor.office_thermometer') | float(none) }}"
conditions:
  - condition: template
    value_template: "{{ reading is number and -40 <= reading <= 60 }}"
actions:
  - action: number.set_value
    target:
      entity_id: number.office_external_temperature
    data:
      value: "{{ reading | round(1) }}"
```

The automation runs every two minutes even when the reading stays constant.
The integration skips writes less than a minute apart and changes below
0.3 °C. After ten minutes it accepts the next reading even if unchanged.
The automation must keep supplying readings for these periodic updates.

### Warm the bathroom before a morning shower

This automation starts a 30-minute boost at 06:30 Home Assistant time.
Use a [rule stored on the valve](#add-a-rule) for a recurring temperature
target that should also run while Home Assistant is offline.

```yaml
alias: Boost the bathroom radiator in the morning
triggers:
  - trigger: time
    at: "06:30:00"
actions:
  - action: climate.set_preset_mode
    target:
      entity_id: climate.bathroom
    data:
      preset_mode: boost
```

## Troubleshooting

### Some entities are unavailable

If a status read fails, the climate entity, valve position, minimum valve
position, switches and binary sensors become unavailable until a successful
read. Temperature sensors keep showing readings from Bluetooth broadcasts.
If the last temperature came only from a status read, the sensor waits for a
new reading. Battery broadcasts keep updating. If Home Assistant
loses the Bluetooth signal entirely, all entities become unavailable until the
signal returns. The integration retries status reads automatically.
If a reply omits the valve position, the position is unknown until another
read supplies it. If Shelly’s firmware check fails, only the firmware update
entity becomes unavailable. Local control keeps working.

### Check when the valve last responded

Open the valve’s options to see its last successful status read in Home Assistant’s time zone.
A dash means no successful read since startup or reload. Use **Refresh status**
on the device page, then reopen options to see the result. Refresh reports
an error if the read fails or authentication is paused. The previous successful
read time stays unchanged.

For automations, enable the **Last successful status read** sensor. It’s disabled
by default for new valves to avoid frequent history entries. Existing settings stay unchanged.

### Bluetooth authentication warning in Repairs

If the integration cannot restore a secure connection, **Settings → System →
Repairs** shows the affected valve and the retry pause (5 or 30 minutes).
The first authentication failure at startup allows a five-minute retry
before raising a warning.

1. Check that the selected proxy is online, in range and paired with this valve.
2. To retry during the pause, [press the valve’s button once](#pairing).
   While `bLE` flashes, press **Reconnect Bluetooth** once on its device page.
   This reads status without changing the target or schedules. A successful
   status read clears the warning.
3. If the problem persists, download diagnostics before restarting or
   reloading. The report includes `first_pair_failure` and timings for up to
   20 recent Bluetooth attempts.

### ESPHome Bluetooth proxy troubleshooting

Start with the [ESPHome Bluetooth proxy defaults](https://esphome.io/components/bluetooth_proxy/).
Temperature and battery broadcasts can arrive even when **Refresh status**
fails. Check `failed_stage` in the valve’s `ble_attempts` diagnostics.

- **Missing broadcasts** — The [BLE tracker](https://esphome.io/components/esp32_ble_tracker/)
  listens for `window` during each `interval`. On Ethernet we tried 320 ms
  instead of 30 ms every 320 ms. This leaves less radio time for connections.
- **Connection setup** (`connect`) — Check range, pairing and active connection
  support first. ESPHome pauses the tracker while connecting. The experimental
  [build flag](https://esphome.io/components/esphome/#build_flags) below extended
  Bluedroid’s separate setup window from 30 to 60 ms every 60 ms.
- **During a request** (`response` or `verify`) — If ESPHome logs confirm
  repeated drops before the reply, try `connection_scan_window: 30ms` under
  `scan_parameters` to shorten scans while connected. We haven’t tested this
  option. Disconnecting after a completed request is normal.

**Tested example for an Ethernet-only ESP32** (ESPHome 2026.12.2, ESP-IDF 6.1.1).
Merge these settings into the proxy’s existing YAML. Test one change at a time.

```yaml
esp32_ble_tracker:
  scan_parameters:
    interval: 320ms
    window: 320ms

esphome:
  build_flags:
    - "-DBTM_BLE_SCAN_FAST_WIN=BTM_BLE_SCAN_FAST_INT"
```

With the tracker at 320/320 ms in both runs, a distant valve returned full
status in 25/30 trials without the flag and 30/30 with it. The flag relies
on Bluedroid internals. Recheck it after ESP-IDF upgrades.

## Tests

On Linux with Python 3.14.2 or later in the 3.14 series, activate a virtual environment and run

```sh
python -m pip install -r requirements-test.txt
python -m unittest discover -s tests -v
```

To check line coverage with the optional `coverage` package (tested with
7.18.1), run the following commands. The targets are 100% for `config_flow.py`
and more than 95% for each other module.

```sh
python -m coverage run --source=custom_components/shelly_blu_trv -m unittest discover -s tests
python -m coverage report --precision=2 --show-missing
```

[MIT license](LICENSE)
