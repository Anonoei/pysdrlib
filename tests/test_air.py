"""The air (pysdrlib.air): heard at the receiver's frequency and rate, for as long as it was
sent, in one process exactly (sims that aren't realtime) and across processes in time (realtime ones)"""
import subprocess
import sys
import textwrap
import time

import numpy as np
import pytest

import pysdrlib
from pysdrlib import units
from pysdrlib.sim import Sim
from pysdrlib.air import Air, airs
from pysdrlib.air import channel as channel_mod
from pysdrlib.shm import settings as shm_settings


@pytest.fixture
def air(tmp_path):
    return Air("test", directory=str(tmp_path))


def pair(air, rx_cf=100e6, rx_fs=2e6, block=8192, **rx_kw):
    tx = Sim(realtime=False, transmit=True, air=air)
    rx = Sim(realtime=False, air=air, block_samples=block, **rx_kw)
    tx.open()
    rx.open()
    rx.initialize(freq=rx_cf, rate=rx_fs)
    return tx, rx


def heard(rx, blocks):
    rx.pump(blocks)
    return rx.get_samples()


def tone(n, fs, f, level=0.5):
    return (level * np.exp(2j * np.pi * f * np.arange(n) / fs)).astype(np.complex64)


def peak(x, fs):
    return np.fft.fftfreq(len(x), 1 / fs)[np.argmax(np.abs(np.fft.fft(x)))]


def test_heard_shifted_and_resampled(air):
    tx, rx = pair(air)
    tx.set_tx_freq(100.01e6)
    tx.set_tx_sample_rate(1e6)
    tx.start_tx()
    tx.write(tone(20000, 1e6, 5e3))   # 20 ms
    y = heard(rx, 6)
    on = np.abs(y) > 0.25
    assert on[:40000].all() and not on[40002:].any()   # 20 ms at 2 MS/s, then nothing
    assert abs(peak(y[:32768], 2e6) - 15e3) < 100   # +10 kHz of tuning, +5 kHz of tone
    assert abs(np.abs(y[:40000]).mean() - 0.5) < 0.01
    assert tx.get_tx_stats()["written"] == 20000 and tx.transmitted[0] == []   # (sent into the air, not kept)
    tx.close()
    rx.close()


def test_the_same_rate_is_sample_exact(air):
    tx, rx = pair(air, rx_cf=50e6, rx_fs=1e6, block=4096)
    tx.set_tx_freq(50e6)
    tx.set_tx_sample_rate(1e6)
    tx.start_tx()
    x = (np.random.default_rng(1).standard_normal(5000) * 0.2).astype(np.complex64)
    tx.write(x)
    y = heard(rx, 2)
    assert np.allclose(y[:5000], x, atol=1 / 64)   # (int8 samples on the sim's wire)


def test_out_of_band_and_loss(tmp_path):
    a = Air("loss", directory=str(tmp_path), loss_db=20)
    tx, rx = pair(a, rx_cf=100e6, rx_fs=1e6)
    tx.set_tx_freq(100.2e6)
    tx.set_tx_sample_rate(1e6)
    tx.start_tx()
    tx.write(tone(8192, 1e6, 0.0, level=0.9))
    assert abs(np.abs(heard(rx, 1)[:4096]).mean() - 0.09) < 0.01   # 20 dB down
    far = Sim(realtime=False, air=a, block_samples=8192)
    far.open()
    far.initialize(freq=101e6, rate=1e6)   # 0.8 MHz away: beyond +-Fs/2
    assert np.abs(heard(far, 1)).max() == 0
    for d in (tx, rx, far):
        d.close()


def test_a_transmission_outlives_stop_tx(air):
    tx, rx = pair(air, rx_cf=100e6, rx_fs=1e6, block=4096)
    tx.set_tx_freq(100e6)
    tx.set_tx_sample_rate(1e6)
    tx.start_tx()
    tx.write(tone(3000, 1e6, 1e3))
    tx.stop_tx()   # still heard by a receiver that hasn't got there yet
    assert (np.abs(heard(rx, 1)[:3000]) > 0.4).all()
    tx.close()


def test_noise_and_gain_still_apply(air):
    tx, rx = pair(air, rx_cf=100e6, rx_fs=1e6, block=4096, gain_ref=10)
    rx.set_rx_gain(units.dB(16))   # 6 dB over the reference: twice the amplitude, clipped at full scale
    tx.set_tx_freq(100e6)
    tx.set_tx_sample_rate(1e6)
    tx.start_tx()
    tx.write(np.full(4096, 0.4 + 0j, np.complex64))
    y = heard(rx, 1)
    assert abs(np.abs(y[:4096]).mean() - 0.8) < 0.02


def test_names():
    with pytest.raises(ValueError):
        Air("no.dots")
    assert Sim(air="lab").air.name == "lab" and Sim().air is None


