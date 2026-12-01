"""Stream Deck CYD - PC app (Windows).

Connects to the CYD over USB or Bluetooth LE, sends the layout from
config.json and runs the action of every button you touch. Edit config.json
(or use editor.py) while it runs: it reloads by itself and updates the screen.

Usage:
    python streamdeck.py               # uses config.json next to this file
    python streamdeck.py --list-ports  # show the serial ports found
"""

import argparse
import asyncio
import ctypes
import json
import logging
import os
import queue
import subprocess
import sys
import threading
import time
import unicodedata
from pathlib import Path

import serial
import serial.tools.list_ports

try:
    from ctypes import POINTER, cast

    from comtypes import CLSCTX_ALL
    from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume

    HAVE_PYCAW = True
except Exception:  # optional: without pycaw only the microphone button does not work
    HAVE_PYCAW = False

try:
    from bleak import BleakClient, BleakScanner

    HAVE_BLEAK = True
except Exception:  # optional: without bleak only USB works
    HAVE_BLEAK = False

import live

try:
    import icons

    HAVE_ICONS = True
except Exception:  # without Pillow the buttons are text only
    HAVE_ICONS = False

APP_VERSION = "1.0.1"
FROZEN = getattr(sys, "frozen", False)  # running from the installed .exe (PyInstaller)
BASE_DIR = Path(sys.executable).parent if FROZEN else Path(__file__).resolve().parent
RES_DIR = Path(getattr(sys, "_MEIPASS", BASE_DIR))  # files bundled with the app
# Installed: settings live in %APPDATA% (Program Files is read-only). From source: next to the code.
DATA_DIR = Path(os.environ.get("APPDATA", BASE_DIR)) / "StreamDeckCYD" if FROZEN else BASE_DIR


