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
from ..base import capture as _capture
from ..base import gain as _gain
from ..base import track as _track
from ..base import lifetime
from ..base.device import Device
from ..base.stream import RxContext, StreamChanges
from ..base.watchdog import StreamStats
from .. import choose, targets
from . import protocol
from . import receive
from . import settings
from .control import Channel, hello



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


class RemoteDevice(Device):
    NAME = "pysdrlib Remote Device"

    def __init__(self, address: str, device=None, *, id=None, timeout=None, init_args=(), init_kwargs=None, wire=None, tx_wire="native",
                 rx_wire=None, transport="auto", program=None, serial=None, label=None, need=None, want=None, pick=None, reconnect=False,
                 ddc=None):
        """
        address: the server, as "host", "host:port" or its C2 endpoint ("tcp://host:5555")
        device: device type to open on the server (this client becomes its controller)
        id: id of an already hosted device to attach to (as a viewer) instead
        program: the name of the program you are running (default: the script's name): the server requires one, shows it in `list` and its log, so others can tell who
              has a radio
        serial, label: which unit to open: the serial number, or part of the label (`pysdrlib client ADDRESS list` shows both).
              With these, `device` may be left out to take a unit of any driver.
        need, want: what the program needs (a radio that cannot is not used) and would like: dicts with `freq` (Hz, or a
              (low, high) pair), `rate`, `bandwidth`, `channels`, `tx`. The server opens the best radio that meets `need`
              (or takes over a free hosted one); `granted` says what it can do nearest to `want` and `need`.
        pick: the `key` of one of `Client.candidates`: open that radio and no other (`err.Busy` if it has been taken since).
        init_args/init_kwargs: passed to the device type's constructor on the server
        ddc: False to open it without the software DDC (`NativeDevice.ddc`); a device already hosted has its own (`set_setting`)
        wire: RX wire format to request when opening a device type (default: the server's, normally the
              device's native layout). See `set_wire`.
        tx_wire: wire format the TX stream is sent in: "native" (the device's own layout, lossless: the device
              quantises to it anyway, and it is several times smaller than complex64), "cf32", "ci8", ...
              See `set_tx_wire`.
        rx_wire: the format this client receives blocks over the socket in, whatever the device's (None: the device's
              wire format, `set_wire`). A viewer may choose one too: the server encodes each format in use once. See
              `set_rx_wire`.
        transport: how samples reach this client. "auto": from shared memory when the server is on this machine and
              offers it (any number of clients then read one copy, each at its own pace), else over the socket; "zmq":
              always over the socket; "shm": shared memory, or `err.NotSupported`.
        reconnect: when the server is lost (restarted, or unreachable past a read's stall check), open the same target
              again, put back the settings this client made (`initialize`, `set_*`, the wire format), and start
              receiving again if it was: a read goes on with the new stream, whose first block has an Event "reconnect"
              (its value: the seconds it took). Tried for `settings.client.RECONNECT_SECONDS`, then `err.Lost` as
              without it. A viewer (`id`) attaches again, and claims control again if it had it.
        """
        choosing = any(v is not None for v in (serial, label, need, want, pick))
        if id is not None and (device is not None or choosing):
            raise ValueError("`id` attaches to a hosted device: it takes no `device`, `serial`, `label`, `need` or `want`")
        if id is None and device is None and not choosing:
            raise ValueError("give one of `device` (a type to open), `id` (a hosted device), or `serial`/`label`/`need`/`want` to choose a radio")
        self.program = program or protocol.default_program()
        self.granted = None         # what the radio the server chose can do nearest to `want` (see `need`, `want`)
        self._choice = {k: v for k, v in (("serial", serial), ("label", label), ("need", choose.normalize(need, "need") or None),
                                          ("want", choose.normalize(want, "want") or None), ("pick", pick)) if v is not None}
        self.log = logger.new(f"device.{type(self).__name__}")
        self.device = None

        self.address = address = targets.endpoint(address)
        self.timeout = settings.control.TIMEOUT if timeout is None else timeout
        self.type = device
        self.id = id
        self._target = (device, id)   # what each `open` connects to (a closed device opens the same way again)
        self.token = None
        self._added = False         # this client put the device on the server: `close` removes it
        self.capabilities = None
        self.server_version = None  # the server's pysdrlib (its hello)
        self._old_find_gain = False  # its find_gain takes no near= (older than it)
        self._ddc = ddc
        self._init = (list(init_args), dict(init_kwargs or {}))
        self._wire = wire
        protocol.wire_format(tx_wire) if tx_wire != "native" else None    # validate now
        self.tx_wire = tx_wire      # format of the TX stream we send ("native": the device's own layout)
        self.wire = None            # format of the RX stream, e.g. "ci8" (see `refresh`)
        if rx_wire is not None:
            protocol.wire_format(rx_wire)   # validate now
        self._rx_wire = rx_wire     # the format this client's blocks come in (None: the device's, `wire`)
        if transport not in ("auto", "zmq", "shm"):
            raise ValueError(f"transport is 'auto', 'zmq' or 'shm', not {transport!r}")
        self.transport = transport
        self._endpoints = None      # the sockets the server handed out (kept for a later claim)
        self._rx_lock = threading.RLock()   # guards the receive state below (see `_rx_synced`)
        self._arrival = receive.Arrival()   # what has come from the server, however samples arrive
        self._receiver = receive.SocketReceiver(self._arrival, self._stream_restarted)   # (see `_subscribe`)
        self._streams = 0           # counts the streams seen to start (a relay's server follows it)
        self._gen = None            # the server's number of the stream being received (None: it has not said)
        self._closing = False       # `_teardown` is under way: no more reads
        self._host = _host_of(address)
        self._c2 = None
        self._ctrl = None
        self._sub = None
        self._changes_seen = set()  # `seq` of the stream changes applied (see `_apply_change`)
        self._idle_since = None     # time.monotonic() a read first found nothing, with no block yet (see `_rx_idle`)
        self._probed = 0.0          # time.monotonic() the server was last asked how the device is
        self.stall_timeout = settings.client.STALL_TIMEOUT   # seconds without samples before `read` asks the server why; None: never
        self._tx = None             # PUSH socket for TX blocks (the controller's)
        self._tx_lock = threading.Lock()   # a ZeroMQ socket is not closed under a thread that is sending on it
        self._aligning = threading.local()   # this thread's multi-channel read: the stream it is lining up (see `_read_aligned`)
        self._tx_seq = 0
        self._tx_from = 0     # (`_tx_seq` as the transmit stream started)
        self._beat = None
        self._beat_stop = threading.Event()
        self._init_generic()   # (frequency and rate: unknown until the server says)
        self._remote_caps = None
        self.reconnect = bool(reconnect)
        self._replay = {}           # (method, channel, stage): (args, kwargs) of the settings made, to make again (`reconnect`)
        self._open_args = ((), {})  # what `open` was given (`reconnect` opens the same way)
        self._claimed = False       # control was taken with `claim` (an attached device's: `reconnect` claims it again)

    def __str__(self):
        return f"{type(self).__name__}({self.id}@{self.address}): {self.state}"

    @property
    def dropped_blocks(self):
        """RX blocks lost between server and here (detected by sequence number)"""
        return self._arrival.dropped_blocks

    @property
    def is_controller(self):
        return self.token is not None

    @property
    def attached(self):
        """Whether this was made for a device the server hosted already (by its `id`)"""
        return self._target[1] is not None

    @property
    def heard_tuning(self) -> tuple:
        """(frequency, sample rate) of receive channel 0 as the server last said (no request: see `refresh`)"""
        return self._rx_freq, self._rx_rate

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
        if self._ddc is not None:
            if self.id is not None:
                raise ValueError("ddc= is for a device this client opens: an attached one has its own (set_setting('ddc', ...))")
            kwargs = {**kwargs, "ddc": self._ddc}
        self._open_args = (args, kwargs)
        self.capabilities = None
        self._added = False
        self._gen, self._closing = None, False
        self._arrival.reconnected()
        self._changes_seen.clear()   # (another device numbers its changes from the start again)
        self._drop_received()
        self._c2 = Channel(self.address, self.timeout)
        try:
            info = hello(self._c2, self.address)
            lease, self.server_version = info["lease"], info["pysdrlib"]
            if self.id is None:
                res = self._c2.request(protocol.Op.OPEN, wait=max(self._c2.timeout, settings.client.OPEN_TIMEOUT),
                                       type=self.type, args=list(args), kwargs=kwargs,
                                       init_args=self._init[0], init_kwargs=self._init[1], wire=self._wire,
                                       program=self.program, **self._choice)
                self.token = res["token"]
                self._added = res["added"]
                self.id = res["device"]
                self.type = res["type"]
                self.granted = res["granted"]
            else:
                if args or kwargs:
                    raise ValueError("an attached device is already open; open() takes no arguments")
                res = self._c2.request(protocol.Op.ATTACH, device=self.id, program=self.program)
            self._endpoints = res["endpoints"]
            self._connect(res["endpoints"])
            self.capabilities = self._ctrl.request(protocol.Op.CAPABILITIES)
            self._subscribe()
            self._state["open"] = True
            lifetime.opened(self)
            self.refresh()
        except BaseException:
            if self.token and self._added:   # opened for us: don't leave it running with nobody to close it
                try:
                    self._c2.request(protocol.Op.CLOSE, device=self.id, token=self.token)
                except Exception as e:
                    self.log.warning("could not close %s after failing to connect to it: %s", self.id, e)
            self._teardown()
            self._state.update(open=False, rx=False, tx=False)
            self.type, self.id = self._target
            raise
        if self.token:
            self._start_heartbeat(lease)

    def open_rx_tap(self, offset=0.0, rate=None, channel=0, buffer=None):
        """Another receive channel from this radio, made on the server: a DDC of its own `offset` Hz from the frequency the
        radio is tuned to, at `rate`, hosted as a device of its own (`RxTap`'s `read`, `offset`, `freq`, ...; `.device` is
        the `RemoteDevice` behind it: `RxMeta`, `read_into`, shared memory on this machine). Needs control of this radio,
        and one with a software DDC. Start the radio's stream too: the tap carries what it receives. `buffer` is ignored
        (the server sizes the tap's queue)"""
        self._ensure_open("open_rx_tap")
        if not self.token:
            raise err.NotController("open_rx_tap needs control of the device: claim() it first")
        res = self._c2.request(protocol.Op.OPEN_TAP, wait=max(self._c2.timeout, settings.client.OPEN_TIMEOUT), device=self.id,
                               token=self.token, offset=float(offset), rate=None if rate is None else float(rate),
                               channel=int(channel), program=self.program)
        dev = RemoteDevice(self.address, id=res["device"], timeout=self.timeout, transport=self.transport, program=self.program)
        try:
            dev.open()   # (attached: the controller's token is the one the server made for this client)
            dev.token, dev._claimed, dev._added = res["token"], True, True   # (so closing it closes the tap there)
            dev._connect_tx()
            dev._start_heartbeat(res["lease"])
            dev.start_rx()
        except BaseException:
            try:
                self._c2.request(protocol.Op.CLOSE, device=res["device"], token=res["token"])
            except Exception as e:
                self.log.warning("could not close %s after failing to connect to it: %s", res["device"], e)
            if dev.state["open"]:
                dev.detach()
            raise
        return RemoteTap(dev)

    def _connect(self, endpoints):
        self._ctrl = Channel(self._endpoint(endpoints["ctrl"]), self.timeout)
        self._sub = zmq.Context.instance().socket(zmq.SUB)
        self._sub.setsockopt(zmq.LINGER, 0)
        self._sub.setsockopt(zmq.RCVHWM, protocol.RX_RECV_BLOCKS)
        self._sub.connect(self._endpoint(endpoints["rx"]))
        self._connect_tx()

    def _connect_tx(self):
        """The socket the controller sends the samples it transmits on (made once there is a token, so also after `claim`)"""
        if self.token and self._tx is None and self._endpoints:   # only the controller transmits
            self._tx = zmq.Context.instance().socket(zmq.PUSH)
            self._tx.setsockopt(zmq.LINGER, 0)
            self._tx.setsockopt(zmq.SNDHWM, protocol.TX_SEND_BLOCKS)
            self._tx.connect(self._endpoint(self._endpoints["tx"]))

    def _subscribe(self):
        """Choose how samples arrive and subscribe to it: the notices of the server's shared-memory rings, or the blocks"""
        caps = self.capabilities
        local = (self._host is None or self._host in ("127.0.0.1", "localhost", "::1")
                 or caps.get("shm_host") == socket.gethostname())
        if self.transport == "shm" and not (caps.get("shm") and local):
            raise err.NotSupported(f"the server at {self.address} offers no shared memory to this machine")
        ring = self.transport != "zmq" and bool(caps.get("shm")) and local
        self._use(receive.RingReceiver if ring else receive.SocketReceiver)
        self._sub.setsockopt(zmq.SUBSCRIBE, self._receiver.topic(self.id, self._rx_wire))

    def _use(self, kind):
        """Receive with a `receive` class from here on"""
        old, self._receiver = self._receiver, kind(self._arrival, self._stream_restarted)
        self._receiver.from_start = old.from_start
        old.close()

    def _use_sockets(self, why):
        """Shared memory isn't available after all (the server is elsewhere, or could not make a segment): take blocks
        over the socket instead"""
        if self._receiver.kind != "shm":
            return
        if self.transport == "shm":
            raise err.NotSupported(f"shared memory: {why}")
        self.log.info("using the socket for samples (%s)", why)
        self._sub.setsockopt(zmq.UNSUBSCRIBE, self._receiver.topic(self.id, self._rx_wire))
        self._use(receive.SocketReceiver)
        self._sub.setsockopt(zmq.SUBSCRIBE, self._receiver.topic(self.id, self._rx_wire))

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
                    self._c2.request(protocol.Op.CLOSE, device=self.id, token=token)
                except err.NoDevice as e:   # gone already (a tap goes with its radio)
                    self.log.debug("%s was not closed on the server: %s", self.id, e)
                except err.NotController as e:   # it isn't ours to close any more
                    self.log.warning("%s was not closed on the server: %s", self.id, e)
        finally:
            self._teardown()
            self._state.update(open=False, rx=False, tx=False)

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
            self._state.update(open=False, rx=False, tx=False)

    def _teardown(self):
        lifetime.closed(self)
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
            self._receiver.close()
            if self._sub is not None:
                self._sub.close(0)
                self._sub = None
        self._txstate.restart()   # a `write` under way on another thread ends
        self._close_tx()
        self.token = None
        self._remote_caps = None

    def _start_heartbeat(self, lease):
        if not lease or lease <= 0:
            return
        stop = self._beat_stop = threading.Event()   # (its own: an older heartbeat must stay stopped)
        # Weakly: a device dropped without `close` must stop saying it is there, so the server frees the radio
        def beat(ref=weakref.ref(self), period=lease / 3, address=self.address, timeout=self.timeout, log=self.log):
            ch = Channel(address, timeout)
            failing = None   # (time.monotonic() the heartbeats began to fail: said once, and again when they get through)
            try:
                while not stop.wait(period):
                    dev = ref()
                    if dev is None:
                        break
                    token = dev.token
                    if token is None:
                        break
                    try:
                        ch.request(protocol.Op.PING, device=dev.id, token=token)
                    except (err.NotController, err.NoDevice) as e:
                        dev._lost_control(token, e)
                        break
                    except Exception as e:
                        if failing is None:
                            failing = time.monotonic()
                            log.warning("%s: the server doesn't answer heartbeats (%s); still trying", dev.id, e)
                        else:
                            log.debug("heartbeat failed: %s", e)
                    else:
                        if failing is not None:
                            log.info("%s: the server answers again, after %.0f s", dev.id, time.monotonic() - failing)
                            failing = None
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
            self._c2.request(protocol.Op.PING, device=self.id, token=token)
        except (err.NotController, err.NoDevice) as e:
            self._lost_control(token, e)
            return False
        return True

    def claim(self):
        """Become the controller of an attached device (raises `err.Busy` if it has one)"""
        self._ensure_open("claim")
        if self._still_controls():
            return
        res = self._c2.request(protocol.Op.CLAIM, device=self.id, program=self.program)
        self.token = res["token"]
        self._claimed = True
        self._connect_tx()
        self._start_heartbeat(res["lease"])

    def release(self):
        """Give up control (stops RX/TX on the server); stay attached as a viewer"""
        self._ensure_open("release")
        if not self.token:
            return
        token, self.token = self.token, None
        self._claimed = False
        self._beat_stop.set()
        try:
            self._c2.request(protocol.Op.RELEASE, device=self.id, token=token)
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
        if isinstance(gain, str) and gain in _capture.AUTO and stage is None:
            return self.find_gain(channel=channel, goal=_capture.AUTO[gain])
        return self._call("set_rx_gain", gain, stage=stage, channel=channel, flush=flush)

    def initialize(self, freq=None, rate=None, rx_gain=None, tx_gain=None):
        auto = isinstance(rx_gain, str) and rx_gain in _capture.AUTO
        context = self._call("initialize", freq=freq, rate=rate, rx_gain=None if auto else rx_gain, tx_gain=tx_gain)
        if auto:
            self.find_gain(goal=_capture.AUTO[rx_gain])
            return self.get_rx_context()
        return self._inversion_put_right(RxContext.from_json(context))
    initialize.__doc__ = Device.initialize.__doc__

    # "track" is the client's: its reads are what the tracker looks at, and the server is "manual" and searches when asked
    def set_rx_gain_mode(self, mode, channel=0):
        if mode in _track.MODES:
            if mode not in self.caps.gain_modes.get("rx", ()):
                raise err.NotSupported(f"{self.id} has no RX gain mode {mode!r}")
            if self._call("get_rx_gain_mode", channel=channel) != "manual":
                self._call("set_rx_gain_mode", "manual", channel=channel)
            self._trackers[channel] = _track.Tracker(_track.MODES[mode])
            self._gain_mode[("rx", channel)] = mode
            return mode
        self._trackers.pop(channel, None)
        self._gain_mode.pop(("rx", channel), None)
        return self._call("set_rx_gain_mode", mode, channel=channel)

    def get_rx_gain_mode(self, channel=0):
        mode = self._gain_mode.get(("rx", channel))
        return mode if mode in _track.MODES else self._call("get_rx_gain_mode", channel=channel)

    set_rx_gain_mode.__doc__, get_rx_gain_mode.__doc__ = Device.set_rx_gain_mode.__doc__, Device.get_rx_gain_mode.__doc__

    def find_gain(self, channel=0, count=65536, max_clip=_gain.MAX_CLIP, clip_level=_gain.CLIP_LEVEL, headroom_db=0.0, confirm=None,
                  timeout=None, skip=0, capture=None, goal="clip", report=False, knee_margin_db=6.0, near=None):
        """The gain is found on the server; a `capture` is read here, over the stream"""
        args = dict(channel=channel, count=count, max_clip=max_clip, clip_level=clip_level, headroom_db=headroom_db,
                    confirm=confirm, timeout=timeout, skip=skip)
        if goal != "clip" or report:   # (a server older than goal= takes the call as it always did)
            args.update(goal=goal, report=bool(report), knee_margin_db=knee_margin_db)
        if near is not None and not self._old_find_gain:
            args["near"] = dict(near) if isinstance(near, dict) else near
        try:
            found = self._call("find_gain", **args)
        except (err.Error, TypeError) as e:   # a server older than near=: only a hint, so the search starts from the top
            if "near" not in args or "near" not in str(e):
                raise
            self._old_find_gain = True
            del args["near"]
            found = self._call("find_gain", **args)
        multi = not np.isscalar(channel)
        if multi:   # (the wire's JSON makes the channels' numbers strings)
            found = {int(ch): gain for ch, gain in found.items()}
        if report:
            reports = {ch: _gain.GainReport.from_dict(r) for ch, r in (found.items() if multi else [(channel, found)])}
            found = {ch: r.gain for ch, r in reports.items()} if multi else reports[channel].gain
        for ch, gain in (found.items() if multi else [(channel, found)]):   # (what it set, to set again on a reconnect)
            self._remember("set_rx_gain", (gain,), {"channel": ch})
        if capture is None:
            return found if not report else (reports if multi else reports[channel])
        found = dict(found) if multi else {channel: found}
        started = not self.state["rx"]
        if started:
            self.start_rx(channels=None if tuple(found) == (0,) and 0 in self.rx_channels else tuple(found))
        else:
            self.flush()
        try:
            x = _capture.checked_capture(self, found, int(capture), max_clip, clip_level, timeout, skip, multi)
        finally:
            if started and self.state["rx"]:
                self.stop_rx()
        if report:
            for ch, r in reports.items():
                r.gain, r.gain_db = found[ch], self.get_rx_gain_db(channel=ch)
            found = reports
        return (found if multi else found[channel]), x

    set_rx_gain.__doc__, initialize.__doc__ = Device.set_rx_gain.__doc__, Device.initialize.__doc__

    def _call(self, method, *args, **kwargs):
        self._ensure_open(method)
        if self.capabilities is not None and method not in self.capabilities.get("methods", {}):
            raise err.NotSupported(f"{self.id} (a server running pysdrlib {self.server_version}) has no remote method {method}")
        if method == "start_rx":
            self.refresh()
            if not self.state["rx"]:   # what is still queued belongs to the last stream
                self._drop_received()
        # `write` runs here, and ends with the transmit stream it began in (as `Device.start_tx` and `stop_tx` have it)
        if method == "stop_tx" or (method == "start_tx" and not self.state["tx"]):
            self._txstate.restart()
        if method == "stop_tx":
            kwargs["after"] = self._tx_seq   # (blocks of before this one, still on their way, aren't the next stream's)
        if method == "start_tx" and not self.state["tx"]:
            self._tx_from = self._tx_seq
        if not protocol.is_readonly(method):
            self.__dict__.pop("_kept_ports", None)
        token = self.token
        extra = {}
        if method == "stop_tx" and kwargs.get("drain"):   # (as long as the radio takes to send what it holds)
            extra["wait"] = self.timeout + settings.client.TX_DRAIN_SECONDS
        if method == "find_gain":   # many reads: seconds at a low sample rate (goal="snr": three times as many)
            extra["wait"] = self.timeout + settings.client.FIND_GAIN_SECONDS * (3 if kwargs.get("goal") == "snr" else 1)
        try:
            reply = self._control().exchange(protocol.Op.CALL, method=method, args=list(args), kwargs=kwargs, token=token, **extra)
        except err.NotController:
            if token is not None:   # ours, or (through a relay) the far server's refusal? Ask
                with contextlib.suppress(Exception):
                    self._still_controls()
            raise
        if reply.get("stream"):   # what the call changed in the stream: known before the next read
            with self._rx_lock:
                self._apply_change(reply["stream"])
        if reply.get("now"):      # (after: the change labels what came before it with the values until now)
            self._heard_now(reply["now"])
        self._remember(method, args, kwargs)
        if method in ("initialize", "set_rx_freq") and getattr(self.__dict__.get("_remote_caps"), "gain_follows_freq", False):
            self._remote_caps = None   # (its gain ranges are another frequency's now)
        return reply.get("result")

    def _remember(self, method, args, kwargs):
        """Keep a setting made, to make it again after a reconnect (the last of each method, channel and stage)"""
        if not self.reconnect or not (method.startswith("set_") or method == "initialize") or protocol.is_readonly(method):
            return
        key = (method, kwargs.get("channel", 0), kwargs.get("stage"))
        self._replay.pop(key, None)   # (to the end: made after what came before it)
        self._replay[key] = (list(args), dict(kwargs))

    def _reconnect(self, why):
        """The server is lost (`why`): open the same target again and put back what this client had set and started
        (`reconnect`). Raises err.Lost when it can't within `settings.client.RECONNECT_SECONDS`"""
        since = time.monotonic()
        receiving, channels, wire = self.state["rx"], tuple(self._rx_channels), self.wire
        control = self._target[1] is None or self._claimed or self.token is not None
        self.log.warning("%s: %s; reconnecting", self.id, why)
        self._teardown()
        self._state.update(open=False, rx=False, tx=False)
        delay = settings.client.RECONNECT_FIRST
        while True:
            try:
                self.open(*self._open_args[0], **self._open_args[1])
                break
            except (TimeoutError, OSError, zmq.ZMQError, err.NoDevice, err.Busy, err.ProtocolError) as e:
                if time.monotonic() + delay - since > settings.client.RECONNECT_SECONDS:
                    raise err.Lost(f"{why}; reconnecting failed for {time.monotonic() - since:.0f} s: {e}") from None
                self.log.debug("reconnecting: %s", e)
                time.sleep(delay)
                delay = min(2 * delay, settings.client.RECONNECT_MAX_DELAY)
        if control and not self.is_controller:
            try:
                self.claim()
            except err.Busy as e:
                self.log.warning("%s: reconnected as a viewer: %s", self.id, e)
        if self.is_controller:
            if wire and wire != self.wire:
                self.set_wire(wire)
            for (method, _, _), (args, kwargs) in list(self._replay.items()):
                try:
                    self._call(method, *args, **kwargs)
                except err.Error as e:
                    self.log.warning("%s: %s could not be made again after reconnecting: %s", self.id, method, e)
            if receiving:
                self.start_rx(channels=channels if len(channels) > 1 else None)
        took = time.monotonic() - since
        with self._rx_lock:
            for ch in self._rx_channels:
                self._rxstate.record(0, "reconnect", took, ch)
        self.log.info("%s: reconnected to %s after %.1f s", self.id, self.address, took)

    def _heard_now(self, now):
        """Keep how the server says the device is (`state`, channel 0's frequency and rate, the channels streaming)"""
        self._state.update(now["state"])
        self._now_freq, self._now_rate = now["freq"], now["rate"]
        self._rx_channels, self._tx_channels = tuple(now["rx_channels"]), tuple(now["tx_channels"])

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
        status = self._control().request(protocol.Op.STATUS)
        self._heard_now(status)
        self.wire = status["wire"]
        return status

    def set_wire(self, fmt="native"):
        """Choose the RX stream's wire format for everyone watching: "native" (the device's own layout,
        lossless), "cf32", "ci8", "ci16", ... Narrower than the device's native is lossy.
        Controller only. Returns the format name."""
        self._ensure_open("set_wire")
        self.wire = self._control().request(protocol.Op.SET_WIRE, format=fmt, token=self.token)
        return self.wire

    def set_rx_wire(self, fmt=None):
        """The format this client receives blocks over the socket in, for this client alone (a viewer may choose one):
        "cf32", "ci16", "ci8"... (see `protocol.WIRE_FORMATS`), or None: the device's wire format (`set_wire`, the
        controller's to choose). A narrow one saves bandwidth on a slow link; the server encodes each format in use
        once. Samples arriving from shared memory are complex64 already: it changes nothing there. Returns it"""
        if fmt is not None:
            protocol.wire_format(fmt)
        with self._rx_lock:
            subscribed = self._sub is not None and self._receiver is not None and self._receiver.kind == "zmq"
            if subscribed and fmt != self._rx_wire:
                # The old one given up first: the server takes them in order, so no block comes in both formats (blocks
                # published in between are lost, and show as a gap)
                self._sub.setsockopt(zmq.UNSUBSCRIBE, self._receiver.topic(self.id, self._rx_wire))
                self._sub.setsockopt(zmq.SUBSCRIBE, self._receiver.topic(self.id, fmt))
            self._rx_wire = fmt
        return fmt

    @property
    def rx_wire(self):
        """The format this client's blocks come in: `set_rx_wire`'s, or the device's (`wire`)"""
        return self._rx_wire or self.wire

    def set_tx_wire(self, fmt="native"):
        """Choose the wire format of the TX stream this client sends (it is the controller's alone, so this is local):
        "native" (the device's own layout, lossless), "cf32", "ci8", "ci16", ... Narrower than the device's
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

    @property
    def ddc(self) -> bool:
        """The `ddc` setting of the hosted radio (see `Device.ddc`)"""
        return self.get_setting("ddc")
    @ddc.setter
    def ddc(self, on):
        self.set_setting("ddc", bool(on))

    @property
    def ddc_bandwidth(self) -> float:
        """The `ddc_bandwidth` setting of the hosted radio (see `NativeDevice.ddc_bandwidth`)"""
        return self.get_setting("ddc_bandwidth")
    @ddc_bandwidth.setter
    def ddc_bandwidth(self, share):
        self.set_setting("ddc_bandwidth", share)

    @property
    def ddc_rejection(self) -> float:
        """The `ddc_rejection` setting of the hosted radio (see `NativeDevice.ddc_rejection`)"""
        return self.get_setting("ddc_rejection")
    @ddc_rejection.setter
    def ddc_rejection(self, db):
        self.set_setting("ddc_rejection", db)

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
        """How the hosted radio receives on this channel (`RxContext`; see `Device.get_rx_context`)"""
        return self._inversion_put_right(RxContext.from_json(self._call("get_rx_context", channel)))
    def get_rx_freq_range(self, channel=0):
        """As `Device.get_rx_freq_range`, of the hosted radio"""
        return [_caps.Range(*r) for r in self._call("get_rx_freq_range", channel)]
    def get_tx_freq_range(self, channel=0):
        """As `Device.get_tx_freq_range`, of the hosted radio"""
        return [_caps.Range(*r) for r in self._call("get_tx_freq_range", channel)]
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
            self._remote_caps = _track.add_modes(_caps.from_json(self._call("get_caps")))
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
        for _ in range(protocol.RX_RECV_BLOCKS):
            if not self._sub.poll(wait):
                break
            wait = 0
            _, header, payload = self._sub.recv_multipart(copy=False)
            if protocol.is_event(header.bytes):
                self._apply_change(protocol.unpack_event(payload.buffer), streamed=True)
                continue
            why = self._receiver.take(header.bytes, payload.buffer)
            if why:   # (the receiver can't go on)
                self._use_sockets(why)

    def _apply_change(self, change, streamed=False):
        """A change to the stream on the server (retunes, gains, a flush; see `protocol.change`): recorded as
        `Device._note` records a local device's, so `read` reports it in RxMeta and skips what a flush discarded. Each
        once: the caller gets its own both in the reply and on the stream (`streamed`). A change of a new stream resets
        what was known of the last one; one of an earlier stream is ignored"""
        gen, start = change["gen"], change.get("start")
        if self._gen is not None and gen < self._gen:
            return
        if gen != self._gen and (start is not None or self._gen is not None):
            self._new_stream(start)
            if not streamed and start:
                self._arrival.expect_stale()
        self._gen = gen
        if streamed:
            self._arrival.stale = None
        seq = change["seq"]
        if seq in self._changes_seen:
            return
        if len(self._changes_seen) > 4096:
            self._changes_seen.clear()
        self._changes_seen.add(seq)
        for index, kind, value, ch in change.get("events", ()):
            self._seed_now(kind, ch)
            self._rxstate.record(int(index), kind, value, ch)
        for index, seconds, ch in change.get("stamps", ()):
            self._rxstate.stamp(int(index), seconds, ch)
        discard = int(change.get("discard", 0))
        if discard > self._rxstate.discard:   # (the same one again says nothing about the changes since)
            self._rxstate.discard_before(discard)

    def _seed_now(self, kind, channel):
        """Before a change of `kind` is recorded: what was in effect until then (the blocks before it are labelled
        with that, not with the new value)"""
        before = {"freq": self._rx_freq, "rate": self._rx_rate}.get(kind)
        if before is not None:
            self._rxstate.seed(kind, channel, before)

    @property
    def stream_number(self):
        """Counts the streams seen to start (a relay's server follows it)"""
        return self._streams

    @_rx_synced
    def take_stream_changes(self) -> StreamChanges:
        return super().take_stream_changes()   # (not while a read on another thread is adding them)

    def _stream_restarted(self):
        """A new stream (indices from 0 again): the last one's positions, flush point and changes are void"""
        self._streams += 1
        self._rxstate.reset()
        self._receiver.restart()
        self._arrival.lost.clear()

    def _new_stream(self, start):
        """The server's stream started again: forget the last one, and take how this one starts (`start`, see `protocol`;
        None if that message was missed)"""
        self._stream_restarted()
        self._receiver.drop()
        self._receiver.from_start = True
        if not start:
            return
        self._state["rx"] = True
        self._rx_channels = tuple(start["channels"])
        for kind in ("freq", "rate"):
            values = {ch: value for ch, value in start[kind] if value is not None}
            for ch, value in values.items():
                self._rxstate.starts_at(kind, ch, value)
            if values:
                self._assume(**{kind: values.get(0, next(iter(values.values())))})

    def _queued(self, channel):
        return self._receiver.queued(channel)

    @_rx_synced
    def _drop_received(self):
        if self._sub is not None:
            self._pull(0)
        self._arrival.time = self._idle_since = None
        self._stream_restarted()
        self._receiver.drop()   # the old stream's; the new one has rings of its own
        self._receiver.from_start = self.is_controller

    def _rx_idle(self):
        """Nothing has arrived for `stall_timeout` seconds: ask the server (at most once per `stall_timeout`) whether
        it is there and how its device is. err.Lost when it doesn't answer, no longer hosts the device or the device
        is gone or failing (with `reconnect`: reconnects, and the read goes on); err.StreamStalled when the device
        stopped delivering"""
        try:
            self._probe_idle()
        except err.Lost as e:
            if not self.reconnect or self._closing:
                raise
            self._reconnect(str(e))

    def _probe_idle(self):
        if self.stall_timeout is None:
            return
        now = time.monotonic()
        last = self._arrival.time if self._arrival.time is not None else self._idle_since
        if last is None:
            self._idle_since = now
            return
        if now - last < self.stall_timeout or now - self._probed < self.stall_timeout:
            return
        self._probed = now
        try:
            ch = Channel(self.address, min(self.timeout, settings.client.PROBE_TIMEOUT))
            try:
                hosted = {d["id"]: d for d in ch.request(protocol.Op.LIST)["devices"]}
            finally:
                ch.close()
        except (TimeoutError, zmq.ZMQError) as e:
            raise err.Lost(f"{self.id}: no samples for {now - last:.1f}s, and the server at {self.address} doesn't "
                           f"answer ({e})") from None
        status = hosted.get(self.id)
        if status is None:
            raise err.Lost(f"{self.id}: the server at {self.address} no longer hosts it")
        health = status["health"]
        if health in (protocol.Health.LOST, protocol.Health.FAILING):
            raise err.Lost(f"{self.id}: the server's device is {'gone' if health == protocol.Health.LOST else 'failing'}")
        if health == protocol.Health.STALLED:
            raise err.StreamStalled(f"{self.id}: the server's device stopped delivering samples")
        if not status["state"]["rx"]:
            raise err.NotStreaming(f"{self.id} isn't receiving on the server (its controller stopped it)")

    @_rx_synced
    def _rx_wait(self, count, timeout, slot=0):
        channel = self._rx_channels[slot]
        deadline = time.monotonic() + timeout
        # What has arrived is queued here: `read(latest=True)` looks for the newest of it. Not once this much waits: for
        # a reader slower than the radio the rest stays with the socket, which bounds it
        if self._queued(channel) < settings.client.QUEUE_SECONDS * (self._rx_rate or 0):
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
        n, first = self._receiver.read_into(out, self._rx_channels[slot], timeout, self._pull, self._check_closing,
                                            lambda: self._rx_wait(len(out), timeout, slot=slot))
        reading = self._aligning
        if n and getattr(reading, "streams", None) is not None:
            if not reading.got:   # a stream that started before this read had any samples is the one it reads
                reading.streams, reading.got = self._streams, True
        return n, first

    @_rx_synced
    def _rx_read(self, count, slot=0):
        return self._receiver.read(count, self._rx_channels[slot], lambda out: self._rx_read_into(out, 0.0, slot))

    @_rx_synced
    def _rx_position(self, slot=0):
        age = None if self._arrival.time is None else time.monotonic() - self._arrival.time
        return self._receiver.position(self._rx_channels[slot]), age

    @_rx_synced
    def _rx_flush(self, slot=0):
        self._pull(0)
        return self._receiver.flush(self._rx_channels[slot])

    @property
    def stats(self) -> StreamStats:
        """What this client has received of the first channel since `start_rx`: `samples`, `dropped` (lost between the
        server and here: blocks the socket dropped, or samples a slow reader was lapped for in shared memory) and `age` (since
        the server last wrote). `missing` and `stalls` are counted by the server's own device, not here"""
        channel = self._rx_channels[0]
        age = None if self._arrival.time is None else time.monotonic() - self._arrival.time
        seen = self._receiver.seen(channel)
        lost = self._arrival.lost.get(channel, 0)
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
        x, end = self._receiver.take_all(channel)
        if len(x):   # handed out: the next `read` follows on, rather than reporting them lost
            self._rxstate.handed_out(channel, end)
        return x

    # --- transmitting: Device.write sends the blocks to the server, which writes them to the device --- #
    def _tx_write(self, samples, timeout, slot=0):
        if self._tx is None:
            if not self.token:
                raise err.NotController("only the controller can transmit")
            raise err.NotOpen(f"{self.id} was closed")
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
        stats = self._call("get_tx_stats", self._tx_channels[slot])
        stats.pop("block", None)   # (`_tx_flush`'s)
        return stats

    def stop_tx(self, drain=False):
        self._ensure_open("stop_tx")
        self._txstate.restart()   # first: a `write` another thread is in sends no more
        drained = False
        try:
            if drain:
                self._tx_flush()
                drained = True
        finally:
            self._call("stop_tx", **({"drain": True} if drained else {}))
    stop_tx.__doc__ = Device.stop_tx.__doc__

    def _tx_flush(self):
        """Wait until the server has given its radio every block written, those still on their way (more than a second
        of them at 1 MS/s) included. Its `stop_tx(drain=True)` then waits for the radio to send them"""
        sent = self._tx_seq
        if not (self.token and self.state["tx"] and sent > self._tx_from):
            return
        taken, since = -1, time.monotonic()
        while True:
            now = self._call("get_tx_stats", self._tx_channels[0]).get("block")
            if now is None or now >= sent - 1:
                return
            if now != taken:
                taken, since = now, time.monotonic()
            elif time.monotonic() - since > settings.client.TX_FLUSH_STALL:
                self.log.warning("%s: the server stopped taking samples with some still on their way: they aren't sent", self.id)
                return
            time.sleep(0.01)


def _forwarder(name):
    def method(self, *args, **kwargs):
        return self._call(name, *args, **kwargs)
    method.__name__ = name
    method.__doc__ = getattr(Device, name).__doc__
    method.__signature__ = inspect.signature(getattr(Device, name))   # (a relay's server reads `find_gain`'s)
    return method

# The methods a server runs for a client (`protocol.REMOTE_METHODS`, against the hosted driver: its caps, gain split,
# state) are forwarded, except those that only read `caps` (fetched once per connection) or are the client's own above
_LOCAL = frozenset({"get_tx_stats", "get_caps", "settings", "clock_sources",
                    "rx_gain_stages", "tx_gain_stages", "rx_gain_modes", "tx_gain_modes", "rx_antennas", "tx_antennas"})
for _name in sorted(protocol.REMOTE_METHODS - _LOCAL - set(vars(RemoteDevice))):
    setattr(RemoteDevice, _name, _forwarder(_name))
del _name


class RemoteTap:
    """A tap hosted by a server (`RemoteDevice.open_rx_tap`), with the surface of `pysdrlib.base.tap.RxTap`. `device` is the
    `RemoteDevice` that receives it"""

    def __init__(self, device):
        self.device = device

    @property
    def rate(self) -> float:
        """The tap's sample rate [Hz]"""
        return self.device.get_rx_sample_rate()

    @property
    def offset(self) -> float:
        """Where the tap is centred, from the frequency the radio is tuned to [Hz]. Settable, at once"""
        return self.device.get_rx_offset()
    @offset.setter
    def offset(self, hz):
        limit = self.offset_limit
        if abs(float(hz)) > limit + 1e-6:   # (as `RxTap`: the server would clamp it, and the warning stays there)
            raise err.InvalidValue(f"offset {float(hz):,.0f} Hz is more than this tap can be from the radio's centre, ±{limit:,.0f}")
        self.device.set_rx_offset(hz)

    @property
    def offset_limit(self) -> float:
        """The most the offset may be [Hz]"""
        return self.device.get_rx_offset_range()[1]

    @property
    def freq(self) -> float:
        """The tap's centre frequency [Hz]: the radio's plus the offset (as of the last change heard)"""
        return self.device.get_rx_freq()

    def read(self, count, timeout=None):
        """Exactly `count` samples (complex64); `err.Timeout` if they don't come in `timeout` seconds"""
        return self.device.read(int(count), timeout=timeout)

    def get_samples(self):
        """Whatever has arrived (complex64)"""
        return self.device.get_samples()

    def flush(self):
        """Discard what is queued"""
        return self.device.flush()

    @property
    def stats(self):
        """What this client has received of the tap (`StreamStats`)"""
        return self.device.stats

    def close(self):
        """End the tap, on the server too (the radio goes on)"""
        if self.device.state["open"]:
            self.device.close()

    def __enter__(self):
        return self
    def __exit__(self, *exc):
        self.close()
