"""Config flow of the Awaro integration: USB (discovered or picked), network
(discovered over mDNS or typed), web password, re-authentication; options
flow to manage the sensors of the box."""

from __future__ import annotations

import logging
import os
import re
import secrets
from typing import Any

from awaro.aio import AwaroApi, find_device
from awaro.errors import AuthError, AwaroError, TransportError, UsageError
from awaro.link import (
    inspect_port,
    normalize_mac,
    port_is_esp32_native,
    port_serial_number,
)
import voluptuous as vol

from homeassistant.config_entries import (
    SOURCE_ZEROCONF,
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.selector import (
    BooleanSelector,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.helpers.service_info.usb import UsbServiceInfo
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo

from .coordinator import registry_device
from .const import (
    CONF_HW,
    CONF_MAC,
    CONF_PORT,
    CONF_PRODUCT,
    CONF_SERIAL,
    CONF_TRANSPORT,
    CONF_WEBHOOK_ID,
    CONF_WEBHOOK_TOKEN,
    DOMAIN,
    MIN_USB_API_FW,
    TRANSPORT_NETWORK,
    TRANSPORT_USB,
)

_LOGGER = logging.getLogger(__name__)

HOSTNAME_RE = re.compile(r"^awaro-([0-9a-f]{6})(\.local)?\.?$", re.I)
NO_DECODER = "-"


def _by_id(path: str) -> str:
    """The stable /dev/serial/by-id name of a port, when there is one."""
    try:
        from homeassistant.components.usb import get_serial_by_id
    except ImportError:          # pragma: no cover - usb is a dependency
        return path
    return get_serial_by_id(path)


def _list_native_ports() -> list[tuple[str, str]]:
    """(stable path, label) of the ESP32 native USB ports of this machine."""
    try:
        from serial.tools import list_ports
    except ImportError:          # pragma: no cover
        return []
    from awaro.transport import is_esp32_native

    out = []
    for p in list_ports.comports():
        if is_esp32_native(p):
            path = _by_id(p.device)
            out.append((path, f"{p.device} - {p.serial_number or '?'}"))
    return out


def _values(obj: Any) -> list[str]:
    if isinstance(obj, dict):
        return [v for x in obj.values() for v in _values(x)]
    if isinstance(obj, (list, tuple)):
        return [v for x in obj for v in _values(x)]
    return [obj] if isinstance(obj, str) else []


def _title(product: str, mac: str) -> str:
    return f"{product} (awaro-{mac[-6:]})"


class AwaroConfigFlow(ConfigFlow, domain=DOMAIN):
    """Add one box (one entry per box, unique id = its MAC address)."""

    VERSION = 1

    def __init__(self) -> None:
        self._port: str | None = None
        self._serial: str | None = None
        self._found: dict[str, Any] = {}
        self._host: str | None = None
        self._status: dict[str, Any] = {}

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return AwaroOptionsFlow()

    # ----------------------------------------------------------------- user
    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return self.async_show_menu(step_id="user", menu_options=["pick_port", "network"])

    # ------------------------------------------------------------------ USB
    async def _port_used_elsewhere(self, *paths: str) -> bool:
        """A port another integration already uses (a Zigbee or Thread stick
        on an ESP32): never touch it."""
        others = [
            value
            for entry in self.hass.config_entries.async_entries()
            if entry.domain != DOMAIN
            for value in _values(dict(entry.data))
            if value.startswith(("/dev/", "COM"))
        ]
        if not others:
            return False

        def same_port() -> bool:        # real paths: file system, not in the loop
            wanted = {os.path.realpath(p) for p in paths if p} | {p for p in paths if p}
            return any(v in wanted or os.path.realpath(v) in wanted for v in others)

        return await self.hass.async_add_executor_job(same_port)

    async def async_step_usb(self, discovery_info: UsbServiceInfo) -> ConfigFlowResult:
        """An ESP32 native USB port appeared: confirm it is an Awaro before
        offering it (303A:1001 is the id of every ESP32-S3 native port)."""
        if (discovery_info.vid or "").upper() != "303A" or (discovery_info.pid or "").upper() != "1001":
            return self.async_abort(reason="not_awaro")
        mac = normalize_mac(discovery_info.serial_number)
        port = await self.hass.async_add_executor_job(_by_id, discovery_info.device)
        if mac:
            # the network discovery of the same box may have come first (it
            # does at startup): the cable wins, one card per box
            await self.async_set_unique_id(mac, raise_on_progress=False)
            self._abort_if_box_configured(port)
            self._abort_network_flows(mac)
        if await self._port_used_elsewhere(port, discovery_info.device):
            return self.async_abort(reason="port_in_use")
        self._port, self._serial = port, discovery_info.serial_number
        return await self._async_inspect_and_confirm(port, mac, abort_on_error=True)

    async def async_step_pick_port(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Choose the USB port of the box (only ESP32 native ports)."""
        errors: dict[str, str] = {}
        if user_input is not None:
            port = user_input[CONF_PORT].strip()
            native = await self.hass.async_add_executor_job(port_is_esp32_native, port)
            serial = await self.hass.async_add_executor_job(port_serial_number, port)
            mac = normalize_mac(serial)
            if not native:
                errors[CONF_PORT] = "not_esp32_port"
            elif mac and any(e.unique_id == mac for e in self._async_current_entries()):
                return self.async_abort(reason="already_configured")
            elif await self._port_used_elsewhere(port):
                errors[CONF_PORT] = "port_in_use"
            else:
                self._port, self._serial = port, serial
                result = await self._async_inspect_and_confirm(port, mac, abort_on_error=False)
                if isinstance(result, str):
                    errors[CONF_PORT] = result
                else:
                    return result
        ports = await self.hass.async_add_executor_job(_list_native_ports)
        options = [SelectOptionDict(value=p, label=label) for p, label in ports]
        schema = vol.Schema({
            vol.Required(CONF_PORT, default=ports[0][0] if ports else ""): SelectSelector(
                SelectSelectorConfig(options=options, custom_value=True,
                                     mode=SelectSelectorMode.DROPDOWN)
            ),
        })
        return self.async_show_form(step_id="pick_port", data_schema=schema, errors=errors,
                                    description_placeholders={"count": str(len(ports))})

    async def _async_inspect_and_confirm(self, port: str, mac: str | None,
                                         abort_on_error: bool) -> ConfigFlowResult | str:
        res = await self.hass.async_add_executor_job(inspect_port, port)
        if not res.get("awaro"):
            reason = "port_busy" if res.get("error_kind") == "busy" else (
                "cannot_open" if res.get("error") else "not_awaro")
            if abort_on_error:
                return self.async_abort(reason=reason, description_placeholders={"port": port})
            return reason
        mac = res.get("mac") or mac
        if not mac:
            if abort_on_error:
                return self.async_abort(reason="not_awaro")
            return "not_awaro"
        await self.async_set_unique_id(mac, raise_on_progress=False)
        self._abort_if_box_configured(port)
        self._abort_network_flows(mac)
        self._found = res
        self.context["title_placeholders"] = {"name": f"awaro-{mac[-6:]} (USB)"}
        if res.get("usbapi"):
            return await self.async_step_usb_confirm()
        return await self.async_step_usb_confirm_stream()

    @callback
    def _abort_network_flows(self, mac: str) -> None:
        """Drop the network discovery of this box: it is on USB."""
        for flow in self._async_in_progress(include_uninitialized=True):
            if (flow["flow_id"] != self.flow_id
                    and flow["context"].get("unique_id") == mac
                    and flow["context"].get("source") == SOURCE_ZEROCONF):
                self.hass.config_entries.flow.async_abort(flow["flow_id"])

    @callback
    def _abort_if_box_configured(self, port: str) -> None:
        """Already set up: a USB entry follows its port when the system
        renamed it; a network entry is left alone (one entry per box)."""
        for entry in self._async_current_entries(include_ignore=False):
            if entry.unique_id == self.unique_id and entry.data.get(CONF_TRANSPORT) == TRANSPORT_USB \
                    and entry.data.get(CONF_PORT) != port:
                self.hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_PORT: port})
        self._abort_if_unique_id_configured()

    async def async_step_usb_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Box with the USB API: measurements and control."""
        return await self._async_usb_confirm("usb_confirm", user_input)

    async def async_step_usb_confirm_stream(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Box without the USB API (firmware before 3.7.0): measurements only."""
        return await self._async_usb_confirm("usb_confirm_stream", user_input)

    async def _async_usb_confirm(self, step_id: str, user_input: dict[str, Any] | None) -> ConfigFlowResult:
        res = self._found
        if res.get("usbapi"):
            sysd = (res.get("status") or {}).get("sys") or {}
            fw, hw, product = sysd.get("fw"), sysd.get("hw"), sysd.get("product")
        else:
            info = res.get("info") or {}
            fw, hw, product = info.get("fw"), info.get("hw"), None
        product = product or "Awaro"
        mac = self.unique_id or ""
        if user_input is not None:
            ip = ((res.get("status") or {}).get("net") or {}).get("ip") or (res.get("info") or {}).get("ip")
            data = {
                CONF_TRANSPORT: TRANSPORT_USB,
                CONF_PORT: self._port,
                CONF_SERIAL: self._serial or (res.get("config") or {}).get("wifi_mac") or mac,
                CONF_MAC: mac,
                CONF_PRODUCT: product,
                CONF_HW: hw,
            }
            if ip and ip not in ("0.0.0.0", "192.168.4.1"):
                data[CONF_HOST] = ip
            return self.async_create_entry(title=_title(product, mac), data=data)
        return self.async_show_form(
            step_id=step_id,
            description_placeholders={
                "name": f"awaro-{mac[-6:]}",
                "product": product,
                "fw": fw or "?",
                "port": self._port or "",
                "min_fw": MIN_USB_API_FW,
            },
        )

    # -------------------------------------------------------------- network
    async def _async_probe_host(self, host: str, auth: str | None) -> dict[str, Any]:
        api = AwaroApi.http(host, auth=auth, timeout=6.0)
        status = await api.status()
        config = await api.config()
        return {"status": status, "config": config}

    async def async_step_network(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            host = user_input[CONF_HOST].strip().removeprefix("http://").rstrip("/")
            self._host = host
            try:
                found = await self._async_probe_host(host, None)
            except AuthError:
                return await self.async_step_auth()
            except TransportError:
                errors["base"] = "cannot_connect"
            except (AwaroError, UsageError):
                errors["base"] = "not_awaro"
            else:
                return await self._async_create_network(found, {})
        schema = vol.Schema({vol.Required(CONF_HOST, default=self._host or ""): str})
        return self.async_show_form(step_id="network", data_schema=schema, errors=errors)

    @callback
    def _abort_if_known_box(self, host: str | None, creds: dict[str, str] | None = None) -> None:
        """One entry per box. A network entry follows the new address (and
        password) and reloads; a USB entry only records the address, for the
        link to the box's page, and keeps its port."""
        for entry in self._async_current_entries(include_ignore=False):
            if entry.unique_id != self.unique_id:
                continue
            network = entry.data.get(CONF_TRANSPORT) == TRANSPORT_NETWORK
            data = {**entry.data}
            if host:
                data[CONF_HOST] = host
            if network and creds:
                data.update(creds)
            if data != dict(entry.data):
                self.hass.config_entries.async_update_entry(entry, data=data)
                if network:
                    self.hass.config_entries.async_schedule_reload(entry.entry_id)
        self._abort_if_unique_id_configured()

    async def async_step_zeroconf(self, discovery_info: ZeroconfServiceInfo) -> ConfigFlowResult:
        host = str(discovery_info.ip_address) if discovery_info.ip_address else discovery_info.host
        m = HOSTNAME_RE.match(discovery_info.hostname or "")
        if m:
            suffix = m.group(1).upper()
            for entry in self._async_current_entries():
                if (entry.unique_id or "").endswith(suffix):
                    if entry.data.get(CONF_HOST) != host:
                        self.hass.config_entries.async_update_entry(
                            entry, data={**entry.data, CONF_HOST: host}
                        )
                        if entry.data.get(CONF_TRANSPORT) == TRANSPORT_NETWORK:
                            self.hass.config_entries.async_schedule_reload(entry.entry_id)
                    return self.async_abort(reason="already_configured")
        self._host = host
        try:
            found = await self._async_probe_host(host, None)
        except AuthError:
            name = f"awaro-{m.group(1).upper()} ({host})" if m else host
            self.context["title_placeholders"] = {"name": name}
            self._found = {"auth": True}
            return await self.async_step_zeroconf_confirm()
        except (AwaroError, UsageError):
            return self.async_abort(reason="not_awaro")
        mac = normalize_mac(found["config"].get("wifi_mac"))
        if not mac:
            return self.async_abort(reason="not_awaro")
        await self.async_set_unique_id(mac)
        self._abort_if_known_box(host)
        self._found = found
        self.context["title_placeholders"] = {"name": f"awaro-{mac[-6:]} ({host})"}
        return await self.async_step_zeroconf_confirm()

    async def async_step_zeroconf_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            if self._found.get("auth"):
                return await self.async_step_auth()
            return await self._async_create_network(self._found, {})
        sysd = (self._found.get("status") or {}).get("sys") or {}
        return self.async_show_form(
            step_id="zeroconf_confirm",
            description_placeholders={
                # the card title is "awaro-XXXXXX (address)": the name alone here
                "name": self.context.get("title_placeholders", {}).get("name", "").split(" (")[0],
                "host": self._host or "",
                "product": sysd.get("product") or "Awaro",
                "fw": sysd.get("fw") or "?",
            },
        )

    async def async_step_auth(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The box has a web password."""
        errors: dict[str, str] = {}
        if user_input is not None:
            creds = {CONF_USERNAME: user_input.get(CONF_USERNAME, ""),
                     CONF_PASSWORD: user_input[CONF_PASSWORD]}
            try:
                found = await self._async_probe_host(
                    self._host or "", f"{creds[CONF_USERNAME]}:{creds[CONF_PASSWORD]}"
                )
            except AuthError:
                errors["base"] = "invalid_auth"
            except TransportError:
                errors["base"] = "cannot_connect"
            except (AwaroError, UsageError):
                errors["base"] = "not_awaro"
            else:
                return await self._async_create_network(found, creds)
        schema = vol.Schema({
            vol.Optional(CONF_USERNAME, default="admin"): str,
            vol.Required(CONF_PASSWORD): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
        })
        return self.async_show_form(step_id="auth", data_schema=schema, errors=errors,
                                    description_placeholders={"host": self._host or ""})

    async def _async_create_network(self, found: dict[str, Any], creds: dict[str, str]) -> ConfigFlowResult:
        mac = normalize_mac((found.get("config") or {}).get("wifi_mac"))
        if not mac:
            return self.async_abort(reason="not_awaro")
        await self.async_set_unique_id(mac, raise_on_progress=False)
        self._abort_if_known_box(self._host, creds)
        sysd = (found.get("status") or {}).get("sys") or {}
        product = sysd.get("product") or "Awaro"
        data = {
            CONF_TRANSPORT: TRANSPORT_NETWORK,
            CONF_HOST: self._host,
            CONF_MAC: mac,
            CONF_PRODUCT: product,
            CONF_HW: sysd.get("hw"),
            CONF_WEBHOOK_ID: secrets.token_hex(16),
            CONF_WEBHOOK_TOKEN: secrets.token_hex(16),
            **creds,
        }
        return self.async_create_entry(title=_title(product, mac), data=data)

    # ---------------------------------------------------------------- reauth
    async def async_step_reauth(self, entry_data: dict[str, Any]) -> ConfigFlowResult:
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            creds = {CONF_USERNAME: user_input.get(CONF_USERNAME, ""),
                     CONF_PASSWORD: user_input[CONF_PASSWORD]}
            try:
                found = await self._async_probe_host(
                    entry.data[CONF_HOST], f"{creds[CONF_USERNAME]}:{creds[CONF_PASSWORD]}"
                )
            except AuthError:
                errors["base"] = "invalid_auth"
            except TransportError:
                errors["base"] = "cannot_connect"
            except (AwaroError, UsageError):
                errors["base"] = "not_awaro"
            else:
                if normalize_mac(found["config"].get("wifi_mac")) != entry.unique_id:
                    return self.async_abort(reason="wrong_box")
                return self.async_update_reload_and_abort(entry, data_updates=creds)
        schema = vol.Schema({
            vol.Optional(CONF_USERNAME, default=entry.data.get(CONF_USERNAME) or "admin"): str,
            vol.Required(CONF_PASSWORD): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
        })
        return self.async_show_form(step_id="reauth_confirm", data_schema=schema, errors=errors,
                                    description_placeholders={"name": entry.title})


# ======================================================================
# Options: manage the sensors of the box
# ======================================================================

def _sensor_options(coordinator) -> list[SelectOptionDict]:
    return [
        SelectOptionDict(value=ident, label=f"{s.display_name} ({ident})")
        for ident, s in sorted(coordinator.sensors.items(), key=lambda kv: kv[1].display_name.lower())
        if s.on_box
    ]


def _decoder_options(coordinator) -> list[SelectOptionDict]:
    return [SelectOptionDict(value=NO_DECODER, label="-")] + [
        SelectOptionDict(value=d, label=d) for d in sorted(set(coordinator.decoders), key=str.lower)
    ]


class AwaroOptionsFlow(OptionsFlow):
    """Add a sensor, remove one, change its decoder. Each action is applied
    on the box at once; nothing is stored in Home Assistant (the AppKey goes
    to the box only)."""

    def __init__(self) -> None:
        self._ident: str | None = None

    @property
    def coordinator(self):
        return getattr(self.config_entry, "runtime_data", None)

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        c = self.coordinator
        if c is None:
            return self.async_abort(reason="not_loaded")
        if not c.can_manage:
            return self.async_abort(reason="needs_usb_api",
                                    description_placeholders={"min_fw": MIN_USB_API_FW})
        if not c.decoders:
            await c.async_refresh()
        return self.async_show_menu(step_id="init",
                                    menu_options=["add_sensor", "set_decoder", "remove_sensor"])

    async def async_step_add_sensor(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        c = self.coordinator
        errors: dict[str, str] = {}
        if user_input is not None:
            deveui = re.sub(r"[\s:-]", "", user_input["deveui"]).upper()
            decoder = user_input.get("decoder") or NO_DECODER
            try:
                # read the box now: the sensor may have been added on its page
                declared = find_device(await c.api.lns(pn=1), deveui) is not None
            except AwaroError:
                declared = None
            if declared is None:
                errors["base"] = "cannot_connect"
            elif declared:
                # adding it again would reset its session: never silently
                errors["deveui"] = "already_declared"
            else:
                try:
                    res = await c.api.add_otaa(
                        deveui,
                        user_input["appkey"],
                        joineui=user_input.get("joineui") or "",
                        name=user_input.get("name") or "",
                        decoder="" if decoder == NO_DECODER else decoder,
                        devclass=user_input.get("devclass") or "a",
                    )
                except UsageError as err:
                    errors["base"] = "invalid_input"
                    _LOGGER.debug("Sensor not added: %s", err)   # never the AppKey
                except AwaroError:
                    errors["base"] = "cannot_connect"
                else:
                    if res.ok:
                        c.apply_action_state(res.state)
                        return self.async_abort(reason="sensor_added",
                                                description_placeholders={"name": user_input.get("name") or deveui})
                    errors["base"] = "refused"
            # the form comes back WITHOUT the AppKey
            user_input = {k: v for k, v in user_input.items() if k != "appkey"}
        defaults = user_input or {}
        schema = vol.Schema({
            vol.Required("deveui", default=defaults.get("deveui", "")): str,
            vol.Optional("joineui", default=defaults.get("joineui", "")): str,
            vol.Required("appkey"): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
            vol.Optional("name", default=defaults.get("name", "")): str,
            vol.Required("decoder", default=defaults.get("decoder", NO_DECODER)): SelectSelector(
                SelectSelectorConfig(options=_decoder_options(c), mode=SelectSelectorMode.DROPDOWN)
            ),
            vol.Required("devclass", default=defaults.get("devclass", "a")): SelectSelector(
                SelectSelectorConfig(options=["a", "c"], translation_key="devclass",
                                     mode=SelectSelectorMode.LIST)
            ),
        })
        return self.async_show_form(step_id="add_sensor", data_schema=schema, errors=errors)

    async def async_step_set_decoder(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        c = self.coordinator
        options = _sensor_options(c)
        if not options:
            return self.async_abort(reason="no_sensors")
        errors: dict[str, str] = {}
        if user_input is not None:
            ident = user_input["sensor"]
            decoder = user_input["decoder"]
            try:
                res = await c.api.set_decoder(ident, "" if decoder == NO_DECODER else decoder)
            except AwaroError:
                errors["base"] = "cannot_connect"
            else:
                if res.ok:
                    c.apply_action_state(res.state)
                    return self.async_abort(reason="decoder_changed")
                errors["base"] = "refused"
        schema = vol.Schema({
            vol.Required("sensor"): SelectSelector(SelectSelectorConfig(options=options)),
            vol.Required("decoder", default=NO_DECODER): SelectSelector(
                SelectSelectorConfig(options=_decoder_options(c), mode=SelectSelectorMode.DROPDOWN)
            ),
        })
        return self.async_show_form(step_id="set_decoder", data_schema=schema, errors=errors)

    async def async_step_remove_sensor(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        c = self.coordinator
        options = _sensor_options(c)
        if not options:
            return self.async_abort(reason="no_sensors")
        if user_input is not None:
            self._ident = user_input["sensor"]
            return await self.async_step_remove_confirm()
        schema = vol.Schema({vol.Required("sensor"): SelectSelector(SelectSelectorConfig(options=options))})
        return self.async_show_form(step_id="remove_sensor", data_schema=schema)

    async def async_step_remove_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Deleting a sensor deletes its keys on the box: asked explicitly."""
        c = self.coordinator
        ident = self._ident or ""
        s = c.sensors.get(ident)
        name = s.display_name if s else ident
        errors: dict[str, str] = {}
        if user_input is not None:
            if not user_input.get("confirm"):
                errors["confirm"] = "confirm_needed"
            else:
                try:
                    res = await c.api.delete_sensor(ident)
                except AwaroError:
                    errors["base"] = "cannot_connect"
                else:
                    if res.ok:
                        device = registry_device(self.hass, self.config_entry.entry_id, ident)
                        if device is not None:
                            # the sensor device belongs to this entry only
                            dr.async_get(self.hass).async_remove_device(device.id)
                        c.forget(ident)
                        c.apply_action_state(res.state)
                        return self.async_abort(reason="sensor_removed",
                                                description_placeholders={"name": name})
                    errors["base"] = "refused"
        schema = vol.Schema({vol.Required("confirm", default=False): BooleanSelector()})
        return self.async_show_form(step_id="remove_confirm", data_schema=schema, errors=errors,
                                    description_placeholders={"name": name, "ident": ident})

