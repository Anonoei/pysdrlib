"""
Sample conversion and ring buffer (pybind11)
"""
from __future__ import annotations
import collections.abc
import numpy
import numpy.typing
import typing
__all__: list[str] = ['Ddc', 'MAX_RX_SLOTS', 'MAX_TX_SLOTS', 'NullDevice', 'Ring', 'ShmRing', 'air_levels', 'air_mix', 'air_range', 'air_rotate', 'air_simd', 'clip_unit', 'cpu', 'decode', 'decode_into', 'encode', 'fft_fits', 'fft_level', 'fft_rows', 'frames_complex', 'frames_power', 'irfft_rows', 'noise_add', 'outside', 'phase_walk', 'receiver_flaws', 'rfft_rows', 'shm_segment_size', 'simd', 'tone_add']
class NullDevice:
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
    def set_format(self, arg0: str, arg1: typing.SupportsInt | typing.SupportsIndex, arg2: typing.SupportsInt | typing.SupportsIndex, arg3: bool) -> None:
        """
        The layout of the raw samples `dispatch_rx` is given (default int8), before the first set_rx_buffer
        """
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
    def is_open(self) -> bool:
        ...
    @property
    def rx_slots(self) -> int:
        ...
class Ring:
    """
    Thread-safe ring of complex64 samples that drops the oldest when full.
    """
    def __init__(self) -> None:
        ...
    def clear_dropped(self) -> int:
        """
        Return the dropped count and reset it to 0.
        """
    def read(self, count: typing.Any = None) -> numpy.typing.NDArray[numpy.complex64]:
        """
        Remove and return up to `count` of the oldest pending samples (all if None).
        """
    def read_indexed(self, count: typing.SupportsInt | typing.SupportsIndex) -> tuple[numpy.typing.NDArray[numpy.complex64], int]:
        """
        (samples, index of the first): up to `count` of the oldest pending samples.
        """
    def reset(self, arg0: typing.SupportsInt | typing.SupportsIndex) -> None:
        """
        Set the capacity; discards pending samples and clears `dropped`.
        """
    def skip(self, count: typing.SupportsInt | typing.SupportsIndex) -> None:
        """
        Record `count` samples lost before the ring: they take indices (a reader sees the jump) but no room.
        """
    def update(self, arg0: typing.Annotated[numpy.typing.ArrayLike, numpy.complex64]) -> None:
        """
        Append samples, dropping the oldest pending ones if capacity is exceeded.
        """
    def wait(self, count: typing.SupportsInt | typing.SupportsIndex, timeout: typing.SupportsFloat | typing.SupportsIndex) -> int:
        """
        Wait until `count` samples are pending (at most the capacity) or `timeout` seconds pass (negative: no limit); returns how many are pending.
        """
    @property
    def age(self) -> typing.Any:
        """
        Seconds since the last write (None: nothing written since reset_stats).
        """
    @property
    def available(self) -> int:
        ...
    @property
    def capacity(self) -> int:
        ...
    @property
    def dropped(self) -> int:
        ...
    @property
    def total(self) -> int:
        """
        Samples written since reset(): the index the next one gets.
        """
class Ddc:
    """
    pysdrlib's digital down-converter (csrc/pysdrlib_native/include/dsp/ddc.hpp): any rate out, exact.
    """
    def __init__(self, in_rate: typing.SupportsFloat | typing.SupportsIndex, out_rate: typing.SupportsFloat | typing.SupportsIndex, real: bool = False, pass_: typing.SupportsFloat | typing.SupportsIndex = 0.4, atten_db: typing.SupportsFloat | typing.SupportsIndex = 100.0) -> None:
        ...
    def process(self, samples: numpy.ndarray) -> numpy.typing.NDArray[numpy.complex64]:
        ...
    def reset(self) -> None:
        ...
    def skip(self, count: typing.SupportsInt | typing.SupportsIndex) -> int:
        ...
    @property
    def delay(self) -> float:
        ...
    @property
    def fft_sizes(self) -> list:
        ...
    @property
    def in_rate(self) -> float:
        ...
    @property
    def out_rate(self) -> float:
        ...
    @property
    def pending(self) -> float:
        ...
    @property
    def real(self) -> bool:
        ...
    @property
    def shift(self) -> float:
        ...
    @shift.setter
    def shift(self, arg1: typing.SupportsFloat | typing.SupportsIndex) -> None:
        ...
