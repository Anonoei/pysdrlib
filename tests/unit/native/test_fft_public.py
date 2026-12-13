"""pysdrlib.fft: the FFT for a program's own spectra (batches, plans kept, threads, framed spectra, numpy where the kernel can't)"""
import threading

import numpy as np
import pytest

from pysdrlib import fft
from pysdrlib.base.lib import _samples

TOLERANCE = {np.complex64: 5e-6, np.complex128: 2e-14}


def signal(shape, dtype, seed=0):
    rng = np.random.default_rng(seed)
    x = rng.standard_normal(shape) + 1j * rng.standard_normal(shape)
    return x.astype(dtype)


def close(got, want, dtype):
    assert np.linalg.norm(got - want) <= TOLERANCE[dtype] * np.linalg.norm(want)


# the kernel's sizes, one it does with every radix, and sizes it doesn't (a prime factor, not a multiple of 8, tiny)
FAST = [64, 96, 120, 1000, 1024, 4096, 8640]
SLOW = [1, 7, 100, 1023, 1040, 65000]


@pytest.mark.parametrize("dtype", [np.complex64, np.complex128])
@pytest.mark.parametrize("n", FAST + SLOW)
@pytest.mark.parametrize("norm", [None, "ortho", "forward"])
def test_matches_numpy(dtype, n, norm):
    x = signal((3, n), dtype, n)
    for forward, reference in ((fft.fft, np.fft.fft), (fft.ifft, np.fft.ifft)):
        got = forward(x, norm=norm)
        assert got.dtype == dtype and got.shape == x.shape
        close(got, reference(x.astype(np.complex128), norm=norm), dtype)


def test_which_sizes_use_the_kernel():
    assert all(fft.fits(n) for n in FAST) and not any(fft.fits(n) for n in SLOW)
    assert fft.fits(64, real=True) and not fft.fits(32 + 8, real=True) and not fft.fits(65, real=True)
    assert fft.next_size(1000) == 1000 and fft.next_size(1001) == 1024 and fft.next_size(1) == 8
    assert fft.next_size(65000) >= 65000 and fft.fits(fft.next_size(65000))
    assert fft.fits(fft.next_size(1001, real=True), real=True) and fft.next_size(17, real=True) % 16 == 0


def test_works_on_any_shape_and_layout():
    x = signal((4, 3, 2, 128), np.complex64)
    close(fft.fft(x), np.fft.fft(x.astype(np.complex128)), np.complex64)
    assert fft.fft(x).shape == x.shape
    strided = signal((6, 256), np.complex64)[::2, ::1]
    close(fft.fft(strided), np.fft.fft(strided.astype(np.complex128)), np.complex64)
    columns = signal((256, 6), np.complex64).T       # not C contiguous
    close(fft.fft(columns), np.fft.fft(columns.astype(np.complex128)), np.complex64)
    close(fft.fft(signal(64, np.complex64)), np.fft.fft(signal(64, np.complex128).astype(np.complex64).astype(np.complex128)), np.complex64)
    assert fft.fft(np.zeros((0, 64), np.complex64)).shape == (0, 64)


def test_real_input_makes_complex_in_the_same_precision():
    r = np.random.default_rng(1).standard_normal((2, 64))
    assert fft.fft(r.astype(np.float32)).dtype == np.complex64
    assert fft.fft(r).dtype == np.complex128
    with pytest.raises(TypeError):
        fft.fft(np.array(["a"] * 64))
    with pytest.raises(TypeError):
        fft.rfft(signal(64, np.complex64))


@pytest.mark.parametrize("dtype", [np.int8, np.int16, np.int32, np.int64, np.uint8, np.uint16, np.bool_, np.float16])
@pytest.mark.parametrize("n", [64, 100])           # (the kernel's, and numpy's)
def test_integers_bool_and_half_floats_are_numpys(dtype, n):
    x = (np.random.default_rng(n).integers(0, 100, (3, n))).astype(dtype)
    for ours, theirs in ((fft.fft, np.fft.fft), (fft.ifft, np.fft.ifft), (fft.rfft, np.fft.rfft)):
        got, want = ours(x), theirs(x)
        assert got.dtype == want.dtype and got.shape == want.shape, (ours.__name__, dtype)
        tolerance = 1e-3 if dtype is np.float16 else 1e-5      # (numpy rounds half precision as it likes)
        assert np.linalg.norm(got - want) <= tolerance * max(np.linalg.norm(want), 1), (ours.__name__, dtype)


