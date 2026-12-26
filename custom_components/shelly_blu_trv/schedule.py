"""Shelly schedule RPC names and wire format."""

import math

import voluptuous as vol
from homeassistant.helpers import config_validation as cv

LIST = "Trv.ListScheduleRules"
ADD = "Trv.AddScheduleRule"
UPDATE = "Trv.UpdateScheduleRule"
REMOVE = "Trv.RemoveScheduleRule"
WRITES = {ADD, UPDATE, REMOVE}


def number(value):
    if type(value) not in (int, float) or (
        isinstance(value, float) and not math.isfinite(value)
    ):
        raise vol.Invalid("Expected a number")
    return value


_NON_NEGATIVE_INT = vol.All(number, int, vol.Range(min=0))
RULE_ID = {vol.Required("rule_id"): _NON_NEGATIVE_INT}
POSITION = vol.All(number, int, vol.Range(min=0, max=100))
# Existing firmware rules may use cron syntax or temperature limits outside
# the action input limits. Check their wire format without rewriting them.
_LISTED_RULE = vol.All(
    vol.Schema(
        RULE_ID
        | {
            vol.Required("enable"): bool,
            vol.Required("timespec"): vol.All(str, vol.Match(r"(?s).*\S")),
            vol.Exclusive("target_C", "target"): number,
            vol.Exclusive("pos", "target"): POSITION,
        },
        extra=vol.ALLOW_EXTRA,
    ),
    cv.has_at_least_one_key("target_C", "pos"),
)
LIST_RESPONSE = vol.Schema(
    {
        vol.Required("schedule_rev"): _NON_NEGATIVE_INT,
        vol.Required("rules"): [_LISTED_RULE],
    },
    extra=vol.ALLOW_EXTRA,
)
ADD_RESPONSE = vol.Schema(RULE_ID, extra=vol.ALLOW_EXTRA)
