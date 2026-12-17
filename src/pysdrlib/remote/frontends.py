"""What sits between each radio of a server and the air: LNBs, converters, antennas

An operator describes it once, in a JSON file (TOML also works) given to `pysdrlib server --frontends FILE`, and clients
just ask for the over-the-air frequency they want (see `choose`, `pysdrlib.base.caps.Chain`):

    {
      "antenna": {                              // antenna standards of your own (ANT500 is built in); usable/optimal: [low, high] Hz
        "MYLPDA": {"optimal": [[430e6, 440e6]],
                   // "tx_optimal": [[432e6, 438e6]], // for tx chains (left out: optimal)
                   "kind": "lpda",                // whip, dipole, biconical, lpda, yagi, dish, horn, discone, patch, helical, loop, or any text
                   "size": [0.5, 0.9],            // metres: what the kind measures (boom length for lpda, diameter for dish)
                   "impedance": 50}               // ohms
      },
      "radio": [{                               // picked by any of driver (or family: "uhd"), serial and label (a part of it, case ignored); first match wins
        "serial": "0123ABCD",
        // "description": "BlackSDR B210",   // what you call this radio: shown by `list`, matched by `label=` (`caps.description`)
        // "ppm": -1.3, "ppm_accuracy": 0.1,   // the reference's error, applied when the radio opens (`set_freq_correction`)
        // "clock_source": "external",         // its reference (`clock_sources()`)
        // "bias_t": true,                     // power on the antenna connector, for an LNB. Only if what is there takes DC
        // "rx_antenna": "RX2",                // selected at open and kept (left out: by frequency); a list: one per channel. Also "tx_antenna"
        // "settings": {"dc_offset": true},    // the driver's (`settings()`)
        // "tx": false,                        // don't transmit with this radio (`disable_tx`)
        // "level": [{"freq": 433e6, "span": 20e6, "gain_db": 40, "offset_db": -52.5, "accuracy": 1, "date": "2026-12-01", "temperature": 31.5}],   // `set_level_table`; date: ISO 8601, temperature: deg C
        // "gain_table": [{"freq": 433e6, "span": 20e6, "gain_db": 40, "error_db": -1.5}],   // `set_gain_table`: what a gain really is, beyond what it reports (`get_rx_gain_actual_db`)
        // "calibrated": "2026-12-01, against a signal generator", "notes": "...", "location": "roof",
        // "max_input_dbm": -15,               // these four are only told (`caps.station`)
        // "rx_start_latency": 0.0012, "tx_start_latency": -0.0004,   // seconds a start by the computer's clock is made early by (`pysdrlib calibrate latency`)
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
          // "gain_db": [[10.7e9, 52], [12.75e9, 48]]   // antenna to the radio's connector (a number, or by frequency)
          // "azimuth": 140, "elevation": 35, "height": 6, "notes": "..."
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

A file can take others in: `"include": ["antennas/*.json", "lab.json"]` reads those too, names and `*` patterns being
relative to the file that says it. Antennas defined in any of them serve all of them (one name, one definition). Radio
entries are matched in this file's order first, then the included files' as listed (a pattern's by name), so the file given
to the server overrides what it includes.

(Comments and `e` notation are for reading here: JSON proper has neither, so write 9750000000 and no comments.) The file is
read as JSON, unless its name ends in `.toml`; one that is not valid JSON is tried as TOML, with the same keys
(`[antenna.MYLPDA]`, `[[radio]]`, `[[radio.chain]]`). Whole examples, and what to watch for: the guide
*Antennas and converters*.
"""
import contextlib
import copy
import glob
import json
from pathlib import Path

try:
    import tomllib
except ImportError:   # Python 3.10
    import tomli as tomllib

from .. import devices, err
from ..base import antennas as _antennas
from ..base import caps as _caps
from ..base import station as _station

_ANTENNA_KEYS = {"usable", "optimal", "tx_optimal", "doc", "kind", "size", "length", "impedance", "notes"}
_RADIO_KEYS = {"driver", "serial", "label", "chain", "ports", "rx_order", "description", "ppm", "ppm_accuracy", "clock_source",
               "bias_t", "rx_antenna", "tx_antenna", "settings", "level", "gain_table", "calibrated", "notes", "location", "max_input_dbm", "tx",
               "rx_start_latency", "tx_start_latency"}
