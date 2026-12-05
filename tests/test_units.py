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
