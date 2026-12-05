"""pysdrlib server: hosts hardware SDRs for remote clients.

    server = Server("tcp://0.0.0.0:5555", port_range=(6000, 6100))
    server.serve_forever()          # or server.start() ... server.stop()

The C2 socket (the address given to `Server`) manages lifecycle and ownership. Every hosted device
gets its own control socket and RX stream socket on separate ports, each served by its own
threads, so a slow call on one device never blocks another. See `protocol` for the wire format.

Ownership: a device has at most one controller (the holder of its token) and any number of viewers.
Viewers may subscribe to RX and call `get_*` methods. A controller that stops talking to the server
for `lease` seconds loses control (RX/TX are stopped, the device stays open and can be claimed).

Samples reach clients two ways. A client on another machine subscribes to the device's id and gets blocks of samples over
the socket. One on this machine can take them from shared memory instead (see `shm`), which costs the server one copy
of each block however many clients there are: it keeps a ring per streaming channel and tells subscribers when it has
written. The server only does the work of a way someone is using.
"""
import contextlib
import hmac
import inspect
import math
import os
import re
import secrets
import socket
import threading
import time

import zmq

from .. import devices
from .. import err
from .. import logger
from .. import choose
from . import frontends as frontends_mod
from . import protocol
from .. import shm
from .client import RemoteDevice

POLL_MS = 100
SHM_SECONDS = 0.25      # a shared-memory ring holds this much of the stream at the device's highest rate
IDLE_SLEEP = 0.002   # a pause after an error, so a failing device is not retried in a tight loop
BATCH_SECONDS = 0.002   # the stream is published in blocks of about this long (the latency a client sees, and no less)
MIN_BATCH = 1024        # ... but not smaller than this many samples
# The C2 thread answers everyone, so it never waits long on one device (a wedged radio can block a call for a minute):
CLOSE_WAIT = 1.0        # how long a close request waits for the device before replying anyway (well inside client timeouts)
STATUS_WAIT = 0.1       # how long `list` waits for a busy device before showing its last known status
MAX_WAIT = 0.01         # a block that has not filled by then is published as it is

_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]+")

def _clean(value, limit=80):
    """`value` as one line of printable text, for a log or a listing: a client's text may not forge a log line or send the
    terminal of whoever reads it an escape sequence"""
    return " ".join(_CONTROL.sub(" ", str(value)).split())[:limit]

def _program(name):
    """The program name a client gave, tidied for logs and `list` (None if it gave none)"""
    if name is None:
        return None
    return _clean(name) or None

# What a message on each socket may weigh (bytes): a larger one is refused by ZeroMQ, which drops the connection
MAX_REQUEST_BYTES = 1 << 20        # a JSON request on the C2 or a control socket
MAX_TX_BLOCK_BYTES = 4 << 20       # a block of samples to transmit (MAX_BLOCK_SAMPLES of complex64 is 1 MiB)
MAX_SUBSCRIPTION_BYTES = 128       # a subscription on the RX socket is a topic: a device id, with "shm:" before it

MAX_FIND_GAIN_SAMPLES = 1 << 22    # what each of `find_gain`'s reads (count, confirm, skip) may be through a server
MAX_CALL_SECONDS = 30.0            # the longest a read inside a remote call waits for samples
MAX_DEVICES = 32                   # devices one server hosts at once (each has three sockets and three threads)

# What a *client* may pass to a driver's constructor ("init") and its `open` ("open"), by driver; "*" for the rest. Nothing
# else goes through: a driver's arguments name hosts, files and device strings (tcpiq's host, file's path and tx_path,
# shm's directory, UHD's args), and a client of a server is not trusted with them. The operator opens those with `--open`,
# or allows one with `Server(client_args=...)` / `--allow-arg`.
_SIM_KEYS = ("realtime", "block_samples", "tone", "channels", "transmit", "tones", "noise", "bursts", "gain_ref",
             "retune_delay", "seed", "channel_db", "air")
CLIENT_ARGS = {
    "*": {"init": (), "open": ("serial", "serial_number", "index")},
    "sim": {"init": _SIM_KEYS, "open": ("serial", "serial_number", "index") + _SIM_KEYS},
    "uhd": {"init": (), "open": ("serial", "serial_number", "index", "addr")},
    "x310": {"init": (), "open": ("serial", "serial_number", "index", "addr")},
    "x410": {"init": (), "open": ("serial", "serial_number", "index", "addr")},
}

# Arguments that say which unit to open. A driver may put one into a vendor device string ("serial=...,addr=..."), where a
# "," or "=" in it would add arguments of the client's choosing: so these are held to being what their name says
_TEXT_ARGS = ("serial", "serial_number", "addr")
_UNIT_ARGS = _TEXT_ARGS + ("index",)

def _check_value(name, value):
    """Refuse a client's value of an argument that names a unit if it could say anything else (see `_TEXT_ARGS`)"""
    if value is None or name not in _UNIT_ARGS:
        return
    if name == "index":
        if type(value) is not int or value < 0:
            raise err.InvalidValue(f"{name!r} is a whole number, 0 or more, not {value!r}")
    elif not isinstance(value, str) or "," in value or "=" in value or _CONTROL.search(value):
        raise err.InvalidValue(f"{name!r} is text without ',' or '=', not {value!r}")

def _parse_bind(bind: str):
    """-> (scheme, host_or_path, port or None)"""
    scheme, sep, rest = bind.partition("://")
    if not sep or scheme not in ("tcp", "ipc"):
        raise ValueError(f"bind must be tcp://host:port or ipc://path, got {bind!r}")
    if scheme == "ipc":
        return scheme, rest, None
    host, _, port = rest.rpartition(":")
    if not host:
        raise ValueError(f"bind must be tcp://host:port, got {bind!r}")
    return scheme, host, (None if port in ("*", "0", "") else int(port))


LEASE = 15.0    # seconds: how long a silent controller keeps control, and an unused device of a client stays open


