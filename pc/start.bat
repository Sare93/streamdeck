@echo off
rem Starts Stream Deck CYD hidden in the Windows tray (no console window).
rem Click the tray icon to open the editor.
cd /d "%~dp0"
start "" pythonw editor.py --minimized
