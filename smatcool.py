#!/usr/bin/env python3
"""
smatcool.py - minimal Linux client for the QTKeJi "SmatCool" USB screen (2a55:9990).

Protocol (AX206 / dpf-ax dialect, as documented in DAE51D/turzx-nvtop):
  - bulk OUT 0x01, bulk IN 0x81, interface 0
  - CBW (31 bytes): "USBC", tag, LE32 data_len, flags 0x00, LUN 0x00, CDB len 0x10, 16-byte CDB
  - CDB: cd 00 00 00 00 06 12, x0, y0, x1-1, y1-1 (LE16 each), 1 pad byte
  - data: width*height pixels, RGB565 big-endian
  - CSW (13 bytes) read from 0x81, status byte 0 = OK

Firmware quirks (from the same notes): WHOLE FRAMES ONLY, never send
brightness/GETLCD/flash commands, and never abandon a transfer before the CSW.

Usage:
  python smatcool.py fill 255 0 0          # solid colour test
  python smatcool.py image picture.png     # show an image (scaled to the panel)
  python smatcool.py stats                 # live CPU / RAM / temp display
  python smatcool.py --size 800x480 fill 0 0 255   # if your panel is not 480x320
  python smatcool.py --rotate 180 stats    # if it is upside down

Needs: python-pyusb, python-pillow  (numpy optional, makes it faster)
"""
import argparse
import os
import struct
import sys
import time

import usb.core
import usb.util

VID, PID = 0x2A55, 0x9990
EP_OUT, EP_IN = 0x01, 0x81
IFACE = 0


# --------------------------------------------------------------------------
# device layer
# --------------------------------------------------------------------------
class SmatCool:
    def __init__(self, width=480, height=320):
        self.w, self.h = width, height
        self.dev = usb.core.find(idVendor=VID, idProduct=PID)
        if self.dev is None:
            sys.exit("SmatCool (2a55:9990) not found. Plugged in? udev rule installed?")
        try:
            if self.dev.is_kernel_driver_active(IFACE):
                self.dev.detach_kernel_driver(IFACE)
        except (usb.core.USBError, NotImplementedError):
            pass
        try:
            self.dev.set_configuration()
        except usb.core.USBError:
            pass  # already configured
        usb.util.claim_interface(self.dev, IFACE)
        self._clear_halts()  # the notes say to do this on open

    def close(self):
        usb.util.release_interface(self.dev, IFACE)
        usb.util.dispose_resources(self.dev)

    def _clear_halts(self):
        for ep in (EP_OUT, EP_IN):
            try:
                self.dev.clear_halt(ep)
            except usb.core.USBError:
                pass

    def _recover(self):
        """Wedged after an interrupted transfer: BOT reset, clear halts, port reset."""
        try:
            # mass-storage bulk-only reset (class request 0xFF, interface)
            self.dev.ctrl_transfer(0x21, 0xFF, 0, IFACE, None, 1000)
        except usb.core.USBError:
            pass
        self._clear_halts()
        try:
            self.dev.reset()
        except usb.core.USBError:
            pass
        time.sleep(0.5)
        # after reset the handle may need re-claiming
        try:
            usb.util.claim_interface(self.dev, IFACE)
        except usb.core.USBError:
            pass
        self._clear_halts()

    def _read_csw(self):
        for _ in range(5):  # "sometimes needs a few read attempts"
            try:
                csw = bytes(self.dev.read(EP_IN, 13, timeout=2000))
            except usb.core.USBError:
                time.sleep(0.02)
                continue
            if len(csw) == 13 and csw[:4] == b"USBS":
                return csw[12]
        return None

    def _blit_once(self, rgb565_be):
        x0, y0, x1, y1 = 0, 0, self.w - 1, self.h - 1
        cdb = bytes([0xCD, 0, 0, 0, 0, 0x06, 0x12]) + struct.pack("<HHHH", x0, y0, x1, y1) + b"\x00"
        assert len(cdb) == 16
        cbw = b"USBC" + b"\xde\xad\xbe\xef" + struct.pack("<I", len(rgb565_be)) + b"\x00\x00\x10" + cdb
        assert len(cbw) == 31
        self.dev.write(EP_OUT, cbw, timeout=2000)
        # send pixel data in 16 KiB chunks (libusb splits into 64-byte packets)
        view = memoryview(rgb565_be)
        for off in range(0, len(view), 16384):
            self.dev.write(EP_OUT, view[off:off + 16384], timeout=5000)
        status = self._read_csw()
        if status != 0:
            raise usb.core.USBError("bad or missing CSW (status=%r)" % (status,))

    def blit(self, rgb565_be):
        """Send one full frame. Retries once after a recovery sequence."""
        if len(rgb565_be) != self.w * self.h * 2:
            raise ValueError("frame must be exactly width*height*2 bytes")
        try:
            self._blit_once(rgb565_be)
        except usb.core.USBError as e:
            print("transfer failed (%s), recovering..." % e, file=sys.stderr)
            self._recover()
            self._blit_once(rgb565_be)

    def show(self, img):
        """Show a PIL image (resized to the panel if needed)."""
        self.blit(image_to_rgb565be(img, self.w, self.h))


