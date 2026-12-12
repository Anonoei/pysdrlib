"""A radio's receive controls beyond tuning, as a list a program shows and sets: built from `Device.caps`, so no driver
is named here, and the same for a radio on a server (its caps are the hosted radio's)

    for c in controls.controls(sdr):              # what to show: Control(key, label, kind, value, ...)
        print(c.label, controls.show(c.value), c.unit)
    controls.apply(sdr, "gain", "auto")           # what a control does: the radio's answer back
    controls.apply(sdr, "bandwidth", "1.5M")
    controls.apply(sdr, "set:bias_t", "on")

| Key | What | Value |
| --- | --- | --- |
| `gain` | `set_rx_gain` | a fraction of the range, `30dB`, `auto` or `auto-clip` (`units.parse_gain`) |
| `gain:<STAGE>` | `set_rx_gain_db(value, STAGE)` | dB |
| `gain_mode` | `set_rx_gain_mode` | one of `rx_gain_modes()` ("agc": the radio's own) |
| `bandwidth` | `set_rx_bandwidth` | Hz (`1.5M`); empty or `auto`: the radio's choice for the rate |
| `ppm` | `set_freq_correction` | the reference's error, ppm |
| `antenna` | `set_rx_antenna` | one of `rx_antennas()`, or `auto`: the port best at the frequency (the default) |
| `clock` | `set_clock_source` | one of `caps.clock_sources` |
| `set:<NAME>` | `set_setting(NAME)` | each of `caps.settings` (bias-T is `set:bias_t`, where the radio has one) |
| `spectrum_inversion` | `Device.spectrum_inversion` | on/off: conjugate a mirrored spectrum (only where `get_rx_inverted`) |
| `dc` | `Device.dc_correction` | on/off: remove the DC offset from what `read` returns |

A value may be given as text, as a form or a command line has it ("on", "30dB", "1.5M"). `apply` calls the radio's
setter, so a radio on a server needs control (`claim()`) for all but `dc`. A program adds its own controls (which channel
is shown, say) beside these, and the values `dc` and `spectrum_inversion` set are this program's, not the radio's (a server's
radio isn't changed by them).
"""
from dataclasses import asdict, dataclass
from typing import Optional

from . import logger, units

_log = logger.new("controls")

__all__ = ["Control", "controls", "apply", "label", "show", "parse_bool"]

_ACRONYMS = {"dc": "DC", "iq": "IQ", "rf": "RF", "if": "IF", "bb": "BB", "agc": "AGC", "lna": "LNA", "vga": "VGA", "pps": "PPS",
             "gpio": "GPIO", "adc": "ADC", "lo": "LO"}
_ON, _OFF = ("1", "on", "true", "yes"), ("0", "off", "false", "no")


