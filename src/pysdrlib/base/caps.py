"""What a device can do: tuning and rate ranges, gain stages, filters, antennas, settings

`Device.caps` is a `Capabilities`. Before `open()` it describes the device class (from the class's CAPS); after, the
driver refines it for the unit that is attached (a tuner's real gain steps, the rates its firmware offers...).

    caps = sdr.caps
    caps.freq                 # [Range(lo, hi)]: tunable ranges
    caps.rates                # [Range]: a Range with lo == hi is one discrete rate
    caps.rx_rates             # [Range]: the receive rates, where they are more (pysdrlib's DDC makes the rest); [] if not
    caps.gains["rx"]          # {stage name: GainStage}, names as the device calls them
    caps.settings             # {name: Setting}: the device's own controls (sdr.set_setting(name, value))
    caps.loss_detection       # how much of what is lost `RxMeta.gaps` and `stats.missing` can show: LOSS_DETECTION
"""
import copy
import math
from dataclasses import dataclass, field, asdict
from typing import Any, Optional

DIRECTIONS = ("rx", "tx")

# What `Capabilities.loss_detection` says of the samples a receive stream loses (an overrun of the radio's or the host's
# buffers, a USB or network drop), weakest first:
LOSS_DETECTION = (
    "none",        # nothing: a loss goes unseen
    "rate_only",   # `stats.missing` notices that fewer samples arrived than the rate needs (over a window, with no place; a
                   # transfer lost on its own shows too, once a window later, when what came in never made it up)
    "partial",     # `RxMeta.gaps` places most losses (the radio's timestamps or a counter), some go unseen
    "complete",    # every loss shows in `RxMeta.gaps` (the radio's timestamps or a source that can't lose any)
)

@dataclass(frozen=True)
class GainStage:
    """One adjustable gain element of a device (its name is whatever the device calls it), in dB

    step: spacing of its values (0: continuous). values: the gains it really has, when they are uneven steps (a
    tuner's table); set gains snap to the nearest. default: what `set_rx_gain()` with no value sets.
    """
    step: float
    min: float
    max: float
    default: Optional[float] = None
    values: Optional[tuple] = None

    def __post_init__(self):
        if self.values is not None and not isinstance(self.values, tuple):   # hashable: a gain split is cached on it
            object.__setattr__(self, "values", tuple(self.values))

@dataclass(frozen=True)
class Range:
    """A closed interval [lo, hi] (lo == hi: one value). step: spacing of the values in it (0: continuous)"""
    lo: float
    hi: float
    step: float = 0

    def __contains__(self, value):
        return self.lo <= value <= self.hi

    def clip(self, value):
        return min(max(value, self.lo), self.hi)

    def json(self):
        return [self.lo, self.hi, self.step]

def nearest(ranges, value):
    """The value closest to `value` that one of `ranges` allows (a step is honoured)"""
    best, best_d = None, None
    for r in ranges:
        v = r.clip(value)
        if r.step:
            v = r.lo + round((v - r.lo) / r.step) * r.step
            v = r.clip(v)
        d = abs(v - value)
        if best_d is None or d < best_d:
            best, best_d = v, d
    return value if best is None else best

def at_least(ranges, value):
    """The smallest value of `ranges` that is `value` or more (a step is honoured: the next step up), None when they all stop short of it"""
    best = None
    for r in ranges:
        if value > r.hi:
            continue
        v = max(value, r.lo)
        if r.step:
            v = r.lo + math.ceil((v - r.lo) / r.step - 1e-9) * r.step
            if v > r.hi:
                continue
        if best is None or v < best:
            best = v
    return best

def contains(ranges, value):
    return any(value in r for r in ranges)

def _ranges_json(rs):
    return [[r.lo, r.hi, r.step] for r in rs]

POLARIZATIONS = ("H", "V", "RHCP", "LHCP")   # what a chain's feed takes in (`Chain.polarization`)

