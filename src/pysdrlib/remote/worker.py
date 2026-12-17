"""One device hosted by a server: who controls it, its control and TX sockets, and its streams starting and stopping.
What it receives is published by its `publisher.Publisher`.
"""
import errno
import hmac
import inspect
import math
import secrets
import socket
import sys
import threading
import time

import zmq

from .. import err
from .. import logger
from . import protocol
from . import settings
from ._server_common import take_request, unpack_request
from .publisher import Publisher


class Sockets:
    """Where a server's sockets are made and bound"""
    def __init__(self, context, scheme: str, host: str, port_range=None):
        """scheme, host: of the server's bind (for ipc, host is the path)"""
        self.context = context
        self.scheme, self.host = scheme, host
        self.port_range = port_range

    def socket(self, kind):
        sock = self.context.socket(kind)
        sock.setsockopt(zmq.LINGER, 0)
        # A client whose machine vanished must not stay "connected" (and so keep a radio open) for ever
        sock.setsockopt(zmq.TCP_KEEPALIVE, 1)
        sock.setsockopt(zmq.TCP_KEEPALIVE_IDLE, 15)
        sock.setsockopt(zmq.TCP_KEEPALIVE_INTVL, 5)
        sock.setsockopt(zmq.TCP_KEEPALIVE_CNT, 3)
        return sock

    def bind(self, sock, name) -> str:
        """Bind a device socket, -> the endpoint to advertise to clients"""
        if self.scheme == "ipc":
            sock.bind(f"ipc://{self.host}.{name}")
            return f"ipc://{self.host}.{name}"
        base = f"tcp://{self.host}"
        if not self.port_range:
            return f"tcp://{{host}}:{sock.bind_to_random_port(base)}"
        low, high = self.port_range
        for port in range(low, high + 1):   # the lowest free, so a firewall rule or a tunnel can be written ahead
            try:
                sock.bind(f"{base}:{port}")
            except zmq.ZMQError as e:   # (Windows refuses one in use by another process, or reserved, with EACCES)
                if e.errno != zmq.EADDRINUSE and not (sys.platform == "win32" and e.errno == errno.EACCES):
                    raise
                continue
            return f"tcp://{{host}}:{port}"
        raise zmq.ZMQError(zmq.EADDRINUSE, f"no free port in {low}-{high} for a device socket: widen --port-range, or "
                                           f"host fewer devices (--max-devices)")

def remote_methods(device) -> list:
    """The names a client may call on a hosted device: the generic ones, and what its driver declares (its stage gain
    setters, its settings' methods and `REMOTE_METHODS`)"""
    cls, caps = type(device), device.caps
    names = set(protocol.REMOTE_METHODS) | set(cls.REMOTE_METHODS)
    for declared in (cls.CAPS, caps):   # (an open device may have stages its class doesn't)
        if declared is not None:
            names |= {f"set_{d}_{stage.lower()}_gain" for d, stages in declared.gains.items() for stage in stages}
    for setting in caps.settings.values():
        names |= {setting.method, setting.getter}
    return sorted(n for n in names if n and not n.startswith("_") and n not in protocol.LOCAL_METHODS
                  and callable(getattr(cls, n, None)))

def _chain_list(caps) -> list:
    """The chains of a radio as `list` shows them"""
    def port_name(c):   # the named port the chain is on (None: none named for it)
        return next((n for n, p in caps.ports.items() if p.channel == c.channel and getattr(p, c.direction) is not None
                     and getattr(p, c.direction) == (True if c.port is None else c.port)), None)
    return [{"direction": c.direction, "port": c.port, "port_name": port_name(c), "channel": c.channel, "name": c.name,
             "lo": c.lo, "invert": c.invert, "polarization": c.polarization, "antenna": c.describe()} for c in caps.chains]


def _find_gain_result(worker, result, kwargs):
    """`find_gain`'s reports (`report=True`), as JSON"""
    if not kwargs.get("report"):
        return result
    return {ch: r.to_dict() for ch, r in result.items()} if isinstance(result, dict) else result.to_dict()


def _tx_stats_result(worker, result, kwargs):
    """What a client's `stop_tx(drain=True)` waits for: the block the device has taken"""
    return {**result, "block": worker.tx_taken}


