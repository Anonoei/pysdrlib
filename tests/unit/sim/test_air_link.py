"""The air's link between radios: delay, doppler, noise, distance, per-link channels and each radio's errors"""
import time
import numpy as np
import pytest
import pysdrlib
from pysdrlib.sim import Sim
from pysdrlib.air import Air
from pysdrlib.air import channel as channel_mod
from support.air_rigs import air, pair, heard, tone, peak   # noqa: F401 (fixtures are used by name)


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
