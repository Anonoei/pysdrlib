"""Tests for pysdrlib.file.File"""
import copy
import io
import multiprocessing
import pickle
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
import pytest

import pysdrlib
from pysdrlib import err
from pysdrlib.base import Formats, convert
from pysdrlib.file import File, FileSink, sigmf

N = 100


def make_file(tmp_path, fmt="i16", values=None):
    values = list(range(N)) if values is None else values
    path = tmp_path / "samples.bin"
    with Path(path).open("wb") as f:
        Formats[fmt].write(f, values)
    return path


@pytest.fixture
def f(tmp_path):
    """File of int16 samples 0..99, opened."""
    file = File(scale=False)
    file.set_path(make_file(tmp_path))
    file.set_fmt("i16")
    file.open()
    yield file
    if file.f is not None:
        file.close()


def ints(arr):
    return arr.astype(np.int64).tolist()


class TestSetup:
    def test_max_samp_from_size_and_format(self, tmp_path):
        file = File(scale=False)
        file.set_path(make_file(tmp_path, "i16"))
        file.set_fmt("i16")
        assert file.max_samp == N

    def test_set_fmt_before_set_path(self, tmp_path):
        file = File(scale=False)
        file.set_fmt("f32")
        file.set_path(make_file(tmp_path, "f32"))
        assert file.max_samp == N

    def test_max_samp_follows_format_changes(self, tmp_path):
        file = File(scale=False)
        file.set_path(make_file(tmp_path, "i16"))
        file.set_fmt("i16")
        file.set_fmt("i8")
        assert file.max_samp == 2 * N

    def test_complex_and_4bit_use_whole_bytes(self, tmp_path):
        file = File(scale=False)
        file.set_path(make_file(tmp_path, "ci4", [1 + 2j] * 10))
        file.set_fmt("ci4")
        assert file.max_samp == 10  # one byte per I/Q pair
        file.set_fmt("i4")         # 4-bit: smallest unit is a byte, no divide by zero
        assert file.max_samp == 10

    def test_percent_without_path(self):
        assert File(scale=False).percent() == 0.0


class TestForward:
    def test_next_reads_in_order(self, f):
        assert ints(f.read(10)) == list(range(10))
        assert ints(f.read(5)) == list(range(10, 15))

    def test_cur_samp_counts_each_sample_once(self, f):
        f.read(10)
        assert f.cur_samp == 10
        f.read(5)
        assert f.cur_samp == 15

    def test_percent(self, f):
        f.read(25)
        assert f.percent() == 0.25

    def test_get_samples_uses_count(self, f):
        f.set_sample_count(7)
        assert ints(f.get_samples()) == list(range(7))
        assert ints(f.get_samples()) == list(range(7, 14))

    def test_read_exactly_to_end(self, f):
        f.read(N)
        assert f.cur_samp == N
        assert f.percent() == 1.0

    def test_a_read_past_the_end_returns_what_is_left(self, f):
        f.read(95)
        assert ints(f.read(6)) == list(range(95, N))
        assert len(f.read(6)) == 0 and f.cur_samp == N

    def test_read_from_a_start(self, f):
        assert ints(f.read(3, start=50)) == [50, 51, 52] and f.cur_samp == 53
        with pytest.raises(err.Overflow):
            f.read(3, start=N + 1)
        assert f.cur_samp == 53

    def test_underflow_on_truncated_file(self, tmp_path):
        path = make_file(tmp_path, "i8", list(range(10)))
        file = File(scale=False)
        file.set_path(path)
        file.set_fmt("i8")
        file.max_samp = 20  # lie about the size
        file.open()
        with pytest.raises(err.Underflow):
            file.read(15)
        file.close()

    def test_forward_yields_full_chunks(self, f):
        chunks = list(f.forward(30))
        assert [ints(c) for c in chunks] == [list(range(0, 30)), list(range(30, 60)), list(range(60, 90))]
        assert f.cur_samp == 90

    def test_call_is_forward(self, f):
        assert len(list(f(25))) == 4


