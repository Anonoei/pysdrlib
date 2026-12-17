"""pysdrlib: Python wrappers for hardware SDRs. Every radio has the same API, and samples are always `complex64`.

`import pysdrlib` is quick: each name and submodule is imported when first used.

Guides (installing, receiving, controls, files, remote radios, drivers of your own): https://anonoei.github.io/pysdrlib/

Start here: `pysdrlib.open` (a radio, opened; use it in a `with` and it is closed for you) and `pysdrlib.find` (what is
attached), then the `pysdrlib.Device` it returns (`initialize`, `start_rx`, `read`, `stream`, `sweep`, `find_gain`) and
`sdr.caps` (what that radio can do). `pysdrlib.Radio` and `pysdrlib.discover` find radios on servers. The rest is for
particular jobs: files and recordings (`File`, `FileSink`, `PreRoll`, `record`, `Recording`), several radios at once
(`RxGroup`, `TxGroup`), what a block says about itself (`RxMeta`, `Event`, `RxContext`), sample formats (`Formats`,
`SampleFormat`), writing a driver (`register`, `Capabilities`, `Range`, `Setting`, `Chain`), and building against
pysdrlib (`get_include`, `require`).

`strict`: a value out of range is clamped with a warning, unless the radio is opened with `open(..., strict=True)` (or
`PYSDRLIB_STRICT=1` is set), which raises `err.InvalidValue` instead.

| Module | What it is |
| --- | --- |
| `pysdrlib.devices` | Finding and opening devices: `pysdrlib.find`, `pysdrlib.open`, `pysdrlib.device`, `pysdrlib.register` (a driver from outside pysdrlib) |
| `pysdrlib.targets` | `pysdrlib.discover`: radios here and on servers (`PYSDRLIB_SERVERS`), each with the target string `pysdrlib.open` takes |
| `pysdrlib.base.device` | `pysdrlib.Device`, the API every driver implements (start here for method docs) |
| `pysdrlib.base.caps` | `pysdrlib.Capabilities`, `pysdrlib.Range` and `pysdrlib.Setting`: what a radio can do |
| `pysdrlib.base.stream` | `pysdrlib.RxMeta` and `pysdrlib.Event`: what `read(..., meta=True)` says about a block; `pysdrlib.RxContext`: how a channel receives (`Device.get_rx_context`) |
| `pysdrlib.base.formats` | `pysdrlib.Formats`: sample formats on disk and on the wire |
| `pysdrlib.<driver>`, one subpackage per supported radio | The hardware drivers (`pysdrlib.devices.ls()` lists them) |
| `pysdrlib.sim` | A simulated radio that needs no hardware |
| `pysdrlib.file` | `pysdrlib.File`, `pysdrlib.FileSink` and `pysdrlib.PreRoll`: read and write sample files, hold the last seconds of a stream; a recording played back as a radio |
| `pysdrlib.remote` | Use a radio on another machine over ZeroMQ (`pip install pysdrlib[remote]`) |
| `pysdrlib.recording` | `pysdrlib.record`: a radio to a file |
| `pysdrlib.units`, `pysdrlib.status` | Quantities as people write them; a progress line |
| `pysdrlib.options` | The command line options that name a radio, for commands of your own |
| `pysdrlib.err`, `pysdrlib.warn` | Exceptions and warnings |
| `pysdrlib.testing`, `pysdrlib.contributing`, `pysdrlib.scaffold` | Adding a driver for a new radio: the checks, the guide, the skeleton |
"""

__version__ = "0.11.1"
# What the library's calls are, as one number a program can ask (`has`, `require_api`) in place of a version: raised by one
# whenever `Device`'s public calls change (a call or a keyword added; one removed is a breaking change: see the changelog's
# Upgrading). A policy test fails until it is, and `python tools/api_level.py` records the new shape
API_LEVEL = 2   # 1: 0.10.0; 2: gain modes everywhere, tune_rx, set_rx_channels, stimulate, read(at_gain=), sweep(like=)...
__author__ = "Anonoei <to+dev@an0.us>"

import importlib  # noqa: E402
import re  # noqa: E402
from typing import TYPE_CHECKING  # noqa: E402

# Imported when first used, so `from pysdrlib import units` (say) doesn't wait for numpy and the rest
_EXPORTS = {name: module for module, names in (
    (".base.formats", ("Formats",)),
    (".base.device", ("Device",)),
    (".file", ("File", "FileSink", "PreRoll")),
    (".devices", ("device", "find", "open", "capabilities", "register", "DeviceInfo")),
    (".targets", ("discover", "Radio")),
    (".radios", ("RadioBrowser",)),
    (".base.caps", ("Capabilities", "Range", "Setting", "Chain")),
    (".base.convert", ("SampleFormat", "sample_format")),
    (".base.stream", ("RxMeta", "RxContext", "Event", "RxEvent")),
    (".recording", ("record", "Recording")),
    (".group", ("RxGroup", "TxGroup")),
    (".base.gain", ("clip_fraction", "CLIP_LEVEL")),
    (".base.antennas", ("format_antenna",)),
    ("._include", ("get_include",)),
) for name in names}

