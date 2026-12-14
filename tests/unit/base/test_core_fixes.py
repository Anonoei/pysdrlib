"""Regressions in the generic logic of `Device`: stream metadata around gaps, aligned reads, transmit, gains...

The simulated device with its streaming thread idle: each test delivers the blocks itself, and where it needs losses on
one channel it wraps the device's `_rx_read_into`.
"""
import dataclasses
import threading
import time

import numpy as np
import pytest

from pysdrlib import units
from pysdrlib import Device, err
from pysdrlib.base import gain as gain_mod
from pysdrlib.base.caps import Capabilities, Chain, GainStage, Range
from pysdrlib.base.native import NativeDevice
from pysdrlib.sim import Sim

class ManualSim(Sim):
    def _run(self):
        pass

def sim(channels=1, block=1000, cls=ManualSim, **kwargs):
    s = cls(realtime=False, block_samples=block, channels=channels, **kwargs)
    s.open()
    s.initialize(freq=100e6, rate=1e6)
    s.on_drop = "ignore"
    return s

def deliver(s, blocks):
    for _ in range(blocks):
        s._deliver()

# ---------------------------------------------------------------- events in blocks with gaps
class TestEventsAroundGaps:
    def stream(self, change_at):
        """A stream that lost [1000, 1300), with a retune marked at `change_at`"""
        s = sim()
        s.start_rx()
        deliver(s, 1)
        s.drop(300)
        deliver(s, 4)
        s._rx_mark = lambda: change_at
        s.set_rx_freq(200e6)
        return s

    def test_event_offset_counts_the_samples_lost_before_it(self):
        s = self.stream(1400)
        _, m = s.read(2000, timeout=1, meta=True)
        (event,) = m.events
        assert m.gaps == ((1000, 300),) and m.index_at(event.offset) == 1400

    def test_event_past_index_plus_count_but_inside_the_block_is_reported(self):
        s = self.stream(1700)
        s.read(500, timeout=1)
        _, a = s.read(1000, timeout=1, meta=True)        # 500..1800 with the gap
        _, b = s.read(500, timeout=1, meta=True)
        assert a.index == 500 and a.next_index == 1800
        assert [(a.index_at(e.offset), e.value) for e in a.events] == [(1700, 200e6)]
        assert b.events == () and b.freq == 200e6

    def test_event_inside_a_gap_applies_from_the_sample_after_it(self):
        s = self.stream(1100)
        _, m = s.read(2000, timeout=1, meta=True)
        assert [e.offset for e in m.events] == [1000]

    def test_a_change_noted_while_a_block_is_described_is_kept(self):
        class Appending(list):
            """As another thread's retune landing once the block's metadata has been through the changes"""
            def __iter__(self):
                yield from list.__iter__(self)
                if not any(c[0] == 5000 for c in list.__iter__(self)):
                    self.append((5000, "freq", 300e6, 0))
        s = sim()
        s.start_rx()
        deliver(s, 8)
        s._rxstate.events = Appending()
        s.read(1000, timeout=1)
        assert [c[0] for c in list.__iter__(s._rxstate.events)] == [5000]

# ---------------------------------------------------------------- aligned multi-channel reads
def lossy(s, losses):
    """Make every sample's value its stream index, and lose `losses`[slot] = [(first, count)] of one channel only"""
    real = s._rx_read_into
    todo = {slot: sorted(v) for slot, v in losses.items()}
    position = {}
    def read(out, timeout, slot=0):
        pos = position.get(slot, 0)
        pending = todo.get(slot, [])
        while pending and pending[0][0] <= pos:
            _, count = pending.pop(0)
            real(np.empty(count, np.complex64), 0, slot)
            pos += count
        limit = len(out) if not pending else min(len(out), pending[0][0] - pos)
        n, first = real(out[:limit], timeout, slot)
        out[:n] = np.arange(first, first + n, dtype=np.float32)
        position[slot] = first + n if n else pos
        return n, first
    s._rx_read_into = read

def check_rows(x, metas):
    start = metas[0].index
    for row, m in zip(x, metas):
        assert m.index == start
        np.testing.assert_array_equal(row.real, [m.index_at(k) for k in range(m.count)])

def check_follows(prev, m):
    assert m.index == prev.next_index + m.discarded + sum(n for at, n in m.gaps if at == 0)

