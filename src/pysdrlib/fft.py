"""pysdrlib's FFT, the one its DDC runs on (AVX2 where the CPU has it), for a program's own spectra.

    from pysdrlib import fft

    spectra = fft.fft(frames)                    # frames: (n_frames, 1024) complex64 -> complex64, every row at once
    power = fft.framed_psd(block, 4096, hop=2048, window=np.hanning(4096).astype(np.float32))
    # |FFT|^2 of every 4096-sample frame of one block of samples, 0 Hz in the middle: (frames, 4096) float32

`fft`, `ifft`, `rfft` and `irfft` are numpy's, with numpy's arguments `(a, n=None, axis=-1, norm=None, out=None)`: arrays of
any shape, every row along `axis` in one call. `complex64` (or `float32`) stays single precision; `complex128` (`float64`)
is double. `norm` is `None` or "backward" (the inverse scales by 1/n), "ortho" or "forward". `out=` takes the result in an
array you made: C contiguous, of the result's exact type and shape, else ValueError (it may be the input itself for `fft`
and `ifft`, along the last axis).

- **Plans are kept**: the first call of a length makes its tables, every later call of it uses them.
- **The GIL is released**, and a big batch is spread over `threads` threads (`None`: as many as are worth it, up to
  `settings.fft.THREADS`, counting about `settings.fft.THREAD_POINTS` points a thread; the result is the same bits for any
  count, except `framed_psd(output="sum")`, which adds in another order). A program with threads of its own bounds the
  automatic choice with `set_threads(n)` (1: no thread beside the caller's); `threads=` in a call overrides it.
- **The kernel's vector level** is the CPU's widest, or what `PYSDRLIB_SIMD` or `set_simd(level)` caps it to ("generic" runs
  the build for any CPU: the same bits, to compare). It is read at each call, and a call's own `simd=` caps it for that call alone (the process's cap, and another thread's calls, are
  not touched). It caps these transforms only: the sample conversion and the DDC take their level once, from `PYSDRLIB_SIMD`.
- **Any length works**: the kernel does n of 8 M points, M having no prime factors but 2, 3 and 5 (`fits(n)`; `rfft` wants
  twice such a length, `fits(n, real=True)`). Another length runs `numpy.fft` instead, a few times slower per point.
  `next_size(n)` is the nearest length up that the kernel does.
- **Without the compiled extension** (a pure-Python install) every call runs numpy's, with the same arguments and results:
  `available()` says which you have.
- `irfft` has no real-input kernel of its own: it takes about as long as `ifft` of the same length.

`framed_psd` is the loop of a spectrum analyzer: frames `nfft` points long, `hop` apart, read from one block of samples
where they lie (no copy of them), each times a window, transformed, shifted so 0 Hz is in the middle, and kept as the
spectra or their power, or the power added over the frames. The shift costs nothing: it is done to the window.

The same FFT, for a program's own C++ extension: `pysdrlib.get_include()` and `pysdrlib/fft/fft.hpp`.
"""
import os

import numpy as np

from . import _env, settings

try:
    from .base.lib import samples as _samples
except ImportError:   # a pure-Python install: numpy's FFT does everything
    _samples = None

__all__ = ["fft", "ifft", "rfft", "irfft", "framed_psd", "fits", "next_size", "available", "set_threads", "get_threads",
           "set_simd"]

_SINGLE, _DOUBLE = np.dtype(np.complex64), np.dtype(np.complex128)
_CPUS = os.cpu_count() or 1
_OUTPUTS = ("power", "db", "sum", "complex")
_SIMD = ("generic", "avx2", "avx512")


def available() -> bool:
    """Whether the compiled kernel is here (else every call runs numpy's)"""
    return _samples is not None


def fits(n, real=False) -> bool:
    """Whether the kernel does `n` points (else `numpy.fft` does): a multiple of 8 whose quotient has no prime factors but
    2, 3 and 5. real: for `rfft`, which needs an even `n`, half of which fits"""
    n = int(n)
    if real:
        if n % 2:
            return False
        n //= 2
    if n < 8 or n % 8:
        return False
    n //= 8
    for f in (2, 3, 5):
        while n % f == 0:
            n //= f
    return n == 1


def next_size(n, real=False) -> int:
    """The smallest length of at least `n` the kernel does (`fits`): the size to pad a frame to, for the fast path"""
    step = 16 if real else 8
    n = max(int(n), step)
    n += -n % step
    while not fits(n, real):
        n += step
    return n


