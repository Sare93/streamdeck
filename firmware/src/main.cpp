// Stream Deck CYD - firmware
//
// The board draws the pages and tells the PC what is touched. All the
// configuration (labels, colors, icons, actions) lives in the PC app, which
// sends it over the USB cable (serial, 460800 baud).
//
// Icons are cached in flash (LittleFS): the PC only sends an icon the board
// does not have yet. Icons that change all the time (album covers, app icons
// of the mixer) stay in RAM, so they do not wear the flash.
//
// Protocol (text lines, fields separated by '|', UTF-8 with Latin-1 letters):
//
//   PC -> board
//     R|<pages>                      clear the layout
//     P|<page>|<kind>|<name>         page; kind: b = buttons, m = volume mixer,
//                                    p = player, s = system monitor
//     B|<page>|<i>|RRGGBB|<icon>|<flags>|txt
//                                    button (i = 0..11; icon = 8-hex hash or empty;
//                                    '^' = line break; empty text + icon = big icon)
//                                    flags: 1 = has a hold action, 2 = repeats while held,
//                                    4 = value (small title, big second line)
//     C|<page>|<i>                   empty slot
//     E                              end of layout: draw and request missing icons
//     I|<hash>|<w>|<h>|<n>|<ram>|<sum>  followed by n bytes of RGB565: one icon
//                                    (sum = 16-bit sum of the bytes; ram 1 = do not save)
//     G|<page>                       go to a page
//     F|<page>|<i>                   flash the button red (the action failed)
//     L|<bright>|<dim_s>|<off_s>|<clock>|<level>  backlight: brightness 5..100 %, dim and off
//                                    after so many idle seconds (0 = never); clock 1 = show a
//                                    big clock while dimmed; level = brightness while dimmed,
//                                    in % of the normal one
//     J|<what>                       s = open the settings, c = open the touch calibration,
//                                    r = back to the factory calibration
//     M|<page>|<i>|<pct>             meter bar at the bottom of a button (-1 = none)
//     T|<HH:MM>|<date>               time, for the header and the idle clock
//     Y|<n>                          number of mixer channels (0..5)
//     X|<ch>|<pct>|<muted>|<icon>|<name>   mixer channel
//     A|<playing>|<pos>|<len>|<icon>|<artist>|<title>   player (seconds; len 0 = unknown)
//     W|<card>|RRGGBB|<pct>|<name>|<value>   system monitor card (0..3); adds to its graph
//     K                              keep-alive (the PC sends one every ~2 s)
//     ?                              ask for identification
//     Z|<y>                          send 8 rows of the screen, from y (for screenshots)
//     U|<size>|<md5>                 update the firmware over this same cable: the board answers
//                                    U|0 and then U|<bytes> after every 4 KB block it stores,
//                                    U|ok before restarting, or U|error
//
//   board -> PC
//     H|streamdeck|5|<board>|<ver>   identification (on boot and in reply to '?')
//     D|<page>|<i>                   button tapped (repeats while held with flag 2)
//     O|<page>|<i>                   button held (only with flag 1)
//     N|<hash>                       request an icon, one at a time
//     Q                              no icons missing
//     S|<page>                       the page shown changed
//     V|<ch>|<pct>                   mixer slider moved
//     X|<ch>                         mixer channel icon tapped (mute / unmute)
//     Z|<y>|<sum>                    8 rows of the screen: 320*8 RGB565 pixels (big-endian)
//     L|...                          same fields as above: changed in the settings of the board
//     A|<what>                       player: prev, play, next, vol_up, vol_down, or seek:<pct>

#include <Arduino.h>
#include <FS.h>
#include <LittleFS.h>
#include <Preferences.h>
#include <SPI.h>
#include <TFT_eSPI.h>
#include <Update.h>
#include <XPT2046_Touchscreen.h>

#include "fonts.h"

// Touch controller pins on the CYD (separate SPI bus from the display)
#define XPT2046_IRQ 36
#define XPT2046_MOSI 32
#define XPT2046_MISO 39
#define XPT2046_CLK 25
#define XPT2046_CS 33

#ifndef TOUCH_X_MIN
#define TOUCH_X_MIN 200
#define TOUCH_X_MAX 3700
#define TOUCH_Y_MIN 240
#define TOUCH_Y_MAX 3800
#endif

#ifndef BOARD_NAME
#define BOARD_NAME "cyd"
#endif
#define FW_VERSION "2.0.0"

static const uint32_t BAUD = 460800;
static const int SCREEN_W = 320;
static const int SCREEN_H = 240;
static const int HEADER_H = 30;
static const int COLS = 4;
static const int ROWS = 3;
static const int PER_PAGE = COLS * ROWS;
static const int MAX_PAGES = 8;
static const int BTN_W = SCREEN_W / COLS;               // 80
static const int BTN_H = (SCREEN_H - HEADER_H) / ROWS;  // 70
static const int BTN_MARGIN = 3;
static const int BTN_RADIUS = 11;
static const int MAX_ICON = 112;
static const int MAX_CH = 5;
static const int GRAPH_N = 64;
static const unsigned long LINK_TIMEOUT_MS = 6000;
static const unsigned long HOLD_MS = 450;
static const int BL_CHANNEL = 0;

static const uint8_t FLAG_HOLD = 1, FLAG_REPEAT = 2, FLAG_VALUE = 4;

// Theme colors (RGB565)
#define RGB(r, g, b) (uint16_t)((((r) & 0xF8) << 8) | (((g) & 0xFC) << 3) | ((b) >> 3))
static const uint16_t COL_BG = RGB(10, 12, 16);
static const uint16_t COL_CARD = RGB(24, 28, 36);
static const uint16_t COL_TRACK = RGB(44, 50, 62);
static const uint16_t COL_TEXT = RGB(240, 243, 248);
static const uint16_t COL_MUTED = RGB(140, 148, 164);
static const uint16_t COL_ACCENT = RGB(77, 163, 255);
static const uint16_t COL_RED = RGB(229, 57, 53);

// Characters of the symbol fonts (tools/make_fonts.py)
#define SYM_PLAY "a"
#define SYM_PAUSE "b"
#define SYM_PREV "c"
#define SYM_NEXT "d"
#define SYM_VOL_DOWN "e"
#define SYM_VOL_UP "f"
#define SYM_SPEAKER "g"
#define SYM_MUTED "h"
#define SYM_LEFT "i"
#define SYM_RIGHT "j"
#define SYM_NOTE "k"

struct Button {
  bool used;
  uint16_t color;
  bool darkText;
  uint8_t flags;
  int8_t meter;  // 0..100, -1 = no meter bar
  char icon[9];
  char label[56];
};

struct Page {
  char kind;
  char name[36];
};

struct Channel {
  int pct;
  bool muted;
  char icon[9];
  char name[28];
};

struct Card {
  uint16_t color;
  int pct;
  char name[20];
  char value[20];
  uint8_t hist[GRAPH_N];
  int n;
};

static Button buttons[MAX_PAGES][PER_PAGE];
static Page pages[MAX_PAGES];
static int pageCount = 0;
static int currentPage = 0;
static bool layoutReady = false;

static Channel channels[MAX_CH];
static int channelCount = 0;
static Card cards[4];
static struct {
  bool playing;
  int pos, len;
  char icon[9];
  char artist[64];
  char title[96];
  unsigned long at;  // millis() when pos was true
} player;

static char clockText[8] = "";
static char dateText[32] = "";

TFT_eSPI tft;
TFT_eSprite cv(&tft);  // canvas: everything is drawn here first, so nothing flickers
SPIClass touchSpi(VSPI);
XPT2046_Touchscreen ts(XPT2046_CS, XPT2046_IRQ);

static bool linked = false;
static unsigned long lastRx = 0;

// ---------- backlight ----------

static int brightness = 100;          // %
static unsigned long dimAfter = 60;   // s, 0 = never
static unsigned long offAfter = 300;  // s, 0 = never
static bool idleClock = true;
static int dimLevel = 25;             // % of the normal brightness while dimmed
static bool previewDim = false;       // the dimmed brightness is being chosen
static unsigned long lastActivity = 0;
static int blLevel = 2;  // 0 = off, 1 = dim, 2 = on
static int blDuty = 0;   // current duty: fades towards the target
static bool clockShown = false;

// Screens of the board itself, over the page
enum Overlay { NONE, SETTINGS, CALIBRATE };
static Overlay overlay = NONE;
static void closeOverlay();

static bool covered() { return clockShown || overlay != NONE; }

static void drawPage();
static void drawIdleClock();

static int targetDuty() {
  if (blLevel == 1 || previewDim) return max(3, brightness * 255 / 100 * dimLevel / 100);
  if (blLevel == 2) return brightness * 255 / 100;
  return 0;
}

