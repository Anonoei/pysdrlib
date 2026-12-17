"""PreRoll: the last seconds of a stream, written when something happens"""
import datetime as dt
import json
import time

import numpy as np
import pytest

import pysdrlib
from pysdrlib import PreRoll, RxMeta


def blocks(n, size=1000, rate=10e3, freq=100e6, start=0):
    now = time.monotonic()
    for k in range(n):
        index = start + k * size
        yield np.full(size, (k + 1) / 100, np.complex64), RxMeta(index, size, freq, rate, time=now - (n - k) * size / rate)


def meta_of(path):
    return json.loads(open(f"{path}.sigmf-meta").read())


def test_it_holds_the_last_seconds_in_whole_blocks():
    pre = PreRoll(0.25)
    for x, m in blocks(10):
        pre.feed(x, m)
    assert pre.held == 3000 and pre.held_seconds == pytest.approx(0.3) and pre.rate == 10e3


def test_start_writes_what_was_held_dated_by_its_first_sample(tmp_path):
    pre = PreRoll(0.2)
    before = time.time()
    for x, m in blocks(10):
        pre.feed(x, m)
    after = time.time()
    out = tmp_path / "event"
    sink = pre.start(str(out), sigmf=True, mark="trigger", description="test")
    x, m = next(blocks(1, start=10_000))
    sink.write(x, meta=m)
    sink.close()
    assert sink.count == 3000 and pre.held == 0
    meta = meta_of(out)
    first = dt.datetime.fromisoformat(meta["captures"][0]["core:datetime"].replace("Z", "+00:00"))
    # the oldest block held was received 0.3 s before the blocks were made, however long writing them took
    assert before - 0.3 - 0.05 < first.timestamp() < after - 0.3 + 0.05
    assert {"core:sample_start": 2000, "core:label": "trigger"}.items() <= meta["annotations"][0].items()
    assert meta["global"]["core:sample_rate"] == 10e3
    assert np.allclose(pysdrlib.File(f"{out}.sigmf").read(-1)[:3], 0.08)


def test_write_keeps_holding(tmp_path):
    pre = PreRoll(1.0)
    for x, m in blocks(3):
        pre.feed(x, m)
    sink = pre.write(str(tmp_path / "kept.cf32"))
    assert sink.count == 3000 and pre.held == 3000 and not sink.is_open


def test_another_rate_starts_over_and_too_much_is_refused():
    pre = PreRoll(1.0, max_samples=25_000)
    for x, m in blocks(3):
        pre.feed(x, m)
    pre.feed(np.zeros(100, np.complex64), rate=20e3)
    assert pre.held == 100 and pre.rate == 20e3
    assert pre.feed(np.zeros(100, np.complex64), rate=1e6) and pre.held == 0 and "more than" in pre.refused
    with pytest.raises(ValueError, match="nothing is held"):
        pre.start("x")
    assert pre.feed(np.zeros(100, np.complex64), rate=1e3) and not pre.refused


def test_samples_from_a_radio(tmp_path):
    with pysdrlib.open("sim") as sdr:
        sdr.initialize(freq=433e6, rate=1e6)
        sdr.start_rx()
        pre = PreRoll(0.01)
        for _ in range(4):
            pre.feed(*sdr.read(4096, meta=True))
        sink = pre.start(str(tmp_path / "radio.sigmf"), context=sdr.get_rx_context())
        sink.close()
    meta = meta_of(tmp_path / "radio")
    assert meta["captures"][0]["core:frequency"] == 433e6 and "pysdrlib:rx" in meta["global"]
