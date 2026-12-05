"""What sits between each radio of a server and the air: LNBs, converters, antennas

An operator describes it once, in a JSON file (TOML also works) given to `pysdrlib server --frontends FILE`, and clients
just ask for the over-the-air frequency they want (see `choose`, `pysdrlib.base.caps.Chain`):

    {
      "antenna": {                              // antenna standards of your own (ANT500 is built in); usable/optimal: [low, high] Hz
        "MYLPDA": {"optimal": [[430e6, 440e6]],
                   "kind": "lpda",                // whip, dipole, biconical, lpda, yagi, dish, horn, discone, patch, helical, loop, or any text
                   "size": [0.5, 0.9],            // metres: what the kind measures (boom length for lpda, diameter for dish)
                   "impedance": 50}               // ohms
      },
      "radio": [{                               // picked by any of driver (or family: "uhd"), serial and label (a part of it, case ignored); first match wins
        "serial": "0123ABCD",
        // "rx_order": [1, 0],               // a radio whose streams of two channels come back swapped (`Device.set_rx_order`)
        // "ports": {                        // name its connectors, and chains refer to them (`caps.Port`): channel (default 0),
        //   "RX2": {"channel": 0, "rx": "RX2"},                      // and the driver's antenna each way (true: none to pick)
        //   "TX/RX": {"channel": 0, "rx": "TX/RX", "tx": "TX/RX"}
        // },
        "chain": [{
          "direction": "rx",                    // rx or tx
          "port": "RX2",                        // a name in `ports`; without `ports`, the radio's antenna port (leave out: any port)
          // "channel": 1,                      // the radio's channel it is on (leave out: any): ports of one name on two channels
          // "polarization": "H",               // what the feed takes in: H, V, RHCP or LHCP (leave out: not said)
          "antenna": "ANT500",
          "lo": 9.75e9,                         // external LO, Hz (leave out: none): the radio tunes RF - lo, as behind an LNB
          // "lo_accuracy": 25e3,               // how well lo is known, Hz (a standard error; a measured LO's)
          "name": "universal LNB"
          // "invert": true                     // the LO is above the signal instead: radio tunes lo - RF, spectrum mirrored
          // "usable": [[10.7e9, 12.75e9]], "optimal": [[11e9, 12e9]]    // override the antenna's
        }, {
          "direction": "tx",
          "port": "TX/RX",
          "lo": 1.968e9,                     // an upconverter's or HPA's LO: set_tx_freq(2.4e9) tunes the radio to 432 MHz
          "usable": [[2.4e9, 2.41e9]],
          "name": "13 cm upconverter + HPA"
        }]
      }]
    }

(Comments and `e` notation are for reading here: JSON proper has neither, so write 9750000000 and no comments.) The file is
read as JSON, unless its name ends in `.toml`; one that is not valid JSON is tried as TOML, with the same keys
(`[antenna.MYLPDA]`, `[[radio]]`, `[[radio.chain]]`). Whole examples, and what to watch for: the guide
*Antennas and converters*.
"""
import copy
import json
import tomllib
from pathlib import Path

from .. import devices
from ..base import antennas as _antennas
from ..base import caps as _caps

_ANTENNA_KEYS = {"usable", "optimal", "doc", "kind", "size", "length", "impedance"}
_RADIO_KEYS = {"driver", "serial", "label", "chain", "ports", "rx_order"}
_PORT_KEYS = {"channel", "rx", "tx"}
_CHAIN_KEYS = {"direction", "port", "channel", "antenna", "lo", "invert", "lo_accuracy", "polarization", "usable", "optimal",
               "name"}


def _check(where, table, allowed):
    unknown = set(table) - allowed
    if unknown:
        raise ValueError(f"{where} has no {', '.join(repr(k) for k in sorted(unknown))} (it takes {', '.join(sorted(allowed))})")


def _ranges(where, value):
    try:
        out = [_caps.Range(float(lo), float(hi)) for lo, hi in value]
    except (TypeError, ValueError):
        raise ValueError(f"{where} is a list of [low, high] pairs of Hz, not {value!r}") from None
    for r in out:
        if not 0 <= r.lo <= r.hi:
            raise ValueError(f"{where} has a pair that is not low <= high: [{r.lo:g}, {r.hi:g}]")
    return out


class Frontends:
    """What is known about each radio, by what picks the radio out. `radios`: [({driver/serial/label: text}, [Chain])], with
    a third item {"ports": {name: Port}, "rx_order": [channel]} for a radio that has either. path: the file read"""

    def __init__(self, radios=None, path=None):
        self.radios = list(radios or [])
        self.path = path

    def entry_for(self, driver, serial=None, label=None):
        """(chains, ports, rx_order, where it is said) of the first radio entry that matches this radio
        (([], {}, None, None) when none does)"""
        for i, (match, chains, *extra) in enumerate(self.radios):
            if "driver" in match and not devices.is_a(driver, match["driver"]):
                continue
            if "serial" in match and str(serial) != str(match["serial"]):
                continue
            if "label" in match and (label is None or match["label"].lower() not in str(label).lower()):
                continue
            extra = extra[0] if extra else {}
            where = f"[[radio]] #{i + 1}" if self.path is None else f"{self.path}: [[radio]] #{i + 1}"
            return chains, dict(extra.get("ports") or {}), extra.get("rx_order"), where
        return [], {}, None, None

    def chains_for(self, driver, serial=None, label=None):
        """The chains of the first radio entry that matches this radio ([] when none does)"""
        return self.entry_for(driver, serial, label)[0]

    def apply(self, caps, driver, serial=None, label=None):
        """`caps` with the chains this radio has (itself, if it has none)"""
        chains = self.chains_for(driver, serial, label)
        if caps is None or not chains:
            return caps
        out = copy.copy(caps)
        out.chains = list(chains)
        return out