class TestBackward:
    def test_prev_returns_samples_before_position(self, f):
        f.read(20)
        assert ints(f.prev(5)) == list(range(15, 20))
        assert f.cur_samp == 15

    def test_prev_then_next_is_consistent(self, f):
        f.read(20)
        f.prev(5)                       # now at 15
        assert ints(f.read(5)) == list(range(15, 20))
        assert f.cur_samp == 20

    def test_prev_leaves_file_position_at_cur_samp(self, f):
        f.read(30)
        f.prev(10)
        assert f.f.tell() == f.cur_samp * f.fmt.bytes

    def test_prev_before_start(self, f):
        f.read(5)
        with pytest.raises(err.Overflow):
            f.prev(6)
        assert f.cur_samp == 5

    def test_reverse_walks_back_to_start(self, f):
        f.read(N)
        chunks = list(f.reverse(40))
        assert [ints(c) for c in chunks] == [list(range(60, 100)), list(range(20, 60))]
        assert f.cur_samp == 20

    def test_forward_then_reverse_round_trip(self, f):
        forward = np.concatenate(list(f.forward(25)))
        backward = np.concatenate(list(f.reverse(25))[::-1])
        np.testing.assert_array_equal(forward, backward)


class TestPosition:
    def test_reset(self, f):
        f.read(40)
        f.reset()
        assert f.cur_samp == 0
        assert ints(f.read(3)) == [0, 1, 2]

    def test_seek(self, f):
        f.seek(50)
        assert f.cur_samp == 50
        assert ints(f.read(3)) == [50, 51, 52]

    def test_seek_out_of_range(self, f):
        for bad in (-1, N + 1):
            with pytest.raises(err.Overflow):
                f.seek(bad)

    @pytest.mark.parametrize("fmt,values", [
        ("i8", list(range(N))),
        ("i16", list(range(N))),
        ("i32", list(range(N))),
        ("f32", [float(i) for i in range(N)]),
        ("f64", [float(i) for i in range(N)]),
        ("ci4", [complex(i % 8, -(i % 8)) for i in range(N)]),
        ("ci8", [complex(i, -i) for i in range(N)]),
        ("cf32", [complex(i, -i) for i in range(N)]),
    ])
    def test_open_resumes_at_cur_samp_for_any_format(self, tmp_path, fmt, values):
        """Opening at a non-zero sample seeks to sample * bytes, not sample / bytes."""
        file = File(scale=False)
        file.set_path(make_file(tmp_path, fmt, values))
        file.set_fmt(fmt)
        file.cur_samp = 40
        file.open()
        out = file.read(4)
        file.close()
        np.testing.assert_allclose(out, np.array(values[40:44]))
        assert file.cur_samp == 44

    @pytest.mark.parametrize("fmt", ["i16", "cf32", "ci4"])
    def test_position_invariant(self, tmp_path, fmt):
        values = [complex(i % 8, 1) if fmt == "ci4" else (i if fmt == "i16" else complex(i, 1)) for i in range(N)]
        file = File(scale=False)
        file.set_path(make_file(tmp_path, fmt, values))
        file.set_fmt(fmt)
        file.open()
        for step in (file.read, file.read, file.prev, file.read):
            step(7)
            assert file.f.tell() == file.cur_samp * file.fmt.bytes
        file.close()


class TestOpenClose:
    def test_close_then_reopen(self, f):
        f.read(10)
        assert f.is_open
        f.close()
        assert not f.is_open
        f.open()
        assert ints(f.read(5)) == list(range(10, 15))  # resumes where it left off

    def test_double_open_and_close_do_not_break(self, f):
        f.open()   # warns, keeps the handle
        f.close()
        f.close()  # warns, no error
        assert f.f is None

    def test_context_manager(self, tmp_path):
        file = File(scale=False)
        file.set_path(make_file(tmp_path))
        file.set_fmt("i16")
        with file as opened:
            assert ints(opened.read(3)) == [0, 1, 2]
        assert file.f is None

    def test_reading_opens_the_file(self, tmp_path):
        file = File(scale=False)
        file.set_path(make_file(tmp_path))
        file.set_fmt("i16")
        assert ints(file.read(3)) == [0, 1, 2] and file.f is not None
        assert ints(file.prev(1)) == [2]
        file.close()
        assert ints(file.read(1)) == [2]   # where it was
        file.close()

    def test_reading_without_a_path_raises_not_open(self):
        with pytest.raises(err.NotOpen):
            File(scale=False).read(1)

    def test_a_format_nothing_names_is_unknown_format(self, tmp_path):
        path = tmp_path / "capture.bin"
        path.write_bytes(bytes(16))
        with pytest.raises(err.UnknownFormat, match="give the sample format"):
            File(path, scale=False)
        assert issubclass(err.UnknownFormat, ValueError)


