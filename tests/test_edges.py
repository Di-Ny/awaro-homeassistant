"""Edge cases: flows with every error, an unloaded box, a box that stops
answering, joins, late frames, restored diagnostics."""

from __future__ import annotations

import pytest
from pytest_homeassistant_custom_component.common import mock_restore_cache_with_extra_data

from homeassistant import config_entries
from homeassistant.core import HomeAssistant, State
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr, entity_registry as er

from custom_components.awaro.const import DOMAIN
from custom_components.awaro.coordinator import registry_device

from .conftest import BOX_MAC, BY_ID, DEVEUI, HOST, PortInfo, declare, make_box, network_entry, usb_entry
from .test_config_flow import usb_info, zc_info
from .test_network import PATH, auth, setup_network
from .test_usb import push, setup_usb, wait
from fakeport import EVENT, Console


async def start_flow(hass: HomeAssistant, step: str):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER})
    return await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": step})


async def test_pick_port_errors(hass: HomeAssistant, ports, monkeypatch) -> None:
    from serial.tools import list_ports

    other = "/dev/serial/by-id/usb-Espressif_USB_JTAG_serial_debug_unit_11:22:33:44:55:66-if00"
    ports.plug(other, Console(make_box(), silent=True), serial="11:22:33:44:55:66")
    monkeypatch.setattr(list_ports, "comports", lambda: [
        PortInfo("/dev/ttyACM1", 0x303A, 0x1001, "11:22:33:44:55:66"),
        PortInfo("/dev/ttyUSB0", 0x1A86, 0x7523, "x", product="USB Serial")])
    monkeypatch.setattr("custom_components.awaro.config_flow._by_id",
                        lambda p: other if p == "/dev/ttyACM1" else p)
    result = await start_flow(hass, "pick_port")
    assert result["description_placeholders"]["count"] == "1"     # the CH340 is not listed
    res = await hass.config_entries.flow.async_configure(result["flow_id"], {"port": other})
    assert res["errors"] == {"port": "not_awaro"}
    ports.held.add(other)
    res = await hass.config_entries.flow.async_configure(result["flow_id"], {"port": other})
    assert res["errors"] == {"port": "port_busy"}


async def test_pick_port_already_configured_and_in_use(hass: HomeAssistant, usb_box, monkeypatch) -> None:
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    monkeypatch.setattr("custom_components.awaro.config_flow._list_native_ports", lambda: [])
    usb_entry().add_to_hass(hass)
    result = await start_flow(hass, "pick_port")
    assert result["description_placeholders"]["count"] == "0"
    res = await hass.config_entries.flow.async_configure(result["flow_id"], {"port": BY_ID})
    assert res["type"] is FlowResultType.ABORT and res["reason"] == "already_configured"

    other = "/dev/serial/by-id/usb-Espressif_USB_JTAG_serial_debug_unit_11:22:33:44:55:66-if00"
    MockConfigEntry(domain="otbr", data={"device": other}).add_to_hass(hass)
    result = await start_flow(hass, "pick_port")
    res = await hass.config_entries.flow.async_configure(result["flow_id"], {"port": other})
    assert res["errors"] == {"port": "port_in_use"}


async def test_usb_discovery_without_serial_number(hass: HomeAssistant, usb_box) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USB}, data=usb_info(serial=None))
    assert result["step_id"] == "usb_confirm"              # identified by its answer
    assert hass.config_entries.flow.async_get(result["flow_id"])["context"]["unique_id"] == BOX_MAC


