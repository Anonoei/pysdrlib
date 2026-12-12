"""
HackRF bindings (pybind11)
"""
from __future__ import annotations
import collections.abc
import numpy
import numpy.typing
from pysdrlib.hackrf.lib import err
import typing
__all__: list[str] = ['BYTES_PER_BLOCK', 'MAX_SWEEP_RANGES', 'RF_PATH_FILTER', 'SAMPLES_PER_BLOCK', 'device', 'device_list', 'device_list_open', 'err', 'exit', 'init', 'library_release', 'library_version', 'open', 'open_by_serial']
class RF_PATH_FILTER:
    """
    Members:
    
      BYPASS
    
      LOW_PASS
    
      HIGH_PASS
    """
    BYPASS: typing.ClassVar[RF_PATH_FILTER]
    HIGH_PASS: typing.ClassVar[RF_PATH_FILTER]
    LOW_PASS: typing.ClassVar[RF_PATH_FILTER]
    __members__: typing.ClassVar[dict[str, RF_PATH_FILTER]]
    @typing.overload
    def __eq__(self, other: RF_PATH_FILTER) -> bool:
        ...
    @typing.overload
    def __eq__(self, other: typing.SupportsInt | typing.SupportsIndex) -> bool:
        ...
    @typing.overload
    def __eq__(self, other: typing.Any) -> bool:
        ...
    def __getstate__(self) -> int:
        ...
    def __hash__(self) -> int:
        ...
    def __index__(self) -> int:
        ...
    def __init__(self, value: typing.SupportsInt | typing.SupportsIndex) -> None:
        ...
    def __int__(self) -> int:
        ...
    @typing.overload
    def __ne__(self, other: RF_PATH_FILTER) -> bool:
        ...
    @typing.overload
    def __ne__(self, other: typing.SupportsInt | typing.SupportsIndex) -> bool:
        ...
    @typing.overload
    def __ne__(self, other: typing.Any) -> bool:
        ...
    def __repr__(self) -> str:
        ...
    def __setstate__(self, state: typing.SupportsInt | typing.SupportsIndex) -> None:
        ...
    def __str__(self) -> str:
        ...
    @property
    def name(self) -> str:
        ...
    @property
    def value(self) -> int:
        ...
class device_list:
    def __init__(self) -> None:
        ...
    def __len__(self) -> int:
        ...
    def close(self) -> None:
        ...
    @property
    def device_count(self) -> int:
        ...
    @property
    def serial_numbers(self) -> list[str]:
        ...
    @property
    def usb_board_ids(self) -> list[int]:
        ...