class TestExtensions:
    @pytest.mark.parametrize("name, fmt", [("a.cfile", "cf32"), ("a.CF32", "cf32"), ("a.fc32", "cf32"), ("a.cs16", "ci16"),
                                           ("a.cs8", "ci8"), ("a.ci8", "ci8"), ("a.ci16", "ci16"), ("a.cu8", "cu8"), ("a.cf64", "cf64")])
    def test_format_from_extension(self, tmp_path, name, fmt):
        from pysdrlib import Formats
        path = tmp_path / name
        path.write_bytes(bytes(64))
        assert File(path, scale=False).fmt is Formats[fmt]
        assert File(path, "ci8", scale=False).fmt is Formats.ci8   # a given format wins

    def test_every_format_name_is_an_extension(self):
        from pysdrlib import Formats
        for fmt in Formats:
            assert Formats.from_extension(f"x.{fmt.name}") is fmt

    def test_unknown_extension_needs_a_format(self, tmp_path):
        path = tmp_path / "a.bin"
        path.write_bytes(bytes(8))
        with pytest.raises(ValueError, match="fmt"):
            File(path, scale=False)

    def test_sink_guesses_too(self, tmp_path):
        from pysdrlib import Formats
        from pysdrlib.file import FileSink
        assert FileSink(tmp_path / "x.cs16", scale=False).fmt is Formats.ci16
        assert FileSink(tmp_path / "x.bin", scale=False).fmt is Formats.cf32

    def test_errors_live_in_pysdrlib_err(self, tmp_path):
        path = tmp_path / "a.cf32"
        path.write_bytes(bytes(16))   # two samples
        with File(path, scale=False) as f:
            with pytest.raises(err.Overflow):
                f.seek(3)
            with pytest.raises(EOFError):
                f.prev(3)
            assert len(f.read(3)) == 2


def test_scaled_by_default(tmp_path):
    path = tmp_path / "x.cs16"
    with FileSink(path) as out:
        out.write(np.full(4, 0.5 - 0.25j, np.complex64))
    np.testing.assert_allclose(File(path).read(4), 0.5 - 0.25j, atol=1e-4)
    assert File(path, scale=False).read(1)[0] == pytest.approx(16384 - 8192j, abs=1)


class TestConvenience:
    def test_constructor_args(self, tmp_path):
        file = File(make_file(tmp_path), "i16", scale=False)
        assert file.max_samp == N and file.fmt is Formats.i16

    def test_the_last_block_is_short(self, f):
        f.seek(N - 3)
        assert ints(f.read(10)) == [N - 3, N - 2, N - 1]
        assert len(f.read(10)) == 0

    def test_forward_partial_yields_tail(self, f):
        sizes = [len(b) for b in f.forward(30, partial=True)]
        assert sizes == [30, 30, 30, 10]

    def test_forward_default_skips_tail(self, f):
        assert [len(b) for b in f.forward(30)] == [30, 30, 30]


