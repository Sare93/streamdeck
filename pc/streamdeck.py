"""Stream Deck CYD - app do PC (Windows).

Conecta na CYD pela USB, envia o layout definido em config.json e executa
a acao de cada botao tocado. Edite o config.json com o app aberto: ele
recarrega sozinho e atualiza a tela.

Uso:
    python streamdeck.py               # usa config.json ao lado deste arquivo
    python streamdeck.py --list-ports  # mostra as portas seriais encontradas
"""

import argparse
import ctypes
import json
import logging
import os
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
except Exception:  # pycaw e opcional: sem ele so o botao de microfone nao funciona
    HAVE_PYCAW = False

try:
    import icons

    HAVE_ICONS = True
except Exception:  # sem Pillow os botoes ficam so com texto
    HAVE_ICONS = False

BASE_DIR = Path(__file__).resolve().parent
PER_PAGE = 12
MAX_PAGES = 8
BAUD = 460800
# VIDs dos conversores USB-serial usados nas CYDs (CH340, CP210x, FTDI)
KNOWN_VIDS = {0x1A86, 0x10C4, 0x0403}

log = logging.getLogger("streamdeck")


# ---------------------------------------------------------------- teclado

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
    raise ValueError(f"tecla desconhecida: {name!r}")


def _key(vk, up=False):
    flags = KEYEVENTF_KEYUP if up else 0
    if vk in EXTENDED_VKS or vk in MEDIA_KEYS.values():
        flags |= KEYEVENTF_EXTENDEDKEY
    ctypes.windll.user32.keybd_event(vk, 0, flags, 0)


def tap(vk):
    _key(vk)
    _key(vk, up=True)


def send_hotkey(combo):
    """Envia uma combinacao como 'ctrl+shift+m'."""
    vks = [_vk_for(k) for k in combo.split("+")]
    for vk in vks:
        _key(vk)
        time.sleep(0.01)
    for vk in reversed(vks):
        _key(vk, up=True)


# ---------------------------------------------------------------- microfone

def _mic_volume():
    if not HAVE_PYCAW:
        raise RuntimeError("instale o pycaw: pip install -r requirements.txt")
    dev = AudioUtilities.GetMicrophone()
    if dev is None:
        raise RuntimeError("nenhum microfone encontrado")
    # pycaw novo expoe EndpointVolume direto; o antigo precisa de Activate
    vol = getattr(dev, "EndpointVolume", None)
    if vol is None:
        iface = dev.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
        vol = cast(iface, POINTER(IAudioEndpointVolume))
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
        raise ValueError("config.json precisa de pelo menos uma pagina em 'pages'")
    if len(pages) > MAX_PAGES:
        log.warning("maximo de %d paginas; as extras foram ignoradas", MAX_PAGES)
        cfg["pages"] = pages[:MAX_PAGES]
    for p in cfg["pages"]:
        if len(p.get("buttons", [])) > PER_PAGE:
            log.warning("pagina %r tem mais de %d botoes; extras ignorados", p.get("name"), PER_PAGE)
            p["buttons"] = p["buttons"][:PER_PAGE]
    return cfg


def _clean(text, limit):
    """Texto como a CYD vai mostrar: sem acentos (a fonte da placa e ASCII),
    sem '|' (separador do protocolo) e com '^' no lugar de quebra de linha."""
    text = str(text).replace("|", "/").replace("\r", "").replace("\n", "^")
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return text[:limit]


def _color(c):
    c = str(c or "#333333").lstrip("#")
    if len(c) != 6:
        c = "333333"
    return c.upper()


def face(btn, muted=False):
    """Texto e cor do botao, levando em conta estados (ex.: mic mutado)."""
    label = btn.get("label", "")
    color = btn.get("color", "#333333")
    if btn.get("action") == "mic_mute" and muted:
        label = btn.get("muted_label", "MIC\nMUTADO")
        color = btn.get("muted_color", "#D32F2F")
    return label, color