@dataclass(frozen=True)
class Chain:
    """Hardware between a radio and the air that moves frequencies (an LNB, an up/downconverter, a mixer + power amplifier)
    and the antenna on it. Frequencies a program asks for are over the air ("RF"); the radio tunes "IF".

    direction: "rx" or "tx" (a radio can have a chain of each). port: the radio's antenna port it sits behind (None: the
    one for any port that has no chain of its own). channel: the radio's channel it is on (None: any), for a radio whose
    channels' ports share names (a B210's RX2 on channels 0 and 1, a dual-feed LNB's two outputs on them). lo: Hz of the external LO (0: none, RF == IF); a measured one where it
    has been measured. lo_accuracy: how well `lo` is known, a standard error [Hz] (None: not known; an LNB's LO is off by
    tens of kHz to a MHz unless measured or locked). invert: the LO is above the
    signal, RF = lo - IF and the spectrum arrives mirrored (RF = IF + lo otherwise).
    antenna: the standard of antenna fitted to it (see `pysdrlib.base.antennas`). usable: [Range] of RF Hz it works at at all
    (empty: the antenna's, else whatever the radio's tuning gives). optimal: [Range] of RF Hz it is best at (empty: the antenna's, and on a tx chain
    its `tx_optimal` if it has one).
    polarization: what the feed takes in, one of `POLARIZATIONS` ("H", "V", "RHCP", "LHCP"; None: not said). It describes
    the feed, not the signal.
    gain_db: the gain from the antenna to the radio's connector, negative for a loss (an LNB less its cable): a number, or
    ((Hz over the air, dB), ...) between which `gain_at` interpolates (None: not said). A level at the connector less this
    is the level at the antenna. azimuth, elevation [degrees, from true north and the horizon] and height [m]: where the
    antenna points and is. notes: anything else. These only tell: nothing is set by them.
    """
    direction: str = "rx"
    port: Optional[str] = None
    antenna: Optional[str] = None
    lo: float = 0.0
    invert: bool = False
    lo_accuracy: Optional[float] = None
    usable: list = field(default_factory=list)
    optimal: list = field(default_factory=list)
    name: str = ""
    channel: Optional[int] = None
    polarization: Optional[str] = None
    gain_db: object = None
    azimuth: Optional[float] = None
    elevation: Optional[float] = None
    height: Optional[float] = None
    notes: str = ""
    info: dict = field(default_factory=dict, compare=False)     # the antenna's description as the server that sent this chain knew it

    def __post_init__(self):
        if self.direction not in DIRECTIONS:
            raise ValueError(f"a chain's direction is rx or tx, not {self.direction!r}")
        if self.invert and not self.lo:
            raise ValueError("an inverting chain needs an LO frequency (lo)")
        if self.lo_accuracy is not None and not self.lo_accuracy >= 0:
            raise ValueError(f"a chain's lo_accuracy is a standard error in Hz (>= 0), not {self.lo_accuracy!r}")
        if self.polarization is not None and self.polarization not in POLARIZATIONS:
            raise ValueError(f"a chain's polarization is one of {', '.join(POLARIZATIONS)} (or None), not {self.polarization!r}")
        if self.channel is not None and not (isinstance(self.channel, int) and not isinstance(self.channel, bool) and self.channel >= 0):
            raise ValueError(f"a chain's channel is a channel number (>= 0) or None, not {self.channel!r}")
        for name in ("azimuth", "elevation", "height"):
            if getattr(self, name) is not None:
                object.__setattr__(self, name, _number(f"a chain's {name}", getattr(self, name)))
        object.__setattr__(self, "gain_db", _gain_table(self.gain_db))

    def gain_at(self, freq=None) -> Optional[float]:
        """The gain from the antenna to the radio's connector at `freq` Hz over the air [dB]: between the points either
        side, and the end point's beyond them. None: not said (or it varies and no `freq` is given)"""
        g = self.gain_db
        if g is None or isinstance(g, float):
            return g
        if freq is None:
            return None
        if freq <= g[0][0]:
            return g[0][1]
        for (f0, g0), (f1, g1) in zip(g, g[1:]):
            if freq <= f1:
                return g0 + (g1 - g0) * (freq - f0) / (f1 - f0)
        return g[-1][1]

    @property
    def identity(self):
        return not self.lo

    def usable_ranges(self):
        return self.usable or _standard(self.antenna, "usable")

    def optimal_ranges(self):
        if self.optimal:
            return self.optimal
        tx = _standard(self.antenna, "tx_optimal") if self.direction == "tx" else []
        return tx or _standard(self.antenna, "optimal")

    def to_if(self, rf):
        """The radio frequency for an over-the-air one"""
        return self.lo - rf if self.invert else rf - self.lo

    def to_rf(self, if_):
        """The over-the-air frequency for one the radio tunes"""
        return self.lo - if_ if self.invert else if_ + self.lo

    def span_to_rf(self, lo, hi):
        a, b = self.to_rf(lo), self.to_rf(hi)
        return (min(a, b), max(a, b))

    def span_to_if(self, lo, hi):
        a, b = self.to_if(lo), self.to_if(hi)
        return (min(a, b), max(a, b))

    def rf_ranges(self, ranges):
        """`ranges` (what the radio tunes) as the over-the-air ranges they give through this chain, held to what it is usable at"""
        out = []
        for r in ranges:
            lo, hi = self.span_to_rf(r.lo, r.hi)
            out.append(Range(lo, hi, r.step))
        use = self.usable_ranges()
        if not use:
            return out
        return [Range(max(a.lo, u.lo), min(a.hi, u.hi)) for a in out for u in use if max(a.lo, u.lo) <= min(a.hi, u.hi)]

    def describe(self):
        """What is known about the antenna on it (`pysdrlib.base.antennas.Antenna.describe`), None when it names none: from the
        registry where it has it, else what the server said"""
        if not self.antenna:
            return None
        from . import antennas
        found = antennas.find(self.antenna)
        return found.describe() if found else (dict(self.info) or {"name": self.antenna})

    def json(self):
        return {"direction": self.direction, "port": self.port, "antenna": self.antenna, "lo": self.lo, "invert": self.invert,
                "lo_accuracy": self.lo_accuracy, "channel": self.channel, "polarization": self.polarization,
                "usable": _ranges_json(self.usable_ranges()), "optimal": _ranges_json(self.optimal_ranges()), "name": self.name,
                "antenna_info": self.describe(),
                "gain_db": [list(p) for p in self.gain_db] if isinstance(self.gain_db, tuple) else self.gain_db,
                "azimuth": self.azimuth, "elevation": self.elevation, "height": self.height, "notes": self.notes}

