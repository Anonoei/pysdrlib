"""Frequencies, rates, counts, times, sizes and gains as people write them, for command lines, config files and GUIs

    from pysdrlib import units

    units.parse_hz("433.92M")       # 433920000.0   ("2.4 GHz", "250k", 100e6)
    units.parse_count("1.5M")       # 1500000
    units.parse_time("5min")        # 300.0 seconds ("500ms", "2h", 1.5)
    units.parse_size("2GB")         # 2000000000 bytes ("512MiB")
    units.parse_rate("10 MB/s")     # 10000000.0 bytes/s ("80 Mbps" too)
    units.parse_db("-3 dB")         # -3.0
    units.parse_gain("30dB")        # units.dB(30) ("0.5": a fraction of the range, "auto" or "auto-clip")
    units.dB(30)                    # a gain in decibels, as `set_rx_gain` takes it
    units.parse_range("118M-174M")  # (118000000.0, 174000000.0)
    units.format(433.92e6, "Hz")    # "433.92 MHz"
    units.format(3672.123e6, "Hz", precision=3, prefix="M")   # "3672.123 MHz"

Every `parse_*` takes a string or a number (given back, checked the same way) and raises `ValueError` for anything else,
including what is left over after a number: nothing is guessed. They work as argparse types, whose message then says what
was expected:

    parser.add_argument("--freq", type=units.parse_hz)

The prefixes are `k` (or `K`), `M` and `G` (sizes: also `T`). A unit is optional and in any case ("MHz", "Mhz"), but
a prefix is not: `m` is milli, never mega. In a time, `m` is minutes (as is `min`) and `ms` milliseconds.

The small prefixes `format` prints (`m`, `u` or `µ`, `n`) are read when the unit follows, written as it is: "500 mHz",
"25 us". Alone they are refused ("100m" is not a frequency), as is "100mhz". With it, they mean what
they say: "100mHz" is a tenth of a hertz, and megahertz is always "MHz".

## Bytes and bits

`MB` is 10^6 bytes and `MiB` 2^20. A `b` is a bit: `parse_rate` takes "MB/s" and "MBps" as bytes per second, "Mb/s"
and "Mbps" as bits (an eighth of that), and `parse_size` refuses "Mb" rather than read bits as bytes. All lowercase
("500mb") is read as bytes by `parse_size`; `parse_rate` goes by the case of the `B`.

## Extending them

Each `parse_*` is a `Quantity`. `extend` gives a new one that takes more, leaving the original (and pysdrlib's own command
line) as it was, and a project declares its own the same way:

    parse_age = units.parse_time.extend(suffixes={"day": 86400}, expected="an age such as 2h or 3day")
    parse_baud = units.Quantity("a symbol rate such as 50k", unit="Bd", minimum=0)
    parse_wide = units.parse_hz.extend(prefixes={"T": 10**12})
"""
import argparse
import functools
import math
import re
from decimal import Decimal

from ._compat import StrEnum

__all__ = ["UnitError", "Quantity", "PREFIXES", "parse_hz", "parse_count", "parse_time", "parse_size", "parse_rate",
           "parse_db", "parse_gain", "parse_range", "dB", "format"]

PREFIXES = {"": 1, "k": 10**3, "K": 10**3, "M": 10**6, "G": 10**9}

class UnitError(ValueError, argparse.ArgumentTypeError):
    """Text that isn't the quantity asked for (a ValueError; argparse shows its message)"""

_SMALL = {"m": -3, "u": -6, "µ": -6, "μ": -6, "n": -9}   # (the micro sign, and the Greek letter)

def _takes_small(unit):
    """Whether values in `unit` take m, µ and n: not dB, bytes, bits, % or ppm, nor a value without a unit"""
    return bool(unit) and not (unit.lower().startswith(("db", "%", "ppm")) or _DATA.fullmatch(unit))

_DATA = re.compile(r"i?[Bb](/.*|ps)?|i?bit.*")   # bytes and bits, and their rates (not "Bd")
_BITS = re.compile(r"[KMGT]i?b")                 # "Mb": bits, where bytes are asked for
_RATE = re.compile(r"(?:([kKMGT])(i?))?\s*(B/s|Bps|b/s|bps|bit/s)?")