class TestAlignedReads:
    def start(self, losses, blocks=16):
        s = sim(channels=2)
        s.start_rx(channels=(0, 1))
        deliver(s, blocks)
        lossy(s, losses)
        return s

    def test_late_channel_with_a_gap_inside_its_block(self):
        s = self.start({0: [(0, 300)], 1: [(100, 50)]})
        x, metas = s.read(1000, channel=(0, 1), meta=True, timeout=1)
        check_rows(x, metas)
        assert all(at == 0 for at, _ in metas[1].gaps)       # what it lost was before the block's start
        y, after = s.read(1000, channel=(0, 1), meta=True, timeout=1)
        check_rows(y, after)
        for a, b in zip(metas, after):
            check_follows(a, b)

    def test_events_move_with_the_samples_and_none_are_lost(self):
        s = sim(channels=2)
        s.start_rx(channels=(0, 1))
        deliver(s, 16)
        lossy(s, {0: [(0, 300)]})
        for at, freq in ((600, 200e6), (1100, 300e6)):      # in both first reads; only in channel 1's second read
            s._rx_mark = lambda at=at: at
            s.set_rx_freq(freq)
        x, metas = s.read(1000, channel=(0, 1), meta=True, timeout=1)
        check_rows(x, metas)
        for m in metas:
            assert [(m.index_at(e.offset), e.value) for e in m.events] == [(600, 200e6), (1100, 300e6)], m.channel

    def test_a_change_before_the_new_start_is_the_blocks_setting(self):
        s = sim(channels=2)
        s.start_rx(channels=(0, 1))
        deliver(s, 16)
        lossy(s, {0: [(0, 300)]})
        s._rx_mark = lambda: 200
        s.set_rx_freq(200e6)
        _, metas = s.read(1000, channel=(0, 1), meta=True, timeout=1)
        assert [m.freq for m in metas] == [200e6, 200e6] and metas[1].events == ()

    def test_a_loss_while_catching_up_moves_the_start_again(self):
        s = self.start({0: [(0, 2500)], 1: [(2000, 900)]})   # channel 1 is blocks behind, then loses past the start
        x, metas = s.read(1000, channel=(0, 1), meta=True, timeout=1)
        check_rows(x, metas)
        assert metas[0].index == 2900

    def test_many_losses_in_small_blocks_still_end_aligned(self):
        s = self.start({0: [(i, 20) for i in range(0, 2000, 40)], 1: [(i + 20, 10) for i in range(0, 2000, 40)]})
        prev = None
        for _ in range(40):
            x, metas = s.read(16, channel=(0, 1), meta=True, timeout=1)
            check_rows(x, metas)
            if prev:
                for a, b in zip(prev, metas):
                    check_follows(a, b)
            prev = metas

    def test_one_timeout_for_all_channels(self):
        s = sim(channels=2)
        s.start_rx(channels=(0, 1))
        late = []
        def read(out, timeout, slot=0):
            if slot == 0 and not late:
                time.sleep(0.3)
                late.append(True)
                out[:] = 0
                return len(out), 0
            time.sleep(timeout)
            return 0, 0
        s._rx_read_into = read
        began = time.monotonic()
        with pytest.raises(err.Timeout):
            s.read(100, channel=(0, 1), timeout=0.4)
        assert time.monotonic() - began < 0.6

# ---------------------------------------------------------------- close, start
class UnstoppingSim(Sim):
    _close = NativeDevice._close   # as a hardware driver's: closes the handle, and nothing else

class TestClose:
    def test_close_stops_what_was_streaming(self):
        s = sim(cls=UnstoppingSim, transmit=True)
        s.start_rx()
        s.start_tx()
        s.close()
        assert s.state == {"open": False, "rx": False, "tx": False}
        s.open()
        s.start_rx()
        assert len(s.read(100, timeout=2)) == 100
        s.close()

    def test_close_goes_on_when_stopping_fails(self):
        s = sim()
        s.start_rx()
        def broken():
            raise err.Lost("unplugged")
        s._stop_rx = broken
        s._close = lambda: None
        s.close()
        assert s.state == {"open": False, "rx": False, "tx": False}

