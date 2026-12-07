[![Open your Home Assistant instance and open this repository inside HACS.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=Di-Ny&repository=awaro-homeassistant&category=integration)

# Awaro for Home Assistant

Home Assistant integration for the [Awaro](https://awaro.fr) LoRaWAN gateway. The box is
the LoRaWAN network server: it holds the keys of the sensors and decodes their messages.
Home Assistant needs no MQTT broker and no bridge program: plug the box into the Home
Assistant machine, or reach it on your network, and its sensors appear with their
measurements.

![A sensor of the box in Home Assistant (French interface)](images/s31-device.png)

## What it does

- **Two ways to connect the box**, one entry per box:
  - **USB cable** plugged into the Home Assistant machine: Home Assistant holds the
    serial port of the box, receives every sensor message as it arrives, and finds the
    box again after a restart or a replug. No Wi-Fi needed.
  - **Network**: the integration creates a webhook integration on the box, which then
    pushes each message to Home Assistant. When the box cannot reach Home Assistant, the
    integration reads its recent messages every 30 seconds instead and says why.
- **Discovery**: the box is found on USB and on the network (mDNS).
- **One device per sensor**, linked to the box, with one entity per decoded value (unit,
  device class and decimals given by the box's decoder), and diagnostics: RSSI, SNR,
  spreading factor, last seen, join status. Values come back after a restart.
- **Sensors managed from Home Assistant**: add a LoRaWAN sensor (DevEUI, JoinEUI,
  AppKey, decoder from the box's own list, class), change its decoder, remove it (with
  confirmation). The AppKey goes to the box only: Home Assistant does not keep it.
- **Downlinks**: action `awaro.send_downlink`, which returns the verdict of the box.
- **Box health**: temperature, Wi-Fi signal, sensors declared, last radio frame, start
  time, LoRaWAN mode, data link; buttons Identify and Restart (disabled by default).
- Repairs for a USB port held by another program, a firmware too old for USB control, a
  box that cannot push its data, a box unreachable, a box forwarding to an external
  server. Diagnostics download with secrets masked. English and French.

## Requirements

- Home Assistant 2026.2 or later. The integration icon shows from Home Assistant 2026.3.
- An Awaro Pro or Awaro LT with its built-in LoRaWAN server on.
- Over USB: firmware 3.7.0 or later to add, remove and configure sensors from Home
  Assistant. With an older firmware the measurements still arrive; manage the sensors on
  the box's web page.

## Installation

### HACS

1. Click the button at the top of this page, or in HACS open the menu (three dots) >
   **Custom repositories**, add `https://github.com/Di-Ny/awaro-homeassistant`, type
   **Integration**.
2. Download **Awaro**, then restart Home Assistant.

### Manual

Copy `custom_components/awaro` into the `custom_components` folder of your Home Assistant
configuration, then restart Home Assistant.

## Configuration

### Box on USB

1. Plug the box into the Home Assistant machine with a data USB cable.
2. **Settings > Devices & services**: the card **awaro-XXXXXX (USB)** appears; click
   **Add**. Or **Add integration > Awaro > USB cable** and pick its port (on Linux:
   `/dev/serial/by-id/usb-Espressif_USB_JTAG_serial_debug_unit_…`).

![Discovered on USB](images/usb-discovered.png) ![Confirmation](images/usb-confirm.png)

Only one program can use the port. If the `lorawan2mqtt` bridge service runs on the same
machine, stop it first: `sudo systemctl disable --now lorawan2mqtt`. Home Assistant only
writes to the native USB port of an ESP32 (USB id `303A:1001`) and confirms the box by its
answer before adding it. Older boards with a USB-serial chip: use the network.

Home Assistant Container: give the container `/dev` (`-v /dev:/dev`) and the right to open
USB serial ports (`--device-cgroup-rule='c 166:* rmw'`, or `privileged`), so that the
port is found again when the box comes back under another name.

### Box on the network

1. Connect the box to your Wi-Fi first (its web page).
2. **Settings > Devices & services**: the card **awaro-XXXXXX (address)** appears; click
   **Add**. Or **Add integration > Awaro > Network** and type its address.
3. If the box has a web password, enter it. Home Assistant asks again when it changes.

The box needs to reach Home Assistant over plain http on the local network. If the repair
"measurements read every 30 s" appears, set **Settings > System > Network > Local
network** to `http://IP:8123`, IP being the address of Home Assistant on your network,
then reload the integration.

## Adding a sensor

**Settings > Devices & services > Awaro > Configure > Add a LoRaWAN sensor**: DevEUI,
JoinEUI (may stay empty), AppKey, name, decoder, class. Then wake the sensor up next to
the box: its device appears at once, its values with its first message.

![Add a sensor](images/add-sensor.png)

## Sending a command

```yaml
action: awaro.send_downlink
data:
  device_id: 0123456789abcdef0123456789abcdef   # the sensor's device
  port: 2
  payload: "0100012C"      # hexadecimal, from the sensor's manual
  confirmed: true
response_variable: result  # accepted, verdict and reason of the box
```

A battery sensor (class A) receives the command after its next message; a class C sensor
at once. The sensor's acknowledgement shows in the box's packet list.

## Known limitations

- Values a decoder writes as text or lists are not turned into entities.
- Door and alarm flags arrive as numeric sensors (0 or 1).
- In the 30-second fallback, values come from the box's recent messages, without SNR.
- Older Awaro boards with a USB-serial chip cannot be added by USB.

## Removal

**Settings > Devices & services > Awaro > Delete**. Over the network, the webhook
integration is removed from the box with it. Over USB, the port is released.

## Development

```bash
python3.13 -m venv .venv && . .venv/bin/activate
pip install -r requirements_test.txt
python -m pytest --cov=custom_components.awaro
```

Home Assistant does not run on Windows: use Linux or WSL. The tests use a simulated box.
The library is [`awaro`](https://pypi.org/project/awaro/) on PyPI.

## En français

Intégration Home Assistant de la passerelle LoRaWAN Awaro : la box branchée en USB sur la
machine Home Assistant (ou jointe par le réseau) est découverte, on clique sur
« Ajouter », et ses capteurs apparaissent avec leurs mesures, sans broker MQTT ni
programme de pont. Les capteurs se déclarent depuis Home Assistant (Configurer > Ajouter
un capteur LoRaWAN) ; l'AppKey va à la box seulement. L'interface est traduite en
français. Installation : HACS, dépôt personnalisé `https://github.com/Di-Ny/awaro-homeassistant`,
type Intégration, puis redémarrer Home Assistant.

## License

[MIT](LICENSE). Awaro is a trademark of its owner.
