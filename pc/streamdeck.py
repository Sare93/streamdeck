"""Stream Deck CYD - PC app (Windows).

Connects to the CYD over the USB cable, sends the layout from config.json and
runs the action of every button you touch. Edit config.json (or use editor.py)
while it runs: it reloads by itself and updates the screen.

Usage:
    python streamdeck.py               # uses config.json next to this file
    python streamdeck.py --list-ports  # show the serial ports found
"""

import argparse
import ctypes
import ctypes.wintypes as wt
import json
import logging
import logging.handlers
import os
import queue
import re
import subprocess
import sys
import threading
import time
import unicodedata
import winsound
from collections import namedtuple
from pathlib import Path

import serial
import serial.tools.list_ports

import audio
import comthread
import live

try:
    import icons

    HAVE_ICONS = True
except Exception:  # without Pillow the buttons are text only
    HAVE_ICONS = False

APP_VERSION = "2.0.0"
PROTOCOL = 5  # version the firmware answers with
FIRMWARE_VERSION = "2.0.0"  # FW_VERSION of the firmware that comes with this app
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
MAX_CHANNELS = 5  # sliders on a mixer page
BAUD = 460800  # the USB chip of the CYD loses bytes at 921600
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


def is_cyd_port(p):
    return (p.vid, p.pid) in KNOWN_IDS


DISPLAY_DEFAULTS = {"brightness": 100, "dim_after": 60, "off_after": 300, "idle_clock": True, "dim_level": 25}

# Page types: config name -> letter in the protocol
PAGE_KINDS = {"buttons": "b", "mixer": "m", "player": "p", "monitor": "s"}

SCREEN_BG = (10, 12, 16)  # same colors as the firmware
CARD_BG = (24, 28, 36)
FLAG_HOLD, FLAG_REPEAT, FLAG_VALUE = 1, 2, 4

log = logging.getLogger("streamdeck")


# ---------------------------------------------------------------- keyboard

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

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
    "printscreen": 0x2C, "pause": 0x13, "capslock": 0x14, "plus": 0xBB,
    **{f"num{n}": 0x60 + n for n in range(10)},
}
EXTENDED_VKS = {0x2E, 0x2D, 0x24, 0x23, 0x21, 0x22, 0x26, 0x28, 0x25, 0x27, 0x5B}
_user32 = ctypes.WinDLL("user32", use_last_error=True)
_user32.VkKeyScanW.argtypes = [wt.WCHAR]
_user32.VkKeyScanW.restype = ctypes.c_short


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wt.WORD), ("wScan", wt.WORD), ("dwFlags", wt.DWORD), ("time", wt.DWORD),
                ("dwExtraInfo", ctypes.c_size_t)]


class _INPUT(ctypes.Structure):
    class _U(ctypes.Union):
        _fields_ = [("ki", _KEYBDINPUT), ("pad", ctypes.c_byte * 32)]  # as big as MOUSEINPUT
    _fields_ = [("type", wt.DWORD), ("u", _U)]


def _vk_for(name):
    name = name.strip().lower()
    if name in NAMED_KEYS:
        return NAMED_KEYS[name]
    if len(name) == 1 and name.isascii() and name.isalnum():
        return ord(name.upper())
    if name.startswith("f") and name[1:].isdigit() and 1 <= int(name[1:]) <= 24:
        return 0x70 + int(name[1:]) - 1
    if len(name) == 1:  # punctuation: depends on the keyboard layout
        vk = _user32.VkKeyScanW(name)
        if vk != -1:
            return vk & 0xFF
    raise ValueError(f"unknown key: {name!r}")


def _key(vk, up=False):
    flags = KEYEVENTF_KEYUP if up else 0
    if vk in EXTENDED_VKS or vk in MEDIA_KEYS.values():
        flags |= KEYEVENTF_EXTENDEDKEY
    # games usually read the scan code, not the virtual key
    _user32.keybd_event(vk, _user32.MapVirtualKeyW(vk, 0) & 0xFF, flags, 0)


def tap(vk):
    _key(vk)
    _key(vk, up=True)


def send_hotkey(combo):
    """Sends a key combination such as 'ctrl+shift+m'."""
    vks = [_vk_for(k) for k in combo.split("+")]
    for vk in vks:
        _key(vk)
        time.sleep(0.02)
    for vk in reversed(vks):
        _key(vk, up=True)