class device:
    def __init__(self) -> None:
        """
        A closed device; use the module's open() to get an open one.
        """
    def add_rx_tap(self, slot: typing.SupportsInt | typing.SupportsIndex, in_rate: typing.SupportsFloat | typing.SupportsIndex, out_rate: typing.SupportsFloat | typing.SupportsIndex, offset: typing.SupportsFloat | typing.SupportsIndex, pass_: typing.SupportsFloat | typing.SupportsIndex, atten_db: typing.SupportsFloat | typing.SupportsIndex, capacity: typing.SupportsInt | typing.SupportsIndex) -> int:
        """
        Another DDC on the slot's stream, centred `offset` Hz from it, at `out_rate`, into a queue of `capacity` samples: the tap's number
        """
    def board_id_read(self) -> int:
        ...
    def board_partid_serialno_read(self) -> tuple[str, str]:
        ...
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
    def hold_tx(self, delay: typing.SupportsFloat | typing.SupportsIndex) -> None:
        """
        Hold what is written back for `delay` seconds from now (after set_tx_buffer, before start_tx)
        """
    def is_streaming(self) -> bool:
        ...
    def is_transmitting(self) -> bool:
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
    def set_antenna_enable(self, arg0: bool) -> None:
        ...
    def set_baseband_filter_bandwidth(self, arg0: typing.SupportsInt | typing.SupportsIndex) -> None:
        ...
    def set_freq(self, arg0: typing.SupportsInt | typing.SupportsIndex) -> None:
        ...
    def set_hw_sync_mode(self, arg0: bool) -> None:
        ...
    def set_rx_bb_gain(self, arg0: typing.SupportsInt | typing.SupportsIndex) -> None:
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
    def set_rx_if_gain(self, arg0: typing.SupportsInt | typing.SupportsIndex) -> None:
        ...
    def set_rx_notches(self, notches: collections.abc.Sequence[tuple[typing.SupportsFloat | typing.SupportsIndex, typing.SupportsFloat | typing.SupportsIndex]], rate: typing.SupportsFloat | typing.SupportsIndex) -> None:
        """
        Notches on the stream: (offset from its centre, width) in Hz each, for a stream at `rate`; replaces the last
        """
    def set_rx_overload_level(self, level: typing.SupportsFloat | typing.SupportsIndex) -> None:
        """
        What counts as full scale in the input of a DDC, for take_rx_overload (a fraction of it)
        """
    def set_rx_rf_gain(self, arg0: bool) -> None:
        ...
    def set_rx_shift(self, hz: typing.SupportsFloat | typing.SupportsIndex) -> None:
        """
        What the DDC moves to 0 Hz, from the stream's centre: at once
        """
    def set_rx_tap_offset(self, id: typing.SupportsInt | typing.SupportsIndex, hz: typing.SupportsFloat | typing.SupportsIndex) -> None:
        ...
    def set_sample_rate(self, arg0: typing.SupportsFloat | typing.SupportsIndex) -> None:
        ...
    def set_transfer(self, arg0: typing.SupportsInt | typing.SupportsIndex, arg1: typing.SupportsInt | typing.SupportsIndex) -> None:
        ...
    def set_tx_buffer(self, samples: typing.SupportsInt | typing.SupportsIndex) -> None:
        ...
    def set_tx_if_gain(self, arg0: typing.SupportsInt | typing.SupportsIndex) -> None:
        ...
    def set_tx_rf_gain(self, arg0: bool) -> None:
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
    def start_tx(self) -> None:
        ...
    def stop_rx(self) -> None:
        ...
    def stop_tx(self) -> None:
        ...
    def take_rx_stamps(self, slot: typing.SupportsInt | typing.SupportsIndex = 0) -> list:
        ...
    def tx_error(self) -> str:
        ...
    def tx_stats(self, slot: typing.SupportsInt | typing.SupportsIndex = 0) -> dict:
        ...
    def usb_api_version_read(self) -> str:
        ...
    def version_string_read(self) -> str:
        ...
    def wait_rx(self, samples: typing.SupportsInt | typing.SupportsIndex, timeout: typing.SupportsFloat | typing.SupportsIndex, slot: typing.SupportsInt | typing.SupportsIndex = 0) -> int:
        """
        Wait until `samples` are queued (at most the queue's size) or `timeout` seconds pass (negative: no limit); returns how many are queued.
        """
    def write_tx(self, samples: typing.Annotated[numpy.typing.ArrayLike, numpy.complex64], timeout: typing.SupportsFloat | typing.SupportsIndex = -1.0, slot: typing.SupportsInt | typing.SupportsIndex = 0) -> int:
        """
        Queue complex64 samples for the `slot`-th transmit channel, waiting up to `timeout` seconds (negative: no limit) for room; returns how many were queued.
        """
    @property
    def is_open(self) -> bool:
        ...
    @property
    def rx_slots(self) -> int:
        ...
def device_list_open(arg0: device_list, arg1: typing.SupportsInt | typing.SupportsIndex) -> device:
    ...
def exit() -> None:
    ...
def init() -> None:
    ...
def library_release() -> str:
    ...
def library_version() -> str:
    ...
def open() -> device:
    ...
def open_by_serial(arg0: str) -> device:
    ...
BYTES_PER_BLOCK: int = 16384
MAX_SWEEP_RANGES: int = 10
SAMPLES_PER_BLOCK: int = 8192
