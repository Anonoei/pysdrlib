"""FileSink encodes a device's samples in C++ when they are all in range: the bytes are the ones numpy would write,
and anything out of range (or NaN) still goes the numpy way, clipped and counted, or refused"""
import numpy as np
import pytest

from pysdrlib.base import Formats
from pysdrlib.base.io import RangeError
from pysdrlib.file import FileSink

NATIVE = ("ci8", "ci16", "cu8", "cu16")


def signal(fmt, n=50_000, seed=0):
    """In range, with exact ties (k + 0.5 after scaling) and the ends of the range"""
    rng = np.random.default_rng(seed)
    fs, off = Formats[fmt].value.full_scale(), Formats[fmt].value.offset()
    lo, hi = Formats[fmt].limits()
    x = ((rng.uniform(lo + 0.5, hi - 0.5, 2 * n) - off) / fs).astype(np.float32)
    ties = (lo + 10 + np.arange(40) + 0.5).astype(np.float32)   # (k + 0.5: rounds to the even neighbour)
    ends = np.array([lo, hi, lo + 0.49, hi - 0.49], np.float32)
    x[:len(ties)] = (ties - off) / fs
    x[len(ties):len(ties) + 4] = (ends - off) / fs
    return x.view(np.complex64)


def write(path, fmt, x, native, **kw):
    """-> how many samples the sink clipped (native: as it chooses; else numpy's way). The samples alone, at `path`"""
    with FileSink(path, fmt, open=True, sigmf=False, **kw) as sink:
        if not native:
            sink._native = None
        sink.write(x)
        return sink.clipped


@pytest.mark.parametrize("fmt", NATIVE)
def test_the_same_bytes_as_numpy(tmp_path, fmt):
    x = signal(fmt)
    assert Formats[fmt].value is not None and Formats[fmt].native is not None
    for clip in (False, True):
        a, b = tmp_path / f"a{clip}", tmp_path / f"b{clip}"
        write(a, fmt, x, True, clip=clip)
        write(b, fmt, x, False, clip=clip)
        assert a.read_bytes() == b.read_bytes()


@pytest.mark.parametrize("fmt", NATIVE)
def test_out_of_range_is_clipped_and_counted_as_before(tmp_path, fmt):
    x = signal(fmt)
    x[100] = 1.5 + 0j
    x[101] = np.nan
    a, b = tmp_path / "a", tmp_path / "b"
    clipped = write(a, fmt, x, True, clip=True)
    clipped_numpy = write(b, fmt, x, False, clip=True)
    assert clipped == clipped_numpy == 2 and a.read_bytes() == b.read_bytes()
    with pytest.raises(RangeError):
        write(tmp_path / "c", fmt, x, True)


def test_other_formats_and_inputs_take_numpy(tmp_path):
    for fmt in ("cf32", "cf16", "ci32", "ci4", "i8"):
        assert Formats[fmt].native is None
    with FileSink(tmp_path / "x.ci8", "ci8", open=True, scale=False) as sink:
        assert sink._native is None   # (stored units: nothing to scale)
    x = signal("ci8").astype(np.complex128)   # (not a device's complex64: numpy, as always)
    a, b = tmp_path / "a", tmp_path / "b"
    write(a, "ci8", x, True)
    write(b, "ci8", x, False)
    assert a.read_bytes() == b.read_bytes()


@pytest.mark.parametrize("fmt", ["ci8", "ci16", "cu8", "cf32"])
def test_file_reads_what_numpy_would(tmp_path, fmt):
    from pysdrlib.file import File
    x = signal("ci16" if fmt == "cf32" else fmt)
    path = tmp_path / f"x.{fmt}"
    with FileSink(path, fmt, open=True, clip=True) as sink:
        sink.write(x)
    with File(path, fmt) as f:
        got = f.read(len(x))
    raw = Formats[fmt].read(open(path, "rb"), len(x))
    want = Formats[fmt].scale(raw)
    assert got.dtype == np.complex64 and np.array_equal(got.view(np.uint32), want.astype(np.complex64).view(np.uint32))
