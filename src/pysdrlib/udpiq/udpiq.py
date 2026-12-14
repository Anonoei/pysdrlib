"""A UDP stream of raw I/Q samples (receive only): see `pysdrlib.udpiq`"""
import ipaddress

from .. import err
from ..base import convert
from ..base.caps import Capabilities, Range
from ..base.source import StreamSource
from . import lib


class UdpIq(StreamSource):
    """Raw interleaved I/Q in UDP datagrams: the socket is bound at `open`, and what arrives is received like a radio's
    samples. `freq` and `rate` say what the stream is (nothing is sent back).

    Datagrams are read on a thread of the extension's from `open` to `close`, without the GIL; what arrives while not
    receiving is discarded. A sample split across two datagrams is put back together. Samples not read within
    `BUFFER_SECONDS` are dropped (oldest first) and reported like any native device's (`on_drop`, `warn.Dropped`).
    Datagrams the network lost can't be seen: UDP carries no count."""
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
    SAMPLE_FORMAT = convert.FLOAT32   # what the datagrams hold (`open` sets it to the format asked for)
    DATAGRAM_BYTES = 65536        # the largest datagram read (UDP's own limit)
    RECV_BUFFER_BYTES = 1 << 22   # the socket's receive buffer asked for (the system may give less)

    group = None                  # the multicast group joined, if any

    @classmethod
    def find(cls):
        return []   # a stream can't be enumerated: open it with pysdrlib.open("udpiq://:PORT")

    def _open(self, host=None, port=5004, sample_format=convert.FLOAT32, interface="0.0.0.0"):
        """host: the address to bind (default every interface), or a multicast group to join (on `interface`).
        port: the UDP port (0: any free one, see `port`). sample_format: what the datagrams hold, a name ("cf32", "ci16",
        "cu8"...: one of `pysdrlib.udpiq.FORMATS`) or a `convert.SampleFormat`"""
        f = self.SAMPLE_FORMAT = convert.sample_format(sample_format)
        host, port = host or "0.0.0.0", int(port)
        if not 0 <= port <= 65535:
            raise err.InvalidValue(f"a UDP port is 0 to 65535, not {port}")
        try:
            multicast = ipaddress.ip_address(host).is_multicast
        except ValueError:
            multicast = False   # a name: bound as given
        try:
            dev = lib.udpiq.listen("" if multicast else host, port, host if multicast else "", interface,
                                   self.RECV_BUFFER_BYTES, self.DATAGRAM_BYTES,
                                   f.kind, f.bits, f.storage, f.packed, f.byteorder == ">")
        except lib.err.UdpIqError as exc:
            raise err.NoDevice(f"cannot listen for UDP on {host}:{port}: {exc}") from exc
        self.group = host if multicast else None
        return dev

    @property
    def peer(self):
        """Who sent the latest datagram ("host:port"); None before one"""
        return (self.device.peer or None) if self.device is not None else None

    @property
    def datagrams(self):
        """Datagrams received since open"""
        return self.device.datagrams if self.device is not None else 0

    @property
    def port(self):
        """The UDP port bound (the one chosen, when opened with port=0)"""
        return self.device.port if self.device is not None else None

    def _capabilities(self, caps):
        caps.channels = {"rx": 1, "tx": 0}
        return caps

    def _start_rx(self):
        self.device.set_rate(self._rx_rate)
        super()._start_rx()

    def _set_rx_sample_rate(self, rate, channel=0):
        self._rate_changed()
        if self.device is not None:
            self.device.set_rate(rate)