class TestStartingAChannel:
    def test_sweep_starts_the_channel_it_reads(self):
        s = sim(channels=2, cls=Sim)
        assert len(list(s.sweep([100e6], count=100, channel=1, timeout=2))) == 1
        assert not s.state["rx"]

    def test_sweep_keeps_channels_already_chosen(self):
        s = sim(channels=2, cls=Sim)
        s.start_rx(channels=(0, 1))
        s.stop_rx()
        list(s.sweep([100e6], count=100, channel=1, timeout=2))
        assert s.rx_channels == (0, 1)

    def test_sweep_adds_a_channel_a_running_stream_lacks(self):
        s = sim(channels=2, cls=Sim)
        s.start_rx(channels=(0,))
        assert len(list(s.sweep([100e6], count=100, channel=1, timeout=2))) == 1
        assert s.state["rx"] and s.rx_channels == (0, 1)
        s.stop_rx()

    def test_sweep_tunes_the_radio_back(self):
        s = sim(cls=Sim)
        s.set_rx_freq(433e6)
        assert [f for f, _ in s.sweep([100e6, 200e6], count=100, timeout=2)] == [100e6, 200e6]
        assert s.get_rx_freq() == 433e6
        s.start_rx()
        for f, _ in s.sweep([100e6], count=100, timeout=2):
            assert s.get_rx_freq() == f
        assert s.state["rx"] and s.get_rx_freq() == 433e6
        gen = s.sweep([100e6, 200e6], count=100, timeout=2)
        next(gen)
        gen.close()      # (a loop that breaks)
        assert s.get_rx_freq() == 433e6
        s.stop_rx()

    @pytest.mark.parametrize("use", ["sweep", "stream", "find_gain"])
    def test_channel_0_after_another_was_streaming(self, use):
        s = sim(channels=2, cls=Sim)
        s.start_rx(channels=(1,))
        s.stop_rx()
        if use == "sweep":
            list(s.sweep([100e6], count=100, timeout=2))
        elif use == "stream":
            with s.stream(100, timeout=2) as st:
                st.read()
        else:
            s.find_gain(count=100, timeout=2)

    def test_stream_takes_a_numpy_channel(self):
        s = sim(channels=2, cls=Sim)
        with s.stream(10, channel=np.int64(1), timeout=2) as st:
            assert len(st.read()) == 10

@pytest.mark.parametrize("chain", [None, Chain(lo=1e9, invert=True)], ids=["plain", "inverted"])
def test_sweep_offset_brings_the_signal_to_where_it_is(chain):
    s = sim(cls=Sim)
    if chain:
        s.set_chains([chain])
        s.initialize(freq=100e6, rate=2e6)
    else:
        s.set_rx_sample_rate(2e6)
    rf = 100.2e6
    s.configure(tones=[{"freq": chain.to_if(rf) if chain else rf, "level": -10}], noise=None)
    ((_, x),) = list(s.sweep([100e6], count=4096, offset=300e3, skip=1_000_000, timeout=5))
    peak = np.fft.fftfreq(4096, 1 / 2e6)[np.argmax(np.abs(np.fft.fft(x)))]
    assert peak == pytest.approx(-200e3 if chain else 200e3, abs=1e3)

