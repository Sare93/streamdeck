"""Windows audio: microphone, master volume, volume per program and output devices.

Every function here runs its COM work in the COM thread (see comthread.py) and
returns plain Python values.
"""

import os
import re
import time

import comthread

try:
    from comtypes import CLSCTX_ALL
    from pycaw.constants import DEVICE_STATE, EDataFlow, ERole
    from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume

    HAVE_PYCAW = True
except Exception:  # optional: without pycaw there is no mic, mixer or output switching
    HAVE_PYCAW = False

REFRESH = 20  # s: get the default devices again, in case they changed
MASTER = "master"

# Only touched in the COM thread
_mic = {"at": 0.0, "vol": None}
_spk = {"at": 0.0, "vol": None}
_sessions = {}  # key (exe name) -> [ISimpleAudioVolume, ...] of the last list


def _endpoint(cache, getter, what):
    if cache["vol"] is None or time.time() - cache["at"] > REFRESH:
        cache["vol"] = None
        if not HAVE_PYCAW:
            raise RuntimeError("install pycaw: pip install -r requirements.txt")
        dev = getter()
        if dev is None:
            raise RuntimeError(f"no {what} found")
        vol = getattr(dev, "EndpointVolume", None)
        if vol is None:  # a raw device: older pycaw, and GetMicrophone()
            # QueryInterface, not ctypes.cast: a cast pointer shares the reference and both release it
            vol = dev.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None).QueryInterface(IAudioEndpointVolume)
        cache.update(at=time.time(), vol=vol)
    return cache["vol"]


def _use(cache, getter, what, fn):
    """Runs fn(endpoint volume); forgets the endpoint if it fails (device unplugged)."""
    try:
        return fn(_endpoint(cache, getter, what))
    except Exception:
        cache["vol"] = None
        raise


def _with_mic(fn):
    return comthread.call(_use, _mic, lambda: AudioUtilities.GetMicrophone(), "microphone", fn)


def _with_speakers(fn):
    return comthread.call(_use, _spk, lambda: AudioUtilities.GetSpeakers(), "output device", fn)


# ---------------------------------------------------------------- microphone

def mic_is_muted():
    try:
        return _with_mic(lambda v: bool(v.GetMute()))
    except Exception:
        return None


def mic_toggle():
    _with_mic(lambda v: v.SetMute(0 if v.GetMute() else 1, None) and None)


# ---------------------------------------------------------------- master volume and programs

def master():
    """(volume 0..100, muted) of the default output, or None."""
    try:
        return _with_speakers(lambda v: (v.GetMasterVolumeLevelScalar() * 100, bool(v.GetMute())))
    except Exception:
        return None


def _nice_name(exe):
    stem = os.path.splitext(exe)[0]
    return stem if any(c.isupper() for c in stem) else stem.capitalize()


def _list_sessions():
    found = {}
    _sessions.clear()
    for s in AudioUtilities.GetAllSessions():
        try:
            state = s.State
            proc = s.Process
            if state == 2 or proc is None:  # expired, or the Windows system sounds
                continue
            exe = proc.name()
            key = exe.lower()
            vol = s.SimpleAudioVolume
            pct, muted = vol.GetMasterVolume() * 100, bool(vol.GetMute())
            try:
                path = proc.exe()
            except Exception:
                path = ""
        except Exception:
            continue  # the program just closed, or is protected
        _sessions.setdefault(key, []).append(vol)
        old = found.get(key)
        if old is None:
            found[key] = {"key": key, "name": _nice_name(exe), "path": path, "pct": pct,
                          "muted": muted, "active": state == 1}
        elif state == 1 and not old["active"]:
            old.update(pct=pct, muted=muted, active=True)
    return list(found.values())


def programs():
    """Programs with sound: [{"key", "name", "path", "pct", "muted", "active"}]."""
    if not HAVE_PYCAW:
        return []
    try:
        return comthread.call(_list_sessions)
    except Exception:
        return []


def set_volume(key, pct):
    pct = max(0, min(100, pct)) / 100

    def work():
        for v in _sessions.get(key, []):
            v.SetMasterVolume(pct, None)
    if key == MASTER:
        _with_speakers(lambda v: v.SetMasterVolumeLevelScalar(pct, None) and None)
    else:
        comthread.call(work)


def toggle_mute(key):
    def work():
        vols = _sessions.get(key, [])
        if vols:
            mute = 0 if vols[0].GetMute() else 1
            for v in vols:
                v.SetMute(mute, None)
    if key == MASTER:
        _with_speakers(lambda v: v.SetMute(0 if v.GetMute() else 1, None) and None)
    else:
        comthread.call(work)


# ---------------------------------------------------------------- output devices

def _outputs():
    cur = AudioUtilities.GetSpeakers()
    cur_id = cur.id if cur else None
    devs = AudioUtilities.GetAllDevices(EDataFlow.eRender.value, DEVICE_STATE.ACTIVE.value)
    return [(d.id, str(d.FriendlyName or "?"), d.id == cur_id) for d in devs]


def outputs():
    """Active output devices: [(id, name, is_default)]."""
    try:
        return comthread.call(_outputs) if HAVE_PYCAW else []
    except Exception:
        return []


def short_name(name):
    """'VG270 V (NVIDIA High Definition Audio)' -> 'VG270 V', but
    'Speakers (Logitech G560)' -> 'Logitech G560': the generic word says nothing."""
    first, _, rest = name.partition(" (")
    generic = re.match(r"(\d+- )?(speakers?|headphones?|headset|alto-falantes?|fones?|digital|realtek)", first, re.I)
    return (rest.rstrip(")") if generic and rest else first).strip() or name


def next_output(allowed=None):
    """Makes the next device the default output. allowed = list of ids (None = all). Returns its name."""
    devs = outputs()
    ring = [d for d in devs if not allowed or d[0] in allowed]
    if not ring:
        raise RuntimeError("no output device available")
    pos = next((i for i, d in enumerate(ring) if d[2]), -1)
    new = ring[(pos + 1) % len(ring)]

    def work():
        AudioUtilities.SetDefaultDevice(new[0], [ERole.eConsole, ERole.eMultimedia, ERole.eCommunications])
        _spk["vol"] = None
    comthread.call(work)
    return new[1]
