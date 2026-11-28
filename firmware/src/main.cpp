// Stream Deck CYD - firmware
//
// A placa desenha os botoes e avisa o PC quando um e tocado. Toda a
// configuracao (nomes, cores, icones, acoes) fica no app do PC, que envia
// o layout pela serial. Os icones ficam guardados na flash (LittleFS): o PC
// so manda um icone quando a placa ainda nao o tem.
//
// Protocolo (linhas de texto, campos separados por '|', 460800 baud):
//
//   PC -> placa
//     R                              apaga o layout
//     P|<pagina>|<nome>              nome de uma pagina
//     B|<pag>|<i>|RRGGBB|<icone>|txt botao (i = 0..11; icone = hash de 8 hex ou vazio;
//                                    '^' quebra linha; texto vazio + icone = icone grande)
//     E                              fim do layout: desenha e pede os icones que faltam
//     I|<hash>|<w>|<h>|<n>           seguido de n bytes RGB565: um icone
//     G|<pagina>                     vai para uma pagina
//     F|<pagina>|<i>                 pisca o botao em vermelho (erro na acao)
//     K                              keep-alive (o PC manda a cada ~2s)
//     ?                              pede identificacao
//
//   placa -> PC
//     H|streamdeck|2                 identificacao (no boot e em resposta a '?')
//     D|<pagina>|<i>                 botao tocado
//     N|<hash>                       pede um icone que nao esta na flash

#include <Arduino.h>
#include <FS.h>
#include <LittleFS.h>
#include <SPI.h>
#include <TFT_eSPI.h>
#include <XPT2046_Touchscreen.h>

// Pinos do touch na CYD (barramento SPI separado da tela)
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

// Cores do tema (RGB565)
static const uint16_t COL_BG = 0x0861;      // #0B0D10
static const uint16_t COL_HEADER = 0x18C3;  // #16191F
static const uint16_t COL_MUTED = 0x6B6D;   // cinza
static const uint16_t COL_EMPTY = 0x18E3;   // contorno de espaco vazio

struct Button {
  bool used;
  uint16_t color;
  bool darkText;
  char icon[9];
  char label[32];
};

static Button buttons[MAX_PAGES][PER_PAGE];
static char pageNames[MAX_PAGES][24];
static int pageCount = 0;
static int currentPage = 0;

static unsigned long lastRx = 0;
static bool linkUp = false;
static bool layoutReady = false;

TFT_eSPI tft;
SPIClass touchSpi(VSPI);
XPT2046_Touchscreen ts(XPT2046_CS, XPT2046_IRQ);

static char rxBuf[192];
static size_t rxLen = 0;

// ---------- icones na flash ----------

static void iconPath(const char *hash, char *out, size_t n) { snprintf(out, n, "/%s.ic", hash); }

static bool iconExists(const char *hash) {
  if (!hash[0]) return false;
  char path[20];
  iconPath(hash, path, sizeof(path));
  return LittleFS.exists(path);
}

// Desenha o icone centralizado em (cx, cy). Arquivo: [w][h] + w*h pixels RGB565.
static bool drawIcon(const char *hash, int cx, int cy) {
  char path[20];
  iconPath(hash, path, sizeof(path));
  File f = LittleFS.open(path, "r");
  if (!f) return false;
  uint8_t hdr[2];
  if (f.read(hdr, 2) != 2) { f.close(); return false; }
  int w = hdr[0], h = hdr[1];
  size_t n = (size_t)w * h * 2;
  uint16_t *buf = (uint16_t *)malloc(n);
  bool ok = buf && f.read((uint8_t *)buf, n) == n;
  f.close();
  if (ok) tft.pushImage(cx - w / 2, cy - h / 2, w, h, buf);
  free(buf);
  return ok;
}

// Apaga da flash os icones que nenhum botao usa mais.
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

static void requestIcon(const char *hash) {
  if (hash[0] && !iconExists(hash)) Serial.printf("N|%s\n", hash);
}

static void requestMissingIcons() {
  for (int p = 0; p < pageCount; p++)
    for (int i = 0; i < PER_PAGE; i++) {
      const Button &b = buttons[p][i];
      if (!b.used || !b.icon[0]) continue;
      bool dup = false;  // evita pedir o mesmo icone duas vezes
      for (int q = 0; q <= p && !dup; q++)
        for (int j = 0; j < PER_PAGE && !dup; j++) {
          if (q == p && j >= i) break;
          if (buttons[q][j].used && strcmp(buttons[q][j].icon, b.icon) == 0) dup = true;
        }
      if (!dup) requestIcon(b.icon);
    }
}

