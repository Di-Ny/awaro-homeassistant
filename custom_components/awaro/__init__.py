"""The Awaro integration: a LoRaWAN gateway with its network server inside,
on USB (the integration holds the port) or on the network (webhook pushed by
the box, polling as a fallback)."""

from __future__ import annotations

import logging

from awaro.errors import AwaroError

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv, issue_registry as ir
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.storage import Store
from homeassistant.helpers.typing import ConfigType

from .const import ALL_ISSUES, DOMAIN, STORAGE_VERSION, TRANSPORT_NETWORK, CONF_TRANSPORT
from .coordinator import AwaroCoordinator
from .services import async_setup_services

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.BUTTON, Platform.SENSOR]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

type AwaroConfigEntry = ConfigEntry[AwaroCoordinator]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the actions once."""
    async_setup_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: AwaroConfigEntry) -> bool:
    """Connect to the box (USB or network) and create its entities."""
    coordinator = AwaroCoordinator(hass, entry)
    await coordinator.async_load()
    await coordinator.async_connect()
    try:
        await coordinator.async_config_entry_first_refresh()
    except BaseException:
        await coordinator.async_close()
        raise
    entry.runtime_data = coordinator
    coordinator.register_box_device()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: AwaroConfigEntry) -> bool:
    """Release the port (USB) or the webhook (network)."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await entry.runtime_data.async_close()
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """The box is removed from Home Assistant: its webhook integration is
    removed from the box, the stored sensor list and the issues deleted."""
    if entry.data.get(CONF_TRANSPORT) == TRANSPORT_NETWORK:
        coordinator = AwaroCoordinator(hass, entry)
        try:
            await coordinator.async_connect_api_only()
            await coordinator.async_remove_hook()
        except AwaroError as err:
            _LOGGER.warning(
                "The webhook integration could not be removed from the box (%s): remove "
                "it on its page /lns, Integrations, row \"Home Assistant\"", err,
            )
    await Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}").async_remove()
    for issue in ALL_ISSUES:
        ir.async_delete_issue(hass, DOMAIN, f"{issue}_{entry.entry_id}")


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: AwaroConfigEntry, device: dr.DeviceEntry
) -> bool:
    """A sensor device can be deleted once it is no longer on the box (to
    delete it from the box, use the options of the integration). The box
    device cannot."""
    coordinator = entry.runtime_data
    for domain, ident in device.identifiers:
        if domain != DOMAIN:
            continue
        if ident == coordinator.mac:
            return False
        s = coordinator.sensors.get(ident)
        if s is not None and s.on_box is True:
            return False             # still declared on the box
        # absent from the box, or a box without the USB API (no sensor list):
        # an explicit deletion by the user; it comes back if it sends again
        coordinator.forget(ident)
    return True