static void updateBacklight() {
  unsigned long idle = (millis() - lastActivity) / 1000;
  if (overlay != NONE && idle >= 60) closeOverlay();
  int level = 2;
  if (overlay != NONE) level = 2;
  else if (offAfter && idle >= offAfter) level = 0;
  else if (dimAfter && idle >= dimAfter) level = 1;
  if (level != blLevel) {
    blLevel = level;
    if (level == 1 && idleClock && layoutReady && linked && clockText[0]) {
      clockShown = true;
      drawIdleClock();
    } else if (level == 2 && clockShown) {
      clockShown = false;
      if (layoutReady) drawPage();
    }
  }
  static unsigned long last = 0;
  if (millis() - last < 8) return;
  last = millis();
  int target = targetDuty();
  if (blDuty == target) return;
  int step = max(1, abs(target - blDuty) / 6);
  blDuty += blDuty < target ? step : -step;
  ledcWrite(BL_CHANNEL, blDuty);
}

// ---------- icons: flash (LittleFS) and RAM ----------

struct RamIcon {
  char hash[9];
  uint8_t w, h;
  uint16_t *px;
  unsigned long used;
};
static RamIcon ramIcons[64];
// Reading an icon from flash takes ~40 ms, so they also stay in RAM: a page appears at once.
static const size_t RAM_ICON_BYTES = 110000, HEAP_RESERVE = 60000;

static RamIcon *ramIcon(const char *hash) {
  for (auto &r : ramIcons)
    if (r.px && strcmp(r.hash, hash) == 0) {
      r.used = millis();
      return &r;
    }
  return nullptr;
}

static void iconPath(const char *hash, char *out, size_t n) { snprintf(out, n, "/%s.ic", hash); }

static RamIcon *roomForRamIcon(size_t n, bool evict = true);

static RamIcon *storeRamIcon(RamIcon *slot, const char *hash, int w, int h, uint16_t *px) {  // takes ownership of px
  strcpy(slot->hash, hash);
  slot->w = w;
  slot->h = h;
  slot->px = px;
  slot->used = millis();
  return slot;
}

// The icon in RAM, read from flash if needed. File: [w][h] + w*h RGB565 pixels.
// evict = false: only if it fits without throwing another one away.
static RamIcon *getIcon(const char *hash, bool evict = true) {
  if (!hash[0]) return nullptr;
  if (RamIcon *r = ramIcon(hash)) return r;
  char path[20];
  iconPath(hash, path, sizeof(path));
  if (!LittleFS.exists(path)) return nullptr;
  File f = LittleFS.open(path, "r");
  if (!f) return nullptr;
  uint8_t hdr[2] = {0, 0};
  f.read(hdr, 2);
  size_t n = (size_t)hdr[0] * hdr[1] * 2;
  RamIcon *slot = n ? roomForRamIcon(n, evict) : nullptr;
  uint16_t *px = slot ? (uint16_t *)malloc(n) : nullptr;
  bool ok = px && f.read((uint8_t *)px, n) == n;
  f.close();
  if (ok) return storeRamIcon(slot, hash, hdr[0], hdr[1], px);
  free(px);
  return nullptr;
}

static bool iconExists(const char *hash) {
  if (!hash[0]) return false;
  if (ramIcon(hash)) return true;
  char path[20];
  iconPath(hash, path, sizeof(path));
  return LittleFS.exists(path);
}

// Draws the icon on the canvas, centered at (cx, cy).
static bool drawIcon(const char *hash, int cx, int cy) {
  RamIcon *r = getIcon(hash);
  if (r) cv.pushImage(cx - r->w / 2, cy - r->h / 2, r->w, r->h, r->px);
  return r != nullptr;
}

// Deletes icons from flash that no button uses anymore.
static void cleanupIcons() {
  File root = LittleFS.open("/");
  if (!root) return;
  static char doomed[32][20];
  int nd = 0;
  File f = root.openNextFile();
  while (f && nd < 32) {
    const char *name = f.name();
    if (name[0] == '/') name++;
    char hash[9] = {0};
    if (strlen(name) == 11 && strcmp(name + 8, ".ic") == 0) {
      memcpy(hash, name, 8);
      bool used = false;
      for (int p = 0; p < pageCount && !used; p++)
        for (int i = 0; i < PER_PAGE && !used; i++)
          if (buttons[p][i].used && strcmp(buttons[p][i].icon, hash) == 0) used = true;
      if (!used) snprintf(doomed[nd++], sizeof(doomed[0]), "/%s", name);
    }
    f.close();
    f = root.openNextFile();
  }
  root.close();
  for (int i = 0; i < nd; i++) LittleFS.remove(doomed[i]);
}

// A free slot for an icon of n bytes; if needed (and allowed) frees the ones used longest ago.
static RamIcon *roomForRamIcon(size_t n, bool evict) {
  for (;;) {
    RamIcon *oldest = nullptr, *empty = nullptr;
    size_t total = 0;
    for (auto &r : ramIcons) {
      if (!r.px) {
        empty = &r;
        continue;
      }
      total += r.w * r.h * 2;
      if (!oldest || (long)(r.used - oldest->used) < 0) oldest = &r;
    }
    bool fits = total + n <= RAM_ICON_BYTES && ESP.getFreeHeap() >= n + HEAP_RESERVE && ESP.getMaxAllocHeap() >= n;
    if (!oldest || (empty && fits)) return empty;
    if (!evict) return nullptr;
    free(oldest->px);
    oldest->px = nullptr;
  }
}

// Missing icons are requested one at a time: the UART cannot receive while the
// flash is being written, so the next one only comes when this one is stored.
static bool iconsDirty = false;
static bool preloaded = false;  // the icons of the other pages are in RAM too
static char waitingIcon[9] = "";
static unsigned long waitingSince = 0;
static char failedIcons[6][9];  // gave up on these until the next layout
static int failedCount = 0, retries = 0;

static bool iconMissing(const char *hash) {
  if (!hash[0]) return false;
  for (int i = 0; i < min(failedCount, 6); i++)
    if (strcmp(failedIcons[i], hash) == 0) return false;
  return !iconExists(hash);
}

static const char *nextMissingIcon() {
  if (iconMissing(player.icon)) return player.icon;
  for (int c = 0; c < channelCount; c++)
    if (iconMissing(channels[c].icon)) return channels[c].icon;
  for (int k = 0; k < pageCount; k++) {  // the page on screen first
    int p = (currentPage + k) % pageCount;
    for (int i = 0; i < PER_PAGE; i++)
      if (buttons[p][i].used && iconMissing(buttons[p][i].icon)) return buttons[p][i].icon;
  }
  return nullptr;
}

static void requestIcon(const char *hash) {
  if (hash != waitingIcon) strcpy(waitingIcon, hash);
  waitingSince = millis();
  Serial.printf("N|%s\n", hash);
}

static void pollIcons() {
  if (waitingIcon[0]) {
    if (millis() - waitingSince < 2000) return;
    if (++retries < 3) {
      requestIcon(waitingIcon);
      return;
    }
    strcpy(failedIcons[failedCount++ % 6], waitingIcon);
    waitingIcon[0] = 0;
    retries = 0;
  }
  if (!iconsDirty || !layoutReady || !linked) return;
  if (const char *h = nextMissingIcon()) {
    retries = 0;
    requestIcon(h);
  } else {
    iconsDirty = false;
    preloaded = false;
    Serial.print("Q\n");
  }
}

// When there is nothing else to do, brings one icon of another page to RAM.
static void preloadIcon() {
  if (preloaded || iconsDirty || waitingIcon[0] || !layoutReady) return;
  for (int k = 0; k < pageCount; k++) {
    int p = (currentPage + k) % pageCount;
    for (int i = 0; i < PER_PAGE; i++) {
      const Button &b = buttons[p][i];
      if (!b.used || !b.icon[0] || ramIcon(b.icon)) continue;
      if (!getIcon(b.icon, false)) preloaded = true;  // full
      return;
    }
  }
  preloaded = true;
}

// ---------- canvas and text ----------

static const FontDef *curFont = nullptr;

static bool beginCanvas(int w, int h, uint16_t bg = COL_BG) {
  if (cv.width() != w || cv.height() != h || !cv.created()) {
    cv.deleteSprite();
    cv.setColorDepth(16);
    if (!cv.createSprite(w, h)) return false;
    cv.setSwapBytes(true);
    cv.setTextWrap(false);
  }
  cv.fillSprite(bg);
  return true;
}

static void useFont(const FontDef &f) {
  if (curFont == &f) return;
  cv.loadFont(f.data);
  curFont = &f;
}

// One line of text with its capitals vertically centered on cy. align: 0 left, 1 center, 2 right.
static void text(const FontDef &f, const char *s, int x, int cy, uint16_t color, int align = 1) {
  if (!s[0]) return;
  useFont(f);
  cv.setTextColor(color, color);  // same colors = blend with what is already on the canvas
  cv.setTextDatum(align == 0 ? TL_DATUM : align == 1 ? TC_DATUM : TR_DATUM);
  cv.drawString(s, x, cy + (f.cap + 1) / 2 - f.ascent);
}

static int textW(const FontDef &f, const char *s) {
  useFont(f);
  return cv.textWidth(s);
}

