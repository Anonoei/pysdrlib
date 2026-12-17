"""Choosing a radio by program, serial, and what it needs (pysdrlib.choose and the server's open)"""
import sys

import pytest

import pysdrlib
from pysdrlib import err
from pysdrlib.base.caps import Capabilities, Range
from pysdrlib.devices import DeviceInfo
from pysdrlib import choose
from pysdrlib.remote import Client, Server, inventory

SIM = {"realtime": False, "block_samples": 8192}


@pytest.fixture(autouse=True)
def _mdns_alone(mdns_alone):
    yield


def caps(freq=((1e6, 6e9),), rates=((1e6, 20e6),), tx=0, rx=1, bw=()):
    return Capabilities(driver="x", channels={"rx": rx, "tx": tx}, freq=[Range(*r) for r in freq],
                        rates=[Range(*r) for r in rates], bandwidths={"rx": [Range(*r) for r in bw], "tx": []})


# --- the pure part --- #
def test_a_radio_meets_a_need_inside_its_limits():
    c = caps()
    assert choose.met(c, {"freq": 433e6, "rate": 10e6, "bandwidth": 10e6, "channels": 1})
    assert choose.met(c, {"freq": [88e6, 108e6]})


def test_each_limit_it_misses_is_named():
    c = caps()
    bad = choose.problems(c, {"freq": 7e9, "rate": 40e6, "channels": 2, "tx": True})
    assert len(bad) == 4
    assert any("cannot tune 7 GHz" in b for b in bad) and any("cannot transmit" in b for b in bad)


def test_a_span_must_fit_one_tuning_range():
    c = caps(freq=((1e6, 100e6), (200e6, 300e6)))
    assert choose.met(c, {"freq": [10e6, 90e6]})
    assert not choose.met(c, {"freq": [90e6, 210e6]})


def test_bandwidth_is_the_filter_where_there_is_one_else_the_rate():
    assert choose.met(caps(bw=((1e6, 8e6),)), {"bandwidth": 8e6})
    assert not choose.met(caps(bw=((1e6, 8e6),)), {"bandwidth": 10e6})
    assert not choose.met(caps(), {"bandwidth": 30e6})


def test_a_limit_a_radio_does_not_declare_is_met():
    assert choose.met(Capabilities(driver="x"), {"freq": 1e12, "rate": 1e12})


def test_a_span_crosses_ranges_that_touch():
    c = caps(freq=((1e6, 100e6), (100e6, 6e9)))
    assert choose.met(c, {"freq": [50e6, 200e6]})
    assert choose.granted(c, {"freq": [50e6, 200e6]}) == {"freq": [50e6, 200e6]}


def test_granted_span_stays_in_one_stretch():
    c = caps(freq=((1e6, 100e6), (200e6, 6e9)))
    (lo, hi), = choose.granted(c, {"freq": [50e6, 300e6]}).values()
    assert choose.met(c, {"freq": [lo, hi]})


def test_unknown_capabilities_rank_after_known():
    unknown, fits, off = Capabilities(driver="x"), caps(), caps(rates=((1e6, 5e6),))
    want = {"rate": 20e6}
    assert choose.rank(fits, want) < choose.rank(off, want) < choose.rank(unknown, want)
    assert choose.rank(None, want) > choose.rank(off, want)


def test_more_rate_than_wanted_is_no_miss():
    fast = caps(rates=((2e6, 20e6),))
    assert choose.score(fast, {"rate": 1e6})[0] == 0
    assert 0 < choose.shortfall(fast, {"rate": 1e6}) < 0.2


def test_fewest_keys_missed_beats_smallest_total():
    # two keys each a little off, against one key missed by half
    two = caps(freq=((1e6, 90e6),), rates=((1e6, 18e6),))
    one = caps(freq=((1e6, 6e9),), rates=((1e6, 10e6),))
    want = {"freq": 100e6, "rate": 20e6}
    assert choose.score(two, want)[0] == 2 and choose.score(one, want)[0] == 1
    assert choose.rank(one, want) < choose.rank(two, want)


