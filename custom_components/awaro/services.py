"""Action `awaro.send_downlink`: queue a downlink on the box for one sensor."""

from __future__ import annotations

import re

from awaro.errors import AwaroError, UsageError
import voluptuous as vol

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv, device_registry as dr

from .const import (
    ATTR_CONFIRMED,
    ATTR_DEVICE_ID,
    ATTR_PAYLOAD,
    ATTR_PORT,
    DOMAIN,
    SERVICE_SEND_DOWNLINK,
)

SCHEMA_DOWNLINK = vol.Schema(
    {
        vol.Required(ATTR_DEVICE_ID): cv.string,
        vol.Required(ATTR_PORT): vol.All(vol.Coerce(int), vol.Range(min=1, max=223)),
        vol.Required(ATTR_PAYLOAD): cv.string,
        vol.Optional(ATTR_CONFIRMED, default=False): cv.boolean,
    }
)


def _target(hass: HomeAssistant, device_id: str):
    """(coordinator, ident) of a sensor device of this integration."""
    device = dr.async_get(hass).async_get(device_id)
    if device is None:
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="unknown_device")
    ident = next((i for d, i in device.identifiers if d == DOMAIN), None)
    # Home Assistant 2026.8: a device belongs to one config entry
    # (config_entry_id); before, to a set of them (config_entries).
    owner = getattr(device, "config_entry_id", None)
    entry_ids = [owner] if owner else list(device.config_entries)
    for entry_id in entry_ids:
        entry = hass.config_entries.async_get_entry(entry_id)
        if entry is None or entry.domain != DOMAIN:
            continue
        if entry.state is not ConfigEntryState.LOADED:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="not_loaded")
        coordinator = entry.runtime_data
        if ident is None or ident == coordinator.mac or ident not in coordinator.sensors:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="not_a_sensor")
        return coordinator, ident
    raise ServiceValidationError(translation_domain=DOMAIN, translation_key="unknown_device")


async def _async_send_downlink(call: ServiceCall) -> ServiceResponse:
    coordinator, ident = _target(call.hass, call.data[ATTR_DEVICE_ID])
    if coordinator.api is None:
        raise HomeAssistantError(translation_domain=DOMAIN, translation_key="needs_usb_api")
    payload = re.sub(r"\s", "", call.data[ATTR_PAYLOAD])
    try:
        res = await coordinator.api.downlink(
            ident, call.data[ATTR_PORT], payload, confirmed=call.data[ATTR_CONFIRMED]
        )
    except UsageError as err:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="invalid_downlink",
            translation_placeholders={"error": str(err)},
        ) from err
    except AwaroError as err:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="box_refused",
            translation_placeholders={"error": str(err)},
        ) from err
    if not res.ok:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="downlink_refused",
            translation_placeholders={"code": str(res.code), "reason": res.reason},
        )
    s = coordinator.sensors[ident]
    return {
        "accepted": True,
        "verdict": res.code,
        "reason": res.reason,
        "sensor": s.display_name,
        "delivery": "now" if (s.devclass or "").upper() == "C" else "after_next_uplink",
    }


def async_setup_services(hass: HomeAssistant) -> None:
    hass.services.async_register(
        DOMAIN,
        SERVICE_SEND_DOWNLINK,
        _async_send_downlink,
        schema=SCHEMA_DOWNLINK,
        supports_response=SupportsResponse.OPTIONAL,
    )
