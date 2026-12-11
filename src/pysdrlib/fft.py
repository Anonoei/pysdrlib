"""pysdrlib's FFT, the one its DDC runs on (AVX2 where the CPU has it), for a program's own spectra.

    from pysdrlib import fft

    spectra = fft.fft(frames)                    # frames: (n_frames, 1024) complex64 -> complex64, every row at once
    power = fft.framed_psd(block, 4096, hop=2048, window=np.hanning(4096).astype(np.float32))
    # |FFT|^2 of every 4096-sample frame of one block of samples, 0 Hz in the middle: (frames, 4096) float32

The transforms take arrays of any shape and work along the last axis, every row in one call (`numpy.fft`'s `axis=-1`).
`complex64` (or `float32`) stays single precision; `complex128` (`float64`) is double. `norm` is numpy's:
`None` or "backward" (the inverse scales by 1/n), "ortho" or "forward". `out=` takes the result in an array you made (C
contiguous, of the result's type and shape; it may be the input itself for `fft` and `ifft`).

- **Plans are kept**: the first call of a length makes its tables, every later call of it uses them.
- **The GIL is released**, and a big batch is spread over `threads` threads (`None`: as many as are worth it, up to
  `settings.fft.THREADS`, counting about `settings.fft.THREAD_POINTS` points a thread; the result is the same bits for any
  count, except `framed_psd(output="sum")`, which adds in another order).
- **Any length works**: the kernel does n of 8 M points, M having no prime factors but 2, 3 and 5 (`fits(n)`; `rfft` wants
  twice such a length, `fits(n, real=True)`). Another length runs `numpy.fft` instead, a few times slower per point.
  `next_size(n)` is the nearest length up that the kernel does.
- `irfft` has no real-input kernel of its own: it takes about as long as `ifft` of the same length.

`framed_psd` is the loop of a spectrum analyzer: frames `nfft` points long, `hop` apart, read from one block of samples
where they lie (no copy of them), each times a window, transformed, shifted so 0 Hz is in the middle, and kept as the
spectra or their power, or the power added over the frames. The shift costs nothing: it is done to the window.

The same FFT, for a program's own C++ extension: `pysdrlib.get_include()` and `pysdrlib/fft/fft.hpp`.
"""
import os

import numpy as np

from . import settings
from .base.lib import samples as _samples

__all__ = ["fft", "ifft", "rfft", "irfft", "framed_psd", "fits", "next_size"]

_SINGLE, _DOUBLE = np.dtype(np.complex64), np.dtype(np.complex128)
_CPUS = os.cpu_count() or 1
_OUTPUTS = ("power", "sum", "complex")


