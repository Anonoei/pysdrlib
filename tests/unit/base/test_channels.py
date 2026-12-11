"""Channels and directions through the generic API: per-channel controls, shared synthesizers, multi-channel streams

On the B210 over its fake driver (two channels each way, one synthesizer per direction), and on single-channel
devices, which must refuse a second channel.
"""
import numpy as np
import pytest

from pysdrlib import units
from pysdrlib import err
from pysdrlib.base.caps import Chain, Port

from support.devices import BY_NAME, SAMPLES, fake_lib

@pytest.fixture
def b210(monkeypatch):
    spec = BY_NAME["uhd"]
    monkeypatch.setattr(spec.device_module, "lib", fake_lib(spec))
    d = spec.device_class()
    d.open()
    d.device._returns = {**d.device._returns}   # tests may add to it: not the spec's dict
    return d

def calls(d, name):
    return d.device.of(name)

class TestTuning:
    def test_a_frequency_moves_its_directions_synthesizer(self, b210):
        assert b210.set_rx_freq(433e6, channel=1) == 433e6
        assert (433e6, 1) in calls(b210, "set_rx_freq") and not calls(b210, "set_tx_freq")   # the receiver only
        for ch in (0, 1):   # one LO per direction: channel 0 moved too
            assert b210.get_rx_freq(ch) == 433e6 and b210.get_tx_freq(ch) is None
        b210.set_tx_freq(433e6, channel=1)
        for ch in (0, 1):
            assert b210.get_tx_freq(ch) == 433e6

    def test_every_channel_is_tuned_alike(self, b210):
        b210.set_rx_freq(100e6)   # channel 1's DSP too: tuned apart by a fraction of a hertz, they drift in phase
        assert (100e6, 0) in calls(b210, "set_rx_freq") and (100e6, 1) in calls(b210, "set_rx_freq")
        b210.set_tx_freq(100e6)
        assert not calls(b210, "set_tx_freq")   # (the transmitter is tuned when a transmit stream starts: its first tuning puts a carrier on the air)
        b210.start_tx()
        assert (100e6, 0) in calls(b210, "set_tx_freq") and (100e6, 1) in calls(b210, "set_tx_freq")
        b210.stop_tx()

    def test_one_direction(self, b210):
        b210.set_rx_freq(100e6)
        b210.device.calls.clear()
        b210.set_tx_freq(915e6)
        assert not calls(b210, "set_tx_freq")
        b210.start_tx()
        assert calls(b210, "set_tx_freq") == [(915e6, 0), (915e6, 1)] and not calls(b210, "set_rx_freq")
        b210.stop_tx()
        assert b210.get_rx_freq() == 100e6 and b210.get_rx_freq() == 100e6
        assert b210.get_tx_freq(1) == 915e6

    def test_rates_per_direction(self, b210):
        b210.set_rx_sample_rate(10e6)
        assert b210.set_tx_sample_rate(4e6) == 4e6
        assert calls(b210, "set_tx_rate")[-2:] == [(4e6, 0), (4e6, 1)]   # every channel of the stream
        assert b210.get_rx_sample_rate() == 10e6 and b210.get_tx_sample_rate(channel=1) == 4e6

    def test_freq_correction_retunes_each_synthesizer(self, b210):
        b210.set_rx_freq(100e6)
        b210.set_tx_freq(915e6)
        b210.device.calls.clear()
        b210.set_freq_correction(10.0)
        assert not calls(b210, "set_tx_freq")   # (the transmitter's follows at its next start)
        b210.start_tx()
        b210.stop_tx()
        for name, f in (("set_rx_freq", 100e6), ("set_tx_freq", 915e6)):   # every channel of each synthesizer
            assert [c for c, in [(ch,) for _, ch in calls(b210, name)]] == [0, 1]
            assert all(v == pytest.approx(f / (1 + 10e-6)) for v, _ in calls(b210, name))
        assert b210.get_rx_freq() == 100e6

    def test_single_lo_devices_tune_both_directions(self, monkeypatch):
        spec = BY_NAME["hackrf"]
        monkeypatch.setattr(spec.device_module, "lib", fake_lib(spec))
        d = spec.device_class()
        d.open()
        d.set_tx_freq(915e6)
        assert d.caps.shared["freq"] == "device" and d.get_rx_freq() == 915e6 and d.device.of("set_freq")[-1] == (915_000_000,)