_NUMBER = re.compile(r"\s*([+-]?(?:\d+(?:_\d+)*(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*(.*?)\s*", re.DOTALL)

class Quantity:
    """A kind of value: calling it with text (or a number) gives the value in its base unit, or raises `UnitError`.

    expected: what the error says was expected ("a time such as 10 or 5min")
    unit: may follow a prefix or the number, in any case ("Hz")
    prefixes: {prefix: factor}, case as written (default `PREFIXES`; {"": 1}: none)
    suffixes: {whole suffix: factor}, in any case, looked at first ({"min": 60})
    minimum: the least it may be (None: anything finite)
    kind: what is returned, `float` or `int` (a fraction is dropped)
    whole: refuse a fraction instead of dropping it
    """
    def __init__(self, expected: str, unit: str = "", prefixes=None, suffixes=None, minimum=None, kind=float, whole=False):
        self.expected = expected
        self.unit = unit
        self.prefixes = dict(PREFIXES if prefixes is None else prefixes)
        self.prefixes.setdefault("", 1)
        self.suffixes = {k.lower(): v for k, v in (suffixes or {}).items()}
        self.minimum = minimum
        self.kind = kind
        self.whole = whole

    def __repr__(self):
        return f"Quantity({self.expected!r})"

    def extend(self, expected=None, prefixes=None, suffixes=None):
        """A new Quantity that also takes these prefixes and suffixes (replacing those of the same name)"""
        return type(self)(self.expected if expected is None else expected, self.unit, {**self.prefixes, **(prefixes or {})},
                        {**self.suffixes, **(suffixes or {})}, self.minimum, self.kind, self.whole)

    def _factor(self, suffix):
        if suffix.lower() in self.suffixes:
            return self.suffixes[suffix.lower()]
        for prefix, factor in sorted(self.prefixes.items(), key=lambda p: -len(p[0])):   # (the empty one last)
            if suffix.startswith(prefix) and suffix[len(prefix):].lstrip().lower() in ("", self.unit.lower()):
                return factor
        # what `format` prints below 1: only with the unit, exactly, so a bare "100m" is not read as a thousandth
        if len(self.prefixes) > 1 and _takes_small(self.unit):
            for prefix, power in _SMALL.items():
                if suffix.startswith(prefix) and suffix[len(prefix):].lstrip() == self.unit:
                    return Decimal(1).scaleb(power)
        return None

    def __call__(self, value):
        error = UnitError(f"expected {self.expected}, not {value!r}")
        if isinstance(value, str):
            match = _NUMBER.fullmatch(value)
            factor = self._factor(match[2]) if match else None
            if factor is None:
                raise error
            try:
                number = float(Decimal(match[1]) * Decimal(str(factor)))   # (exact: "1200.36M" is 1200360000)
            except ArithmeticError:   # an exponent past what Decimal holds
                raise error from None
        elif isinstance(value, bool):
            raise error
        else:
            try:
                number = float(value)
            except (TypeError, ValueError):
                raise error from None
        if not math.isfinite(number) or (self.minimum is not None and number < self.minimum) \
                or (self.whole and not number.is_integer()):
            raise error
        return self.kind(number)

class _Size(Quantity):
    def _factor(self, suffix):
        return None if _BITS.fullmatch(suffix) else super()._factor(suffix)

class _Rate(Quantity):
    """In bytes per second. The case of the B says bytes or bits, so the unit isn't taken in any case"""
    def _factor(self, suffix):
        if suffix.lower() in self.suffixes:
            return self.suffixes[suffix.lower()]
        match = _RATE.fullmatch(suffix)
        if match is None or (match[2] and not match[3]):
            return None
        prefix, binary, unit = match.groups()
        factor = Decimal(1024 if binary else 1000) ** ("KMGT".index(prefix.upper()) + 1 if prefix else 0)
        return factor / 8 if unit and unit.startswith("b") else factor

