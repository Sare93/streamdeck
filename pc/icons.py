"""Button icons.

Where each icon comes from:
  - Windows glyphs (Segoe Fluent Icons font): play, volume, microphone...
  - Steam games: the official high-resolution icon Steam keeps on the PC
  - programs (.exe / .lnk): the icon extracted from the file itself
  - any image (.png, .jpg, .ico) picked by the user

In config.json every button may have "icon":
  (missing) or "auto"  -> picked automatically from the action
  "none"               -> no icon
  "glyph:<name>"       -> one of the GLYPHS below
  "C:\\...\\file"      -> image, .ico, .exe or .lnk
"""

import ctypes
import ctypes.wintypes as wt
import hashlib
import os
import re
import struct
import winreg
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

SMALL = 36  # icon with the text below it
BIG = 52    # icon only (button without text)

GLYPH_FONTS = [r"C:\Windows\Fonts\SegoeIcons.ttf", r"C:\Windows\Fonts\segmdl2.ttf"]

# name: (codepoint, description)
GLYPHS = {
    "play": (0xE768, "Play"),
    "pause": (0xE769, "Pause"),
    "prev": (0xE892, "Previous"),
    "next": (0xE893, "Next"),
    "stop": (0xE71A, "Stop"),
    "vol_up": (0xE995, "Volume +"),
    "vol_down": (0xE993, "Volume -"),
    "volume": (0xE767, "Volume"),
    "mute": (0xE74F, "Mute"),
    "mic": (0xE720, "Microphone"),
    "mic_off": (0xEC54, "Mic off"),
    "headphones": (0xE7F6, "Headphones"),
    "music": (0xE8D6, "Music"),
    "video": (0xE714, "Video"),
    "record": (0xE7C8, "Record"),
    "camera": (0xE722, "Camera"),
    "game": (0xE7FC, "Game"),
    "keyboard": (0xE765, "Keyboard"),
    "chat": (0xE8BD, "Chat"),
    "people": (0xE716, "People"),
    "mail": (0xE715, "Mail"),
    "globe": (0xE774, "Web"),
    "folder": (0xE8B7, "Folder"),
    "home": (0xE80F, "Home"),
    "settings": (0xE713, "Settings"),
    "search": (0xE721, "Search"),
    "lightbulb": (0xEA80, "Light"),
    "brightness": (0xE706, "Brightness"),
    "heart": (0xEB51, "Heart"),
    "star": (0xE735, "Star"),
    "flag": (0xE7C1, "Flag"),
    "lock": (0xE72E, "Lock"),
    "power": (0xE7E8, "Power"),
    "refresh": (0xE72C, "Refresh"),
    "calendar": (0xE787, "Calendar"),
    "clock": (0xE823, "Clock"),
    "wifi": (0xE701, "Wi-Fi"),
    "open": (0xE8A7, "Open"),
    "left": (0xE76B, "Back"),
    "right": (0xE76C, "Forward"),
    "mouse": (0xE962, "Mouse"),
    "touch": (0xE815, "Tap"),
    "timer": (0xE916, "Timer"),
    "list": (0xE8FD, "List"),
    "sleep": (0xE708, "Sleep"),
    "desktop": (0xE7F4, "Desktop"),
    "text": (0xE8D2, "Text"),
    "cut": (0xE8C6, "Snip"),
    "monitor": (0xE9D9, "Monitor"),
    "sliders": (0xE9E9, "Mixer"),
    "speakers": (0xE7F5, "Speakers"),
}

MEDIA_GLYPH = {"play_pause": "play", "prev": "prev", "next": "next", "stop": "stop",
               "vol_up": "vol_up", "vol_down": "vol_down", "mute": "mute"}
SYSTEM_GLYPH = {"lock": "lock", "sleep": "sleep", "snip": "cut", "desktop": "desktop", "taskmgr": "monitor",
                "taskview": "list", "display_off": "power"}


def text_rgb(rgb):
    r, g, b = rgb
    return (0, 0, 0) if 0.299 * r + 0.587 * g + 0.114 * b > 160 else (255, 255, 255)


def hex_rgb(h):
    h = str(h or "#333333").lstrip("#")
    try:
        return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    except ValueError:
        return 0x33, 0x33, 0x33


