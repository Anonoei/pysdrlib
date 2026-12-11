"""What test_uhd_native.py runs, each in a process of its own: `python scenarios.py BUILD_DIR NAME`. The extension built
over shim.cpp stands in for pysdrlib.uhd.lib, so libuhd is never loaded"""
import os
import sys
import threading
import time
import types

import numpy as np

sys.path.insert(0, sys.argv[1])
import _uhd  # noqa: E402

fake = types.ModuleType("pysdrlib.uhd.lib")
fake.uhd, fake.err = _uhd, _uhd.err
sys.modules["pysdrlib.uhd.lib"] = fake

from pysdrlib import err  # noqa: E402
from pysdrlib.uhd.uhd import B210  # noqa: E402


def radio(rate):
    sdr = B210()
    sdr.open()
    sdr.on_drop = "ignore"
    sdr.set_rx_sample_rate(rate)
    return sdr


def finishes(call, within=5.0):
    """The result of `call`, which must return in time"""
    result = []
    thread = threading.Thread(target=lambda: result.append(call()), daemon=True)
    thread.start()
    thread.join(within)
    assert not thread.is_alive(), "still blocked"
    return result[0]


def no_losses_with_a_date_for_a_time():
    sdr = radio(30.72e6)
    sdr.set_time(1_795_000_000.0)
    sdr.start_rx()
    gaps = []
    for _ in range(20):
        gaps += sdr.read(100_000, timeout=5, meta=True)[1].gaps
    assert sdr.device.rx_lost() == 0 and not gaps, (sdr.device.rx_lost(), gaps[:5])
    sdr.close()


def hw_time_follows_a_rate_change():
    sdr = radio(10e6)
    sdr.start_rx()
    for _ in range(50):
        before = sdr.read(100_000, timeout=5, meta=True)[1]
    sdr.set_rx_sample_rate(20e6, flush=True)
    after = sdr.read(100_000, timeout=5, meta=True)[1]
    assert after.hw_time is not None and after.hw_time > before.hw_time, (before.hw_time, after.hw_time)
    assert sdr._rxstate.stamp_in_effect(0)[0] >= sdr._rx_base, "extrapolated from a stamp of the queue before"
    sdr.close()


def a_stream_starts_at_the_time_asked():
    sdr = radio(1e6)
    at = sdr.get_time() + 100.0
    sdr.start_rx(at=at)
    x, m = sdr.read(1000, timeout=2.0, meta=True)
    assert abs(m.hw_time - at) < 1e-3, (m.hw_time, at)
    sdr.stop_rx()
    sdr.start_rx()                    # the next stream starts at once, not at the last one's time
    x, m = sdr.read(1000, timeout=2.0, meta=True)
    assert len(x) == 1000
    sdr.close()


def close_waits_for_a_control_call():
    sdr = radio(1e6)
    device = sdr.device
    thread = threading.Thread(target=device.mboard_sensors)
    thread.start()
    time.sleep(0.1)
    sdr.close()
    thread.join()


def a_dead_transmit_thread_wakes_the_writer():
    os.environ["FAKE_TXFAIL"] = "20"
    sdr = radio(1e6)
    sdr.start_tx()
    samples = np.zeros(3_000_000, np.complex64)
    # the extension's own call, with no limit: only the queue closing can end it
    assert finishes(lambda: sdr.device.write_tx(samples, -1.0)) < len(samples)
    assert "fake USB error" in sdr.device.tx_error()
    sdr.close()


def an_endless_timeout_waits():
    sdr = radio(1e6)
    sdr.start_tx()
    samples = np.zeros(600_000, np.complex64)   # more than the queue holds
    for timeout in (float("inf"), 1e300):
        assert finishes(lambda: sdr.device.write_tx(samples, timeout)) == len(samples)
    assert sdr.device.write_tx(samples, float("nan")) < len(samples)
    sdr.close()


