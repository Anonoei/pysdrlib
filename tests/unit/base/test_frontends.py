"""Converters and antennas between a radio and the air: over-the-air frequencies, chains for both directions, antenna standards

Pure functions of capabilities (selection), the base Device on the simulator (tuning) and the server's frontends file.
"""
import dataclasses
import json
import re

import pytest

import pysdrlib
from pysdrlib import choose
from pysdrlib.base import antennas
from pysdrlib.base import caps as _caps
from pysdrlib.base.caps import Capabilities, Chain, Port, Range
from pysdrlib.remote import frontends
from support.paths import ROOT as REPO


def radio(chains=(), freq=((950e6, 2150e6),), rates=((1e6, 20e6),), tx=0):
    return Capabilities(driver="x", channels={"rx": 1, "tx": tx}, freq=[Range(*r) for r in freq],
                        rates=[Range(*r) for r in rates], chains=list(chains))


LNB = Chain(lo=9.75e9, name="lnb")                       # radio tunes RF - 9.75 GHz
MIRROR = Chain(lo=12e9, invert=True, name="mirror")      # radio tunes 12 GHz - RF, spectrum comes mirrored


# --- ranges and chains --- #
def test_at_least_takes_the_next_step_up():
    steps = [Range(2e6, 30e6, 4e6)]
    assert _caps.at_least(steps, 20.5e6) == 22e6 and _caps.at_least(steps, 22e6) == 22e6 and _caps.at_least(steps, 1e6) == 2e6
    assert _caps.at_least(steps, 31e6) is None
    assert _caps.at_least([Range(8e6, 8e6), Range(16e6, 16e6)], 9e6) == 16e6
    assert _caps.at_least([], 1.0) is None


def test_a_chain_maps_both_ways():
    assert LNB.to_if(11.7e9) == 1.95e9 and LNB.to_rf(1.95e9) == 11.7e9
    assert MIRROR.to_if(11.7e9) == 300e6 and MIRROR.to_rf(300e6) == 11.7e9
    assert MIRROR.span_to_if(11.7e9, 11.9e9) == (100e6, 300e6)      # the ends swap places
    with pytest.raises(ValueError):
        Chain(invert=True)          # no LO to be above the signal
    with pytest.raises(ValueError):
        Chain(direction="up")


def test_a_chain_names_its_feed_and_channel():
    c = Chain(lo=9.75e9, channel=1, polarization="V", name="dual LNB V")
    assert _caps.chain_from_json(json.loads(json.dumps(c.json()))) == c
    assert _caps.chain_from_json({"lo": 1e9}).polarization is None and _caps.chain_from_json({"lo": 1e9}).channel is None
    with pytest.raises(ValueError, match="H, V, RHCP, LHCP"):
        Chain(polarization="horizontal")
    with pytest.raises(ValueError, match="channel"):
        Chain(channel=-1)
    with pytest.raises(ValueError, match="channel"):
        Chain(channel=True)


def test_a_frontends_file_says_polarization_and_channel(tmp_path):
    body = {"radio": [{"driver": "uhd", "chain": [{"port": "RX2", "channel": 0, "lo": 9.75e9, "polarization": "H"},
                                                  {"port": "RX2", "channel": 1, "lo": 9.75e9, "polarization": "V"}]}]}
    chains = frontends.parse(body).chains_for("uhd", "S")
    assert [(c.channel, c.polarization) for c in chains] == [(0, "H"), (1, "V")]
    body["radio"][0]["chain"][0]["polarization"] = "X"
    with pytest.raises(ValueError, match=r"chain #1: .*polarization"):
        frontends.parse(body)


def test_capabilities_carry_their_chains_over_the_wire():
    c = radio([Chain(lo=9.75e9, antenna="ANT500", port="RX2", name="lnb")])
    back = _caps.from_json(c.json())
    assert back.chains == [Chain(lo=9.75e9, antenna="ANT500", port="RX2", name="lnb",
                                 optimal=[Range(75e6, 1e9)])]       # what the antenna said is sent along
    payload = c.json()
    del payload["chains"]
    assert _caps.from_json(payload).chains == []        # a server from before chains


# --- selection --- #
def test_a_radio_behind_an_lnb_is_asked_for_over_the_air_frequencies():
    c = radio([LNB])
    assert choose.met(c, {"freq": 11.7e9}) and choose.met(c, {"freq": [10.7e9, 11.9e9]})
    bad = choose.problems(c, {"freq": 9.0e9})
    assert bad and "10.7 GHz-11.9 GHz via lnb" in bad[0]
    assert choose.problems(c, {"freq": [11e9, 12e9]})        # the top of it is past what the radio tunes
    assert choose.met(radio(), {"freq": 1.5e9}) and choose.problems(radio(), {"freq": 11.7e9})     # without a chain, as before