def _number(what, value) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{what} is a number, not {value!r}")
    return float(value)

def _gain_table(value):
    """`Chain.gain_db` as a float, a tuple of (Hz, dB) in order of Hz, or None"""
    if value is None:
        return None
    if not isinstance(value, (list, tuple)):
        return _number("a chain's gain_db", value)
    try:
        points = tuple(sorted((_number("gain_db", f), _number("gain_db", g)) for f, g in value))
    except TypeError:
        raise ValueError(f"a chain's gain_db is a number or [[Hz, dB], ...], not {value!r}") from None
    if not points or len({f for f, _ in points}) != len(points):
        raise ValueError("a chain's gain_db table has one gain per frequency, and at least one")
    return points

def _standard(name, what):
    if not name:
        return []
    from . import antennas
    found = antennas.find(name)
    return list(getattr(found, what)) if found else []

def chain_from_json(obj) -> Chain:
    return Chain(direction=obj.get("direction", "rx"), port=obj.get("port"), antenna=obj.get("antenna"), lo=obj.get("lo", 0.0),
                 invert=obj.get("invert", False), lo_accuracy=obj.get("lo_accuracy"), usable=[Range(*r) for r in obj.get("usable", [])],
                 optimal=[Range(*r) for r in obj.get("optimal", [])], name=obj.get("name", ""),
                 channel=obj.get("channel"), polarization=obj.get("polarization"), info=dict(obj.get("antenna_info") or {}),
                 gain_db=obj.get("gain_db"), azimuth=obj.get("azimuth"), elevation=obj.get("elevation"),
                 height=obj.get("height"), notes=obj.get("notes", ""))