async def test_auth_and_reauth_errors(hass: HomeAssistant, http_box) -> None:
    http_box.password = "secret"
    result = await start_flow(hass, "network")
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"host": HOST})
    http_box.down = True
    res = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"username": "admin", "password": "secret"})
    assert res["errors"] == {"base": "cannot_connect"}
    http_box.down = False
    real = http_box.box.handle
    http_box.box.handle = lambda m, t, b=None: (200, "<html></html>")
    res = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"username": "admin", "password": "secret"})
    assert res["errors"] == {"base": "not_awaro"}
    http_box.box.handle = real

    entry = network_entry(username="admin", password="old")
    entry.add_to_hass(hass)
    result = await entry.start_reauth_flow(hass)
    http_box.down = True
    res = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"username": "admin", "password": "secret"})
    assert res["errors"] == {"base": "cannot_connect"}
    http_box.down = False
    http_box.box.config["wifi_mac"] = "11:22:33:44:55:66"   # another box at that address
    res = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"username": "admin", "password": "secret"})
    assert res["type"] is FlowResultType.ABORT and res["reason"] == "wrong_box"


async def test_zeroconf_unknown_name_known_mac(hass: HomeAssistant, http_box) -> None:
    entry = network_entry(host="192.0.2.99")
    entry.add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_ZEROCONF},
        data=zc_info(hostname="loragw.local."))
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "already_configured"
    assert entry.data["host"] == HOST


async def test_options_on_unloaded_entry_and_empty_box(hass: HomeAssistant, usb_box) -> None:
    entry = usb_entry()
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "not_loaded"
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    for step in ("set_decoder", "remove_sensor"):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        res = await hass.config_entries.options.async_configure(result["flow_id"],
                                                                {"next_step_id": step})
        assert res["type"] is FlowResultType.ABORT and res["reason"] == "no_sensors"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_options_box_refuses_or_is_gone(hass: HomeAssistant, usb_box, ports) -> None:
    box, _ = usb_box
    declare(box)
    entry = await setup_usb(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    res = await hass.config_entries.options.async_configure(result["flow_id"],
                                                            {"next_step_id": "set_decoder"})
    saved = list(box.devices)
    box.devices.clear()                                   # deleted on the box meanwhile
    res = await hass.config_entries.options.async_configure(
        res["flow_id"], {"sensor": DEVEUI, "decoder": "S31-LB"})
    assert res["errors"] == {"base": "refused"}           # verdict: sensor not found
    box.devices.extend(saved)

    box.fail_next = (500, {"err": "cut"})                 # answer cut: "may have run"
    result = await hass.config_entries.options.async_init(entry.entry_id)
    res = await hass.config_entries.options.async_configure(result["flow_id"],
                                                            {"next_step_id": "remove_sensor"})
    res = await hass.config_entries.options.async_configure(res["flow_id"], {"sensor": DEVEUI})
    res = await hass.config_entries.options.async_configure(res["flow_id"], {"confirm": True})
    assert res["errors"] == {"base": "cannot_connect"}

    ports.unplug(BY_ID)
    assert await wait(hass, lambda: not entry.runtime_data.link.connected)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    res = await hass.config_entries.options.async_configure(result["flow_id"],
                                                            {"next_step_id": "add_sensor"})
    res = await hass.config_entries.options.async_configure(res["flow_id"], {
        "deveui": "AABBCCDDEEFF0022", "joineui": "", "appkey": "00" * 16, "name": "x",
        "decoder": "-", "devclass": "c"})
    assert res["errors"] == {"base": "cannot_connect"}
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_downlink_action_errors(hass: HomeAssistant, ports) -> None:
    box = make_box(fw="3.6.10")
    console = Console(box, api=False, noisy=False)
    ports.plug(BY_ID, console)
    entry = await setup_usb(hass)
    push(console, EVENT)
    assert await wait(hass, lambda: DEVEUI in entry.runtime_data.sensors)
    await hass.async_block_till_done()
    device = registry_device(hass, entry.entry_id, DEVEUI)
    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(DOMAIN, "send_downlink", {
            "device_id": device.id, "port": 1, "payload": "00"}, blocking=True,
            return_response=True)
    assert err.value.translation_key == "needs_usb_api"
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "send_downlink", {
            "device_id": "unknown", "port": 1, "payload": "00"}, blocking=True,
            return_response=True)
    assert await hass.config_entries.async_unload(entry.entry_id)
    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(DOMAIN, "send_downlink", {
            "device_id": device.id, "port": 1, "payload": "00"}, blocking=True,
            return_response=True)
    assert err.value.translation_key == "not_loaded"