class ShmRing:
    """
    Complex64 samples in memory that several processes map: one writer, any number of readers with a cursor each (see hardware_shm.hpp).
    """
    def __init__(self, buffer: collections.abc.Buffer, capacity: typing.Any = None, stream_id: typing.SupportsInt | typing.SupportsIndex = 0) -> None:
        """
        With `capacity`, the writer: lays the ring out in `buffer` (zeroed, ShmRing.segment_size(capacity) bytes). Without, a reader of one a writer laid out.
        """
    def close(self) -> None:
        """
        Writer: no more samples are coming.
        """
    def publish(self, samples: typing.Annotated[numpy.typing.ArrayLike, numpy.complex64], first: typing.SupportsInt | typing.SupportsIndex) -> None:
        """
        Writer: append samples whose first has stream index `first` (at or after head; later records a gap).
        """
    def read(self, out: numpy.typing.NDArray[numpy.complex64], pos: typing.SupportsInt | typing.SupportsIndex) -> tuple[int, int]:
        """
        Reader: fill `out` with up to len(out) samples from stream index `pos`; returns (count, index of the first). The index is past `pos` when the reader was lapped or was in a gap; with count 0 it is where to continue.
        """
    def release(self) -> None:
        """
        Let go of the buffer (before the segment is closed).
        """
    @property
    def capacity(self) -> int:
        ...
    @property
    def closed(self) -> bool:
        ...
    @property
    def head(self) -> int:
        """
        The stream index after the newest published sample.
        """
    @property
    def stream_id(self) -> int:
        ...
@typing.overload
def _fft(x: numpy.typing.NDArray[numpy.complex64], inverse: bool = False, scale: typing.SupportsFloat | typing.SupportsIndex = 1.0) -> numpy.typing.NDArray[numpy.complex64]:
    ...
@typing.overload
def _fft(x: numpy.typing.NDArray[numpy.complex128], inverse: bool = False, scale: typing.SupportsFloat | typing.SupportsIndex = 1.0) -> numpy.typing.NDArray[numpy.complex128]:
    ...
@typing.overload
def _rfft(x: numpy.typing.NDArray[numpy.float32], scale: typing.SupportsFloat | typing.SupportsIndex = 1.0) -> numpy.typing.NDArray[numpy.complex64]:
    ...
@typing.overload
def _rfft(x: numpy.typing.NDArray[numpy.float64], scale: typing.SupportsFloat | typing.SupportsIndex = 1.0) -> numpy.typing.NDArray[numpy.complex128]:
    ...
def air_levels() -> list[str]:
    """
    The builds of the air's mixing loops this CPU can run, narrowest first
    """
def air_mix(out: numpy.typing.NDArray[numpy.complex64], buf: typing.Annotated[numpy.typing.ArrayLike, numpy.complex64], k0: typing.SupportsInt | typing.SupportsIndex, params: typing.Annotated[numpy.typing.ArrayLike, numpy.float64], nearest: bool = False, level: typing.Any = None) -> None:
    """
    out += what a receiver hears of a transmitter's stream `buf` (its first sample is stream index k0); `level`: a build to run ("generic", "avx2", "avx512"; default: the widest this CPU has, PYSDRLIB_SIMD caps it)
    """
def air_range(params: typing.Annotated[numpy.typing.ArrayLike, numpy.float64], n: typing.SupportsInt | typing.SupportsIndex) -> tuple[float, float, bool]:
    """
    (least, greatest stream index, whether any is delayed) of n samples of what a receiver hears of a transmitter
    """
def air_rotate(out: numpy.typing.NDArray[numpy.complex64], cyc0: typing.SupportsFloat | typing.SupportsIndex, freq: typing.SupportsFloat | typing.SupportsIndex, rate: typing.SupportsFloat | typing.SupportsIndex, fs: typing.SupportsFloat | typing.SupportsIndex, level: typing.Any = None) -> None:
    """
    out *= exp(2 pi i (cyc0 + freq s + rate s^2 / 2)), s = k / fs, in place
    """
def air_simd() -> str:
    """
    The build of the air's mixing loops this process runs: "avx512", "avx2" or "generic"
    """
def clip_unit(out: numpy.typing.NDArray[numpy.complex64], level: typing.Any = None) -> None:
    """
    I and Q limited to +-1 in place (an ADC's range)
    """
