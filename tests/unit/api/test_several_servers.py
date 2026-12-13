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