class TestPerChannelControls:
    def test_gain(self, b210):
        assert b210.set_rx_gain(units.dB(20), channel=1) is not None and b210.get_rx_gain_db(channel=1) == 20
        assert calls(b210, "set_rx_gain")[-1] == (20.0, 1)
        assert b210.get_rx_gain_db(channel=1) == 20 and b210.get_rx_gain_db(channel=0) != 20
        b210.set_tx_gain(1.0, channel=1)
        assert calls(b210, "set_tx_gain")[-1] == (89.75, 1)

    def test_bandwidth_antenna_agc_settings(self, b210):
        b210.set_rx_bandwidth(1e6, channel=1)
        b210.set_rx_antenna("TX/RX", channel=1)
        b210.set_rx_gain_mode("agc", channel=1)
        b210.set_setting("dc_offset_auto", False, channel=1)
        assert calls(b210, "set_rx_bandwidth")[-1] == (1e6, 1) and b210.get_rx_bandwidth(channel=1) == 1e6
        assert calls(b210, "set_rx_antenna")[-1] == ("TX/RX", 1) and b210.get_rx_antenna(channel=1) == "TX/RX"
        assert calls(b210, "set_rx_agc")[-1] == (True, 1) and b210.get_rx_gain_mode(channel=1) == "agc"
        assert calls(b210, "set_rx_dc_offset")[-1] == (False, 1) and b210.get_setting("dc_offset_auto", channel=1) is False
        assert all(ch == 1 for _, ch in calls(b210, "set_rx_antenna")) and b210.get_rx_gain_mode(channel=0) == "manual"

    def test_no_third_channel(self, b210):
        for call in (lambda: b210.set_rx_gain(units.dB(10), channel=2), lambda: b210.set_rx_freq(1e9, channel=2),
                     lambda: b210.start_rx(channels=(0, 2))):
            with pytest.raises(err.InvalidValue):
                call()

    @pytest.mark.parametrize("name", ["hackrf", "rtl_sdr", "extio"])
    def test_single_channel_devices_refuse_a_second(self, name, monkeypatch):
        spec = BY_NAME[name]
        monkeypatch.setattr(spec.device_module, "lib", fake_lib(spec))
        d = spec.device_class()
        d.open()
        with pytest.raises(err.InvalidValue):
            d.start_rx(channels=(0, 1))
        with pytest.raises(err.InvalidValue):
            d.set_rx_gain(units.dB(10), channel=1)