def cpu() -> dict:
    """
    What the CPU has that the conversion can use: {"avx2": bool}
    """
def decode(raw: collections.abc.Buffer, kind: str, bits: typing.SupportsInt | typing.SupportsIndex, storage: typing.SupportsInt | typing.SupportsIndex, packed: bool = False, big_endian: bool = False, valid: typing.Any = None, simd: typing.Any = None) -> numpy.typing.NDArray[numpy.complex64]:
    ...
def decode_into(raw: collections.abc.Buffer, out: numpy.typing.NDArray[numpy.complex64], kind: str, bits: typing.SupportsInt | typing.SupportsIndex, storage: typing.SupportsInt | typing.SupportsIndex, packed: bool = False, big_endian: bool = False, simd: typing.Any = None) -> int:
    ...
def encode(iq: typing.Annotated[numpy.typing.ArrayLike, numpy.complex64], kind: str, bits: typing.SupportsInt | typing.SupportsIndex, storage: typing.SupportsInt | typing.SupportsIndex, packed: bool = False, big_endian: bool = False, simd: typing.Any = None) -> numpy.typing.NDArray[numpy.uint8]:
    ...
def fft_fits(n: typing.SupportsInt | typing.SupportsIndex) -> bool:
    ...
@typing.overload
def fft_level(simd: typing.Any = None) -> str:
    """The vector level a call with this `simd=` runs the transforms at (for tests)"""
def fft_rows(x: numpy.typing.NDArray[numpy.complex64], out: numpy.typing.NDArray[numpy.complex64], inverse: bool, scale: typing.SupportsFloat | typing.SupportsIndex, threads: typing.SupportsInt | typing.SupportsIndex, simd: typing.Any = None) -> None:
    ...
@typing.overload
def fft_rows(x: numpy.typing.NDArray[numpy.complex128], out: numpy.typing.NDArray[numpy.complex128], inverse: bool, scale: typing.SupportsFloat | typing.SupportsIndex, threads: typing.SupportsInt | typing.SupportsIndex, simd: typing.Any = None) -> None:
    ...
@typing.overload
def frames_complex(x: numpy.typing.NDArray[numpy.complex64], n: typing.SupportsInt | typing.SupportsIndex, hop: typing.SupportsInt | typing.SupportsIndex, frames: typing.SupportsInt | typing.SupportsIndex, window: typing.Any, shift: bool, scale: typing.SupportsFloat | typing.SupportsIndex, out: numpy.typing.NDArray[numpy.complex64], threads: typing.SupportsInt | typing.SupportsIndex, simd: typing.Any = None) -> None:
    ...
@typing.overload
def frames_complex(x: numpy.typing.NDArray[numpy.complex128], n: typing.SupportsInt | typing.SupportsIndex, hop: typing.SupportsInt | typing.SupportsIndex, frames: typing.SupportsInt | typing.SupportsIndex, window: typing.Any, shift: bool, scale: typing.SupportsFloat | typing.SupportsIndex, out: numpy.typing.NDArray[numpy.complex128], threads: typing.SupportsInt | typing.SupportsIndex, simd: typing.Any = None) -> None:
    ...
@typing.overload
def frames_power(x: numpy.typing.NDArray[numpy.complex64], n: typing.SupportsInt | typing.SupportsIndex, hop: typing.SupportsInt | typing.SupportsIndex, frames: typing.SupportsInt | typing.SupportsIndex, window: typing.Any, shift: bool, total: bool, scale: typing.SupportsFloat | typing.SupportsIndex, out: numpy.typing.NDArray[numpy.float32], threads: typing.SupportsInt | typing.SupportsIndex, simd: typing.Any = None) -> None:
    ...
@typing.overload
def frames_power(x: numpy.typing.NDArray[numpy.complex128], n: typing.SupportsInt | typing.SupportsIndex, hop: typing.SupportsInt | typing.SupportsIndex, frames: typing.SupportsInt | typing.SupportsIndex, window: typing.Any, shift: bool, total: bool, scale: typing.SupportsFloat | typing.SupportsIndex, out: numpy.typing.NDArray[numpy.float64], threads: typing.SupportsInt | typing.SupportsIndex, simd: typing.Any = None) -> None:
    ...