#: A frequency, bandwidth or sample rate in Hz: "433.92M", "2.4 GHz", 100e6
parse_hz = Quantity("a number such as 2.4e6 or 2.4M Hz", "Hz")
#: A whole number, 0 or more: "1M", "1e6", "1.5k"
parse_count = Quantity("a whole number, 0 or more", minimum=0, kind=int, whole=True)
#: A duration in seconds, 0 or more: "10", "500ms", "30s", "5m" or "5min", "2h", and us, µs, ns
parse_time = Quantity("a time such as 10, 500ms, 30s, 5m or 2h", prefixes={}, minimum=0,
                      suffixes={"s": 1, "ms": "0.001", "us": "0.000001", "µs": "0.000001", "μs": "0.000001", "ns": "0.000000001",
                                "m": 60, "min": 60, "h": 3600})
#: A size in bytes, 0 or more: "4096", "500MB", "2G" (powers of 1000), "512MiB" (of 1024). A fraction of a byte is dropped
parse_size = _Size("a size such as 500MB, 2GB or 512MiB", "B", prefixes={**PREFIXES, "T": 10**12}, minimum=0, kind=int,
                      suffixes={"kb": 10**3, "mb": 10**6, "gb": 10**9, "tb": 10**12,
                                "kib": 2**10, "mib": 2**20, "gib": 2**30, "tib": 2**40})
#: A data rate in bytes per second, 0 or more: "10 MB/s", "10MBps", "80 Mbps" or "80 Mb/s" (bits), "1.5 GiB/s", "10M"
parse_rate = _Rate("a data rate such as 10 MB/s or 80 Mbps", prefixes={}, minimum=0)
#: Decibels: "20", "-3 dB"
parse_db = Quantity("decibels such as 20 or 20dB", "dB", prefixes={})

@functools.total_ordering
class dB:
    """A gain in decibels, as `set_rx_gain`, `set_tx_gain`, `initialize` and `record` take it: `units.dB(30)`.
    A plain number there is a fraction of the range, so the two can't be mistaken, and `set_rx_gain` given a `dB` returns
    one. `float()` (or `.value`) is the number, and `dB`s compare with each other; one is never equal to a plain number,
    nor ordered against it"""
    __slots__ = ("value",)

    def __init__(self, value):
        self.value = parse_db(value)

    def __eq__(self, other):
        return self.value == other.value if isinstance(other, dB) else NotImplemented

    def __lt__(self, other):
        return self.value < other.value if isinstance(other, dB) else NotImplemented

    def __float__(self):
        return float(self.value)

    def __hash__(self):
        return hash(("dB", self.value))

    def __repr__(self):
        return f"units.dB({self.value:g})"

    def __str__(self):
        return f"{self.value:g} dB"

    def json(self):
        """How it crosses to a server (`remote.protocol.unpack` gives the `dB` back)"""
        return {"__dB__": self.value}

class GainSearch(StrEnum):
    """A gain found once (`set_rx_gain`): `find_gain`'s goals "snr" and "clip". A string like any: `"auto"` is `GainSearch.AUTO`"""
    AUTO = "auto"
    AUTO_CLIP = "auto-clip"

class GainMode(StrEnum):
    """A receive gain mode (`set_rx_gain_mode`): "manual" (the gain set), "agc" (the radio's own), "track" and "track-clip"
    (a search kept up to date). A string like any: `"agc"` is `GainMode.AGC`"""
    MANUAL = "manual"
    AGC = "agc"
    TRACK = "track"
    TRACK_CLIP = "track-clip"

GainMode.TRACKING = (GainMode.TRACK, GainMode.TRACK_CLIP)   # the modes that search again as the signal changes
GAIN_SEARCHES = tuple(GainSearch)                           # gains found once
GAIN_MODES = (GainMode.AGC, *GainMode.TRACKING)             # gains kept, which `set_rx_gain` takes: the radio's own, and those searched again