def test_a_radio_that_can_transmit_beats_one_that_cannot():
    tx, rx = caps(rates=((2e6, 20e6),), tx=1), caps(rates=((225e3, 3.2e6),))
    want = {"rate": 1e6, "tx": True}
    assert choose.rank(tx, want) < choose.rank(rx, want)


def test_granted_is_the_nearest_it_can_do():
    g = choose.granted(caps(), {"freq": 7e9, "rate": 40e6, "channels": 3})
    assert g == {"freq": 6e9, "rate": 20e6, "channels": 1}


def test_shortfall_orders_radios():
    near, far = caps(rates=((1e6, 20e6),)), caps(rates=((1e6, 5e6),))
    want = {"rate": 20e6}
    assert choose.shortfall(near, want) == 0 < choose.shortfall(far, want)


def test_nonsense_is_refused():
    for spec in ({"colour": 1}, {"freq": [2, 1]}, {"rate": -1}, {"channels": 0}, [1], {"rate": float("nan")},
                 {"rate": float("inf")}, {"rate": "fast"}, {"tx": "maybe"}, {"channels": 1.9}, {"freq": [1]}, {"freq": ["a", 2]}):
        with pytest.raises(ValueError):
            choose.normalize(spec)


def test_strings_from_a_command_line_are_understood():
    assert choose.normalize({"tx": "false", "freq": ["9e6", "10e6"], "rate": "2e6"}) == {"tx": False, "freq": [9e6, 10e6], "rate": 2e6}
    assert choose.normalize({"tx": 1, "channels": 2.0}) == {"tx": True, "channels": 2}


def test_the_cli_parses_a_span_and_a_flag():
    from pysdrlib.remote import cli
    assert cli._need("freq=430e6:440e6") == ("freq", [430e6, 440e6])
    assert cli._need("tx=true") == ("tx", True)   # a flag is a bool (choose.normalize takes either)
    assert choose.normalize(dict([cli._need("freq=430e6:440e6"), cli._need("tx=true")])) == {"freq": [430e6, 440e6], "tx": True}


def test_a_faster_radio_will_do_but_a_slower_one_will_not():
    discrete = caps(rates=((8e6, 8e6), (16e6, 16e6), (32e6, 32e6)))
    assert choose.met(discrete, {"rate": 16e6})
    assert choose.met(discrete, {"rate": 20e6}) and choose.granted(discrete, {"rate": 20e6})["rate"] == 32e6   # it runs faster; the client decimates
    assert choose.problems(discrete, {"rate": 40e6}) == ["top sample rate is 32 MHz, not 40 MHz"]
    assert choose.granted(discrete, {"rate": 40e6})["rate"] == 32e6     # the nearest it has, short of it
    assert choose.met(caps(rates=((2e6, 20e6),)), {"rate": 1e6})        # inside the range, below its lowest: it runs at its lowest
    assert choose.granted(caps(rates=((2e6, 20e6),)), {"rate": 1e6})["rate"] == 2e6
    assert choose.met(caps(rates=((2e6, 20e6),)), {"rate": 20e6})
    stepped = caps(rates=((0, 20e6, 1e6),))
    assert choose.granted(stepped, {"rate": 3.5e6})["rate"] == 4e6     # the next step up, never down


def test_the_radio_nearest_above_a_rate_comes_first():
    exact, discrete = caps(rates=((2e6, 20e6),)), caps(rates=((8e6, 8e6), (16e6, 16e6), (32e6, 32e6)))
    far = caps(rates=((50e6, 50e6),))
    need = {"rate": 20e6}
    assert choose.rank(exact, need) < choose.rank(discrete, need) < choose.rank(far, need)
    assert not choose.score(discrete, need)[0]      # faster is not a miss