async def test_button_failure_is_reported(hass: HomeAssistant, usb_box) -> None:
    box, _ = usb_box
    entry = await setup_usb(hass)
    box.fail_next = (503, {"err": "not enough memory"})
    identify = er.async_get(hass).async_get_entity_id("button", DOMAIN, f"{BOX_MAC}:identify")
    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call("button", "press", {"entity_id": identify}, blocking=True)
    assert err.value.translation_key == "box_refused"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_join_late_frames_and_unit_learning_failure(hass: HomeAssistant, http_box,
                                                          hass_client_no_auth) -> None:
    declare(http_box.box, status="never")
    entry = await setup_network(hass)
    c = entry.runtime_data
    client = await hass_client_no_auth()
    join = {"type": "join", "ts": 1786289000, "deveui": DEVEUI, "name": "cellar", "group": 1,
            "decoder": "LHT65N", "addr": "01A30001", "fport": -1, "fcnt": 0, "len": 0,
            "data": "", "rssi": -60, "snr": 7.5, "sf": 9}
    assert (await client.post(PATH, json=join, headers=auth())).status == 200
    await hass.async_block_till_done()
    assert c.sensors[DEVEUI].status == "joined" and c.sensors[DEVEUI].sf == 9
    # a decoder the box does not know: units stay empty, values still published
    up = dict(join, type="up", fport=2, fcnt=1, data="0102", decoder="Mystery",
              decoded={"level": 12})
    await client.post(PATH, json=up, headers=auth())
    await hass.async_block_till_done()
    level = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{DEVEUI}-level")
    state = hass.states.get(level)
    assert state.state == "12" and "unit_of_measurement" not in state.attributes
    assert c.units["mystery"] == {"level": ""}
    # a frame replayed after an outage, older than the last one: ignored
    await client.post(PATH, json=dict(up, ts=1786288000, fcnt=99, replay=True,
                                      decoded={"level": 1}), headers=auth())
    await hass.async_block_till_done()
    assert hass.states.get(level).state == "12"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_radio_diagnostics_restored(hass: HomeAssistant, usb_box) -> None:
    from datetime import datetime, timezone

    box, _ = usb_box
    declare(box, status="active")
    box.devices[0]["last"] = 0
    seen = datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc)
    mock_restore_cache_with_extra_data(hass, [
        (State("sensor.cellar_rssi", "-91"), {"native_value": -91, "native_unit_of_measurement": "dBm"}),
        (State("sensor.cellar_spreading_factor", "9"), {"native_value": 9, "native_unit_of_measurement": None}),
        (State("sensor.cellar_snr", "2.5"), {"native_value": 2.5, "native_unit_of_measurement": "dB"}),
        (State("sensor.cellar_last_seen", seen.isoformat()),
         {"native_value": {"__type": "<class 'datetime.datetime'>", "isoformat": seen.isoformat()},
          "native_unit_of_measurement": None}),
    ])
    entry = await setup_usb(hass)
    s = entry.runtime_data.sensors[DEVEUI]
    assert s.rssi == -91 and s.sf == 9 and s.snr == 2.5 and s.last_seen == seen
    assert hass.states.get("sensor.cellar_rssi").state == "-91"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_firmware_update_reloads_with_the_usb_api(hass: HomeAssistant, ports) -> None:
    box = make_box(fw="3.6.10")
    ports.plug(BY_ID, Console(box, api=False, noisy=False))
    entry = await setup_usb(hass)
    assert entry.runtime_data.usbapi is False
    ports.unplug(BY_ID)
    box.fw = "3.7.0"
    await hass.async_block_till_done()
    ports.plug(BY_ID, Console(box, noisy=False))          # updated, restarted
    assert await wait(hass, lambda: getattr(entry, "runtime_data", None) is not None
                      and entry.runtime_data.usbapi is True, 8)
    await hass.async_block_till_done()
    identify = er.async_get(hass).async_get_entity_id("button", DOMAIN, f"{BOX_MAC}:identify")
    assert hass.states.get(identify).state != "unavailable"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_device_info_of_a_sensor(hass: HomeAssistant, usb_box) -> None:
    box, _ = usb_box
    declare(box, decoder="S31-LB")
    entry = await setup_usb(hass)
    device = registry_device(hass, entry.entry_id, DEVEUI)
    box_device = registry_device(hass, entry.entry_id, BOX_MAC)
    assert device.manufacturer == "Dragino" and device.serial_number == DEVEUI
    assert device.via_device_id == box_device.id
    assert box_device.connections == {(dr.CONNECTION_NETWORK_MAC, "aa:bb:cc:dd:ee:ff")}
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_box_that_never_answers(hass: HomeAssistant, ports, monkeypatch) -> None:
    monkeypatch.setattr("custom_components.awaro.coordinator.PROBE_TIMEOUT", 0.2)
    ports.plug(BY_ID, Console(make_box(), silent=True))
    entry = await setup_usb(hass)
    assert entry.state is config_entries.ConfigEntryState.SETUP_RETRY


