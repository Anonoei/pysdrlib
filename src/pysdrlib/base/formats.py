"""Sample file formats: what `Formats` names mean and how they are laid out in memory (and in C)

`pysdrlib.File` and `pysdrlib.FileSink` read and write these. Pick one by name:

    File("capture.cfile", "cf32")        # a GNU Radio .cfile: float32 I, float32 Q, repeating
    FileSink("out.bin", "ci8")           # int8 I, int8 Q, repeating

## Reading the names

    <c><kind><bits><variant>

| Part | Meaning |
| --- | --- |
| `c` | **c**omplex: samples are interleaved `I, Q, I, Q, ...` |
| `u` | **u**nsigned integer (offset binary for a complex one: mid-scale is zero) |
| `i` | signed integer |
| `f` | floating point |
| bits | Size of **one value**: for a complex format, of I (or Q) alone, as in SigMF |
| `o` | A signed integer in **o**ne's complement (without it, two's complement) |

So `cf32` is two float32 (numpy `complex64`, a GNU Radio `.cfile`), `ci8` two int8 and `cu8` two uint8 (an RTL-SDR
`.cu8`): the names SigMF and the file extensions in common use (`.cs16` aside) give them. Before pysdrlib 0.5 the bits
counted the whole complex sample (what was `cf64` is now `cf32`); up to 0.8 two's complement was spelled out (`ci16t`)
and unsigned was `ui` (`cui8`), names a file's extension is still read by.

## The formats

"C type" is what one value (real formats) or one I/Q pair (complex) looks like in memory. Everything is
little-endian, except the `_be` formats: each format wider than a byte (not one's complement) also comes big-endian
(network order), as `<name>_be`: `ci16_be`, `cf32_be`, `u16_be`... Read, they come back in this machine's order.

| Name | Bytes | Per value | C type | Range (per value) |
| --- | --- | --- | --- | --- |
| `u8` `u16` `u32` | 1, 2, 4 | unsigned int | `uint8_t` `uint16_t` `uint32_t` | 0 to 2^bits - 1 |
| `i8` `i16` `i32` | 1, 2, 4 | two's complement | `int8_t` `int16_t` `int32_t` | -2^(bits-1) to 2^(bits-1) - 1 |
| `i4` | 1 per 2 values | 4-bit two's complement | none: two values packed in a byte | -8 to 7 |
| `i8o` `i16o` | 1, 2 | one's complement | none: stored as `uint8_t` / `uint16_t` | -127 to 127, -32767 to 32767 |
| `i4o` | 1 per 2 values | 4-bit one's complement | none: two values packed in a byte | -7 to 7 |
| `f16` | 2 | IEEE half | `_Float16` (C23; GCC/Clang) | +-65504 |
| `f32` | 4 | IEEE single | `float` | unbounded |
| `f64` | 8 | IEEE double | `double` | unbounded |
| `ci4` | 1 | I, Q: 4-bit two's complement | one byte: I in the high nibble, Q in the low | -8 to 7 |
| `ci8` | 2 | I, Q: `int8_t` | `struct { int8_t i, q; }` | -128 to 127 |
| `ci16` | 4 | I, Q: `int16_t` | `struct { int16_t i, q; }` | -32768 to 32767 |
| `ci32` | 8 | I, Q: `int32_t` | `struct { int32_t i, q; }` | -2^31 to 2^31 - 1 (read as float32) |
| `cu8` | 2 | I, Q: `uint8_t` | `struct { uint8_t i, q; }` | 0 to 255 |
| `cu16` | 4 | I, Q: `uint16_t` | `struct { uint16_t i, q; }` | 0 to 65535 |
| `cu32` | 8 | I, Q: `uint32_t` | `struct { uint32_t i, q; }` | 0 to 2^32 - 1 (read as float32) |
| `cf16` | 4 | I, Q: `_Float16` | `struct { _Float16 i, q; }` | +-65504 |
| `cf32` | 8 | I, Q: `float` | `float _Complex` (C++ `std::complex<float>`) | unbounded |
| `cf64` | 16 | I, Q: `double` | `double _Complex` (C++ `std::complex<double>`) | unbounded |

`Formats.<name>.bytes` is the size in bytes of one element (one complex sample for the complex formats) and `.bits` the
size of one value in bits. The 4-bit formats have no byte-sized value, so they report 1 byte: for `i4`/`i4o` that byte
holds two values, and `ci4` is one I/Q pair per byte (I in the high nibble). Read and write 4-bit values an even count
at a time.

### Two's complement and one's complement
Two's complement is what C integers use: `-x` is `~x + 1`, there is one zero, and the range has one more negative than
positive value (`int8_t`: -128 to 127). One's complement is `-x == ~x`: the range is symmetric (-127 to 127), and
all-ones (`0xFF`) is a "negative zero" that reads as 0. It is read into the matching signed numpy type (`int8`, `int16`)
and written back the same way. You'll only need `i4o`/`i8o`/`i16o` for hardware or files that use them.

## What reading and writing do
- **`File` and `FileSink` scale**, to the `[-1, 1]` that devices return. With `scale=False`, and from
  `Formats.<name>.read`, nothing is: a `ci8` file of full-scale samples reads back as values from -128 to 127.
  `Formats.<name>.scale(samples)` scales those
  (an unsigned format is centred first: `cu8` mid-scale 127.5 is 0); `Formats.<name>.full_scale` is the value that
  maps to 1.0.
- **Real formats** read as their natural numpy type (`i16` -> `int16`, `f32` -> `float32`).
  **Complex formats** read as `complex64`, except `cf64`, which reads as `complex128`.
- **Writing** accepts any array-like. Floats written to an integer format are rounded to the nearest integer. A value
  the format can't hold (out of range, or NaN/infinity in an integer format) raises `ValueError`; nothing wraps.
  `FileSink(..., clip=True)` saturates instead. Complex input is split into I and Q.
- **A sample is never split across reads.** For complex formats `count` is in samples, not values.

## The same formats elsewhere

How each `Formats` member is written in SigMF, C, GNU Radio and numpy. For complex integer and half-float formats numpy
has no complex type to match, so the on-disk layout is `<dtype>` pairs (`np.fromfile(path, "<int8").reshape(-1, 2)`);
`File` returns them as `complex64`. A dash means there is no standard type to name.

| pysdrlib | SigMF | C | GNU Radio | numpy |
| --- | --- | --- | --- | --- |
| `u8` | `ru8` | `uint8_t` | unsigned byte (`uchar`) | `uint8` |
| `u16` | `ru16_le` | `uint16_t` | - | `uint16` |
| `u32` | `ru32_le` | `uint32_t` | - | `uint32` |
| `i8` | `ri8` | `int8_t` | byte (`int8`) | `int8` |
| `i16` | `ri16_le` | `int16_t` | short (`int16`) | `int16` |
| `i32` | `ri32_le` | `int32_t` | int (`int32`) | `int32` |
| `i4` `i4o` `i8o` `i16o` | - | packed or one's complement in `uint8_t` / `uint16_t` | - | `int8` / `int16` after conversion |
| `f16` | - | `_Float16` | - | `float16` |
| `f32` | `rf32_le` | `float` | float (`float32`) | `float32` |
| `f64` | `rf64_le` | `double` | - | `float64` |
| `ci4` | - | one `uint8_t`: I and Q nibbles | - | unpack into `complex64` |
| `ci8` | `ci8` | `struct { int8_t i, q; }` | complex byte (`sc8`) | `int8` pairs |
| `ci16` | `ci16_le` | `struct { int16_t i, q; }` | complex short (`sc16`) | `int16` pairs |
| `ci32` | `ci32_le` | `struct { int32_t i, q; }` | - | `int32` pairs |
| `cu8` | `cu8` | `struct { uint8_t i, q; }` | - | `uint8` pairs |
| `cu16` | `cu16_le` | `struct { uint16_t i, q; }` | - | `uint16` pairs |
| `cu32` | `cu32_le` | `struct { uint32_t i, q; }` | - | `uint32` pairs |
| `cf16` | - | `struct { _Float16 i, q; }` | - | `float16` pairs |
| `cf32` | `cf32_le` | `float _Complex` (C++ `std::complex<float>`) | complex float (`gr_complex`, a `.cfile`) | `complex64` |
| `cf64` | `cf64_le` | `double _Complex` (C++ `std::complex<double>`) | - | `complex128` |

## Not the same as `pysdrlib.base.convert`
`Formats` describes *files*, with no scaling. `pysdrlib.base.convert.SampleFormat` describes the *raw stream a device
delivers* (for instance a 12-bit ADC in 16-bit words) and converts it to `complex64` scaled to `[-1, 1]`. The
`pysdrlib.remote` wire formats are `SampleFormat`s.
"""
from enum import Enum
from pathlib import Path

