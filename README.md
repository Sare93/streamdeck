<p align="center">
  <img src="docs/logo.png" width="120" alt="Stream Deck CYD logo">
</p>

<h1 align="center">Stream Deck CYD</h1>

<p align="center">
  A DIY stream deck built on the <b>ESP32 Cheap Yellow Display</b> (ESP32-2432S028R).<br>
  Connects to your Windows PC over <b>USB</b> or <b>Bluetooth LE</b>, so it can run on a battery.
</p>

<p align="center">
  <img src="docs/editor.png" alt="The editor">
</p>

## Features

- **4×3 buttons per page, up to 8 pages.** Change page with the arrows at the top of the screen.
- **Icons on every button.** Steam games use their official icon, programs use the
  icon from their `.exe`, and there is a gallery of Windows icons (play, volume, mic…).
  The CYD caches icons in flash, so each one is only sent once.
- **Actions:** play/pause, next/previous track, volume, mute the PC, **mute the
  microphone** (the button turns red while muted, even if you mute it somewhere
  else), open any program or game, send a keyboard shortcut, jump to a page, or run an
  **auto clicker**.
- **Live info buttons:** now playing (album cover + title, from Spotify, YouTube or any
  player Windows knows about), clock, CPU, RAM, GPU usage and temperature (NVIDIA) and
  volume, with a meter bar. They update every second.
- **Pages that follow your game:** link a page to one or more apps (e.g. `cs2.exe`) and the
  CYD jumps to it when the app is in focus, then goes back when you leave. If you change page
  by hand in the meantime, it leaves you alone.
- **Auto clicker:** clicks until you press the button again, or a fixed number of clicks.
  Speed, mouse button, start delay and a fixed point on the screen are all configurable.
  The button turns red while it clicks, and **F8** stops every clicker at any time.
- **USB or Bluetooth LE.** The same firmware does both. Over Bluetooth the CYD only
  needs power, so a battery or power bank works.
- **Battery friendly.** The screen dims and then turns off when nobody touches it, and a
  touch wakes it up again.
- **Visual editor** with a live preview of the board. Pick Steam games and Start menu
  programs from a list, and see the changes on the CYD the moment you save.
- The status dot on the screen shows the connection: green = USB, blue = Bluetooth, red = none.

## Quick start (no programming needed)

