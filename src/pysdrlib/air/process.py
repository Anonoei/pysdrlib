"""The air in a process of its own (`pysdrlib air NAME`): what mixes the transmit channels for every receiver of a wall-clock
air, so no transmitter or receiver ever waits for it, and it never waits for them.

A receiver registers over a local socket (its frequency, rate, where it is, its reference, the air's link settings); the
process mixes what it hears, a block at a time, with the code a receiver would, and publishes that to a shared-memory ring
of its own, which the receiver reads. Transmitters are unchanged: they write their own rings. Without a process, or on the
samples clock, a receiver mixes for itself; one whose process stops goes on mixing for itself too.

The requests and replies are JSON, and what says where the process is (its `.proc` and `.key` files) is believed only in a
shm directory no one else can write to (`pysdrlib.shm.stream`).
"""
import importlib
import json
import os
import secrets
import signal
import threading
import time
from multiprocessing.connection import Client, Listener
from pathlib import Path

import numpy as np

from .. import err, logger, warn
from . import settings
from .air import Air
from .channel import RxChannel, read_ring

_log = logger.new("air")
LINK = ("loss_db", "delay", "delay_rate", "doppler", "doppler_rate", "phase", "noise", "seed", "path_loss")
RX_PREFIX = "airrx-"   # the streams of what each receiver hears (the air's transmit channels are `air-`)


def _paths(air):
    from ..shm.stream import stream_dir
    d = stream_dir(air.directory)
    return d, d / f"air-{air.name}.proc", d / f"air-{air.name}.key"


def running(air):
    """What the air process of `air` says of itself ({"pid", "address", "family"}), or None if there is none running (or
    the directory it would be in is one others can write to: nothing there is believed)"""
    from ..shm.stream import alive, trusted
    directory, path, _ = _paths(air)
    if not trusted(directory):
        return None
    try:
        info = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return info if isinstance(info, dict) and alive(info.get("pid")) else None


def _send(conn, msg: dict):
    """A request or reply, as JSON: never pickle, which would run whatever the other end made of it"""
    conn.send_bytes(json.dumps(msg, default=lambda o: o.tolist()).encode())   # (default: numpy scalars and arrays)


def _place(session, msg):
    session.rx.place(msg["position"], msg.get("velocity"))
    return {}


def _reference(session, msg):
    session.rx.set_reference(msg["ppm"], msg["phase_noise"])
    return {}


def _link_to(session, msg):
    session.link = msg["link"]
    return {}


def _ignore(session, msg):
    session.rx.ignore(msg["name"])
    return {}


# what a receiver may ask of its session: (session, the message) -> the reply
_REQUESTS = {"open": lambda session, msg: session.start(msg), "update": lambda session, msg: session.start(msg),
             "place": _place, "reference": _reference, "link": _link_to, "ignore": _ignore}


def _recv(conn) -> dict:
    msg = json.loads(conn.recv_bytes(settings.process.MAX_MESSAGE))
    if not isinstance(msg, dict):
        raise ValueError("a message is an object")
    return msg


def _link(air) -> dict:
    return {k: getattr(air, k) for k in LINK}


