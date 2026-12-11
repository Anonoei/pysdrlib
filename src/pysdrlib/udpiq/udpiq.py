"""A UDP stream of raw I/Q samples (receive only): see `pysdrlib.udpiq`"""
import ipaddress
import socket
import struct
import threading
import time

import numpy as np

from .. import err, logger
from ..base import convert
from ..base.caps import Capabilities, Range
from ..base.lib import samples as _samples
from ..base.native import NativeDevice


class UdpIq(NativeDevice):
    """Raw interleaved I/Q in UDP datagrams: the socket is bound at `open`, and what arrives is received like a radio's
    samples. `freq` and `rate` say what the stream is (nothing is sent back).

    Datagrams are read on a thread from `open` to `close`; what arrives while not receiving is discarded. A sample split
    across two datagrams is put back together. Samples not read within `BUFFER_SECONDS` are dropped (oldest first) and
    reported like any native device's (`on_drop`, `warn.Dropped`). Datagrams the network lost can't be seen: UDP carries
    no count."""
    OWN_EXTENSION = False
    NAME = "UDP IQ"
    CLIENT_OPEN_ARGS = ()
    CAPS = Capabilities(
        driver="", loss_detection="rate_only",
        freq=[Range(0, 1e12)], default_freq=100_000_000,
        rates=[Range(1, 1e10)], default_rate=2_000_000,
        gains={"rx": {}, "tx": {}},
    )
    CAN_TRANSMIT = False
    DUPLEX = False
    STALL_TIMEOUT = None          # the sender sets the pace
    MAX_BUFFER_SAMPLES = 2**24    # the rate is only declared: don't let it size a huge queue
    SAMPLE_FORMAT = convert.FLOAT32   # what is queued: datagrams are decoded from `wire_format` on the thread
    DATAGRAM_BYTES = 65536        # the largest datagram read (UDP's own limit)
    RECV_BUFFER_BYTES = 1 << 22   # the socket's receive buffer asked for (the system may give less)
    POLL_SECONDS = 0.1            # how often the thread looks at whether it should stop

    def __init__(self):
        super().__init__()
        self.wire_format = convert.FLOAT32
        self.sock = None
        self.group = None             # the multicast group joined, if any
        self.peer = None              # who sent the last datagram ("host:port")
        self.datagrams = 0            # datagrams received since open
        self._receiving = False
        self._partial = b""
        self._stamp = False
        self._stop = threading.Event()
        self._thread = None

    @classmethod
    def find(cls):
        return []   # a stream can't be enumerated: open it with pysdrlib.open("udpiq://:PORT")

    def _open(self, host=None, port=5004, sample_format=convert.FLOAT32, interface="0.0.0.0"):
        """host: the address to bind (default every interface), or a multicast group to join (on `interface`).
        port: the UDP port (0: any free one, see `port`). sample_format: what the datagrams hold, a name ("cf32", "ci16",
        "cu8"...: one of `pysdrlib.udpiq.FORMATS`) or a `convert.SampleFormat`"""
        self.wire_format = convert.sample_format(sample_format)
        host, port = host or "0.0.0.0", int(port)
        if not 0 <= port <= 65535:   # (before there is a socket to leave open)
            raise err.InvalidValue(f"a UDP port is 0 to 65535, not {port}")
        try:
            multicast = ipaddress.ip_address(host).is_multicast
        except ValueError:
            multicast = False   # a name: bound as given
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            if multicast:   # several receivers of one group share its port. Otherwise a second socket on the port would
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)   # take the datagrams from the first
            try:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, self.RECV_BUFFER_BYTES)
            except OSError:
                pass   # the system's default then
            s.bind(("" if multicast else host, int(port)))
            if multicast:
                s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                             struct.pack("4s4s", socket.inet_aton(host), socket.inet_aton(interface)))
            s.settimeout(self.POLL_SECONDS)
        except OSError as exc:
            s.close()
            raise err.NoDevice(f"cannot listen for UDP on {host}:{port}: {exc}") from exc
        self.sock, self.group = s, host if multicast else None
        dev = _samples.NullDevice()
        fmt = self.SAMPLE_FORMAT
        dev.set_format(fmt.kind, fmt.bits, fmt.storage, fmt.packed)
        self.device = dev
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, args=(s, dev), name="pysdrlib-udpiq", daemon=True)
        self._thread.start()
        return dev

    @property
    def port(self):
        """The UDP port bound (the one chosen, when opened with port=0)"""
        return self.sock.getsockname()[1] if self.sock is not None else None

    def _capabilities(self, caps):
        caps.channels = {"rx": 1, "tx": 0}
        return caps

    def _close(self):
        if self.state["rx"]:
            self.stop_rx()
        self._stop.set()
        if self._thread is not None:
            self._thread.join()
            self._thread = None
        if self.sock is not None:
            self.sock.close()
            self.sock = None
        self.device.close()

    def _run(self, s, dev):
        size = self.wire_format.bytes_per_sample
        log = logger.new("device.UDP IQ")
        while not self._stop.is_set():
            try:
                data, addr = s.recvfrom(self.DATAGRAM_BYTES)
            except socket.timeout:
                continue
            except OSError:
                return   # closed
            peer = f"{addr[0]}:{addr[1]}"
            if peer != self.peer:
                log.info(f"samples from {peer}")
                self.peer = peer
            self.datagrams += 1
            if not self._receiving:
                continue
            raw = self._partial + data if self._partial else data
            whole = len(raw) - len(raw) % size
            self._partial = raw[whole:]
            if not whole:
                continue
            x = self.wire_format.to_complex64(raw, whole)
            if self._stamp:   # the first sample of the stream: when the datagram holding it arrived, less what it held
                self._stamp = False
                dev.stamp_rx(time.time() - len(x) / self._rx_rate, 0)
            dev.dispatch_rx(x.view(np.float32), None, 0)

    def _start_rx(self):
        super()._start_rx()
        self._partial, self._stamp = b"", True
        self._receiving = True

    def _stop_rx(self):
        self._receiving = False
        super()._stop_rx()

    def _set_rx_freq(self, freq, channel=0):
        pass   # declared, not sent: the sender decides what it streams

    def _set_rx_sample_rate(self, rate, channel=0):
        self._rate_changed()

    def _set_rx_gain(self, gain, channel=0):
        return {}   # a stream has no gain to set

    def _set_rx_channels(self, channels):
        pass

    def _set_tx_channels(self, channels):
        pass
