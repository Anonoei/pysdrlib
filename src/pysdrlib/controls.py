"""A radio's receive controls beyond tuning, as a list a program shows and sets: built from `Device.caps`, so no driver
is named here, and the same for a radio on a server (its caps are the hosted radio's)

    for c in controls.controls(sdr):              # what to show: Control(key, label, kind, value, ...)
        print(c.label, controls.show(c.value), c.unit)
    controls.apply(sdr, "gain", "auto")           # what a control does: the radio's answer back
    controls.apply(sdr, "bandwidth", "1.5M")
    controls.apply(sdr, "set:bias_t", "on")

| Key | What | Value |
| --- | --- | --- |
| `gain` | `set_rx_gain` | a fraction of the range, `30dB`, `auto`, `auto-clip`, or a mode kept: `agc`, `track`, `track-clip` (`units.parse_gain`) |
| `gain:<STAGE>` | `set_rx_gain_db(value, STAGE)` | dB |
| `gain_mode` | `set_rx_gain_mode` | one of `rx_gain_modes()` ("agc": the radio's own) |
| `headroom_db` | `set_rx_gain_headroom` | dB under the highest gain that doesn't clip the tracking modes stay; empty: the default |
| `bandwidth` | `set_rx_bandwidth` | Hz (`1.5M`); empty or `auto`: the radio's choice for the rate |
| `lo_offset` | `set_rx_lo_offset` | Hz (`1.5M`) the radio's LO is kept below the frequency, the software DDC bringing it back; 0 or `off`: on the centre (where there is a DDC: `set:ddc`) |
| `ppm` | `set_freq_correction` | the reference's error, ppm |
| `antenna` | `set_rx_antenna` | one of `rx_antennas()`, or `auto`: the port best at the frequency (the default) |
| `clock` | `set_clock_source` | one of `caps.clock_sources` |
| `set:<NAME>` | `set_setting(NAME)` | each of `caps.settings` (bias-T is `set:bias_t`, where the radio has one) |
| `spectrum_inversion` | `Device.spectrum_inversion` | on/off: conjugate a mirrored spectrum (only where `get_rx_inverted`) |
| `dc` | `Device.dc_correction` | on/off: remove the DC offset from what `read` returns |

Each control says where a program shows it: `group` (one of `GROUPS`), `advanced` (for the experienced: folded away) and
`when` (`(key, *values)`: it is used only while that control has one of them, as a manual gain is only with the "manual"
gain mode: a view greys it out otherwise). `apply_noted` is `apply` with what the radio did to the value, in words
("asked 1.5 MHz, got 1.75 MHz"). A radio's own settings (`caps.settings`) say theirs.

A value may be given as text, as a form or a command line has it ("on", "30dB", "1.5M"). `apply` calls the radio's
setter, so a radio on a server needs control (`claim()`) for all but `dc`. A program adds its own controls (which channel
is shown, say) beside these, and the values `dc` and `spectrum_inversion` set are this program's, not the radio's (a server's
radio isn't changed by them).
"""
import math
from dataclasses import asdict, dataclass
from typing import Optional

from . import logger, units
from ._compat import StrEnum

_log = logger.new("controls")

__all__ = ["Control", "Group", "GROUPS", "controls", "apply", "apply_noted", "label", "show", "parse_bool"]

_ACRONYMS = {"dc": "DC", "iq": "IQ", "rf": "RF", "if": "IF", "bb": "BB", "agc": "AGC", "lna": "LNA", "vga": "VGA", "pps": "PPS",
             "gpio": "GPIO", "adc": "ADC", "lo": "LO", "ddc": "DDC", "dac": "DAC", "fpga": "FPGA", "lvds": "LVDS", "snr": "SNR",
             "pll": "PLL", "tcxo": "TCXO", "ocxo": "OCXO"}
class Group(StrEnum):
    """Where a control is shown (`Control.group`), in the order a view lists them: a string like any, so `"Gain"` is `Group.GAIN`"""
    TUNING = "Tuning"
    GAIN = "Gain"
    CLOCK = "Clock"
    DDC = "DDC"
    CORRECTIONS = "Corrections"
    RADIO = "Radio"

