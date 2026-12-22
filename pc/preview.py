"""Draws the CYD screen on the PC with Pillow, following the same rules as the firmware."""

from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

import icons
import live
import streamdeck as sd

SCREEN_W, SCREEN_H, HEADER_H = 320, 240, 30
COLS, ROWS = 4, 3
BTN_W, BTN_H, MARGIN, RADIUS = 80, 70, 3, 11
MAX_TEXT_W = BTN_W - 2 * MARGIN - 6

BG, CARD = sd.SCREEN_BG, sd.CARD_BG
TRACK, TEXT, MUTED = (44, 50, 62), (240, 243, 248), (140, 148, 164)
ACCENT, RED = (77, 163, 255), (229, 57, 53)

S = 2     # preview scale on the PC screen
SS = 4    # supersampling, for smooth edges
PAD = 26  # yellow frame around the screen (preview pixels)

FONT = Path(__file__).resolve().parent / "fonts" / "Roboto-Medium.ttf"
if not FONT.exists():
    FONT = sd.RES_DIR / "fonts" / "Roboto-Medium.ttf"

SAMPLE_CHANNELS = [("Discord", 80), ("Spotify", 45), ("Game", 65)]


def mix(a, b, pct):
    return tuple(int(x + (y - x) * pct / 100) for x, y in zip(a, b))