class DeviceWorker:
    """One hosted device: its control socket, RX stream socket, and ownership state"""
    program = None      # name the controller gave for the program it runs (see `Server.open_device`), None if not told
    need = None         # what that program said it needs ...
    want = None         # ... and would like (see `choose`)
    unit = None         # the `DeviceInfo` of the radio it hosts, when it was picked from the attached ones
    transient = False   # opened for a client: closed once nobody controls it or listens (see `Server._expire_leases`)

    def __init__(self, server: "Server", dev_id: str, dtype: str, device, wire="native", shm=True, shm_samples=None):
        self.id = dev_id
        self.type = dtype
        self.device = device
        self.log = logger.new(f"remote.worker.{dev_id}")
        self.lock = threading.RLock()           # serializes calls into the device
        self.health = "ok"                      # of its receive stream: "ok", "stalled", "lost" or "failing" (in `list`)
        self._owner_lock = threading.Lock()     # guards who controls it (never held while calling the device)
        self._last_status = None                # what `status` last saw, shown while the device is busy
        self.token = None                       # controller token, None if uncontrolled
        self.last_seen = time.monotonic()
        self.last_used = self.last_seen         # when it last had a controller or a subscriber
        self.streaming = threading.Event()
        self._stop = threading.Event()
        self._seq = 0                           # numbers the blocks sent (a client sees a gap as blocks lost) ...
        self._notice_seq = 0                    # ... and, apart, the shared-memory notices
        self._sent_discard = 0                  # the device's flush point last sent to clients (see `_take_changes`)
        self._change_seq = 0                    # numbers the stream changes
        self._changes = []                      # ... taken from the device, not yet published (guarded by `lock`)
        self._starting = None                   # how a new stream starts, until a change has said so (see `_new_stream`)
        self._device_streams = getattr(device, "_streams", 0)   # streams a relay's upstream has seen start
        self._reply_stream = None               # the change the request being answered made (control thread only)
        self.wire = protocol.resolve_wire(wire, device)    # format RX blocks are published in

        self.shm_enabled = bool(shm)            # offer clients on this machine the samples in shared memory
        self._shm_samples = shm_samples         # ring capacity in samples (default: SHM_SECONDS at the device's top rate)
        self._rings = {}                        # channel -> shm.ShmWriter of the current stream
        self._stream_gen = 0                    # numbers the streams (see `_new_stream`): a new one gets new rings
        self._ring_gen = -1
        self._ring_failed = False
        self._renew_rings = False               # a client needs the stream's rings again, under new names (see `_call`)
        self._ends = {}                         # channel -> index after the last sample read of this stream
        self._subs = {}                         # topic -> subscribers, from the RX socket's subscription messages
        self._topic = dev_id.encode()
        self._shm_topic = protocol.SHM_PREFIX + self._topic

        self.tx_refused = 0                     # TX blocks dropped: not from the controller, or not transmitting
        self.hosted_at = time.monotonic()
        self.counters = dict.fromkeys(          # what passed through, since hosted (see `metrics`)
            ("rx_samples", "rx_blocks", "rx_bytes", "shm_notices", "tx_samples", "tx_blocks", "calls", "errors"), 0)
        self.ctrl = server._socket(zmq.ROUTER)
        self.rx = server._socket(zmq.XPUB)      # a PUB that also says who subscribed to what
        # VERBOSE, not VERBOSER: the socket then reports every subscribe, and an unsubscribe only when the last subscriber of
        # a topic goes. (VERBOSER reports them all, so anyone could cut off a real subscriber with a forged unsubscribe.)
        self.rx.setsockopt(zmq.XPUB_VERBOSE, 1)
        self.rx.setsockopt(zmq.SNDHWM, 64)
        self.rx.setsockopt(zmq.MAXMSGSIZE, MAX_SUBSCRIPTION_BYTES)   # all it is sent are subscriptions
        self.ctrl.setsockopt(zmq.MAXMSGSIZE, MAX_REQUEST_BYTES)
        self.tx = server._socket(zmq.PULL)
        self.tx.setsockopt(zmq.RCVHWM, 8)       # little queued here: a full device queue holds the sender back
        self.tx.setsockopt(zmq.MAXMSGSIZE, MAX_TX_BLOCK_BYTES)
        self.endpoints = {
            "ctrl": server._bind(self.ctrl, f"{dev_id}.ctrl"),
            "rx": server._bind(self.rx, f"{dev_id}.rx"),
            "tx": server._bind(self.tx, f"{dev_id}.tx"),
        }
        self.capabilities = self._capabilities()
        self._threads = [
            threading.Thread(target=self._control_loop, name=f"pysdrlib-{dev_id}-ctrl", daemon=True),
            threading.Thread(target=self._pump_loop, name=f"pysdrlib-{dev_id}-rx", daemon=True),
            threading.Thread(target=self._tx_loop, name=f"pysdrlib-{dev_id}-tx", daemon=True),
        ]
        for t in self._threads:
            t.start()

    # --- ownership --- #
    def claim(self, program=None) -> str:
        """Make a new controller token the owner. Raises `err.Busy` if the device already has a controller"""
        with self._owner_lock:
            if self.token is not None:
                raise err.Busy(f"{self.id} already has a controller" + (f" ({self.program})" if self.program else ""))
            self.program = program
            self.token = secrets.token_hex(16)
            self.last_seen = time.monotonic()
            return self.token

    def in_use(self) -> bool:
        """Whether anyone controls it or listens to it"""
        return self.token is not None or any(list(self._subs.values()))

    def abandoned(self) -> bool:
        """Whether it was opened for a client, and nobody is left using it"""
        return self.transient and not self.in_use()

    def is_controller(self, token) -> bool:
        """Whether `token` is the current controller's"""
        return self.token is not None and isinstance(token, str) and hmac.compare_digest(self.token, token)

    def touch(self):
        """Note that the controller is still there (renews its lease)"""
        self.last_seen = time.monotonic()

    def release(self, wait=True):
        """Drop the controller; stop streaming since nobody is left to manage it.
        wait=False: stop it in the background, so a radio slow to stop holds up nobody (the C2 thread answers everyone).
        A controller that claims the radio before that happens keeps its stream."""
        with self._owner_lock:
            self.token = None
            self.program = self.need = self.want = None
        if wait:
            self._stop_streams()
        else:
            threading.Thread(target=self._stop_streams, args=(True,), name=f"pysdrlib-{self.id}-release", daemon=True).start()

    def _stop_streams(self, unless_claimed=False):
        with self.lock:
            if unless_claimed and self.token is not None:
                return
            self.streaming.clear()
            for flag, stop in (("rx", self.device.stop_rx), ("tx", self.device.stop_tx)):
                if self.device.state.get(flag):
                    try:
                        stop()
                    except Exception:
                        self.log.exception("stop_%s failed during release", flag)

    def serial(self):
        """The serial number of the radio, when the driver or the scan told us it"""
        if self.unit is not None and self.unit.serial:
            return self.unit.serial
        try:
            return self.device.caps.info.get("serial")
        except Exception:
            return None

    # --- description --- #
    def _capabilities(self):
        cls = type(self.device)
        methods = {}
        for name in dir(cls):
            if name.startswith("_") or name in protocol.BLOCKED_METHODS:
                continue
            attr = getattr(cls, name)
            if callable(attr):
                doc = (attr.__doc__ or "").strip().splitlines()
                methods[name] = {"doc": doc[0] if doc else "", "readonly": protocol.is_readonly(name)}
        return {
            "id": self.id,
            "type": self.type,
            "name": cls.NAME,
            "can_transmit": cls.CAN_TRANSMIT,
            "duplex": cls.DUPLEX,
            "methods": methods,
            "native_wire": protocol.wire_name(protocol.resolve_wire("native", self.device)),
            "shm": self.shm_enabled,
            "shm_host": socket.gethostname(),
            "endpoints": self.endpoints,
        }

    def status(self):
        """What `list` shows clients: id, type, name, state, frequency, sample rate, wire format and whether it is controlled.
        While a call into the device is under way (a slow stop_rx...), the last status seen, with `busy` set"""
        owner = {"controlled": self.token is not None, "program": self.program, "need": self.need, "want": self.want,
                 "health": self.health}
        if not self.lock.acquire(timeout=STATUS_WAIT):
            last = self._last_status or {   # never seen yet: what can be read without the device (its cached settings)
                "id": self.id, "type": self.type, "name": type(self.device).NAME, "state": dict(self.device.state),
                "freq": self.device.get_rx_freq(), "rate": self.device.get_rx_sample_rate(), "serial": None,
                "wire": protocol.wire_name(self.wire), "rx_channels": [0], "tx_channels": [0], "chains": []}
            return {**last, **owner, "busy": True}
        try:
            ports = self.device.caps.ports

            def port_name(c):   # the named port the chain is on (None: none named for it)
                return next((n for n, p in ports.items() if p.channel == c.channel and getattr(p, c.direction) is not None
                             and getattr(p, c.direction) == (True if c.port is None else c.port)), None)
            self._last_status = {
                "id": self.id, "type": self.type, "name": type(self.device).NAME,
                "state": dict(self.device.state),
                "freq": self.device.get_rx_freq(), "rate": self.device.get_rx_sample_rate(),
                **owner,
                "serial": self.serial(),
                "wire": protocol.wire_name(self.wire),
                "rx_channels": list(getattr(self.device, "rx_channels", (0,))),
                "tx_channels": list(getattr(self.device, "tx_channels", (0,))),
                "chains": [{"direction": c.direction, "port": c.port, "port_name": port_name(c), "channel": c.channel, "name": c.name, "lo": c.lo,
                            "invert": c.invert, "polarization": c.polarization, "antenna": c.describe()} for c in self.device.caps.chains],
            }
            return dict(self._last_status)
        finally:
            self.lock.release()

    def metrics(self):
        """What has passed through since the device was hosted: samples published (to how many subscribers, over the
        socket and in shared memory), what the device itself dropped or missed, what was transmitted, control calls.
        For a dashboard, or to tell a network problem (dropped_blocks on a client) from a radio's (device.dropped)"""
        c = dict(self.counters)
        device = None
        if self.lock.acquire(timeout=STATUS_WAIT):   # the device's own counts, between calls into it
            try:
                if self.device.state.get("rx") and hasattr(self.device, "stats"):
                    st = self.device.stats
                    device = {"samples": st.samples, "dropped": st.dropped, "missing": st.missing, "stalls": st.stalls}
                tx = self.device.get_tx_stats() if self.device.state.get("tx") else None
            except Exception as e:   # a failing device: the counters still help
                device, tx = {"error": str(e)}, None
            finally:
                self.lock.release()
        else:
            tx = None
        return {
            "id": self.id, "type": self.type, "uptime": time.monotonic() - self.hosted_at,
            "streaming": self.streaming.is_set(), "controlled": self.token is not None, "program": self.program,
            "rx": {"samples": c["rx_samples"], "blocks": c["rx_blocks"], "bytes": c["rx_bytes"],
                   "shm_notices": c["shm_notices"], "wire": protocol.wire_name(self.wire),
                   "socket_subscribers": self._subs.get(self._topic, 0),
                   "shm_subscribers": self._subs.get(self._shm_topic, 0)},
            "device": device,
            "tx": {"samples": c["tx_samples"], "blocks": c["tx_blocks"], "refused": self.tx_refused, "device": tx},
            "control": {"calls": c["calls"], "errors": c["errors"]},
        }

    def _bounded_find_gain(self, args, kwargs) -> dict:
        """A client's arguments to `find_gain`, by name (however they were passed), with every read it makes bounded"""
        bound = inspect.signature(self.device.find_gain).bind(*args, **kwargs)
        bound.apply_defaults()
        given = dict(bound.arguments)
        count = given["count"]
        for name, low in (("count", 1), ("confirm", 0), ("skip", 0)):
            value = given[name]
            if name == "confirm" and value is None and isinstance(count, int):   # its default, 4 * count, within the limit
                value = given[name] = min(4 * count, MAX_FIND_GAIN_SAMPLES)
            if type(value) is not int or not low <= value <= MAX_FIND_GAIN_SAMPLES:
                raise err.InvalidValue(f"find_gain: {name} is {low} to {MAX_FIND_GAIN_SAMPLES} samples on a server")
        channel = given["channel"]
        if isinstance(channel, list) and (not all(type(c) is int for c in channel) or len(set(channel)) != len(channel)):
            raise err.InvalidValue("find_gain: channel is a channel, or a list naming each once")
        timeout = given["timeout"]
        usable = isinstance(timeout, (int, float)) and math.isfinite(timeout) and timeout >= 0
        given["timeout"] = min(float(timeout), MAX_CALL_SECONDS) if usable else MAX_CALL_SECONDS
        return given

    # --- control socket --- #
    def _control_loop(self):
        while not self._stop.is_set():
            try:
                if not self.ctrl.poll(POLL_MS):
                    continue
                frames = self.ctrl.recv_multipart()
                ident, req_id = frames[0], None
                try:
                    if len(frames) != 2:   # a request is the sender's identity and one frame
                        raise err.ProtocolError(f"a request is one frame, not {len(frames) - 1}")
                    msg = protocol.unpack(frames[1])
                    req_id = msg.get("id")
                    self._reply_stream = None
                    result = self._handle(msg)
                    reply = protocol.ok(req_id, result, self._reply_stream)
                except Exception as e:
                    if not isinstance(e, (err.Error, ValueError, TypeError, AttributeError, NotImplementedError)):
                        self.log.exception("control request failed")
                    self.counters["errors"] += 1
                    reply = protocol.fail(req_id, e)
                self.counters["calls"] += 1
                self.ctrl.send_multipart([ident, reply])
            except zmq.ZMQError:
                if self._stop.is_set():
                    return
            except Exception:   # whatever a peer sends, this thread is what answers the device's clients
                self.log.exception("control loop failed")

    def _handle(self, msg):
        op = msg.get("op")
        token = msg.get("token")
        controller = self.is_controller(token)
        if controller:
            self.touch()
        if op == "capabilities":
            return self.capabilities
        if op == "status":
            return self.status()
        if op == "metrics":
            return self.metrics()
        if op == "call":
            return self._call(msg, controller)
        if op == "set_wire":
            if not controller:
                raise err.NotController(f"`set_wire` requires the controller of {self.id}")
            self.wire = protocol.resolve_wire(msg.get("format"), self.device)
            return protocol.wire_name(self.wire)
        raise ValueError(f"unknown op {op!r}")

    def _call(self, msg, controller):
        method = msg.get("method")
        if not isinstance(method, str) or method.startswith("_") or method not in self.capabilities["methods"]:
            raise AttributeError(f"{type(self.device).NAME} has no remote method {method!r}")
        if not controller and not protocol.is_readonly(method):
            raise err.NotController(f"`{method}` requires the controller of {self.id}")
        args, kwargs = msg.get("args", []), msg.get("kwargs", {})
        if not isinstance(args, list) or not isinstance(kwargs, dict):
            raise ValueError("`args` is a list and `kwargs` an object")
        if method == "find_gain":   # it reads samples with the device locked: no more than a bounded look
            args, kwargs = (), self._bounded_find_gain(args, kwargs)
        with self.lock:
            # (a start_rx while receiving changes nothing: the stream, its indices and its rings carry on)
            starts = method == "start_rx" and not self._receiving()
            try:
                result = getattr(self.device, method)(*args, **kwargs)
                if method in ("start_rx", "stop_rx", "start_tx", "stop_tx"):
                    self.log.info("%s: %s", self.id, method)
                if starts:
                    self._new_stream()
                elif method == "start_rx" and not msg.get("keeps_stream"):
                    # a 0.5.2 client lets go of its rings before any start_rx, and won't take the same names again
                    self._renew_rings = True
                return result
            finally:
                self._reply_stream = self._take_changes()   # the caller gets its change in the reply, the rest on the stream
                if self.device.state.get("rx"):
                    self.streaming.set()
                else:
                    self.streaming.clear()
                    for ring in list(self._rings.values()):
                        ring.close_stream()   # readers drain what is there, and see that no more is coming

    # --- RX stream --- #
    def _pump_loop(self):
        """Publish every channel the device streams, each block tagged with its channel and the index of its first
        sample, so clients keep the channels apart and aligned and see where samples were lost"""
        stalled = False   # log a stall once, not on every poll
        broken = False    # likewise a failing device (e.g. unplugged while streaming)
        while not self._stop.is_set():
            if not self.streaming.wait(POLL_MS / 1000):
                self._poll_subscriptions()
                continue
            failed = True
            try:
                self._poll_subscriptions()
                channels = tuple(self.device.rx_channels)
                # Until a block's worth has arrived (the GIL is free meanwhile): publishing each USB packet as it comes
                # costs several times the CPU of publishing a couple of milliseconds at once
                batch = min(protocol.MAX_BLOCK_SAMPLES, max(MIN_BATCH, int(BATCH_SECONDS * self._rate())))
                self.device.wait_available(MAX_WAIT, channels[0], batch)
                with self.lock:   # a change (set_rx_freq...) lands entirely before or after: its event precedes its samples
                    reads = [(ch, *self.device.read_available(ch)) for ch in channels]
                    # a stream that started again without a start_rx here: someone else restarted it (a relay's upstream
                    # says so), or the device did by itself (its indices went back)
                    if (getattr(self.device, "_streams", 0) != self._device_streams
                            or any(len(x) and index < self._ends.get(ch, 0) for ch, x, index in reads)):
                        self._new_stream()
                    for ch, x, index in reads:
                        if len(x):
                            self._ends[ch] = index + len(x)
                    self._take_changes()   # after reading: a change the device made itself, inside what was read, too
                    changes, self._changes = self._changes, []
                    gen = self._stream_gen   # the stream what was just read belongs to
                    if self._renew_rings:
                        self._renew_rings, self._ring_gen = False, -1
                self._publish_changes(changes)
                for ch, samples, index in reads:
                    if len(samples):
                        self._publish(ch, samples, index, gen)
                if broken:
                    self.log.info("%s: reading the device works again", self.id)
                stalled = False
                broken = False
                failed = False
                if any(len(x) for _, x, _ in reads):
                    self.health = "ok"
            except err.StreamStalled as exc:
                self.health = "lost" if isinstance(exc, err.Lost) else "stalled"
                if not stalled:
                    self.log.warning("%s", exc)
                    stalled = True
            except Exception:
                if not self._stop.is_set() and self.streaming.is_set() and self.device.state.get("rx") and not broken:
                    broken = True
                    self.health = "failing"
                    self.log.exception("%s: reading the device failed (disconnected? retrying)", self.id)
            if failed:
                time.sleep(IDLE_SLEEP)

    def _rate(self):
        """The receive sample rate (for sizing blocks)"""
        return self.device.get_rx_sample_rate()

    def _poll_subscriptions(self):
        """Count who subscribes to what (the RX socket reports every subscribe and unsubscribe)"""
        while self.rx.poll(0):
            msg = self.rx.recv()
            # Only a subscribe (1) or unsubscribe (0) to one of this device's own two topics means anything: the rest is
            # whatever a stranger sent. An unsubscribe comes only when the last subscriber of a topic has gone.
            if len(msg) > 1 and msg[0] in (0, 1) and bytes(msg[1:]) in (self._topic, self._shm_topic):
                topic = bytes(msg[1:])
                self._subs[topic] = self._subs.get(topic, 0) + 1 if msg[0] == 1 else 0

    def _receiving(self):
        """Whether the device is receiving (call with `lock` held)"""
        return bool(self.device.state.get("rx"))

    def _new_stream(self):
        """A new receive stream: indices from 0 again, new rings, and what was queued about the last one is void. The next
        change says how it starts. Call with `lock` held"""
        self._stream_gen += 1
        self._ends = {}
        self._changes = []
        self._sent_discard = 0   # the device's flush point
        self._device_streams = getattr(self.device, "_streams", 0)
        self._starting = self._stream_start()

    def _stream_start(self):
        """How the stream starts, for clients: its channels, and what each is tuned to"""
        dev = self.device
        channels = list(getattr(dev, "rx_channels", (0,)))
        now = getattr(dev, "_rx_now", {})   # what `start_rx` noted (a relay's upstream: what its server said)
        start = {"channels": channels}
        for kind, otherwise in (("freq", "_cf"), ("rate", "_Fs")):
            start[kind] = [[ch, now.get((kind, ch), getattr(dev, otherwise, None))] for ch in channels]
        return start

    def _take_changes(self):
        """The stream changes the device recorded since the last look (`Device._note`: retunes, gains, flushes), as a
        `protocol.change` queued for the pump to publish (None: none). Taken from the device, since the server reads it
        with `read_available`, which never reports them. Call with `lock` held"""
        dev, start = self.device, self._starting
        with getattr(dev, "_rx_lock", contextlib.nullcontext()):   # a relay's upstream adds them on its own reads
            events, discard = getattr(dev, "_rx_events", None), getattr(dev, "_rx_discard", 0)
            if start is None:
                # (a device that isn't receiving has no stream to change: `find_gain` leaves its flush point behind)
                if events is None or not dev.state.get("rx") or (not events and discard == self._sent_discard):
                    return None
            if events is not None:
                dev._rx_events = []
        self._starting = None
        self._sent_discard = discard
        self._change_seq += 1
        change = protocol.change(self._change_seq, events or (), discard, self._stream_gen, start)
        self._changes.append(change)
        return change

    def _publish_changes(self, changes):
        """Changes to both topics (pump thread only: it alone sends on the RX socket)"""
        for change in changes:
            header, payload = protocol.pack_event(time.time(), change)
            for topic in (self._topic, self._shm_topic):
                if self._subs.get(topic):
                    self.rx.send_multipart([topic, header, payload])

    def _publish(self, ch, samples, index, gen):
        """One read of a channel of stream `gen`, to whoever wants it: into shared memory (and a notice, for clients on this
        machine), as blocks over the socket (for the rest)"""
        now = time.time()
        self.counters["rx_samples"] += len(samples)
        if self._subs.get(self._shm_topic):
            ring = self._ring(ch, gen) if self.shm_enabled else None
            if ring is not None:
                ring.publish(samples, index)
            header, payload = protocol.pack_notice(self._notice_seq, now, ch, index, len(samples), ring.name if ring else "")
            self._notice_seq += 1
            self.counters["shm_notices"] += 1
            self.rx.send_multipart([self._shm_topic, header, payload])
        if self._subs.get(self._topic):
            for i in range(0, len(samples), protocol.MAX_BLOCK_SAMPLES):
                header, payload = protocol.pack_block(
                    self._seq, now, samples[i:i + protocol.MAX_BLOCK_SAMPLES], self.wire, channel=ch, index=index + i)
                self._seq += 1
                self.counters["rx_blocks"] += 1
                self.counters["rx_bytes"] += len(header) + payload.nbytes
                self.rx.send_multipart([self._topic, header, payload], copy=False)

    def _ring(self, ch, gen):
        """The shared-memory ring of a channel of stream `gen`, made when first needed (None: it can't be made)"""
        if self._ring_gen != gen:   # a new stream: its own rings
            self._destroy_rings()
            self._ring_gen, self._ring_failed = gen, False
        ring = self._rings.get(ch)
        if ring is None and not self._ring_failed:
            top = max((r.hi for r in self.device.caps.rates), default=20e6)
            wanted = self._shm_samples or int(SHM_SECONDS * top)
            capacity = shm.fit_capacity(wanted, floor=1 if self._shm_samples else shm.MIN_CAPACITY)
            try:
                if not capacity:
                    raise OSError("no room in /dev/shm")
                ring = self._rings[ch] = shm.ShmWriter(capacity, gen)
            except (OSError, ValueError) as exc:
                self.log.warning("no shared memory for %s (%s): clients on this machine use the socket", self.id, exc)
                self._ring_failed = True
        return ring

    def _destroy_rings(self):
        for ring in self._rings.values():
            ring.destroy()
        self._rings.clear()

    def _tx_loop(self):
        """Hand the controller's TX blocks to the device. Its write blocks while the device's queue is full, which
        fills this socket's small queue and so holds the sender back (flow control end to end)"""
        while not self._stop.is_set():
            if not self.tx.poll(POLL_MS):
                continue
            try:
                frames = self.tx.recv_multipart(copy=False)
            except zmq.ZMQError:
                continue
            if len(frames) != 3:   # a block is a token, a header and the samples
                self.tx_refused += 1
                continue
            token, header, payload = frames
            if not self.is_controller(token.bytes.decode(errors="replace")):
                self.tx_refused += 1
                if self.tx_refused == 1:
                    self.log.warning("TX blocks from something other than the controller are dropped")
                continue
            try:
                _, _, samples, channel, _ = protocol.unpack_block(header.bytes, payload.buffer)
                if not self.device.state.get("tx"):
                    self.tx_refused += 1
                    continue
                self._write(samples, channel)
                self.counters["tx_blocks"] += 1
                self.counters["tx_samples"] += samples.shape[-1]
            except Exception:
                if not self._stop.is_set():
                    self.log.exception("transmitting failed")

    def _write(self, samples, channel):
        """Queue a block for the device in short waits, so that a device that has stopped taking samples holds this thread
        for no longer than that (`close` must be able to stop it), and a long block is not one wait of its own length"""
        done, step = 0, 16384
        while done < len(samples) and not self._stop.is_set():
            if not self.device.state.get("tx"):
                return
            done += self.device.write(samples[done:done + step], timeout=0.5, channel=channel)

    # --- teardown --- #
    def close(self):
        """Stop serving and close the hardware"""
        self._stop.set()
        self.streaming.clear()
        for t in self._threads:
            t.join(5.0)
            if t.is_alive():
                self.log.warning("%s: %s did not stop within 5 s", self.id, t.name)
        self._destroy_rings()
        self.ctrl.close(0)
        self.rx.close(0)
        self.tx.close(0)
        with self.lock:
            try:
                self._close_device()
            except Exception:
                self.log.exception("close failed")

    def _close_device(self):
        if self.device.state["open"]:
            self.device.close()


