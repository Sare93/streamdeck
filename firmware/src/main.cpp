// Stream Deck CYD - firmware
//
// The board draws the buttons and tells the PC when one is touched. All the
// configuration (labels, colors, icons, actions) lives in the PC app, which
// sends the layout over one of two links:
//
//   - USB serial (460800 baud)
//   - Bluetooth Low Energy, Nordic UART Service (so it can run on a battery)
//
// Both links speak the same protocol. Icons are cached in flash (LittleFS):
// the PC only sends an icon the board does not have yet.
//
// Protocol (text lines, fields separated by '|'):
//
//   PC -> board
//     R                              clear the layout
//     P|<page>|<name>                page name
//     B|<page>|<i>|RRGGBB|<icon>|txt button (i = 0..11; icon = 8-hex hash or empty;
//                                    '^' = line break; empty text + icon = big icon)
//     E                              end of layout: draw and request missing icons
//     I|<hash>|<w>|<h>|<n>           followed by n bytes of RGB565: one icon
//     G|<page>                       go to a page
//     F|<page>|<i>                   flash the button red (the action failed)
//     L|<bright>|<dim_s>|<off_s>     backlight: brightness 5..100 %, dim and off
//                                    after so many idle seconds (0 = never)
//     M|<page>|<i>|<pct>             meter bar at the bottom of a button (-1 = none)
//     K                              keep-alive (the PC sends one every ~2 s)
//     ?                              ask for identification
//
//   board -> PC
//     H|streamdeck|4                 identification (on boot and in reply to '?')
//     D|<page>|<i>                   button touched
//     N|<hash>                       request an icon that is not in flash
//     S|<page>                       the page shown changed (arrows, layout, G)

#include <Arduino.h>
#include <FS.h>
#include <LittleFS.h>
#include <NimBLEDevice.h>
#include <SPI.h>
#include <TFT_eSPI.h>
#include <XPT2046_Touchscreen.h>
#include <freertos/stream_buffer.h>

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

#ifndef BLE_NAME
#define BLE_NAME "StreamDeck CYD"
#endif

// Nordic UART Service
#define NUS_SERVICE "6E400001-B5A3-F393-E0A9-E50E24DCCA9E"
#define NUS_RX "6E400002-B5A3-F393-E0A9-E50E24DCCA9E"  // PC writes here
#define NUS_TX "6E400003-B5A3-F393-E0A9-E50E24DCCA9E"  // board notifies here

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
static const int BTN_MARGIN = 4;
static const int BTN_RADIUS = 10;
static const int MAX_ICON_BYTES = 64 * 64 * 2;
static const unsigned long LINK_TIMEOUT_MS = 6000;
static const int BL_CHANNEL = 0;

// Theme colors (RGB565)
static const uint16_t COL_BG = 0x0861;      // #0B0D10
static const uint16_t COL_HEADER = 0x18C3;  // #16191F
static const uint16_t COL_MUTED = 0x6B6D;   // grey
static const uint16_t COL_BLE = 0x3D7F;     // blue status dot

struct Button {
  bool used;
  uint16_t color;
  bool darkText;
  int8_t meter;  // 0..100, -1 = no meter bar
  char icon[9];
  char label[32];
};

static Button buttons[MAX_PAGES][PER_PAGE];
static char pageNames[MAX_PAGES][24];
static int pageCount = 0;
static int currentPage = 0;
static bool layoutReady = false;

TFT_eSPI tft;
SPIClass touchSpi(VSPI);
XPT2046_Touchscreen ts(XPT2046_CS, XPT2046_IRQ);

// ---------- links (USB serial and BLE) ----------

enum LinkId { LINK_NONE = -1, LINK_USB = 0, LINK_BLE = 1 };

// Byte-by-byte protocol parser: text lines, or raw bytes while receiving an icon.
struct Link {
  char line[192];
  size_t len;
  uint8_t *bin;  // icon being received ([w][h] + pixels)
  size_t binNeed, binGot;
  char binHash[9];
  unsigned long lastRx;
};

static Link links[2];
static LinkId activeLink = LINK_NONE;  // where touches are reported
static int shownLink = -2;             // link shown by the status dot