def set_threads(n) -> int:
    """Bound the threads a batch is spread over when `threads=` isn't given (`settings.fft.THREADS`, 4 at first) at `n`: 1
    runs everything in the caller's thread, for a program that has its own. Returns what it was"""
    n = int(n)
    if n < 1:
        raise ValueError(f"threads is at least 1, not {n}")
    before, settings.fft.THREADS = settings.fft.THREADS, n
    return before


def get_threads() -> int:
    """What `set_threads` bounds the automatic choice at"""
    return settings.fft.THREADS


_UNSET = object()
_env_before = _UNSET   # what the environment's PYSDRLIB_SIMD said before the first `set_simd` (None: nothing)


def set_simd(level=None) -> None:
    """Cap the kernel's vector level at "generic" (any CPU), "avx2" or "avx512" (never past the CPU's): the same as the
    environment's PYSDRLIB_SIMD, which this sets for the process (a program that shares the process with others caps one
    call with `simd=` instead). None: back to what the environment said when this was first called (the user's own
    PYSDRLIB_SIMD, else the CPU's own)"""
    global _env_before
    if level is not None and level not in _SIMD:
        raise ValueError(f"level is one of {', '.join(_SIMD)}, or None, not {level!r}")
    if _env_before is _UNSET:
        _env_before = _env.get("PYSDRLIB_SIMD") or None
    if level is None:
        if _env_before is None:
            os.environ.pop("PYSDRLIB_SIMD", None)
        else:
            os.environ["PYSDRLIB_SIMD"] = _env_before
    else:
        os.environ["PYSDRLIB_SIMD"] = level


def _level(simd):
    """`simd` (a call's own cap on the vector level): one of "generic", "avx2", "avx512", or None"""
    if simd is not None and simd not in _SIMD:
        raise ValueError(f"simd is one of {', '.join(_SIMD)}, or None, not {simd!r}")
    return simd


