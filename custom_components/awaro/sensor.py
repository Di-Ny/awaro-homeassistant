"""Sensors: the box's health, and every value its LoRaWAN sensors report."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    SIGNAL_STRENGTH_DECIBELS,
    SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
    EntityCategory,
    UnitOfInformation,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DATA_LINKS, TRANSPORT_USB
from .coordinator import AwaroCoordinator
from .entity import AwaroBoxEntity, AwaroSensorEntity

PARALLEL_UPDATES = 0

# Units as Home Assistant spells them; the box may write "C" or "hpa".
UNIT_FIX = {"c": "°C", "°c": "°C", "hpa": "hPa", "pa": "Pa", "v": "V", "mv": "mV",
            "a": "A", "ma": "mA", "w": "W", "kwh": "kWh", "lx": "lx", "ppm": "ppm",
            "dbm": "dBm", "db": "dB"}
CLASS_UNITS = {
    SensorDeviceClass.TEMPERATURE: {"°C"},
    SensorDeviceClass.HUMIDITY: {"%"},
    SensorDeviceClass.BATTERY: {"%"},
    SensorDeviceClass.VOLTAGE: {"V", "mV"},
    SensorDeviceClass.PRESSURE: {"Pa", "hPa"},
    SensorDeviceClass.ILLUMINANCE: {"lx"},
    SensorDeviceClass.SIGNAL_STRENGTH: {"dBm", "dB"},
    SensorDeviceClass.CURRENT: {"A", "mA"},
    SensorDeviceClass.POWER: {"W"},
    SensorDeviceClass.ENERGY: {"kWh"},
    SensorDeviceClass.CO2: {"ppm"},
}


def normalize_unit(unit: str | None) -> str | None:
    if not unit:
        return None
    return UNIT_FIX.get(unit.lower(), unit)


def device_class_for(cls: str | None, unit: str | None) -> SensorDeviceClass | None:
    """The firmware's device class, kept only when Home Assistant accepts it
    with this unit."""
    if not cls:
        return None
    try:
        dc = SensorDeviceClass(cls)
    except ValueError:
        return None
    return dc if unit in CLASS_UNITS.get(dc, set()) else None


@dataclass(frozen=True, kw_only=True)
class BoxSensorDescription(SensorEntityDescription):
    """A value of the box's own state."""

    value_fn: Callable[[AwaroCoordinator], Any]
    usb_stream: bool = False       # also available without the USB API


BOX_SENSORS: tuple[BoxSensorDescription, ...] = (
    BoxSensorDescription(
        key="temperature",
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda c: (c.status.get("sys") or {}).get("temp"),
    ),
    BoxSensorDescription(
        key="wifi_signal",
        translation_key="wifi_signal",
        device_class=SensorDeviceClass.SIGNAL_STRENGTH,
        native_unit_of_measurement=SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        usb_stream=True,
        value_fn=lambda c: ((c.status.get("net") or {}).get("rssi") or c.info.get("rssi"))
        or None,
    ),
    BoxSensorDescription(
        key="sensors",
        translation_key="sensors",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda c: (c.status.get("lns") or {}).get("devices"),
    ),
    BoxSensorDescription(
        key="last_radio_frame",
        translation_key="last_radio_frame",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda c: c.last_radio,
    ),
    BoxSensorDescription(
        key="started",
        translation_key="started",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        usb_stream=True,
        value_fn=lambda c: c.started,
    ),
    BoxSensorDescription(
        key="free_memory",
        translation_key="free_memory",
        device_class=SensorDeviceClass.DATA_SIZE,
        native_unit_of_measurement=UnitOfInformation.BYTES,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda c: (c.status.get("sys") or {}).get("heap"),
    ),
    BoxSensorDescription(
        key="lorawan_mode",
        translation_key="lorawan_mode",
        device_class=SensorDeviceClass.ENUM,
        options=["local", "forward"],
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda c: c.lns_state.get("mode") or (c.status.get("lns") or {}).get("mode"),
    ),
    BoxSensorDescription(
        key="data_link",
        translation_key="data_link",
        device_class=SensorDeviceClass.ENUM,
        options=DATA_LINKS,
        entity_category=EntityCategory.DIAGNOSTIC,
        usb_stream=True,
        value_fn=lambda c: c.data_link,
    ),
)


@dataclass(frozen=True, kw_only=True)
class RadioSensorDescription(SensorEntityDescription):
    """A diagnostic value of one LoRaWAN sensor."""

    value_fn: Callable[[Any], Any]