def test_granted_says_what_the_radio_tunes_and_whether_it_is_mirrored():
    got = choose.granted(radio([MIRROR]), {"freq": 10.5e9})      # it reaches 9.85-11.05 GHz, mirrored
    assert got == {"freq": 10.5e9, "if_freq": 1.5e9, "antenna": None, "inverted": True}
    assert choose.granted(radio(), {"freq": 1.5e9}) == {"freq": 1.5e9}       # nothing added for a radio with nothing on it
    assert choose.granted(radio([LNB]), {"freq": 9e9})["freq"] == 10.7e9     # the nearest it reaches, over the air


def test_a_chain_is_held_to_what_it_is_usable_at():
    c = radio([Chain(lo=9.75e9, usable=[Range(11e9, 11.5e9)])])
    assert choose.met(c, {"freq": 11.2e9}) and not choose.met(c, {"freq": 11.7e9})


def test_either_chain_of_a_radio_will_do():
    c = radio([LNB, Chain(lo=0.0, port="direct", usable=[Range(1e9, 2e9)])])
    assert choose.met(c, {"freq": 11.7e9}) and choose.met(c, {"freq": 1.5e9})
    assert choose.granted(c, {"freq": 1.5e9}).get("antenna") == "direct"


def test_a_transmit_need_asks_the_transmit_chain_too():
    up = Chain(direction="tx", lo=9e9, name="upconverter")
    c = radio([LNB, up], tx=1, freq=((950e6, 2150e6),))
    assert choose.met(c, {"freq": 11.0e9, "tx": True})      # receives at 1.25 GHz, transmits from 2 GHz
    bad = choose.problems(c, {"freq": 11.7e9, "tx": True})
    assert bad and "cannot transmit on 11.7 GHz" in bad[0] and "via upconverter" in bad[0]
    assert choose.met(c, {"freq": 11.7e9})      # to receive only, the transmit chain does not matter


# --- antennas --- #
def test_antenna_standards():
    ant = antennas.get("ant500")
    assert ant.optimal == [Range(75e6, 1e9)] and ant.size == (0.20, 0.88) and ant.kind == "whip" and ant.impedance == 50.0
    with pytest.raises(ValueError, match="ANT500"):
        antennas.get("nope")
    with pytest.raises(ValueError):
        antennas.register(antennas.Antenna("Ant500"))


def test_the_radio_whose_antenna_is_best_at_the_frequency_comes_first():
    whip = radio([Chain(antenna="ANT500")], freq=((1e6, 6e9),))
    bare = radio(freq=((1e6, 6e9),))
    want = {"freq": 433e6}
    assert choose.rank(whip, want) == choose.rank(bare, want)       # nothing is lost for it
    other = radio([Chain(antenna="ANT500", optimal=[Range(2e9, 3e9)])], freq=((1e6, 6e9),))
    assert choose.rank(whip, want) < choose.rank(other, want)       # an explicit optimal wins over the standard's
    assert choose.rank(other, {"freq": 2.4e9}) < choose.rank(whip, {"freq": 2.4e9})
    assert choose.met(whip, {"freq": 2.4e9})     # outside optimal is a preference, not a limit


def test_an_antennas_tx_optimal_is_for_transmit_chains(tmp_path):
    path = tmp_path / "f.json"
    path.write_text(json.dumps({
        "antenna": {"TXWHIP": {"optimal": [[1e8, 1e9]], "tx_optimal": [[2e8, 3e8]]}, "PLAIN": {"optimal": [[1e8, 1e9]]}},
        "radio": [{"serial": "1", "chain": [{"antenna": "TXWHIP"}, {"antenna": "TXWHIP", "direction": "tx"},
                                            {"antenna": "TXWHIP", "direction": "tx", "optimal": [[4e8, 5e8]]},
                                            {"antenna": "PLAIN", "direction": "tx"}]}]}))
    got = [c.optimal_ranges() for c in frontends.load(path).chains_for("uhd", "1")]
    assert got == [[Range(1e8, 1e9)], [Range(2e8, 3e8)], [Range(4e8, 5e8)], [Range(1e8, 1e9)]]


# --- tuning --- #
@pytest.fixture
def sim():
    from pysdrlib.sim import Device
    d = Device(realtime=False)
    d.open()
    d.caps.antennas = {"rx": ["A", "B"], "tx": []}
    seen = []
    d._set_rx_freq = lambda freq, channel=0: seen.append(freq)
    d._set_antenna = lambda *a, **k: None
    d.seen = seen
    yield d
    d.close()