1. Download **`StreamDeckCYD-Setup-x.y.z.exe`** from the
   [Releases](https://github.com/Sare93/streamdeck/releases) page and run it.
   > Windows may say *"Windows protected your PC"* because the installer is not signed.
   > Click **More info → Run anyway**.
2. Open **Stream Deck CYD**, go to **⚙ Settings → Install firmware on the CYD...**, plug the
   CYD into the PC with a USB cable and click **Install**.
3. Done: the CYD restarts and shows your buttons. Edit them in the app and click
   **Save and send to CYD**.

The installer does not need administrator rights. It can start the app with Windows, and
it uninstalls from *Settings → Apps*. Your buttons are saved in `%APPDATA%\StreamDeckCYD`.

## Project layout

```
firmware/   CYD firmware (PlatformIO, Arduino)
pc/         Windows app: editor.py (editor + tray app), streamdeck.py (headless), config.json
installer/  build.py + Inno Setup script that produce the setup .exe
docs/       images for this README
```

The sections below are for running from source and building.

## 1. Flash the firmware

1. Install [VS Code](https://code.visualstudio.com/) with the **PlatformIO IDE** extension
   (or just PlatformIO Core: `pip install platformio`).
2. Open the `firmware/` folder and plug in the CYD.
3. Click **Upload** (or run `pio run -t upload`).

On boot the screen shows **"Open the app on your PC to start"**.

> **Weird colors or a white screen?** Some CYDs (the ones with two USB ports) use a
> different display controller. Flash the `cyd2usb` environment instead:
> `pio run -e cyd2usb -t upload`.
>
> **Board not showing up on the PC?** Install the
> [CH340 driver](https://www.wch-ic.com/downloads/CH341SER_EXE.html).

## 2. Run the editor

You need Python 3.10+.

```powershell
cd pc
pip install -r requirements.txt
python editor.py
```

Run `python create_shortcut.py` once to get a **Stream Deck CYD** shortcut on the
Desktop and in the Start menu.

- Click a button in the preview to edit its text, color, **icon** and action. Drag to
  move it.
- **Change icon** opens the gallery. **Automatic** picks one for you, or you can use any
  image from your PC (`.png`, `.jpg`, `.ico`, `.exe`). Turn off "Show text" for a big icon.
- **▶ Test on PC** runs the action right away, without the CYD.
- **Save and send to CYD** updates the board immediately.
- Closing the window keeps the app running in the **Windows tray**, where it keeps serving
  the CYD. Right-click the tray icon and pick **Quit** to close it for good.

`streamdeck.py` is the same app without the window. Use one or the other, not both
at once: only one program can use the USB port at a time.

### Start with Windows

`start.bat` starts the editor hidden in the tray. Press `Win+R`, type `shell:startup` and
put a **shortcut** to `start.bat` in that folder. The log goes to `pc/streamdeck.log`.

## 3. Bluetooth and battery

In the editor, open **⚙ Settings → Connection**:

| Option | What it does |
|---|---|
| Automatic | Uses the USB cable if the CYD is plugged into the PC, otherwise looks for it over Bluetooth |
| USB cable only | Never uses Bluetooth |
| Bluetooth only | Never uses USB (the cable can still power the board) |

The CYD shows up as **StreamDeck CYD**. You do **not** need to pair it in Windows
settings, because the app connects to it directly.

To run it on a battery, power the board from a USB power bank, or from a single-cell
LiPo through a charger/boost module (e.g. TP4056 + 5 V boost) wired to the 5 V input.
The CYD has no battery charger of its own.

The **Screen** settings control brightness and when the screen dims and turns off.

## 4. `pc/config.json`

The editor manages this file, but you can edit it by hand too. Each page has a `name`
and up to 12 `buttons`, left to right and top to bottom. Use `null` for an empty slot,
and `\n` in a label for a line break.

| Action | Fields | Example |
|---|---|---|
| `media` | `key`: `play_pause`, `next`, `prev`, `stop`, `vol_up`, `vol_down`, `mute`. `repeat` (optional) | `{"label": "Vol +", "action": "media", "key": "vol_up", "repeat": 2}` |
| `mic_mute` | `muted_label`, `muted_color` (optional) | `{"label": "MIC", "action": "mic_mute"}` |
| `open` | `target`: path of an .exe or .lnk, or a `steam://` link. `args` (optional) | `{"label": "CS2", "action": "open", "target": "steam://rungameid/730"}` |
| `hotkey` | `keys`: a combination such as `ctrl+shift+m`, `alt+f4`, `f13` | `{"label": "Discord mute", "action": "hotkey", "keys": "ctrl+shift+m"}` |
| `page` | `page`: page number (starts at 0) | `{"label": "Games >", "action": "page", "page": 1}` |
| `autoclick` | `mode`: `toggle` (until pressed again) or `count`. `count`, `cps` (clicks per second), `mouse`: `left`/`right`/`middle`, `delay` (seconds), `position`: `[x, y]` (optional, otherwise wherever the mouse is), `running_label`, `running_color` | `{"label": "Clicker", "action": "autoclick", "mode": "count", "count": 100, "cps": 20}` |

| `info` | `info`: `now_playing`, `clock`, `cpu`, `ram`, `gpu`, `volume`. Touching it plays/pauses (now playing), mutes (volume) or opens the Task Manager (CPU/RAM/GPU) | `{"label": "Music", "action": "info", "info": "now_playing"}` |

> The auto clicker stops by itself when the CYD disconnects, and **F8** stops it at any time.
> Some games with anti-cheat ignore simulated clicks.

`color` is a hex color (`"#5865F2"`). The text turns black or white automatically for
contrast.

Optional appearance fields:

- `"icon"`: leave it out (or use `"auto"`) to pick an icon automatically. `"none"` means
  no icon, `"glyph:mic"` uses a gallery icon (the names are in `pc/icons.py`), and a path
  (`"C:\\images\\logo.png"`) uses an image from the PC.
- `"show_label": false` hides the text and shows a big icon.

With an icon, the text becomes a single line under it (about 9 letters fit), so short
names work best.

A page can list the apps that bring it up automatically (in the editor: **⋯ → Page settings**,
or double-click the page tab):

```json
{ "name": "CS2", "apps": ["cs2.exe"], "buttons": [ ... ] }
```

Top-level settings (all optional):

```json
"connection": "auto",
"auto_switch": true,
"display": { "brightness": 100, "dim_after": 60, "off_after": 300 }
```

### Games

- **Steam games:** in the editor, **🎮 Steam game** lists the installed games with the
  right ID. By hand, use `steam://rungameid/<ID>`; the ID is in the store URL
  (`store.steampowered.com/app/730/...` → `730`).
- **Other games:** use the path of the `.exe` or of a `.lnk` shortcut. In JSON, backslashes
  must be doubled: `"C:\\Games\\Game\\game.exe"`.
- Environment variables work: `%LOCALAPPDATA%`, `%USERPROFILE%`…

## Building the installer

```powershell
pip install -r pc/requirements.txt pyinstaller esptool
winget install JRSoftware.InnoSetup
python installer/build.py
```

It compiles both firmware variants with PlatformIO, merges each into one flash image for
the in-app installer, bundles the editor with PyInstaller and wraps everything with Inno
Setup into `installer/dist/StreamDeckCYD-Setup-<version>.exe`. Bump `APP_VERSION` in
`pc/streamdeck.py` for a new release. Use `--pio <path>` if `pio` is not on the PATH, and
`--skip-firmware` to reuse the last firmware images.

## Touch calibration

If touches land in the wrong place, adjust `TOUCH_X_MIN/MAX` and `TOUCH_Y_MIN/MAX` in
`firmware/platformio.ini` and flash again. If an axis is mirrored (touching the left side
presses the right side), swap its MIN and MAX values.

## Protocol

Both links (USB serial at 460800 baud, and the BLE Nordic UART Service) carry the same
text lines, with fields separated by `|`. The full list is at the top of
`firmware/src/main.cpp`. In short, the PC sends the layout (`R`, `P`, `B`, `E`), meter
bars (`M`), the screen settings (`L`) and a keep-alive (`K`), and the board sends
`D|page|button` when a button is touched and `S|page` when the page on screen changes. Each button refers to its icon by a hash: if the board does not
have that icon in flash, it asks for it (`N|hash`) and the PC replies with `I|hash|w|h|n`
followed by the RGB565 pixels.
