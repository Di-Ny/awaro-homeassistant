"""Test doubles: a box that answers the API like firmware 3.6.10 / 3.7.0 does,
its serial console (echo, coloured prompt, log and @LNS lines around the
@API answers), and a transport that talks to it directly."""
import json
import re
import socket
import threading
import time
from urllib.parse import parse_qsl, urlsplit

BUILTINS = ["cayenne", "Milesight", "LHT65N", "S31-LB"]


class FakeLns:
    """State and actions of /lns/api, plus the few other routes."""

    def __init__(self, fw="3.7.0", usb=False, v37=True):
        self.fw = fw
        self.v37 = v37             # verdicts, errc, hooks[].conn of firmware 3.7.0
        self.usb = usb             # answering through the USB API
        self.devices = []
        self.hooks = []
        self.codecs = []
        self.mode = "local"
        self.usb_stream = True
        self.adr = True
        self.relay = False
        self.boot = time.monotonic() - 12      # uptime 12 s at start
        self.matter = None         # {"up":..., "code":..., "qr":...} on Matter boxes
        self.config = {"wifi_ssid": "HomeNet", "wifi_pswd": "", "wifi_pswd_set": True,
                       "wifi_ssid2": "", "wifi_pswd2": "", "wifi_pswd2_set": False,
                       "gw_wifi_mode": "station", "wifi_eap_en": "0"}
        self.resp = []             # decoded POST /resp bodies
        self.fail_next = None      # (status, body) answered AFTER the route ran
        self.fail_before = None    # (status, body) answered, the route NOT run
        self.log = []              # (method, path, query dict, body)
        self.hist = {}
        self.packets = [{"ts": 1796594441, "type": "up", "label": "cellar", "addr": "01A30001",
                         "group": 1, "fcnt": 42, "fport": 2, "hex": "00D73C00",
                         "rssi": -87.2, "sf": 7, "dec": "temp=21.5°C"}]

    # ---- routes --------------------------------------------------------
    def handle(self, method, target, body=None):
        # Injected failures hit the next request that changes something (a POST
        # or an action), not the state reads around it.
        changes = method == "POST" or "action=" in target
        if changes and self.fail_before is not None:   # e.g. 503 out of memory at start
            status, obj = self.fail_before
            self.fail_before = None
            self.log.append((method, target, None, body))
            return status, obj
        status, obj = self._route(method, target, body)
        if changes and self.fail_next is not None:     # e.g. 503 too large, 500 cut
            status, obj = self.fail_next
            self.fail_next = None
        return status, obj

    def _route(self, method, target, body=None):
        u = urlsplit(target)
        q = dict(parse_qsl(u.query, keep_blank_values=True))
        self.log.append((method, u.path, q, body))
        if u.path == "/status":
            return 200, {"lns": {"mode": self.mode, "devices": len(self.devices)},
                         "net": {"ip": "192.0.2.10", "ssid": "HomeNet", "rssi": -52,
                                 "wnet": 1},
                         "sys": {"fw": self.fw, "hw": "awaro_ltm", "product": "Awaro LT",
                                 "uptime": int(time.monotonic() - self.boot), "heap": 1000,
                                 "usbapi": 1}}
        if u.path == "/config.json":
            return 200, dict(self.config)
        if u.path == "/resp" and method == "POST":
            self.resp.append(dict(parse_qsl(body or "", keep_blank_values=True)))
            return 200, "<html><body>saved</body></html>"
        if u.path == "/identify" and method == "POST":
            return 200, ""
        if u.path == "/reboot" and method == "POST":
            self.boot = time.monotonic()
            return 200, "OK"
        if u.path == "/fw":
            return 200, {"cur": self.fw, "hw": "awaro_ltm", "chk": 0, "checked": 1,
                         "avail": "", "err": "", "list": [self.fw]}
        if u.path == "/wifi_scan":
            return 200, [{"ssid": "HomeNet", "rssi": -50, "sec": 1}]
        if u.path in ("/export", "/lns/export", "/import", "/lns/import") and self.usb:
            return 403, {"err": "not allowed over USB"}
        if u.path == "/lns/api":
            if len(u.query) > 899:
                return 200, self.state(None)
            if q.get("action") == "history":
                return self.history(q)
            return 200, self.lns(q)
        return 404, {"err": "not found"}

    # ---- /lns/api ------------------------------------------------------
    def state(self, verdicts, pn=20):
        d = {"mode": self.mode, "now": 1796594479, "max": 128, "usb": self.usb_stream,
             "relay": self.relay, "adr": self.adr, "pkmax": 200, "plan": "eu868",
             "subband": 0}
        if self.matter:
            d["matter"] = dict(self.matter)
        verdicts = dict(verdicts or {})
        if not self.v37:
            for k in ("delrc", "clsrc", "decrc", "csetrc", "crmrc"):
                verdicts.pop(k, None)
            if isinstance(verdicts.get("test"), dict):
                verdicts["test"].pop("errc", None)
        d.update(verdicts)
        d.update(devices=[dict(x) for x in self.devices],
                 hooks=[self._hook_out(i, h) for i, h in enumerate(self.hooks)],
                 builtins=list(BUILTINS), bvendors=["Standard", "Milesight", "Dragino",
                                                    "Dragino"],
                 codecs=[dict(c) for c in self.codecs], packets=self.packets[:pn])
        return d

    def _hook_out(self, i, h):
        out = dict(h, idx=i)
        if self.v37 and h["type"] != "webhook":       # connected to its broker now
            out["conn"] = "fail" not in h["url"] and not h.get("down")
        return out

    @staticmethod
    def _groups(text):
        """3.7.0 parsing of hgroups: "AC", "A C", "A,C", "1,3" -> "A,C"; None
        when there is no valid group."""
        out = []
        for tok in text.replace(",", " ").split():
            if tok.isdigit() and 1 <= int(tok) <= 26:
                found = [chr(64 + int(tok))]
            elif tok.isalpha():
                found = list(tok.upper())
            else:
                found = []
            out += [g for g in found if g not in out]
        return ",".join(out) if out else None

    def _dev(self, key):
        for x in self.devices:
            if x["id"] == key or x["name"] == key:
                return x
        return None

    def _known(self, name):
        return name.lower() in [b.lower() for b in BUILTINS] + \
            [c["model"].lower() for c in self.codecs]

    def lns(self, q):
        a = q.get("action", "")
        v = {}
        if a in ("add_otaa", "add_abp"):
            dev_id = q.get("deveui") if a == "add_otaa" else q.get("devaddr")
            keys_ok = len(q.get("appkey", q.get("appskey", ""))) == 32
            if not dev_id or not keys_ok:
                v["addrc"] = -1
            else:
                old = self._dev(dev_id)
                if old:
                    self.devices.remove(old)
                self.devices.append({"type": a[4:], "id": dev_id, "name": q.get("name", ""),
                                     "group": ord(q.get("group", "A")[0]) - 64,
                                     "decoder": q.get("decoder", ""),
                                     "cls": q.get("devclass", "a").upper(),
                                     "status": "never", "fcnt": 0, "rx": 0, "last": 0,
                                     "pending": False, "hist": 0, "histn": 0})
                v["addrc"] = 0 if old else 1
        elif a == "del":
            found = self._dev(q.get("id")) is not None and len(q.get("id", "")) in (8, 16)
            self.devices = [x for x in self.devices if x["id"] != q.get("id")]
            v["delrc"] = 1 if found else (0 if len(q.get("id", "")) in (8, 16) else -1)
        elif a == "clear":
            self.devices = []
        elif a == "set_decoder":
            dev = self._dev(q.get("id"))
            dc = q.get("decoder", "")
            if dev and (not dc or self._known(dc)):
                dev["decoder"] = dc
            v["decrc"] = 0 if dev is None else (1 if not dc or self._known(dc) else -2)
        elif a == "set_class":
            dev = self._dev(q.get("id"))
            if dev:
                dev["cls"] = "C" if q.get("v", "a")[:1] in "cC" else "A"
            v["clsrc"] = 1 if dev else 0
        elif a == "set_hist":
            dev = self._dev(q.get("id"))
            v["histrc"] = 0 if dev is None else (-2 if q.get("v") == "1000" else 1)
            if dev and v["histrc"] == 1:
                dev["hist"] = int(q.get("v"))
        elif a == "downlink":
            dev = self._dev(q.get("id"))
            data = q.get("data", "")
            v["dlrc"] = -2 if dev is None or dev["status"] == "never" else \
                (-3 if len(data) > 102 else 0)
        elif a == "hook_add":
            if q.get("htype") not in ("webhook", "mqtt", "ha", "tbgw") or not q.get("hurl") \
                    or (q.get("htype") == "tbgw" and not q.get("huser")):
                v["hkrc"] = -2
            elif len(self.hooks) >= 5:
                v["hkrc"] = -1
            elif self.v37 and q.get("hgroups") and self._groups(q["hgroups"]) is None:
                v["hkrc"] = -2                  # 3.7.0: no valid group at all
            else:
                groups = ((self._groups(q.get("hgroups", "")) or "") if self.v37
                          else q.get("hgroups", ""))
                self.hooks.append({"type": q["htype"], "name": q.get("hname", ""),
                                   "groups": groups, "url": q["hurl"],
                                   "topic": q.get("htopic", ""),
                                   # the box returns the broker user, never a token
                                   "user": "" if q["htype"] == "tbgw" else q.get("huser", ""),
                                   "has_user": bool(q.get("huser")),
                                   "has_pass": bool(q.get("hpass")), "state": 0, "smsg": ""})
                v["hkrc"] = 1
        elif a == "hook_del":
            i = int(q.get("idx", -1))
            if 0 <= i < len(self.hooks):
                del self.hooks[i]
        elif a == "hook_test":
            i = int(q.get("idx", -1))
            if 0 <= i < len(self.hooks):
                h = self.hooks[i]
                ok = "fail" not in h["url"]
                h["state"], h["smsg"] = (1, "200") if ok else (2, "connect refused")
        elif a == "hook_clear":
            self.hooks = []
        elif a == "codec_set":
            spec, model = q.get("spec", ""), q.get("model", "")
            replaced = any(c["model"] == model for c in self.codecs)
            if self._known(model) and model.lower() in [b.lower() for b in BUILTINS]:
                v["csetrc"] = -2
            elif len(spec) >= 512:
                v["csetrc"] = -4
            elif not model or ":" not in spec:
                v["csetrc"] = -3
            elif len(self.codecs) >= 8 and not replaced:
                v["csetrc"] = -1
            else:
                self.codecs = [c for c in self.codecs if c["model"] != model]
                self.codecs.append({"model": model, "spec": spec})
                v["csetrc"] = 0 if replaced else 1
        elif a == "codec_rm":
            found = any(c["model"] == q.get("model") for c in self.codecs)
            self.codecs = [c for c in self.codecs if c["model"] != q.get("model")]
            v["crmrc"] = 1 if found else 0
        elif a == "codec_test":
            if not q.get("data"):
                v["test"] = {"err": "payload hex invalide", "errc": "bad_payload"}
            elif q.get("model") and not self._known(q["model"]):
                v["test"] = {"err": "décodeur inconnu", "errc": "unknown_decoder"}
            else:
                v["test"] = {"fields": {"temp": {"v": 21.5, "u": "°C"}}}
        elif a == "mode":
            if q.get("v") in ("local", "forward") or not self.v37:
                self.mode = "local" if q.get("v") == "local" else "forward"
        elif a == "usb":
            self.usb_stream = q.get("v") == "on"
        elif a == "matter" and self.v37:
            if q.get("v") not in ("on", "off"):
                v["mtrc"] = -1
            elif self.matter is None:
                v["mtrc"] = -2                    # firmware without Matter bridge
            else:
                on = q["v"] == "on"
                v["mtrc"] = 0 if self.matter.get("enabled") is on else 1
                self.matter["enabled"] = on
                self.matter["restart"] = on != bool(self.matter.get("up"))
        elif a == "relay":
            self.relay = q.get("v") in ("on", "1")
        elif a == "adr_engine":
            self.adr = q.get("v") == "on"
        return self.state(v, int(q.get("pn", 20)))

    def history(self, q):
        dev = self._dev(q.get("id"))
        if dev is None:
            return 404, {"err": "device inconnu"}
        stored = 50 if dev["hist"] else 0
        n = int(q["n"]) if q.get("n") else stored
        entry = {"ts": "2026-12-06T10:15:00Z", "type": "up", "fcnt": 2, "fport": 2,
                 "rssi": -80, "snr": 9.5, "sf": 7, "len": 4, "hex": "00D73C00",
                 "dec": "temp=21.5°C"}
        return 200, {"name": dev["name"], "addr": "01A30001", "total": stored,
                     "depth": dev["hist"],
                     "entries": [dict(entry, fcnt=stored - i) for i in range(min(n, stored))]}


