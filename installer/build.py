"""Builds the Windows installer: installer/dist/StreamDeckCYD-Setup-<version>.exe

Steps:
  1. compiles both firmware variants with PlatformIO
  2. merges each into a single flash image (pc/firmware/*.bin) for the in-app installer,
     and copies the app alone for the in-app update
  3. bundles the editor with PyInstaller (no Python needed on the target PC)
  4. wraps it into a setup wizard with Inno Setup

Usage (from the repo root or anywhere):
    python installer/build.py
    python installer/build.py --pio C:\\path\\to\\pio.exe --skip-firmware

Needs: pip install -r pc/requirements.txt pyinstaller esptool
       PlatformIO (pio) and Inno Setup 6 (ISCC.exe)
"""

import argparse
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PC = ROOT / "pc"
FW = ROOT / "firmware"
HERE = ROOT / "installer"
BUILD = HERE / "build"
DIST = HERE / "dist"
VARIANTS = ["cyd", "cyd2usb"]


def run(cmd, **kw):
    print(">", " ".join(str(c) for c in cmd), flush=True)
    subprocess.run([str(c) for c in cmd], check=True, **kw)


def find_iscc():
    for p in (Path(os.environ.get("LOCALAPPDATA", "")) / "Programs/Inno Setup 6/ISCC.exe",
              Path(r"C:\Program Files (x86)\Inno Setup 6\ISCC.exe"),
              Path(r"C:\Program Files\Inno Setup 6\ISCC.exe")):
        if p.exists():
            return p
    found = shutil.which("iscc")
    if found:
        return Path(found)
    sys.exit("Inno Setup 6 not found (winget install JRSoftware.InnoSetup)")


def app_version():
    m = re.search(r'APP_VERSION = "([^"]+)"', (PC / "streamdeck.py").read_text(encoding="utf-8"))
    return m.group(1)


def build_firmware(pio):
    out = PC / "firmware"
    out.mkdir(exist_ok=True)
    boot_app0 = Path.home() / ".platformio/packages/framework-arduinoespressif32/tools/partitions/boot_app0.bin"
    for env in VARIANTS:
        run([pio, "run", "-d", FW, "-e", env])
        b = FW / ".pio/build" / env
        run([sys.executable, "-m", "esptool", "--chip", "esp32", "merge-bin",
             "-o", out / f"streamdeck-{env}.bin", "--flash-mode", "dio", "--flash-size", "4MB",
             "0x1000", b / "bootloader.bin", "0x8000", b / "partitions.bin",
             "0xe000", boot_app0, "0x10000", b / "firmware.bin"])
        shutil.copy(b / "firmware.bin", out / f"app-{env}.bin")  # for updates over the normal link


def build_app():
    sys.path.insert(0, str(PC))
    import icons  # noqa: E402  (draws the logo)
    ico = BUILD / "streamdeck.ico"
    BUILD.mkdir(parents=True, exist_ok=True)
    icons.logo(256).save(ico, sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
    sep = os.pathsep
    run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--windowed",
         "--name", "StreamDeckCYD", "--icon", ico,
         "--distpath", BUILD / "app", "--workpath", BUILD / "work", "--specpath", BUILD,
         "--add-data", f"{PC / 'default_config.json'}{sep}.",
         "--add-data", f"{PC / 'firmware'}{sep}firmware",
         "--add-data", f"{PC / 'fonts'}{sep}fonts",
         "--collect-data", "sv_ttk",
         "--collect-data", "esptool",
         "--collect-submodules", "esptool",
         "--collect-submodules", "winrt",
         "--hidden-import", "pystray._win32",
         "--hidden-import", "flasher",
         "--paths", PC,
         PC / "editor.py"])
    return ico


def build_installer(ico, version):
    DIST.mkdir(exist_ok=True)
    run([find_iscc(), f"/DAppVersion={version}", f"/DAppDir={BUILD / 'app' / 'StreamDeckCYD'}",
         f"/DIconFile={ico}", f"/DOutDir={DIST}", HERE / "installer.iss"])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pio", default=shutil.which("pio") or "pio", help="PlatformIO executable")
    ap.add_argument("--firmware-only", action="store_true", help="only build pc/firmware/*.bin")
    ap.add_argument("--skip-firmware", action="store_true", help="reuse pc/firmware/*.bin")
    args = ap.parse_args()

    version = app_version()
    if not args.skip_firmware:
        build_firmware(args.pio)
    if args.firmware_only:
        return
    missing = [v for v in VARIANTS if not (PC / "firmware" / f"streamdeck-{v}.bin").exists()]
    if missing:
        sys.exit(f"missing firmware images for {missing}: run without --skip-firmware")
    ico = build_app()
    build_installer(ico, version)
    print(f"\nDone: {DIST / f'StreamDeckCYD-Setup-{version}.exe'}")


if __name__ == "__main__":
    main()