_PORT_KEYS = {"channel", "rx", "tx"}
_CHAIN_KEYS = {"direction", "port", "channel", "antenna", "lo", "invert", "lo_accuracy", "polarization", "usable", "optimal",
               "name", "gain_db", "azimuth", "elevation", "height", "notes"}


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
    a third item {"ports": {name: Port}, "rx_order": [channel], "description": text} for a radio that has any of them.
    path: the file read. sources: where each entry is said, for messages"""

    def __init__(self, radios=None, path=None, sources=None):
        self.radios = list(radios or [])
        self.path = path
        self.sources = list(sources or [f"[[radio]] #{i + 1}" for i in range(len(self.radios))])

    def entry_for(self, driver, serial=None, label=None):
        """(chains, ports, rx_order, where it is said) of the first radio entry that matches this radio
        (([], {}, None, None) when none does)"""
        i, chains, extra = self._entry(driver, serial, label)
        if i is None:
            return [], {}, None, None
        return chains, dict(extra.get("ports") or {}), extra.get("rx_order"), self.sources[i]

    def description_for(self, driver, serial=None, label=None):
        """What the first radio entry that matches this radio calls it (None: it doesn't say)"""
        return self._entry(driver, serial, label)[2].get("description")

    def profile_for(self, driver, serial=None, label=None):
        """{key: value} of what the first matching entry has the server do to the radio or tell of it (see `apply_to`)"""
        return {k: v for k, v in self._entry(driver, serial, label)[2].items() if k not in ("ports", "rx_order", "description")}

    def unmatched(self, radios):
        """The entries (where each is said) that match none of `radios`: [(driver, serial, label)]"""
        used = {self._entry(*radio)[0] for radio in radios}
        return [where for i, where in enumerate(self.sources) if i not in used]

    def _entry(self, driver, serial, label):
        """(index, chains, the rest) of the first radio entry that matches ((None, [], {}) when none does)"""
        for i, (match, chains, *extra) in enumerate(self.radios):
            if "driver" in match and not devices.is_a(driver, match["driver"]):
                continue
            if "serial" in match and str(serial) != str(match["serial"]):
                continue
            if "label" in match and (label is None or match["label"].lower() not in str(label).lower()):
                continue
            return i, chains, extra[0] if extra else {}
        return None, [], {}

    def chains_for(self, driver, serial=None, label=None):
        """The chains of the first radio entry that matches this radio ([] when none does)"""
        return self.entry_for(driver, serial, label)[0]

    def apply(self, caps, driver, serial=None, label=None):
        """`caps` with the chains and description this radio has (itself, if it has neither)"""
        chains, description = self.chains_for(driver, serial, label), self.description_for(driver, serial, label)
        profile = self.profile_for(driver, serial, label)
        station = {k: v for k, v in profile.items() if k in _station.INFO_KEYS}
        no_tx = profile.get("tx") is False
        if caps is None or not (chains or description or station or no_tx):
            return caps
        out = copy.copy(caps)
        if chains:
            out.chains = list(chains)
        if description:
            out.description = description
        if station:
            out.station = dict(station)
        if no_tx:
            out.channels = {**out.channels, "tx": 0}
            out.chains = [ch for ch in out.chains if ch.direction != "tx"]
        return out


def _profile(radio):
    """The checked values of an entry's keys that a server applies to the radio, or tells of it"""
    out = {k: radio[k] for k in ("ppm", "ppm_accuracy", "max_input_dbm") if k in radio}
    out.update({k: radio[k] for k in ("rx_start_latency", "tx_start_latency") if k in radio})
    out = {k: _station.number(k, v) for k, v in out.items()}
    if "ppm_accuracy" in out and ("ppm" not in out or out["ppm_accuracy"] < 0):
        raise ValueError("ppm_accuracy goes with ppm, and is 0 or more")
    for key in ("bias_t", "tx"):
        if key in radio:
            if type(radio[key]) is not bool:
                raise ValueError(f"{key} is true or false, not {radio[key]!r}")
            out[key] = radio[key]
    for key in ("clock_source", "calibrated", "notes"):
        if key in radio:
            if not isinstance(radio[key], str):
                raise ValueError(f"{key} is text, not {radio[key]!r}")
            out[key] = radio[key]
    if "location" in radio:
        out["location"] = radio["location"]
    for key in ("rx_antenna", "tx_antenna"):
        if key in radio:
            names = radio[key] if isinstance(radio[key], list) else [radio[key]]
            if not names or not all(isinstance(n, str) for n in names):
                raise ValueError(f"{key} is a name, or a list of one per channel, not {radio[key]!r}")
            out[key] = radio[key]
    if "settings" in radio:
        if not isinstance(radio["settings"], dict):
            raise ValueError(f"settings is a table of values by name, not {radio['settings']!r}")
        out["settings"] = dict(radio["settings"])
    if "level" in radio:
        if not isinstance(radio["level"], list):
            raise ValueError(f"level is a list of points, not {radio['level']!r}")
        for point in radio["level"]:
            _station.LevelPoint.make(point)
        out["level"] = list(radio["level"])
    if "gain_table" in radio:
        if not isinstance(radio["gain_table"], list):
            raise ValueError(f"gain_table is a list of points, not {radio['gain_table']!r}")
        for point in radio["gain_table"]:
            _station.GainPoint.make(point)
        out["gain_table"] = list(radio["gain_table"])
    return out


def apply_to(device, profile):
    """Set up an opened radio as its entry says (`Frontends.profile_for`)"""
    if profile.get("tx") is False:   # first: nothing below needs the transmitter
        device.disable_tx()
    if "clock_source" in profile:
        device.set_clock_source(profile["clock_source"])
    if "ppm" in profile:
        device.set_freq_correction(profile["ppm"], accuracy=profile.get("ppm_accuracy"))
    for direction in ("rx", "tx"):
        names = profile.get(f"{direction}_antenna")
        if names is not None:
            channels = range(device.caps.channels.get(direction, 1))
            for ch, name in (zip(channels, names) if isinstance(names, list) else ((ch, names) for ch in channels)):
                getattr(device, f"set_{direction}_antenna")(name, channel=ch)
    for name, value in profile.get("settings", {}).items():
        device.set_setting(name, value)
    if "level" in profile:
        device.set_level_table(profile["level"])
    if "gain_table" in profile:
        device.set_gain_table(profile["gain_table"])
    info = {k: profile[k] for k in _station.INFO_KEYS if k in profile}
    if info:
        device.set_station(**info)
    if "rx_start_latency" in profile or "tx_start_latency" in profile:
        with contextlib.suppress(err.NotSupported):   # (a radio that starts by its own clock has none to give)
            device.set_start_latency(rx=profile.get("rx_start_latency"), tx=profile.get("tx_start_latency"))
    if "bias_t" in profile:   # last: nothing above failed
        device.set_bias_t(profile["bias_t"])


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


def _register_antennas(data, prefix):
    for name, table in (data.get("antenna") or {}).items():
        _check(f"{prefix}[antenna.{name}]", table, _ANTENNA_KEYS)
        if "size" in table and "length" in table:
            raise ValueError(f"{prefix}[antenna.{name}] has both 'size' and its old name 'length': keep one")
        size = table.get("size", table.get("length"))
        try:
            _antennas.register(_antennas.Antenna(
                name, usable=_ranges(f"antenna.{name}.usable", table.get("usable", [])),
                optimal=_ranges(f"antenna.{name}.optimal", table.get("optimal", [])), doc=str(table.get("doc", "")),
                tx_optimal=_ranges(f"antenna.{name}.tx_optimal", table.get("tx_optimal", [])),
                kind=str(table["kind"]) if "kind" in table else None,
                size=tuple(float(v) for v in size) if size is not None else None,
                impedance=float(table["impedance"]) if "impedance" in table else None), replace=True)
        except (TypeError, ValueError) as e:
            raise ValueError(f"{prefix}[antenna.{name}]: {e}") from None


def _radios(data, prefix):
    """The entries `Frontends` takes, from one file's `radio`"""
    radios = []
    for i, radio in enumerate(data.get("radio") or []):
        where = f"{prefix}[[radio]] #{i + 1}"
        _check(where, radio, _RADIO_KEYS)
        match = {k: str(radio[k]) for k in ("driver", "serial", "label") if k in radio}
        if not match:
            raise ValueError(f"{where} needs a driver, serial or label to say which radio it is")
        ports = _ports(where, {} if radio.get("ports") is None else radio["ports"])
        order = radio.get("rx_order")
        if order is not None and not (isinstance(order, list) and all(type(c) is int for c in order)):
            raise ValueError(f"{where} rx_order is a list of channel numbers, not {order!r}")
        description = radio.get("description")
        if description is not None and not isinstance(description, str):
            raise ValueError(f"{where} description is text, not {description!r}")
        try:
            profile = _profile(radio)
        except (TypeError, ValueError) as e:
            raise ValueError(f"{where} {e}") from None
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
                                              channel=c.get("channel"), polarization=c.get("polarization"),
                                              gain_db=c.get("gain_db"), azimuth=c.get("azimuth"), elevation=c.get("elevation"),
                                              height=c.get("height"), notes=str(c.get("notes", ""))))
            except ValueError as e:
                raise ValueError(f"{cwhere}: {e}") from None
        extra = {"ports": ports, "rx_order": order, "description": description, **profile}
        radios.append((match, chains, extra) if ports or order is not None or description or profile else (match, chains))
    return radios


