"""
TCP I/Q stream bindings (pybind11): the socket is read on a thread of the device's own, without the GIL
"""
from __future__ import annotations
import collections.abc
import numpy
import numpy.typing
from pysdrlib.tcpiq.lib import err
import typing
__all__: list[str] = ['connect', 'device', 'err', 'listen']
class device:
    def __init__(self) -> None:
        """
        A closed device; use the module's open() to get an open one.
        """
    def add_rx_tap(self, slot: typing.SupportsInt | typing.SupportsIndex, in_rate: typing.SupportsFloat | typing.SupportsIndex, out_rate: typing.SupportsFloat | typing.SupportsIndex, offset: typing.SupportsFloat | typing.SupportsIndex, pass_: typing.SupportsFloat | typing.SupportsIndex, atten_db: typing.SupportsFloat | typing.SupportsIndex, capacity: typing.SupportsInt | typing.SupportsIndex) -> int:
        """
        Another DDC on the slot's stream, centred `offset` Hz from it, at `out_rate`, into a queue of `capacity` samples: the tap's number
        """
    def close(self) -> None:
        ...
    def dispatch_rx(self, data: collections.abc.Buffer, valid: typing.Any = None, slot: typing.SupportsInt | typing.SupportsIndex = 0) -> int:
        ...
    def flush_rx(self, slot: typing.SupportsInt | typing.SupportsIndex = 0) -> int:
        """
        Discard everything queued in a slot, gaps and all; returns how many samples.
        """
    def flush_rx_tap(self, id: typing.SupportsInt | typing.SupportsIndex) -> int:
        ...
    def is_streaming(self) -> bool:
        ...
    def read_rx(self, count: typing.Any = None, slot: typing.SupportsInt | typing.SupportsIndex = 0) -> numpy.typing.NDArray[numpy.complex64]:
        ...
    def read_rx_into(self, out: numpy.typing.NDArray[numpy.complex64], timeout: typing.SupportsFloat | typing.SupportsIndex, slot: typing.SupportsInt | typing.SupportsIndex = 0) -> tuple[int, int, int, int, int, int, int, float]:
        ...
    def read_rx_tap(self, id: typing.SupportsInt | typing.SupportsIndex, count: typing.SupportsInt | typing.SupportsIndex, timeout: typing.SupportsFloat | typing.SupportsIndex) -> tuple[numpy.typing.NDArray[numpy.complex64], int]:
        ...
    def remove_rx_tap(self, id: typing.SupportsInt | typing.SupportsIndex) -> None:
        ...
    def reset_rx_stats(self) -> None:
        ...
    def retarget_rx_tap(self, id: typing.SupportsInt | typing.SupportsIndex, in_rate: typing.SupportsFloat | typing.SupportsIndex, out_rate: typing.SupportsFloat | typing.SupportsIndex, pass_: typing.SupportsFloat | typing.SupportsIndex, atten_db: typing.SupportsFloat | typing.SupportsIndex) -> None:
        """
        Make a tap again for a new rate in (its queue is discarded)
        """
    def rx_counters(self, slot: typing.SupportsInt | typing.SupportsIndex = 0) -> tuple[int, int, int, int, float]:
        ...
    def rx_overload(self, slot: typing.SupportsInt | typing.SupportsIndex = 0) -> tuple[int, int]:
        """
        (over, total): the samples of the input of a DDC at full scale, and all, counted so far
        """
    def rx_sample_format(self) -> tuple[str, int, int, bool]:
        ...
    def rx_start_latency(self, slot: typing.SupportsInt | typing.SupportsIndex = 0) -> typing.Any:
        """
        (seconds from the last start to the first samples delivered, the samples of that delivery), or None before any
        """
    def rx_stats(self, slot: typing.SupportsInt | typing.SupportsIndex = 0) -> dict:
        ...
    def rx_tap_stats(self, id: typing.SupportsInt | typing.SupportsIndex) -> dict:
        ...
    def set_rx_buffer(self, samples: typing.SupportsInt | typing.SupportsIndex, slots: typing.SupportsInt | typing.SupportsIndex = 1) -> int:
        """
        Queue up to `samples` complex samples (the oldest are dropped past that) in each of `slots` queues (one per channel of a multi-channel stream); discards pending ones. Returns the `total` of the first queue as it was discarded.
        """
    def set_rx_ddc(self, in_rate: typing.SupportsFloat | typing.SupportsIndex, out_rate: typing.SupportsFloat | typing.SupportsIndex) -> float:
        """
        A DDC between each receive queue and the stream from the next set_rx_buffer: rate in, rate wanted out (0: none). Returns the rate it makes
        """
    def set_rx_filter(self, pass_: typing.SupportsFloat | typing.SupportsIndex, atten_db: typing.SupportsFloat | typing.SupportsIndex) -> None:
        """
        The DDC's filter, from the next set_rx_buffer: its passband's edge (0.25-0.46 of the rate out) and the stopband's depth (40-140 dB)
        """
    def set_rx_gain_linear(self, gain: typing.SupportsFloat | typing.SupportsIndex) -> None:
        """
        A gain (linear) on what each receive queue gets, from the next transfer
        """
    def set_rx_notches(self, notches: collections.abc.Sequence[tuple[typing.SupportsFloat | typing.SupportsIndex, typing.SupportsFloat | typing.SupportsIndex]], rate: typing.SupportsFloat | typing.SupportsIndex) -> None:
        """
        Notches on the stream: (offset from its centre, width) in Hz each, for a stream at `rate`; replaces the last
        """
    def set_rx_overload_level(self, level: typing.SupportsFloat | typing.SupportsIndex) -> None:
        """
        What counts as full scale in the input of a DDC, for take_rx_overload (a fraction of it)
        """
    def set_rx_shift(self, hz: typing.SupportsFloat | typing.SupportsIndex) -> None:
        """
        What the DDC moves to 0 Hz, from the stream's centre: at once
        """
    def set_rx_tap_offset(self, id: typing.SupportsInt | typing.SupportsIndex, hz: typing.SupportsFloat | typing.SupportsIndex) -> None:
        ...
    def skip_rx(self, samples: typing.SupportsInt | typing.SupportsIndex, slot: typing.SupportsInt | typing.SupportsIndex = 0) -> None:
        ...
    def stamp_rx(self, t: typing.SupportsFloat | typing.SupportsIndex, slot: typing.SupportsInt | typing.SupportsIndex = 0) -> None:
        ...
    def start_rx(self) -> None:
        ...
    def start_rx_after(self, delay: typing.SupportsFloat | typing.SupportsIndex) -> None:
        """
        Start receiving `delay` seconds from now, to the microsecond (the wait runs here, without the GIL)
        """
    def stop_rx(self) -> None:
        ...
    def take_rx_stamps(self, slot: typing.SupportsInt | typing.SupportsIndex = 0) -> list:
        ...
    def wait_rx(self, samples: typing.SupportsInt | typing.SupportsIndex, timeout: typing.SupportsFloat | typing.SupportsIndex, slot: typing.SupportsInt | typing.SupportsIndex = 0) -> int:
        """
        Wait until `samples` are queued (at most the queue's size) or `timeout` seconds pass (negative: no limit); returns how many are queued.
        """
    @property
    def connections(self) -> int:
        ...
    @property
    def disconnected_for(self) -> float:
        ...
    @property
    def eof(self) -> bool:
        ...
    @property
    def is_open(self) -> bool:
        ...
    @property
    def listening(self) -> bool:
        ...
    @property
    def peer(self) -> str:
        ...
    @property
    def port(self) -> int:
        ...
    @property
    def rate_windows(self) -> int:
        ...
    @property
    def replaced(self) -> int:
        ...
    @property
    def rtl_gain_count(self) -> int:
        ...
    @property
    def rtl_header(self) -> bool:
        ...
    @property
    def rtl_tuner(self) -> int:
        ...
    @property
    def rtl_tuner_name(self) -> typing.Any:
        ...
    @property
    def rx_rate(self) -> float:
        """
        Samples per second arriving (latest ~1 s window); 0.0 when not known
        """
    @property
    def rx_slots(self) -> int:
        ...
def connect(host: str, port: typing.SupportsInt | typing.SupportsIndex, timeout: typing.SupportsFloat | typing.SupportsIndex, kind: str, bits: typing.SupportsInt | typing.SupportsIndex, storage: typing.SupportsInt | typing.SupportsIndex, packed: bool = False, big_endian: bool = False) -> device:
    """
    Connect to a server that sends raw I/Q in the given layout
    """
def listen(host: str, port: typing.SupportsInt | typing.SupportsIndex, kind: str, bits: typing.SupportsInt | typing.SupportsIndex, storage: typing.SupportsInt | typing.SupportsIndex, packed: bool = False, big_endian: bool = False) -> device:
    """
    Listen for a client that sends raw I/Q in the given layout (port 0: any free port, see device.port)
    """