def test_across_processes_in_time(tmp_path):
    """Realtime sims in two processes: a 0.6 s transmission heard for 0.6 s, at the receiver's offset"""
    code = textwrap.dedent(f"""
        import numpy as np
        from pysdrlib.sim import Sim
        from pysdrlib.air import Air, airs
        tx = Sim(transmit=True, air=Air("x", directory={str(tmp_path)!r}))
        tx.open(); tx.set_tx_freq(433.92e6); tx.set_tx_sample_rate(250e3); tx.start_tx()
        t = np.arange(25000) / 250e3
        for k in range(6):
            tx.write((0.5 * np.exp(2j * np.pi * 20e3 * (t + 0.1 * k))).astype(np.complex64))
        import time; time.sleep(0.3); tx.close()
        """)
    rx = Sim(air=Air("x", directory=str(tmp_path)), block_samples=16384)
    rx.open()
    rx.initialize(freq=433.9e6, rate=500e3)
    rx.start_rx()
    p = subprocess.Popen([sys.executable, "-c", code])
    blocks, deadline = [], time.monotonic() + 30
    while p.poll() is None and time.monotonic() < deadline:   # however long the transmitter takes to start
        blocks.append(rx.read(65536, timeout=5))
    assert p.wait(timeout=5) == 0
    blocks.append(rx.read(500_000, timeout=10))   # the end of it: the air is heard late
    y = np.concatenate(blocks)
    rx.stop_rx()
    rx.close()
    on = np.abs(y) > 0.25
    assert abs(on.sum() / 500e3 - 0.6) < 0.1   # (a block's start-up either side)
    assert abs(peak(y[on][:65536], 500e3) - 40e3) < 100


def test_a_transmission_starting_mid_block_is_heard_whole(air):
    """Realtime, in one process: a block is delivered as its last sample is taken, so a transmission that starts while
    it is being taken is in it, not lost"""
    import threading
    import time
    rx = Sim(air=air, block_samples=12000)   # 50 ms blocks
    rx.open()
    rx.initialize(freq=100e6, rate=240e3)
    rx.start_rx()
    def send():
        time.sleep(0.12)   # (inside a block)
        tx = Sim(transmit=True, air=air)
        tx.open()
        tx.set_tx_freq(100e6)
        tx.set_tx_sample_rate(240e3)
        tx.start_tx()
        tx.write(np.full(24000, 0.5 + 0j, np.complex64))   # 100 ms
        time.sleep(0.2)
        tx.close()
    t = threading.Thread(target=send)
    t.start()
    y = rx.read(int(0.6 * 240e3))
    t.join()
    rx.stop_rx()
    rx.close()
    assert abs((np.abs(y) > 0.25).sum() - 24000) <= 2


def test_a_transmission_never_seen_is_not_heard(air):
    tx, rx = pair(air, rx_cf=100e6, rx_fs=1e6, block=4096)
    tx.set_tx_freq(100e6)
    tx.set_tx_sample_rate(1e6)
    tx.start_tx()
    tx.write(np.full(4096, 0.5 + 0j, np.complex64))
    tx.close()   # (closed before the receiver saw it: gone with it, and the receiver goes on)
    assert np.abs(heard(rx, 1)).max() == 0
    tx2 = Sim(realtime=False, transmit=True, air=air)
    tx2.open()
    tx2.set_tx_freq(100e6)
    tx2.set_tx_sample_rate(1e6)
    tx2.start_tx()
    tx2.write(np.full(8192, 0.5 + 0j, np.complex64))
    assert (np.abs(heard(rx, 1)) > 0.4).all()   # the next one is heard
    tx2.close()
    rx.close()


def test_two_receivers_one_behind(air):
    """Each receive channel keeps its own streams: one that has heard a stream to its end and let it go doesn't take it
    from another on the same Air that is still behind"""
    tx, ahead = pair(air, rx_cf=100e6, rx_fs=1e6, block=4096)
    behind = Sim(realtime=False, air=air, block_samples=4096)
    behind.open()
    behind.initialize(freq=100e6, rate=1e6)
    tx.set_tx_freq(100e6)
    tx.set_tx_sample_rate(1e6)
    tx.start_tx()
    tx.write(np.full(6000, 0.5 + 0j, np.complex64))
    first = heard(behind, 1)              # both have seen it
    a = heard(ahead, 1)
    tx.close()
    a = np.concatenate((a, heard(ahead, 3)))   # to its end, and past: ahead lets it go
    assert (np.abs(a) > 0.4).sum() == 6000
    y = np.concatenate((first, heard(behind, 2)))
    assert (np.abs(y) > 0.4).sum() == 6000
    ahead.close()
    behind.close()


def test_channels_without_a_sim(air):
    tx = air.tx_channel(1e6, 100e6, clock="samples")
    rx = air.rx_channel()
    tx.write(tone(1000, 1e6, 0.0), scale=0.5)
    y = rx.receive(0, 2000, 100e6, 1e6, "samples")
    assert np.allclose(y[:1000], 0.25, atol=1e-6) and not y[1000:].any()
    assert [m["name"] for m in air.channels()] == [tx.stream.name]
    assert list(airs(air.directory)) == ["test"]
    tx.close()
    rx.close()
    assert air.channels() == [] and airs(air.directory) == {}


