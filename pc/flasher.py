"""Flashes the Stream Deck firmware onto a CYD over USB (uses esptool).

The firmware images are complete flash images (bootloader + partitions + app)
built by build.py into pc/firmware/, so they are written at address 0x0.
"""

import contextlib
import io

import serial.tools.list_ports

import streamdeck as sd

FIRMWARES = [
    ("cyd", "CYD with 1 micro-USB port (most common)", "streamdeck-cyd.bin"),
    ("cyd2usb", "CYD with 2 ports (micro-USB + USB-C)", "streamdeck-cyd2usb.bin"),
]


def firmware_path(variant):
    name = dict((v, f) for v, _, f in FIRMWARES)[variant]
    return sd.RES_DIR / "firmware" / name


def ports():
    """[(device, description, looks_like_cyd)] of the serial ports, CYD-like first."""
    out = [(p.device, p.description, p.vid in sd.KNOWN_VIDS) for p in serial.tools.list_ports.comports()]
    return sorted(out, key=lambda p: (not p[2], p[0]))


class _LogWriter(io.TextIOBase):
    """File-like object that forwards esptool's output, line by line, to a callback."""

    def __init__(self, log):
        self.log = log
        self.buf = ""

    def write(self, s):
        self.buf += s
        while True:
            cut = min((i for i in (self.buf.find("\n"), self.buf.find("\r")) if i >= 0), default=-1)
            if cut < 0:
                break
            line, self.buf = self.buf[:cut], self.buf[cut + 1:]
            if line.strip():
                self.log(line.rstrip())
        return len(s)

    def isatty(self):
        return False


def flash(port, variant, log):
    """Writes the firmware. log(str) receives the progress. Returns True on success."""
    import esptool

    path = firmware_path(variant)
    if not path.exists():
        log(f"Firmware file not found: {path}")
        return False
    w = _LogWriter(log)
    args = ["--chip", "esp32", "--port", port, "--baud", "921600",
            "write-flash", "--flash-mode", "dio", "0x0", str(path)]
    try:
        with contextlib.redirect_stdout(w), contextlib.redirect_stderr(w):
            esptool.main(args)
        return True
    except SystemExit as e:
        return e.code in (0, None)
    except Exception as e:
        log(f"Error: {e}")
        return False
    finally:
        if w.buf.strip():
            log(w.buf.strip())
