import pysdrlib
from pysdrlib import options, targets
from pysdrlib.remote import Server


def test_several_servers_in_one_target():
    assert targets.split_servers("a,b/") == ([targets.endpoint("a"), targets.endpoint("b")], "")
    got = targets.split_servers("a:1,b:2/hackrf")
    assert got[1] == "hackrf" and len(got[0]) == 2
    assert targets.split_servers("a/") is None and targets.split_servers("hackrf") is None
    assert targets.split_servers("tcpiq://a:1,b") is None


def test_remote_given_twice_names_several_servers():
    req = options.request({"remote": ["a:1", "b:2"]}, "sim")
    assert req.server == "*" and "," in req.target and req.target.endswith("/sim")
    one = options.request({"remote": ["a:1"]}, "sim")
    assert one.server == targets.endpoint("a:1")
    assert options.request({"remote": "a:1"}, "sim").server == targets.endpoint("a:1")


def test_open_picks_among_the_servers_named():
    one = Server("tcp://127.0.0.1:0", devices=["sim"], lease=0).start()
    two = Server("tcp://127.0.0.1:0", devices=["sim"], lease=0).start()
    try:
        names = [s.endpoint.removeprefix("tcp://") for s in (one, two)]
        with pysdrlib.open(",".join(names) + "/sim") as sdr:
            assert sdr.state["open"]
    finally:
        one.stop()
        two.stop()


def test_watch_skips_a_server_with_nothing_to_look_at():
    empty = Server("tcp://127.0.0.1:0", devices=[], lease=0).start()
    sim = Server("tcp://127.0.0.1:0", devices=["sim"], lease=0).start()
    try:
        host = sim.endpoint.removeprefix("tcp://")
        mine = pysdrlib.open(f"{host}/sim")          # a radio the server hosts
        try:
            names = [empty.endpoint.removeprefix("tcp://"), host]
            with pysdrlib.open("*/", servers=names, watch=True) as sdr:
                assert sdr.state["open"] and not sdr.is_controller
        finally:
            mine.close()
    finally:
        empty.stop()
        sim.stop()


def test_a_viewer_that_does_not_read_hears_the_controls_set_while_a_stream_runs():
    import time
    server = Server("tcp://127.0.0.1:0", devices=["sim"], lease=0).start()
    try:
        host = server.endpoint.removeprefix("tcp://")
        ctl = pysdrlib.open(f"{host}/sim")
        ctl.initialize(freq=100e6, rate=1e6)
        ctl.start_rx()
        view = pysdrlib.open(f"{host}/", watch=True)
        heard = []
        view.on_event(lambda e: heard.append((e.kind, e.value)), kinds={"gain", "freq"})
        mine = []
        ctl.on_event(lambda e: mine.append(e.kind), kinds={"freq"})
        time.sleep(0.4)
        before = view.get_controls_revision()
        ctl.read(10000, timeout=3)
        ctl.set_rx_freq(101e6)
        end = time.monotonic() + 5
        while time.monotonic() < end and ("freq", 101e6) not in heard:
            ctl.read(5000, timeout=3)
            time.sleep(0.05)
        assert ("freq", 101e6) in heard and view.get_controls_revision() > before
        for _ in range(5):
            ctl.read(5000, timeout=3)
        assert mine.count("freq") <= 1       # a reader hears it in its blocks, not twice (the news is quiet while it reads)
        view.close()
        ctl.close()
    finally:
        server.stop()