# what a call's result is made into before it is sent: method -> (worker, result, the call's kwargs) -> result
_RESULT = {"find_gain": _find_gain_result, "get_tx_stats": _tx_stats_result}
# the calls that start or stop a stream, which the server logs with who made them
_LOGGED = frozenset({"start_rx", "stop_rx", "start_tx", "stop_tx"})


class DeviceWorker:
    """One hosted device: its control socket, RX stream socket, and ownership state"""
    program = None      # name the controller gave for the program it runs (see `Server.open_device`), None if not told
    need = None         # what that program said it needs ...
    want = None         # ... and would like (see `choose`)
    unit = None         # the `DeviceInfo` of the radio it hosts, when it was picked from the attached ones
    transient = False   # opened for a client: closed once nobody controls it or listens (see `Server._expire_leases`)

    def __init__(self, net: Sockets, dev_id: str, dtype: str, device, wire="native", shm=True, shm_samples=None, allow_tx=False):
        self.id = dev_id
        self.type = dtype
        self.device = device
        self.log = logger.new(f"remote.worker.{dev_id}")
        self.lock = threading.RLock()           # serializes calls into the device
        self._owner_lock = threading.Lock()     # guards who controls it (never held while calling the device)
        self._last_look = None                  # what `status` last saw of the device, shown while it is busy
        self.caps_seen = device.caps            # its capabilities as last asked, for when it is busy
        self.token = None                       # controller token, None if uncontrolled
        self.controller_peer = None             # "host:port" its controller last spoke from (None: not known, or a local socket)
        self._peer = None                       # where the request the control thread is answering came from
        self.last_seen = time.monotonic()
        self.last_used = self.last_seen         # when it last had a controller or a subscriber
        self._expired = None                    # the controller whose lease ran out, while it may come back (`expire`)
        self.streaming = threading.Event()
        self._stop = threading.Event()
        self._reply_stream = None               # the change the request being answered made (control thread only) ...
        self._reply_now = None                  # ... and how it left the device
        self.allow_tx = allow_tx                # let a client transmit (`Server(allow_tx=)`)
        self.tx_refused = 0                     # TX blocks dropped: not from the controller, or not transmitting
        self.tx_taken = -1                      # the sequence number of the last block given to the device
        self._tx_floor = (None, 0)              # (a controller's token, the first of its blocks not stopped)
        self._tx_busy = threading.Lock()        # held while a TX block is given to the device (`_settle_tx`)
        self.hosted_at = time.monotonic()
        self.counters = dict.fromkeys(          # what passed through, since hosted (see `metrics`)
            ("tx_samples", "tx_blocks", "calls", "errors"), 0)
        socks = []   # (closed if it isn't hosted: a socket left open holds the server's context, which can't end)
        try:
            self.ctrl = net.socket(zmq.ROUTER)
            socks.append(self.ctrl)
            xpub = net.socket(zmq.XPUB)
            socks.append(xpub)
            self.publisher = Publisher(xpub, dev_id, device, self.lock, self.streaming, self._stop,
                                       self._rate, self.log, protocol.resolve_wire(wire, device), shm, shm_samples)
            self.ctrl.setsockopt(zmq.MAXMSGSIZE, settings.worker.MAX_REQUEST_BYTES)
            self.tx = net.socket(zmq.PULL)
            socks.append(self.tx)
            self.tx.setsockopt(zmq.RCVHWM, protocol.TX_RECV_BLOCKS)
            self.tx.setsockopt(zmq.MAXMSGSIZE, settings.worker.MAX_TX_BLOCK_BYTES)
            self.endpoints = {
                "ctrl": net.bind(self.ctrl, f"{dev_id}.ctrl"),
                "rx": net.bind(xpub, f"{dev_id}.rx"),
                "tx": net.bind(self.tx, f"{dev_id}.tx"),
            }
            self.capabilities = self._capabilities()
        except BaseException:
            for sock in socks:
                sock.close(0)
            raise
        self.publisher.hear_controls()
        self._threads = [
            threading.Thread(target=self._control_loop, name=f"pysdrlib-{dev_id}-ctrl", daemon=True),
            threading.Thread(target=self.publisher.run, name=f"pysdrlib-{dev_id}-rx", daemon=True),
            threading.Thread(target=self._tx_loop, name=f"pysdrlib-{dev_id}-tx", daemon=True),
        ]
        for t in self._threads:
            t.start()

    # --- what its publisher knows --- #
    @property
    def wire(self):
        """The format RX blocks are published in"""
        return self.publisher.wire

    @wire.setter
    def wire(self, fmt):
        self.publisher.wire = fmt

    @property
    def health(self):
        """Of its receive stream (`protocol.Health`, in `list`)"""
        return self.publisher.health

    @property
    def shm_enabled(self):
        """Whether clients on this machine are offered the samples in shared memory"""
        return self.publisher.shm_enabled

    # --- ownership --- #
    def claim(self, program=None, need=None, want=None) -> str:
        """Make a new controller token the owner. program, need, want: what it says it runs and needs (see
        `Server.open_device`). Raises `err.Busy` if the device already has a controller"""
        with self._owner_lock:
            if self.token is not None:
                raise err.Busy(f"{self.id} already has a controller" + (f" ({self.program})" if self.program else ""))
            self.program, self.need, self.want = program, need or None, want or None
            self.controller_peer = None     # where its controller last spoke from (the server notes it)
            self._expired = None            # (a new controller: the one gone silent can no longer come back)
            self.token = secrets.token_hex(16)
            self.last_seen = time.monotonic()
            return self.token

    def in_use(self) -> bool:
        """Whether anyone controls it or listens to it"""
        return self.token is not None or self.publisher.listened()

    def abandoned(self) -> bool:
        """Whether it was opened for a client, and nobody is left using it"""
        return self.transient and not self.in_use()

    def is_controller(self, token) -> bool:
        """Whether `token` is the current controller's. The controller whose lease ran out (`expire`) is again, if it
        comes back within `settings.server.RECLAIM_GRACE` and nobody has claimed the radio meanwhile"""
        # (compare_digest takes ASCII only, and raises for the rest: whatever a stranger sends, this answers)
        if not isinstance(token, str) or not token.isascii():
            return False
        current = self.token
        if current is not None:
            return hmac.compare_digest(current, token)
        return self._reclaim(token)

    def _reclaim(self, token) -> bool:
        with self._owner_lock:
            gone = self._expired
            if self.token is not None or gone is None or not hmac.compare_digest(gone["token"], token):
                return False
            if time.monotonic() - gone["since"] > settings.server.RECLAIM_GRACE:
                self._expired = None
                return False
            self.token, self.program, self.need, self.want = gone["token"], gone["program"], gone["need"], gone["want"]
            self._expired = None
            self.last_seen = time.monotonic()
        self.log.info("%s: %s is back, and in control again", self.id, protocol.describe_client(self.program, self.controller_peer))
        return True

    def expire(self):
        """The controller has been silent for its lease: it loses control, and transmitting stops (nobody is left to say
        what to send). Receiving goes on for whoever listens; the controller has it back if it returns within
        `settings.server.RECLAIM_GRACE` (`is_controller`), and `expired_unheard` stops it after that"""
        with self._owner_lock:
            if self.token is None:
                return
            self._expired = {"token": self.token, "program": self.program, "need": self.need, "want": self.want,
                             "since": time.monotonic()}
        self._forget_controller()
        threading.Thread(target=self._stop_streams, args=(True, ("tx",)), name=f"pysdrlib-{self.id}-expire", daemon=True).start()

    def expired_unheard(self, now) -> bool:
        """The controller that went silent didn't come back within the grace, and nobody listens either: stop receiving.
        -> whether it did"""
        with self._owner_lock:
            gone = self._expired
            if gone is None or now - gone["since"] <= settings.server.RECLAIM_GRACE:
                return False
            self._expired = None
        if self.token is None and not self.publisher.listened():
            threading.Thread(target=self._stop_streams, args=(True,), name=f"pysdrlib-{self.id}-expired", daemon=True).start()
            return True
        return False

    def touch(self):
        """Note that the controller is still there (renews its lease)"""
        self.last_seen = time.monotonic()

    def release(self, wait=True):
        """Drop the controller; stop streaming since nobody is left to manage it.
        wait=False: stop it in the background, so a radio slow to stop holds up nobody (the C2 thread answers everyone).
        A controller that claims the radio before that happens keeps its stream."""
        with self._owner_lock:
            self._expired = None
        self._forget_controller()
        if wait:
            self._stop_streams()
        else:
            threading.Thread(target=self._stop_streams, args=(True,), name=f"pysdrlib-{self.id}-release", daemon=True).start()

    def _forget_controller(self):
        with self._owner_lock:
            self.token = None
            self.program = self.need = self.want = None

    def _stop_streams(self, unless_claimed=False, which=("rx", "tx")):
        with self.lock:
            if unless_claimed and self.token is not None:
                return
            if "rx" in which:
                self.streaming.clear()
            for flag, stop in (("rx", self.device.stop_rx), ("tx", self.device.stop_tx)):
                if flag in which and self.device.state.get(flag):
                    try:
                        stop()
                    except Exception:
                        self.log.exception("stop_%s failed during release", flag)
                    if flag == "tx":
                        self._settle_tx()

    def _settle_tx(self):
        """Wait for the TX thread to be done with the block it has, after `stop_tx` (call with `lock` held, so no stream
        starts meanwhile): the rest of that block would go out in the next one"""
        with self._tx_busy:
            pass

    def serial(self):
        """The serial number of the radio, when the driver or the scan told us it"""
        if self.unit is not None and self.unit.serial:
            return self.unit.serial
        return self.caps_seen.info.get("serial")

    def current_caps(self):
        """The device's `Capabilities`; as last seen while a call into it is under way (this never waits long)"""
        if self.lock.acquire(timeout=settings.worker.STATUS_WAIT):
            try:
                self.caps_seen = self.device.caps
            finally:
                self.lock.release()
        return self.caps_seen

    # --- description --- #
    def _capabilities(self):
        cls = type(self.device)
        methods = {}
        for name in remote_methods(self.device):
            doc = (getattr(cls, name).__doc__ or "").strip().splitlines()
            methods[name] = {"doc": doc[0] if doc else "", "readonly": protocol.is_readonly(name)}
        return {
            "id": self.id,
            "type": self.type,
            "name": cls.NAME,
            "can_transmit": self.allow_tx and bool(self.device.caps.channels.get("tx")),   # (as opened: a sim may)
            "duplex": cls.DUPLEX,
            "methods": methods,
            "native_wire": protocol.wire_name(protocol.resolve_wire("native", self.device)),
            "shm": self.shm_enabled,
            "shm_host": socket.gethostname(),
            "endpoints": self.endpoints,
        }

    def _now(self) -> dict:
        """How the device is: what a reply to a change says, and `status` (from what the device keeps: no hardware calls)"""
        dev = self.device
        return {"state": dict(dev.state), "freq": dev.get_rx_freq(), "rate": dev.get_rx_sample_rate(),
                "rx_channels": list(dev.rx_channels), "tx_channels": list(dev.tx_channels)}

    def _tx_tuning(self, caps) -> dict:
        """`{"tx": {"freq", "rate"}}` for a radio with no receiver, whose receive tuning says nothing"""
        if caps.channels.get("rx", 0) or not caps.channels.get("tx", 0):
            return {}
        return {"tx": {"freq": self.device.get_tx_freq(), "rate": self.device.get_tx_sample_rate()}}

    def _look(self):
        """-> (what `status` says of the device, whether it was busy). While a call into the device is under way (a slow
        stop_rx...), what was last seen of it"""
        if not self.lock.acquire(timeout=settings.worker.STATUS_WAIT):
            seen = self._last_look or {"name": type(self.device).NAME, **self._now(), "serial": None, "chains": [], "description": ""}
            return seen, True
        try:
            self.caps_seen = self.device.caps
            self._last_look = {"name": type(self.device).NAME, **self._now(), "serial": self.serial(),
                               "chains": _chain_list(self.caps_seen), "description": self.caps_seen.description,
                               **self._tx_tuning(self.caps_seen)}
            return self._last_look, False
        finally:
            self.lock.release()

    def status(self) -> dict:
        """What `list` shows clients: id, type, name, state, frequency, sample rate, channels, wire format, chains, serial,
        description, `tx` (the transmit frequency and rate of a radio with no receiver), health and who controls it (`program`, and `client`, the address it last spoke from). `busy` is set when the device is in a call, and the rest is as last seen"""
        seen, busy = self._look()
        out = {"id": self.id, "type": self.type, **seen, "wire": protocol.wire_name(self.wire), "health": self.health,
               "controlled": self.token is not None, "program": self.program, "client": self.controller_peer if self.token else None,
               "need": self.need, "want": self.want}
        if busy:
            out["busy"] = True
        return out

    def metrics(self):
        """What has passed through since the device was hosted: samples published (to how many subscribers, over the
        socket and in shared memory), what the device itself dropped or missed, what was transmitted, control calls.
        For a dashboard, or to tell a network problem (dropped_blocks on a client) from a radio's (device.dropped)"""
        c = dict(self.counters)
        device = None
        if self.lock.acquire(timeout=settings.worker.STATUS_WAIT):   # the device's own counts, between calls into it
            try:
                st = self.device.stats if self.device.state.get("rx") else None
                if st is not None:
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
            "client": self.controller_peer if self.token else None,
            "rx": self.publisher.metrics(),
            "device": device,
            "tx": {"samples": c["tx_samples"], "blocks": c["tx_blocks"], "refused": self.tx_refused, "device": tx},
            "control": {"calls": c["calls"], "errors": c["errors"]},
        }

    def _bounded_find_gain(self, args, kwargs) -> dict:
        """A client's arguments to `find_gain`, by name (however they were passed), with every read it makes bounded"""
        bound = inspect.signature(self.device.find_gain).bind(*args, **kwargs)
        bound.apply_defaults()
        given = dict(bound.arguments)
        if given["capture"] is not None:   # (samples a reply can't carry: the client reads them from the stream)
            raise err.InvalidValue("find_gain: capture is read by the client, over the stream, not by the server")
        count = given["count"]
        for name, low in (("count", 1), ("confirm", 0), ("skip", 0)):
            value = given[name]
            if name == "confirm" and value is None and isinstance(count, int):   # its default, 4 * count, within the limit
                value = given[name] = min(4 * count, settings.worker.MAX_FIND_GAIN_SAMPLES)
            if type(value) is not int or not low <= value <= settings.worker.MAX_FIND_GAIN_SAMPLES:
                raise err.InvalidValue(f"find_gain: {name} is {low} to {settings.worker.MAX_FIND_GAIN_SAMPLES} samples on a server")
        channel = given["channel"]
        if isinstance(channel, list) and (not all(type(c) is int for c in channel) or len(set(channel)) != len(channel)):
            raise err.InvalidValue("find_gain: channel is a channel, or a list naming each once")
        timeout = given["timeout"]
        usable = isinstance(timeout, (int, float)) and math.isfinite(timeout) and timeout >= 0
        given["timeout"] = min(float(timeout), settings.worker.MAX_CALL_SECONDS) if usable else settings.worker.MAX_CALL_SECONDS
        return given

    # --- control socket --- #
    def _control_loop(self):
        while not self._stop.is_set():
            try:
                if not self.ctrl.poll(settings.server.POLL_MS):
                    continue
                ident, self._peer, frames = take_request(self.ctrl)
                req_id = None
                try:
                    msg = unpack_request(frames)
                    req_id = msg.get("id")
                    self._reply_stream = self._reply_now = None
                    result = self._handle(msg)
                    reply = protocol.ok(req_id, result, self._reply_stream, self._reply_now)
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
            self.controller_peer = self._peer or self.controller_peer
        if op == protocol.Op.CAPABILITIES:
            return self.capabilities
        if op == protocol.Op.STATUS:
            return self.status()
        if op == protocol.Op.METRICS:
            return self.metrics()
        if op == protocol.Op.CALL:
            return self._call(msg, token)
        if op == protocol.Op.SET_WIRE:
            if not controller:
                raise err.NotController(f"`set_wire` requires the controller of {self.id}")
            self.wire = protocol.resolve_wire(msg.get("format"), self.device)
            return protocol.wire_name(self.wire)
        raise ValueError(f"unknown op {op!r}")

    def _call(self, msg, token):
        method = msg.get("method")
        if not isinstance(method, str) or method not in self.capabilities["methods"]:
            raise AttributeError(f"{type(self.device).NAME} has no remote method {method!r}")
        changes = not protocol.is_readonly(method)

        def check():
            if changes and not self.is_controller(token):
                raise err.NotController(f"`{method}` requires the controller of {self.id}")
        check()
        if method == "start_tx" and not self.allow_tx:
            raise err.NotSupported("this server doesn't let clients transmit: its operator starts it with --allow-tx")
        args, kwargs = msg.get("args", []), msg.get("kwargs", {})
        if not isinstance(args, list) or not isinstance(kwargs, dict):
            raise ValueError("`args` is a list and `kwargs` an object")
        if method == "find_gain":   # it reads samples with the device locked: no more than a bounded look
            args, kwargs = (), self._bounded_find_gain(args, kwargs)
        with self.lock:
            check()   # again: control may have changed hands while this waited for the device
            # (a start_rx while receiving changes nothing: the stream, its indices and its rings carry on)
            starts = method == "start_rx" and not self._receiving()
            if method == "start_tx" and not self.device.state.get("tx"):
                self.tx_taken = -1
            if method == "stop_tx":
                after = kwargs.pop("after", None)
                if isinstance(after, int):
                    self._tx_floor = (token, after)
            try:
                result = getattr(self.device, method)(*args, **kwargs)
                if method == "stop_tx":
                    self._settle_tx()
                shaped = _RESULT.get(method)
                if shaped is not None:
                    result = shaped(self, result, kwargs)
                if method in _LOGGED:
                    self.log.info("%s: %s by %s", self.id, method, protocol.describe_client(self.program, self._peer))
                if starts:
                    self.publisher.new_stream()
                if changes:
                    self._reply_now = self._now()
                return result
            finally:
                self._reply_stream = self.publisher.take_changes()   # the caller gets its change in the reply, the rest on the stream
                if self.device.state.get("rx"):
                    self.streaming.set()

    def start(self):
        """Start receiving with nobody in control (`pysdrlib play --serve`): viewers see it as a controller's `start_rx`"""
        with self.lock:
            if not self._receiving():
                self.device.start_rx()
                self.publisher.new_stream()
                self.publisher.take_changes()
            self.streaming.set()

    # --- streaming --- #
    def _rate(self):
        """The receive sample rate (for sizing blocks)"""
        return self.device.get_rx_sample_rate()

    def _receiving(self):
        """Whether the device is receiving (call with `lock` held)"""
        return bool(self.device.state.get("rx"))

    def _tx_loop(self):
        """Hand the controller's TX blocks to the device. Its write blocks while the device's queue is full, which
        fills this socket's small queue and so holds the sender back (flow control end to end)"""
        while not self._stop.is_set():
            try:
                if self.tx.poll(settings.server.POLL_MS):
                    self._tx_block(self.tx.recv_multipart(copy=False))
            except zmq.ZMQError:
                if self._stop.is_set():
                    return
            except Exception:   # whatever a peer sends, this thread is what transmits for the controller
                if not self._stop.is_set():
                    self.log.exception("transmitting failed")

    def _tx_block(self, frames):
        """One message off the TX socket"""
        if len(frames) != 3:   # a block is a token, a header and the samples
            self.tx_refused += 1
            return
        token, header, payload = frames
        if not self.is_controller(token.bytes.decode(errors="replace")):
            self.tx_refused += 1
            if self.tx_refused == 1:
                self.log.warning("TX blocks from something other than the controller are dropped")
            return
        seq, _, samples, channel, _ = protocol.unpack_block(header.bytes, payload.buffer)
        with self._tx_busy:
            stopped, first = self._tx_floor
            if not self.device.state.get("tx") or (seq < first and token.bytes.decode(errors="replace") == stopped):
                self.tx_refused += 1
                return
            self._write(samples, channel)
            self.tx_taken = seq
            self.counters["tx_blocks"] += 1
            self.counters["tx_samples"] += samples.shape[-1]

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
        self.publisher.close()
        self.ctrl.close(0)
        self.tx.close(0)
        with self.lock:
            try:
                self._close_device()
            except Exception:
                self.log.exception("close failed")

    def _close_device(self):
        if self.device.state["open"]:
            self.device.close()
