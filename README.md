# Shelly BLU TRV for Home Assistant

Control radiator valves locally over Bluetooth. Set the temperature, turn heating
on or off, use boost and manage schedules stored on the valve. You need Home Assistant
2026.3 or later and a Bluetooth adapter or proxy in range that supports **active connections**.
You can use an ESPHome Bluetooth proxy without a Shelly gateway.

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

## Schedules stored on the valve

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

This example requests 20.5 °C at 07:30 on weekdays. The optional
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

**If a change times out, list the rules before retrying.** The valve may have
applied it. Check the valve’s clock and confirm that the rule runs as expected.
The [automated tests](tests/test_runtime.py) simulate Bluetooth.

## Everyday use

- **Room sensor** — use `number.set_value` to send a reading in °C to the valve’s
  **External temperature** number entity.
- **Firmware** — enabled firmware entities share a daily check of
  [Shelly’s version file](https://repo.shelly.cloud/firmware/BLE_DEVICES/SBTR-001AEU.txt).
  The integration reports updates. Install valve firmware separately.
- **Temperature changes** — rapid taps replace pending temperature requests.
  Home Assistant reports an error if it cannot verify the final target within 60 seconds.

## Troubleshooting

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

Open the valve’s options to see its last successful status read in Home Assistant’s time zone.
A dash means no successful read since startup or reload. Use **Refresh status**
on the device page, then reopen options to see the result. Refresh reports
an error if the read fails or authentication is paused. The previous successful
read time stays unchanged.

For automations, enable the **Last successful status read** sensor. It’s disabled
by default for new valves to avoid frequent history entries. Existing settings stay unchanged.

If Bluetooth authentication fails, check the selected proxy. To retry during
the pause, put the valve in [pairing mode](#pairing) and press **Reconnect Bluetooth**
once on its device page. This reads status without changing the target or schedules.
Before restarting or reloading, download diagnostics to save `first_pair_failure`
and timings for up to 20 recent Bluetooth attempts.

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