@dataclass(frozen=True)
class Port:
    """A connector of a radio by a name of its own (the one printed on it): the channel it is on, and for each direction it
    serves the driver's antenna port there (`rx_antennas()`), or True for a radio with no antenna to select

        {"RX1": Port(0, rx="RX2"), "TRX1": Port(0, rx="TX/RX", tx="TX/RX")}    # two of a B210's
    """
    channel: int = 0
    rx: Any = None
    tx: Any = None

    def __post_init__(self):
        if not (isinstance(self.channel, int) and not isinstance(self.channel, bool) and self.channel >= 0):
            raise ValueError(f"a port's channel is a channel number (>= 0), not {self.channel!r}")
        for d in DIRECTIONS:
            value = getattr(self, d)
            if not (value is None or value is True or (isinstance(value, str) and value)):
                raise ValueError(f"a port's {d} is an antenna name or true, not {value!r}")
        if self.rx is None and self.tx is None:
            raise ValueError("a port needs rx or tx (or both)")

    def json(self):
        return {"channel": self.channel, "rx": self.rx, "tx": self.tx}

@dataclass(frozen=True)
class Setting:
    """A device-specific control. kind: bool, int, float or str; choices: allowed values (None: any of `kind`)

    method: the device method that applies it (called with the value). getter: one that reads it back, if any.
    per_channel: those methods also take `channel=` (the setting is per channel).
    group, advanced, when: where a program shows it (`pysdrlib.controls`): the group it goes in, whether it is for the
    experienced (folded away), and what it depends on, `(control key, *values)`: only used when that control has one of
    them (`("set:ddc", True)`), else a view greys it out.
    """
    kind: type
    doc: str
    method: str
    choices: Optional[tuple] = None
    getter: Optional[str] = None
    default: Any = None
    per_channel: bool = False
    group: str = "Radio"
    advanced: bool = True
    when: Optional[tuple] = None

    def coerce(self, value):
        """`value` as this setting's kind: a bool also from text, "on"/"off" (true/false, yes/no, 1/0). ValueError for
        text that is neither"""
        if self.kind is bool and isinstance(value, str):
            low = value.strip().lower()
            if low in ("1", "on", "true", "yes"):
                return True
            if low in ("0", "off", "false", "no"):
                return False
            raise ValueError(f"expected on or off, not {value!r}")
        return self.kind(value)