// ---------- desenho ----------

static uint16_t darken(uint16_t c, int pct) {
  int r = (c >> 11) & 31, g = (c >> 5) & 63, b = c & 31;
  r = r * (100 - pct) / 100;
  g = g * (100 - pct) / 100;
  b = b * (100 - pct) / 100;
  return (r << 11) | (g << 5) | b;
}

static void drawStatusDot() {
  tft.fillCircle(SCREEN_W - 30, 15, 3, linkUp ? TFT_GREEN : TFT_RED);
}

static void drawHeader() {
  tft.fillRect(0, 0, SCREEN_W, HEADER_H, COL_HEADER);
  tft.setTextDatum(MC_DATUM);
  tft.setTextColor(TFT_WHITE);
  tft.setFreeFont(&FreeSansBold9pt7b);
  const char *name = (pageCount > 0) ? pageNames[currentPage] : "";
  tft.drawString(name, SCREEN_W / 2, pageCount > 1 ? 12 : 15);
  if (pageCount > 1) {
    // setas para trocar de pagina
    tft.fillTriangle(16, 9, 16, 21, 8, 15, COL_MUTED);
    tft.fillTriangle(SCREEN_W - 16, 9, SCREEN_W - 16, 21, SCREEN_W - 8, 15, COL_MUTED);
    // bolinhas indicando a pagina atual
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

// Quebra uma linha unica no espaco mais perto do meio, se nao couber.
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

// Texto centralizado. Tenta a fonte bonita (FreeSansBold 9pt, ate 2 linhas);
// se nao couber, usa a fonte menor (ate 3 linhas).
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

// Uma linha so, na fonte pequena, cortada se nao couber (texto embaixo do icone).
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
  int in = pressed ? 3 : 0;  // botao "afunda" quando tocado
  tft.fillRoundRect(x + in, y + in, w - 2 * in, h - 2 * in, BTN_RADIUS, fill);
  tft.drawRoundRect(x + in, y + in, w - 2 * in, h - 2 * in, BTN_RADIUS, darken(fill, 35));
  if (pressed) tft.drawRoundRect(x + in - 1, y + in - 1, w - 2 * in + 2, h - 2 * in + 2, BTN_RADIUS, TFT_WHITE);

  tft.setTextColor((b.darkText && !error) ? TFT_BLACK : TFT_WHITE);
  tft.setTextDatum(MC_DATUM);
  int cx = x + w / 2;
  bool hasIcon = !error && iconExists(b.icon);

  if (hasIcon && !b.label[0]) {
    drawIcon(b.icon, cx, y + h / 2);  // so icone, grande
  } else if (hasIcon) {
    drawIcon(b.icon, cx, y + 22);
    drawCaption(b.label, cx, y + h - 11, w - 6);
  } else {
    drawLabel(b.label, cx, y + h / 2, w - 6);
  }
}

static void drawPage() {
  tft.fillScreen(COL_BG);
  drawHeader();
  for (int i = 0; i < PER_PAGE; i++) drawButton(i);
}

static void redrawIconUsers(const char *hash) {
  for (int i = 0; i < PER_PAGE; i++)
    if (buttons[currentPage][i].used && strcmp(buttons[currentPage][i].icon, hash) == 0) drawButton(i);
}

static void drawWaiting() {
  tft.fillScreen(COL_BG);
  // grade de "botoes" decorativa
  const uint16_t deco[] = {0x1C5C, 0x2C4B, 0xC0E4, 0xFD20};
  for (int i = 0; i < 4; i++) tft.fillRoundRect(100 + i * 32, 52, 24, 24, 6, deco[i]);
  tft.setTextDatum(MC_DATUM);
  tft.setTextColor(TFT_WHITE);
  tft.setFreeFont(&FreeSansBold12pt7b);
  tft.drawString("Stream Deck", SCREEN_W / 2, 112);
  tft.setTextColor(COL_MUTED);
  tft.setTextFont(2);
  tft.drawString("Abra o app no PC para comecar", SCREEN_W / 2, 145);
}

// ---------- protocolo ----------

static uint16_t parseColor(const char *hex, bool &darkText) {
  long v = strtol(hex, nullptr, 16);
  uint8_t r = (v >> 16) & 0xFF, g = (v >> 8) & 0xFF, b = v & 0xFF;
  darkText = (0.299f * r + 0.587f * g + 0.114f * b) > 160.0f;
  return tft.color565(r, g, b);
}

// Divide 'line' em ate maxFields campos; o ultimo campo leva o resto da linha.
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

static void sendHello() { Serial.println("H|streamdeck|2"); }

static void receiveIcon(char **f, int n) {
  if (n < 5) return;
  const char *hash = f[1];
  int w = atoi(f[2]), h = atoi(f[3]), len = atoi(f[4]);
  if (strlen(hash) != 8 || w <= 0 || h <= 0 || w > 64 || h > 64 || len != w * h * 2) return;

  uint8_t *buf = (uint8_t *)malloc(len + 2);
  if (!buf) {
    // sem memoria: descarta os bytes para nao perder a sincronia
    for (int i = 0; i < len; i++) Serial.read();
    return;
  }
  buf[0] = w;
  buf[1] = h;
  size_t got = Serial.readBytes(buf + 2, len);
  lastRx = millis();
  if (got == (size_t)len) {
    char path[20];
    iconPath(hash, path, sizeof(path));
    File out = LittleFS.open(path, "w");
    if (out) {
      out.write(buf, len + 2);
      out.close();
      if (layoutReady) redrawIconUsers(hash);
    }
  }
  free(buf);
}

static void handleLine(char *line) {
  char *f[6];
  int n = splitFields(line, f, line[0] == 'B' ? 6 : 5);
  char cmd = f[0][0];

  switch (cmd) {
    case 'R':
      memset(buttons, 0, sizeof(buttons));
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
          // Atualizacao avulsa (ex.: estado do microfone): redesenha so ele
          if (layoutReady) {
            if (p == currentPage) drawButton(i);
            requestIcon(b.icon);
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
      requestMissingIcons();
      break;

    case 'I':
      receiveIcon(f, n);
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

    case '?':
      sendHello();
      break;

    case 'K':
    default:
      break;
  }
}

static void pollSerial() {
  while (Serial.available()) {
    char c = Serial.read();
    lastRx = millis();
    if (c == '\r') continue;
    if (c == '\n') {
      rxBuf[rxLen] = 0;
      if (rxLen > 0) handleLine(rxBuf);
      rxLen = 0;
    } else if (rxLen < sizeof(rxBuf) - 1) {
      rxBuf[rxLen++] = c;
    }
  }

  bool up = (lastRx != 0) && (millis() - lastRx < LINK_TIMEOUT_MS);
  if (up != linkUp) {
    linkUp = up;
    if (layoutReady && pageCount > 0) drawStatusDot();
    else if (!up) drawWaiting();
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
static int pressedIdx = -1;
static unsigned long lastTouchMs = 0;

static void pollTouch() {
  int x, y;
  bool touched = readTouch(x, y);

  if (touched && !wasTouched && millis() - lastTouchMs > 120) {
    lastTouchMs = millis();
    if (!layoutReady || pageCount == 0) {
      // nada para tocar ainda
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
        Serial.printf("D|%d|%d\n", currentPage, idx);
      }
    }
  }

  if (!touched && wasTouched && pressedIdx >= 0) {
    drawButton(pressedIdx);
    pressedIdx = -1;
  }
  if (!touched && wasTouched) lastTouchMs = millis();
  wasTouched = touched;
}

// ---------- setup / loop ----------

void setup() {
  Serial.setRxBufferSize(8192);  // cabe um icone inteiro chegando de uma vez
  Serial.begin(BAUD);
  Serial.setTimeout(1500);

  tft.init();
  tft.setRotation(1);  // paisagem, USB a direita
  tft.setSwapBytes(true);
  tft.fillScreen(COL_BG);

  if (!LittleFS.begin(true)) {
    tft.setTextColor(TFT_RED);
    tft.drawString("Erro na flash (LittleFS)", 10, 10, 2);
  }

  touchSpi.begin(XPT2046_CLK, XPT2046_MISO, XPT2046_MOSI, XPT2046_CS);
  ts.begin(touchSpi);
  ts.setRotation(1);

  drawWaiting();
  sendHello();
}

void loop() {
  pollSerial();
  pollTouch();
  delay(5);
}