@dataclass(frozen=True)
class Control:
    """One control. kind: "number" (min, max, step, unit), "bool", "choice" (choices) or "text". value: what it is now
    (None: not set, the radio decides). doc: what it does, for a tooltip"""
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
    gain = _read(lambda: dev.get_rx_gain(channel=ch))
    add("gain", "Gain", "text", None if gain is None else f"{gain:.2f}",
        doc="auto (the least gain with about the best SNR), auto-clip (the highest gain that doesn't clip), a fraction "
            "of the range (0-1) or decibels (30dB)")
    stages = dev.rx_gain_stages(ch)
    for name, stage in stages.items():
        if len(stages) > 1 or stage.max > stage.min:
            add(f"gain:{name}", f"{name} gain", "number", _read(lambda n=name: dev.get_rx_gain_db(n, channel=ch)),
                min=stage.min, max=stage.max, step=stage.step or None, unit="dB")
    modes = dev.rx_gain_modes(ch)
    if len(modes) > 1:
        add("gain_mode", "Gain mode", "choice", _read(lambda: dev.get_rx_gain_mode(ch), modes[0]), choices=tuple(modes),
            doc="manual (the gain set), agc (the radio's own), track and track-clip (auto and auto-clip kept up to date as the "
                "signal changes)")
    ranges = caps.bandwidths["rx"]
    if ranges:
        add("bandwidth", "Filter", "number", _read(lambda: dev.get_rx_bandwidth(ch)), min=min(r.lo for r in ranges),
            max=max(r.hi for r in ranges), unit="Hz",
            doc="the analog filter: the narrowest that is at least this wide (empty: the radio's choice for the rate)")
    ports = dev.rx_antennas(ch)
    if len(ports) > 1:
        add("antenna", "Antenna", "choice", _read(lambda: dev.get_rx_antenna(ch)), choices=("auto", *ports),
            doc="the antenna port: auto picks, at each frequency, the port whose antenna is best there (as the radio's "
                "chains say); a port named stays selected")
    add("ppm", "Reference error", "number", _read(lambda: dev.get_freq_correction(ch), 0.0), unit="ppm",
        doc="the error of the radio's reference clock: frequencies and rates are corrected by it")
    if caps.clock_sources:
        add("clock", "Clock", "choice", _read(dev.get_clock_source), choices=tuple(caps.clock_sources),
            doc="the reference clock source")
    for name, setting in caps.settings.items():
        add(f"set:{name}", label(name), _kind(setting), _read(lambda n=name: dev.get_setting(n, channel=ch), setting.default),
            choices=tuple(setting.choices) if setting.choices is not None else None, doc=setting.doc)
    if _read(lambda: dev.get_rx_inverted(ch), False):
        add("spectrum_inversion", "Spectrum inversion", "bool", bool(dev.spectrum_inversion),
            doc="the spectrum arrives mirrored (a converter's LO above the signal): conjugate the samples read() returns, "
                "so it reads the right way round (recordings say they were put right)")
    add("dc", "DC correction", "bool", bool(dev.dc_correction),
        doc="remove the receiver's DC offset (the spike at the centre: a slow running mean) from what read() returns, on "
            "this machine. A radio that corrects it in its hardware has its own setting for that")
    return found


def apply(dev, key: str, value, channel: int = 0):
    """Set one control of `controls` on `channel`: -> what the radio set (its choice, where it rounds or picks).
    ValueError for a key or value it doesn't take; what the radio raises for one it refuses"""
    text = value.strip() if isinstance(value, str) else value
    ch = channel
    if key == "dc":
        dev.dc_correction = parse_bool(value)
        return dev.dc_correction
    if key == "spectrum_inversion":
        dev.spectrum_inversion = parse_bool(value)
        return dev.spectrum_inversion
    if key == "gain":
        return dev.set_rx_gain(units.parse_gain(text) if isinstance(text, str) else text, channel=ch, flush=True)
    if key.startswith("gain:"):
        return dev.set_rx_gain_db(float(units.parse_db(text) if isinstance(text, str) else text), stage=key[5:],
                                  channel=ch, flush=True)
    if key == "gain_mode":
        return dev.set_rx_gain_mode(str(text), channel=ch)
    if key == "bandwidth":
        empty = text is None or (isinstance(text, str) and text.lower() in ("", "auto"))
        return dev.set_rx_bandwidth(None if empty else units.parse_hz(text) if isinstance(text, str) else float(text),
                                    channel=ch)
    if key == "antenna":
        return dev.set_rx_antenna(str(text), channel=ch)
    if key == "ppm":
        return dev.set_freq_correction(float(text), channel=ch)
    if key == "clock":
        return dev.set_clock_source(str(text))
    if key.startswith("set:"):
        name = key[4:]
        if name not in dev.caps.settings:
            raise ValueError(f"{dev.NAME} has no setting {name!r} (it has {', '.join(dev.caps.settings) or 'none'})")
        return dev.set_setting(name, text, channel=ch)
    raise ValueError(f"no control {key!r}: one of gain, gain:STAGE, gain_mode, bandwidth, antenna, ppm, clock, set:NAME, spectrum_inversion, dc")