def test_the_radio_is_tuned_to_the_if_and_reports_the_air(sim):
    sim.caps.chains = [LNB]
    assert sim.set_rx_freq(11.7e9) == 11.7e9
    assert sim.seen == [1.95e9] and sim.get_rx_freq() == 11.7e9
    assert not sim.get_rx_inverted()
    sim.caps.chains = [MIRROR]
    sim.set_rx_freq(11.7e9)
    assert sim.seen[-1] == 300e6 and sim.get_rx_inverted()


def test_a_radio_with_no_chain_is_tuned_as_before(sim):
    sim.set_rx_freq(433e6)
    assert sim.seen == [433e6] and sim.get_rx_freq() == 433e6


def test_another_antenna_port_changes_the_chain_and_retunes(sim):
    sim.caps.chains = [Chain(port="A", lo=0.0), Chain(port="B", lo=1e9)]
    sim.set_rx_antenna("A")
    sim.set_rx_freq(2e9)
    assert sim.seen[-1] == 2e9
    sim.set_rx_antenna("B")
    assert sim.seen[-1] == 1e9 and sim.get_rx_freq() == 2e9     # the same frequency over the air, through the other chain


UHF = Chain(port="A", optimal=[Range(400e6, 500e6)], name="uhf")
VHF = Chain(port="B", optimal=[Range(100e6, 200e6)], name="vhf")


def test_the_port_best_at_the_frequency_is_selected(sim):
    sim.caps.chains = [UHF, VHF]
    sim.set_rx_freq(150e6)
    assert sim.get_rx_antenna() == "B"
    sim.set_rx_freq(433e6)
    assert sim.get_rx_antenna() == "A"
    sim.set_rx_freq(250e6)   # neither is best there: the one nearest its best ...
    assert sim.get_rx_antenna() == "B"
    sim.set_rx_freq(445e6)
    sim.set_rx_freq(445e6)   # ... and a tie, or no change, keeps the port selected
    assert sim.get_rx_antenna() == "A"


def test_a_port_chosen_stays_until_auto(sim):
    sim.caps.chains = [UHF, VHF]
    sim.set_rx_antenna("B")
    sim.set_rx_freq(433e6)
    assert sim.get_rx_antenna() == "B"
    assert sim.set_rx_antenna("auto") == "A"
    sim.set_rx_freq(150e6)
    assert sim.get_rx_antenna() == "B"


def test_a_port_reachable_only_through_its_converter(sim):
    """The radio tunes 0-6 GHz (the simulator's): 10.5 GHz only through B's LNB, whose chain is B's alone"""
    sim.caps.chains = [Chain(port="B", lo=9.75e9, name="lnb")]
    sim.set_rx_freq(10.5e9)
    assert sim.get_rx_antenna() == "B" and sim.seen[-1] == 0.75e9
    sim.set_rx_freq(433e6)   # through B's LNB it can't be had: A, with nothing between, can
    assert sim.get_rx_antenna() == "A" and sim.seen[-1] == 433e6 and sim._chain("rx") is None


def test_no_port_is_picked_without_chains_that_tell_them_apart(sim):
    sim.caps.chains = [Chain(optimal=[Range(400e6, 500e6)])]   # one for any port
    sim.set_rx_freq(150e6)
    assert sim.get_rx_antenna() is None


def test_a_chain_of_one_channel_picks_that_channels_port():
    from pysdrlib.sim import Device
    d = Device(realtime=False, channels=2)
    d.open()
    try:
        d.caps.antennas = {"rx": ["A", "B"], "tx": []}
        d._set_antenna = lambda *a, **k: None
        d.caps.chains = [Chain(port="B", channel=1, optimal=[Range(400e6, 500e6)]),
                         Chain(port="A", channel=1, optimal=[Range(100e6, 200e6)])]
        d.set_rx_freq(433e6, channel=0)
        d.set_rx_freq(433e6, channel=1)
        assert (d.get_rx_antenna(0), d.get_rx_antenna(1)) == (None, "B")
    finally:
        d.close()


def test_a_port_switched_while_receiving_is_an_event(sim):
    sim.caps.chains = [UHF, VHF]
    sim.initialize(freq=433e6, rate=1e6)
    sim.start_rx()
    sim.read(1000)
    sim.set_rx_freq(150e6)
    events = []
    for _ in range(50):   # (until the read that reaches the retune: the sim queues ahead of the reads)
        events = sim.read(65536, timeout=5, meta=True)[1].events
        if events:
            break
    assert ("antenna", "B") in [(e.kind, e.value) for e in events]