def test_wall_clock_blocks_are_continuous(air):
    """On the wall clock (epoch seconds, where float64 resolves only ~0.24 us), consecutive blocks are sample-exact and
    phase-continuous: hearing two blocks is hearing one twice as long"""
    import time
    fs_tx, fs_rx, df = 10e6, 2e6, 0.6e6
    tx = air.tx_channel(fs_tx, 100e6 + df, clock="wall")
    x = (np.random.default_rng(3).standard_normal(200_000) * 0.1).astype(np.complex64)
    tx.write(x)
    t_written = tx.stream.manifest["wall_time"]
    rx = air.rx_channel()
    t0 = t_written + 1234.5678e-6   # (an epoch time: a receiver anchored where a sim would be)
    n = 8192
    one = air.rx_channel()
    rx.anchor(t0)
    one.anchor(t0)
    parts = [rx.receive(k * n, n, 100e6, fs_rx, "wall") for k in range(4)]
    whole = one.receive(0, 4 * n, 100e6, fs_rx, "wall")
    assert np.abs(whole).max() > 0.05
    assert np.allclose(np.concatenate(parts), whole, atol=1e-5)
    for c in (tx, rx, one):
        c.close()


def test_a_rate_change_keeps_the_time(air):
    """Changing the receiver's rate doesn't move it in time: a 30 ms transmission is heard for 30 ms"""
    tx, rx = pair(air, rx_cf=100e6, rx_fs=1e6, block=4096)
    tx.set_tx_freq(100e6)
    tx.set_tx_sample_rate(1e6)
    tx.start_tx()
    tx.write(np.full(30_000, 0.5 + 0j, np.complex64))
    a = heard(rx, 4)                      # 16 ms at 1 MS/s
    rx.set_rx_sample_rate(2e6)
    b = heard(rx, 8)                      # then 16 ms at 2 MS/s, ...
    on = (np.abs(a) > 0.4).sum() / 1e6 + (np.abs(b) > 0.4).sum() / 2e6
    assert abs(on - 0.030) < 1e-5


def test_a_wall_retune_does_not_overlap(air):
    """A transmitter that retunes on the wall clock starts its new frequency after what it queued at the old one"""
    import time
    tx = air.tx_channel(1e6, 100e6, clock="wall")
    rx, at_b = air.rx_channel(), air.rx_channel()
    tx.write(np.full(40_000, 0.5 + 0j, np.complex64))           # 40 ms, ahead of now
    t = tx.stream.manifest["wall_time"]
    air.channels()
    for c in (rx, at_b):   # (seen before the retune ends the ring it is on)
        c.anchor(t - 0.1)
        c.receive(0, 1, 100e6, 1e6, "wall")
    tx.write(np.full(40_000, 0.5 + 0j, np.complex64), freq=100.8e6)   # (each out of the other's receiver)
    air.channels()
    # (a second of it: a machine under load may take its time between the two writes, and the second one starts when
    # it was made, if that is later than the end of the first)
    at_a = rx.receive(0, 1_000_000, 100e6, 1e6, "wall")
    b = at_b.receive(0, 1_000_000, 100.8e6, 1e6, "wall")
    on_a, on_b = np.abs(at_a) > 0.4, np.abs(b) > 0.4
    assert on_a.sum() == 40_000 and on_b.sum() == 40_000 and not (on_a & on_b).any()
    for c in (tx, rx, at_b):
        c.close()


def test_a_long_wall_write_is_heard_whole(tmp_path):
    """A write longer than the ring is published a piece at a time, as it goes out: a receiver keeping up hears it all"""
    a = Air("long", directory=str(tmp_path), capacity=1 << 18)   # 0.26 s at 1 MS/s
    rx = Sim(air=a, block_samples=16384)
    rx.open()
    rx.initialize(freq=100e6, rate=1e6)
    rx.start_rx()
    tx = Sim(transmit=True, air=a)
    tx.open()
    tx.set_tx_freq(100e6)
    tx.set_tx_sample_rate(1e6)
    tx.start_tx()
    import threading
    t = threading.Thread(target=tx.write, args=(np.full(600_000, 0.5 + 0j, np.complex64),))   # 0.6 s: twice the ring
    t.start()
    y = rx.read(int(0.9e6))
    t.join()
    rx.stop_rx()
    tx.close()
    rx.close()
    assert abs((np.abs(y) > 0.25).sum() - 600_000) <= 16384


def test_open_takes_the_air(air):
    tx = Sim(realtime=False)   # (realtime is the constructor's; air and transmit can wait for open)
    tx.open(air=air, transmit=True)
    rx = pysdrlib.device("sim", realtime=False, block_samples=4096)
    rx.open(air=air)
    rx.initialize(freq=100e6, rate=1e6)
    assert tx.caps.channels["tx"] == 1 and rx.air is air
    tx.set_tx_freq(100e6)
    tx.set_tx_sample_rate(1e6)
    tx.start_tx()
    tx.write(np.full(4096, 0.5 + 0j, np.complex64))
    assert (np.abs(heard(rx, 1)) > 0.4).all()
    tx.close()
    rx.close()
    s = pysdrlib.open("sim", air="named")
    assert s.air.name == "named"
    s.close()