class TestStreams:
    def test_both_channels_together(self, b210, spec=BY_NAME["uhd"]):
        b210.start_rx(channels=(0, 1))
        assert calls(b210, "set_rx_channels")[-1] == ([0, 1],) and b210.rx_channels == (0, 1)
        assert calls(b210, "set_rx_buffer")[-1][1] == 2   # a queue per channel
        raw, _ = spec.raw()
        for _ in range(4):
            b210.device.deliver(raw)
        x, metas = b210.read(6, timeout=1, meta=True, channel=(0, 1))
        assert x.shape == (2, 6) and [m.index for m in metas] == [0, 0] and [m.channel for m in metas] == [0, 1]
        assert np.allclose(x[0], np.tile(SAMPLES, 3), atol=spec.atol) and np.allclose(x[1], x[0])

    def test_rows_start_at_the_same_instant(self, b210, spec=BY_NAME["uhd"]):
        b210.start_rx(channels=(0, 1))
        raw, _ = spec.raw()
        for _ in range(6):
            b210.device.deliver(raw)
        b210.read(3, timeout=1, channel=1)                # channel 1 is ahead of channel 0 now
        x, metas = b210.read(4, timeout=1, meta=True, channel=(0, 1))
        assert [m.index for m in metas] == [3, 3] and np.allclose(x[0], x[1])

    def test_one_channel_of_a_stream(self, b210, spec=BY_NAME["uhd"]):
        b210.start_rx(channels=(1,))
        raw, _ = spec.raw()
        b210.device.deliver(raw)
        assert len(b210.read(2, timeout=1, channel=1)) == 2
        with pytest.raises(err.InvalidValue):
            b210.read(2, timeout=0.1, channel=0)          # not in the stream

    def test_stream_object_takes_channels(self, b210, spec=BY_NAME["uhd"]):
        raw, _ = spec.raw()
        with b210.stream(4, timeout=1, channel=(0, 1)) as s:
            for _ in range(3):
                b210.device.deliver(raw)
            assert s.read().shape == (2, 4) and b210.rx_channels == (0, 1)
        assert not b210.state["rx"]

    def test_two_channels_need_a_rate_usb_carries(self, b210):
        b210.set_rx_sample_rate(40e6)
        with pytest.warns(Warning):
            b210.start_rx(channels=(0, 1))

class TestReceiveOrder:
    """A radio whose streams of several channels come back in the wrong order: the driver is asked for them so"""

    @staticmethod
    def asked(d):
        return calls(d, "set_rx_channels")[-1][0]

    def test_two_channels_are_asked_for_in_the_corrected_order(self, b210):
        b210.set_rx_order([1, 0])
        b210.start_rx(channels=(0, 1))
        assert self.asked(b210) == [1, 0] and b210.rx_channels == (0, 1) and b210.get_rx_order() == (1, 0)
        b210.stop_rx()
        b210.start_rx(channels=(1, 0))
        assert self.asked(b210) == [0, 1] and b210.rx_channels == (1, 0)

    def test_one_channel_is_not_reordered(self, b210):
        b210.set_rx_order([1, 0])
        b210.start_rx(channels=1)
        assert self.asked(b210) == [1]

    def test_channels_already_chosen_get_the_new_order(self, b210):
        b210.start_rx(channels=(0, 1))
        b210.stop_rx()
        b210.set_rx_order([1, 0])
        b210.start_rx()
        assert self.asked(b210) == [1, 0]
        b210.stop_rx()
        b210.set_rx_order(None)
        assert self.asked(b210) == [0, 1] and b210.get_rx_order() is None

    def test_orders_that_are_refused(self, b210):
        for order in ([0], [0, 0], [1, 2]):
            with pytest.raises(err.InvalidValue):
                b210.set_rx_order(order)
        b210.start_rx()
        with pytest.raises(err.InvalidValue):
            b210.set_rx_order([1, 0])


class TestTransmitChannels:
    def test_rows_go_to_their_channels_in_step(self, b210):
        queued = []
        b210.device._returns["write_tx"] = lambda x, timeout, slot=0: queued.append((slot, len(x))) or len(x)
        b210.device._returns["tx_error"] = lambda: ""
        b210.start_tx(channels=(0, 1))
        assert calls(b210, "set_tx_channels")[-1] == ([0, 1],)
        n = 40000
        assert b210.write(np.zeros((2, n), np.complex64)) == n
        assert [s for s, _ in queued] == [0, 1] * 3            # chunk by chunk, alternating
        assert sum(k for s, k in queued if s == 0) == n == sum(k for s, k in queued if s == 1)

    def test_shape_must_match_the_channels(self, b210):
        b210.device._returns["tx_error"] = lambda: ""
        b210.start_tx(channels=(0, 1))
        with pytest.raises(ValueError):
            b210.write(np.zeros(8, np.complex64))               # one row for two channels
        with pytest.raises(err.InvalidValue):
            b210.write(np.zeros(8, np.complex64), channel=3)

    def test_receive_only_devices(self, monkeypatch):
        spec = BY_NAME["rtl_sdr"]
        monkeypatch.setattr(spec.device_module, "lib", fake_lib(spec))
        d = spec.device_class()
        d.open()
        with pytest.raises(err.NotSupported):
            d.start_tx()