static NimBLEServer *bleServer = nullptr;
static NimBLECharacteristic *bleTx = nullptr;
static StreamBufferHandle_t bleRx = nullptr;
static volatile bool bleConnected = false;

static void linkSend(LinkId id, const char *msg) {
  if (id == LINK_USB) {
    Serial.print(msg);
  } else if (id == LINK_BLE && bleConnected && bleTx) {
    size_t n = strlen(msg);
    for (size_t off = 0; off < n; off += 20) {  // 20 bytes always fits, whatever the MTU
      size_t chunk = min((size_t)20, n - off);
      bleTx->setValue((const uint8_t *)msg + off, chunk);
      bleTx->notify();
    }
  }
}

class ServerCallbacks : public NimBLEServerCallbacks {
  void onConnect(NimBLEServer *s) override { bleConnected = true; }
  void onDisconnect(NimBLEServer *s) override {
    bleConnected = false;
    NimBLEDevice::startAdvertising();
  }
};

class RxCallbacks : public NimBLECharacteristicCallbacks {
  void onWrite(NimBLECharacteristic *c) override {
    NimBLEAttValue v = c->getValue();
    // Blocks a little if the main loop is behind: the PC writes with response,
    // so this just slows the sender down instead of dropping data.
    xStreamBufferSend(bleRx, v.data(), v.length(), pdMS_TO_TICKS(500));
  }
};

static void setupBle() {
  bleRx = xStreamBufferCreate(16384, 1);
  NimBLEDevice::init(BLE_NAME);
  NimBLEDevice::setMTU(247);
  NimBLEDevice::setPower(ESP_PWR_LVL_P9);
  bleServer = NimBLEDevice::createServer();
  bleServer->setCallbacks(new ServerCallbacks());
  NimBLEService *svc = bleServer->createService(NUS_SERVICE);
  bleTx = svc->createCharacteristic(NUS_TX, NIMBLE_PROPERTY::NOTIFY);
  NimBLECharacteristic *rx = svc->createCharacteristic(NUS_RX, NIMBLE_PROPERTY::WRITE | NIMBLE_PROPERTY::WRITE_NR);
  rx->setCallbacks(new RxCallbacks());
  svc->start();
  NimBLEAdvertising *adv = NimBLEDevice::getAdvertising();
  adv->addServiceUUID(NUS_SERVICE);
  adv->setScanResponse(true);
  adv->start();
}

// ---------- backlight ----------

static int brightness = 100;      // %
static unsigned long dimAfter = 60;   // s, 0 = never
static unsigned long offAfter = 300;  // s, 0 = never
static unsigned long lastTouchActivity = 0;
static int blLevel = -1;  // 0 = off, 1 = dim, 2 = on

static void setBacklight(int level) {
  if (level == blLevel) return;
  blLevel = level;
  int duty = 0;
  if (level == 2) duty = brightness * 255 / 100;
  else if (level == 1) duty = max(8, brightness * 255 / 100 / 5);
  ledcWrite(BL_CHANNEL, duty);
}

static void updateBacklight() {
  unsigned long idle = (millis() - lastTouchActivity) / 1000;
  if (offAfter && idle >= offAfter) setBacklight(0);
  else if (dimAfter && idle >= dimAfter) setBacklight(1);
  else setBacklight(2);
}

// ---------- icons in flash ----------

static void iconPath(const char *hash, char *out, size_t n) { snprintf(out, n, "/%s.ic", hash); }

static bool iconExists(const char *hash) {
  if (!hash[0]) return false;
  char path[20];
  iconPath(hash, path, sizeof(path));
  return LittleFS.exists(path);
}

// Draws the icon centered at (cx, cy). File: [w][h] + w*h RGB565 pixels.
static bool drawIcon(const char *hash, int cx, int cy) {
  char path[20];
  iconPath(hash, path, sizeof(path));
  File f = LittleFS.open(path, "r");
  if (!f) return false;
  uint8_t hdr[2];
  if (f.read(hdr, 2) != 2) {
    f.close();
    return false;
  }
  int w = hdr[0], h = hdr[1];
  size_t n = (size_t)w * h * 2;
  uint16_t *buf = (uint16_t *)malloc(n);
  bool ok = buf && f.read((uint8_t *)buf, n) == n;
  f.close();
  if (ok) tft.pushImage(cx - w / 2, cy - h / 2, w, h, buf);
  free(buf);
  return ok;
}