def test_antenna_info_names_each_port_chain_and_antenna(sim):
    sim.caps.chains = [Chain(port="A", lo=12e9, invert=True, antenna="ANT500", name="mirror"), Chain(lo=0.0, name="direct")]
    info = sim.rx_antenna_info()
    assert [(i["port"], i["chain"], i["inverted"], i["selected"]) for i in info] == \
        [("A", "mirror", True, None), ("B", "direct", False, None)]       # B: the chain for any port; none selected yet
    assert antennas.format_antenna(info[0]["antenna"]).startswith("ANT500 (") and info[1]["antenna"] is None
    sim.set_rx_antenna("B")
    assert [i["selected"] for i in sim.rx_antenna_info()] == [False, True]
    assert sim.tx_antenna_info() == [{"port": None, "label": "", "chain": None, "antenna": None, "inverted": False, "selected": True}]


def test_antenna_info_can_lead_with_an_auto_row_and_has_a_label_for_each_port(sim):
    sim.caps.chains = [Chain(port="A", lo=12e9, invert=True, antenna="ANT500", name="mirror"), Chain(lo=0.0, name="direct")]
    info = sim.rx_antenna_info(auto=True)
    assert [(i["port"], i["label"], i["selected"]) for i in info][0] == ("auto", "auto", True)
    assert info[1]["label"].startswith("A: ANT500 (") and info[1]["label"].endswith("(mirrored)") and info[2]["label"] == "B"
    assert [i["selected"] for i in info[1:]] == [False, False]      # (the frequency picks: no port is the choice)
    sim.set_rx_antenna("B")
    assert [(i["port"], i["selected"]) for i in sim.rx_antenna_info(auto=True)] == [("auto", False), ("A", False), ("B", True)]
    assert [i["port"] for i in sim.rx_antenna_info()] == ["A", "B"]      # (no such row unless asked)
    assert [i["port"] for i in sim.tx_antenna_info(auto=True)] == [None]   # (one port: nothing to choose)


# --- the server's file --- #
def test_a_frontends_file(tmp_path):
    path = tmp_path / "f.toml"
    path.write_text('''
[antenna.MYWHIP]
optimal = [[430e6, 440e6]]

[[radio]]
serial = "ABC123"
[[radio.chain]]
direction = "rx"
port = "RX2"
antenna = "MYWHIP"
lo = 9.75e9
lo_accuracy = 25e3
name = "lnb"
[[radio.chain]]
direction = "tx"
lo = 9e9
''')
    try:
        fe = frontends.load(path)
        chains = fe.chains_for("hackrf", "ABC123", "HackRF One")
        assert [c.direction for c in chains] == ["rx", "tx"] and chains[0].optimal_ranges() == [Range(430e6, 440e6)]
        assert chains[0].lo_accuracy == 25e3 and chains[1].lo_accuracy is None
        assert fe.chains_for("hackrf", "other") == []
        c = radio()
        assert fe.apply(c, "hackrf", "ABC123").chains == chains and c.chains == []      # the class's own caps are untouched
        assert fe.apply(c, "hackrf", "other") is c
    finally:
        antennas.ANTENNAS.pop("MYWHIP", None)


def test_a_frontends_file_is_json_first_and_toml_failing_that(tmp_path):
    body = {"radio": [{"serial": "S", "chain": [{"lo": 9.75e9, "name": "lnb"}]}]}
    as_json = tmp_path / "f.json"
    as_json.write_text(json.dumps(body))
    nameless = tmp_path / "frontends"        # no extension: JSON is tried first
    nameless.write_text(json.dumps(body))
    as_toml = tmp_path / "frontends.cfg"     # not JSON, so TOML
    as_toml.write_text('[[radio]]\nserial = "S"\n[[radio.chain]]\nlo = 9.75e9\nname = "lnb"\n')
    for path in (as_json, nameless, as_toml):
        assert frontends.load(path).chains_for("x", "S") == [Chain(lo=9.75e9, name="lnb")], path
    wrong = tmp_path / "bad.json"
    wrong.write_text('{"radio": [')
    with pytest.raises(ValueError, match="not valid JSON"):
        frontends.load(wrong)


@pytest.mark.parametrize("text,message", [
    ("[[radio]]\nserial='1'\n[[radio.chain]]\nlo=1\nbogus=2\n", "no 'bogus'"),
    ("[[radio]]\n[[radio.chain]]\nlo=1\n", "needs a driver, serial or label"),
    ("[[radio]]\nserial='1'\n[[radio.chain]]\nantenna='NOPE'\n", "NOPE"),
    ("[[radio]]\nserial='1'\n[[radio.chain]]\nusable=[[2, 1]]\n", "low <= high"),
    ("[[radio\n", "f.toml"),
])
def test_a_wrong_frontends_file_says_what_is_wrong(tmp_path, text, message):
    path = tmp_path / "f.toml"
    path.write_text(text)
    with pytest.raises(ValueError, match=message):
        frontends.load(path)