def test_rtl_declares_its_rate_gap():
    try:
        from pysdrlib.rtl_sdr.rtlsdr import RTLSDR
    except ImportError as exc:      # its compiled extension is not built on every platform (as in tests/support/devices.py)
        pytest.skip(f"rtl_sdr unavailable: {exc}")
    c = RTLSDR.CAPS
    assert choose.problems(c, {"rate": 2.4e6}) == []
    assert choose.granted(c, {"rate": 500e3})["rate"] == 900_001       # the next rate up, across the gap


# --- through a server --- #
pytestmark_zmq = pytest.mark.skipif(sys.platform == "win32", reason="ZeroMQ has no ipc:// transport on Windows")


@pytest.fixture
def server(tmp_path, monkeypatch):
    units = [DeviceInfo("sim", "Sim A", "AAA", 0, {"serial": "AAA"}), DeviceInfo("sim", "Sim B", "BBB", 1, {"serial": "BBB"})]
    monkeypatch.setattr("pysdrlib.remote.server.devices.find", lambda *a, **k: list(units))
    with Server(f"ipc://{tmp_path}/c2", devices=["sim"], lease=0) as s:
        yield s


def connect(server, device="", **kw):
    kw.setdefault("init_kwargs", SIM)
    return pysdrlib.open(f"{server.endpoint}/{device}", **kw)


@pytestmark_zmq
def test_the_program_is_shown_to_whoever_lists(server):
    sdr = connect(server, "sim", program="pyspecan")
    try:
        with Client(server.endpoint) as c:
            (d,) = c.list()
        assert d["program"] == "pyspecan" and d["controlled"]
        sdr.release()
        with Client(server.endpoint) as c:
            assert c.list()[0]["program"] is None
    finally:
        sdr.close()


@pytestmark_zmq
def test_a_serial_picks_the_unit_and_it_is_then_taken(server):
    b = connect(server, serial="BBB", program="rec")
    try:
        with Client(server.endpoint) as c:
            avail = {a["serial"]: a["hosted"] for a in c.available()}
        assert avail == {"AAA": None, "BBB": b.id}
        a = connect(server, "sim", serial="AAA")      # BBB is in use: only AAA fits anyway
        a.close()
        with pytest.raises(err.NoDevice):
            connect(server, serial="BBB")             # nobody can have BBB twice
    finally:
        b.close()


@pytestmark_zmq
def test_no_driver_needed_when_the_need_picks_it(server):
    sdr = connect(server, need={"freq": 433e6, "rate": 2e6}, want={"rate": 10e6}, program="x")
    try:
        assert sdr.type == "sim" and sdr.is_controller
        assert sdr.granted["rate"] == 10e6
        sdr.initialize(freq=433e6, rate=10e6)
    finally:
        sdr.close()


@pytestmark_zmq
def test_no_device_says_why_across_the_wire(server, tmp_path, monkeypatch):
    with pytest.raises(err.NoDevice) as e:
        connect(server, need={"freq": 50e9})
    assert e.value.reason == "unmet"
    with pytest.raises(err.NoDevice) as e:
        connect(server, "nosuchdriver")
    assert e.value.reason == "no_type"
    a, b = connect(server, serial="AAA"), connect(server, serial="BBB")
    try:
        with pytest.raises(err.NoDevice) as e:
            connect(server, need={"freq": 100e6})   # both attached radios have a controller
        assert e.value.reason == "none_free"
    finally:
        a.close()
        b.close()
    monkeypatch.setattr("pysdrlib.remote.server.devices.find", lambda *a, **k: [])
    with Server(f"ipc://{tmp_path}/empty", devices=["sim"], lease=0) as empty:
        with pytest.raises(err.NoDevice, match="attached: none") as e:
            pysdrlib.open(f"{empty.endpoint}/", need={"freq": 100e6})
        assert e.value.reason == "none_attached"
        sdr = pysdrlib.open(f"{empty.endpoint}/sim", init_kwargs=SIM)   # what to do then: open a type it has
        sdr.close()


