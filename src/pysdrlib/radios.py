"""`RadioBrowser`: the radios that can be opened now, kept up to date, for a program that shows them to pick from

    with pysdrlib.RadioBrowser(on_change=show, servers=["radiohost"]) as radios:
        for r in radios.list():                  # who is there now, without waiting
            print(r.describe())

`on_change(radios, changes)` is called when a radio comes, goes or changes (`changes`: [(what, Radio)], what "attached", "detached"
or "changed": its state, who controls it, whether it receives...), on the browser's own thread. It looks with `discover`, every
`settings.radios.INTERVAL` seconds, and at once when the system says a USB device came or went (Linux, where it can be told:
a container is not told, so there it is the interval). A server that does not answer keeps its radios for `settings.radios.MISSES`
looks. A radio is the same one by its `target`."""
import os
import select
import socket
import threading
import time

from . import logger, settings, targets

__all__ = ["RadioBrowser", "UsbEvents"]

_NETLINK_KOBJECT_UEVENT = 15


def _usb_socket(log=None):
    """A socket that is readable when the kernel says a device came or went (Linux; None where it can't be told)"""
    if not hasattr(socket, "AF_NETLINK"):
        return None
    try:
        sock = socket.socket(socket.AF_NETLINK, socket.SOCK_DGRAM, _NETLINK_KOBJECT_UEVENT)
        sock.bind((0, 1))   # (the kernel's own group: no udev, no root)
        sock.setblocking(False)
        return sock
    except (OSError, AttributeError):
        if log is not None:
            log.debug("the system's USB messages cannot be listened to here")
        return None


def _usb_said(sock) -> bool:
    """Read what the kernel said on `sock`: whether any of it was about a USB device"""
    said = False
    while sock is not None:
        try:
            msg = sock.recv(8192, socket.MSG_DONTWAIT)
        except (BlockingIOError, OSError):
            break
        said = said or b"SUBSYSTEM=usb" in msg
    return said


class UsbEvents:
    """The system's word that a USB device came or went, where it can be told (Linux outside a container): `wait(seconds)` returns True
    when one did (after the burst of messages a plug makes is over), False when the time passed or `stop` was set. `listening` says
    whether it can hear them at all; where it can't, `wait` is a plain wait (a program looks on a timer then)"""
    def __init__(self):
        self._sock = _usb_socket()
        self.listening = self._sock is not None

    def wait(self, seconds, stop=None) -> bool:
        end = time.monotonic() + max(0.0, float(seconds))
        while True:
            left = end - time.monotonic()
            if (stop is not None and stop.is_set()) or left <= 0:
                return False
            if self._sock is None:
                if stop is not None:
                    stop.wait(left)
                else:
                    time.sleep(left)
                return False
            ready, _, _ = select.select([self._sock], [], [], min(left, 0.25))
            if ready and _usb_said(self._sock):
                time.sleep(settings.radios.DEBOUNCE)   # (a radio is several messages)
                _usb_said(self._sock)
                return True

    def close(self):
        sock, self._sock = self._sock, None
        if sock is not None:
            sock.close()


class RadioBrowser:
    """The radios here (`local`) and on `servers` (addresses: see `pysdrlib.discover`; None: `$PYSDRLIB_SERVERS`), listed again as they
    come and go. interval: seconds between looks (None: `settings.radios.INTERVAL`). listen: look at once when the system says a USB
    device came or went, where it can say so. virtual: also simulated radios. Close it, or use it in a `with`, to stop looking"""
    def __init__(self, on_change=None, servers=None, local=True, interval=None, listen=True, virtual=False):
        self.log = logger.new("radios")
        self._on_change, self._servers, self._local, self._virtual = on_change, servers, local, virtual
        self._interval = settings.radios.INTERVAL if interval is None else float(interval)
        self._radios = {}        # {target: Radio}
        self._misses = {}        # {server: looks in a row it gave no answer}
        self._lock = threading.Lock()
        self._telling = threading.RLock()   # one `on_change` at a time
        self._closed = threading.Event()
        self._looked = threading.Event()    # set after each look
        self._wake_r, self._wake_w = socket.socketpair()
        self._uevents = self._listen_usb() if listen else None
        self.errors = []         # (server, exception) of the last look
        self._thread = threading.Thread(target=self._run, name="pysdrlib-radios", daemon=True)
        self._look()             # (the first listing is ready when this returns)
        self._thread.start()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def list(self) -> list:
        """The radios there are now (`Radio`s, as `discover` gives them), in the order they were found"""
        with self._lock:
            return list(self._radios.values())

    def refresh(self):
        """Look now, in place of waiting for the interval (returns when the look is done)"""
        self._looked.clear()
        self._wake()
        self._looked.wait(self._interval + settings.radios.TIMEOUT + 5.0)

    def close(self):
        """Stop looking (`list` keeps what was there)"""
        if self._closed.is_set():
            return
        self._closed.set()
        self._wake()
        if self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join()
        for sock in (self._wake_r, self._wake_w, self._uevents):
            if sock is not None:
                sock.close()

    # ------------------------------------------------------------------ looking
    def _wake(self):
        try:
            self._wake_w.send(b"x")
        except OSError:
            pass

    def _listen_usb(self):
        sock = _usb_socket(self.log)
        if sock is None:
            self.log.debug("looking every %.1f s", self._interval)
        return sock

    def _usb_changed(self) -> bool:
        """Whether the kernel said a USB device came or went since the last call"""
        return _usb_said(self._uevents)

    def _run(self):
        while not self._closed.is_set():
            socks = [self._wake_r] + ([self._uevents] if self._uevents is not None else [])
            ready, _, _ = select.select(socks, [], [], self._interval)
            if self._closed.is_set():
                return
            if self._wake_r in ready:
                try:
                    self._wake_r.recv(4096)
                except OSError:
                    pass
            elif self._uevents is not None and self._uevents in ready:
                if not self._usb_changed():
                    continue   # (not about USB: no look for it)
                time.sleep(settings.radios.DEBOUNCE)   # (a radio is several messages; its endpoints settle after them)
                self._usb_changed()
            self._look()

    def _look(self):
        errors = []
        try:
            found = targets.discover(servers=self._servers, local=self._local, virtual=self._virtual, errors=errors,
                                     timeout=settings.radios.TIMEOUT, quiet=True)
        except Exception as exc:   # (a look that fails is tried again at the next one)
            self.log.warning("looking for radios failed: %s", exc)
            self._looked.set()
            return
        self.errors = errors
        now = {r.target: r for r in found}
        silent = {str(s) for s, _ in errors}
        for server in set(self._misses) - silent:
            self._misses.pop(server)
        with self._lock:
            before = dict(self._radios)
        for server in silent:   # a server that did not answer keeps its radios for a few looks
            self._misses[server] = self._misses.get(server, 0) + 1
        for target, radio in before.items():
            if target not in now and radio.server is not None and self._misses.get(radio.server, settings.radios.MISSES) < settings.radios.MISSES:
                now[target] = radio
        changes = [("attached", r) for t, r in now.items() if t not in before]
        changes += [("detached", r) for t, r in before.items() if t not in now]
        changes += [("changed", r) for t, r in now.items() if t in before and r != before[t]]
        with self._lock:
            self._radios = now
        self._looked.set()
        if changes and self._on_change is not None:
            with self._telling:
                try:
                    self._on_change(list(now.values()), changes)
                except Exception:
                    self.log.exception("on_change failed")
