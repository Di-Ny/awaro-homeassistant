"""Box held on USB: events of the stream become entities, the port is held,
a reboot or a replug is survived, a port held by another program is reported,
an older firmware gives measurements only."""

from __future__ import annotations

import asyncio
import json

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er, issue_registry as ir

from custom_components.awaro.const import DOMAIN
from custom_components.awaro.coordinator import registry_device

from .conftest import BOX_MAC, BY_ID, DEVEUI, declare, usb_entry
from fakeport import EVENT, Console


async def wait(hass: HomeAssistant, cond, timeout: float = 5.0) -> bool:
    for _ in range(int(timeout / 0.02)):
        await hass.async_block_till_done()
        if cond():
            return True
        await asyncio.sleep(0.02)
    return cond()


def push(console: Console, event: dict) -> None:
    console.push("\x1b[0;32mawaro> \x1b[0m@LNS " + json.dumps(event) + "\r\n")


async def setup_usb(hass: HomeAssistant, **data):
    entry = usb_entry(**data)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_events_create_devices_and_entities(hass: HomeAssistant, usb_box) -> None:
    box, console = usb_box
    declare(box)
    entry = await setup_usb(hass)
    assert entry.state is ConfigEntryState.LOADED
    coordinator = entry.runtime_data
    assert coordinator.usbapi is True and coordinator.data_link == "usb"

    box_dev = registry_device(hass, entry.entry_id, BOX_MAC)
    assert box_dev.model == "Awaro LT" and box_dev.sw_version == "3.7.0"
    assert box_dev.name == "awaro-DDEEFF"
    sensor_dev = registry_device(hass, entry.entry_id, DEVEUI)
    assert sensor_dev is not None and sensor_dev.via_device_id == box_dev.id
    assert sensor_dev.name == "cellar" and sensor_dev.model == "LHT65N"

    ent_reg = er.async_get(hass)
    # inventory first: diagnostic entities, no measured value yet
    assert ent_reg.async_get_entity_id("sensor", DOMAIN, f"{DEVEUI}:rssi")
    assert ent_reg.async_get_entity_id("sensor", DOMAIN, f"{DEVEUI}-temp") is None

    push(console, EVENT)
    assert await wait(hass, lambda: ent_reg.async_get_entity_id("sensor", DOMAIN, f"{DEVEUI}-temp"))
    temp_id = ent_reg.async_get_entity_id("sensor", DOMAIN, f"{DEVEUI}-temp")
    state = hass.states.get(temp_id)
    assert state.state == "21.5"
    assert state.attributes["unit_of_measurement"] == "°C"
    assert state.attributes["device_class"] == "temperature"
    assert state.attributes["state_class"] == "measurement"
    rssi = hass.states.get(ent_reg.async_get_entity_id("sensor", DOMAIN, f"{DEVEUI}:rssi"))
    assert float(rssi.state) == -87

    # a new field appears at a later frame: a new entity, no reload
    push(console, dict(EVENT, fcnt=43, fields={
        "temp": {"v": 22.0, "u": "°C", "c": "temperature"},
        "bat": {"v": 95, "u": "%", "c": "battery"},
        "hum": {"v": None, "u": "%", "c": "humidity"},
    }))
    assert await wait(hass, lambda: ent_reg.async_get_entity_id("sensor", DOMAIN, f"{DEVEUI}-bat"))
    bat = ent_reg.async_get(ent_reg.async_get_entity_id("sensor", DOMAIN, f"{DEVEUI}-bat"))
    assert bat.entity_category == "diagnostic"
    assert hass.states.get(temp_id).state == "22.0"
    hum = hass.states.get(ent_reg.async_get_entity_id("sensor", DOMAIN, f"{DEVEUI}-hum"))
    assert hum.state == "unknown"                       # null (NaN) from the box

    # an ABP sensor is named by its DevAddr
    push(console, {"type": "up", "deveui": "0000000000000000", "addr": "26011BDA", "ts": 5,
                   "fcnt": 1, "rssi": -100, "snr": 1.0, "sf": 9,
                   "fields": {"door": {"v": 1, "u": ""}}})
    assert await wait(hass, lambda: ent_reg.async_get_entity_id("sensor", DOMAIN, "26011BDA-door"))

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.state is ConfigEntryState.NOT_LOADED