// Copies s to out, cut with "..." if it is wider than maxW.
static void ellipsize(const FontDef &f, const char *s, char *out, size_t n, int maxW) {
  strlcpy(out, s, n);
  if (textW(f, out) <= maxW) return;
  size_t len = strlen(out);
  while (len > 0) {
    do len--;
    while (len > 0 && (out[len] & 0xC0) == 0x80);  // whole UTF-8 characters
    while (len > 0 && out[len - 1] == ' ') len--;
    if (len + 4 > n) continue;
    strcpy(out + len, "\xE2\x80\xA6");
    if (textW(f, out) <= maxW) return;
  }
}

static int splitLines(const char *label, char lines[3][56]) {
  int n = 0;
  const char *p = label;
  while (*p && n < 3) {
    const char *e = strchr(p, '^');
    size_t len = e ? (size_t)(e - p) : strlen(p);
    if (len > 55) len = 55;
    memcpy(lines[n], p, len);
    lines[n++][len] = 0;
    if (!e) break;
    p = e + 1;
  }
  return n;
}

// Breaks a single line at the space closest to the middle if it does not fit.
static int wrapLine(const FontDef &f, char lines[3][56], int n, int maxW) {
  if (n != 1 || textW(f, lines[0]) <= maxW) return n;
  int len = strlen(lines[0]), best = -1;
  for (int i = 1; i < len; i++)
    if (lines[0][i] == ' ' && (best < 0 || abs(i - len / 2) < abs(best - len / 2))) best = i;
  if (best < 0) return n;
  strcpy(lines[1], lines[0] + best + 1);
  lines[0][best] = 0;
  return 2;
}

// Centered text: the bigger font if it fits in 2 lines, else the small one (up to 3).
static void drawLabel(const char *label, int cx, int cy, int maxW, uint16_t fg) {
  char base[3][56], lines[3][56];
  int nb = splitLines(label, base);
  if (nb == 0) return;
  memcpy(lines, base, sizeof(lines));
  const FontDef *f = &F16;
  int n = wrapLine(F16, lines, nb, maxW), lineH = 20;
  bool fits = n <= 2;
  for (int i = 0; i < n && fits; i++) fits = textW(F16, lines[i]) <= maxW;
  if (!fits) {
    memcpy(lines, base, sizeof(lines));
    f = &F13;
    n = wrapLine(F13, lines, nb, maxW);
    lineH = 16;
  }
  for (int i = 0; i < n; i++) {
    char line[60];
    ellipsize(*f, lines[i], line, sizeof(line), maxW);
    text(*f, line, cx, cy - (n - 1) * lineH / 2 + i * lineH, fg);
  }
}

static uint16_t mix(uint16_t a, uint16_t b, int pctB) { return tft.alphaBlend(pctB * 255 / 100, b, a); }

// ---------- header ----------

static void drawHeader() {
  if (!beginCanvas(SCREEN_W, HEADER_H)) return;
  bool many = pageCount > 1;
  char name[40];
  ellipsize(F16, pageCount ? pages[currentPage].name : "", name, sizeof(name), 170);
  text(F16, name, SCREEN_W / 2, many ? 12 : 15, COL_TEXT);
  if (many) {
    text(SYM18, SYM_LEFT, 14, 15, COL_MUTED);
    text(SYM18, SYM_RIGHT, SCREEN_W - 14, 15, COL_MUTED);
    int x = SCREEN_W / 2 - ((pageCount - 1) * 8 + 8) / 2;
    for (int p = 0; p < pageCount; p++) {  // the current page is a longer dot
      int w = p == currentPage ? 12 : 4;
      cv.fillSmoothRoundRect(x, 24, w, 4, 2, p == currentPage ? COL_ACCENT : COL_TRACK, COL_BG);
      x += w + 4;
    }
  }
  if (linked) text(F13, clockText, SCREEN_W - 32, 15, COL_MUTED, 2);
  else cv.fillSmoothCircle(SCREEN_W - 38, 15, 4, COL_RED, COL_BG);
  cv.pushSprite(0, 0);
}

// ---------- buttons ----------

enum Press { UP, DOWN, HELD, FAILED };

static void drawButton(int idx, Press state = UP) {
  if (!beginCanvas(BTN_W, BTN_H)) return;
  int sx = (idx % COLS) * BTN_W, sy = HEADER_H + (idx / COLS) * BTN_H;
  const Button &b = buttons[currentPage][idx];
  if (!b.used) {
    cv.pushSprite(sx, sy);
    return;
  }
  bool failed = state == FAILED;
  uint16_t fill = failed ? COL_RED : b.color;
  int in = BTN_MARGIN + (state == DOWN || state == HELD ? 2 : 0);  // the button sinks when touched
  int w = BTN_W - 2 * in, h = BTN_H - 2 * in;
  if (state == DOWN || state == HELD) {
    uint16_t ring = state == HELD ? COL_ACCENT : TFT_WHITE;
    cv.fillSmoothRoundRect(in - 2, in - 2, w + 4, h + 4, BTN_RADIUS + 2, ring, COL_BG);
    cv.fillSmoothRoundRect(in, in, w, h, BTN_RADIUS, fill, ring);
  } else {
    cv.fillSmoothRoundRect(in, in, w, h, BTN_RADIUS, fill, COL_BG);
  }

  uint16_t fg = (b.darkText && !failed) ? TFT_BLACK : TFT_WHITE;
  bool hasMeter = b.meter >= 0;
  int cx = BTN_W / 2, cy = BTN_H / 2 - (hasMeter ? 4 : 0), maxW = BTN_W - 2 * BTN_MARGIN - 6;

  if (b.flags & FLAG_VALUE) {  // live value: small title, big second line
    char lines[3][56];
    int n = splitLines(b.label, lines);
    char line[60];
    if (drawIcon(b.icon, cx, cy - 9)) {
      ellipsize(F13, n ? lines[0] : "", line, sizeof(line), maxW);
      text(F13, line, cx, BTN_H - 14 - (hasMeter ? 4 : 0), fg);
    } else if (n > 1) {
      ellipsize(F13, lines[0], line, sizeof(line), maxW);
      text(F13, line, cx, cy - 13, mix(fill, fg, 75));
      const FontDef &f = textW(F20, lines[1]) <= maxW ? F20 : F16;
      ellipsize(f, lines[1], line, sizeof(line), maxW);
      text(f, line, cx, cy + 8, fg);
    } else {
      drawLabel(b.label, cx, cy, maxW, fg);
    }
  } else if (failed || !getIcon(b.icon)) {
    drawLabel(b.label, cx, cy, maxW, fg);
  } else if (!b.label[0]) {
    drawIcon(b.icon, cx, cy);  // icon only, big
  } else {
    drawIcon(b.icon, cx, cy - 9);
    char line[60];
    char flat[56];
    strlcpy(flat, b.label, sizeof(flat));
    for (char *p = flat; *p; p++)
      if (*p == '^') *p = ' ';
    ellipsize(F13, flat, line, sizeof(line), maxW);
    text(F13, line, cx, BTN_H - 14 - (hasMeter ? 4 : 0), fg);
  }

  if ((b.flags & FLAG_HOLD) && !failed) {  // a small mark: hold it for something else
    uint16_t c = mix(fill, fg, 60);
    for (int i = 0; i < 3; i++) cv.fillSmoothCircle(BTN_W - 11 - i * 5, 10, 1, c, fill);
  }

  if (hasMeter && !failed) {
    int bw = BTN_W - 24, by = BTN_H - 13;
    uint16_t track = mix(fill, TFT_BLACK, 45);
    cv.fillSmoothRoundRect(12, by, bw, 4, 2, track, fill);
    int fw = bw * min((int)b.meter, 100) / 100;
    if (fw > 0) cv.fillSmoothRoundRect(12, by, max(fw, 4), 4, 2, fg, track);
  }
  cv.pushSprite(sx, sy);
}

// ---------- volume mixer ----------

static const int CH_TRACK_TOP = 58, CH_TRACK_H = 108;  // relative to the page area

static int channelW() { return channelCount ? SCREEN_W / channelCount : SCREEN_W; }

static void drawChannel(int c) {
  int w = channelW(), h = SCREEN_H - HEADER_H;
  // channels wider than 80 px would need a big canvas: draw the middle and clear the sides
  int cw = min(w, 80), x0 = c * w + (w - cw) / 2;
  if (!beginCanvas(cw, h)) return;
  const Channel &ch = channels[c];
  int cx = cw / 2;
  cv.fillSmoothRoundRect(2, 2, cw - 4, h - 5, 12, COL_CARD, COL_BG);
  if (!drawIcon(ch.icon, cx, 30)) text(SYM30, SYM_SPEAKER, cx, 30, COL_TEXT);

  int tw = 26, tx = cx - tw / 2;
  cv.fillSmoothRoundRect(tx, CH_TRACK_TOP, tw, CH_TRACK_H, 10, COL_TRACK, COL_CARD);
  int fh = CH_TRACK_H * ch.pct / 100;
  if (fh > 0) {
    // clip the fill to the rounded track: draw it full height, then the empty part on top
    uint16_t col = ch.muted ? COL_MUTED : COL_ACCENT;
    cv.fillSmoothRoundRect(tx, CH_TRACK_TOP, tw, CH_TRACK_H, 10, col, COL_CARD);
    int empty = CH_TRACK_H - fh;
    if (empty > 0) {
      cv.setViewport(tx, CH_TRACK_TOP, tw, empty);
      cv.fillRect(0, 0, tw, empty, COL_CARD);
      cv.fillSmoothRoundRect(0, 0, tw, CH_TRACK_H, 10, COL_TRACK, COL_CARD);
      cv.resetViewport();
    }
  }
  if (ch.muted) {
    text(SYM18, SYM_MUTED, cx, 180, COL_RED);
  } else {
    char pct[8];
    snprintf(pct, sizeof(pct), "%d", ch.pct);
    text(F16, pct, cx, 180, COL_TEXT);
  }
  char name[32];
  ellipsize(F13, ch.name, name, sizeof(name), cw - 10);
  text(F13, name, cx, 197, COL_MUTED);
  cv.pushSprite(x0, HEADER_H);
}

