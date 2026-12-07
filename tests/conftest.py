"""Fixtures of the Home Assistant tests: a simulated box (the fakebox of the
awaro library tests, copied here), its USB console on simulated serial ports, and its
HTTP API. Every identifier is fictitious."""

from __future__ import annotations

from collections.abc import Generator
import pathlib
import sys
from typing import Any

import pytest

# fakebox and fakeport: the simulated box of the awaro library tests
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from awaro import aio as awaro_aio, link as awaro_link  # noqa: E402
from awaro.transport import build_target, encode_pairs  # noqa: E402
from fakebox import FakeLns  # noqa: E402
from fakeport import MAC, Console, Ports  # noqa: E402
from pytest_homeassistant_custom_component.common import MockConfigEntry  # noqa: E402

from custom_components.awaro.const import (  # noqa: E402
    CONF_HW,
    CONF_MAC,
    CONF_PORT,
    CONF_PRODUCT,
    CONF_SERIAL,
    CONF_TRANSPORT,
    CONF_WEBHOOK_ID,
    CONF_WEBHOOK_TOKEN,
    DOMAIN,
    TRANSPORT_NETWORK,
    TRANSPORT_USB,
)

BOX_MAC = "AABBCCDDEEFF"
BY_ID = f"/dev/serial/by-id/usb-Espressif_USB_JTAG_serial_debug_unit_{MAC}-if00"
HOST = "192.0.2.10"
HA_URL = "http://192.0.2.20:8123"
DEVEUI = "AABBCCDDEEFF0011"
WEBHOOK_ID = "0123456789abcdef0123456789abcdef"
WEBHOOK_TOKEN = "fedcba9876543210fedcba9876543210"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: Any) -> Generator[None]:
    yield


@pytest.fixture(autouse=True)
def fast_link(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reopen a lost port quickly."""
    monkeypatch.setattr("custom_components.awaro.coordinator.LINK_RETRY", 0.05)
    monkeypatch.setattr("custom_components.awaro.coordinator.LINK_CONNECT_WAIT", 1.0)


def make_box(**kw: Any) -> FakeLns:
    box = FakeLns(**kw)
    box.config["wifi_mac"] = MAC
    return box


def declare(box: FakeLns, deveui: str = DEVEUI, name: str = "cellar", decoder: str = "LHT65N",
            addr: str = "01A30001", status: str = "active") -> dict[str, Any]:
    dev = {"type": "otaa", "id": deveui, "name": name, "group": 1, "decoder": decoder,
           "cls": "A", "status": status, "addr": addr, "fcnt": 41, "rx": 41,
           "last": 1796594441, "pending": False, "hist": 0, "histn": 0}
    box.devices.append(dev)
    return dev


class PortInfo:
    def __init__(self, device: str, vid: int, pid: int, serial_number: str | None,
                 product: str | None = "USB JTAG/serial debug unit") -> None:
        self.device, self.vid, self.pid = device, vid, pid
        self.serial_number, self.product = serial_number, product


@pytest.fixture
def ports(monkeypatch: pytest.MonkeyPatch) -> Ports:
    """Simulated serial ports; the box on its stable by-id path."""
    p = Ports()
    monkeypatch.setattr(awaro_link, "open_serial", p.opener)
    monkeypatch.setattr(awaro_link, "find_port", p.finder)
    monkeypatch.setattr(awaro_link, "_comports", lambda: [
        PortInfo(name, 0x303A, 0x1001, p.serial.get(name)) for name in p.present
    ])
    return p


@pytest.fixture
def usb_box(ports: Ports) -> tuple[FakeLns, Console]:
    box = make_box()
    # noisy=False: the noisy console prints a made-up @LNS line before each
    # answer, which would show up here as a sensor
    console = Console(box, noisy=False)
    ports.plug(BY_ID, console)
    return box, console


class HttpBox:
    """The HTTP API of a FakeLns, with an optional web password and outage."""

    def __init__(self, box: FakeLns) -> None:
        self.box = box
        self.password: str | None = None
        self.down = False
        self.calls: list[str] = []

    def requester(self, auth: str | None):
        async def request(method, path, query=None, body=None, timeout=None):
            from awaro.errors import TransportError

            target = build_target(path, query)
            self.calls.append(f"{method} {target}")
            if self.down:
                raise TransportError(f"box unreachable at {HOST}")
            if self.password is not None and auth != f"admin:{self.password}":
                return 401, ""
            self.box.usb = False
            return self.box.handle(method, target,
                                   encode_pairs(body) if body is not None else None)

        return request


@pytest.fixture
def http_box(monkeypatch: pytest.MonkeyPatch) -> HttpBox:
    hb = HttpBox(make_box())

    def http(cls, host, auth=None, timeout=8.0, opener=None):
        return cls(hb.requester(auth), "http")

    monkeypatch.setattr(awaro_aio.AwaroApi, "http", classmethod(http))
    return hb


def usb_entry(**data: Any) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        unique_id=BOX_MAC,
        title="Awaro LT (awaro-DDEEFF)",
        data={CONF_TRANSPORT: TRANSPORT_USB, CONF_PORT: BY_ID, CONF_SERIAL: MAC,
              CONF_MAC: BOX_MAC, CONF_PRODUCT: "Awaro LT", CONF_HW: "awaro_lt", **data},
    )


def network_entry(**data: Any) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        unique_id=BOX_MAC,
        title="Awaro LT (awaro-DDEEFF)",
        data={CONF_TRANSPORT: TRANSPORT_NETWORK, "host": HOST, CONF_MAC: BOX_MAC,
              CONF_PRODUCT: "Awaro LT", CONF_HW: "awaro_lt", CONF_WEBHOOK_ID: WEBHOOK_ID,
              CONF_WEBHOOK_TOKEN: WEBHOOK_TOKEN, **data},
    )