def type_text(text):
    """Types a text in the program in focus, whatever the keyboard layout."""
    for ch in text.replace("\r", ""):
        if ch == "\n":
            tap(NAMED_KEYS["enter"])
            continue
        raw = ch.encode("utf-16-le")
        for i in range(0, len(raw), 2):
            unit = int.from_bytes(raw[i:i + 2], "little")
            for flags in (KEYEVENTF_UNICODE, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP):
                inp = _INPUT(type=1)
                inp.u.ki = _KEYBDINPUT(0, unit, flags, 0, 0)
                _user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT))
        time.sleep(0.004)


SYSTEM_COMMANDS = {
    "lock": lambda: _user32.LockWorkStation(),
    "sleep": lambda: ctypes.windll.powrprof.SetSuspendState(0, 0, 0),
    "display_off": lambda: _user32.PostMessageW(0xFFFF, 0x0112, 0xF170, 2),  # SC_MONITORPOWER
    "snip": lambda: send_hotkey("win+shift+s"),
    "desktop": lambda: send_hotkey("win+d"),
    "taskview": lambda: send_hotkey("win+tab"),
    "taskmgr": lambda: subprocess.Popen(["taskmgr.exe"], shell=True),
}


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


def page_type(page):
    t = page.get("type", "buttons")
    return t if t in PAGE_KINDS else "buttons"


def display_settings(cfg):
    d = dict(DISPLAY_DEFAULTS)
    d.update(cfg.get("display") or {})
    return d


_PUNCT = str.maketrans({"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"', "\u2013": "-", "\u2014": "-",
                        "\u00a0": " ", "\u2022": "-", "|": "/", "\r": "", "\n": "^", "\t": " "})


def _clean(text, limit):
    """Text as the CYD shows it: Latin letters with accents (the board fonts have Latin-1),
    no '|' (protocol separator) and '^' instead of line breaks. At most limit bytes in UTF-8."""
    out = ""
    for ch in unicodedata.normalize("NFC", str(text)).translate(_PUNCT):
        cp = ord(ch)
        if 0x20 <= cp < 0x7F or 0xA1 <= cp <= 0xFF and cp != 0xAD or cp == 0x2026:
            out += ch
        else:
            out += unicodedata.normalize("NFKD", ch).encode("ascii", "ignore").decode()
    return out.encode("utf-8")[:limit].decode("utf-8", "ignore")


def all_actions(btn):
    """The action of a button, what it does when held and every step of its multi actions."""
    out = []
    for act in (btn, (btn or {}).get("hold")):
        if act:
            out += [act, *act.get("steps", [])]
    return out


def _color(c):
    c = str(c or "").lstrip("#").upper()
    return c if re.fullmatch(r"[0-9A-F]{6}", c) else "333333"


# ---------------------------------------------------------------- how a button looks

# muted: microphone; running: this button's auto clicker or multi action; timer: seconds left,
# 0 = time is up, None = not running; output: name of the sound output
State = namedtuple("State", "muted running timer output", defaults=(False, False, None, None))
View = namedtuple("View", "label color meter art flags active")


def button_view(btn, st=State(), info=None):
    """Everything about how a button looks right now. active = it shows its "on" state."""
    label = btn.get("label", "")
    color = btn.get("color", "#333333")
    action = btn.get("action")
    meter = art = None
    flags = 0
    active = False
    if action == "mic_mute" and st.muted:
        # the crossed-out microphone alone says it: big icon, no text
        label, color, active = "", btn.get("muted_color", "#D32F2F"), True
    elif action == "autoclick" and st.running:
        label = btn.get("running_label", "STOP")
        color, active = btn.get("running_color", "#D32F2F"), True
    elif action == "timer" and st.timer is not None:
        active = True
        left = int(st.timer + 0.999)
        name = label.replace("\n", " ") or "Timer"
        if left <= 0:
            label = f"{name}\nDone!"
            color = "#D32F2F" if int(time.time()) % 2 else "#F9A825"
        else:
            label = f"{name}\n{left // 60}:{left % 60:02d}"
            meter = 100 * left / max(1, timer_seconds(btn))
        flags |= FLAG_VALUE
    elif action == "audio_out" and st.output:
        label = audio.short_name(st.output)
    elif action == "info" and info is not None:
        label, meter, art = info.view(btn.get("info", "clock"))
        flags |= FLAG_VALUE
    if not btn.get("show_label", True) and action != "info" and not (action == "timer" and active):
        label = ""
    if (btn.get("hold") or {}).get("action"):
        flags |= FLAG_HOLD
    elif action == "media" and btn.get("key") in ("vol_up", "vol_down"):
        flags |= FLAG_REPEAT
    return View(label, color, meter, art, flags, active)


