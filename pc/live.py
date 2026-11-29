"""Live information for buttons and the app in focus.

LiveInfo keeps these values fresh in background threads:
  - now playing (title, artist, album cover) from the Windows media session,
    which covers Spotify, browsers, YouTube, etc.
  - clock, CPU and RAM usage, GPU usage and temperature (NVIDIA), master volume

foreground_exe() / running_apps() tell which program is in focus, for the
automatic page switching.
"""

import asyncio
import ctypes
import ctypes.wintypes as wt
import io
import os
import shutil
import subprocess
import threading
import time

from PIL import Image

try:
    import psutil
except ImportError:
    psutil = None

try:
    from winrt.windows.media.control import \
        GlobalSystemMediaTransportControlsSessionManager as MediaManager
    from winrt.windows.storage.streams import Buffer, InputStreamOptions

    HAVE_MEDIA = True
except Exception:
    HAVE_MEDIA = False

INFO_TYPES = [
    ("now_playing", "Now playing (music / video)"),
    ("clock", "Clock"),
    ("cpu", "CPU usage"),
    ("ram", "RAM usage"),
    ("gpu", "GPU usage + temperature"),
    ("volume", "Volume"),
]
INFO_NAME = dict(INFO_TYPES)
INFO_LABEL = {"now_playing": "Music", "clock": "Clock", "cpu": "CPU", "ram": "RAM", "gpu": "GPU",
              "volume": "Volume"}
INFO_PRESS = {
    "now_playing": "Touch it to play / pause.",
    "clock": "Shows the time and the day. Touching it does nothing.",
    "cpu": "Touch it to open the Task Manager.",
    "ram": "Touch it to open the Task Manager.",
    "gpu": "Shows usage and temperature (NVIDIA cards). Touch it to open the Task Manager.",
    "volume": "Touch it to mute / unmute the PC.",
}

CREATE_NO_WINDOW = 0x08000000


class LiveInfo:
    def __init__(self):
        self.cpu = None
        self.ram = None
        self.gpu = None
        self.gpu_temp = None
        self.volume = None
        self.vol_muted = False
        self.media = None  # {"title", "artist", "playing", "art"} or None
        self._stop = threading.Event()
        threading.Thread(target=self._stats_loop, daemon=True, name="live-stats").start()
        if HAVE_MEDIA:
            threading.Thread(target=lambda: asyncio.run(self._media_loop()), daemon=True,
                             name="live-media").start()

    def stop(self):
        self._stop.set()

    # ---- what a button shows

    def view(self, kind):
        """(label, meter 0..100 or None, album cover or None) for an info button."""
        if kind == "now_playing":
            m = self.media
            if not m or not (m["title"] or m["artist"]):
                return "Nothing\nplaying", None, None
            return m["title"] or m["artist"], None, m["art"]
        if kind == "clock":
            return time.strftime("%H:%M") + "\n" + time.strftime("%a %d"), None, None
        if kind == "cpu":
            return self._pct("CPU", self.cpu)
        if kind == "ram":
            return self._pct("RAM", self.ram)
        if kind == "gpu":
            if self.gpu is None:
                return "GPU\nn/a", None, None
            temp = f" {self.gpu_temp:.0f}C" if self.gpu_temp is not None else ""
            return f"GPU\n{self.gpu:.0f}%{temp}", int(self.gpu), None
        if kind == "volume":
            if self.volume is None:
                return "Vol\nn/a", None, None
            if self.vol_muted:
                return "Vol\nmuted", 0, None
            return self._pct("Vol", self.volume)
        return "?", None, None

    @staticmethod
    def _pct(name, value):
        if value is None:
            return f"{name}\n...", None, None
        return f"{name}\n{value:.0f}%", int(value), None

    # ---- background updates

    def _stats_loop(self):
        try:  # pycaw (volume) uses COM
            import comtypes
            comtypes.CoInitialize()
        except Exception:
            pass
        nvsmi = shutil.which("nvidia-smi")
        last_gpu = 0.0
        if psutil:
            psutil.cpu_percent(None)
        while not self._stop.wait(1):
            if psutil:
                self.cpu = psutil.cpu_percent(None)
                self.ram = psutil.virtual_memory().percent
            self._read_volume()
            if nvsmi and time.time() - last_gpu > 3:
                last_gpu = time.time()
                self._read_gpu(nvsmi)

    def _read_volume(self):
        # Keep one endpoint object for the life of this thread: creating one every
        # second leaves COM objects to be released later from other threads.
        try:
            if getattr(self, "_vol", None) is None:
                from pycaw.pycaw import AudioUtilities
                self._spk = AudioUtilities.GetSpeakers()
                self._vol = self._spk.EndpointVolume
            self.volume = self._vol.GetMasterVolumeLevelScalar() * 100
            self.vol_muted = bool(self._vol.GetMute())
        except Exception:
            self.volume = None
            self._vol = None  # output device changed: get it again next time

    def _read_gpu(self, nvsmi):
        try:
            out = subprocess.run([nvsmi, "--query-gpu=utilization.gpu,temperature.gpu",
                                  "--format=csv,noheader,nounits"], capture_output=True, text=True,
                                 timeout=4, creationflags=CREATE_NO_WINDOW).stdout
            util, temp = [float(x) for x in out.splitlines()[0].split(",")[:2]]
            self.gpu, self.gpu_temp = util, temp
        except Exception:
            self.gpu = None

    async def _media_loop(self):
        try:
            mgr = await MediaManager.request_async()
        except Exception:
            return
        last_key = None
        art = None
        while not self._stop.is_set():
            try:
                s = mgr.get_current_session()
                if s is None:
                    self.media = None
                    last_key = None
                else:
                    props = await s.try_get_media_properties_async()
                    key = (props.title, props.artist)
                    if key != last_key:
                        art = await self._read_cover(props.thumbnail)
                        last_key = key
                    self.media = {"title": props.title or "", "artist": props.artist or "",
                                  "playing": s.get_playback_info().playback_status == 4, "art": art}
            except Exception:
                pass
            await asyncio.sleep(1)

    @staticmethod
    async def _read_cover(thumb):
        if thumb is None:
            return None
        try:
            stream = await thumb.open_read_async()
            buf = Buffer(stream.size)
            await stream.read_async(buf, buf.capacity, InputStreamOptions.READ_AHEAD)
            img = Image.open(io.BytesIO(bytes(buf))).convert("RGBA")
            side = min(img.size)  # square crop from the center
            left, top = (img.width - side) // 2, (img.height - side) // 2
            return img.crop((left, top, left + side, top + side))
        except Exception:
            return None


