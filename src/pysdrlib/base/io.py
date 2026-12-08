"""How the sample file formats (`pysdrlib.base.formats.Formats`) are laid out, read and written. Little-endian.
Also `retry_busy`, for files another process may have open (Windows)."""
import os
import time

import numpy as np

from . import settings

_WINDOWS = os.name == "nt"

def retry_busy(call, *args, **kwargs):
    """`call(*args, **kwargs)`, trying again for up to `settings.io.BUSY_SECONDS` while Windows refuses it with PermissionError: it
    does that to replacing, removing or opening a file at the moment another process has it open, or is replacing it.
    Elsewhere a PermissionError is about permissions, and raised at once"""
    deadline, wait = time.monotonic() + settings.io.BUSY_SECONDS, 0.001
    while True:
        try:
            return call(*args, **kwargs)
        except PermissionError:
            if not _WINDOWS or time.monotonic() >= deadline:
                raise
        time.sleep(wait)
        wait = min(2 * wait, 0.05)

class RangeError(ValueError):
    """A value cannot be represented in the format"""

def o2t(buff, width, otype):
    """One's complement (stored unsigned) to two's complement"""
    buff = np.asarray(buff)
    if buff.dtype.kind == "u" and buff.dtype.itemsize * 8 == width:
        # reinterpret as signed, then add 1 to negatives (sign bit): -x in one's complement is one less than in two's
        signed = buff.view(buff.dtype.str.replace("u", "i"))
        return (signed + (buff >> (width - 1)).astype(signed.dtype)).astype(otype, copy=False)
    b = buff.astype(np.int64)  # odd widths (4-bit nibbles in uint8)
    b[b >= 2**(width-1)] -= 2**width - 1
    return b.astype(otype)

def t2o(buff, width, otype):
    """Two's complement to one's complement (stored as unsigned `otype`)"""
    buff = np.asarray(buff)
    if buff.dtype.kind == "i" and buff.dtype.itemsize * 8 == width:
        unsigned = buff.view(buff.dtype.str.replace("i", "u"))
        return (unsigned + (buff >> (width - 1)).view(unsigned.dtype)).astype(otype, copy=False)
    b = buff.astype(np.int64)
    b[b < 0] += 2**width - 1
    return b.astype(otype)