def timer_seconds(btn):
    try:
        return max(1, int(btn.get("seconds", 300)))
    except (TypeError, ValueError):
        return 300


def button_icon(btn, view, page=0):
    """(hash, w, h, bytes) of the icon as it goes to the CYD, or None. No text = big icon."""
    if not HAVE_ICONS:
        return None
    size = icons.SMALL if view.label else icons.BIG
    muted = btn.get("action") == "mic_mute" and view.active
    try:
        return icons.device_icon(btn, view.color, size, muted, page, view.active, view.art)
    except Exception as e:
        log.warning("icon of button %r failed: %s", btn.get("label"), e)
        return None


# ---------------------------------------------------------------- USB link

class LinkError(Exception):
    pass


class SerialLink:
    def __init__(self, port, baud=BAUD):
        self.name = port
        ser = serial.Serial()
        ser.port = port
        ser.baudrate = baud
        ser.timeout = 0.02
        ser.write_timeout = 4
        # Keep DTR/RTS low so the board does not reset or get stuck in the bootloader
        ser.dtr = False
        ser.rts = False
        ser.open()
        ser.set_buffer_size(rx_size=262144)  # the Windows default (4 KB) loses bytes at this speed
        self.ser = ser
        self.buf = b""
        self.lock = threading.Lock()  # actions run in other threads and may also write

    def write(self, data):
        try:
            with self.lock:
                self.ser.write(data)
        except (serial.SerialException, OSError) as e:
            raise LinkError(str(e)) from e

    def readline(self):
        """One line, or None if there is no complete line yet."""
        if b"\n" not in self.buf:
            try:
                self.buf += self.ser.read(self.ser.in_waiting or 1)
            except (serial.SerialException, OSError) as e:
                raise LinkError(str(e)) from e
        line, sep, rest = self.buf.partition(b"\n")
        if not sep:
            return None
        self.buf = rest
        return line.decode("utf-8", "replace").strip()

    def pending(self):
        return b"\n" in self.buf

    def read_exact(self, n, timeout):
        end = time.time() + timeout
        while len(self.buf) < n and time.time() < end:
            self.buf += self.ser.read(self.ser.in_waiting or 1)
        data, self.buf = self.buf[:n], self.buf[n:]
        return data if len(data) == n else None

    def close(self):
        try:
            self.ser.close()
        except Exception:
            pass


# ---------------------------------------------------------------- actions

def open_target(btn):
    target = os.path.expandvars(btn.get("target", ""))
    args = [os.path.expandvars(a) for a in btn.get("args", [])]
    if not target:
        raise ValueError("nothing to open: choose a program")
    if re.match(r"(www\.)?[\w-]+(\.[\w-]+)+(/\S*)?$", target) and not os.path.exists(target):
        target = "https://" + target  # "youtube.com"
    if "://" not in target and not os.path.exists(target):
        raise FileNotFoundError(f"not found: {target}")
    if args:
        subprocess.Popen([target, *args], cwd=os.path.dirname(target) or None)
    else:
        os.startfile(target)  # works with .exe, .lnk shortcuts and steam:// links


def run_basic(btn):
    """Runs an action that needs nothing from the CYD (also used by the editor's Test button)."""
    action = btn.get("action")
    if action == "media":
        for _ in range(int(btn.get("repeat", 1))):
            tap(MEDIA_KEYS[btn["key"]])
    elif action == "mic_mute":
        audio.mic_toggle()
    elif action == "open":
        open_target(btn)
    elif action == "hotkey":
        send_hotkey(btn["keys"])
    elif action == "text":
        type_text(btn.get("text", ""))
        if btn.get("enter"):
            tap(NAMED_KEYS["enter"])
    elif action == "system":
        SYSTEM_COMMANDS[btn["command"]]()
    elif action == "audio_out":
        audio.next_output(btn.get("devices"))
    elif action == "info":
        live.press_info(btn.get("info"), tap, MEDIA_KEYS)
    else:
        raise ValueError(f"unknown action: {action!r}")


# ---------------------------------------------------------------- app