def _ports(where, table):
    """{name: Port} of a radio entry's `ports`"""
    if not isinstance(table, dict):
        raise ValueError(f"{where} ports is a table of ports by name, not {table!r}")
    out = {}
    for name, port in table.items():
        pwhere = f"{where} port {name!r}"
        if not isinstance(port, dict):
            raise ValueError(f"{pwhere} is a table of {', '.join(sorted(_PORT_KEYS))}, not {port!r}")
        _check(pwhere, port, _PORT_KEYS)
        try:
            out[name] = _caps.Port(**port)
        except ValueError as e:
            raise ValueError(f"{pwhere}: {e}") from None
    return out


def _on_port(where, chain, port):
    """The chain table `chain`, which names the declared port `port`, once per direction it describes, in the terms of
    `Chain`: the port's channel and the driver's antenna there"""
    if "channel" in chain:
        raise ValueError(f"{where} names port {chain['port']!r}, which says the channel: leave channel out")
    has = [d for d in _caps.DIRECTIONS if getattr(port, d) is not None]
    wanted = chain.get("direction")
    if wanted in _caps.DIRECTIONS and wanted not in has:
        raise ValueError(f"{where} is {wanted}, and port {chain['port']!r} has no {wanted}")
    out = []
    for d in has if wanted is None else [wanted]:
        antenna = getattr(port, d, None)
        out.append({**chain, "direction": d, "channel": port.channel, "port": None if antenna is True else antenna,
                    "name": chain.get("name", chain["port"])})
    return out


def parse(data, path=None) -> Frontends:
    """A `Frontends` from what `json` or `tomllib` read (registers the antennas it defines). Raises ValueError saying what is wrong"""
    _check("the file", data, {"antenna", "radio"})
    for name, table in (data.get("antenna") or {}).items():
        _check(f"[antenna.{name}]", table, _ANTENNA_KEYS)
        if "size" in table and "length" in table:
            raise ValueError(f"[antenna.{name}] has both 'size' and its old name 'length': keep one")
        size = table.get("size", table.get("length"))
        try:
            _antennas.register(_antennas.Antenna(
                name, usable=_ranges(f"antenna.{name}.usable", table.get("usable", [])),
                optimal=_ranges(f"antenna.{name}.optimal", table.get("optimal", [])), doc=str(table.get("doc", "")),
                kind=str(table["kind"]) if "kind" in table else None,
                size=tuple(float(v) for v in size) if size is not None else None,
                impedance=float(table["impedance"]) if "impedance" in table else None), replace=True)
        except (TypeError, ValueError) as e:
            raise ValueError(f"[antenna.{name}]: {e}") from None
    radios = []
    for i, radio in enumerate(data.get("radio") or []):
        where = f"[[radio]] #{i + 1}"
        _check(where, radio, _RADIO_KEYS)
        match = {k: str(radio[k]) for k in ("driver", "serial", "label") if k in radio}
        if not match:
            raise ValueError(f"{where} needs a driver, serial or label to say which radio it is")
        ports = _ports(where, {} if radio.get("ports") is None else radio["ports"])
        order = radio.get("rx_order")
        if order is not None and not (isinstance(order, list) and all(type(c) is int for c in order)):
            raise ValueError(f"{where} rx_order is a list of channel numbers, not {order!r}")
        chains = []
        for j, c in enumerate(radio.get("chain") or []):
            cwhere = f"{where} chain #{j + 1}"
            _check(cwhere, c, _CHAIN_KEYS)
            if c.get("antenna") and _antennas.find(c["antenna"]) is None:
                _antennas.get(c["antenna"])    # raises, naming the known ones
            said = [c]
            if ports and c.get("port") is not None:
                if not isinstance(c["port"], str) or c["port"] not in ports:
                    raise ValueError(f"{cwhere} names port {c['port']!r}: the radio's are {', '.join(ports)}")
                said = _on_port(cwhere, c, ports[c["port"]])
            try:
                for c in said:
                    chains.append(_caps.Chain(direction=c.get("direction", "rx"), port=c.get("port"), antenna=c.get("antenna"),
                                              lo=float(c.get("lo", 0.0)), invert=bool(c.get("invert", False)),
                                              lo_accuracy=float(c["lo_accuracy"]) if "lo_accuracy" in c else None,
                                              usable=_ranges(f"{cwhere} usable", c.get("usable", [])),
                                              optimal=_ranges(f"{cwhere} optimal", c.get("optimal", [])), name=str(c.get("name", "")),
                                              channel=c.get("channel"), polarization=c.get("polarization")))
            except ValueError as e:
                raise ValueError(f"{cwhere}: {e}") from None
        radios.append((match, chains, {"ports": ports, "rx_order": order}) if ports or order is not None else (match, chains))
    return Frontends(radios, path)


def load(path) -> Frontends:
    """Read a frontends file: JSON, or TOML when the name ends in `.toml` or it is not valid JSON. Raises ValueError (with the
    file's name) when it cannot be read or is wrong"""
    try:
        raw = Path(path).read_bytes()
        if Path(path).suffix.lower() == ".toml":
            data = tomllib.loads(raw.decode())
        else:
            try:
                data = json.loads(raw)
            except ValueError as first:      # not JSON: TOML, and if that is not either, say why it is not JSON (the default)
                try:
                    data = tomllib.loads(raw.decode())
                except (tomllib.TOMLDecodeError, UnicodeDecodeError):
                    raise ValueError(f"not valid JSON ({first}), nor TOML") from None
        return parse(data, path)
    except (OSError, tomllib.TOMLDecodeError, ValueError, UnicodeDecodeError) as e:
        raise ValueError(f"{path}: {e}") from None