RADIO_SENSORS: tuple[RadioSensorDescription, ...] = (
    RadioSensorDescription(
        key="rssi",
        translation_key="rssi",
        device_class=SensorDeviceClass.SIGNAL_STRENGTH,
        native_unit_of_measurement=SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda s: s.rssi,
    ),
    RadioSensorDescription(
        key="snr",
        translation_key="snr",
        native_unit_of_measurement=SIGNAL_STRENGTH_DECIBELS,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda s: s.snr,
    ),
    RadioSensorDescription(
        key="spreading_factor",
        translation_key="spreading_factor",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda s: s.sf,
    ),
    RadioSensorDescription(
        key="last_seen",
        translation_key="last_seen",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda s: s.last_seen,
    ),
    RadioSensorDescription(
        key="frame_counter",
        translation_key="frame_counter",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda s: s.fcnt,
    ),
    RadioSensorDescription(
        key="join_status",
        translation_key="join_status",
        device_class=SensorDeviceClass.ENUM,
        options=["never", "joined", "active"],
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda s: s.status if s.status in ("never", "joined", "active") else None,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Box sensors now; sensor values as they appear."""
    coordinator: AwaroCoordinator = entry.runtime_data
    stream_only = coordinator.transport == TRANSPORT_USB and not coordinator.usbapi
    async_add_entities(
        AwaroBoxSensor(coordinator, d)
        for d in BOX_SENSORS
        if d.usb_stream or not stream_only
    )

    @callback
    def add(keys: list[tuple[str, str]]) -> None:
        entities: list[SensorEntity] = []
        for ident, name in keys:
            if ident not in coordinator.sensors:
                continue
            if name:
                entities.append(AwaroValueSensor(coordinator, ident, name))
            else:
                entities.extend(AwaroRadioSensor(coordinator, ident, d) for d in RADIO_SENSORS)
        async_add_entities(entities)

    entry.async_on_unload(coordinator.register_entity_adder(add))


class AwaroBoxSensor(AwaroBoxEntity, SensorEntity):
    """A value of the box's state."""

    entity_description: BoxSensorDescription

    def __init__(self, coordinator: AwaroCoordinator, description: BoxSensorDescription) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> Any:
        return self.entity_description.value_fn(self.coordinator)


def _restored(value: Any) -> Any:
    if isinstance(value, (int, float)) or value is None:
        return value
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


class AwaroValueSensor(AwaroSensorEntity, RestoreSensor):
    """One decoded value of a LoRaWAN sensor (temperature, humidity...)."""

    def __init__(self, coordinator: AwaroCoordinator, ident: str, field: str) -> None:
        super().__init__(coordinator, ident)
        self.field = field
        # Decoded field names hold only letters, digits and "_": "-" separates.
        self._attr_unique_id = f"{ident}-{field}"
        self._attr_name = field.replace("_", " ").strip().capitalize() or field
        meta = coordinator.sensors[ident].fields.get(field)
        unit = normalize_unit(meta.unit if meta else None)
        dc = device_class_for(meta.device_class if meta else None, unit)
        self._attr_native_unit_of_measurement = unit
        self._attr_device_class = dc
        # Show the decimals the decoder gives: without this Home Assistant
        # rounds a battery of 3.774 V to "4 V" (seen on the bench).
        if meta is not None and meta.decimals is not None:
            self._attr_suggested_display_precision = meta.decimals
        self._attr_state_class = (
            SensorStateClass.TOTAL_INCREASING
            if dc == SensorDeviceClass.ENERGY
            else SensorStateClass.MEASUREMENT
        )
        if dc in (SensorDeviceClass.BATTERY, SensorDeviceClass.VOLTAGE) and field.lower().startswith("bat"):
            self._attr_entity_category = EntityCategory.DIAGNOSTIC

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        s = self.sensor
        if s is not None and self.field not in s.values:
            last = await self.async_get_last_sensor_data()
            if last is not None:
                s.values[self.field] = _restored(last.native_value)

    @property
    def native_value(self) -> Any:
        s = self.sensor
        return None if s is None else s.values.get(self.field)


class AwaroRadioSensor(AwaroSensorEntity, RestoreSensor):
    """Radio diagnostics of a LoRaWAN sensor: RSSI, SNR, SF, last seen..."""

    entity_description: RadioSensorDescription

    def __init__(self, coordinator: AwaroCoordinator, ident: str,
                 description: RadioSensorDescription) -> None:
        super().__init__(coordinator, ident)
        self.entity_description = description
        # ":" never appears in a field name: no clash with a decoded "rssi"
        self._attr_unique_id = f"{ident}:{description.key}"

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        s = self.sensor
        key = self.entity_description.key
        if s is None or self.entity_description.value_fn(s) is not None:
            return
        last = await self.async_get_last_sensor_data()
        if last is None or last.native_value is None:
            return
        value = last.native_value
        if key == "last_seen":
            if isinstance(value, datetime):
                s.last_seen = value
        elif key == "rssi":
            s.rssi = _restored(value)
        elif key == "snr":
            s.snr = _restored(value)
        elif key == "spreading_factor":
            v = _restored(value)
            s.sf = int(v) if v is not None else None
        elif key == "frame_counter":
            v = _restored(value)
            s.fcnt = int(v) if v is not None else None

    @property
    def native_value(self) -> Any:
        s = self.sensor
        return None if s is None else self.entity_description.value_fn(s)
