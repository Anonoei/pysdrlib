"""A control set is counted (`get_controls_revision`) and said to `on_event`, in the stream where there is one"""
import pytest

import pysdrlib
from pysdrlib import controls


@pytest.fixture
def sdr():
    with pysdrlib.open("sim", realtime=False) as dev:
        dev.initialize(freq=100e6, rate=1e6)
        yield dev


def heard(sdr, kinds):
    got = []
    sdr.on_event(got.append, kinds=kinds)
    return got


def test_each_control_is_counted_and_said(sdr):
    got = heard(sdr, {"ppm", "gain_mode", "headroom_db"})
    before = sdr.get_controls_revision()
    sdr.set_freq_correction(2.0)
    sdr.set_rx_gain_mode("track")
    controls.apply(sdr, "headroom_db", 3)
    assert sdr.get_controls_revision() == before + 3
    assert [(e.kind, e.value) for e in got] == [("ppm", 2.0), ("gain_mode", "track"), ("headroom_db", 3.0)]


def test_a_setting_is_said_by_its_control_key(sdr):
    name = next(iter(sdr.caps.settings), None)
    if name is None:
        pytest.skip("no settings")
    got = heard(sdr, {f"set:{name}"})
    spec = sdr.caps.settings[name]
    sdr.set_setting(name, spec.default)
    assert [e.kind for e in got] == [f"set:{name}"]


def test_while_receiving_it_is_in_the_stream_where_it_happened(sdr):
    sdr.start_rx()
    sdr.read(10_000)
    sdr.set_freq_correction(1.0)
    kinds = []
    for _ in range(100):   # (the radio may have run ahead of the reader by all it holds: the event is where the stream was then)
        _, m = sdr.read(10_000, meta=True)
        kinds += [e.kind for e in m.events]
        if "ppm" in kinds:
            break
    assert "ppm" in kinds
    sdr.stop_rx()
