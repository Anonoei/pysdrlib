"""stream(context=True): RxMeta.context on the first block and on one a setting changed in"""
import pysdrlib
from pysdrlib import units


def test_the_first_block_and_a_changed_one_carry_how_they_were_received():
    with pysdrlib.open("sim", realtime=False) as sdr:
        sdr.initialize(freq=100e6, rate=1e6)
        with sdr.stream(4096, meta=True, context=True) as s:
            got = []
            for i, (x, m) in enumerate(s):
                if i == 2:
                    sdr.set_rx_gain(units.dB(10), flush=False)
                got.append(m)
                if len(got) > 60:
                    break
        assert got[0].context is not None and got[0].context.freq == 100e6
        assert got[1].context is None
        changed = [m for m in got if any(e.kind == "gain" for e in m.events)]
        assert changed and changed[0].context is not None


def test_without_it_there_is_none():
    with pysdrlib.open("sim", realtime=False) as sdr:
        with sdr.stream(1024, meta=True) as s:
            assert next(iter(s))[1].context is None