# ---------------------------------------------------------------- gains
class TestStageGains:
    @pytest.mark.parametrize("call", [lambda s: s.set_rx_if_gain(3),
                                      lambda s: s.set_rx_gain_db(3, stage="IF"),
                                      lambda s: s.set_rx_gain(3 / 40, stage="IF")], ids=["stage", "db", "fraction"])
    def test_a_stage_change_is_one_event_in_the_stream(self, call):
        s = sim()
        s.start_rx()
        deliver(s, 5)
        call(s)
        deliver(s, 5)
        _, m = s.read(8000, timeout=1, meta=True)
        assert [(e.offset, e.kind, e.value) for e in m.events] == [(5000, "gain", 19)]   # (the total: the IF's 3 and the BB's 16)

    def test_a_total_gain_is_still_one_event(self):
        s = sim()
        s.start_rx()
        deliver(s, 5)
        s.set_rx_gain(units.dB(50))
        deliver(s, 5)
        _, m = s.read(8000, timeout=1, meta=True)
        assert [(e.offset, e.value) for e in m.events] == [(5000, 50)]

    def test_latest_skips_what_came_before_a_stage_change(self):
        s = sim()
        s.start_rx()
        deliver(s, 5)
        s.set_rx_if_gain(3)
        deliver(s, 1)
        timer = threading.Timer(0.1, deliver, (s, 3))
        timer.start()
        _, m = s.read(3000, timeout=2, meta=True, latest=True)
        timer.join()
        assert m.index >= 5000

    def test_the_gain_a_hook_says_it_set_is_the_gain(self):
        s = sim()
        applied = []
        s._set_rx_if_gain = lambda gain, channel=0: applied.append(gain) or gain - 0.5
        s.start_rx()
        deliver(s, 5)
        assert s.set_rx_if_gain(10) == 9.5 and applied == [10]
        assert s.get_rx_gain_db("IF") == 9.5
        assert s.set_rx_gain_db(12, stage="IF") == 11.5
        deliver(s, 1)
        _, m = s.read(6000, timeout=1, meta=True)
        assert [e.value for e in m.events] == [25.5, 27.5]   # (the totals: with the BB stage's 16)
        s.set_rx_gain(units.dB(40))
        total = s.get_rx_gain_db()
        assert total == sum(s.get_rx_gains_db().values()) == applied[-1] - 0.5 + s.get_rx_gain_db("BB")

    @pytest.mark.parametrize("call", [lambda s: s.set_tx_gain(units.dB(10)), lambda s: s.set_tx_gain(0.5),
                                      lambda s: s.set_tx_gain(), lambda s: s.set_tx_gain_db(1, stage="PA")])
    def test_transmit_gain_on_a_receiver_is_not_supported(self, call, recwarn):
        s = sim()
        with pytest.raises(err.NotSupported):
            call(s)
        assert not recwarn.list

    def test_no_stages_is_not_supported(self):
        s = sim()
        s._caps = None
        s.caps.gains["rx"] = {}
        with pytest.raises(err.NotSupported):
            Device._set_rx_gain(s, 10)

    def test_the_split_is_cached(self):
        gain_mod.split.cache_clear()
        s = sim()
        s.split_rx_gain_db(33)
        s.split_rx_gain_db(33)
        assert gain_mod.split.cache_info().hits == 1

    def test_a_table_given_as_a_list_can_be_split(self):
        stage = GainStage(0, 0, 9, 0, values=[0, 4, 9])
        assert stage.values == (0, 4, 9) and hash(stage)

    def test_an_unhashable_on_drop_is_a_value_error(self):
        s = sim()
        with pytest.raises(ValueError):
            s.read(1, on_drop=["raise"])

    @pytest.mark.parametrize("stage", [GainStage(0, 0, 10.7, 0), GainStage(0, 0, 10.3, 0), GainStage(0, -0.5, 31.5, 0),
                                       GainStage(0.5, 0, 31.5, 0), GainStage(0, 0, 10, 0)])
    def test_a_stages_values_run_from_its_least_to_its_most(self, stage):
        values = gain_mod.stage_values(stage)
        assert values[0] == stage.min and values[-1] == stage.max and max(values) <= stage.max

class _Fixed(Device):
    NAME = "fixed"
    CAPS = Capabilities(driver="", freq=[Range(1, 1e9)], rates=[Range(1, 1e8)], default_freq=1e6, default_rate=1e6)
    CAN_TRANSMIT = True
    DUPLEX = True
    def _open(self):
        return None
    def _set_tx_sample_rate(self, Fs, channel=0):
        raise err.InvalidValue("refused")

class TestRefusedRate:
    @pytest.mark.parametrize("direction", ["rx", "tx"])
    def test_a_refused_rate_leaves_the_receive_rate(self, direction):
        s = _Fixed()
        s.open()
        s.set_rx_sample_rate(2e6)
        def refuse(Fs, channel=0):
            raise err.InvalidValue("refused")
        s._set_rx_sample_rate = refuse
        with pytest.raises(err.InvalidValue):
            getattr(s, f"set_{direction}_sample_rate")(5e6)
        assert s.get_rx_sample_rate() == s._rx_rate == 2e6

# ---------------------------------------------------------------- transmitting
class Queues:
    """The transmit queues of a device, a slot's holding `room[slot]` more samples"""
    def __init__(self, s, room=(0, 0)):
        self.room = list(room)
        self.sent = [[], []]
        self.refill = None
        s._tx_write = self.write
    def write(self, samples, timeout, slot=0):
        n = min(len(samples), self.room[slot])
        if n < len(samples):
            time.sleep(max(0.0, timeout))   # (a real queue waits out the timeout for room)
        self.room[slot] -= n
        self.sent[slot].extend(np.asarray(samples[:n]).real.tolist())
        if self.refill:
            self.refill(slot)
        return n

def transmitter(channels=1, **kwargs):
    s = sim(channels=channels, transmit=True, **kwargs)
    s.start_tx(channels=tuple(range(channels)))
    return s

def in_thread(call):
    out = {}
    def run():
        try:
            out["result"] = call()
        except Exception as exc:
            out["error"] = exc
    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t, out