import numpy as np

from . import io as IO


class Formats(Enum):
    """The sample formats `File` and `FileSink` understand, by name (`Formats["cf32"]`, `Formats.ls()`).

    Each member can `read` and `write` a file object directly too. See the module documentation
    (`pysdrlib.base.formats`) for what every name means and how it is laid out in memory.
    """
    # Integer
    u8 = IO.Layout("u", 8)
    u16 = IO.Layout("u", 16)
    u32 = IO.Layout("u", 32)

    i4 = IO.Layout("i", 4)
    i8 = IO.Layout("i", 8)
    i16 = IO.Layout("i", 16)
    i32 = IO.Layout("i", 32)

    i4o = IO.Layout("i", 4, ones=True)
    i8o = IO.Layout("i", 8, ones=True)
    i16o = IO.Layout("i", 16, ones=True)

    # Float
    f16 = IO.Layout("f", 16)
    f32 = IO.Layout("f", 32)
    f64 = IO.Layout("f", 64)

    # Complex
    ci4 = IO.Layout("i", 4, cplx=True)
    ci8 = IO.Layout("i", 8, cplx=True)
    ci16 = IO.Layout("i", 16, cplx=True)
    ci32 = IO.Layout("i", 32, cplx=True)
    cu8 = IO.Layout("u", 8, cplx=True)
    cu16 = IO.Layout("u", 16, cplx=True)
    cu32 = IO.Layout("u", 32, cplx=True)

    cf16 = IO.Layout("f", 16, cplx=True)
    cf32 = IO.Layout("f", 32, cplx=True)
    cf64 = IO.Layout("f", 64, cplx=True)

    # Big-endian (network order), for values wider than a byte
    u16_be = IO.Layout("u", 16, big=True)
    u32_be = IO.Layout("u", 32, big=True)
    i16_be = IO.Layout("i", 16, big=True)
    i32_be = IO.Layout("i", 32, big=True)
    f16_be = IO.Layout("f", 16, big=True)
    f32_be = IO.Layout("f", 32, big=True)
    f64_be = IO.Layout("f", 64, big=True)
    ci16_be = IO.Layout("i", 16, cplx=True, big=True)
    ci32_be = IO.Layout("i", 32, cplx=True, big=True)
    cu16_be = IO.Layout("u", 16, cplx=True, big=True)
    cu32_be = IO.Layout("u", 32, cplx=True, big=True)
    cf16_be = IO.Layout("f", 16, cplx=True, big=True)
    cf32_be = IO.Layout("f", 32, cplx=True, big=True)
    cf64_be = IO.Layout("f", 64, cplx=True, big=True)

    def __reduce_ex__(self, protocol):
        # By name: the default pickles the Layout value, which a new instance never equals
        return (getattr, (type(self), self.name))

    def read(self, io, count):
        """`count` elements (-1: to the end) from a file object"""
        return self.value.read(io, count)

    def write(self, io, data):
        """Write samples (any array-like) in this format"""
        try:
            self.value.write(io, data)
        except IO.RangeError as e:
            raise IO.RangeError(f"{self.name}: {e}") from e

    def limits(self):
        """(lo, hi) of the values `write` accepts per component (I or Q), or None if unbounded"""
        return self.value.limits()

    @property
    def integer(self):
        """True if components are stored as integers"""
        return self.value.integer()

    @property
    def full_scale(self):
        """The magnitude of a component (I or Q) that `scale` maps to 1.0: 2^(bits-1) for signed integers, half the range
        for unsigned ones, 1.0 for floats"""
        return self.value.full_scale()

    def scale(self, samples):
        """Samples as `read` gives them, scaled the way a device's are: float32 (complex64 for complex formats) with
        full scale at +-1. An unsigned integer format is centred first (mid-scale is zero). A float format keeps its
        values; `cf64` and `f64` stay double precision"""
        x = np.asarray(samples)
        if x.dtype.kind != "c" and x.dtype != np.float64:
            x = x.astype(np.float32)
        offset = self.value.offset()
        if offset:
            x = x - (x.dtype.type(offset * (1 + 1j)) if x.dtype.kind == "c" else x.dtype.type(offset))
        return x / x.real.dtype.type(self.full_scale)

    def unscale(self, samples):
        """The inverse of `scale`: samples with full scale at +-1 (a device's) as this format stores them, ready for
        `write` (integer formats are rounded there; +1.0 is one step past the largest signed value, see FileSink's clip)"""
        x = np.asarray(samples)
        if self.value.kind == "f":
            return x
        x = x * x.real.dtype.type(self.full_scale) if x.dtype.kind in "fc" else x.astype(np.float32) * np.float32(self.full_scale)
        offset = self.value.offset()
        if offset:
            x = x + (x.dtype.type(offset * (1 + 1j)) if x.dtype.kind == "c" else x.dtype.type(offset))
        return x

    @property
    def native(self):
        """The C++ `SampleFormat` (`pysdrlib.base.convert`) that writes this format from complex64 at full scale +-1
        giving the bytes `unscale` and `write` would: complex two's complement or offset binary integers of 8 or 16
        bits. None for another (they take numpy). Its `to_complex64` gives what `read` and `scale` do for the signed
        ones, whose full scale is a power of two"""
        layout = self.value
        if not layout.cplx or layout.kind not in ("i", "u") or layout.bits not in (8, 16) or layout.ones or layout.big:
            return None
        from .convert import sample_format
        return sample_format(self)

    @property
    def dtype(self):
        """numpy dtype of one value (I or Q) as stored, byte order included, as for `numpy.memmap`: a complex format
        has two per sample. None for the 4-bit formats, two values to a byte (one's complement reads as unsigned)"""
        return self.value.dtype

    @property
    def bits(self):
        """Size of one value (I or Q of a complex format) in bits"""
        return self.value.bits

    @property
    def bytes(self):
        """Size of one element in bytes (a complex sample: I and Q). At least 1: 4-bit values come two to a byte"""
        return self.value.bytes

    @property
    def is_complex(self):
        return self.value.cplx

    @classmethod
    def ls(cls):
        """Names of every format (each once)"""
        return [fmt.name for fmt in cls]

    @property
    def sigmf(self):
        """The SigMF `core:datatype` of this format ("cf32_le", "ci8", "cu8"...), or None where SigMF has none (4-bit,
        one's complement, float16)"""
        return _TO_SIGMF.get(self.name)

    @classmethod
    def from_extension(cls, path):
        """The format a file's extension conventionally means (".cfile", ".cf32" and ".fc32" -> cf32, ".cs16" -> ci16,
        ".cu8" -> cu8, ...; see `EXTENSIONS`), or None. A format's own name works too (".ci8", ".ci16")"""
        ext = Path(path).suffix[1:].lower()
        name = EXTENSIONS.get(ext) or (ext if ext in cls.__members__ else None)
        return cls[name] if name else None

    @classmethod
    def get(cls, name):
        """The format called `name`: one of `ls()` or another name for one (`Formats.get("cf32")`, the same as `Formats["cf32"]`), or
        a SigMF datatype ("cf32_le", "ci16_le", "cu8"). A member is returned as it is. Raises KeyError for an unknown
        name"""
        if isinstance(name, cls):
            return name
        if name in cls.__members__:
            return cls[name]
        if name in _FROM_SIGMF:
            return cls[_FROM_SIGMF[name]]
        raise KeyError(f"unknown format {name!r}: one of {', '.join(cls.ls())}, or a SigMF datatype "
                         f"({', '.join(sorted(_FROM_SIGMF))})")