def test_a_missing_frontends_file_is_named(tmp_path):
    with pytest.raises(ValueError, match="nothing.toml"):
        frontends.load(tmp_path / "nothing.toml")


# --- antenna kinds and sizes --- #
def test_kinds_are_found_by_key_or_name_and_unknown_ones_are_allowed():
    assert antennas.find_kind("LPDA").key == "lpda"
    assert antennas.find_kind("log-periodic dipole array").key == "lpda"
    assert antennas.find_kind("uwb - extremely wide bandwidth biconical").key == "biconical"
    assert antennas.find_kind("Parabolic dish").measures == "diameter"
    assert antennas.find_kind("corner reflector") is None and antennas.find_kind(None) is None
    with pytest.raises(ValueError):
        antennas.register_kind(antennas.Kind("dish", "Another dish"))
    odd = antennas.Antenna("ODD", kind="Corner reflector", size=(1, 1))
    assert odd.describe()["kind"] == "Corner reflector" and odd.describe()["measures"] == "size"


@pytest.mark.parametrize("bad", [{"size": (2, 1)}, {"size": (0, 1)}, {"size": 1.0}, {"size": (1, 2, 3)}, {"impedance": 0}, {"impedance": -50}])
def test_a_size_or_impedance_that_makes_no_sense_is_refused(bad):
    with pytest.raises(ValueError):
        antennas.Antenna("X", **bad)


def test_the_description_says_what_the_size_measures():
    dish = antennas.Antenna("D", kind="dish", size=(0.6, 0.6), impedance=50.0).describe()
    assert dish["measures"] == "diameter" and dish["size"] == [0.6, 0.6] and dish["kind_name"] == "Parabolic dish"
    ant = antennas.get("ANT500").describe()
    assert ant["kind"] == "whip" and ant["size"] == [0.20, 0.88] and ant["impedance"] == 50.0


def test_a_client_without_the_registry_still_describes_the_antenna(monkeypatch):
    wire = radio([Chain(antenna="ANT500")]).json()
    assert wire["chains"][0]["antenna_info"]["kind"] == "whip"
    monkeypatch.delitem(antennas.ANTENNAS, "ANT500")        # as on a machine that does not know it
    back = _caps.from_json(wire).chains[0]
    assert back.describe()["size"] == [0.20, 0.88] and back.describe()["impedance"] == 50.0
    del wire["chains"][0]["antenna_info"]       # a server from before kinds
    assert _caps.from_json(wire).chains[0].describe() == {"name": "ANT500"}
    assert Chain().describe() is None


def test_an_antenna_in_a_frontends_file_has_a_kind_and_a_size(tmp_path):
    body = {"antenna": {"DISH60": {"kind": "dish", "size": [0.6, 0.6], "impedance": 50, "optimal": [[10e9, 12e9]]},
                        "OLD": {"length": [0.1, 0.5]}}}
    path = tmp_path / "a.json"
    path.write_text(json.dumps(body))
    try:
        frontends.load(path)
        assert antennas.get("dish60").describe()["measures"] == "diameter"
        assert antennas.get("OLD").size == (0.1, 0.5)       # `length`, as files had it
        for table, message in (({"size": [1, 2], "length": [1, 2]}, "both 'size'"), ({"size": [2, 1]}, r"\[antenna.BAD\]: antenna 'BAD': size"),
                               ({"kind": "dish", "colour": "red"}, "no 'colour'")):
            path.write_text(json.dumps({"antenna": {"BAD": table}}))
            with pytest.raises(ValueError, match=message):
                frontends.load(path)
    finally:
        antennas.ANTENNAS.pop("DISH60", None)
        antennas.ANTENNAS.pop("OLD", None)


def test_list_shows_the_antenna_and_its_converter():
    from pysdrlib.remote import cli
    assert antennas.format_antenna(antennas.get("ANT500").describe()) == "ANT500 (Whip / monopole, length 20-88 cm, 50 ohm)"
    assert antennas.format_antenna(antennas.Antenna("D", kind="dish", size=(0.6, 0.6)).describe()) == "D (Parabolic dish, diameter 60 cm)"
    assert antennas.format_antenna({"name": "ANT9"}) == "ANT9" and antennas.format_antenna(None) == "none"
    chain = {"direction": "rx", "port": "RX2", "lo": 9.75e9, "invert": False, "antenna": antennas.get("ANT500").describe()}
    assert cli.format_chain(chain) == "antenna rx RX2: ANT500 (Whip / monopole, length 20-88 cm, 50 ohm), LO 9750 MHz"