@dataclass
class Capabilities:
    """See the module docstring. Lists are empty when the device has no such control"""
    driver: str
    channels: dict = field(default_factory=lambda: {"rx": 1, "tx": 0})
    # what one setting changes: "channel" (just that one), "direction" (every channel of its direction: one synthesizer
    # or clock per direction), "device" (both directions: one for everything)
    shared: dict = field(default_factory=lambda: {"freq": "device", "rate": "device", "gain": "channel",
                                                  "bandwidth": "channel", "antenna": "channel"})
    freq: list = field(default_factory=list)            # [Range] Hz
    rates: list = field(default_factory=list)           # [Range] samples/s
    # [Range] the receive rates, where more than `rates` (empty: the same): a native device's DDC makes those the hardware
    # doesn't (NativeDevice)
    rx_rates: list = field(default_factory=list)
    # receive and transmit at once (False: half-duplex, the other direction's start raises `err.Busy`; or no transmitter)
    full_duplex: bool = False
    # {channels streaming: highest rate of each} where several carry less than one (see `max_rate`)
    channel_rates: dict = field(default_factory=dict)
    # the highest receive rate that arrives whole, where the hardware accepts higher ones it then drops samples at (None:
    # all of `rates`)
    reliable_rate: Optional[float] = None
    hardware_time: bool = False    # it has a clock: `get_time`/`set_time`, and `RxMeta.hw_time`
    timed_start: bool = False      # `start_rx(at=)`: a stream's first sample at a time of that clock
    timed_tx: bool = False         # `start_tx(at=)`: a stream's first sample leaves at a time of that clock
    # seconds from a transmitted sample's time to the same sample's in the receive stream, on a radio that does both at once with
    # the antenna ports looped back (`Device.measure_tx_rx_latency`; None: not measured)
    tx_rx_latency: Optional[float] = None
    tx_rx_latency_measured: bool = False   # that figure was measured on this unit (False: a nominal figure the driver gives)
    fixed: bool = False            # the source's frequency and rate are what it publishes: neither can be set (a shared-memory stream)
    tx_calibration: bool = False   # `calibrate_tx()`: the transmitter is calibrated only when asked (a calibration puts a short carrier pulse on the air)
    loss_detection: str = "none"   # how much of the samples a receive stream loses it can show: see LOSS_DETECTION
    # the standard sensors `Device.sensors` gives on this radio, of ref_locked, lo_locked, temperature and clock_source
    sensors: tuple = ()
    default_freq: Optional[float] = None                # what set_rx_freq() with no value sets
    default_rate: Optional[float] = None
    bandwidths: dict = field(default_factory=lambda: {"rx": [], "tx": []})   # [Range] Hz of analog filter
    gains: dict = field(default_factory=lambda: {"rx": {}, "tx": {}})       # {stage: GainStage}
    gain_modes: dict = field(default_factory=lambda: {"rx": ["manual"], "tx": ["manual"]})
    antennas: dict = field(default_factory=lambda: {"rx": [], "tx": []})
    clock_sources: list = field(default_factory=list)
    settings: dict = field(default_factory=dict)        # {name: Setting}
    chains: list = field(default_factory=list)          # [Chain] hardware between the radio and the air (both directions); empty: none
    ports: dict = field(default_factory=dict)           # {name: Port} the connectors, where named (`Device.set_ports`)
    # the receive gain stages' ranges depend on the frequency: these are the ones where the radio is tuned now (ask again
    # after a retune), and the class's, before it is open, their outer limits
    gain_follows_freq: bool = False
    retune_settle: float = 0.0     # seconds of samples after a retune that may still be settling (see Device.set_rx_freq)
    retune_samples: int = 0        # ... plus samples already in flight from before it (the driver's USB transfers)
    info: dict = field(default_factory=dict)            # serial, hardware revision, firmware... as the driver knows them
    description: str = ""                               # what its owner calls this unit (`Device.set_description`)
    station: dict = field(default_factory=dict)         # its owner's notes and limits (`Device.set_station`, `set_limits`)

    def stage(self, direction, name) -> Optional[GainStage]:
        """The named gain stage of a direction, or None if the device has no such stage"""
        return self.gains[direction.lower()].get(str(name).upper())

    def max_rate(self, channels=1) -> Optional[float]:
        """The highest receive rate to count on with `channels` channels streaming: the top of `rx_rates` (or `rates`),
        held to what that many allow (`channel_rates`) and to `reliable_rate`. None: the rates aren't known"""
        rates = self.rx_rates or self.rates
        if not rates:
            return None
        limits = [rate for n, rate in self.channel_rates.items() if channels >= n]
        if self.reliable_rate:
            limits.append(self.reliable_rate)
        return min([max(r.hi for r in rates), *limits])

    def gain_range(self, direction="rx"):
        """Range of the total gain across a direction's stages"""
        stages = self.gains[direction].values()
        return Range(sum(s.min for s in stages), sum(s.max for s in stages))

    def json(self):
        """Plain types only (for the remote protocol, logs, UIs)"""
        def ranges(rs):
            return [[r.lo, r.hi, r.step] for r in rs]
        return {
            "driver": self.driver,
            "channels": dict(self.channels),
            "shared": dict(self.shared),
            "full_duplex": self.full_duplex,
            "channel_rates": {str(n): rate for n, rate in self.channel_rates.items()},
            "reliable_rate": self.reliable_rate,
            "hardware_time": self.hardware_time,
            "timed_start": self.timed_start,
            "timed_tx": self.timed_tx,
            "tx_rx_latency": self.tx_rx_latency,
            "tx_rx_latency_measured": self.tx_rx_latency_measured,
            "tx_calibration": self.tx_calibration, "fixed": self.fixed,
            "loss_detection": self.loss_detection,
            "sensors": list(self.sensors),
            "freq": ranges(self.freq),
            "rates": ranges(self.rates),
            "rx_rates": ranges(self.rx_rates),
            "default_freq": self.default_freq,
            "default_rate": self.default_rate,
            "bandwidths": {d: ranges(v) for d, v in self.bandwidths.items()},
            "gains": {d: {n: asdict(s) for n, s in st.items()} for d, st in self.gains.items()},
            "gain_modes": {d: list(v) for d, v in self.gain_modes.items()},
            "antennas": {d: list(v) for d, v in self.antennas.items()},
            "clock_sources": list(self.clock_sources),
            "settings": {n: {"kind": s.kind.__name__, "doc": s.doc, "choices": s.choices, "default": s.default,
                         "per_channel": s.per_channel, "group": s.group, "advanced": s.advanced,
                         "when": None if s.when is None else list(s.when)}
                         for n, s in self.settings.items()},
            "chains": [c.json() for c in self.chains],
            "ports": {n: p.json() for n, p in self.ports.items()},
            "gain_follows_freq": self.gain_follows_freq,
            "retune_settle": self.retune_settle,
            "retune_samples": self.retune_samples,
            "info": dict(self.info),
            "description": self.description,
            "station": dict(self.station),
        }

