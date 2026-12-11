"""pysdrlib's FFT (src/pysdrlib/include/pysdrlib/fft): the DDC's, and shared with programs that compile it"""
from pathlib import Path

import numpy as np
import pytest

import pysdrlib
from pysdrlib.base.lib import _samples

# every size of the radices it has (2, 3, 4, 5, 8), those 8 doesn't divide evenly into blocks of eight, and big ones
SIZES = [n for n in range(8, 1000, 8) if _samples._fft_fits(n)] + [2880, 4096, 8192, 8640, 9216, 65536]


def signal(n, dtype):
    rng = np.random.default_rng(n)
    return (rng.standard_normal(n) + 1j * rng.standard_normal(n)).astype(dtype)


@pytest.mark.parametrize("dtype, tolerance", [(np.complex64, 5e-7), (np.complex128, 2e-15)])
@pytest.mark.parametrize("inverse", [False, True])
def test_matches_numpy(dtype, tolerance, inverse):
    for n in SIZES:
        x = signal(n, dtype)
        exact = x.astype(np.complex128)
        want = np.fft.ifft(exact) if inverse else np.fft.fft(exact)
        got = _samples._fft(x, inverse, 1 / n if inverse else 1.0)   # (it scales neither direction itself)
        assert got.dtype == dtype
        assert np.linalg.norm(got - want) <= tolerance * np.linalg.norm(want), n


@pytest.mark.parametrize("dtype", [np.complex64, np.complex128])
def test_builds_give_the_same_bits(monkeypatch, dtype):
    for n in SIZES:
        x = signal(n, dtype)
        out = []
        for simd in ("generic", "avx2"):   # (a CPU without AVX2 runs the first twice)
            monkeypatch.setenv("PYSDRLIB_SIMD", simd)
            out.append(_samples._fft(x).tobytes())
        assert out[0] == out[1], n


@pytest.mark.parametrize("dtype, tolerance", [(np.float32, 5e-7), (np.float64, 2e-15)])
def test_real_matches_numpy(monkeypatch, dtype, tolerance):
    for n in [2 * n for n in SIZES]:
        x = np.random.default_rng(n).standard_normal(n).astype(dtype)
        want = np.fft.rfft(x.astype(np.float64))
        out = []
        for simd in ("generic", "avx2"):
            monkeypatch.setenv("PYSDRLIB_SIMD", simd)
            out.append(_samples._rfft(x))
        assert out[0].tobytes() == out[1].tobytes(), n
        assert np.linalg.norm(out[0] - want) <= tolerance * np.linalg.norm(want), n


@pytest.mark.parametrize("fin, fout, real", [(64e6, 2e6, True), (64e6, 8e6, True), (7.2e6, 2.4e6, False),
                                             (10e6, 1e6, False), (2.4e6, 48e3, False)])
def test_ddc_agrees_with_and_without_avx2(monkeypatch, fin, fout, real):
    """The DDC runs this FFT with AVX2 and PFFFT without: the same output either way, to single precision"""
    x = signal(1 << 18, np.complex64)
    x = x.real.copy() if real else x
    out = []
    for simd in ("generic", "avx2"):
        monkeypatch.setenv("PYSDRLIB_SIMD", simd)
        ddc = _samples.Ddc(fin, fout, real)   # (chosen when it is made)
        ddc.shift = fout / 3
        out.append(ddc.process(x))
    assert len(out[0]) == len(out[1]) > 0
    assert np.linalg.norm(out[0] - out[1]) <= 2e-6 * np.linalg.norm(out[0])


def test_sizes():
    assert [n for n in range(1, 130) if _samples._fft_fits(n)] == [8, 16, 24, 32, 40, 48, 64, 72, 80, 96, 120, 128]
    with pytest.raises(ValueError):
        _samples._fft(np.zeros(56, np.complex64))   # (7 x 8)


def test_headers_are_where_get_include_says():
    fft = Path(pysdrlib.get_include()) / "pysdrlib" / "fft"
    assert sorted(p.name for p in fft.iterdir()) == ["fft.hpp", "kernel.inl", "table.hpp"]