class TestWriteNeverHangs:
    @pytest.mark.parametrize("timeout", [None, 30])
    @pytest.mark.parametrize("end", ["stop_tx", "close"])
    def test_stopped_under_a_blocked_write(self, end, timeout):
        s = transmitter()
        s.stall_timeout = None
        Queues(s, room=(40, 0))
        t, out = in_thread(lambda: s.write(np.zeros(100, np.complex64), timeout=timeout))
        time.sleep(0.15)
        getattr(s, end)()
        t.join(1)
        assert not t.is_alive() and out == {"result": 40}

    def test_an_error_from_the_stopped_stream_is_not_raised(self):
        s = transmitter()
        def write(samples, timeout, slot=0):
            s.stop_tx()
            raise RuntimeError("queue closed")
        s._tx_write = write
        assert s.write(np.zeros(10, np.complex64)) == 0

    @pytest.mark.parametrize("timeout", [None, 30])
    def test_a_queue_nobody_takes_from_is_a_stall(self, timeout):
        s = transmitter()
        s.stall_timeout = 0.3
        s._tx_write = lambda samples, timeout, slot=0: 0
        t, out = in_thread(lambda: s.write(np.zeros(100, np.complex64), timeout=timeout))
        t.join(2)
        assert not t.is_alive() and type(out.get("error")) is err.StreamStalled
        s.stop_tx()

    @pytest.mark.parametrize("how", ["no progress", "error"])
    def test_a_device_that_is_gone_is_lost(self, how):
        s = transmitter()
        s.stall_timeout = 0.3
        s._tx_write = lambda samples, timeout, slot=0: 0
        s._rx_lost = lambda: "unplugged"
        if how == "error":
            def check():
                raise err.StreamStalled("transmit stream ended")
            s._tx_check = check
        t, out = in_thread(lambda: s.write(np.zeros(100, np.complex64)))
        t.join(2)
        assert not t.is_alive() and type(out.get("error")) is err.Lost
        s.stop_tx()

    def test_a_slow_queue_is_not_a_stall(self):
        s = transmitter()
        s.stall_timeout = 0.3
        q = Queues(s, room=(10, 0))
        q.refill = lambda slot: q.room.__setitem__(slot, 10)
        assert s.write(np.zeros(100, np.complex64)) == 100

def ramp(n):
    return np.stack((np.arange(n), np.arange(n))).astype(np.complex64)

class TestWriteChannelsTogether:
    @pytest.mark.parametrize("room", [(100, 200), (200, 100), (0, 200), (200, 0)])
    def test_a_timed_out_write_resumed_stays_aligned(self, room):
        s = transmitter(channels=2)
        q = Queues(s, room)
        x = ramp(1000)
        done = s.write(x, timeout=0.15)
        assert done == min(room)
        q.room = [10_000, 10_000]
        assert s.write(x[:, done:], timeout=1) == 1000 - done
        assert q.sent[0] == q.sent[1] == list(range(1000))

    def test_a_shorter_write_after_a_partial_one(self):
        s = transmitter(channels=2)
        q = Queues(s, (100, 30))
        assert s.write(ramp(1000), timeout=0.1) == 30
        q.room = [10_000, 10_000]
        assert s.write(ramp(1000)[:, 30:50], timeout=1) == 20
        assert s.write(ramp(1000)[:, 50:200], timeout=1) == 150
        assert q.sent[0] == q.sent[1] == list(range(200))

    def test_a_new_stream_owes_nothing(self):
        s = transmitter(channels=2)
        q = Queues(s, (100, 30))
        s.write(ramp(1000), timeout=0.1)
        s.stop_tx()
        s.start_tx()
        q.room, q.sent = [10_000, 10_000], [[], []]
        assert s.write(ramp(100)) == 100 and q.sent[0] == q.sent[1] == list(range(100))

    @pytest.mark.parametrize("channels", [1, 2])
    def test_the_timeout_is_for_the_whole_write(self, channels):
        s = transmitter(channels=channels)
        def slow(samples, timeout, slot=0):   # takes what it is given, after a wait; nothing when given no time
            if timeout == 0:
                return 0
            time.sleep(0.05 if timeout < 0 else min(timeout, 0.05))
            return len(samples) if channels > 1 else min(len(samples), 10)
        s._tx_write = slow
        began = time.monotonic()
        done = s.write(np.zeros((channels, 400_000), np.complex64), timeout=0.3)
        assert 0 < done < 400_000 and time.monotonic() - began < 0.6


