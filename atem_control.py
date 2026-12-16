#!/usr/bin/env python3
"""ATEM Control Nube: controla mezcladores ATEM desde el navegador.

Solo usa la biblioteca estándar de Python 3.8+ (nada que instalar).
Arranque normal en el Mac de la oficina (una sola línea en Terminal):
    curl -fsSL https://raw.githubusercontent.com/jmbonilla82/atem-control-nube/main/atem_control.py | python3 -
Luego se abre http://localhost:3000 en el navegador.
"""
import json, os, queue, socket, struct, subprocess, sys, threading, time, webbrowser
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

REPO_RAW = "https://raw.githubusercontent.com/jmbonilla82/atem-control-nube/main"
HOME = os.path.join(os.path.expanduser("~"), "ATEM-Control")
CONFIG_FILE = os.path.join(HOME, "atem.config.json")
SELF_FILE = os.path.join(HOME, "atem_control.py")
HTML_FILE = os.path.join(HOME, "index.html")
DEFAULT_CONFIG = {"port": 3000, "host": "127.0.0.1", "pin": "",
                  "devices": [{"id": "a", "name": "ATEM oficina", "ip": "192.168.121.69"}]}


def log(text):
    print(time.strftime("%H:%M:%S"), text, flush=True)
    hub.push({"type": "log", "text": text})