class RelayWorker(DeviceWorker):
    """A device hosted by another server, hosted here: a relay

    Programs on this machine connect here instead of to the far server, and the far server sees one client however many
    there are. The samples cross the network once and reach every local program through shared memory. Control passes
    through to the far device when this relay controls it (`Server.relay` takes control if it is free).

    The upstream is a `RemoteDevice`. A thread follows its state (a stream started by someone else upstream starts the
    relay's too), and `lost` is set when the far server stops answering.
    """
    WATCH = 0.25      # seconds between looks at the far device's state
    LOST_AFTER = 2    # failed looks (each up to the upstream's timeout) before it is given up for lost

    def __init__(self, server: "Server", dev_id: str, upstream: RemoteDevice, owns: bool, shm=True, shm_samples=None):
        self.upstream = upstream
        self._owns = owns                   # the relay opened the far device: closing the relay closes it
        status = upstream.refresh()
        self.lost = threading.Event()
        self._far_health = status.get("health", "ok")   # of the far device's stream, as its server last said
        native = (upstream.capabilities or {}).get("native_wire")
        try:
            protocol.wire_format(native)    # the far device's own layout is the best one to pass on: lossless and compact
        except ValueError:
            native = "complex64"
        super().__init__(server, dev_id, status.get("type", "remote"), upstream, native, shm, shm_samples)
        if upstream.state.get("rx"):
            self.streaming.set()
        watcher = threading.Thread(target=self._watch_loop, name=f"pysdrlib-{dev_id}-watch", daemon=True)
        self._threads.append(watcher)
        watcher.start()

    def serial(self):
        """The far radio's serial number (not asked of a far server that is lost: whoever asks must not wait for it)"""
        return None if self.lost.is_set() else super().serial()

    def _receiving(self):
        self.upstream.refresh()   # someone else may have started or stopped it since the watcher looked
        return super()._receiving()

    def _capabilities(self):
        caps = dict(self.upstream.capabilities)   # the far device's name, methods, wire; the sockets are this relay's own
        caps.update(id=self.id, endpoints=self.endpoints, shm=self.shm_enabled, shm_host=socket.gethostname(),
                    relay={"address": self.upstream.address, "device": self.upstream.id})
        return caps

    def metrics(self):
        m = super().metrics()
        m["upstream"] = {"address": self.upstream.address, "id": self.upstream.id,
                         "dropped_blocks": self.upstream.dropped_blocks}   # lost between the far server and here
        return m

    def status(self):
        """The far device's state as this relay last heard it (every forwarded call, and the watcher, refresh it)"""
        up = self.upstream
        # what is wrong with the far end is what is wrong here: a local client waiting for samples asks, and raises
        health = "lost" if self.lost.is_set() else self._far_health if self._far_health != "ok" else self.health
        return {"health": health, "id": self.id, "type": self.type, "name": up.capabilities["name"], "state": dict(up.state),
                "freq": up._cf, "rate": up._Fs, "controlled": self.token is not None, "wire": protocol.wire_name(self.wire),
                "rx_channels": list(up.rx_channels), "tx_channels": list(up.tx_channels), "lost": self.lost.is_set(),
                "program": self.program, "need": self.need, "want": self.want, "serial": None}

    def _rate(self):
        return self.upstream._Fs or 1e6

    def release(self, wait=True):
        if self.upstream.token:   # we control the far device, so a local controller leaving stops it as it would anywhere
            return super().release(wait)
        with self._owner_lock:
            self.token = None   # a viewer relay can't stop the far device
            self.program = self.need = self.want = None

    def _watch_loop(self):
        """Follow the far device: its state, and whether it still answers"""
        failed, was_rx = 0, bool(self.upstream.state.get("rx"))
        while not self._stop.wait(self.WATCH):
            try:
                with self.lock:
                    self._far_health = self.upstream.refresh().get("health", "ok")
                failed = 0
            except Exception as exc:
                failed += 1
                if failed >= self.LOST_AFTER and not self.lost.is_set():
                    self.log.error("%s: the far server stopped answering (%s)", self.id, exc)
                    self.lost.set()
                    self.streaming.clear()
                continue
            rx = bool(self.upstream.state.get("rx"))
            if rx:
                self.streaming.set()
            elif was_rx:
                self.streaming.clear()
                for ring in list(self._rings.values()):
                    ring.close_stream()
            was_rx = rx

    def _close_device(self):
        if self.upstream.state["open"]:
            if self._owns:
                self.upstream.close()
            else:
                self.upstream.detach()   # give control back; the far device carries on


