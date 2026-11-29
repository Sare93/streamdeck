"""Creates the "Stream Deck CYD" shortcut on the Desktop and in the Start menu.

Usage: python create_shortcut.py
"""

import shutil
import sys
from pathlib import Path

from comtypes.client import CreateObject

import icons

HERE = Path(__file__).resolve().parent


def main():
    ico = HERE / "streamdeck.ico"
    icons.logo(256).save(ico, sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    if not pythonw.exists():
        pythonw = Path(shutil.which("pythonw") or sys.executable)

    shell = CreateObject("WScript.Shell", dynamic=True)
    for folder in (shell.SpecialFolders("Desktop"), shell.SpecialFolders("Programs")):
        lnk = shell.CreateShortcut(str(Path(folder) / "Stream Deck CYD.lnk"))
        lnk.TargetPath = str(pythonw)
        lnk.Arguments = f'"{HERE / "editor.py"}"'
        lnk.WorkingDirectory = str(HERE)
        lnk.IconLocation = f"{ico},0"
        lnk.Description = "Stream Deck CYD editor"
        lnk.Save()
        print("shortcut created in", folder)


if __name__ == "__main__":
    main()