def test_a_frontends_file_can_say_all_of_a_chain():
    """Every field of a `Chain` is a key of the file (`info` is what a server told a client about the antenna)"""
    assert {f.name for f in dataclasses.fields(Chain)} - {"info"} == frontends._CHAIN_KEYS


def test_the_module_example_loads_with_its_ports_uncommented():
    text = frontends.__doc__.split("\n\n    {", 1)[1].split("\n    }\n", 1)[0]
    lines = ("{" + text + "\n}").splitlines()
    for i, line in enumerate(lines):
        if line.strip().startswith(('// "ports"', '//   "', "// },", '// "rx_order"')):
            lines[i] = line.replace("// ", "", 1)
    body = json.loads("\n".join(re.sub(r"\s*//.*$", "", line) for line in lines))
    try:
        assert frontends.parse(body).entry_for("uhd", "0123ABCD")[1]
    finally:
        antennas.ANTENNAS.pop("MYLPDA", None)


def test_the_example_file_loads_with_all_it_says():
    path = REPO / "examples" / "frontends.json"
    try:
        body = json.loads(path.read_text())
        loaded = frontends.load(path)
        for radio in body["radio"]:
            match = {k: radio[k] for k in ("driver", "serial", "label") if k in radio}
            chains, ports, order, _ = loaded.entry_for(**{"driver": None, **match})
            assert sorted(ports) == sorted(radio.get("ports", {})) and order == radio.get("rx_order")
            for said in radio["chain"]:
                got = [c.json() for c in chains if not ports or c.name == said.get("name", said["port"])]
                assert got
                for key in ("antenna", "lo", "polarization"):
                    if key in said:
                        assert any(c[key] == said[key] for c in got), (radio["driver"], said, key)
        _, ports, order, _ = loaded.entry_for("b210", "0123ABC")
        assert sorted(ports) == ["RX1", "RX2", "TRX1", "TRX2"] and order == [1, 0]
        assert list(loaded.entry_for("hackrf")[1]) == ["ANT"]
    finally:
        antennas.ANTENNAS.pop("DISH80", None)
        antennas.ANTENNAS.pop("HELIX13", None)


def test_a_chain_names_a_declared_port():
    """One entry per connector: the chain goes each way the port serves, on its channel, behind the driver's antenna"""
    radio = {"driver": "uhd", "rx_order": [1, 0],
             "ports": {"RX2": {"channel": 1, "rx": "RX2"}, "TRX1": {"rx": "TX/RX", "tx": "TX/RX"}},
             "chain": [{"port": "TRX1", "lo": 1e9}, {"port": "RX2", "name": "mine"}]}
    chains, ports, order, where = frontends.parse({"radio": [radio]}).entry_for("uhd")
    assert ports == {"RX2": Port(1, rx="RX2"), "TRX1": Port(0, rx="TX/RX", tx="TX/RX")} and order == [1, 0]
    assert chains == [Chain(direction="rx", port="TX/RX", channel=0, lo=1e9, name="TRX1"),
                      Chain(direction="tx", port="TX/RX", channel=0, lo=1e9, name="TRX1"),
                      Chain(direction="rx", port="RX2", channel=1, name="mine")]
    assert where == "[[radio]] #1"


def test_a_port_of_a_radio_with_no_antennas_and_a_radio_with_no_ports():
    fitted = frontends.parse({"radio": [
        {"driver": "hackrf", "ports": {"ANT": {"rx": True, "tx": True}}, "chain": [{"port": "ANT", "direction": "tx"}]},
        {"driver": "uhd", "chain": [{"port": "RX2"}]}]})
    assert fitted.chains_for("hackrf") == [Chain(direction="tx", port=None, channel=0, name="ANT")]
    assert fitted.entry_for("uhd")[:3] == ([Chain(port="RX2")], {}, None)
    assert fitted.entry_for("other") == ([], {}, None, None)


@pytest.mark.parametrize("entry, message", [
    ({"chain": [{"port": "RX9"}]}, "RX9"),
    ({"chain": [{"port": "RX1", "channel": 0}]}, "channel"),
    ({"chain": [{"port": "RX1", "direction": "tx"}]}, "tx"),
    ({"chain": [{"port": "RX1", "direction": "both"}]}, "rx or tx"),
    ({"ports": {"X": {"channel": 0}}}, "rx or tx"),
    ({"ports": {"X": {"rx": True, "colour": "red"}}}, "colour"),
    ({"ports": {"X": {"rx": False}}}, "antenna name"),
    ({"rx_order": "10"}, "rx_order"),
    ({"chain": [{"port": ["RX1"]}]}, "names port"),
    ({"chain": [{"port": {"name": "RX1"}}]}, "names port"),
])
def test_wrong_port_entries(entry, message):
    radio = {"driver": "uhd", "ports": {"RX1": {"rx": "RX2"}}, **entry}
    with pytest.raises(ValueError, match=message):
        frontends.parse({"radio": [radio]})


