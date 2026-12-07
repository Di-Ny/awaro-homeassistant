"""One box: its link (USB or network), its state, and the sensors it reports."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import hmac
import inspect
import ipaddress
import logging
import time
from typing import Any

from aiohttp import web
from awaro.aio import AsyncUsbLink, AwaroApi
from awaro.errors import AuthError, AwaroError, FirmwareTooOld, TransportError
from awaro.events import (
    ABP_DEVEUI,
    Uplink,
    device_ident,
    sensor_ident,
    uplink_from_packet,
    uplink_from_stream,
    uplink_from_webhook,
)

from homeassistant.components import webhook
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr, issue_registry as ir
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.network import NoURLAvailableError, get_url
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    CONF_HW,
    CONF_MAC,
    CONF_PORT,
    CONF_PRODUCT,
    CONF_SERIAL,
    CONF_TRANSPORT,
    CONF_WEBHOOK_ID,
    CONF_WEBHOOK_TOKEN,
    DOCS_URL,
    DOMAIN,
    HOOK_NAME,
    INTERVAL_POLLING,
    INTERVAL_PUSH,
    INTERVAL_USB,
    INTERVAL_USB_STREAM,
    ISSUE_FORWARD_MODE,
    ISSUE_PORT_BUSY,
    ISSUE_PUSH_FALLBACK,
    ISSUE_UNREACHABLE,
    ISSUE_USB_API,
    LINK_CONNECT_WAIT,
    LINK_GRACE,
    LINK_POLLING,
    LINK_RETRY,
    PROBE_TIMEOUT,
    LINK_USB,
    LINK_USB_STREAM,
    LINK_WEBHOOK,
    MIN_USB_API_FW,
    POLL_PACKETS,
    PUSH_CONFIRM_WAIT,
    PUSH_NO_SLOT,
    PUSH_NO_URL,
    PUSH_REFUSED,
    PUSH_UNREACHABLE,
    STORAGE_VERSION,
    TRANSPORT_USB,
    UNREACHABLE_ISSUE_AFTER,
)

_LOGGER = logging.getLogger(__name__)

PLAUSIBLE_EPOCH = 1_600_000_000     # before: the box clock is not set yet


@dataclass
class FieldMeta:
    """Unit, device class and decimals of a decoded field."""

    unit: str = ""
    device_class: str | None = None
    decimals: int | None = None


def value_decimals(value: Any) -> int | None:
    """Decimals of a decoded value (3.774 -> 3, 16.6 -> 1, 0 -> 0), at most 3;
    None when there is no number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, int) or float(value).is_integer():
        return 0
    text = repr(float(value))
    if "e" in text or "." not in text:
        return None
    return min(len(text.split(".")[1]), 3)


@dataclass
class SensorData:
    """A LoRaWAN sensor of the box, as last seen."""

    ident: str
    deveui: str = ""
    addr: str = ""
    name: str = ""
    decoder: str = ""
    vendor: str | None = None
    devclass: str | None = None
    status: str | None = None
    on_box: bool | None = None
    rssi: float | None = None
    snr: float | None = None
    sf: int | None = None
    fcnt: int | None = None
    fport: int | None = None
    last_seen: datetime | None = None
    values: dict[str, float | None] = field(default_factory=dict)
    fields: dict[str, FieldMeta] = field(default_factory=dict)
    box_ts: int | None = None
    recent: deque = field(default_factory=lambda: deque(maxlen=16))

    @property
    def display_name(self) -> str:
        return self.name or self.ident


def registry_device(hass: HomeAssistant, entry_id: str, ident: str) -> dr.DeviceEntry | None:
    """The registry device of a box or sensor of this entry. Home Assistant
    2026.8 made identifiers unique per config entry and deprecated the global
    lookup; older releases only have the global one."""
    registry = dr.async_get(hass)
    by_identifier = getattr(registry, "async_get_device_by_identifier", None)
    if by_identifier is not None:
        return by_identifier((DOMAIN, ident), entry_id)
    return registry.async_get_device(identifiers={(DOMAIN, ident)})


# Home Assistant 2026.8 links a device to its hub by the hub's device id
# (via_device_id); before, by the hub's identifier (via_device).
VIA_DEVICE_ID = "via_device_id" in inspect.signature(
    dr.DeviceRegistry.async_get_or_create
).parameters


def _epoch(ts: int | None) -> datetime | None:
    if ts is None or ts < PLAUSIBLE_EPOCH:
        return None
    return dt_util.utc_from_timestamp(ts)


class AwaroCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Keeps one box connected and its sensors up to date."""

    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        data = entry.data
        self.transport: str = data[CONF_TRANSPORT]
        self.mac: str = data[CONF_MAC]
        self.suffix = self.mac[-6:]
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"Awaro {self.suffix}",
            update_interval=INTERVAL_USB if self.transport == TRANSPORT_USB else INTERVAL_PUSH,
        )
        self.product: str = data.get(CONF_PRODUCT) or "Awaro"
        self.hw: str | None = data.get(CONF_HW)
        self.host: str | None = data.get(CONF_HOST)
        self.store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}"
        )
        self.sensors: dict[str, SensorData] = {}
        self.units: dict[str, dict[str, str]] = {}
        self.status: dict[str, Any] = {}
        self.info: dict[str, Any] = {}
        self.lns_state: dict[str, Any] = {}
        self.vendors: dict[str, str] = {}
        self.decoders: list[str] = []
        self.link: AsyncUsbLink | None = None
        self.api: AwaroApi | None = None
        self.usbapi: bool | None = None
        self.push_problem: str | None = None
        self.push_detail: str = ""
        self.push_confirmed = False
        self.last_radio: datetime | None = None
        self.started: datetime | None = None
        self._adders: list[Callable[[list[tuple[str, str]]], None]] = []
        self._created: set[tuple[str, str]] = set()
        self._learning: dict[str, asyncio.Task] = {}
        self._last_packet: tuple[int, int] | None = None
        self._packets_initial = True
        self._lost_at: float | None = None
        self._grace_cancel: CALLBACK_TYPE | None = None
        self._failing_since: float | None = None
        self._test_sent_at: float | None = None
        self._webhook_registered = False
        self._relink_task: asyncio.Task | None = None
        self._closing = False
        self._link_up_once = False
        self._uptime: float | None = None
        self.box_device_id: str | None = None

    # ------------------------------------------------------------------ store
    async def async_load(self) -> None:
        """Sensors and units known from the last run."""
        stored = await self.store.async_load() or {}
        for ident, s in (stored.get("sensors") or {}).items():
            sensor = SensorData(
                ident=ident,
                deveui=s.get("deveui", ""),
                addr=s.get("addr", ""),
                name=s.get("name", ""),
                decoder=s.get("decoder", ""),
                vendor=s.get("vendor"),
            )
            for name, meta in (s.get("fields") or {}).items():
                sensor.fields[name] = FieldMeta(
                    meta[0], meta[1], meta[2] if len(meta) > 2 else None
                )
            self.sensors[ident] = sensor
        self.units = stored.get("units") or {}

    @callback
    def _data_to_save(self) -> dict[str, Any]:
        return {
            "sensors": {
                ident: {
                    "deveui": s.deveui,
                    "addr": s.addr,
                    "name": s.name,
                    "decoder": s.decoder,
                    "vendor": s.vendor,
                    "fields": {
                        n: [m.unit, m.device_class, m.decimals] for n, m in s.fields.items()
                    },
                }
                for ident, s in self.sensors.items()
            },
            "units": self.units,
        }

    @callback
    def _save(self) -> None:
        self.store.async_delay_save(self._data_to_save, 10)

    # ------------------------------------------------------------- properties
    @property
    def data_link(self) -> str:
        """How measurements reach Home Assistant now."""
        if self.transport == TRANSPORT_USB:
            return LINK_USB if self.usbapi else LINK_USB_STREAM
        return LINK_POLLING if self.polling else LINK_WEBHOOK

    @property
    def polling(self) -> bool:
        """Network box whose webhook does not (yet) deliver: read packets."""
        return self.transport != TRANSPORT_USB and not self.push_confirmed

    @property
    def can_manage(self) -> bool:
        """Sensors can be added, removed, given a decoder from Home Assistant."""
        return self.api is not None

    @property
    def box_available(self) -> bool:
        if self.link is not None:
            if self.link.connected:
                return True
            return self._lost_at is not None and time.monotonic() - self._lost_at < LINK_GRACE
        return self.last_update_success

    @property
    def firmware(self) -> str | None:
        return (self.status.get("sys") or {}).get("fw") or self.info.get("fw")

    def device_info_box(self) -> dr.DeviceInfo:
        info = dr.DeviceInfo(
            identifiers={(DOMAIN, self.mac)},
            connections={(dr.CONNECTION_NETWORK_MAC, dr.format_mac(self.mac))},
            manufacturer="FURGO",
            model=self.product,
            name=f"awaro-{self.suffix}",
        )
        if self.hw:
            info["model_id"] = self.hw
        if self.firmware:
            info["sw_version"] = self.firmware
        if self.host:
            info["configuration_url"] = f"http://{self.host}/"
        return info

    @callback
    def register_box_device(self) -> None:
        """The box device first: its sensors hang off it."""
        device = dr.async_get(self.hass).async_get_or_create(
            config_entry_id=self.config_entry.entry_id, **self.device_info_box()
        )
        self.box_device_id = device.id

    def device_info_sensor(self, ident: str) -> dr.DeviceInfo:
        s = self.sensors[ident]
        info = dr.DeviceInfo(
            identifiers={(DOMAIN, ident)},
            name=s.display_name,
            serial_number=s.deveui if s.deveui and s.deveui != ABP_DEVEUI else (s.addr or ident),
        )
        if VIA_DEVICE_ID and self.box_device_id:
            info["via_device_id"] = self.box_device_id    # type: ignore[typeddict-unknown-key]
        else:
            info["via_device"] = (DOMAIN, self.mac)       # type: ignore[typeddict-unknown-key]
        if s.decoder:
            info["model"] = s.decoder
        if s.vendor:
            info["manufacturer"] = s.vendor
        return info

    # ----------------------------------------------------------------- issues
    def _issue(self, issue: str, active: bool, severity: ir.IssueSeverity = ir.IssueSeverity.WARNING,
               placeholders: dict[str, str] | None = None) -> None:
        issue_id = f"{issue}_{self.config_entry.entry_id}"
        if not active:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        ph = {"name": f"awaro-{self.suffix}", "docs": DOCS_URL, "min_fw": MIN_USB_API_FW}
        ph.update(placeholders or {})
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=severity,
            translation_key=issue,
            translation_placeholders=ph,
            learn_more_url=DOCS_URL,
        )

    # --------------------------------------------------------------- connect
    async def async_connect(self) -> None:
        """Open the link. Raises ConfigEntryNotReady when the box cannot be
        reached now (Home Assistant retries)."""
        if self.transport == TRANSPORT_USB:
            await self._async_connect_usb()
        else:
            await self.async_connect_api_only()
            self._register_webhook()

    async def async_connect_api_only(self) -> None:
        """The HTTP API only, without webhook nor port (entry removal)."""
        data = self.config_entry.data
        auth = None
        if data.get(CONF_USERNAME) or data.get(CONF_PASSWORD):
            auth = f"{data.get(CONF_USERNAME, '')}:{data.get(CONF_PASSWORD, '')}"
        self.api = AwaroApi.http(data[CONF_HOST], auth=auth)

    async def _async_connect_usb(self) -> None:
        data = self.config_entry.data
        port = data[CONF_PORT]
        self.link = AsyncUsbLink(
            port,
            serial_number=data.get(CONF_SERIAL),
            on_event=self._on_stream_event,
            on_state=self._on_link_state,
            retry_interval=LINK_RETRY,
        )
        connected = await self.link.start(wait=LINK_CONNECT_WAIT)
        if not connected:
            kind, message = self.link.link.error_kind, self.link.link.error
            self._closing = True          # its state callbacks still queued: ignored
            await self.link.stop()
            self.link = None
            if kind == "busy":
                self._issue(ISSUE_PORT_BUSY, True, ir.IssueSeverity.ERROR, {"port": port})
            raise ConfigEntryNotReady(
                translation_domain=DOMAIN,
                translation_key="port_busy" if kind == "busy" else "port_unavailable",
                translation_placeholders={"port": port, "error": message or ""},
            )
        self._issue(ISSUE_PORT_BUSY, False)
        self._link_up_once = True
        found = await self.link.probe(timeout=PROBE_TIMEOUT)
        if found is None:
            await asyncio.sleep(PROBE_TIMEOUT)
            found = await self.link.probe(timeout=PROBE_TIMEOUT)
        if found is None:
            self._closing = True
            await self.link.stop()
            self.link = None
            raise ConfigEntryNotReady(
                translation_domain=DOMAIN,
                translation_key="no_answer",
                translation_placeholders={"port": port},
            )
        self._apply_probe(found)

    @callback
    def _apply_probe(self, found: dict[str, Any]) -> None:
        before = self.usbapi
        self.usbapi = bool(found.get("usbapi"))
        if before is not None and before != self.usbapi and not self._closing:
            # firmware updated (or rolled back): other entities apply
            _LOGGER.info("Awaro %s: USB API %s, reloading", self.suffix,
                         "now available" if self.usbapi else "gone")
            self.hass.config_entries.async_schedule_reload(self.config_entry.entry_id)
        if self.usbapi:
            self.api = AwaroApi.usb(self.link)
            self.status = found.get("status") or {}
            self.update_interval = INTERVAL_USB
        else:
            self.api = None
            self.info = found.get("info") or {}
            self.update_interval = INTERVAL_USB_STREAM
        self._issue(
            ISSUE_USB_API,
            not self.usbapi,
            placeholders={"fw": self.info.get("fw") or "?"},
        )
        self._sync_box_device()

    @callback
    def _sync_box_device(self) -> None:
        """Firmware version of the box device, after an update."""
        if self.box_device_id is None or not self.firmware:
            return
        registry = dr.async_get(self.hass)
        device = registry.async_get(self.box_device_id)
        if device is not None and device.sw_version != self.firmware:
            registry.async_update_device(device.id, sw_version=self.firmware)

    async def async_close(self) -> None:
        """Release the port or the webhook (unload)."""
        self._closing = True
        if self._grace_cancel is not None:
            self._grace_cancel()
            self._grace_cancel = None
        for task in (*self._learning.values(), self._relink_task):
            if task is not None and not task.done():
                task.cancel()
        if self._webhook_registered:
            webhook.async_unregister(self.hass, self.config_entry.data[CONF_WEBHOOK_ID])
            self._webhook_registered = False
        if self.link is not None:
            await self.link.stop()
        await self.store.async_save(self._data_to_save())

    # -------------------------------------------------------------- USB link
    @callback
    def _on_link_state(self, connected: bool, kind: str | None, message: str | None) -> None:
        if self._closing or not self._link_up_once:
            return              # the setup itself reports a port it cannot open
        if connected:
            if self._lost_at is not None:
                _LOGGER.info("Awaro %s: USB link back on %s", self.suffix, self.link.port)
            self._lost_at = None
            self._issue(ISSUE_PORT_BUSY, False)
            if self._grace_cancel is not None:
                self._grace_cancel()
                self._grace_cancel = None
            # back after a reboot or a replug, maybe with another firmware
            # (update): look again. The first opening is probed by the setup.
            reopened = self.link is not None and self.link.link.opened > 1
            if reopened and (self._relink_task is None or self._relink_task.done()):
                self._relink_task = self.config_entry.async_create_background_task(
                    self.hass, self._async_relink(), "awaro relink"
                )
        else:
            if self._lost_at is None:
                self._lost_at = time.monotonic()
                _LOGGER.warning("Awaro %s: USB link lost (%s)", self.suffix, message)

                @callback
                def _grace_over(_now: datetime) -> None:
                    self._grace_cancel = None
                    self.async_update_listeners()

                self._grace_cancel = async_call_later(self.hass, LINK_GRACE + 1, _grace_over)
            if kind == "busy":
                self._issue(ISSUE_PORT_BUSY, True, ir.IssueSeverity.ERROR,
                            {"port": self.link.port if self.link else ""})
        self.async_update_listeners()

    async def _async_relink(self) -> None:
        if self.link is None:
            return
        await asyncio.sleep(1.0)       # the console starts a moment after the port
        try:
            found = await self.link.probe(timeout=PROBE_TIMEOUT)
        except AwaroError:
            found = None
        if found is not None:
            self._apply_probe(found)
        await self.async_request_refresh()

    @callback
    def _on_stream_event(self, obj: dict[str, Any]) -> None:
        up = uplink_from_stream(obj)
        if up is not None:
            self._apply_uplink(up)

    # ---------------------------------------------------------------- webhook
    def _register_webhook(self) -> None:
        webhook.async_register(
            self.hass,
            DOMAIN,
            f"Awaro {self.suffix}",
            self.config_entry.data[CONF_WEBHOOK_ID],
            self._handle_webhook,
            local_only=True,
            allowed_methods=["POST"],
        )
        self._webhook_registered = True

    async def _handle_webhook(
        self, hass: HomeAssistant, webhook_id: str, request: web.Request
    ) -> web.Response:
        token = self.config_entry.data.get(CONF_WEBHOOK_TOKEN) or ""
        given = request.headers.get("Authorization", "")
        if not hmac.compare_digest(given.encode(), f"Bearer {token}".encode()):
            return web.Response(status=401)
        try:
            body = await request.json()
        except ValueError:
            return web.Response(status=400)
        if not isinstance(body, dict):
            return web.Response(status=400)
        self._push_ok()
        if body.get("type") in ("up", "join"):
            self.config_entry.async_create_background_task(
                hass, self.async_handle_push(body), "awaro webhook"
            )
        return web.Response(status=200)

    @callback
    def _push_ok(self) -> None:
        if not self.push_confirmed:
            _LOGGER.info("Awaro %s: the box delivers to Home Assistant (webhook)", self.suffix)
        self.push_confirmed = True
        self.push_problem = None
        self.update_interval = INTERVAL_PUSH
        self._issue(ISSUE_PUSH_FALLBACK, False)

    async def async_handle_push(self, body: dict[str, Any]) -> None:
        """A frame posted by the box: values without units, learned once."""
        up = uplink_from_webhook(body, self._known_units(body))
        if up is None:
            return
        if not up.units_known and up.type == "up":
            await self._learn_units(up)
            up = uplink_from_webhook(body, self._known_units(body))
            if up is None:
                return
        self._apply_uplink(up)

    def _known_units(self, body: dict[str, Any]) -> dict[str, str]:
        units = dict(self.units.get(str(body.get("decoder") or "").lower(), {}))
        ident = sensor_ident(body.get("deveui"), body.get("addr"))
        if ident and ident in self.sensors:
            for name, meta in self.sensors[ident].fields.items():
                units.setdefault(name, meta.unit)
        return units

    async def _learn_units(self, up: Uplink) -> None:
        key = up.decoder.lower()
        task = self._learning.get(key)
        if task is None or task.done():
            task = self.hass.async_create_task(self._async_learn(up, key))
            self._learning[key] = task
        try:
            await asyncio.shield(task)
        except Exception:  # noqa: BLE001 - units stay unknown, values still published
            pass
        known = self.units.setdefault(key, {})
        for name in up.fields:
            known.setdefault(name, "")       # never asked again for this decoder
        self._save()

    async def _async_learn(self, up: Uplink, key: str) -> None:
        if self.api is None or not up.decoder or not up.data:
            return
        try:
            fields = await self.api.codec_test(up.decoder, up.data, up.fport or 2)
        except AwaroError as err:
            _LOGGER.debug("Awaro %s: units of %s not learned: %s", self.suffix, up.decoder, err)
            return
        if fields:
            known = self.units.setdefault(key, {})
            for name, f in fields.items():
                if isinstance(f, dict):
                    known[str(name)] = str(f.get("u") or "")

    def _hook_url(self) -> str | None:
        """URL of the webhook as the box must call it: plain http on the
        local network (the box only accepts certificates of public
        authorities, and may not resolve .local names)."""
        path = webhook.async_generate_path(self.config_entry.data[CONF_WEBHOOK_ID])
        try:
            base = get_url(
                self.hass,
                allow_internal=True,
                allow_external=False,
                allow_cloud=False,
                prefer_external=False,
            )
        except NoURLAvailableError:
            base = None
        if base and (base.startswith("https://") or ".local" in base.split("//", 1)[-1]):
            base = None
        if base is None:
            api = getattr(self.hass.config, "api", None)
            if api is not None and api.local_ip and not api.use_ssl:
                try:
                    ip = ipaddress.ip_address(api.local_ip)
                except ValueError:
                    ip = None
                if ip is not None and not (ip.is_loopback or ip.is_link_local):
                    base = f"http://{api.local_ip}:{api.port}"
        if base is None:
            return None
        url = base.rstrip("/") + path
        return url if len(url) <= 127 else None

    async def _async_ensure_hook(self, lns: dict[str, Any]) -> None:
        """The box's webhook integration towards this Home Assistant: added
        once, its old URL replaced, its health read at each refresh."""
        assert self.api is not None
        wid = self.config_entry.data[CONF_WEBHOOK_ID]
        url = self._hook_url()
        hooks = [h for h in lns.get("hooks") or [] if isinstance(h, dict)]
        ours = [h for h in hooks if h.get("type") == "webhook" and wid in str(h.get("url", ""))]
        if url is None:
            self._set_push_problem(PUSH_NO_URL)
            return
        for old in [h for h in ours if h.get("url") != url]:
            await self.api.hook_del(old.get("idx", 0), url=old.get("url"))
        current = next((h for h in ours if h.get("url") == url), None)
        if current is None:
            res = await self.api.hook_add(
                "webhook",
                url,
                name=HOOK_NAME,
                password=self.config_entry.data.get(CONF_WEBHOOK_TOKEN) or "",
            )
            if not res.ok:
                self._set_push_problem(PUSH_NO_SLOT if res.code == -1 else PUSH_REFUSED,
                                       res.reason)
                return
            self.lns_state = res.state
            current = next(
                (h for h in res.state.get("hooks") or [] if h.get("url") == url), None
            )
            _LOGGER.info("Awaro %s: webhook integration added on the box", self.suffix)
        if current is None:
            return
        if not self.push_confirmed and self._test_sent_at is None:
            await self.api.hook_test(current.get("idx", 0))
            self._test_sent_at = time.monotonic()
            return
        if current.get("state") == 2:
            self.push_confirmed = False
            self._set_push_problem(PUSH_UNREACHABLE, str(current.get("smsg") or ""))
        elif (not self.push_confirmed and self._test_sent_at is not None
              and time.monotonic() - self._test_sent_at > PUSH_CONFIRM_WAIT):
            self._set_push_problem(PUSH_UNREACHABLE, str(current.get("smsg") or ""))

    @callback
    def _set_push_problem(self, problem: str, detail: str = "") -> None:
        if self.push_problem != problem:
            _LOGGER.warning(
                "Awaro %s: measurements read every %ss instead of being pushed (%s%s)",
                self.suffix, int(INTERVAL_POLLING.total_seconds()), problem,
                f": {detail}" if detail else "",
            )
        self.push_problem = problem
        self.push_detail = detail
        self.update_interval = INTERVAL_POLLING
        self._issue(ISSUE_PUSH_FALLBACK, True, placeholders={
            "reason": problem, "detail": detail or "-",
        })

    async def async_remove_hook(self) -> None:
        """Remove the webhook integration from the box (entry removed)."""
        if self.api is None:
            return
        wid = self.config_entry.data.get(CONF_WEBHOOK_ID)
        lns = await self.api.lns(pn=1)
        for h in lns.get("hooks") or []:
            if h.get("type") == "webhook" and wid and wid in str(h.get("url", "")):
                await self.api.hook_del(h.get("idx", 0), url=h.get("url"))

    # ----------------------------------------------------------------- update
    async def _async_update_data(self) -> dict[str, Any]:
        try:
            if self.transport == TRANSPORT_USB:
                await self._async_update_usb()
            else:
                await self._async_update_network()
        except AuthError as err:
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN, translation_key="auth_failed"
            ) from err
        except (TransportError, FirmwareTooOld, AwaroError) as err:
            self._note_failure()
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="update_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        self._failing_since = None
        self._issue(ISSUE_UNREACHABLE, False)
        return {"status": self.status, "info": self.info}

    def _note_failure(self) -> None:
        now = time.monotonic()
        if self._failing_since is None:
            self._failing_since = now
        elif now - self._failing_since > UNREACHABLE_ISSUE_AFTER:
            self._issue(ISSUE_UNREACHABLE, True, placeholders={
                "where": self.host or (self.link.port if self.link else ""),
            })

    async def _async_update_usb(self) -> None:
        assert self.link is not None
        if not self.link.connected:
            raise TransportError(f"USB link down: {self.link.link.error or 'not connected'}")
        if not self.usbapi:
            info = await self.link.info()
            if info is not None:
                self.info = info
                if self._times(uptime=info.get("uptime")):
                    # restarted, maybe updated: does it have the USB API now?
                    found = await self.link.probe(timeout=PROBE_TIMEOUT)
                    if found is not None:
                        self._apply_probe(found)
            return
        assert self.api is not None
        self.status = await self.api.status()
        lns = await self.api.lns(pn=POLL_PACKETS if self._packets_initial else 1)
        if lns.get("usb") is False and lns.get("mode") == "local":
            _LOGGER.info("Awaro %s: USB stream turned on (it carries the measurements)",
                         self.suffix)
            await self.api.usb_stream(True)
        self._apply_state(lns)

    async def _async_update_network(self) -> None:
        assert self.api is not None
        self.status = await self.api.status()
        self.host = self.config_entry.data.get(CONF_HOST)
        need_packets = self.polling or self._packets_initial
        lns = await self.api.lns(pn=POLL_PACKETS if need_packets else 1)
        self._apply_state(lns)
        await self._async_ensure_hook(lns)

    @callback
    def _apply_state(self, lns: dict[str, Any]) -> None:
        self.lns_state = lns
        self._sync_box_device()
        sysd = self.status.get("sys") or {}
        self._times(uptime=sysd.get("uptime"), rx_age=(self.status.get("lns") or {}).get("rx_age"))
        self._issue(ISSUE_FORWARD_MODE, lns.get("mode") == "forward")
        builtins = lns.get("builtins") or []
        vendors = lns.get("bvendors") or []
        self.vendors = {
            str(b).lower(): str(v)
            for b, v in zip(builtins, vendors, strict=False)
            if v and str(v).lower() not in ("standard", "generic", "")
        }
        self.decoders = [str(b) for b in builtins] + [
            str(c.get("model")) for c in lns.get("codecs") or [] if c.get("model")
        ]
        self.apply_inventory(lns.get("devices"))
        if self.polling or self._packets_initial:
            self._apply_packets(lns)
        self._packets_initial = False

    @callback
    def _times(self, uptime: Any = None, rx_age: Any = None) -> bool:
        """Start time and last radio frame. True when the box restarted
        since the last reading: its uptime went back. A restart does not
        always remove the USB port (an Awaro LT keeps it across a software
        restart), so the uptime is what tells."""
        now = dt_util.utcnow()
        restarted = False
        if isinstance(uptime, (int, float)) and uptime >= 0:
            if self._uptime is not None and uptime + 5 < self._uptime:
                restarted = True
                _LOGGER.info("Awaro %s restarted (uptime %ss)", self.suffix, int(uptime))
            self._uptime = uptime
            started = now - timedelta(seconds=uptime)
            if self.started is None or abs((started - self.started).total_seconds()) > 30:
                self.started = started.replace(microsecond=0)
        if isinstance(rx_age, (int, float)) and rx_age >= 0:
            last = now - timedelta(seconds=rx_age)
            if self.last_radio is None or abs((last - self.last_radio).total_seconds()) > 5:
                self.last_radio = last.replace(microsecond=0)
        return restarted

    @callback
    def apply_inventory(self, devices: Any) -> None:
        """Sensors declared on the box (only a full, valid list is trusted)."""
        if not isinstance(devices, list):
            return
        seen: set[str] = set()
        new: list[str] = []
        changed_info: list[str] = []
        for d in devices:
            ident = device_ident(d)
            if ident is None:
                continue
            seen.add(ident)
            s = self.sensors.get(ident)
            if s is None:
                s = self.sensors[ident] = SensorData(ident=ident)
                new.append(ident)
            old = (s.name, s.decoder, s.vendor)
            s.name = str(d.get("name") or "")
            s.decoder = str(d.get("decoder") or "")
            s.vendor = self.vendors.get(s.decoder.lower())
            s.deveui = ABP_DEVEUI if d.get("type") == "abp" else ident
            s.addr = str(d.get("addr") or (ident if d.get("type") == "abp" else s.addr)).upper()
            s.devclass = str(d.get("cls") or "") or None
            s.status = str(d.get("status") or "") or None
            s.on_box = True
            if s.fcnt is None and isinstance(d.get("fcnt"), int):
                s.fcnt = d["fcnt"]
            last = _epoch(d.get("last"))
            if last is not None and (s.last_seen is None or last > s.last_seen):
                s.last_seen = last
            if ident not in new and old != (s.name, s.decoder, s.vendor):
                changed_info.append(ident)
        for ident, s in self.sensors.items():
            if ident not in seen:
                s.on_box = False
        for ident in changed_info:
            self._update_device(ident)
        if new or changed_info:
            self._save()
        self._announce()

    @callback
    def apply_action_state(self, state: dict[str, Any]) -> None:
        """The state of the LoRaWAN server returned by an action."""
        if isinstance(state.get("devices"), list):
            self.lns_state = state
            self.apply_inventory(state["devices"])
            self.async_update_listeners()

    @callback
    def _update_device(self, ident: str) -> None:
        device = registry_device(self.hass, self.config_entry.entry_id, ident)
        if device is None:
            return
        s = self.sensors[ident]
        dr.async_get(self.hass).async_update_device(
            device.id,
            name=s.display_name,
            model=s.decoder or None,
            manufacturer=s.vendor,
        )

    @callback
    def _apply_packets(self, lns: dict[str, Any]) -> None:
        """Values from `packets[]`: at the first reading, the newest frame of
        each sensor that has no value yet; when polling, every new frame."""
        packets = [p for p in lns.get("packets") or [] if isinstance(p, dict)]
        by_addr: dict[str, dict[str, Any]] = {}
        for d in lns.get("devices") or []:
            if not isinstance(d, dict):
                continue
            addr = str(d.get("id") if d.get("type") == "abp" else d.get("addr") or "").upper()
            if addr:
                by_addr[addr] = d

        def key(p: dict[str, Any]) -> tuple[int, int]:
            return (int(p.get("ts") or 0), int(p.get("ms") or 0))

        newest = max((key(p) for p in packets), default=None)
        if self._packets_initial:
            done: set[str] = set()
            for p in packets:           # newest first
                up = uplink_from_packet(p, by_addr.get(str(p.get("addr") or "").upper()))
                if up is None or up.type != "up" or not up.fields or up.ident in done:
                    continue
                done.add(up.ident)
                s = self.sensors.get(up.ident)
                if s is not None and s.values and s.last_seen is not None and (
                    _epoch(up.ts) is None or _epoch(up.ts) <= s.last_seen
                ):
                    continue         # restored values are as recent
                self._apply_uplink(up, live=False)
        else:
            for p in sorted(packets, key=key):
                if self._last_packet is not None and key(p) <= self._last_packet:
                    continue
                up = uplink_from_packet(p, by_addr.get(str(p.get("addr") or "").upper()))
                if up is not None:
                    self._apply_uplink(up, live=False)
        if newest is not None:
            self._last_packet = max(newest, self._last_packet or newest)

    # ---------------------------------------------------------------- uplinks
    def _duplicate(self, s: SensorData, up: Uplink) -> bool:
        if up.ts is None:
            return False
        for ts, fcnt in s.recent:
            if fcnt == up.fcnt and abs(ts - up.ts) <= 5:
                return True
        if (up.source == "poll" or up.replay) and s.box_ts is not None and up.ts < s.box_ts - 5:
            return True                 # older than what already arrived
        return False

    @callback
    def _apply_uplink(self, up: Uplink, live: bool = True) -> None:
        s = self.sensors.get(up.ident)
        new_sensor = s is None
        if s is None:
            s = self.sensors[up.ident] = SensorData(ident=up.ident)
        if self._duplicate(s, up):
            return
        if up.replay:
            live = False             # sent late, after an outage of the network
        if up.ts is not None:
            s.recent.append((up.ts, up.fcnt))
            if up.ts >= PLAUSIBLE_EPOCH:
                s.box_ts = max(s.box_ts or 0, up.ts)
        info_changed = False
        if up.name and up.name != s.name:
            s.name, info_changed = up.name, True
        if up.decoder and up.decoder != s.decoder:
            s.decoder, info_changed = up.decoder, True
            s.vendor = self.vendors.get(up.decoder.lower(), s.vendor)
        if up.deveui:
            s.deveui = up.deveui
        if up.addr:
            s.addr = up.addr
        # the stream and the webhook give whole dBm; packets[] of /lns/api the
        # raw float (-67.028458 on the bench): one shape, whatever the path
        if up.rssi is not None:
            s.rssi = round(up.rssi)
        if up.snr is not None:
            s.snr = round(up.snr, 1)
        if up.sf is not None:
            s.sf = up.sf
        if up.fcnt is not None:
            s.fcnt = up.fcnt
        if up.fport is not None and up.fport >= 0:
            s.fport = up.fport
        seen = dt_util.utcnow().replace(microsecond=0) if live else _epoch(up.ts)
        if seen is not None and (s.last_seen is None or seen >= s.last_seen):
            s.last_seen = seen
        if up.type == "join" and s.status in (None, "never"):
            s.status = "joined"
        elif up.type == "up" and s.status in (None, "never", "joined"):
            s.status = "active"
        grew = False
        for name, f in up.fields.items():
            s.values[name] = f.value
            meta = s.fields.get(name)
            if meta is None or (not meta.unit and f.unit):
                s.fields[name] = meta = FieldMeta(
                    f.unit, f.device_class, meta.decimals if meta else None
                )
                grew = True
            dec = value_decimals(f.value)
            if dec is not None and (meta.decimals is None or dec > meta.decimals):
                meta.decimals = dec
                grew = True
        if info_changed and not new_sensor:
            self._update_device(up.ident)
        if new_sensor or grew or info_changed:
            self._save()
        self._announce()
        self.async_update_listeners()

    # ------------------------------------------------------------- entities
    @callback
    def register_entity_adder(
        self, adder: Callable[[list[tuple[str, str]]], None]
    ) -> CALLBACK_TYPE:
        """`adder(keys)` creates entities for new (ident, field) keys; field
        "" stands for the diagnostic entities of a sensor."""
        self._adders.append(adder)

        @callback
        def remove() -> None:
            self._adders.remove(adder)

        self._created.clear()
        self._announce()
        return remove

    @callback
    def _announce(self) -> None:
        if not self._adders:
            return
        keys: list[tuple[str, str]] = []
        for ident, s in self.sensors.items():
            for name in ("", *s.fields):
                if (ident, name) not in self._created:
                    keys.append((ident, name))
        if not keys:
            return
        self._created.update(keys)
        for adder in self._adders:
            adder(keys)

    @callback
    def forget(self, ident: str) -> None:
        """A sensor removed from Home Assistant."""
        self.sensors.pop(ident, None)
        self._created = {k for k in self._created if k[0] != ident}
        self._save()