GROUPS = tuple(Group)
_ON, _OFF = ("1", "on", "true", "yes"), ("0", "off", "false", "no")


@dataclass(frozen=True)
class Control:
    """One control. kind: "number" (min, max, step, unit), "bool", "choice" (choices) or "text". value: what it is now
    (None: not set, the radio decides). doc: what it does, for a tooltip. group, advanced, when: where it is shown (see above)"""
    key: str
    label: str
    kind: str
    value: object
    choices: Optional[tuple] = None
    min: Optional[float] = None
    max: Optional[float] = None
    step: Optional[float] = None
    unit: str = ""
    doc: str = ""
    group: str = Group.RADIO
    advanced: bool = False
    when: Optional[tuple] = None

    def json(self) -> dict:
        """The fields that say something (`key` and `value` always), for a view"""
        return {k: v for k, v in asdict(self).items() if k in ("key", "value") or v not in (None, "")}


def parse_bool(value) -> bool:
    """on/off, true/false, yes/no, 1/0 (or a bool) -> bool. ValueError for anything else"""
    if isinstance(value, str):
        low = value.strip().lower()
        if low not in _ON + _OFF:
            raise ValueError(f"expected on or off, not {value!r}")
        return low in _ON
    return bool(value)


def label(name: str) -> str:
    """A setting's name as a label: `dc_offset_auto` -> `DC offset auto`, `bias_t` -> `Bias-T`"""
    if name == "bias_t":
        return "Bias-T"
    words = " ".join(_ACRONYMS.get(w, w) for w in name.split("_"))
    return words[:1].upper() + words[1:]


def show(value) -> str:
    """A control's value as short text: on / off, a number without trailing digits, "" for not set"""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "on" if value else "off"
    return f"{value:g}" if isinstance(value, float) else str(value)


def _kind(setting) -> str:
    if setting.choices is not None:
        return "choice"
    return {bool: "bool", int: "number", float: "number"}.get(setting.kind, "text")


def _read(read, default=None):
    """`read()`: a value the radio can't read back is shown as not set"""
    return logger.attempt(_log, read, default, "reading a control")


