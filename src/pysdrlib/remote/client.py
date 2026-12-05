"""pysdrlib client: use a device hosted by a pysdrlib server like a local one.

    sdr = pysdrlib.device("remote", "tcp://host:5555", "hackrf")   # a device type: this client controls it
    sdr.open()
    sdr.initialize(freq=100e6, rate=10e6)
    sdr.start_rx()
    samples = sdr.get_samples()

    view = pysdrlib.device("remote", "tcp://host:5555", id="hackrf-0")  # an already hosted device: a viewer
    view.open()                       # can read samples and `get_*`; view.claim() to take control if it is free

`RemoteDevice` is a `Device`, so code written for a local device works unchanged. Any other public
method of the hosted device (e.g. its per-stage gain setters) is reachable by name too.
"""
import collections
import contextlib
import functools
import inspect
import socket
import threading
import time
import weakref

import numpy as np
import zmq

from .. import err
from .. import logger
from ..base import caps as _caps
from ..base import convert
from ..base import device as _device
from ..base.device import Device
from ..base.stream import RxContext
from ..base.watchdog import StreamStats
from .. import choose
from . import protocol
from .. import shm

DEFAULT_TIMEOUT = 5.0
PULL_LIMIT = 256   # blocks taken from the socket per call (its receive high-water mark)
QUEUE_SECONDS = 0.5   # [s] of samples waiting past which a read that needs no more takes nothing in
STALE_LIMIT = 512     # blocks of the last stream that may still arrive after a new one is announced in a reply
FIND_GAIN_SECONDS = 30.0   # how much longer than `timeout` a server may take over `find_gain`
STALL_TIMEOUT = 2.0   # seconds without samples before `read` asks the server why (RemoteDevice.stall_timeout)
PROBE_TIMEOUT = 2.0   # seconds to wait for its answer before the server counts as gone


def _rx_synced(method):
    """Run a method that touches the receive state with its lock held: a program can read on one thread while another calls
    the device (start_rx, flush), and a server relaying a remote device does exactly that"""
    @functools.wraps(method)
    def locked(self, *args, **kwargs):
        with self._rx_lock:
            return method(self, *args, **kwargs)
    return locked


def _host_of(address: str):
    scheme, _, rest = address.partition("://")
    if scheme != "tcp":
        return None
    return rest.rpartition(":")[0]


class _Restarted(Exception):
    """A new stream started while a read of several channels was lining them up"""


class _Channel:
    """Request/reply over a DEALER socket. Thread-safe: one request at a time."""
    def __init__(self, endpoint: str, timeout: float):
        self.endpoint = endpoint
        self.timeout = timeout
        self.sock = zmq.Context.instance().socket(zmq.DEALER)
        self.sock.setsockopt(zmq.LINGER, 0)
        self.sock.connect(endpoint)
        self._id = 0
        self._lock = threading.Lock()

    def request(self, op, **fields):
        return self.exchange(op, **fields).get("result")

    def exchange(self, op, wait=None, **fields) -> dict:
        """`request`, returning the whole reply (its `result`, and the `stream` change a call made). wait: seconds to
        wait for it (default: the channel's timeout)"""
        with self._lock:
            if self.sock.closed:
                raise err.NotOpen(f"the connection to {self.endpoint} is closed")
            self._id += 1
            req_id = self._id
            self.sock.send(protocol.pack({"id": req_id, "op": op, **fields}))
            wait = self.timeout if wait is None else wait
            deadline = time.monotonic() + wait
            while True:
                left = deadline - time.monotonic()
                if left <= 0 or not self.sock.poll(int(left * 1000) + 1):
                    raise TimeoutError(f"no reply from {self.endpoint} to `{op}` within {wait}s")
                msg = protocol.unpack(self.sock.recv())
                if msg.get("id") == req_id:  # drop late replies to timed out requests
                    break
        if not msg.get("ok"):
            protocol.raise_error(msg.get("error", {}))
        return msg

    def close(self):
        with self._lock:   # a ZeroMQ socket is not closed under a thread that is using it
            self.sock.close(0)


def _hello(c2, address):
    """The server's `hello` (its protocol version, lease, device types); `err.ProtocolError` unless it speaks ours"""
    from .. import __version__
    info = c2.request("hello", version=protocol.VERSION, pysdrlib=__version__)   # a server refuses a version not its own
    why = protocol.mismatch(protocol.VERSION, __version__, info.get("version"), info.get("pysdrlib"), "server")
    if why:   # a server from before it checked
        raise err.ProtocolError(f"{address}: {why}")
    return info


class Client:
    """Talks to a server's C2 socket: discovery. Use `RemoteDevice` to work with a device."""
    def __init__(self, address: str, timeout=DEFAULT_TIMEOUT):
        self.address = address
        self._c2 = _Channel(address, timeout)
        self.info = _hello(self._c2, address)

    def types(self):
        """Device types the server can open"""
        return self.info["types"]

    def list(self):
        """Devices the server currently hosts"""
        return self._c2.request("list")["devices"]

    def available(self):
        """Radios attached to the server's machine as of its last scan: dicts with `driver`, `label`, `serial`, `index` and
        `hosted` (the id of the device that has it open, or None)"""
        return self._c2.request("list").get("available", [])

    def metrics(self, device=None):
        """What the server's devices (or the one with id `device`) have passed since hosted: see `Server.metrics`"""
        return self._c2.request("metrics", device=device)

    def caps(self, device):
        """The `Capabilities` of a device the server hosts (by id), or of a type it can open, without opening anything
        (see `pysdrlib.capabilities`)"""
        return _caps.from_json(self._c2.request("caps", device=device))

    def candidates(self, device=None, serial=None, label=None, need=None, want=None):
        """The server's radios that fit the request, best first, without opening any (see `Server.candidates`); raises
        `err.NoDevice` saying why when none do"""
        return self._c2.request("choose", type=device, serial=serial, label=label, need=need, want=want)["candidates"]

    def close(self):
        """Close the connection"""
        self._c2.close()

    def __enter__(self):
        return self
    def __exit__(self, *exc):
        self.close()