class Layout:
    """One format: `kind` "i" (signed), "u" (unsigned) or "f" (float), `bits` per value (I or Q of a complex format),
    one's complement (`ones`, signed only), and `cplx`: interleaved I, Q. 4-bit values are packed two to a byte, the
    first in the high nibble, so they are read and written an even count at a time. `big`: big-endian on disk (values
    wider than a byte)"""
    def __init__(self, kind, bits, ones=False, cplx=False, big=False):
        if big and (bits <= 8 or ones):
            raise ValueError("big-endian is for values wider than a byte, in two's complement")
        self.kind, self.bits, self.ones, self.cplx, self.big = kind, bits, ones, cplx, big
        order = ">" if big else "<"
        self.dtype = None if bits == 4 else np.dtype(f"{order}{'u' if ones else kind}{bits // 8}")   # one value, on disk
        self.out = np.complex128 if cplx and kind == "f" and bits == 64 else np.complex64      # what complex reads give

    def __repr__(self):
        return f"Layout({self.kind!r}, {self.bits}, ones={self.ones}, cplx={self.cplx}, big={self.big})"

    @property
    def bytes(self):
        """Bytes of one element (a complex sample: I and Q); at least 1, since a 4-bit byte holds two values"""
        return max(1, self.bits * (2 if self.cplx else 1) // 8)

    def integer(self):
        return self.kind != "f"

    def wide(self):
        """32-bit integers: float32 can't hold their top value (2^31 - 1 rounds to 2^31, one past it), so floats are
        range-checked, clipped and converted in float64"""
        return self.integer() and self.bits == 32

    def limits(self):
        """(lo, hi) a value (I or Q) can hold, or None if unbounded (float32/64)"""
        if self.kind == "f":
            return (-65504.0, 65504.0) if self.bits == 16 else None
        if self.kind == "u":
            return 0.0, 2.0 ** self.bits - 1
        top = 2.0 ** (self.bits - 1)
        return (1 - top, top - 1) if self.ones else (-top, top - 1)

    def full_scale(self):
        """The magnitude of a value that maps to 1.0: 2^(bits-1) signed, half the range unsigned, 1.0 float"""
        if self.kind == "f":
            return 1.0
        return 2.0 ** (self.bits - 1) if self.kind == "i" else (2 ** self.bits - 1) / 2

    def offset(self):
        """The stored value that is zero when scaling: mid-scale for unsigned integers, else 0"""
        return (2 ** self.bits - 1) / 2 if self.kind == "u" else 0.0

    def read(self, f, count):
        """`count` elements (-1: to the end): values of their numpy type, or complex samples"""
        n = count * 2 if self.cplx and count >= 0 else count   # values
        if self.bits == 4:
            if n % 2 and n > 0:
                raise ValueError("4-bit formats are read an even number of values at a time")
            packed = np.frombuffer(f.read(-1 if n < 0 else n // 2), dtype=np.uint8)
            nib = np.empty(packed.size * 2, dtype=np.uint8)
            nib[0::2], nib[1::2] = packed >> 4, packed & 0x0F
            vals = o2t(nib, 4, np.int8) if self.ones else ((nib ^ 0x08).astype(np.int8) - 8).astype(np.int8)
        else:
            vals = np.frombuffer(f.read(-1 if n < 0 else n * self.dtype.itemsize), dtype=self.dtype)
            if self.ones:
                vals = o2t(vals, self.bits, np.dtype(f"i{self.bits // 8}"))
        if not self.cplx:
            return vals.astype(vals.dtype.newbyteorder("=")) if self.big else vals   # in this machine's order
        return vals.astype(np.float64 if self.out == np.complex128 else np.float32).view(self.out)

    def write(self, f, data):
        """Any array-like (complex for a complex format). Raises RangeError rather than wrap or overflow"""
        if self.cplx:
            x = np.ascontiguousarray(np.asarray(data, dtype=np.complex128 if self.wide() else self.out))
            data = x.view(x.real.dtype).ravel()
        arr = np.asarray(data)
        if self.integer() and arr.dtype.kind == "f":
            if self.wide():
                arr = arr.astype(np.float64, copy=False)
            arr = np.rint(arr)
        self._check(arr)
        if self.bits == 4:
            if arr.size % 2:
                raise ValueError("4-bit formats are written an even number of values at a time")
            vals = arr.astype(np.int8)
            nib = t2o(vals, 4, np.uint8) if self.ones else vals.view(np.uint8) & 0x0F
            f.write(((nib[0::2] << 4) | nib[1::2]).tobytes())
        elif self.ones:   # in range, so the signed type of the width holds it: t2o's fast path
            f.write(np.ascontiguousarray(t2o(arr.astype(f"<i{self.bits // 8}"), self.bits, self.dtype)))
        else:   # (a file takes the array's memory as it is: no copy into bytes)
            f.write(np.ascontiguousarray(arr.astype(self.dtype, copy=False)))

    def _check(self, arr):
        """RangeError for a value the format can't hold (integers: NaN/infinity too), rather than let numpy wrap it"""
        limits = self.limits()
        if limits is None or not arr.size:
            return
        lo, hi = arr.min(), arr.max()
        if lo >= limits[0] and hi <= limits[1]:
            return
        if arr.dtype.kind == "f":
            if self.integer() and (np.isnan(lo) or np.isnan(hi)):
                raise RangeError("an integer format cannot store NaN")
            finite = arr[np.isfinite(arr)]   # NaN and infinity are fine in a float format
            if not self.integer() and (not finite.size or (finite.min() >= limits[0] and finite.max() <= limits[1])):
                return
        raise RangeError(f"values must be within [{limits[0]:g}, {limits[1]:g}]")