@typing.overload
def irfft_rows(x: numpy.typing.NDArray[numpy.complex64], out: numpy.typing.NDArray[numpy.float32], scale: typing.SupportsFloat | typing.SupportsIndex, threads: typing.SupportsInt | typing.SupportsIndex, simd: typing.Any = None) -> None:
    ...
@typing.overload
def irfft_rows(x: numpy.typing.NDArray[numpy.complex128], out: numpy.typing.NDArray[numpy.float64], scale: typing.SupportsFloat | typing.SupportsIndex, threads: typing.SupportsInt | typing.SupportsIndex, simd: typing.Any = None) -> None:
    ...
def noise_add(out: numpy.typing.NDArray[numpy.complex64], key: typing.Annotated[collections.abc.Sequence[typing.SupportsInt | typing.SupportsIndex], "FixedSize(4)"], counter: typing.SupportsInt | typing.SupportsIndex, sigma: typing.SupportsFloat | typing.SupportsIndex, level: typing.Any = None) -> None:
    """
    out[k] += sigma (a + ib), a and b standard normal and a function of (key, counter + k) alone: any block size, build or thread gives the same noise. key: four 32-bit words
    """
def outside(iq: typing.Annotated[numpy.typing.ArrayLike, numpy.complex64], kind: str, bits: typing.SupportsInt | typing.SupportsIndex, storage: typing.SupportsInt | typing.SupportsIndex, simd: typing.Any = None) -> int:
    """
    How many components (I or Q) of `iq` `encode` would saturate to this format's range: outside it before rounding, or NaN. Integer formats of 8 or 16 bits, not packed (ValueError for another).
    """
def phase_walk(out: numpy.typing.NDArray[numpy.complex64], theta0: typing.SupportsFloat | typing.SupportsIndex, step: typing.SupportsFloat | typing.SupportsIndex, key: typing.Annotated[collections.abc.Sequence[typing.SupportsInt | typing.SupportsIndex], "FixedSize(4)"], counter: typing.SupportsInt | typing.SupportsIndex, level: typing.Any = None) -> float:
    """
    out *= exp(i theta), theta a running sum of step * standard normals from theta0 (noise as noise_add's); returns the phase at the end, in [0, 2 pi)
    """
def receiver_flaws(out: numpy.typing.NDArray[numpy.complex64], x: typing.Annotated[numpy.typing.ArrayLike, numpy.complex64], scale: complex | typing.SupportsComplex | typing.SupportsFloat | typing.SupportsIndex, leak: typing.Any = None, a2: typing.SupportsFloat | typing.SupportsIndex = 0.0, oip3: typing.SupportsFloat | typing.SupportsIndex = 0.0, dc: typing.Any = None, level: typing.Any = None) -> None:
    """
    out = x scale, + leak (real), compressed (a2 = a^2 of the 1 dB point, 0: not), minus its third order (oip3 as a power ratio, 0: not), + dc: a receiver's flaws in one pass
    """
@typing.overload
def rfft_rows(x: numpy.typing.NDArray[numpy.float32], out: numpy.typing.NDArray[numpy.complex64], scale: typing.SupportsFloat | typing.SupportsIndex, threads: typing.SupportsInt | typing.SupportsIndex, simd: typing.Any = None) -> None:
    ...
@typing.overload
def rfft_rows(x: numpy.typing.NDArray[numpy.float64], out: numpy.typing.NDArray[numpy.complex128], scale: typing.SupportsFloat | typing.SupportsIndex, threads: typing.SupportsInt | typing.SupportsIndex, simd: typing.Any = None) -> None:
    ...
def shm_segment_size(capacity: typing.SupportsInt | typing.SupportsIndex) -> int:
    """
    Bytes of memory a ShmRing of `capacity` samples needs.
    """
def simd() -> str:
    """
    The build of the conversion's loops this process runs: "avx2" or "generic" (PYSDRLIB_SIMD caps it)
    """
def tone_add(out: numpy.typing.NDArray[numpy.complex64], first: typing.SupportsFloat | typing.SupportsIndex, cycles: typing.SupportsFloat | typing.SupportsIndex, amp: typing.SupportsFloat | typing.SupportsIndex = 1.0, level: typing.Any = None) -> None:
    """
    out[k] += amp exp(2 pi i cycles (first + k)), the phase wrapped to a cycle in float64
    """
MAX_RX_SLOTS: int = 8
MAX_TX_SLOTS: int = 4