def a_timed_transmit_starts_at_the_time():
    sdr = radio(1e6)
    now = sdr.get_time()
    sdr.start_tx(at=now + 5.0)
    samples = ((1 + np.arange(2000) % 999) / 32768).astype(np.complex64)
    assert sdr.write(samples, timeout=5) == len(samples)
    sdr.stop_tx(drain=True)
    sdr.close()
    print(f"ASKED {now + 5.0:.6f}", file=sys.stderr)


def an_untimed_transmit_carries_no_time():
    sdr = radio(1e6)
    sdr.start_tx()
    samples = ((1 + np.arange(2000) % 999) / 32768).astype(np.complex64)
    assert sdr.write(samples, timeout=5) == len(samples)
    sdr.stop_tx(drain=True)
    sdr.close()


def a_partial_send_is_finished():
    os.environ["FAKE_TXPART"] = "700"
    sdr = radio(1e6)
    sdr.start_tx()
    n = 50_000
    samples = ((1 + np.arange(n) % 999) / 32768).astype(np.complex64)
    assert sdr.write(samples, timeout=5) == n
    deadline = time.monotonic() + 5
    while sdr.get_tx_stats()["pending"] and time.monotonic() < deadline:
        time.sleep(0.01)
    time.sleep(0.2)
    sdr.stop_tx()   # the shim reports what it was sent
    sdr.close()


def a_receive_error_is_reported():
    os.environ["FAKE_RXFAIL"] = "100"
    sdr = radio(1e6)
    sdr.stall_timeout = 60
    sdr.start_rx()

    def read():
        try:
            sdr.read(10_000_000)
        except err.StreamStalled as exc:
            return str(exc)
    assert "fake USB error" in finishes(read)
    sdr.close()


def two_channels_stream_after_one():
    sdr = radio(1e6)
    for channels in ((0,), (0, 1), (0, 1), (0,), (0, 1)):
        sdr.start_rx(channels=channels)
        for ch in channels:
            sdr.read(10_000, timeout=5, channel=ch)
        sdr.stop_rx()
    sdr.close()


def two_channels_stream_after_a_rate_change():
    sdr = radio(1e6)
    for rate in (1e6, 4e6, 4e6, 2e6):
        sdr.set_rx_sample_rate(rate)
        sdr.start_rx(channels=(0, 1))
        for ch in (0, 1):
            sdr.read(10_000, timeout=5, channel=ch)
        sdr.stop_rx()
    sdr.close()


def _lost_around(sdr, change, channels=(0, 1)):
    """Receive, `change`, and read on: every channel still streams, and says samples were lost, at the same place"""
    sdr.start_rx(channels=channels)
    sdr.read(50_000, timeout=5, channel=channels)
    change()
    gaps = [[] for _ in channels]
    index = None
    until = time.monotonic() + 0.5
    while time.monotonic() < until or not gaps[0]:
        x, metas = sdr.read(20_000, timeout=5, meta=True, channel=channels)
        for k, m in enumerate(metas):
            gaps[k] += [(m.index_at(at), n) for at, n in m.gaps]
        assert len({m.index for m in metas}) == 1 and (index is None or metas[0].index > index)
        index = metas[0].index
        assert time.monotonic() < until + 2, "no gap marked"
    assert all(g == gaps[0] for g in gaps), gaps
    assert sdr.device.rx_lost() > 0 and not sdr.device.rx_error()


def two_channels_survive_a_rate_change():
    sdr = radio(4e6)
    _lost_around(sdr, lambda: sdr.set_rx_sample_rate(8e6))
    assert sdr.read(10_000, timeout=5, meta=True)[1].rate == 8e6
    sdr.close()


def a_clock_change_shows_as_a_gap():
    sdr = radio(1e6)
    _lost_around(sdr, lambda: sdr.set_setting("master_clock_rate", 16e6), channels=(0,))
    sdr.close()


