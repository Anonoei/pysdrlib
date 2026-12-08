"""Raw device data <-> pysdrlib samples (complex64), for any ADC layout.

Devices deliver interleaved I/Q in whatever layout their hardware uses. A `SampleFormat`
describes that layout and converts it to complex64 scaled to [-1, 1]; `from_complex64` goes back.

    fmt = convert.INT12                  # 12-bit ADC values in 16-bit words
    samples = fmt.to_complex64(raw, valid_bytes)

Nothing in here is specific to a device. `valid` lengths are in bytes, as drivers report them.

The conversion itself is C++ (`csrc/pysdrlib_native/include/hardware_convert.hpp`), the same code a device's streaming thread runs.
This module describes the layouts and checks them. Its loops are built twice, for any CPU and with AVX2, and each process
runs the widest its CPU has (`samples.simd()` says which), on every platform; PYSDRLIB_SIMD=generic runs the other, which
gives the same bits.
"""
from dataclasses import dataclass
from enum import Enum

import numpy as np

from .. import _env, err, warn

try:
    from .lib import samples as _samples
except ImportError as exc:
    raise ImportError(
        "pysdrlib's compiled sample converter is not available (e.g. a source checkout that was never built, "
        "or an unsupported platform). Install a wheel for your platform, or build it with `pip install -e .` "
        "(or `python setup.py build_ext --inplace`)."
    ) from exc

SIMD_LEVELS = ("generic", "avx2")   # what PYSDRLIB_SIMD takes: the widest build of the loops to run (the CPU's, unset)
if _env.get("PYSDRLIB_SIMD") not in ("", *SIMD_LEVELS):
    warn.InvalidValue(f"PYSDRLIB_SIMD={_env.get('PYSDRLIB_SIMD')!r} is not one of {', '.join(SIMD_LEVELS)}: ignored")

@dataclass(frozen=True)
class SampleFormat:
    """Layout of one component (I or Q) of the raw stream

    kind:      "int"   signed two's compliment
               "uint"  unsigned, offset binary (mid-scale is zero, e.g. RTL-SDR 8-bit)
               "float" IEEE float
    bits:      significant bits per component (12 for a 12-bit ADC)
    storage:   bits a component occupies in memory: 8, 16, 32 or 64. For `packed` formats, equals `bits`.
    packed:    components follow each other with no padding: signed 12-bit (I and Q in 3 bytes) or signed 4-bit
               (I and Q in one byte, I in the high nibble)
    byteorder: "<" little endian (default) or ">"
    """
    kind: str
    bits: int
    storage: int
    packed: bool = False
    byteorder: str = "<"

    def __post_init__(self):
        if self.kind not in ("int", "uint", "float"):
            raise ValueError(f"kind must be int, uint or float, not {self.kind!r}")
        if self.byteorder not in ("<", ">"):
            raise ValueError("byteorder must be '<' or '>'")
        if self.packed:
            if self.kind != "int" or self.bits not in (12, 4) or self.storage != self.bits:
                raise ValueError("only signed 12-bit and 4-bit samples can be packed")
            return
        if self.storage not in (8, 16, 32, 64) or not 1 <= self.bits <= self.storage:
            raise ValueError(f"invalid bits/storage: {self.bits}/{self.storage}")
        if self.kind == "float" and (self.bits != self.storage or self.storage not in (16, 32, 64)):
            raise ValueError("float samples are 16, 32 or 64 bits")

    @property
    def dtype(self):
        """numpy dtype of one component, or None for packed formats (raw bytes)"""
        if self.packed:
            return None
        code = {"int": "i", "uint": "u", "float": "f"}[self.kind]
        return np.dtype(f"{self.byteorder}{code}{self.storage // 8}")

    @property
    def bytes_per_sample(self):
        """Bytes of one complex (I, Q) sample"""
        if self.packed:
            return 1 if self.bits == 4 else 3
        return 2 * self.storage // 8

    @property
    def full_scale(self):
        """Component magnitude that maps to 1.0"""
        if self.kind == "int":
            return float(2 ** (self.bits - 1))
        if self.kind == "uint":
            return (2 ** self.bits - 1) / 2
        return 1.0

    def to_complex64(self, raw, valid=None):
        """Raw interleaved I/Q (ndarray or bytes-like) -> complex64 in [-1, 1].
        `valid` is the number of valid *bytes* in `raw` (default: all). Returns a new array."""
        if isinstance(raw, np.ndarray) and not raw.flags.c_contiguous:
            raw = np.ascontiguousarray(raw)   # the extension reads memory as it is laid out
        return _samples.decode(raw, self.kind, self.bits, self.storage, self.packed, self.byteorder == ">", valid)

    def decode_into(self, raw, out) -> int:
        """`to_complex64` into `out` (a contiguous complex64 array of yours): as many samples as `raw` and `out` both
        hold; returns how many"""
        if out.dtype != np.complex64 or not out.flags.c_contiguous:
            raise TypeError("decode_into needs a contiguous complex64 array")
        return _samples.decode_into(raw, out, self.kind, self.bits, self.storage, self.packed, self.byteorder == ">")

    def from_complex64(self, iq):
        """complex64 in [-1, 1] -> raw data in this layout (typed array, or uint8 bytes if packed)"""
        raw = _samples.encode(np.asarray(iq), self.kind, self.bits, self.storage, self.packed, self.byteorder == ">")
        return raw if self.packed else raw.view(self.dtype)

    def outside(self, iq) -> int:
        """How many components (I or Q) of complex64 `iq` `from_complex64` saturates: outside the range before
        rounding, or NaN. Integer formats of 8 or 16 bits, not packed (ValueError for another)"""
        return _samples.outside(np.asarray(iq), self.kind, self.bits, self.storage)

    def __str__(self):
        return f"{self.kind}{self.bits}" + ("" if self.bits == self.storage else f" in {self.storage}") \
            + (" packed" if self.packed else "")