class Preview:
    def __init__(self, window_bg):
        self.window_bg = window_bg
        self.fonts = {px: ImageFont.truetype(str(FONT), px * SS) for px in (13, 16, 20, 30)}
        self.sym = {px: icons._glyph_font(px * SS) for px in (14, 22)}
        self.bezel = self._make_bezel()

    @property
    def size(self):
        return self.bezel.size

    def _make_bezel(self):
        w, h = SCREEN_W * S + 2 * PAD, SCREEN_H * S + 2 * PAD
        k = 2
        big = Image.new("RGB", (w * k, h * k), self.window_bg)
        d = ImageDraw.Draw(big)
        d.rounded_rectangle((0, 0, w * k - 1, h * k - 1), 22 * k, fill=(214, 160, 22))
        d.rounded_rectangle((2 * k, 2 * k, (w - 2) * k, (h - 3) * k), 20 * k, fill=(240, 186, 40))
        x0 = (PAD - 7) * k
        d.rounded_rectangle((x0, x0, w * k - x0, h * k - x0), 7 * k, fill=(18, 18, 20))
        return big.resize((w, h), Image.LANCZOS)

    # ---- text

    def tw(self, px, s):
        return self.fonts[px].getlength(s) / SS

    def cut(self, px, s, max_w):
        """The text, ending in "..." if it does not fit."""
        if self.tw(px, s) <= max_w:
            return s
        while s and self.tw(px, s.rstrip() + "…") > max_w:
            s = s[:-1]
        return s.rstrip() + "…"

    def text(self, px, s, x, cy, fill, align="m"):
        """Capitals vertically centered on cy, like the firmware."""
        f = self.fonts[px]
        cap = -f.getbbox("H", anchor="ls")[1]
        self.d.text((x * SS, cy * SS + cap / 2), s, font=f, fill=fill, anchor=align + "s")

    def glyph(self, name, px, cx, cy, fill):
        if self.sym[px]:
            self.d.text((cx * SS, cy * SS), chr(icons.GLYPHS[name][0]), font=self.sym[px], fill=fill, anchor="mm")

    def wrap(self, px, lines, max_w):
        if len(lines) != 1 or self.tw(px, lines[0]) <= max_w or " " not in lines[0][1:]:
            return lines
        s = lines[0]
        sp = min((i for i, c in enumerate(s) if c == " " and i), key=lambda i: abs(i - len(s) // 2))
        return [s[:sp], s[sp + 1:]]

    def label(self, label, cx, cy, max_w, fill):
        base = label.split("^")[:3]
        lines, px, lh = self.wrap(16, base, max_w), 16, 20
        if len(lines) > 2 or any(self.tw(16, ln) > max_w for ln in lines):
            lines, px, lh = self.wrap(13, base, max_w), 13, 16
        for n, ln in enumerate(lines):
            self.text(px, self.cut(px, ln, max_w), cx, cy - (len(lines) - 1) * lh / 2 + n * lh, fill)

    def caption_fits(self, label):
        return self.tw(13, sd._clean(label, 55).replace("^", " ")) <= MAX_TEXT_W

    # ---- shapes

    def rrect(self, x, y, w, h, r, fill=None, outline=None, width=1):
        k = SS
        self.d.rounded_rectangle((x * k, y * k, (x + w) * k - 1, (y + h) * k - 1), r * k, fill=fill,
                                 outline=outline, width=int(width * k))

    def paste(self, img, cx, cy):
        """An icon already rendered at SS scale, centered."""
        self.img.paste(img, (int(cx * SS - img.width / 2), int(cy * SS - img.height / 2)))

    # ---- pages

    def render(self, cfg, page, sel=None, drag_over=None, connected=False, states=None, info=None, history=None):
        """states(i) -> sd.State of button i. history = lists of percents for the monitor graphs."""
        self.img = Image.new("RGB", (SCREEN_W * SS, SCREEN_H * SS), BG)
        self.d = ImageDraw.Draw(self.img)
        self.header(cfg["pages"], page, connected)
        pg = cfg["pages"][page]
        kind = sd.page_type(pg)
        if kind == "mixer":
            self.mixer(info)
        elif kind == "player":
            self.player(info)
        elif kind == "monitor":
            self.monitor(info, history)
        else:
            for i in range(COLS * ROWS):
                btn = pg["buttons"][i] if i < len(pg["buttons"]) else None
                self.button(i, btn, states(i) if states else sd.State(), page, info)
                if i == sel:
                    self.ring(i, (255, 214, 0))
                elif i == drag_over:
                    self.ring(i, ACCENT)
        out = self.bezel.copy()
        out.paste(self.img.resize((SCREEN_W * S, SCREEN_H * S), Image.LANCZOS), (PAD, PAD))
        return out

    def header(self, pages, page, connected):
        import time
        many = len(pages) > 1
        name = self.cut(16, sd._clean(pages[page]["name"], 35), 170)
        self.text(16, name, SCREEN_W / 2, 12 if many else 15, TEXT)
        if many:
            k = SS
            for x, s in ((14, -1), (SCREEN_W - 14, 1)):
                self.d.line([((x - 2.5 * s) * k, 10 * k), ((x + 2.5 * s) * k, 15 * k), ((x - 2.5 * s) * k, 20 * k)],
                            fill=MUTED, width=2 * k, joint="curve")
            x = SCREEN_W / 2 - (len(pages) * 8) / 2
            for p in range(len(pages)):
                w = 12 if p == page else 4
                self.rrect(x, 24, w, 4, 2, ACCENT if p == page else TRACK)
                x += w + 4
        if connected:
            self.text(13, time.strftime("%H:%M"), SCREEN_W - 32, 15, MUTED, "r")
        else:
            self.d.ellipse([(SCREEN_W - 42) * SS, 11 * SS, (SCREEN_W - 34) * SS, 19 * SS], fill=RED)

    def slot(self, i):
        return (i % COLS) * BTN_W, HEADER_H + (i // COLS) * BTN_H

    def ring(self, i, color):
        x, y = self.slot(i)
        self.rrect(x + 0.5, y + 0.5, BTN_W - 1, BTN_H - 1, RADIUS + 2, outline=color, width=2)

    def button(self, i, btn, st, page, info):
        x, y = self.slot(i)
        w, h = BTN_W - 2 * MARGIN, BTN_H - 2 * MARGIN
        if not btn:
            self.rrect(x + MARGIN, y + MARGIN, w, h, RADIUS, outline=(34, 39, 48))
            self.text(20, "+", x + BTN_W / 2, y + BTN_H / 2, (66, 74, 90))
            return
        v = sd.button_view(btn, st, info)
        fill = icons.hex_rgb("#" + sd._color(v.color))
        fg = icons.text_rgb(fill)
        self.rrect(x + MARGIN, y + MARGIN, w, h, RADIUS, fill)
        up = 4 if v.meter is not None else 0
        cx, cy = x + BTN_W / 2, y + BTN_H / 2 - up
        label = sd._clean(v.label, 55)
        muted = btn.get("action") == "mic_mute" and v.active
        icon = icons.render(btn, "#" + sd._color(v.color), icons.SMALL if label else icons.BIG, muted, page,
                            scale=SS, running=v.active, art=v.art)
        if icon is not None and not label:
            self.paste(icon, cx, cy)
        elif icon is not None:
            self.paste(icon, cx, cy - 9)
            cap = label.split("^")[0] if v.flags & sd.FLAG_VALUE else label.replace("^", " ")
            self.text(13, self.cut(13, cap, MAX_TEXT_W), cx, y + BTN_H - 14 - up, fg)
        elif v.flags & sd.FLAG_VALUE and "^" in label:
            a, b = label.split("^")[:2]
            self.text(13, self.cut(13, a, MAX_TEXT_W), cx, cy - 13, mix(fill, fg, 75))
            px = 20 if self.tw(20, b) <= MAX_TEXT_W else 16
            self.text(px, self.cut(px, b, MAX_TEXT_W), cx, cy + 8, fg)
        else:
            self.label(label, cx, cy, MAX_TEXT_W, fg)
        if v.flags & sd.FLAG_HOLD:
            for n in range(3):
                ex, ey = x + BTN_W - 11 - n * 5, y + 10
                self.d.ellipse([(ex - 1.3) * SS, (ey - 1.3) * SS, (ex + 1.3) * SS, (ey + 1.3) * SS], fill=mix(fill, fg, 60))
        if v.meter is not None:
            bw = BTN_W - 24
            self.rrect(x + 12, y + BTN_H - 13, bw, 4, 2, mix(fill, (0, 0, 0), 45))
            fw = bw * min(int(v.meter), 100) / 100
            if fw > 0:
                self.rrect(x + 12, y + BTN_H - 13, max(fw, 4), 4, 2, fg)

    def mixer(self, info):
        vol = info.volume if info and info.volume is not None else 50
        chans = [("Master", vol)] + SAMPLE_CHANNELS
        w = SCREEN_W // len(chans)
        for n, (name, pct) in enumerate(chans):
            x, cx = n * w, n * w + w / 2
            self.rrect(x + 2, HEADER_H + 2, w - 4, SCREEN_H - HEADER_H - 5, 12, CARD)
            self.glyph(("volume", "chat", "music", "game")[n], 22, cx, HEADER_H + 30, TEXT)
            top, th = HEADER_H + 58, 108
            self.rrect(cx - 13, top, 26, th, 10, TRACK)
            fh = th * pct / 100
            if fh >= 1:
                full = Image.new("L", self.img.size, 0)
                md = ImageDraw.Draw(full)
                md.rounded_rectangle([(cx - 13) * SS, top * SS, (cx + 13) * SS - 1, (top + th) * SS - 1], 10 * SS, fill=255)
                md.rectangle([(cx - 13) * SS, top * SS, (cx + 13) * SS, (top + th - fh) * SS], fill=0)
                self.img.paste(ACCENT, (0, 0), full)
            self.text(16, f"{pct:.0f}", cx, HEADER_H + 180, TEXT)
            self.text(13, name, cx, HEADER_H + 197, MUTED)

    def player(self, info):
        m = info.media if info else None
        title, artist = (m["title"] or m["artist"], m["artist"]) if m else ("", "")
        x, y = 12, HEADER_H + 6
        if m and m["art"] is not None:
            self.paste(icons.rounded(m["art"], 112 * SS, 12 * SS, BG), x + 56, y + 56)
        else:
            self.rrect(x, y, 112, 112, 12, CARD)
            self.glyph("music", 22, x + 56, y + 56, MUTED)
        if title:
            words, lines = sd._clean(title, 95).replace("^", " ").split(" "), []
            while words and len(lines) < 3:
                line = words.pop(0)
                while words and self.tw(20, line + " " + words[0]) <= 176:
                    line += " " + words.pop(0)
                if len(lines) == 2 and words:
                    line += " " + " ".join(words)
                lines.append(self.cut(20, line, 176))
            for n, ln in enumerate(lines):
                self.text(20, ln, 136, HEADER_H + 20 + 25 * n, TEXT, "l")
            self.text(16, self.cut(16, sd._clean(artist, 63), 176), 136, HEADER_H + 24 + 25 * len(lines), MUTED, "l")
        else:
            self.text(16, "Nothing playing", 136, HEADER_H + 62, MUTED, "l")
        if m and m["len"]:
            pos, ln = live.LiveInfo.position(m), m["len"]
            self.text(13, f"{int(pos) // 60}:{int(pos) % 60:02d}", 12, 164, MUTED, "l")
            self.text(13, f"{int(ln) // 60}:{int(ln) % 60:02d}", SCREEN_W - 12, 164, MUTED, "r")
            self.rrect(56, 161, 208, 6, 3, TRACK)
            self.rrect(56, 161, max(6, 208 * pos / ln), 6, 3, ACCENT)
        names = ["vol_down", "prev", "pause" if m and m["playing"] else "play", "next", "vol_up"]
        for n, g in enumerate(names):
            cx, cy, r = 32 + 64 * n, 209, 24 if n == 2 else 21
            self.d.ellipse([(cx - r) * SS, (cy - r) * SS, (cx + r) * SS, (cy + r) * SS], fill=ACCENT if n == 2 else CARD)
            self.glyph(g, 14 if n in (0, 4) else 22, cx, cy, (0, 0, 0) if n == 2 else TEXT)

    def monitor(self, info, history):
        w, h = SCREEN_W // 2, (SCREEN_H - HEADER_H) // 2
        for n, (name, value, _, color) in enumerate(info.cards() if info else []):
            x, y = (n % 2) * w, HEADER_H + (n // 2) * h
            self.rrect(x + 3, y + 3, w - 6, h - 6, 12, CARD)
            c = icons.hex_rgb(color)
            hist = list(history[n])[-64:] if history else []
            if len(hist) > 1:
                gx, gw, gy = x + 12, w - 24, y + h - 14
                pts = [((gx + gw * (64 - len(hist) + k) / 63) * SS, (gy - 42 * v / 100) * SS) for k, v in enumerate(hist)]
                self.d.polygon([(pts[0][0], gy * SS), *pts, (pts[-1][0], gy * SS)], fill=mix(CARD, c, 30))
                self.d.line(pts, fill=c, width=int(1.6 * SS), joint="curve")
            self.text(13, name, x + 14, y + 18, MUTED, "l")
            self.text(30, value, x + w - 14, y + 25, TEXT, "r")

    def hit(self, x, y, kind="buttons"):
        """Turns a click on the preview into 'prev' / 'next' / button index / None."""
        x, y = (x - PAD) / S, (y - PAD) / S
        if not (0 <= x < SCREEN_W and 0 <= y < SCREEN_H):
            return None
        if y < HEADER_H:
            return "prev" if x < 90 else "next" if x > SCREEN_W - 90 else None
        if kind != "buttons":
            return None
        return min(ROWS - 1, int((y - HEADER_H) // BTN_H)) * COLS + int(x // BTN_W)
