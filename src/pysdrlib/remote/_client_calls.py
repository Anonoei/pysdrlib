"""`RemoteDevice`'s control of a radio, and the calls it has the server run"""
import contextlib
import time
import numpy as np
import zmq
from .. import err, units
from ..base import caps as _caps
from ..base import convert
from ..base import gainsearch as _capture
from ..base import gain as _gain
from ..base import track as _track
from ..base.device import Device
from ..base.stream import RxContext
from . import protocol
from . import settings


class _Restarted(Exception):
    """A new stream started while a read of several channels was lining them up"""


class _Calls:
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
        if isinstance(gain, str) and gain in units.GAIN_MODES and stage is None:
            return self.set_rx_gain_mode(gain, channel=channel)
        return self._call("set_rx_gain", gain, stage=stage, channel=channel, flush=flush)

    def initialize(self, freq=None, rate=None, rx_gain=None, tx_gain=None, lo_offset=None, gain_seconds=None, headroom_db=None,
                   exact_rate=False):
        auto = isinstance(rx_gain, str) and rx_gain in _capture.AUTO
        kept = rx_gain if isinstance(rx_gain, str) and rx_gain in units.GAIN_MODES else None
        _track.check_search("track" if auto else kept or "manual", gain_seconds, headroom_db)
        context = self._call("initialize", freq=freq, rate=rate, rx_gain=None if auto or kept else rx_gain, tx_gain=tx_gain,
                             exact_rate=exact_rate)
        if lo_offset is not None:   # (before a gain is searched for: it is of what the radio then reads)
            self.set_rx_lo_offset(lo_offset)
        if kept:
            self.set_rx_gain_mode(kept, **_track.search_args(kept, gain_seconds, headroom_db))
            return self.get_rx_context()
        if auto:
            self.find_gain(goal=_capture.AUTO[rx_gain], **_track.search_args(None, gain_seconds, headroom_db))
            return self.get_rx_context()
        if lo_offset is not None:
            return self._inversion_put_right(self.get_rx_context())
        return self._inversion_put_right(RxContext.from_json(context))
    initialize.__doc__ = Device.initialize.__doc__

    # "track" is the client's: its reads are what the tracker looks at, and the server is "manual" and searches when asked
    def set_rx_gain_mode(self, mode, channel=0, seconds=None, headroom_db=None, inline=True):
        search = _track.check_search(mode, seconds, headroom_db, inline)
        if mode in _track.MODES:
            if mode not in self.caps.gain_modes.get("rx", ()):
                raise err.NotSupported(f"{self.id} has no RX gain mode {mode!r}")
            if self._call("get_rx_gain_mode", channel=channel) != "manual":
                self._call("set_rx_gain_mode", "manual", channel=channel)
            self._trackers[channel] = _track.Tracker(_track.MODES[mode], *search, inline=inline)
            if search[1] is not None:
                self._headroom[channel] = search[1]
            self._gain_mode[("rx", channel)] = mode
            return mode
        self._trackers.pop(channel, None)
        self._gain_mode.pop(("rx", channel), None)
        return self._call("set_rx_gain_mode", mode, channel=channel)

    def get_rx_gain_mode(self, channel=0):
        mode = self._gain_mode.get(("rx", channel))
        return mode if mode in _track.MODES else self._call("get_rx_gain_mode", channel=channel)

    set_rx_gain_mode.__doc__, get_rx_gain_mode.__doc__ = Device.set_rx_gain_mode.__doc__, Device.get_rx_gain_mode.__doc__

    def find_gain(self, channel=0, count=65536, max_clip=_gain.MAX_CLIP, clip_level=_gain.CLIP_LEVEL, headroom_db=None, confirm=None,
                  timeout=None, skip=0, capture=None, goal="clip", report=False, knee_margin_db=6.0, near=None, seconds=None,
                  signal=None, empty=None):
        """The gain is found on the server; a `capture` is read here, over the stream"""
        count = _track.look_count(self, (channel,) if np.isscalar(channel) else tuple(channel), count, seconds)
        args = dict(channel=channel, count=count, max_clip=max_clip, clip_level=clip_level, headroom_db=headroom_db,
                    confirm=confirm, timeout=timeout, skip=skip)
        if goal != "clip" or report:   # (a server older than goal= takes the call as it always did)
            args.update(goal=goal, report=bool(report), knee_margin_db=knee_margin_db)
        if signal is not None or empty is not None:
            args.update(signal=None if signal is None else list(signal), empty=None if empty is None else list(empty))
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
        if method in ("start_rx", "start_tx"):   # a start at a time: the call returns when it begins (a radio with no clock of its own)
            args, kwargs, lead = self._start_by_server_clock(method, args, kwargs)
            if lead > 0:
                extra["wait"] = self.timeout + lead
        if method in ("measure_tx_rx_latency", "measure_tx_start_latency"):   # a few runs, each a second or two of timed streams
            extra["wait"] = self.timeout + settings.client.MEASURE_SECONDS * kwargs.get("repeat", 3)
        if method == "measure_rx_start_latency":
            extra["wait"] = self.timeout + kwargs.get("repeat", 8)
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
        if method in ("measure_tx_rx_latency", "measure_tx_start_latency"):
            self._remote_caps = None   # (the server's `caps.tx_rx_latency` is the measured one now)
        return reply.get("result")

    def _gain_now(self, ch):
        seen = self.__dict__.setdefault("_gain_cache", {})
        at, value = seen.get(ch, (None, None))
        now = time.monotonic()
        if at is None or now - at > settings.client.GAIN_CACHE:
            value = self.get_rx_gain_db(channel=ch)
            seen[ch] = (now, value)
        return value

    def _stimulus_network(self):
        """The round trip to the server (`sync_clock`, a few exchanges): what a stimulus waits for more than a local radio's"""
        try:
            return float(self.sync_clock(rounds=3).get("rtt") or 0.0)
        except Exception:
            return 0.0

    def sync_clock(self, rounds=None):
        """Find how far the server's clock (`time.time()` there) is from this computer's, as a program that starts a
        radio at a time of the computer's needs: `rounds` exchanges (default `settings.client.CLOCK_ROUNDS`), the one
        that was least delayed setting the offset, as NTP does. Returns `{"offset": server less client [s], "error":
        at most this far off [s], "rtt": that exchange's round trip [s]}`; a server too old to tell the time is taken
        to agree (offset 0, error None). A timed start does this itself, and again after a minute"""
        best = None
        try:
            for _ in range(rounds or settings.client.CLOCK_ROUNDS):
                before = time.time()
                told = self._c2.request(protocol.Op.TIME)["time"]
                after = time.time()
                if best is None or after - before < best[0]:
                    best = (after - before, told - (before + after) / 2)
        except (err.ProtocolError, ValueError, KeyError, TypeError):   # (an op this server doesn't know)
            self._clock = {"offset": 0.0, "error": None, "rtt": None, "when": time.monotonic()}
        else:
            self._clock = {"offset": best[1], "error": best[0] / 2, "rtt": best[0], "when": time.monotonic()}
        return {k: v for k, v in self._clock.items() if k != "when"}

    @property
    def clock_offset(self) -> float:
        """The server's clock less this computer's [s] (`sync_clock`, found again when it is a minute old)"""
        clock = self.__dict__.get("_clock")
        if clock is None or time.monotonic() - clock["when"] > settings.client.CLOCK_MAX_AGE:
            self.sync_clock()
        return self._clock["offset"]

    def _start_by_server_clock(self, method, args, kwargs):
        """(args, kwargs, lead): a start `at` a time of this computer's clock, put in the server's (a radio with no clock of
        its own starts by its computer's: `Device.start_rx`), and the seconds until then, which the call takes to return"""
        at = kwargs.get("at", args[2] if len(args) > 2 else None)
        if at is None:
            return args, kwargs, 0.0
        timed = self.caps.timed_start if method == "start_rx" else self.caps.timed_tx
        if timed:   # (a USRP returns at once: the start is queued in the radio, and `at` is its clock's)
            return args, kwargs, 0.0
        try:
            at = float(at)
        except (TypeError, ValueError):
            return args, kwargs, 0.0
        try:
            offset = self.clock_offset
        except (err.ProtocolError, err.Timeout, zmq.ZMQError, OSError):   # (the server's clock is not known now: no offset, as for its first start)
            offset = self.__dict__.get("_clock", {}).get("offset", 0.0)
        if len(args) > 2:
            args = [*args[:2], at + offset, *args[3:]]
        else:
            kwargs = {**kwargs, "at": at + offset}
        return args, kwargs, at - time.time()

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
    def rx_start_latency(self):
        """The hosted radio's `rx_start_latency`"""
        return self._call("get_start_latency")["rx"]
    @property
    def tx_start_latency(self):
        """The hosted radio's `tx_start_latency`"""
        return self._call("get_start_latency")["tx"]

    @property
    def ddc_rejection(self) -> float:
        """The `ddc_rejection` setting of the hosted radio (see `NativeDevice.ddc_rejection`)"""
        return self.get_setting("ddc_rejection")
    @ddc_rejection.setter
    def ddc_rejection(self, db):
        self.set_setting("ddc_rejection", db)

    def tx_pipeline(self, channel=0) -> dict:
        """As `Device.tx_pipeline`, of the hosted radio (its delays, not this class's)"""
        return self._call("tx_pipeline", channel)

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