# ---------------------------------------------------------------- refused values
def test_a_retune_near_the_edge_with_an_offset_is_checked_where_the_radio_goes():
    class Narrow(ManualSim):   # (rates below 2 MS/s are a DDC's, which an offset needs)
        CAPS = dataclasses.replace(Sim.CAPS, rates=[Range(2e6, 20e6)], default_rate=2e6, freq=[Range(1e6, 6e9)])
    s = sim(cls=Narrow)
    s.set_rx_sample_rate(250e3)
    s.set_rx_freq(6e9)
    s.set_rx_offset(300e3)
    centre = s.get_rx_freq()
    assert centre == 6e9 + 300e3
    assert s.set_rx_freq(centre) == centre        # the radio is at 6 GHz: in its range
    s.set_freq_correction(0.0)                    # re-applied, and nothing moves
    assert s.get_rx_freq() == centre
    with pytest.raises(err.InvalidValue):
        s.set_rx_freq(centre + 1.0)
    with pytest.raises(err.InvalidValue):         # the radio would have to go below its range
        s.set_rx_freq(1.1e6)
    assert s.get_rx_freq() == centre


class TwoPorts(ManualSim):
    port = "B"
    def _capabilities(self, caps):
        caps = super()._capabilities(caps)
        caps.antennas = {"rx": ["A", "B"], "tx": []}
        return caps
    def _get_antenna(self, direction, channel=0):
        return self.port
    def _set_antenna(self, direction, name, channel=0):
        self.port = name


@pytest.mark.parametrize("asked_first", [False, True])
def test_a_refused_retune_puts_back_the_port_the_radio_was_on(asked_first):
    s = sim(cls=TwoPorts)
    s.set_chains([Chain(port="A", usable=[Range(5e9, 2e10)]), Chain(port="B", usable=[Range(1e6, 1e9)])])
    if asked_first:
        assert s.get_rx_antenna() == "B"
    with pytest.raises(err.InvalidValue):
        s.set_rx_freq(1.5e10)    # port A would suit it, but the radio can't tune it
    assert s.port == "B" and s.get_rx_antenna() == "B"


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_a_value_that_is_not_finite_is_refused(bad):
    s = sim(cls=Sim, transmit=True)
    before = (s.get_rx_freq(), s.get_rx_sample_rate(), s.get_freq_correction(), s.get_rx_gain_db())
    stage = next(iter(s.rx_gain_stages()))
    for call in (s.set_rx_freq, s.set_tx_freq, s.set_rx_sample_rate, s.set_tx_sample_rate, s.set_freq_correction,
                 s.set_time, lambda v: s.set_rx_gain_db(v, stage), lambda v: s.start_rx(at=v)):
        with pytest.raises(err.InvalidValue):
            call(bad)
    assert (s.get_rx_freq(), s.get_rx_sample_rate(), s.get_freq_correction(), s.get_rx_gain_db()) == before
    assert not s.state["rx"]


def test_a_sweep_sets_its_gain_once_tuned(monkeypatch):
    s = sim(cls=Sim)
    tuned = []
    real = s.set_rx_gain
    monkeypatch.setattr(s, "set_rx_gain", lambda *a, **k: tuned.append(s.get_rx_freq()) or real(*a, **k))
    list(s.sweep([200e6, 300e6], count=100, gain=1.0, timeout=2))
    assert tuned == [200e6]


def test_gain_limits_that_are_not_round_numbers(recwarn):
    low, high = -4.699999809265137, 90.39999771118164   # (an RX-888's, as float32)
    s = sim()
    top = gain_mod.settings_of({"A": GainStage(0, low, high, 0, values=(low, high))})
    for g in (*top, -4.7, 90.4):
        assert low <= s._clamp_gain(g, "RX", None, low, high) <= high
    assert not [str(w.message) for w in recwarn if "gain must" in str(w.message)]
    with pytest.warns(UserWarning, match="must be greater than"):
        assert s._clamp_gain(-5, "RX", None, low, high) == low
    s.close()


@pytest.mark.parametrize("rate", [0, -1, -2.4e6])
def test_a_rate_of_nothing_or_less_is_refused_not_clamped(rate):
    s = sim()
    before = s.get_rx_sample_rate()
    with pytest.raises(err.InvalidValue, match="above 0"):
        s.set_rx_sample_rate(rate)
    assert s.get_rx_sample_rate() == before
    s.close()


def test_leaving_a_with_whose_device_was_closed_in_it():
    with pytest.raises(KeyError):
        with sim() as s:
            s.close()
            raise KeyError("the block's own")
