"""Config flows: USB discovered or picked, network typed or discovered over
mDNS, web password, already configured, not an Awaro."""

from __future__ import annotations

from ipaddress import ip_address

from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.service_info.usb import UsbServiceInfo
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo

from custom_components.awaro.const import DOMAIN

from .conftest import BOX_MAC, BY_ID, HOST, make_box, network_entry, usb_entry
from fakeport import MAC, Console


def usb_info(device: str = BY_ID, serial: str = MAC, vid: str = "303A",
             pid: str = "1001") -> UsbServiceInfo:
    return UsbServiceInfo(device=device, vid=vid, pid=pid, serial_number=serial,
                          manufacturer="Espressif", description="USB JTAG/serial debug unit")


def zc_info(host: str = HOST, hostname: str = "awaro-ddeeff.local.") -> ZeroconfServiceInfo:
    return ZeroconfServiceInfo(ip_address=ip_address(host), ip_addresses=[ip_address(host)],
                               hostname=hostname, name="LoRa Gateway Web._http._tcp.local.",
                               port=80, type="_http._tcp.local.", properties={})


async def test_usb_discovery_creates_entry(hass: HomeAssistant, usb_box) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USB}, data=usb_info())
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "usb_confirm"
    assert result["description_placeholders"]["fw"] == "3.7.0"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Awaro LT (awaro-DDEEFF)"
    data = result["data"]
    assert data["transport"] == "usb" and data["port"] == BY_ID and data["mac"] == BOX_MAC
    assert result["result"].unique_id == BOX_MAC
    await hass.async_block_till_done()
    assert await hass.config_entries.async_unload(result["result"].entry_id)


async def test_usb_discovery_old_firmware_says_measurements_only(hass: HomeAssistant, ports) -> None:
    ports.plug(BY_ID, Console(make_box(fw="3.6.10"), api=False, noisy=False))
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USB}, data=usb_info())
    assert result["step_id"] == "usb_confirm_stream"
    assert result["description_placeholders"]["min_fw"] == "3.7.0"


async def test_usb_discovery_not_an_awaro(hass: HomeAssistant, ports) -> None:
    ports.plug(BY_ID, Console(make_box(), silent=True))   # an ESP32-S3 that is not an Awaro
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USB}, data=usb_info())
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "not_awaro"


async def test_usb_discovery_other_usb_id_never_probed(hass: HomeAssistant, ports) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USB},
        data=usb_info(device="/dev/ttyUSB0", vid="1A86", pid="7523"))
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "not_awaro"
    assert ports.opens == []                              # nothing written, nothing opened


async def test_usb_discovery_already_configured_follows_the_port(hass: HomeAssistant, ports) -> None:
    entry = usb_entry(port="/dev/ttyACM0")
    entry.add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USB}, data=usb_info())
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "already_configured"
    assert entry.data["port"] == BY_ID
    assert ports.opens == []                              # aborted before any write


async def test_usb_discovery_port_of_another_integration(hass: HomeAssistant, usb_box) -> None:
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    MockConfigEntry(domain="zha", data={"device": {"path": BY_ID}}).add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USB},
        data=usb_info(serial="11:22:33:44:55:66"))
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "port_in_use"


async def test_usb_discovery_port_busy(hass: HomeAssistant, usb_box, ports) -> None:
    ports.held.add(BY_ID)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USB}, data=usb_info())
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "port_busy"