static void drawMixer() {
  if (channelCount == 0) {
    tft.fillRect(0, HEADER_H, SCREEN_W, SCREEN_H - HEADER_H, COL_BG);
    if (!beginCanvas(SCREEN_W, 40)) return;
    text(F16, "No sound right now", SCREEN_W / 2, 20, COL_MUTED);
    cv.pushSprite(0, 115);
    return;
  }
  int w = channelW();
  if (w > 80) tft.fillRect(0, HEADER_H, SCREEN_W, SCREEN_H - HEADER_H, COL_BG);
  for (int c = 0; c < channelCount; c++) drawChannel(c);
}

// ---------- player ----------

static const int PL_BAR_Y = 164, PL_CTRL_Y = 184;

static int playerPos() {
  int pos = player.pos + (player.playing ? (int)((millis() - player.at) / 1000) : 0);
  return player.len > 0 ? min(pos, player.len) : pos;
}

static void drawPlayerBar() {
  if (!beginCanvas(SCREEN_W, 24)) return;
  if (player.len > 0) {
    int pos = playerPos();
    char t[12];
    snprintf(t, sizeof(t), "%d:%02d", pos / 60, pos % 60);
    text(F13, t, 12, 11, COL_MUTED, 0);
    snprintf(t, sizeof(t), "%d:%02d", player.len / 60, player.len % 60);
    text(F13, t, SCREEN_W - 12, 11, COL_MUTED, 2);
    cv.fillSmoothRoundRect(56, 8, 208, 6, 3, COL_TRACK, COL_BG);
    int fw = (long)208 * pos / player.len;
    if (fw > 0) cv.fillSmoothRoundRect(56, 8, max(fw, 6), 6, 3, COL_ACCENT, COL_BG);
  }
  cv.pushSprite(0, PL_BAR_Y - 11);
}

static void drawPlayerControls(int pressed = -1) {
  const char *sym[5] = {SYM_VOL_DOWN, SYM_PREV, player.playing ? SYM_PAUSE : SYM_PLAY, SYM_NEXT, SYM_VOL_UP};
  if (!beginCanvas(SCREEN_W, SCREEN_H - PL_CTRL_Y)) return;
  for (int i = 0; i < 5; i++) {
    int cx = 32 + i * 64, cy = 25;
    uint16_t bg = i == 2 ? COL_ACCENT : COL_CARD;
    if (i == pressed) bg = mix(bg, TFT_WHITE, 35);
    cv.fillSmoothCircle(cx, cy, i == 2 ? 24 : 21, bg, COL_BG);
    text(i == 0 || i == 4 ? SYM18 : SYM30, sym[i], cx, cy, i == 2 ? TFT_BLACK : COL_TEXT);
  }
  cv.pushSprite(0, PL_CTRL_Y);
}

static void drawPlayerInfo() {
  const int top = HEADER_H + 4;
  if (!beginCanvas(130, 119)) return;
  if (!drawIcon(player.icon, 68, 58)) {
    cv.fillSmoothRoundRect(12, 2, 112, 112, 12, COL_CARD, COL_BG);
    text(SYM30, SYM_NOTE, 68, 58, COL_MUTED);
  }
  cv.pushSprite(0, top);

  const int w = SCREEN_W - 130, maxW = w - 14;
  if (!beginCanvas(w, 119)) return;
  if (!player.title[0]) {
    text(F16, "Nothing playing", 6, 58, COL_MUTED, 0);
  } else {
    // title in up to 3 lines, broken at spaces
    const char *p = player.title;
    char line[100];
    int y = 16, n = 0;
    while (*p && n < 3) {
      if (n == 2 || textW(F20, p) <= maxW) {
        ellipsize(F20, p, line, sizeof(line), maxW);
        p += strlen(p);
      } else {
        size_t cut = 0;
        for (size_t i = 1; p[i]; i++) {
          if (p[i] != ' ') continue;
          strlcpy(line, p, min(i + 1, sizeof(line)));
          if (textW(F20, line) > maxW) break;
          cut = i;
        }
        if (!cut) {  // a single long word
          ellipsize(F20, p, line, sizeof(line), maxW);
          p += strlen(p);
        } else {
          strlcpy(line, p, min(cut + 1, sizeof(line)));
          p += cut + 1;
        }
      }
      text(F20, line, 6, y, COL_TEXT, 0);
      y += 25;
      n++;
    }
    ellipsize(F16, player.artist, line, sizeof(line), maxW);
    text(F16, line, 6, y + 4, COL_MUTED, 0);
  }
  cv.pushSprite(130, top);
}

static void drawPlayer() {
  tft.fillRect(0, HEADER_H, SCREEN_W, 4, COL_BG);  // the parts below do not cover these rows
  tft.fillRect(0, PL_BAR_Y + 13, SCREEN_W, PL_CTRL_Y - PL_BAR_Y - 13, COL_BG);
  drawPlayerInfo();
  drawPlayerBar();
  drawPlayerControls();
}

// ---------- system monitor ----------

static void drawCard(int i) {
  const int w = SCREEN_W / 2, h = (SCREEN_H - HEADER_H) / 2;
  if (!beginCanvas(w, h)) return;
  const Card &c = cards[i];
  cv.fillSmoothRoundRect(3, 3, w - 6, h - 6, 12, COL_CARD, COL_BG);
  if (c.name[0]) {
    // graph: filled area under the line
    const int gx = 12, gw = w - 24, gy = h - 14, gh = 42;
    uint16_t area = mix(COL_CARD, c.color, 30);
    float px = 0, py = 0;
    for (int k = 0; k < c.n; k++) {
      float x = gx + (float)gw * (GRAPH_N - c.n + k) / (GRAPH_N - 1);
      float y = gy - (float)gh * c.hist[k] / 100;
      if (k) {
        for (int q = (int)px; q < (int)x; q++) {
          int y0 = lroundf(py + (y - py) * (q - px) / (x - px)), y1 = lroundf(py + (y - py) * (q + 1 - px) / (x - px));
          if (gy > y0) cv.drawFastVLine(q, y0, gy - y0, area);
          cv.drawFastVLine(q, min(y0, y1) - 1, abs(y1 - y0) + 2, c.color);
        }
      }
      px = x;
      py = y;
    }
    text(F13, c.name, 14, 18, COL_MUTED, 0);
    text(F30, c.value, w - 14, 25, COL_TEXT, 2);
  }
  cv.pushSprite((i % 2) * w, HEADER_H + (i / 2) * h);
}

// ---------- whole pages ----------

static char pageKind() { return pageCount ? pages[currentPage].kind : 'b'; }

static void drawPage() {
  if (covered()) return;
  drawHeader();
  switch (pageKind()) {
    case 'm':
      drawMixer();
      break;
    case 'p':
      drawPlayer();
      break;
    case 's':
      for (int i = 0; i < 4; i++) drawCard(i);
      break;
    default:
      for (int i = 0; i < PER_PAGE; i++) drawButton(i);
  }
}

static void showPage(int p) {
  currentPage = p;
  drawPage();
  Serial.printf("S|%d\n", currentPage);
}

static void drawIdleClock() {
  tft.fillScreen(TFT_BLACK);
  if (!beginCanvas(SCREEN_W, 90, TFT_BLACK)) return;
  text(F84, clockText, SCREEN_W / 2, 45, RGB(200, 208, 222));
  cv.pushSprite(0, 60);
  if (!beginCanvas(SCREEN_W, 30, TFT_BLACK)) return;
  text(F20, dateText, SCREEN_W / 2, 14, COL_MUTED);
  cv.pushSprite(0, 160);
}

static void drawWaiting() {
  tft.fillScreen(COL_BG);
  if (!beginCanvas(SCREEN_W, 110)) return;
  const uint16_t deco[] = {RGB(30, 136, 229), RGB(46, 125, 50), RGB(198, 40, 40), RGB(249, 168, 37)};
  for (int i = 0; i < 4; i++) cv.fillSmoothRoundRect(98 + i * 32, 4, 26, 26, 7, deco[i], COL_BG);
  text(F20, "Stream Deck", SCREEN_W / 2, 58, COL_TEXT);
  text(F13, "Open the app on your PC to start", SCREEN_W / 2, 84, COL_MUTED);
  text(F13, "Hold the screen for settings", SCREEN_W / 2, 102, COL_TRACK);
  cv.pushSprite(0, 62);
}

