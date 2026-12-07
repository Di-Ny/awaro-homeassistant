"""Test doubles for a held USB port: a box console safe to read and write
from two threads, and the serial ports of a host (plug, unplug, rename, held
by another program). Identifiers are fictitious."""
import threading
import time

from fakebox import FakeSerial

MAC = "AA:BB:CC:DD:EE:FF"
INFO = ('{"name":"GW_AABBCCDDEEFF","mac":"%s","host":"awaro-DDEEFF","mode":"sta",'
        '"ssid":"HomeNet","rssi":-50,"ip":"192.0.2.10","fw":"%s","hw":"awaro_lt",'
        '"uptime":12}\n')
EVENT = {"type": "up", "ts": 1765000000, "deveui": "AABBCCDDEEFF0011", "name": "cellar",
         "group": 1, "addr": "01A30001", "fport": 2, "fcnt": 42, "len": 4,
         "data": "00D73C00", "rssi": -87, "snr": 9.5, "sf": 7,
         "fields": {"temp": {"v": 21.5, "u": "°C", "c": "temperature"}}}


class Console(FakeSerial):
    """FakeSerial with a lock (read and write come from two threads) and a
    fictitious `info json`."""

    def __init__(self, box, **kw):
        super().__init__(box, **kw)
        self.lock = threading.Lock()

    def write(self, data):
        with self.lock:
            if data.strip() == b"info json":
                self.lines.append("info json")
                if not self.silent:
                    self._emit(INFO % (MAC, self.box.fw))
                    self._emit("\x1b[0;32mawaro> \x1b[0m")
                return len(data)
            return super().write(data)

    def read(self, n=1):
        with self.lock:
            if self.out:
                return super().read(n)
        time.sleep(0.001)
        return b""

    def push(self, text):
        with self.lock:
            self._emit(text)


class Handle:
    """One opening of a port: dies when the box is unplugged or reboots."""

    def __init__(self, ports, name, console):
        self.ports, self.name, self.console = ports, name, console
        self.closed = False
        self.generation = ports.generation[name]

    def _alive(self):
        if self.closed or self.ports.generation.get(self.name) != self.generation:
            raise OSError("device reports readiness to read but returned no data "
                          "(device disconnected or multiple access on port?)")

    def read(self, n=1):
        self._alive()
        return self.console.read(n)

    def write(self, data):
        self._alive()
        return self.console.write(data)

    def flush(self):
        pass

    def close(self):
        self.closed = True


class Ports:
    """The serial ports of a host: plug, unplug, hold by another program."""

    def __init__(self):
        self.present = {}        # name -> console
        self.serial = {}         # name -> USB serial number
        self.generation = {}
        self.held = set()        # held by another program
        self.opens = []

    def plug(self, name, console, serial=MAC):
        self.present[name] = console
        self.serial[name] = serial
        self.generation[name] = self.generation.get(name, 0) + 1

    def unplug(self, name):
        self.present.pop(name, None)
        self.generation[name] = self.generation.get(name, 0) + 1

    def opener(self, name, baud=115200):
        self.opens.append(name)
        if name in self.held:
            raise OSError("[Errno 11] Could not exclusively lock port %s: Resource "
                          "temporarily unavailable" % name)
        console = self.present.get(name)
        if console is None:
            raise OSError("[Errno 2] could not open port %s: [Errno 2] No such file or "
                          "directory: '%s'" % (name, name))
        return Handle(self, name, console)

    def finder(self, serial_number, exclude=None):
        for name, sn in self.serial.items():
            if name != exclude and name in self.present and sn == serial_number:
                return name
        return None


def wait_for(cond, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return False