def controls(dev, channel: int = 0) -> list:
    """The receive controls `dev` (opened) has, with their values now on `channel`"""
    caps, ch, found = dev.caps, channel, []
    add = lambda *a, **k: found.append(Control(*a, **k))
    modes = dev.rx_gain_modes(ch)
    manual = ("gain_mode", units.GainMode.MANUAL) if len(modes) > 1 else None   # (a gain is the one set only in manual)
    gain = _read(lambda: dev.get_rx_gain(channel=ch))
    add("gain", "Gain", "text", None if gain is None else f"{gain:.2f}",
        doc="auto (the least gain with about the best SNR), auto-clip (the highest gain that doesn't clip), a fraction "
            "of the range (0-1) or decibels (30dB)", group=Group.GAIN, when=manual)
    stages = dev.rx_gain_stages(ch)
    for name, stage in stages.items():
        if len(stages) > 1 or stage.max > stage.min:
            add(f"gain:{name}", f"{name} gain", "number", _read(lambda n=name: dev.get_rx_gain_db(n, channel=ch)),
                min=stage.min, max=stage.max, step=stage.step or None, unit="dB", group=Group.GAIN, advanced=True, when=manual)
    if len(modes) > 1:
        add("gain_mode", "Gain mode", "choice", _read(lambda: dev.get_rx_gain_mode(ch), modes[0]), choices=tuple(modes),
            doc="manual (the gain set), agc (the radio's own), track and track-clip (auto and auto-clip kept up to date as the "
                "signal changes)", group=Group.GAIN)
    ranges = caps.bandwidths["rx"]
    if ranges:
        add("bandwidth", "Filter", "number", _read(lambda: dev.get_rx_bandwidth(ch)), min=min(r.lo for r in ranges),
            max=max(r.hi for r in ranges), unit="Hz",
            doc="the analog filter: the narrowest that is at least this wide (empty: the radio's choice for the rate)",
            group=Group.TUNING, advanced=True)
    if any(m in units.GainMode.TRACKING for m in modes):
        add("headroom_db", "Tracking headroom", "number", _read(lambda: dev.get_rx_gain_headroom(ch)), unit="dB", min=0.0,
            doc="how far under the highest gain that doesn't clip the tracking gain modes stay (empty: 6 dB where the signal "
                "comes and goes; 0 is the highest)", group=Group.GAIN, advanced=True, when=("gain_mode", *units.GainMode.TRACKING))
    ports = dev.rx_antennas(ch)
    if len(ports) > 1:
        auto = _read(lambda: dev.is_rx_antenna_auto(ch), False)
        add("antenna", "Antenna", "choice", "auto" if auto else _read(lambda: dev.get_rx_antenna(ch)), choices=("auto", *ports),
            doc="the antenna port: auto picks, at each frequency, the port whose antenna is best there (as the radio's "
                "chains say); a port named stays selected", group=Group.TUNING)
    if "ddc" in caps.settings:   # (a software DDC is what keeps the LO off the centre)
        add("lo_offset", "LO offset", "number", _read(lambda: dev.get_rx_lo_offset(ch), 0.0), unit="Hz",
            doc="keep the radio's LO this far below the frequency, and bring the stream back with the DDC: what leaks from the "
                "LO and the converter's DC offset land off the centre (0: the LO on the centre)", group=Group.TUNING,
            advanced=True, when=("set:ddc", True))
    add("ppm", "Reference error", "number", _read(lambda: dev.get_freq_correction(ch), 0.0), unit="ppm",
        doc="the error of the radio's reference clock: frequencies and rates are corrected by it",
        group=Group.CLOCK, advanced=True)
    if caps.clock_sources:
        add("clock", "Clock", "choice", _read(dev.get_clock_source), choices=tuple(caps.clock_sources),
            doc="the reference clock source", group=Group.CLOCK, advanced=True)
    for name, setting in caps.settings.items():
        add(f"set:{name}", label(name), _kind(setting), _read(lambda n=name: dev.get_setting(n, channel=ch), setting.default),
            choices=tuple(setting.choices) if setting.choices is not None else None, doc=setting.doc,
            group=setting.group, advanced=setting.advanced, when=setting.when)
    if _read(lambda: dev.get_rx_inverted(ch), False):
        add("spectrum_inversion", "Spectrum inversion", "bool", bool(dev.spectrum_inversion),
            doc="the spectrum arrives mirrored (a converter's LO above the signal): conjugate the samples read() returns, "
                "so it reads the right way round (recordings say they were put right)", group=Group.TUNING, advanced=True)
    add("dc", "DC correction", "bool", bool(dev.dc_correction),
        doc="remove the receiver's DC offset (the spike at the centre: a slow running mean) from what read() returns, on "
            "this machine. A radio that corrects it in its hardware has its own setting for that",
        group=Group.CORRECTIONS, advanced=True)
    return found


_UNITS = {"bandwidth": "Hz", "ppm": "ppm", "lo_offset": "Hz"}   # what a numeric control's text is in (`gain:` is dB)

def _number(value, key):
    """A control's value, asked or given, as a number [its unit]; None: not one"""
    if isinstance(value, units.dB):
        return float(value.value)
    if isinstance(value, bool) or value is None:
        return None
    try:
        if isinstance(value, str):
            text = value.strip()
            return float(units.parse_hz(text) if key in ("bandwidth", "lo_offset") else units.parse_db(text) if key.startswith("gain:") else text)
        return float(value)
    except (ValueError, units.UnitError):
        return None

def apply_noted(dev, key: str, value, channel: int = 0, tol: float = 0.02):
    """`apply`, and what the radio made of the value: -> (what it set, a note or None). The note, `asked 1.5 MHz, got 1.75 MHz`,
    says so where a number was rounded to what the radio can do by more than `tol` of it (a gain as a fraction, or "auto":
    none)"""
    got = apply(dev, key, value, channel)
    unit = "dB" if key.startswith("gain:") or isinstance(value, units.dB) else _UNITS.get(key)
    asked, now = _number(value, key), _number(got, key)
    if unit is None or asked is None or now is None or asked == 0 or abs(now - asked) <= tol * abs(asked) \
            or not (math.isfinite(asked) and math.isfinite(now)):
        return got, None
    return got, f"asked {units.format(asked, unit)}, got {units.format(now, unit)}"