def test_tx_gain(air):
    tx, rx = pair(air, rx_cf=100e6, rx_fs=1e6, block=4096)
    assert tx.tx_gain_stages() == {"PA": pysdrlib.sim.sim.TX_GAIN}
    tx.set_tx_freq(100e6)
    tx.set_tx_sample_rate(1e6)
    tx.start_tx()
    assert tx.set_tx_gain(units.dB(27)) is not None and tx.get_tx_gain_db() == 27 and tx.set_tx_pa_gain(27) == 27   # 20 dB below full scale
    tx.write(np.full(4096, 0.9 + 0j, np.complex64))
    assert abs(np.abs(heard(rx, 1)).mean() - 0.09) < 0.01
    tx.close()
    rx.close()
    plain = Sim(realtime=False, transmit=True)
    plain.open()
    plain.start_tx()
    plain.set_tx_gain(0.0)
    plain.write(np.full(16, 1 + 0j, np.complex64))
    assert np.allclose(np.abs(plain.transmitted[0][0]), 10 ** (-47 / 20))
    plain.close()


def test_find_lists_the_air(air, monkeypatch):
    monkeypatch.setenv("PYSDRLIB_SHM_DIR", air.directory)
    tx = air.tx_channel(1e6, 100e6)
    tx.write(np.zeros(100, np.complex64))
    try:
        plain = [i for i in pysdrlib.find(driver="shm")]
        assert plain == []
        shown = [i for i in pysdrlib.find(driver="shm", virtual=True)]
        assert [i.serial for i in shown] == [tx.stream.name]
        sims = [i for i in pysdrlib.find(driver="sim", virtual=True) if i.open_args.get("air")]
        assert [i.open_args["air"] for i in sims] == ["test"]
    finally:
        tx.close()


@pytest.mark.parametrize("first, n", [(0, 400), (150, 250), (50, 200), (0, 250), (299, 50)])
def test_samples_after_a_pause_are_at_their_time(air, first, n):
    tx, rx = air.tx_channel(1000, 0, "samples"), air.rx_channel()
    tx.write(np.full(100, 1, np.complex64))
    tx.index = 300                               # a pause: nothing from 100 to 300
    tx.write(np.full(100, 2, np.complex64))
    expect = np.zeros(400, np.complex64)
    expect[:100], expect[300:] = 1, 2
    assert np.array_equal(rx.receive(first, n, 0, 1000, "samples"), expect[first:first + n])
    rx.close()
    tx.close()


def test_a_receiver_lapped_hears_what_is_left_at_its_time(tmp_path):
    air = Air("lap", directory=str(tmp_path), capacity=shm_settings.ring.MIN_CAPACITY)
    tx, rx = air.tx_channel(1000, 0, "samples"), air.rx_channel()
    n = shm_settings.ring.MIN_CAPACITY + 1000
    tx.write((np.arange(n) % 1000).astype(np.complex64))
    y = rx.receive(500, 1000, 0, 1000, "samples")      # 500..999 are overwritten
    assert not y[:500].any() and np.array_equal(y[500:].real, np.arange(1000, 1500) % 1000)
    rx.close()
    tx.close()


# --- the link: delay, doppler, phase and noise on what a receiver hears --- #

def link_pair(air, rate=1e6, n=40000, level=0.5, f=0.0, **link):
    """A transmitter of a tone (f Hz) at the receiver's centre and rate, heard through `link`"""
    for k, v in link.items():
        setattr(air, k, v)
    tx, rx = pair(air, rx_cf=100e6, rx_fs=rate, block=n)
    tx.set_tx_freq(100e6)
    tx.set_tx_sample_rate(rate)
    tx.start_tx()
    tx.write(tone(n, rate, f, level))
    return tx, rx


def test_delay_shifts_by_whole_and_fractional_samples(air):
    tx, rx = link_pair(air, delay=100e-6)   # 100 samples at 1 MS/s
    y = heard(rx, 1)
    assert np.abs(y[:100]).max() < 1e-3 and abs(np.abs(y[102]) - 0.5) < 0.01
    tx.close()
    rx.close()
    air2 = Air("test2", directory=air.directory, delay=50.5e-6)
    tx, rx = link_pair(air2)
    y = heard(rx, 1)
    assert np.abs(y[:40]).max() < 1e-2 and abs(np.abs(y[200]) - 0.5) < 0.01   # (a half sample in: a fraction of a step)
    tx.close()
    rx.close()


def test_delay_cannot_be_negative(air):
    with pytest.raises(ValueError):
        Air("neg", directory=air.directory, delay=-1e-6)


def test_doppler_is_a_shift_and_phase_a_rotation(air):
    tx, rx = link_pair(air, doppler=12e3, f=3e3)
    y = heard(rx, 1)
    assert abs(peak(y[:32768], 1e6) - 15e3) < 100
    assert abs(np.abs(y[:30000]).mean() - 0.5) < 0.01
    tx.close()
    rx.close()
    air2 = Air("rot", directory=air.directory, phase=np.pi / 2)
    tx, rx = link_pair(air2)
    y = heard(rx, 1)
    assert abs(y[1000] - 0.5j) < 0.01
    tx.close()
    rx.close()