@pytestmark_zmq
def test_a_need_nothing_meets_names_why(server):
    with pytest.raises(err.NoDevice, match=r"sim: .*cannot tune"):
        connect(server, need={"freq": 50e9})
    assert not server.workers      # nothing was opened for it


@pytestmark_zmq
def test_a_free_hosted_radio_is_taken_over_for_a_need(server, monkeypatch):
    monkeypatch.setattr("pysdrlib.remote.server.devices.find", lambda *a, **k: [])    # no other unit to open
    worker, _ = server.open_device("sim", init_kwargs=SIM)      # a client left it open
    sdr = connect(server, need={"rate": 1e6}, program="late")
    try:
        assert sdr.id == worker.id and worker.program == "late"
    finally:
        sdr.close()


@pytestmark_zmq
def test_attaching_and_claiming_say_who(server, caplog):
    worker, _ = server.open_device("sim", init_kwargs=SIM)
    ctl = connect(server, worker.id, claim=True, program="tuner", init_kwargs=None)
    try:
        assert worker.program == "tuner"
    finally:
        ctl.close()


@pytestmark_zmq
def test_a_need_the_open_unit_cannot_meet_moves_on(server, monkeypatch):
    """The class says it fits, the opened unit refines that and does not: nothing is left open and the error says why"""
    import pysdrlib.remote.server as srv
    real = srv.choose.problems
    calls = []

    def problems(c, spec):
        calls.append(c)
        return ["refined away"] if len(calls) > 2 else real(c, spec)     # the two unit checks pass, the live ones do not
    monkeypatch.setattr(srv.choose, "problems", problems)
    with pytest.raises(err.NoDevice, match="refined away"):
        connect(server, need={"rate": 1e6})
    assert not server.workers


class _Narrow:
    """Makes the first unit opened run at 1 MS/s only once open, as a driver with discrete rates does"""
    done = False


@pytestmark_zmq
def test_an_open_unit_that_does_less_of_want_hands_over_to_the_next(server, monkeypatch):
    from pysdrlib.sim.sim import Sim
    real, state = Sim._capabilities, _Narrow()

    def narrow(self, c):
        c = real(self, c)
        if not state.done:
            state.done = True
            c.rates = [Range(1e6, 1e6)]
        return c
    monkeypatch.setattr(Sim, "_capabilities", narrow)
    sdr = connect(server, need={"rate": 1e6}, want={"rate": 10e6}, program="x")
    try:
        assert sdr.granted["rate"] == 10e6
        assert len(server.workers) == 1     # the one that could not do it was closed
    finally:
        sdr.close()


@pytestmark_zmq
def test_a_unit_that_does_less_is_kept_when_nothing_is_better(server, monkeypatch):
    from pysdrlib.sim.sim import Sim
    real = Sim._capabilities

    def narrow(self, c):
        c = real(self, c)
        c.rates = [Range(1e6, 1e6)]
        return c
    monkeypatch.setattr(Sim, "_capabilities", narrow)
    sdr = connect(server, want={"rate": 10e6}, program="x", serial="AAA")
    try:
        assert sdr.granted["rate"] == 1e6
    finally:
        sdr.close()


@pytestmark_zmq
def test_a_unit_with_a_converter_is_the_one_that_reaches_the_frequency(tmp_path, monkeypatch):
    from pysdrlib.base.caps import Chain
    from pysdrlib.remote import frontends
    units = [DeviceInfo("sim", "Sim A", "AAA", 0, {"serial": "AAA"}), DeviceInfo("sim", "Sim B", "BBB", 1, {"serial": "BBB"})]
    monkeypatch.setattr("pysdrlib.remote.server.devices.find", lambda *a, **k: list(units))
    fe = frontends.Frontends([({"serial": "BBB"}, [Chain(lo=9.75e9, antenna="ANT500", name="lnb")])])
    with Server(f"ipc://{tmp_path}/c2", devices=["sim"], lease=0, frontends=fe) as server:
        sdr = connect(server, need={"freq": 12e9}, program="x")     # only B, behind the LNB, reaches 12 GHz
        try:
            assert sdr.granted["freq"] == 12e9 and sdr.granted["if_freq"] == 2.25e9 and sdr.granted["antenna"] == "ANT500"
            assert sdr.caps.chains[0].describe()["kind"] == "whip"      # what the client sees of its antenna
            (chain,) = server.workers[sdr.id].status()["chains"]       # what `list` shows
            assert chain["antenna"]["name"] == "ANT500" and chain["lo"] == 9.75e9
        finally:
            sdr.close()


