"""One thread that owns every COM object of the app (pycaw volume/mic, WScript.Shell).

Why: Python's cyclic garbage collector runs in whatever thread happens to allocate
when it triggers. If it frees a comtypes object there (e.g. the one of the serial link),
Release() runs outside the apartment that created it and the process dies with an
access violation - no exception, the app just closes.

So:
  * all COM work goes through call(), which runs it in this thread;
  * only plain Python values (bool, float, str) come back out;
  * the automatic garbage collector is turned off and this thread runs gc.collect()
    every second instead, so leftover COM objects are always released here.
"""
import gc
import queue
import threading
from concurrent.futures import Future

_jobs = queue.Queue()
_thread = None
_lock = threading.Lock()


def _loop():
    try:
        import comtypes
        comtypes.CoInitialize()
    except Exception:
        pass
    while True:
        try:
            item = _jobs.get(timeout=1)
        except queue.Empty:
            item = None
        if item is not None:
            fut, fn, args = item
            try:
                fut.set_result(fn(*args))
            except BaseException as e:  # noqa: BLE001
                # a new exception without the traceback, whose frames hold COM objects
                fut.set_exception(RuntimeError(f"{type(e).__name__}: {e}"))
            del item, fut, fn, args
        gc.collect()


def start():
    """Starts the COM thread and moves garbage collection to it (idempotent)."""
    global _thread
    with _lock:
        if _thread is None:
            gc.disable()
            _thread = threading.Thread(target=_loop, daemon=True, name="com")
            _thread.start()


def call(fn, *args, timeout=15):
    """Runs fn(*args) in the COM thread and returns its (plain) result."""
    start()
    if threading.current_thread() is _thread:
        return fn(*args)
    fut = Future()
    _jobs.put((fut, fn, args))
    return fut.result(timeout)