def button_icon(btn, muted=False, page=0):
    """(hash, w, h, bytes) do icone como vai para a CYD, ou None.
    Botao com "show_label": false ganha icone grande e fica sem texto."""
    if not HAVE_ICONS:
        return None
    _, color = face(btn, muted)
    size = icons.SMALL if btn.get("show_label", True) else icons.BIG
    try:
        return icons.device_icon(btn, color, size, muted, page)
    except Exception as e:
        log.warning("icone do botao %r falhou: %s", btn.get("label"), e)
        return None


# ---------------------------------------------------------------- app

class StreamDeck:
    def __init__(self, config_path, port_override=None):
        self.config_path = Path(config_path)
        self.port_override = port_override
        self.cfg = load_config(self.config_path)
        self.cfg_mtime = self.config_path.stat().st_mtime
        self.ser = None
        self.mic_muted = None
        self.icon_data = {}  # hash -> (hash, w, h, bytes) dos icones ja calculados
        self.stop = threading.Event()
        self.connected = False
        self.status = "Iniciando..."  # texto mostrado no editor

    # ---- serial

    def find_port(self):
        wanted = self.port_override or self.cfg.get("port", "auto")
        if wanted and wanted.lower() != "auto":
            return wanted
        for p in serial.tools.list_ports.comports():
            if p.vid in KNOWN_VIDS:
                return p.device
        return None

    def connect(self):
        port = self.find_port()
        if not port:
            self.status = "CYD não encontrada - ligue o cabo USB"
            return False
        self.status = f"Procurando a CYD em {port}..."
        ser = serial.Serial()
        ser.port = port
        ser.baudrate = BAUD
        ser.timeout = 0.05
        # Mantem DTR/RTS baixos para nao resetar nem travar a placa no bootloader
        ser.dtr = False
        ser.rts = False
        try:
            ser.open()
        except serial.SerialException as e:
            if "acesso" in str(e).lower() or "access" in str(e).lower():
                self.status = f"{port} ocupada por outro programa"
            else:
                self.status = f"Erro ao abrir {port}"
            raise
        self.ser = ser
        log.info("porta %s aberta, procurando a CYD...", port)

        deadline = time.time() + 4
        next_ping = 0
        while time.time() < deadline and not self.stop.is_set():
            if time.time() >= next_ping:
                self.send("?")
                next_ping = time.time() + 0.5
            line = self.readline()
            if line and line.startswith("H|streamdeck"):
                log.info("CYD conectada em %s", port)
                self.send_layout()
                self.connected = True
                self.status = f"CYD conectada em {port}"
                return True
        log.warning("nada respondeu em %s (o firmware esta gravado?)", port)
        self.status = f"{port} não respondeu - o firmware foi gravado?"
        self.close()
        return False

    def close(self):
        self.connected = False
        if self.ser:
            try:
                self.ser.close()
            except Exception:
                pass
        self.ser = None

    def send(self, line):
        self.ser.write((line + "\n").encode("utf-8", "replace"))

    def readline(self):
        raw = self.ser.readline()
        if not raw:
            return None
        return raw.decode("utf-8", "replace").strip()

    # ---- layout

    def send_button(self, p, i, btn):
        label, color = face(btn, self.mic_muted)
        icon = button_icon(btn, self.mic_muted, p)
        icon_hash = ""
        if icon:
            icon_hash = icon[0]
            self.icon_data[icon_hash] = icon
            if not btn.get("show_label", True):
                label = ""
        self.send(f"B|{p}|{i}|{_color(color)}|{icon_hash}|{_clean(label, 31)}")

    def send_icon(self, icon_hash):
        icon = self.icon_data.get(icon_hash)
        if not icon:
            return
        h, w, hgt, data = icon
        self.ser.write(f"I|{h}|{w}|{hgt}|{len(data)}\n".encode() + data)

    def send_layout(self):
        self.mic_muted = mic_is_muted()
        self.send("R")
        for p, page in enumerate(self.cfg["pages"]):
            self.send(f"P|{p}|{_clean(page.get('name', f'Pagina {p + 1}'), 23)}")
            for i, btn in enumerate(page.get("buttons", [])):
                if btn:  # null no JSON = espaco vazio
                    self.send_button(p, i, btn)
            time.sleep(0.02)  # nao estourar o buffer serial da placa
        self.send("E")

    def refresh_mic_buttons(self):
        for p, page in enumerate(self.cfg["pages"]):
            for i, btn in enumerate(page.get("buttons", [])):
                if btn and btn.get("action") == "mic_mute":
                    self.send_button(p, i, btn)

    # ---- acoes

    def run_action(self, p, i):
        try:
            btn = self.cfg["pages"][p]["buttons"][i]
        except (IndexError, KeyError, TypeError):
            return
        if not btn:
            return
        action = btn.get("action")
        log.info("botao %r -> %s", btn.get("label"), action)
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
            elif action == "page":
                self.send(f"G|{int(btn['page'])}")
            else:
                raise ValueError(f"acao desconhecida: {action!r}")
        except Exception as e:
            log.error("falha no botao %r: %s", btn.get("label"), e)
            self.send(f"F|{p}|{i}")

    @staticmethod
    def open_target(btn):
        target = os.path.expandvars(btn["target"])
        args = [os.path.expandvars(a) for a in btn.get("args", [])]
        is_url = "://" in target
        if not is_url and not os.path.exists(target):
            raise FileNotFoundError(f"nao achei {target}")
        if args:
            subprocess.Popen([target, *args], cwd=os.path.dirname(target) or None)
        else:
            os.startfile(target)  # funciona com .exe, atalhos .lnk e steam://

    # ---- loop principal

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
            log.error("config.json invalido, mantendo o anterior: %s", e)
            return
        log.info("config.json recarregado")
        self.send_layout()

    def serve(self):
        last_keepalive = last_mic = last_cfg = 0
        while not self.stop.is_set():
            line = self.readline()
            if line:
                if line.startswith("D|"):
                    parts = line.split("|")
                    if len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit():
                        self.run_action(int(parts[1]), int(parts[2]))
                elif line.startswith("N|"):
                    self.send_icon(line[2:].strip())
                elif line.startswith("H|streamdeck"):
                    log.info("CYD reiniciou, reenviando layout")
                    self.send_layout()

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

    def run_forever(self):
        """Conecta e atende a CYD ate self.stop ser acionado (pode rodar numa thread)."""
        if threading.current_thread() is not threading.main_thread():
            try:  # pycaw e os atalhos .lnk usam COM, que precisa ser iniciado por thread
                import comtypes
                comtypes.CoInitialize()
            except Exception:
                pass
        waiting_logged = False
        while not self.stop.is_set():
            try:
                if self.connect():
                    waiting_logged = False
                    self.serve()
                elif not waiting_logged:
                    log.info("aguardando a CYD ser conectada...")
                    waiting_logged = True
            except serial.SerialException as e:
                log.warning("conexao perdida: %s", e)
                if self.connected:
                    self.status = "Conexão perdida - reconectando..."
                waiting_logged = False
            self.close()
            self.stop.wait(2)


def setup_logging():
    handlers = [logging.FileHandler(BASE_DIR / "streamdeck.log", encoding="utf-8")]
    if sys.stdout is not None:  # pythonw nao tem console
        handlers.append(logging.StreamHandler(sys.stdout))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s",
                        datefmt="%H:%M:%S", handlers=handlers)


def main():
    ap = argparse.ArgumentParser(description="Stream Deck CYD - app do PC (sem janela)")
    ap.add_argument("--config", default=str(BASE_DIR / "config.json"))
    ap.add_argument("--port", help="forca uma porta, ex.: COM5")
    ap.add_argument("--list-ports", action="store_true")
    args = ap.parse_args()
    setup_logging()

    if args.list_ports:
        for p in serial.tools.list_ports.comports():
            tag = "  <- provavel CYD" if p.vid in KNOWN_VIDS else ""
            print(f"{p.device}: {p.description}{tag}")
        return

    if not HAVE_PYCAW:
        log.warning("pycaw nao instalado: o botao de microfone nao vai funcionar")

    try:
        StreamDeck(args.config, args.port).run_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
