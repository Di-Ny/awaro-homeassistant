"""Diagnostics download: the state of the box and its sensors, secrets masked
(keys, passwords, tokens, the path of integration URLs, the Matter pairing
code, Wi-Fi names, the web user name)."""

from __future__ import annotations

from typing import Any

from awaro.redact import mask_url, redact_obj

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant

from .const import CONF_WEBHOOK_ID, CONF_WEBHOOK_TOKEN
from .coordinator import AwaroCoordinator

TO_REDACT = {
    CONF_PASSWORD,
    CONF_USERNAME,
    CONF_WEBHOOK_ID,
    CONF_WEBHOOK_TOKEN,
    "ssid",
    "wifi_ssid",
    "wifi_ssid2",
    "wifi_pswd",
    "wifi_pswd2",
    "wifi_eap_id",
    "wifi_eap_user",
    "wifi_eap_ca",
    "authuser",
    "appkey",
    "nwkskey",
    "appskey",
    "qr",
    "code",
    "token",
    "user",
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    coordinator: AwaroCoordinator = entry.runtime_data
    lns = redact_obj(coordinator.lns_state)          # hooks: user, URL paths; Matter code
    for hook in lns.get("hooks") or []:
        if isinstance(hook, dict) and hook.get("url"):
            hook["url"] = mask_url(hook["url"])
    return async_redact_data(
        {
            "entry": {"title": entry.title, "data": dict(entry.data)},
            "link": {
                "transport": coordinator.transport,
                "data_link": coordinator.data_link,
                "usbapi": coordinator.usbapi,
                "port": coordinator.link.port if coordinator.link else None,
                "connected": coordinator.link.connected if coordinator.link else None,
                "push_problem": coordinator.push_problem,
                "push_detail": coordinator.push_detail,
                "last_update_success": coordinator.last_update_success,
            },
            "status": redact_obj(coordinator.status),
            "info": redact_obj(coordinator.info),
            "lns": lns,
            "units": coordinator.units,
            "sensors": {
                ident: {
                    "name": s.name,
                    "decoder": s.decoder,
                    "vendor": s.vendor,
                    "class": s.devclass,
                    "status": s.status,
                    "on_box": s.on_box,
                    "rssi": s.rssi,
                    "snr": s.snr,
                    "sf": s.sf,
                    "fcnt": s.fcnt,
                    "last_seen": s.last_seen.isoformat() if s.last_seen else None,
                    "values": s.values,
                    "fields": {
                        n: [m.unit, m.device_class, m.decimals] for n, m in s.fields.items()
                    },
                }
                for ident, s in coordinator.sensors.items()
            },
        },
        TO_REDACT,
    )