// ---------- settings of the board (kept in NVS) ----------

static Preferences prefs;
static bool displayChanged = false;  // changed on the board and the PC does not know yet

struct DisplayPrefs {
  uint8_t brightness, dimLevel, clock, version;
  uint32_t dimAfter, offAfter;
};

static void saveDisplay() {
  DisplayPrefs d = {(uint8_t)brightness, (uint8_t)dimLevel, idleClock, 1, (uint32_t)dimAfter, (uint32_t)offAfter};
  DisplayPrefs old;
  if (prefs.getBytes("display", &old, sizeof(old)) == sizeof(old) && memcmp(&old, &d, sizeof(d)) == 0) return;
  prefs.putBytes("display", &d, sizeof(d));
}

static void loadDisplay() {
  DisplayPrefs d;
  if (prefs.getBytes("display", &d, sizeof(d)) != sizeof(d) || d.version != 1) return;
  brightness = constrain((int)d.brightness, 5, 100);
  dimLevel = constrain((int)d.dimLevel, 5, 100);
  idleClock = d.clock;
  dimAfter = d.dimAfter;
  offAfter = d.offAfter;
}

static void reportDisplay() {
  displayChanged = !linked;
  if (linked) Serial.printf("L|%d|%lu|%lu|%d|%d\n", brightness, dimAfter, offAfter, idleClock ? 1 : 0, dimLevel);
}

// Touch: x = cal[0] * rawX + cal[1] * rawY + cal[2], y = the same with cal[3..5]
static const float CAL_DEFAULT[6] = {(float)SCREEN_W / (TOUCH_X_MAX - TOUCH_X_MIN), 0,
                                     -(float)TOUCH_X_MIN * SCREEN_W / (TOUCH_X_MAX - TOUCH_X_MIN),
                                     0, (float)SCREEN_H / (TOUCH_Y_MAX - TOUCH_Y_MIN),
                                     -(float)TOUCH_Y_MIN * SCREEN_H / (TOUCH_Y_MAX - TOUCH_Y_MIN)};
static float cal[6], calOld[6];
static bool ignoreTouch = false;  // until the finger leaves

static void loadCalibration() {
  if (prefs.getBytes("cal", cal, sizeof(cal)) != sizeof(cal)) memcpy(cal, CAL_DEFAULT, sizeof(cal));
}

// ---- settings screen

static const int SET_ROW_H = 33, SET_TOP = 31;
static const int SL_X = 150, SL_W = 110;
static int setDrag = -1;  // slider being dragged

static void formatTime(unsigned long s, char *out, size_t n) {
  if (!s) strlcpy(out, "Never", n);
  else if (s < 60 || s % 60) snprintf(out, n, "%lu s", s);
  else if (s < 3600) snprintf(out, n, "%lu min", s / 60);
  else snprintf(out, n, "%lu h", s / 3600);
}

static const int STEPS[] = {15, 30, 60, 120, 300, 600, 1800, 3600};  // then "Never"

static unsigned long stepTime(unsigned long cur, int dir) {
  const int n = sizeof(STEPS) / sizeof(STEPS[0]);
  if (dir > 0) {
    if (!cur) return 0;
    for (int i = 0; i < n; i++)
      if ((unsigned long)STEPS[i] > cur) return STEPS[i];
    return 0;
  }
  if (!cur) return STEPS[n - 1];
  for (int i = n - 1; i >= 0; i--)
    if ((unsigned long)STEPS[i] < cur) return STEPS[i];
  return cur;
}

static void drawSettingsRow(int r) {
  static const char *NAME[5] = {"Brightness", "Dimmed to", "Dim after", "Turn off after", "Clock when dimmed"};
  if (!beginCanvas(SCREEN_W, SET_ROW_H)) return;
  const int cy = SET_ROW_H / 2;
  text(F16, NAME[r], 12, cy, COL_TEXT, 0);
  char v[12];
  if (r < 2) {
    int pct = r ? dimLevel : brightness;
    cv.fillSmoothRoundRect(SL_X, cy - 4, SL_W, 8, 4, COL_TRACK, COL_BG);
    cv.fillSmoothRoundRect(SL_X, cy - 4, max(8, SL_W * pct / 100), 8, 4, COL_ACCENT, COL_BG);
    cv.fillSmoothCircle(SL_X + SL_W * pct / 100, cy, 9, COL_TEXT, COL_BG);
    snprintf(v, sizeof(v), "%d%%", pct);
    text(F13, v, SCREEN_W - 10, cy, COL_MUTED, 2);
  } else if (r < 4) {
    formatTime(r == 2 ? dimAfter : offAfter, v, sizeof(v));
    cv.fillSmoothCircle(166, cy, 14, COL_CARD, COL_BG);
    cv.fillSmoothCircle(296, cy, 14, COL_CARD, COL_BG);
    cv.fillRect(160, cy - 1, 12, 2, COL_TEXT);
    cv.fillRect(290, cy - 1, 12, 2, COL_TEXT);
    cv.fillRect(295, cy - 6, 2, 12, COL_TEXT);
    text(F16, v, 231, cy, COL_TEXT);
  } else {
    cv.fillSmoothRoundRect(266, cy - 11, 42, 22, 11, idleClock ? COL_ACCENT : COL_TRACK, COL_BG);
    cv.fillSmoothCircle(idleClock ? 297 : 277, cy, 8, COL_TEXT, idleClock ? COL_ACCENT : COL_TRACK);
  }
  cv.pushSprite(0, SET_TOP + r * SET_ROW_H);
}

static void drawSettings() {
  if (!beginCanvas(SCREEN_W, SET_TOP)) return;
  text(SYM18, SYM_LEFT, 14, 15, COL_MUTED);
  text(F16, "Settings", SCREEN_W / 2, 15, COL_TEXT);
  text(F13, "v" FW_VERSION, SCREEN_W - 10, 15, COL_TRACK, 2);
  cv.pushSprite(0, 0);
  for (int r = 0; r < 5; r++) drawSettingsRow(r);
  if (!beginCanvas(SCREEN_W, SCREEN_H - SET_TOP - 5 * SET_ROW_H)) return;
  cv.fillSmoothRoundRect(8, 4, 196, 34, 10, COL_CARD, COL_BG);
  text(F16, "Calibrate touch", 106, 21, COL_TEXT);
  cv.fillSmoothRoundRect(212, 4, 100, 34, 10, COL_ACCENT, COL_BG);
  text(F16, "Done", 262, 21, TFT_BLACK);
  cv.pushSprite(0, SET_TOP + 5 * SET_ROW_H);
}

static void openSettings() {
  clockShown = false;
  overlay = SETTINGS;
  setDrag = -1;
  drawSettings();
}

static void settingsDrag(int x) {
  int pct = constrain((x - SL_X) * 100 / SL_W, 5, 100);
  int &v = setDrag ? dimLevel : brightness;
  previewDim = setDrag == 1;
  if (abs(v - pct) < 2 && pct != 5 && pct != 100) return;  // ignore touch noise
  if (v == pct) return;
  v = pct;
  drawSettingsRow(setDrag);
}

// ---- touch calibration: 4 crosses, then a test before saving

static const int CAL_PT[4][2] = {{24, 24}, {296, 24}, {296, 216}, {24, 216}};
static int calStep = 0;  // 0..3 = crosses, 4 = testing
static float calRaw[4][2];
static int calBuf[64][2];
static int calN = 0;
static int calX = 0, calY = 0;  // last point while testing

static void drawCalibration(const char *msg = nullptr) {
  tft.fillScreen(COL_BG);
  if (!beginCanvas(220, 60)) return;
  if (calStep < 4) {
    text(F16, "Touch the center of the cross", 110, 16, COL_TEXT);
    text(F13, msg ? msg : "A pen or a fingernail is best", 110, 40, msg ? COL_RED : COL_MUTED);
  } else {
    text(F16, "Draw to test it", 110, 16, COL_TEXT);
    text(F13, "It goes back if you do not save", 110, 40, COL_MUTED);
  }
  cv.pushSprite(50, calStep < 4 ? 90 : 50);
  if (calStep < 4) {
    int x = CAL_PT[calStep][0], y = CAL_PT[calStep][1];
    tft.drawFastHLine(x - 14, y, 29, COL_ACCENT);
    tft.drawFastVLine(x, y - 14, 29, COL_ACCENT);
    tft.drawCircle(x, y, 8, COL_TEXT);
  } else {
    if (!beginCanvas(SCREEN_W, 40)) return;
    cv.fillSmoothRoundRect(40, 2, 110, 36, 10, COL_CARD, COL_BG);
    text(F16, "Again", 95, 20, COL_TEXT);
    cv.fillSmoothRoundRect(170, 2, 110, 36, 10, COL_ACCENT, COL_BG);
    text(F16, "Save", 225, 20, TFT_BLACK);
    cv.pushSprite(0, 120);
  }
}

static void openCalibration() {
  if (overlay != CALIBRATE) memcpy(calOld, cal, sizeof(cal));
  clockShown = false;
  overlay = CALIBRATE;
  calStep = calN = 0;
  drawCalibration();
}