# --- across servers (pysdrlib.remote.discovery.rank, and connect with no address) --- #
def _servers(tmp_path, monkeypatch, layout):
    """Servers named by `layout`'s keys, each with the sim units it lists as (serial, LO or None); `discover` finds them all.
    A unit with an LO sits behind that converter (an LNB at 9.75 GHz, say). -> ({name: Server}, the `discover` result)"""
    from pysdrlib.base.caps import Chain
    from pysdrlib.remote import frontends
    servers = {}
    for name, units in layout.items():
        infos = [DeviceInfo("sim", f"Sim {sn}", sn, i, {"serial": sn}) for i, (sn, _) in enumerate(units)]
        fe = frontends.Frontends([({"serial": sn}, [Chain(lo=lo, antenna="ANT500", name="lnb")]) for sn, lo in units if lo])
        s = servers[name] = Server(f"ipc://{tmp_path}/{name}", devices=["sim"], lease=0, frontends=fe)
        def scan(s=s, infos=infos):
            s.attached._found = {inventory.key(i): i for i in infos}
            return list(infos)
        s.scan = scan
        s.start()
    found = [{"name": name, "address": s.endpoint, "addresses": [s.endpoint], "host": "test", "kind": "server",
              "proto": 3, "version": pysdrlib.__version__} for name, s in servers.items()]
    monkeypatch.setattr("pysdrlib.remote.discovery.discover", lambda *a, **k: list(found))
    return servers, found


@pytest.fixture
def two_servers(tmp_path, monkeypatch):
    """`plain` has sim unit AAA; `lnb` has sim unit BBB behind a 9.75 GHz LNB, so only it reaches 12 GHz"""
    servers, found = _servers(tmp_path, monkeypatch, {"plain": [("AAA", None)], "lnb": [("BBB", 9.75e9)]})
    try:
        yield servers, found
    finally:
        for s in servers.values():
            s.stop()


@pytestmark_zmq
def test_rank_puts_the_server_that_reaches_the_frequency_first(two_servers):
    from pysdrlib.remote import discovery
    servers, found = two_servers
    choices, hosting, reasons = discovery.rank(found, need={"freq": 12e9})
    assert [c["name"] for c in choices] == ["lnb"] and not hosting
    assert choices[0]["candidate"]["serial"] == "BBB" and choices[0]["candidate"]["granted"]["if_freq"] == 2.25e9
    assert len(reasons) == 1 and "plain" in reasons[0] and "cannot tune" in reasons[0]
    assert not any(s.workers for s in servers.values())       # asking opened nothing


@pytestmark_zmq
def test_connect_without_an_address_uses_the_best_server(two_servers):
    servers, _ = two_servers
    sdr = pysdrlib.open("*/", need={"freq": 12e9}, program="x", init_kwargs=SIM)
    try:
        assert sdr.address == servers["lnb"].endpoint and sdr.granted["if_freq"] == 2.25e9
    finally:
        sdr.close()


@pytestmark_zmq
def test_connect_without_an_address_finds_a_hosted_id(two_servers):
    servers, _ = two_servers
    owner = pysdrlib.open(f"{servers['plain'].endpoint}/sim", init_kwargs=SIM)
    try:
        view = pysdrlib.open(f"*/{owner.id}")
        try:
            assert view.address == servers["plain"].endpoint and not view.is_controller
        finally:
            view.close()
    finally:
        owner.close()


