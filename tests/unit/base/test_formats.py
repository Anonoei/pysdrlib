"""Tests for the Formats enum and its functionality."""
import io as _io

import numpy as np
import pytest

import pysdrlib
from pysdrlib import Formats
from pysdrlib.base import formats


def _to_buff(data: bytes):
    """Helper to create a BytesIO from bytes."""
    return _io.BytesIO(data)


class TestFormats:
    """Test the Formats enum and its functionality."""

    def test_formats_enum_exists(self):
        """Test that all expected formats are defined."""
        # Check integer formats
        assert hasattr(formats.Formats, 'u8')
        assert hasattr(formats.Formats, 'u16')
        assert hasattr(formats.Formats, 'u32')
        assert hasattr(formats.Formats, 'i4')
        assert hasattr(formats.Formats, 'i8')
        assert hasattr(formats.Formats, 'i16')
        assert hasattr(formats.Formats, 'i32')
        assert hasattr(formats.Formats, 'i4o')
        assert hasattr(formats.Formats, 'i8o')
        assert hasattr(formats.Formats, 'i16o')

        # Check float formats
        assert hasattr(formats.Formats, 'f16')
        assert hasattr(formats.Formats, 'f32')
        assert hasattr(formats.Formats, 'f64')

        # Check complex formats
        assert hasattr(formats.Formats, 'ci4')
        assert hasattr(formats.Formats, 'ci8')
        assert hasattr(formats.Formats, 'ci16')
        assert hasattr(formats.Formats, 'cf16')
        assert hasattr(formats.Formats, 'cf32')
        assert hasattr(formats.Formats, 'cf64')

    def test_formats_get(self):
        """Test getting formats by name."""
        u8 = formats.Formats.get('u8')
        assert u8 == formats.Formats.u8

        f32 = formats.Formats.get('f32')
        assert f32 == formats.Formats.f32

        # Test invalid format
        try:
            formats.Formats.get('invalid')
            assert False, "Should raise KeyError"
        except KeyError:
            pass

    def test_formats_ls(self):
        """Test listing all formats."""
        fmts = formats.Formats.ls()
        assert len(fmts) > 0
        assert 'u8' in fmts
        assert 'f32' in fmts
        assert 'cf16' in fmts

    def test_formats_bits(self):
        """Test getting bits property."""
        u8 = formats.Formats.u8
        assert u8.bits == 8

        u16 = formats.Formats.u16
        assert u16.bits == 16

        f32 = formats.Formats.f32
        assert f32.bits == 32

        cf32 = formats.Formats.cf32
        assert cf32.bits == 32   # per value (I or Q), as in SigMF

    def test_formats_bytes(self):
        """Test getting bytes property."""
        u8 = formats.Formats.u8
        assert u8.bytes == 1

        u16 = formats.Formats.u16
        assert u16.bytes == 2

        f32 = formats.Formats.f32
        assert f32.bytes == 4

        cf32 = formats.Formats.cf32
        assert cf32.bytes == 8

    def test_formats_is_complex(self):
        """Test is_complex property."""
        # Non-complex formats
        assert not formats.Formats.u8.is_complex
        assert not formats.Formats.f32.is_complex

        # Complex formats
        assert formats.Formats.cf16.is_complex
        assert formats.Formats.cf32.is_complex
        assert formats.Formats.ci8.is_complex

    def test_formats_read_write(self):
        """Test read/write methods."""
        # Test writing and reading uint8
        data = _io.BytesIO()
        test_values = [0, 1, 127, 128, 255]

        formats.Formats.u8.write(data, test_values)
        data.seek(0)

        result = formats.Formats.u8.read(data, len(test_values))
        assert result.tolist() == test_values

        # Test writing and reading float32
        data = _io.BytesIO()
        test_values = [0.0, 1.5, 3.14, -2.7]

        formats.Formats.f32.write(data, test_values)
        data.seek(0)

        result = formats.Formats.f32.read(data, len(test_values))
        for expected, actual in zip(test_values, result):
            # Use approximate comparison for floats
            assert abs(expected - actual) < 1e-6

    def test_formats_write_complex(self):
        """Test writing and reading complex formats."""
        # Test complex float32
        data = _io.BytesIO()
        test_values = [1+2j, 3+4j, -5-6j]

        formats.Formats.cf16.write(data, test_values)
        data.seek(0)

        result = formats.Formats.cf16.read(data, len(test_values))
        for expected, actual in zip(test_values, result):
            # Use approximate comparison for complex numbers
            assert abs(expected - actual) < 1e-6

    def test_bits_are_per_value_and_bytes_per_element(self):
        """SigMF-style: the bits of one value (I or Q); bytes of a whole element (a complex sample)"""
        for fmt in formats.Formats:
            assert fmt.bytes == max(1, fmt.bits * (2 if fmt.is_complex else 1) // 8), fmt.name
        assert (formats.Formats.cf32.bits, formats.Formats.cf32.bytes) == (32, 8)
        assert (formats.Formats.ci4.bits, formats.Formats.ci4.bytes) == (4, 1)

    def test_ls_matches_enum(self):
        assert formats.Formats.ls() == [f.name for f in formats.Formats]
        assert len(set(formats.Formats.ls())) == len(formats.Formats)  # no aliased members


# name -> (values that must survive a write/read round trip, expected dtype kind)
ROUND_TRIP = {
    "u8":   ([0, 1, 127, 128, 255], "u"),
    "u16":  ([0, 1, 32768, 65535], "u"),
    "u32":  ([0, 1, 2**31, 2**32 - 1], "u"),
    "i4":   ([-8, -1, 0, 7], "i"),
    "i8":   ([-128, -1, 0, 1, 127], "i"),
    "i16":  ([-32768, -1, 0, 1, 32767], "i"),
    "i32":  ([-2**31, -1, 0, 1, 2**31 - 1], "i"),
    "i4o":   ([-7, -1, 0, 7], "i"),
    "i8o":   ([-127, -1, 0, 1, 127], "i"),
    "i16o":  ([-32767, -1, 0, 1, 32767], "i"),
    "f16":   ([0.0, 1.5, -2.25, 100.0], "f"),
    "f32":   ([0.0, 1.5, 3.14, -2.7, 1e10], "f"),
    "f64":   ([0.0, 1.5, 3.141592653589793, -2.7e-300], "f"),
    "ci4":  ([1 + 2j, -8 - 7j, 7 + 0j, 0 - 1j], "c"),
    "ci8": ([1 + 2j, -128 - 127j, 127 + 0j], "c"),
    "ci16": ([1 + 2j, -32768 - 1j, 32767 + 0j], "c"),
    "cf16":  ([1 + 2j, 3 + 4j, -5 - 6j], "c"),
    "cf32":  ([1.5 + 2.5j, 3.14 - 4j, -5e10 + 6j], "c"),
    "cf64": ([1.5 + 2.5j, 3.141592653589793 - 4j], "c"),
    "ci32": ([1 + 2j, -2**24 + 0j, 2**24 - 1j], "c"),
    "cu8":  ([0 + 255j, 128 + 127j], "c"),
    "cu16": ([0 + 65535j, 1 + 2j], "c"),
    "cu32": ([0 + 2**31 * 1j, 1 + 2j], "c"),
}
ROUND_TRIP.update({f"{name}_be": case for name, case in ROUND_TRIP.items()   # big-endian: the same values
                   if f"{name}_be" in formats.Formats.__members__})


class TestRoundTrip:
    def test_every_format_is_covered(self):
        assert set(ROUND_TRIP) == set(formats.Formats.ls())

    @staticmethod
    def _tol(name):
        return {"f16": 1e-3, "f32": 1e-6, "cf32": 1e-6}.get(name.removesuffix("_be"), 0)

    def _roundtrip(self, name, values, count=None):
        fmt = formats.Formats[name]
        buf = _io.BytesIO()
        fmt.write(buf, values)
        raw = buf.getvalue()
        buf.seek(0)
        return fmt, raw, fmt.read(buf, len(values) if count is None else count)

    def test_roundtrip(self):
        for name, (values, kind) in ROUND_TRIP.items():
            fmt, _, result = self._roundtrip(name, values)
            assert result.dtype.kind == kind, name
            assert len(result) == len(values), name
            tol = self._tol(name)
            for expected, actual in zip(values, result):
                assert abs(expected - actual) <= tol * max(1, abs(expected)), (name, expected, actual)

    def test_written_size(self):
        """Bytes written == samples * bits / 8 (4-bit packs two per byte, always a whole number)."""
        for name, (values, _) in ROUND_TRIP.items():
            fmt, raw, _ = self._roundtrip(name, values)
            assert len(raw) * 8 == len(values) * fmt.bits * (2 if fmt.is_complex else 1), name

    def test_read_all_with_negative_count(self):
        for name, (values, _) in ROUND_TRIP.items():
            fmt, raw, _ = self._roundtrip(name, values)
            result = fmt.read(_io.BytesIO(raw), -1)
            assert len(result) == len(values), name

    def test_read_partial_count(self):
        for name, (values, _) in ROUND_TRIP.items():
            fmt, raw, _ = self._roundtrip(name, values)
            result = fmt.read(_io.BytesIO(raw), 2)
            assert len(result) == 2, name

    def test_sequential_reads_continue(self):
        """Two reads from one stream return consecutive samples."""
        values = [1, 2, 3, 4, 5, 6]
        for name in ("u8", "i16", "f32", "i4", "i4o", "i8o"):
            buf = _io.BytesIO()
            formats.Formats[name].write(buf, values)
            buf.seek(0)
            fmt = formats.Formats[name]
            assert fmt.read(buf, 2).tolist() == values[:2], name  # even: stays byte aligned for 4-bit
            assert fmt.read(buf, 4).tolist() == values[2:], name

    def test_4bit_requires_whole_iq_pairs(self):
        """4-bit samples are I/Q components (one pair per byte): odd counts are an error,
        never a silently dropped nibble."""
        for name in ("i4", "i4o"):
            fmt = formats.Formats[name]
            with pytest.raises(ValueError):
                fmt.write(_io.BytesIO(), [1, 2, 3])
            with pytest.raises(ValueError):
                fmt.read(_io.BytesIO(b"\x12\x34"), 3)

    def test_ci8t_reads_any_sample_count_without_losing_data(self):
        """Complex int8 (two int4) is byte aligned, so any sample count works and streams cleanly."""
        buf = _io.BytesIO()
        iq = [1 + 2j, 3 - 4j, -5 + 6j, 7 - 8j, -1 + 0j]
        formats.Formats.ci4.write(buf, iq)
        assert len(buf.getvalue()) == len(iq)  # 1 byte per complex sample
        buf.seek(0)
        assert formats.Formats.ci4.read(buf, 3).tolist() == iq[:3]
        assert formats.Formats.ci4.read(buf, 2).tolist() == iq[3:]

    def test_4bit_bytes_is_one(self):
        assert formats.Formats.i4.bytes == formats.Formats.i4o.bytes == formats.Formats.ci4.bytes == 1
        assert formats.Formats.i4.bits == 4

    def test_accepts_numpy_and_lists(self):
        for data in ([1, 2, 3], (1, 2, 3), np.array([1, 2, 3], dtype=np.int8)):
            buf = _io.BytesIO()
            formats.Formats.i8.write(buf, data)
            assert buf.getvalue() == bytes([1, 2, 3])

    def test_little_endian_on_disk(self):
        buf = _io.BytesIO()
        formats.Formats.u16.write(buf, [0x0102])
        assert buf.getvalue() == b"\x02\x01"
        buf = _io.BytesIO()
        formats.Formats.f32.write(buf, [1.0])
        assert buf.getvalue() == b"\x00\x00\x80\x3f"

    def test_complex_is_interleaved_iq(self):
        buf = _io.BytesIO()
        formats.Formats.ci8.write(buf, [1 + 2j, 3 + 4j])
        assert buf.getvalue() == bytes([1, 2, 3, 4])

    def test_complex_read_dtypes(self):
        """Complex reads give complex64, except cf64 which keeps double precision."""
        for name, (values, _) in ROUND_TRIP.items():
            if name.startswith("c"):
                _, _, result = self._roundtrip(name, values)
                assert result.dtype == (np.complex128 if name.startswith("cf64") else np.complex64), name

    def test_integer_formats_round_floats(self):
        buf = _io.BytesIO()
        formats.Formats.i8.write(buf, [1.4, 1.6, -1.6])
        assert list(buf.getvalue()) == [1, 2, 254]  # 1, 2, -2

    def test_4bit_out_of_range_rejected(self):
        for name, bad in (("i4", [8]), ("i4", [-9]), ("i4o", [-8]), ("i8o", [-128]), ("i16o", [-32768])):
            with pytest.raises(ValueError):
                formats.Formats[name].write(_io.BytesIO(), bad)

    def test_empty(self):
        for name in ROUND_TRIP:
            buf = _io.BytesIO()
            formats.Formats[name].write(buf, [])
            assert buf.getvalue() == b""
            assert len(formats.Formats[name].read(_io.BytesIO(b""), -1)) == 0


class TestScale:
    """full_scale / scale: what a format's values mean as a device's +-1 samples"""
    @pytest.mark.parametrize("name,full", [
        ("i8", 128), ("i16", 32768), ("ci8", 128), ("ci16", 32768), ("ci4", 8), ("i4", 8), ("i8o", 128),
        ("u8", 127.5), ("u16", 32767.5), ("cu8", 127.5), ("f32", 1), ("f64", 1), ("cf32", 1), ("cf16", 1), ("cf64", 1),
    ])
    def test_full_scale(self, name, full):
        assert formats.Formats[name].full_scale == full

    def test_a_signed_integer_maps_its_extremes_to_plus_minus_one(self):
        x = np.array([127 - 128j, 0, -64 + 64j], dtype=np.complex64)
        y = formats.Formats.ci8.scale(x)
        assert y.dtype == np.complex64
        np.testing.assert_allclose(y, [127 / 128 - 1j, 0, -0.5 + 0.5j])

    def test_an_unsigned_integer_is_centred_first(self):
        y = formats.Formats.u8.scale(np.array([0, 255, 127], dtype=np.uint8))
        assert y.dtype == np.float32
        np.testing.assert_allclose(y, [-1, 1, -0.5 / 127.5])

    def test_floats_keep_their_values_and_precision(self):
        assert formats.Formats.f32.scale(np.array([0.25], np.float32)).tolist() == [0.25]
        assert formats.Formats.cf32.scale(np.array([1 + 2j], np.complex64)).dtype == np.complex64
        assert formats.Formats.cf64.scale(np.array([1 + 2j])).dtype == np.complex128
        assert formats.Formats.f64.scale(np.array([0.5])).dtype == np.float64

    def test_scale_inverts_a_device_conversion(self):
        """A file of what a device delivered, scaled, is what the device's own conversion gives"""
        from pysdrlib.base import convert
        raw = np.array([[100, -100], [-128, 127]], dtype=np.int8)
        stored = np.frombuffer(raw.tobytes(), dtype=np.int8).astype(np.float32).view(np.complex64)
        np.testing.assert_allclose(formats.Formats.ci8.scale(stored), convert.INT8.to_complex64(raw))

    def test_writing_complex64_does_not_widen_it(self):
        """cf32 on disk is the array's own bytes, with no double-precision copy in between"""
        x = (np.arange(8) + 1j * np.arange(8)).astype(np.complex64)
        buf = _io.BytesIO()
        formats.Formats.cf32.write(buf, x)
        assert buf.getvalue() == x.tobytes()

def test_unscale_is_the_inverse_of_scale(tmp_path):
    import numpy as np

    from pysdrlib import File, FileSink
    x = (0.5 * np.exp(2j * np.pi * np.arange(256) / 16)).astype(np.complex64)
    for name in ("ci8", "ci16", "cu8", "cu16", "cf32", "cf16"):
        fmt = formats.Formats.get(name)
        assert np.allclose(fmt.scale(fmt.unscale(x)), x, atol=1e-6), name
        with FileSink(tmp_path / name, name, scale=True) as out:
            out.write(x)
        with File(tmp_path / name, name, scale=True) as f:
            assert np.allclose(f.read(256), x, atol=1.5 / fmt.full_scale + 1e-3), name


def test_big_endian_formats_round_trip_and_match_numpy(tmp_path):
    import io as _io

    import numpy as np
    rng = np.random.default_rng(1)
    for name, le in [("u16_be", "u16"), ("i32_be", "i32"), ("f16_be", "f16"), ("f64_be", "f64"), ("ci16_be", "ci16"),
                     ("cu16_be", "cu16"), ("cf32_be", "cf32"), ("cf64_be", "cf64")]:
        fmt, little = formats.Formats.get(name), formats.Formats.get(le)
        assert fmt.value.big and fmt.bits == little.bits and fmt.bytes == little.bytes and name in formats.Formats.__members__
        lo, hi = little.value.limits() or (-1e6, 1e6)
        vals = rng.uniform(max(lo, -1000), min(hi, 1000), 64).round()
        data = vals[0::2] + 1j * vals[1::2] if little.is_complex else vals
        a, b = _io.BytesIO(), _io.BytesIO()
        fmt.write(a, data)
        little.write(b, data)
        swapped = np.frombuffer(b.getvalue(), little.value.dtype).byteswap().tobytes()
        assert a.getvalue() == swapped, name   # the same values, the other byte order
        a.seek(0)
        got = fmt.read(a, -1)
        assert got.dtype.isnative and np.array_equal(got, little.read(_io.BytesIO(b.getvalue()), -1)), name
    for bad in ("i8", "ci8", "i16o"):
        assert f"{bad}_be" not in formats.Formats.__members__


class TestFullScale32:
    """float32 can't hold 2^31 - 1 (or 2^32 - 1): it rounds up, one past the largest value, which must not wrap"""
    @pytest.mark.parametrize("fmt, data", [
        ("ci32", np.array([1 + 0j], np.complex64) * np.float32(2**31)),
        ("i32", np.array([2**31], np.float32)),
        ("u32", np.array([2**32], np.float32)),
        ("i32_be", np.array([2**31], np.float32)),
    ])
    def test_one_past_the_top_is_refused(self, fmt, data):
        buf = _io.BytesIO()
        with pytest.raises(ValueError, match="within"):
            formats.Formats[fmt].write(buf, data)
        assert buf.getvalue() == b""

    def test_the_exact_limits_are_written(self):
        buf = _io.BytesIO()
        formats.Formats.ci32.write(buf, np.array([2147483647 - 2147483648j]))   # complex128 holds them
        assert np.frombuffer(buf.getvalue(), "<i4").tolist() == [2147483647, -2147483648]


def test_dtypes_and_converters():
    assert Formats.ci16.dtype == np.dtype("<i2") and Formats.cf32_be.dtype == np.dtype(">f4") and Formats.ci4.dtype is None
    assert pysdrlib.sample_format("ci8") == pysdrlib.SampleFormat("int", 8, 8)
