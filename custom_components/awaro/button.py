"""Buttons of the box: identify (blink its LED), restart."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from awaro.aio import AwaroApi
from awaro.errors import AwaroError

from homeassistant.components.button import (
    ButtonDeviceClass,
    ButtonEntity,
    ButtonEntityDescription,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DOMAIN
from .coordinator import AwaroCoordinator
from .entity import AwaroBoxEntity

PARALLEL_UPDATES = 1


@dataclass(frozen=True, kw_only=True)
class AwaroButtonDescription(ButtonEntityDescription):
    """A button calling one route of the box."""

    press_fn: Callable[[AwaroApi], Awaitable[None]]


BUTTONS: tuple[AwaroButtonDescription, ...] = (
    AwaroButtonDescription(
        key="identify",
        device_class=ButtonDeviceClass.IDENTIFY,
        entity_category=EntityCategory.CONFIG,
        press_fn=lambda api: api.identify(),
    ),
    AwaroButtonDescription(
        key="restart",
        device_class=ButtonDeviceClass.RESTART,
        entity_category=EntityCategory.CONFIG,
        entity_registry_enabled_default=False,
        press_fn=lambda api: api.reboot(),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator: AwaroCoordinator = entry.runtime_data
    async_add_entities(AwaroButton(coordinator, d) for d in BUTTONS)


class AwaroButton(AwaroBoxEntity, ButtonEntity):
    """Identify or restart the box (USB API or network needed)."""

    entity_description: AwaroButtonDescription

    def __init__(self, coordinator: AwaroCoordinator, description: AwaroButtonDescription) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def available(self) -> bool:
        return super().available and self.coordinator.api is not None

    async def async_press(self) -> None:
        api = self.coordinator.api
        if api is None:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="needs_usb_api")
        try:
            await self.entity_description.press_fn(api)
        except AwaroError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="box_refused",
                translation_placeholders={"error": str(err)},
            ) from err