@pytest.mark.parametrize("ports", [[], "", 0, False])
def test_ports_that_are_no_table_are_refused(ports):
    with pytest.raises(ValueError, match="ports is a table"):
        frontends.parse({"radio": [{"driver": "uhd", "ports": ports}]})


def test_a_description_names_a_radio():
    pytest.importorskip("zmq")
    from pysdrlib.remote import Client, RemoteDevice, Server, frontends
    fitted = frontends.parse({"radio": [{"driver": "sim", "description": "BlackSDR B210"}]})
    with Server("tcp://127.0.0.1:0", devices=["sim"], lease=0, frontends=fitted) as server:
        with RemoteDevice(server.endpoint, "sim", label="blacksdr") as sdr:
            sdr.open()
            assert sdr.caps.description == "BlackSDR B210"
            with Client(server.endpoint) as client:
                assert client.list()[0]["description"] == "BlackSDR B210"
    with pytest.raises(ValueError, match="description is text"):
        frontends.parse({"radio": [{"driver": "sim", "description": 5}]})

def test_a_file_includes_others(tmp_path):
    (tmp_path / "ant").mkdir()
    (tmp_path / "ant" / "a.json").write_text(json.dumps({"antenna": {"INC-WHIP": {"optimal": [[1e8, 2e8]]}}}))
    (tmp_path / "ant" / "b.toml").write_text('[[radio]]\ndriver = "sim"\ndescription = "included"\n')
    main = tmp_path / "main.json"
    main.write_text(json.dumps({"include": ["ant/*.json", "ant/b.toml"],
                                "radio": [{"serial": "A", "chain": [{"antenna": "INC-WHIP"}]}]}))
    got = frontends.load(main)
    assert got.chains_for("sim", "A")[0].antenna == "INC-WHIP"
    assert got.description_for("sim", "B") == "included" and got.description_for("sim", "A") is None
    assert got.entry_for("sim", "B")[3].endswith("b.toml: [[radio]] #1")

@pytest.mark.parametrize("files, match", [
    ({"main.json": {"include": ["gone.json"]}}, "can't be read"),
    ({"main.json": {"include": ["main.json"]}}, "which includes it"),
    ({"main.json": {"include": "a.json"}}, "list of file names"),
    ({"main.json": {"include": ["a.json"], "antenna": {"TWICE": {}}}, "a.json": {"antenna": {"TWICE": {}}}}, "defined in both"),
    ({"main.json": {"include": ["a.json"]}, "a.json": {"radio": [{"chain": []}]}}, "a.json: .*needs a driver"),
])
def test_what_is_wrong_with_an_include(tmp_path, files, match):
    for name, data in files.items():
        (tmp_path / name).write_text(json.dumps(data))
    with pytest.raises(ValueError, match=match):
        frontends.load(tmp_path / "main.json")


def test_set_rx_chain_changes_one_field():
    with pysdrlib.open("sim", channels=2) as sdr:
        sdr.set_chains([pysdrlib.Chain(lo=9.75e9, name="lnb")])
        sdr.set_rx_chain(1, polarization="H")
        assert sdr._chain("rx", 1).polarization == "H" and sdr._chain("rx", 1).lo == 9.75e9
        assert sdr._chain("rx", 0).polarization is None and len(sdr.get_chains()) == 2
        sdr.set_rx_chain(1, polarization="V")
        assert len(sdr.get_chains()) == 2 and sdr._chain("rx", 1).polarization == "V"
        with pytest.raises(TypeError):
            sdr.set_rx_chain(0, direction="tx")


def test_a_channel_without_a_chain_gets_one():
    with pysdrlib.open("sim") as sdr:
        assert sdr.set_rx_chain(0, lo=1e6).lo == 1e6 and len(sdr.get_chains()) == 1


