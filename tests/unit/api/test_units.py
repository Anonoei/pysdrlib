"""pysdrlib.units: quantities as people write them"""
import argparse

import pytest

from pysdrlib import units


@pytest.mark.parametrize("function, text, value", [
    *[(units.parse_hz, t, v) for t, v in (
        ("100M", 100e6), ("1200.36M", 1_200_360_000), ("250k", 250e3), ("250K", 250e3), ("2.4G", 2.4e9),
        ("433.92e6", 433.92e6), ("1e3k", 1e6), (".5M", 5e5), ("-3k", -3000), ("10_000", 10_000), (" 100 MHz ", 100e6),
        ("250khz", 250e3), ("100Hz", 100), (16, 16))],
    (units.parse_count, "1.5k", 1500), (units.parse_count, "1M", 1_000_000),
    *[(units.parse_time, t, v) for t, v in (
        ("10", 10), ("500ms", 0.5), ("30s", 30), ("5min", 300), ("5m", 300), ("2h", 7200), ("10us", 1e-5), ("1.5 S", 1.5), (2, 2))],
    *[(units.parse_size, t, v) for t, v in (
        ("4096", 4096), ("500MB", 500_000_000), ("500mb", 500_000_000), ("2G", 2_000_000_000), ("2M", 2_000_000),
        ("1kB", 1000), ("512MiB", 512 * 2**20), ("1.5GiB", 3 * 2**29), (100, 100))],
    (units.parse_db, "20", 20), (units.parse_db, "-3 dB", -3), (units.parse_db, "6db", 6),
])
def test_parse(function, text, value):
    assert function(text) == pytest.approx(value, rel=1e-15)


@pytest.mark.parametrize("function, text", [
    *[(units.parse_hz, t) for t in ("", "M", "100m", "100 mhz x", "100Mfoo", "1.2.3M", "fast", "inf", "nan", "1,5M",
                                    "1e999", None, True, float("nan"))],
    (units.parse_count, "1.5"), (units.parse_count, "-1"), (units.parse_count, "1MHz"),
    (units.parse_time, "-1"), (units.parse_time, "1day"),
    (units.parse_size, "5m"), (units.parse_size, "5MBps"), (units.parse_size, -1),
    (units.parse_db, "20dBm"), (units.parse_db, "k"), (units.parse_hz, "1e1000000"), (units.parse_time, "1e1000000h"),
])
def test_parse_refuses(function, text):
    with pytest.raises(ValueError, match="expected"):
        function(text)


def test_argparse_says_what_was_expected(capsys):
    parser = argparse.ArgumentParser()
    parser.add_argument("-t", type=units.parse_time)
    assert parser.parse_args(["-t", "2min"]).t == 120
    with pytest.raises(SystemExit):
        parser.parse_args(["-t", "5w"])
    assert "expected a time such as" in capsys.readouterr().err


@pytest.mark.parametrize("value, text", [
    (433.92e6, "433.92 MHz"), (1000, "1 kHz"), (1_200_360_001, "1.200360001 GHz"), (-2500, "-2.5 kHz"), (0, "0 Hz"),
])
def test_format_and_back(value, text):
    assert units.format(value, "Hz") == text
    assert units.parse_hz(text) == pytest.approx(value, rel=1e-12)


@pytest.mark.parametrize("value, kwargs, text", [
    (751123456.789, {"precision": 3}, "751.123 MHz"), (100e6, {"precision": 3}, "100.000 MHz"),
    (999999.9, {"precision": 0}, "1 MHz"), (-999999.9, {"precision": 0}, "-1 MHz"), (999.96, {"precision": 1}, "1.0 kHz"),
    (999999.9, {}, "999.9999 kHz"), (12.5, {"precision": 2}, "12.50 Hz"),
    (3672.123e6, {"precision": 3, "prefix": "M"}, "3672.123 MHz"), (3672.123e6, {"prefix": "M"}, "3672.123 MHz"),
    (250e3, {"precision": 3, "prefix": "M"}, "0.250 MHz"), (3672.123e6, {"prefix": ""}, "3672123000 Hz"),
    (2500, {"prefix": "K"}, "2.5 kHz"), (2.5e6, {"prefix": "k"}, "2500 kHz"), (5e8, {"prefix": "G"}, "0.5 GHz"),
])
def test_format_precision_and_prefix(value, kwargs, text):
    assert units.format(value, "Hz", **kwargs) == text


def test_format_without_a_unit_or_with_an_unknown_prefix():
    assert units.format(250e3, precision=1) == "250.0 k" and units.format(5, prefix="") == "5"
    with pytest.raises(ValueError, match="prefix"):
        units.format(1, "Hz", prefix="T")


@pytest.mark.parametrize("value, unit, kwargs, text", [
    (0.0125, "s", {}, "12.5 ms"), (2.5e-5, "s", {}, "25 µs"), (-3e-9, "s", {}, "-3 ns"), (1e-12, "s", {}, "0.001 ns"),
    (0.9999999, "s", {"precision": 0}, "1 s"), (0.0009999999, "s", {"precision": 1}, "1.0 ms"),
    (0.9999999999999999, "s", {}, "1 s"), (999999999.9999999, "Hz", {}, "1 GHz"),
    (0, "s", {}, "0 s"), (0.5, "", {}, "0.5"), (0.5, "dB", {}, "0.5 dB"), (0.5, "B/s", {}, "0.5 B/s"),
    (0.5, "ppm", {}, "0.5 ppm"), (2.5e-5, "s", {"prefix": "m"}, "0.025 ms"), (2.5e-5, "s", {"prefix": "u"}, "25 µs"),
    (-0.0, "Hz", {"sign": True}, "+0 Hz"), (-0.0, "Hz", {}, "0 Hz"),
    (12500, "Hz", {"sign": True}, "+12.5 kHz"), (-12500, "Hz", {"sign": True}, "-12.5 kHz"),
    (100e6, "", {"compact": True, "precision": 3}, "100M"), (1234567, "Hz", {"compact": True, "precision": 3}, "1.235MHz"),
    (100, "", {"compact": True}, "100"), (0, "", {"compact": True, "precision": 3}, "0"),
])
def test_format_small_signed_and_compact(value, unit, kwargs, text):
    assert units.format(value, unit, **kwargs) == text


