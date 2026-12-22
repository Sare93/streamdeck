<p align="center">
  <img src="docs/logo.png" width="120" alt="Stream Deck CYD logo">
</p>

<h1 align="center">Stream Deck CYD</h1>

<p align="center">
  A DIY stream deck built on the <b>ESP32 Cheap Yellow Display</b> (ESP32-2432S028R).<br>
  One USB cable to your Windows PC, and an app with a live preview to set it all up.
</p>

<p align="center">
  <img src="docs/editor.png" alt="The editor">
</p>

<p align="center">
  <img src="docs/screens.png" alt="Screens of the CYD: buttons, player, volume mixer, system monitor, settings and idle clock">
</p>

## Features

**On the CYD**

- **Up to 8 pages.** Buttons (4×3), or ready-made pages:
  - **Player:** cover, title and progress of whatever is playing (Spotify, YouTube...), with
    controls. Touch the bar to jump to another point.
  - **Volume mixer:** a slider for the PC and one for each program with sound (Discord, the
    game, the browser...). Tap an icon to mute it.
  - **System monitor:** CPU, RAM and GPU usage and temperature (NVIDIA) with graphs.
- **Two actions per button:** tap for one, **hold** for another (buttons with three small dots).
  Volume buttons keep going while you hold them.
- **Icons on every button.** Steam games use their official icon, programs the one of their
  `.exe`, and there is a gallery of Windows icons.
- **Settings on the board:** hold the page name at the top to change the brightness, when it dims
  or turns off, or to **calibrate the touch screen**. While dimmed it shows a big clock.

**Actions**

- Open a program, game or website; media keys and volume; keyboard shortcuts; type a text.
- **Mute the microphone** (the button turns red, even if you mute it somewhere else).
- **Several actions in a row**, with waits in between.
- Switch the sound output (speakers ↔ headset), countdown timer, lock, sleep, screenshot...
- **Auto clicker** with speed, number of clicks and position. **F8** stops it at any time.
- **Live info:** now playing, clock, CPU, RAM, GPU and volume on normal buttons.

**In the app**

- Live preview; every change is saved and sent to the CYD by itself, with undo (Ctrl+Z).
- Copy, paste and duplicate buttons; export and import your pages as a file.
- **Pages that follow your game:** link a page to an app (e.g. `cs2.exe`) and the CYD shows it
  when the app is in focus, then goes back when you leave.
- Updates the firmware of the board over the same cable.

## Quick start (no programming needed)