def download(url, dest):
    """Descarga con curl (viene en macOS); si falla, con urllib."""
    tmp = dest + ".tmp"
    try:
        subprocess.run(["curl", "-fsSL", "--max-time", "30", "-o", tmp, url], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        import urllib.request
        with urllib.request.urlopen(url, timeout=30) as r, open(tmp, "wb") as f:
            f.write(r.read())
    if os.path.getsize(tmp) < 100:
        raise IOError("descarga vacía")
    os.replace(tmp, dest)


# ======================================================================
#  Protocolo ATEM (UDP 9910)
# ======================================================================
ACK_REQUEST, NEW_SESSION, RETRANSMIT_REQ, ACK_REPLY = 1, 2, 8, 16
MAX_ID = 1 << 15
HELLO = bytes([0x10, 0x14, 0x53, 0xAB, 0, 0, 0, 0, 0, 0x3A, 0, 0, 1, 0, 0, 0, 0, 0, 0, 0])
STREAMING_ON, RECORDING_ON = 4, 1


def cstr(b):
    return b.split(b"\0", 1)[0].decode("utf-8", "replace")


class Atem:
    def __init__(self, cfg):
        self.cfg = cfg
        self.connected = False
        self.lock = threading.Lock()
        self.alive = True
        self.reset_state()
        threading.Thread(target=self.run, daemon=True).start()

    # ---------- estado ----------
    def reset_state(self):
        self.st = {"model": "", "mes": {}, "inputs": {}, "macros": {}, "dsks": {},
                   "me_count": 1, "dsk_count": 0, "streaming": False, "recording": False}

    def me(self, i):
        return self.st["mes"].setdefault(i, {"pg": 0, "pv": 0, "style": 0, "inTr": False,
                                             "pos": 0, "ftb": False})

    def snapshot(self):
        if not self.connected:
            return None
        with self.lock:
            s = self.st
            return {
                "model": s["model"],
                "mes": [self.me(i) for i in range(max(1, s["me_count"]))],
                "inputs": sorted(s["inputs"].values(), key=lambda x: x["id"]),
                "macros": [{"i": i, "name": n} for i, n in sorted(s["macros"].items())],
                "dsks": [s["dsks"].get(i, False) for i in range(s["dsk_count"])],
                "streaming": s["streaming"], "recording": s["recording"],
            }

    def handle(self, name, d):
        s, me = self.st, self.me
        if name == "_pin":
            s["model"] = cstr(d[0:40])
        elif name == "_top":
            s["me_count"], s["dsk_count"] = d[0], d[2]
        elif name == "InPr":
            iid = struct.unpack_from(">H", d, 0)[0]
            s["inputs"][iid] = {"id": iid, "long": cstr(d[2:22]), "short": cstr(d[22:26]),
                                "me": d[35] if len(d) > 35 else 1}
        elif name == "PrgI":
            me(d[0])["pg"] = struct.unpack_from(">H", d, 2)[0]
        elif name == "PrvI":
            me(d[0])["pv"] = struct.unpack_from(">H", d, 2)[0]
        elif name == "TrSS":
            me(d[0])["style"] = d[1]
        elif name == "TrPs":
            m = me(d[0]); m["inTr"] = d[1] == 1; m["pos"] = struct.unpack_from(">H", d, 4)[0]
        elif name == "FtbS":
            me(d[0])["ftb"] = d[1] == 1
        elif name == "DskS":
            s["dsks"][d[0]] = d[1] == 1
        elif name == "MPrp":
            idx, used = struct.unpack_from(">H", d, 0)[0], d[2] != 0
            nlen = struct.unpack_from(">H", d, 4)[0]
            if used:
                s["macros"][idx] = cstr(d[8:8 + nlen]) or "Macro %d" % (idx + 1)
            else:
                s["macros"].pop(idx, None)
        elif name == "StRS":
            s["streaming"] = bool(struct.unpack_from(">H", d, 0)[0] & STREAMING_ON)
        elif name == "RTMS":
            s["recording"] = bool(struct.unpack_from(">H", d, 0)[0] & RECORDING_ON)
        elif name == "InCm":
            if not self.connected:
                self.connected = True
                log("Conectado a %s (%s)" % (self.cfg["name"], s["model"] or self.cfg["ip"]))
                hub.devices_changed()
        else:
            return
        hub.state_changed(self.cfg["id"])

    def parse(self, payload):
        with self.lock:
            while len(payload) >= 8:
                ln = struct.unpack_from(">H", payload, 0)[0]
                if ln < 8 or ln > len(payload):
                    break
                try:
                    self.handle(payload[4:8].decode("ascii", "replace"), payload[8:ln])
                except Exception:
                    pass
                payload = payload[ln:]

    # ---------- red ----------
    def send_raw(self, data):
        try:
            self.sock.sendto(data, (self.cfg["ip"], 9910))
        except OSError:
            pass

    def send_ack(self, pid):
        self.send_raw(struct.pack(">HHH6x", (ACK_REPLY << 11) | 12, self.session, pid))

    def command(self, name, data):
        if not self.connected:
            raise RuntimeError("el equipo no está conectado")
        body = struct.pack(">HH4s", 8 + len(data), 0, name.encode()) + data
        with self.tx_lock:
            pid = self.next_id
            self.next_id = (self.next_id + 1) % MAX_ID
            pkt = struct.pack(">HH6xH", (ACK_REQUEST << 11) | (12 + len(body)), self.session, pid) + body
            self.inflight.append([pid, pkt, time.time(), 0])
        self.send_raw(pkt)

    @staticmethod
    def covered(ack, pid):
        tol = MAX_ID // 2
        before = pid < ack and pid + tol > ack
        after = ack < pid < ack + tol
        wrap = pid > ack + tol
        return pid == ack or ((before or wrap) and not after)

    def run(self):
        self.tx_lock = threading.Lock()
        while self.alive:
            was = self.connected
            self.connected = False
            if was:
                log("Desconectado de %s" % self.cfg["name"])
                hub.devices_changed()
            with self.lock:
                self.reset_state()
            self.session, self.next_id, self.last_rx, self.inflight = 0, 1, 0, []
            established = False
            self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self.sock.settimeout(0.02)
            self.send_raw(HELLO)
            last_heard = start = time.time()
            ooo = {}
            while self.alive:
                now = time.time()
                if now - last_heard > 5 or (not established and now - start > 3):
                    break  # sin respuesta: reconectar
                # reenvío de paquetes sin confirmar
                with self.tx_lock:
                    for p in self.inflight:
                        if now - p[2] > 0.06:
                            p[2], p[3] = now, p[3] + 1
                            self.send_raw(p[1])
                    if any(p[3] > 10 for p in self.inflight):
                        break
                try:
                    pkt, addr = self.sock.recvfrom(2048)
                except socket.timeout:
                    continue
                except OSError:
                    time.sleep(0.5); break
                if addr[0] != self.cfg["ip"] and not self.cfg["ip"].endswith(addr[0]):
                    continue
                if len(pkt) < 12 or (struct.unpack_from(">H", pkt, 0)[0] & 0x7FF) != len(pkt):
                    continue
                last_heard = now
                flags = pkt[0] >> 3
                self.session = struct.unpack_from(">H", pkt, 2)[0]
                rid = struct.unpack_from(">H", pkt, 10)[0]
                if flags & NEW_SESSION:
                    established, self.last_rx = True, rid
                    self.send_ack(rid)
                    continue
                if not established:
                    continue
                if flags & RETRANSMIT_REQ:
                    frm = struct.unpack_from(">H", pkt, 6)[0] % MAX_ID
                    with self.tx_lock:
                        for p in self.inflight:
                            if p[0] == frm or not self.covered(frm, p[0]):
                                self.send_raw(p[1])
                if flags & ACK_REQUEST:
                    dist = (rid - self.last_rx + MAX_ID) % MAX_ID
                    if dist == 1:
                        self.last_rx = rid
                        if len(pkt) > 12:
                            self.parse(pkt[12:])
                        nxt = (rid + 1) % MAX_ID
                        while nxt in ooo:
                            self.last_rx = nxt
                            self.parse(ooo.pop(nxt))
                            nxt = (nxt + 1) % MAX_ID
                        self.send_ack(self.last_rx)
                    elif 1 < dist <= 256:
                        ooo.setdefault(rid, pkt[12:])
                    else:
                        self.send_ack(self.last_rx)
                if flags & ACK_REPLY:
                    ack = struct.unpack_from(">H", pkt, 4)[0]
                    with self.tx_lock:
                        self.inflight = [p for p in self.inflight if not self.covered(ack, p[0])]
            try:
                self.sock.close()
            except OSError:
                pass
            if self.alive:
                time.sleep(1)

    def stop(self):
        self.alive = False


# ======================================================================
#  Comandos desde el navegador
# ======================================================================
def u8(*v):
    return bytes(v) + bytes(4 - len(v))


def run_command(dev, m):
    me, v = int(m.get("me") or 0), m.get("value")
    c = m["cmd"]
    if c == "pg":       dev.command("CPgI", struct.pack(">BxH", me, int(v)))
    elif c == "pv":     dev.command("CPvI", struct.pack(">BxH", me, int(v)))
    elif c == "cut":    dev.command("DCut", u8(me))
    elif c == "auto":   dev.command("DAut", u8(me))
    elif c == "style":  dev.command("CTTp", u8(1, me, int(v), 0))
    elif c == "tbar":   dev.command("CTPs", struct.pack(">BxH", me, max(0, min(10000, round(float(v) * 10000)))))
    elif c == "ftb":    dev.command("FtbA", u8(me))
    elif c == "dsk":    dev.command("CDsL", u8(int(v or 0), 1 if m.get("on") else 0))
    elif c == "macro":  dev.command("MAct", struct.pack(">HBx", int(v), 0))
    elif c == "stream": dev.command("StrR", u8(1 if v else 0))
    elif c == "record": dev.command("RcTM", u8(1 if v else 0))
    else: return
    print(time.strftime("%H:%M:%S"), dev.cfg["name"], c, "" if v is None else v, flush=True)


# ======================================================================
#  Servidor web (página + eventos en vivo)
# ======================================================================
class Hub:
    def __init__(self):
        self.clients, self.dirty, self.lock = [], set(), threading.Lock()
        threading.Thread(target=self.flusher, daemon=True).start()

    def push(self, msg, only=None):
        data = json.dumps(msg)
        with self.lock:
            for q in ([only] if only else self.clients):
                q.put(data)

    def device_list(self):
        return [{"id": d.cfg["id"], "name": d.cfg["name"], "ip": d.cfg["ip"], "connected": d.connected}
                for d in devices.values()]

    def devices_changed(self):
        self.push({"type": "devices", "list": self.device_list()})

    def state_changed(self, did):
        self.dirty.add(did)

    def flusher(self):
        while True:
            time.sleep(0.04)
            while self.dirty:
                did = self.dirty.pop()
                d = devices.get(did)
                if d:
                    self.push({"type": "state", "id": did, "state": d.snapshot()})


hub = Hub()
devices = {}
config = {}
VERSION = "dev"


def save_config():
    with open(CONFIG_FILE, "w") as f:
        json.dump(config, f, indent=2, ensure_ascii=False)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def authed(self, q):
        return not config.get("pin") or q.get("pin", [""])[0] == config["pin"]

    def reply(self, code, body=b"", ctype="text/plain; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path in ("/", "/index.html"):
            try:
                with open(HTML_FILE, "rb") as f:
                    return self.reply(200, f.read(), "text/html; charset=utf-8")
            except OSError:
                return self.reply(500, "Falta index.html".encode())
        if u.path == "/events":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            mq = queue.Queue()

            def out(msg):
                self.wfile.write(("data: %s\n\n" % msg).encode())
                self.wfile.flush()
            try:
                if not self.authed(q):
                    return out(json.dumps({"type": "auth", "ok": False}))
                out(json.dumps({"type": "auth", "ok": True}))
                out(json.dumps({"type": "hello", "version": VERSION, "updatable": True}))
                out(json.dumps({"type": "devices", "list": hub.device_list()}))
                for did, d in list(devices.items()):
                    out(json.dumps({"type": "state", "id": did, "state": d.snapshot()}))
                with hub.lock:
                    hub.clients.append(mq)
                while True:
                    try:
                        out(mq.get(timeout=15))
                    except queue.Empty:
                        self.wfile.write(b": ping\n\n"); self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                with hub.lock:
                    if mq in hub.clients:
                        hub.clients.remove(mq)
            return
        self.reply(404, "No encontrado".encode())

    def do_POST(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path != "/cmd" or not self.authed(q):
            return self.reply(403)
        try:
            m = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        except ValueError:
            return self.reply(400)
        self.reply(204)
        try:
            handle_cmd(m)
        except Exception as e:
            log("Error en %s: %s" % (m.get("cmd"), e))


def handle_cmd(m):
    c = m.get("cmd")
    if c == "update":
        log("Buscando actualización y reiniciando…")
        threading.Thread(target=self_update, daemon=True).start()
    elif c == "addDevice":
        ip = str(m.get("ip", "")).strip()
        if not ip or any(ch not in "0123456789." for ch in ip):
            return log("IP no válida")
        cfg = {"id": "d%d" % int(time.time() * 1000), "name": str(m.get("name") or ip).strip(), "ip": ip}
        config["devices"].append(cfg); save_config()
        devices[cfg["id"]] = Atem(cfg); hub.devices_changed()
    elif c == "removeDevice":
        d = devices.pop(m.get("dev"), None)
        if d:
            d.stop()
            config["devices"] = [x for x in config["devices"] if x["id"] != d.cfg["id"]]
            save_config(); hub.devices_changed()
    else:
        d = devices.get(m.get("dev"))
        if not d:
            return log("Elige un equipo")
        run_command(d, m)


# ======================================================================
#  Actualización y arranque
# ======================================================================
def fetch_latest():
    """Baja la última versión del programa y de la página. Devuelve True si hubo cambios."""
    old = open(SELF_FILE, "rb").read() if os.path.exists(SELF_FILE) else b""
    oldh = open(HTML_FILE, "rb").read() if os.path.exists(HTML_FILE) else b""
    download(REPO_RAW + "/atem_control.py?t=%d" % time.time(), SELF_FILE)
    download(REPO_RAW + "/public/index.html?t=%d" % time.time(), HTML_FILE)
    return open(SELF_FILE, "rb").read() != old or open(HTML_FILE, "rb").read() != oldh


def self_update():
    time.sleep(0.3)
    try:
        changed = fetch_latest()
        log("Versión nueva descargada, reiniciando…" if changed else "Ya tienes la última versión, reiniciando…")
    except Exception as e:
        log("No se pudo actualizar: %s" % e)
        return
    time.sleep(0.5)
    os.execv(sys.executable, [sys.executable, SELF_FILE, "--no-update", "--no-browser"])


def main():
    global config, VERSION
    os.makedirs(HOME, exist_ok=True)
    args = sys.argv[1:]
    if "--no-update" not in args and "--local" not in args:
        print("Buscando la última versión…", flush=True)
        try:
            fetch_latest()
        except Exception as e:
            print("No se pudo descargar (%s). Sigo con la copia guardada." % e, flush=True)
    if "--local" in args:  # desarrollo: usa los archivos junto al script
        here = os.path.dirname(os.path.abspath(__file__))
        globals()["HTML_FILE"] = os.path.join(here, "public", "index.html")
    if not os.path.exists(HTML_FILE):
        sys.exit("No hay copia de la página. Revisa la conexión a internet y vuelve a intentarlo.")
    try:
        import hashlib
        src = SELF_FILE if os.path.exists(SELF_FILE) and "--local" not in args else os.path.abspath(__file__)
        VERSION = hashlib.sha1(open(src, "rb").read() + open(HTML_FILE, "rb").read()).hexdigest()[:7]
    except Exception:
        pass
    if os.path.exists(CONFIG_FILE):
        with open(CONFIG_FILE) as f:
            config = json.load(f)
    else:
        config = json.loads(json.dumps(DEFAULT_CONFIG)); save_config()
    config.setdefault("devices", [])
    for cfg in config["devices"]:
        devices[cfg["id"]] = Atem(cfg)

    port, host = int(config.get("port", 3000)), config.get("host", "127.0.0.1")
    srv = ThreadingHTTPServer((host, port), Handler)
    srv.daemon_threads = True
    url = "http://localhost:%d" % port
    print("\nATEM Control Nube listo (versión %s)." % VERSION)
    print("  Abre en el navegador: %s" % url)
    print("  Configuración: %s" % CONFIG_FILE)
    print("  No cierres esta ventana mientras uses el panel. Para salir: Ctrl + C\n", flush=True)
    if "--no-browser" not in args:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nCerrado.")


if __name__ == "__main__":
    main()