class Server:
    def __init__(self, bind="tcp://127.0.0.1:5555", port_range=None, devices=None, lease=LEASE, wire="native", shm=True,
                 shm_samples=None, scan_interval=0.0, frontends=None, advertise=False, name=None, kind="server",
                 stats_interval=0.0, max_devices=MAX_DEVICES, client_args=None):
        """
        bind: C2 endpoint, tcp://host:port (port 0 or * picks one; see `endpoint`) or ipc://path.
        port_range: (low, high) for the per-device tcp ports; default lets the OS pick.
        devices: device types clients may open (default: every vendor package).
        lease: seconds a controller may be silent before it loses control (0 disables).
        wire: default RX wire format: "native" (the device's own sample layout), "complex64", "int8", "int16", ...
        shm: let clients on this machine take samples from shared memory (the socket still serves the rest).
        shm_samples: samples a shared-memory ring holds (default: a quarter second at the device's top rate).
        scan_interval: seconds between looks at which radios are attached, logging the ones that appear or vanish (0 = never).
        frontends: what sits between each radio and the air (a `frontends.Frontends`, or the path of its TOML file).
        advertise: announce the server on the local network while it serves, for `discovery.discover` (needs zeroconf, and a
            bind other clients can reach such as tcp://0.0.0.0:5555). name: the name it announces (default: the host name).
        kind: what it announces itself as, "server" or "relay".
        stats_interval: seconds between log lines saying what each streaming device published, to how many subscribers,
            and what it dropped (0 = never). `metrics()` (the "metrics" request, `pysdrlib client ADDRESS stats`) has it all.
        max_devices: devices hosted at once; a client that asks for one more gets `err.Busy`.
        client_args: what a client may pass a driver, {type: [argument names]} on top of `CLIENT_ARGS` (by default a serial, an
            index, a UHD radio's `addr`, and a simulated radio's signal). Anything else is refused, since a driver's arguments name
            hosts, files and device strings: open those with `open_device` (`--open`), or name them here
            (`{"tcpiq": ["host", "port", "sample_format"]}`) to let clients choose them.
        """
        self.log = logger.new("remote.server")
        self.scheme, self._host, self._port = _parse_bind(bind)
        self.port_range = tuple(port_range) if port_range else None
        self.allowed = list(devices) if devices else None
        self.max_devices = int(max_devices)
        self.client_args = {k: {"init": tuple(v["init"]), "open": tuple(v["open"])} for k, v in CLIENT_ARGS.items()}
        for dtype, names in (client_args or {}).items():
            base = self.client_args.get(dtype, self.client_args["*"])
            self.client_args[dtype] = {kind: (*base[kind], *names) for kind in ("init", "open")}
        self.lease = float(lease)
        self.frontends = frontends_mod.load(frontends) if isinstance(frontends, (str, os.PathLike)) else (frontends or frontends_mod.Frontends())
        protocol.wire_format(wire) if wire != "native" else None    # validate now
        self.wire = wire
        self.shm = bool(shm)
        self.shm_samples = shm_samples
        self.endpoint = None        # actual C2 endpoint once bound
        self.workers: dict[str, DeviceWorker] = {}
        self.started = time.monotonic()
        self.stats_interval = float(stats_interval)
        self._stats_at = time.monotonic()
        self._stats_last = {}       # dev id -> the metrics the last stats line was worked out from
        self._counts: dict[str, int] = {}
        self._ctx = zmq.Context()
        self._c2 = None
        self._thread = None
        self._stop = threading.Event()
        self.scan_interval = float(scan_interval)
        self._scan_thread = None
        self._attached = None       # {key: DeviceInfo} at the last scan
        self._scan_lock = threading.Lock()   # one look at the USB bus at a time
        self._bind_c2(bind)
        self._advertiser = None
        if advertise:
            from .discovery import Advertiser
            try:
                self._advertiser = Advertiser(self.endpoint, name=name, kind=kind)
            except BaseException:
                self._c2.close(0)
                self._ctx.term()
                raise

    # --- sockets --- #
    def _socket(self, kind):
        sock = self._ctx.socket(kind)
        sock.setsockopt(zmq.LINGER, 0)
        # A client whose machine vanished must not stay "connected" (and so keep a radio open) for ever
        sock.setsockopt(zmq.TCP_KEEPALIVE, 1)
        sock.setsockopt(zmq.TCP_KEEPALIVE_IDLE, 15)
        sock.setsockopt(zmq.TCP_KEEPALIVE_INTVL, 5)
        sock.setsockopt(zmq.TCP_KEEPALIVE_CNT, 3)
        return sock

    def _bind(self, sock, name) -> str:
        """Bind a device socket, -> the endpoint to advertise to clients"""
        if self.scheme == "ipc":
            sock.bind(f"ipc://{self._host}.{name}")
            return f"ipc://{self._host}.{name}"
        base = f"tcp://{self._host}"
        if self.port_range:
            port = sock.bind_to_random_port(base, min_port=self.port_range[0], max_port=self.port_range[1])
        else:
            port = sock.bind_to_random_port(base)
        return f"tcp://{{host}}:{port}"

    def _bind_c2(self, bind):
        self._c2 = self._socket(zmq.ROUTER)
        if self.scheme == "tcp" and self._port is None:
            port = self._c2.bind_to_random_port(f"tcp://{self._host}")
            self.endpoint = f"tcp://{self._host}:{port}"
        else:
            self._c2.bind(bind)
            self.endpoint = bind

    # --- running --- #
    def start(self):
        """Serve in a background thread"""
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="pysdrlib-c2", daemon=True)
            self._thread.start()
        self._advertise()
        if self.scan_interval > 0 and self._scan_thread is None:
            self._scan_thread = threading.Thread(target=self._scan_loop, name="pysdrlib-scan", daemon=True)
            self._scan_thread.start()
        return self

    def serve_forever(self):
        """Serve in this thread until Ctrl+C or SIGTERM (a service being stopped), then `stop`"""
        if self.scan_interval > 0 and self._scan_thread is None:
            self._scan_thread = threading.Thread(target=self._scan_loop, name="pysdrlib-scan", daemon=True)
            self._scan_thread.start()
        try:
            self._advertise()
            self._run()
        except KeyboardInterrupt:
            pass
        finally:
            self.stop()

    def stop(self):
        """Stop serving and close every hosted device"""
        self._stop.set()
        if self._advertiser is not None:
            try:
                self._advertiser.stop()
            except Exception:
                self.log.exception("withdrawing the announcement failed")
        if self._thread is not None:
            self._thread.join()
            self._thread = None
        if self._scan_thread is not None:
            self._scan_thread.join()
            self._scan_thread = None
        for dev_id in list(self.workers):
            self.workers.pop(dev_id).close()
        if self._c2 is not None:
            self._c2.close(0)
            self._c2 = None
            self._ctx.term()

    def _advertise(self):
        if self._advertiser is not None and not self._stop.is_set():
            self._advertiser.start()

    @property
    def advertised_name(self):
        """The name the server announces on the network (None when not advertising)"""
        return self._advertiser.name if self._advertiser is not None else None

    def __enter__(self):
        return self.start()
    def __exit__(self, *exc):
        self.stop()

    def _run(self):
        self.log.info("serving on %s", self.endpoint)
        while not self._stop.is_set():
            try:
                if self._c2.poll(POLL_MS):
                    frames = self._c2.recv_multipart()
                    ident, req_id = frames[0], None
                    began = time.monotonic()
                    try:
                        if len(frames) != 2:   # a request is the sender's identity and one frame
                            raise err.ProtocolError(f"a request is one frame, not {len(frames) - 1}")
                        msg = protocol.unpack(frames[1])
                        req_id = msg.get("id")
                        reply = protocol.ok(req_id, self._dispatch(msg))
                    except Exception as e:
                        if not isinstance(e, (err.Error, ValueError, TypeError, KeyError, AttributeError)):
                            self.log.exception("request failed")
                        reply = protocol.fail(req_id, e)
                    self._c2.send_multipart([ident, reply])
                    self._credit_leases(time.monotonic() - began)
                self._expire_leases()
            except zmq.ZMQError:
                if self._stop.is_set():
                    return
            except Exception:   # whatever a peer sends, this thread answers every client of the server
                self.log.exception("the C2 loop failed")
                time.sleep(IDLE_SLEEP)
            if self.stats_interval > 0 and time.monotonic() - self._stats_at >= self.stats_interval:
                self._log_stats()

    def metrics(self, device=None):
        """{"uptime", "devices": {id: DeviceWorker.metrics()}}: what every hosted device (or just `device`) has passed"""
        workers = [self._worker({"device": device})] if device is not None else list(self.workers.values())
        return {"uptime": time.monotonic() - self.started, "devices": {w.id: w.metrics() for w in workers}}

    def _log_stats(self):
        """One line per streaming device: the rate published since the last line, subscribers, what was lost"""
        now = time.monotonic()
        elapsed, self._stats_at = now - self._stats_at, now
        last, self._stats_last = self._stats_last, {}
        for w in list(self.workers.values()):
            m = self._stats_last[w.id] = w.metrics()
            if not m["streaming"]:
                continue
            before = last.get(w.id, {"rx": {"samples": 0, "bytes": 0}, "device": None})
            rate = (m["rx"]["samples"] - before["rx"]["samples"]) / elapsed
            mbit = (m["rx"]["bytes"] - before["rx"]["bytes"]) * 8 / elapsed / 1e6
            dev, old = m["device"] or {}, before["device"] or {}
            lost = {k: dev.get(k, 0) - old.get(k, 0) for k in ("dropped", "missing")}
            self.log.info("%s: %.2f MS/s published (%.1f Mbit/s on the socket) to %d socket + %d shm subscriber(s); "
                          "device dropped %d, missed %d%s", w.id, rate / 1e6, mbit, m["rx"]["socket_subscribers"],
                          m["rx"]["shm_subscribers"], max(0, lost["dropped"]), max(0, lost["missing"]),
                          f"; {m['tx']['refused']} TX blocks refused" if m["tx"]["refused"] else "")

    # --- attached radios --- #
    @staticmethod
    def _key(info):
        return (info.driver, info.serial or info.index, info.label)

    @staticmethod
    def _describe(info):
        bits = [f"serial {info.serial}"] if info.serial else ([f"index {info.index}"] if info.index is not None else [])
        return f"{info.driver}: {info.label}" + (f" ({', '.join(bits)})" if bits else "")

    def scan(self):
        """Look for attached radios and log what appeared or vanished since the last scan (the first logs all of them).
        -> the list of `DeviceInfo`"""
        with self._scan_lock:
            found = [i for i in devices.find() if i.driver in self.types()]
        now = {self._key(i): i for i in found}
        if self._attached is None:
            if not found:
                self.log.info("no radios found attached to this machine")
            for info in found:
                self.log.info("found %s", self._describe(info))
        else:
            for key, info in now.items():
                if key not in self._attached:
                    self.log.info("radio connected: %s", self._describe(info))
            for key, info in self._attached.items():
                if key not in now:
                    self.log.warning("radio disconnected: %s", self._describe(info))
        self._attached = now
        return found

    def _scan_loop(self):
        while True:
            try:
                self.scan()
            except Exception:
                self.log.exception("looking for radios failed")
            if self._stop.wait(self.scan_interval if self.scan_interval > 0 else 10.0):
                return

    def _credit_leases(self, busy):
        """The C2 thread took `busy` seconds over a request (a slow radio to open): the heartbeats sent meanwhile are still
        queued behind it, so that time is not counted as a controller's silence"""
        if self.lease <= 0 or busy < min(1.0, self.lease / 10):
            return
        now = time.monotonic()
        for w in list(self.workers.values()):
            w.last_seen = min(now, w.last_seen + busy)
            w.last_used = min(now, w.last_used + busy)

    def _expire_leases(self):
        """Take control from controllers gone silent, and close what was opened for a client and is no longer used"""
        now = time.monotonic()
        grace = self.lease if self.lease > 0 else LEASE
        unused = []
        for w in list(self.workers.values()):
            if self.lease > 0 and w.token is not None and now - w.last_seen > self.lease:
                self.log.warning("%s: controller lease expired after %.0f s of silence", w.id, now - w.last_seen)
                w.release(wait=False)
            if w.in_use():
                w.last_used = now
            elif w.transient and now - w.last_used > grace:
                self.log.info("%s: closing it, unused for %.0f s since the client that opened it", w.id, now - w.last_used)
                unused.append(w)
        for w in unused:
            self._close_worker(w)
        if unused:      # a slow close counts against no controller's silence
            self._credit_leases(time.monotonic() - now)

    def _close_worker(self, worker):
        """Stop hosting a device. Closing joins the driver's threads, and a wedged radio can take that a long time. This
        runs on the C2 thread, so don't let it stop the server answering anyone: return after CLOSE_WAIT regardless."""
        self.workers.pop(worker.id, None)
        closer = threading.Thread(target=worker.close, name=f"pysdrlib-{worker.id}-close", daemon=True)
        closer.start()
        closer.join(CLOSE_WAIT)
        if closer.is_alive():
            self.log.warning("%s: still closing after %.0fs; continuing in the background", worker.id, CLOSE_WAIT)

    # --- C2 ops --- #
    def types(self):
        """Device types clients may open: the `devices` given to the server, or every driver"""
        return self.allowed if self.allowed is not None else devices.ls()

    def _vet(self, dtype, init_args=(), init_kwargs=None, args=(), kwargs=None):
        """Refuse what a client may not pass to a driver (see `client_args`): positional arguments, any keyword not allowed,
        and a serial, index or address that is not one (see `_check_value`)"""
        policy = self.client_args.get(dtype, self.client_args["*"])
        if init_args or args:
            raise err.InvalidValue("a client passes a driver keyword arguments only")
        for kind, given in (("init", init_kwargs), ("open", kwargs)):
            if given is not None and not isinstance(given, dict):
                raise err.InvalidValue(f"the {kind} arguments are an object")
            for name, value in (given or {}).items():
                if name not in policy[kind]:
                    raise err.InvalidValue(f"a client may not pass {name!r} to {dtype}'s {'constructor' if kind == 'init' else 'open'}"
                                           " on this server (the operator opens such a device with --open, or allows it with --allow-arg)")
                _check_value(name, value)

    def open_device(self, dtype, init_args=(), init_kwargs=None, args=(), kwargs=None, controlled=False, wire=None,
                    program=None, need=None, want=None, unit=None, client=False):
        """Create and open a device of vendor package `dtype` and start hosting it.
        program/need/want: what the controller said it runs and needs (shown by `list`; see `choose`). unit: the `DeviceInfo`
        of the radio, when it was picked from the attached ones.
        client: the arguments came from a client, and are held to what it may pass (`client_args`).
        -> (worker, token) where token is None unless `controlled`"""
        if client:
            self._vet(dtype, init_args, init_kwargs, args, kwargs)
        if len(self.workers) >= self.max_devices:
            raise err.Busy(f"this server hosts {len(self.workers)} devices, the most it allows (max_devices)")
        if dtype not in self.types():
            raise err.NoDevice(f"device type {dtype!r} is not available on this server (have: {', '.join(self.types())})",
                               reason="no_type")
        module = devices.get(dtype)
        device = module.Device(*init_args, **(init_kwargs or {}))
        device.open(*args, **(kwargs or {}))
        serial = (unit.serial if unit is not None else None) or device.caps.info.get("serial")
        chains, ports, order, where = self.frontends.entry_for(dtype, serial,
                                                               unit.label if unit is not None else module.Device.NAME)
        try:
            if ports:
                device.set_ports(ports)
            if chains:
                device.set_chains(chains)
            if order is not None:
                device.set_rx_order(order)
        except Exception as e:
            device.close()
            raise err.InvalidValue(f"{where}: {e}") from e
        n = self._counts.get(dtype, -1) + 1
        while f"{dtype}-{n}" in self.workers:   # (a relay takes the far server's id for its device)
            n += 1
        self._counts[dtype] = n
        try:
            worker = DeviceWorker(self, f"{dtype}-{n}", dtype, device, wire or self.wire, self.shm, self.shm_samples)
        except BaseException:
            device.close()
            raise
        worker.unit = unit
        self.workers[worker.id] = worker
        self.log.info("hosting %s (%s) with %s: ctrl %s, rx %s", worker.id, worker.capabilities.get("name", dtype),
                      f"{program or 'a client'} in control" if controlled else "no controller", worker.endpoints["ctrl"], worker.endpoints["rx"])
        token = worker.claim(program) if controlled else None
        if controlled:
            worker.need, worker.want = need or None, want or None
        return worker, token

    def _open_type(self, dtype, init_args, init_kwargs, args, kwargs, wire=None, program=None):
        """A client's open of a device type. When that fails because of a radio nobody is using, the client gets it:
        a device left by a client is closed and opened again as asked, any other is taken over. -> (worker, token)"""
        def attempt():
            return self.open_device(dtype, init_args, init_kwargs, args, kwargs, controlled=True, wire=wire,
                                    program=program, client=True)
        self._vet(dtype, init_args, init_kwargs, args, kwargs)    # a request refused touches no radio ...
        if dtype not in self.types():                             # ... nor does one for a type clients may not have
            return attempt()
        try:
            return attempt()
        except Exception as e:
            error = e
        left = [w for w in self.workers.values() if w.type == dtype and w.abandoned()]
        for w in left:
            self.log.info("%s: closing it, left by its client and in the way of %s", w.id, program or "another")
            self._close_worker(w)
        if left:
            try:
                return attempt()
            except Exception as e:
                error = e
        # Open already, with nobody in control (hosted by the operator, or someone is still watching)
        for w in self.workers.values():
            if w.type == dtype and w.token is None and not isinstance(w, RelayWorker) and not (args or kwargs or init_kwargs):
                self.log.info("%s: taken over by %s", w.id, program or "a client")
                return w, w.claim(program)
        # The driver can only say "busy" or "not found": say it when this server is what has every such radio
        units = [u for u in self.available() if u["driver"] == dtype]
        if units and all(u["hosted"] for u in units):
            held = ", ".join(u["hosted"] for u in units)
            raise err.Busy(f"every {dtype} here is in use on this server, as {held}: `pysdrlib.open('SERVER/ID')` watches one. "
                           f"The driver said: {error}") from error
        raise error

    # --- choosing a radio --- #
    def _hosted_serials(self):
        return {w.serial() for w in self.workers.values()} - {None}

    def available(self):
        """The radios attached at the last scan, as dicts: driver, label, serial, index and `hosted` (the id of the worker
        that has it open, or None)"""
        taken = {}
        for w in self.workers.values():
            if w.serial():
                taken[w.serial()] = w.id
        out = []
        unknown = {}    # driver -> workers hosting a radio of it whose serial is not known: each has one of that driver's
        for w in self.workers.values():
            if not w.serial():
                unknown.setdefault(w.type, []).append(w.id)
        for info in (self._attached or {}).values():
            hosted = taken.get(info.serial) if info.serial else None
            if hosted is None and unknown.get(info.driver):
                hosted = unknown[info.driver].pop(0)
            out.append({"driver": info.driver, "label": info.label, "serial": info.serial, "index": info.index,
                        "hosted": hosted})
        return out

    @staticmethod
    def _matches(text, wanted):
        return wanted is None or (text is not None and str(wanted).lower() in str(text).lower())

    def caps_of(self, name):
        """The `Capabilities` of a hosted device (by id) or of a type (see `pysdrlib.capabilities`). Opens nothing"""
        worker = self.workers.get(name)
        if worker is not None:
            with worker.lock:
                return worker.device.caps
        if name not in self.types():
            raise err.NoDevice(f"no device or type {name!r} here (types: {', '.join(self.types()) or 'none'})")
        caps = self._class_caps(name)
        if caps is None:
            raise err.NotSupported(f"what a {name} can do is known only once it is open")
        return self.frontends.apply(caps, name)

    def _class_caps(self, dtype):
        """What a radio of this driver can do, before opening one (None if that cannot be told)"""
        try:
            return devices.get(dtype).Device().caps
        except Exception:
            self.log.debug("no capabilities known for %s before it is open", dtype, exc_info=True)
            return None

    def choose(self, dtype=None, serial=None, label=None, need=None, want=None):
        """The radios a client could use for this request, best first: `[(kind, target, caps)]` with kind "hosted" (a
        `DeviceWorker` nobody controls) or "unit" (a `DeviceInfo` attached and not hosted). A radio meets the request when it
        is of type `dtype`, its serial is `serial` and its label contains `label` (case ignored), and meets all of `need`; those
        that meet most of `want` come first, attached ones before hosted ones (a free hosted radio is one a client left open). Raises `err.NoDevice` saying why when none do."""
        need, want = choose.normalize(need, "need"), choose.normalize(want, "want")
        wish = {**need, **want}     # what to rank by: of radios that meet the need, the nearest to it (and to `want`, which goes further)
        if dtype is not None and dtype not in self.types():
            raise err.NoDevice(f"device type {dtype!r} is not available on this server (have: {', '.join(self.types())})",
                               reason="no_type")
        self.scan()     # what is attached now
        reasons, found = [], []

        def consider(kind, target, driver, name, unit_serial, caps):
            if dtype is not None and driver != dtype:
                return
            if serial is not None and str(unit_serial) != str(serial):
                return
            if not self._matches(name, label):
                return
            if kind == "unit":
                caps = self.frontends.apply(caps, driver, unit_serial, name)
            who = f"{driver}: {name}" + (f" (serial {unit_serial})" if unit_serial else "")
            bad = choose.problems(caps, need) if caps is not None else []
            if bad:
                reasons.append(f"{who}: {'; '.join(bad)}")
            else:
                found.append((choose.rank(caps, wish), kind == "hosted", len(found), kind, target, caps))

        for w in self.workers.values():
            if w.token is not None or isinstance(w, RelayWorker):
                continue    # someone controls it (or it is another server's)
            consider("hosted", w, w.type, type(w.device).NAME, w.serial(), w.device.caps)
        unknown = {}
        for w in self.workers.values():
            if not w.serial():
                unknown[w.type] = unknown.get(w.type, 0) + 1
        by_driver = {}
        for info in (self._attached or {}).values():
            if info.serial and info.serial in self._hosted_serials():
                continue
            if not info.serial and unknown.get(info.driver):    # one of these is already open: take it to be this one
                unknown[info.driver] -= 1
                continue
            if info.driver not in by_driver:
                by_driver[info.driver] = self._class_caps(info.driver)
            consider("unit", info, info.driver, info.label, info.serial, by_driver[info.driver])
        if not found:
            what = ", ".join(f"{k}={v}" for k, v in (("type", dtype), ("serial", serial), ("label", label)) if v is not None)
            what = (what + "; " if what else "") + f"need {need}" if need else what
            if reasons:
                raise err.NoDevice(f"no radio on this server meets the request ({what}): " + " | ".join(reasons),
                                   reason="unmet")
            attached = self.available()
            raise err.NoDevice(f"no radio on this server is free for the request ({what or 'any'}); "
                               f"attached: {', '.join(i['label'] for i in attached) or 'none'}",
                               reason="none_free" if attached else "none_attached")
        found.sort(key=lambda f: f[:3])
        return [(f[3], f[4], f[5]) for f in found]

    def _pick_key(self, kind, target):
        """A candidate's `key`: names that radio to `open_matching(pick=...)`"""
        if kind == "hosted":
            return f"hosted:{target.id}"
        return "unit:" + "|".join(str(part) for part in self._key(target))

    def candidates(self, dtype=None, serial=None, label=None, need=None, want=None):
        """`choose` for a client that has not decided which server to use: the radios that fit the request, best first, as
        dicts of `kind` ("unit" attached, "hosted" open and uncontrolled), `driver`, `label`, `serial`, `id` (a hosted one's),
        `rank` (`choose.rank`, comparable between servers), `granted` and `key` (give it to `open_matching` as `pick` to open
        that radio and no other). Opens nothing; raises `err.NoDevice` like `choose`"""
        need, want = choose.normalize(need, "need"), choose.normalize(want, "want")
        wish = {**need, **want}
        out = []
        for kind, target, caps in self.choose(dtype, serial, label, need, want):
            if kind == "hosted":
                info = {"driver": target.type, "label": type(target.device).NAME, "serial": target.serial(), "id": target.id}
            else:
                info = {"driver": target.driver, "label": target.label, "serial": target.serial, "id": None}
            out.append({"kind": kind, **info, "key": self._pick_key(kind, target), "rank": list(choose.rank(caps, wish)),
                        "granted": choose.granted(caps, wish) if caps is not None else None})
        return out

    def _give_back(self, kind, worker):
        """Let go of a radio `open_matching` took but cannot use: a hosted one is released, one it opened is closed"""
        if kind == "hosted":
            worker.release(wait=False)
        else:
            self.workers.pop(worker.id, None)
            worker.close()

    @staticmethod
    def _unit_open_args(unit, kwargs):
        """What to `open` an attached radio with: what the scan says picks it out, and the caller's other arguments. One that
        would pick another unit than the one chosen is refused"""
        extra = dict(kwargs or {})
        for name in _UNIT_ARGS:
            if name not in extra:
                continue
            chosen = unit.serial if name.startswith("serial") else None
            chosen = unit.open_args.get(name, chosen)
            if chosen is None or str(extra.pop(name)) != str(chosen):
                raise err.InvalidValue(f"open({name}=...) would pick another radio than the one chosen "
                                       f"({unit.label}): say which with serial= or label= when connecting")
        return {**extra, **unit.open_args}

    def open_matching(self, dtype=None, serial=None, label=None, need=None, want=None, program=None, init_args=(),
                      init_kwargs=None, wire=None, pick=None, client=False, args=(), kwargs=None):
        """Open (or take over, if it is hosted and nobody controls it) the best radio for the request (see `choose`).
        pick: the `key` of one of `candidates`: open that radio or none, `err.Busy` if it no longer fits the request or is
        no longer free (a client that compared servers by `candidates` then tries its next best, which may be elsewhere).
        init_args/init_kwargs, args/kwargs: for the driver's constructor and `open` of a radio this opens. One taken over is
        open already: the constructor's are not used on it, and with arguments for `open` it is passed over.
        -> (worker, token, granted) where `granted` is what the radio can do nearest to `want` (and `need`)"""
        need, want = choose.normalize(need, "need"), choose.normalize(want, "want")
        last = None
        try:
            candidates = self.choose(dtype, serial, label, need, want)
        except err.NoDevice as e:
            if pick is None:
                raise
            raise err.Busy(f"the radio picked is no longer free for the request: {e}") from e
        if pick is not None:
            candidates = [c for c in candidates if self._pick_key(c[0], c[1]) == pick]
            if not candidates:
                raise err.Busy("the radio picked has been taken or has gone since it was offered")
        wish = {**need, **want}
        for i, (kind, target, caps) in enumerate(candidates):
            open_kwargs = None
            if kind != "hosted":   # outside the try: a refused argument is the answer, not a radio that failed
                if client:
                    self._vet(target.driver, init_args, init_kwargs, args, kwargs)
                open_kwargs = self._unit_open_args(target, kwargs)
            elif args or any(not (name in ("serial", "serial_number") and str(value) == str(target.serial()))
                             for name, value in (kwargs or {}).items()):
                last = err.InvalidValue(f"{target.id} is open already: it takes no open() arguments")
                continue
            try:
                if kind == "hosted":
                    worker, token = target, target.claim(program)
                    worker.need, worker.want = need or None, want or None
                    self.log.info("%s: taken over by %s", worker.id, program or "a client")
                else:
                    worker, token = self.open_device(target.driver, init_args, init_kwargs, args, open_kwargs,
                                                     controlled=True, wire=wire, program=program, need=need, want=want, unit=target)
            except Exception as e:      # taken, gone since the scan, in use by another process, no permission...: next best
                self.log.warning("could not open %s: %s", getattr(target, "label", getattr(target, "id", target)), e)
                last = e
                continue
            live = worker.device.caps
            bad = choose.problems(live, need) if need else []
            if bad:     # the unit is not quite what its driver's class said: it refined its capabilities once open
                self.log.warning("%s does not meet the need once open: %s", worker.id, "; ".join(bad))
                last = err.NoDevice(f"{worker.id}: {'; '.join(bad)}")
                self._give_back(kind, worker)
                continue
            if wish and any(choose.rank(c, wish) < choose.rank(live, wish) for _, _, c in candidates[i + 1:]):
                # opened, it does less of `want` than the class said (discrete rates, a narrower tuner) and a later candidate
                # is expected to do more: let that one have it
                self.log.info("%s does less of the request once open than the next candidate is expected to", worker.id)
                last = err.NoDevice(f"{worker.id} meets less of `want` than another radio")
                self._give_back(kind, worker)
                continue
            granted = choose.granted(live, {**need, **want}) if (want or need) else {}
            return worker, token, granted
        raise err.NoDevice(f"every radio that fits the request failed to open: {last}")

    def relay(self, address, device=None, *, open=None, control="auto", name=None, timeout=5.0, transport="auto"):
        """Host a device of another server here, so programs on this machine share one connection to it (see `RelayWorker`).

        address: the far server's endpoint. device: the id of a device it hosts (e.g. "hackrf-0"); or open: a device type to
        open there instead (the relay then controls it, and closing the relay closes it).
        control: take control of the device if it is free ("auto"), insist on it (True: `err.Busy` if someone has it), or only
        watch it (False: local programs can receive but not change anything).
        name: the id it has here (default: the far device's). Returns the `RelayWorker`.
        """
        if len(self.workers) >= self.max_devices:
            raise err.Busy(f"this server hosts {len(self.workers)} devices, the most it allows (max_devices)")
        if (device is None) == (open is None):
            raise ValueError("give exactly one of `device` (a hosted device's id) or `open` (a device type to open there)")
        upstream = RemoteDevice(address, open, id=device, timeout=timeout, transport=transport)
        upstream.open()
        try:
            if open is None and control:
                try:
                    upstream.claim()
                except err.Busy:
                    if control is True:
                        raise
            dev_id = base = name or upstream.id
            n = 0
            while dev_id in self.workers:
                n += 1
                dev_id = f"{base}-r{n}"
            worker = RelayWorker(self, dev_id, upstream, owns=open is not None, shm=self.shm, shm_samples=self.shm_samples)
        except BaseException:
            upstream.close() if open is not None else upstream.detach()
            raise
        self.workers[worker.id] = worker
        self.log.info("relaying %s of %s as %s", upstream.id, address, worker.id)
        return worker

    def _worker(self, msg) -> DeviceWorker:
        dev_id = msg.get("device")
        if dev_id not in self.workers:
            raise err.NoDevice(f"no hosted device {dev_id!r}")
        return self.workers[dev_id]

    def _controller(self, msg) -> DeviceWorker:
        worker = self._worker(msg)
        if not worker.is_controller(msg.get("token")):
            raise err.NotController(f"not the controller of {worker.id}")
        worker.touch()
        return worker

    def _dispatch(self, msg):
        op = msg.get("op")
        if op == "hello":
            from .. import __version__
            if "version" in msg:   # (a client from before it sent its version checks ours itself)
                why = protocol.mismatch(protocol.VERSION, __version__, msg["version"], msg.get("pysdrlib"), "client")
                if why:
                    self.log.warning("refused a client: %s", why)
                    raise err.ProtocolError(why)
            return {"version": protocol.VERSION, "pysdrlib": __version__, "lease": self.lease, "types": self.types()}
        if op == "metrics":
            return self.metrics(msg.get("device"))
        if op == "list":
            return {"types": self.types(), "devices": [w.status() for w in self.workers.values()],
                    "available": self.available()}
        if op == "caps":
            return self.caps_of(msg.get("device")).json()
        if op == "choose":
            return {"candidates": self.candidates(msg.get("type"), msg.get("serial"), msg.get("label"), msg.get("need"),
                                                  msg.get("want"))}
        if op == "open":
            program = _program(msg.get("program"))
            granted = None
            hosted = set(self.workers)
            if any(msg.get(k) is not None for k in ("serial", "label", "need", "want", "pick")) or msg.get("type") is None:
                worker, token, granted = self.open_matching(
                    msg.get("type"), msg.get("serial"), msg.get("label"), msg.get("need"), msg.get("want"), program,
                    msg.get("init_args", []), msg.get("init_kwargs"), msg.get("wire"), pick=msg.get("pick"), client=True,
                    args=msg.get("args", []), kwargs=msg.get("kwargs"))
                self.log.info("%s: %s opened by %s", worker.id, worker.capabilities.get("name"), program or "a client")
            else:
                worker, token = self._open_type(
                    msg.get("type"), msg.get("init_args", []), msg.get("init_kwargs"),
                    msg.get("args", []), msg.get("kwargs"), wire=msg.get("wire"), program=program)
            added = worker.id not in hosted    # (not one taken over)
            if added:     # it goes when its client does
                worker.transient = True
            return {"device": worker.id, "added": added, "token": token, "lease": self.lease, "endpoints": worker.endpoints,
                    "type": worker.type, "granted": granted}
        if op == "attach":
            worker = self._worker(msg)
            if msg.get("program"):
                self.log.info("%s: %s attached", worker.id, _program(msg.get("program")))
            return {"device": worker.id, "type": worker.type, "endpoints": worker.endpoints,
                    "controlled": worker.token is not None, "wire": protocol.wire_name(worker.wire)}
        if op == "claim":
            program = _program(msg.get("program"))
            self.log.info("%s: claimed by %s", _clean(msg.get("device")), program or "a client")
            return {"token": self._worker(msg).claim(program), "lease": self.lease}
        if op == "release":
            worker = self._controller(msg)
            self.log.info("%s: released by its controller", worker.id)
            worker.release(wait=False)
            return None
        if op == "ping":
            self._controller(msg)
            return {"lease": self.lease}
        if op == "close":
            worker = self._controller(msg)
            self.log.info("%s: closed by its controller", worker.id)
            self._close_worker(worker)
            return None
        raise ValueError(f"unknown op {op!r}")