def parse_gain(text):
    """A gain as people write it: a fraction of the device's range ("0.5" -> 0.5), one of `GAIN_SEARCHES` ("auto",
    "auto-clip") or `GAIN_MODES` ("agc", "track", "track-clip": `set_rx_gain` takes them all; itself), or decibels
    written with their unit ("30dB" -> `dB(30)`). A number is a fraction; a `dB` is itself. Raises `UnitError`"""
    error = UnitError(f"expected a fraction of the gain range (0 to 1), decibels such as 30dB, or one of "
                      f"{', '.join(GAIN_SEARCHES + GAIN_MODES)}, not {text!r}")
    if isinstance(text, dB):
        return text
    if isinstance(text, str):
        text = text.strip()
        if text.lower() in GAIN_SEARCHES + GAIN_MODES:
            return text.lower()
        if text.lower().endswith("db"):
            try:
                return dB(parse_db(text))
            except UnitError:
                raise error from None
    if isinstance(text, bool):
        raise error
    try:
        fraction = float(text)
    except (TypeError, ValueError):
        raise error from None
    if not 0.0 <= fraction <= 1.0:
        raise error
    return fraction

def parse_range(text, parse=parse_hz):
    """Two values joined by "-", the lower first: "118M-174M" -> (118e6, 174e6). parse: what reads each end (`parse_hz`).
    Raises `UnitError`"""
    error = UnitError(f"expected a range such as 118M-174M, not {text!r}")
    if not isinstance(text, str):
        raise error
    found = []
    for at in (k for k, c in enumerate(text) if c == "-"):   # (a "-" may also be a sign or in an exponent)
        try:
            found.append((parse(text[:at].strip()), parse(text[at + 1:].strip())))
        except ValueError:
            pass
    if len(found) != 1 or found[0][0] > found[0][1]:
        raise error
    return found[0]

_POWERS = {"G": 9, "M": 6, "k": 3, "": 0, "m": -3, "µ": -6, "n": -9}   # (largest first)

def _scaled(value, power):
    return value / 10 ** power if power >= 0 else value * 10 ** -power

def _pick(value, unit, precision):
    """The prefix for `value`, chosen from what will be printed: 999999.9 at 0 places is 1 MHz, not 1000 kHz"""
    def rounded(power):
        shown = abs(_scaled(value, power))
        # (as `.12g` prints it: 0.9999999999999999 s is 1 s, not 1000 ms)
        return float(f"{shown:.12g}") if precision is None else round(shown, precision)
    names = list(_POWERS)
    for name, below in zip(names, names[1:4]):   # (G, M, k)
        if rounded(_POWERS[below]) >= 1000:
            return name
    small = _takes_small(unit) and value != 0 and math.isfinite(value)
    if not small or rounded(0) >= 1:
        return ""
    return next((name for name in ("m", "µ") if rounded(_POWERS[name]) >= 1), "n")

def format(value: float, unit: str = "", precision: int | None = None, prefix: str | None = None,
           sign: bool = False, compact: bool = False) -> str:
    """`value` with the largest prefix that leaves at least 1 before the point: "433.92 MHz", "250 k" without a unit

    Below 1, a value with a unit takes m, µ or n: "12.5 ms", "25 µs". Not zero, nor dB, bytes, bits, % or ppm. The parsers
    read these back.

    precision: decimal places after the prefix, zeros kept, for measured values and columns: 3 gives "751.123 MHz".
    None: as many as the value has, up to 12 significant digits.
    prefix: use this one whatever the size (one of `PREFIXES`, or "m", "u" or "µ", "n"): "M" gives "3672.123 MHz", ""
    the base unit. None: chosen from the value (as rounded to `precision`).
    sign: "+" before a value that isn't negative, for offsets: "+12.5 kHz".
    compact: for axis labels and narrow places: no space, and no zeros at the end: "100M", "1.235MHz" (precision=3)"""
    if value == 0:
        value = 0.0   # (-0.0 isn't below 0: no "-")
    if prefix is None:
        prefix = _pick(value, unit, precision)
    elif prefix not in PREFIXES and prefix not in _SMALL:
        raise ValueError(f"prefix is one of {', '.join(map(repr, [*PREFIXES, *_SMALL]))}, not {prefix!r}")
    prefix = {"K": "k", "u": "µ", "μ": "µ"}.get(prefix, prefix)
    spec = ("+" if sign else "") + (".12g" if precision is None else f".{precision}f")
    number = f"{_scaled(value, _POWERS[prefix]):{spec}}"
    if compact:
        if "." in number and "e" not in number:
            number = number.rstrip("0").rstrip(".")
        return f"{number}{prefix}{unit}"
    return f"{number} {prefix}{unit}".rstrip()