def _files(data, path, above=()):
    """[(path, data)] of a file and all it includes, itself first. above: the files that led here"""
    _check("the file" if path is None else str(path), data, {"antenna", "radio", "include", "notes"})
    include = data.get("include") or []
    if not (isinstance(include, list) and all(isinstance(i, str) and i for i in include)):
        raise ValueError(f"include is a list of file names, not {include!r}")
    out = [(path, data)]
    if not include:
        return out
    if path is None:
        raise ValueError("include needs the file's own path, which names are relative to")
    above = (*above, Path(path).resolve())
    for name in include:
        full = Path(path).parent / Path(name).expanduser()
        found = sorted(glob.glob(str(full))) if glob.has_magic(name) else [full]
        for other in map(Path, found):
            if other.resolve() in above:
                raise ValueError(f"{path} includes {other}, which includes it")
            try:
                out += _files(_read(other), other, above)
            except OSError as e:
                raise ValueError(f"{path} includes {other}, which can't be read: {e}") from None
    return out


def parse(data, path=None) -> Frontends:
    """A `Frontends` from what `json` or `tomllib` read, with the files it includes (registers the antennas they define).
    Raises ValueError saying what is wrong"""
    files, seen = [], set()
    for file, table in _files(data, path):
        key = None if file is None else Path(file).resolve()
        if key not in seen:   # (one that two files include is read once)
            seen.add(key)
            files.append(("" if len(seen) == 1 else f"{file}: ", file, table))
    defined = {}
    for prefix, file, table in files:
        for name in table.get("antenna") or {}:
            if name in defined:
                raise ValueError(f"antenna {name!r} is defined in both {defined[name]} and {file}")
            defined[name] = file
        _register_antennas(table, prefix)
    radios, sources = [], []
    for prefix, file, table in files:
        found = _radios(table, prefix)
        radios += found
        shown = "" if file is None else f"{file}: "
        sources += [f"{shown}[[radio]] #{i + 1}" for i in range(len(found))]
    return Frontends(radios, path, sources)


def _read(path):
    """One file's table: JSON, or TOML when the name ends in `.toml` or it is not valid JSON"""
    raw = Path(path).read_bytes()
    try:
        if Path(path).suffix.lower() == ".toml":
            return tomllib.loads(raw.decode())
        try:
            return json.loads(raw)
        except ValueError as first:   # not JSON: TOML, and if that is not either, say why it is not JSON (the default)
            try:
                return tomllib.loads(raw.decode())
            except (tomllib.TOMLDecodeError, UnicodeDecodeError):
                raise ValueError(f"not valid JSON ({first}), nor TOML") from None
    except (tomllib.TOMLDecodeError, UnicodeDecodeError, ValueError) as e:
        raise ValueError(f"{path}: {e}") from None


def load(path) -> Frontends:
    """Read a frontends file and what it includes. Raises ValueError (naming the file) when one cannot be read or is wrong"""
    try:
        return parse(_read(path), path)
    except (OSError, ValueError) as e:
        text = str(e)
        raise ValueError(text if text.startswith(str(path)) else f"{path}: {text}") from None