class TestFileSink:
    def test_round_trip(self, tmp_path):
        from pysdrlib.file import FileSink
        path = tmp_path / "out.bin"
        with FileSink(path, "i16", scale=False) as s:
            s.write(np.arange(10))
            s.write(np.arange(10, 20))
            assert s.count == 20
        with File(path, "i16", scale=False) as r:
            assert ints(r.read(20)) == list(range(20))

    def test_complex_round_trip(self, tmp_path):
        from pysdrlib.file import FileSink
        path = tmp_path / "out.cf16"
        x = (np.arange(8) + 1j * np.arange(8)).astype(np.complex64)
        with FileSink(path, "cf16", scale=False) as s:
            s.write(x)
        with File(path, "cf16", scale=False) as r:
            assert np.array_equal(r.read(8), x)

    def test_truncates_unless_append(self, tmp_path):
        from pysdrlib.file import FileSink
        path = tmp_path / "out.bin"
        for append, expect in ((False, 5), (True, 10), (False, 5)):
            with FileSink(path, "i16", append=append, scale=False) as s:
                s.write(np.arange(5))
            assert File(path, "i16", scale=False).max_samp == expect

    def test_write_requires_open(self, tmp_path):
        from pysdrlib.file import FileSink
        with pytest.raises(err.NotOpen):
            FileSink(tmp_path / "x.bin", "i16", scale=False).write([1])


def test_percent_as_0_100(f):
    f.read(25)
    assert f.percent() == 0.25
    assert f.percent(fraction=False) == 25.0


def test_sink_open_on_construction_and_top_level_export(tmp_path):
    import pysdrlib
    s = pysdrlib.FileSink(tmp_path / "o.bin", "i16", open=True, scale=False)
    s.write([1, 2, 3])
    s.close()
    assert File(tmp_path / "o.bin", "i16", scale=False).max_samp == 3


class TestClip:
    def test_clips_and_warns_once_on_close(self, tmp_path):
        import logging

        from pysdrlib.file import FileSink
        path = tmp_path / "c.bin"
        x = np.array([1 + 2j, 40000 - 50000j, -3 + 0j, 0 + 33000j], dtype=np.complex64)
        s = FileSink(path, "ci16", clip=True, open=True, scale=False)
        records = []  # pysdrlib loggers are detached from the root logger, so listen on the sink's own
        class Grab(logging.Handler):
            def emit(self, record):
                records.append(record)
        s.log.addHandler(Grab(logging.WARNING))
        s.write(x)
        s.write(x[:1])
        assert not records  # nothing logged until close
        s.close()
        assert s.clipped == 2
        assert [r.getMessage() for r in records if "clipped" in r.getMessage()] == \
            [f"2 samples clipped writing {path}"]
        with File(path, "ci16", scale=False) as r:
            out = r.read(5)
        assert out.dtype == np.complex64
        assert out[1] == 32767 - 32768j and out[3] == 0 + 32767j and out[0] == 1 + 2j

    def test_real_integer_and_float_formats(self, tmp_path):
        from pysdrlib.file import FileSink
        with FileSink(tmp_path / "a.bin", "i8", clip=True, scale=False) as s:
            s.write([-500, 0, 500])
            assert s.clipped == 2
        with File(tmp_path / "a.bin", "i8", scale=False) as r:
            assert ints(r.read(3)) == [-128, 0, 127]
        with FileSink(tmp_path / "b.bin", "f32", clip=True, scale=False) as s:
            s.write([1e30])
            assert s.clipped == 0


class TestRangeChecks:
    def test_plain_integer_formats_raise_instead_of_wrapping(self, tmp_path):
        from pysdrlib.file import FileSink
        for fmt, bad in (("i16", [40000]), ("ci16", np.array([40000 + 0j], dtype=np.complex64)),
                         ("u8", [300]), ("i16", [np.nan]), ("i16", [np.inf])):
            with FileSink(tmp_path / "w.bin", fmt, scale=False) as s:
                with pytest.raises(ValueError):
                    s.write(bad)

    def test_in_range_and_float_formats_unchanged(self, tmp_path):
        from pysdrlib.file import FileSink
        with FileSink(tmp_path / "w.bin", "i16", scale=False) as s:
            s.write([-32768, 32767, 3.4])
        with FileSink(tmp_path / "f.bin", "f32", scale=False) as s:
            s.write([np.nan, np.inf, 1e30])
        with FileSink(tmp_path / "h.bin", "f16", scale=False) as s:
            s.write([np.nan, np.inf, 1.0])
            with pytest.raises(ValueError):
                s.write([70000.0])

    def test_clip_counts_nonfinite_and_stores_zero(self, tmp_path):
        from pysdrlib.file import FileSink
        with FileSink(tmp_path / "n.bin", "i16", clip=True, scale=False) as s:
            s.write(np.array([np.nan, np.inf, -np.inf, 3], dtype=np.float32))
            assert s.clipped == 3
        with File(tmp_path / "n.bin", "i16", scale=False) as r:
            assert ints(r.read(4)) == [0, 32767, -32768, 3]

    def test_rejects_non_1d(self, tmp_path):
        from pysdrlib.file import FileSink
        with FileSink(tmp_path / "m.bin", "i16", scale=False) as s:
            with pytest.raises(ValueError):
                s.write(np.zeros((2, 2)))
            assert s.count == 0


