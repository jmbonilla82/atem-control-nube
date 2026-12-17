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
SCHED_FILE = os.path.join(HOME, "programados.json")
FONDOS_DIR = os.path.join(HOME, "fondos")
RESP_DIR = os.path.join(HOME, "respaldos")
MINI_DIR = os.path.join(HOME, "miniaturas")
CATALOG_FILE = os.path.join(HOME, "catalogo.json")   # se queda solo en este equipo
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
XFER_CMDS = {"LKOB", "LKST", "FTCD", "FTDa", "FTDC", "FTDE"}
RLE_HEADER = b"\xfe" * 8
VIDEO_MODES = {0: (640, 480), 1: (720, 576), 2: (640, 480), 3: (720, 576), 4: (1280, 720), 5: (1280, 720),
               26: (1920, 1080), 27: (1920, 1080)}
VIDEO_MODES.update({m: (1920, 1080) for m in range(6, 14)})
VIDEO_MODES.update({m: (3840, 2160) for m in range(14, 20)})
VIDEO_MODES.update({m: (7680, 4320) for m in range(20, 26)})


def rle_encode(data):
    """Compresión RLE del ATEM: bloques de 8 bytes repetidos."""
    out, n, i = bytearray(), len(data), 0
    while i < n:
        blk = data[i:i + 8]
        j = i + 8
        while j < n and data[j:j + 8] == blk:
            j += 8
        count = (j - i) // 8
        if count > 2:
            out += RLE_HEADER + struct.pack(">Q", count) + blk
        else:
            out += data[i:j]
        i = j
    return bytes(out)


def rle_decode(data, size):
    out, i, n = bytearray(), 0, len(data)
    while i + 8 <= n:
        blk = data[i:i + 8]
        if blk == RLE_HEADER:
            count = struct.unpack_from(">Q", data, i + 8)[0]
            out += data[i + 16:i + 24] * count
            i += 24
        else:
            out += blk
            i += 8
    if len(out) != size:
        raise ValueError("tamaño inesperado (%d, se esperaba %d)" % (len(out), size))
    return bytes(out)


def cstr(b):
    return b.split(b"\0", 1)[0].decode("utf-8", "replace")


# ---------- catálogo de mesas desde el Excel (solo biblioteca estándar) ----------
import re, zipfile, io
import xml.etree.ElementTree as ET

_NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
       "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
       "pr": "http://schemas.openxmlformats.org/package/2006/relationships"}
_IP = re.compile(r"^\s*192\.168\.\d{1,3}\.\d{1,3}\s*$")
_CODE = re.compile(r"(\d+\.\d+(?:\.\d+)?)")
_NO_ATEM = re.compile(r"ULTIMATTE|CONTROL REMOTO|HYPERDECK|TERANEX|^DM$|ENCODER|PANEL|GATEWAY|SUBNET|GPI|TALLY|RELU|VIDEO ?HUB", re.I)
_GAMESHOW = re.compile(r"ROULETTE|ROU\b|TOP ?CARD|\bTC\b|BJ ?ONE|BLACK ?JACK ONE", re.I)


def _col(ref):
    n = 0
    for ch in ref:
        if ch.isalpha():
            n = n * 26 + ord(ch.upper()) - 64
        else:
            break
    return n


def _is_green(fill):
    if not fill:
        return False
    if fill[0] == "t":
        return fill.split("|")[0] == "t9"            # acento 6 del tema (verde)
    try:
        r, g, b = int(fill[-6:-4], 16), int(fill[-4:-2], 16), int(fill[-2:], 16)
        return g > r + 30 and g > b + 30
    except ValueError:
        return False


def read_xlsx(data):
    """Devuelve [(nombre_hoja, {(fila, col): (valor, relleno)})]."""
    z = zipfile.ZipFile(io.BytesIO(data))
    shared = []
    if "xl/sharedStrings.xml" in z.namelist():
        for si in ET.fromstring(z.read("xl/sharedStrings.xml")).findall("m:si", _NS):
            shared.append("".join(t.text or "" for t in si.iter("{%s}t" % _NS["m"])))
    fills, xfs = [], []
    st = ET.fromstring(z.read("xl/styles.xml"))
    for f in st.find("m:fills", _NS):
        pf = f.find("m:patternFill", _NS)
        fg = pf.find("m:fgColor", _NS) if pf is not None else None
        if pf is None or pf.get("patternType") != "solid" or fg is None:
            fills.append("")
        elif fg.get("theme") is not None:
            fills.append("t%s|%s" % (fg.get("theme"), fg.get("tint", "0")))
        else:
            fills.append(fg.get("rgb", ""))
    for xf in st.find("m:cellXfs", _NS):
        xfs.append(fills[int(xf.get("fillId", 0))] if xf.get("fillId") else "")
    wb = ET.fromstring(z.read("xl/workbook.xml"))
    rels = {r.get("Id"): r.get("Target") for r in ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))}
    out = []
    for sh in wb.find("m:sheets", _NS):
        tgt = rels[sh.get("{%s}id" % _NS["r"])].lstrip("/")
        path = tgt if tgt.startswith("xl/") else "xl/" + tgt
        cells = {}
        for c in ET.fromstring(z.read(path)).iter("{%s}c" % _NS["m"]):
            ref = c.get("r")
            row = int("".join(ch for ch in ref if ch.isdigit()))
            v = c.find("m:v", _NS)
            t = c.get("t")
            if t == "s" and v is not None:
                val = shared[int(v.text)]
            elif t == "inlineStr":
                val = "".join(x.text or "" for x in c.iter("{%s}t" % _NS["m"]))
            else:
                val = v.text if v is not None else None
            fill = xfs[int(c.get("s"))] if c.get("s") else ""
            if val is not None or fill:
                cells[(row, _col(ref))] = (val, fill)
        out.append((sh.get("name").strip(), cells))
    return out