# ---------------------------------------------------------------- glyphs

@lru_cache(maxsize=8)
def _glyph_font(px):
    for f in GLYPH_FONTS:
        if os.path.exists(f):
            return ImageFont.truetype(f, px)
    return None


def glyph_image(name, size, rgb):
    """Glyph drawn in RGBA, centered."""
    cp = GLYPHS.get(name, GLYPHS["open"])[0]
    font = _glyph_font(int(size * 0.80))
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    if font is None:
        return img
    d = ImageDraw.Draw(img)
    d.text((size / 2, size / 2), chr(cp), font=font, fill=rgb + (255,), anchor="mm")
    return img


# ---------------------------------------------------------------- program icons (Win32)

class _ICONINFO(ctypes.Structure):
    _fields_ = [("fIcon", wt.BOOL), ("xHotspot", wt.DWORD), ("yHotspot", wt.DWORD),
                ("hbmMask", wt.HBITMAP), ("hbmColor", wt.HBITMAP)]


class _BITMAP(ctypes.Structure):
    _fields_ = [("bmType", wt.LONG), ("bmWidth", wt.LONG), ("bmHeight", wt.LONG),
                ("bmWidthBytes", wt.LONG), ("bmPlanes", wt.WORD), ("bmBitsPixel", wt.WORD),
                ("bmBits", ctypes.c_void_p)]


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG),
                ("biPlanes", wt.WORD), ("biBitCount", wt.WORD), ("biCompression", wt.DWORD),
                ("biSizeImage", wt.DWORD), ("biXPelsPerMeter", wt.LONG),
                ("biYPelsPerMeter", wt.LONG), ("biClrUsed", wt.DWORD), ("biClrImportant", wt.DWORD)]


class _SHFILEINFOW(ctypes.Structure):
    _fields_ = [("hIcon", wt.HICON), ("iIcon", ctypes.c_int), ("dwAttributes", wt.DWORD),
                ("szDisplayName", wt.WCHAR * 260), ("szTypeName", wt.WCHAR * 80)]


_user32 = ctypes.WinDLL("user32", use_last_error=True)
_gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
_shell32 = ctypes.WinDLL("shell32", use_last_error=True)

_user32.PrivateExtractIconsW.argtypes = [wt.LPCWSTR, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                         ctypes.POINTER(wt.HICON), ctypes.POINTER(wt.UINT), wt.UINT, wt.UINT]
_user32.PrivateExtractIconsW.restype = wt.UINT
_user32.GetIconInfo.argtypes = [wt.HICON, ctypes.POINTER(_ICONINFO)]
_user32.DestroyIcon.argtypes = [wt.HICON]
_user32.GetDC.argtypes = [wt.HWND]
_user32.GetDC.restype = wt.HDC
_user32.ReleaseDC.argtypes = [wt.HWND, wt.HDC]
_gdi32.GetObjectW.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p]
_gdi32.GetDIBits.argtypes = [wt.HDC, wt.HBITMAP, wt.UINT, wt.UINT, ctypes.c_void_p,
                             ctypes.c_void_p, wt.UINT]
_gdi32.DeleteObject.argtypes = [wt.HANDLE]
_shell32.SHGetFileInfoW.argtypes = [wt.LPCWSTR, wt.DWORD, ctypes.POINTER(_SHFILEINFOW), wt.UINT, wt.UINT]
_shell32.SHGetFileInfoW.restype = ctypes.c_size_t


def _bitmap_bits(hdc, hbm, w, h):
    bih = _BITMAPINFOHEADER(ctypes.sizeof(_BITMAPINFOHEADER), w, -h, 1, 32, 0, 0, 0, 0, 0, 0)
    buf = ctypes.create_string_buffer(w * h * 4)
    _gdi32.GetDIBits(hdc, hbm, 0, h, buf, ctypes.byref(bih), 0)
    return buf.raw


