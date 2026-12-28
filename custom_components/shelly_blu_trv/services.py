"""Home Assistant actions for schedules stored on a Shelly BLU TRV."""

import re

import voluptuous as vol
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.service import async_get_config_entry

from . import schedule
from .const import DOMAIN, TRV_MAX_TEMP, TRV_MIN_TEMP
from .coordinator import COMMAND_FAILED, ShellyBluTrvConfigEntry

_LIST = "list_schedule_rules"
_ADD = "add_schedule_rule"
_UPDATE = "update_schedule_rule"
_REMOVE = "remove_schedule_rule"
_METHODS = {
    _LIST: schedule.LIST,
    _ADD: schedule.ADD,
    _UPDATE: schedule.UPDATE,
    _REMOVE: schedule.REMOVE,
}


def _timespec(value: str) -> str:
    """Validate six Shelly cron fields, including lists, ranges and intervals."""
    fields = value.split()
    if len(fields) != 6:
        raise vol.Invalid("Expected six Shelly cron fields")
    months = [
        "JAN",
        "FEB",
        "MAR",
        "APR",
        "MAY",
        "JUN",
        "JUL",
        "AUG",
        "SEP",
        "OCT",
        "NOV",
        "DEC",
    ]
    days = ["SUN", "MON", "TUE", "WED", "THU", "FRI", "SAT"]
    limits = [
        (0, 59, ()),
        (0, 59, ()),
        (0, 23, ()),
        (1, 31, ()),
        (1, 12, months),
        (0, 6, days),
    ]
    for field, (low, high, names) in zip(fields, limits, strict=True):
        for item in field.split(","):
            span, slash, step = item.partition("/")
            if slash and not re.fullmatch(r"[1-9][0-9]?", step):
                raise vol.Invalid("Invalid cron interval")
            if span == "*":
                continue
            previous = low
            for token in span.split("-", 1):
                if token in names:
                    number = names.index(token) + low
                elif re.fullmatch(r"0|[1-9][0-9]?", token):
                    number = int(token)
                else:
                    raise vol.Invalid(f"Invalid cron field: {field}")
                if not previous <= number <= high:
                    raise vol.Invalid(f"Invalid cron range: {field}")
                previous = number
    return " ".join(fields)


_ENTRY = {
    vol.Exclusive("valve", "valve"): cv.entity_id_or_uuid,
    vol.Exclusive("config_entry_id", "valve"): str,  # Existing YAML actions
}
_TARGET = {
    vol.Exclusive("target_c", "target"): vol.All(
        schedule.number,
        vol.Range(min=TRV_MIN_TEMP, max=TRV_MAX_TEMP),
    ),
    vol.Exclusive("pos", "target"): schedule.POSITION,
    vol.Optional("enable"): bool,
}
_SPEC = vol.All(str, _timespec)
_SCHEMAS = {
    _LIST: vol.Schema(_ENTRY),
    _ADD: vol.All(
        vol.Schema(_ENTRY | _TARGET | {vol.Required("timespec"): _SPEC}),
        cv.has_at_least_one_key("target_c", "pos"),
    ),
    _UPDATE: vol.All(
        vol.Schema(
            _ENTRY | schedule.RULE_ID | _TARGET | {vol.Optional("timespec"): _SPEC}
        ),
        cv.has_at_least_one_key("target_c", "pos", "timespec", "enable"),
    ),
    _REMOVE: vol.Schema(_ENTRY | schedule.RULE_ID),
}


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Resolve the current coordinator at call time."""

    async def handle(call: ServiceCall) -> ServiceResponse:
        rule = dict(call.data)
        entry_id = rule.pop("config_entry_id", None)
        if "valve" in rule:
            entity = er.async_get(hass).async_get(rule.pop("valve"))
            if (
                entity is None
                or entity.domain != "climate"
                or entity.platform != DOMAIN
                or entity.config_entry_id is None
            ):
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="invalid_entity"
                )
            entry_id = entity.config_entry_id
        entry: ShellyBluTrvConfigEntry = async_get_config_entry(hass, DOMAIN, entry_id)
        params = {"id": 0}
        if "rule_id" in rule:
            params["rule_id"] = rule.pop("rule_id")
        if "target_c" in rule:
            rule["target_C"] = rule.pop("target_c")
        if rule:
            params["rule"] = rule

        method = _METHODS[call.service]
        result = await entry.runtime_data.async_rpc_command(method, params)
        if call.service == _LIST:
            if result is COMMAND_FAILED:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="command_failed",
                    translation_placeholders={"method": method},
                )
            try:
                return schedule.LIST_RESPONSE(result)
            except vol.Invalid as err:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="invalid_response",
                    translation_placeholders={"method": method},
                ) from err

        if call.service != _ADD and result is None:
            return None
        unconfirmed = HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="schedule_unconfirmed",
            translation_placeholders={"method": method},
        )
        if call.service == _ADD:
            try:
                return schedule.ADD_RESPONSE(result)
            except vol.Invalid as err:
                raise unconfirmed from err
        raise unconfirmed

    for name, schema in _SCHEMAS.items():
        hass.services.async_register(
            DOMAIN,
            name,
            handle,
            vol.All(schema, cv.has_at_least_one_key("valve", "config_entry_id")),
            supports_response={
                _LIST: SupportsResponse.ONLY,
                _ADD: SupportsResponse.OPTIONAL,
            }.get(name, SupportsResponse.NONE),
        )
