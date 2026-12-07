"""Constants of the Awaro integration."""

from datetime import timedelta
from typing import Final

DOMAIN: Final = "awaro"
MANUFACTURER: Final = "FURGO"

CONF_TRANSPORT: Final = "transport"
CONF_PORT: Final = "port"
CONF_SERIAL: Final = "usb_serial"
CONF_MAC: Final = "mac"
CONF_PRODUCT: Final = "product"
CONF_HW: Final = "hw"
CONF_WEBHOOK_ID: Final = "webhook_id"
CONF_WEBHOOK_TOKEN: Final = "webhook_token"

TRANSPORT_USB: Final = "usb"
TRANSPORT_NETWORK: Final = "network"

# How the measurements reach Home Assistant (diagnostic sensor "Data link").
LINK_USB: Final = "usb"                  # USB stream + USB API (firmware 3.7.0+)
LINK_USB_STREAM: Final = "usb_stream"    # USB stream only (older firmware)
LINK_WEBHOOK: Final = "webhook"          # the box posts to a Home Assistant webhook
LINK_POLLING: Final = "polling"          # fallback: recent packets read periodically
DATA_LINKS: Final = [LINK_USB, LINK_USB_STREAM, LINK_WEBHOOK, LINK_POLLING]

# Why the webhook could not be used (issue "push_fallback").
PUSH_NO_SLOT: Final = "no_slot"
PUSH_UNREACHABLE: Final = "unreachable"
PUSH_NO_URL: Final = "no_url"
PUSH_REFUSED: Final = "refused"

INTERVAL_USB: Final = timedelta(seconds=120)
INTERVAL_USB_STREAM: Final = timedelta(seconds=300)
INTERVAL_PUSH: Final = timedelta(seconds=60)
INTERVAL_POLLING: Final = timedelta(seconds=30)

LINK_CONNECT_WAIT: Final = 8.0       # seconds to open the port at setup
LINK_RETRY: Final = 2.0              # seconds between two tries to open the port
PROBE_TIMEOUT: Final = 3.0           # seconds for the box to answer on its port
LINK_GRACE: Final = 90.0             # a box rebooting is not "unavailable" at once
PUSH_CONFIRM_WAIT: Final = 45.0      # seconds for the test message of the webhook
UNREACHABLE_ISSUE_AFTER: Final = 1800.0
POLL_PACKETS: Final = 50

HOOK_NAME: Final = "Home Assistant"
MIN_USB_API_FW: Final = "3.7.0"

ISSUE_USB_API: Final = "usb_api_missing"
ISSUE_PORT_BUSY: Final = "port_busy"
ISSUE_UNREACHABLE: Final = "unreachable"
ISSUE_PUSH_FALLBACK: Final = "push_fallback"
ISSUE_FORWARD_MODE: Final = "forward_mode"
ALL_ISSUES: Final = (ISSUE_USB_API, ISSUE_PORT_BUSY, ISSUE_UNREACHABLE,
                     ISSUE_PUSH_FALLBACK, ISSUE_FORWARD_MODE)

STORAGE_VERSION: Final = 1

SERVICE_SEND_DOWNLINK: Final = "send_downlink"
ATTR_DEVICE_ID: Final = "device_id"
ATTR_PORT: Final = "port"
ATTR_PAYLOAD: Final = "payload"
ATTR_CONFIRMED: Final = "confirmed"

DOCS_URL: Final = "https://github.com/Di-Ny/awaro-homeassistant"