class FakeTransport:
    """In-process transport to a FakeLns; records every request."""

    def __init__(self, box, kind="http", target="192.0.2.10"):
        self.box, self.kind, self.target = box, kind, target
        box.usb = kind == "usb"
        self.calls = []

    def request(self, method, path, query=None, body=None, timeout=None, **kw):
        from awaro.transport import build_target, encode_pairs
        target = build_target(path, query)
        body_text = body.decode() if isinstance(body, bytes) else \
            (encode_pairs(body) if body is not None else None)
        self.calls.append((method, target, body_text))
        return self.box.handle(method, target, body_text)

    def reset(self):
        pass

    def close(self):
        pass


PROMPT = "\x1b[0;32mawaro> \x1b[0m"

# Route table of usb_api_policy.h: path -> (methods, allowed over USB).
ROUTES = {"/status": ("GET", True), "/lns/api": ("GET", True), "/config.json": ("GET", True),
          "/fw": ("GET", True), "/wifi_scan": ("GET", True), "/led": ("GET", True),
          "/resp": ("POST", True), "/reboot": ("POST", True), "/identify": ("POST", True),
          "/export": ("GET", False), "/import": ("POST", False),
          "/lns/export": ("GET", False), "/lns/import": ("POST", False),
          "/auth_set": ("POST", False), "/wifi_test": ("GET POST", False),
          "/ns_test": ("GET", False), "/": ("GET", False), "/lns": ("GET", False)}


