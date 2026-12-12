"""The UHD driver's C++ (`csrc/pysdrlib_native/uhd/uhd_device.cpp`: its receive and transmit threads, hardware time, close) and the
transmit queue under it, built over a stand-in for the UHD shim (fake_uhd/shim.cpp): no libuhd and no radio. Builds
with the C++ compiler, so it takes a while; skipped without one, without pybind11, and on Windows.
"""
import os
import re
import shutil
import subprocess
import sys
import sysconfig
from pathlib import Path

import pytest
from support.paths import ROOT as REPO
from support.paths import SUPPORT

NATIVE = REPO / "csrc" / "pysdrlib_native"
COMPILER = shutil.which(os.environ.get("CXX", "c++"))

pytestmark = pytest.mark.skipif(sys.platform == "win32" or not COMPILER, reason="needs a C++ compiler (not on Windows)")


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    pybind11 = pytest.importorskip("pybind11")
    if not (NATIVE / "uhd" / "uhd_device.cpp").is_file():
        pytest.skip("no C++ sources here")
    out = tmp_path_factory.mktemp("fake_uhd")
    includes = [pybind11.get_include(), sysconfig.get_path("include"), NATIVE / "include", NATIVE / "uhd", NATIVE / "pffft",
                NATIVE.parents[1] / "src" / "pysdrlib" / "include"]
    # PFFFT, as C (the DDC's transform of real samples), as setup.py links it
    pffft = []
    for name in ("pffft.c", "pffft_common.c"):
        obj = out / (name + ".o")
        made = subprocess.run([COMPILER, "-x", "c", "-O1", "-fPIC", "-fvisibility=hidden", "-c", str(NATIVE / "pffft" / name),
                               "-o", str(obj)], capture_output=True, text=True)
        assert made.returncode == 0, made.stderr[-4000:]
        pffft.append(str(obj))
    # (the conversion's loops and the FFT's in their two builds, as setup.py links them: here all without the AVX2 flag)
    command = [COMPILER, "-std=c++17", "-O1", "-shared", "-fPIC", "-fvisibility=hidden", "-pthread", "-ffp-contract=off",
               *(f"-I{path}" for path in includes), str(NATIVE / "uhd" / "uhd_device.cpp"),
               str(NATIVE / "uhd" / "uhd_pybind.cpp"), str(SUPPORT / "fake_uhd" / "shim.cpp"),
               str(NATIVE / "convert" / "convert_base.cpp"), str(NATIVE / "convert" / "convert_avx2.cpp"),
               str(NATIVE / "fft" / "fft_base.cpp"), str(NATIVE / "fft" / "fft_avx2.cpp"),
               str(NATIVE / "dsp" / "vec_avx2.cpp"), *pffft,
               "-o", str(out / ("_uhd" + sysconfig.get_config_var("EXT_SUFFIX")))]
    if sys.platform == "darwin":
        command += ["-undefined", "dynamic_lookup"]
    made = subprocess.run(command, capture_output=True, text=True)
    assert made.returncode == 0, made.stderr[-4000:]
    return out


def run(built, name):
    done = subprocess.run([sys.executable, str(SUPPORT / "fake_uhd" / "scenarios.py"), str(built), name],
                          capture_output=True, text=True, timeout=120,
                          env={**os.environ, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)})
    assert done.returncode == 0 and "PASSED" in done.stdout, (done.returncode, done.stderr[-4000:])
    return done.stderr


@pytest.mark.parametrize("name", ["no_losses_with_a_date_for_a_time", "hw_time_follows_a_rate_change", "a_stream_starts_at_the_time_asked",
                                  "a_dead_transmit_thread_wakes_the_writer", "an_endless_timeout_waits",
                                  "a_receive_error_is_reported", "two_channels_stream_after_one",
                                  "two_channels_stream_after_a_rate_change", "two_channels_survive_a_rate_change",
                                  "a_clock_change_shows_as_a_gap", "a_clock_two_channels_cannot_have",
                                  "a_rate_that_moves_the_clock_shows_as_a_gap",
                                  "an_lo_offset_leaves_the_clock_alone", "an_lo_offset_moves_a_clock_with_no_room",
                                  "stop_and_close_from_several_threads"])
def test_scenario(built, name):
    run(built, name)


def test_close_waits_for_a_control_call(built):
    assert "USE-AFTER-FREE" not in run(built, "close_waits_for_a_control_call")


def test_a_timed_transmit_stamps_its_first_send(built):
    """The first send carries the time asked less the silence that goes ahead of the samples (12 ms), and no other does"""
    log = run(built, "a_timed_transmit_starts_at_the_time")
    asked = float(re.search(r"ASKED (\S+)", log).group(1))
    first, sends = re.search(r"TX first_at=(\S+) timed_sends=(\d+)", log).groups()
    assert float(first) == pytest.approx(asked - 0.012, abs=1e-5) and int(sends) == 1


def test_an_untimed_transmit_has_no_time(built):
    assert "first_at" not in run(built, "an_untimed_transmit_carries_no_time")


def test_a_partial_send_is_finished(built):
    assert "TX samples=50000 wrong=0" in run(built, "a_partial_send_is_finished")