def parse_catalog(data):
    mesas = []
    for sheet, cells in read_xlsx(data):
        maxr = max([r for r, _ in cells] or [0])
        heads = []
        for (r, c), (v, _) in cells.items():
            if r <= 3 and isinstance(v, str) and not _IP.match(v):
                m = _CODE.search(v)
                if m and not re.search(r"ATEM|CL\d|ULTIMATTE", v, re.I):
                    heads.append((c, m.group(1), v.strip()))
        heads.sort()
        enc_cols = {c for (r, c), (v, _) in cells.items() if r <= 4 and isinstance(v, str) and "ENCODER" in v.upper()}
        seen = {}
        for r in range(3, maxr + 1):
            row = sorted((c, v, f) for (rr, c), (v, f) in cells.items() if rr == r)
            for c, v, f in row:
                if not (isinstance(v, str) and _IP.match(v)) or c in enc_cols or v.strip().startswith("192.168.116."):
                    continue
                blk = [h for h in heads if h[0] <= c + 1] or heads[:1]
                if not blk:
                    continue
                bcol, code, title = blk[-1]
                if len(heads) == 1:
                    bcol = 1
                nxt = [h[0] for h in heads if h[0] > blk[-1][0]]
                end = min(nxt) if nxt else 999
                right = [(cc, vv, ff) for cc, vv, ff in row if c < cc < min(end, c + 4) and vv is not None]
                texts = [str(vv).strip() for cc, vv, ff in right
                         if isinstance(vv, str) and not _IP.match(vv) and not re.match(r"^\d+(\.\d+)*$", vv.strip())
                         and not re.match(r"^ENC", vv.strip(), re.I)]
                left = [str(vv).strip() for cc, vv, ff in row if bcol <= cc < c and isinstance(vv, str)
                        and vv.strip().upper() not in ("OK", "N/A")]
                parts = [p for p in left + texts[:2] if p]
                lab = " / ".join(parts)
                if not lab or _NO_ATEM.search(lab):
                    continue
                key = (code, title)
                seen[key] = seen.get(key, 0) + 1
                mcl = re.search(r"CL\s*(\d+)", lab, re.I)
                cl = int(mcl.group(1)) if mcl else seen[key]
                cliente = [p for p in parts if not re.match(r"^ATEM\b", p, re.I)]
                cliente = re.sub(r"^CL\s*\d+\s*[-–]?\s*", "", cliente[0], flags=re.I).strip() if cliente else ""
                if cliente.upper().startswith("ATEM"):
                    cliente = ""
                fill = f or (right[0][2] if right else "")
                seg = code.split(".")
                mesas.append({
                    "id": "c" + v.strip(), "ip": v.strip(),
                    "piso": seg[0], "estudio": ".".join(seg[:2]), "mesa": code,
                    "juego": re.sub(r"\s*\d+(\.\d+)*\s*$", "", title).strip(),
                    "cl": cl, "cliente": cliente, "verde": _is_green(fill),
                    "gameshow": bool(_GAMESHOW.search(title) or _GAMESHOW.search(sheet)),
                })
    uniq = {}
    for m in mesas:
        uniq.setdefault(m["ip"], m)
    return list(uniq.values())


# ---------- nombre del equipo (Bonjour / mDNS) ----------
MDNS_SERVICES = ("_blackmagic._tcp.local", "_switcher_ctrl._udp.local")


def _dns_name(buf, off, depth=0):
    labels = []
    while off < len(buf) and depth < 20:
        n = buf[off]
        if n == 0:
            return labels, off + 1
        if n & 0xC0 == 0xC0:
            ptr = struct.unpack_from(">H", buf, off)[0] & 0x3FFF
            rest, _ = _dns_name(buf, ptr, depth + 1)
            return labels + rest, off + 2
        labels.append(buf[off + 1:off + 1 + n].decode("utf-8", "replace"))
        off += 1 + n
    return labels, off


def parse_mdns(buf):
    """Devuelve el nombre del equipo encontrado en una respuesta mDNS, o ''."""
    try:
        qd, an, ns, ar = struct.unpack_from(">4H", buf, 4)
        off = 12
        for _ in range(qd):
            _, off = _dns_name(buf, off)
            off += 4
        found, txt = "", ""
        for _ in range(an + ns + ar):
            _, off = _dns_name(buf, off)
            typ, _, _, ln = struct.unpack_from(">HHIH", buf, off)
            off += 10
            if typ == 12 and not found:          # PTR -> "Nombre._blackmagic._tcp.local"
                labels, _ = _dns_name(buf, off)
                if labels:
                    found = labels[0]
            elif typ == 16:                      # TXT -> name=...
                i = off
                while i < off + ln:
                    l = buf[i]
                    kv = buf[i + 1:i + 1 + l].decode("utf-8", "replace")
                    if kv.lower().startswith("name=") and not txt:
                        txt = kv[5:]
                    i += 1 + l
            off += ln
        return (txt or found).strip()
    except Exception:
        return ""


def mdns_query(name):
    q = struct.pack(">6H", 0, 0, 1, 0, 0, 0)
    for part in name.split("."):
        b = part.encode()
        q += bytes([len(b)]) + b
    return q + b"\0" + struct.pack(">HH", 12, 0x8001)


def device_name(ip, timeout=2.5):
    """Pide el nombre configurado del ATEM por Bonjour (directo a su IP y por multicast)."""
    try:
        sk = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sk.settimeout(0.5)
        for svc in MDNS_SERVICES:
            q = mdns_query(svc)
            for dst in ((ip, 5353), ("224.0.0.251", 5353)):
                try:
                    sk.sendto(q, dst)
                except OSError:
                    pass
        end = time.time() + timeout
        while time.time() < end:
            try:
                data, addr = sk.recvfrom(4096)
            except socket.timeout:
                continue
            if addr[0] == ip:
                n = parse_mdns(data)
                if n:
                    return n
    except OSError:
        pass
    finally:
        try:
            sk.close()
        except Exception:
            pass
    return ""


# ---------- miniaturas (YUV del ATEM -> BMP 320x180) ----------
def macro_kind(name):
    n = name.upper()
    for k in ("top", "wide", "spin"):
        if re.search(r"\b%s\b" % k.upper(), n):
            return k
    return None


def yuv_pixels(yuv, w, h, tw=320, th=180):
    """Lee una imagen YUV 4:2:2 10 bits del ATEM a tamaño miniatura: filas de (r, g, b, alfa 0..1)."""
    if h >= 720:
        cr_r, cb_g, cr_g, cb_b = 1.5748, 0.1873, 0.4681, 1.8556
    else:
        cr_r, cb_g, cr_g, cb_b = 1.402, 0.344, 0.714, 1.772
    up = struct.unpack_from
    out = []
    for ty in range(th):
        sy = ty * h // th
        row = []
        for tx in range(tw):
            sx = tx * w // tw
            o = (sy * w + (sx & ~1)) * 4
            w1, w2 = up(">II", yuv, o)
            px = w2 if sx & 1 else w1
            yv = px & 0x3FF
            Y = (yv - 64) / 876.0
            cb = (((w1 >> 10) & 0x3FF) - 512) / 896.0
            cr = (((w2 >> 10) & 0x3FF) - 512) / 896.0
            al = min(1.0, max(0.0, (((px >> 20) & 0x3FF) - 64) / 876.0))
            row.append((Y + cr_r * cr, Y - cb_g * cb - cr_g * cr, Y + cb_b * cb, al))
        out.append(row)
    return out


def save_bmp(rows, name):
    th, tw = len(rows), len(rows[0])
    c = lambda v: min(255, max(0, int(v * 255 + .5)))
    data = []
    for row in reversed(rows):                 # BMP va de abajo hacia arriba
        b = bytearray()
        for r, g, bl, _a in row:
            b += bytes((c(bl), c(g), c(r)))
        data.append(bytes(b) + bytes((-len(b)) % 4))
    px = b"".join(data)
    hdr = b"BM" + struct.pack("<IHHI", 54 + len(px), 0, 0, 54) + struct.pack("<IiiHHIIiiII", 40, tw, th, 1, 24, 0, len(px), 2835, 2835, 0, 0)
    tmp = os.path.join(MINI_DIR, name + ".tmp")
    with open(tmp, "wb") as f:
        f.write(hdr + px)
    os.replace(tmp, os.path.join(MINI_DIR, name))
    return name