// Deletes icons from flash that no button uses anymore.
static void cleanupIcons() {
  File root = LittleFS.open("/");
  if (!root) return;
  char doomed[16][20];
  int nd = 0;
  File f = root.openNextFile();
  while (f && nd < 16) {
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

static void requestIcon(LinkId id, const char *hash) {
  if (!hash[0] || iconExists(hash)) return;
  char msg[16];
  snprintf(msg, sizeof(msg), "N|%s\n", hash);
  linkSend(id, msg);
}

static void requestMissingIcons(LinkId id) {
  for (int p = 0; p < pageCount; p++)
    for (int i = 0; i < PER_PAGE; i++) {
      const Button &b = buttons[p][i];
      if (!b.used || !b.icon[0]) continue;
      bool dup = false;  // do not ask for the same icon twice
      for (int q = 0; q <= p && !dup; q++)
        for (int j = 0; j < PER_PAGE && !dup; j++) {
          if (q == p && j >= i) break;
          if (buttons[q][j].used && strcmp(buttons[q][j].icon, b.icon) == 0) dup = true;
        }
      if (!dup) requestIcon(id, b.icon);
    }
}

// ---------- drawing ----------

static uint16_t darken(uint16_t c, int pct) {
  int r = (c >> 11) & 31, g = (c >> 5) & 63, b = c & 31;
  r = r * (100 - pct) / 100;
  g = g * (100 - pct) / 100;
  b = b * (100 - pct) / 100;
  return (r << 11) | (g << 5) | b;
}

static void drawStatusDot() {
  uint16_t c = TFT_RED;
  if (activeLink == LINK_USB) c = TFT_GREEN;
  else if (activeLink == LINK_BLE) c = COL_BLE;
  tft.fillCircle(SCREEN_W - 30, 15, 3, c);
  shownLink = activeLink;
}

static void drawHeader() {
  tft.fillRect(0, 0, SCREEN_W, HEADER_H, COL_HEADER);
  tft.setTextDatum(MC_DATUM);
  tft.setTextColor(TFT_WHITE);
  tft.setFreeFont(&FreeSansBold9pt7b);
  const char *name = (pageCount > 0) ? pageNames[currentPage] : "";
  tft.drawString(name, SCREEN_W / 2, pageCount > 1 ? 12 : 15);
  if (pageCount > 1) {
    // arrows to change page
    tft.fillTriangle(16, 9, 16, 21, 8, 15, COL_MUTED);
    tft.fillTriangle(SCREEN_W - 16, 9, SCREEN_W - 16, 21, SCREEN_W - 8, 15, COL_MUTED);
    // dots showing the current page
    int x0 = SCREEN_W / 2 - (pageCount - 1) * 4;
    for (int p = 0; p < pageCount; p++) {
      if (p == currentPage) tft.fillCircle(x0 + p * 8, 26, 2, TFT_WHITE);
      else tft.fillCircle(x0 + p * 8, 26, 1, COL_MUTED);
    }
  }
  drawStatusDot();
}

static int splitLines(const char *label, char lines[3][32]) {
  int n = 0;
  const char *p = label;
  while (*p && n < 3) {
    const char *e = strchr(p, '^');
    size_t len = e ? (size_t)(e - p) : strlen(p);
    if (len > 31) len = 31;
    memcpy(lines[n], p, len);
    lines[n][len] = 0;
    n++;
    if (!e) break;
    p = e + 1;
  }
  return n;
}

// Breaks a single line at the space closest to the middle if it does not fit.
static int wrapLine(char lines[3][32], int n, int maxW) {
  if (n != 1 || tft.textWidth(lines[0]) <= maxW) return n;
  int len = strlen(lines[0]);
  int best = -1;
  for (int i = 0; i < len; i++)
    if (lines[0][i] == ' ' && (best < 0 || abs(i - len / 2) < abs(best - len / 2))) best = i;
  if (best <= 0) return n;
  strcpy(lines[1], lines[0] + best + 1);
  lines[0][best] = 0;
  return 2;
}

// Centered text. Tries the nice font (FreeSansBold 9pt, up to 2 lines);
// if it does not fit, falls back to the smaller font (up to 3 lines).
static void drawLabel(const char *label, int cx, int cy, int maxW) {
  char lines[3][32];
  int n = splitLines(label, lines);
  if (n == 0) return;

  char tryLines[3][32];
  memcpy(tryLines, lines, sizeof(lines));
  tft.setFreeFont(&FreeSansBold9pt7b);
  int tn = wrapLine(tryLines, n, maxW);
  bool fits = tn <= 2;
  for (int i = 0; i < tn && fits; i++) fits = tft.textWidth(tryLines[i]) <= maxW;

  int lineH = 20;
  if (fits) {
    memcpy(lines, tryLines, sizeof(lines));
    n = tn;
  } else {
    tft.setTextFont(2);
    n = wrapLine(lines, n, maxW);
    lineH = 16;
  }
  int y0 = cy - (n - 1) * lineH / 2;
  for (int i = 0; i < n; i++) tft.drawString(lines[i], cx, y0 + i * lineH);
}

// A single line in the small font, cut if needed (text under an icon).
static void drawCaption(const char *label, int cx, int cy, int maxW) {
  char line[32];
  size_t j = 0;
  for (size_t i = 0; label[i] && j < sizeof(line) - 1; i++) line[j++] = (label[i] == '^') ? ' ' : label[i];
  line[j] = 0;
  tft.setTextFont(2);
  while (j > 1 && tft.textWidth(line) > maxW) line[--j] = 0;
  tft.drawString(line, cx, cy);
}

static void buttonRect(int idx, int &x, int &y, int &w, int &h) {
  int col = idx % COLS;
  int row = idx / COLS;
  x = col * BTN_W + BTN_MARGIN;
  y = HEADER_H + row * BTN_H + BTN_MARGIN;
  w = BTN_W - 2 * BTN_MARGIN;
  h = BTN_H - 2 * BTN_MARGIN;
}

static void drawButton(int idx, bool pressed = false, bool error = false) {
  int x, y, w, h;
  buttonRect(idx, x, y, w, h);
  tft.fillRect(x - BTN_MARGIN, y - BTN_MARGIN, BTN_W, BTN_H, COL_BG);
  const Button &b = buttons[currentPage][idx];
  if (!b.used) return;

  uint16_t fill = error ? TFT_RED : b.color;
  int in = pressed ? 3 : 0;  // the button "sinks" when touched
  tft.fillRoundRect(x + in, y + in, w - 2 * in, h - 2 * in, BTN_RADIUS, fill);
  tft.drawRoundRect(x + in, y + in, w - 2 * in, h - 2 * in, BTN_RADIUS, darken(fill, 35));
  if (pressed) tft.drawRoundRect(x + in - 1, y + in - 1, w - 2 * in + 2, h - 2 * in + 2, BTN_RADIUS, TFT_WHITE);

  uint16_t fg = (b.darkText && !error) ? TFT_BLACK : TFT_WHITE;
  tft.setTextColor(fg);
  tft.setTextDatum(MC_DATUM);
  int cx = x + w / 2;
  bool hasIcon = !error && iconExists(b.icon);
  bool hasMeter = b.meter >= 0 && !error;
  int shift = hasMeter ? -4 : 0;  // make room for the meter bar

  if (hasIcon && !b.label[0]) {
    drawIcon(b.icon, cx, y + h / 2 + shift);  // icon only, big
  } else if (hasIcon) {
    drawIcon(b.icon, cx, y + 22 + shift);
    drawCaption(b.label, cx, y + h - 11 + shift, w - 6);
  } else {
    drawLabel(b.label, cx, y + h / 2 + shift, w - 6);
  }

  if (hasMeter) {
    int bx = x + in + 8, bw = w - 2 * in - 16, by = y + h - in - 9;
    tft.fillRoundRect(bx, by, bw, 4, 2, darken(fill, 45));
    int fw = bw * min((int)b.meter, 100) / 100;
    if (fw > 0) tft.fillRoundRect(bx, by, max(fw, 4), 4, 2, fg);
  }
}

static void reportPage() {
  char msg[16];
  snprintf(msg, sizeof(msg), "S|%d\n", currentPage);
  linkSend(activeLink, msg);
}

static void drawPage() {
  tft.fillScreen(COL_BG);
  drawHeader();
  for (int i = 0; i < PER_PAGE; i++) drawButton(i);
  reportPage();
}

static void redrawIconUsers(const char *hash) {
  for (int i = 0; i < PER_PAGE; i++)
    if (buttons[currentPage][i].used && strcmp(buttons[currentPage][i].icon, hash) == 0) drawButton(i);
}

static void drawWaiting() {
  tft.fillScreen(COL_BG);
  // decorative row of "buttons"
  const uint16_t deco[] = {0x1C5C, 0x2C4B, 0xC0E4, 0xFD20};
  for (int i = 0; i < 4; i++) tft.fillRoundRect(100 + i * 32, 52, 24, 24, 6, deco[i]);
  tft.setTextDatum(MC_DATUM);
  tft.setTextColor(TFT_WHITE);
  tft.setFreeFont(&FreeSansBold12pt7b);
  tft.drawString("Stream Deck", SCREEN_W / 2, 112);
  tft.setTextColor(COL_MUTED);
  tft.setTextFont(2);
  tft.drawString("Open the app on your PC to start", SCREEN_W / 2, 145);
  tft.drawString("USB or Bluetooth: " BLE_NAME, SCREEN_W / 2, 165);
}

// ---------- protocol ----------

static uint16_t parseColor(const char *hex, bool &darkText) {
  long v = strtol(hex, nullptr, 16);
  uint8_t r = (v >> 16) & 0xFF, g = (v >> 8) & 0xFF, b = v & 0xFF;
  darkText = (0.299f * r + 0.587f * g + 0.114f * b) > 160.0f;
  return tft.color565(r, g, b);
}

// Splits 'line' into up to maxFields fields; the last one takes the rest of the line.
static int splitFields(char *line, char **fields, int maxFields) {
  int n = 0;
  fields[n++] = line;
  for (char *p = line; *p && n < maxFields; p++) {
    if (*p == '|') {
      *p = 0;
      fields[n++] = p + 1;
    }
  }
  return n;
}

static void sendHello(LinkId id) { linkSend(id, "H|streamdeck|4\n"); }

// 'I' header: switch the link to binary mode until the pixels arrive.
static void startIcon(Link &L, char **f, int n) {
  if (n < 5) return;
  const char *hash = f[1];
  int w = atoi(f[2]), h = atoi(f[3]), len = atoi(f[4]);
  if (strlen(hash) != 8 || w <= 0 || h <= 0 || w > 64 || h > 64 || len != w * h * 2) return;
  L.bin = (uint8_t *)malloc(len + 2);
  L.binNeed = len;
  L.binGot = 0;
  strcpy(L.binHash, hash);
  if (L.bin) {
    L.bin[0] = w;
    L.bin[1] = h;
  }
}

static void finishIcon(Link &L) {
  if (L.bin) {
    char path[20];
    iconPath(L.binHash, path, sizeof(path));
    File out = LittleFS.open(path, "w");
    if (out) {
      out.write(L.bin, L.binNeed + 2);
      out.close();
      // live icons (album covers) pile up between layouts: clean up when flash gets full
      if (LittleFS.usedBytes() > LittleFS.totalBytes() * 8 / 10) cleanupIcons();
      if (layoutReady) redrawIconUsers(L.binHash);
    }
    free(L.bin);
  }
  L.bin = nullptr;
  L.binNeed = 0;
}

static void handleLine(LinkId id, Link &L, char *line) {
  char *f[6];
  int n = splitFields(line, f, line[0] == 'B' ? 6 : 5);
  char cmd = f[0][0];

  switch (cmd) {
    case 'R':
      memset(buttons, 0, sizeof(buttons));
      for (int p = 0; p < MAX_PAGES; p++)
        for (int i = 0; i < PER_PAGE; i++) buttons[p][i].meter = -1;
      memset(pageNames, 0, sizeof(pageNames));
      pageCount = 0;
      layoutReady = false;
      break;

    case 'P':
      if (n >= 3) {
        int p = atoi(f[1]);
        if (p >= 0 && p < MAX_PAGES) {
          strncpy(pageNames[p], f[2], sizeof(pageNames[p]) - 1);
          if (p + 1 > pageCount) pageCount = p + 1;
        }
      }
      break;

    case 'B':
      if (n >= 6) {
        int p = atoi(f[1]);
        int i = atoi(f[2]);
        if (p >= 0 && p < MAX_PAGES && i >= 0 && i < PER_PAGE) {
          Button &b = buttons[p][i];
          b.used = true;
          b.color = parseColor(f[3], b.darkText);
          strncpy(b.icon, f[4], sizeof(b.icon) - 1);
          b.icon[sizeof(b.icon) - 1] = 0;
          strncpy(b.label, f[5], sizeof(b.label) - 1);
          b.label[sizeof(b.label) - 1] = 0;
          if (p + 1 > pageCount) pageCount = p + 1;
          // Single update (e.g. microphone state): redraw just this one
          if (layoutReady) {
            if (p == currentPage) drawButton(i);
            requestIcon(id, b.icon);
          }
        }
      }
      break;

    case 'E':
      layoutReady = true;
      if (currentPage >= pageCount) currentPage = 0;
      if (pageCount > 0) drawPage();
      else drawWaiting();
      cleanupIcons();
      requestMissingIcons(id);
      break;

    case 'I':
      startIcon(L, f, n);
      break;

    case 'G':
      if (n >= 2) {
        int p = atoi(f[1]);
        if (p >= 0 && p < pageCount) {
          currentPage = p;
          drawPage();
        }
      }
      break;

    case 'F':
      if (n >= 3 && atoi(f[1]) == currentPage) {
        int i = atoi(f[2]);
        if (i >= 0 && i < PER_PAGE) {
          drawButton(i, false, true);
          delay(250);
          drawButton(i);
        }
      }
      break;

    case 'M':
      if (n >= 4) {
        int p = atoi(f[1]);
        int i = atoi(f[2]);
        if (p >= 0 && p < MAX_PAGES && i >= 0 && i < PER_PAGE) {
          int v = atoi(f[3]);
          buttons[p][i].meter = v < 0 ? -1 : min(v, 100);
          if (layoutReady && p == currentPage) drawButton(i);
        }
      }
      break;

    case 'L':
      if (n >= 4) {
        brightness = constrain(atoi(f[1]), 5, 100);
        dimAfter = max(0, atoi(f[2]));
        offAfter = max(0, atoi(f[3]));
        blLevel = -1;  // apply now
        updateBacklight();
      }
      break;

    case '?':
      sendHello(id);
      break;

    case 'K':
    default:
      break;
  }
}

static void feedByte(LinkId id, uint8_t c) {
  Link &L = links[id];
  L.lastRx = millis();
  if (activeLink != id) activeLink = id;

  if (L.binNeed) {  // receiving icon pixels
    if (L.bin) L.bin[2 + L.binGot] = c;
    if (++L.binGot == L.binNeed) finishIcon(L);
    return;
  }
  if (c == '\r') return;
  if (c == '\n') {
    L.line[L.len] = 0;
    if (L.len > 0) handleLine(id, L, L.line);
    L.len = 0;
  } else if (L.len < sizeof(L.line) - 1) {
    L.line[L.len++] = c;
  }
}

static void pollLinks() {
  while (Serial.available()) feedByte(LINK_USB, Serial.read());

  uint8_t buf[256];
  size_t n;
  while ((n = xStreamBufferReceive(bleRx, buf, sizeof(buf), 0)) > 0)
    for (size_t i = 0; i < n; i++) feedByte(LINK_BLE, buf[i]);

  // The active link drops out when it stops sending keep-alives
  // (or, for BLE, when it disconnects).
  if (activeLink != LINK_NONE) {
    Link &L = links[activeLink];
    bool alive = millis() - L.lastRx < LINK_TIMEOUT_MS && (activeLink != LINK_BLE || bleConnected);
    if (!alive) {
      if (L.bin) free(L.bin);
      L.bin = nullptr;
      L.binNeed = 0;
      L.len = 0;
      activeLink = LINK_NONE;
    }
  }
  if (shownLink != activeLink) {
    if (layoutReady && pageCount > 0) drawStatusDot();
    else if (activeLink == LINK_NONE) drawWaiting();
    shownLink = activeLink;
  }
}

// ---------- touch ----------

static bool readTouch(int &x, int &y) {
  if (!ts.touched()) return false;
  TS_Point p = ts.getPoint();
  x = map(p.x, TOUCH_X_MIN, TOUCH_X_MAX, 0, SCREEN_W);
  y = map(p.y, TOUCH_Y_MIN, TOUCH_Y_MAX, 0, SCREEN_H);
  x = constrain(x, 0, SCREEN_W - 1);
  y = constrain(y, 0, SCREEN_H - 1);
  return true;
}

static void changePage(int delta) {
  if (pageCount < 2) return;
  currentPage = (currentPage + delta + pageCount) % pageCount;
  drawPage();
}

static bool wasTouched = false;
static bool wakeTouch = false;  // the touch that woke the screen does not press anything
static int pressedIdx = -1;
static unsigned long lastTouchMs = 0;

static void pollTouch() {
  int x, y;
  bool touched = readTouch(x, y);

  if (touched && !wasTouched && millis() - lastTouchMs > 120) {
    lastTouchMs = millis();
    bool wasAsleep = blLevel < 2;
    lastTouchActivity = millis();
    updateBacklight();
    if (wasAsleep) {
      wakeTouch = true;
    } else if (!layoutReady || pageCount == 0) {
      // nothing to touch yet
    } else if (y < HEADER_H) {
      if (x < 70) changePage(-1);
      else if (x > SCREEN_W - 70) changePage(+1);
    } else {
      int col = x / BTN_W;
      int row = (y - HEADER_H) / BTN_H;
      int idx = row * COLS + col;
      if (idx >= 0 && idx < PER_PAGE && buttons[currentPage][idx].used) {
        pressedIdx = idx;
        drawButton(idx, true);
        char msg[24];
        snprintf(msg, sizeof(msg), "D|%d|%d\n", currentPage, idx);
        linkSend(activeLink, msg);
      }
    }
  }

  if (!touched && wasTouched) {
    if (pressedIdx >= 0) drawButton(pressedIdx);
    pressedIdx = -1;
    wakeTouch = false;
    lastTouchMs = millis();
  }
  wasTouched = touched;
}

// ---------- setup / loop ----------

void setup() {
  Serial.setRxBufferSize(8192);  // a whole icon can arrive at once
  Serial.begin(BAUD);

  tft.init();
  tft.setRotation(1);  // landscape, USB on the right
  tft.setSwapBytes(true);
  tft.fillScreen(COL_BG);

  ledcSetup(BL_CHANNEL, 5000, 8);
  ledcAttachPin(TFT_BL, BL_CHANNEL);
  lastTouchActivity = millis();
  updateBacklight();

  if (!LittleFS.begin(true)) {
    tft.setTextColor(TFT_RED);
    tft.drawString("Flash error (LittleFS)", 10, 10, 2);
  }

  touchSpi.begin(XPT2046_CLK, XPT2046_MISO, XPT2046_MOSI, XPT2046_CS);
  ts.begin(touchSpi);
  ts.setRotation(1);

  for (int p = 0; p < MAX_PAGES; p++)
    for (int i = 0; i < PER_PAGE; i++) buttons[p][i].meter = -1;

  setupBle();
  drawWaiting();
  sendHello(LINK_USB);
}

void loop() {
  pollLinks();
  pollTouch();
  updateBacklight();
  delay(5);
}