class TestNits:
    def test_failed_write_leaves_counters(self, tmp_path):
        from pysdrlib.file import FileSink
        with FileSink(tmp_path / "o.bin", "i4o", clip=True, scale=False) as s:
            with pytest.raises(ValueError):
                s.write([100, 0, 1])  # odd count: nibble packer raises
            assert s.clipped == 0 and s.count == 0

    def test_error_text(self, tmp_path):
        from pysdrlib.file import FileSink
        with pytest.raises(ValueError, match=r"^i16: values must be within \[-32768, 32767\]$"):
            Formats.i16.write(open(tmp_path / "a", "wb"), [40000])
        with FileSink(tmp_path / "b", "i16", scale=False) as s:
            with pytest.raises(ValueError, match=r"^i16: .*clip=True"):
                s.write([40000])


class TestScale:
    def test_scaled_samples_are_what_a_device_returns(self, tmp_path):
        path = tmp_path / "cap.ci8"
        with Path(path).open("wb") as f:
            Formats.ci8.write(f, [127 - 128j, 64 + 0j, 0 + 0j, -64 + 32j])
        with File(path, "ci8", scale=False) as raw:
            assert raw.read(4).tolist() == [127 - 128j, 64 + 0j, 0 + 0j, -64 + 32j]
        with File(path, "ci8", scale=True) as scaled:
            x = scaled.read(4)
        assert x.dtype == np.complex64
        np.testing.assert_allclose(x, [127 / 128 - 1j, 0.5, 0, -0.5 + 0.25j])

    def test_it_can_be_switched_on_later(self, tmp_path):
        path = tmp_path / "cap.i8"
        path.write_bytes(bytes([64, 64]))
        f = File(path, "i8", scale=False)
        f.open()
        assert f.read(1).tolist() == [64]
        f.scale = True
        assert f.read(1).tolist() == [0.5]
        f.close()


class TestPickle:
    @pytest.fixture
    def path(self, tmp_path):
        p = tmp_path / "x.cfile"
        np.arange(64, dtype=np.complex64).tofile(p)
        return p

    @pytest.mark.parametrize("protocol", range(pickle.HIGHEST_PROTOCOL + 1))
    def test_formats_members_load_as_themselves(self, protocol):
        for fmt in Formats:
            assert pickle.loads(pickle.dumps(fmt, protocol)) is fmt

    @pytest.mark.parametrize("protocol", range(pickle.HIGHEST_PROTOCOL + 1))
    def test_a_file_loads_closed_at_its_position(self, path, protocol):
        with File(path, "cf32", scale=False) as f:
            f.read(10)
            g = pickle.loads(pickle.dumps(f, protocol))
            assert g.fmt is Formats.cf32 and g.cur_samp == 10 and not g.is_open
            assert g.read(4).tolist() == f.read(4).tolist() == [10, 11, 12, 13]
            assert g.is_open
            g.close()

    def test_sigmf(self, tmp_path):
        with FileSink(tmp_path / "cap.sigmf", "cf32", rate=1e6, freq=100e6, scale=False) as s:
            s.write(np.arange(8, dtype=np.complex64))
        f = File(tmp_path / "cap.sigmf", scale=False)
        f.seek(2)
        g = pickle.loads(pickle.dumps(f))
        assert (g.rate, g.freq, g.meta) == (1e6, 100e6, f.meta)
        assert g.read(2).tolist() == [2, 3]
        g.close()

    @pytest.mark.parametrize("copier", [copy.copy, copy.deepcopy])
    def test_a_copy_has_its_own_handle_and_position(self, path, copier):
        with File(path, "cf32", scale=False) as f:
            f.read(10)
            g = copier(f)
            assert g.read(4).tolist() == [10, 11, 12, 13]
            assert g.f is not f.f
            g.close()
            assert f.read(2).tolist() == [10, 11]

    def test_a_missing_file_raises_at_the_first_read(self, path):
        with File(path, "cf32", scale=False) as f:
            data = pickle.dumps(f)
        path.unlink()
        g = pickle.loads(data)
        with pytest.raises(FileNotFoundError):
            g.read(1)

    def test_in_a_spawned_process(self, path, tmp_path):
        with File(path, "cf32", scale=False) as f:
            f.read(10)
            with ProcessPoolExecutor(1, mp_context=multiprocessing.get_context("spawn")) as pool:
                assert pool.submit(File.read, f, 4).result(timeout=60).tolist() == [10, 11, 12, 13]
                gone = File(path, "cf32", scale=False)
                gone.path = tmp_path / "gone.cfile"
                # The task's own error, and the pool survives it
                with pytest.raises(FileNotFoundError):
                    pool.submit(File.read, gone, 1).result(timeout=60)
                assert pool.submit(File.read, f, 1).result(timeout=60).tolist() == [10]