async def test_port_taken_while_running(hass: HomeAssistant, usb_box, ports) -> None:
    from homeassistant.helpers import issue_registry as ir

    box, console = usb_box
    entry = await setup_usb(hass)
    ports.held.add(BY_ID)
    ports.unplug(BY_ID)
    ports.plug(BY_ID, console)                 # back, but another program got it first
    assert await wait(hass, lambda: ir.async_get(hass).async_get_issue(
        DOMAIN, f"port_busy_{entry.entry_id}") is not None)
    ports.held.clear()
    assert await wait(hass, lambda: entry.runtime_data.link.connected)
    assert await wait(hass, lambda: ir.async_get(hass).async_get_issue(
        DOMAIN, f"port_busy_{entry.entry_id}") is None)
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_webhook_bodies_without_use(hass: HomeAssistant, http_box, hass_client_no_auth) -> None:
    entry = await setup_network(hass)
    client = await hass_client_no_auth()
    assert (await client.post(PATH, json=[1, 2], headers=auth())).status == 400
    assert (await client.post(PATH, json={"type": "up", "deveui": "0" * 16},
                              headers=auth())).status == 200      # no identity: ignored
    await hass.async_block_till_done()
    assert not entry.runtime_data.sensors
    assert await hass.config_entries.async_unload(entry.entry_id)

async def test_usb_discovery_wins_over_the_network_one(hass: HomeAssistant, usb_box, http_box) -> None:
    """At startup the network discovery of the box comes first: the USB one
    replaces it, one card per box, and the card says which one it is."""
    zc = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_ZEROCONF}, data=zc_info())
    assert zc["step_id"] == "zeroconf_confirm"
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert flows[0]["context"]["title_placeholders"]["name"] == f"awaro-DDEEFF ({HOST})"
    assert zc["description_placeholders"]["name"] == "awaro-DDEEFF"
    usb = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USB}, data=usb_info())
    assert usb["step_id"] == "usb_confirm"
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [f["context"]["source"] for f in flows] == ["usb"]
    assert flows[0]["context"]["title_placeholders"]["name"] == "awaro-DDEEFF (USB)"
    # and a network discovery arriving afterwards does not add a second card
    again = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_ZEROCONF}, data=zc_info())
    assert again["type"] is FlowResultType.ABORT and again["reason"] == "already_in_progress"


async def test_restart_without_losing_the_port_is_noticed(hass: HomeAssistant, ports) -> None:
    """An Awaro LT keeps its USB port across a software restart: the uptime
    going back is what tells, and the USB API is looked for again."""
    box = make_box(fw="3.6.10")
    console = Console(box, api=False, noisy=False)
    ports.plug(BY_ID, console)
    entry = await setup_usb(hass)
    c = entry.runtime_data
    assert c.usbapi is False
    c._uptime = 5000                   # the box was up for a long time...
    console.api = True                 # ...then updated to 3.7.0 and restarted
    box.fw = "3.7.0"
    await c.async_refresh()
    assert await wait(hass, lambda: getattr(entry, "runtime_data", None) is not None
                      and entry.runtime_data is not c and entry.runtime_data.usbapi is True, 8)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_unload(entry.entry_id)

