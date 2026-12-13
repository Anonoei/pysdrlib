"""What an owner knows about one radio where it stands: its level calibration, and notes on it.

Pure: no hardware. `Device.set_level_table` and `set_station` keep these, `caps.station` shows them, and a
server fills them from its frontends file (`pysdrlib.remote.frontends`)."""
import datetime as _dt
import math
from dataclasses import dataclass
from typing import Optional

from . import settings

# What `Device.set_station` takes: for people, nothing acts on it
INFO_KEYS = ("calibrated", "notes", "location", "max_input_dbm")


def number(what, value) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{what} is a number, not {value!r}")
    return float(value)


def when(value) -> str:
    """A date as the ISO 8601 text it is kept as: a string `datetime.fromisoformat` takes ("2026-12-01", "2026-12-01T09:30:00Z"),
    or a `datetime` or `date`. ValueError for anything else"""
    if isinstance(value, (_dt.datetime, _dt.date)):
        return value.isoformat()
    if isinstance(value, str):
        try:
            _dt.datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            raise ValueError(f"a date is ISO 8601 (2026-12-01 or 2026-12-01T09:30:00Z), not {value!r}") from None
        return value.strip()
    raise ValueError(f"a date is ISO 8601 text, not {value!r}")


@dataclass(frozen=True)
class LevelPoint:
    """One measurement of what a level in the samples is at the antenna port: dBm = dBFS + offset_db, at this receive gain
    and within `span` Hz centred on `freq`. gain: the total [dB], or {stage: dB}"""
    freq: float
    span: float
    gain: object
    offset_db: float
    accuracy: Optional[float] = None
    channel: Optional[int] = None
    port: Optional[str] = None
    date: Optional[str] = None            # when it was measured, ISO 8601 ("2026-12-01" or "2026-12-01T09:30:00Z")
    temperature: Optional[float] = None   # the radio's chip [deg C] then, as `sensors()["temperature"]` says

    KEYS = ("freq", "span", "gain_db", "offset_db", "accuracy", "channel", "port", "date", "temperature")

    @classmethod
    def make(cls, table) -> "LevelPoint":
        """From a dict of `KEYS`; ValueError for what makes no sense"""
        if not isinstance(table, dict) or set(table) - set(cls.KEYS):
            raise ValueError(f"a level point is a table of {', '.join(cls.KEYS)}, not {table!r}")
        missing = [k for k in ("freq", "span", "gain_db", "offset_db") if k not in table]
        if missing:
            raise ValueError(f"a level point needs {', '.join(missing)}")
        gain = table["gain_db"]
        gain = ({str(k).upper(): number("gain_db", v) for k, v in gain.items()} if isinstance(gain, dict)
                else number("gain_db", gain))
        accuracy, channel = table.get("accuracy"), table.get("channel")
        if accuracy is not None and number("accuracy", accuracy) < 0:
            raise ValueError("accuracy is a standard error in dB (>= 0)")
        if channel is not None and (type(channel) is not int or channel < 0):
            raise ValueError(f"channel is a channel number (>= 0), not {channel!r}")
        date, temperature = table.get("date"), table.get("temperature")
        if date is not None:
            date = when(date)
        if temperature is not None:
            temperature = number("temperature", temperature)
        return cls(number("freq", table["freq"]), number("span", table["span"]), gain,
                   number("offset_db", table["offset_db"]), accuracy, channel, table.get("port"), date, temperature)

    def fits(self, channel, freq, stages, port) -> bool:
        """Whether it holds for `channel` tuned to `freq` with the gains `stages` ({stage: dB}) on `port`"""
        if self.channel not in (None, channel) or self.port not in (None, port) or freq is None or not stages:
            return False
        if abs(freq - self.freq) > self.span / 2:
            return False
        slack = settings.station.GAIN_SLACK
        if isinstance(self.gain, dict):
            return set(self.gain) == set(stages) and all(abs(stages[k] - v) <= slack for k, v in self.gain.items())
        return abs(sum(stages.values()) - self.gain) <= slack


@dataclass(frozen=True)
class GainPoint:
    """One measurement of what a gain setting really is: the radio does `gain_db` + `error_db` when `gain_db` (the total it reports)
    is set, at `freq` (within `span` Hz) on `channel` and `port` (None: any)"""
    freq: float
    span: float
    gain: float
    error_db: float
    accuracy: Optional[float] = None
    channel: Optional[int] = None
    port: Optional[str] = None
    date: Optional[str] = None
    temperature: Optional[float] = None

    KEYS = ("freq", "span", "gain_db", "error_db", "accuracy", "channel", "port", "date", "temperature")

    @classmethod
    def make(cls, table) -> "GainPoint":
        """From a dict of `KEYS`; ValueError for what makes no sense"""
        if not isinstance(table, dict) or set(table) - set(cls.KEYS):
            raise ValueError(f"a gain point is a table of {', '.join(cls.KEYS)}, not {table!r}")
        missing = [k for k in ("freq", "span", "gain_db", "error_db") if k not in table]
        if missing:
            raise ValueError(f"a gain point needs {', '.join(missing)}")
        accuracy, channel = table.get("accuracy"), table.get("channel")
        if accuracy is not None and number("accuracy", accuracy) < 0:
            raise ValueError("accuracy is a standard error in dB (>= 0)")
        if channel is not None and (type(channel) is not int or channel < 0):
            raise ValueError(f"channel is a channel number (>= 0), not {channel!r}")
        date, temperature = table.get("date"), table.get("temperature")
        return cls(number("freq", table["freq"]), number("span", table["span"]), number("gain_db", table["gain_db"]),
                   number("error_db", table["error_db"]), accuracy, channel, table.get("port"),
                   None if date is None else when(date), None if temperature is None else number("temperature", temperature))

    def fits(self, channel, freq, port) -> bool:
        """Whether it holds for `channel` tuned to `freq` on `port`"""
        return (self.channel in (None, channel) and self.port in (None, port) and freq is not None
                and abs(freq - self.freq) <= self.span / 2)


def gain_error(points, channel, freq, port, gain):
    """What the radio does beyond `gain` [dB] (the total it reports) when it is set: the error of the points that hold, those
    nearest `freq` only, interpolated between the gains measured and the end ones beyond them. None: no point holds"""
    fits = [p for p in points if p.fits(channel, freq, port)]
    if not fits:
        return None
    near = min(abs(p.freq - freq) for p in fits)
    fits = sorted((p for p in fits if abs(p.freq - freq) == near), key=lambda p: p.gain)
    if gain <= fits[0].gain:
        return fits[0].error_db
    for a, b in zip(fits, fits[1:]):
        if gain <= b.gain:
            return a.error_db if b.gain == a.gain else a.error_db + (b.error_db - a.error_db) * (gain - a.gain) / (b.gain - a.gain)
    return fits[-1].error_db