def a_rate_that_moves_the_clock_shows_as_a_gap():
    sdr = radio(1e6)   # (a 40 MHz clock, which cannot give 7 MS/s: 28 can)
    sdr.start_rx()
    sdr.read(50_000, timeout=5)
    sdr.set_rx_sample_rate(7e6)
    assert sdr.device.get_master_clock_rate() == 28e6
    _, m = sdr.read(20_000, timeout=5, meta=True)
    assert m.rate == 7e6 and m.gaps and m.gaps[0][0] == 0 and m.dropped > 0, m
    sdr.close()


def an_lo_offset_leaves_the_clock_alone():
    sdr = radio(2e6)   # (a 40 MHz clock: 8 MS/s, the first multiple with room, would move it to 32; 10 MS/s doesn't)
    sdr.start_rx()
    sdr.read(50_000, timeout=5)
    for offset, hardware in ((1.5e6, 10e6), (0, 2e6), (3e6, 10e6), (0, 2e6)):
        sdr.set_rx_lo_offset(offset)
        assert (sdr.device.get_master_clock_rate(), sdr.device.get_rx_rate(0)) == (40e6, hardware), (offset, hardware)
        assert sdr.get_rx_sample_rate() == 2e6
    sdr.set_setting("master_clock_rate", 32e6)
    sdr.set_rx_lo_offset(1.5e6)
    assert (sdr.device.get_master_clock_rate(), sdr.device.get_rx_rate(0)) == (32e6, 8e6)
    sdr.close()


def an_lo_offset_moves_a_clock_with_no_room():
    sdr = radio(20e6)   # (11 MHz off 20 MS/s needs 52.5 MS/s: more than a 40 MHz clock)
    sdr.set_rx_lo_offset(11e6)
    assert (sdr.device.get_master_clock_rate(), sdr.device.get_rx_rate(0)) == (60e6, 60e6)
    sdr.close()


def a_clock_two_channels_cannot_have():
    sdr = radio(4e6)
    sdr.start_rx(channels=(0, 1))
    sdr.read(10_000, timeout=5, channel=(0, 1))
    before = sdr.device.get_master_clock_rate()
    sdr.strict = True
    try:
        sdr.set_setting("master_clock_rate", 32e6)
        raise AssertionError("accepted")
    except err.InvalidValue:
        pass
    assert sdr.device.get_master_clock_rate() == before and sdr.get_setting("master_clock_rate") == before
    sdr.read(10_000, timeout=5, channel=(0, 1))
    sdr.strict = False
    import warnings
    with warnings.catch_warnings(record=True) as seen:
        warnings.simplefilter("always")
        sdr.set_setting("master_clock_rate", 32e6)
    assert any("allow at most" in str(w.message) for w in seen), seen
    assert sdr.device.get_master_clock_rate() == 30.72e6
    sdr.read(100_000, timeout=5, channel=(0, 1))
    # pinned over what two channels allow while stopped: starting them is refused, with the reason
    sdr.stop_rx()
    sdr.start_rx(channels=(0,))
    sdr.set_setting("master_clock_rate", 40e6)
    sdr.stop_rx()
    try:
        sdr.start_rx(channels=(0, 1))
        raise AssertionError("started")
    except err.InvalidValue:
        assert not sdr.state["rx"]
    sdr.close()


def stop_and_close_from_several_threads():
    for _ in range(30):
        sdr = radio(1e6)
        device = sdr.device
        device.set_rx_buffer(100_000)
        device.set_tx_buffer(100_000)
        device.start_rx()
        device.start_tx()

        def ignore_closed(call):
            try:
                call()
            except _uhd.err.NOT_OPEN:
                pass
        calls = [device.stop_rx, device.stop_tx, device.close, device.stop_rx, device.stop_tx,
                 lambda: device.write_tx(np.zeros(500_000, np.complex64), 2.0), device.tx_error]
        threads = [threading.Thread(target=ignore_closed, args=(c,)) for c in calls]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
            assert not t.is_alive()


if __name__ == "__main__":
    globals()[sys.argv[2]]()
    print("PASSED")