INT8 = SampleFormat("int", 8, 8)
UINT8 = SampleFormat("uint", 8, 8)
INT16 = SampleFormat("int", 16, 16)
INT12 = SampleFormat("int", 12, 16)                  # 12-bit values in 16-bit words
INT12_PACKED = SampleFormat("int", 12, 12, packed=True)  # I and Q in 3 bytes
INT4_PACKED = SampleFormat("int", 4, 4, packed=True)    # I and Q in one byte (I in the high nibble)
FLOAT16 = SampleFormat("float", 16, 16)                 # IEEE half
FLOAT32 = SampleFormat("float", 32, 32)

_NAMES = {"ci4": INT4_PACKED, "ci8": INT8, "cu8": UINT8, "cui8": UINT8, "ci16": INT16, "cf16": FLOAT16, "cf32": FLOAT32,
          "cu16": SampleFormat("uint", 16, 16), "cui16": SampleFormat("uint", 16, 16),
          "ci32": SampleFormat("int", 32, 32), "cf64": SampleFormat("float", 64, 64)}

# The names `sample_format` takes, each once (aliases aside: "cui8" = "cu8", "ci16t" = "ci16", "_le" = no suffix): what a
# stream's format can be (e.g. tcpiq's). Multi-byte ones also big-endian. Files take more (`pysdrlib.Formats`: 4-bit,
# float16...), which the stream converters don't decode
NAMES = tuple(sorted(n for n in _NAMES if n not in ("cui8", "cui16"))) + tuple(
    sorted(f"{n}_be" for n, f in _NAMES.items() if f.storage > 8 and n not in ("cui16",)))

def sample_format(fmt) -> SampleFormat:
    """A `SampleFormat` from itself or a SigMF-style name: "cf32" (GNU Radio complex64), "ci16", "ci8", "cu8"/"cui8"
    (RTL-SDR), "cu16", "ci32", "cf64", "cf16" (IEEE half), "ci4" (I and Q nibbles in a byte), or the `Formats` member of
    one of those (`Formats.ci16t`), so the names File and FileSink take work here too. Two's complement may be spelled out ("ci16t"), and "_le"/"_be" picks the byte
    order (default little-endian)."""
    if isinstance(fmt, SampleFormat):
        return fmt
    name = (fmt.name if isinstance(fmt, Enum) else str(fmt)).lower()   # a Formats member, as File and FileSink take
    order = "<"
    if name.endswith(("_le", "_be")):
        name, order = name[:-3], "<" if name.endswith("_le") else ">"
    if name.startswith("ci") and name.endswith("t"):
        name = name[:-1]
    if name not in _NAMES:
        raise err.UnknownFormat(f"unknown sample format {fmt!r}: one of {', '.join(sorted(_NAMES))} or a SampleFormat")
    f = _NAMES[name]
    return f if order == "<" else SampleFormat(f.kind, f.bits, f.storage, f.packed, order)
