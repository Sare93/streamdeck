"""Stream Deck CYD - visual editor.

Shows a live preview of the CYD and lets you edit every button (text, color,
icon, action and what it does when held) and add the ready-made pages (player,
volume mixer, system monitor). Every change is saved and sent to the board by
itself; Ctrl+Z undoes it. While it is open (or sitting in the Windows tray) it
is also the app that talks to the CYD over USB.

Usage:
    python editor.py               # open the editor
    python editor.py --minimized   # start hidden in the tray (to start with Windows)
    python editor.py --no-device   # edit only, do not connect to the CYD
"""

import argparse
import copy
import ctypes
import ctypes.wintypes
import json
import os
import queue
import re
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
import winreg
from collections import deque
from pathlib import Path
from tkinter import colorchooser, filedialog, messagebox, simpledialog, ttk

from PIL import Image, ImageDraw, ImageTk

import audio
import icons
import live
import streamdeck as sd
from preview import COLS, Preview

try:
    import sv_ttk
except ImportError:
    sv_ttk = None

# ---------------------------------------------------------------- theme

BG = "#1C1C1C"
PANEL = BG  # same as the theme (the sv_ttk widgets do not accept another background)
CARD_BORDER = "#333333"
FIELD = "#2D2D2D"
TEXT = "#F2F2F2"
MUTED = "#9A9A9A"
ACCENT = "#57C8FF"
GOOD = "#6CCB5F"
BAD = "#FF6B6B"
UI_FONT = "Segoe UI"

PER_PAGE = sd.PER_PAGE
LABEL_LIMIT = 55  # bytes, see the B line of the protocol

ACTIONS = [
    ("none", "Empty"),
    ("open", "Open program, game or website"),
    ("media", "Media / volume"),
    ("mic_mute", "Mute microphone"),
    ("hotkey", "Keyboard shortcut"),
    ("text", "Type a text"),
    ("multi", "Several actions in a row"),
    ("page", "Go to page"),
    ("audio_out", "Switch sound output"),
    ("system", "Windows (lock, sleep, screenshot...)"),
    ("timer", "Countdown timer"),
    ("autoclick", "Auto clicker"),
    ("info", "Live info"),
]
ACTION_NAME = dict(ACTIONS)
HOLD_ACTIONS = [a for a in ACTIONS if a[0] not in ("none", "info", "timer")]
STEP_ACTIONS = [a for a in HOLD_ACTIONS if a[0] not in ("multi", "autoclick")]

MEDIA = [
    ("play_pause", "Play / Pause"),
    ("prev", "Previous track"),
    ("next", "Next track"),
    ("stop", "Stop"),
    ("vol_up", "Volume up"),
    ("vol_down", "Volume down"),
    ("mute", "Mute PC sound"),
]
SYSTEM = [
    ("lock", "Lock the PC"),
    ("sleep", "Sleep"),
    ("display_off", "Turn the monitors off"),
    ("snip", "Screenshot of an area"),
    ("desktop", "Show the desktop"),
    ("taskview", "Task view"),
    ("taskmgr", "Task Manager"),
]

PALETTE = ["#1E88E5", "#1565C0", "#00838F", "#2E7D32", "#558B2F", "#F9A825", "#F57C00",
           "#C62828", "#AD1457", "#8E24AA", "#5865F2", "#455A64", "#6D4C41", "#1B2838",
           "#263238", "#ECEFF1"]

NEW_LABEL = "New"
DEFAULT_LABEL = {"mic_mute": "MIC", "autoclick": "Clicker", "info": "Clock", "timer": "Timer", "audio_out": "Output"}

PAGE_TYPES = [
    ("buttons", "Buttons", ""),
    ("player", "Player", "Cover, title and progress of whatever is playing on the PC (Spotify, browser...), with "
                         "playback and volume controls. Touch the progress bar to jump to another point."),
    ("mixer", "Volume mixer", "One slider for the PC and one for each of up to 4 programs that have sound. Drag to "
                              "change the volume, tap the icon to mute. The programs are picked by themselves: the "
                              "one in focus and those playing something come first."),
    ("monitor", "System monitor", "CPU, memory and graphics card, each with a graph of the last minute. "
                                  "Without an NVIDIA card it shows volume and disk instead of the GPU."),
]
PAGE_TYPE_NAME = {k: n for k, n, _ in PAGE_TYPES}


def defaults_for(action):
    return {
        "media": {"key": "play_pause"},
        "mic_mute": {"muted_color": "#D32F2F"},
        "open": {"target": ""},
        "hotkey": {"keys": ""},
        "text": {"text": ""},
        "multi": {"steps": []},
        "page": {"page": 0},
        "audio_out": {},
        "system": {"command": "lock"},
        "timer": {"seconds": 300},
        "info": {"info": "clock"},
        "autoclick": {"mode": "toggle", "cps": 10, "count": 50, "mouse": "left", "delay": 0,
                      "running_label": "STOP", "running_color": "#D32F2F"},
    }[action]


def describe(act, pages):
    """One line about what an action does, for the lists of the editor."""
    a = act.get("action")
    name = ACTION_NAME.get(a, "?")
    if a == "media":
        return dict(MEDIA).get(act.get("key"), name)
    if a == "system":
        return dict(SYSTEM).get(act.get("command"), name)
    if a == "open":
        t = act.get("target", "")
        return "Open " + (t if "://" in t else Path(t).stem if t else "...")[:40]
    if a == "hotkey":
        return "Press " + (act.get("keys") or "...")
    if a == "text":
        return "Type \"" + act.get("text", "").replace("\n", " ")[:28] + "\""
    if a == "page":
        n = int(act.get("page", 0))
        return "Go to page " + (pages[n]["name"] if n < len(pages) else "?")
    if a == "multi":
        return f"{len(act.get('steps', []))} actions in a row"
    return name


# The garbage collector runs in the COM thread (see comthread.py), where Tk objects must not
# be deleted: Tk would wait for the main thread, which may be waiting for the COM thread.
# Their cleanup is left here and Editor.tick() does it in the main thread.
_tk_trash = deque()


def _delete_in_main_thread(cls):
    original = cls.__del__

    def __del__(self):
        if threading.current_thread() is threading.main_thread():
            original(self)
        else:
            _tk_trash.append((original, self))
    cls.__del__ = __del__


for _cls in (tk.Variable, tk.Image, tkfont.Font, ImageTk.PhotoImage):
    _delete_in_main_thread(_cls)


def dark_title_bar(win):
    """Dark title bar on Windows 10/11."""
    try:
        win.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(win.winfo_id())
        val = ctypes.c_int(1)
        ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(val), ctypes.sizeof(val))
    except Exception:
        pass


# ---------------------------------------------------------------- games and programs

SKIP_STEAM = ("redistributable", "steamworks", "proton", "steam linux runtime")


def steam_games():
    """Installed Steam games: [(name, 'steam://rungameid/<id>', name)]."""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as k:
            steam = Path(winreg.QueryValueEx(k, "SteamPath")[0])
    except OSError:
        return []
    libs = [steam]
    vdf = steam / "steamapps" / "libraryfolders.vdf"
    if vdf.exists():
        for m in re.finditer(r'"path"\s+"([^"]+)"', vdf.read_text(encoding="utf-8", errors="ignore")):
            libs.append(Path(m.group(1).replace("\\\\", "\\")))
    games = {}
    for lib in libs:
        for acf in (lib / "steamapps").glob("appmanifest_*.acf"):
            t = acf.read_text(encoding="utf-8", errors="ignore")
            appid = re.search(r'"appid"\s+"(\d+)"', t)
            name = re.search(r'"name"\s+"([^"]+)"', t)
            if appid and name and not any(s in name.group(1).lower() for s in SKIP_STEAM):
                games[appid.group(1)] = name.group(1)
    return sorted(((n, f"steam://rungameid/{a}", n) for a, n in games.items()), key=lambda x: x[0].lower())


def start_menu_programs():
    """Start menu shortcuts: [(name (folder), .lnk path, name)]."""
    roots = [Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData")),
             Path(os.environ.get("APPDATA", ""))]
    found = {}
    for root in roots:
        base = root / "Microsoft" / "Windows" / "Start Menu" / "Programs"
        if not base.exists():
            continue
        for lnk in base.rglob("*.lnk"):
            name = lnk.stem
            if re.search(r"uninstall|desinstal|readme|leia-me|help|ajuda", name, re.I):
                continue
            folder = lnk.parent.name if lnk.parent != base else ""
            display = f"{name}  ({folder})" if folder else name
            found.setdefault(display.lower(), (display, str(lnk), name))
    return sorted(found.values(), key=lambda x: x[0].lower())


# ---------------------------------------------------------------- dialogs

class Dialog(tk.Toplevel):
    def __init__(self, parent, title, geometry):
        super().__init__(parent)
        self.title(title)
        self.transient(parent)
        self.geometry(geometry)
        self.configure(bg=BG)
        self.result = None
        dark_title_bar(self)
        self.bind("<Escape>", lambda e: self.destroy())

    def run(self):
        self.grab_set()
        self.wait_window()
        return self.result


