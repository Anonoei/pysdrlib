"""Closing what is open however the process ends: a registry of the open devices, closed at exit and on the signals that
would end the process without running exit handlers"""
import atexit
import os
import signal
import threading
import weakref

from . import settings

_OPEN = weakref.WeakKeyDictionary()    # open device -> the process that opened it (see `_close_open_devices`)
# signals that end a process without running its exit handlers (Ctrl+C raises `KeyboardInterrupt`, which does)
_SIGNALS = tuple(getattr(signal, name) for name in ("SIGTERM", "SIGHUP", "SIGBREAK") if hasattr(signal, name))


def _close_open_devices():
    """At exit: close the devices still open. A script that dies mid-stream otherwise leaves a radio streaming (some, as a
    USRP B210, then refuse to start again until reset), or a server holding one for it"""
    for dev, pid in list(_OPEN.items()):
        if pid != os.getpid():      # a forked child leaves its parent's devices alone
            continue
        try:
            if dev.state["open"]:
                dev.close()
        except Exception as exc:
            dev.log.warning("could not close at exit: %s", exc)

def _exit_on_signal(signum, frame):
    signal.signal(signum, signal.SIG_DFL)   # a second one ends the process, should closing hang
    if os.getpid() not in list(_OPEN.values()):   # nothing of this process's to close (it is all closed, or a forked
        signal.raise_signal(signum)               # child's parent's): as if there were no handler
        return
    here = threading.current_thread()
    if not any(t is not here and not t.daemon and t.is_alive() for t in threading.enumerate()):
        raise SystemExit(128 + signum)      # unwinds, and the exit handler closes
    # `SystemExit` would leave the process waiting for those threads, which no signal told to stop: close from another
    # thread (this one may hold a lock closing needs), then end as the signal would have
    threading.Thread(target=_close_and_end, args=(signum,), name="pysdrlib-exit", daemon=True).start()

def _close_and_end(signum):
    guard = threading.Timer(settings.lifetime.CLOSE_ON_SIGNAL, os.kill, (os.getpid(), signum))    # a radio slow to close holds up no more
    guard.daemon = True
    guard.start()
    _close_open_devices()
    os.kill(os.getpid(), signum)    # (its handler is the default again)

def opened(dev):
    """Note a device as open, so that it is closed however the process ends (short of SIGKILL, which nothing can catch)"""
    _OPEN[dev] = os.getpid()
    if threading.current_thread() is threading.main_thread():    # only it may set handlers
        for signum in _SIGNALS:
            if signal.getsignal(signum) == signal.SIG_DFL:      # a program's own handling is left alone
                signal.signal(signum, _exit_on_signal)

def closed(dev):
    """Forget a device that was closed"""
    _OPEN.pop(dev, None)

atexit.register(_close_open_devices)
