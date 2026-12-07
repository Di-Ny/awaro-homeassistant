"""Box on the network: the webhook integration is created on the box, frames
pushed to Home Assistant become entities (units learned once), polling takes
over when the box cannot push, the web password is asked again when it
changes, and the integration is removed from the box with the entry."""

from __future__ import annotations

from datetime import timedelta

from pytest_homeassistant_custom_component.common import async_fire_time_changed

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from custom_components.awaro.const import DOMAIN

from .conftest import BOX_MAC, DEVEUI, HA_URL, WEBHOOK_ID, WEBHOOK_TOKEN, declare, network_entry

PATH = f"/api/webhook/{WEBHOOK_ID}"
HOOK_URL = HA_URL + PATH
BODY = {"type": "up", "ts": 1786289142, "deveui": DEVEUI, "name": "cellar", "group": 1,
        "decoder": "LHT65N", "addr": "01A30001", "fport": 2, "fcnt": 4, "len": 4,
        "data": "00D73C00", "rssi": -47, "snr": 9.2, "sf": 7,
        "decoded": {"temp": 27.8, "bat": 3.652}}


async def setup_network(hass: HomeAssistant, **data):
    hass.config.internal_url = HA_URL
    entry = network_entry(**data)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def auth(token: str = WEBHOOK_TOKEN) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def test_webhook_created_and_frames_pushed(hass: HomeAssistant, http_box, hass_client_no_auth) -> None:
    box = http_box.box
    declare(box)
    entry = await setup_network(hass)
    assert entry.state is ConfigEntryState.LOADED
    coordinator = entry.runtime_data
    hooks = [h for h in box.hooks if h["type"] == "webhook"]
    assert len(hooks) == 1 and hooks[0]["url"] == HOOK_URL and hooks[0]["name"] == "Home Assistant"
    assert hooks[0]["has_pass"] is True                  # the bearer token
    assert any("action=hook_test" in c for c in http_box.calls)
    assert coordinator.data_link == "polling"            # until the box proves it reaches us

    client = await hass_client_no_auth()
    assert (await client.post(PATH, json={"type": "test"}, headers=auth("wrong"))).status == 401
    assert (await client.post(PATH, data="not json", headers=auth())).status == 400
    resp = await client.post(PATH, json={"type": "test", "deveui": "0" * 16}, headers=auth())
    assert resp.status == 200
    assert coordinator.data_link == "webhook" and coordinator.push_problem is None

    resp = await client.post(PATH, json=BODY, headers=auth())
    assert resp.status == 200
    await hass.async_block_till_done()
    ent_reg = er.async_get(hass)
    temp_id = ent_reg.async_get_entity_id("sensor", DOMAIN, f"{DEVEUI}-temp")
    assert temp_id is not None
    state = hass.states.get(temp_id)
    assert state.state == "27.8" and state.attributes["unit_of_measurement"] == "°C"
    # units learned once with codec_test, for this decoder
    assert sum("action=codec_test" in c for c in http_box.calls) == 1
    await client.post(PATH, json=dict(BODY, fcnt=5, decoded={"temp": 28.1, "bat": 3.6}),
                      headers=auth())
    await hass.async_block_till_done()
    assert hass.states.get(temp_id).state == "28.1"
    assert sum("action=codec_test" in c for c in http_box.calls) == 1

    # the box state is read at its interval, no packet processing in push mode
    calls = len(http_box.calls)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    await hass.async_block_till_done()
    assert len(http_box.calls) > calls
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_polling_fallback_when_no_free_slot(hass: HomeAssistant, http_box) -> None:
    box = http_box.box
    declare(box)
    for i in range(5):
        box.hooks.append({"type": "mqtt", "name": f"m{i}", "groups": "", "url": f"mqtt://192.0.2.{30 + i}:1883",
                          "topic": "", "user": "", "has_user": False, "has_pass": False,
                          "state": 1, "smsg": ""})
    box.packets = [
        {"ts": 1796594500, "type": "up", "label": "cellar", "addr": "01A30001", "group": 1,
         "fcnt": 43, "fport": 2, "hex": "00D73C00", "rssi": -80, "sf": 7, "ms": 5,
         "dec": "temp=19.5 °C  hum=40 %"},
        {"ts": 1796594441, "type": "up", "label": "cellar", "addr": "01A30001", "group": 1,
         "fcnt": 42, "fport": 2, "hex": "00D73C00", "rssi": -87, "sf": 7, "ms": 0,
         "dec": "temp=21.5 °C"},
    ]
    entry = await setup_network(hass)
    coordinator = entry.runtime_data
    assert coordinator.push_problem == "no_slot" and coordinator.data_link == "polling"
    issue = ir.async_get(hass).async_get_issue(DOMAIN, f"push_fallback_{entry.entry_id}")
    assert issue is not None and issue.translation_placeholders["reason"] == "no_slot"
    ent_reg = er.async_get(hass)
    temp_id = ent_reg.async_get_entity_id("sensor", DOMAIN, f"{DEVEUI}-temp")
    assert hass.states.get(temp_id).state == "19.5"      # newest packet at first reading
    hum = hass.states.get(ent_reg.async_get_entity_id("sensor", DOMAIN, f"{DEVEUI}-hum"))
    assert hum.attributes["device_class"] == "humidity"

    # a new frame between two readings
    box.packets.insert(0, {"ts": 1796594600, "type": "up", "label": "cellar",
                           "addr": "01A30001", "group": 1, "fcnt": 44, "fport": 2,
                           "hex": "00", "rssi": -70, "sf": 7, "ms": 9,
                           "dec": "temp=18.0 °C  hum=41 %"})
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=31))
    await hass.async_block_till_done()
    assert hass.states.get(temp_id).state == "18.0"
    assert coordinator.sensors[DEVEUI].fcnt == 44
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_box_cannot_reach_home_assistant(hass: HomeAssistant, http_box, monkeypatch) -> None:
    declare(http_box.box)
    monkeypatch.setattr("custom_components.awaro.coordinator.PUSH_CONFIRM_WAIT", 0)
    entry = await setup_network(hass)
    coordinator = entry.runtime_data
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    await hass.async_block_till_done()
    assert coordinator.push_problem == "unreachable"
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"push_fallback_{entry.entry_id}")
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_local_ip_when_the_local_url_is_tls(hass: HomeAssistant, http_box) -> None:
    entry = network_entry()
    entry.add_to_hass(hass)
    hass.config.internal_url = "https://ha.example.org"   # TLS: not for the box
    await async_setup_component(hass, "http", {})
    hass.config.api.local_ip = "192.0.2.20"
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert [h["url"] for h in http_box.box.hooks] == [HOOK_URL]
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_no_local_url(hass: HomeAssistant, http_box) -> None:
    entry = network_entry()
    entry.add_to_hass(hass)
    hass.config.internal_url = "https://ha.example.org"   # TLS: not for the box
    await async_setup_component(hass, "http", {})
    hass.config.api.local_ip = "127.0.0.1"                # and no LAN address
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.push_problem == "no_url"
    assert not http_box.box.hooks
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_hook_url_follows_home_assistant(hass: HomeAssistant, http_box) -> None:
    box = http_box.box
    old = f"http://192.0.2.99:8123{PATH}"
    box.hooks.append({"type": "webhook", "name": "Home Assistant", "groups": "", "url": old,
                      "topic": "", "user": "", "has_user": False, "has_pass": True,
                      "state": 2, "smsg": "ESP_ERR_HTTP_CONNECT"})
    entry = await setup_network(hass)
    urls = [h["url"] for h in box.hooks]
    assert urls == [HOOK_URL]                            # old one replaced
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_unreachable_box_retries_then_issue(hass: HomeAssistant, http_box, monkeypatch) -> None:
    http_box.down = True
    entry = await setup_network(hass)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    http_box.down = False
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    coordinator = entry.runtime_data
    monkeypatch.setattr("custom_components.awaro.coordinator.UNREACHABLE_ISSUE_AFTER", 0)
    http_box.down = True
    for _ in range(2):
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
        await hass.async_block_till_done()
    assert not coordinator.last_update_success
    temp = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{BOX_MAC}:sensors")
    assert hass.states.get(temp).state == "unavailable"
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"unreachable_{entry.entry_id}")
    http_box.down = False
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=200))
    await hass.async_block_till_done()
    assert coordinator.last_update_success
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"unreachable_{entry.entry_id}") is None
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_password_changed_starts_reauth(hass: HomeAssistant, http_box) -> None:
    http_box.password = "secret1"
    entry = await setup_network(hass, username="admin", password="secret1")
    assert entry.state is ConfigEntryState.LOADED
    http_box.password = "secret2"
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    await hass.async_block_till_done()
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert any(f["context"]["source"] == "reauth" for f in flows)
    flow = next(f for f in flows if f["context"]["source"] == "reauth")
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {"username": "admin", "password": "wrong"})
    assert result["errors"] == {"base": "invalid_auth"}
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {"username": "admin", "password": "secret2"})
    assert result["type"] == "abort" and result["reason"] == "reauth_successful"
    await hass.async_block_till_done()
    assert entry.data["password"] == "secret2"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_removing_the_entry_removes_the_hook(hass: HomeAssistant, http_box) -> None:
    box = http_box.box
    entry = await setup_network(hass)
    assert [h["url"] for h in box.hooks] == [HOOK_URL]
    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert box.hooks == []


async def test_removal_with_box_unreachable_only_warns(hass: HomeAssistant, http_box, caplog) -> None:
    entry = await setup_network(hass)
    http_box.down = True
    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert "could not be removed from the box" in caplog.text