// Least squares: finds k so that k0*rawX + k1*rawY + k2 is closest to the 4 targets.
static bool fitAxis(int axis, float *k) {
  double m[3][4] = {};
  for (int i = 0; i < 4; i++) {
    double v[4] = {calRaw[i][0] / 1000.0, calRaw[i][1] / 1000.0, 1, (double)CAL_PT[i][axis]};
    for (int r = 0; r < 3; r++)
      for (int c = 0; c < 4; c++) m[r][c] += v[r] * v[c];
  }
  for (int c = 0; c < 3; c++) {
    int best = c;
    for (int r = c + 1; r < 3; r++)
      if (fabs(m[r][c]) > fabs(m[best][c])) best = r;
    if (fabs(m[best][c]) < 1e-3) return false;
    for (int j = 0; j < 4; j++) std::swap(m[c][j], m[best][j]);
    for (int r = 0; r < 3; r++) {
      if (r == c) continue;
      double q = m[r][c] / m[c][c];
      for (int j = c; j < 4; j++) m[r][j] -= q * m[c][j];
    }
  }
  k[0] = m[0][3] / m[0][0] / 1000;
  k[1] = m[1][3] / m[1][1] / 1000;
  k[2] = m[2][3] / m[2][2];
  for (int i = 0; i < 4; i++)  // a cross touched in the wrong place shows up here
    if (fabs(k[0] * calRaw[i][0] + k[1] * calRaw[i][1] + k[2] - CAL_PT[i][axis]) > 10) return false;
  return true;
}

static void calTouch(int rx, int ry, int x, int y) {
  if (calStep < 4) {
    if (calN < 64) {
      calBuf[calN][0] = rx;
      calBuf[calN++][1] = ry;
    }
  } else {
    calX = x;
    calY = y;
    if (y < 112 || y > 168) tft.fillCircle(x, y, 2, COL_ACCENT);
  }
}

static void calRelease() {
  if (calStep == 4) {
    if (calY < 112 || calY > 168) return;
    if (calX > 160) {
      prefs.putBytes("cal", cal, sizeof(cal));
      openSettings();
    } else {
      openCalibration();
    }
    return;
  }
  int n = calN;
  calN = 0;
  if (n < 8) return;  // too short
  // the first and last readings are bad: the finger is landing or leaving
  long sx = 0, sy = 0;
  int from = n / 4, to = n - n / 4;
  for (int i = from; i < to; i++) {
    sx += calBuf[i][0];
    sy += calBuf[i][1];
  }
  calRaw[calStep][0] = (float)sx / (to - from);
  calRaw[calStep][1] = (float)sy / (to - from);
  if (++calStep < 4) {
    drawCalibration();
    return;
  }
  float k[6];
  if (fitAxis(0, k) && fitAxis(1, k + 3)) {
    memcpy(cal, k, sizeof(cal));
    drawCalibration();
  } else {
    calStep = 0;
    drawCalibration("That was not precise, try again");
  }
}

static void closeOverlay() {
  if (overlay == CALIBRATE) memcpy(cal, calOld, sizeof(cal));  // not saved
  overlay = NONE;
  previewDim = false;
  setDrag = -1;
  if (layoutReady && linked) drawPage();
  else drawWaiting();
}

static void settingsDown(int x, int y) {
  if (y < SET_TOP) {
    if (x < 110) closeOverlay();
    return;
  }
  int r = (y - SET_TOP) / SET_ROW_H;
  if (r < 2) {
    if (x > SL_X - 20) {
      setDrag = r;
      settingsDrag(x);
    }
    return;
  }
  if (r < 4) {
    if (x < 140) return;
    unsigned long &v = r == 2 ? dimAfter : offAfter;
    v = stepTime(v, x < 231 ? -1 : 1);
  } else if (r == 4) {
    idleClock = !idleClock;
  } else {
    if (x < 208) {
      ignoreTouch = true;
      openCalibration();
    }
    else closeOverlay();
    return;
  }
  drawSettingsRow(r);
  saveDisplay();
  reportDisplay();
}

static void settingsUp() {
  if (setDrag < 0) return;
  setDrag = -1;
  previewDim = false;
  saveDisplay();
  reportDisplay();
}

#ifdef TEST_TOUCH
static int fakeX = -1, fakeY = -1;
#endif

// ---------- protocol ----------

static uint16_t parseColor(const char *hex, bool *darkText = nullptr) {
  long v = strtol(hex, nullptr, 16);
  uint8_t r = (v >> 16) & 0xFF, g = (v >> 8) & 0xFF, b = v & 0xFF;
  if (darkText) *darkText = (0.299f * r + 0.587f * g + 0.114f * b) > 160.0f;
  return tft.color565(r, g, b);
}

// Splits 'line' into up to maxFields fields; the last one takes the rest of the line.
static int splitFields(char *line, char **fields, int maxFields) {
  int n = 0;
  fields[n++] = line;
  for (char *p = line; *p && n < maxFields; p++)
    if (*p == '|') {
      *p = 0;
      fields[n++] = p + 1;
    }
  return n;
}

static void sendHello() { Serial.print("H|streamdeck|5|" BOARD_NAME "|" FW_VERSION "\n"); }

static struct {
  uint8_t *data;
  size_t need, got;
  int w, h;
  bool ram;
  uint16_t sum, expected;
  char hash[9];
} rx;

static void startIcon(char **f, int n) {
  if (n < 7) return;
  int w = atoi(f[2]), h = atoi(f[3]), len = atoi(f[4]);
  if (strlen(f[1]) != 8 || w <= 0 || h <= 0 || w > MAX_ICON || h > MAX_ICON || len != w * h * 2) return;
  roomForRamIcon(len);
  rx.data = (uint8_t *)malloc(len);  // no memory: the bytes are read and thrown away
  rx.need = len;
  rx.got = 0;
  rx.w = w;
  rx.h = h;
  rx.ram = f[5][0] == '1';
  rx.expected = atoi(f[6]);
  rx.sum = 0;
  strcpy(rx.hash, f[1]);
}

static void dropIcon() {
  free(rx.data);
  rx.data = nullptr;
  rx.need = 0;
}

static void redrawIconUsers(const char *hash) {
  if (covered()) return;
  switch (pageKind()) {
    case 'm':
      for (int c = 0; c < channelCount; c++)
        if (strcmp(channels[c].icon, hash) == 0) drawChannel(c);
      break;
    case 'p':
      if (strcmp(player.icon, hash) == 0) drawPlayerInfo();
      break;
    case 'b':
      for (int i = 0; i < PER_PAGE; i++)
        if (buttons[currentPage][i].used && strcmp(buttons[currentPage][i].icon, hash) == 0) drawButton(i);
  }
}

static void finishIcon() {
  bool ok = rx.data && rx.sum == rx.expected;
  if (ok && !rx.ram) {
    if (LittleFS.usedBytes() > LittleFS.totalBytes() * 8 / 10) cleanupIcons();
    char path[20];
    iconPath(rx.hash, path, sizeof(path));
    File out = LittleFS.open(path, "w");
    if (out) {
      uint8_t hdr[2] = {(uint8_t)rx.w, (uint8_t)rx.h};
      bool wrote = out.write(hdr, 2) == 2 && out.write(rx.data, rx.need) == rx.need;
      out.close();
      if (!wrote) LittleFS.remove(path);
    }
  }
  if (ok) {
    if (RamIcon *slot = roomForRamIcon(0)) {  // its memory is already taken
      storeRamIcon(slot, rx.hash, rx.w, rx.h, (uint16_t *)rx.data);
      rx.data = nullptr;
    }
  }
  dropIcon();
  if (!ok) {
    waitingSince = millis() - 2000;  // damaged on the way: ask for it again
    return;
  }
  if (strcmp(waitingIcon, rx.hash) == 0) waitingIcon[0] = 0;
  if (layoutReady) redrawIconUsers(rx.hash);
}

static void drawUpdating(int pct) {
  if (!beginCanvas(SCREEN_W, 80)) return;
  text(F20, pct < 0 ? "Update failed" : "Updating...", SCREEN_W / 2, 20, COL_TEXT);
  cv.fillSmoothRoundRect(60, 50, 200, 8, 4, COL_TRACK, COL_BG);
  if (pct > 3) cv.fillSmoothRoundRect(60, 50, 2 * pct, 8, 4, COL_ACCENT, COL_BG);
  cv.pushSprite(0, 80);
}

// Writes a new firmware to the other app partition; the running one stays if anything fails.
static void updateFirmware(size_t size, const char *md5) {
  overlay = NONE;
  clockShown = false;
  blLevel = 2;
  ledcWrite(BL_CHANNEL, brightness * 255 / 100);
  tft.fillScreen(COL_BG);
  drawUpdating(0);
  static uint8_t block[4096];
  bool ok = Update.begin(size) && Update.setMD5(md5);
  size_t done = 0;
  if (ok) Serial.print("U|0\n");
  while (ok && done < size) {
    size_t want = min(sizeof(block), size - done), got = 0;
    unsigned long t = millis();
    while (got < want && millis() - t < 3000) {
      int n = Serial.read(block + got, want - got);
      if (n > 0) {
        got += n;
        t = millis();
      } else {
        delay(1);
      }
    }
    ok = got == want && Update.write(block, want) == want;
    done += want;
    if (ok) Serial.printf("U|%u\n", (unsigned)done);
    drawUpdating(done * 100 / size);
  }
  if (ok && Update.end()) {
    Serial.print("U|ok\n");
    Serial.flush();
    delay(200);
    ESP.restart();
  }
  Update.abort();
  Serial.print("U|error\n");
  drawUpdating(-1);
  delay(1500);
  if (layoutReady) drawPage();
  else drawWaiting();
  lastRx = millis();
}