class _Session:
    """One receiver of the air, as the air process has it"""
    def __init__(self, server, conn, number):
        self.server, self.conn, self.number = server, conn, number
        self.rx = self.stream = self.air = None
        self.lock = threading.Lock()   # held while a block is made, and while a request changes the session
        self.busy = False              # a worker has it
        self.base = self.next = 0   # the receiver's first sample in `stream`, and the next one to make
        self.freq = self.rate = 0.0
        self.t_first = 0.0
        self.link = {}
        self.dead = False
        self.generation = 0

    def start(self, msg):
        """(Re)start at the receiver's sample `first`, which is at `t_first`, with a frequency and a rate"""
        from ..shm.stream import ShmStream
        air = self.server.air
        self.link = msg["link"]
        if self.rx is None:   # (an Air of its own: the receiver's link settings are its own, and it lists the directory itself)
            self.air = Air(air.name, air.directory, latency=air.latency, poll=air.poll, lead=air.lead, channel=air.channel, process=False)
            self.rx = self.air.rx_channel(msg["position"], msg["velocity"], msg["ppm"], msg["phase_noise"], msg["seed"])
        old, self.stream = self.stream, None
        self.freq, self.rate = float(msg["freq"]), float(msg["rate"])
        self.base = self.next = int(msg["first"])
        self.t_first = float(msg["t_first"])
        self.rx.anchor(self.t_first, self.base)
        for ignored in msg.get("ignore", ()):
            self.rx.ignore(ignored)
        self.generation += 1
        name = f"{RX_PREFIX}{air.name}.{os.getpid()}-{self.number}-{self.generation}"
        self.stream = ShmStream(name, self.rate, self.freq, capacity=msg.get("capacity"), directory=air.directory, clock="wall")
        if old is not None:
            old.close()
        return {"stream": name, "base": self.base, "segment": self.stream.writer.name}

    def scale(self):
        return self.rx.osc.scale

    def time_of(self, index):
        return self.t_first + (index - self.base) / (self.rate * self.scale())

    def due(self, block):
        """When the next block can be made: its last sample, and a moment for what was just written to be there"""
        return self.time_of(self.next + block) + settings.process.CUSHION

    def close(self):
        self.dead = True
        for thing in (self.stream, self.rx):
            try:
                thing and thing.close()
            except Exception:
                pass


