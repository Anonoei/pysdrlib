"""Frequencies, rates, counts, times, sizes and gains as people write them, for command lines, config files and GUIs

    from pysdrlib import units

    units.parse_hz("433.92M")       # 433920000.0   ("2.4 GHz", "250k", 100e6)
    units.parse_count("1.5M")       # 1500000
    units.parse_time("5min")        # 300.0 seconds ("500ms", "2h", 1.5)
    units.parse_size("2GB")         # 2000000000 bytes ("512MiB")
    units.parse_db("-3 dB")         # -3.0
    units.format(433.92e6, "Hz")    # "433.92 MHz"

Every `parse_*` takes a string or a number (given back, checked the same way) and raises `ValueError` for anything else,
including what is left over after a number: nothing is guessed. They work as argparse types, whose message then says what
was expected:

    parser.add_argument("--freq", type=units.parse_hz)

The prefixes are `k` (or `K`), `M` and `G` (sizes: also `T`). A unit is optional and in any case ("MHz", "Mhz"), but
a prefix is not: `m` is milli, never mega. In a time, `m` is minutes (as is `min`) and `ms` milliseconds.

## Extending them

Each `parse_*` is a `Quantity`. `extend` gives a new one that takes more, leaving the original (and pysdrlib's own command
line) as it was, and a project declares its own the same way:

    parse_age = units.parse_time.extend(suffixes={"day": 86400}, expected="an age such as 2h or 3day")
    parse_baud = units.Quantity("a symbol rate such as 50k", unit="Bd", minimum=0)
    parse_wide = units.parse_hz.extend(prefixes={"T": 10**12})
"""
import argparse
import math
import re
from decimal import Decimal

__all__ = ["UnitError", "Quantity", "PREFIXES", "parse", "parse_hz", "parse_count", "parse_time", "parse_size",
           "parse_db", "format"]

PREFIXES = {"": 1, "k": 10**3, "K": 10**3, "M": 10**6, "G": 10**9}

class UnitError(ValueError, argparse.ArgumentTypeError):
    """Text that isn't the quantity asked for (a ValueError; argparse shows its message)"""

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
        return Quantity(self.expected if expected is None else expected, self.unit, {**self.prefixes, **(prefixes or {})},
                        {**self.suffixes, **(suffixes or {})}, self.minimum, self.kind, self.whole)

    def _factor(self, suffix):
        if suffix.lower() in self.suffixes:
            return self.suffixes[suffix.lower()]
        for prefix, factor in sorted(self.prefixes.items(), key=lambda p: -len(p[0])):   # (the empty one last)
            if suffix.startswith(prefix) and suffix[len(prefix):].lstrip().lower() in ("", self.unit.lower()):
                return factor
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

def parse(value, unit: str = "") -> float:
    """The number `value` holds ("2.4G", "433.92e6", "10_000"), with an optional prefix, then optionally `unit`"""
    return Quantity(f"a number such as 2.4e6 or 2.4M{unit and ' ' + unit}", unit)(value)

#: A frequency, bandwidth or sample rate in Hz: "433.92M", "2.4 GHz", 100e6
parse_hz = Quantity("a number such as 2.4e6 or 2.4M Hz", "Hz")
#: A whole number, 0 or more: "1M", "1e6", "1.5k"
parse_count = Quantity("a whole number, 0 or more", minimum=0, kind=int, whole=True)
#: A duration in seconds, 0 or more: "10", "500ms", "30s", "5m" or "5min", "2h", and us, µs, ns
parse_time = Quantity("a time such as 10, 500ms, 30s, 5m or 2h", prefixes={}, minimum=0,
                      suffixes={"s": 1, "ms": "0.001", "us": "0.000001", "µs": "0.000001", "ns": "0.000000001",
                                "m": 60, "min": 60, "h": 3600})
#: A size in bytes, 0 or more: "4096", "500MB", "2G" (powers of 1000), "512MiB" (of 1024). A fraction of a byte is dropped
parse_size = Quantity("a size such as 500MB, 2GB or 512MiB", "B", prefixes={**PREFIXES, "T": 10**12}, minimum=0, kind=int,
                      suffixes={"kb": 10**3, "mb": 10**6, "gb": 10**9, "tb": 10**12,
                                "kib": 2**10, "mib": 2**20, "gib": 2**30, "tib": 2**40})
#: Decibels: "20", "-3 dB"
parse_db = Quantity("decibels such as 20 or 20dB", "dB", prefixes={})

def format(value: float, unit: str = "") -> str:
    """`value` with the largest prefix that leaves at least 1 before the point: "433.92 MHz", "250 k" without a unit"""
    for power, prefix in ((9, "G"), (6, "M"), (3, "k")):
        if abs(value) >= 10 ** power:
            return f"{value / 10 ** power:.12g} {prefix}{unit}"
    return f"{value:.12g} {unit}".rstrip()