@pytest.mark.parametrize("fmt, data, stored", [
    ("ci32", np.array([1 - 1j, 0.5 + 0j], np.complex64), [2147483647, -2147483648, 1073741824, 0]),
    ("i32", np.array([1.0, -1.0], np.float32), [2147483647, -2147483648]),
    ("u32", np.array([1.0, -1.0], np.float32), [4294967295, 0]),
])
def test_32_bit_full_scale_saturates_instead_of_wrapping(tmp_path, fmt, data, stored):
    path = tmp_path / "a.bin"
    with FileSink(path, fmt, scale=True, clip=True) as out:
        out.write(data)
    assert np.fromfile(path, "<u4" if fmt == "u32" else "<i4").tolist() == stored and out.clipped == 1
    with FileSink(path, fmt, scale=True) as out:
        with pytest.raises(ValueError, match="clip=True"):
            out.write(data)


class TestSetPathAgain:
    def files(self, tmp_path):
        one, two = tmp_path / "one.cf32", tmp_path / "two.cs16"
        np.full(10, 1 + 1j, np.complex64).tofile(one)
        np.full(10, 5, np.int16).tofile(two)
        return one, two

    @pytest.mark.parametrize("opened", [False, True])
    def test_the_new_file_is_read_in_its_own_format_from_its_start(self, tmp_path, opened):
        one, two = self.files(tmp_path)
        file = File(one, scale=False)
        if opened:
            file.open()
        file.seek(3)
        file.set_path(two)
        assert (file.fmt, file.cur_samp, file.max_samp, file.is_open) == (Formats.ci16, 0, 5, opened)
        assert file.read(2).tolist() == [5 + 5j, 5 + 5j]

    def test_a_format_given_stays(self, tmp_path):
        one, two = self.files(tmp_path)
        file = File(one, "i16", scale=False)
        file.set_path(two)
        assert file.fmt is Formats.i16 and file.max_samp == 10

    def test_a_sigmf_recording_after_another(self, tmp_path):
        for name, fmt in (("m1", "cf32"), ("m2", "ci16")):
            with FileSink(tmp_path / f"{name}.sigmf", fmt, rate=1, scale=False) as out:
                out.write(np.full(8, 100, np.complex64))
        file = File(tmp_path / "m1.sigmf", scale=False)
        file.set_path(tmp_path / "m2.sigmf")
        assert file.fmt is Formats.ci16 and file.max_samp == 8 and file.read(8)[0] == 100

    def test_a_missing_file_leaves_the_old_one(self, tmp_path):
        one, _ = self.files(tmp_path)
        with File(one, scale=False) as file:
            with pytest.raises(FileNotFoundError):
                file.set_path(tmp_path / "none.cs16")
            assert file.path == one and file.fmt is Formats.cf32 and file.read(1)[0] == 1 + 1j

    def test_an_unknown_format_is_asked_for(self, tmp_path):
        one, _ = self.files(tmp_path)
        other = tmp_path / "other.bin"
        other.write_bytes(bytes(16))
        with File(one, scale=False) as file:
            file.set_path(other)
            assert file.fmt is None and file.max_samp == 0
            with pytest.raises(err.UnknownFormat):
                file.read(1)
            file.set_fmt("cf32")
            assert file.read(2).tolist() == [0j, 0j]