def fits(n, real=False) -> bool:
    """Whether the kernel does `n` points (else `numpy.fft` does). real: for `rfft`, which needs an even `n`, half of which fits"""
    n = int(n)
    if real:
        return n % 2 == 0 and _samples.fft_fits(n // 2)
    return _samples.fft_fits(n)


def next_size(n, real=False) -> int:
    """The smallest length of at least `n` the kernel does (`fits`): the size to pad a frame to, for the fast path"""
    step = 16 if real else 8
    n = max(int(n), step)
    n += -n % step
    while not fits(n, real):
        n += step
    return n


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


def _complex(x, what="x"):
    """`x` as an array of complex64 (float32, complex64) or complex128 (float64, complex128)"""
    x = np.asarray(x)
    if x.dtype == _SINGLE or x.dtype == _DOUBLE:
        return x
    if x.dtype == np.float32:
        return x.astype(_SINGLE)
    if x.dtype == np.float64:
        return x.astype(_DOUBLE)
    raise TypeError(f"{what} is float32, float64, complex64 or complex128, not {x.dtype}")


def _real(x):
    x = np.asarray(x)
    if x.dtype == np.float32 or x.dtype == np.float64:
        return x
    raise TypeError(f"x is real, float32 or float64, not {x.dtype} (a complex signal is `fft`'s)")


def _to(out, shape, dtype, source=None):
    """The array a result goes in: `out` (after its checks), else a new one"""
    if out is None:
        return np.empty(shape, dtype)
    if not isinstance(out, np.ndarray) or out.dtype != dtype or out.shape != tuple(shape) or not out.flags.writeable:
        raise ValueError(f"out is a writable {np.dtype(dtype)} array of shape {tuple(shape)}")
    if source is not None and np.may_share_memory(source, out):
        same = (source.__array_interface__["data"][0] == out.__array_interface__["data"][0]
                and source.strides == out.strides and source.shape == out.shape)
        if not same:
            raise ValueError("out overlaps x, but is not x itself")
    return out


def _rows(a, n):
    """`a` (...,n) as the C-contiguous rows x n the kernel reads (a view where it is already)"""
    return np.ascontiguousarray(a).reshape(-1, n)


def _target(out, rows, columns):
    """Where the kernel writes the rows of `out`: a view of it, or (not contiguous) a new array to copy from after"""
    if out.flags.c_contiguous:
        return out.reshape(rows, columns), True
    return np.empty((rows, columns), out.dtype), False


def _complex_transform(x, inverse, norm, out, threads):
    x = _complex(x)
    if x.ndim == 0 or x.shape[-1] < 1:
        raise ValueError("x has at least one point along its last axis")
    n = x.shape[-1]
    out = _to(out, x.shape, x.dtype, x)
    if not _samples.fft_fits(n):
        out[...] = (np.fft.ifft if inverse else np.fft.fft)(x, norm=norm)
        return out
    scale = _scale(norm, n, inverse)
    rows = x.size // n
    source = _rows(x, n)
    target, direct = _target(out, rows, n)
    _samples.fft_rows(source, target, inverse, scale, _threads(rows, x.size, threads))
    if not direct:
        out[...] = target.reshape(x.shape)
    return out


def fft(x, norm=None, out=None, threads=None):
    """The discrete Fourier transform of every row of `x`, along its last axis (numpy's `fft`, with `axis=-1`)"""
    return _complex_transform(x, False, norm, out, threads)


def ifft(x, norm=None, out=None, threads=None):
    """The inverse of `fft` (numpy's `ifft`, with `axis=-1`): scaled by 1/n unless `norm` says otherwise"""
    return _complex_transform(x, True, norm, out, threads)


def rfft(x, norm=None, out=None, threads=None):
    """The transform of every row of real `x`, as the `n // 2 + 1` bins from 0 Hz up to half the sample rate (numpy's `rfft`)"""
    x = _real(x)
    if x.ndim == 0 or x.shape[-1] < 1:
        raise ValueError("x has at least one point along its last axis")
    n = x.shape[-1]
    dtype = _SINGLE if x.dtype == np.float32 else _DOUBLE
    shape = x.shape[:-1] + (n // 2 + 1,)
    out = _to(out, shape, dtype)
    if not fits(n, real=True):
        out[...] = np.fft.rfft(x, norm=norm)
        return out
    rows = x.size // n
    target, direct = _target(out, rows, n // 2 + 1)
    _samples.rfft_rows(_rows(x, n), target, _scale(norm, n, False), _threads(rows, x.size, threads))
    if not direct:
        out[...] = target.reshape(shape)
    return out


def irfft(x, n=None, norm=None, out=None, threads=None):
    """The inverse of `rfft`: real rows of `n` points (default `2 * (bins - 1)`) from `n // 2 + 1` bins, taking numpy's
    `irfft` as it is: bins past those are dropped, missing ones count as zero, the imaginary parts of 0 Hz and (even n)
    half the sample rate count for nothing"""
    x = _complex(x)
    if x.ndim == 0:
        raise ValueError("x has at least one bin along its last axis")
    bins = x.shape[-1]
    n = 2 * (bins - 1) if n is None else int(n)
    if n < 1:
        raise ValueError(f"irfft makes at least one point, not n={n}")
    dtype = np.dtype(np.float32 if x.dtype == _SINGLE else np.float64)
    shape = x.shape[:-1] + (n,)
    out = _to(out, shape, dtype)
    if n % 2 or not _samples.fft_fits(n):
        out[...] = np.fft.irfft(x, n, norm=norm)
        return out
    want = n // 2 + 1
    if bins > want:
        x = x[..., :want]
    elif bins < want:
        padded = np.zeros(x.shape[:-1] + (want,), x.dtype)
        padded[..., :bins] = x
        x = padded
    rows = x.size // want
    target, direct = _target(out, rows, n)
    _samples.irfft_rows(_rows(x, want), target, _scale(norm, n, True), _threads(rows, rows * n, threads))
    if not direct:
        out[...] = target.reshape(shape)
    return out


def framed_psd(x, nfft, hop=None, window=None, *, shift=True, output="power", scale=1.0, out=None, threads=None):
    """Spectra of the overlapping frames of one block of samples, as a spectrum analyzer takes them.

    x: a 1-D block (complex64 or complex128). The frames are `nfft` points long, `hop` apart (default `nfft`: none
    overlap), from the start of `x`: there are `(len(x) - nfft) // hop + 1` of them (none, when `x` is shorter than one).
    window: `nfft` numbers each frame is multiplied by (None: none). shift: 0 Hz in the middle of every spectrum (numpy's
    `fftshift`; for even `nfft`, which every kernel size is). output:

    - "power": |X|^2 of each frame, real, (frames, nfft)
    - "sum": the power added over the frames (in double precision), real, (nfft,): divide by the frames for a mean
    - "complex": X, (frames, nfft)

    scale multiplies the spectra, so the power by its square: it is the `norm` of the transforms above, as a number (fold
    in the window's gain, 1/sqrt(sum(window**2) * rate) for a PSD). out: where the result goes. Like the transforms, it
    takes `nfft` the kernel does (`fits`), and numpy's otherwise, a frame at a time."""
    if output not in _OUTPUTS:
        raise ValueError(f"output is one of {', '.join(_OUTPUTS)}, not {output!r}")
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
    if _samples.fft_fits(nfft):
        source = np.ascontiguousarray(x)
        target = out if out.flags.c_contiguous else np.empty(shape, out.dtype)   # (a 1-D or 2-D array, as the kernel has it)
        n_threads = _threads(frames, frames * nfft, threads)
        if output == "complex":
            _samples.frames_complex(source, nfft, hop, frames, window, shift, scale, target, n_threads)
        else:
            _samples.frames_power(source, nfft, hop, frames, window, shift, output == "sum", scale, target, n_threads)
        if target is not out:
            out[...] = target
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