def test_save_puts_what_was_measured_in_the_radios_entry(tmp_path):
    import json

    import pysdrlib
    from pysdrlib import frontends
    from pysdrlib.remote import frontends as reader
    path = tmp_path / "frontends.json"
    path.write_text(json.dumps({"radio": [{"driver": "sim", "chain": [{"direction": "rx", "port": "RX2", "lo": 1e9}]}]}))
    with pysdrlib.open("sim") as sdr:
        point = {"freq": 433e6, "span": 20e6, "gain_db": 40, "offset_db": -52.5}
        frontends.save(path, sdr, ppm=-1.3, ppm_accuracy=0.1, level=[point], lo=1.5e9)
        frontends.save(path, sdr, level=[{**point, "offset_db": -53.0}, {**point, "gain_db": 30}])
        with pytest.raises(ValueError):
            frontends.save(path, sdr, lo=1e9, chain=3)
        with pytest.raises(ValueError):
            frontends.save(path, sdr, nonsense=1)
    entry = json.loads(path.read_text())["radio"][0]
    assert entry["ppm"] == -1.3 and entry["chain"][0]["lo"] == 1.5e9
    assert sorted((p["gain_db"], p["offset_db"]) for p in entry["level"]) == [(30, -52.5), (40, -53.0)]
    assert reader.load(path)


def test_a_gain_table_says_what_a_gain_really_is():
    from pysdrlib.base import station
    pts = [station.GainPoint.make(p) for p in (
        {"freq": 100e6, "span": 10e6, "gain_db": 20, "error_db": 1.0},
        {"freq": 100e6, "span": 10e6, "gain_db": 40, "error_db": -1.0},
        {"freq": 900e6, "span": 10e6, "gain_db": 30, "error_db": 5.0})]
    assert station.gain_error(pts, 0, 100e6, None, 30) == 0.0           # between the gains measured
    assert station.gain_error(pts, 0, 100e6, None, 10) == 1.0           # the end one beyond them
    assert station.gain_error(pts, 0, 100e6, None, 60) == -1.0
    assert station.gain_error(pts, 0, 900e6, None, 30) == 5.0           # the points of the nearest frequency only
    assert station.gain_error(pts, 0, 500e6, None, 30) is None
    with pytest.raises(ValueError):
        station.GainPoint.make({"freq": 1e6, "span": 1e6, "gain_db": 1})


def test_a_radio_with_a_gain_table_reports_the_actual_gain_and_scales_by_it():
    import numpy as np
    with pysdrlib.open("sim", realtime=False) as sdr:
        sdr.initialize(freq=100e6, rate=1e6)
        sdr.set_rx_gain(pysdrlib.units.dB(30))
        assert sdr.get_rx_gain_actual_db() == sdr.get_rx_gain_db()
        sdr.set_gain_table([{"freq": 100e6, "span": 10e6, "gain_db": 30, "error_db": -2.0}])
        assert sdr.get_rx_gain_error_db() == -2.0 and sdr.get_rx_gain_actual_db() == sdr.get_rx_gain_db() - 2.0
        assert sdr.get_rx_gain_db() == 30.0                              # what was set and is reported stays
        sdr.start_rx()
        x, m = sdr.read(1000, meta=True)
        sdr.set_gain_table([{"freq": 100e6, "span": 10e6, "gain_db": 30, "error_db": -2.0},
                            {"freq": 100e6, "span": 10e6, "gain_db": 40, "error_db": 0.0}])
        reported = sdr.put_on_gain(x, m, 40.0)                           # 30 reported against 40: +10 dB
        actual = sdr.put_on_gain(x, m, 40.0, actual=True)                # 28 actual against 40 actual: +12 dB
        assert np.allclose(np.abs(reported), np.abs(x) * 10 ** (10 / 20), rtol=1e-4)
        assert np.allclose(np.abs(actual), np.abs(x) * 10 ** (12 / 20), rtol=1e-4)
        sdr.set_gain_table([{"freq": 100e6, "span": 10e6, "gain_db": 30, "error_db": -2.0}])
        assert sdr.get_gain_table()[0]['error_db'] == -2.0
        sdr.set_gain_table(None)
        assert sdr.get_rx_gain_error_db() == 0.0 and sdr.get_gain_table() == []


def test_a_frontends_file_can_hold_a_gain_table(tmp_path):
    import json

    from pysdrlib import frontends
    from pysdrlib.remote import frontends as reader
    path = tmp_path / "f.json"
    point = {"freq": 100e6, "span": 10e6, "gain_db": 30, "error_db": -2.0}
    with pysdrlib.open("sim") as sdr:
        frontends.save(path, sdr, gain_table=[point])
        frontends.save(path, sdr, gain_table=[{**point, "error_db": -2.5}])
        radio = json.loads(path.read_text())["radio"][0]
        assert radio["gain_table"] == [{**point, "error_db": -2.5}]
        reader.apply_to(sdr, reader._profile(radio))
        assert sdr.get_rx_gain_error_db(gain=30) == -2.5
    with pytest.raises(ValueError):
        reader.parse({"radio": [{"driver": "sim", "gain_table": [{"freq": 1}]}]})