def usb_policy(argv, line_len):
    """(id, status, error body) of usb_api_parse(); status 0 = forward."""
    rid = argv[1] if len(argv) >= 2 and re.fullmatch(r"[A-Za-z0-9]{1,8}", argv[1]) else "-"
    if line_len > 1023:
        return rid, 414, {"err": "line too long", "max": 1023}
    if len(argv) < 4:
        return rid, 400, {"err": "usage: api <id> <GET|POST> <path>[?query] [body]"}
    if rid == "-":
        return rid, 400, {"err": "bad id"}
    if len(argv) > 5:
        return rid, 400, {"err": "too many fields (spaces must be encoded)"}
    method, path = argv[2], argv[3]
    if method not in ("GET", "POST"):
        return rid, 400, {"err": "bad method"}
    if not path.startswith("/") or any(ord(c) <= 0x20 or ord(c) >= 0x7F or c == "#"
                                       for c in path):
        return rid, 400, {"err": "bad path"}
    if len(argv) == 5 and method != "POST":
        return rid, 400, {"err": "body only with POST"}
    route, _, query = path.partition("?")
    if route not in ROUTES:
        return rid, 404, {"err": "unknown route"}
    methods, usb = ROUTES[route]
    if not usb:
        return rid, 403, {"err": "route not allowed over USB"}
    if method not in methods.split():
        return rid, 405, {"err": "method not allowed"}
    q = dict(parse_qsl(query, keep_blank_values=True))
    if route == "/lns/api" and q.get("action") == "history" and q.get("fmt") == "csv":
        return rid, 403, {"err": "fmt=csv is not line-safe, use fmt=json"}
    if route == "/lns/api" and q.get("action") == "matter_qr":
        return rid, 403, {"err": "matter_qr is not line-safe (SVG)"}
    if route == "/fw" and q.get("action") == "cfg" and "url" in q:
        return rid, 403, {"err": "url not allowed over USB"}
    return rid, 0, None