class RemoteDevice(Device):
    NAME = "pysdrlib Remote Device"

    def __init__(self, address: str, device=None, *, id=None, timeout=DEFAULT_TIMEOUT, init_args=(), init_kwargs=None, wire=None, tx_wire="native",
                 transport="auto", program=None, serial=None, label=None, need=None, want=None, pick=None):
        """
        address: server C2 endpoint, e.g. tcp://host:5555
        device: device type to open on the server (this client becomes its controller)
        id: id of an already hosted device to attach to (as a viewer) instead
        program: the name of the program you are running: the server shows it in `list` and its log, so others can tell who
              has a radio
        serial, label: which unit to open: the serial number, or part of the label (`pysdrlib client ADDRESS list` shows both).
              With these, `device` may be left out to take a unit of any driver.
        need, want: what the program needs (a radio that cannot is not used) and would like: dicts with `freq` (Hz, or a
              (low, high) pair), `rate`, `bandwidth`, `channels`, `tx`. The server opens the best radio that meets `need`
              (or takes over a free hosted one); `granted` says what it can do nearest to `want` and `need`.
        pick: the `key` of one of `Client.candidates`: open that radio and no other (`err.Busy` if it has been taken since).
        init_args/init_kwargs: passed to the device type's constructor on the server
        wire: RX wire format to request when opening a device type (default: the server's, normally the
              device's native layout). See `set_wire`.
        tx_wire: wire format the TX stream is sent in: "native" (the device's own layout, lossless: the device
              quantises to it anyway, and it is several times smaller than complex64), "complex64", "int8", ...
              See `set_tx_wire`.
        transport: how samples reach this client. "auto": from shared memory when the server is on this machine and
              offers it (any number of clients then read one copy, each at its own pace), else over the socket; "zmq":
              always over the socket; "shm": shared memory, or `err.NotSupported`.
        """
        choosing = any(v is not None for v in (serial, label, need, want, pick))
        if id is not None and (device is not None or choosing):
            raise ValueError("`id` attaches to a hosted device: it takes no `device`, `serial`, `label`, `need` or `want`")
        if id is None and device is None and not choosing:
            raise ValueError("give one of `device` (a type to open), `id` (a hosted device), or `serial`/`label`/`need`/`want` to choose a radio")
        self.program = program
        self.granted = None         # what the radio the server chose can do nearest to `want` (see `need`, `want`)
        self._choice = {k: v for k, v in (("serial", serial), ("label", label), ("need", choose.normalize(need, "need") or None),
                                          ("want", choose.normalize(want, "want") or None), ("pick", pick)) if v is not None}
        self.log = logger.new(f"device.{type(self).__name__}")
        self.device = None
        self.state = {"open": False, "rx": False, "tx": False}
        self._cf = None
        self._Fs = None

        self.address = address
        self.timeout = timeout
        self.type = device
        self.id = id
        self._target = (device, id)   # what each `open` connects to (a closed device opens the same way again)
        self.token = None
        self._added = False         # this client put the device on the server: `close` removes it
        self.capabilities = None
        self.server_version = None  # the server's pysdrlib (its hello)
        self.dropped_blocks = 0     # RX blocks lost between server and here (detected by sequence number)
        self._init = (list(init_args), dict(init_kwargs or {}))
        self._wire = wire
        protocol.wire_format(tx_wire) if tx_wire != "native" else None    # validate now
        self.tx_wire = tx_wire      # format of the TX stream we send ("native": the device's own layout)
        self.wire = None            # format of the RX stream, e.g. "int8" (see `refresh`)
        if transport not in ("auto", "zmq", "shm"):
            raise ValueError(f"transport is 'auto', 'zmq' or 'shm', not {transport!r}")
        self.transport = transport
        self._endpoints = None      # the sockets the server handed out (kept for a later claim)
        self._lost = {}             # channel -> samples lost between the server and here since start_rx
        self._rx_lock = threading.RLock()   # guards the receive state below (see `_rx_synced`)
        self._shm_mode = False      # samples come from shared memory (see `_subscribe`)
        self._rings = {}            # channel -> shm.ShmReader of the stream's ring
        self._retired = collections.deque(maxlen=32)   # names of the rings closed (an old stream's)
        self._pos = {}              # channel -> stream index of the next sample to read from its ring
        self._from_start = False    # read the rings from their first sample: of a stream this client saw (or made) start
        self._streams = 0           # counts the streams seen to start (a relay's server follows it)
        self._gen = None            # the server's number of the stream being received (None: it has not said)
        self._heard = False         # a block or notice has arrived on this connection
        self._stale = None          # blocks dropped so far while those of the last stream may still arrive (None: none may)
        self._closing = False       # `_teardown` is under way: no more reads
        self._host = _host_of(address)
        self._c2 = None
        self._ctrl = None
        self._sub = None
        self._last_seq = None
        self._bufs = {}             # channel -> deque of [index of first sample, samples] received, not yet read
        self._changes_seen = set()  # `seq` of the stream changes applied (see `_apply_change`)
        self._rx_last = {}          # channel -> index after the last sample received
        self._rx_time = None        # time.monotonic() of the last block
        self._idle_since = None     # time.monotonic() a read first found nothing, with no block yet (see `_rx_idle`)
        self._probed = 0.0          # time.monotonic() the server was last asked how the device is
        self.stall_timeout = STALL_TIMEOUT   # seconds without samples before `read` asks the server why; None: never
        self._tx = None             # PUSH socket for TX blocks (the controller's)
        self._tx_lock = threading.Lock()   # a ZeroMQ socket is not closed under a thread that is sending on it
        self._aligning = threading.local()   # this thread's multi-channel read: the stream it is lining up (see `_read_aligned`)
        self._tx_seq = 0
        self._beat = None
        self._beat_stop = threading.Event()
        self._init_generic()
        self._remote_caps = None

    def __str__(self):
        return f"{type(self).__name__}({self.id}@{self.address}): {self.state}"

    @property
    def is_controller(self):
        return self.token is not None

    # --- connection --- #
    def _endpoint(self, ep):
        if "{host}" in ep:
            if self._host is None:
                raise err.ProtocolError(f"server sent a {{host}} endpoint but {self.address} isn't tcp")
            ep = ep.replace("{host}", self._host)
        return ep

    def open(self, *args, **kwargs):
        """Connect to the server. For a device type: opens it on the server (args/kwargs go to the device's `open`)"""
        if self.state["open"]:
            self.log.warning("Device is already open!")
            return
        self.type, self.id = self._target
        self.capabilities = None
        self._added = False
        self._gen, self._heard, self._stale, self._closing = None, False, None, False
        self._changes_seen.clear()   # (another device numbers its changes from the start again)
        self._drop_received()
        self._c2 = _Channel(self.address, self.timeout)
        try:
            hello = _hello(self._c2, self.address)
            lease, self.server_version = hello["lease"], hello.get("pysdrlib")
            if self.id is None:
                res = self._c2.request("open", type=self.type, args=list(args), kwargs=kwargs,
                                       init_args=self._init[0], init_kwargs=self._init[1], wire=self._wire,
                                       program=self.program, **self._choice)
                self.token = res["token"]
                self._added = bool(res.get("added"))
                self.id = res["device"]
                self.type = res.get("type", self.type)
                self.granted = res.get("granted")
            else:
                if args or kwargs:
                    raise ValueError("an attached device is already open; open() takes no arguments")
                res = self._c2.request("attach", device=self.id, program=self.program)
            self._endpoints = res["endpoints"]
            self._connect(res["endpoints"])
            self.capabilities = self._ctrl.request("capabilities")
            self._subscribe()
            self.state["open"] = True
            _device._opened(self)
            self.refresh()
        except BaseException:
            if self.token and self._added:   # opened for us: don't leave it running with nobody to close it
                try:
                    self._c2.request("close", device=self.id, token=self.token)
                except Exception as e:
                    self.log.warning("could not close %s after failing to connect to it: %s", self.id, e)
            self._teardown()
            self.state.update(open=False, rx=False, tx=False)
            self.type, self.id = self._target
            raise
        if self.token:
            self._start_heartbeat(lease)

    def _connect(self, endpoints):
        self._ctrl = _Channel(self._endpoint(endpoints["ctrl"]), self.timeout)
        self._sub = zmq.Context.instance().socket(zmq.SUB)
        self._sub.setsockopt(zmq.LINGER, 0)
        self._sub.setsockopt(zmq.RCVHWM, 256)
        self._sub.connect(self._endpoint(endpoints["rx"]))
        self._last_seq = None
        self._connect_tx()

    def _connect_tx(self):
        """The socket the controller sends the samples it transmits on (made once there is a token, so also after `claim`)"""
        endpoints = self._endpoints or {}
        if self.token and self._tx is None and "tx" in endpoints:   # only the controller transmits
            self._tx = zmq.Context.instance().socket(zmq.PUSH)
            self._tx.setsockopt(zmq.LINGER, 0)
            self._tx.setsockopt(zmq.SNDHWM, 4)
            self._tx.connect(self._endpoint(endpoints["tx"]))

    def _subscribe(self):
        """Choose how samples arrive and subscribe to it: the notices of the server's shared-memory rings, or the blocks"""
        caps = self.capabilities
        local = (self._host is None or self._host in ("127.0.0.1", "localhost", "::1")
                 or caps.get("shm_host") == socket.gethostname())
        if self.transport == "shm" and not (caps.get("shm") and local):
            raise err.NotSupported(f"the server at {self.address} offers no shared memory to this machine")
        self._shm_mode = self.transport != "zmq" and bool(caps.get("shm")) and local
        topic = self.id.encode()
        self._sub.setsockopt(zmq.SUBSCRIBE, protocol.SHM_PREFIX + topic if self._shm_mode else topic)

    def _use_sockets(self, why):
        """Shared memory isn't available after all (the server is elsewhere, or could not make a segment): take blocks
        over the socket instead"""
        if not self._shm_mode:
            return
        if self.transport == "shm":
            raise err.NotSupported(f"shared memory: {why}")
        self.log.info("using the socket for samples (%s)", why)
        self._shm_mode = False
        topic = self.id.encode()
        self._sub.setsockopt(zmq.UNSUBSCRIBE, protocol.SHM_PREFIX + topic)
        self._sub.setsockopt(zmq.SUBSCRIBE, topic)
        self._close_rings()

    def _close_rings(self):
        for reader in self._rings.values():
            self._retired.append(reader.name)   # a notice of it still on its way must not bring it back
            reader.close()
        self._rings.clear()
        self._pos.clear()

    def close(self):
        """Disconnect. A device this client put on the server (by opening a type) is closed there, if this client still
        controls it. Any other stays hosted: control of it is given up, which stops what it had running"""
        self._ensure_open("close")
        if not self._added:
            return self.detach()
        try:
            # (given up first, as in `release`: a heartbeat answered while the server closes must not read as control lost)
            token, self.token = self.token, None
            if token:
                try:
                    self._c2.request("close", device=self.id, token=token)
                except (err.NotController, err.NoDevice) as e:   # it isn't ours to close any more
                    self.log.warning("%s was not closed on the server: %s", self.id, e)
        finally:
            self._teardown()
            self.state.update(open=False, rx=False, tx=False)

    def detach(self):
        """Disconnect without closing the hosted device (`close` closes one this client put there). A controller
        gives up control first, which stops what it had running, as `release` does. The server closes a device a client opened
        once nobody is left on it for its lease"""
        self._ensure_open("detach")
        try:
            if self.token:
                self.release()
        finally:
            self._teardown()
            self.state.update(open=False, rx=False, tx=False)

    def _teardown(self):
        _device._OPEN.pop(self, None)
        self._closing = True   # a read under way on another thread stops, and lets go of the receive state
        self._beat_stop.set()
        if self._beat is not None:
            self._beat.join()
            self._beat = None
        for name in ("_ctrl", "_c2"):
            ch = getattr(self, name)
            if ch is not None:
                ch.close()
                setattr(self, name, None)
        with self._rx_lock:   # closing a ring another thread is reading would crash
            self._close_rings()
            if self._sub is not None:
                self._sub.close(0)
                self._sub = None
        self._tx_epoch += 1   # a `write` under way on another thread ends
        self._tx_ahead = {}
        self._close_tx()
        self.token = None
        self._remote_caps = None

    def _start_heartbeat(self, lease):
        if not lease or lease <= 0:
            return
        stop = self._beat_stop = threading.Event()   # (its own: an older heartbeat must stay stopped)
        # Weakly: a device dropped without `close` must stop saying it is there, so the server frees the radio
        def beat(ref=weakref.ref(self), period=lease / 3, address=self.address, timeout=self.timeout, log=self.log):
            ch = _Channel(address, timeout)
            try:
                while not stop.wait(period):
                    dev = ref()
                    if dev is None:
                        break
                    token = dev.token
                    if token is None:
                        break
                    try:
                        ch.request("ping", device=dev.id, token=token)
                    except (err.NotController, err.NoDevice) as e:
                        dev._lost_control(token, e)
                        break
                    except Exception as e:
                        log.warning("heartbeat failed: %s", e)
                    dev = None      # not held while waiting
            finally:
                ch.close()
        self._beat = threading.Thread(target=beat, name="pysdrlib-heartbeat", daemon=True)
        self._beat.start()

    def _close_tx(self):
        with self._tx_lock:
            if self._tx is not None:
                self._tx.close(0)
                self._tx = None

    # --- ownership --- #
    def _lost_control(self, token, why):
        """The server no longer takes `token` (its lease ran out while we could not reach it, or the device was closed)"""
        if token is None or self.token != token:
            return
        self.token = None
        self._beat_stop.set()
        self.log.warning("no longer the controller of %s (%s): claim() it again to control it", self.id, why)

    def _still_controls(self):
        """Ask the server whether our token is still the controller's; forget it if not"""
        token = self.token
        if token is None:
            return False
        try:
            self._c2.request("ping", device=self.id, token=token)
        except (err.NotController, err.NoDevice) as e:
            self._lost_control(token, e)
            return False
        return True

    def claim(self):
        """Become the controller of an attached device (raises `err.Busy` if it has one)"""
        self._ensure_open("claim")
        if self._still_controls():
            return
        res = self._c2.request("claim", device=self.id, program=self.program)
        self.token = res["token"]
        self._connect_tx()
        self._start_heartbeat(res["lease"])

    def release(self):
        """Give up control (stops RX/TX on the server); stay attached as a viewer"""
        self._ensure_open("release")
        if not self.token:
            return
        token, self.token = self.token, None
        self._beat_stop.set()
        try:
            self._c2.request("release", device=self.id, token=token)
        except (err.NotController, err.NoDevice) as e:   # lost already
            self.log.warning("%s: nothing to release: %s", self.id, e)
        self._close_tx()   # only the controller transmits
        self.refresh()

    # --- remote calls --- #
    def _control(self):
        """The device's control channel (`err.NotOpen` once closed: another thread may close it between two calls)"""
        channel = self._ctrl
        if channel is None:
            raise err.NotOpen(f"{self.id} was closed")
        return channel

    # "auto" is `find_gain`, called as such: a server is given longer to answer it
    def set_rx_gain(self, gain=None, stage=None, channel=0, flush=False):
        if isinstance(gain, str) and gain == "auto" and stage is None:
            return self.find_gain(channel=channel)
        return self._call("set_rx_gain", gain, stage=stage, channel=channel, flush=flush)

    def initialize(self, freq=None, rate=None, rx_gain=None, tx_gain=None):
        auto = isinstance(rx_gain, str) and rx_gain == "auto"
        self._call("initialize", freq=freq, rate=rate, rx_gain=None if auto else rx_gain, tx_gain=tx_gain)
        if auto:
            self.find_gain()

    def find_gain(self, channel=0, count=65536, max_clip=1e-4, clip_level=0.98, headroom_db=0.0, confirm=None,
                  timeout=None, skip=0, capture=None):
        """The gain is found on the server; a `capture` is read here, over the stream"""
        args = dict(channel=channel, count=count, max_clip=max_clip, clip_level=clip_level, headroom_db=headroom_db,
                    confirm=confirm, timeout=timeout, skip=skip)
        found = self._call("find_gain", **args)
        if capture is None:
            return found
        multi = not np.isscalar(channel)
        found = {ch: found[str(ch)] if str(ch) in found else found[ch] for ch in channel} if multi else {channel: found}
        started = not self.state["rx"]
        if started:
            self.start_rx(channels=None if tuple(found) == (0,) and 0 in self.rx_channels else tuple(found))
        else:
            self.flush()
        try:
            x = self._checked_capture(found, int(capture), max_clip, clip_level, timeout, skip, multi)
        finally:
            if started and self.state["rx"]:
                self.stop_rx()
        return (found if multi else found[channel]), x

    set_rx_gain.__doc__, initialize.__doc__ = Device.set_rx_gain.__doc__, Device.initialize.__doc__

    def _call(self, method, *args, **kwargs):
        self._ensure_open(method)
        if self.capabilities is not None and method not in self.capabilities.get("methods", {}):
            raise err.NotSupported(f"the server at {self.address} runs pysdrlib {self.server_version or '(an older version)'}, "
                                   f"which has no {method}: update it (pip install -U pysdrlib)")
        extra = {}
        if method == "start_rx":
            extra["keeps_stream"] = True   # while receiving, it changes nothing here: the server need change nothing
            self.refresh()
            if not self.state["rx"]:   # what is still queued belongs to the last stream
                self._drop_received()
        # `write` runs here, and ends with the transmit stream it began in (as `Device.start_tx` and `stop_tx` have it)
        if method == "stop_tx" or (method == "start_tx" and not self.state["tx"]):
            self._tx_epoch += 1
            self._tx_ahead = {}
        if not protocol.is_readonly(method):
            self.__dict__.pop("_kept_ports", None)
        token = self.token
        if method == "find_gain":   # many reads: seconds at a low sample rate
            extra["wait"] = self.timeout + FIND_GAIN_SECONDS
        try:
            reply = self._control().exchange("call", method=method, args=list(args), kwargs=kwargs, token=token, **extra)
        except err.NotController:
            if token is not None:   # ours, or (through a relay) the far server's refusal? Ask
                with contextlib.suppress(Exception):
                    self._still_controls()
            raise
        result = reply.get("result")
        if reply.get("stream"):   # what the call changed in the stream: known before the next read
            with self._rx_lock:
                self._apply_change(reply["stream"])
        if method in ("set_rx_freq", "get_rx_freq"):
            self._cf = result
        elif method in ("set_rx_sample_rate", "get_rx_sample_rate"):
            self._Fs = result
        elif method in _SYNC_AFTER:
            self.refresh()
        return result

    def _rx_not_started(self):
        if not self.is_controller and self.state["open"]:   # a viewer: the controller may have started it since
            self.refresh()
            if self.state["rx"]:
                return
            raise err.NotStreaming(f"{self.id} isn't receiving on the server: its controller hasn't started it")
        super()._rx_not_started()

    def refresh(self):
        """Update `state`, the frequency and rate from the server (a viewer sees what the controller does)"""
        self._ensure_open("refresh")
        status = self._control().request("status")
        self.state.update(status["state"])
        self._cf = status["freq"]
        self._Fs = status["rate"]
        self.wire = status["wire"]
        self._rx_channels = tuple(status["rx_channels"])
        self._tx_channels = tuple(status["tx_channels"])
        return status

    def set_wire(self, fmt="native"):
        """Choose the RX stream's wire format for everyone watching: "native" (the device's own layout,
        lossless), "complex64", "int8", "int16", ... Narrower than the device's native is lossy.
        Controller only. Returns the format name."""
        self._ensure_open("set_wire")
        self.wire = self._control().request("set_wire", format=fmt, token=self.token)
        return self.wire

    def set_tx_wire(self, fmt="native"):
        """Choose the wire format of the TX stream this client sends (it is the controller's alone, so this is local):
        "native" (the device's own layout, lossless), "complex64", "int8", "int16", ... Narrower than the device's
        native is lossy. Returns the format name."""
        if fmt != "native":
            protocol.wire_format(fmt)
        self.tx_wire = fmt
        return self.tx_wire_name

    @property
    def tx_wire_name(self):
        """Name of the format TX blocks are sent in right now (with "native" resolved to the device's layout)"""
        return protocol.wire_name(self._tx_format())

    def _tx_format(self):
        if self.tx_wire != "native":
            return protocol.wire_format(self.tx_wire)
        try:
            return protocol.wire_format((self.capabilities or {}).get("native_wire"))
        except ValueError:   # no capabilities yet, or a layout with no wire name: complex64 always works
            return convert.FLOAT32

    def __getattr__(self, name):
        # Only reached when normal lookup fails: device-specific methods of the hosted device
        caps = self.__dict__.get("capabilities")
        if not name.startswith("_") and caps and name in caps["methods"]:
            def remote_method(*args, **kwargs):
                return self._call(name, *args, **kwargs)
            remote_method.__name__ = name
            remote_method.__doc__ = caps["methods"][name]["doc"]
            return remote_method
        raise AttributeError(f"{type(self).__name__} has no attribute {name!r}")

    def __dir__(self):
        caps = self.__dict__.get("capabilities")
        return sorted(set(super().__dir__()) | set(caps["methods"] if caps else ()))

    def get_rx_context(self, channel=0):
        """How the hosted radio receives on this channel (`RxContext`; see `Device.get_rx_context`). Raises
        `err.NotSupported` from a server whose pysdrlib is older than 0.5.1"""
        return RxContext.from_json(self._call("get_rx_context", channel))
    def get_chains(self):
        """The hosted radio's chains, from the server's frontends file (`caps.chains`)"""
        return list(self.caps.chains)
    def set_rx_chain(self, channel=0, **fields):
        """A server's chains are the operator's (see `set_chains`)"""
        self.set_chains(None)
    set_tx_chain = set_rx_chain

    def set_chains(self, chains):
        """A server's chains are the operator's: its frontends file (`pysdrlib server --frontends`)"""
        raise err.NotSupported("a server's chains are in its frontends file (pysdrlib server --frontends FILE)")

    def get_ports(self):
        """The hosted radio's named ports, from the server's frontends file (`caps.ports`)"""
        return dict(self.caps.ports)
    def set_ports(self, ports):
        """A server's ports are the operator's: its frontends file (`pysdrlib server --frontends`)"""
        raise err.NotSupported("a server's ports are in its frontends file (pysdrlib server --frontends FILE)")

    def get_rx_ports(self) -> tuple:
        """The named port of each receive channel streaming (`Device.get_rx_ports`). While in control it is asked for
        once after each change made here, so `read(port=...)` costs no request"""
        return self._asked_ports("get_rx_ports")
    def get_tx_ports(self) -> tuple:
        """The named port of each transmit channel streaming, as `get_rx_ports`"""
        return self._asked_ports("get_tx_ports")
    def _asked_ports(self, method):
        token, kept = self.token, self.__dict__.setdefault("_kept_ports", {})
        if token is not None and method in kept and kept[method][0] == token:   # nobody else can change them
            return kept[method][1]
        result = tuple(self._call(method))
        if token is not None:
            kept[method] = (token, result)
        return result
    def get_rx_order(self):
        """The server's correction of the receive order (`Device.get_rx_order`; None: none)"""
        order = self._call("get_rx_order")
        return None if order is None else tuple(order)
    def set_rx_order(self, order):
        """A server's receive order is the operator's: its frontends file (`pysdrlib server --frontends`)"""
        raise err.NotSupported("a server's receive order is in its frontends file (pysdrlib server --frontends FILE)")

    @property
    def caps(self):
        """The hosted device's capabilities (fetched once per connection)"""
        if self.__dict__.get("_remote_caps") is None:
            self._remote_caps = _caps.from_json(self._call("get_caps"))
        return self._remote_caps

    # --- samples --- #
    # The server publishes every channel it streams in blocks tagged with the channel and the index of their first
    # sample. They are kept per channel here; Device.read (and read(channel=(0, 1)), stream(), gaps...) reads them
    # through the receive hooks below, as it reads a local device's queues.
    def _check_closing(self):
        if self._closing or self._sub is None:
            raise err.NotOpen(f"{self.id} was closed")

    @_rx_synced
    def _pull(self, timeout):
        """Take the blocks that have arrived, waiting up to `timeout` seconds for the first. At most as many as the
        socket queues (RCVHWM): a server producing faster than they can be decoded must not keep this from returning"""
        self._check_closing()
        wait = max(0, int(timeout * 1000))
        for _ in range(PULL_LIMIT):
            if not self._sub.poll(wait):
                break
            wait = 0
            _, header, payload = self._sub.recv_multipart(copy=False)
            if protocol.is_event(header.bytes):
                self._apply_change(protocol.unpack_event(payload.buffer), streamed=True)
                continue
            if self._shm_mode:
                self._notice(header.bytes, payload.buffer)
                continue
            seq, _, samples, channel, index = protocol.unpack_block(header.bytes, payload.buffer)
            if self._last_seq is not None and seq > self._last_seq + 1:
                self.dropped_blocks += seq - self._last_seq - 1
            self._last_seq = seq
            if self._is_stale(index):
                continue
            self._heard = True
            if index < self._rx_last.get(channel, 0):   # the indices went back: someone restarted the stream
                self._stream_restarted()
            if index > self._rx_last.get(channel, index):   # blocks the socket dropped on the way
                self._lost[channel] = self._lost.get(channel, 0) + index - self._rx_last[channel]
            self._bufs.setdefault(channel, collections.deque()).append([index, samples])
            self._rx_last[channel] = index + len(samples)
            self._rx_time = time.monotonic()

    def _is_stale(self, index):
        """Whether a block (or notice) from sample `index` is one of the last stream's, still on its way when a reply said
        a new one had started. The new one's first change comes ahead of its samples (should the socket have dropped that,
        its sample 0, or too many blocks without either, ends the wait)"""
        if self._stale is None:
            return False
        if index and self._stale < STALE_LIMIT:
            self._stale += 1
            return True
        self._stale = None
        return False

    def _apply_change(self, change, streamed=False):
        """A change to the stream on the server (retunes, gains, a flush; see `protocol.change`): recorded as
        `Device._note` records a local device's, so `read` reports it in RxMeta and skips what a flush discarded. Each
        once: the caller gets its own both in the reply and on the stream (`streamed`). A change of a new stream resets
        what was known of the last one; one of an earlier stream is ignored"""
        gen = change.get("gen")   # (None: a server older than stream numbers; `_pull` sees a restart in the indices)
        if gen is not None:
            if self._gen is not None and gen < self._gen:
                return
            start = change.get("start")
            if gen != self._gen and (start is not None or self._gen is not None):
                self._new_stream(start)
                if not streamed and start and self._heard:
                    self._stale = 0
            self._gen = gen
            if streamed:
                self._stale = None
        seq = change.get("seq")
        if seq in self._changes_seen:
            return
        if len(self._changes_seen) > 4096:
            self._changes_seen.clear()
        self._changes_seen.add(seq)
        for index, kind, value, ch in change.get("events", ()):
            self._seed_now(kind, (ch,))
            self._rx_events.append((int(index), kind, value, ch))
        self._rx_discard = max(self._rx_discard, int(change.get("discard", 0)))

    def _seed_now(self, kind, channels):
        """Before a change of `kind` is recorded: what was in effect until then (the blocks before it are labelled
        with that, not with the new value)"""
        before = {"freq": self._cf, "rate": self._Fs}.get(kind)
        if before is not None:
            for ch in channels:
                self._rx_now.setdefault((kind, ch), before)

    def _stream_restarted(self):
        """A new stream (indices from 0 again): the last one's positions, flush point and changes are void"""
        self._streams += 1
        self._rx_reset()
        self._rx_last.clear()
        self._lost.clear()

    def _new_stream(self, start):
        """The server's stream started again: forget the last one, and take how this one starts (`start`, see `protocol`;
        None if that message was missed)"""
        self._stream_restarted()
        self._bufs.clear()
        self._close_rings()
        self._from_start = True
        if not start:
            return
        self.state["rx"] = True
        self._rx_channels = tuple(start["channels"])
        for kind, attr in (("freq", "_cf"), ("rate", "_Fs")):
            values = {ch: value for ch, value in start[kind] if value is not None}
            for ch, value in values.items():
                self._rx_now[(kind, ch)] = value
            if values:
                setattr(self, attr, values.get(0, next(iter(values.values()))))

    def _notice(self, header, payload):
        """A block was written to a ring: attach to the ring if it is a new one, and note when it arrived"""
        _, _, channel, index, count, name = protocol.unpack_notice(header, payload)
        if self._is_stale(index):
            return
        self._heard = True
        self._rx_time = time.monotonic()
        reader = self._rings.get(channel)
        if reader is not None and reader.name == name:
            return
        if not name:
            return self._use_sockets("the server could not make a shared-memory segment")
        if not shm.SEGMENT_NAME.fullmatch(name):   # a server names its own segments: no other name is one to map
            return self._use_sockets(f"{name!r} is not the name of a segment of a server's")
        if name in self._retired:   # sent before the stream it belongs to was stopped
            return
        try:
            new = shm.ShmReader(name)
        except (FileNotFoundError, ValueError, OSError) as exc:
            return self._use_sockets(f"{name} can't be attached: {exc}")
        # A new stream is read from its first sample; one already running, from this block on
        restarted = reader is not None and reader.stream_id != new.stream_id
        fresh = self._from_start or restarted
        if restarted:
            self._stream_restarted()
        if reader is not None:
            if not restarted:   # the same stream on a new ring: read on from where we were
                fresh, index = False, self._pos[channel]
            reader.close()
        self._rings[channel], self._pos[channel] = new, 0 if fresh else index

    def _queued(self, channel):
        if self._shm_mode:
            reader = self._rings.get(channel)
            return 0 if reader is None else max(0, min(reader.head - self._pos[channel], reader.ring.capacity))
        return sum(len(x) for _, x in self._bufs.get(channel, ()))

    @_rx_synced
    def _drop_received(self):
        if self._sub is not None:
            self._pull(0)
        self._rx_time = self._idle_since = None
        self._bufs.clear()
        self._stream_restarted()
        self._close_rings()   # the old stream's; the new one has rings of its own
        self._from_start = self.is_controller

    def _rx_idle(self):
        """Nothing has arrived for `stall_timeout` seconds: ask the server (at most once per `stall_timeout`) whether
        it is there and how its device is. err.Lost when it doesn't answer, no longer hosts the device or the device
        is gone or failing; err.StreamStalled when the device stopped delivering"""
        if self.stall_timeout is None:
            return
        now = time.monotonic()
        last = self._rx_time if self._rx_time is not None else self._idle_since
        if last is None:
            self._idle_since = now
            return
        if now - last < self.stall_timeout or now - self._probed < self.stall_timeout:
            return
        self._probed = now
        try:
            ch = _Channel(self.address, min(self.timeout, PROBE_TIMEOUT))
            try:
                hosted = {d["id"]: d for d in ch.request("list")["devices"]}
            finally:
                ch.close()
        except (TimeoutError, zmq.ZMQError) as e:
            raise err.Lost(f"{self.id}: no samples for {now - last:.1f}s, and the server at {self.address} doesn't "
                           f"answer ({e})") from None
        status = hosted.get(self.id)
        if status is None:
            raise err.Lost(f"{self.id}: the server at {self.address} no longer hosts it")
        health = status.get("health", "ok")
        if health in ("lost", "failing"):
            raise err.Lost(f"{self.id}: the server's device is {'gone' if health == 'lost' else 'failing'}")
        if health == "stalled":
            raise err.StreamStalled(f"{self.id}: the server's device stopped delivering samples")
        if not status.get("state", {}).get("rx"):
            raise err.NotStreaming(f"{self.id} isn't receiving on the server (its controller stopped it)")

    @_rx_synced
    def _rx_wait(self, count, timeout, slot=0):
        channel = self._rx_channels[slot]
        deadline = time.monotonic() + timeout
        # What has arrived is queued here: `read(latest=True)` looks for the newest of it. Not once this much waits: for
        # a reader slower than the radio the rest stays with the socket, which bounds it
        if self._queued(channel) < QUEUE_SECONDS * (self._Fs or 0):
            self._pull(0)
        while self._queued(channel) < count:
            self._check_closing()
            left = deadline - time.monotonic()
            if left <= 0:
                break
            self._pull(min(left, 0.1))
        return self._queued(channel)

    @_rx_synced
    def _rx_read_into(self, out, timeout, slot=0):
        n, first = self._take_into(out, timeout, slot)
        reading = self._aligning
        if n and getattr(reading, "streams", None) is not None:
            if not reading.got:   # a stream that started before this read had any samples is the one it reads
                reading.streams, reading.got = self._streams, True
        return n, first

    def _take_into(self, out, timeout, slot):
        """`_rx_read_into` from the ring or the received blocks (with `_rx_lock` held)"""
        if not self._shm_mode:
            return super()._rx_read_into(out, timeout, slot)
        channel = self._rx_channels[slot]
        deadline = time.monotonic() + timeout
        self._pull(0)   # changes (events) already sent apply to what is read now
        while True:
            self._check_closing()
            reader = self._rings.get(channel)
            if reader is not None:
                pos = self._pos[channel]
                n, first = reader.read(out, pos)
                if n or first > pos:   # data, or the reader was lapped or in a gap: go on from there
                    self._lost[channel] = self._lost.get(channel, 0) + first - pos
                    self._pos[channel] = first + n
                    if n:
                        return n, first
                    continue
            left = deadline - time.monotonic()
            if left <= 0:
                return 0, self._pos.get(channel, 0)
            self._pull(min(left, 0.1))   # until the server writes again

    @_rx_synced
    def _rx_read(self, count, slot=0):
        if self._shm_mode:
            out = np.empty(count, dtype=np.complex64)
            n, first = self._rx_read_into(out, 0.0, slot)
            return out[:n], first
        channel = self._rx_channels[slot]
        blocks = self._bufs.get(channel)
        if not blocks:
            return np.empty(0, dtype=np.complex64), self._rx_last.get(channel, 0)
        index, x = blocks[0]   # one block at a time: a gap between blocks shows as the next index
        if len(x) > count:
            blocks[0] = [index + count, x[count:]]
            return x[:count], index
        blocks.popleft()
        return x, index

    @_rx_synced
    def _rx_position(self, slot=0):
        age = None if self._rx_time is None else time.monotonic() - self._rx_time
        channel = self._rx_channels[slot]
        if self._shm_mode:
            reader = self._rings.get(channel)
            return (0 if reader is None else reader.head), age
        return self._rx_last.get(channel, 0), age

    @_rx_synced
    def _rx_flush(self, slot=0):
        self._pull(0)
        channel = self._rx_channels[slot]
        if self._shm_mode:
            reader = self._rings.get(channel)
            if reader is None:
                return 0
            skipped, self._pos[channel] = self._queued(channel), reader.head
            return skipped
        blocks = self._bufs.pop(self._rx_channels[slot], ())
        return sum(len(x) for _, x in blocks)

    @property
    def stats(self) -> StreamStats:
        """What this client has received of the first channel since `start_rx`: `samples`, `dropped` (lost between the
        server and here: blocks the socket dropped, or samples a slow reader was lapped for in shared memory) and `age` (since
        the server last wrote). `missing` and `stalls` are counted by the server's own device, not here"""
        channel = self._rx_channels[0]
        age = None if self._rx_time is None else time.monotonic() - self._rx_time
        seen = self._pos.get(channel, 0) if self._shm_mode else self._rx_last.get(channel, 0)
        lost = self._lost.get(channel, 0)
        return StreamStats(max(0, seen - lost), lost, 0, 0, age)

    # A new stream's indices start again: once a read of several channels has samples of one stream, reading on into the
    # next would skip it up to where the first had got. Such a read starts over, on the new stream
    def _read_aligned(self, count, timeout, meta, channels, until=None):
        deadline = None if timeout is None else time.monotonic() + timeout
        try:
            while True:
                self._aligning.streams, self._aligning.got = self._streams, False
                left = None if deadline is None else max(0.0, deadline - time.monotonic())
                try:
                    return super()._read_aligned(count, left, meta, channels, until)
                except _Restarted:
                    continue
        finally:
            self._aligning.streams = None

    def _read_into(self, out, timeout, channel, skip_to=0, until=None):
        self._check_aligning()
        m = super()._read_into(out, timeout, channel, skip_to, until)
        self._check_aligning()
        return m

    def _check_aligning(self):
        reading = self._aligning
        if getattr(reading, "streams", None) is not None and reading.got and reading.streams != self._streams:
            raise _Restarted

    @_rx_synced
    def _meta(self, first, count, channel, gaps, discarded):
        return super()._meta(first, count, channel, gaps, discarded)   # (not while another thread starts a new stream)

    @_rx_synced
    def get_samples(self, timeout=0.0) -> np.ndarray:
        """All samples of the first streaming channel received since the last call. Waits up to `timeout` seconds
        for the first block. See `read` for exact counts, several channels and stream metadata"""
        self._ensure_open("get_samples")
        channel = self._rx_channels[0]
        self._rx_wait(1, timeout)   # (not one `_pull`: a message with no samples, a retune's, would end the wait)
        self._pull(0)
        if self._shm_mode:
            x = self._take_all(channel)
            if len(x):   # handed out: the next `read` follows on, rather than reporting them lost
                self._rx_next[channel] = self._pos[channel]
            return x
        blocks = self._bufs.pop(channel, ())
        if not blocks:
            return np.empty(0, dtype=np.complex64)
        self._rx_next[channel] = blocks[-1][0] + len(blocks[-1][1])
        return blocks[0][1] if len(blocks) == 1 else np.concatenate([x for _, x in blocks])

    @_rx_synced
    def _take_all(self, channel):
        """Everything in a channel's ring since this client last read it (gaps skipped)"""
        reader = self._rings.get(channel)
        parts = []
        while reader is not None:
            pos = self._pos[channel]
            out = np.empty(min(max(reader.head - pos, 1), 1 << 22), dtype=np.complex64)
            n, first = reader.read(out, pos)
            self._pos[channel] = first + n
            if n:
                parts.append(out[:n])
            elif first == pos:
                break
        return np.concatenate(parts) if len(parts) > 1 else (parts[0] if parts else np.empty(0, dtype=np.complex64))

    # --- transmitting: Device.write sends the blocks to the server, which writes them to the device --- #
    def _tx_write(self, samples, timeout, slot=0):
        if self._tx is None:
            if not self.token:
                raise err.NotController("only the controller can transmit")
            raise err.NotSupported(f"the server at {self.address} has no TX stream (update it)")
        if not self.token:   # lost since the stream was started: the server would drop the blocks
            raise err.NotController(f"no longer the controller of {self.id}: claim() it again to transmit")
        channel = self._tx_channels[slot]
        fmt = self._tx_format()
        done = 0
        for i in range(0, len(samples), protocol.MAX_BLOCK_SAMPLES):
            part = samples[i:i + protocol.MAX_BLOCK_SAMPLES]
            header, payload = protocol.pack_block(self._tx_seq, time.time(), part, fmt, channel=channel)
            token = self.token
            if not token:
                raise err.NotController(f"no longer the controller of {self.id}: claim() it again to transmit")
            try:
                with self._tx_lock:
                    if self._tx is None:
                        raise err.NotOpen(f"{self.id} was closed")
                    self._tx.setsockopt(zmq.SNDTIMEO, -1 if timeout is None or timeout < 0 else int(timeout * 1000))
                    self._tx.send_multipart([token.encode(), header, payload], copy=False)
            except zmq.Again:   # the server (the device's queue) is full: timed out
                break
            self._tx_seq += 1
            done += len(part)
        return done

    def _tx_stats(self, slot=0):
        return self._call("get_tx_stats", self._tx_channels[slot])