class Picker(Dialog):
    """List with search and icons. items = [(text, value, suggested name)]."""

    def __init__(self, parent, title, items, empty_msg, icon_for=None):
        super().__init__(parent, title, "480x560")
        self.items = items
        self.shown = []
        self.icon_for = icon_for
        self.thumbs = {}

        box = ttk.Frame(self, padding=14)
        box.pack(fill="both", expand=True)
        self.q = tk.StringVar()
        e = ttk.Entry(box, textvariable=self.q)
        e.pack(fill="x")
        e.focus_set()
        ttk.Label(box, text="Type to search", foreground=MUTED).pack(anchor="w", pady=(2, 8))

        self.tree = ttk.Treeview(box, show="tree", selectmode="browse")
        sb = ttk.Scrollbar(box, command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        ttk.Style(self).configure("Picker.Treeview", rowheight=40)
        self.tree.configure(style="Picker.Treeview")
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

        bar = ttk.Frame(self, padding=(14, 0, 14, 14))
        bar.pack(fill="x")
        ttk.Button(bar, text="Choose", style="Accent.TButton", command=self.ok).pack(side="right")
        ttk.Button(bar, text="Cancel", command=self.destroy).pack(side="right", padx=8)

        self.q.trace_add("write", lambda *a: self.refilter())
        self.tree.bind("<Double-Button-1>", lambda e: self.ok())
        self.bind("<Return>", lambda e: self.ok())
        self.empty_msg = empty_msg
        self.refilter()

    def thumb(self, value):
        if value not in self.thumbs:
            img = None
            if self.icon_for:
                try:
                    img = icons.render({"action": "open", "target": value}, PANEL, 28)
                except Exception:
                    img = None
            self.thumbs[value] = ImageTk.PhotoImage(img) if img else ""
        return self.thumbs[value]

    def refilter(self):
        q = self.q.get().lower()
        self.shown = [it for it in self.items if q in it[0].lower()]
        self.tree.delete(*self.tree.get_children())
        for n, it in enumerate(self.shown[:150]):  # loading every icon would be slow
            self.tree.insert("", "end", iid=str(n), text="  " + it[0], image=self.thumb(it[1]))
        if self.shown:
            self.tree.selection_set("0")
        elif not self.items:
            self.tree.insert("", "end", text=self.empty_msg)

    def ok(self):
        sel = self.tree.selection()
        if sel and self.shown and sel[0].isdigit():
            self.result = self.shown[int(sel[0])]
            self.destroy()


class IconPicker(Dialog):
    """Icon gallery. Result: 'auto', 'none', 'glyph:<name>' or a file path."""

    def __init__(self, parent, color):
        super().__init__(parent, "Choose icon", "800x640")
        self.imgs = []
        box = ttk.Frame(self, padding=16)
        box.pack(fill="both", expand=True)

        top = ttk.Frame(box)
        top.pack(fill="x", pady=(0, 12))
        ttk.Button(top, text="✨ Automatic", style="Accent.TButton",
                   command=lambda: self.done("auto")).pack(side="left")
        ttk.Button(top, text="🖼 Image from PC...", command=self.from_file).pack(side="left", padx=8)
        ttk.Button(top, text="No icon", command=lambda: self.done("none")).pack(side="left")
        ttk.Label(box, text="Automatic uses the game or program icon, or one that matches "
                            "the action.", foreground=MUTED, wraplength=640).pack(anchor="w", pady=(0, 10))

        grid = tk.Frame(box, bg=BG)
        grid.pack(fill="both", expand=True)
        cols = 10
        for n, (name, (_, desc)) in enumerate(icons.GLYPHS.items()):
            img = ImageTk.PhotoImage(icons.render({"icon": "glyph:" + name}, color, 44))
            self.imgs.append(img)
            cell = tk.Frame(grid, bg=BG, padx=4, pady=4, cursor="hand2")
            cell.grid(row=n // cols, column=n % cols, padx=2, pady=2)
            pic = tk.Label(cell, image=img, bg=BG, cursor="hand2")
            pic.pack()
            cap = tk.Label(cell, text=desc, bg=BG, fg=MUTED, font=(UI_FONT, 8), cursor="hand2")
            cap.pack()
            for w in (cell, pic, cap):
                w.bind("<Button-1>", lambda e, nm=name: self.done("glyph:" + nm))
                w.bind("<Enter>", lambda e, c=cell, p=pic, t=cap: [x.config(bg=FIELD) for x in (c, p, t)])
                w.bind("<Leave>", lambda e, c=cell, p=pic, t=cap: [x.config(bg=BG) for x in (c, p, t)])

    def from_file(self):
        p = filedialog.askopenfilename(parent=self, title="Choose an image or program",
                                       filetypes=[("Images and programs", "*.png *.jpg *.jpeg *.ico *.bmp *.exe *.lnk"),
                                                  ("All files", "*.*")])
        if p:
            self.done(os.path.normpath(p))

    def done(self, value):
        self.result = value
        self.destroy()


class PageSettingsDialog(Dialog):
    """Page name and the apps that show this page automatically. Result: {"name", "apps"} or None."""

    def __init__(self, parent, page):
        super().__init__(parent, "Page settings", "560x540")
        self.apps = list(page.get("apps", []))
        box = ttk.Frame(self, padding=20)
        box.pack(fill="both", expand=True)

        ttk.Label(box, text="NAME", style="Section.TLabel").pack(anchor="w")
        self.name = tk.StringVar(value=page.get("name", ""))
        ttk.Entry(box, textvariable=self.name, width=30).pack(anchor="w", pady=(6, 0))

        ttk.Separator(box).pack(fill="x", pady=16)
        ttk.Label(box, text="SHOW AUTOMATICALLY", style="Section.TLabel").pack(anchor="w")
        ttk.Label(box, text="When one of these apps is in focus, the CYD jumps to this page. When you "
                            "leave the app, it goes back to the page it was on.", foreground=MUTED,
                  wraplength=500).pack(anchor="w", pady=(4, 8))
        self.lb = tk.Listbox(box, height=7, bg=FIELD, fg=TEXT, selectbackground=ACCENT, selectforeground="black",
                             relief="flat", highlightthickness=0, font=(UI_FONT, 10), activestyle="none")
        self.lb.pack(fill="x")
        row = ttk.Frame(box)
        row.pack(fill="x", pady=8)
        ttk.Button(row, text="＋ Running app...", style="Accent.TButton", command=self.add_running).pack(side="left")
        ttk.Button(row, text="＋ .exe file...", command=self.add_file).pack(side="left", padx=6)
        ttk.Button(row, text="Remove", command=self.remove).pack(side="left")
        ttk.Label(box, text="Tip: open the game first, then use \"Running app\".", foreground=MUTED).pack(anchor="w")
        self.refresh()

        bar = ttk.Frame(self, padding=(20, 0, 20, 20))
        bar.pack(fill="x", side="bottom")
        ttk.Button(bar, text="OK", style="Accent.TButton", command=self.ok).pack(side="right")
        ttk.Button(bar, text="Cancel", command=self.destroy).pack(side="right", padx=8)

    def refresh(self):
        self.lb.delete(0, "end")
        for a in self.apps:
            self.lb.insert("end", "  " + a)
        if not self.apps:
            self.lb.insert("end", "  (none - this page only changes by hand)")

    def add(self, exe):
        exe = os.path.basename(exe).lower()
        if exe and exe not in self.apps:
            self.apps.append(exe)
        self.refresh()

    def add_running(self):
        items = [(f"{os.path.basename(path)}  -  {title[:50]}", path, os.path.basename(path))
                 for title, path in live.running_apps()]
        res = Picker(self, "Running apps", items, "(no windows found)", icon_for=True).run()
        if res:
            self.add(res[1])

    def add_file(self):
        p = filedialog.askopenfilename(parent=self, title="Choose the game or program",
                                       filetypes=[("Programs", "*.exe"), ("All files", "*.*")])
        if p:
            self.add(p)

    def remove(self):
        sel = self.lb.curselection()
        if sel and self.apps:
            del self.apps[sel[0]]
            self.refresh()

    def ok(self):
        self.result = {"name": self.name.get().strip(), "apps": self.apps}
        self.destroy()


class FlashDialog(Dialog):
    """Updates or installs the firmware of a CYD plugged in over USB."""

    def __init__(self, parent, deck):
        super().__init__(parent, "CYD firmware", "640x640")
        import flasher
        self.flasher = flasher
        self.deck = deck
        self.busy = False
        self.lines = queue.Queue()
        box = ttk.Frame(self, padding=20)
        box.pack(fill="both", expand=True)

        ttk.Label(box, text="1. Plug the CYD into this PC with a USB cable.", font=(UI_FONT, 10)).pack(anchor="w")
        ttk.Label(box, text="2. Pick your board and its port, then click Install.", font=(UI_FONT, 10)).pack(anchor="w", pady=(2, 12))

        r = ttk.Frame(box)
        r.pack(fill="x", pady=4)
        ttk.Label(r, text="Board", width=8).pack(side="left")
        self.variant = ttk.Combobox(r, state="readonly", width=44, values=[n for _, n in flasher.FIRMWARES])
        self.variant.current(0)
        self.variant.pack(side="left")

        r = ttk.Frame(box)
        r.pack(fill="x", pady=4)
        ttk.Label(r, text="Port", width=8).pack(side="left")
        self.port = ttk.Combobox(r, state="readonly", width=44)
        self.port.pack(side="left")
        ttk.Button(r, text="Refresh", command=self.refresh_ports).pack(side="left", padx=6)
        self.refresh_ports()

        ttk.Label(box, text="A CYD that already runs version 2 updates by itself. For a first installation (or from "
                            "version 1), hold the BOOT button of the board when the log below asks for it.",
                  wraplength=580).pack(anchor="w", pady=(8, 0))
        ttk.Label(box, text="If the colors look wrong after installing, install again choosing the board with "
                            "2 ports. If the board is not listed, install the CH340 driver.",
                  foreground=MUTED, wraplength=580).pack(anchor="w", pady=(8, 8))

        self.log = tk.Text(box, height=12, bg=FIELD, fg=TEXT, relief="flat", font=("Consolas", 9),
                           state="disabled", wrap="word", padx=8, pady=6)
        self.log.pack(fill="both", expand=True)
        self.progress = ttk.Progressbar(box, mode="determinate", maximum=100)
        self.progress.pack(fill="x", pady=(8, 0))

        bar = ttk.Frame(self, padding=(20, 0, 20, 20))
        bar.pack(fill="x", side="bottom")
        self.go = ttk.Button(bar, text="Install", style="Accent.TButton", command=self.start)
        self.go.pack(side="right")
        self.close_btn = ttk.Button(bar, text="Close", command=self.close)
        self.close_btn.pack(side="right", padx=8)
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.after(100, self.pump)

    def refresh_ports(self):
        self.port_list = self.flasher.ports()
        self.port["values"] = [f"{d}  -  {desc}" + ("  (CYD?)" if cyd else "") for d, desc, cyd in self.port_list]
        if self.port_list:
            self.port.current(0)
        else:
            self.port.set("No serial ports found - plug in the CYD and click Refresh")

    def write(self, line):
        self.log.config(state="normal")
        self.log.insert("end", line + "\n")
        self.log.see("end")
        self.log.config(state="disabled")

    def pump(self):
        while not self.lines.empty():
            item = self.lines.get()
            if isinstance(item, tuple):  # ("done", ok)
                self.finish(item[1])
            else:
                m = re.search(r"\((\d+) ?%\)|(\d+)\.\d ?%|(\d+) ?%", item)
                if m:
                    self.progress["value"] = int(next(g for g in m.groups() if g))
                self.write(item)
        if self.winfo_exists():
            self.after(100, self.pump)

    def start(self):
        if self.busy or not self.port_list or self.port.current() < 0:
            return
        port = self.port_list[self.port.current()][0]
        variant = self.flasher.FIRMWARES[self.variant.current()][0]
        self.busy = True
        self.go.config(state="disabled")
        self.close_btn.config(state="disabled")
        self.progress["value"] = 0
        self.write(f"Installing on {port}... do not unplug the board.")

        def work():
            if self.deck:  # let go of the port and wait until it is free
                self.deck.hold = True
                for _ in range(40):
                    if self.deck.link is None:
                        break
                    time.sleep(0.1)
            ok = self.flasher.update(port, self.lines.put)
            if ok is None:  # not running version 2 yet
                self.lines.put("\n>>> Hold the BOOT button on the CYD now, until the progress starts. <<<\n")
                ok = self.flasher.install(port, variant, self.lines.put)
            self.lines.put(("done", ok))
        threading.Thread(target=work, daemon=True).start()

    def finish(self, ok):
        if self.deck:
            self.deck.hold = False
        self.busy = False
        self.go.config(state="normal")
        self.close_btn.config(state="normal")
        if ok:
            self.progress["value"] = 100
            self.write("\nDone! The CYD restarts by itself and connects to this app in a few seconds.")
        else:
            self.write("\nIt did not work. Check the cable and the port, and try again holding "
                       "the BOOT button of the board from the start.")

    def close(self):
        if not self.busy:
            if self.deck:
                self.deck.hold = False
            self.destroy()


class SettingsDialog(Dialog):
    """Connection and screen settings. Result: dict with the new values, or None."""

    def __init__(self, parent, cfg, deck=None, on_flash=None):
        super().__init__(parent, "Settings", "600x740")
        disp = sd.display_settings(cfg)
        box = ttk.Frame(self, padding=20)
        box.pack(fill="both", expand=True)

        ttk.Label(box, text="GENERAL", style="Section.TLabel").pack(anchor="w")
        prow = ttk.Frame(box)
        prow.pack(fill="x", pady=(8, 0))
        ttk.Label(prow, text="USB port").pack(side="left")
        import serial.tools.list_ports as list_ports
        found = list(list_ports.comports())
        self.port_opts = ["auto"] + [p.device for p in found]
        cur = cfg.get("port", "auto")
        if cur not in self.port_opts:  # set but not plugged in right now
            self.port_opts.append(cur)
        names = ["Automatic (finds the CYD)"] + [
            f"{p.device}  -  {p.description}" + ("  (CYD?)" if sd.is_cyd_port(p) else "") for p in found]
        names += [f"{c}  (not connected)" for c in self.port_opts[len(names):]]
        self.port_cb = ttk.Combobox(prow, state="readonly", width=42, values=names)
        self.port_cb.current(self.port_opts.index(cur))
        self.port_cb.pack(side="left", padx=10)
        self.auto = tk.BooleanVar(value=cfg.get("auto_switch", True))
        ttk.Checkbutton(box, text="Switch pages automatically by app (Page settings ⚡)",
                        style="Switch.TCheckbutton", variable=self.auto).pack(anchor="w", pady=(12, 0))

        ttk.Separator(box).pack(fill="x", pady=16)
        ttk.Label(box, text="SCREEN", style="Section.TLabel").pack(anchor="w")
        self.bright = tk.IntVar(value=int(disp["brightness"]))
        self.level = tk.IntVar(value=int(disp["dim_level"]))
        for text, var in (("Brightness", self.bright), ("Dimmed to", self.level)):
            b = ttk.Frame(box)
            b.pack(fill="x", pady=(8, 0))
            ttk.Label(b, text=text, width=24).pack(side="left")
            lbl = ttk.Label(b, text=f"{var.get()}%", width=5)
            ttk.Scale(b, from_=5, to=100, variable=var, length=240,
                      command=lambda v, lbl=lbl: lbl.config(text=f"{int(float(v))}%")).pack(side="left")
            lbl.pack(side="left", padx=8)

        self.dim = tk.StringVar(value=str(int(disp["dim_after"])))
        self.off = tk.StringVar(value=str(int(disp["off_after"])))
        for text, var in (("Dim after (seconds)", self.dim), ("Turn off after (seconds)", self.off)):
            r = ttk.Frame(box)
            r.pack(fill="x", pady=(10, 0))
            ttk.Label(r, text=text, width=24).pack(side="left")
            ttk.Spinbox(r, from_=0, to=3600, increment=30, width=8, textvariable=var).pack(side="left")
        self.clock = tk.BooleanVar(value=bool(disp["idle_clock"]))
        ttk.Checkbutton(box, text="Show a big clock while the screen is dimmed", style="Switch.TCheckbutton",
                        variable=self.clock).pack(anchor="w", pady=(12, 0))
        ttk.Label(box, text="0 = never. Touching the screen wakes it up (that touch does not press a button). "
                            "The same settings are on the CYD: hold the page name at the top.",
                  foreground=MUTED, wraplength=540).pack(anchor="w", pady=(8, 0))

        r = ttk.Frame(box)
        r.pack(fill="x", pady=(12, 0))
        self.cal_btn = ttk.Button(r, text="◎  Calibrate the touch screen...", command=lambda: self.calibrate(deck))
        self.cal_btn.pack(side="left")
        reset = ttk.Button(r, text="Reset calibration", command=lambda: self.calibrate(deck, reset=True))
        reset.pack(side="left", padx=8)
        if not (deck and deck.connected):
            self.cal_btn.config(state="disabled")
            reset.config(state="disabled")

        ttk.Separator(box).pack(fill="x", pady=16)
        ttk.Label(box, text="FIRMWARE", style="Section.TLabel").pack(anchor="w")
        fw = ttk.Frame(box)
        fw.pack(fill="x", pady=(6, 0))
        ttk.Button(fw, text="⬇  Update or install...",
                   command=lambda: (self.destroy(), on_flash and on_flash())).pack(side="left")
        have = deck.firmware if deck and deck.connected else None
        ttk.Label(fw, text=f"  This CYD runs {have}; this app comes with {sd.FIRMWARE_VERSION}." if have
                  else "  For a new board, or to update it.", foreground=MUTED).pack(side="left")

        bar = ttk.Frame(self, padding=(20, 0, 20, 20))
        bar.pack(fill="x", side="bottom")
        ttk.Button(bar, text="OK", style="Accent.TButton", command=self.ok).pack(side="right")
        ttk.Button(bar, text="Cancel", command=self.destroy).pack(side="right", padx=8)

    def ok(self):
        def num(var, default):
            try:
                return max(0, min(86400, int(var.get())))
            except ValueError:
                return default
        self.result = {
            "auto_switch": bool(self.auto.get()),
            "port": self.port_opts[max(0, self.port_cb.current())],
            "display": {"brightness": int(self.bright.get()), "dim_after": num(self.dim, 60),
                        "off_after": num(self.off, 300), "idle_clock": bool(self.clock.get()),
                        "dim_level": int(self.level.get())},
        }
        self.destroy()

    def calibrate(self, deck, reset=False):
        try:
            deck.send("J|r" if reset else "J|c")
            self.cal_btn.config(text="◎  Calibration reset" if reset else "◎  Follow the steps on the CYD")
        except sd.LinkError:
            self.cal_btn.config(text="The CYD is not connected", state="disabled")


# ---------------------------------------------------------------- what an action needs

class ActionForm:
    """Fields of an action, drawn in a frame. Used for the button itself, for what it does
    when held and for each step of a multi action. Edits the dict act directly."""

    def __init__(self, frame, act, pages, on_change, suggest_label=None, set_label=None):
        self.f = frame
        self.act_dict = act
        self.win = frame.winfo_toplevel()
        self.pages = pages
        self.on_change = on_change
        self.suggest_label = suggest_label or (lambda name: None)
        self.set_label = set_label or (lambda text: None)
        for w in frame.winfo_children():
            w.destroy()
        frame.columnconfigure(1, weight=1)
        getattr(self, "form_" + str(act.get("action")), lambda a: None)(act)

    def row(self, r, text):
        ttk.Label(self.f, text=text, style="Panel.TLabel").grid(row=r, column=0, sticky="w", pady=5, padx=(0, 12))

    def hint(self, r, text, style="PanelMuted.TLabel"):
        lbl = ttk.Label(self.f, text=text, style=style, wraplength=440, justify="left")
        lbl.grid(row=r, column=1, sticky="w")
        return lbl

    def choice(self, r, text, act, key, options, icon=True):
        """Drop-down list that stores the code of the chosen option in act[key]."""
        self.row(r, text)
        cb = ttk.Combobox(self.f, state="readonly", values=[n for _, n in options], width=30)
        codes = [c for c, _ in options]
        cb.current(codes.index(act.get(key)) if act.get(key) in codes else 0)
        cb.grid(row=r, column=1, sticky="w", pady=2)

        def on_pick(e=None):
            act[key] = codes[cb.current()]
            self.on_change(refresh_icon=icon)
        cb.bind("<<ComboboxSelected>>", on_pick)

    def color_field(self, r, text, key, default):
        self.row(r, text)
        sw = tk.Canvas(self.f, width=34, height=26, bg=PANEL, highlightthickness=0, cursor="hand2")
        sw.grid(row=r, column=1, sticky="w")
        btn = self.act_dict

        def paint():
            sw.delete("all")
            sw.create_oval(4, 1, 28, 25, fill=btn.get(key, default), outline="")

        def on_color(e=None):
            _, hx = colorchooser.askcolor(color=btn.get(key, default), parent=self.win)
            if hx:
                btn[key] = hx.upper()
                paint()
                self.on_change(refresh_icon=True)
        sw.bind("<Button-1>", on_color)
        paint()

    def form_system(self, act):
        self.choice(0, "Do", act, "command", SYSTEM)

    def form_text(self, act):
        self.row(0, "Text")
        txt = tk.Text(self.f, height=4, width=36, font=(UI_FONT, 11), wrap="word", bg=FIELD, fg=TEXT,
                      insertbackground=TEXT, relief="flat", padx=8, pady=6)
        txt.insert("1.0", act.get("text", ""))
        txt.grid(row=0, column=1, sticky="ew", pady=4)

        def on_txt(e=None):
            if act.get("text", "") != txt.get("1.0", "end-1c"):
                act["text"] = txt.get("1.0", "end-1c")
                self.on_change()
        txt.bind("<KeyRelease>", on_txt)
        enter = tk.BooleanVar(value=bool(act.get("enter")))

        def on_enter():
            act["enter"] = enter.get()
            self.on_change()
        ttk.Checkbutton(self.f, text="Press Enter at the end", style="Switch.TCheckbutton", variable=enter,
                        command=on_enter).grid(row=1, column=1, sticky="w", pady=4)
        self.hint(2, "Typed in the window in focus: emails, chat commands, signatures... Do not use it for "
                     "passwords: the text is stored as is in config.json.")

    def form_timer(self, act):
        self.row(0, "Time")
        box = ttk.Frame(self.f, style="Panel.TFrame")
        box.grid(row=0, column=1, sticky="w")
        total = sd.timer_seconds(act)
        mins, secs = tk.StringVar(value=str(total // 60)), tk.StringVar(value=str(total % 60))
        for var, hi, text in ((mins, 999, "min"), (secs, 59, "s")):
            ttk.Spinbox(box, from_=0, to=hi, width=6, textvariable=var).pack(side="left")
            ttk.Label(box, text=text, style="Panel.TLabel").pack(side="left", padx=(6, 14))

        def on_time(*a):
            try:
                act["seconds"] = max(1, int(mins.get()) * 60 + int(secs.get()))
            except ValueError:
                return
            self.on_change()
        mins.trace_add("write", on_time)
        secs.trace_add("write", on_time)
        self.hint(1, "Touch to start; the button counts down, then blinks and the PC plays a sound. "
                     "Touch again to cancel or to dismiss it.")

    def form_audio_out(self, act):
        self.hint(0, "Each touch changes the Windows sound to the next device in this list. "
                     "The button shows the name of the current one.")
        self.row(1, "Devices")
        box = ttk.Frame(self.f, style="Panel.TFrame")
        box.grid(row=1, column=1, sticky="w", pady=4)
        devs = audio.outputs()
        allowed = act.get("devices")
        checks = []

        def on_check():
            chosen = [d for d, v in checks if v.get()]
            if len(chosen) == len(checks) or not chosen:
                act.pop("devices", None)  # all of them, including the ones plugged in later
            else:
                act["devices"] = chosen
            self.on_change()
        for dev_id, name, _ in devs:
            v = tk.BooleanVar(value=not allowed or dev_id in allowed)
            checks.append((dev_id, v))
            ttk.Checkbutton(box, text=name, variable=v, command=on_check).pack(anchor="w")
        if not devs:
            ttk.Label(box, text="(no output device found)", style="PanelMuted.TLabel").pack()

    def form_multi(self, act):
        steps = act.setdefault("steps", [])
        self.row(0, "Steps")
        lb = tk.Listbox(self.f, height=6, bg=FIELD, fg=TEXT, selectbackground=ACCENT, selectforeground="black",
                        relief="flat", highlightthickness=0, font=(UI_FONT, 10), activestyle="none",
                        exportselection=False)
        lb.grid(row=0, column=1, sticky="ew", pady=4)

        def show(sel=None):
            lb.delete(0, "end")
            for n, st in enumerate(steps):
                wait = f"wait {st['wait']:g} s, " if st.get("wait") else ""
                lb.insert("end", f"  {n + 1}.  {wait}{describe(st, self.pages)}")
            if not steps:
                lb.insert("end", "  (add the first action below)")
            if sel is not None and steps:
                lb.selection_set(max(0, min(sel, len(steps) - 1)))

        def cur():
            s = lb.curselection()
            return s[0] if s and steps else None

        def edit(n):
            new = ActionDialog(self.win, "Step", steps[n] if n is not None else None, STEP_ACTIONS, self.pages,
                               wait=True).run()
            if new:
                if n is None:
                    steps.append(new)
                else:
                    steps[n] = new
                show(len(steps) - 1 if n is None else n)
                self.on_change()

        def move(d):
            n = cur()
            if n is not None and 0 <= n + d < len(steps):
                steps[n], steps[n + d] = steps[n + d], steps[n]
                show(n + d)
                self.on_change()

        def remove():
            n = cur()
            if n is not None:
                del steps[n]
                show(n)
                self.on_change()
        bar = ttk.Frame(self.f, style="Panel.TFrame")
        bar.grid(row=1, column=1, sticky="w", pady=4)
        ttk.Button(bar, text="＋ Add", style="Accent.TButton", command=lambda: edit(None)).pack(side="left")
        ttk.Button(bar, text="Edit", command=lambda: cur() is not None and edit(cur())).pack(side="left", padx=4)
        ttk.Button(bar, text="↑", width=3, command=lambda: move(-1)).pack(side="left")
        ttk.Button(bar, text="↓", width=3, command=lambda: move(1)).pack(side="left", padx=4)
        ttk.Button(bar, text="Remove", command=remove).pack(side="left")
        lb.bind("<Double-Button-1>", lambda e: cur() is not None and edit(cur()))
        self.hint(2, "E.g. open Discord, wait 5 s, open the game. Touching the button again stops the sequence.")
        show(0)

    def form_media(self, btn):
        self.row(0, "Key")
        cb = ttk.Combobox(self.f, state="readonly", values=[n for _, n in MEDIA], width=28)
        cb.set(dict(MEDIA).get(btn.get("key"), MEDIA[0][1]))
        cb.grid(row=0, column=1, sticky="w")

        def on_key(e=None):
            btn["key"] = MEDIA[cb.current()][0]
            self.on_change(refresh_icon=True)
        cb.bind("<<ComboboxSelected>>", on_key)

        self.row(1, "Repeat")
        var = tk.StringVar(value=str(btn.get("repeat", 1)))
        ttk.Spinbox(self.f, from_=1, to=10, width=6, textvariable=var).grid(row=1, column=1, sticky="w")

        def on_rep(*a):
            try:
                n = max(1, min(10, int(var.get())))
            except ValueError:
                return
            if n == 1:
                btn.pop("repeat", None)
            else:
                btn["repeat"] = n
            self.on_change()
        var.trace_add("write", on_rep)
        self.hint(2, "For volume: each repeat goes up or down 2%. Holding a volume button on the CYD keeps "
                     "changing it (unless it has an action for holding).")

    def form_mic_mute(self, btn):
        self.hint(0, "Turns the default Windows microphone on and off (works for Discord, games, etc.). "
                     "While it is muted the CYD shows only a big crossed-out microphone in this color:")
        self.color_field(1, "Muted color", "muted_color", "#D32F2F")

    def form_open(self, btn):
        self.row(0, "Open")
        var = tk.StringVar(value=btn.get("target", ""))
        ttk.Entry(self.f, textvariable=var).grid(row=0, column=1, sticky="ew")
        status = self.hint(1, "")

        def check():
            t = os.path.expandvars(var.get().strip())
            if not t:
                status.config(text="Choose below what this button opens.", style="PanelMuted.TLabel")
            elif "://" in t:
                status.config(text="✔ Link (website or Steam game)", style="PanelGood.TLabel")
            elif os.path.exists(t):
                status.config(text="✔ File found", style="PanelGood.TLabel")
            else:
                status.config(text="✖ File not found on this PC", style="PanelBad.TLabel")

        def on_target(*a):
            btn["target"] = var.get().strip()
            self.on_change(refresh_icon=True)
            check()
        var.trace_add("write", on_target)

        bf = ttk.Frame(self.f, style="Panel.TFrame")
        bf.grid(row=2, column=1, sticky="w", pady=8)

        def browse():
            p = filedialog.askopenfilename(parent=self.win, title="Choose the program or game",
                                           filetypes=[("Programs and shortcuts", "*.exe *.lnk *.url *.bat"),
                                                      ("All files", "*.*")])
            if p:
                self.suggest_label(Path(p).stem)
                var.set(os.path.normpath(p))

        def pick(title, finder, empty):
            self.win.config(cursor="watch")
            self.win.update()
            items = finder()
            dlg = Picker(self.win, title, items, empty, icon_for=True)
            self.win.config(cursor="")
            res = dlg.run()
            if res:
                self.suggest_label(res[2])
                var.set(res[1])

        ttk.Button(bf, text="🎮  Steam game", style="Accent.TButton", command=lambda: pick(
            "Installed Steam games", steam_games, "(Steam not found or no games installed)")
        ).pack(side="left")
        ttk.Button(bf, text="☰  Start menu", command=lambda: pick(
            "Start menu programs", start_menu_programs, "(no shortcuts found)")
        ).pack(side="left", padx=6)
        ttk.Button(bf, text="📁  File...", command=browse).pack(side="left")

        def website():
            url = simpledialog.askstring("Website", "Address (e.g. youtube.com):", parent=self.win)
            if url and url.strip():
                url = url.strip()
                if "://" not in url:
                    url = "https://" + url
                self.suggest_label(re.sub(r"^\w+://(www\.)?", "", url).split("/")[0].split(".")[0].capitalize())
                var.set(url)
        ttk.Button(bf, text="🌐  Website...", command=website).pack(side="left", padx=6)

        self.row(3, "Arguments")
        avar = tk.StringVar(value=" ".join(f'"{a}"' if " " in a else a for a in btn.get("args", [])))
        ttk.Entry(self.f, textvariable=avar).grid(row=3, column=1, sticky="ew")

        def on_args(*a):
            args = [q or w for q, w in re.findall(r'"([^"]*)"|(\S+)', avar.get())]
            if args:
                btn["args"] = args
            else:
                btn.pop("args", None)
            self.on_change()
        avar.trace_add("write", on_args)
        self.hint(4, "Optional. Most programs do not need any.")
        check()

    def form_hotkey(self, btn):
        self.row(0, "Keys")
        var = tk.StringVar(value=btn.get("keys", ""))
        ttk.Entry(self.f, textvariable=var, width=28).grid(row=0, column=1, sticky="w")
        status = self.hint(2, "")

        def check():
            keys = var.get().strip()
            try:
                if not keys:
                    raise ValueError("type or record a shortcut")
                for k in keys.split("+"):
                    sd._vk_for(k)
                status.config(text="✔ Valid shortcut", style="PanelGood.TLabel")
            except ValueError as e:
                status.config(text=f"✖ {e}", style="PanelBad.TLabel")

        def on_keys(*a):
            btn["keys"] = var.get().strip().lower()
            self.on_change()
            check()
        var.trace_add("write", on_keys)

        rec = ttk.Button(self.f, text="⏺  Record shortcut")
        rec.grid(row=1, column=1, sticky="w", pady=6)
        keymap = {"return": "enter", "escape": "esc", "prior": "pageup", "next": "pagedown",
                  "print": "printscreen"}

        def on_key(e):
            ks = e.keysym.lower()
            if ks.startswith(("control", "shift", "alt", "win", "super")):
                return "break"
            mods = []
            if e.state & 0x4:
                mods.append("ctrl")
            if e.state & 0x1:
                mods.append("shift")
            if e.state & 0x20000:
                mods.append("alt")
            var.set("+".join(mods + [keymap.get(ks, ks)]))
            self.win.unbind("<KeyPress>")
            rec.config(text="⏺  Record shortcut")
            return "break"

        def start():
            rec.config(text="Press the keys...")
            self.win.focus_set()
            self.win.bind("<KeyPress>", on_key)
        rec.config(command=start)
        self.hint(3, "E.g. ctrl+shift+m, alt+f4, f13. In Discord, create a keybind in "
                     "Settings → Keybinds and record the same one here.")
        check()

    def form_autoclick(self, btn):
        modes = [("toggle", "Until I press it again"), ("count", "A fixed number of clicks")]
        mouse = [("left", "Left"), ("right", "Right"), ("middle", "Middle")]
        cfg = {**sd.CLICKER_DEFAULTS, **btn}

        def spin(r, text, key, lo, hi, inc, cast, hint=None):
            self.row(r, text)
            var = tk.StringVar(value=str(cfg[key]))
            sp = ttk.Spinbox(self.f, from_=lo, to=hi, increment=inc, width=8, textvariable=var)
            sp.grid(row=r, column=1, sticky="w", pady=2)

            def on_change(*a):
                try:
                    btn[key] = max(lo, min(hi, cast(var.get())))
                except ValueError:
                    return
                self.on_change()
                speed_hint()
            var.trace_add("write", on_change)
            return sp

        self.row(0, "Mode")
        mode_cb = ttk.Combobox(self.f, state="readonly", values=[n for _, n in modes], width=28)
        mode_cb.current([m for m, _ in modes].index(cfg["mode"]) if cfg["mode"] in dict(modes) else 0)
        mode_cb.grid(row=0, column=1, sticky="w", pady=2)

        count_sp = spin(1, "Clicks", "count", 1, 100000, 10, int)
        spin(2, "Clicks per second", "cps", 1, 100, 1, int)
        spin(3, "Start after (s)", "delay", 0, 60, 1, int)
        speed = self.hint(4, "")

        def speed_hint():
            c = {**sd.CLICKER_DEFAULTS, **btn}
            try:
                cps, count = max(1, int(c["cps"])), int(c["count"])
            except (TypeError, ValueError):
                return
            if c["mode"] == "count":
                speed.config(text=f"{count} clicks in about {count / cps:.1f} s, then it stops by itself.")
            else:
                speed.config(text=f"{cps} clicks per second until you press the button again.")

        def on_mode(e=None):
            btn["mode"] = modes[mode_cb.current()][0]
            count_sp.config(state="normal" if btn["mode"] == "count" else "disabled")
            speed_hint()
            self.on_change()
        mode_cb.bind("<<ComboboxSelected>>", on_mode)
        count_sp.config(state="normal" if cfg["mode"] == "count" else "disabled")

        self.row(5, "Mouse button")
        mb = ttk.Combobox(self.f, state="readonly", values=[n for _, n in mouse], width=12)
        mb.current([m for m, _ in mouse].index(cfg["mouse"]) if cfg["mouse"] in dict(mouse) else 0)
        mb.grid(row=5, column=1, sticky="w", pady=2)

        def on_mouse(e=None):
            btn["mouse"] = mouse[mb.current()][0]
            self.on_change()
        mb.bind("<<ComboboxSelected>>", on_mouse)

        self.row(6, "Click at")
        where = ttk.Frame(self.f, style="Panel.TFrame")
        where.grid(row=6, column=1, sticky="w", pady=2)
        pos_lbl = ttk.Label(where, text="", style="Panel.TLabel")

        def show_pos():
            pos = btn.get("position")
            pos_lbl.config(text=f"Fixed point  x={pos[0]}, y={pos[1]}" if pos else "Wherever the mouse is")
        pos_lbl.pack(side="left")
        pick = ttk.Button(where, text="◎  Pick point")
        pick.pack(side="left", padx=(10, 4))

        def countdown(n):
            if n > 0:
                pick.config(text=f"Move the mouse there... {n}")
                self.win.after(1000, lambda: countdown(n - 1))
                return
            pt = ctypes.wintypes.POINT()
            ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
            btn["position"] = [pt.x, pt.y]
            pick.config(text="◎  Pick point")
            show_pos()
            self.on_change()
        pick.config(command=lambda: countdown(3))

        def clear_pos():
            btn.pop("position", None)
            show_pos()
            self.on_change()
        ttk.Button(where, text="Mouse position", command=clear_pos).pack(side="left")
        show_pos()

        self.hint(7, "Pick point: click it, then move the mouse to the spot within 3 seconds. "
                     "Press F8 at any time to stop every clicker. On the CYD the button turns red "
                     "while clicking; touch it again to stop.")
        speed_hint()

    def form_info(self, btn):
        self.row(0, "Show")
        cb = ttk.Combobox(self.f, state="readonly", values=[n for _, n in live.INFO_TYPES], width=30)
        kinds = [k for k, _ in live.INFO_TYPES]
        cur = btn.get("info", "clock")
        cb.current(kinds.index(cur) if cur in kinds else 0)
        cb.grid(row=0, column=1, sticky="w", pady=2)
        press = self.hint(1, live.INFO_PRESS.get(cur, ""))

        def on_kind(e=None):
            old = btn.get("info")
            btn["info"] = kinds[cb.current()]
            if btn.get("label") in ("", NEW_LABEL, live.INFO_LABEL.get(old)):
                btn["label"] = live.INFO_LABEL[btn["info"]]
                self.set_label(btn["label"])
            press.config(text=live.INFO_PRESS.get(btn["info"], ""))
            self.on_change(refresh_icon=True)
        cb.bind("<<ComboboxSelected>>", on_kind)
        self.hint(2, "The button updates by itself every second. The text above is only the "
                     "button's name in the editor; the CYD shows the live value.")

    def form_page(self, btn):
        self.row(0, "Page")
        names = [p["name"] for p in self.pages]
        cb = ttk.Combobox(self.f, state="readonly", values=names, width=28)
        cur = int(btn.get("page", 0))
        cb.current(cur if cur < len(names) else 0)
        cb.grid(row=0, column=1, sticky="w")

        def on_page(e=None):
            btn["page"] = cb.current()
            self.on_change(refresh_icon=True)
        cb.bind("<<ComboboxSelected>>", on_page)
        self.hint(1, "On the CYD you can also change page with the arrows at the top.")


class ActionDialog(Dialog):
    """Picks an action and its details. Result: the action's dict, or None."""

    def __init__(self, parent, title, act, options, pages, wait=False):
        super().__init__(parent, title, "640x560")
        self.act = copy.deepcopy(act) if act else {"action": options[0][0], **defaults_for(options[0][0])}
        self.options, self.pages = options, pages
        box = ttk.Frame(self, padding=20)
        box.pack(fill="both", expand=True)
        self.wait = None
        if wait:
            r = ttk.Frame(box)
            r.pack(fill="x", pady=(0, 12))
            ttk.Label(r, text="Wait before it (seconds)").pack(side="left")
            self.wait = tk.StringVar(value=f"{self.act.get('wait', 0):g}")
            ttk.Spinbox(r, from_=0, to=600, increment=0.5, width=8, textvariable=self.wait).pack(side="left", padx=10)
        self.cb = ttk.Combobox(box, state="readonly", values=[n for _, n in options], width=36)
        codes = [c for c, _ in options]
        self.cb.current(codes.index(self.act["action"]) if self.act["action"] in codes else 0)
        self.cb.pack(anchor="w", pady=(0, 12))
        self.cb.bind("<<ComboboxSelected>>", self.on_action)
        self.frame = ttk.Frame(box)
        self.frame.pack(fill="both", expand=True)
        self.form()
        bar = ttk.Frame(self, padding=(20, 0, 20, 20))
        bar.pack(fill="x", side="bottom")
        ttk.Button(bar, text="OK", style="Accent.TButton", command=self.ok).pack(side="right")
        ttk.Button(bar, text="Cancel", command=self.destroy).pack(side="right", padx=8)

    def form(self):
        ActionForm(self.frame, self.act, self.pages, lambda refresh_icon=False: None)

    def on_action(self, e=None):
        code = self.options[self.cb.current()][0]
        if code != self.act["action"]:
            self.act = {"action": code, **defaults_for(code)}
            self.form()

    def ok(self):
        if self.wait is not None:
            self.act.pop("wait", None)
            try:
                w = max(0.0, min(600.0, float(self.wait.get().replace(",", "."))))
            except ValueError:
                w = 0
            if w:
                self.act["wait"] = w
        self.result = self.act
        self.destroy()


# ---------------------------------------------------------------- editor

class Editor:
    def __init__(self, root, config_path, use_device=True, start_hidden=False, show_event=None):
        self.root = root
        self.show_event = show_event
        self.path = Path(config_path)
        self.ensure_config()
        self.cfg = self.read_config()
        self.page = 0
        self.sel = 0
        self.undo_stack, self.redo_stack = [], []  # config snapshots (JSON)
        self.clip = None  # copied button
        self.history = [deque(maxlen=64) for _ in range(4)]  # system monitor graphs
        self.dirty = False
        self.loading = False
        self.drag_from = None
        self.drag_over = None
        self.preview_muted = tk.BooleanVar(value=False)
        self.calls = queue.Queue()  # calls from other threads (tray)
        self.preview = Preview(icons.hex_rgb(BG))

        self.deck = None
        if use_device:
            self.deck = sd.StreamDeck(self.path)
            threading.Thread(target=self.deck.run_forever, daemon=True).start()
        self.info = self.deck.info if self.deck else live.LiveInfo()

        root.title("Stream Deck CYD")
        root.configure(bg=BG)
        root.minsize(1240, 780)
        w, h = min(1440, root.winfo_screenwidth() - 40), min(920, root.winfo_screenheight() - 90)
        root.geometry(f"{w}x{h}+{(root.winfo_screenwidth() - w) // 2}+{(root.winfo_screenheight() - h - 40) // 2}")
        if sv_ttk:
            sv_ttk.set_theme("dark")
        dark_title_bar(root)
        self._logo = ImageTk.PhotoImage(icons.logo(64))
        root.iconphoto(True, self._logo)
        self.build_ui()
        self.refresh_pages()
        self.select(0)
        for keys, fn in (("<Control-s>", self.save), ("<Control-z>", self.undo), ("<Control-y>", self.redo),
                         ("<Control-c>", self.copy_button), ("<Control-v>", self.paste_button),
                         ("<Delete>", self.clear_button)):
            root.bind(keys, lambda e, fn=fn, keys=keys: self.shortcut(e, fn, keys))
        root.protocol("WM_DELETE_WINDOW", self.on_close)

        self.tray = self.make_tray()
        if start_hidden and self.tray:
            root.withdraw()
        self.root.after(200, self.tick)

    # ---- file

    def ensure_config(self):
        if not self.path.exists():
            self.path.write_text(json.dumps({"port": "auto", "pages": [{"name": "Main", "buttons": []}]},
                                            indent=2), encoding="utf-8")

    _save_job = None

    @staticmethod
    def normalize(cfg):
        cfg.setdefault("port", "auto")
        for old in ("connection", "ble_name"):  # from the Bluetooth versions
            cfg.pop(old, None)
        pages = cfg.get("pages") or [{"name": "Main", "buttons": []}]
        for p in pages:
            btns = (p.get("buttons") or [])[:PER_PAGE]
            p["buttons"] = btns + [None] * (PER_PAGE - len(btns))
            p.setdefault("name", "Page")
        cfg["pages"] = pages[:sd.MAX_PAGES]
        return cfg

    def read_config(self):
        self._mtime = self.path.stat().st_mtime
        with open(self.path, encoding="utf-8") as f:
            self.cfg = self.normalize(json.load(f))
        self._saved = self.snapshot()
        return self.cfg

    def snapshot(self):
        """The configuration as it goes to config.json."""
        out = copy.deepcopy(self.cfg)
        for p in out["pages"]:
            for b in p["buttons"]:
                if b and b.get("icon") == "auto":
                    del b["icon"]
            while p["buttons"] and p["buttons"][-1] is None:
                p["buttons"].pop()
        return json.dumps(out, indent=2, ensure_ascii=False)

    def save(self, history=True):
        """Writes config.json; the CYD part of the app notices and updates the board."""
        if self._save_job:
            self.root.after_cancel(self._save_job)
            self._save_job = None
        text = self.snapshot()
        self.dirty = False
        if text == self._saved:
            return
        tmp = self.path.with_suffix(".json.tmp")
        try:
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError as e:
            self.dirty = True
            self._save_job = self.root.after(3000, self.save)
            self.flash(f"Could not save yet: {e}")
            return
        self._mtime = self.path.stat().st_mtime
        if history:
            self.undo_stack.append(self._saved)
            del self.undo_stack[:-100]
            self.redo_stack.clear()
        self._saved = text
        self.update_undo()
        self.flash("✔ Saved and sent to the CYD" if self.deck and self.deck.connected else "✔ Saved")

    def step_history(self, src, dst):
        self.save()  # what was being typed becomes a step of its own
        if not src:
            return
        dst.append(self._saved)
        self.cfg = self.normalize(json.loads(src.pop()))
        self.save(history=False)
        self.show_config()
        self.update_undo()

    def undo(self):
        self.step_history(self.undo_stack, self.redo_stack)

    def redo(self):
        self.save()
        self.step_history(self.redo_stack, self.undo_stack)

    def update_undo(self):
        self.undo_btn.config(state="normal" if self.undo_stack or self.dirty else "disabled")
        self.redo_btn.config(state="normal" if self.redo_stack else "disabled")

    def show_config(self):
        self.page = min(self.page, len(self.cfg["pages"]) - 1)
        self.refresh_pages()
        self.select(self.sel)

    def reload_if_changed(self):
        """config.json edited outside the editor (and nothing unsaved here): show the new one."""
        try:
            if self.dirty or self.path.stat().st_mtime == self._mtime:
                return
            before = self._saved
            self.cfg = self.read_config()
        except (OSError, ValueError):
            return  # missing or half-written file: try again on the next tick
        self.undo_stack.append(before)
        self.update_undo()
        self.show_config()

    def set_dirty(self):
        """Something changed: save in a moment (after the last key, when typing)."""
        self.dirty = True
        if self._save_job:
            self.root.after_cancel(self._save_job)
        self._save_job = self.root.after(700, self.save)
        self.update_undo()

    def export_profile(self):
        self.save()
        p = filedialog.asksaveasfilename(parent=self.root, title="Export profile", defaultextension=".json",
                                         initialfile="streamdeck-profile.json", filetypes=[("Profile", "*.json")])
        if p:
            Path(p).write_text(json.dumps({"pages": json.loads(self._saved)["pages"]}, indent=2, ensure_ascii=False),
                               encoding="utf-8")
            self.flash("✔ Profile exported")

    def import_profile(self):
        p = filedialog.askopenfilename(parent=self.root, title="Import profile", filetypes=[("Profile", "*.json")])
        if not p:
            return
        try:
            pages = self.normalize({"pages": sd.load_config(p)["pages"]})["pages"]
        except Exception as e:
            messagebox.showerror("Import profile", f"This file is not a valid profile: {e}")
            return
        runs = sum(1 for pg in pages for b in pg["buttons"] if b)
        if messagebox.askyesno("Import profile", f"Replace all your pages with the {len(pages)} pages and {runs} "
                               "buttons of this file? Buttons can open programs and type keys, so only import "
                               "profiles from people you trust.\n\nCtrl+Z brings your pages back."):
            self.cfg["pages"] = pages
            self.page = 0
            self.set_dirty()
            self.show_config()

    # ---- interface

    def build_ui(self):
        style = ttk.Style()
        style.configure("Title.TLabel", font=(UI_FONT + " Semibold", 18))
        style.configure("Section.TLabel", font=(UI_FONT, 9, "bold"), foreground=MUTED)
        style.configure("Head.TLabel", font=(UI_FONT + " Semibold", 14))
        style.configure("Muted.TLabel", foreground=MUTED)
        style.configure("Good.TLabel", foreground=GOOD)
        style.configure("Bad.TLabel", foreground=BAD)

        # top: title + status
        top = ttk.Frame(self.root, padding=(20, 14, 20, 6))
        top.pack(fill="x")
        ttk.Label(top, text="Stream Deck", style="Title.TLabel").pack(side="left")
        ttk.Label(top, text="  CYD", style="Muted.TLabel", font=(UI_FONT, 12)).pack(side="left", pady=(6, 0))
        ttk.Button(top, text="⚙  Settings", command=self.open_settings).pack(side="right", padx=(12, 0))
        self.status_lbl = ttk.Label(top, text="", style="Muted.TLabel")
        self.status_lbl.pack(side="right")
        self.update_btn = ttk.Button(top, text="⬆  Update firmware", style="Accent.TButton", command=self.open_flasher)
        self.status_dot = tk.Canvas(top, width=12, height=12, highlightthickness=0, bg=BG)
        self.status_dot.pack(side="right", padx=8)

        # page tabs
        tabs_row = ttk.Frame(self.root, padding=(20, 4, 20, 0))
        tabs_row.pack(fill="x")
        self.tabs = ttk.Frame(tabs_row)
        self.tabs.pack(side="left")
        menu_look = dict(tearoff=0, bg=PANEL, fg=TEXT, activebackground=ACCENT, activeforeground="black", bd=0)
        self.add_menu = tk.Menu(self.root, **menu_look)
        for kind, name, _ in PAGE_TYPES:
            self.add_menu.add_command(label=name, command=lambda k=kind: self.page_add(k))
        add = ttk.Button(tabs_row, text="＋ Page")
        add.pack(side="left", padx=(8, 0))
        add.config(command=lambda: self.add_menu.tk_popup(add.winfo_rootx(), add.winfo_rooty() + add.winfo_height()))
        self.btn_menu = tk.Menu(self.root, **menu_look)
        self.btn_menu.add_command(label="Copy", accelerator="Ctrl+C", command=self.copy_button)
        self.btn_menu.add_command(label="Paste", accelerator="Ctrl+V", command=self.paste_button)
        self.btn_menu.add_command(label="Duplicate", command=self.duplicate_button)
        self.btn_menu.add_separator()
        self.btn_menu.add_command(label="Clear", accelerator="Del", command=self.clear_button)
        self.page_menu = tk.Menu(self.root, **menu_look)
        self.page_menu.add_command(label="Page settings...", command=self.page_settings)
        self.page_menu.add_command(label="Rename page", command=self.page_rename)
        self.page_menu.add_command(label="Move left", command=lambda: self.page_move(-1))
        self.page_menu.add_command(label="Move right", command=lambda: self.page_move(1))
        self.page_menu.add_separator()
        self.page_menu.add_command(label="Delete page", command=self.page_delete)
        self.page_menu.add_separator()
        self.page_menu.add_command(label="Export profile...", command=self.export_profile)
        self.page_menu.add_command(label="Import profile...", command=self.import_profile)
        more = ttk.Button(tabs_row, text="⋯", width=3)
        more.pack(side="left", padx=4)
        more.config(command=lambda: self.page_menu.tk_popup(more.winfo_rootx(), more.winfo_rooty() + more.winfo_height()))

        body = ttk.Frame(self.root, padding=(20, 12, 20, 0))
        body.pack(fill="both", expand=True)

        # left: preview of the board
        left = ttk.Frame(body)
        left.pack(side="left", fill="y")
        w, h = self.preview.size
        self.canvas = tk.Canvas(left, width=w, height=h, bg=BG, highlightthickness=0, cursor="hand2")
        self.canvas.pack()
        self.canvas.bind("<ButtonPress-1>", self.on_press)
        self.canvas.bind("<B1-Motion>", self.on_drag)
        self.canvas.bind("<ButtonRelease-1>", self.on_release)
        self.canvas.bind("<Button-3>", self.on_right_click)
        hint = ttk.Frame(left)
        hint.pack(fill="x", pady=(10, 0))
        ttk.Label(hint, text="Click to edit  •  drag to swap places  •  "
                             "right-click to copy and paste", style="Muted.TLabel").pack(side="left")
        ttk.Checkbutton(left, text="Preview the active state (mic muted, clicker or timer running)", style="Switch.TCheckbutton",
                        variable=self.preview_muted, command=self.draw).pack(anchor="w", pady=8)

        # right: properties of the button (or about a ready-made page)
        right = tk.Frame(body, bg=PANEL, padx=20, pady=16, highlightthickness=1,
                         highlightbackground=CARD_BORDER)
        right.pack(side="left", fill="both", expand=True, padx=(20, 0))
        inner = ttk.Frame(right, style="Panel.TFrame")
        self.special = ttk.Frame(right, style="Panel.TFrame")
        self.special_title = ttk.Label(self.special, style="PanelHead.TLabel")
        self.special_title.pack(anchor="w")
        self.special_text = ttk.Label(self.special, style="PanelMuted.TLabel", wraplength=460, justify="left")
        self.special_text.pack(anchor="w", pady=(8, 16))
        ttk.Button(self.special, text="Page settings...", command=self.page_settings).pack(anchor="w")
        style.configure("Panel.TFrame", background=PANEL)
        style.configure("Panel.TLabel", background=PANEL)
        style.configure("PanelMuted.TLabel", background=PANEL, foreground=MUTED)
        style.configure("PanelSection.TLabel", background=PANEL, foreground=MUTED, font=(UI_FONT, 9, "bold"))
        style.configure("PanelHead.TLabel", background=PANEL, font=(UI_FONT + " Semibold", 14))
        style.configure("PanelGood.TLabel", background=PANEL, foreground=GOOD)
        style.configure("PanelBad.TLabel", background=PANEL, foreground=BAD)
        style.configure("Panel.TCheckbutton", background=PANEL)
        inner.pack(fill="both", expand=True)
        self.panel = inner

        self.title_lbl = ttk.Label(inner, text="", style="PanelHead.TLabel")
        self.title_lbl.pack(anchor="w")
        self.subtitle_lbl = ttk.Label(inner, text="", style="PanelMuted.TLabel")
        self.subtitle_lbl.pack(anchor="w", pady=(0, 12))

        ttk.Label(inner, text="APPEARANCE", style="PanelSection.TLabel").pack(anchor="w")
        look = ttk.Frame(inner, style="Panel.TFrame")
        look.pack(fill="x", pady=(6, 0))

        # icon
        icon_box = ttk.Frame(look, style="Panel.TFrame")
        icon_box.pack(side="left", anchor="n")
        self.icon_canvas = tk.Canvas(icon_box, width=84, height=84, bg=PANEL, highlightthickness=0,
                                     cursor="hand2")
        self.icon_canvas.pack()
        self.icon_canvas.bind("<Button-1>", lambda e: self.choose_icon())
        self.icon_btn = ttk.Button(icon_box, text="Change icon", command=self.choose_icon)
        self.icon_btn.pack(pady=(6, 0))

        # text and color
        fields = ttk.Frame(look, style="Panel.TFrame")
        fields.pack(side="left", fill="x", expand=True, padx=(18, 0))
        row = ttk.Frame(fields, style="Panel.TFrame")
        row.pack(fill="x")
        ttk.Label(row, text="Text", style="Panel.TLabel").pack(side="left")
        self.label_count = ttk.Label(row, text="", style="PanelMuted.TLabel")
        self.label_count.pack(side="right")
        self.label_txt = tk.Text(fields, height=2, width=26, font=(UI_FONT, 11), wrap="none", bg=FIELD,
                                 fg=TEXT, insertbackground=TEXT, relief="flat", padx=8, pady=6,
                                 highlightthickness=1, highlightbackground="#3A3A3A", highlightcolor=ACCENT)
        self.label_txt.pack(fill="x", pady=(4, 4))
        self.label_txt.bind("<KeyRelease>", self.on_label)
        self.show_label = tk.BooleanVar(value=True)
        self.show_label_chk = ttk.Checkbutton(fields, text="Show text on the button (off = big icon)",
                                              style="Switch.TCheckbutton", variable=self.show_label,
                                              command=self.on_show_label)
        self.show_label_chk.pack(anchor="w", pady=(2, 10))

        ttk.Label(fields, text="Color", style="Panel.TLabel").pack(anchor="w")
        crow = ttk.Frame(fields, style="Panel.TFrame")
        crow.pack(fill="x", pady=(4, 0))
        self.swatches = tk.Canvas(crow, height=30, width=len(PALETTE) * 26, bg=PANEL, highlightthickness=0,
                                  cursor="hand2")
        self.swatches.pack(side="left")
        self.swatches.bind("<Button-1>", self.on_swatch)
        ttk.Button(crow, text="Other...", command=lambda: self.pick_color("color")).pack(side="left", padx=8)

        ttk.Separator(inner).pack(fill="x", pady=16)
        ttk.Label(inner, text="ACTION", style="PanelSection.TLabel").pack(anchor="w")
        self.action_cb = ttk.Combobox(inner, state="readonly", values=[n for _, n in ACTIONS], width=32)
        self.action_cb.pack(anchor="w", pady=(6, 10))
        self.action_cb.bind("<<ComboboxSelected>>", self.on_action)
        self.dyn = ttk.Frame(inner, style="Panel.TFrame")
        self.dyn.pack(fill="x")

        hold = ttk.Frame(inner, style="Panel.TFrame")
        hold.pack(fill="x", pady=(14, 0))
        ttk.Label(hold, text="WHEN HELD", style="PanelSection.TLabel").pack(side="left")
        self.hold_lbl = ttk.Label(hold, text="", style="Panel.TLabel")
        self.hold_lbl.pack(side="left", padx=12)
        self.hold_btn = ttk.Button(hold, text="Set...", command=self.edit_hold)
        self.hold_btn.pack(side="left")
        self.hold_clear = ttk.Button(hold, text="Remove", command=self.clear_hold)
        self.hold_clear.pack(side="left", padx=6)

        acts = ttk.Frame(inner, style="Panel.TFrame")
        acts.pack(fill="x", side="bottom")
        self.test_btn = ttk.Button(acts, text="▶  Test on PC", command=self.test_button)
        self.test_btn.pack(side="left")
        ttk.Button(acts, text="⧉  Copy", command=self.copy_button).pack(side="left", padx=(8, 0))
        ttk.Button(acts, text="Paste", command=self.paste_button).pack(side="left", padx=8)
        ttk.Button(acts, text="🗑  Clear", command=self.clear_button).pack(side="left")

        # bottom
        bottom = ttk.Frame(self.root, padding=(20, 12, 20, 16))
        bottom.pack(fill="x", side="bottom")
        self.redo_btn = ttk.Button(bottom, text="↷  Redo", command=self.redo, state="disabled")
        self.redo_btn.pack(side="right")
        self.undo_btn = ttk.Button(bottom, text="↶  Undo", command=self.undo, state="disabled")
        self.undo_btn.pack(side="right", padx=8)
        ttk.Label(bottom, text="Changes are saved and sent to the CYD by themselves",
                  style="Muted.TLabel").pack(side="right", padx=8)
        self.flash_lbl = ttk.Label(bottom, text="", style="Good.TLabel")
        self.flash_lbl.pack(side="left")

    def flash(self, msg):
        self.flash_lbl.config(text=msg)
        if self._flash_job:
            self.root.after_cancel(self._flash_job)
        self._flash_job = self.root.after(4000, lambda: self.flash_lbl.config(text=""))

    _flash_job = None

    # ---- pages

    def cur_page(self):
        return self.cfg["pages"][self.page]

    def cur_btn(self):
        return self.cur_page()["buttons"][self.sel]

    def refresh_pages(self):
        for w in self.tabs.winfo_children():
            w.destroy()
        for i, p in enumerate(self.cfg["pages"]):
            auto = "  ⚡" if p.get("apps") else ""
            b = ttk.Button(self.tabs, text=p["name"] + auto, command=lambda i=i: self.goto_page(i),
                           style="Accent.TButton" if i == self.page else "TButton")
            b.pack(side="left", padx=(0, 6))
            b.bind("<Button-3>", lambda e, i=i: (self.goto_page(i), self.page_menu.tk_popup(e.x_root, e.y_root)))
            b.bind("<Double-Button-1>", lambda e, i=i: (self.goto_page(i), self.page_settings()))

    def goto_page(self, p):
        self.page = p
        self.refresh_pages()
        self.select(self.sel)

    def page_add(self, kind="buttons"):
        if len(self.cfg["pages"]) >= sd.MAX_PAGES:
            messagebox.showinfo("Pages", f"The maximum is {sd.MAX_PAGES} pages.")
            return
        if kind == "buttons":
            name = simpledialog.askstring("New page", "Page name:", parent=self.root,
                                          initialvalue=f"Page {len(self.cfg['pages']) + 1}")
            if not name:
                return
            page = {"name": name, "buttons": [None] * PER_PAGE}
        else:
            page = {"name": PAGE_TYPE_NAME[kind].split()[-1].capitalize(), "type": kind, "buttons": [None] * PER_PAGE}
        self.cfg["pages"].append(page)
        self.set_dirty()
        self.goto_page(len(self.cfg["pages"]) - 1)

    def page_settings(self):
        res = PageSettingsDialog(self.root, self.cur_page()).run()
        if not res:
            return
        page = self.cur_page()
        page["name"] = res["name"] or page["name"]
        if res["apps"]:
            page["apps"] = res["apps"]
        else:
            page.pop("apps", None)
        self.set_dirty()
        self.refresh_pages()
        self.select(self.sel)

    def page_rename(self):
        name = simpledialog.askstring("Rename page", "Page name:", parent=self.root,
                                      initialvalue=self.cur_page()["name"])
        if name:
            self.cur_page()["name"] = name
            self.set_dirty()
            self.refresh_pages()
            self.draw()

    def page_delete(self):
        if len(self.cfg["pages"]) == 1:
            messagebox.showinfo("Pages", "There must be at least one page.")
            return
        if not messagebox.askyesno("Delete page", f"Delete the page \"{self.cur_page()['name']}\" and its buttons?"):
            return
        del self.cfg["pages"][self.page]
        gone = self.page
        self.fix_page_links(lambda old: 0 if old == gone else (old - 1 if old > gone else old))
        self.page = max(0, self.page - 1)
        self.set_dirty()
        self.goto_page(self.page)

    def page_move(self, delta):
        a, b = self.page, self.page + delta
        pages = self.cfg["pages"]
        if not 0 <= b < len(pages):
            return
        pages[a], pages[b] = pages[b], pages[a]
        self.fix_page_links(lambda old: b if old == a else (a if old == b else old))
        self.set_dirty()
        self.goto_page(b)

    def fix_page_links(self, remap):
        """Keeps every "Go to page" (also held and in steps) pointing to the right page."""
        for p in self.cfg["pages"]:
            for btn in p["buttons"]:
                for act in sd.all_actions(btn):
                    if act.get("action") == "page":
                        act["page"] = remap(int(act.get("page", 0)))

    # ---- preview

    def connected(self):
        return bool(self.deck and self.deck.connected)

    def state(self, i):
        """State of button i of this page: the real one, or the one being previewed."""
        if self.preview_muted.get():
            btn = self.cur_page()["buttons"][i] or {}
            return sd.State(True, True, sd.timer_seconds(btn) * 0.7, self.deck.output if self.deck else None)
        return self.deck.state(self.page, i) if self.deck else sd.State()

    def draw(self):
        img = self.preview.render(self.cfg, self.page, self.sel,
                                  self.drag_over if self.drag_from is not None else None,
                                  self.connected(), self.state, self.info, self.history)
        self._photo = ImageTk.PhotoImage(img)
        self.canvas.delete("all")
        self.canvas.create_image(0, 0, image=self._photo, anchor="nw")

    def hit(self, e):
        return self.preview.hit(e.x, e.y, sd.page_type(self.cur_page()))

    def on_right_click(self, e):
        h = self.hit(e)
        if isinstance(h, int):
            self.select(h)
            self.btn_menu.entryconfig("Paste", state="normal" if self.clip else "disabled")
            self.btn_menu.tk_popup(e.x_root, e.y_root)

    # ---- copy and paste

    def shortcut(self, e, fn, keys):
        """Ctrl+C, Ctrl+V and Del keep their usual meaning inside text fields."""
        typing = e.widget.winfo_class() in ("Text", "Entry", "TEntry", "TSpinbox", "TCombobox")
        if typing and keys in ("<Control-c>", "<Control-v>", "<Delete>"):
            return None
        fn()
        return "break"

    def is_buttons(self):
        return sd.page_type(self.cur_page()) == "buttons"

    def copy_button(self):
        if self.is_buttons() and self.cur_btn():
            self.clip = copy.deepcopy(self.cur_btn())
            self.flash("Button copied. Select another place (on any page) and press Ctrl+V.")

    def put_button(self, i, btn):
        self.cur_page()["buttons"][i] = btn
        self.set_dirty()
        self.select(i)

    def paste_button(self):
        if self.is_buttons() and self.clip:
            self.put_button(self.sel, copy.deepcopy(self.clip))

    def duplicate_button(self):
        btns = self.cur_page()["buttons"]
        if self.cur_btn():
            if None not in btns:
                self.flash("This page has no empty place.")
                return
            self.put_button(btns.index(None), copy.deepcopy(self.cur_btn()))

    def on_press(self, e):
        self.canvas.focus_set()
        h = self.hit(e)
        if h in ("prev", "next"):
            n = len(self.cfg["pages"])
            if n > 1:
                self.goto_page((self.page + (1 if h == "next" else -1)) % n)
            return
        if isinstance(h, int):
            self.drag_from = h
            self.drag_over = h
            self.select(h)

    def on_drag(self, e):
        if self.drag_from is None:
            return
        h = self.hit(e)
        h = h if isinstance(h, int) else None
        if h != self.drag_over:
            self.drag_over = h
            self.draw()

    def on_release(self, e):
        a, b = self.drag_from, self.drag_over
        self.drag_from = None
        if a is not None and b is not None and a != b:
            btns = self.cur_page()["buttons"]
            btns[a], btns[b] = btns[b], btns[a]
            self.set_dirty()
            self.select(b)
        else:
            self.draw()

    # ---- form

    def select(self, i):
        self.sel = i
        kind = sd.page_type(self.cur_page())
        if kind == "buttons":
            self.special.pack_forget()
            self.panel.pack(fill="both", expand=True)
            self.load_fields()
        else:
            self.panel.pack_forget()
            self.special.pack(fill="both", expand=True)
            self.special_title.config(text=PAGE_TYPE_NAME[kind])
            self.special_text.config(text=next(d for k, _, d in PAGE_TYPES if k == kind))
        self.draw()

    def load_fields(self):
        self.loading = True
        btn = self.cur_btn()
        self.title_lbl.config(text=(sd._clean(btn.get("label", ""), 40).replace("^", " ") or "Button without text")
                              if btn else "Empty slot")
        self.subtitle_lbl.config(text=f"Button {self.sel + 1}  ·  row {self.sel // COLS + 1}, column {self.sel % COLS + 1}"
                                      f"  ·  page {self.cur_page()['name']}")
        self.action_cb.set(ACTION_NAME.get(btn["action"], "") if btn else ACTION_NAME["none"])
        self.label_txt.config(state="normal")
        self.label_txt.delete("1.0", "end")
        if btn:
            self.label_txt.insert("1.0", btn.get("label", ""))
        self.label_txt.config(state="normal" if btn else "disabled", bg=FIELD if btn else PANEL)
        self.show_label.set(btn.get("show_label", True) if btn else True)
        state = "normal" if btn else "disabled"
        for w in (self.show_label_chk, self.icon_btn, self.test_btn, self.hold_btn):
            w.config(state=state)
        self.update_count()
        self.draw_swatches()
        self.draw_icon_box()
        self.build_dyn()
        self.show_hold()
        self.loading = False

    def changed(self, refresh_icon=False):
        if not self.loading:
            self.set_dirty()
            self.draw()
            if refresh_icon:
                self.draw_icon_box()
                self.update_count()

    def draw_swatches(self):
        c = self.swatches
        c.delete("all")
        btn = self.cur_btn()
        cur = (btn.get("color", "") if btn else "").upper()
        for n, col in enumerate(PALETTE):
            x = n * 26 + 14
            if col.upper() == cur:
                c.create_oval(x - 13, 2, x + 13, 28, outline=TEXT, width=2)
            c.create_oval(x - 10, 5, x + 10, 25, fill=col, outline="#555" if col == "#ECEFF1" else col)

    def draw_icon_box(self):
        c = self.icon_canvas
        c.delete("all")
        btn = self.cur_btn()
        if not btn:
            c.create_rectangle(2, 2, 82, 82, outline="#3A3A3A", dash=(4, 3))
            return
        v = sd.button_view(btn, self.state(self.sel), self.info)
        color = v.color
        muted = btn.get("action") == "mic_mute" and v.active
        img = icons.render(btn, color, 64, muted, self.page, running=v.active, art=v.art)
        tile = Image.new("RGB", (84, 84), icons.hex_rgb(PANEL))
        mask = Image.new("L", (84 * 4, 84 * 4), 0)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, 84 * 4 - 1, 84 * 4 - 1), 14 * 4, fill=255)
        bgc = Image.new("RGB", (84, 84), icons.hex_rgb(color))
        tile.paste(bgc, (0, 0), mask.resize((84, 84), Image.LANCZOS))
        if img is not None:
            tile.paste(img, (10, 10))
        else:
            ImageDraw.Draw(tile).text((42, 42), "no\nicon", fill=icons.text_rgb(icons.hex_rgb(color)),
                                      anchor="mm", align="center", font=self.preview.fonts[13].font_variant(size=13))
        self._icon_photo = ImageTk.PhotoImage(tile)
        c.create_image(0, 0, image=self._icon_photo, anchor="nw")

    def on_swatch(self, e):
        n = e.x // 26
        if 0 <= n < len(PALETTE):
            self.set_field("color", PALETTE[n])

    def set_field(self, key, value):
        btn = self.cur_btn()
        if not btn:
            return
        btn[key] = value
        self.draw_swatches()
        self.changed(refresh_icon=True)

    def pick_color(self, key):
        btn = self.cur_btn()
        if not btn:
            return
        _, hx = colorchooser.askcolor(color=btn.get(key, "#333333"), parent=self.root, title="Choose a color")
        if hx:
            self.set_field(key, hx.upper())
            return hx.upper()

    def choose_icon(self):
        btn = self.cur_btn()
        if not btn:
            return
        res = IconPicker(self.root, btn.get("color", "#455A64")).run()
        if res is None:
            return
        if res == "auto":
            btn.pop("icon", None)
        else:
            btn["icon"] = res
        self.changed(refresh_icon=True)

    def on_show_label(self):
        btn = self.cur_btn()
        if not btn:
            return
        if self.show_label.get():
            btn.pop("show_label", None)
        else:
            btn["show_label"] = False
        self.changed()
        self.update_count()

    def update_count(self):
        btn = self.cur_btn()
        if not btn:
            self.label_count.config(text="")
            return
        label = btn.get("label", "")
        n = len(sd._clean(label, 999).encode("utf-8"))
        lines = label.count("\n") + 1
        bad = n > LABEL_LIMIT or lines > 3
        # with an icon the text is a single line under it: warn if it will be cut
        has_icon = btn.get("show_label", True) and icons.resolve(btn) is not None
        cut = has_icon and not self.preview.caption_fits(label)
        if bad:
            msg, style = "  too long!", "PanelBad.TLabel"
        elif cut:
            msg, style = "  ·  cut under the icon, use a short name", "PanelBad.TLabel"
        else:
            msg, style = "  ·  Enter = new line", "PanelMuted.TLabel"
        self.label_count.config(text=f"{n}/{LABEL_LIMIT}{msg}", style=style)

    def on_label(self, e=None):
        btn = self.cur_btn()
        if self.loading or not btn:
            return
        btn["label"] = self.label_txt.get("1.0", "end-1c")
        self.title_lbl.config(text=sd._clean(btn["label"], 40).replace("^", " ") or "Button without text")
        self.update_count()
        self.changed()

    def on_action(self, e=None):
        code = ACTIONS[self.action_cb.current()][0]
        btns = self.cur_page()["buttons"]
        old = btns[self.sel]
        if code == "none":
            btns[self.sel] = None
        elif not old or old.get("action") != code:
            label = (old or {}).get("label") or NEW_LABEL
            if label == NEW_LABEL or label in DEFAULT_LABEL.values():
                label = DEFAULT_LABEL.get(code, NEW_LABEL)
            new = {"label": label, "color": (old or {}).get("color", "#455A64"), "action": code,
                   **defaults_for(code)}
            for keep in ("icon", "show_label", "hold"):
                if old and keep in old:
                    new[keep] = old[keep]
            btns[self.sel] = new
        self.set_dirty()
        self.select(self.sel)

    def clear_button(self):
        if self.is_buttons() and self.cur_btn():
            self.put_button(self.sel, None)

    # ---- what the button does when held

    def show_hold(self):
        btn = self.cur_btn()
        act = (btn or {}).get("hold")
        self.hold_lbl.config(text=describe(act, self.cfg["pages"]) if act else "Nothing",
                             style="Panel.TLabel" if act else "PanelMuted.TLabel")
        self.hold_btn.config(text="Change..." if act else "Set...")
        self.hold_clear.config(state="normal" if act else "disabled")

    def edit_hold(self):
        btn = self.cur_btn()
        if btn:
            res = ActionDialog(self.root, "When held", btn.get("hold"), HOLD_ACTIONS, self.cfg["pages"]).run()
            if res:
                btn["hold"] = res
                self.show_hold()
                self.changed()

    def clear_hold(self):
        btn = self.cur_btn()
        if btn and btn.pop("hold", None):
            self.show_hold()
            self.changed()

    def build_dyn(self):
        btn = self.cur_btn()
        if btn:
            ActionForm(self.dyn, btn, self.cfg["pages"], self.changed, self.suggest_label, self.set_label)
        else:
            for w in self.dyn.winfo_children():
                w.destroy()
            ttk.Label(self.dyn, text="Pick an action above to create a button here.", style="PanelMuted.TLabel").grid()

    def suggest_label(self, name):
        """Uses the name of the game or program if the button has no name yet."""
        btn = self.cur_btn()
        if btn.get("label", "").strip() in ("", NEW_LABEL):
            btn["label"] = name[:LABEL_LIMIT]
            self.set_label(btn["label"])

    def set_label(self, text):
        self.loading = True
        self.label_txt.delete("1.0", "end")
        self.label_txt.insert("1.0", text)
        self.title_lbl.config(text=text)
        self.update_count()
        self.loading = False

    # ---- test

    def test_autoclick(self, btn):
        c = getattr(self, "_test_clicker", None)
        if c and c.running:
            c.stop()
            self.flash("Clicker stopped.")
            return
        self._test_clicker = sd.AutoClicker(btn)
        delay = int({**sd.CLICKER_DEFAULTS, **btn}["delay"])
        self.flash(f"Clicking{f' in {delay} s' if delay else ''}... press Test again or F8 to stop.")

    def test_steps(self, steps):
        def work():
            try:
                for st in steps:
                    time.sleep(float(st.get("wait", 0) or 0))
                    if st.get("action") != "page":
                        sd.run_basic(st)
            except Exception as e:
                self.calls.put(lambda e=e: messagebox.showerror("Test", f"It did not work: {e}"))
        threading.Thread(target=work, daemon=True).start()

    def test_button(self):
        btn = copy.deepcopy(self.cur_btn())
        if not btn:
            return
        try:
            a = btn["action"]
            if a == "autoclick":
                self.test_autoclick(btn)
            elif a == "page":
                self.goto_page(min(int(btn.get("page", 0)), len(self.cfg["pages"]) - 1))
            elif a == "timer":
                self.flash("The timer runs on the CYD: touch the button there.")
            elif a == "multi":
                self.test_steps(btn.get("steps", []))
                self.flash("Running the steps...")
            elif a in ("hotkey", "text"):
                self.test_steps([{**btn, "wait": 2}])
                self.flash("It will be typed in 2 s. Click the target window.")
            else:
                sd.run_basic(btn)
                if a == "mic_mute":
                    self.flash("Microphone " + ("muted" if audio.mic_is_muted() else "on"))
        except Exception as e:
            messagebox.showerror("Test", f"It did not work: {e}")

    # ---- status, tray and closing

    def open_flasher(self):
        self.save()
        FlashDialog(self.root, self.deck).run()

    def open_settings(self):
        res = SettingsDialog(self.root, self.cfg, self.deck, on_flash=self.open_flasher).run()
        if res and any(self.cfg.get(k) != v for k, v in res.items()):
            self.cfg.update(res)
            self.save()

    LIVE = ("info", "timer", "mic_mute", "audio_out", "autoclick", "multi")

    def tick(self):
        while _tk_trash:
            original, obj = _tk_trash.popleft()
            original(obj)
        while not self.calls.empty():
            self.calls.get()()
        if getattr(self, "_quitting", False):
            return
        if self.show_event and _kernel32.WaitForSingleObject(self.show_event, 0) == 0:
            self.show()  # someone opened the app again: bring this window up
        self.reload_if_changed()
        on = self.connected()
        self.status_lbl.config(text=self.deck.status if self.deck else "Edit-only mode (not connected to the CYD)")
        self.status_dot.delete("all")
        self.status_dot.create_oval(1, 1, 11, 11, fill=GOOD if on else BAD, outline="")
        old_fw = self.deck and (self.deck.old_firmware or on and self.deck.firmware != sd.FIRMWARE_VERSION)
        if bool(old_fw) != self._old_fw:
            self._old_fw = bool(old_fw)
            if old_fw:
                self.update_btn.pack(side="right", padx=(12, 0), before=self.status_lbl)
            else:
                self.update_btn.pack_forget()
        if on != self._was_on:
            self._was_on = on
            self.draw()
        self._ticks += 1
        if self._ticks % 2 == 0:
            for h, (_, _, pct, _) in zip(self.history, self.info.cards()):
                h.append(max(0, min(100, pct)))
            live_now = not self.is_buttons() or any(b and b.get("action") in self.LIVE for b in self.cur_page()["buttons"])
            if live_now and self.root.state() != "withdrawn" and self.drag_from is None:
                self.draw()
                if self.is_buttons() and (self.cur_btn() or {}).get("action") in self.LIVE:
                    self.draw_icon_box()
        self.root.after(500, self.tick)

    _ticks, _was_on, _old_fw = 0, None, False

    def make_tray(self):
        try:
            import pystray
        except ImportError:
            return None
        img = icons.logo(64)
        menu = pystray.Menu(
            pystray.MenuItem("Open editor", lambda: self.calls.put(self.show), default=True),
            pystray.MenuItem("Quit", lambda: self.calls.put(self.quit)),
        )
        icon = pystray.Icon("streamdeck_cyd", img, "Stream Deck CYD", menu)
        icon.run_detached()
        return icon

    def show(self):
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    def on_close(self):
        self.save()
        if self.tray:
            self.root.withdraw()
            if not getattr(self, "_told", False):
                self._told = True
                try:
                    self.tray.notify("Still running here in the tray. Right-click to quit.",
                                     "Stream Deck CYD")
                except Exception:
                    pass
        else:
            self.quit()

    def quit(self):
        self.save()
        self._quitting = True
        c = getattr(self, "_test_clicker", None)
        if c:
            c.stop()
        if self.deck:
            self.deck.stop.set()
        if self.tray:
            self.tray.stop()
        self.root.destroy()


_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel32.CreateMutexW.restype = ctypes.wintypes.HANDLE
_kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.wintypes.BOOL, ctypes.wintypes.LPCWSTR]
_kernel32.CreateEventW.restype = ctypes.wintypes.HANDLE
_kernel32.CreateEventW.argtypes = [ctypes.c_void_p, ctypes.wintypes.BOOL, ctypes.wintypes.BOOL,
                                   ctypes.wintypes.LPCWSTR]
_kernel32.SetEvent.argtypes = [ctypes.wintypes.HANDLE]
_kernel32.WaitForSingleObject.argtypes = [ctypes.wintypes.HANDLE, ctypes.wintypes.DWORD]
_kernel32.WaitForSingleObject.restype = ctypes.wintypes.DWORD
_instance_mutex = None


def single_instance():
    """Only one copy may talk to the CYD. Returns the 'show window' event for the first copy,
    or None after asking the copy that is already running to show itself."""
    global _instance_mutex
    _instance_mutex = _kernel32.CreateMutexW(None, False, "Local\\StreamDeckCYD.Editor")
    already = ctypes.get_last_error() == 183  # ERROR_ALREADY_EXISTS
    event = _kernel32.CreateEventW(None, False, False, "Local\\StreamDeckCYD.Show")
    if already:
        _kernel32.SetEvent(event)
        return None
    return event


def main():
    ap = argparse.ArgumentParser(description="Stream Deck CYD - editor")
    ap.add_argument("--config", default=None)
    ap.add_argument("--minimized", action="store_true", help="start hidden in the tray")
    ap.add_argument("--no-device", action="store_true", help="do not connect to the CYD")
    args = ap.parse_args()
    sd.setup_logging()
    sd.setup_crash_log()

    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)  # sharp window on scaled displays
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("StreamDeckCYD.Editor")  # own taskbar icon
    except Exception:
        pass

    show_event = None
    if not args.no_device:
        show_event = single_instance()
        if show_event is None:
            return  # already running: it was asked to show its window

    root = tk.Tk()
    Editor(root, args.config or sd.default_config_path(), use_device=not args.no_device,
           start_hidden=args.minimized, show_event=show_event)
    root.mainloop()


if __name__ == "__main__":
    main()
