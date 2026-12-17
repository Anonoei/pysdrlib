"""tools/bench_stream.py: what it sweeps is a setting the driver reads, and it runs on the simulated radio"""
import importlib.util
import sys

import pytest

from support.paths import ROOT

sys.path.insert(0, str(ROOT / "tools"))
import bench_stream  # noqa: E402

SRC = ROOT / "src" / "pysdrlib"


def settings_of(driver):
    """The driver's settings.py on its own (it imports nothing: the driver's library need not load)"""
    spec = importlib.util.spec_from_file_location(f"_settings_{driver}", SRC / driver / "settings.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def snapshot(module):
    return {(cls, k): v for cls, c in vars(module).items() if isinstance(c, type) for k, v in vars(c).items()
            if not k.startswith("__")}


@pytest.mark.parametrize("driver", sorted(bench_stream.KNOBS))
def test_each_knob_changes_settings_that_exist(driver):
    knob = bench_stream.KNOBS[driver]
    module = settings_of(driver)
    before = snapshot(module)
    changed = False
    for value in knob.values:
        knob.apply(module, value)
        after = snapshot(module)
        assert set(after) == set(before), "a knob made a setting the driver doesn't have"
        changed |= after != before
    assert changed


@pytest.mark.parametrize("driver", sorted(bench_stream.KNOBS))
def test_the_sweep_keeps_to_what_the_vendor_library_takes(driver):
    """Applied at each value, no count or length is one libusb or libbladeRF refuses (multiples, fewer in flight than buffers)"""
    knob = bench_stream.KNOBS[driver]
    module = settings_of(driver)
    for value in knob.values:
        knob.apply(module, value)
        if driver == "bladerf":
            s = module.stream
            assert s.BUFFER_SAMPLES % 1024 == 0 and 2 <= s.IN_FLIGHT < s.BUFFERS
        if driver == "hackrf":
            s = module.stream
            assert s.RX_TRANSFER_BYTES % 512 == 0 and s.RX_TRANSFERS >= 2
        if driver == "rtl_sdr":
            assert module.rtlsdr.TRANSFERS >= 2 and module.rtlsdr.TRANSFER_SECONDS > 0


def test_it_measures_the_simulated_radio(capsys):
    assert bench_stream.main(["--sim", "--rates", "2", "--seconds", "0.3"]) == 0
    out = capsys.readouterr().out
    assert "sim" in out and "2M" in out and "failed" not in out