@pytestmark_zmq
def test_connect_without_an_address_passes_over_a_server_that_fails(two_servers, monkeypatch):
    servers, _ = two_servers
    def broken(*a, **k):
        raise err.NoDevice("it fell over")
    from pysdrlib.remote import discovery
    want = {"freq": 2e9}     # only a wish, so both servers qualify and the rank says which is tried first
    choices, _, _ = discovery.rank(two_servers[1], want=want)
    first, second = (servers[c["name"]] for c in choices)
    monkeypatch.setattr(first, "open_matching", broken)
    sdr = pysdrlib.open("*/", want=want, program="x", init_kwargs=SIM)
    try:
        assert sdr.address == second.endpoint      # the best one failed, so the next was used
    finally:
        sdr.close()
    monkeypatch.setattr(servers["lnb"], "open_matching", broken)
    with pytest.raises(err.NoDevice, match="it fell over"):
        pysdrlib.open("*/", need={"freq": 12e9}, program="x", init_kwargs=SIM)          # only lnb fits, and it fails


@pytestmark_zmq
def test_connect_without_an_address_says_why_nothing_fits(two_servers):
    with pytest.raises(err.NoDevice, match=r"plain.*cannot tune.*\|.*lnb.*cannot tune"):
        pysdrlib.open("*/", need={"freq": 50e9})


@pytest.fixture
def raced(tmp_path, monkeypatch):
    """`x` has a sim that reaches 2 GHz (AAA) and one behind an LNB that does not (XXB); `y` has one that reaches it (CCC).
    So for want={"freq": 2e9} the order is AAA, CCC, XXB"""
    servers, found = _servers(tmp_path, monkeypatch, {"x": [("AAA", None), ("XXB", 9.75e9)], "y": [("CCC", None)]})
    try:
        yield servers
    finally:
        for s in servers.values():
            s.stop()


@pytestmark_zmq
def test_rank_orders_every_radio_of_every_server(raced):
    from pysdrlib.remote import discovery
    choices, _, _ = discovery.rank(discovery.discover(), want={"freq": 2e9})
    assert [(c["name"], c["candidate"]["serial"]) for c in choices] == [("x", "AAA"), ("y", "CCC"), ("x", "XXB")]


@pytestmark_zmq
def test_a_pick_opens_that_radio_or_says_busy(raced):
    x = raced["x"]
    with Client(x.endpoint) as c:
        (best, worse) = c.candidates(want={"freq": 2e9})
    taken = connect(x, serial="AAA")
    try:
        with pytest.raises(err.Busy, match="taken or has gone"):
            connect(x, want={"freq": 2e9}, pick=best["key"])
        assert len(x.workers) == 1          # it did not open XXB in AAA's place
        other = connect(x, want={"freq": 2e9}, pick=worse["key"])
        try:
            assert x.workers[other.id].serial() == "XXB"
        finally:
            other.close()
    finally:
        taken.close()


@pytestmark_zmq
def test_a_radio_taken_after_ranking_goes_to_the_next_best_anywhere(raced, monkeypatch):
    """Between ranking and opening, someone takes AAA: the next best is CCC on the other server, not XXB beside AAA"""
    from pysdrlib.remote import discovery
    x, y = raced["x"], raced["y"]
    real, taken = discovery.rank, []
    def rank_then_race(*a, **k):
        out = real(*a, **k)
        taken.append(connect(x, serial="AAA", program="someone else"))
        return out
    monkeypatch.setattr(discovery, "rank", rank_then_race)
    sdr = pysdrlib.open("*/", want={"freq": 2e9}, program="me", init_kwargs=SIM)
    try:
        assert sdr.address == y.endpoint and y.workers[sdr.id].serial() == "CCC"
        assert [w.serial() for w in x.workers.values()] == ["AAA"]      # XXB was never opened
    finally:
        sdr.close()
        taken[0].close()