# Calls after which the local view of the server's state is out of date
_SYNC_AFTER = frozenset({"initialize", "start_rx", "stop_rx", "start_tx", "stop_tx"})

def _forwarder(name):
    def method(self, *args, **kwargs):
        return self._call(name, *args, **kwargs)
    method.__name__ = name
    method.__doc__ = getattr(Device, name).__doc__
    method.__signature__ = inspect.signature(getattr(Device, name))   # (a relay's server reads `find_gain`'s)
    return method

# Device's public methods run on the server (against the hosted driver: its caps, gain split, state), except those that
# read samples, which come over the stream, and those that only read `caps` (fetched once per connection)
_LOCAL = frozenset({"open", "close", "get_samples", "read", "read_into", "stream", "read_available", "wait_available",
                    "flush", "write", "get_tx_stats", "get_caps", "settings", "clock_sources",
                    "rx_gain_stages", "tx_gain_stages", "rx_gain_modes", "tx_gain_modes", "rx_antennas", "tx_antennas"})
for _name, _fn in list(vars(Device).items()):
    if not _name.startswith("_") and inspect.isfunction(_fn) and not inspect.isgeneratorfunction(_fn) \
            and _name not in _LOCAL and _name not in vars(RemoteDevice):   # (a generator, `sweep`, reads: it runs here)
        setattr(RemoteDevice, _name, _forwarder(_name))
del _name, _fn