static bool titlePressed = false;
static int failedIdx = -1;
static unsigned long failedAt = 0;
static int dragCh = -1;          // mixer slider being dragged
static unsigned long dragEnd = 0;
static int pressedIdx = -1;
static bool holdSent = false;

static bool validSlot(int p, int i) { return p >= 0 && p < MAX_PAGES && i >= 0 && i < PER_PAGE; }

static bool onScreen(int p, char kind) { return layoutReady && !covered() && p == currentPage && pageKind() == kind; }

static void redrawButton(int i) { drawButton(i, i == pressedIdx ? (holdSent ? HELD : DOWN) : i == failedIdx ? FAILED : UP); }

static void handleLine(char *line) {
  static const struct { char cmd; int fields; } FIELDS[] = {{'B', 7}, {'P', 4}, {'X', 6}, {'A', 7}, {'W', 6}, {'I', 7}, {'L', 6}};
  int maxF = 5;
  for (auto &e : FIELDS)
    if (e.cmd == line[0]) maxF = e.fields;
  char *f[7];
  int n = splitFields(line, f, maxF);
  int a = n > 1 ? atoi(f[1]) : 0, b = n > 2 ? atoi(f[2]) : 0;

  switch (f[0][0]) {
    case 'R':
      memset(buttons, 0, sizeof(buttons));
      for (auto &page : buttons)
        for (auto &bt : page) bt.meter = -1;
      memset(pages, 0, sizeof(pages));
      pageCount = constrain(a, 1, MAX_PAGES);
      layoutReady = false;
      pressedIdx = failedIdx = dragCh = -1;
      titlePressed = false;
      failedCount = 0;
      break;

    case 'P':
      if (n >= 4 && a >= 0 && a < MAX_PAGES) {
        pages[a].kind = f[2][0];
        strlcpy(pages[a].name, f[3], sizeof(pages[a].name));
      }
      break;

    case 'B':
      if (n >= 7 && validSlot(a, b)) {
        Button &bt = buttons[a][b];
        bt.used = true;
        bt.color = parseColor(f[3], &bt.darkText);
        strlcpy(bt.icon, f[4], sizeof(bt.icon));
        bt.flags = atoi(f[5]);
        strlcpy(bt.label, f[6], sizeof(bt.label));
        iconsDirty = true;
        if (onScreen(a, 'b')) redrawButton(b);
      }
      break;

    case 'C':
      if (n >= 3 && validSlot(a, b)) {
        buttons[a][b].used = false;
        buttons[a][b].meter = -1;
        if (onScreen(a, 'b')) drawButton(b);
      }
      break;

    case 'E': {
      bool first = !layoutReady;
      layoutReady = true;
      if (currentPage >= pageCount) currentPage = 0;
      if (first) showPage(currentPage);
      cleanupIcons();
      iconsDirty = true;
      break;
    }

    case 'I':
      startIcon(f, n);
      break;

    case 'G':
      if (n >= 2 && a >= 0 && a < pageCount && a != currentPage) showPage(a);
      break;

    case 'F':
      if (n >= 3 && onScreen(a, 'b') && b >= 0 && b < PER_PAGE) {
        failedIdx = b;
        failedAt = millis();
        drawButton(b, FAILED);
      }
      break;

    case 'M':
      if (n >= 4 && validSlot(a, b)) {
        int v = atoi(f[3]);
        v = v < 0 ? -1 : min(v, 100);
        if (buttons[a][b].meter != v) {
          buttons[a][b].meter = v;
          if (onScreen(a, 'b')) redrawButton(b);
        }
      }
      break;

    case 'L':
      if (n >= 5) {
        if (displayChanged) {  // changed here while the PC was away: this one wins
          reportDisplay();
          break;
        }
        brightness = constrain(a, 5, 100);
        dimAfter = max(0, b);
        offAfter = max(0, atoi(f[3]));
        idleClock = f[4][0] == '1';
        if (n >= 6) dimLevel = constrain(atoi(f[5]), 5, 100);
        saveDisplay();
        if (overlay == SETTINGS) drawSettings();
      }
      break;

    case 'T':
      if (n >= 3) {
        strlcpy(clockText, f[1], sizeof(clockText));
        strlcpy(dateText, f[2], sizeof(dateText));
        if (clockShown) drawIdleClock();
        else if (layoutReady && !covered()) drawHeader();
      }
      break;

    case 'Y': {
      int c = constrain(a, 0, MAX_CH);
      if (c != channelCount) {
        channelCount = c;
        dragCh = -1;
        if (onScreen(currentPage, 'm')) drawMixer();
      }
      break;
    }

    case 'X':
      if (n >= 6 && a >= 0 && a < MAX_CH) {
        Channel &ch = channels[a];
        strlcpy(ch.icon, f[4], sizeof(ch.icon));
        strlcpy(ch.name, f[5], sizeof(ch.name));
        ch.muted = f[3][0] == '1';
        // while the finger is on the slider, the finger wins
        if (dragCh != a && (millis() - dragEnd > 700)) ch.pct = constrain(b, 0, 100);
        iconsDirty = true;
        if (a < channelCount && onScreen(currentPage, 'm')) drawChannel(a);
      }
      break;

    case 'A':
      if (n >= 7) {
        bool info = strcmp(player.icon, f[4]) || strncmp(player.artist, f[5], sizeof(player.artist) - 1) ||
                    strncmp(player.title, f[6], sizeof(player.title) - 1);
        bool ctrl = player.playing != (a != 0);
        player.playing = a != 0;
        player.pos = b;
        player.len = atoi(f[3]);
        player.at = millis();
        strlcpy(player.icon, f[4], sizeof(player.icon));
        strlcpy(player.artist, f[5], sizeof(player.artist));
        strlcpy(player.title, f[6], sizeof(player.title));
        iconsDirty = true;
        if (onScreen(currentPage, 'p')) {
          if (info) drawPlayerInfo();
          if (ctrl) drawPlayerControls();
          drawPlayerBar();
        }
      }
      break;

    case 'W':
      if (n >= 6 && a >= 0 && a < 4) {
        Card &c = cards[a];
        c.color = parseColor(f[2]);
        c.pct = constrain(atoi(f[3]), 0, 100);
        strlcpy(c.name, f[4], sizeof(c.name));
        strlcpy(c.value, f[5], sizeof(c.value));
        if (c.n == GRAPH_N) memmove(c.hist, c.hist + 1, --c.n);
        c.hist[c.n++] = c.pct;
        if (onScreen(currentPage, 's')) drawCard(a);
      }
      break;

    case '?':
      sendHello();
      break;

    case 'J':
      if (n >= 2 && f[1][0] == 'r') {
        prefs.remove("cal");
        loadCalibration();
        if (overlay == CALIBRATE) openSettings();
        break;
      }
      if (n >= 2) {
        lastActivity = millis();
        if (f[1][0] == 'c') openCalibration();
        else openSettings();
      }
      break;

#ifdef TEST_TOUCH
    case '_':  // fake raw touch, for automatic tests: _|x|y, negative = released
      fakeX = a;
      fakeY = b;
      break;
#endif

    case 'U':
      if (n >= 3 && strlen(f[2]) == 32) updateFirmware(a, f[2]);
      break;

    case 'Z': {
      static uint16_t rows[SCREEN_W * 8];
      if (n < 2 || a < 0 || a > SCREEN_H - 8) break;
      tft.readRect(0, a, SCREEN_W, 8, rows);
      uint16_t sum = 0;
      for (size_t k = 0; k < sizeof(rows); k++) sum += ((uint8_t *)rows)[k];
      Serial.printf("Z|%d|%u\n", a, sum);
      for (size_t k = 0; k < sizeof(rows); k += 128) {  // the USB chip loses bytes in long bursts
        Serial.flush();
        delay(1);
        Serial.write((uint8_t *)rows + k, 128);
      }
      break;
    }

    default:  // 'K': any received byte already counts as a sign of life
      break;
  }
}

static char lineBuf[256];
static size_t lineLen = 0;

static void feedByte(uint8_t c) {
  if (rx.need) {  // receiving icon pixels
    if (rx.data) rx.data[rx.got] = c;
    rx.sum += c;
    if (++rx.got == rx.need) finishIcon();
    return;
  }
  if (c == '\r') return;
  if (c == '\n') {
    lineBuf[lineLen] = 0;
    if (lineLen) handleLine(lineBuf);
    lineLen = 0;
  } else if (lineLen < sizeof(lineBuf) - 1) {
    lineBuf[lineLen++] = c;
  }
}