def default_config_path():
    """config.json in DATA_DIR, created from default_config.json on first run."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    path = DATA_DIR / "config.json"
    if not path.exists():
        path.write_bytes((RES_DIR / "default_config.json").read_bytes())
    return path
PER_PAGE = 12
MAX_PAGES = 8
BAUD = 460800
# USB-serial chips used on CYD boards, as (VID, PID). Only these are tried automatically,
# so other devices of the same brand (e.g. WCH 1A86:5722) are never touched.
KNOWN_IDS = {
    (0x1A86, 0x7523),  # CH340 (most CYDs)
    (0x1A86, 0x7522),  # CH340K
    (0x1A86, 0x55D4),  # CH9102 (some CYD revisions)
    (0x10C4, 0xEA60),  # CP2102
    (0x0403, 0x6001),  # FTDI
    (0x0403, 0x6015),  # FTDI
}
KNOWN_VIDS = {v for v, _ in KNOWN_IDS}


def is_cyd_port(p):
    return (p.vid, p.pid) in KNOWN_IDS

BLE_NAME = "StreamDeck CYD"
NUS_SERVICE = "6e400001-b5a3-f393-e0a9-e50e24dcca9e"
NUS_RX = "6e400002-b5a3-f393-e0a9-e50e24dcca9e"  # we write here
NUS_TX = "6e400003-b5a3-f393-e0a9-e50e24dcca9e"  # the board notifies here

DISPLAY_DEFAULTS = {"brightness": 100, "dim_after": 60, "off_after": 300}

log = logging.getLogger("streamdeck")


# ---------------------------------------------------------------- keyboard

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002

MEDIA_KEYS = {
    "play_pause": 0xB3,
    "next": 0xB0,
    "prev": 0xB1,
    "stop": 0xB2,
    "vol_up": 0xAF,
    "vol_down": 0xAE,
    "mute": 0xAD,
}

NAMED_KEYS = {
    "ctrl": 0x11, "shift": 0x10, "alt": 0x12, "win": 0x5B,
    "enter": 0x0D, "esc": 0x1B, "space": 0x20, "tab": 0x09,
    "backspace": 0x08, "delete": 0x2E, "insert": 0x2D,
    "home": 0x24, "end": 0x23, "pageup": 0x21, "pagedown": 0x22,
    "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27,
    "printscreen": 0x2C,
}
EXTENDED_VKS = {0x2E, 0x2D, 0x24, 0x23, 0x21, 0x22, 0x26, 0x28, 0x25, 0x27, 0x5B}


def _vk_for(name):
    name = name.strip().lower()
    if name in NAMED_KEYS:
        return NAMED_KEYS[name]
    if len(name) == 1 and name.isalnum():
        return ord(name.upper())
    if name.startswith("f") and name[1:].isdigit() and 1 <= int(name[1:]) <= 24:
        return 0x70 + int(name[1:]) - 1
    raise ValueError(f"unknown key: {name!r}")


def _key(vk, up=False):
    flags = KEYEVENTF_KEYUP if up else 0
    if vk in EXTENDED_VKS or vk in MEDIA_KEYS.values():
        flags |= KEYEVENTF_EXTENDEDKEY
    ctypes.windll.user32.keybd_event(vk, 0, flags, 0)


def tap(vk):
    _key(vk)
    _key(vk, up=True)


def send_hotkey(combo):
    """Sends a key combination such as 'ctrl+shift+m'."""
    vks = [_vk_for(k) for k in combo.split("+")]
    for vk in vks:
        _key(vk)
        time.sleep(0.01)
    for vk in reversed(vks):
        _key(vk, up=True)


# ---------------------------------------------------------------- auto clicker

MOUSE_FLAGS = {  # (down, up) for mouse_event
    "left": (0x0002, 0x0004),
    "right": (0x0008, 0x0010),
    "middle": (0x0020, 0x0040),
}
CLICKER_STOP_KEY = 0x77  # F8 stops every running clicker
CLICKER_DEFAULTS = {"mode": "toggle", "cps": 10, "count": 50, "mouse": "left", "delay": 0}


class AutoClicker:
    """Clicks in a background thread.

    Button fields: mode ("toggle" = until stopped, "count" = a fixed number of
    clicks), cps (clicks per second), count, mouse (left/right/middle),
    delay (seconds before starting), position ([x, y] or missing = wherever
    the mouse is). Stops when done, on stop(), or when F8 is pressed.
    """

    def __init__(self, btn, on_done=None):
        self.cfg = {**CLICKER_DEFAULTS, **btn}
        self.on_done = on_done
        self.clicks = 0
        self.done = False
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True, name="autoclicker")
        self.thread.start()

    @property
    def running(self):
        return not self.done

    def stop(self):
        self._stop.set()

    def _run(self):
        user32 = ctypes.windll.user32
        c = self.cfg
        try:
            interval = 1.0 / max(0.2, min(100.0, float(c["cps"])))
            count = max(1, int(c["count"])) if c["mode"] == "count" else None
            down, up = MOUSE_FLAGS.get(c["mouse"], MOUSE_FLAGS["left"])
            pos = c.get("position")
            if self._stop.wait(max(0.0, float(c["delay"]))):
                return
            next_t = time.perf_counter()
            while not self._stop.is_set():
                if user32.GetAsyncKeyState(CLICKER_STOP_KEY) & 0x8000:
                    log.info("auto clicker stopped with F8")
                    break
                if pos:
                    user32.SetCursorPos(int(pos[0]), int(pos[1]))
                user32.mouse_event(down, 0, 0, 0, 0)
                user32.mouse_event(up, 0, 0, 0, 0)
                self.clicks += 1
                if count and self.clicks >= count:
                    break
                next_t += interval
                wait = next_t - time.perf_counter()
                if wait > 0:
                    self._stop.wait(wait)
                else:
                    next_t = time.perf_counter()  # fell behind: do not burst
        finally:
            self.done = True
            log.info("auto clicker done: %d clicks", self.clicks)
            if self.on_done:
                self.on_done()


# ---------------------------------------------------------------- microphone

_tls = threading.local()


def _mic_volume():
    """Endpoint volume of the default microphone, kept per thread and refreshed every 30 s.

    Creating COM objects every second and letting the garbage collector release them later
    (possibly from another thread) can crash the process, so the object is reused."""
    cached = getattr(_tls, "mic", None)
    if cached and time.time() - cached[0] < 30:
        return cached[2]
    _tls.mic = None  # drop the old one here, in its own thread
    if not HAVE_PYCAW:
        raise RuntimeError("install pycaw: pip install -r requirements.txt")
    dev = AudioUtilities.GetMicrophone()
    if dev is None:
        raise RuntimeError("no microphone found")
    # newer pycaw exposes EndpointVolume directly; older versions need Activate
    vol = getattr(dev, "EndpointVolume", None)
    if vol is None:
        iface = dev.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
        vol = cast(iface, POINTER(IAudioEndpointVolume))
    _tls.mic = (time.time(), dev, vol)
    return vol


def mic_is_muted():
    try:
        return bool(_mic_volume().GetMute())
    except Exception:
        return None


def mic_toggle():
    vol = _mic_volume()
    vol.SetMute(0 if vol.GetMute() else 1, None)


# ---------------------------------------------------------------- config

def load_config(path):
    with open(path, encoding="utf-8") as f:
        cfg = json.load(f)
    pages = cfg.get("pages", [])
    if not pages:
        raise ValueError("config.json needs at least one page in 'pages'")
    if len(pages) > MAX_PAGES:
        log.warning("at most %d pages; the extra ones were ignored", MAX_PAGES)
        cfg["pages"] = pages[:MAX_PAGES]
    for p in cfg["pages"]:
        if len(p.get("buttons", [])) > PER_PAGE:
            log.warning("page %r has more than %d buttons; extras ignored", p.get("name"), PER_PAGE)
            p["buttons"] = p["buttons"][:PER_PAGE]
    return cfg


def display_settings(cfg):
    d = dict(DISPLAY_DEFAULTS)
    d.update(cfg.get("display") or {})
    return d


def _clean(text, limit):
    """Text as the CYD shows it: no accents (the board fonts are ASCII),
    no '|' (protocol separator) and '^' instead of line breaks."""
    text = str(text).replace("|", "/").replace("\r", "").replace("\n", "^")
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return text[:limit]


def _color(c):
    c = str(c or "#333333").lstrip("#")
    if len(c) != 6:
        c = "333333"
    return c.upper()


def face(btn, muted=False, running=False):
    """Label and color of a button, taking its state into account
    (mic muted, auto clicker running)."""
    label = btn.get("label", "")
    color = btn.get("color", "#333333")
    if btn.get("action") == "mic_mute" and muted:
        label = btn.get("muted_label", "MIC\nMUTED")
        color = btn.get("muted_color", "#D32F2F")
    if btn.get("action") == "autoclick" and running:
        label = btn.get("running_label", "STOP")
        color = btn.get("running_color", "#D32F2F")
    return label, color


def button_view(btn, muted=False, running=False, info=None):
    """(label, color, meter, album cover) of a button, including live info."""
    label, color = face(btn, muted, running)
    meter = art = None
    if btn.get("action") == "info" and info is not None:
        label, meter, art = info.view(btn.get("info", "clock"))
    return label, color, meter, art


def button_icon(btn, muted=False, page=0, running=False, art=None):
    """(hash, w, h, bytes) of the icon as it goes to the CYD, or None.
    A button with "show_label": false gets a big icon and no text."""
    if not HAVE_ICONS:
        return None
    _, color = face(btn, muted, running)
    size = icons.SMALL if btn.get("show_label", True) else icons.BIG
    try:
        return icons.device_icon(btn, color, size, muted, page, running, art)
    except Exception as e:
        log.warning("icon of button %r failed: %s", btn.get("label"), e)
        return None


# ---------------------------------------------------------------- links

class LinkError(Exception):
    pass


class SerialLink:
    kind = "USB"

    def __init__(self, port):
        self.name = port
        ser = serial.Serial()
        ser.port = port
        ser.baudrate = BAUD
        ser.timeout = 0.05
        # Keep DTR/RTS low so the board does not reset or get stuck in the bootloader
        ser.dtr = False
        ser.rts = False
        ser.open()
        self.ser = ser

    def write(self, data):
        try:
            self.ser.write(data)
        except serial.SerialException as e:
            raise LinkError(str(e)) from e

    def readline(self):
        try:
            raw = self.ser.readline()
        except serial.SerialException as e:
            raise LinkError(str(e)) from e
        return raw.decode("utf-8", "replace").strip() if raw else None

    def close(self):
        try:
            self.ser.close()
        except Exception:
            pass


class BleLink:
    """Nordic UART Service over Bluetooth LE (bleak runs on its own asyncio thread)."""

    kind = "Bluetooth"
    _loop = None

    @classmethod
    def loop(cls):
        if cls._loop is None:
            cls._loop = asyncio.new_event_loop()
            threading.Thread(target=cls._loop.run_forever, daemon=True, name="ble").start()
        return cls._loop

    @classmethod
    def _run(cls, coro, timeout):
        return asyncio.run_coroutine_threadsafe(coro, cls.loop()).result(timeout)

    @classmethod
    def find(cls, name, timeout=5.0):
        def match(dev, adv):
            uuids = [u.lower() for u in (adv.service_uuids or [])]
            return NUS_SERVICE in uuids and (dev.name or adv.local_name or "") == name
        return cls._run(BleakScanner.find_device_by_filter(match, timeout=timeout), timeout + 5)

    def __init__(self, device):
        self.name = device.name or device.address
        self.lines = queue.Queue()
        self.buf = b""
        self.connected = False
        self.chunk = 20
        self.client = None
        self._run(self._connect(device), 30)

    async def _connect(self, device):
        self.client = BleakClient(device, disconnected_callback=self._on_disconnect)
        await self.client.connect()
        await self.client.start_notify(NUS_TX, self._on_notify)
        self.chunk = max(20, min(240, (self.client.mtu_size or 23) - 3))
        self.connected = True

    def _on_disconnect(self, client):
        self.connected = False

    def _on_notify(self, _char, data):
        self.buf += bytes(data)
        while b"\n" in self.buf:
            line, _, self.buf = self.buf.partition(b"\n")
            self.lines.put(line.decode("utf-8", "replace").strip())

    async def _write(self, data):
        for i in range(0, len(data), self.chunk):
            # with response = the board acknowledges every chunk (flow control)
            await self.client.write_gatt_char(NUS_RX, data[i:i + self.chunk], response=True)

    def write(self, data):
        if not self.connected:
            raise LinkError("Bluetooth disconnected")
        try:
            self._run(self._write(data), 120)
        except Exception as e:
            raise LinkError(f"Bluetooth write failed: {e}") from e

    def readline(self):
        try:
            return self.lines.get(timeout=0.05)
        except queue.Empty:
            if not self.connected:
                raise LinkError("Bluetooth disconnected")
            return None

    def close(self):
        if self.client:
            try:
                self._run(self.client.disconnect(), 10)
            except Exception:
                pass
        self.connected = False


# ---------------------------------------------------------------- app

class StreamDeck:
    def __init__(self, config_path, port_override=None):
        self.config_path = Path(config_path)
        self.port_override = port_override
        self.cfg = load_config(self.config_path)
        self.cfg_mtime = self.config_path.stat().st_mtime
        self.link = None
        self.mic_muted = None
        self.icon_data = {}  # hash -> (hash, w, h, bytes) of the icons computed so far
        self.clickers = {}  # (page, index) -> AutoClicker
        self.info = live.LiveInfo()
        self.live_sent = {}  # (page, index) -> what the CYD shows now, to send only changes
        self.device_page = 0  # page shown on the CYD (it reports changes with S|page)
        self.last_fg = None  # app in focus, for automatic page switching
        self.auto_page = None  # page we switched to automatically
        self.auto_return = None  # page to go back to when the app loses focus
        self.clickers_changed = threading.Event()
        self.stop = threading.Event()
        self.hold = False  # True = let go of the CYD (e.g. while flashing its firmware)
        self.usb_failed = set()  # CYD-like ports that did not answer (not retried while on Bluetooth)
        self.connected = False
        self.status = "Starting..."  # shown in the editor

    # ---- connection

    def find_ports(self):
        """Serial ports to try: the one set in the config, or every CYD-like port
        (the last one that worked first)."""
        wanted = self.port_override or self.cfg.get("port", "auto")
        if wanted and wanted.lower() != "auto":
            return [wanted]
        ports = [p.device for p in serial.tools.list_ports.comports() if is_cyd_port(p)]
        last = getattr(self, "last_port", None)
        return sorted(ports, key=lambda d: d != last)

    def handshake(self, link, seconds):
        deadline = time.time() + seconds
        next_ping = 0
        while time.time() < deadline and not self.stop.is_set():
            if time.time() >= next_ping:
                link.write(b"?\n")
                next_ping = time.time() + 0.7
            line = link.readline()
            if line and line.startswith("H|streamdeck"):
                return True
        return False

    def try_usb(self):
        for port in self.find_ports():
            link = self.try_usb_port(port)
            if link:
                self.last_port = port
                return link
            if self.stop.is_set():
                break
        return None

    def try_usb_port(self, port):
        self.status = f"Looking for the CYD on {port}..."
        try:
            link = SerialLink(port)
        except serial.SerialException as e:
            busy = "denied" in str(e).lower() or "negado" in str(e).lower()
            self.status = f"{port} is in use by another program" if busy else f"Could not open {port}"
            return None
        if self.handshake(link, 4):
            self.usb_failed.discard(port)
            return link
        self.usb_failed.add(port)
        link.close()
        self.status = f"{port} did not answer - is the firmware flashed?"
        return None

    def try_ble(self):
        if not HAVE_BLEAK:
            self.status = "Bluetooth needs bleak: pip install -r requirements.txt"
            return None
        name = self.cfg.get("ble_name", BLE_NAME)
        self.status = f"Looking for \"{name}\" over Bluetooth..."
        try:
            dev = BleLink.find(name)
            if not dev:
                return None
            self.status = "Connecting over Bluetooth..."
            link = BleLink(dev)
        except Exception as e:
            log.info("bluetooth: %s", e)
            return None
        if self.handshake(link, 6):
            return link
        link.close()
        return None

    def connect(self):
        mode = self.cfg.get("connection", "auto")
        link = None
        if mode in ("auto", "usb"):
            link = self.try_usb()
        if link is None and mode in ("auto", "ble") and not self.stop.is_set():
            link = self.try_ble()
        if link is None:
            if self.status.startswith(("Looking", "Connecting", "Starting")):
                self.status = {"usb": "CYD not found - plug in the USB cable",
                               "ble": "CYD not found over Bluetooth - is it on?"}.get(
                    mode, "CYD not found - plug in the USB cable or turn it on")
            return False
        self.link = link
        log.info("CYD connected via %s (%s)", link.kind, link.name)
        self.send_display()
        self.send_layout()
        self.connected = True
        self.status = f"CYD connected via {link.kind} ({link.name})"
        return True

    def close(self):
        self.connected = False
        self.stop_clickers()  # safety: never leave a clicker running without a way to stop it
        if self.link:
            self.link.close()
        self.link = None

    def send(self, line):
        self.link.write((line + "\n").encode("utf-8", "replace"))

    # ---- layout

    def is_clicking(self, p, i):
        c = self.clickers.get((p, i))
        return bool(c and c.running)

    def stop_clickers(self):
        for c in self.clickers.values():
            c.stop()

    def refresh_clicker_buttons(self):
        for (p, i) in list(self.clickers):
            try:
                btn = self.cfg["pages"][p]["buttons"][i]
            except (IndexError, KeyError):
                btn = None
            if btn:
                self.send_button(p, i, btn)
            if not self.is_clicking(p, i):
                del self.clickers[(p, i)]

    def send_button(self, p, i, btn, out=None, only_if_changed=False):
        running = self.is_clicking(p, i)
        label, color, meter, art = button_view(btn, self.mic_muted, running, self.info)
        icon = button_icon(btn, self.mic_muted, p, running, art)
        icon_hash = ""
        if icon:
            icon_hash = icon[0]
            self.icon_data[icon_hash] = icon
            if not btn.get("show_label", True):
                label = ""
        lines = [f"B|{p}|{i}|{_color(color)}|{icon_hash}|{_clean(label, 31)}"]
        if btn.get("action") == "info":
            lines.append(f"M|{p}|{i}|{-1 if meter is None else int(meter)}")
        if only_if_changed and self.live_sent.get((p, i)) == lines:
            return
        self.live_sent[(p, i)] = lines
        if out is not None:
            out.extend(lines)
        else:
            self.link.write(("\n".join(lines) + "\n").encode("utf-8", "replace"))

    def send_icon(self, icon_hash):
        icon = self.icon_data.get(icon_hash)
        if not icon:
            return
        h, w, hgt, data = icon
        self.link.write(f"I|{h}|{w}|{hgt}|{len(data)}\n".encode() + data)

    def send_display(self):
        d = display_settings(self.cfg)
        self.send(f"L|{int(d['brightness'])}|{int(d['dim_after'])}|{int(d['off_after'])}")

    def send_layout(self):
        """Sends the whole layout in one write (much faster over Bluetooth)."""
        self.mic_muted = mic_is_muted()
        self.live_sent.clear()
        out = ["R"]
        for p, page in enumerate(self.cfg["pages"]):
            out.append(f"P|{p}|{_clean(page.get('name', f'Page {p + 1}'), 23)}")
            for i, btn in enumerate(page.get("buttons", [])):
                if btn:  # null in the JSON = empty slot
                    self.send_button(p, i, btn, out)
        out.append("E")
        self.link.write(("\n".join(out) + "\n").encode("utf-8", "replace"))

    def prefer_usb(self):
        """Automatic mode on Bluetooth: switch to USB as soon as the CYD's cable shows up."""
        if self.cfg.get("connection", "auto") != "auto" or self.link.kind != "Bluetooth":
            return
        ports = set(self.find_ports())
        self.usb_failed &= ports  # a port that was unplugged gets a new chance later
        if ports - self.usb_failed:
            raise LinkError("USB cable connected, switching to USB")

    def update_live(self):
        """Sends the live info buttons of the page on screen, when their content changed."""
        try:
            buttons = self.cfg["pages"][self.device_page].get("buttons", [])
        except IndexError:
            return
        for i, btn in enumerate(buttons):
            if btn and btn.get("action") == "info":
                self.send_button(self.device_page, i, btn, only_if_changed=True)

    def auto_switch(self):
        """Shows the page linked to the app in focus; goes back when it loses focus."""
        if not self.cfg.get("auto_switch", True):
            return
        fg = live.foreground_exe()
        if fg == self.last_fg:
            return  # only act when the focus changes, so manual page changes win
        self.last_fg = fg
        target = None
        for p, page in enumerate(self.cfg["pages"]):
            if fg and fg in [a.lower() for a in page.get("apps", [])]:
                target = p
                break
        if target is not None and target != self.device_page:
            if self.auto_page is None:
                self.auto_return = self.device_page
            self.auto_page = target
            log.info("%s in focus -> page %d", fg, target)
            self.send(f"G|{target}")
        elif target is None and self.auto_page is not None:
            if self.device_page == self.auto_page and self.auto_return is not None:
                self.send(f"G|{self.auto_return}")
            self.auto_page = self.auto_return = None

    def refresh_mic_buttons(self):
        for p, page in enumerate(self.cfg["pages"]):
            for i, btn in enumerate(page.get("buttons", [])):
                if btn and btn.get("action") == "mic_mute":
                    self.send_button(p, i, btn)

    # ---- actions

    def run_action(self, p, i):
        try:
            btn = self.cfg["pages"][p]["buttons"][i]
        except (IndexError, KeyError, TypeError):
            return
        if not btn:
            return
        action = btn.get("action")
        log.info("button %r -> %s", btn.get("label"), action)
        try:
            if action == "media":
                vk = MEDIA_KEYS[btn["key"]]
                for _ in range(int(btn.get("repeat", 1))):
                    tap(vk)
            elif action == "mic_mute":
                mic_toggle()
                self.mic_muted = mic_is_muted()
                self.refresh_mic_buttons()
            elif action == "open":
                self.open_target(btn)
            elif action == "hotkey":
                send_hotkey(btn["keys"])
            elif action == "autoclick":
                key = (p, i)
                if self.is_clicking(p, i):
                    self.clickers[key].stop()  # its on_done refreshes the button
                else:
                    self.clickers[key] = AutoClicker(btn, on_done=self.clickers_changed.set)
                    self.send_button(p, i, btn)
            elif action == "page":
                self.send(f"G|{int(btn['page'])}")
            elif action == "info":
                live.press_info(btn.get("info"), tap, MEDIA_KEYS)
            else:
                raise ValueError(f"unknown action: {action!r}")
        except LinkError:
            raise
        except Exception as e:
            log.error("button %r failed: %s", btn.get("label"), e)
            self.send(f"F|{p}|{i}")

    @staticmethod
    def open_target(btn):
        target = os.path.expandvars(btn["target"])
        args = [os.path.expandvars(a) for a in btn.get("args", [])]
        is_url = "://" in target
        if not is_url and not os.path.exists(target):
            raise FileNotFoundError(f"not found: {target}")
        if args:
            subprocess.Popen([target, *args], cwd=os.path.dirname(target) or None)
        else:
            os.startfile(target)  # works with .exe, .lnk shortcuts and steam:// links

    # ---- main loop

    def check_config_reload(self):
        try:
            mtime = self.config_path.stat().st_mtime
        except OSError:
            return
        if mtime == self.cfg_mtime:
            return
        self.cfg_mtime = mtime
        try:
            self.cfg = load_config(self.config_path)
        except Exception as e:
            log.error("invalid config.json, keeping the previous one: %s", e)
            return
        log.info("config.json reloaded")
        self.stop_clickers()  # buttons may have moved
        self.clickers.clear()
        mode = self.cfg.get("connection", "auto")
        if (mode == "usb" and self.link.kind != "USB") or (mode == "ble" and self.link.kind != "Bluetooth"):
            raise LinkError("connection setting changed, reconnecting")
        port = self.cfg.get("port", "auto")
        if self.link.kind == "USB" and port.lower() != "auto" and port.upper() != self.link.name.upper():
            raise LinkError("USB port setting changed, reconnecting")
        self.send_display()
        self.send_layout()

    def serve(self):
        last_keepalive = last_mic = last_cfg = last_live = last_fg = last_usb = 0
        while not self.stop.is_set():
            if self.hold:
                raise LinkError("released the CYD")
            line = self.link.readline()
            if line:
                if line.startswith("D|"):
                    parts = line.split("|")
                    if len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit():
                        self.run_action(int(parts[1]), int(parts[2]))
                elif line.startswith("N|"):
                    self.send_icon(line[2:].strip())
                elif line.startswith("S|") and line[2:].strip().isdigit():
                    new_page = int(line[2:].strip())
                    if self.auto_page is not None and new_page != self.auto_page:
                        self.auto_page = self.auto_return = None  # changed by hand: stop auto-return
                    self.device_page = new_page
                    self.update_live()
                elif line.startswith("H|streamdeck"):
                    log.info("CYD restarted, sending the layout again")
                    self.send_display()
                    self.send_layout()

            if self.clickers_changed.is_set():
                self.clickers_changed.clear()
                self.refresh_clicker_buttons()

            now = time.time()
            if now - last_keepalive > 2:
                self.send("K")
                last_keepalive = now
            if now - last_mic > 1:
                muted = mic_is_muted()
                if muted != self.mic_muted:
                    self.mic_muted = muted
                    self.refresh_mic_buttons()
                last_mic = now
            if now - last_cfg > 1:
                self.check_config_reload()
                last_cfg = now
            if now - last_live > 1:
                self.update_live()
                last_live = now
            if now - last_fg > 0.5:
                self.auto_switch()
                last_fg = now
            if now - last_usb > 5:
                last_usb = now
                self.prefer_usb()

    def run_forever(self):
        """Connects to and serves the CYD until self.stop is set (can run in a thread)."""
        if threading.current_thread() is not threading.main_thread():
            try:  # pycaw and .lnk shortcuts use COM, which must be initialized per thread
                import comtypes
                comtypes.CoInitialize()
            except Exception:
                pass
        while not self.stop.is_set():
            if self.hold:
                self.status = "Paused (installing firmware)"
                self.stop.wait(0.5)
                continue
            try:
                if self.connect():
                    self.serve()
            except Exception as e:
                if self.connected:
                    log.warning("connection lost: %s", e)
                    self.status = "Connection lost - reconnecting..."
                else:
                    log.debug("connect failed: %s", e)
            self.close()
            # also picks up a new "connection" setting from the editor
            self.check_config_reload_quiet()
            self.stop.wait(2)

    def check_config_reload_quiet(self):
        try:
            mtime = self.config_path.stat().st_mtime
            if mtime != self.cfg_mtime:
                self.cfg = load_config(self.config_path)
                self.cfg_mtime = mtime
        except Exception:
            pass


