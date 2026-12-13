"""A TCP stream of raw I/Q samples (receive only), as the client or the server: see `pysdrlib.tcpiq`"""
import threading
import time

from ..base import convert
from ..base.caps import Capabilities, Range
from ..base.native import NativeDevice
from ..base.stream import RxEvent
from .. import err, warn
from . import settings

from . import lib

class TcpIq(NativeDevice):
    """Samples over TCP, raw interleaved I/Q. Connect to a server that sends them (`host`, `port`), or listen for a
    client that does (`listen=True`). `freq` and `rate` say what the stream is (nothing is sent back).

    The socket is read on a thread of the extension's own, without the GIL, as fast as the network delivers: a sender is
    never held up by Python. Samples not read within `BUFFER_SECONDS` are dropped (oldest first) and reported like any
    native device's (`on_drop`, `warn.Dropped`).

    What happens to the connection is logged (`pysdrlib.device.TCP IQ`), whether anything reads or not: a sender that
    connects, drops or takes over, a server that closes the stream, an rtl_tcp header, the rate samples arrive at."""
    NAME = "TCP IQ"
    CLIENT_OPEN_ARGS = ()
    CAPS = Capabilities(
        driver="", loss_detection="rate_only",
        freq=[Range(0, 1e12)], default_freq=100_000_000,
        rates=[Range(1, 1e10)], default_rate=2_000_000,
        gains={"rx": {}, "tx": {}},
    )
    CAN_TRANSMIT = False
    DUPLEX = False
    STALL_TIMEOUT = None          # the sender sets the pace, and a server may have no client yet
    MAX_BUFFER_SAMPLES = 2**24    # the rate is only declared: don't let it size a huge queue
    SAMPLE_FORMAT = convert.FLOAT32   # the default; `open(sample_format=...)` gives an instance its own

    device: lib.tcpiq.device   # the extension's device (None until `open`)
    reconnect_timeout = None   # (`open`'s: seconds a dropped client may take to come back)
    _watcher = None            # the thread that logs what happens to the connection, while it is open
    _rate_seen = None          # the rate measurements judged so far ...
    _rate_stream = None        # ... and of which client's stream
    _rate_off = 0              # measurements in a row off the declared rate
    _rate_warned = False

    def _open(self, host=None, port=1234, timeout=5.0, listen=False, sample_format=convert.FLOAT32, reconnect_timeout=10.0):
        """host, port: the server to connect to; or, with `listen`, the address to listen on (host default: every
        interface; port 0: any free one, see `port`). timeout: seconds to connect.
        reconnect_timeout (listening): seconds to wait for a client that dropped to come back (or another to connect);
        after that, a read with nothing queued raises err.Lost, until one does. None: wait as long as it takes. Before
        the first client, a read waits as long as it takes.
        sample_format: layout of what the other end sends, a `convert.SampleFormat` or a name ("cf32", "ci16",
        "cu8", ...: one of `pysdrlib.tcpiq.FORMATS`)"""
        self.reconnect_timeout = None if reconnect_timeout is None else float(reconnect_timeout)
        f = self.SAMPLE_FORMAT = convert.sample_format(sample_format)
        layout = (f.kind, f.bits, f.storage, f.packed, f.byteorder == ">")
        if not 0 <= int(port) <= 65535:
            raise err.InvalidValue(f"a TCP port is 0 to 65535, not {port}")
        if listen:
            host = "0.0.0.0" if host is None else host
            try:
                return lib.tcpiq.listen(host, int(port), *layout)
            except lib.err.TcpIqError as exc:
                raise err.NoDevice(f"cannot listen on {host}:{port}: {exc}") from exc
        if host is None:
            raise err.NoDevice("tcpiq needs a server: open('tcpiq', host=..., port=...), or listen=True to be one")
        try:
            return lib.tcpiq.connect(host, int(port), float(timeout), *layout)
        except lib.err.TcpIqError as exc:
            raise err.NoDevice(str(exc)) from exc

    def open(self, *args, **kwargs):
        super().open(*args, **kwargs)
        if self.device is not None and self._watcher is None:
            self._watching = threading.Event()
            self._watcher = threading.Thread(target=self._watch, args=(self.device, self._watching), name="tcpiq-watch",
                                             daemon=True)
            self._watcher.start()

    def _close(self):
        watcher, self._watcher = self._watcher, None
        if watcher is not None:
            self._watching.set()
            watcher.join(2 * settings.tcpiq.WATCH)
        super()._close()

    # what the watcher says to `on_event` listeners, besides logging it (the thread that watches calls them): `RxEvent.kind` of
    # each, with its `detail` in words
    PEER_EVENTS = {"takeover": "peer_takeover", "connected": "peer_connected", "dropped": "peer_dropped", "closed": "peer_closed",
                   "rate": "peer_rate"}

    def on_event(self, callback, kinds=None):
        """`Device.on_event`; a sender already connected is said to the new listener at once (`peer_connected`: it connected
        before anyone listened, as a client does at `open`)"""
        super().on_event(callback, kinds)
        peer = self.peer
        if peer and (kinds is None or "peer_connected" in kinds):
            try:
                callback(RxEvent(self.PEER_EVENTS["connected"], 0, 0, detail=f"{peer} is connected", time=time.monotonic()))
            except Exception:
                self.log.exception("an on_event callback raised")
        return callback

    def _said(self, what, detail, value=None):
        self._emit(RxEvent(self.PEER_EVENTS[what], 0, 0, value=value, detail=detail, time=time.monotonic()))

    def _watch(self, d, stop):
        """Log what happens to the connection, and say it to `on_event` listeners (kinds `PEER_EVENTS`: a sender connected,
        dropped or took over, the server closed the stream, the rate the samples arrive at when it is not the one set), on a
        thread of its own, until `stop`"""
        log, listening = self.log, d.listening
        peer, conns, replaced, rtl, rated = None, d.connections, d.replaced, False, None   # (rated: the rate set when it was said)
        while not stop.wait(settings.tcpiq.WATCH):
            try:
                now, n, r = d.peer or None, d.connections, d.replaced
                if r > replaced and now:
                    log.info("sender %s took over from %s", now, peer or "the previous one")
                    self._said("takeover", f"{now} took over from {peer or 'the previous sender'}")
                elif now != peer or n != conns:
                    if peer and not now:
                        log.warning("sender %s dropped%s", peer, ", waiting for one to connect" if listening else "")
                        self._said("dropped", f"{peer} dropped" + (", waiting for one to connect" if listening else ""))
                    if now:
                        log.info("sender %s %s", now, "connected" if listening else "is the server")
                        self._said("connected", f"{now} " + ("connected" if listening else "is the server"))
                if now != peer or n != conns:   # a new sender: said afresh
                    rtl, rated = False, None
                peer, conns, replaced = now, n, r
                if not listening and d.eof and not stop.is_set():   # (closing it ourselves is not the server's doing)
                    log.warning("the server %s closed the stream", peer or "")
                    self._said("closed", f"the server {peer or ''} closed the stream")
                    return
                if now and not rtl and d.rtl_header:
                    rtl = True
                    log.info("rtl_tcp server, tuner %s", d.rtl_tuner_name or f"type {d.rtl_tuner}")
                set_rate = float(self.get_rx_sample_rate())
                if now and d.rx_rate and rated != set_rate:   # (once for a sender, and again when the rate set changes)
                    if rated is None:
                        log.info("samples arriving at %s/s", f"{d.rx_rate:,.0f}")
                    rated = set_rate
                    if set_rate and abs(d.rx_rate - set_rate) > settings.tcpiq.RATE_TOLERANCE * set_rate:
                        self._said("rate", f"samples arrive at {d.rx_rate:,.0f}/s, not the {set_rate:,.0f}/s set", d.rx_rate)
            except Exception as e:   # (never let watching take anything down)
                log.debug("watching the connection: %s", e)
                return

    @property
    def eof(self):
        """The server closed the stream (connected only: a listening device accepts the next client)"""
        return self.device is not None and self.device.eof
    @property
    def peer(self):
        """"host:port" of the other end, or None when nothing is connected"""
        return (self.device.peer or None) if self.device is not None else None
    @property
    def connections(self):
        """Clients accepted since `open` (listening)"""
        return self.device.connections if self.device is not None else 0
    @property
    def reconnects(self):
        """Clients that connected while one was (listening): each took over, as a sender reconnecting after its
        connection died does"""
        return self.device.replaced if self.device is not None else 0
    @property
    def port(self):
        """The local port (the one chosen, after listening on port 0)"""
        return self.device.port if self.device is not None else None

    @property
    def measured_rate(self):
        """Samples per second arriving, over the latest second or so (receiving or not), or None when not known yet
        (or nothing is arriving). Only a sender paced in real time arrives at its sample rate: this checks the declared
        `rate` (a warning when they disagree), it never sets it"""
        rate = self.device.rx_rate if self.device is not None else 0.0
        return rate or None

    @property
    def rate_mismatch(self):
        """Whether `measured_rate` is more than RATE_TOLERANCE (relatively) from the declared `rate`, or None while it
        isn't known. The latest measurement alone: `read` warns (warn.RateMismatch) only after RATE_WINDOWS in a row"""
        rate = self.measured_rate
        if rate is None or not self._rx_rate:
            return None
        return abs(rate - self._rx_rate) > settings.tcpiq.RATE_TOLERANCE * self._rx_rate

    def _check_counters(self, *counters, have_samples):
        super()._check_counters(*counters, have_samples=have_samples)
        d = self.device
        windows = d.rate_windows
        if windows == self._rate_seen:
            return
        self._rate_seen = windows
        rate = d.rx_rate
        stream = d.connections
        if stream != self._rate_stream:   # a new client: judge it afresh
            self._rate_stream, self._rate_off, self._rate_warned = stream, 0, False
        if not rate or abs(rate - self._rx_rate) <= settings.tcpiq.RATE_TOLERANCE * self._rx_rate:
            self._rate_off = 0
            return
        self._rate_off += 1
        if self._rate_off >= settings.tcpiq.RATE_WINDOWS and not self._rate_warned:
            self._rate_warned = True
            warn.RateMismatch(f"{self.NAME}: samples arrive at {rate:,.0f}/s, but the rate is declared as {self._rx_rate:,.0f}; "
                              "set_rx_sample_rate() to what the sender streams (a sender not paced in real time, "
                              "replaying a file, also arrives faster)")

    def _set_rx_sample_rate(self, rate, channel=0):
        self._rate_off, self._rate_warned = 0, False   # judge the new rate afresh
        self._rate_changed()

    @property
    def rtl_tcp(self):
        """What the rtl_tcp server said about its dongle, when the stream began with rtl_tcp's 12-byte header (which
        is skipped, not read as samples): {"tuner": name, "tuner_type": n, "gain_count": n}; None otherwise (or not yet)"""
        d = self.device
        if d is None or not d.rtl_header:
            return None
        return {"tuner": d.rtl_tuner_name or f"type {d.rtl_tuner}", "tuner_type": d.rtl_tuner,
                "gain_count": d.rtl_gain_count}

    def _rx_lost(self):
        """Connected: the server closed the stream, or keepalive found it gone. Listening: the client dropped
        `reconnect_timeout` seconds ago, and none has connected since"""
        d, limit = self.device, self.reconnect_timeout
        if d is None:
            return None
        if not d.listening:
            return ("the server closed the stream, or stopped answering: open the device again to reconnect"
                    if d.eof else None)
        if limit is None:
            return None
        gone = d.disconnected_for
        if gone > limit:
            return (f"the client dropped {gone:.1f}s ago and has not reconnected (reconnect_timeout {limit:g}s); "
                    "still listening: reading works again once one connects")
        return None

    def _set_rx_freq(self, freq, channel=0):
        pass   # declared, not sent: the sender decides what it streams

    def _set_rx_gain(self, gain, channel=0):
        return {}   # a stream has no gain to set (initialize asks)

    def _set_rx_channels(self, channels):
        pass
    def _set_tx_channels(self, channels):
        pass