def test_small_times_read_back():
    for seconds in (0.0125, 2.5e-5, 3e-9):
        assert units.parse_time(units.format(seconds, "s")) == pytest.approx(seconds, rel=1e-12)


@pytest.mark.parametrize("function, text, value", [
    (units.parse_hz, "500 mHz", 0.5), (units.parse_hz, "100mHz", 0.1), (units.parse_hz, "25 uHz", 25e-6), (units.parse_hz, "25µHz", 25e-6),
    (units.parse_hz, "-3 nHz", -3e-9), (units.parse_hz, "100 MHz", 100e6),
    (units.parse_time, "25 us", 25e-6), (units.parse_time, "25 µs", 25e-6), (units.parse_time, "25 μs", 25e-6),
])
def test_parse_small(function, text, value):
    assert function(text) == pytest.approx(value, rel=1e-15)


@pytest.mark.parametrize("function, text", [
    (units.parse_hz, "100m"), (units.parse_hz, "100mhz"), (units.parse_hz, "5u"), (units.parse_size, "5 uB"),
    (units.parse_db, "3 mdB"), (units.parse_count, "5m"),
])
def test_small_prefixes_need_their_unit(function, text):
    with pytest.raises(units.UnitError):
        function(text)


@pytest.mark.parametrize("text, value", [
    ("10 MB/s", 10e6), ("10MBps", 10e6), ("80 Mbps", 10e6), ("80Mb/s", 10e6), ("80 Mbit/s", 10e6), ("8 kb/s", 1000),
    ("1 MiB/s", 2**20), ("8 Mibps", 2**20), ("1.5 GiBps", 1.5 * 2**30), ("10M", 10e6), ("500 B/s", 500), (100, 100),
])
def test_parse_rate(text, value):
    assert units.parse_rate(text) == value


@pytest.mark.parametrize("function, text", [
    *[(units.parse_rate, t) for t in ("10 MB", "10 mB/s", "10 MBPS", "10 Mi", "-1 MB/s", "10 Hz")],
    *[(units.parse_size, t) for t in ("5 Mb", "5Gb", "5 Kb", "5 Mib", "5 MB/s", "5 Mbps")],
])
def test_bits_are_not_bytes(function, text):
    with pytest.raises(units.UnitError):
        function(text)


@pytest.mark.parametrize("unit", ["B", "b", "B/s", "b/s", "Bps", "bps", "bit/s", "iB"])
def test_data_takes_no_small_prefix(unit):
    assert units.format(0.5, unit) == f"0.5 {unit}"


def test_data_rates_read_back():
    for unit, bytes_each in (("B/s", 1), ("bps", 1 / 8)):
        assert units.parse_rate(units.format(12.5e6, unit)) == 12.5e6 * bytes_each
    assert units.parse_rate.extend(suffixes={"x": 2})("3x") == 6 and units.parse_size.extend()("5MB") == 5e6
    with pytest.raises(units.UnitError):
        units.parse_size.extend()("5Mb")


def test_what_is_printed_reads_back():
    baud = units.Quantity("a symbol rate", unit="Bd", minimum=0)
    for value in (0.5, 2.5e-5, 3e-9, 4800.0312):
        assert units.parse_hz(units.format(value, "Hz")) == pytest.approx(value, rel=1e-12)
        assert baud(units.format(value, "Bd")) == pytest.approx(value, rel=1e-12)
    assert units.format(0.5, "Bd") == "500 mBd" and units.format(0.5, "bit/s") == "0.5 bit/s"


def test_a_project_can_extend_one_without_changing_it():
    age = units.parse_time.extend(suffixes={"day": 86400}, expected="an age")
    assert age("2day") == 172800 and age("5m") == 300
    with pytest.raises(units.UnitError, match="an age"):
        age("5w")
    with pytest.raises(units.UnitError):
        units.parse_time("2day")
    assert units.parse_hz.extend(prefixes={"T": 10**12})("1.5 THz") == 1.5e12


def test_a_project_can_declare_its_own():
    baud = units.Quantity("a symbol rate such as 50k", unit="Bd", minimum=0)
    assert baud("50kBd") == baud("50k") == 50_000
    for bad in ("-1", "50kHz"):
        with pytest.raises(units.UnitError, match="symbol rate"):
            baud(bad)


@pytest.mark.parametrize("text,expected", [("118M-174M", (118e6, 174e6)), (" 1e-3 - 2k ", (1e-3, 2000.0)), ("5-5", (5.0, 5.0))])
def test_parse_range(text, expected):
    assert units.parse_range(text) == expected


@pytest.mark.parametrize("text", ["118M", "174M-118M", "a-b", "1-2-3", 5])
def test_parse_range_refuses(text):
    with pytest.raises(units.UnitError):
        units.parse_range(text)