def test_doppler_rate_sweeps_and_stays_continuous_across_blocks(air):
    air.doppler, air.doppler_rate = 1e3, 40e3   # 1 kHz, rising 40 kHz/s: 5 kHz after 100 ms
    tx = Sim(realtime=False, transmit=True, air=air)
    rx = Sim(realtime=False, air=air, block_samples=10000, sample_format=pysdrlib.sample_format("cf32"))
    tx.open()
    rx.open()
    rx.initialize(freq=100e6, rate=1e6)
    tx.set_tx_freq(100e6)
    tx.set_tx_sample_rate(1e6)
    tx.start_tx()
    tx.write(np.full(200000, 0.5, np.complex64))
    y = heard(rx, 10)
    phase = np.unwrap(np.angle(y).astype(np.float64))   # (float32 would not hold 1900 rad to 1 Hz)
    inst = np.diff(phase) * 1e6 / (2 * np.pi)   # Hz, sample by sample
    assert abs(inst[1000] - (1e3 + 40e3 * 1e-3)) < 50 and abs(inst[90000] - (1e3 + 40e3 * 0.09)) < 50
    assert np.abs(np.diff(inst)).max() < 1.0   # no step at a block's edge (10000 samples)
    tx.close()
    rx.close()


def test_delay_rate_stretches_time(air):
    tx, rx = link_pair(air, delay_rate=1e-3, f=10e3, n=100000)   # receding at 0.1% of c: 10 kHz is heard at 9.99 kHz,
    y = heard(rx, 1)   # and the carrier (100 MHz) 100 kHz lower
    assert abs(peak(np.pad(y[:90000], (0, 2**18 - 90000)), 1e6) - (9990 - 100e3)) < 60
    tx.close()
    rx.close()


def test_noise_is_at_its_power_and_repeats_by_seed(air):
    tx, rx = link_pair(air, noise=-20, seed=7, n=20000)
    rx.pump(2)
    y = rx.get_samples()
    quiet = y[-2000:]   # (after the 20 ms that was sent)
    tx2, rx2 = link_pair(Air("n2", directory=air.directory, noise=-20, seed=7), n=20000)
    rx2.pump(2)
    assert abs(10 * np.log10(np.mean(np.abs(quiet) ** 2)) + 20) < 0.5
    assert np.array_equal(rx2.get_samples(), y)
    for d in (tx, rx, tx2, rx2):
        d.close()


def test_a_link_with_nothing_set_changes_nothing(air):
    assert not air.impaired
    tx, rx = link_pair(air)
    y = heard(rx, 1)
    assert np.allclose(np.abs(y[:40000]), 0.5, atol=1e-3)
    tx.close()
    rx.close()


def test_a_low_latency_air_is_heard_within_milliseconds(tmp_path):
    air = Air("fast", directory=str(tmp_path), latency=0.001, poll=0.001, lead=0.001)
    block = 1000
    tx = Sim(air=air, transmit=True, block_samples=block)
    rx = Sim(air=air, block_samples=block)
    tx.open()
    rx.open()
    rx.initialize(freq=100e6, rate=1e6)
    tx.set_tx_freq(100e6)
    tx.set_tx_sample_rate(1e6)
    tx.start_tx()
    rx.start_rx()
    rx.read(block * 20)
    took = []
    for _ in range(5):
        t0 = time.time()
        tx.write(np.full(block, 0.5, np.complex64))
        while np.abs(rx.read(block)).max() < 0.2 and time.time() - t0 < 1:
            pass
        took.append(time.time() - t0)
        time.sleep(0.02)
        rx.read(block * 10)
    assert min(took) < 0.02   # (the default air is 0.1 s late)
    tx.close()
    rx.close()


# --- distance: delay, stretch and doppler from where radios are --- #

LIGHT = 299_792_458.0


def placed(air, tx_at=(0, 0, 0), rx_at=(0, 0, 0), tx_vel=(0, 0, 0), rx_vel=(0, 0, 0), n=40000, f=0.0, rate=1e6, level=0.5):
    tx = Sim(realtime=False, transmit=True, air=air, position=tx_at, velocity=tx_vel)
    rx = Sim(realtime=False, air=air, block_samples=n, sample_format=pysdrlib.sample_format("cf32"), position=rx_at, velocity=rx_vel)
    tx.open()
    rx.open()
    rx.initialize(freq=100e6, rate=rate)
    tx.set_tx_freq(100e6)
    tx.set_tx_sample_rate(rate)
    tx.start_tx()
    tx.write(tone(n, rate, f, level))
    return tx, rx


def test_distance_delays_by_its_light_time(air):
    d = 3 * LIGHT * 1e-5   # 30 us: 30 samples at 1 MS/s
    tx, rx = placed(air, tx_at=(0, 0, 0), rx_at=(d / 3, 2 * d / 3, 2 * d / 3))   # |(1, 2, 2)| = 3
    y = heard(rx, 1)
    assert np.abs(y[:29]).max() < 1e-3 and abs(np.abs(y[31]) - 0.5) < 0.01
    tx.close()
    rx.close()


def test_the_same_place_is_no_delay(air):
    tx, rx = placed(air, tx_at=(5, 5, 5), rx_at=(5, 5, 5))
    y = heard(rx, 1)
    assert abs(np.abs(y[0]) - 0.5) < 0.01
    tx.close()
    rx.close()


