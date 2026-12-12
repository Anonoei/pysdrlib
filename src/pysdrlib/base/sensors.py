"""Sensor readings as plain facts: a reading's text ("true", "locked", "47.5 C") as a bool or degrees

Pure: no hardware. `Device.sensors` gives the standard ones, drivers map their own to them (`Device._standard_sensors`)."""
from typing import Optional

_TRUE, _FALSE = ("true", "locked", "yes", "on", "1"), ("false", "unlocked", "no", "off", "0")


def flag(reading) -> Optional[bool]:
    """A reading as locked or not: a bool, "true", "locked"... ; None when it isn't one of those"""
    if isinstance(reading, bool):
        return reading
    if isinstance(reading, (int, float)):
        return bool(reading)
    word = str(reading).strip().lower().split()
    if word and word[0] in _TRUE:
        return True
    if word and word[0] in _FALSE:
        return False
    return None


def celsius(reading) -> Optional[float]:
    """A temperature reading in degrees Celsius: a number, or "47.5 C" (or "F", "K"); None when it isn't one"""
    if isinstance(reading, bool):
        return None
    if isinstance(reading, (int, float)):
        return float(reading)
    parts = str(reading).strip().split()
    try:
        value = float(parts[0])
    except (IndexError, ValueError):
        return None
    unit = parts[1].upper() if len(parts) > 1 else "C"
    if unit.startswith("F"):
        return (value - 32.0) * 5.0 / 9.0
    if unit.startswith("K"):
        return value - 273.15
    return value


def first(raw, names):
    """The first of `names` that `raw` has, as its reading (None: none)"""
    for name in names:
        if name in raw:
            return raw[name]
    return None
