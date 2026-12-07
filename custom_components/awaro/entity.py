"""Base entities of the Awaro integration."""

from __future__ import annotations

from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .coordinator import AwaroCoordinator


class AwaroBoxEntity(CoordinatorEntity[AwaroCoordinator]):
    """An entity of the box itself."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: AwaroCoordinator, key: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.mac}:{key}"
        self._attr_device_info = coordinator.device_info_box()

    @property
    def available(self) -> bool:
        return self.coordinator.box_available


class AwaroSensorEntity(CoordinatorEntity[AwaroCoordinator]):
    """An entity of one LoRaWAN sensor of the box."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: AwaroCoordinator, ident: str) -> None:
        super().__init__(coordinator)
        self.ident = ident
        self._attr_device_info = coordinator.device_info_sensor(ident)

    @property
    def sensor(self):
        return self.coordinator.sensors.get(self.ident)

    @property
    def available(self) -> bool:
        s = self.sensor
        # a sensor deleted on the box (its HA device can then be deleted)
        return self.coordinator.box_available and s is not None and s.on_box is not False