def yuv_thumb(yuv, w, h, name, tw=320, th=180):
    """Guarda una miniatura BMP de una imagen YUV del ATEM. Devuelve el nombre."""
    return save_bmp(yuv_pixels(yuv, w, h, tw, th), name)


def comp_thumb(fondo, mascara, w, h, name, tw=320, th=180):
    """Miniatura de un plano de ruleta: fondo con la máscara encima (cualquiera puede faltar)."""
    rows = yuv_pixels(fondo, w, h, tw, th) if fondo else [[(0, 0, 0, 1)] * tw for _ in range(th)]
    if mascara:
        mk = yuv_pixels(mascara, w, h, tw, th)
        rows = [[(r2 * a + r1 * (1 - a), g2 * a + g1 * (1 - a), b2 * a + b1 * (1 - a), 1)
                 for (r1, g1, b1, _), (r2, g2, b2, a) in zip(ra, rb)] for ra, rb in zip(rows, mk)]
    return save_bmp(rows, name)


PLANOS = [("wide", 0, 2), ("spin", 1, 3), ("top", None, 19)]   # plano, posición del fondo, de la máscara


def ruleta_thumbs(get, w, h, prefix):
    """Arma las 3 miniaturas WIDE / SPIN / TOP. get(posición) devuelve el YUV o None (vacía)."""
    names = []
    for k, f, mk in PLANOS:
        names.append(comp_thumb(get(f) if f is not None else None, get(mk), w, h, "%s_%s.bmp" % (prefix, k)))
    return names