def test_translations_are_complete_and_render() -> None:
    """strings.json is the English file; French has the same keys; no "<"
    (the frontend reads it as a tag and shows "Translation error:
    INVALID_TAG", seen on the bench)."""
    import json
    import pathlib
    import re

    base = pathlib.Path(__file__).resolve().parents[1] / "custom_components" / "awaro"
    strings = json.loads((base / "strings.json").read_text(encoding="utf-8"))
    en = json.loads((base / "translations" / "en.json").read_text(encoding="utf-8"))
    fr = json.loads((base / "translations" / "fr.json").read_text(encoding="utf-8"))

    def walk(d, p=""):
        for k, v in d.items():
            if isinstance(v, dict):
                yield from walk(v, f"{p}/{k}")
            else:
                yield f"{p}/{k}", v

    assert strings == en
    en_items, fr_items = dict(walk(en)), dict(walk(fr))
    assert set(en_items) == set(fr_items)
    for key, text in [*en_items.items(), *fr_items.items()]:
        assert "<" not in text, key
        # same placeholders in both languages
        assert set(re.findall(r"\{(\w+)\}", en_items[key])) == set(
            re.findall(r"\{(\w+)\}", fr_items[key])), key


async def test_rssi_of_packets_rounded_like_the_stream(hass: HomeAssistant, usb_box) -> None:
    """packets[] carries the raw RSSI (-67.028458 on the bench), the stream a
    whole number: the entity shows -67 whatever the path."""
    box, _ = usb_box
    declare(box)
    box.packets = [{"ts": 1796684954, "type": "up", "label": "cellar", "addr": "01A30001",
                    "group": 1, "fcnt": 0, "fport": 2, "hex": "0EBE", "rssi": -67.028458,
                    "sf": 12, "ms": 1, "dec": "bat=3.774 V  temp=16.6 °C  hum=70.8 %  exti=0  door=0"}]
    entry = await setup_usb(hass)
    s = entry.runtime_data.sensors[DEVEUI]
    assert s.rssi == -67 and s.values["temp"] == 16.6 and s.values["door"] == 0
    rssi = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{DEVEUI}:rssi")
    assert hass.states.get(rssi).state == "-67"
    assert await hass.config_entries.async_unload(entry.entry_id)

async def test_display_precision_follows_the_decoder(hass: HomeAssistant, usb_box) -> None:
    """A battery of 3.774 V is shown with its 3 decimals, not rounded to
    "4 V" (seen on the bench), and the precision survives a restart."""
    box, console = usb_box
    declare(box)
    entry = await setup_usb(hass)
    push(console, dict(EVENT, fields={"bat": {"v": 3.774, "u": "V", "c": "voltage"},
                                      "temp": {"v": 16.6, "u": "°C", "c": "temperature"},
                                      "door": {"v": 0, "u": ""}}))
    ent_reg = er.async_get(hass)
    assert await wait(hass, lambda: ent_reg.async_get_entity_id("sensor", DOMAIN, f"{DEVEUI}-door"))

    def precision(field):
        e = ent_reg.async_get(ent_reg.async_get_entity_id("sensor", DOMAIN, f"{DEVEUI}-{field}"))
        return e.options.get("sensor", {}).get("suggested_display_precision")

    assert (precision("bat"), precision("temp"), precision("door")) == (3, 1, 0)
    meta = entry.runtime_data.sensors[DEVEUI].fields["bat"]
    assert meta.decimals == 3
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert await hass.config_entries.async_setup(entry.entry_id)      # from the store
    await hass.async_block_till_done()
    assert precision("bat") == 3
    assert await hass.config_entries.async_unload(entry.entry_id)