# --------------------------------------------------------------------------
# image helpers
# --------------------------------------------------------------------------
def image_to_rgb565be(img, w, h):
    img = img.convert("RGB")
    if img.size != (w, h):
        img = img.resize((w, h))
    try:
        import numpy as np
        a = np.asarray(img, dtype=np.uint16)
        v = ((a[..., 0] & 0xF8) << 8) | ((a[..., 1] & 0xFC) << 3) | (a[..., 2] >> 3)
        return v.astype(">u2").tobytes()  # big-endian
    except ImportError:
        out = bytearray()
        for r, g, b in img.getdata():
            out += struct.pack(">H", ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3))
        return bytes(out)


def load_font(size):
    from PIL import ImageFont
    for path in (
        "/usr/share/fonts/TTF/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/dejavu/DejaVuSans.ttf",
    ):
        if os.path.exists(path):
            return ImageFont.truetype(path, size)
    try:
        return ImageFont.load_default(size=size)  # Pillow >= 10.1
    except TypeError:
        return ImageFont.load_default()


# --------------------------------------------------------------------------
# stats screen (no psutil needed)
# --------------------------------------------------------------------------
def read_cpu_times():
    with open("/proc/stat") as f:
        parts = [int(x) for x in f.readline().split()[1:]]
    idle = parts[3] + parts[4]
    return idle, sum(parts)


def read_mem_percent():
    info = {}
    with open("/proc/meminfo") as f:
        for line in f:
            k, v = line.split(":")
            info[k] = int(v.split()[0])
    return 100.0 * (1 - info["MemAvailable"] / info["MemTotal"])


def read_cpu_temp():
    base = "/sys/class/hwmon"
    try:
        for d in sorted(os.listdir(base)):
            try:
                name = open(os.path.join(base, d, "name")).read().strip()
            except OSError:
                continue
            if name in ("k10temp", "coretemp", "zenpower"):
                return int(open(os.path.join(base, d, "temp1_input")).read()) / 1000.0
    except OSError:
        pass
    return None


def draw_stats(w, h, cpu, mem, temp):
    from PIL import Image, ImageDraw
    img = Image.new("RGB", (w, h), (12, 12, 18))
    d = ImageDraw.Draw(img)
    big, small = load_font(h // 8), load_font(h // 14)
    margin = max(24, h // 10)        # space at top, bottom and sides
    side = margin
    rows = 3
    pitch = (h - 2 * margin) // rows  # height of each row
    bar_h = max(10, pitch // 5)

    def bar(i, label, pct, text, colour):
        y = margin + i * pitch
        d.text((side, y), label, font=small, fill=(160, 160, 170))
        d.text((w - side, y - 4), text, font=big, fill=(240, 240, 240), anchor="ra")
        top = y + int(pitch * 0.58)
        d.rounded_rectangle((side, top, w - side, top + bar_h), 6, fill=(40, 40, 52))
        fillw = int((w - 2 * side) * max(0, min(100, pct)) / 100)
        if fillw > 8:
            d.rounded_rectangle((side, top, side + fillw, top + bar_h), 6, fill=colour)

    bar(0, "CPU", cpu, "%d%%" % cpu, (80, 200, 120))
    bar(1, "RAM", mem, "%d%%" % mem, (90, 150, 240))
    if temp is not None:
        bar(2, "TEMP", temp, "%d\u00b0C" % temp, (240, 150, 70))
    return img


def run_stats(dev, rotate):
    idle0, total0 = read_cpu_times()
    while True:
        time.sleep(1.0)
        idle1, total1 = read_cpu_times()
        dt = total1 - total0
        cpu = 100.0 * (1 - (idle1 - idle0) / dt) if dt else 0.0
        idle0, total0 = idle1, total1
        img = draw_stats(dev.w, dev.h, cpu, read_mem_percent(), read_cpu_temp())
        if rotate:
            img = img.rotate(rotate)
        dev.show(img)  # ~0.4 s per frame on this panel


# --------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--size", default="480x320", help="panel resolution, default 480x320")
    ap.add_argument("--rotate", type=int, default=0, choices=(0, 90, 180, 270))
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("fill"); p.add_argument("r", type=int); p.add_argument("g", type=int); p.add_argument("b", type=int)
    p = sub.add_parser("image"); p.add_argument("path")
    sub.add_parser("stats")
    args = ap.parse_args()

    w, h = (int(x) for x in args.size.lower().split("x"))
    dev = SmatCool(w, h)
    try:
        from PIL import Image
        if args.cmd == "fill":
            img = Image.new("RGB", (w, h), (args.r, args.g, args.b))
            dev.show(img.rotate(args.rotate) if args.rotate else img)
        elif args.cmd == "image":
            img = Image.open(args.path)
            dev.show(img.rotate(args.rotate) if args.rotate else img)
        elif args.cmd == "stats":
            run_stats(dev, args.rotate)
    except KeyboardInterrupt:
        pass
    finally:
        dev.close()


if __name__ == "__main__":
    main()