def test_a_receding_transmitter_is_doppler_shifted(air):
    v = 30_000.0   # m/s away: 100 us/s of stretch... and 100 MHz * v / c = 10 kHz down
    tx, rx = placed(air, tx_at=(1000, 0, 0), rx_at=(0, 0, 0), tx_vel=(v, 0, 0), n=100000)
    y = heard(rx, 1)
    expected = -100e6 * v / LIGHT
    got = peak(np.pad(y[1000:90000], (0, 2**18 - 89000)), 1e6)
    assert abs(got - expected) < 40, (got, expected)
    tx.close()
    rx.close()


def test_a_closing_one_shifts_up(air):
    tx, rx = placed(air, tx_at=(10_000, 0, 0), tx_vel=(-30_000.0, 0, 0), n=100000)
    y = heard(rx, 1)
    got = peak(np.pad(y[1000:90000], (0, 2**18 - 89000)), 1e6)
    assert got > 9000
    tx.close()
    rx.close()


def test_path_loss_is_free_space(air):
    air.path_loss = True
    d = 1000.0
    tx, rx = placed(air, tx_at=(d, 0, 0))
    y = heard(rx, 1)
    expected = LIGHT / (4 * np.pi * d * 100e6)
    assert abs(np.abs(y[1000]) / 0.5 - expected) < 0.05 * expected
    handbook = 32.44 + 20 * np.log10(100.0) + 20 * np.log10(d / 1000)   # FSPL(dB) = 32.44 + 20 log f(MHz) + 20 log d(km)
    assert abs(-20 * np.log10(np.abs(y[1000]) / 0.5) - handbook) < 0.1
    tx.close()
    rx.close()


def test_set_position_moves_a_radio(air):
    d = LIGHT * 1e-5   # 10 samples
    tx, rx = placed(air, n=20000)
    rx.set_position((d, 0, 0))
    tx.write(tone(20000, 1e6, 0.0, 0.5))
    y = heard(rx, 2)
    assert abs(np.abs(y[-1]) - 0.5) < 0.01   # (still heard, from where it is now)
    assert rx.position == (d, 0.0, 0.0)
    tx.close()
    rx.close()


def test_a_position_is_three_numbers(air):
    with pytest.raises(ValueError, match="three numbers"):
        Sim(realtime=False, air=air, position=(1, 2)).open()


# --- what RPPS found --- #