PORTS = {"RX1": Port(0, rx="RX2"), "RX2": Port(1, rx="RX2"),
         "TRX1": Port(0, rx="TX/RX", tx="TX/RX"), "TRX2": Port(1, rx="TX/RX", tx="TX/RX")}


class TestPorts:
    """A B210's four connectors by the names printed on them"""

    @pytest.fixture
    def sdr(self, b210):
        b210.set_ports(PORTS)
        return b210

    def test_two_ports_pick_channels_and_connectors(self, sdr):
        sdr.start_rx(ports=("RX1", "TRX2"))
        assert sdr.rx_channels == (0, 1) and sdr.rx_ports == ("RX1", "TRX2")
        assert calls(sdr, "set_rx_antenna")[-2:] == [("RX2", 0), ("TX/RX", 1)]

    def test_ports_in_reverse_order(self, sdr):
        sdr.start_rx(ports=("TRX2", "RX1"))
        assert sdr.rx_channels == (1, 0) and sdr.rx_ports == ("TRX2", "RX1")

    def test_two_ports_of_one_channel(self, sdr):
        with pytest.raises(err.InvalidValue):
            sdr.start_rx(ports=("RX1", "TRX1"))

    def test_a_refused_start_changes_no_antenna(self, sdr):
        before = list(calls(sdr, "set_rx_antenna"))
        with pytest.raises(err.InvalidValue):
            sdr.start_rx(ports=("TRX1", "nope"))
        assert calls(sdr, "set_rx_antenna") == before and sdr.get_rx_antenna() is None

    def test_read_by_port(self, sdr, spec=BY_NAME["uhd"]):
        sdr.start_rx(ports=("RX1", "TRX2"))
        raw, _ = spec.raw()
        for _ in range(8):
            sdr.device.deliver(raw)
        assert np.allclose(sdr.read(4, timeout=1, port="RX1"), np.tile(SAMPLES, 2), atol=spec.atol)
        assert sdr.read(4, timeout=1, port=("RX1", "TRX2")).shape == (2, 4)
        for kwargs in ({"port": "TRX1"}, {"port": "RX1", "channel": 0}, {"port": "nope"}):
            with pytest.raises(err.InvalidValue):
                sdr.read(4, timeout=0.1, **kwargs)

    def test_port_chains_follow_the_antenna_selected(self, sdr):
        """A file's port-named chain is one of the driver's antenna on that channel alone"""
        from pysdrlib.remote import frontends
        chains = frontends.parse({"radio": [{"driver": "uhd", "ports": {
            "RX1": {"channel": 0, "rx": "RX2"}, "RX2": {"channel": 1, "rx": "RX2"}, "TRX1": {"channel": 0, "rx": "TX/RX"}},
            "chain": [{"port": "RX1"}, {"port": "RX2"}, {"port": "TRX1", "lo": 1e9}]}]}).chains_for("uhd")
        sdr.set_chains(chains)
        sdr.set_rx_antenna("TX/RX", 0)
        sdr.set_rx_antenna("RX2", 1)
        assert sdr.get_rx_context(0).chain.name == "TRX1" and sdr.get_rx_context(1).chain.name == "RX2"
        sdr.set_rx_antenna("RX2", 0)
        assert sdr.get_rx_context(0).chain.name == "RX1"

    def test_transmit_ports(self, sdr):
        sdr.start_tx(ports=("TRX1", "TRX2"))
        assert sdr.tx_channels == (0, 1) and sdr.tx_ports == ("TRX1", "TRX2")
        sdr.stop_tx()
        with pytest.raises(err.InvalidValue):
            sdr.start_tx(ports="RX1")


