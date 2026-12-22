"""Installs and updates the firmware of the CYD over USB.

update():  a CYD that already runs firmware 2.x gets the new one through the normal serial
           link (the running firmware writes it), so no button has to be held.
install(): first installation, or coming from 1.x: writes a complete flash image (bootloader +
           partitions + app, built into pc/firmware/ by installer/build.py) with esptool. Many
           CYDs only enter this mode while their BOOT button is held.
"""

import contextlib
import hashlib
import io
import time

import serial.tools.list_ports

import streamdeck as sd

FIRMWARES = [
    ("cyd", "CYD with 1 micro-USB port (most common)"),
    ("cyd2usb", "CYD with 2 ports (micro-USB + USB-C)"),
]
BLOCK = 4096
CONNECT_ATTEMPTS = 25  # about 40 s to find and hold the BOOT button


def image_path(variant):
    """Complete flash image, for a first installation."""
    return sd.RES_DIR / "firmware" / f"streamdeck-{variant}.bin"


def app_path(variant):
    """Only the application, to update a CYD that already runs 2.x."""
    return sd.RES_DIR / "firmware" / f"app-{variant}.bin"


def ports():
    """[(device, description, looks_like_cyd)] of the serial ports, CYD-like first."""
    out = [(p.device, p.description, sd.is_cyd_port(p)) for p in serial.tools.list_ports.comports()]
    return sorted(out, key=lambda p: (not p[2], p[0]))


def update(port, log):
    """Sends the new firmware to a running 2.x. True = done, False = failed, None = not a 2.x."""
    try:
        link = sd.SerialLink(port)
    except Exception as e:
        log(f"Could not open {port}: {e}")
        return False
    try:
        board = None
        end = time.time() + 4
        while board is None and time.time() < end:
            link.write(b"\n?\n")
            stop = time.time() + 0.5
            while time.time() < stop:
                line = link.readline() or ""
                if line.startswith("H|streamdeck|") and line.count("|") >= 4:
                    board = line.split("|")[3]
                    break
        if board is None:
            return None
        path = app_path(board)
        if not path.exists():
            log(f"Firmware file not found: {path}")
            return False
        data = path.read_bytes()
        log(f"Updating the CYD ({len(data) // 1024} KB)...")
        link.write(f"U|{len(data)}|{hashlib.md5(data).hexdigest()}\n".encode())
        sent, limit = 0, time.time() + 15
        while time.time() < limit:
            line = link.readline()
            if not line or not line.startswith("U|"):
                continue
            answer = line[2:]
            if answer == "ok":
                log("(100 %)")
                return True
            if answer == "error":
                log("The CYD refused the update; it keeps the firmware it had.")
                return False
            if answer.isdigit() and int(answer) == sent:
                limit = time.time() + 15
                if sent < len(data):
                    if sent % (BLOCK * 8) == 0:
                        log(f"({100 * sent // len(data)} %)")
                    link.write(data[sent:sent + BLOCK])
                    sent = min(len(data), sent + BLOCK)
        log("The CYD stopped answering.")
        return False
    except sd.LinkError as e:
        log(f"Error: {e}")
        return False
    finally:
        link.close()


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


def install(port, variant, log):
    """Writes the complete image with esptool. log(str) receives the progress. True on success."""
    import esptool

    path = image_path(variant)
    if not path.exists():
        log(f"Firmware file not found: {path}")
        return False
    w = _LogWriter(log)
    args = ["--chip", "esp32", "--port", port, "--baud", "921600", "--connect-attempts", str(CONNECT_ATTEMPTS),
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