class Atem:
    def __init__(self, cfg):
        self.cfg = cfg
        self.connected = False
        self.lock = threading.Lock()
        self.alive = True
        self.xfer_q = queue.Queue()
        self.xfer_lock = threading.Lock()
        self.xfer_id = int(time.time()) % 30000
        self.dev_name = ""
        # plano al aire de las ruletas (lo deciden sus macros WIDE / SPIN / TOP)
        self.plano, self.plano_t, self.plano_n, self.plano_src = None, 0.0, 0, ""
        self.top_durs, self.up_secs, self.watch = [], 0.0, False
        self.macro_t = 0.0
        self.reset_state()
        threading.Thread(target=self.run, daemon=True).start()

    # ---------- estado ----------
    def reset_state(self):
        self.st = {"model": "", "mes": {}, "inputs": {}, "macros": {}, "dsks": {},
                   "me_count": 1, "dsk_count": 0, "streaming": False, "recording": False,
                   "res": None, "stills": {}, "mp": {}}

    def lookup_name(self):
        n = device_name(self.cfg["ip"])
        if n:
            self.dev_name = n
            log("Nombre del equipo %s: %s" % (self.cfg["ip"], n))
            hub.state_changed(self.cfg["id"])
            hub.devices_changed()

    def me(self, i):
        return self.st["mes"].setdefault(i, {"pg": 0, "pv": 0, "style": 0, "inTr": False,
                                             "pos": 0, "ftb": False})

    def set_plano(self, k, src):
        now = time.time()
        if k == self.plano:
            return
        if self.plano == "top" and self.plano_t:
            self.top_durs = (self.top_durs + [now - self.plano_t])[-5:]
        self.plano, self.plano_t, self.plano_src = k, now, src
        self.plano_n += 1
        if self.watch:
            log("%s: plano %s (%s)" % (self.cfg["name"], k.upper(), src))

    def top_window(self):
        """Cuánto dura el TOP (lo mide de las vueltas anteriores; si no sabe, 20 s)."""
        return min(self.top_durs) if self.top_durs else 20.0

    def snapshot(self):
        if not self.connected:
            return None
        with self.lock:
            s = self.st
            return {
                "model": s["model"],
                "devName": self.dev_name,
                "mes": [self.me(i) for i in range(max(1, s["me_count"]))],
                "inputs": sorted(s["inputs"].values(), key=lambda x: x["id"]),
                "macros": [{"i": i, "name": n} for i, n in sorted(s["macros"].items())],
                "dsks": [s["dsks"].get(i, False) for i in range(s["dsk_count"])],
                "streaming": s["streaming"], "recording": s["recording"],
                "res": s["res"],
                "still1": s["stills"].get(0, {}).get("name", ""),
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
        elif name == "MRPr":           # macro que está corriendo
            idx = struct.unpack_from(">H", d, 2)[0]
            if d[0] & 1:
                k = macro_kind(s["macros"].get(idx, ""))
                if k:
                    self.macro_t = time.time()
                    self.set_plano(k, "macro «%s»" % s["macros"].get(idx, ""))
            return
        elif name == "MPCE":           # qué still tiene cada media player
            if d[1] == 1:
                old = s["mp"].get(d[0])
                s["mp"][d[0]] = d[2]
                # sin macros reconocibles: el MP2 con la posición 20 (máscara top) indica TOP
                if d[0] == 1 and old is not None and old != d[2] and time.time() - self.macro_t > 120:
                    self.set_plano("top" if d[2] == 19 else "otro", "MP2 en posición %d" % (d[2] + 1))
            return
        elif name == "StRS":
            s["streaming"] = bool(struct.unpack_from(">H", d, 0)[0] & STREAMING_ON)
        elif name == "RTMS":
            s["recording"] = bool(struct.unpack_from(">H", d, 0)[0] & RECORDING_ON)
        elif name == "VidM":
            s["res"] = VIDEO_MODES.get(d[0])
        elif name == "MPfe":
            if d[0] == 0:
                idx = struct.unpack_from(">H", d, 2)[0]
                s["stills"][idx] = {"used": d[4] == 1, "name": d[24:24 + d[23]].decode("utf-8", "replace")}
        elif name in XFER_CMDS:
            self.xfer_q.put((name, bytes(d)))
            return
        elif name == "InCm":
            if not self.connected:
                self.connected = True
                log("Conectado a %s (%s)" % (self.cfg["name"], s["model"] or self.cfg["ip"]))
                hub.devices_changed()
                if not self.dev_name:
                    threading.Thread(target=self.lookup_name, daemon=True).start()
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

    # ---------- imágenes del media pool ----------
    def _wait(self, names, tid=None, timeout=15):
        end = time.time() + timeout
        while time.time() < end:
            if not self.connected:
                raise RuntimeError("se perdió la conexión con el ATEM")
            try:
                name, d = self.xfer_q.get(timeout=0.5)
            except queue.Empty:
                continue
            if name in ("LKOB", "LKST"):
                if name == "LKOB" and struct.unpack_from(">H", d, 0)[0] == 0 and "LKOB" in names:
                    return name, d
                continue
            if tid is not None and struct.unpack_from(">H", d, 0)[0] != tid:
                continue
            if name in names or name == "FTDE":
                return name, d
        raise RuntimeError("el ATEM no respondió a tiempo")

    def _transfer(self, fn):
        with self.xfer_lock:
            while not self.xfer_q.empty():
                self.xfer_q.get_nowait()
            self.command("LOCK", struct.pack(">HBx", 0, 1))
            try:
                self._wait({"LKOB"}, timeout=20)
                for attempt in range(5):
                    self.xfer_id = (self.xfer_id + 1) % 65535
                    ok = fn(self.xfer_id)
                    if ok:
                        return ok
                    time.sleep(0.5 * (attempt + 1))
                raise RuntimeError("el ATEM pidió reintentar demasiadas veces")
            finally:
                try:
                    self.command("LOCK", struct.pack(">HBx", 0, 0))
                except Exception:
                    pass

    def download_still(self, index):
        """Devuelve la imagen de la posición `index` (0 = posición 1) en YUV sin comprimir."""
        w, h = self.st["res"] or (1920, 1080)

        def run(tid):
            self.command("FTSU", struct.pack(">HHxxHH2x", tid, 0, index, 0x00F9))
            parts = []
            while True:
                name, d = self._wait({"FTDa", "FTDC"}, tid, timeout=30)
                if name == "FTDE":
                    if d[2] == 1:
                        return None
                    raise RuntimeError("el ATEM no tiene imagen en la posición %d" % (index + 1))
                if name == "FTDC":
                    return rle_decode(b"".join(parts), w * h * 4)
                size = struct.unpack_from(">H", d, 2)[0]
                parts.append(d[4:4 + size])
                self.command("FTUA", struct.pack(">HBx", tid, index & 0xFF))
        return self._transfer(run)

    def upload_still(self, index, yuv, name, progress=None):
        """Sube una imagen YUV (sin comprimir) a la posición `index` del media pool."""
        import hashlib, base64
        w, h = self.st["res"] or (1920, 1080)
        if len(yuv) != w * h * 4:
            raise RuntimeError("la imagen es de otra resolución (%d bytes, el ATEM usa %dx%d)" % (len(yuv), w, h))
        digest = hashlib.md5(yuv).digest()
        data = rle_encode(yuv)

        def run(tid):
            self.command("FTSD", struct.pack(">HHxxHIH2x", tid, 0, index, len(yuv), 1))
            sent, described = 0, False
            while True:
                name, d = self._wait({"FTCD", "FTDC"}, tid, timeout=30)
                if name == "FTDE":
                    if d[2] == 1:
                        return None
                    raise RuntimeError("error %d del ATEM al subir la imagen" % d[2])
                if name == "FTDC":
                    return True
                csize, ccount = struct.unpack_from(">HH", d, 6)
                csize = min(csize, 1992) // 8 * 8
                if csize < 24:
                    raise RuntimeError("bloque inválido del ATEM")
                if not described:
                    nb = name_str.encode("utf-8")[:63]
                    self.command("FTFD", struct.pack(">H", tid) + nb.ljust(64, b"\0") + bytes(128) + digest + bytes(2))
                    described = True
                for _ in range(ccount):
                    if sent >= len(data):
                        break
                    size = csize
                    if sent + size > len(data):
                        size = len(data) - sent
                    elif data[sent + size - 8:sent + size] == RLE_HEADER:
                        size -= 8
                    elif data[sent + size - 16:sent + size - 8] == RLE_HEADER:
                        size -= 16
                    self.command("FTDa", struct.pack(">HH", tid, size) + data[sent:sent + size])
                    sent += size
                if progress:
                    progress(sent / len(data))
        name_str = name
        return self._transfer(run)

    def clear_slot(self, i):
        """Borra una posición del media pool y confirma que quedó vacía."""
        for _ in range(3):
            self.command("CSTL", bytes([i, 0, 0, 0]))
            end = time.time() + 2
            while time.time() < end:
                time.sleep(0.2)
                with self.lock:
                    if not self.st["stills"].get(i, {}).get("used"):
                        return True
        log("%s: no se pudo borrar la posición %d del media pool" % (self.cfg["name"], i + 1))
        return False

    def capture_program(self):
        """Foto de lo que sale al aire. El ATEM la captura en el primer hueco libre;
        se baja y se borra ese hueco (solo ese). No se guarda en el ATEM."""
        # solo borramos capturas que hicimos nosotros y que no se pudieron borrar antes
        pend = self.cfg.get("capturasPendientes") or []
        if pend:
            keep = []
            for x in pend:
                with self.lock:
                    v = self.st["stills"].get(x["i"], {})
                if v.get("used") and v.get("name") == x["name"] and not self.clear_slot(x["i"]):
                    keep.append(x)
            self.cfg["capturasPendientes"] = keep
            save_config()
        with self.lock:
            free = sorted(i for i, v in self.st["stills"].items() if not v.get("used"))
            before = {i: dict(v) for i, v in self.st["stills"].items()}
        if not free:
            raise RuntimeError("no hay posición libre en el media pool para capturar")
        self.command("Capt", b"")
        slot, end = None, time.time() + 6
        while time.time() < end and slot is None:
            time.sleep(0.2)
            with self.lock:
                for i in free:
                    v = self.st["stills"].get(i, {})
                    if v.get("used") and v != before.get(i):
                        slot = i
                        break
        if slot is None:
            raise RuntimeError("este ATEM no capturó la imagen del Program")
        try:
            time.sleep(0.3)
            yuv = self.download_still(slot)
        finally:
            if not self.clear_slot(slot):
                with self.lock:
                    nm = self.st["stills"].get(slot, {}).get("name", "")
                self.cfg.setdefault("capturasPendientes", []).append({"i": slot, "name": nm})
                save_config()
        return yuv

    def mini_name(self, kind):
        return "%s_%s.bmp" % (self.cfg["id"], kind)

    def mini_time(self, kind):
        try:
            return int(os.path.getmtime(os.path.join(MINI_DIR, self.mini_name(kind))))
        except OSError:
            return 0

    def set_media_player_still(self, player, index):
        self.command("MPSS", struct.pack(">BBBBBxxx", 3, player, 1, index, 0))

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
        return [{"id": d.cfg["id"], "name": d.cfg["name"], "ip": d.cfg["ip"], "connected": d.connected, "devName": d.dev_name,
                 "ondemand": bool(d.cfg.get("ondemand")),
                 "mini": {"fondo": d.mini_time("fondo"), "vista": d.mini_time("vista"),
                          "msg": getattr(d, "mini_msg", ""), "busy": getattr(d, "mini_busy", "")}}
                for d in devices.values()]

    def minis(self):
        """Fotos guardadas de cada mesa (también de mesas del catálogo ya desconectadas)."""
        out = {}
        try:
            names = os.listdir(MINI_DIR)
        except OSError:
            names = []
        for n in names:
            for kind in ("fondo", "vista", "wide", "spin", "top"):
                if n.endswith("_%s.bmp" % kind):
                    did = n[:-len("_%s.bmp" % kind)]
                    try:
                        out.setdefault(did, {})[kind] = int(os.path.getmtime(os.path.join(MINI_DIR, n)))
                    except OSError:
                        pass
        for did, d in devices.items():
            e = out.setdefault(did, {})
            e["msg"], e["busy"] = getattr(d, "mini_msg", ""), getattr(d, "mini_busy", "")
        return out

    def devices_changed(self):
        self.push({"type": "devices", "list": self.device_list(), "minis": self.minis()})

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
catalog = []   # mesas importadas del Excel (no se conectan hasta que hagan falta)


def cat_entry(did):
    return next((x for x in catalog if x["id"] == did), None)


def cat_label(x):
    return "%s CL%s%s" % (x["mesa"], x["cl"], (" · " + x["cliente"]) if x.get("cliente") else "")


def get_dev(did):
    """Devuelve el equipo; si es una mesa del catálogo, abre la conexión solo ahora."""
    d = devices.get(did)
    if d:
        d.last_use = time.time()
        return d
    x = cat_entry(did)
    if not x:
        return None
    d = Atem({"id": did, "name": cat_label(x), "ip": x["ip"], "ondemand": True})
    d.last_use = time.time()
    devices[did] = d
    log("Conectando a %s (%s)…" % (d.cfg["name"], x["ip"]))
    hub.devices_changed()
    return d


def reap_devices():
    """Cierra las conexiones a mesas del catálogo que llevan 2 minutos sin uso."""
    with sched_lock:
        needed = {did for sch in schedules for did, m in sch["mesas"].items()
                  if m["estado"] in ("aplicando", "restaurando") or m.get("cancelar")}
    for did, d in list(devices.items()):
        if d.cfg.get("ondemand") and did not in busy and did not in needed \
                and time.time() - getattr(d, "last_use", 0) > 120:
            d.stop()
            devices.pop(did, None)
            hub.devices_changed()


def load_catalog():
    global catalog
    if os.path.exists(CATALOG_FILE):
        with open(CATALOG_FILE, encoding="utf-8") as f:
            catalog = json.load(f)

server = None
config = {}
VERSION = "dev"


def save_config():
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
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
        if u.path.startswith("/mini/"):
            fn = u.path[6:]
            if fn.endswith(".bmp") and fn.replace("_", "").replace("-", "").replace(".", "").isalnum():
                try:
                    with open(os.path.join(MINI_DIR, fn), "rb") as f:
                        return self.reply(200, f.read(), "image/bmp")
                except OSError:
                    pass
            return self.reply(404, b"")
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
                out(json.dumps({"type": "devices", "list": hub.device_list(), "minis": hub.minis()}))
                out(json.dumps({"type": "catalog", "list": catalog}))
                for did, d in list(devices.items()):
                    out(json.dumps({"type": "state", "id": did, "state": d.snapshot()}))
                with sched_lock:
                    out(json.dumps({"type": "schedules", "list": schedules}))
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
        if u.path == "/catalogo" and self.authed(q):
            global catalog
            try:
                lst = parse_catalog(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            except Exception as e:
                return self.reply(400, ("No se pudo leer el Excel: %s" % e).encode())
            if not lst:
                return self.reply(400, "No encontré direcciones IP de ATEM en ese Excel".encode())
            catalog = lst
            tmp = CATALOG_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(catalog, f, ensure_ascii=False, indent=0)
            os.replace(tmp, CATALOG_FILE)
            log("Catálogo cargado: %d ATEM (%d al aire)" % (len(lst), sum(1 for x in lst if x["verde"])))
            hub.push({"type": "catalog", "list": catalog})
            return self.reply(200, json.dumps({"n": len(lst)}).encode(), "application/json")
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
    elif c in ("schedule", "cancelSchedule", "deleteSchedule"):
        sched_cmd(m)
    elif c == "setDevice":
        d = devices.get(m.get("dev"))
        if d:
            d.cfg["fondo"] = "hyperdeck" if m.get("fondo") == "hyperdeck" else "still"
            d.cfg["hdInput"] = int(m.get("hdInput") or 3)
            save_config(); hub.devices_changed()
    elif c == "refreshMinis":
        d = get_dev(m.get("dev"))
        if d and not d.connected and not m.get("_esperado"):
            d.mini_busy = "conectando…"
            hub.devices_changed()

            def later(d=d):
                for _ in range(48):
                    time.sleep(0.25)
                    if d.connected:
                        break
                d.mini_busy = ""
                d.last_use = time.time()
                handle_cmd(dict(m, _esperado=True))
            threading.Thread(target=later, daemon=True).start()
            return
        if d:
            if not start_refresh(d, fondo=False):
                why = "sin conexión" if not d.connected else "ocupada (%s), intenta en un momento" % busy.get(d.cfg["id"], "")
                d.mini_msg = "No se tomó la foto: " + why
                hub.devices_changed()
                return log("%s: %s" % (d.cfg["name"], d.mini_msg))
            log("%s: tomando foto de la mesa…" % d.cfg["name"])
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
#  Fondos programados
# ======================================================================
schedules = []
sched_lock = threading.RLock()
busy = {}   # mesa -> qué está haciendo
ACTIVE = ("aplicado", "permanente")


def save_schedules():
    with sched_lock:
        tmp = SCHED_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(schedules, f, indent=1, ensure_ascii=False)
        os.replace(tmp, SCHED_FILE)


def push_schedules(only=None):
    with sched_lock:
        hub.push({"type": "schedules", "list": schedules}, only)


def parse_dt(v):
    from datetime import datetime
    return datetime.strptime(v[:16], "%Y-%m-%dT%H:%M") if v else None


def set_mesa(m, estado=None, msg=None):
    if estado:
        m["estado"] = estado
    m["msg"] = msg or ""
    save_schedules(); push_schedules()


RULETA_SLOTS = [0, 1, 2, 3, 19]   # posiciones 1, 2, 3, 4 y 20: fondo wide, fondo spin, máscara wide, spin, top
SLOT_NOMBRE = {0: "fondo wide", 1: "fondo spin", 2: "máscara wide", 3: "máscara spin", 19: "máscara top"}


def dev_ruleta(did):
    """¿Es una ruleta? Por el catálogo, o porque tiene cambios de ruleta programados (equipos de prueba)."""
    return es_ruleta(did) or any(x.get("tipo") == "ruleta" and did in x["mesas"] for x in schedules)


def es_ruleta(did):
    x = cat_entry(did)
    return bool(x and x.get("gameshow") and re.search(r"ROULETTE|ROU\b", x.get("juego", "") + " " + x.get("mesa", ""), re.I))


def sch_imgs(sch):
    """{posición: {resolución: archivo}}; los cambios viejos solo tienen la posición 1."""
    if "imgs" in sch:
        return {int(k): v for k, v in sch["imgs"].items()}
    return {0: sch["imagenes"]}


def m_get(m, key, slot):
    """Datos por posición; los cambios viejos guardaban solo la posición 1 sin dict."""
    d = m.get(key + "s")
    if d is not None:
        return d.get(str(slot))
    return m.get(key) if slot == 0 else None


def m_set(m, key, slot, val):
    m.setdefault(key + "s", {})[str(slot)] = val


class Cancelado(Exception):
    pass


SETTLE = 2.0      # segundos que se dejan pasar después de cada cambio de plano
SIN_CICLO = 120   # si en este tiempo no cambia ningún plano, la mesa no está girando


def esperar_plano(dev, m, quiero, cancelable=True):
    """Espera un cambio de plano nuevo: quiero="top" (empieza el TOP) u "otro" (sale del TOP).
    Devuelve la hora en que empezó ese plano, o None si la mesa no está girando (sin ciclo de macros)."""
    t_ini, n_ini, sin_con = time.time(), dev.plano_n, None
    while True:
        if cancelable and m.get("cancelar"):
            raise Cancelado()
        if not dev.connected:
            sin_con = sin_con or time.time()
            if time.time() - sin_con > 90:
                raise RuntimeError("se perdió la conexión esperando el plano")
        else:
            sin_con = None
        p, t0 = dev.plano, dev.plano_t
        if dev.plano_n > n_ini or (quiero == "otro" and p not in (None, "top")):
            mp2 = dev.st["mp"].get(1)
            ok = p == "top" if quiero == "top" else p not in (None, "top") and mp2 != 19
            if ok and (quiero == "otro" or t0 > t_ini):
                espera = t0 + SETTLE - time.time()
                if espera > 0:
                    time.sleep(espera)
                if dev.plano == p and dev.plano_t == t0:
                    return t0
        if dev.plano_n == n_ini and time.time() - t_ini > SIN_CICLO:
            return None
        time.sleep(0.2)


def escribir_ruleta(dev, sch, m, acciones, marca, verbo):
    """Cambia las 5 posiciones de una ruleta sin que se vea al aire:
    durante el TOP las de WIDE y SPIN (1-4); al volver a WIDE la máscara TOP (20).
    acciones = {posición: función que escribe}; marca = "subido" o "restaurado" (una sola vez cada una)."""
    cancelable = marca == "subido"
    dev.watch = True
    try:
        pend = [k for k in (0, 1, 2, 3) if k in acciones and not m_get(m, marca, k)]
        directo = False
        while pend:
            set_mesa(m, None, "esperando el plano TOP…")
            t0 = esperar_plano(dev, m, "top", cancelable)
            if t0 is None:
                directo = True
                log("%s: no veo cambios de plano en %d s (la mesa no está girando): cambio directo" % (dev.cfg["name"], SIN_CICLO))
            win = dev.top_window()
            for k in list(pend):
                est = dev.up_secs or 5.0
                if not directo and (dev.plano != "top" or time.time() - t0 + est + 1.5 > win):
                    log("%s: no alcanza el tiempo del TOP; sigue en la próxima vuelta" % dev.cfg["name"])
                    break
                set_mesa(m, None, "%s %s (TOP al aire)…" % (verbo, SLOT_NOMBRE[k]) if not directo else "%s %s…" % (verbo, SLOT_NOMBRE[k]))
                t = time.time()
                acciones[k]()
                dev.up_secs = max(dev.up_secs * 0.5, time.time() - t) if dev.up_secs else time.time() - t
                m_set(m, marca, k, True)
                save_schedules()
                pend.remove(k)
                log("%s: %s listo en %.1f s" % (dev.cfg["name"], SLOT_NOMBRE[k], time.time() - t))
        if 19 in acciones and not m_get(m, marca, 19):
            if not directo:
                set_mesa(m, None, "esperando que salga el TOP para la máscara top…")
                if esperar_plano(dev, m, "otro", cancelable) is None:
                    log("%s: sin cambios de plano: cambio directo de la máscara top" % dev.cfg["name"])
            set_mesa(m, None, "%s máscara top…" % verbo)
            acciones[19]()
            m_set(m, marca, 19, True)
            save_schedules()
    finally:
        dev.watch = False


def apply_one(dev, sch, m):
    w, h = dev.st["res"] or (1920, 1080)
    res = "%dx%d" % (w, h)
    imgs = sch_imgs(sch)
    for slot, files in imgs.items():
        if not files.get(res):
            raise RuntimeError("las imágenes no están preparadas para %s" % res)
    ruleta = sch.get("tipo") == "ruleta"
    set_mesa(m, "aplicando", "guardando lo que hay ahora…")
    # 1) respaldo de cada posición (solo se lee, no cambia nada al aire)
    for slot in imgs:
        if m_get(m, "respaldo", slot) is not None:
            continue
        info = dev.st["stills"].get(slot, {})
        if ruleta and not info.get("used"):
            m_set(m, "respaldo", slot, "")          # estaba vacía: al final se deja vacía
            continue
        data = dev.download_still(slot)
        path = os.path.join(RESP_DIR, "%s_%s_%d.yuv" % (sch["id"], dev.cfg["id"], slot))
        with open(path, "wb") as f:
            f.write(data)
        m_set(m, "respaldo", slot, path)
        m_set(m, "respaldoNombre", slot, info.get("name", "") or "Original")
        if slot == 0:
            try:
                m["antes"] = yuv_thumb(data, w, h, "%s_%s_antes.bmp" % (sch["id"], dev.cfg["id"]))
            except Exception as e:
                log("miniatura: %s" % e)
        save_schedules()
    if ruleta:
        try:
            def leer(k):
                pth = m_get(m, "respaldo", k)
                if not pth:
                    return None
                with open(pth, "rb") as f:
                    return f.read()
            m["antesR"] = ruleta_thumbs(leer, w, h, "%s_%s_antes" % (sch["id"], dev.cfg["id"]))
            save_schedules(); push_schedules()
        except Exception as e:
            log("miniaturas: %s" % e)

        def subir(k):
            with open(os.path.join(FONDOS_DIR, imgs[k][res]), "rb") as f:
                yuv = f.read()
            return lambda: dev.upload_still(k, yuv, (sch["nombre"][:50] + " " + SLOT_NOMBRE[k])[:60])
        try:
            escribir_ruleta(dev, sch, m, {k: subir(k) for k in imgs}, "subido", "subiendo")
        except Cancelado:
            hubo = any(m_get(m, "subido", k) for k in imgs)
            set_mesa(m, "aplicado" if hubo else "pendiente", "cancelando…")
            return
        m["intentos"] = 0
        set_mesa(m, "aplicado" if sch.get("fin") else "permanente")
        log("%s: «%s» aplicado" % (dev.cfg["name"], sch["nombre"]))
        refresh_minis(dev)
        return
    # 2) subir cada imagen UNA sola vez (evita saltos al aire)
    first = None
    for slot, files in imgs.items():
        with open(os.path.join(FONDOS_DIR, files[res]), "rb") as f:
            yuv = f.read()
        if slot == 0:
            first = yuv
        if m_get(m, "subido", slot):
            continue
        set_mesa(m, None, "subiendo %s…" % SLOT_NOMBRE.get(slot, "imagen") if ruleta else "subiendo imagen…")
        nm = sch["nombre"][:50] + ((" " + SLOT_NOMBRE[slot]) if ruleta else "")
        dev.upload_still(slot, yuv, nm[:60])
        m_set(m, "subido", slot, True)
        save_schedules()
        if not ruleta and slot == 0:
            dev.set_media_player_still(0, 0)
    if not ruleta:   # Blackjack: si el fondo venía de otra fuente (HyperDeck), poner el still al aire
        pg = dev.me(0)["pg"]
        if "pgAntes" not in m:
            m["pgAntes"] = pg
        if pg and pg != 3010:
            dev.command("CPgI", struct.pack(">BxH", 0, 3010))
    m["intentos"] = 0
    set_mesa(m, "aplicado" if sch.get("fin") else "permanente")
    log("%s: «%s» aplicado" % (dev.cfg["name"], sch["nombre"]))
    refresh_minis(dev, first)


def restore_one(dev, sch, m, final="terminado"):
    ruleta = sch.get("tipo") == "ruleta"
    set_mesa(m, "restaurando", "devolviendo lo original…")
    first = None
    if ruleta:
        acc = {}
        for k in sch_imgs(sch):
            path = m_get(m, "respaldo", k)
            if path is None or not m_get(m, "subido", k):
                continue                 # nunca se cambió esa posición
            if path == "":
                acc[k] = (lambda k=k: dev.clear_slot(k))
            else:
                acc[k] = (lambda k=k, path=path: dev.upload_still(k, open(path, "rb").read(), m_get(m, "respaldoNombre", k) or "Original"))
        escribir_ruleta(dev, sch, m, acc, "restaurado", "devolviendo")
        m["intentos"] = 0
        m.pop("cancelar", None)
        set_mesa(m, final)
        log("%s: original restaurado" % dev.cfg["name"])
        refresh_minis(dev)
        return
    for slot in sch_imgs(sch):
        path = m_get(m, "respaldo", slot)
        if path is None or not m_get(m, "subido", slot):
            continue                     # nunca se cambió esa posición
        if m_get(m, "restaurado", slot):
            continue                     # también una sola vez
        if path == "":
            dev.clear_slot(slot)         # estaba vacía
        else:
            with open(path, "rb") as f:
                yuv = f.read()
            if slot == 0:
                first = yuv
            dev.upload_still(slot, yuv, m_get(m, "respaldoNombre", slot) or "Original")
            if not ruleta and slot == 0:
                dev.set_media_player_still(0, 0)
        m_set(m, "restaurado", slot, True)
        save_schedules()
    if not ruleta and m.get("pgAntes") and m["pgAntes"] != 3010 and dev.me(0)["pg"] == 3010:
        dev.command("CPgI", struct.pack(">BxH", 0, int(m["pgAntes"])))   # volver al HyperDeck
    m["intentos"] = 0
    m.pop("cancelar", None)
    set_mesa(m, final)
    log("%s: original restaurado" % dev.cfg["name"])
    refresh_minis(dev, first)


def refresh_minis(dev, fondo_yuv=None, fondo=True):
    """Actualiza las fotos de la mesa: primero lo que sale al aire (se muestra apenas está),
    luego, si se pide, la miniatura del fondo de la posición 1 (solo se lee, no se cambia)."""
    w, h = dev.st["res"] or (1920, 1080)
    msg = ""
    dev.mini_busy = "tomando foto…"
    dev.mini_msg = ""
    hub.devices_changed()
    try:
        if fondo_yuv:
            yuv_thumb(fondo_yuv, w, h, dev.mini_name("fondo"))
        if fondo_yuv is not None:
            time.sleep(1.5)       # que el Program ya muestre el cambio
        t0 = time.time()
        yuv = dev.capture_program()
        yuv_thumb(yuv, w, h, dev.mini_name("vista"))
        log("%s: foto de la mesa lista (%.0f s)" % (dev.cfg["name"], time.time() - t0))
    except Exception as e:
        msg = str(e)
    if fondo and not fondo_yuv and dev_ruleta(dev.cfg["id"]):
        try:
            dev.mini_busy = "leyendo los fondos…"
            hub.devices_changed()

            def get(k):
                return dev.download_still(k) if dev.st["stills"].get(k, {}).get("used") else None
            ruleta_thumbs(get, w, h, dev.cfg["id"])
        except Exception as e:
            msg = msg or "fondos: %s" % e
    elif fondo and not fondo_yuv:
        try:
            dev.mini_busy = "leyendo el fondo…"
            hub.devices_changed()
            yuv_thumb(dev.download_still(0), w, h, dev.mini_name("fondo"))
        except Exception as e:
            msg = msg or "fondo: %s" % e
    dev.mini_busy = ""
    dev.mini_msg = msg
    dev.mini_try = time.time()
    if msg:
        log("%s: fotos: %s" % (dev.cfg["name"], msg))
    hub.devices_changed()


def start_refresh(dev, fondo=True):
    if dev.cfg["id"] in busy or not dev.connected:
        return False
    busy[dev.cfg["id"]] = "tomando fotos"

    def run():
        try:
            refresh_minis(dev, fondo=fondo)
        finally:
            busy.pop(dev.cfg["id"], None)
    threading.Thread(target=run, daemon=True).start()
    return True


def run_job(fn, dev, sch, m, back_to, *a):
    try:
        fn(dev, sch, m, *a)
    except Exception as e:
        m["intentos"] = m.get("intentos", 0) + 1
        if m["intentos"] >= 5:
            set_mesa(m, "error", str(e))
        else:
            set_mesa(m, back_to, "reintentando: %s" % e)
        log("%s: %s" % (dev.cfg["name"], e))
    finally:
        busy.pop(dev.cfg["id"], None)


def start_job(fn, dev, sch, m, back_to, *a):
    if dev.cfg["id"] in busy:
        return
    busy[dev.cfg["id"]] = "restaurando el fondo" if fn is restore_one else "cambiando el fondo"
    threading.Thread(target=run_job, args=(fn, dev, sch, m, back_to) + a, daemon=True).start()


def tick():
    from datetime import datetime
    now = datetime.now()
    with sched_lock:
        for sch in schedules:
            ini, fin = parse_dt(sch["inicio"]), parse_dt(sch.get("fin"))
            for did, m in sch["mesas"].items():
                dev = devices.get(did)
                st = m["estado"]
                if st == "pendiente" and m.get("cancelar"):
                    m.pop("cancelar", None)
                    set_mesa(m, "cancelado")
                elif st == "pendiente" and now >= ini:
                    if fin and now >= fin:
                        set_mesa(m, "omitido", "el programa estuvo cerrado durante todo el periodo")
                    elif not dev and not cat_entry(did):
                        set_mesa(m, None, "la mesa ya no está en la lista")
                    elif not dev:
                        get_dev(did)
                        set_mesa(m, None, "conectando…")
                    elif not dev.connected:
                        if m.get("msg") != "esperando conexión":
                            set_mesa(m, None, "esperando conexión")
                    else:
                        start_job(apply_one, dev, sch, m, "pendiente")
                elif st in ACTIVE and (m.get("cancelar") or (fin and now >= fin)) and not dev and cat_entry(did):
                    get_dev(did)
                elif st in ACTIVE and m.get("cancelar") and dev and dev.connected:
                    start_job(restore_one, dev, sch, m, st, "cancelado")
                elif st == "aplicado" and fin and now >= fin and dev and dev.connected:
                    start_job(restore_one, dev, sch, m, "aplicado")
    reap_devices()
    for dev in list(devices.values()):   # fotos de cada mesa: una vez al día
        last = max(dev.mini_time("fondo"), dev.mini_time("wide"), getattr(dev, "mini_try", 0))
        if dev.connected and time.time() - last > 86400:
            start_refresh(dev)


def scheduler():
    while True:
        try:
            tick()
        except Exception as e:
            print("Error del programador:", e, flush=True)
        time.sleep(10)


def sched_cmd(m):
    import base64
    c = m["cmd"]
    if c == "schedule":
        sid = "p%d" % int(time.time() * 1000)
        tipo = "ruleta" if m.get("tipo") == "ruleta" else "bj"
        raw = m.get("imgs") or {"0": m.get("imagenes") or {}}
        imgs = {}
        for slot, byres in raw.items():
            for res, b64 in (byres or {}).items():
                fn = "%s_%s_%s.yuv" % (sid, slot, res)
                with open(os.path.join(FONDOS_DIR, fn), "wb") as f:
                    f.write(base64.b64decode(b64))
                imgs.setdefault(str(int(slot)), {})[res] = fn
        if tipo == "ruleta":
            ok = [d for d in m.get("mesas", []) if es_ruleta(d) or d in devices and not devices[d].cfg.get("ondemand")]
            if sorted(int(k) for k in imgs) != RULETA_SLOTS:
                return log("Para ruleta faltan imágenes: se necesitan las 5")
        else:
            ok = [d for d in m.get("mesas", []) if d in devices or (cat_entry(d) and not cat_entry(d)["gameshow"])]
        ok = ok[:1]          # un cambio = una sola mesa
        mesas = {d: {"estado": "pendiente", "msg": "",
                     "nombre": devices[d].cfg["name"] if d in devices else cat_label(cat_entry(d))} for d in ok}
        if not mesas or not imgs or not m.get("inicio"):
            return log("Faltan datos: mesas, imagen o fecha de inicio")
        sch = {"id": sid, "tipo": tipo, "nombre": str(m.get("nombre") or "Fondo")[:60], "inicio": m["inicio"],
               "fin": m.get("fin") or None, "thumb": m.get("thumb", ""), "thumbs": [str(t) for t in (m.get("thumbs") or [])][:3], "imgs": imgs, "mesas": mesas,
               "creado": time.strftime("%Y-%m-%dT%H:%M")}
        with sched_lock:
            schedules.append(sch)
        save_schedules(); push_schedules()
        log("Programado «%s» para %d mesa(s)" % (sch["nombre"], len(mesas)))
        threading.Thread(target=tick, daemon=True).start()
        return
    with sched_lock:
        sch = next((x for x in schedules if x["id"] == m.get("id")), None)
    if not sch:
        return
    if c == "cancelSchedule":
        for did, ms in sch["mesas"].items():
            dev = devices.get(did)
            if ms["estado"] in ACTIVE + ("aplicando",):
                ms["cancelar"] = True
                set_mesa(ms, None, "cancelando…")
            elif ms["estado"] == "pendiente":
                set_mesa(ms, "cancelado")
        log("Cancelado «%s»" % sch["nombre"])
        threading.Thread(target=tick, daemon=True).start()
    elif c == "deleteSchedule":
        if any(ms["estado"] in ACTIVE + ("aplicando", "restaurando") for ms in sch["mesas"].values()):
            return log("Primero cancela «%s»: todavía está al aire" % sch["nombre"])
        with sched_lock:
            schedules.remove(sch)
        for ms in sch["mesas"].values():
            for fn in [ms.get("antes")] + list(ms.get("antesR") or []):
                if fn:
                    try: os.remove(os.path.join(MINI_DIR, fn))
                    except OSError: pass
        for fn in [f for v in sch_imgs(sch).values() for f in v.values()]:
            try: os.remove(os.path.join(FONDOS_DIR, fn))
            except OSError: pass
        for ms in sch["mesas"].values():
            for path in list((ms.get("respaldos") or {}).values()) + [ms.get("respaldo") or ""]:
                try: os.remove(path)
                except OSError: pass
        save_schedules(); push_schedules()


# ======================================================================
#  Actualización y arranque
# ======================================================================
def fetch_latest():
    """Baja la última versión del programa y de la página. Devuelve True si hubo cambios."""
    old = open(SELF_FILE, "rb").read() if os.path.exists(SELF_FILE) else b""
    oldh = open(HTML_FILE, "rb").read() if os.path.exists(HTML_FILE) else b""
    base = REPO_RAW
    try:  # usar el commit exacto evita la caché de GitHub (hasta 5 min)
        import urllib.request
        rq = urllib.request.Request("https://api.github.com/repos/jmbonilla82/atem-control-nube/commits/main",
                                    headers={"Accept": "application/vnd.github.sha", "User-Agent": "atem-control"})
        sha = urllib.request.urlopen(rq, timeout=8).read().decode().strip()
        if len(sha) == 40:
            base = REPO_RAW.rsplit("/", 1)[0] + "/" + sha
    except Exception:
        pass
    download(base + "/atem_control.py?t=%d" % time.time(), SELF_FILE)
    download(base + "/public/index.html?t=%d" % time.time(), HTML_FILE)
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
    args = [sys.executable, SELF_FILE, "--no-update", "--no-browser"]
    if os.name == "nt":  # Windows: cerrar el puerto y arrancar la versión nueva en la misma ventana
        server.shutdown(); server.server_close()
        for d in devices.values():
            d.stop()
        os._exit(subprocess.call(args))
    os.execv(sys.executable, args)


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
        with open(CONFIG_FILE, encoding="utf-8") as f:
            config = json.load(f)
    else:
        config = json.loads(json.dumps(DEFAULT_CONFIG)); save_config()
    config.setdefault("devices", [])
    load_catalog()
    for cfg in config["devices"]:
        devices[cfg["id"]] = Atem(cfg)
    os.makedirs(FONDOS_DIR, exist_ok=True)
    os.makedirs(RESP_DIR, exist_ok=True)
    os.makedirs(MINI_DIR, exist_ok=True)
    if os.path.exists(SCHED_FILE):
        with open(SCHED_FILE, encoding="utf-8") as f:
            schedules.extend(json.load(f))
        for sch in schedules:  # trabajos cortados por un cierre: se retoman
            for ms in sch["mesas"].values():
                if ms["estado"] == "aplicando":
                    ms["estado"] = "pendiente"
                elif ms["estado"] == "restaurando":
                    ms["estado"] = "aplicado"
    threading.Thread(target=scheduler, daemon=True).start()

    port, host = int(config.get("port", 3000)), config.get("host", "127.0.0.1")
    global server
    srv = server = ThreadingHTTPServer((host, port), Handler)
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