_KINDS = {"bool": bool, "int": int, "float": float, "str": str}

def without_tx(caps):
    """A copy of `caps` for a radio that is not to transmit"""
    out = copy.copy(caps)
    out.channels = {**caps.channels, "tx": 0}
    out.full_duplex = False
    out.timed_tx = False
    out.tx_rx_latency = None
    out.tx_rx_latency_measured = False
    out.tx_calibration = False
    out.chains = [ch for ch in caps.chains if ch.direction != "tx"]
    return out


def from_json(obj) -> Capabilities:
    """The inverse of Capabilities.json() (a remote device's capabilities)"""
    def ranges(rs):
        return [Range(*r) for r in rs]
    return Capabilities(
        driver=obj["driver"],
        channels=dict(obj["channels"]),
        shared=dict(obj.get("shared", {})) or Capabilities(driver="").shared,
        full_duplex=obj.get("full_duplex", False),
        channel_rates={int(n): rate for n, rate in obj.get("channel_rates", {}).items()},
        reliable_rate=obj.get("reliable_rate"),
        hardware_time=obj.get("hardware_time", False),
        timed_start=obj.get("timed_start", False),
        timed_tx=obj.get("timed_tx", False),
        tx_rx_latency=obj.get("tx_rx_latency"),
        tx_rx_latency_measured=obj.get("tx_rx_latency_measured", False),
        tx_calibration=obj.get("tx_calibration", False), fixed=obj.get("fixed", False),
        loss_detection=obj.get("loss_detection", "none"),
        sensors=tuple(obj.get("sensors", ())),
        freq=ranges(obj["freq"]),
        rates=ranges(obj["rates"]),
        rx_rates=ranges(obj.get("rx_rates", [])),
        default_freq=obj.get("default_freq"),
        default_rate=obj.get("default_rate"),
        bandwidths={d: ranges(v) for d, v in obj["bandwidths"].items()},
        gains={d: {n: GainStage(**{**s, "values": tuple(s["values"]) if s.get("values") else None}) for n, s in st.items()}
               for d, st in obj["gains"].items()},
        gain_modes={d: list(v) for d, v in obj["gain_modes"].items()},
        antennas={d: list(v) for d, v in obj["antennas"].items()},
        clock_sources=list(obj["clock_sources"]),
        settings={n: Setting(_KINDS.get(s["kind"], str), s["doc"], "set_setting",
                             tuple(s["choices"]) if s.get("choices") else None, default=s.get("default"),
                             per_channel=s.get("per_channel", False), group=s.get("group", "Radio"),
                             advanced=s.get("advanced", True), when=tuple(s["when"]) if s.get("when") else None)
                  for n, s in obj["settings"].items()},
        chains=[chain_from_json(c) for c in obj.get("chains", [])],
        ports={n: Port(**p) for n, p in obj.get("ports", {}).items()},
        gain_follows_freq=obj.get("gain_follows_freq", False),
        retune_settle=obj.get("retune_settle", 0.0),
        retune_samples=obj.get("retune_samples", 0),
        info=dict(obj.get("info", {})),
        description=obj.get("description", ""),
        station=dict(obj.get("station", {})),
    )