def test_the_carrier_follows_the_delay_whatever_the_block(air):
    """A moving transmitter is heard the same cut into blocks of 1000 or of 50000 samples"""
    heard_as = []
    for block in (1000, 50000):
        a = Air(f"blk{block}", directory=air.directory)
        tx = Sim(realtime=False, transmit=True, air=a, position=(-100, 1000, 0), velocity=(3000, 0, 0))
        rx = Sim(realtime=False, air=a, block_samples=block, sample_format=pysdrlib.sample_format("cf32"))
        tx.open(); rx.open()
        rx.initialize(freq=1e9 - 200e3, rate=1e6)
        tx.set_tx_freq(1e9); tx.set_tx_sample_rate(1e6); tx.start_tx()
        tx.write(tone(100000, 1e6, 50e3, 0.5))
        rx.start_rx() if False else None
        got = []
        for _ in range(100000 // block):
            rx.pump(1)
            got.append(rx.get_samples())
        heard_as.append(np.concatenate(got))
        tx.close(); rx.close()
    assert np.abs(heard_as[0] - heard_as[1]).max() < 0.01


def test_a_changing_doppler_rate_does_not_jump_the_frequency(air):
    tx = Sim(realtime=False, transmit=True, air=air)
    rx = Sim(realtime=False, air=air, block_samples=10000, sample_format=pysdrlib.sample_format("cf32"))
    tx.open(); rx.open()
    rx.initialize(freq=100e6, rate=1e6)
    tx.set_tx_freq(100e6); tx.set_tx_sample_rate(1e6); tx.start_tx()
    tx.write(np.full(300000, 0.5, np.complex64))
    air.doppler = 50e3
    rx.pump(10)
    first = rx.get_samples()
    air.doppler_rate = 100e3   # from now on, 100 kHz/s
    rx.pump(10)
    second = rx.get_samples()
    f = lambda y: np.diff(np.unwrap(np.angle(np.concatenate([y]).astype(np.complex128)))) * 1e6 / (2 * np.pi)
    assert abs(f(first)[-10] - 50e3) < 20 and abs(f(second)[10] - 50e3) < 200   # (it carries on from 50 kHz)
    assert abs(f(second)[-10] - (50e3 + 100e3 * 0.0999)) < 400
    tx.close(); rx.close()


def test_each_receiver_hears_noise_of_its_own(air):
    air.noise, air.seed = -20, 1
    a = Sim(realtime=False, air=air, sample_format=pysdrlib.sample_format("cf32"))
    b = Sim(realtime=False, air=air, sample_format=pysdrlib.sample_format("cf32"))
    for r in (a, b):
        r.open(); r.initialize(freq=100e6, rate=1e6)
    a.pump(1); b.pump(1)
    ya, yb = a.get_samples(), b.get_samples()
    assert not np.array_equal(ya, yb) and abs(np.corrcoef(ya.real, yb.real)[0, 1]) < 0.05
    a.close(); b.close()


def test_a_half_sample_delay_keeps_the_amplitude(air):
    tx, rx = link_pair(air, delay=50.5e-6, f=200e3, n=20000)   # 0.2 of the rate: linear interpolation would lose 1.5 dB
    y = heard(rx, 1)
    assert abs(np.abs(y[2000:15000]).mean() - 0.5) < 0.01
    tx.close(); rx.close()


def test_more_written_than_the_ring_holds_is_said(tmp_path):
    air = Air("small", directory=str(tmp_path), capacity=4096)
    tx = Sim(realtime=False, transmit=True, air=air)
    rx = Sim(realtime=False, air=air, block_samples=8192)
    tx.open(); rx.open()
    rx.initialize(freq=100e6, rate=1e6)
    tx.set_tx_freq(100e6); tx.set_tx_sample_rate(1e6); tx.start_tx()
    tx.write(tone(600000, 1e6, 1e3))   # (a ring holds at least 262,144)
    with pytest.warns(UserWarning, match="ring holds"):
        rx.pump(1)
    tx.close(); rx.close()


# --- what RPPS asked for: a per-link channel, and each radio's own errors --- #

def test_the_air_runs_a_channel_per_pair_with_its_own_state(air):
    made = []

    class Echo:   # a channel with memory: each sample plus half the last one
        def __init__(self):
            made.append(self)
            self.last = np.complex64(0)
            self.seen = []

        def __call__(self, x, first, rate):
            self.seen.append((first, len(x), rate))
            y = x.copy()
            y[1:] += 0.5 * x[:-1]
            y[0] += 0.5 * self.last
            self.last = x[-1]
            return y

    air.channel = Echo
    tx = Sim(realtime=False, transmit=True, air=air)
    tx2 = Sim(realtime=False, transmit=True, air=air)
    rx = Sim(realtime=False, air=air, block_samples=1000, sample_format=pysdrlib.sample_format("cf32"))
    for d in (tx, tx2, rx):
        d.open()
    rx.initialize(freq=100e6, rate=1e6)
    for d in (tx, tx2):
        d.set_tx_freq(100e6); d.set_tx_sample_rate(1e6); d.start_tx()
    tx.write(np.full(5000, 0.2, np.complex64))
    tx2.write(np.full(5000, 0.1, np.complex64))
    rx.pump(3)
    assert len(made) == 2   # one for each transmitter heard
    assert [s[0] for s in made[0].seen] == [0, 1000, 2000] and made[0].seen[0][1:] == (1000, 1e6)
    y = rx.get_samples()
    assert abs(y[-1].real - 1.5 * 0.3) < 0.01   # (the block seam is no seam: it carried on from the last sample)
    for d in (tx, tx2, rx):
        d.close()


def test_a_reference_error_moves_the_lo_and_the_sample_clock_together(air):
    tx = Sim(realtime=False, transmit=True, air=air, ref_ppm=15.0)
    rx = Sim(realtime=False, air=air, block_samples=100000, sample_format=pysdrlib.sample_format("cf32"))
    tx.open(); rx.open()
    rx.initialize(freq=1e9, rate=1e6)
    tx.set_tx_freq(1e9); tx.set_tx_sample_rate(1e6); tx.start_tx()
    tx.write(tone(100000, 1e6, 100e3, 0.5))
    y = heard(rx, 1)
    got = peak(np.pad(y[:90000], (0, 2**18 - 90000)), 1e6)
    assert abs(got - (100e3 * (1 + 15e-6) + 15e3)) < 60   # +15 ppm of 1 GHz is +15 kHz; the tone's own rate is +15 ppm too
    tx.close(); rx.close()
    air2 = Air("rxppm", directory=air.directory)
    tx = Sim(realtime=False, transmit=True, air=air2)
    rx = Sim(realtime=False, air=air2, block_samples=100000, sample_format=pysdrlib.sample_format("cf32"), ref_ppm=-10.0)
    tx.open(); rx.open()
    rx.initialize(freq=1e9, rate=1e6)
    tx.set_tx_freq(1e9); tx.set_tx_sample_rate(1e6); tx.start_tx()
    tx.write(tone(100000, 1e6, 100e3, 0.5))
    y = heard(rx, 1)
    got = peak(np.pad(y[:90000], (0, 2**18 - 90000)), 1e6)
    assert abs(got - (100e3 + 10e3)) < 80   # its LO is 10 kHz low, so the signal is 10 kHz higher (the clock ~1 ppm of 100 kHz)
    tx.close(); rx.close()


def test_phase_noise_has_the_level_it_was_given(air):
    tx = Sim(realtime=False, transmit=True, air=air, phase_noise=(-80.0, 10e3), seed=5)
    rx = Sim(realtime=False, air=air, block_samples=2**16, sample_format=pysdrlib.sample_format("cf32"))
    tx.open(); rx.open()
    rx.initialize(freq=100e6, rate=1e6)
    tx.set_tx_freq(100e6); tx.set_tx_sample_rate(1e6); tx.start_tx()
    tx.write(np.ones(2**19, np.complex64))
    y = heard(rx, 8)
    seg = y[:2**18].reshape(64, -1)   # 64 periodograms of 4096 points
    psd = (np.abs(np.fft.fftshift(np.fft.fft(seg * np.hanning(4096), axis=1), axes=1)) ** 2).mean(axis=0)
    psd = psd / (np.hanning(4096) ** 2).sum() / 1e6   # per Hz, for a unit carrier
    freqs = np.fft.fftshift(np.fft.fftfreq(4096, 1e-6))
    near = (np.abs(freqs - 10e3) < 1500) | (np.abs(freqs + 10e3) < 1500)
    level = 10 * np.log10(psd[near].mean())
    assert abs(level + 80) < 2.0, level   # -80 dBc/Hz at 10 kHz
    tx.close(); rx.close()


def test_a_transmitter_has_iq_imbalance_and_lo_leak(air):
    tx = Sim(realtime=False, transmit=True, air=air, tx_iq=(1.0, 5.0), tx_lo_leak=-40.0)
    rx = Sim(realtime=False, air=air, block_samples=65536, sample_format=pysdrlib.sample_format("cf32"))
    tx.open(); rx.open()
    rx.initialize(freq=100e6, rate=1e6)
    tx.set_tx_freq(100e6); tx.set_tx_sample_rate(1e6); tx.start_tx()
    tx.write(tone(65536, 1e6, 100e3, 0.5))
    y = heard(rx, 1)
    spec = np.abs(np.fft.fft(y * np.hanning(65536))) / 65536
    freqs = np.fft.fftfreq(65536, 1e-6)
    at = lambda f: spec[np.argmin(np.abs(freqs - f))]
    image = 20 * np.log10(at(-100e3) / at(100e3))
    g, p = 10 ** (1 / 20), np.deg2rad(5)
    a, b = (1 + g * np.exp(-1j * p)) / 2, (1 - g * np.exp(1j * p)) / 2
    assert abs(image - 20 * np.log10(abs(b / a))) < 0.7   # image rejection |a/b|^2, as RSL's signals notes have it
    assert abs(20 * np.log10(at(0) / at(100e3)) - (-40 - 20 * np.log10(0.5 * abs(a)))) < 1.5   # the leak, against the tone
    tx.close(); rx.close()


# --- the kernel does what the formulas say --- #

def reference_mix(out, buf, k0, p, nearest):
    """The formulas of air/mix.hpp, in numpy and float64: what the kernel is held to"""
    n = len(out)
    t = p[0] + np.arange(n) / p[1]
    sent = p[2] + t
    mine = p[19:22] + np.outer(t - p[8], p[22:25])
    there = p[13:16] + np.outer(sent, p[16:19])
    dist = np.sqrt(((there - mine) ** 2).sum(axis=1))
    tau = p[5] + p[6] * t + dist / p[7]
    u = p[3] + (sent - tau) * p[4]
    if nearest:
        off = int(np.floor(u[0] - k0 + 0.5))
        piece = buf[off:off + n]
    else:
        base = np.floor(u - k0).astype(np.int64)
        frac = (u - k0) - base
        piece = np.zeros(n, np.complex64)
        for m in range(-3, 5):
            x = frac - m
            w = np.sinc(x) * (0.5 + 0.5 * np.cos(np.pi * x / 5))
            piece += buf[base + m] * w.astype(np.float32)
    cyc = (p[9] * t - p[10] * tau) % 1.0
    piece = piece * np.exp(np.float32(2 * np.pi) * 1j * cyc.astype(np.float32))
    gain = np.full(n, p[11], np.float32)
    if p[12]:   # free space: (c / 4 pi d f)^2 of the power, never more than there was
        gain = gain * np.minimum(1.0, p[7] / (4 * np.pi * np.maximum(dist, 1e-9) * p[10])).astype(np.float32)
    out += piece * gain


@pytest.mark.parametrize("scene", [
    dict(),
    dict(delay=33.3e-6),
    dict(rx=(3000, 4000, 0), tx_vel=(-2000, 0, 0), loss=1.0, df=50e3),
    dict(rx=(1000, 0, 0), tx_vel=(3000, 500, 0), delay_rate=1e-5, df=-120e3),
    dict(rx=(30, 40, 0), delay=1.5e-7, df=10e3),
])
def test_the_kernel_hears_what_the_formulas_say(scene):
    buf = np.exp(2j * np.pi * 0.05 * np.arange(40000)).astype(np.complex64)   # (a table of 1024 phases: 1/2048 of a sample of error: of a tone, not of white noise)
    p = np.zeros(25)
    p[1], p[4], p[3], p[7], p[9], p[10], p[11] = 1e6, 1e6, 1000, 3e8, scene.get("df", 0.0), 100e6, 1.0
    p[5], p[6], p[12] = scene.get("delay", 0.0), scene.get("delay_rate", 0.0), scene.get("loss", 0.0)
    p[13:16] = (0, 0, 0)
    p[16:19] = scene.get("tx_vel", (0, 0, 0))
    p[19:22] = scene.get("rx", (0, 0, 0))
    n = 20000
    lo, hi, delayed = channel_mod._samples.air_range(p, n)
    k0 = int(lo) - 8
    heard = []
    for mix in (lambda o: channel_mod._samples.air_mix(o, buf, k0, p, False), lambda o: reference_mix(o, buf, k0, p, False)):
        out = np.zeros(n, np.complex64)
        mix(out)
        heard.append(out)
    assert np.abs(heard[0] - heard[1]).max() < 2e-3   # (a table of 1024 phases: 1/2048 of a sample)