static void pollSerial() {
  static uint8_t buf[512];
  int budget = 16384;  // leave time for the touch screen
  int avail;
  while (budget > 0 && (avail = Serial.available()) > 0) {
    int n = Serial.read(buf, min(avail, (int)sizeof(buf)));
    if (n <= 0) break;
    lastRx = millis();
    if (!linked) {
      linked = true;
      if (layoutReady && !covered()) drawHeader();
    }
    for (int i = 0; i < n; i++) feedByte(buf[i]);
    budget -= n;
  }
  unsigned long quiet = millis() - lastRx;
  if (rx.need && quiet > 400) {  // bytes got lost: forget this icon and ask again
    dropIcon();
    waitingSince = millis() - 2000;
  }
  if (linked && quiet > LINK_TIMEOUT_MS) {  // the PC is gone
    linked = false;
    layoutReady = clockShown = false;
    pressedIdx = failedIdx = dragCh = -1;
    waitingIcon[0] = 0;
    lineLen = 0;
    if (overlay == NONE) drawWaiting();
  }
}

// ---------- touch ----------

static bool readRaw(int &rx, int &ry) {
#ifdef TEST_TOUCH
  if (fakeX >= 0) {
    rx = fakeX;
    ry = fakeY;
    return true;
  }
#endif
  if (!ts.touched()) return false;
  TS_Point p = ts.getPoint();
  rx = p.x;
  ry = p.y;
  return true;
}

static void changePage(int delta) {
  if (pageCount > 1) showPage((currentPage + delta + pageCount) % pageCount);
}

static int playerKey = -1;       // player control being pressed
static unsigned long pressAt = 0, repeatAt = 0;

static void dragSlider(int y, bool force = false) {
  static unsigned long lastSend = 0;
  static int lastSent = -1;
  int pct = constrain((CH_TRACK_TOP + CH_TRACK_H - (y - HEADER_H)) * 100 / CH_TRACK_H, 0, 100);
  Channel &ch = channels[dragCh];
  if (abs(pct - ch.pct) >= 2 || pct == 0 || pct == 100) {  // ignore touch noise
    if (pct != ch.pct) {
      ch.pct = pct;
      drawChannel(dragCh);
    }
  }
  if ((millis() - lastSend > 50 || force) && (ch.pct != lastSent || force)) {
    lastSend = millis();
    lastSent = ch.pct;
    Serial.printf("V|%d|%d\n", dragCh, ch.pct);
  }
}

static void sendPlayer(const char *what) { Serial.printf("A|%s\n", what); }

static void touchDown(int x, int y) {
  if (overlay == SETTINGS) {
    settingsDown(x, y);
    return;
  }
  pressAt = millis();
  repeatAt = pressAt + 400;
  if (y < HEADER_H) {
    if (x < 90) changePage(-1);
    else if (x > SCREEN_W - 90) changePage(+1);
    else titlePressed = true;  // tap: first page; hold: settings
    return;
  }
  switch (pageKind()) {
    case 'm':
      if (channelCount) {
        int c = min(x / channelW(), channelCount - 1);
        if (y < HEADER_H + CH_TRACK_TOP - 6) {
          Serial.printf("X|%d\n", c);
        } else {
          dragCh = c;
          dragSlider(y, true);
        }
      }
      break;
    case 'p':
      if (y >= PL_CTRL_Y - 4) {
        static const char *CMD[5] = {"vol_down", "prev", "play", "next", "vol_up"};
        playerKey = min(x / 64, 4);
        drawPlayerControls(playerKey);
        sendPlayer(CMD[playerKey]);
      } else if (y > PL_BAR_Y - 16 && player.len > 0 && x > 46 && x < 274) {
        Serial.printf("A|seek:%d\n", constrain((x - 56) * 100 / 208, 0, 100));
      }
      break;
    case 'b': {
      int idx = (y - HEADER_H) / BTN_H * COLS + x / BTN_W;
      if (idx < PER_PAGE && buttons[currentPage][idx].used) {
        pressedIdx = idx;
        holdSent = false;
        drawButton(idx, DOWN);
        // with a hold action, the tap only counts when the finger leaves
        if (!(buttons[currentPage][idx].flags & FLAG_HOLD)) Serial.printf("D|%d|%d\n", currentPage, idx);
      }
    }
  }
}

static void touchMove(int x, int y) {
  unsigned long now = millis();
  if (setDrag >= 0) {
    settingsDrag(x);
  } else if (titlePressed) {
    if (now - pressAt > 600) {
      titlePressed = false;
      ignoreTouch = true;
      openSettings();
    }
  } else if (dragCh >= 0) {
    dragSlider(y);
  } else if (playerKey == 0 || playerKey == 4) {
    if (now > repeatAt) {
      repeatAt = now + 120;
      sendPlayer(playerKey ? "vol_up" : "vol_down");
    }
  } else if (pressedIdx >= 0) {
    uint8_t flags = buttons[currentPage][pressedIdx].flags;
    if ((flags & FLAG_HOLD) && !holdSent && now - pressAt > HOLD_MS) {
      holdSent = true;
      drawButton(pressedIdx, HELD);
      Serial.printf("O|%d|%d\n", currentPage, pressedIdx);
    } else if (!(flags & FLAG_HOLD) && (flags & FLAG_REPEAT) && now > repeatAt) {
      repeatAt = now + 120;
      Serial.printf("D|%d|%d\n", currentPage, pressedIdx);
    }
  }
}

static void touchUp() {
  settingsUp();
  if (titlePressed) {
    titlePressed = false;
    if (currentPage != 0) showPage(0);
  }
  if (dragCh >= 0) {
    Serial.printf("V|%d|%d\n", dragCh, channels[dragCh].pct);
    dragEnd = millis();
    dragCh = -1;
  }
  if (playerKey >= 0) {
    playerKey = -1;
    if (onScreen(currentPage, 'p')) drawPlayerControls();
  }
  if (pressedIdx >= 0) {
    int idx = pressedIdx;
    pressedIdx = -1;
    if (idx != failedIdx && onScreen(currentPage, 'b')) drawButton(idx);
    if ((buttons[currentPage][idx].flags & FLAG_HOLD) && !holdSent) Serial.printf("D|%d|%d\n", currentPage, idx);
  }
}

static void pollTouch() {
  static bool down = false;
  static unsigned long lastSeen = 0, downAt = 0;
  int rx, ry;
  unsigned long now = millis();
  if (readRaw(rx, ry)) {
    int x = constrain((int)(cal[0] * rx + cal[1] * ry + cal[2]), 0, SCREEN_W - 1);
    int y = constrain((int)(cal[3] * rx + cal[4] * ry + cal[5]), 0, SCREEN_H - 1);
    lastSeen = now;
    bool asleep = blLevel < 2;
    lastActivity = now;
    bool waiting = !layoutReady || !linked;
    if (!down) {
      down = true;
      downAt = now;
      ignoreTouch = asleep || (waiting && overlay == NONE);  // the touch that wakes the screen presses nothing
      updateBacklight();
      if (!ignoreTouch && overlay != CALIBRATE) touchDown(x, y);
      if (overlay == CALIBRATE && calStep < 4) calN = 0;
    } else if (waiting && overlay == NONE && now - downAt > 1000) {
      ignoreTouch = true;
      openSettings();
    } else if (!ignoreTouch) {
      if (overlay == CALIBRATE) calTouch(rx, ry, x, y);
      else touchMove(x, y);
    }
  } else if (down && now - lastSeen > 40) {  // resistive screens flicker: wait a moment
    down = false;
    if (ignoreTouch) return;
    if (overlay == CALIBRATE) calRelease();
    else touchUp();
  }
}

// ---------- setup / loop ----------

void setup() {
  Serial.setRxBufferSize(32768);  // the biggest icon fits
  Serial.begin(BAUD);

  prefs.begin("deck");
  loadDisplay();
  loadCalibration();

  ledcSetup(BL_CHANNEL, 5000, 8);
  ledcWrite(BL_CHANNEL, 0);
  tft.init();
  tft.setRotation(1);  // landscape, USB on the right
  tft.setSwapBytes(true);
  tft.fillScreen(COL_BG);
  ledcAttachPin(TFT_BL, BL_CHANNEL);
  lastActivity = millis();

  LittleFS.begin(true);  // formats it the first time

  touchSpi.begin(XPT2046_CLK, XPT2046_MISO, XPT2046_MOSI, XPT2046_CS);
  ts.begin(touchSpi);
  ts.setRotation(1);

  drawWaiting();
  sendHello();
}

void loop() {
  pollSerial();
  pollTouch();
  pollIcons();
  preloadIcon();
  updateBacklight();
  if (failedIdx >= 0 && millis() - failedAt > 350) {
    int i = failedIdx;
    failedIdx = -1;
    if (onScreen(currentPage, 'b')) redrawButton(i);
  }
  static unsigned long lastBar = 0;
  if (player.playing && millis() - lastBar > 1000 && onScreen(currentPage, 'p')) {
    lastBar = millis();
    drawPlayerBar();
  }
  delay(2);
}