def for_class(cls) -> Capabilities:
    """A fresh copy of the capabilities a device class declares in `CAPS` (what is known before opening one)"""
    caps = copy.deepcopy(cls.CAPS) if cls.CAPS is not None else Capabilities(driver="")
    caps.driver = cls.NAME
    if cls.CAN_TRANSMIT and not caps.channels.get("tx"):
        caps.channels["tx"] = 1
    if not cls.CAN_TRANSMIT:
        caps.gains["tx"] = {}
    caps.full_duplex = bool(cls.CAN_TRANSMIT and cls.DUPLEX)
    if cls.DUPLEX:   # separate receive and transmit synthesizers
        caps.shared.update(freq="direction", rate="direction")
    caps.retune_settle = getattr(cls, "RETUNE_SETTLE", 0.0)
    caps.retune_samples = getattr(cls, "RETUNE_SAMPLES", 0)
    return caps


# --- what a chain reaches, and how well: for choosing radios (`pysdrlib.choose`) and a radio's ports (`Device`) --- #
IDENTITY = Chain()   # nothing between the radio and the air


def span(value) -> tuple:
    """A frequency, or a (low, high) pair of them, as (low, high)"""
    return (value, value) if not isinstance(value, (list, tuple)) else (value[0], value[1])


def merged(ranges) -> list:
    """`ranges` as sorted (lo, hi) with those that touch or overlap joined (a span can cross where one ends and the next begins)"""
    out = []
    for lo, hi in sorted((r.lo, r.hi) for r in ranges):
        if out and lo <= out[-1][1]:
            out[-1][1] = max(out[-1][1], hi)
        else:
            out.append([lo, hi])
    return [tuple(r) for r in out]


def covers(ranges, lo, hi) -> bool:
    """Whether `ranges` hold all of lo..hi"""
    return any(a <= lo and hi <= b for a, b in merged(ranges))


def reach(caps, chain) -> list:
    """The over-the-air ranges the radio (`caps`) tunes through `chain`"""
    return chain.rf_ranges(caps.freq) if caps.freq else chain.usable_ranges()


def fits(caps, chain, value) -> bool:
    """Whether the radio tunes `value` (Hz over the air, or a (low, high) span) through `chain`: yes when neither the radio
    nor the chain says what it reaches"""
    lo, hi = span(value)
    return not (caps.freq or chain.usable_ranges()) or covers(reach(caps, chain), lo, hi)


def off_optimal(chain, value) -> float:
    """How far from its best `chain` is at `value`: 0 when its antenna is best there (or says nothing), else the share of the
    frequency it is off by, capped at 1"""
    best = chain.optimal_ranges()
    if not best:
        return 0.0
    lo, hi = span(value)
    if covers(best, lo, hi):
        return 0.0
    gap = min(max(a - hi, lo - b, 0.0) for a, b in merged(best))
    return max(1e-9, min(1.0, gap / max(abs(hi), 1.0)))


def chain_fit(caps, chain, freq, rate=None) -> tuple:
    """How well `chain` (None: nothing between the radio and the air) serves `freq` Hz over the air, `rate` wide (None: the
    frequency alone): (whether the radio can't tune it through the chain, how far its antenna is from its best across
    that band, 0 to 1). Lower is better: what `Device` picks an antenna port by"""
    chain = chain or IDENTITY
    band = (freq - rate / 2, freq + rate / 2) if rate else freq
    return (not fits(caps, chain, freq), off_optimal(chain, band))