class StreamDeck:
    def __init__(self, config_path, port_override=None):
        self.config_path = Path(config_path)
        self.port_override = port_override
        self.cfg = load_config(self.config_path)
        self.cfg_mtime = self.config_path.stat().st_mtime
        self.link = None
        self.mic_muted = None
        self.output = None  # name of the sound output, when some button shows it
        self.icon_data = {}  # hash -> (hash, w, h, bytes, only in RAM) of the icons computed so far
        self.clickers = {}  # (page, index) -> AutoClicker
        self.timers = {}  # (page, index) -> time it ends
        self.rang = set()  # timers that already played their sound
        self.macros = {}  # (page, index) -> Event that stops the multi action
        self.info = live.LiveInfo()
        self.started = time.time()
        self.board_display = None  # screen settings the CYD has
        self.sent = {}  # what the CYD already has, to send only changes
        self.icons_busy = 0.0  # until when to stay quiet: the CYD is receiving icons
        self.channels = []  # keys of the programs on the mixer sliders
        self.device_page = 0  # page shown on the CYD (it reports changes with S|page)
        self.last_fg = None  # app in focus, for automatic page switching
        self.auto_page = None  # page we switched to automatically
        self.auto_return = None  # page to go back to when the app loses focus
        self.refresh = threading.Event()  # some button changed state in another thread
        self.stop = threading.Event()
        self.hold = False  # True = let go of the CYD (e.g. while flashing its firmware)
        self.old_firmware = None  # port of a CYD that answered with an older firmware
        self.board = self.firmware = None  # what the CYD says it is: "cyd" / "cyd2usb", "2.0.0"
        self.connected = False
        self.status = "Starting..."  # shown in the editor
        self._shot = None
        self._jobs = queue.Queue()  # actions that may take a while, in order
        threading.Thread(target=self._worker, daemon=True, name="actions").start()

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
        """Firmware protocol version, or None if nobody answers."""
        deadline = time.time() + seconds
        next_ping = 0
        while time.time() < deadline and not self.stop.is_set():
            if time.time() >= next_ping:
                link.write(b"\n?\n")
                next_ping = time.time() + 0.5
            m = re.search(r"H\|streamdeck\|(\d+)(?:\|(\w+)\|([\d.]+))?", link.readline() or "")
            if m:
                self.board, self.firmware = m.group(2), m.group(3)
                return int(m.group(1))
        return None

    def try_port(self, port):
        self.status = f"Looking for the CYD on {port}..."
        try:
            link = SerialLink(port)
        except (serial.SerialException, OSError) as e:
            busy = "denied" in str(e).lower() or "negado" in str(e).lower()
            self.status = f"{port} is in use by another program" if busy else f"Could not open {port}"
            return None
        try:
            version = self.handshake(link, 4)
        except LinkError:
            version = None
        if version == PROTOCOL:
            self.old_firmware = None
            return link
        link.close()
        if version is not None:
            self.old_firmware = port
            self.status = f"The CYD on {port} needs a firmware update"
            return None
        self.status = f"{port} did not answer - is the firmware installed?"
        return None

    def connect(self):
        link = None
        for port in self.find_ports():
            link = self.try_port(port)
            if link or self.stop.is_set() or self.old_firmware:
                break
        if link is None:
            if self.status.startswith(("Looking", "Starting", "Connection")):
                self.status = "CYD not found - plug in the USB cable"
            return False
        self.last_port = link.name
        self.link = link
        log.info("CYD connected on %s", link.name)
        self.send_display()
        self.send_layout()
        self.connected = True
        self.status = f"CYD connected ({link.name})"
        return True

    def close(self):
        self.connected = False
        self.stop_clickers()  # safety: never leave a clicker running without a way to stop it
        if self.link:
            self.link.close()
        self.link = None

    def send(self, *lines):
        link = self.link
        if link is None:
            raise LinkError("not connected")
        link.write(("\n".join(lines) + "\n").encode("utf-8", "replace"))

    # ---- layout

    def button(self, p, i):
        try:
            return self.cfg["pages"][p]["buttons"][i]
        except (IndexError, KeyError, TypeError):
            return None

    def state(self, p, i):
        clicker = self.clickers.get((p, i))
        end = self.timers.get((p, i))
        return State(bool(self.mic_muted), bool(clicker and clicker.running) or (p, i) in self.macros,
                     None if end is None else max(0.0, end - time.time()), self.output)

    def stop_clickers(self):
        for c in list(self.clickers.values()):
            c.stop()
        for ev in list(self.macros.values()):
            ev.set()

    def button_lines(self, p, i, btn):
        v = button_view(btn, self.state(p, i), self.info)
        icon = button_icon(btn, v, p)
        if icon:
            self.keep_icon(icon, v.art is not None)
        lines = [f"B|{p}|{i}|{_color(v.color)}|{icon[0] if icon else ''}|{v.flags}|{_clean(v.label, 55)}",
                 f"M|{p}|{i}|{-1 if v.meter is None else int(v.meter)}"]
        return lines

    def keep_icon(self, icon, ram):
        if len(self.icon_data) > 400:  # covers of a long playlist
            for h in [h for h, d in self.icon_data.items() if d[4]][:200]:
                del self.icon_data[h]
        self.icon_data[icon[0]] = (*icon, ram)

    def update_button(self, p, i):
        """Sends a button if it does not look the way the CYD has it."""
        btn = self.button(p, i)
        lines = self.button_lines(p, i, btn) if btn else [f"C|{p}|{i}"]
        old = self.sent.get((p, i))
        if lines != old:
            self.sent[(p, i)] = lines
            self.send(*[ln for ln in lines if not old or ln not in old])

    def send_icon(self, icon_hash):
        icon = self.icon_data.get(icon_hash)
        if not icon:
            log.debug("the CYD asked for an unknown icon %s", icon_hash)
            return
        h, w, hgt, data, ram = icon
        self.icons_busy = time.time() + 3
        self.link.write(f"I|{h}|{w}|{hgt}|{len(data)}|{int(ram)}|{sum(data) & 0xFFFF}\n".encode() + data)

    def send_display(self):
        d = self.board_display = display_settings(self.cfg)
        self.send(f"L|{int(d['brightness'])}|{int(d['dim_after'])}|{int(d['off_after'])}|{int(bool(d['idle_clock']))}"
                  f"|{int(d['dim_level'])}")

    def display_changed(self, f):
        """Brightness and dimming were changed on the board itself: keep it in config.json."""
        keys = ("brightness", "dim_after", "off_after", "idle_clock", "dim_level")
        new = dict(zip(keys, map(int, f)))
        new["idle_clock"] = bool(new["idle_clock"])
        self.board_display = new  # so it is not sent back, maybe over a newer change
        with open(self.config_path, encoding="utf-8") as fh:
            cfg = json.load(fh)
        if display_settings(cfg) == new:
            return
        cfg["display"] = new
        tmp = self.config_path.with_suffix(".json.new")
        tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.config_path)
        log.info("screen settings changed on the CYD: %s", new)

    def page_list(self):
        return [f"P|{p}|{PAGE_KINDS[page_type(page)]}|{_clean(page.get('name', f'Page {p + 1}'), 35)}"
                for p, page in enumerate(self.cfg["pages"])]

    def send_layout(self, full=True):
        """Sends the layout. full=False: only what changed, so the screen does not blink."""
        self.mic_muted = audio.mic_is_muted()
        self.read_output()
        head = self.page_list()
        if not full and self.sent.get("pages") == head:
            for p in range(len(head)):
                for i in range(PER_PAGE):
                    if self.button(p, i) or (p, i) in self.sent and self.sent[(p, i)][0][0] == "B":
                        self.update_button(p, i)
            self.send("E")
            return
        self.sent = {"pages": head}
        self.channels = []
        out = [f"R|{len(head)}", *head]
        for p in range(len(head)):
            for i in range(PER_PAGE):
                btn = self.button(p, i)
                if btn:
                    self.sent[(p, i)] = lines = self.button_lines(p, i, btn)
                    out += lines
        self.send(self.clock_line(), *out, "E")
        self.icons_busy = time.time() + 2
        log.info("layout sent: %d pages", len(head))

    # ---- live content

    DYNAMIC = ("info", "timer", "audio_out")

    def update_live(self):
        """Sends the buttons of the page on screen whose content changes by itself."""
        for i in range(PER_PAGE):
            btn = self.button(self.device_page, i)
            if btn and btn.get("action") in self.DYNAMIC:
                self.update_button(self.device_page, i)

    def update_page(self):
        """Live content of the page on screen, once a second."""
        if self.device_page >= len(self.cfg["pages"]):
            return
        kind = page_type(self.cfg["pages"][self.device_page])
        if kind == "mixer":
            self.update_mixer()
        elif kind == "player":
            self.update_player()
        elif kind == "buttons":
            self.update_live()

    def clock_line(self):
        return f"T|{time.strftime('%H:%M')}|{_clean(time.strftime('%A, %d %B'), 31)}"

    def update_clock(self):
        line = self.clock_line()
        if self.sent.get("clock") != line:
            self.sent["clock"] = line
            self.send(line)

    def update_monitor(self):
        """Always sent, not only when it is on screen, so its graphs have a history."""
        if time.time() - self.started < 5:
            return  # the first readings are not ready yet and would look like a spike
        if any(page_type(p) == "monitor" for p in self.cfg["pages"]):
            self.send(*[f"W|{n}|{color}|{int(pct)}|{_clean(name, 19)}|{_clean(value, 19)}"
                        for n, (name, value, pct, color) in enumerate(self.info.cards())])

    def update_mixer(self):
        m = audio.master()
        progs = {p["key"]: p for p in audio.programs()}
        # at most 4 programs: the one in focus and those making sound go first, but a
        # slider never jumps to another place while its program is still there
        fg = live.foreground_exe()
        ranked = sorted(progs, key=lambda k: (k != fg, not progs[k]["active"], k not in self.channels, k))
        chosen = ranked[:MAX_CHANNELS - 1]
        keys = [k for k in self.channels if k in chosen] + [k for k in chosen if k not in self.channels]
        self.channels = keys = [audio.MASTER] + [k for k in keys if k != audio.MASTER]
        lines = []
        if self.sent.get("mixer_n") != len(keys):
            self.sent["mixer_n"] = len(keys)
            lines.append(f"Y|{len(keys)}")
        for n, k in enumerate(keys):
            if k == audio.MASTER:
                pct, muted, name, src = *(m or (0, False)), "Master", "glyph:volume"
            else:
                p = progs[k]
                pct, muted, name, src = p["pct"], p["muted"], p["name"], p["path"]
            icon = ""
            if HAVE_ICONS:
                packed = icons.pack(icons.app_icon(src, 36, CARD_BG))
                self.keep_icon(packed, True)
                icon = packed[0]
            line = f"X|{n}|{pct:.0f}|{int(muted)}|{icon}|{_clean(name, 27)}"
            if self.sent.get(("mixer", n)) != line:
                self.sent[("mixer", n)] = line
                lines.append(line)
        if lines:
            self.send(*lines)

    def update_player(self):
        m = self.info.media
        if not m or not (m["title"] or m["artist"]):
            head, pos, length = ("0", "", "", ""), 0, 0
        else:
            icon = ""
            if m["art"] is not None and HAVE_ICONS:
                if getattr(self, "_cover_of", None) is not m["art"]:
                    self._cover_of = m["art"]
                    self._cover = icons.pack(icons.rounded(m["art"], 112, 12, SCREEN_BG))
                self.keep_icon(self._cover, True)
                icon = self._cover[0]
            head = (str(int(m["playing"])), icon, _clean(m["artist"], 63), _clean(m["title"] or m["artist"], 95))
            pos, length = int(live.LiveInfo.position(m)), int(m["len"])
        old = self.sent.get("player")
        now = time.time()
        # the CYD advances the bar by itself; only correct it when it drifts
        if old and old[0] == head and old[2] == length:
            expected = old[1] + (now - old[3] if head[0] == "1" else 0)
            if abs(expected - pos) < 2:
                return
        self.sent["player"] = (head, pos, length, now)
        self.send(f"A|{head[0]}|{pos}|{length}|{head[1]}|{head[2]}|{head[3]}")

    def read_output(self):
        used = any(b and b.get("action") == "audio_out" for p in self.cfg["pages"] for b in p.get("buttons", []))
        self.output = next((name for _, name, cur in audio.outputs() if cur), None) if used else None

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

    def refresh_buttons(self, actions):
        for p, page in enumerate(self.cfg["pages"]):
            for i, btn in enumerate(page.get("buttons", [])):
                if btn and btn.get("action") in actions:
                    self.update_button(p, i)

    # ---- actions

    def _worker(self):
        while True:
            fn = self._jobs.get()
            fn()

    def run_action(self, p, i, held=False):
        btn = self.button(p, i)
        if not btn:
            return
        act = btn.get("hold") if held else btn
        if not act:
            return
        action = act.get("action")
        log.info("button %r%s -> %s", btn.get("label"), " (held)" if held else "", action)
        try:
            self.perform(act, p, i)
        except LinkError:
            raise
        except Exception as e:
            self.failed(btn, p, i, e)

    def failed(self, btn, p, i, e):
        log.error("button %r failed: %s", btn.get("label"), e)
        try:
            self.send(f"F|{p}|{i}")
        except LinkError:
            pass

    def perform(self, act, p, i):
        action = act.get("action")
        key = (p, i)
        if action == "page":
            self.send(f"G|{int(act['page'])}")
        elif action == "mic_mute":
            audio.mic_toggle()
            self.mic_muted = audio.mic_is_muted()
            self.refresh_buttons(("mic_mute",))
        elif action == "autoclick":
            c = self.clickers.get(key)
            if c and c.running:
                c.stop()  # its on_done refreshes the button
            else:
                self.clickers[key] = AutoClicker(act, on_done=self.refresh.set)
                self.update_button(p, i)
        elif action == "timer":
            if self.timers.pop(key, None) is None:
                self.timers[key] = time.time() + timer_seconds(act)
            self.rang.discard(key)
            self.update_button(p, i)
        elif action == "multi":
            if key in self.macros:
                self.macros[key].set()  # pressed again: stop
            else:
                self.macros[key] = ev = threading.Event()
                threading.Thread(target=self.run_multi, args=(act, p, i, ev), daemon=True, name="multi").start()
        elif action == "media":
            run_basic(act)
        else:  # these may take a while: do not keep the CYD waiting
            def job():
                try:
                    run_basic(act)
                    if action == "audio_out":
                        self.read_output()
                        self.refresh.set()
                except Exception as e:
                    self.failed(self.button(p, i) or act, p, i, e)
            self._jobs.put(job)

    def run_multi(self, act, p, i, stop):
        try:
            for step in act.get("steps", []):
                if stop.wait(max(0.0, float(step.get("wait", 0) or 0))) or self.stop.is_set():
                    return
                if step.get("action") == "page":
                    self.send(f"G|{int(step['page'])}")
                else:
                    run_basic(step)
                time.sleep(0.05)
        except Exception as e:
            self.failed(self.button(p, i) or act, p, i, e)
        finally:
            self.macros.pop((p, i), None)

    def ring_timers(self):
        for key, end in list(self.timers.items()):
            if time.time() >= end and key not in self.rang:
                self.rang.add(key)
                log.info("timer done")
                threading.Thread(target=self._ring, args=(key,), daemon=True).start()

    def _ring(self, key):
        for _ in range(3):
            if key not in self.timers:
                return
            winsound.PlaySound("SystemExclamation", winsound.SND_ALIAS)
            time.sleep(0.4)

    # ---- main loop

    def reload_config(self):
        """Loads config.json if it changed. Returns True if it did."""
        try:
            mtime = self.config_path.stat().st_mtime
        except OSError:
            return False
        if mtime == self.cfg_mtime:
            return False
        self.cfg_mtime = mtime
        before = self.cfg
        try:
            self.cfg = load_config(self.config_path)
        except Exception as e:
            log.error("invalid config.json, keeping the previous one: %s", e)
            return False
        # stop what was running on buttons that are not the same anymore
        for key in {*self.clickers, *self.timers, *self.macros}:
            try:
                same = before["pages"][key[0]]["buttons"][key[1]] == self.button(*key)
            except (IndexError, KeyError):
                same = False
            if not same:
                self.timers.pop(key, None)
                if key in self.clickers:
                    self.clickers.pop(key).stop()
                if key in self.macros:
                    self.macros[key].set()
        return True

    def check_config(self):
        if not self.reload_config():
            return
        log.info("config.json reloaded")
        port = self.cfg.get("port", "auto")
        if port.lower() != "auto" and port.upper() != self.link.name.upper():
            raise LinkError("USB port setting changed, reconnecting")
        if display_settings(self.cfg) != self.board_display:
            self.send_display()
        self.send_layout(full=False)

    def screenshot(self, timeout=8):
        """What the CYD shows right now, as an image (None if it is not connected)."""
        if not self.connected:
            return None
        self._shot = box = {"done": threading.Event(), "img": None}
        box["done"].wait(timeout)
        self._shot = None
        return box["img"]

    def _take_shot(self, box):
        """Reads the screen in strips: a long burst from the board loses bytes on the way."""
        from PIL import Image
        img = Image.new("RGB", (320, 240))
        for y in range(0, 240, 8):
            for _ in range(5):
                self.send(f"Z|{y}")
                end, data = time.time() + 1, None
                while time.time() < end and data is None:
                    line = self.link.readline()
                    if line and line.startswith(f"Z|{y}|"):
                        data = self.link.read_exact(320 * 8 * 2, 0.5)
                        break
                if data and sum(data) & 0xFFFF == int(line.split("|")[2]):
                    break
                self.link.buf = b""
            else:
                break  # gave up
            px = bytearray()
            for k in range(0, len(data), 2):
                v = data[k] << 8 | data[k + 1]
                px += bytes(((v >> 11) * 255 // 31, (v >> 5 & 63) * 255 // 63, (v & 31) * 255 // 31))
            img.paste(Image.frombytes("RGB", (320, 8), bytes(px)), (0, y))
        else:
            box["img"] = img
        box["done"].set()

    def handle(self, line, volumes):
        cmd, _, rest = line.partition("|")
        f = rest.split("|")
        if cmd in ("D", "O") and len(f) == 2 and f[0].isdigit() and f[1].isdigit():
            self.run_action(int(f[0]), int(f[1]), held=cmd == "O")
        elif cmd == "N":
            self.send_icon(rest)
        elif cmd == "Q":
            self.icons_busy = 0
        elif cmd == "S" and rest.isdigit():
            page = int(rest)
            if self.auto_page is not None and page != self.auto_page:
                self.auto_page = self.auto_return = None  # changed by hand: stop auto-return
            self.device_page = page
            self.update_page()
        elif cmd == "V" and len(f) == 2 and f[0].isdigit() and f[1].isdigit():
            volumes[int(f[0])] = int(f[1])
        elif cmd == "X" and rest.isdigit() and int(rest) < len(self.channels):
            audio.toggle_mute(self.channels[int(rest)])
            self.update_mixer()
        elif cmd == "A":
            if rest.startswith("seek:"):
                self.info.seek(int(rest[5:]))
            else:
                tap(MEDIA_KEYS["play_pause" if rest == "play" else rest])
        elif cmd == "L" and len(f) == 5 and all(x.isdigit() for x in f):
            self.display_changed(f)
        elif cmd == "H":
            log.info("CYD restarted, sending the layout again")
            self.send_display()
            self.send_layout()

    def serve(self):
        due = dict.fromkeys(("alive", "mic", "cfg", "live", "stats", "focus", "output"), 0.0)

        def every(name, seconds):
            now = time.time()
            if now < due[name]:
                return False
            due[name] = now + seconds
            return True

        volumes = {}  # slider positions received and not applied yet
        while not self.stop.is_set():
            if self.hold:
                raise LinkError("released the CYD")
            line = self.link.readline()
            if line:
                self.handle(line, volumes)
            if self.link.pending():
                continue  # answer everything first; of many slider moves only the last one counts
            for ch, pct in volumes.items():
                if ch < len(self.channels):
                    audio.set_volume(self.channels[ch], pct)
                    self.sent.pop(("mixer", ch), None)
            volumes.clear()

            self.ring_timers()
            if every("alive", 2):
                self.send("K")
            if time.time() < self.icons_busy:
                continue  # the CYD cannot listen while it writes icons to its flash
            if self._shot and not self._shot["done"].is_set():
                self._take_shot(self._shot)
            if self.refresh.is_set():
                self.refresh.clear()
                self.refresh_buttons(("autoclick", "audio_out"))
            if every("mic", 0.5):
                muted = audio.mic_is_muted()
                if muted != self.mic_muted:
                    self.mic_muted = muted
                    self.refresh_buttons(("mic_mute",))
            if every("cfg", 0.4):
                self.check_config()
            if every("focus", 0.5):
                self.auto_switch()
            if every("output", 5):
                self.read_output()
            if every("live", 1):
                self.update_clock()
                self.update_page()
            if every("stats", 1):
                self.update_monitor()

    def run_forever(self):
        """Connects to and serves the CYD until self.stop is set (can run in a thread)."""
        comthread.start()  # all COM work (mic, volume, .lnk) runs in one thread
        while not self.stop.is_set():
            if self.hold:
                self.status = "Paused (installing firmware)"
                self.old_firmware = None
                self.stop.wait(0.3)
                continue
            try:
                if self.connect():
                    self.serve()
            except LinkError as e:
                log.warning("connection lost: %s", e)
                self.status = "Connection lost - reconnecting..."
            except Exception:
                log.exception("unexpected error, reconnecting")
                self.status = "Connection lost - reconnecting..."
            self.close()
            self.reload_config()
            self.stop.wait(1.5)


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
    handlers = [logging.handlers.RotatingFileHandler(DATA_DIR / "streamdeck.log", maxBytes=500_000,
                                                     backupCount=1, encoding="utf-8")]
    if sys.stdout is not None:  # pythonw has no console
        handlers.append(logging.StreamHandler(sys.stdout))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s",
                        datefmt="%Y-%m-%d %H:%M:%S", handlers=handlers)
    logging.getLogger("comtypes").setLevel(logging.WARNING)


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

    deck = StreamDeck(args.config or default_config_path(), args.port)
    try:
        deck.run_forever()
    except KeyboardInterrupt:
        deck.stop.set()


if __name__ == "__main__":
    main()
