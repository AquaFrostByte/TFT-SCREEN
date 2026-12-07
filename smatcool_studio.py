#!/usr/bin/env python3
"""
smatcool_studio.py - visual layout designer + live driver for the SmatCool USB screen.

Run it, a browser tab opens at http://127.0.0.1:8765 . Drag widgets around on the
preview, change their settings on the right, upload images / GIFs. Everything you
change is applied to the real screen immediately and saved to
~/.config/smatcool/layout.json, so it comes back the same next time.

  python smatcool_studio.py                 # designer + drives the screen
  python smatcool_studio.py --no-device     # designer / preview only
  python smatcool_studio.py --port 9000 --no-open --no-blank

Widgets: text (with {cpu} {ram} {time} ... variables), bar, ring gauge, line graph,
image / GIF, rectangle.

Needs smatcool.py in the same folder, plus python-pyusb and python-pillow
(python-numpy optional). The panel only accepts whole frames (~2-3 fps), so GIFs
play at that rate at best.
"""
import argparse
import collections
import glob
import hashlib
import io
import json
import os
import re
import string
import subprocess
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

from PIL import Image, ImageColor, ImageDraw, ImageFont, ImageOps, ImageSequence

Image.MAX_IMAGE_PIXELS = 50_000_000

CONF_DIR = os.path.join(os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config")), "smatcool")
ASSET_DIR = os.path.join(CONF_DIR, "assets")
LAYOUT_PATH = os.path.join(CONF_DIR, "layout.json")
ALLOWED_EXT = (".png", ".jpg", ".jpeg", ".gif", ".webp")
HIST_LEN = 600
STOP = threading.Event()
T0 = time.monotonic()

NUMERIC = ["cpu", "ram", "temp", "gpu", "gpu_temp", "net_down", "net_up"]
TEXTVARS = ["time", "time_hm", "date"]

# widget type -> list of (key, kind, default). kind: int | num | str | color | source | asset | [options]
SCHEMA = {
    "text": [("text", "str", "CPU {cpu:.0f}%"), ("size", "int", 28), ("color", "color", "#f0f0f0"),
             ("align", ["left", "center", "right"], "left")],
    "bar": [("source", "source", "cpu"), ("min", "num", 0), ("max", "num", 100), ("color", "color", "#50c878"),
            ("track", "color", "#282834"), ("radius", "int", 6)],
    "gauge": [("source", "source", "cpu"), ("min", "num", 0), ("max", "num", 100), ("color", "color", "#5a96f0"),
              ("track", "color", "#282834"), ("thickness", "int", 12), ("fmt", "str", "{v:.0f}"), ("label", "str", "")],
    "graph": [("source", "source", "cpu"), ("min", "num", 0), ("max", "num", 100), ("seconds", "int", 60),
              ("color", "color", "#50c878"), ("fill", "color", "#14141c"), ("line", "int", 2)],
    "image": [("file", "asset", ""), ("fit", ["cover", "contain", "stretch"], "cover")],
    "rect": [("color", "color", "#282834"), ("radius", "int", 0)],
}
DEFAULT_BOX = {"text": (200, 36), "bar": (300, 18), "gauge": (120, 120), "graph": (300, 100),
               "image": (480, 320), "rect": (100, 60)}


# --------------------------------------------------------------------------
# layout handling
# --------------------------------------------------------------------------
def default_layout():
    ws = []

    def add(**k):
        k["id"] = len(ws) + 1
        ws.append(k)

    rows = [("CPU", "cpu", "#50c878", "{cpu:.0f}%"), ("RAM", "ram", "#5a96f0", "{ram:.0f}%"),
            ("TEMP", "temp", "#f09646", "{temp:.0f}°C")]
    for i, (lab, src, col, fmt) in enumerate(rows):
        y = 32 + i * 85
        add(type="text", x=32, y=y, w=200, h=30, text=lab, size=22, color="#a0a0aa", align="left")
        add(type="text", x=248, y=y - 6, w=200, h=44, text=fmt, size=40, color="#f0f0f0", align="right")
        add(type="bar", x=32, y=y + 49, w=416, h=17, source=src, min=0, max=100, color=col, track="#282834", radius=6)
    return {"width": 480, "height": 320, "rotate": 0, "bg": "#0c0c12", "widgets": ws}


def _num(v, lo, hi, default):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return default
    if v != v:
        return default
    return max(lo, min(hi, v))


def _color(v, default):
    if v == "":
        return ""
    try:
        ImageColor.getrgb(str(v))
        return str(v)[:32]
    except ValueError:
        return default


ASSET_RE = re.compile(r"^[\w .\-]{1,100}$", re.UNICODE)


def safe_asset_name(name):
    name = str(name)
    if not name:
        return ""
    if name != os.path.basename(name) or name.startswith(".") or not ASSET_RE.match(name):
        return ""
    if not name.lower().endswith(ALLOWED_EXT):
        return ""
    return name


def sanitize(raw):
    """Turn whatever the browser sent into a layout the renderer can never choke on."""
    if not isinstance(raw, dict):
        raise ValueError("layout must be an object")
    out = {
        "width": int(_num(raw.get("width"), 64, 1920, 480)),
        "height": int(_num(raw.get("height"), 64, 1080, 320)),
        "rotate": 180 if str(raw.get("rotate")) == "180" else 0,
        "bg": _color(raw.get("bg"), "#0c0c12") or "#000000",
        "widgets": [],
    }
    seen = set()
    for w in (raw.get("widgets") or [])[:100]:
        if not isinstance(w, dict) or w.get("type") not in SCHEMA:
            continue
        t = w["type"]
        wid = int(_num(w.get("id"), 1, 10 ** 9, 0))
        while wid == 0 or wid in seen:
            wid += 1
        seen.add(wid)
        o = {"id": wid, "type": t,
             "x": int(_num(w.get("x"), -4000, 4000, 0)), "y": int(_num(w.get("y"), -4000, 4000, 0)),
             "w": int(_num(w.get("w"), 1, 4000, DEFAULT_BOX[t][0])),
             "h": int(_num(w.get("h"), 1, 4000, DEFAULT_BOX[t][1]))}
        for key, kind, default in SCHEMA[t]:
            v = w.get(key, default)
            if kind == "int":
                v = int(_num(v, 0, 4000, default))
            elif kind == "num":
                v = _num(v, -1e9, 1e9, default)
            elif kind == "str":
                v = str(v)[:500]
            elif kind == "color":
                v = _color(v, default)
            elif kind == "source":
                v = v if v in NUMERIC else default
            elif kind == "asset":
                v = safe_asset_name(v)
            elif isinstance(kind, list):
                v = v if v in kind else default
            o[key] = v
        out["widgets"].append(o)
    return out


def load_layout():
    try:
        with open(LAYOUT_PATH) as f:
            return sanitize(json.load(f))
    except (OSError, ValueError):
        return default_layout()


def save_layout(layout):
    os.makedirs(CONF_DIR, exist_ok=True)
    tmp = LAYOUT_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(layout, f, indent=1)
    os.replace(tmp, LAYOUT_PATH)


# --------------------------------------------------------------------------
# system stats
# --------------------------------------------------------------------------
class Stats:
    def __init__(self):
        self.lock = threading.Lock()
        self.vars = {k: 0.0 for k in NUMERIC}
        self.vars.update({k: "" for k in TEXTVARS})
        self.hist = {k: collections.deque(maxlen=HIST_LEN) for k in NUMERIC}

    def snapshot(self):
        with self.lock:
            return dict(self.vars), {k: list(v) for k, v in self.hist.items()}

    @staticmethod
    def _cpu_times():
        with open("/proc/stat") as f:
            p = [int(x) for x in f.readline().split()[1:]]
        return p[3] + p[4], sum(p)

    @staticmethod
    def _ram():
        info = {}
        with open("/proc/meminfo") as f:
            for line in f:
                k, v = line.split(":")
                info[k] = int(v.split()[0])
        return 100.0 * (1 - info["MemAvailable"] / info["MemTotal"])

    @staticmethod
    def _cpu_temp():
        try:
            for d in sorted(os.listdir("/sys/class/hwmon")):
                base = os.path.join("/sys/class/hwmon", d)
                try:
                    name = open(os.path.join(base, "name")).read().strip()
                except OSError:
                    continue
                if name in ("k10temp", "coretemp", "zenpower"):
                    return int(open(os.path.join(base, "temp1_input")).read()) / 1000.0
        except (OSError, ValueError):
            pass
        return 0.0

    @staticmethod
    def _gpu():
        try:
            out = subprocess.run(["nvidia-smi", "--query-gpu=utilization.gpu,temperature.gpu",
                                  "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=2)
            if out.returncode == 0 and out.stdout.strip():
                u, t = out.stdout.strip().splitlines()[0].split(",")
                return float(u), float(t)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass
        for card in sorted(glob.glob("/sys/class/drm/card[0-9]*/device")):
            try:
                busy = float(open(card + "/gpu_busy_percent").read())
            except (OSError, ValueError):
                continue
            temp = 0.0
            for f in glob.glob(card + "/hwmon/hwmon*/temp1_input"):
                try:
                    temp = int(open(f).read()) / 1000.0
                except (OSError, ValueError):
                    pass
            return busy, temp
        return 0.0, 0.0

    @staticmethod
    def _net():
        rx = tx = 0
        with open("/proc/net/dev") as f:
            for line in list(f)[2:]:
                name, data = line.split(":", 1)
                if name.strip() == "lo":
                    continue
                cols = data.split()
                rx += int(cols[0])
                tx += int(cols[8])
        return rx, tx

    def run(self):
        idle0, tot0 = self._cpu_times()
        rx0, tx0 = self._net()
        t_prev = time.monotonic()
        while not STOP.wait(1.0):
            now = time.monotonic()
            dt = max(now - t_prev, 1e-3)
            t_prev = now
            try:
                idle1, tot1 = self._cpu_times()
                d = tot1 - tot0
                cpu = 100.0 * (1 - (idle1 - idle0) / d) if d else 0.0
                idle0, tot0 = idle1, tot1
                rx1, tx1 = self._net()
                down, up = (rx1 - rx0) / dt / 1e6, (tx1 - tx0) / dt / 1e6
                rx0, tx0 = rx1, tx1
                gpu, gtemp = self._gpu()
                new = {"cpu": cpu, "ram": self._ram(), "temp": self._cpu_temp(), "gpu": gpu, "gpu_temp": gtemp,
                       "net_down": max(down, 0.0), "net_up": max(up, 0.0)}
            except Exception:
                continue
            lt = time.localtime()
            with self.lock:
                self.vars.update(new)
                self.vars["time"] = time.strftime("%H:%M:%S", lt)
                self.vars["time_hm"] = time.strftime("%H:%M", lt)
                self.vars["date"] = time.strftime("%a %d %b", lt)
                for k, v in new.items():
                    self.hist[k].append(v)


# --------------------------------------------------------------------------
# rendering
# --------------------------------------------------------------------------
_fonts = {}


def font(size):
    size = max(6, int(size))
    if size in _fonts:
        return _fonts[size]
    f = None
    for path in ("/usr/share/fonts/TTF/DejaVuSans.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
                 "/usr/share/fonts/dejavu/DejaVuSans.ttf"):
        if os.path.exists(path):
            try:
                f = ImageFont.truetype(path, size)
                break
            except OSError:
                pass
    if f is None:
        try:
            f = ImageFont.load_default(size=size)
        except TypeError:
            f = ImageFont.load_default()
    _fonts[size] = f
    return f


_fmt = string.Formatter()


def fmt_text(s, V):
    try:
        return _fmt.vformat(s, (), V)
    except Exception:
        return s


def col(w, key):
    v = w.get(key)
    return ImageColor.getrgb(v) if v else None


def _frac(w, V):
    lo, hi = w["min"], w["max"]
    v = V.get(w["source"], 0.0)
    return v, 0.0 if hi == lo else max(0.0, min(1.0, (v - lo) / (hi - lo)))


def draw_text(img, d, w, V, H, t):
    s = fmt_text(w["text"], V)
    al = w["align"]
    x = {"left": w["x"], "center": w["x"] + w["w"] // 2, "right": w["x"] + w["w"]}[al]
    anchor = {"left": "la", "center": "ma", "right": "ra"}[al]
    d.text((x, w["y"]), s, font=font(w["size"]), fill=col(w, "color") or (255, 255, 255), anchor=anchor)


def draw_bar(img, d, w, V, H, t):
    x, y, bw, bh = w["x"], w["y"], w["w"], w["h"]
    r = min(w["radius"], bh // 2)
    if col(w, "track"):
        d.rounded_rectangle([x, y, x + bw - 1, y + bh - 1], r, fill=col(w, "track"))
    _, frac = _frac(w, V)
    fw = int(bw * frac)
    if fw >= 1 and col(w, "color"):
        d.rounded_rectangle([x, y, x + fw - 1, y + bh - 1], min(r, fw // 2), fill=col(w, "color"))


def draw_gauge(img, d, w, V, H, t):
    s = min(w["w"], w["h"])
    x0, y0 = w["x"] + (w["w"] - s) // 2, w["y"] + (w["h"] - s) // 2
    box = [x0, y0, x0 + s - 1, y0 + s - 1]
    th = max(1, min(w["thickness"], s // 2))
    v, frac = _frac(w, V)
    if col(w, "track"):
        d.arc(box, 135, 405, fill=col(w, "track"), width=th)
    if frac > 0 and col(w, "color"):
        d.arc(box, 135, 135 + 270 * frac, fill=col(w, "color"), width=th)
    try:
        txt = w["fmt"].format(v=v)
    except Exception:
        txt = w["fmt"]
    cx, cy = x0 + s // 2, y0 + s // 2
    d.text((cx, cy - (s // 14 if w["label"] else 0)), txt, font=font(s // 4), fill=(240, 240, 240), anchor="mm")
    if w["label"]:
        d.text((cx, cy + s // 5), w["label"], font=font(s // 9), fill=(160, 160, 170), anchor="mm")


def draw_graph(img, d, w, V, H, t):
    x, y, gw, gh = w["x"], w["y"], w["w"], w["h"]
    if col(w, "fill"):
        d.rectangle([x, y, x + gw - 1, y + gh - 1], fill=col(w, "fill"))
    data = H.get(w["source"], [])[-max(2, w["seconds"]):]
    if len(data) < 2 or not col(w, "color"):
        return
    lo, hi = w["min"], w["max"]
    span = (hi - lo) or 1.0
    pts = [(x + i * (gw - 1) / (len(data) - 1),
            y + (gh - 1) - max(0.0, min(1.0, (v - lo) / span)) * (gh - 1)) for i, v in enumerate(data)]
    d.line(pts, fill=col(w, "color"), width=max(1, w["line"]))


_img_cache, _img_lock = {}, threading.Lock()


def _fit(im, w, h, mode):
    if mode == "stretch":
        return im.resize((w, h), Image.LANCZOS)
    if mode == "contain":
        im = im.copy()
        im.thumbnail((w, h), Image.LANCZOS)
        canvas = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        canvas.paste(im, ((w - im.width) // 2, (h - im.height) // 2))
        return canvas
    return ImageOps.fit(im, (w, h), Image.LANCZOS)


def get_frames(name, w, h, mode):
    path = os.path.join(ASSET_DIR, name)
    try:
        mt = os.stat(path).st_mtime_ns
    except OSError:
        return None
    key = (name, mt, w, h, mode)
    with _img_lock:
        if key in _img_cache:
            return _img_cache[key]
    max_frames = max(1, min(300, int(150e6 // (w * h * 4))))
    frames, durs = [], []
    with Image.open(path) as im:
        for i, fr in enumerate(ImageSequence.Iterator(im)):
            if i >= max_frames:
                break
            durs.append(max(20, int(fr.info.get("duration", 100) or 100)))
            frames.append(_fit(fr.convert("RGBA"), w, h, mode))
    if not frames:
        return None
    with _img_lock:
        if len(_img_cache) > 16:
            _img_cache.clear()
        _img_cache[key] = (frames, durs)
    return frames, durs


def draw_image(img, d, w, V, H, t):
    if not w["file"]:
        return
    got = get_frames(w["file"], w["w"], w["h"], w["fit"])
    if not got:
        return
    frames, durs = got
    pos, acc, frame = (t * 1000) % sum(durs), 0, frames[0]
    for f, du in zip(frames, durs):
        acc += du
        if pos < acc:
            frame = f
            break
    img.paste(frame, (w["x"], w["y"]), frame)


def draw_rect(img, d, w, V, H, t):
    if col(w, "color"):
        d.rounded_rectangle([w["x"], w["y"], w["x"] + w["w"] - 1, w["y"] + w["h"] - 1],
                            min(w["radius"], w["w"] // 2, w["h"] // 2), fill=col(w, "color"))


DRAW = {"text": draw_text, "bar": draw_bar, "gauge": draw_gauge, "graph": draw_graph,
        "image": draw_image, "rect": draw_rect}


def render(layout, V, H, t):
    img = Image.new("RGB", (layout["width"], layout["height"]), ImageColor.getrgb(layout["bg"]))
    d = ImageDraw.Draw(img)
    for w in layout["widgets"]:
        try:
            DRAW[w["type"]](img, d, w, V, H, t)
        except Exception:
            pass  # one broken widget must not blank the whole screen
    return img


# --------------------------------------------------------------------------
# device worker
# --------------------------------------------------------------------------
class DeviceWorker(threading.Thread):
    def __init__(self, app, blank_on_exit):
        super().__init__(daemon=True)
        self.app, self.blank = app, blank_on_exit
        self.status, self.error, self.blit_ms = "starting", "", 0.0

    def run(self):
        dev, last = None, None
        while not STOP.is_set():
            layout = self.app.layout
            W, H = layout["width"], layout["height"]
            if dev is None:
                try:
                    import smatcool
                    dev = smatcool.SmatCool(W, H)
                    self.status, self.error, last = "connected", "", None
                except SystemExit:
                    self.status = "no device found"
                    STOP.wait(2)
                    continue
                except Exception as e:
                    self.status, self.error = "error", str(e)
                    STOP.wait(2)
                    continue
            try:
                import smatcool
                V, Hh = self.app.stats.snapshot()
                img = render(layout, V, Hh, time.monotonic() - T0)
                if layout["rotate"] == 180:
                    img = img.rotate(180)
                dev.w, dev.h = W, H
                data = smatcool.image_to_rgb565be(img, W, H)
                digest = hashlib.blake2b(data, digest_size=8).digest()
                if digest != last:
                    t1 = time.monotonic()
                    dev.blit(data)
                    self.blit_ms = (time.monotonic() - t1) * 1000
                    last = digest
            except Exception as e:
                self.status, self.error = "error", str(e)
                try:
                    dev.close()
                except Exception:
                    pass
                dev, last = None, None
                STOP.wait(2)
                continue
            STOP.wait(0.1)
        if dev is not None:
            if self.blank:
                try:
                    import smatcool
                    dev.w, dev.h = self.app.layout["width"], self.app.layout["height"]
                    dev.blit(bytes(dev.w * dev.h * 2))
                except Exception:
                    pass
            try:
                dev.close()
            except Exception:
                pass


# --------------------------------------------------------------------------
# web server
# --------------------------------------------------------------------------
class App:
    def __init__(self, port):
        self.layout = load_layout()
        self.stats = Stats()
        self.worker = None
        self.hosts = {"127.0.0.1:%d" % port, "localhost:%d" % port}


APP = None
MIME = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp"}


class Handler(BaseHTTPRequestHandler):
    server_version = "SmatCoolStudio"

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json", cache=False):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        if not cache:
            self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _guard(self, post):
        # DNS-rebinding / cross-site protection: this server only talks to its own page.
        if self.headers.get("Host", "") not in APP.hosts:
            self._send(403, "bad host", "text/plain")
            return False
        if post:
            origin = self.headers.get("Origin")
            if origin and origin.replace("http://", "") not in APP.hosts:
                self._send(403, "bad origin", "text/plain")
                return False
        return True

    def _body(self, limit):
        n = int(self.headers.get("Content-Length") or 0)
        if n > limit:
            self._send(413, "too large", "text/plain")
            return None
        return self.rfile.read(n)

    def do_GET(self):
        if not self._guard(False):
            return
        u = urlparse(self.path)
        p = u.path
        if p == "/":
            self._send(200, INDEX_HTML, "text/html; charset=utf-8")
        elif p == "/preview.png":
            V, H = APP.stats.snapshot()
            buf = io.BytesIO()
            render(APP.layout, V, H, time.monotonic() - T0).save(buf, "PNG")
            self._send(200, buf.getvalue(), "image/png")
        elif p == "/api/layout":
            self._send(200, APP.layout)
        elif p == "/api/default":
            self._send(200, default_layout())
        elif p == "/api/schema":
            self._send(200, {"types": SCHEMA, "numeric": NUMERIC, "boxes": DEFAULT_BOX})
        elif p == "/api/vars":
            V, _ = APP.stats.snapshot()
            self._send(200, V)
        elif p == "/api/status":
            w = APP.worker
            self._send(200, {"device": w.status if w else "disabled", "error": w.error if w else "",
                             "blit_ms": round(w.blit_ms) if w else 0})
        elif p == "/api/assets":
            try:
                files = sorted(f for f in os.listdir(ASSET_DIR) if safe_asset_name(f))
            except OSError:
                files = []
            self._send(200, {"files": files})
        elif p.startswith("/assets/"):
            name = safe_asset_name(unquote(p[len("/assets/"):]))
            path = os.path.join(ASSET_DIR, name) if name else ""
            if name and os.path.isfile(path):
                with open(path, "rb") as f:
                    self._send(200, f.read(), MIME[os.path.splitext(name)[1].lower()])
            else:
                self._send(404, "not found", "text/plain")
        else:
            self._send(404, "not found", "text/plain")

    def do_POST(self):
        if not self._guard(True):
            return
        u = urlparse(self.path)
        if u.path == "/api/layout":
            body = self._body(1_000_000)
            if body is None:
                return
            try:
                layout = sanitize(json.loads(body))
            except ValueError as e:
                self._send(400, str(e), "text/plain")
                return
            APP.layout = layout
            try:
                save_layout(layout)
            except OSError as e:
                self._send(500, "could not save: %s" % e, "text/plain")
                return
            self._send(200, layout)
        elif u.path == "/api/upload":
            body = self._body(25_000_000)
            if body is None:
                return
            raw = parse_qs(u.query).get("name", ["image"])[0]
            stem = re.sub(r"[^\w .\-]", "_", os.path.splitext(os.path.basename(raw))[0]).lstrip(".")[:60] or "image"
            try:
                im = Image.open(io.BytesIO(body))
                ext = {"PNG": ".png", "JPEG": ".jpg", "GIF": ".gif", "WEBP": ".webp"}[im.format]
                im.verify()
            except Exception:
                self._send(400, "not a PNG / JPEG / GIF / WebP image", "text/plain")
                return
            os.makedirs(ASSET_DIR, exist_ok=True)
            name = stem + ext
            with open(os.path.join(ASSET_DIR, name), "wb") as f:
                f.write(body)
            self._send(200, {"name": name})
        else:
            self._send(404, "not found", "text/plain")


def main():
    global APP
    ap = argparse.ArgumentParser(description="SmatCool layout designer")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-open", action="store_true", help="don't open the browser")
    ap.add_argument("--no-device", action="store_true", help="designer/preview only, don't touch the USB screen")
    ap.add_argument("--no-blank", action="store_true", help="leave the last image on the screen when quitting")
    args = ap.parse_args()

    os.makedirs(ASSET_DIR, exist_ok=True)
    APP = App(args.port)
    threading.Thread(target=APP.stats.run, daemon=True).start()
    if not args.no_device:
        APP.worker = DeviceWorker(APP, blank_on_exit=not args.no_blank)
        APP.worker.start()
    try:
        server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    except OSError as e:
        sys.exit("Cannot listen on 127.0.0.1:%d (%s). Try --port." % (args.port, e))
    url = "http://127.0.0.1:%d/" % args.port
    print("SmatCool Studio running at", url, "(Ctrl+C to quit)")
    if not args.no_open:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        STOP.set()
        server.server_close()
        if APP.worker:
            APP.worker.join(timeout=5)  # lets an in-flight frame finish cleanly


INDEX_HTML = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<title>SmatCool Studio</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root{--bg:#14151b;--panel:#1c1e26;--line:#2c2f3a;--fg:#e6e7ee;--dim:#8d90a0;--acc:#5a96f0;--ok:#50c878;--bad:#ef6b6b}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.4 system-ui,sans-serif;display:flex;flex-direction:column;height:100vh}
header{display:flex;gap:10px;align-items:center;padding:10px 16px;border-bottom:1px solid var(--line);flex-wrap:wrap}
header h1{font-size:16px;margin:0 8px 0 0}
button{background:#2a2d3a;color:var(--fg);border:1px solid var(--line);border-radius:6px;padding:5px 10px;cursor:pointer;font:inherit}
button:hover{border-color:var(--acc)}
button.danger:hover{border-color:var(--bad);color:var(--bad)}
#status{margin-left:auto;font-size:12px;padding:3px 10px;border-radius:99px;border:1px solid var(--line);color:var(--dim)}
#status.ok{color:var(--ok);border-color:var(--ok)} #status.bad{color:var(--bad);border-color:var(--bad)}
main{flex:1;display:flex;min-height:0}
#left{flex:1;overflow:auto;padding:20px;display:flex;flex-direction:column;gap:14px;align-items:flex-start}
#stage{position:relative;background:#000;box-shadow:0 0 0 1px var(--line);flex:none}
#stage img{position:absolute;inset:0;width:100%;height:100%;image-rendering:auto;user-select:none;-webkit-user-drag:none}
#overlay{position:absolute;inset:0}
.box{position:absolute;border:1px dashed rgba(255,255,255,.25);cursor:move;touch-action:none}
.box:hover{border-color:rgba(255,255,255,.7)}
.box.sel{border:1px solid var(--acc);background:rgba(90,150,240,.12)}
.handle{position:absolute;right:-5px;bottom:-5px;width:10px;height:10px;background:var(--acc);cursor:nwse-resize;display:none;border-radius:2px}
.box.sel .handle{display:block}
#vars{display:flex;flex-wrap:wrap;gap:6px;max-width:760px}
.chip{font:12px ui-monospace,monospace;background:var(--panel);border:1px solid var(--line);border-radius:5px;padding:2px 7px;cursor:pointer}
.chip:hover{border-color:var(--acc)}
.hint{color:var(--dim);font-size:12px;max-width:760px}
aside{width:340px;border-left:1px solid var(--line);background:var(--panel);overflow:auto;padding:14px;display:flex;flex-direction:column;gap:16px}
h2{font-size:12px;text-transform:uppercase;letter-spacing:.08em;color:var(--dim);margin:0 0 6px}
.row{display:flex;align-items:center;gap:8px;margin:5px 0}
.row label{width:84px;color:var(--dim);flex:none}
.row input[type=text],.row input[type=number],.row select{flex:1;min-width:0;background:var(--bg);color:var(--fg);border:1px solid var(--line);border-radius:5px;padding:4px 6px;font:inherit}
.row input[type=color]{width:42px;height:26px;padding:0;border:1px solid var(--line);background:none}
#list .item{display:flex;align-items:center;gap:6px;padding:4px 8px;border:1px solid transparent;border-radius:6px;cursor:pointer}
#list .item:hover{background:#252835} #list .item.sel{border-color:var(--acc);background:#252835}
#list .item span{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#list .item button{padding:0 6px}
.btns{display:flex;gap:6px;flex-wrap:wrap}
</style></head><body>
<header>
  <h1>SmatCool Studio</h1>
  <button data-add="text">+ Text</button><button data-add="bar">+ Bar</button><button data-add="gauge">+ Gauge</button>
  <button data-add="graph">+ Graph</button><button data-add="rect">+ Box</button>
  <button id="addimg">+ Image / GIF</button><input id="filepick" type="file" accept="image/png,image/jpeg,image/gif,image/webp" hidden>
  <button id="reset" class="danger">Reset layout</button>
  <span id="status">...</span>
</header>
<main>
  <div id="left">
    <div id="stage"><img id="prev" alt=""><div id="overlay"></div></div>
    <div class="hint">Drag a box to move it, drag the blue corner to resize. Arrow keys nudge (Shift = 10 px), Delete removes. The screen only accepts whole frames (about 2-3 per second), so GIFs play at that rate at best.</div>
    <div><h2>Live values &mdash; click to insert into a selected text widget</h2><div id="vars"></div></div>
  </div>
  <aside>
    <section><h2>Screen</h2><div id="globals"></div></section>
    <section><h2>Widgets (top = drawn first)</h2><div id="list"></div></section>
    <section><h2 id="seltitle">Selected widget</h2><div id="fields"><div class="hint">Nothing selected.</div></div></section>
  </aside>
</main>
<script>
const $ = s => document.querySelector(s);
let S, L, V = {}, assets = [], sel = null, scale = 1, saveT = null, drag = null, loading = false;

async function jget(u) { const r = await fetch(u); return r.json(); }

async function init() {
  S = await jget('/api/schema');
  L = await jget('/api/layout');
  assets = (await jget('/api/assets')).files;
  rebuildAll();
  setInterval(refreshPreview, 1000);
  setInterval(pollVars, 1000);
  setInterval(pollStatus, 2000);
  pollVars(); pollStatus(); refreshPreview();
  window.addEventListener('resize', () => { computeScale(); buildStage(); });
}

function computeScale() { scale = Math.min(2, Math.max(0.4, (window.innerWidth - 420) / L.width)); }

function rebuildAll() { computeScale(); buildStage(); buildGlobals(); buildList(); buildFields(); }

function buildStage() {
  const st = $('#stage');
  st.style.width = (L.width * scale) + 'px';
  st.style.height = (L.height * scale) + 'px';
  buildBoxes();
}

function placeBox(b, w) {
  b.style.left = (w.x * scale) + 'px'; b.style.top = (w.y * scale) + 'px';
  b.style.width = (w.w * scale) + 'px'; b.style.height = (w.h * scale) + 'px';
}

function buildBoxes() {
  const ov = $('#overlay'); ov.innerHTML = '';
  L.widgets.forEach(w => {
    const b = document.createElement('div');
    b.className = 'box' + (w.id === sel ? ' sel' : '');
    b.dataset.id = w.id;
    b.title = w.type + ' #' + w.id;
    placeBox(b, w);
    const h = document.createElement('div'); h.className = 'handle'; b.appendChild(h);
    b.addEventListener('pointerdown', e => startDrag(e, w, e.target === h ? 'resize' : 'move', b));
    ov.appendChild(b);
  });
}

function startDrag(e, w, mode, el) {
  e.preventDefault();
  selectId(w.id);
  el = document.querySelector('.box[data-id="' + w.id + '"]');
  drag = { w, mode, el, sx: e.clientX, sy: e.clientY, ox: w.x, oy: w.y, ow: w.w, oh: w.h };
}
document.addEventListener('pointermove', e => {
  if (!drag) return;
  const dx = (e.clientX - drag.sx) / scale, dy = (e.clientY - drag.sy) / scale, w = drag.w;
  if (drag.mode === 'move') { w.x = Math.round(drag.ox + dx); w.y = Math.round(drag.oy + dy); }
  else { w.w = Math.max(4, Math.round(drag.ow + dx)); w.h = Math.max(4, Math.round(drag.oh + dy)); }
  placeBox(drag.el, w); syncCommon(); scheduleSave();
});
document.addEventListener('pointerup', () => { drag = null; });

document.addEventListener('keydown', e => {
  const t = e.target.tagName;
  if (sel === null || t === 'INPUT' || t === 'SELECT' || t === 'TEXTAREA') return;
  const w = L.widgets.find(x => x.id === sel); if (!w) return;
  const step = e.shiftKey ? 10 : 1;
  if (e.key === 'ArrowLeft') w.x -= step; else if (e.key === 'ArrowRight') w.x += step;
  else if (e.key === 'ArrowUp') w.y -= step; else if (e.key === 'ArrowDown') w.y += step;
  else if (e.key === 'Delete' || e.key === 'Backspace') { removeWidget(w.id); e.preventDefault(); return; }
  else return;
  e.preventDefault();
  const b = document.querySelector('.box[data-id="' + w.id + '"]'); if (b) placeBox(b, w);
  syncCommon(); scheduleSave();
});

function scheduleSave() {
  clearTimeout(saveT);
  saveT = setTimeout(async () => {
    await fetch('/api/layout', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(L) });
    refreshPreview();
  }, 120);
}

function refreshPreview() {
  if (loading) return;
  loading = true;
  const im = new Image();
  im.onload = () => { $('#prev').src = im.src; loading = false; };
  im.onerror = () => { loading = false; };
  im.src = '/preview.png?' + Date.now();
}

async function pollVars() {
  try { V = await jget('/api/vars'); } catch (e) { return; }
  const box = $('#vars'); box.innerHTML = '';
  Object.keys(V).forEach(k => {
    const c = document.createElement('span'); c.className = 'chip';
    const v = V[k]; c.textContent = '{' + k + '} ' + (typeof v === 'number' ? v.toFixed(1) : v);
    c.onclick = () => insertVar(k);
    box.appendChild(c);
  });
}
async function pollStatus() {
  try {
    const s = await jget('/api/status'); const el = $('#status');
    el.textContent = 'screen: ' + s.device + (s.blit_ms ? ' (' + s.blit_ms + ' ms/frame)' : '') + (s.error ? ' - ' + s.error : '');
    el.className = s.device === 'connected' ? 'ok' : (s.device === 'disabled' ? '' : 'bad');
  } catch (e) {}
}

function insertVar(k) {
  const w = L.widgets.find(x => x.id === sel);
  if (!w || w.type !== 'text') return;
  const spec = ['time', 'time_hm', 'date'].includes(k) ? '' : ':.0f';
  w.text += '{' + k + spec + '}';
  buildFields(); scheduleSave();
}

/* ---- panel building ---- */
function el(tag, props, kids) {
  const e = document.createElement(tag); Object.assign(e, props || {});
  (kids || []).forEach(k => e.appendChild(k)); return e;
}
function row(label, input) { return el('div', { className: 'row' }, [el('label', { textContent: label }), input]); }

function hexOk(v) { return /^#[0-9a-fA-F]{6}$/.test(v) ? v : '#000000'; }

function makeInput(kind, obj, key, onChange) {
  if (kind === 'int' || kind === 'num') {
    const i = el('input', { type: 'number', value: obj[key], step: kind === 'int' ? 1 : 'any' });
    i.dataset.key = key;
    i.oninput = () => { const v = parseFloat(i.value); if (!isNaN(v)) { obj[key] = kind === 'int' ? Math.round(v) : v; onChange(); } };
    return i;
  }
  if (kind === 'str') {
    const i = el('input', { type: 'text', value: obj[key] });
    i.dataset.key = key;
    i.oninput = () => { obj[key] = i.value; onChange(); };
    return i;
  }
  if (kind === 'color') {
    const c = el('input', { type: 'color', value: hexOk(obj[key]) });
    c.style.opacity = obj[key] === '' ? 0.35 : 1;
    c.oninput = () => { obj[key] = c.value; c.style.opacity = 1; onChange(); };
    const none = el('button', { textContent: 'none', title: 'no fill' });
    none.onclick = () => { obj[key] = ''; c.style.opacity = 0.35; onChange(); };
    return el('div', { style: 'display:flex;gap:6px;flex:1' }, [c, none]);
  }
  let opts = kind;
  if (kind === 'source') opts = S.numeric;
  if (kind === 'asset') opts = [''].concat(assets);
  const s = el('select');
  opts.forEach(o => s.appendChild(el('option', { value: o, textContent: o === '' ? '(none)' : String(o), selected: String(obj[key]) === String(o) })));
  const isNum = typeof opts[0] === 'number';
  s.onchange = () => { obj[key] = isNum ? Number(s.value) : s.value; onChange(); };
  if (kind === 'asset') {
    const up = el('button', { textContent: 'Upload...' });
    up.onclick = () => pickFile(async name => { obj[key] = name; buildFields(); scheduleSave(); });
    return el('div', { style: 'display:flex;gap:6px;flex:1' }, [s, up]);
  }
  return s;
}

function buildGlobals() {
  const g = $('#globals'); g.innerHTML = '';
  const rebuild = () => { computeScale(); buildStage(); scheduleSave(); };
  g.appendChild(row('Width', makeInput('int', L, 'width', rebuild)));
  g.appendChild(row('Height', makeInput('int', L, 'height', rebuild)));
  const rot = makeInput([0, 180], L, 'rotate', scheduleSave);
  g.appendChild(row('Rotate', rot));
  g.appendChild(row('Background', makeInput('color', L, 'bg', scheduleSave)));
}

function buildList() {
  const list = $('#list'); list.innerHTML = '';
  L.widgets.forEach((w, i) => {
    const label = w.type + (w.type === 'text' ? ': ' + w.text : (w.source ? ' (' + w.source + ')' : (w.file ? ': ' + w.file : '')));
    const item = el('div', { className: 'item' + (w.id === sel ? ' sel' : '') }, [el('span', { textContent: label })]);
    const mk = (t, title, fn) => { const b = el('button', { textContent: t, title }); b.onclick = ev => { ev.stopPropagation(); fn(); }; return b; };
    item.appendChild(mk('↑', 'draw later (in front)', () => moveWidget(i, 1)));
    item.appendChild(mk('↓', 'draw earlier (behind)', () => moveWidget(i, -1)));
    item.onclick = () => selectId(w.id);
    list.appendChild(item);
  });
  if (!L.widgets.length) list.appendChild(el('div', { className: 'hint', textContent: 'Empty. Add something with the buttons on top.' }));
}

function buildFields() {
  const f = $('#fields'); f.innerHTML = '';
  const w = L.widgets.find(x => x.id === sel);
  $('#seltitle').textContent = w ? 'Selected: ' + w.type + ' #' + w.id : 'Selected widget';
  if (!w) { f.appendChild(el('div', { className: 'hint', textContent: 'Nothing selected.' })); return; }
  const onChange = () => { const b = document.querySelector('.box[data-id="' + w.id + '"]'); if (b) placeBox(b, w); scheduleSave(); };
  [['x', 'X'], ['y', 'Y'], ['w', 'Width'], ['h', 'Height']].forEach(([k, lab]) => f.appendChild(row(lab, makeInput('int', w, k, onChange))));
  S.types[w.type].forEach(([k, kind]) => f.appendChild(row(k, makeInput(kind, w, k, () => { onChange(); if (k === 'text' || k === 'source' || k === 'file') buildList(); }))));
  const bar = el('div', { className: 'btns' });
  const dup = el('button', { textContent: 'Duplicate' });
  dup.onclick = () => { const c = JSON.parse(JSON.stringify(w)); c.id = nextId(); c.x += 12; c.y += 12; L.widgets.push(c); selectId(c.id); buildBoxes(); scheduleSave(); };
  const del = el('button', { textContent: 'Delete', className: 'danger' });
  del.onclick = () => removeWidget(w.id);
  bar.appendChild(dup); bar.appendChild(del); f.appendChild(el('div', { style: 'margin-top:10px' }, [bar]));
}

function syncCommon() {
  // keep the X / Y / Width / Height boxes in step while dragging
  const w = L.widgets.find(x => x.id === sel); if (!w) return;
  ['x', 'y', 'w', 'h'].forEach(k => {
    const i = document.querySelector('#fields input[data-key="' + k + '"]');
    if (i && document.activeElement !== i) i.value = w[k];
  });
}

function nextId() { return Math.max(0, ...L.widgets.map(w => w.id)) + 1; }

function selectId(id) {
  sel = id;
  document.querySelectorAll('.box').forEach(b => b.classList.toggle('sel', Number(b.dataset.id) === id));
  buildList(); buildFields();
}

function moveWidget(i, d) {
  const j = i + d; if (j < 0 || j >= L.widgets.length) return;
  [L.widgets[i], L.widgets[j]] = [L.widgets[j], L.widgets[i]];
  buildList(); buildBoxes(); scheduleSave();
}

function removeWidget(id) {
  L.widgets = L.widgets.filter(w => w.id !== id);
  sel = null; buildList(); buildFields(); buildBoxes(); scheduleSave();
}

function addWidget(type, extra) {
  const id = nextId(), box = S.boxes[type];
  const w = { id, type, x: 20, y: 20, w: box[0], h: box[1] };
  S.types[type].forEach(([k, kind, def]) => { w[k] = def; });
  Object.assign(w, extra || {});
  L.widgets.push(w);
  buildBoxes(); selectId(id); scheduleSave();
}

async function uploadFile(file) {
  const r = await fetch('/api/upload?name=' + encodeURIComponent(file.name), { method: 'POST', body: file });
  if (!r.ok) { alert(await r.text()); return null; }
  const j = await r.json();
  assets = (await jget('/api/assets')).files;
  return j.name;
}
function pickFile(cb) {
  const p = $('#filepick'); p.value = '';
  p.onchange = async () => { if (p.files[0]) { const n = await uploadFile(p.files[0]); if (n) cb(n); } };
  p.click();
}

document.querySelectorAll('[data-add]').forEach(b => b.onclick = () => addWidget(b.dataset.add));
$('#addimg').onclick = () => pickFile(name => addWidget('image', { file: name, x: 0, y: 0, w: L.width, h: L.height }));
$('#reset').onclick = async () => {
  if (!confirm('Reset to the default CPU / RAM / TEMP layout? Uploaded images stay in the library.')) return;
  L = await jget('/api/default'); sel = null; rebuildAll(); scheduleSave();
};

init();
</script></body></html>
"""

if __name__ == "__main__":
    main()