class AirProcess:
    """Mixes the air `name` for the receivers that register with it. `run()` until stopped. channel: the air's per-pair channel
    factory (see `Air`): a callable, or "module:name" (a client's own can't be sent, so it is named here)"""
    def __init__(self, name="sim", directory=None, latency=0.1, poll=0.002, lead=None, channel=None):
        if isinstance(channel, str):
            module, _, attr = channel.partition(":")
            channel = getattr(importlib.import_module(module), attr)
        self.air = Air(name, directory, latency=latency, poll=poll, lead=lead, channel=channel, process=False)
        self.sessions = {}
        self._lock = threading.Lock()   # the sessions dict only
        self._pool = None
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._count = 0
        self.listener = None

    def run(self):
        from ..shm.stream import secure
        directory, info, keyfile = _paths(self.air)
        secure(directory)
        if running(self.air):
            raise RuntimeError(f"the air {self.air.name!r} has a process already (pid {running(self.air)['pid']})")
        key = secrets.token_bytes(16)
        fd = os.open(keyfile, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(key)
        if os.name == "posix":
            family, address = "AF_UNIX", str(directory / f"air-{self.air.name}.sock")
            Path(address).unlink(missing_ok=True)
        else:
            family, address = "AF_PIPE", rf"\\.\pipe\pysdrlib-air-{self.air.name}-{os.getpid()}"
        self.listener = Listener(address, family, authkey=key)
        info.write_text(json.dumps({"pid": os.getpid(), "address": address, "family": family, "name": self.air.name}))
        threading.Thread(target=self._accept, name="pysdrlib-air-accept", daemon=True).start()
        _log.info("air %s: process %d, %s", self.air.name, os.getpid(), address)
        try:
            self._mix()
        finally:
            self.stop()
            for p in (info, keyfile):
                p.unlink(missing_ok=True)
            if family == "AF_UNIX":
                Path(address).unlink(missing_ok=True)

    def stop(self):
        self._stop.set()
        self._wake.set()
        if self.listener is not None:
            try:
                self.listener.close()
            except Exception:
                pass
            self.listener = None
        with self._lock:
            sessions, self.sessions = list(self.sessions.values()), {}
        for s in sessions:
            with s.lock:
                s.close()

    def _accept(self):
        while not self._stop.is_set():
            try:
                conn = self.listener.accept()
            except Exception:
                if self._stop.is_set():
                    return
                continue   # (a client that failed to authenticate)
            with self._lock:
                self._count += 1
                session = _Session(self, conn, self._count)
                self.sessions[self._count] = session
            threading.Thread(target=self._serve, args=(session,), name="pysdrlib-air-session", daemon=True).start()

    def _serve(self, session):
        """A receiver's requests, until it goes"""
        try:
            while True:
                msg = _recv(session.conn)
                what = msg.get("op")
                handler = _REQUESTS.get(what)
                with session.lock:
                    reply = handler(session, msg) if handler else {"error": f"unknown request {what!r}"}
                _send(session.conn, reply)
                self._wake.set()
        except (EOFError, OSError):
            pass
        except Exception as exc:
            _log.warning("air %s: a receiver's session ended: %s: %s", self.air.name, type(exc).__name__, exc)
        finally:
            with self._lock:
                self.sessions.pop(session.number, None)
            with session.lock:
                session.close()
            try:
                session.conn.close()
            except Exception:
                pass

    def _mix(self):
        """Hand each receiver's signal to a worker as it falls due: they run at once, as the mixing lets go of the GIL"""
        from concurrent.futures import ThreadPoolExecutor
        self._pool = ThreadPoolExecutor(max_workers=min(32, os.cpu_count() or 4), thread_name_prefix="pysdrlib-air-mix")
        try:
            while not self._stop.is_set():
                soonest = time.time() + settings.process.IDLE
                for s in self.sessions_now():
                    if s.busy or s.stream is None or s.dead:
                        continue
                    block = max(16, int(s.rate * settings.process.BLOCK)) if s.rate else 16
                    due = s.due(block)
                    if time.time() >= due:
                        s.busy = True
                        self._pool.submit(self._work, s, block)
                    else:
                        soonest = min(soonest, due)
                wait = soonest - time.time()
                if wait > 0:
                    self._wake.wait(wait)
                    self._wake.clear()
        finally:
            self._pool.shutdown(wait=False, cancel_futures=True)

    def _work(self, s, block):
        """Make the blocks of one receiver that are due, for as long as a slice (a receiver that is behind doesn't keep the rest)"""
        began = time.time()
        try:
            while not self._stop.is_set() and time.time() - began < settings.process.SLICE:
                with s.lock:
                    if s.stream is None or s.dead or time.time() < s.due(block):
                        break
                    for k, v in s.link.items():
                        setattr(s.air, k, v)
                    try:
                        x = s.rx.receive(s.next, block, s.freq, s.rate, "wall")
                        s.stream.publish(x, s.next - s.base, wall_time=s.time_of(s.next))
                    except Exception as exc:   # (a receiver's ring gone with it)
                        _log.debug("air %s: %s: %s", self.air.name, type(exc).__name__, exc)
                        s.dead = True
                        break
                    s.next += block
        finally:
            s.busy = False
            self._wake.set()

    def sessions_now(self):
        with self._lock:
            return list(self.sessions.values())


def serve(name="sim", directory=None, **kwargs):
    """Run the air process of `name` in this process, until SIGINT or SIGTERM (what `pysdrlib air NAME` does)"""
    proc = AirProcess(name, directory, **kwargs)
    for sig in (signal.SIGINT, signal.SIGTERM):
        # on a thread of its own: the handler runs on the main thread, which may hold a lock `stop` takes
        signal.signal(sig, lambda *_: threading.Thread(target=proc.stop, name="pysdrlib-air-stop").start())
    proc.run()


class RemoteRx(RxChannel):
    """A receive channel whose mixing is done by the air's process: it registers, then reads what the process made for it.
    Should the process stop, it mixes for itself from then on (with a warning), as without one.

    `receive` is the delivery thread's; `place`, `set_reference` and `ignore` may come from any"""
    def __init__(self, air, info, position, velocity, ppm, phase_noise, seed):
        super().__init__(air, position, velocity, ppm, phase_noise, seed)
        key = _paths(air)[2].read_bytes()
        self._conn = Client(info["address"], info["family"], authkey=key)
        self._lock = threading.RLock()   # a request and its reply, and what has been told to the process
        self._reader = None
        self._key = None
        self._late = False
        self._gone = False               # the process is gone: mixed here
        self._seed = seed

    def anchor(self, t0, first=0):
        super().anchor(t0, first)
        self._key = None   # the process is told at the next block, though the frequency and rate may be the same

    def _fall_back(self, why):
        if not self._gone:
            self._gone = True
            warn.Dropped(f"the air process for {self.air.name} is gone ({why}): this receiver mixes for itself from here on")

    def _ask(self, **msg):
        """The process's reply to a request, or None when it is gone"""
        with self._lock:
            if self._gone:
                return None
            try:
                _send(self._conn, msg)
                reply = _recv(self._conn)
            except (OSError, EOFError, ValueError) as exc:
                self._fall_back(f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__)
                return None
        if "error" in reply:
            raise err.NoDevice(f"the air process: {reply['error']}")
        return reply

    def _hung_up(self) -> bool:
        """The process has closed the connection (it sends nothing unasked, so anything to read is its end)"""
        with self._lock:
            try:
                return self._conn.poll(0)
            except (OSError, EOFError, ValueError):
                return True

    def _session(self, first, t_first, freq, rate, op):
        from ..shm.ring import ShmReader
        if self.air.channel is not None:
            raise ValueError("an Air's channel= is not sent to the air process: give it `pysdrlib air NAME --channel module:name`")
        with self._lock:
            reply = self._ask(op=op, freq=freq, rate=rate, first=first, t_first=t_first, link=_link(self.air),
                              position=tuple(self.position), velocity=tuple(self.velocity), ppm=self.osc.ppm,
                              phase_noise=self.osc.phase_noise, seed=self._seed, ignore=sorted(self._ignore))
            if reply is None:
                return
            if self._reader is not None:
                self._reader.close()
                self._reader = None
            try:
                self._reader = ShmReader(reply["segment"])
            except (OSError, ValueError) as exc:   # (it ended as it answered)
                self._fall_back(f"{type(exc).__name__}: {exc}")
                return
            self._base = reply["base"]
            self._key = (freq, rate)
            self._link_sent = _link(self.air)

    def receive(self, first, n, freq, rate, clock):
        if self._gone:
            return super().receive(first, n, freq, rate, clock)
        rate_actual = float(rate) * self.osc.scale
        elapsed = self._elapsed(first, rate_actual)
        self._now = elapsed
        if self._key != (freq, rate):
            self._session(first, self._t0 + elapsed, freq, rate, "open" if self._reader is None else "update")
        elif self._link_sent != _link(self.air):
            self._ask(op="link", link=_link(self.air))
            self._link_sent = _link(self.air)
        if self._gone:
            return super().receive(first, n, freq, rate, clock)
        idx = first - self._base
        deadline = time.monotonic() + settings.process.WAIT
        while self._reader.head < idx + n and time.monotonic() < deadline:
            if self._reader.closed:
                break
            time.sleep(0.0002)
        if self._reader.head < idx + n:
            if self._reader.closed or self._hung_up():
                self._fall_back("it stopped")
                return super().receive(first, n, freq, rate, clock)
            if not self._late:
                self._late = True
                warn.Dropped(f"the air process for {self.air.name} is late: it has not made what this receiver hears yet")
        return read_ring(self._reader, idx, idx + n)

    def place(self, position, velocity=None):
        with self._lock:
            super().place(position, velocity)
            if self._reader is not None:
                self._ask(op="place", position=tuple(self.position), velocity=None if velocity is None else tuple(self.velocity))

    def set_reference(self, ppm, phase_noise=None):
        with self._lock:
            super().set_reference(ppm, phase_noise)
            if self._reader is not None:
                self._ask(op="reference", ppm=ppm, phase_noise=phase_noise)

    def ignore(self, name):
        with self._lock:
            super().ignore(name)
            if self._reader is not None:   # (before the first block there is no session: it is told when there is)
                self._ask(op="ignore", name=name)

    def close(self):
        try:
            self._conn.close()
        except Exception:
            pass
        if self._reader is not None:
            self._reader.close()
            self._reader = None
        super().close()