1. Download **`StreamDeckCYD-Setup-x.y.z.exe`** from the
   [Releases](https://github.com/Sare93/streamdeck/releases) page and run it.
   > Windows may say *"Windows protected your PC"* because the installer is not signed.
   > Click **More info → Run anyway**.
2. Open **Stream Deck CYD**, go to **⚙ Settings → Update or install...**, plug the
   CYD into the PC with a USB cable and click **Install**. The first time, hold the **BOOT**
   button of the board when the app asks for it, until the progress starts.
3. Done: the CYD restarts and shows your buttons. Edit them in the app; the board follows.

> **Coming from version 1?** Install the new app and then the new firmware as in step 2 (version 2
> uses a different protocol). Bluetooth was removed: the CYD now always uses the cable.

The installer does not need administrator rights. It can start the app with Windows, and
it uninstalls from *Settings → Apps*. Your buttons are saved in `%APPDATA%\StreamDeckCYD`.

## Project layout

```
firmware/   CYD firmware (PlatformIO, Arduino)
pc/         Windows app: editor.py (editor + tray app), streamdeck.py (headless), config.json
installer/  build.py + Inno Setup script that produce the setup .exe
tools/      make_fonts.py, which generates the fonts of the firmware
docs/       images for this README
```

The sections below are for running from source and building.

## 1. Flash the firmware

1. Install [VS Code](https://code.visualstudio.com/) with the **PlatformIO IDE** extension
   (or just PlatformIO Core: `pip install platformio`).
2. Open the `firmware/` folder and plug in the CYD.
3. Click **Upload** (or run `pio run -t upload`). If it says *"Wrong boot mode detected"*, hold
   the **BOOT** button of the board while it connects.

To use the in-app updater when running from source, build its files once with
`python installer/build.py --firmware-only`.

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
  move it, right-click to copy, paste or duplicate.
- **When held** adds a second action to the button.
- **＋ Page** adds a page of buttons, the player, the mixer or the system monitor.
- **Change icon** opens the gallery. **Automatic** picks one for you, or you can use any
  image from your PC (`.png`, `.jpg`, `.ico`, `.exe`). Turn off "Show text" for a big icon.
- **▶ Test on PC** runs the action right away, without the CYD.
- Changes are saved and sent to the CYD by themselves. **Ctrl+Z** undoes, **Ctrl+Y** redoes.
- Closing the window keeps the app running in the **Windows tray**, where it keeps serving
  the CYD. Right-click the tray icon and pick **Quit** to close it for good.

`streamdeck.py` is the same app without the window. Use one or the other, not both
at once: only one program can use the USB port at a time.

### Start with Windows

`start.bat` starts the editor hidden in the tray. Press `Win+R`, type `shell:startup` and
put a **shortcut** to `start.bat` in that folder. The log goes to `pc/streamdeck.log`.

## 3. `pc/config.json`

The editor manages this file, but you can edit it by hand too. Each page has a `name`
and up to 12 `buttons`, left to right and top to bottom. Use `null` for an empty slot,
and `\n` in a label for a line break.

| Action | Fields | Example |
|---|---|---|
| `media` | `key`: `play_pause`, `next`, `prev`, `stop`, `vol_up`, `vol_down`, `mute`. `repeat` (optional) | `{"label": "Vol +", "action": "media", "key": "vol_up", "repeat": 2}` |
| `mic_mute` | `muted_color` (optional) | `{"label": "MIC", "action": "mic_mute"}` |
| `open` | `target`: path of an .exe or .lnk, a website or a `steam://` link. `args` (optional) | `{"label": "CS2", "action": "open", "target": "steam://rungameid/730"}` |
| `hotkey` | `keys`: a combination such as `ctrl+shift+m`, `alt+f4`, `f13` | `{"label": "Discord mute", "action": "hotkey", "keys": "ctrl+shift+m"}` |
| `page` | `page`: page number (starts at 0) | `{"label": "Games >", "action": "page", "page": 1}` |
| `autoclick` | `mode`: `toggle` (until pressed again) or `count`. `count`, `cps` (clicks per second), `mouse`: `left`/`right`/`middle`, `delay` (seconds), `position`: `[x, y]` (optional, otherwise wherever the mouse is), `running_label`, `running_color` | `{"label": "Clicker", "action": "autoclick", "mode": "count", "count": 100, "cps": 20}` |
| `text` | `text`, `enter`: press Enter at the end. Stored as is: not for passwords | `{"label": "Email", "action": "text", "text": "me@example.com"}` |
| `system` | `command`: `lock`, `sleep`, `display_off`, `snip`, `desktop`, `taskview`, `taskmgr` | `{"label": "Lock", "action": "system", "command": "lock"}` |
| `audio_out` | `devices`: IDs to choose from (optional, otherwise all) | `{"label": "Output", "action": "audio_out"}` |
| `timer` | `seconds` | `{"label": "Tea", "action": "timer", "seconds": 180}` |
| `multi` | `steps`: list of actions, each with an optional `wait` in seconds before it | `{"label": "Play", "action": "multi", "steps": [{"action": "open", "target": "discord://"}, {"wait": 5, "action": "open", "target": "steam://rungameid/730"}]}` |
| `info` | `info`: `now_playing`, `clock`, `cpu`, `ram`, `gpu`, `volume`. Touching it plays/pauses (now playing), mutes (volume) or opens the Task Manager (CPU/RAM/GPU) | `{"label": "Music", "action": "info", "info": "now_playing"}` |

Any button can also have `"hold": { ...another action... }`.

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

The ready-made pages have a `type` instead of buttons: `player`, `mixer` or `monitor`:

```json
{ "name": "Mixer", "type": "mixer", "buttons": [] }
```

Top-level settings (all optional; times in seconds, 0 = never):

```json
"port": "auto",
"auto_switch": true,
"display": { "brightness": 100, "dim_after": 60, "off_after": 300, "dim_level": 25, "idle_clock": true }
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
Setup into `installer/dist/StreamDeckCYD-Setup-<version>.exe`. For a new release bump `APP_VERSION` in
`pc/streamdeck.py`, and if the firmware changed also `FW_VERSION` in `main.cpp` and
`FIRMWARE_VERSION` in `streamdeck.py`. Use `--pio <path>` if `pio` is not on the PATH, and
`--skip-firmware` to reuse the last firmware images.

## Touch calibration

If touches land in the wrong place, hold the page name at the top of the CYD (or anywhere on the
waiting screen) to open its settings and choose **Calibrate touch**. If the touch is too far off
for that, start it from the app: **⚙ Settings → Calibrate the touch screen**. It is stored on the
board and also fixes mirrored or swapped axes.

## Protocol

Text lines over USB serial at 460800 baud, with fields separated by `|`. The full list is at the top
of `firmware/src/main.cpp`. In short, the PC sends the layout (`R`, `P`, `B`, `E`), then only what
changes, and the board sends `D|page|button` when a button is tapped, `O|page|button` when it is
held and `S|page` when the page on screen changes. Each button refers to its icon by a hash: if the
board does not have it, it asks for it (`N|hash`) and the PC replies with `I|...` followed by the
RGB565 pixels and a checksum.

## Credits

The screen uses [Roboto](https://fonts.google.com/specimen/Roboto) (Apache License 2.0, see
`pc/fonts/LICENSE.txt`).
