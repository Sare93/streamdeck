"""Stream Deck CYD - visual editor.

Shows a realistic preview of the CYD and lets you edit every button (text,
color, icon and action); when you save, the board updates right away. While
it is open (or sitting in the Windows tray) it is also the app that talks to
the CYD, over USB or Bluetooth.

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
import winreg
from pathlib import Path
from tkinter import colorchooser, filedialog, messagebox, simpledialog, ttk

from PIL import Image, ImageDraw, ImageFont, ImageTk

import icons
import live
import streamdeck as sd

try:
    import sv_ttk
except ImportError:
    sv_ttk = None

# ---------------------------------------------------------------- tema

BG = "#1C1C1C"
PANEL = BG  # mesmo fundo do tema (os widgets do sv_ttk nao aceitam outra cor de fundo)
CARD_BORDER = "#333333"
FIELD = "#2D2D2D"
TEXT = "#F2F2F2"
MUTED = "#9A9A9A"
ACCENT = "#57C8FF"
GOOD = "#6CCB5F"
BAD = "#FF6B6B"
UI_FONT = "Segoe UI"

# ---------------------------------------------------------------- geometria da CYD (igual ao firmware)

SCREEN_W, SCREEN_H, HEADER_H = 320, 240, 30
COLS, ROWS = 4, 3
PER_PAGE = COLS * ROWS
BTN_W, BTN_H, MARGIN, RADIUS = 80, 70, 4, 10
LABEL_LIMIT = 31
MAX_TEXT_W = BTN_W - 2 * MARGIN - 6

DEV_BG = (11, 13, 16)
DEV_HEADER = (22, 25, 31)
DEV_MUTED = (104, 108, 104)

S = 2        # escala da previa na tela do PC
SS = 4       # superamostragem para bordas suaves
PAD = 30     # moldura amarela em volta da tela (pixels da previa)

ACTIONS = [
    ("none", "Empty"),
    ("media", "Media / volume"),
    ("mic_mute", "Mute microphone"),
    ("open", "Open program / game"),
    ("hotkey", "Keyboard shortcut"),
    ("page", "Go to page"),
    ("autoclick", "Auto clicker"),
    ("info", "Live info"),
]
ACTION_NAME = dict(ACTIONS)
ACTION_CODE = {v: k for k, v in ACTIONS}

MEDIA = [
    ("play_pause", "Play / Pause"),
    ("prev", "Previous track"),
    ("next", "Next track"),
    ("stop", "Stop"),
    ("vol_up", "Volume up"),
    ("vol_down", "Volume down"),
    ("mute", "Mute PC sound"),
]
MEDIA_NAME = dict(MEDIA)
MEDIA_CODE = {v: k for k, v in MEDIA}

PALETTE = ["#1E88E5", "#1565C0", "#00838F", "#2E7D32", "#558B2F", "#F9A825", "#F57C00",
           "#C62828", "#AD1457", "#8E24AA", "#5865F2", "#455A64", "#6D4C41", "#1B2838",
           "#263238", "#ECEFF1"]

NEW_LABEL = "New"


def defaults_for(action):
    return {
        "media": {"key": "play_pause"},
        "mic_mute": {"muted_label": "MIC\nMUTED", "muted_color": "#D32F2F"},
        "open": {"target": ""},
        "hotkey": {"keys": ""},
        "page": {"page": 0},
        "info": {"info": "clock"},
        "autoclick": {"mode": "toggle", "cps": 10, "count": 50, "mouse": "left", "delay": 0,
                      "running_label": "STOP", "running_color": "#D32F2F"},
    }[action]


def dark_title_bar(win):
    """Barra de titulo escura no Windows 10/11."""
    try:
        win.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(win.winfo_id())
        val = ctypes.c_int(1)
        ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(val), ctypes.sizeof(val))
    except Exception:
        pass


def _font(names, px):
    for n in names:
        try:
            return ImageFont.truetype(n, px)
        except OSError:
            continue
    return ImageFont.load_default()


# ---------------------------------------------------------------- previa (desenha a tela como a CYD)

class Preview:
    """Desenha a tela da CYD com o Pillow, imitando o firmware."""

    def __init__(self):
        # FreeSansBold 9pt do firmware ~ Arial Bold 13px; fonte 2 ~ Arial 12px
        self.f_bold = _font(["arialbd.ttf", "segoeuib.ttf"], 13 * SS)
        self.f_reg = _font(["arial.ttf", "segoeui.ttf"], 12 * SS)
        self.f_head = _font(["arialbd.ttf", "segoeuib.ttf"], 13 * SS)
        self.bezel = self._make_bezel()

    @property
    def size(self):
        return self.bezel.size

    def _make_bezel(self):
        w, h = SCREEN_W * S + 2 * PAD, SCREEN_H * S + 2 * PAD
        big = Image.new("RGBA", (w * SS // 2, h * SS // 2), (0, 0, 0, 0))
        d = ImageDraw.Draw(big)
        k = SS // 2
        d.rounded_rectangle((0, 0, big.width - 1, big.height - 1), 22 * k, fill=(214, 160, 22))
        d.rounded_rectangle((3 * k, 3 * k, big.width - 4 * k, big.height - 4 * k), 20 * k, fill=(240, 186, 40))
        for cx, cy in ((12, 12), (w - 12, 12), (12, h - 12), (w - 12, h - 12)):  # furos de parafuso
            r = 7
            d.ellipse(((cx - r) * k, (cy - r) * k, (cx + r) * k, (cy + r) * k), fill=(190, 150, 70))
            r = 4
            d.ellipse(((cx - r) * k, (cy - r) * k, (cx + r) * k, (cy + r) * k), fill=BG)
        x0, y0 = (PAD - 6) * k, (PAD - 6) * k
        d.rounded_rectangle((x0, y0, big.width - x0, big.height - y0), 6 * k, fill=(20, 20, 22))
        return big.resize((w, h), Image.LANCZOS)

    def tw(self, font, s):
        return font.getlength(s) / SS

    def layout_label(self, label):
        """Mesmas regras do firmware: fonte grande ate 2 linhas, senao a pequena."""
        base = sd._clean(label, LABEL_LIMIT).split("^")[:3]
        for font, lh, max_lines in ((self.f_bold, 20, 2), (self.f_reg, 16, 3)):
            lines = list(base)
            if len(lines) == 1 and self.tw(font, lines[0]) > MAX_TEXT_W and " " in lines[0]:
                s = lines[0]
                sp = min((i for i, c in enumerate(s) if c == " "), key=lambda i: abs(i - len(s) // 2))
                lines = [s[:sp], s[sp + 1:]]
            if font is self.f_reg or (len(lines) <= max_lines and all(self.tw(font, l) <= MAX_TEXT_W for l in lines)):
                return lines, font, lh

    def caption(self, label):
        s = sd._clean(label, LABEL_LIMIT).replace("^", " ")
        while len(s) > 1 and self.tw(self.f_reg, s) > MAX_TEXT_W:
            s = s[:-1]
        return s

    def render(self, cfg, page, sel=None, drag_over=None, connected=False, muted=False, info=None):
        k = SS
        img = Image.new("RGB", (SCREEN_W * k, SCREEN_H * k), DEV_BG)
        d = ImageDraw.Draw(img)
        pages = cfg["pages"]

        # cabecalho
        d.rectangle((0, 0, SCREEN_W * k, HEADER_H * k), fill=DEV_HEADER)
        name = sd._clean(pages[page]["name"], 23)
        d.text((SCREEN_W / 2 * k, (12 if len(pages) > 1 else 15) * k), name, font=self.f_head,
               fill="white", anchor="mm")
        if len(pages) > 1:
            d.polygon([(16 * k, 9 * k), (16 * k, 21 * k), (8 * k, 15 * k)], fill=DEV_MUTED)
            d.polygon([((SCREEN_W - 16) * k, 9 * k), ((SCREEN_W - 16) * k, 21 * k),
                       ((SCREEN_W - 8) * k, 15 * k)], fill=DEV_MUTED)
            x0 = SCREEN_W / 2 - (len(pages) - 1) * 4
            for p in range(len(pages)):
                r = 2 if p == page else 1
                cx = (x0 + p * 8) * k
                d.ellipse((cx - r * k, 26 * k - r * k, cx + r * k, 26 * k + r * k),
                          fill="white" if p == page else DEV_MUTED)
        dot = {"USB": (0, 224, 0), "Bluetooth": (56, 168, 255)}.get(connected, (224, 0, 0))
        cx, cy, r = (SCREEN_W - 30) * k, 15 * k, 3 * k
        d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=dot)

        # botoes
        for i, btn in enumerate(pages[page]["buttons"]):
            col, row = i % COLS, i // COLS
            x = col * BTN_W + MARGIN
            y = HEADER_H + row * BTN_H + MARGIN
            w, h = BTN_W - 2 * MARGIN, BTN_H - 2 * MARGIN
            box = (x * k, y * k, (x + w) * k - 1, (y + h) * k - 1)
            if not btn:
                d.rounded_rectangle(box, RADIUS * k, outline=(38, 42, 48), width=k)
                d.text(((x + w / 2) * k, (y + h / 2) * k), "+", font=self.f_bold, fill=(60, 64, 70), anchor="mm")
            else:
                label, color, meter, art = sd.button_view(btn, muted, muted, info)
                rgb = icons.hex_rgb(color)
                border = tuple(int(c * 0.65) for c in rgb)
                d.rounded_rectangle(box, RADIUS * k, fill=rgb, outline=border, width=k)
                fg = icons.text_rgb(rgb)
                show = btn.get("show_label", True)
                icon = icons.render(btn, color, icons.SMALL if show else icons.BIG, muted, page, scale=k,
                                    running=muted, art=art)
                cxp = (x + w / 2) * k
                sh = -4 if meter is not None else 0  # room for the meter bar
                if icon is not None and not show:
                    img.paste(icon, (int(cxp - icon.width / 2), int((y + h / 2 + sh) * k - icon.height / 2)))
                elif icon is not None:
                    img.paste(icon, (int(cxp - icon.width / 2), int((y + 22 + sh) * k - icon.height / 2)))
                    d.text((cxp, (y + h - 11 + sh) * k), self.caption(label), font=self.f_reg, fill=fg, anchor="mm")
                else:
                    lines, font, lh = self.layout_label(label)
                    y0 = y + h / 2 + sh - (len(lines) - 1) * lh / 2
                    for n, line in enumerate(lines):
                        d.text((cxp, (y0 + n * lh) * k), line, font=font, fill=fg, anchor="mm")
                if meter is not None:
                    bx, bw, by = x + 8, w - 16, y + h - 9
                    d.rounded_rectangle((bx * k, by * k, (bx + bw) * k, (by + 4) * k), 2 * k,
                                        fill=tuple(int(c * 0.55) for c in rgb))
                    fw = max(4, bw * min(int(meter), 100) / 100) if meter > 0 else 0
                    if fw:
                        d.rounded_rectangle((bx * k, by * k, (bx + fw) * k, (by + 4) * k), 2 * k, fill=fg)
            if i == sel:
                g = 3
                d.rounded_rectangle(((x - g) * k, (y - g) * k, (x + w + g) * k, (y + h + g) * k),
                                    (RADIUS + g) * k, outline=(255, 214, 0), width=2 * k)
            if drag_over is not None and i == drag_over and i != sel:
                g = 3
                d.rounded_rectangle(((x - g) * k, (y - g) * k, (x + w + g) * k, (y + h + g) * k),
                                    (RADIUS + g) * k, outline=(0, 176, 255), width=2 * k)

        screen = img.resize((SCREEN_W * S, SCREEN_H * S), Image.LANCZOS)
        out = self.bezel.copy()
        out.paste(screen, (PAD, PAD))
        return out

    def hit(self, x, y):
        """Converte um clique na previa em 'prev' / 'next' / indice do botao / None."""
        x, y = (x - PAD) / S, (y - PAD) / S
        if not (0 <= x < SCREEN_W and 0 <= y < SCREEN_H):
            return None
        if y < HEADER_H:
            if x < 70:
                return "prev"
            if x > SCREEN_W - 70:
                return "next"
            return None
        col, row = int(x // BTN_W), int((y - HEADER_H) // BTN_H)
        if 0 <= col < COLS and 0 <= row < ROWS:
            return row * COLS + col
        return None


# ---------------------------------------------------------------- busca de jogos/programas

SKIP_STEAM = ("redistributable", "steamworks", "proton", "steam linux runtime")


def steam_games():
    """Jogos instalados na Steam: [(nome, 'steam://rungameid/<id>', nome)]."""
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
    """Atalhos do menu Iniciar: [(nome (pasta), caminho .lnk, nome)]."""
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


# ---------------------------------------------------------------- janelas auxiliares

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
    """Lista com busca e icones. items = [(texto, valor, nome sugerido)]."""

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
        for n, it in enumerate(self.shown[:150]):  # icones carregam rapido so para os primeiros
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
    """Galeria de icones. Resultado: 'auto', 'none', 'glyph:<nome>' ou caminho de arquivo."""

    def __init__(self, parent, color):
        super().__init__(parent, "Choose icon", "700x540")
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
        cols = 9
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


CONNECTIONS = [
    ("auto", "Automatic (USB first, then Bluetooth)"),
    ("usb", "USB cable only"),
    ("ble", "Bluetooth only (battery)"),
]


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
    """Installs the Stream Deck firmware on a CYD plugged in over USB."""

    def __init__(self, parent, deck):
        super().__init__(parent, "Install firmware on the CYD", "640x600")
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
        self.variant = ttk.Combobox(r, state="readonly", width=44, values=[n for _, n, _ in flasher.FIRMWARES])
        self.variant.current(0)
        self.variant.pack(side="left")

        r = ttk.Frame(box)
        r.pack(fill="x", pady=4)
        ttk.Label(r, text="Port", width=8).pack(side="left")
        self.port = ttk.Combobox(r, state="readonly", width=44)
        self.port.pack(side="left")
        ttk.Button(r, text="Refresh", command=self.refresh_ports).pack(side="left", padx=6)
        self.refresh_ports()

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
                m = re.search(r"\((\d+) ?%\)|(\d+)\.\d %|(\d+) %", item)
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
            ok = self.flasher.flash(port, variant, self.lines.put)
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
            self.write("\nIt did not work. Check the cable and the port and try again. Some boards "
                       "need the BOOT button held down while the install starts.")

    def close(self):
        if not self.busy:
            if self.deck:
                self.deck.hold = False
            self.destroy()


class SettingsDialog(Dialog):
    """Connection and screen settings. Result: dict with the new values, or None."""

    def __init__(self, parent, cfg, on_flash=None):
        super().__init__(parent, "Settings", "600x740")
        disp = sd.display_settings(cfg)
        box = ttk.Frame(self, padding=20)
        box.pack(fill="both", expand=True)

        ttk.Label(box, text="CONNECTION", style="Section.TLabel").pack(anchor="w")
        self.conn = ttk.Combobox(box, state="readonly", width=40, values=[n for _, n in CONNECTIONS])
        cur = cfg.get("connection", "auto")
        self.conn.current([c for c, _ in CONNECTIONS].index(cur) if cur in dict(CONNECTIONS) else 0)
        self.conn.pack(anchor="w", pady=(6, 4))
        ttk.Label(box, text="With Bluetooth the CYD can run on a battery or power bank: no USB "
                            "cable to the PC needed.", foreground=MUTED, wraplength=500).pack(anchor="w")

        row = ttk.Frame(box)
        row.pack(fill="x", pady=(12, 0))
        ttk.Label(row, text="Bluetooth name").pack(side="left")
        self.ble_name = tk.StringVar(value=cfg.get("ble_name", sd.BLE_NAME))
        ttk.Entry(row, textvariable=self.ble_name, width=24).pack(side="left", padx=10)
        ttk.Label(box, text="Only change it if you also changed BLE_NAME in the firmware.",
                  foreground=MUTED).pack(anchor="w", pady=(2, 0))
        self.auto = tk.BooleanVar(value=cfg.get("auto_switch", True))
        ttk.Checkbutton(box, text="Switch pages automatically by app (Page settings ⚡)",
                        style="Switch.TCheckbutton", variable=self.auto).pack(anchor="w", pady=(12, 0))

        prow = ttk.Frame(box)
        prow.pack(fill="x", pady=(12, 0))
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

        ttk.Separator(box).pack(fill="x", pady=16)
        ttk.Label(box, text="SCREEN", style="Section.TLabel").pack(anchor="w")
        b = ttk.Frame(box)
        b.pack(fill="x", pady=(8, 0))
        ttk.Label(b, text="Brightness", width=18).pack(side="left")
        self.bright = tk.IntVar(value=int(disp["brightness"]))
        self.bright_lbl = ttk.Label(b, text="", width=5)
        ttk.Scale(b, from_=5, to=100, variable=self.bright, length=260,
                  command=lambda v: self.bright_lbl.config(text=f"{int(float(v))}%")).pack(side="left")
        self.bright_lbl.pack(side="left", padx=8)
        self.bright_lbl.config(text=f"{self.bright.get()}%")

        self.dim = tk.StringVar(value=str(int(disp["dim_after"])))
        self.off = tk.StringVar(value=str(int(disp["off_after"])))
        for text, var in (("Dim after (seconds)", self.dim), ("Turn off after (seconds)", self.off)):
            r = ttk.Frame(box)
            r.pack(fill="x", pady=(10, 0))
            ttk.Label(r, text=text, width=24).pack(side="left")
            ttk.Spinbox(r, from_=0, to=3600, increment=30, width=8, textvariable=var).pack(side="left")
        ttk.Label(box, text="0 = never. Touching the screen wakes it up (that touch does not press a "
                            "button). Dimming saves a lot of battery.", foreground=MUTED,
                  wraplength=500).pack(anchor="w", pady=(8, 0))

        ttk.Separator(box).pack(fill="x", pady=16)
        ttk.Label(box, text="FIRMWARE", style="Section.TLabel").pack(anchor="w")
        fw = ttk.Frame(box)
        fw.pack(fill="x", pady=(6, 0))
        ttk.Button(fw, text="⬇  Install firmware on the CYD...",
                   command=lambda: (self.destroy(), on_flash and on_flash())).pack(side="left")
        ttk.Label(fw, text="  First time, or to update the board.", foreground=MUTED).pack(side="left")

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
            "connection": CONNECTIONS[self.conn.current()][0],
            "ble_name": self.ble_name.get().strip() or sd.BLE_NAME,
            "auto_switch": bool(self.auto.get()),
            "port": self.port_opts[max(0, self.port_cb.current())],
            "display": {"brightness": int(self.bright.get()), "dim_after": num(self.dim, 60),
                        "off_after": num(self.off, 300)},
        }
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
        self.dirty = False
        self.loading = False
        self.drag_from = None
        self.drag_over = None
        self.preview_muted = tk.BooleanVar(value=False)
        self.calls = queue.Queue()  # chamadas vindas de outras threads (bandeja)
        self.preview = Preview()

        self.deck = None
        if use_device:
            self.deck = sd.StreamDeck(self.path)
            threading.Thread(target=self.deck.run_forever, daemon=True).start()
        self.info = self.deck.info if self.deck else live.LiveInfo()

        root.title("Stream Deck CYD")
        root.configure(bg=BG)
        root.minsize(1180, 700)
        if sv_ttk:
            sv_ttk.set_theme("dark")
        dark_title_bar(root)
        self._logo = ImageTk.PhotoImage(icons.logo(64))
        root.iconphoto(True, self._logo)
        self.build_ui()
        self.refresh_pages()
        self.select(0)
        root.bind("<Control-s>", lambda e: self.save())
        root.protocol("WM_DELETE_WINDOW", self.on_close)

        self.tray = self.make_tray()
        if start_hidden and self.tray:
            root.withdraw()
        self.root.after(200, self.tick)

    # ---- arquivo

    def ensure_config(self):
        if not self.path.exists():
            self.path.write_text(json.dumps({"port": "auto", "pages": [{"name": "Principal", "buttons": []}]},
                                            indent=2), encoding="utf-8")

    def read_config(self):
        with open(self.path, encoding="utf-8") as f:
            cfg = json.load(f)
        cfg.setdefault("port", "auto")
        pages = cfg.get("pages") or [{"name": "Principal", "buttons": []}]
        for p in pages:
            btns = (p.get("buttons") or [])[:PER_PAGE]
            p["buttons"] = btns + [None] * (PER_PAGE - len(btns))
            p.setdefault("name", "Page")
        cfg["pages"] = pages[:sd.MAX_PAGES]
        return cfg

    def save(self):
        out = copy.deepcopy(self.cfg)
        for p in out["pages"]:
            for b in p["buttons"]:
                if b and b.get("icon") == "auto":
                    del b["icon"]
            while p["buttons"] and p["buttons"][-1] is None:
                p["buttons"].pop()
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(out, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.path)
        self.set_dirty(False)
        self.flash("✔ Saved! The CYD updates in a moment." if self.deck and self.deck.connected else "✔ Saved.")

    def revert(self):
        if self.dirty and not messagebox.askyesno("Undo", "Discard the unsaved changes?"):
            return
        self.cfg = self.read_config()
        self.page = min(self.page, len(self.cfg["pages"]) - 1)
        self.set_dirty(False)
        self.refresh_pages()
        self.select(self.sel)

    def set_dirty(self, d=True):
        self.dirty = d
        self.root.title("Stream Deck CYD" + ("  •  unsaved changes" if d else ""))
        self.save_btn.config(text="Save and send to CYD" + ("  •" if d else ""))

    # ---- interface

    def build_ui(self):
        style = ttk.Style()
        style.configure("Title.TLabel", font=(UI_FONT + " Semibold", 18))
        style.configure("Section.TLabel", font=(UI_FONT, 9, "bold"), foreground=MUTED)
        style.configure("Head.TLabel", font=(UI_FONT + " Semibold", 14))
        style.configure("Muted.TLabel", foreground=MUTED)
        style.configure("Good.TLabel", foreground=GOOD)
        style.configure("Bad.TLabel", foreground=BAD)

        # topo: titulo + status
        top = ttk.Frame(self.root, padding=(20, 14, 20, 6))
        top.pack(fill="x")
        ttk.Label(top, text="Stream Deck", style="Title.TLabel").pack(side="left")
        ttk.Label(top, text="  CYD", style="Muted.TLabel", font=(UI_FONT, 12)).pack(side="left", pady=(6, 0))
        ttk.Button(top, text="⚙  Settings", command=self.open_settings).pack(side="right", padx=(12, 0))
        self.status_lbl = ttk.Label(top, text="", style="Muted.TLabel")
        self.status_lbl.pack(side="right")
        self.status_dot = tk.Canvas(top, width=12, height=12, highlightthickness=0, bg=BG)
        self.status_dot.pack(side="right", padx=8)

        # abas de pagina
        tabs_row = ttk.Frame(self.root, padding=(20, 4, 20, 0))
        tabs_row.pack(fill="x")
        self.tabs = ttk.Frame(tabs_row)
        self.tabs.pack(side="left")
        ttk.Button(tabs_row, text="＋ Page", command=self.page_add).pack(side="left", padx=(8, 0))
        self.page_menu = tk.Menu(self.root, tearoff=0, bg=PANEL, fg=TEXT, activebackground=ACCENT,
                                 activeforeground="black", bd=0)
        self.page_menu.add_command(label="Page settings...", command=self.page_settings)
        self.page_menu.add_command(label="Rename page", command=self.page_rename)
        self.page_menu.add_command(label="Move left", command=lambda: self.page_move(-1))
        self.page_menu.add_command(label="Move right", command=lambda: self.page_move(1))
        self.page_menu.add_separator()
        self.page_menu.add_command(label="Delete page", command=self.page_delete)
        more = ttk.Button(tabs_row, text="⋯", width=3)
        more.pack(side="left", padx=4)
        more.config(command=lambda: self.page_menu.tk_popup(more.winfo_rootx(), more.winfo_rooty() + more.winfo_height()))

        body = ttk.Frame(self.root, padding=(20, 12, 20, 0))
        body.pack(fill="both", expand=True)

        # esquerda: previa da placa
        left = ttk.Frame(body)
        left.pack(side="left", fill="y")
        w, h = self.preview.size
        self.canvas = tk.Canvas(left, width=w, height=h, bg=BG, highlightthickness=0, cursor="hand2")
        self.canvas.pack()
        self.canvas.bind("<ButtonPress-1>", self.on_press)
        self.canvas.bind("<B1-Motion>", self.on_drag)
        self.canvas.bind("<ButtonRelease-1>", self.on_release)
        hint = ttk.Frame(left)
        hint.pack(fill="x", pady=(10, 0))
        ttk.Label(hint, text="Click to edit  •  drag to swap places  •  "
                             "click the arrows to change page", style="Muted.TLabel").pack(side="left")
        ttk.Checkbutton(left, text="Preview active state (mic muted, clicker running)", style="Switch.TCheckbutton",
                        variable=self.preview_muted, command=self.draw).pack(anchor="w", pady=8)

        # direita: propriedades do botao
        right = tk.Frame(body, bg=PANEL, padx=20, pady=16, highlightthickness=1,
                         highlightbackground=CARD_BORDER)
        right.pack(side="left", fill="both", expand=True, padx=(20, 0))
        inner = ttk.Frame(right, style="Panel.TFrame")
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

        # icone
        icon_box = ttk.Frame(look, style="Panel.TFrame")
        icon_box.pack(side="left", anchor="n")
        self.icon_canvas = tk.Canvas(icon_box, width=84, height=84, bg=PANEL, highlightthickness=0,
                                     cursor="hand2")
        self.icon_canvas.pack()
        self.icon_canvas.bind("<Button-1>", lambda e: self.choose_icon())
        self.icon_btn = ttk.Button(icon_box, text="Change icon", command=self.choose_icon)
        self.icon_btn.pack(pady=(6, 0))

        # texto + cor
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
        self.swatches = tk.Canvas(crow, height=30, width=len(PALETTE) * 28, bg=PANEL, highlightthickness=0,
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
        self.dyn.columnconfigure(1, weight=1)

        acts = ttk.Frame(inner, style="Panel.TFrame")
        acts.pack(fill="x", side="bottom")
        self.test_btn = ttk.Button(acts, text="▶  Test on PC", command=self.test_button)
        self.test_btn.pack(side="left")
        ttk.Button(acts, text="🗑  Clear button", command=self.clear_button).pack(side="left", padx=8)

        # rodape
        bottom = ttk.Frame(self.root, padding=(20, 12, 20, 16))
        bottom.pack(fill="x", side="bottom")
        self.save_btn = ttk.Button(bottom, text="Save and send to CYD", style="Accent.TButton",
                                   command=self.save)
        self.save_btn.pack(side="right", ipadx=10)
        ttk.Button(bottom, text="Undo changes", command=self.revert).pack(side="right", padx=8)
        self.flash_lbl = ttk.Label(bottom, text="", style="Good.TLabel")
        self.flash_lbl.pack(side="left")

    def flash(self, msg):
        self.flash_lbl.config(text=msg)
        self.root.after(4000, lambda: self.flash_lbl.config(text=""))

    # ---- paginas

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

    def page_add(self):
        if len(self.cfg["pages"]) >= sd.MAX_PAGES:
            messagebox.showinfo("Pages", f"The maximum is {sd.MAX_PAGES} pages.")
            return
        name = simpledialog.askstring("New page", "Page name:", parent=self.root,
                                      initialvalue=f"Page {len(self.cfg['pages']) + 1}")
        if not name:
            return
        self.cfg["pages"].append({"name": name, "buttons": [None] * PER_PAGE})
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
        """Mantem os botoes 'Ir para pagina' apontando para a pagina certa."""
        for p in self.cfg["pages"]:
            for btn in p["buttons"]:
                if btn and btn.get("action") == "page":
                    btn["page"] = remap(int(btn.get("page", 0)))

    # ---- previa

    def link_kind(self):
        """'USB', 'Bluetooth' or None."""
        if self.deck and self.deck.connected and self.deck.link:
            return self.deck.link.kind
        return None

    def draw(self):
        connected = self.link_kind()
        img = self.preview.render(self.cfg, self.page, self.sel,
                                  self.drag_over if self.drag_from is not None else None,
                                  connected, self.preview_muted.get(), self.info)
        self._photo = ImageTk.PhotoImage(img)
        self.canvas.delete("all")
        self.canvas.create_image(0, 0, image=self._photo, anchor="nw")

    def on_press(self, e):
        h = self.preview.hit(e.x, e.y)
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
        h = self.preview.hit(e.x, e.y)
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

    # ---- formulario

    def select(self, i):
        self.sel = i
        self.load_fields()
        self.draw()

    def load_fields(self):
        self.loading = True
        btn = self.cur_btn()
        self.title_lbl.config(text=(sd._clean(btn.get("label", ""), 40).replace("^", " ") or "Button without text")
                              if btn else "Empty slot")
        self.subtitle_lbl.config(text=f"Button {self.sel + 1}  ·  row {self.sel // COLS + 1}, column {self.sel % COLS + 1}"
                                      f"  ·  page {self.cur_page()['name']}")
        self.action_cb.set(ACTION_NAME[btn["action"]] if btn else ACTION_NAME["none"])
        self.label_txt.config(state="normal")
        self.label_txt.delete("1.0", "end")
        if btn:
            self.label_txt.insert("1.0", btn.get("label", ""))
        self.label_txt.config(state="normal" if btn else "disabled", bg=FIELD if btn else PANEL)
        self.show_label.set(btn.get("show_label", True) if btn else True)
        state = "normal" if btn else "disabled"
        for w in (self.show_label_chk, self.icon_btn, self.test_btn):
            w.config(state=state)
        self.update_count()
        self.draw_swatches()
        self.draw_icon_box()
        self.build_dyn()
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
            x = n * 28 + 14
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
        active = self.preview_muted.get()
        _, color, _, art = sd.button_view(btn, active, active, self.info)
        img = icons.render(btn, color, 64, active, self.page, running=active, art=art)
        tile = Image.new("RGB", (84, 84), icons.hex_rgb(PANEL))
        mask = Image.new("L", (84 * 4, 84 * 4), 0)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, 84 * 4 - 1, 84 * 4 - 1), 14 * 4, fill=255)
        bgc = Image.new("RGB", (84, 84), icons.hex_rgb(color))
        tile.paste(bgc, (0, 0), mask.resize((84, 84), Image.LANCZOS))
        if img is not None:
            tile.paste(img, (10, 10))
        else:
            ImageDraw.Draw(tile).text((42, 42), "no\nicon", fill=icons.text_rgb(icons.hex_rgb(color)),
                                      anchor="mm", align="center", font=_font(["segoeui.ttf"], 12))
        self._icon_photo = ImageTk.PhotoImage(tile)
        c.create_image(0, 0, image=self._icon_photo, anchor="nw")

    def on_swatch(self, e):
        n = e.x // 28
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
        n = len(sd._clean(label, 999))
        lines = label.count("\n") + 1
        bad = n > LABEL_LIMIT or lines > 3
        # com icone o texto vira uma linha so, embaixo dele: avisa se vai ser cortado
        has_icon = btn.get("show_label", True) and icons.resolve(btn) is not None
        cut = has_icon and self.preview.caption(label) != sd._clean(label, LABEL_LIMIT).replace("^", " ")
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
        code = ACTION_CODE[self.action_cb.get()]
        btns = self.cur_page()["buttons"]
        old = btns[self.sel]
        if code == "none":
            btns[self.sel] = None
        elif not old or old.get("action") != code:
            label = (old or {}).get("label") or NEW_LABEL
            if code == "mic_mute" and label == NEW_LABEL:
                label = "MIC"
            if code == "autoclick" and label == NEW_LABEL:
                label = "Clicker"
            if code == "info" and label == NEW_LABEL:
                label = "Clock"
            new = {"label": label, "color": (old or {}).get("color", "#455A64"), "action": code,
                   **defaults_for(code)}
            for keep in ("icon", "show_label"):
                if old and keep in old:
                    new[keep] = old[keep]
            btns[self.sel] = new
        self.set_dirty()
        self.select(self.sel)

    def clear_button(self):
        self.cur_page()["buttons"][self.sel] = None
        self.set_dirty()
        self.select(self.sel)

    def suggest_label(self, name):
        """Se o botao ainda nao tem nome, usa o nome do jogo/programa."""
        btn = self.cur_btn()
        if btn.get("label", "").strip() in ("", NEW_LABEL):
            btn["label"] = name[:LABEL_LIMIT]
            self.loading = True
            self.label_txt.delete("1.0", "end")
            self.label_txt.insert("1.0", btn["label"])
            self.title_lbl.config(text=btn["label"])
            self.update_count()
            self.loading = False

    # ---- campos especificos de cada acao

    def row(self, r, text):
        ttk.Label(self.dyn, text=text, style="Panel.TLabel").grid(row=r, column=0, sticky="w", pady=5, padx=(0, 12))

    def hint(self, r, text, style="PanelMuted.TLabel"):
        lbl = ttk.Label(self.dyn, text=text, style=style, wraplength=440, justify="left")
        lbl.grid(row=r, column=1, sticky="w")
        return lbl

    def build_dyn(self):
        for w in self.dyn.winfo_children():
            w.destroy()
        btn = self.cur_btn()
        if not btn:
            self.hint(0, "Pick an action above to create a button here.")
            return
        getattr(self, "dyn_" + btn["action"], lambda b: None)(btn)

    def dyn_media(self, btn):
        self.row(0, "Key")
        cb = ttk.Combobox(self.dyn, state="readonly", values=[n for _, n in MEDIA], width=28)
        cb.set(MEDIA_NAME.get(btn.get("key"), MEDIA[0][1]))
        cb.grid(row=0, column=1, sticky="w")

        def on_key(e=None):
            btn["key"] = MEDIA_CODE[cb.get()]
            self.changed(refresh_icon=True)
        cb.bind("<<ComboboxSelected>>", on_key)

        self.row(1, "Repeat")
        var = tk.StringVar(value=str(btn.get("repeat", 1)))
        ttk.Spinbox(self.dyn, from_=1, to=10, width=6, textvariable=var).grid(row=1, column=1, sticky="w")

        def on_rep(*a):
            try:
                n = max(1, min(10, int(var.get())))
            except ValueError:
                return
            if n == 1:
                btn.pop("repeat", None)
            else:
                btn["repeat"] = n
            self.changed()
        var.trace_add("write", on_rep)
        self.hint(2, "For volume: each repeat goes up or down 2%.")

    def dyn_mic_mute(self, btn):
        self.hint(0, "Turns the default Windows microphone on and off (works for Discord, games, etc.). "
                     "On the CYD the button changes text, color and icon while the mic is muted.")
        self.row(1, "Muted text")
        txt = tk.Text(self.dyn, height=2, width=22, font=(UI_FONT, 11), wrap="none", bg=FIELD, fg=TEXT,
                      insertbackground=TEXT, relief="flat", padx=8, pady=6)
        txt.insert("1.0", btn.get("muted_label", "MIC\nMUTED"))
        txt.grid(row=1, column=1, sticky="w", pady=6)

        def on_txt(e=None):
            btn["muted_label"] = txt.get("1.0", "end-1c")
            self.preview_muted.set(True)
            self.changed()
        txt.bind("<KeyRelease>", on_txt)

        self.row(2, "Muted color")
        sw = tk.Canvas(self.dyn, width=34, height=26, bg=PANEL, highlightthickness=0, cursor="hand2")
        sw.grid(row=2, column=1, sticky="w")

        def paint():
            sw.delete("all")
            sw.create_oval(4, 1, 28, 25, fill=btn.get("muted_color", "#D32F2F"), outline="")
        paint()

        def on_color(e=None):
            _, hx = colorchooser.askcolor(color=btn.get("muted_color", "#D32F2F"), parent=self.root)
            if hx:
                btn["muted_color"] = hx.upper()
                self.preview_muted.set(True)
                paint()
                self.changed(refresh_icon=True)
        sw.bind("<Button-1>", on_color)

    def dyn_open(self, btn):
        self.row(0, "Open")
        var = tk.StringVar(value=btn.get("target", ""))
        ttk.Entry(self.dyn, textvariable=var).grid(row=0, column=1, sticky="ew")
        status = self.hint(1, "")

        def check():
            t = os.path.expandvars(var.get().strip())
            if not t:
                status.config(text="Choose below what this button opens.", style="PanelMuted.TLabel")
            elif "://" in t:
                status.config(text="✔ Link (e.g. a Steam game)", style="PanelGood.TLabel")
            elif os.path.exists(t):
                status.config(text="✔ File found", style="PanelGood.TLabel")
            else:
                status.config(text="✖ File not found on this PC", style="PanelBad.TLabel")

        def on_target(*a):
            btn["target"] = var.get().strip()
            self.changed(refresh_icon=True)
            check()
        var.trace_add("write", on_target)

        bf = ttk.Frame(self.dyn, style="Panel.TFrame")
        bf.grid(row=2, column=1, sticky="w", pady=8)

        def browse():
            p = filedialog.askopenfilename(parent=self.root, title="Choose the program or game",
                                           filetypes=[("Programs and shortcuts", "*.exe *.lnk *.url *.bat"),
                                                      ("All files", "*.*")])
            if p:
                self.suggest_label(Path(p).stem)
                var.set(os.path.normpath(p))

        def pick(title, finder, empty):
            self.root.config(cursor="watch")
            self.root.update()
            items = finder()
            dlg = Picker(self.root, title, items, empty, icon_for=True)
            self.root.config(cursor="")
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

        self.row(3, "Arguments")
        avar = tk.StringVar(value=" ".join(f'"{a}"' if " " in a else a for a in btn.get("args", [])))
        ttk.Entry(self.dyn, textvariable=avar).grid(row=3, column=1, sticky="ew")

        def on_args(*a):
            args = [q or w for q, w in re.findall(r'"([^"]*)"|(\S+)', avar.get())]
            if args:
                btn["args"] = args
            else:
                btn.pop("args", None)
            self.changed()
        avar.trace_add("write", on_args)
        self.hint(4, "Optional. Most programs do not need any.")
        check()

    def dyn_hotkey(self, btn):
        self.row(0, "Keys")
        var = tk.StringVar(value=btn.get("keys", ""))
        ttk.Entry(self.dyn, textvariable=var, width=28).grid(row=0, column=1, sticky="w")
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
            self.changed()
            check()
        var.trace_add("write", on_keys)

        rec = ttk.Button(self.dyn, text="⏺  Record shortcut")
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
            self.root.unbind("<KeyPress>")
            rec.config(text="⏺  Record shortcut")
            return "break"

        def start():
            rec.config(text="Press the keys...")
            self.root.focus_set()
            self.root.bind("<KeyPress>", on_key)
        rec.config(command=start)
        self.hint(3, "E.g. ctrl+shift+m, alt+f4, f13. Tip: in Discord, create a keybind in "
                     "Settings → Keybinds and record the same one here.")
        check()

    def dyn_autoclick(self, btn):
        modes = [("toggle", "Until I press it again"), ("count", "A fixed number of clicks")]
        mouse = [("left", "Left"), ("right", "Right"), ("middle", "Middle")]
        cfg = {**sd.CLICKER_DEFAULTS, **btn}

        def spin(r, text, key, lo, hi, inc, cast, hint=None):
            self.row(r, text)
            var = tk.StringVar(value=str(cfg[key]))
            sp = ttk.Spinbox(self.dyn, from_=lo, to=hi, increment=inc, width=8, textvariable=var)
            sp.grid(row=r, column=1, sticky="w", pady=2)

            def on_change(*a):
                try:
                    btn[key] = max(lo, min(hi, cast(var.get())))
                except ValueError:
                    return
                self.changed()
                speed_hint()
            var.trace_add("write", on_change)
            return sp

        self.row(0, "Mode")
        mode_cb = ttk.Combobox(self.dyn, state="readonly", values=[n for _, n in modes], width=28)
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
            self.changed()
        mode_cb.bind("<<ComboboxSelected>>", on_mode)
        count_sp.config(state="normal" if cfg["mode"] == "count" else "disabled")

        self.row(5, "Mouse button")
        mb = ttk.Combobox(self.dyn, state="readonly", values=[n for _, n in mouse], width=12)
        mb.current([m for m, _ in mouse].index(cfg["mouse"]) if cfg["mouse"] in dict(mouse) else 0)
        mb.grid(row=5, column=1, sticky="w", pady=2)

        def on_mouse(e=None):
            btn["mouse"] = mouse[mb.current()][0]
            self.changed()
        mb.bind("<<ComboboxSelected>>", on_mouse)

        self.row(6, "Click at")
        where = ttk.Frame(self.dyn, style="Panel.TFrame")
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
                self.root.after(1000, lambda: countdown(n - 1))
                return
            pt = ctypes.wintypes.POINT()
            ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
            btn["position"] = [pt.x, pt.y]
            pick.config(text="◎  Pick point")
            show_pos()
            self.changed()
        pick.config(command=lambda: countdown(3))

        def clear_pos():
            btn.pop("position", None)
            show_pos()
            self.changed()
        ttk.Button(where, text="Mouse position", command=clear_pos).pack(side="left")
        show_pos()

        self.hint(7, "Pick point: click it, then move the mouse to the spot within 3 seconds. "
                     "Press F8 at any time to stop every clicker. On the CYD the button turns red "
                     "while clicking; touch it again to stop.")
        speed_hint()

    def test_autoclick(self, btn):
        c = getattr(self, "_test_clicker", None)
        if c and c.running:
            c.stop()
            self.flash("Clicker stopped.")
            return
        self._test_clicker = sd.AutoClicker(btn)
        delay = int({**sd.CLICKER_DEFAULTS, **btn}["delay"])
        self.flash(f"Clicking{f' in {delay} s' if delay else ''}... press Test again or F8 to stop.")

    def dyn_info(self, btn):
        self.row(0, "Show")
        cb = ttk.Combobox(self.dyn, state="readonly", values=[n for _, n in live.INFO_TYPES], width=30)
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
                self.loading = True
                self.label_txt.delete("1.0", "end")
                self.label_txt.insert("1.0", btn["label"])
                self.title_lbl.config(text=btn["label"])
                self.loading = False
            press.config(text=live.INFO_PRESS.get(btn["info"], ""))
            self.changed(refresh_icon=True)
        cb.bind("<<ComboboxSelected>>", on_kind)
        self.hint(2, "The button updates by itself every second. The text above is only the "
                     "button's name in the editor; the CYD shows the live value.")

    def dyn_page(self, btn):
        self.row(0, "Page")
        names = [p["name"] for p in self.cfg["pages"]]
        cb = ttk.Combobox(self.dyn, state="readonly", values=names, width=28)
        cur = int(btn.get("page", 0))
        cb.current(cur if cur < len(names) else 0)
        cb.grid(row=0, column=1, sticky="w")

        def on_page(e=None):
            btn["page"] = cb.current()
            self.changed(refresh_icon=True)
        cb.bind("<<ComboboxSelected>>", on_page)
        self.hint(1, "On the CYD you can also change page with the arrows at the top.")

    # ---- testar

    def test_button(self):
        btn = self.cur_btn()
        if not btn:
            return
        try:
            a = btn["action"]
            if a == "media":
                for _ in range(int(btn.get("repeat", 1))):
                    sd.tap(sd.MEDIA_KEYS[btn["key"]])
            elif a == "mic_mute":
                sd.mic_toggle()
                muted = sd.mic_is_muted()
                self.preview_muted.set(bool(muted))
                self.draw()
                self.draw_icon_box()
                self.flash("Microphone " + ("muted" if muted else "on"))
            elif a == "open":
                sd.StreamDeck.open_target(btn)
                self.flash("Opening...")
            elif a == "autoclick":
                self.test_autoclick(btn)
            elif a == "info":
                live.press_info(btn.get("info"), sd.tap, sd.MEDIA_KEYS)
            elif a == "hotkey":
                self.root.after(1500, lambda: sd.send_hotkey(btn["keys"]))
                self.flash("The shortcut will be sent in 1.5 s. Click the target window.")
            elif a == "page":
                self.goto_page(int(btn.get("page", 0)))
        except Exception as e:
            messagebox.showerror("Test", f"It did not work: {e}")

    # ---- status, bandeja e fechar

    def open_flasher(self):
        FlashDialog(self.root, self.deck).run()

    def open_settings(self):
        res = SettingsDialog(self.root, self.cfg, on_flash=self.open_flasher).run()
        if not res:
            return
        changed = any(self.cfg.get(k) != v for k, v in res.items())
        self.cfg.update(res)
        if res.get("ble_name") == sd.BLE_NAME:
            self.cfg.pop("ble_name", None)
        if changed:
            self.save()  # settings apply right away

    def tick(self):
        while not self.calls.empty():
            self.calls.get()()
        if getattr(self, "_quitting", False):
            return
        if self.show_event and _kernel32.WaitForSingleObject(self.show_event, 0) == 0:
            self.show()  # someone opened the app again: bring this window up
        kind = self.link_kind()
        text = self.deck.status if self.deck else "Edit-only mode (not connected to the CYD)"
        self.status_lbl.config(text=text)
        self.status_dot.delete("all")
        color = {"USB": GOOD, "Bluetooth": ACCENT}.get(kind, BAD)
        self.status_dot.create_oval(1, 1, 11, 11, fill=color, outline="")
        if kind != getattr(self, "_was_kind", "?"):
            self._was_kind = kind
            self.draw()
        self._ticks = getattr(self, "_ticks", 0) + 1
        if self._ticks % 2 == 0 and any(b and b.get("action") == "info" for b in self.cur_page()["buttons"]):
            self.draw()  # live info changes every second
            if self.cur_btn() and self.cur_btn().get("action") == "info":
                self.draw_icon_box()
        self.root.after(500, self.tick)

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
        if self.dirty:
            ans = messagebox.askyesnocancel("Stream Deck CYD", "Save the changes before closing?")
            if ans is None:
                return
            if ans:
                self.save()
            else:
                self.cfg = self.read_config()
                self.set_dirty(False)
                self.refresh_pages()
                self.select(self.sel)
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