if TYPE_CHECKING:
    from . import devices, err, images, options, status, units, warn
    from ._include import get_include
    from .base.antennas import format_antenna
    from .base.caps import Capabilities, Chain, Range, Setting
    from .base.convert import SampleFormat, sample_format
    from .base.device import Device
    from .base.formats import Formats
    from .base.gain import CLIP_LEVEL, clip_fraction
    from .base.stream import Event, RxContext, RxEvent, RxMeta
    from .devices import DeviceInfo, capabilities, device, find, open, register
    from .file import File, FileSink, PreRoll
    from .group import RxGroup, TxGroup
    from .radios import RadioBrowser
    from .recording import Recording, record
    from .targets import Radio, discover

def __getattr__(name):
    if name in _EXPORTS:
        value = getattr(importlib.import_module(_EXPORTS[name], __name__), name)
    elif not name.startswith("__"):   # a submodule: `pysdrlib.err`, `pysdrlib.units`, `pysdrlib.sim`
        try:
            value = importlib.import_module(f".{name}", __name__)
        except ModuleNotFoundError as e:
            if e.name != f"{__name__}.{name}":
                raise
            raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from None
    else:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    globals()[name] = value
    return value

def require(version: str):
    """Raise ImportError unless this pysdrlib is `version` or newer: `pysdrlib.require("0.8")`, for a program that needs
    what that release added"""
    def numbers(text):
        parts = [int(n) for n in re.match(r"\s*(\d+(?:\.\d+)*)", text)[1].split(".")]
        return parts + [0] * (3 - len(parts))
    if not re.match(r"\s*\d+(\.\d+)*(\.?(a|b|rc|dev|post)\d*)?\s*$", str(version)):   # (a pre-release counts as its release)
        raise ValueError(f"require() takes a version such as '0.8' or '0.8.1', not {version!r}")
    if numbers(__version__) < numbers(version):
        raise ImportError(f"pysdrlib {version} or newer is needed, and this is {__version__}: pip install -U pysdrlib")

def _surface() -> dict:
    """What `has` can name besides `Device`'s calls: the data classes a program reads (their fields) and the modules it imports"""
    from . import controls, fft, targets, units
    from .base.caps import Capabilities, Chain, Setting
    from .base.stream import Event, RxContext, RxEvent, RxMeta
    from .radios import RadioBrowser
    return {"RadioBrowser": RadioBrowser, "RxMeta": RxMeta, "RxEvent": RxEvent, "Event": Event, "RxContext": RxContext, "Capabilities": Capabilities,
            "Setting": Setting, "Chain": Chain, "Control": controls.Control, "fft": fft, "controls": controls,
            "targets": targets, "units": units}

def has(feature: str) -> bool:
    """Whether this pysdrlib has a call, or a keyword of one, by name, for a program that runs on more than one release and keeps
    its workaround for an older one in place of a version it would have to pin:

        pysdrlib.has("tune_rx")               # a call of `Device` (also "Device.tune_rx")
        pysdrlib.has("read.at_gain")          # a keyword of one
        pysdrlib.has("RxMeta.clip")           # a field of a data class (RxMeta, Event, RxContext, Setting, Capabilities, Control...)
        pysdrlib.has("fft.rfft.simd")         # a keyword of a call of a module (fft, controls, targets, units)

    The answer is read from the code itself, so it never needs updating. It says the library has it, not that this radio can
    (`Capabilities` says that)"""
    import dataclasses
    import inspect

    from .base.device import Device
    parts = str(feature).split(".")
    if not all(parts) or any(p.startswith("_") for p in parts):
        return False
    if parts[0] == "Device" and len(parts) > 1:   # (`Device.tune_rx` is `tune_rx`)
        parts = parts[1:]
    target = _surface().get(parts[0])
    if target is not None:
        rest = parts[1:]
        if dataclasses.is_dataclass(target):
            return len(rest) == 1 and rest[0] in {f.name for f in dataclasses.fields(target)}
        if not rest:
            return True
        target, rest = getattr(target, rest[0], None), rest[1:]
        if target is None:
            return False
        parts = [None] + rest
    else:
        target = inspect.getattr_static(Device, parts[0], None)
        if target is None:
            return False
        if isinstance(target, (staticmethod, classmethod)):
            target = target.__func__
        if isinstance(target, property):
            return len(parts) == 1
    if len(parts) == 1:
        return True
    try:
        return len(parts) == 2 and parts[1] in inspect.signature(target).parameters
    except (TypeError, ValueError):
        return False

def require_api(level: int):
    """Raise ImportError unless this pysdrlib's `API_LEVEL` is `level` or more (`require` for a release number)"""
    if API_LEVEL < int(level):
        raise ImportError(f"pysdrlib API level {int(level)} or newer is needed, and this is {API_LEVEL}: pip install -U pysdrlib")

def __dir__():
    return sorted(set(globals()) | set(__all__))

__all__ = [
    "err", "warn", "devices", "options",
    "Device", "Formats", "File", "FileSink", "PreRoll", "units", "status", "images", "record", "Recording", "RxGroup", "TxGroup", "RxEvent", "clip_fraction", "CLIP_LEVEL", "format_antenna",
    "device", "find", "open", "capabilities", "register", "DeviceInfo", "discover", "Radio", "RadioBrowser",
    "Capabilities", "Range", "Setting", "Chain", "SampleFormat", "sample_format", "require", "require_api", "has", "API_LEVEL", "RxMeta", "RxContext", "Event",
    "get_include",
]