class TestReopening:
    def test_a_reopened_radio_is_back_on_the_ports_it_says(self, b210):
        """The new handle is switched to them, so `read(port=...)` can be believed"""
        b210.set_ports(PORTS)
        b210.set_rx_order([1, 0])
        b210.start_rx(ports=("TRX1", "TRX2"))
        b210.start_tx(ports=("TRX1", "TRX2"))
        b210.stop_rx()
        b210.stop_tx()
        b210.close()
        b210.open()
        assert calls(b210, "set_rx_antenna") == [("TX/RX", 0), ("TX/RX", 1)]
        assert calls(b210, "set_tx_antenna") == [("TX/RX", 0), ("TX/RX", 1)]
        assert calls(b210, "set_rx_channels")[-1] == ([1, 0],) and calls(b210, "set_tx_channels")[-1] == ([0, 1],)
        assert b210.rx_ports == ("TRX1", "TRX2")


def test_a_radio_that_streams_two_channels_one_way_refuses_a_receive_order(monkeypatch):
    spec = BY_NAME["bladerf"]
    monkeypatch.setattr(spec.device_module, "lib", fake_lib(spec))
    d = spec.device_class()
    d.open()
    with pytest.raises(err.NotSupported):
        d.set_rx_order([1, 0])
    d.set_rx_order([0, 1])
    d.set_rx_order(None)
    d.start_rx(channels=(0, 1))
    assert calls(d, "set_rx_channels")[-1] == ([0, 1],)


def test_a_start_the_driver_refuses_changes_no_antenna(b210):
    b210.set_ports(PORTS)
    b210.strict = True
    b210.set_rx_sample_rate(40e6)               # more than USB carries on two channels
    with pytest.raises(err.InvalidValue):
        b210.start_rx(ports=("RX1", "TRX2"))
    assert not calls(b210, "set_rx_antenna") and b210.rx_channels == (0,) and not b210.state["rx"]


def test_other_ports_while_streaming_are_refused_not_ignored(b210):
    b210.set_ports(PORTS)
    for start, streaming in ((b210.start_rx, ("TRX1",)), (b210.start_tx, ("TRX1",))):
        start(ports=streaming)
        with pytest.raises(err.InvalidValue):
            start(ports="TRX2")
        start(ports="TRX1")                     # what it is doing already: as `channels=`, nothing to do
    assert b210.rx_ports == ("TRX1",) and b210.tx_ports == ("TRX1",)


def test_a_receive_order_for_another_channel_count_is_forgotten_at_reopen(caplog):
    import pysdrlib
    sdr = pysdrlib.device("sim", channels=2)
    sdr.open()
    sdr.set_rx_order([1, 0])
    sdr.close()
    sdr.open(channels=4)
    with sdr:
        assert "receive order" in caplog.text
        assert sdr.get_rx_order() is None
        sdr.start_rx(channels=(2, 3))


def test_the_simulator_streams_what_it_is_asked_for():
    """So a receive order shows there as it does on a radio: its channels are each turned by 90 degrees more"""
    import pysdrlib
    with pysdrlib.open("sim", channels=2) as sdr:
        rows = {}
        for order in (None, [1, 0]):
            sdr.set_rx_order(order)
            sdr.start_rx(channels=(0, 1))
            x = sdr.read(256, timeout=5, channel=(0, 1))
            sdr.stop_rx()
            rows[order is None] = x
        turn = lambda x: np.mean(x[1] * np.conj(x[0]))
        assert np.angle(turn(rows[True])) == pytest.approx(np.pi / 2, abs=0.05)
        assert np.angle(turn(rows[False])) == pytest.approx(-np.pi / 2, abs=0.05)