async def test_user_picks_usb_port(hass: HomeAssistant, usb_box, monkeypatch) -> None:
    monkeypatch.setattr("custom_components.awaro.config_flow._list_native_ports",
                        lambda: [(BY_ID, "/dev/ttyACM0 - " + MAC)])
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert result["type"] is FlowResultType.MENU
    result = await hass.config_entries.flow.async_configure(result["flow_id"],
                                                            {"next_step_id": "pick_port"})
    assert result["step_id"] == "pick_port"
    result2 = await hass.config_entries.flow.async_configure(result["flow_id"],
                                                             {"port": "/dev/ttyS0"})
    assert result2["errors"] == {"port": "not_esp32_port"}
    result2 = await hass.config_entries.flow.async_configure(result["flow_id"], {"port": BY_ID})
    assert result2["step_id"] == "usb_confirm"
    result2 = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result2["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert await hass.config_entries.async_unload(result2["result"].entry_id)


async def test_user_network(hass: HomeAssistant, http_box) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"],
                                                            {"next_step_id": "network"})
    http_box.down = True
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"host": HOST})
    assert result["errors"] == {"base": "cannot_connect"}
    http_box.down = False
    result = await hass.config_entries.flow.async_configure(result["flow_id"],
                                                            {"host": f"http://{HOST}/"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    data = result["data"]
    assert data["host"] == HOST and data["transport"] == "network" and data["mac"] == BOX_MAC
    assert len(data["webhook_id"]) == 32 and len(data["webhook_token"]) == 32
    hass.config.internal_url = "http://192.0.2.20:8123"
    await hass.async_block_till_done()
    assert await hass.config_entries.async_unload(result["result"].entry_id)


async def test_user_network_with_password(hass: HomeAssistant, http_box) -> None:
    http_box.password = "secret"
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"],
                                                            {"next_step_id": "network"})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"host": HOST})
    assert result["step_id"] == "auth"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"username": "admin", "password": "nope"})
    assert result["errors"] == {"base": "invalid_auth"}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"username": "admin", "password": "secret"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"]["password"] == "secret"
    hass.config.internal_url = "http://192.0.2.20:8123"
    await hass.async_block_till_done()
    assert await hass.config_entries.async_unload(result["result"].entry_id)


async def test_user_network_not_an_awaro(hass: HomeAssistant, http_box, monkeypatch) -> None:
    http_box.box.handle = lambda method, target, body=None: (200, "<html>router</html>")
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"],
                                                            {"next_step_id": "network"})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"host": HOST})
    assert result["errors"] == {"base": "not_awaro"}


async def test_network_already_configured_by_usb(hass: HomeAssistant, http_box) -> None:
    entry = usb_entry()
    entry.add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"],
                                                            {"next_step_id": "network"})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"host": HOST})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "already_configured"
    # one entry per box: the USB entry keeps its port, and records the address
    assert entry.data["transport"] == "usb" and entry.data["port"] == BY_ID
    assert entry.data["host"] == HOST


async def test_zeroconf_discovery(hass: HomeAssistant, http_box) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_ZEROCONF}, data=zc_info())
    assert result["step_id"] == "zeroconf_confirm"
    assert result["description_placeholders"]["name"] == "awaro-DDEEFF"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY and result["data"]["host"] == HOST
    hass.config.internal_url = "http://192.0.2.20:8123"
    await hass.async_block_till_done()
    assert await hass.config_entries.async_unload(result["result"].entry_id)


async def test_zeroconf_with_password(hass: HomeAssistant, http_box) -> None:
    http_box.password = "secret"
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_ZEROCONF}, data=zc_info())
    assert result["step_id"] == "zeroconf_confirm"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["step_id"] == "auth"


async def test_zeroconf_updates_the_address_of_a_known_box(hass: HomeAssistant, http_box) -> None:
    entry = network_entry(host="192.0.2.99")
    entry.add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_ZEROCONF}, data=zc_info())
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "already_configured"
    assert entry.data["host"] == HOST
    hass.config.internal_url = "http://192.0.2.20:8123"
    await hass.async_block_till_done()                   # reloaded on its new address
    assert entry.state is config_entries.ConfigEntryState.LOADED
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_zeroconf_not_an_awaro(hass: HomeAssistant, http_box) -> None:
    http_box.box.handle = lambda method, target, body=None: (404, "")
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_ZEROCONF},
        data=zc_info(hostname="printer.local."))
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "not_awaro"