def test_inverse_undoes_forward():
    x = signal((5, 1024), np.complex64)
    close(fft.ifft(fft.fft(x)), x, np.complex64)
    close(fft.ifft(fft.fft(x, norm="ortho"), norm="ortho"), x, np.complex64)


@pytest.mark.parametrize("dtype, real", [(np.complex64, np.float32), (np.complex128, np.float64)])
@pytest.mark.parametrize("n", [16, 64, 96, 2048, 8640, 17, 100, 1000])
def test_real_transforms(dtype, real, n):
    x = np.random.default_rng(n).standard_normal((3, n)).astype(real)
    got = fft.rfft(x)
    assert got.dtype == dtype and got.shape == (3, n // 2 + 1)
    close(got, np.fft.rfft(x.astype(np.float64)), dtype)
    back = fft.irfft(got, n)
    assert back.dtype == real and back.shape == x.shape
    assert np.linalg.norm(back - x) <= 1e-5 * np.linalg.norm(x) * (1 if real is np.float32 else 1e-8)


@pytest.mark.parametrize("n", [64, 100, 1024])
def test_irfft_takes_numpys_bins(n):
    bins = signal((2, n // 2 + 1), np.complex128, 3)
    for kept in (n // 2 + 1, n // 2 - 3, n // 2 + 6):    # as many as it needs, fewer (zeros) and more (dropped)
        x = bins[..., :kept] if kept <= bins.shape[-1] else np.pad(bins, ((0, 0), (0, kept - bins.shape[-1])))
        for norm in (None, "ortho", "forward"):
            got = fft.irfft(x.astype(np.complex64), n, norm=norm)
            want = np.fft.irfft(x, n, norm=norm)
            assert np.linalg.norm(got - want) <= 5e-6 * np.linalg.norm(want)
    even = signal((1, 33), np.complex64)             # (the default length: 2 (bins - 1) = 64)
    assert fft.irfft(even).shape == (1, 64)


def test_out_is_filled_and_returned():
    x = signal((4, 512), np.complex64)
    out = np.empty_like(x)
    assert fft.fft(x, out=out) is out
    close(out, np.fft.fft(x.astype(np.complex128)), np.complex64)
    inplace = x.copy()
    assert fft.fft(inplace, out=inplace) is inplace            # (the input itself)
    assert inplace.tobytes() == fft.fft(x).tobytes()
    for bad in (np.empty((4, 1024), np.complex64)[:, ::2],       # (not contiguous: the result is written in place or not at all)
                np.empty((4, 512), np.complex128), np.empty((4, 511), np.complex64), np.empty((2, 512), np.complex64), [0]):
        with pytest.raises(ValueError):
            fft.fft(x, out=bad)
    with pytest.raises(ValueError):
        fft.fft(x, out=x[:, ::-1])    # (overlaps the input without being it)
    spectra = np.empty((4, 257), np.complex64)
    assert fft.rfft(x.real.copy(), out=spectra) is spectra
    samples = np.empty((4, 512), np.float32)
    assert fft.irfft(spectra, 512, out=samples) is samples
    read_only = np.empty_like(x)
    read_only.flags.writeable = False
    with pytest.raises(ValueError):
        fft.fft(x, out=read_only)


def test_the_slow_sizes_fill_out_too():
    x = signal((3, 100), np.complex64)
    out = np.empty_like(x)
    assert fft.fft(x, out=out) is out
    close(out, np.fft.fft(x.astype(np.complex128)), np.complex64)


@pytest.mark.parametrize("threads", [1, 2, 3, 8])
def test_threads_give_the_same_bits(threads):
    x = signal((37, 1024), np.complex64)
    assert fft.fft(x, threads=threads).tobytes() == fft.fft(x, threads=1).tobytes()
    r = x.real.copy()
    assert fft.rfft(r, threads=threads).tobytes() == fft.rfft(r, threads=1).tobytes()
    s = fft.rfft(r, threads=1)
    assert fft.irfft(s, 1024, threads=threads).tobytes() == fft.irfft(s, 1024, threads=1).tobytes()


def test_a_big_batch_uses_threads_without_changing_it():
    x = signal((256, 4096), np.complex64)    # (a million points: more than one thread's worth)
    assert fft.fft(x).tobytes() == fft.fft(x, threads=1).tobytes()


def test_builds_give_the_same_bits(monkeypatch):
    x = signal((9, 960), np.complex64)
    out = []
    for simd in ("generic", "avx2"):
        monkeypatch.setenv("PYSDRLIB_SIMD", simd)
        out.append((fft.fft(x).tobytes(), fft.rfft(x.real.copy()).tobytes(),
                    fft.framed_psd(x.ravel(), 960, 480).tobytes()))
    assert out[0] == out[1]


def test_calls_from_many_threads_at_once():
    """Each makes the plan of a length of its own, and shares the others"""
    sizes = [64, 96, 120, 1000, 1024, 64, 96, 4096]
    wanted = {n: np.fft.fft(signal(n, np.complex128, n)) for n in set(sizes)}
    failures = []

    def work(n):
        try:
            for _ in range(20):
                close(fft.fft(signal(n, np.complex64, n)), wanted[n], np.complex64)
        except BaseException as e:   # noqa: BLE001
            failures.append(e)
    threads = [threading.Thread(target=work, args=(n,)) for n in sizes]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not failures


def test_norm_and_shape_errors():
    with pytest.raises(ValueError):
        fft.fft(np.zeros(64, np.complex64), norm="bogus")
    with pytest.raises(ValueError):
        fft.fft(np.complex64(1))
    with pytest.raises(ValueError):
        fft.fft(np.zeros((3, 0), np.complex64))


# ---- the framed power spectrum ----

def reference(block, n, hop, window, shift=True):
    frames = np.lib.stride_tricks.sliding_window_view(block, n)[::hop].astype(np.complex128)
    if window is not None:
        frames = frames * window
    spectra = np.fft.fft(frames, axis=-1)
    return np.fft.fftshift(spectra, axes=-1) if shift else spectra


@pytest.mark.parametrize("dtype, real", [(np.complex64, np.float32), (np.complex128, np.float64)])
@pytest.mark.parametrize("n, hop", [(1024, 512), (1024, 1024), (64, 7), (4096, 3000), (96, 96), (1040, 500), (1001, 300)])
@pytest.mark.parametrize("shift", [True, False])
def test_framed_spectra_match_numpy(dtype, real, n, hop, shift):
    block = signal(20000, dtype, n)
    window = np.hanning(n).astype(real)
    want = reference(block, n, hop, window, shift)
    tolerance = TOLERANCE[dtype]
    complex_out = fft.framed_psd(block, n, hop, window, shift=shift, output="complex")
    assert complex_out.dtype == dtype and complex_out.shape == want.shape
    assert np.linalg.norm(complex_out - want) <= 20 * tolerance * np.linalg.norm(want)
    power = fft.framed_psd(block, n, hop, window, shift=shift)
    assert power.dtype == real and power.shape == want.shape
    assert np.linalg.norm(power - np.abs(want) ** 2) <= 20 * tolerance * np.linalg.norm(np.abs(want) ** 2)
    total = fft.framed_psd(block, n, hop, window, shift=shift, output="sum")
    assert total.dtype == real and total.shape == (n,)
    assert np.linalg.norm(total - (np.abs(want) ** 2).sum(axis=0)) <= 20 * tolerance * np.linalg.norm((np.abs(want) ** 2).sum(axis=0))


def test_framed_defaults_and_scale():
    block = signal(10000, np.complex64)
    n = 512
    plain = fft.framed_psd(block, n)                         # no window, hop = n
    assert plain.shape == (10000 // n, n)
    want = np.abs(reference(block, n, n, None)) ** 2
    assert np.linalg.norm(plain - want) <= 1e-5 * np.linalg.norm(want)
    scaled = fft.framed_psd(block, n, scale=0.5)             # (the spectra times 1/2: the power a quarter)
    assert np.allclose(scaled, plain / 4, rtol=1e-5)
    assert np.allclose(fft.framed_psd(block, n, output="sum", scale=0.5), fft.framed_psd(block, n, output="sum") / 4, rtol=1e-5)
    assert np.allclose(fft.framed_psd(block, n, output="complex", scale=0.5), fft.framed_psd(block, n, output="complex") / 2, rtol=1e-5)


def test_framed_counts_its_frames():
    block = signal(1000, np.complex64)
    assert fft.framed_psd(block, 64, 100).shape == (10, 64)    # (the last starts at 900)
    assert fft.framed_psd(block[:964], 64, 100).shape == (10, 64)   # ... and ends at 964
    assert fft.framed_psd(block[:963], 64, 100).shape == (9, 64)
    assert fft.framed_psd(block, 1000).shape == (1, 1000)       # a whole block is a frame
    assert fft.framed_psd(block[:63], 64).shape == (0, 64)
    assert not fft.framed_psd(block[:63], 64, output="sum").any() and fft.framed_psd(block[:63], 64, output="sum").shape == (64,)


def test_framed_threads_agree():
    block = signal(1 << 18, np.complex64)
    window = np.hanning(1024).astype(np.float32)
    one = fft.framed_psd(block, 1024, 256, window, threads=1)
    many = fft.framed_psd(block, 1024, 256, window, threads=5)
    assert one.tobytes() == many.tobytes()
    total_one = fft.framed_psd(block, 1024, 256, window, output="sum", threads=1)
    total_many = fft.framed_psd(block, 1024, 256, window, output="sum", threads=5)
    assert np.allclose(total_one, total_many, rtol=1e-6)


def test_framed_out_and_noncontiguous_input():
    block = signal(20000, np.complex64)
    out = np.empty((19, 1024), np.float32)
    assert fft.framed_psd(block, 1024, 1000, out=out) is out
    assert np.array_equal(out, fft.framed_psd(block, 1024, 1000))
    with pytest.raises(ValueError):
        fft.framed_psd(block, 1024, 1000, out=np.empty((19, 2048), np.float32)[:, ::2])
    every_other = signal(40000, np.complex64)[::2]
    assert np.array_equal(fft.framed_psd(every_other, 1024), fft.framed_psd(every_other.copy(), 1024))
    with pytest.raises(ValueError):
        fft.framed_psd(block, 1024, 1000, out=np.empty((19, 1024), np.float64))


def test_framed_arguments_are_checked():
    block = signal(4096, np.complex64)
    for bad in (dict(output="log"), dict(window=np.ones(1000)), dict(window=np.ones(1024, np.int32)), dict(hop=0)):
        with pytest.raises(ValueError):
            fft.framed_psd(block, 1024, **bad)
    with pytest.raises(ValueError):
        fft.framed_psd(block.reshape(2, -1), 1024)
    with pytest.raises(ValueError):
        fft.framed_psd(block, 0)
    with pytest.raises(TypeError):
        fft.framed_psd(np.array(["a"] * 4096), 1024)


def test_the_kernels_checks_reach_python():
    """What the extension refuses, it refuses as a ValueError"""
    x = signal((2, 100), np.complex64)
    with pytest.raises(ValueError):
        _samples.fft_rows(x, np.empty_like(x), False, 1.0, 1)           # (no kernel for 100)
    with pytest.raises(ValueError):
        _samples.fft_rows(x, np.empty((3, 100), np.complex64), False, 1.0, 1)


# ---- numpy's signature: n, axis, norm ----

@pytest.mark.parametrize("dtype", [np.complex64, np.complex128])
@pytest.mark.parametrize("n", [32, 64, 100, 128, 1000, 1200])      # (cut, as it is, padded; the kernel's sizes and not)
@pytest.mark.parametrize("norm", [None, "backward", "ortho", "forward"])
def test_n_cuts_or_pads_like_numpy(dtype, n, norm):
    x = signal((3, 64), dtype, n)
    for ours, theirs in ((fft.fft, np.fft.fft), (fft.ifft, np.fft.ifft)):
        close(ours(x, n, norm=norm), theirs(x.astype(np.complex128), n, norm=norm), dtype)
    r = x.real.copy()
    close(fft.rfft(r, n, norm=norm), np.fft.rfft(r.astype(np.float64), n, norm=norm), dtype)
    bins = signal((3, 33), dtype, n)
    got = fft.irfft(bins, n, norm=norm)
    want = np.fft.irfft(bins.astype(np.complex128), n, norm=norm)
    assert got.shape == want.shape and np.linalg.norm(got - want) <= TOLERANCE[dtype] * np.linalg.norm(want)


@pytest.mark.parametrize("axis", [0, 1, 2, -1, -2, -3])
def test_axis_like_numpy(axis):
    x = signal((16, 32, 24), np.complex64, 7)
    r = np.random.default_rng(2).standard_normal((16, 32, 24)).astype(np.float32)
    for ours, theirs in ((fft.fft, np.fft.fft), (fft.ifft, np.fft.ifft)):
        got = ours(x, axis=axis)
        assert got.dtype == np.complex64 and got.shape == x.shape
        close(got, theirs(x.astype(np.complex128), axis=axis), np.complex64)
    close(fft.rfft(r, axis=axis), np.fft.rfft(r.astype(np.float64), axis=axis), np.complex64)
    spectra = fft.rfft(r, axis=axis)
    back = fft.irfft(spectra, r.shape[axis], axis=axis)
    assert back.shape == r.shape and np.linalg.norm(back - r) <= 1e-5 * np.linalg.norm(r)
    out = np.empty((16, 32, 24), np.complex64)                     # (with out= and n=, on the axis)
    assert fft.fft(x, axis=axis, out=out) is out
    close(out, np.fft.fft(x.astype(np.complex128), axis=axis), np.complex64)
    shape = list(x.shape)
    shape[axis] = 48
    padded = np.empty(shape, np.complex64)
    fft.fft(x, 48, axis=axis, out=padded)
    close(padded, np.fft.fft(x.astype(np.complex128), 48, axis=axis), np.complex64)


def test_axis_and_n_are_checked():
    x = signal((4, 64), np.complex64)
    for bad in (2, -3):
        with pytest.raises(ValueError):          # (numpy's AxisError is one)
            fft.fft(x, axis=bad)
    for n in (0, -4):
        with pytest.raises(ValueError):
            fft.fft(x, n)
        with pytest.raises(ValueError):
            fft.irfft(x, n)
    with pytest.raises(ValueError):
        fft.fft(x, 128, out=x)                   # (the wrong shape for a padded result)


def test_double_precision_stays_double():
    x = signal((3, 256), np.complex128)
    assert fft.fft(x).dtype == fft.ifft(x).dtype == np.complex128
    assert fft.rfft(x.real).dtype == np.complex128 and fft.irfft(fft.rfft(x.real), 256).dtype == np.float64
    out = np.empty_like(x)
    assert fft.fft(x, out=out) is out
    with pytest.raises(ValueError):
        fft.fft(x, out=np.empty((3, 256), np.complex64))     # (a result of single precision is not asked for)


# ---- what a program with threads and tests of its own needs ----

def test_the_threads_of_a_batch_can_be_capped(monkeypatch):
    monkeypatch.setattr(fft.settings.fft, "THREADS", 4)
    monkeypatch.setattr(fft, "_CPUS", 16)
    big = (200, 1 << 20)                                    # rows, points in all
    assert fft._threads(big[0], big[1], None) == 4
    assert fft.set_threads(1) == 4 and fft.get_threads() == 1
    assert fft._threads(big[0], big[1], None) == 1
    assert fft._threads(big[0], big[1], 3) == 3             # (a call's threads= still wins)
    with pytest.raises(ValueError):
        fft.set_threads(0)
    x = signal((256, 4096), np.complex64)
    assert fft.fft(x).tobytes() == fft.fft(x, threads=4).tobytes()


def test_the_vector_level_can_be_set_from_python(monkeypatch):
    monkeypatch.delenv("PYSDRLIB_SIMD", raising=False)
    x = signal((9, 960), np.complex64)
    try:
        fft.set_simd("generic")
        generic = fft.fft(x).tobytes(), fft.framed_psd(x.ravel(), 960, 480).tobytes()
        fft.set_simd(None)
        widest = fft.fft(x).tobytes(), fft.framed_psd(x.ravel(), 960, 480).tobytes()
    finally:
        fft.set_simd(None)
    assert generic == widest                                 # (the same bits at either level)
    with pytest.raises(ValueError):
        fft.set_simd("avx9")


def test_set_simd_none_gives_back_the_users_own_cap(monkeypatch):
    import os
    monkeypatch.setattr(fft, "_env_before", fft._UNSET)
    monkeypatch.setenv("PYSDRLIB_SIMD", "generic")
    try:
        fft.set_simd("avx2")
        assert os.environ["PYSDRLIB_SIMD"] == "avx2"
        fft.set_simd(None)
        assert os.environ["PYSDRLIB_SIMD"] == "generic"   # (what the user set, not nothing)
    finally:
        monkeypatch.setattr(fft, "_env_before", fft._UNSET)
    monkeypatch.delenv("PYSDRLIB_SIMD")
    fft.set_simd("avx2")
    fft.set_simd(None)
    assert "PYSDRLIB_SIMD" not in os.environ
    monkeypatch.setattr(fft, "_env_before", fft._UNSET)


def test_a_call_caps_the_vector_level_for_itself_alone(monkeypatch):
    monkeypatch.delenv("PYSDRLIB_SIMD", raising=False)
    widest = _samples.fft_level()
    assert _samples.fft_level("generic") == "generic"        # (the cap holds in the call)
    assert _samples.fft_level("avx512") == widest            # (and never raises it past the CPU's)
    assert _samples.fft_level() == widest                    # (and ends with it)
    x = signal((9, 960), np.complex64)
    for call in (lambda **k: fft.fft(x, **k), lambda **k: fft.ifft(x, **k), lambda **k: fft.rfft(x.real, **k),
                 lambda **k: fft.irfft(x, **k), lambda **k: fft.framed_psd(x.ravel(), 960, 480, **k),
                 lambda **k: fft.framed_psd(x.ravel(), 960, 480, output="db", **k)):
        assert call(simd="generic").tobytes() == call().tobytes()
    assert "PYSDRLIB_SIMD" not in __import__("os").environ   # (no process-wide setting)
    with pytest.raises(ValueError):
        fft.fft(x, simd="avx9")
    with pytest.raises(ValueError):
        fft.framed_psd(x.ravel(), 960, simd="avx9")
    seen = []
    def other():
        seen.append(_samples.fft_level())
    t = threading.Thread(target=other)
    _samples.fft_level("generic")
    t.start(); t.join()
    assert seen == [widest]                                  # (another thread's calls are not capped)


def test_without_the_extension_numpy_does_it_all(monkeypatch):
    monkeypatch.setattr(fft, "_samples", None)
    assert not fft.available()
    assert fft.fits(1024) and fft.next_size(1001) == 1024            # (these are arithmetic)
    for dtype in (np.complex64, np.complex128):
        x = signal((3, 1024), dtype)
        real = x.real.copy()
        for norm in (None, "ortho", "forward"):
            close(fft.fft(x, 900, norm=norm), np.fft.fft(x.astype(np.complex128), 900, norm=norm), dtype)
            close(fft.ifft(x, axis=0, norm=norm), np.fft.ifft(x.astype(np.complex128), axis=0, norm=norm), dtype)
            close(fft.rfft(real, norm=norm), np.fft.rfft(real.astype(np.float64), norm=norm), dtype)
            close(fft.irfft(x[:, :513], norm=norm), np.fft.irfft(x[:, :513].astype(np.complex128), norm=norm), dtype)
        assert fft.fft(x).dtype == dtype
    out = np.empty((3, 1024), np.complex64)
    assert fft.fft(signal((3, 1024), np.complex64), out=out) is out
    with pytest.raises(ValueError):
        fft.fft(signal((3, 1024), np.complex64), out=np.empty((3, 1024), np.complex128))
    block = signal(20000, np.complex64)
    window = np.hanning(1024).astype(np.float32)
    got = fft.framed_psd(block, 1024, 500, window)
    want = np.abs(reference(block, 1024, 500, window)) ** 2
    assert np.linalg.norm(got - want) <= 1e-4 * np.linalg.norm(want)


def test_framed_db_is_ten_log_of_the_power():
    block = signal(20000, np.complex64)
    window = np.hanning(1024).astype(np.float32)
    power = fft.framed_psd(block, 1024, 500, window)
    db = fft.framed_psd(block, 1024, 500, window, output="db")
    assert db.dtype == np.float32 and db.shape == power.shape
    assert np.allclose(db, 10 * np.log10(power), atol=1e-3)
    scaled = fft.framed_psd(block, 1024, 500, window, output="db", scale=0.1)
    assert np.allclose(scaled, db - 20, atol=1e-3)                  # (the spectra a tenth: the power -20 dB)
    silence = fft.framed_psd(np.zeros(4096, np.complex64), 1024, output="db")
    assert np.all(silence == pytest.approx(-300.0, abs=0.01))       # (the floor, not -inf)
    assert fft.framed_psd(np.zeros(4096, np.complex64), 1024, output="db", floor=1e-10)[0, 0] == pytest.approx(-100.0, abs=0.01)
    out = np.empty_like(db)
    assert fft.framed_psd(block, 1024, 500, window, output="db", out=out) is out and np.array_equal(out, db)
    with pytest.raises(ValueError):
        fft.framed_psd(block, 1024, output="db", floor=0)
    # a length numpy does (the same dB)
    odd = fft.framed_psd(block, 1001, 500, output="db")
    assert np.allclose(odd, 10 * np.log10(fft.framed_psd(block, 1001, 500)), atol=1e-3)