def _hicon_to_image(hicon):
    info = _ICONINFO()
    if not _user32.GetIconInfo(hicon, ctypes.byref(info)):
        return None
    try:
        if not info.hbmColor:
            return None
        bm = _BITMAP()
        _gdi32.GetObjectW(info.hbmColor, ctypes.sizeof(bm), ctypes.byref(bm))
        w, h = bm.bmWidth, bm.bmHeight
        hdc = _user32.GetDC(None)
        try:
            color = _bitmap_bits(hdc, info.hbmColor, w, h)
            img = Image.frombuffer("RGBA", (w, h), color, "raw", "BGRA", 0, 1).copy()
            if img.getchannel("A").getextrema()[1] == 0:
                # old icon without alpha channel: use the mask (white = transparent)
                mask = _bitmap_bits(hdc, info.hbmMask, w, h)
                m = Image.frombuffer("RGBA", (w, h), mask, "raw", "BGRA", 0, 1).convert("L")
                img.putalpha(m.point(lambda v: 0 if v > 127 else 255))
        finally:
            _user32.ReleaseDC(None, hdc)
        return img
    finally:
        if info.hbmColor:
            _gdi32.DeleteObject(info.hbmColor)
        if info.hbmMask:
            _gdi32.DeleteObject(info.hbmMask)


def _extract_icon(path, index=0, size=256):
    hicon = wt.HICON()
    iid = wt.UINT()
    n = _user32.PrivateExtractIconsW(path, index, size, size, ctypes.byref(hicon), ctypes.byref(iid), 1, 0)
    if n == 0 or n == 0xFFFFFFFF or not hicon:
        return None
    try:
        return _hicon_to_image(hicon)
    finally:
        _user32.DestroyIcon(hicon)


def _shell_icon(path):
    """32px icon that Explorer shows (last resort)."""
    sfi = _SHFILEINFOW()
    if not _shell32.SHGetFileInfoW(path, 0, ctypes.byref(sfi), ctypes.sizeof(sfi), 0x100):  # SHGFI_ICON
        return None
    try:
        return _hicon_to_image(sfi.hIcon)
    finally:
        _user32.DestroyIcon(sfi.hIcon)


def _read_lnk(path):
    from comtypes.client import CreateObject
    lnk = CreateObject("WScript.Shell", dynamic=True).CreateShortcut(path)
    return str(lnk.TargetPath or ""), str(lnk.IconLocation or "")


def _resolve_lnk(path):
    """(target, icon_file, index) of a .lnk shortcut."""
    try:
        import comthread  # COM objects must stay in the COM thread
        target, loc = comthread.call(_read_lnk, path)
    except Exception:
        return "", "", 0
    icon_file, _, idx = loc.rpartition(",")
    try:
        idx = int(idx)
    except ValueError:
        icon_file, idx = loc, 0
    return target, os.path.expandvars(icon_file), idx


def file_icon(path):
    """Icon of a file: image, .ico, .exe, .dll or .lnk. Returns RGBA or None."""
    path = os.path.expandvars(path)
    if not os.path.exists(path):
        return None
    ext = Path(path).suffix.lower()
    if ext in (".png", ".jpg", ".jpeg", ".bmp", ".gif", ".webp", ".ico"):
        try:
            img = Image.open(path)
            if ext == ".ico" and img.info.get("sizes"):
                img.size = max(img.info["sizes"])
            return img.convert("RGBA")
        except Exception:
            return None
    if ext == ".lnk":
        target, icon_file, idx = _resolve_lnk(path)
        for candidate, i in ((icon_file, idx), (target, 0)):
            if candidate and os.path.exists(candidate):
                img = file_icon(candidate) if Path(candidate).suffix.lower() != ".exe" else _extract_icon(candidate, i)
                if img:
                    return img
        return _shell_icon(path)
    if ext == ".exe":
        # Apps installed with Squirrel (e.g. Discord) launch Update.exe; the real icon is app.ico
        app_ico = Path(path).parent / "app.ico"
        if Path(path).name.lower() == "update.exe" and app_ico.exists():
            return file_icon(str(app_ico))
    return _extract_icon(path) or _shell_icon(path)


# ---------------------------------------------------------------- Steam

@lru_cache(maxsize=1)
def _steam_dir():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as k:
            return Path(winreg.QueryValueEx(k, "SteamPath")[0])
    except OSError:
        return None