def console_split(line):
    """esp_console splits on spaces and interprets quotes and backslashes:
    a raw quote or backslash in a request corrupts it (here: they vanish)."""
    return [a.replace('"', "").replace("\\", "") for a in line.split(" ") if a]


class FakeSerial:
    """Serial console of a box (firmware 3.7.0, doc/USB_API.md): echoes what
    it receives, prints a coloured prompt (no newline, so the next line is
    glued to it), interleaves log and @LNS lines, and answers `api` lines with
    the route policy, the answer size limit and the one-line body; or, with
    api=False, rejects them like a firmware before 3.7.0."""

    def __init__(self, box, api=True, noisy=True, chunk=13, busy=0, silent=False,
                 answer_max=512 * 1024):
        self.box, self.api, self.noisy, self.chunk = box, api, noisy, chunk
        self.busy, self.silent, self.answer_max = busy, silent, answer_max
        box.usb = True
        self.out = bytearray()
        self.inbuf = b""
        self.lines = []        # request lines received
        self.closed = False

    # pyserial-like surface
    def write(self, data):
        self.inbuf += data
        while b"\r" in self.inbuf:
            raw, self.inbuf = self.inbuf.split(b"\r", 1)
            self._command(raw.decode().strip("\n"))
        return len(data)

    def read(self, n=1):
        if not self.out:
            time.sleep(0.001)
            return b""
        size = min(n, self.chunk)
        data = bytes(self.out[:size])
        del self.out[:size]
        return data

    def flush(self):
        pass

    def close(self):
        self.closed = True

    def _emit(self, text):
        self.out += text.encode("utf-8")

    def _answer(self, rid, status, obj):
        text = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False)
        text = text.replace("\r", " ").replace("\n", " ")       # one line
        self._emit("@API %s %d %s\n" % (rid, status, text))      # empty body: trailing space

    def _command(self, line):
        if self.silent:
            return
        self.lines.append(line)
        if self.noisy:
            self._emit(line + "\r\n")                       # echo
        if not line.strip():
            self._emit(PROMPT)
            return
        argv = console_split(line)
        if argv[0] == "api" and self.api:
            rid, status, err = usb_policy(argv, len(line))
            if status:
                self._answer(rid, status, err)
            elif self.busy:
                self.busy -= 1
                self._answer(rid, 429, {"err": "busy"})
            else:
                if self.noisy:
                    self._emit("\x1b[0;32mI (1234) lns: rx up\x1b[0m\r\n")
                    self._emit('@LNS {"type":"up","deveui":"0000000000000000",'
                               '"addr":"01A30001"}\r\n')
                status, obj = self.box.handle(argv[2], argv[3],
                                              argv[4] if len(argv) > 4 else None)
                text = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False)
                if len(text.encode("utf-8")) > self.answer_max:   # the route ran anyway
                    self._answer(rid, 503, {"err": "answer too large", "max": self.answer_max})
                else:
                    self._answer(rid, status, obj)
        elif line == "info json":
            self._emit('{"name":"GW_020000A1B2C3","mac":"02:00:00:A1:B2:C3",'
                       '"host":"awaro-A1B2C3","mode":"sta","ssid":"HomeNet","rssi":-50,'
                       '"ip":"192.0.2.10","eui":"A1B2C3FFFE0D0E0F","fw":"%s",'
                       '"hw":"awaro_ltm","uptime":12,"reset":"SW","reset_detail":""}\n'
                       % self.box.fw)
        else:
            self._emit("Unrecognized command\n")
        self._emit(PROMPT)


class SocketBox:
    """TCP server speaking the console of a FakeSerial: reachable from pyserial
    as socket://127.0.0.1:<port>, to test the real serial_for_url path."""

    def __init__(self, console):
        self.console = console
        self.srv = socket.socket()
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(1)
        self.port = self.srv.getsockname()[1]
        self.stop = False
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        self.srv.settimeout(0.2)
        while not self.stop:
            try:
                conn, _ = self.srv.accept()
            except socket.timeout:
                continue
            conn.settimeout(0.01)
            with conn:
                while not self.stop:
                    try:
                        data = conn.recv(4096)
                        if not data:
                            break
                        self.console.write(data)
                    except socket.timeout:
                        pass
                    except OSError:
                        break
                    if self.console.out:
                        try:
                            conn.sendall(bytes(self.console.out))
                        except OSError:
                            break
                        self.console.out.clear()

    def close(self):
        self.stop = True
        self.thread.join(timeout=2)
        self.srv.close()