def _is_empty(text, *words) -> bool:
    """A value that says "none": not given, or one of `words` ("" always)"""
    return text is None or (isinstance(text, str) and text.lower() in ("", *words))

def _set_dc(dev, value, text, ch):
    dev.dc_correction = parse_bool(value)
    return dev.dc_correction

def _set_inversion(dev, value, text, ch):
    dev.spectrum_inversion = parse_bool(value)
    return dev.spectrum_inversion

def _set_gain(dev, value, text, ch):
    parsed = units.parse_gain(text) if isinstance(text, str) else text
    if parsed in tuple(units.GainMode):   # (a mode, with the headroom it keeps)
        return _set_gain_mode(dev, value, parsed, ch)
    return dev.set_rx_gain(parsed, channel=ch, flush=True)

def _set_gain_mode(dev, value, text, ch):
    mode = str(text)
    if mode in units.GainMode.TRACKING:   # (a tracking mode keeps the headroom it had)
        return dev.set_rx_gain_mode(mode, channel=ch, headroom_db=dev.get_rx_gain_headroom(ch))
    return dev.set_rx_gain_mode(mode, channel=ch)

def _set_headroom(dev, value, text, ch):
    none = _is_empty(text, "default", "auto")
    return dev.set_rx_gain_headroom(None if none else float(units.parse_db(text) if isinstance(text, str) else text), channel=ch)

def _set_bandwidth(dev, value, text, ch):
    none = _is_empty(text, "auto")
    return dev.set_rx_bandwidth(None if none else units.parse_hz(text) if isinstance(text, str) else float(text), channel=ch)

def _set_antenna(dev, value, text, ch):
    return dev.set_rx_antenna(str(text), channel=ch)

def _set_ppm(dev, value, text, ch):
    return dev.set_freq_correction(float(text), channel=ch)

def _set_lo_offset(dev, value, text, ch):
    off = _is_empty(text, "off", "none")
    return dev.set_rx_lo_offset(0.0 if off else units.parse_hz(text) if isinstance(text, str) else float(text), channel=ch, flush=True)

def _set_clock(dev, value, text, ch):
    return dev.set_clock_source(str(text))

def _set_stage(dev, value, text, ch, stage):
    return dev.set_rx_gain_db(float(units.parse_db(text) if isinstance(text, str) else text), stage=stage, channel=ch, flush=True)

def _set_setting(dev, value, text, ch, name):
    if name not in dev.caps.settings:
        raise ValueError(f"{dev.NAME} has no setting {name!r} (it has {', '.join(dev.caps.settings) or 'none'})")
    return dev.set_setting(name, text, channel=ch)

_SETTERS = {"dc": _set_dc, "spectrum_inversion": _set_inversion, "gain": _set_gain, "gain_mode": _set_gain_mode,
            "headroom_db": _set_headroom, "bandwidth": _set_bandwidth, "antenna": _set_antenna, "ppm": _set_ppm,
            "lo_offset": _set_lo_offset, "clock": _set_clock}   # key -> what sets it: (dev, value as given, value as text, channel)
_PREFIXED = {"gain:": _set_stage, "set:": _set_setting}   # key prefix -> the same, given what follows the prefix

def apply(dev, key: str, value, channel: int = 0):
    """Set one control of `controls` on `channel`: -> what the radio set (its choice, where it rounds or picks).
    ValueError for a key or value it doesn't take; what the radio raises for one it refuses"""
    text = value.strip() if isinstance(value, str) else value
    setter = _SETTERS.get(key)
    if setter is not None:
        return setter(dev, value, text, channel)
    for prefix, setter in _PREFIXED.items():
        if key.startswith(prefix):
            return setter(dev, value, text, channel, key[len(prefix):])
    raise ValueError(f"no control {key!r}: one of {', '.join(_SETTERS)}, gain:STAGE, set:NAME")