@lru_cache(maxsize=1)
def _steam_icon_map():
    """appid -> path of the official .ico (steam/games/<hash>.ico), read from appinfo.vdf."""
    steam = _steam_dir()
    if not steam:
        return {}
    games = steam / "steam" / "games"
    try:
        icos = {f.stem for f in games.glob("*.ico")}
        data = (steam / "appcache" / "appinfo.vdf").read_bytes()
    except OSError:
        return {}
    magic = struct.unpack_from("<I", data, 0)[0]
    off = 16 if magic >= 0x07564429 else 8  # v29 has the string table offset in the header
    out = {}
    while off + 8 <= len(data):
        appid, size = struct.unpack_from("<II", data, off)
        if appid == 0:
            break
        blob = data[off + 8: off + 8 + size]
        off += 8 + size
        for m in re.findall(rb"[0-9a-f]{40}", blob):
            h = m.decode()
            if h in icos:
                out[appid] = games / f"{h}.ico"
                break
    return out


def steam_icon(appid):
    path = _steam_icon_map().get(int(appid))
    if path:
        img = file_icon(str(path))
        if img:
            return img
    steam = _steam_dir()
    if steam:  # small library icon
        cache = steam / "appcache" / "librarycache"
        for p in list((cache / str(appid)).glob("*.jpg")) + [cache / f"{appid}_icon.jpg"]:
            if re.fullmatch(r"[0-9a-f]{40}|\d+_icon", p.stem) and p.exists():
                return Image.open(p).convert("RGBA")
    return None


# ---------------------------------------------------------------- composing

@lru_cache(maxsize=256)
def _source(kind, value):
    """Source image (RGBA, any size) or None. Cached."""
    try:
        if kind == "steam":
            return steam_icon(value)
        if kind == "file":
            return file_icon(value)
    except Exception:
        return None
    return None


def resolve(btn, muted=False, page=0, running=False, art=None):
    """Picks the button icon: ('glyph', name) | ('steam', id) | ('file', path) | None."""
    spec = btn.get("icon", "auto") or "auto"
    if spec == "none":
        return None
    if spec.startswith("glyph:"):
        name = spec[6:]
        if btn.get("action") == "mic_mute" and muted and name == "mic":
            name = "mic_off"
        return ("glyph", name)
    if spec != "auto":
        return ("file", spec)

    action = btn.get("action")
    if action == "media":
        return ("glyph", MEDIA_GLYPH.get(btn.get("key"), "play"))
    if action == "mic_mute":
        return ("glyph", "mic_off" if muted else "mic")
    if action == "autoclick":
        return ("glyph", "stop" if running else "mouse")
    if action == "info":
        if btn.get("info") == "now_playing":
            return ("art", None) if art is not None else ("glyph", "music")
        return None  # the other live buttons are text + meter
    if action == "hotkey":
        return ("glyph", "keyboard")
    if action == "multi":
        return ("glyph", "list")
    if action == "text":
        return ("glyph", "text")
    if action == "system":
        return ("glyph", SYSTEM_GLYPH.get(btn.get("command"), "settings"))
    if action == "timer":
        return None if running else ("glyph", "timer")  # while it runs the button shows the time
    if action == "audio_out":
        return ("glyph", "speakers")
    if action == "page":
        return ("glyph", "right" if int(btn.get("page", 0)) > page else "left")
    if action == "open":
        target = os.path.expandvars(str(btn.get("target", "")))
        m = re.match(r"steam://(?:rungameid|run)/(\d+)", target)
        if m:
            return ("steam", m.group(1))
        if target.startswith("steam://"):
            return ("glyph", "game")
        if "://" in target:
            return ("glyph", "globe")
        if target:
            return ("file", target)
        return ("glyph", "open")
    return None