def press_info(kind, tap, media_keys):
    """What touching an info button does."""
    if kind == "now_playing":
        tap(media_keys["play_pause"])
    elif kind == "volume":
        tap(media_keys["mute"])
    elif kind in ("cpu", "ram", "gpu"):
        subprocess.Popen(["taskmgr.exe"])


# ---------------------------------------------------------------- app in focus

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_user32.GetForegroundWindow.restype = wt.HWND
_user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
_user32.IsWindowVisible.argtypes = [wt.HWND]
_user32.GetWindowTextLengthW.argtypes = [wt.HWND]
_user32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
_user32.GetWindowLongW.argtypes = [wt.HWND, ctypes.c_int]
_kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
_kernel32.OpenProcess.restype = wt.HANDLE
_kernel32.QueryFullProcessImageNameW.argtypes = [wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)]
_kernel32.CloseHandle.argtypes = [wt.HANDLE]
_ENUM_PROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)


def _exe_of_window(hwnd):
    pid = wt.DWORD()
    _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    h = _kernel32.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return None
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wt.DWORD(1024)
        if _kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return buf.value
        return None
    finally:
        _kernel32.CloseHandle(h)


def foreground_exe():
    """File name of the program in focus, lowercase (e.g. 'cs2.exe'), or None."""
    hwnd = _user32.GetForegroundWindow()
    if not hwnd:
        return None
    path = _exe_of_window(hwnd)
    return os.path.basename(path).lower() if path else None


def running_apps():
    """Programs with a visible window: [(window title, full exe path)], one per exe."""
    found = {}
    me = os.getpid()

    def cb(hwnd, _):
        if not _user32.IsWindowVisible(hwnd) or _user32.GetWindowLongW(hwnd, -20) & 0x80:  # tool window
            return True
        n = _user32.GetWindowTextLengthW(hwnd)
        if n == 0:
            return True
        title = ctypes.create_unicode_buffer(n + 1)
        _user32.GetWindowTextW(hwnd, title, n + 1)
        pid = wt.DWORD()
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value == me:
            return True
        path = _exe_of_window(hwnd)
        if path and path.lower() not in found:
            found[path.lower()] = (title.value, path)
        return True

    _user32.EnumWindows(_ENUM_PROC(cb), 0)
    skip = ("explorer.exe", "textinputhost.exe", "applicationframehost.exe", "systemsettings.exe")
    apps = [v for k, v in found.items() if os.path.basename(k) not in skip]
    return sorted(apps, key=lambda a: os.path.basename(a[1]).lower())