async def test_values_restored_after_restart(hass: HomeAssistant, usb_box) -> None:
    box, console = usb_box
    declare(box)
    entry = await setup_usb(hass)
    push(console, EVENT)
    ent_reg = er.async_get(hass)
    assert await wait(hass, lambda: ent_reg.async_get_entity_id("sensor", DOMAIN, f"{DEVEUI}-temp"))
    temp_id = ent_reg.async_get_entity_id("sensor", DOMAIN, f"{DEVEUI}-temp")
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert await hass.config_entries.async_setup(entry.entry_id)     # stored list reloaded
    await hass.async_block_till_done()
    state = hass.states.get(temp_id)
    assert state.attributes["unit_of_measurement"] == "°C"           # from the store
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_reboot_is_survived_and_firmware_read_again(hass: HomeAssistant, usb_box, ports) -> None:
    box, console = usb_box
    declare(box)
    entry = await setup_usb(hass)
    coordinator = entry.runtime_data
    ports.unplug(BY_ID)                                  # the box restarts
    assert await wait(hass, lambda: not coordinator.link.connected)
    temp = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{DEVEUI}:rssi")
    assert hass.states.get(temp).state != STATE_UNAVAILABLE   # grace while rebooting
    box.fw = "3.7.1"
    new = Console(box, noisy=False)
    ports.plug("/dev/ttyACM1", new)                      # back under another name
    assert await wait(hass, lambda: coordinator.link.connected, 5)
    assert coordinator.link.port == "/dev/ttyACM1"
    assert await wait(hass, lambda: coordinator.firmware == "3.7.1", 5)
    push(new, EVENT)
    assert await wait(hass, lambda: er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{DEVEUI}-temp"))
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_port_held_by_another_program(hass: HomeAssistant, usb_box, ports) -> None:
    ports.held.add(BY_ID)
    entry = await setup_usb(hass)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    issue = ir.async_get(hass).async_get_issue(DOMAIN, f"port_busy_{entry.entry_id}")
    assert issue is not None and issue.translation_placeholders["port"] == BY_ID
    ports.held.clear()                                   # the bridge service is stopped
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"port_busy_{entry.entry_id}") is None
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_port_missing_retries_setup(hass: HomeAssistant, ports) -> None:
    entry = await setup_usb(hass)
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_old_firmware_measurements_only(hass: HomeAssistant, ports) -> None:
    from .conftest import make_box

    box = make_box(fw="3.6.10")
    console = Console(box, api=False, noisy=False)
    ports.plug(BY_ID, console)
    entry = await setup_usb(hass)
    assert entry.state is ConfigEntryState.LOADED
    coordinator = entry.runtime_data
    assert coordinator.usbapi is False and coordinator.data_link == "usb_stream"
    issue = ir.async_get(hass).async_get_issue(DOMAIN, f"usb_api_missing_{entry.entry_id}")
    assert issue is not None and issue.translation_placeholders["fw"] == "3.6.10"
    push(console, EVENT)
    ent_reg = er.async_get(hass)
    assert await wait(hass, lambda: ent_reg.async_get_entity_id("sensor", DOMAIN, f"{DEVEUI}-temp"))
    # buttons need the USB API
    identify = ent_reg.async_get_entity_id("button", DOMAIN, f"{BOX_MAC}:identify")
    assert hass.states.get(identify).state == STATE_UNAVAILABLE
    # options flow says plainly what is missing
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] == "abort" and result["reason"] == "needs_usb_api"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_usb_stream_turned_on_and_forward_mode_reported(hass: HomeAssistant, usb_box) -> None:
    box, _ = usb_box
    box.usb_stream = False
    entry = await setup_usb(hass)
    assert box.usb_stream is True
    box.mode = "forward"
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"forward_mode_{entry.entry_id}")
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_buttons(hass: HomeAssistant, usb_box) -> None:
    box, console = usb_box
    entry = await setup_usb(hass)
    ent_reg = er.async_get(hass)
    identify = ent_reg.async_get_entity_id("button", DOMAIN, f"{BOX_MAC}:identify")
    await hass.services.async_call("button", "press", {"entity_id": identify}, blocking=True)
    assert any("POST /identify" in line for line in console.lines)
    restart = ent_reg.async_get(ent_reg.async_get_entity_id("button", DOMAIN, f"{BOX_MAC}:restart"))
    assert restart.disabled_by is not None              # disabled by default
    assert await hass.config_entries.async_unload(entry.entry_id)
