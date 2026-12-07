"""Managing sensors from Home Assistant (options flow), the downlink action
with the verdicts of the box, device removal, diagnostics redaction."""

from __future__ import annotations

import json

import pytest

from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.components.diagnostics import (
    get_diagnostics_for_config_entry,
)

from custom_components.awaro.const import DOMAIN
from custom_components.awaro.coordinator import registry_device

from .conftest import BOX_MAC, DEVEUI, declare, network_entry, usb_entry
from .test_usb import push, wait
from fakeport import EVENT

APPKEY = "00112233445566778899AABBCCDDEEFF"


async def setup_usb(hass: HomeAssistant):
    entry = usb_entry()
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def options(hass: HomeAssistant, entry, step: str):
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.MENU
    return await hass.config_entries.options.async_configure(result["flow_id"],
                                                             {"next_step_id": step})


async def test_add_sensor_appkey_never_stored(hass: HomeAssistant, usb_box, caplog) -> None:
    box, console = usb_box
    entry = await setup_usb(hass)
    result = await options(hass, entry, "add_sensor")
    assert result["step_id"] == "add_sensor"
    decoders = result["data_schema"].schema["decoder"].config["options"]
    assert {"value": "LHT65N", "label": "LHT65N"} in decoders     # the box's own list

    # bad AppKey: refused before reaching the box, and not shown back
    bad = await hass.config_entries.options.async_configure(result["flow_id"], {
        "deveui": DEVEUI, "joineui": "", "appkey": "1234", "name": "cellar",
        "decoder": "LHT65N", "devclass": "a"})
    assert bad["errors"] == {"base": "invalid_input"}
    suggested = {str(k): getattr(k, "default", None) for k in bad["data_schema"].schema}
    assert "appkey" in suggested and not callable(suggested["appkey"])

    done = await hass.config_entries.options.async_configure(result["flow_id"], {
        "deveui": DEVEUI.lower(), "joineui": "", "appkey": APPKEY.lower(), "name": "cellar",
        "decoder": "LHT65N", "devclass": "a"})
    assert done["type"] is FlowResultType.ABORT and done["reason"] == "sensor_added"
    assert box.devices[0]["id"] == DEVEUI and box.devices[0]["decoder"] == "LHT65N"
    # the AppKey went to the box only
    assert APPKEY not in json.dumps(dict(entry.data)) + json.dumps(dict(entry.options))
    assert APPKEY not in caplog.text and APPKEY.lower() not in caplog.text
    stored = json.dumps(entry.runtime_data._data_to_save())
    assert APPKEY not in stored
    await hass.async_block_till_done()
    assert registry_device(hass, entry.entry_id, DEVEUI) is not None

    # declaring the same DevEUI again would reset its session: refused here
    result = await options(hass, entry, "add_sensor")
    again = await hass.config_entries.options.async_configure(result["flow_id"], {
        "deveui": DEVEUI, "joineui": "", "appkey": APPKEY, "name": "x",
        "decoder": "-", "devclass": "a"})
    assert again["errors"] == {"deveui": "already_declared"}
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_set_decoder(hass: HomeAssistant, usb_box) -> None:
    box, _ = usb_box
    declare(box, decoder="")
    entry = await setup_usb(hass)
    result = await options(hass, entry, "set_decoder")
    done = await hass.config_entries.options.async_configure(
        result["flow_id"], {"sensor": DEVEUI, "decoder": "S31-LB"})
    assert done["reason"] == "decoder_changed" and box.devices[0]["decoder"] == "S31-LB"
    device = registry_device(hass, entry.entry_id, DEVEUI)
    assert device.model == "S31-LB" and device.manufacturer == "Dragino"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_remove_sensor_needs_confirmation(hass: HomeAssistant, usb_box) -> None:
    box, _ = usb_box
    declare(box)
    entry = await setup_usb(hass)
    result = await options(hass, entry, "remove_sensor")
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"sensor": DEVEUI})
    assert result["step_id"] == "remove_confirm"
    assert result["description_placeholders"]["name"] == "cellar"
    again = await hass.config_entries.options.async_configure(result["flow_id"], {"confirm": False})
    assert again["errors"] == {"confirm": "confirm_needed"} and box.devices
    done = await hass.config_entries.options.async_configure(result["flow_id"], {"confirm": True})
    assert done["reason"] == "sensor_removed" and not box.devices
    await hass.async_block_till_done()
    assert registry_device(hass, entry.entry_id, DEVEUI) is None
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_sensor_deleted_on_the_box(hass: HomeAssistant, usb_box, hass_ws_client) -> None:
    from homeassistant.setup import async_setup_component

    assert await async_setup_component(hass, "config", {})
    box, _ = usb_box
    declare(box)
    entry = await setup_usb(hass)
    device = registry_device(hass, entry.entry_id, DEVEUI)
    box_device = registry_device(hass, entry.entry_id, BOX_MAC)
    client = await hass_ws_client(hass)

    async def remove(dev):
        # Home Assistant 2026.8+: config/device_registry/remove; before, the
        # removal of the config entry from the device
        await client.send_json_auto_id({"type": "config/device_registry/remove",
                                        "device_id": dev.id})
        msg = await client.receive_json()
        if msg["success"] or msg["error"]["code"] != "unknown_command":
            return msg
        await client.send_json_auto_id({"type": "config/device_registry/remove_config_entry",
                                        "config_entry_id": entry.entry_id, "device_id": dev.id})
        return await client.receive_json()

    assert not (await remove(device))["success"]          # still on the box
    assert not (await remove(box_device))["success"]      # the box itself: never
    box.devices.clear()                                   # deleted on the box's page
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    rssi = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{DEVEUI}:rssi")
    assert hass.states.get(rssi).state == "unavailable"
    assert (await remove(device))["success"]
    await hass.async_block_till_done()
    assert registry_device(hass, entry.entry_id, DEVEUI) is None
    assert DEVEUI not in entry.runtime_data.sensors
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_downlink_action_reports_the_verdict(hass: HomeAssistant, usb_box) -> None:
    box, _ = usb_box
    dev = declare(box, status="never")
    entry = await setup_usb(hass)
    device = registry_device(hass, entry.entry_id, DEVEUI)
    box_device = registry_device(hass, entry.entry_id, BOX_MAC)
    data = {"device_id": device.id, "port": 2, "payload": "01 00", "confirmed": True}

    with pytest.raises(HomeAssistantError, match="verdict -2") as err:
        await hass.services.async_call(DOMAIN, "send_downlink", data, blocking=True,
                                       return_response=True)
    assert err.value.translation_key == "downlink_refused"

    dev["status"] = "joined"
    response = await hass.services.async_call(DOMAIN, "send_downlink", data, blocking=True,
                                              return_response=True)
    assert response == {"accepted": True, "verdict": 0, "reason": "accepted",
                        "sensor": "cellar", "delivery": "after_next_uplink"}
    assert box.log[-1][2]["data"] == "0100" and box.log[-1][2]["conf"] == "1"

    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "send_downlink", dict(data, payload="0"),
                                       blocking=True, return_response=True)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "send_downlink",
                                       dict(data, device_id=box_device.id),
                                       blocking=True, return_response=True)
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_diagnostics_redacts_secrets(hass: HomeAssistant, http_box, hass_client) -> None:
    box = http_box.box
    declare(box)
    box.matter = {"up": True, "fabrics": 1, "eps": 1, "qr": "MT:FAKE-PAIRING-QR",
                  "code": "00000000000"}
    box.hooks.append({"type": "tbgw", "name": "tb", "groups": "", "url": "mqtts://tb.example.org:8883",
                      "topic": "", "user": "", "has_user": True, "has_pass": False,
                      "state": 1, "smsg": ""})
    box.hooks.append({"type": "mqtt", "name": "m", "groups": "", "url": "mqtt://192.0.2.30:1883",
                      "topic": "", "user": "iot", "has_user": True, "has_pass": True,
                      "state": 1, "smsg": ""})
    hass.config.internal_url = "http://192.0.2.20:8123"
    entry = network_entry(username="admin", password="secret")
    http_box.password = "secret"
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    diag = await get_diagnostics_for_config_entry(hass, hass_client, entry)
    text = json.dumps(diag)
    for secret in ("secret", "00000000000", "MT:FAKE-PAIRING-QR", "HomeNet",
                   entry.data["webhook_id"], entry.data["webhook_token"], '"iot"'):
        assert secret not in text, secret
    assert diag["sensors"][DEVEUI]["decoder"] == "LHT65N"
    hook_urls = [h["url"] for h in diag["lns"]["hooks"]]
    assert "http://192.0.2.20:8123/***" in hook_urls       # path (webhook id) masked
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_entities_unique_and_stable(hass: HomeAssistant, usb_box) -> None:
    box, console = usb_box
    declare(box)
    entry = await setup_usb(hass)
    push(console, dict(EVENT, fields={"rssi": {"v": 3, "u": ""},
                                      "temp": {"v": 1, "u": "C", "c": "temperature"}}))
    ent_reg = er.async_get(hass)
    assert await wait(hass, lambda: ent_reg.async_get_entity_id("sensor", DOMAIN, f"{DEVEUI}-rssi"))
    # a decoded field named like a diagnostic does not clash with it
    assert ent_reg.async_get_entity_id("sensor", DOMAIN, f"{DEVEUI}:rssi")
    temp = hass.states.get(ent_reg.async_get_entity_id("sensor", DOMAIN, f"{DEVEUI}-temp"))
    assert temp.attributes["unit_of_measurement"] == "°C"   # "C" written by the box
    assert await hass.config_entries.async_unload(entry.entry_id)