# File extensions in common use (GNU Radio, SDR#, gqrx, rtl_sdr, inspectrum...) -> format
EXTENSIONS = {
    "cfile": "cf32", "cf32": "cf32", "fc32": "cf32", "cf64": "cf64", "fc64": "cf64",
    "cs32": "ci32", "ci32": "ci32", "sc32": "ci32",
    "cs16": "ci16", "ci16": "ci16", "sc16": "ci16",
    "cs8": "ci8", "ci8": "ci8", "sc8": "ci8",
    "cu8": "cu8", "cu16": "cu16", "cu32": "cu32",
    # the names up to 0.8, which files were named by
    "ci4t": "ci4", "ci8t": "ci8", "ci16t": "ci16", "ci32t": "ci32", "cui8": "cu8", "cui16": "cu16", "cui32": "cu32",
}

# SigMF `core:datatype` of each format SigMF can describe (8-bit types have no byte order)
_TO_SIGMF = {
    "cf32": "cf32_le", "cf64": "cf64_le", "ci8": "ci8", "ci16": "ci16_le", "ci32": "ci32_le",
    "cu8": "cu8", "cu16": "cu16_le", "cu32": "cu32_le",
    "f32": "rf32_le", "f64": "rf64_le", "i8": "ri8", "i16": "ri16_le", "i32": "ri32_le",
    "u8": "ru8", "u16": "ru16_le", "u32": "ru32_le",
}
_TO_SIGMF |= {f"{name}_be": _TO_SIGMF[name].replace("_le", "_be")
              for name in ("cf32", "cf64", "ci16", "ci32", "cu16", "cu32", "f32", "f64", "i16", "i32", "u16", "u32")}
_FROM_SIGMF = {v: k for k, v in _TO_SIGMF.items()}