def render(btn, color_hex, size, muted=False, page=0, scale=1, running=False, art=None):
    """Final icon (RGB, size*scale) on top of the button color, or None."""
    src = resolve(btn, muted, page, running, art)
    if src is None:
        return None
    px = size * scale
    bg = hex_rgb(color_hex)
    out = Image.new("RGB", (px, px), bg)
    if src[0] == "glyph":
        out.paste(glyph_image(src[1], px, text_rgb(bg)), (0, 0), glyph_image(src[1], px, text_rgb(bg)))
        return out
    img = art if src[0] == "art" else _source(*src)
    if img is None:  # program icon not found: use a generic glyph
        fallback = "game" if src[0] == "steam" else "open"
        g = glyph_image(fallback, px, text_rgb(bg))
        out.paste(g, (0, 0), g)
        return out
    if src[0] == "art":
        return rounded(img, px, max(3, px // 7), bg)
    img = img.copy()
    img.thumbnail((px, px), Image.LANCZOS)
    out.paste(img, ((px - img.width) // 2, (px - img.height) // 2), img)
    return out


def to_rgb565(img):
    """RGB565 little-endian bytes (the firmware uses setSwapBytes)."""
    r, g, b = (ch.tobytes() for ch in img.convert("RGB").split())
    out = bytearray(len(r) * 2)
    out[0::2] = bytes(((y & 0x1C) << 3) | (z >> 3) for y, z in zip(g, b))
    out[1::2] = bytes((x & 0xF8) | (y >> 5) for x, y in zip(r, g))
    return bytes(out)


def pack(img):
    """(hash, w, h, bytes) as it goes to the CYD."""
    data = to_rgb565(img)
    return hashlib.sha1(data + bytes([img.width, img.height])).hexdigest()[:8], img.width, img.height, data


_icon_cache = {}  # what the button looks like -> packed icon (rendering 12 icons a second is wasteful)


def device_icon(btn, color_hex, size, muted=False, page=0, running=False, art=None):
    """(hash, w, h, bytes) to send to the CYD, or None."""
    src = resolve(btn, muted, page, running, art)
    if src is None:
        return None
    key = (src, color_hex, size, id(art) if src[0] == "art" else 0)
    if key in _icon_cache and (src[0] != "art" or _icon_cache[key][0] is art):
        return _icon_cache[key][1]
    out = pack(render(btn, color_hex, size, muted, page, running=running, art=art))
    if len(_icon_cache) > 300:
        _icon_cache.clear()
    _icon_cache[key] = (art, out)
    return out


def rounded(img, size, radius, bg):
    """Square image with rounded corners over a background color (RGB)."""
    k = 4
    mask = Image.new("L", (size * k, size * k), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, size * k - 1, size * k - 1), radius * k, fill=255)
    out = Image.new("RGB", (size, size), bg)
    pic = Image.new("RGB", (size, size), bg)
    small = img.convert("RGBA").resize((size, size), Image.LANCZOS)
    pic.paste(small, (0, 0), small)
    out.paste(pic, (0, 0), mask.resize((size, size), Image.LANCZOS))
    return out


@lru_cache(maxsize=64)
def app_icon(path, size, bg):
    """Icon of a program (or a glyph, as "glyph:<name>") on a background color, for the mixer."""
    out = Image.new("RGB", (size, size), bg)
    img = glyph_image(path[6:], size, (240, 243, 248)) if path.startswith("glyph:") else _source("file", path)
    if img is None:
        img = glyph_image("volume", size, (240, 243, 248))
    img = img.copy()
    img.thumbnail((size, size), Image.LANCZOS)
    out.paste(img, ((size - img.width) // 2, (size - img.height) // 2), img)
    return out


# ---------------------------------------------------------------- logo

def logo(size=256):
    """App logo: the yellow CYD board with a grid of colored keys (RGBA)."""
    k = 4  # supersampling
    n = size * k
    img = Image.new("RGBA", (n, n), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)

    def r(v):
        return int(v * n / 256)
    d.rounded_rectangle((r(4), r(30), r(252), r(230)), r(30), fill=(214, 160, 22))
    d.rounded_rectangle((r(8), r(32), r(248), r(224)), r(27), fill=(242, 190, 40))
    d.rounded_rectangle((r(26), r(50), r(230), r(206)), r(12), fill=(11, 13, 16))
    colors = [(30, 136, 229), (46, 125, 50), (198, 40, 40), (249, 168, 37), (142, 36, 170), (88, 101, 242)]
    for i, c in enumerate(colors):
        x, y = 38 + (i % 3) * 64, 62 + (i // 3) * 70
        d.rounded_rectangle((r(x), r(y), r(x + 52), r(y + 60)), r(11), fill=c)
    return img.resize((size, size), Image.LANCZOS)