_crash_file = None


def setup_crash_log():
    """On a hard crash, write where every thread was to crash.log (pythonw shows nothing)."""
    global _crash_file
    import faulthandler
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        _crash_file = open(DATA_DIR / "crash.log", "a", encoding="utf-8")
        _crash_file.write(f"--- started {time.strftime('%Y-%m-%d %H:%M:%S')} (v{APP_VERSION})\n")
        _crash_file.flush()
        faulthandler.enable(_crash_file, all_threads=True)
    except Exception:
        pass


def setup_logging():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    handlers = [logging.FileHandler(DATA_DIR / "streamdeck.log", encoding="utf-8")]
    if sys.stdout is not None:  # pythonw has no console
        handlers.append(logging.StreamHandler(sys.stdout))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s",
                        datefmt="%H:%M:%S", handlers=handlers)


def main():
    ap = argparse.ArgumentParser(description="Stream Deck CYD - PC app (no window)")
    ap.add_argument("--config", default=None)
    ap.add_argument("--port", help="force a serial port, e.g. COM5")
    ap.add_argument("--list-ports", action="store_true")
    args = ap.parse_args()
    setup_logging()
    setup_crash_log()
    try:  # same screen coordinates as the editor (auto clicker fixed points)
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass

    if args.list_ports:
        for p in serial.tools.list_ports.comports():
            tag = "  <- probably the CYD" if is_cyd_port(p) else ""
            print(f"{p.device}: {p.description}{tag}")
        return

    if not HAVE_PYCAW:
        log.warning("pycaw not installed: the microphone button will not work")

    deck = StreamDeck(args.config or default_config_path(), args.port)
    try:
        deck.run_forever()
    except KeyboardInterrupt:
        deck.stop.set()


if __name__ == "__main__":
    main()