def _threads(rows, points, threads) -> int:
    """How many threads to run `rows` rows of `points` points in all"""
    if threads is None:
        threads = min(settings.fft.THREADS, _CPUS, points // settings.fft.THREAD_POINTS)
    return max(1, min(int(threads), rows))


def _scale(norm, n, inverse) -> float:
    if norm is None or norm == "backward":
        return 1.0 / n if inverse else 1.0
    if norm == "ortho":
        return n ** -0.5
    if norm == "forward":
        return 1.0 if inverse else 1.0 / n
    raise ValueError(f'norm is None, "backward", "ortho" or "forward", not {norm!r}')


def _complex(x, what="a"):
    """`x` as an array of complex64 (float16, float32, complex64) or complex128 (the rest: float64, integers, bool), as
    numpy's FFT takes them"""
    x = np.asarray(x)
    if x.dtype == _SINGLE or x.dtype == _DOUBLE:
        return x
    if x.dtype == np.float32 or x.dtype == np.float16:
        return x.astype(_SINGLE)
    if x.dtype == np.float64 or x.dtype.kind in "biu":
        return x.astype(_DOUBLE)
    raise TypeError(f"{what} is a number (float, integer, bool or complex), not {x.dtype}")


def _real(x):
    """`x` as a float32 (float16, float32) or float64 (float64, integers, bool) array"""
    x = np.asarray(x)
    if x.dtype == np.float32 or x.dtype == np.float64:
        return x
    if x.dtype == np.float16:
        return x.astype(np.float32)
    if x.dtype.kind in "biu":
        return x.astype(np.float64)
    raise TypeError(f"a is real (float, integer or bool), not {x.dtype} (a complex signal is `fft`'s)")


def _axis(a, axis) -> int:
    """`axis` of `a` counted from the front"""
    if a.ndim == 0:
        raise ValueError("a has at least one axis")
    axis = int(axis)
    if not -a.ndim <= axis < a.ndim:
        raise getattr(np, "exceptions", np).AxisError(axis, a.ndim)
    return axis % a.ndim


def _points(a, axis, n):
    """`a` cut or zero-padded to `n` points along `axis`"""
    have = a.shape[axis]
    if n < have:
        return a[(slice(None),) * axis + (slice(0, n),)]
    if n > have:
        longer = np.zeros(a.shape[:axis] + (n,) + a.shape[axis + 1:], a.dtype)
        longer[(slice(None),) * axis + (slice(0, have),)] = a
        return longer
    return a


def _to(out, shape, dtype, source=None):
    """The array a result goes in: `out` (after its checks), else a new one"""
    shape = tuple(shape)
    if out is None:
        return np.empty(shape, dtype)
    if (not isinstance(out, np.ndarray) or out.dtype != dtype or out.shape != shape or not out.flags.writeable
            or not out.flags.c_contiguous):
        raise ValueError(f"out is a writable C-contiguous {np.dtype(dtype)} array of shape {shape}")
    if source is not None and np.may_share_memory(source, out):
        same = (source.__array_interface__["data"][0] == out.__array_interface__["data"][0]
                and source.strides == out.strides and source.shape == out.shape)
        if not same:
            raise ValueError("out overlaps the input, but is not it")
    return out


def _last(a, out, axis):
    """`a` and `out` as arrays with `axis` last (views)"""
    if axis == a.ndim - 1:
        return a, out
    return np.moveaxis(a, axis, -1), np.moveaxis(out, axis, -1)


def _write(kernel, source, out, rows, in_columns, out_columns):
    """Run `kernel(rows of source, rows of out)`, leaving the result in `out` (arrays with the axis last): the kernel writes
    into it where it is contiguous, else into a new array that is copied in"""
    contiguous = out.flags.c_contiguous
    target = out.reshape(rows, out_columns) if contiguous else np.empty((rows, out_columns), out.dtype)
    kernel(np.ascontiguousarray(source).reshape(rows, in_columns), target)
    if not contiguous:
        out[...] = target.reshape(out.shape)
    return out


def _length(a, axis, n, what="a"):
    n = a.shape[axis] if n is None else int(n)
    if n < 1:
        raise ValueError(f"invalid number of data points ({n}) specified")
    return n


def _complex_transform(a, n, axis, norm, out, threads, inverse, simd=None):
    _level(simd)
    a = _complex(a)
    axis = _axis(a, axis)
    n = _length(a, axis, n)
    out = _to(out, a.shape[:axis] + (n,) + a.shape[axis + 1:], a.dtype, a)
    moved, result = _last(_points(a, axis, n), out, axis)
    if _samples is None or not fits(n):
        result[...] = (np.fft.ifft if inverse else np.fft.fft)(moved, norm=norm)
        return out
    scale, rows = _scale(norm, n, inverse), moved.size // n
    _write(lambda x, y: _samples.fft_rows(x, y, inverse, scale, _threads(rows, moved.size, threads), _level(simd)), moved, result, rows, n, n)
    return out


def fft(a, n=None, axis=-1, norm=None, out=None, threads=None, simd=None):
    """The discrete Fourier transform of every row of `a` along `axis` (numpy's `fft`), cut or zero-padded to `n` points"""
    return _complex_transform(a, n, axis, norm, out, threads, False, simd)


def ifft(a, n=None, axis=-1, norm=None, out=None, threads=None, simd=None):
    """The inverse of `fft` (numpy's `ifft`): scaled by 1/n unless `norm` says otherwise"""
    return _complex_transform(a, n, axis, norm, out, threads, True, simd)


def rfft(a, n=None, axis=-1, norm=None, out=None, threads=None, simd=None):
    """The transform of every row of real `a` along `axis`, as the `n // 2 + 1` bins from 0 Hz up to half the sample rate
    (numpy's `rfft`), the rows cut or zero-padded to `n` points"""
    _level(simd)
    a = _real(a)
    axis = _axis(a, axis)
    n = _length(a, axis, n)
    dtype = _SINGLE if a.dtype == np.float32 else _DOUBLE
    out = _to(out, a.shape[:axis] + (n // 2 + 1,) + a.shape[axis + 1:], dtype)
    moved, result = _last(_points(a, axis, n), out, axis)
    if _samples is None or not fits(n, real=True):
        result[...] = np.fft.rfft(moved, norm=norm)
        return out
    scale, rows = _scale(norm, n, False), moved.size // n
    _write(lambda x, y: _samples.rfft_rows(x, y, scale, _threads(rows, moved.size, threads), _level(simd)), moved, result, rows, n, n // 2 + 1)
    return out


def irfft(a, n=None, axis=-1, norm=None, out=None, threads=None, simd=None):
    """The inverse of `rfft`: real rows of `n` points (default `2 * (bins - 1)`) from `n // 2 + 1` bins along `axis`, taking
    numpy's `irfft` as it is: bins past those are dropped, missing ones count as zero, the imaginary parts of 0 Hz and
    (even n) half the sample rate count for nothing"""
    _level(simd)
    a = _complex(a)
    axis = _axis(a, axis)
    n = _length(a, axis, 2 * (a.shape[axis] - 1) if n is None else n)
    dtype = np.dtype(np.float32 if a.dtype == _SINGLE else np.float64)
    out = _to(out, a.shape[:axis] + (n,) + a.shape[axis + 1:], dtype)
    bins = n // 2 + 1
    moved, result = _last(_points(a, axis, bins), out, axis)
    if _samples is None or n % 2 or not fits(n):
        result[...] = np.fft.irfft(moved, n, norm=norm)
        return out
    scale, rows = _scale(norm, n, True), moved.size // bins
    _write(lambda x, y: _samples.irfft_rows(x, y, scale, _threads(rows, rows * n, threads), _level(simd)), moved, result, rows, bins, n)
    return out


def framed_psd(x, nfft, hop=None, window=None, *, shift=True, output="power", scale=1.0, floor=1e-30, out=None, threads=None, simd=None):
    """Spectra of the overlapping frames of one block of samples, as a spectrum analyzer takes them.

    x: a 1-D block (complex64 or complex128). The frames are `nfft` points long, `hop` apart (default `nfft`: none
    overlap), from the start of `x`: there are `(len(x) - nfft) // hop + 1` of them (none, when `x` is shorter than one).
    window: `nfft` numbers each frame is multiplied by (None: none). shift: 0 Hz in the middle of every spectrum (numpy's
    `fftshift`; for even `nfft`, which every kernel size is). output:

    - "power": |X|^2 of each frame, real, (frames, nfft)
    - "db": that in dB, 10 log10 of the power held to at least `floor` (so silence is -300 dB, not -inf), real, (frames, nfft)
    - "sum": the power added over the frames (in double precision), real, (nfft,): divide by the frames for a mean
    - "complex": X, (frames, nfft)

    scale multiplies the spectra, so the power by its square: it is the `norm` of the transforms above, as a number (fold
    in the window's gain, 1/sqrt(sum(window**2) * rate) for a PSD). out: where the result goes. Like the transforms, it
    takes `nfft` the kernel does (`fits`), and numpy's otherwise, a frame at a time."""
    _level(simd)
    if output not in _OUTPUTS:
        raise ValueError(f"output is one of {', '.join(_OUTPUTS)}, not {output!r}")
    if not floor > 0:
        raise ValueError(f"floor is a power above 0, not {floor!r}")
    x = _complex(x)
    if x.ndim != 1:
        raise ValueError(f"x is one block of samples (1-D), not shape {x.shape}")
    nfft = int(nfft)
    hop = nfft if hop is None else int(hop)
    if nfft < 1 or hop < 1:
        raise ValueError(f"nfft and hop are positive, not {nfft} and {hop}")
    if window is not None:
        window = np.asarray(window)
        if window.shape != (nfft,) or window.dtype.kind != "f":
            raise ValueError(f"window is {nfft} real numbers, not {window.dtype} of shape {window.shape}")
    frames = 0 if x.size < nfft else (x.size - nfft) // hop + 1
    real = np.dtype(np.float32 if x.dtype == _SINGLE else np.float64)
    shape = (nfft,) if output == "sum" else (frames, nfft)
    out = _to(out, shape, x.dtype if output == "complex" else real)
    if not frames:
        out[...] = 0
        return out
    if output == "db":
        framed_psd(x, nfft, hop, window, shift=shift, output="power", scale=scale, out=out, threads=threads, simd=simd)
        np.maximum(out, floor, out=out)
        np.log10(out, out=out)
        out *= 10
        return out
    if _samples is not None and fits(nfft):
        source = np.ascontiguousarray(x)
        n_threads = _threads(frames, frames * nfft, threads)
        if output == "complex":
            _samples.frames_complex(source, nfft, hop, frames, window, shift, scale, out, n_threads, _level(simd))
        else:
            _samples.frames_power(source, nfft, hop, frames, window, shift, output == "sum", scale, out, n_threads, _level(simd))
        return out
    return _framed_numpy(x, nfft, hop, frames, window, shift, output, scale, out)


def _framed_numpy(x, nfft, hop, frames, window, shift, output, scale, out):
    """`framed_psd` where the kernel doesn't do `nfft`: numpy's, a few thousand points at a time"""
    view = np.lib.stride_tricks.sliding_window_view(x, nfft)[::hop][:frames]
    taper = None if window is None else window.astype(np.float32 if x.dtype == _SINGLE else np.float64)
    total = np.zeros(nfft, np.float64) if output == "sum" else None
    chunk = max(1, (1 << 20) // nfft)
    for first in range(0, frames, chunk):
        part = view[first:first + chunk]
        spectra = np.fft.fft(part if taper is None else part * taper, axis=-1)
        if shift:
            spectra = np.fft.fftshift(spectra, axes=-1)
        if output == "complex":
            out[first:first + chunk] = spectra * scale
            continue
        power = spectra.real ** 2 + spectra.imag ** 2
        if output == "power":
            out[first:first + chunk] = power * (scale * scale)
        else:
            total += power.sum(axis=0, dtype=np.float64)
    if output == "sum":
        out[...] = total * (scale * scale)
    return out