def raw_of(name):
    """Bytes of `name` samples: every 16-bit value, or finite floats of many sizes"""
    fmt = Formats[name]
    if not fmt.integer:
        x = (np.random.default_rng(1).standard_normal(20_000) * 10.0 ** np.arange(-4, 4).repeat(2500))
        x = x.astype(np.float32).view(np.complex64)
        out = io.BytesIO()
        fmt.write(out, x)
        return out.getvalue()
    return np.arange(65536, dtype="<u2").repeat(2).tobytes()


@pytest.mark.parametrize("name", [n for n in convert.NAMES if Formats[n].is_complex])
@pytest.mark.parametrize("gain", [None, 3.7])
def test_decoded_samples_are_what_the_format_reads_and_scales(tmp_path, name, gain):
    fmt, raw = Formats[name], raw_of(name)
    path = tmp_path / "a.bin"
    path.write_bytes(raw)
    expected = fmt.scale(fmt.read(io.BytesIO(raw), -1))
    if gain is not None:
        expected = expected / expected.real.dtype.type(gain)
    f = File(path, name)
    if gain is not None:
        f.meta = sigmf.Meta(f.fmt, raw={"global": {"pysdrlib:gain": gain}})
    got = f.read(f.max_samp)
    assert got.dtype == expected.dtype and got.flags.writeable
    assert got.tobytes() == expected.tobytes()


def test_the_frequency_at_a_sample_is_the_last_one_said():
    meta = sigmf.Meta(Formats.cf32, captures=[(0, None), (10, 1.0), (20, None), (30, 3.0), (30, None)])
    assert [meta.freq_at(s) for s in (0, 9, 10, 25, 30, 99)] == [None, None, 1.0, 1.0, 3.0, 3.0]
    assert sigmf.Meta(Formats.cf32).freq_at(5) is None


@pytest.mark.parametrize("name, sigmf_", [("cf32", False), ("cf16", None)])
def test_samples_written_alone_are_not_read_by_the_old_metadata(tmp_path, name, sigmf_):
    path, x = tmp_path / "a.bin", np.full(100, 0.5 + 0.25j, np.complex64)
    with FileSink(path, "ci16", rate=2e6) as out:
        out.write(x)
    with FileSink(path, name, sigmf=sigmf_) as out:
        out.write(x)
    assert not (tmp_path / "a.bin.sigmf-meta").exists()
    f = File(path, name)
    assert f.rate is None and np.allclose(f.read(100), x)


def test_metadata_another_program_wrote_stays(tmp_path):
    meta = tmp_path / "a.bin.sigmf-meta"
    meta.write_text('{"global": {"core:datatype": "cf32_le", "core:dataset": "a.bin"}}')
    with FileSink(tmp_path / "a.bin", "cf32", sigmf=False) as out:
        out.write(np.zeros(4, np.complex64))
    assert meta.exists()


@pytest.mark.parametrize("text", ["[1]", '{"global": 3}'])
def test_metadata_that_is_not_an_object_is_a_value_error(tmp_path, text):
    (tmp_path / "a.sigmf-meta").write_text(text)
    (tmp_path / "a.sigmf-data").write_bytes(bytes(8))
    with pytest.raises(ValueError, match="not SigMF metadata"):
        File(tmp_path / "a.sigmf")


def test_a_replay_rate_below_zero_is_refused(tmp_path):
    path = make_file(tmp_path, "cf32", np.zeros(10, np.complex64))
    with pytest.raises(ValueError, match="above 0"):
        pysdrlib.open("file", path=path, fmt="cf32", rate=-5)
