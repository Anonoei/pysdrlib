"""Writing what was measured of a radio into its entry of a frontends JSON file (`pysdrlib.remote.frontends` reads it)"""
import json
from pathlib import Path

from . import devices
from .base import station as _station

# What an entry holds besides what `save` takes by name: measured or noted figures
FIGURES = {"rx_start_latency", "tx_start_latency", "calibrated", "notes", "location", "max_input_dbm", "description", "clock_source"}


def _driver_of(dev):
    """The name a file entry matches `dev` by: a client says what it asked the server for, a radio here its package"""
    driver = getattr(dev, "type", None) if type(dev).__module__.startswith("pysdrlib.remote") else None
    return driver or type(dev).__module__.split(".")[1]

def _radio_entry(data, dev):
    """The radio entry of a file's `data` that matches the device (made, by serial, when there is none)"""
    serial = dev.caps.info.get("serial")
    serial = str(serial) if serial else None
    driver = _driver_of(dev)
    for radio in data.setdefault("radio", []):
        if devices.is_a(driver, str(radio.get("driver"))) and str(radio.get("serial", "")).lower() == (serial or "").lower():
            return radio
    radio = {"driver": driver}
    if serial:
        radio["serial"] = serial
    data["radio"].append(radio)
    return radio

def save(path, dev, *, ppm=None, ppm_accuracy=None, level=None, gain_table=None, lo=None, lo_accuracy=None, chain=0, **figures):
    """Put what was measured of a radio in its entry of the JSON frontends file `path` (made, with the entry, when there is none;
    the file's other entries and keys stay, its comments do not: a file with comments is TOML or is written by hand).
    ppm, ppm_accuracy: the reference's error (applied when the radio opens). level: points (dicts, as `"level"` takes) that
    replace the entry's for the same `freq`, `gain_db`, `channel` and `port`, and are added otherwise. gain_table: points (`"gain_table"`'s) kept the same way. lo, lo_accuracy: the
    external LO [Hz] of the entry's chain number `chain`. figures: other keys of an entry (`rx_start_latency`...), each one of `FIGURES`. The radio takes them at its next open (a server: restart). Returns the entry. `ValueError` for a file that isn't
    JSON, a key an entry does not have, or an `lo` where the entry has no such chain"""
    if set(figures) - FIGURES:
        raise ValueError(f"save takes {', '.join(sorted(FIGURES))}, not {', '.join(sorted(set(figures) - FIGURES))}")
    path = Path(path)
    if path.suffix.lower() == ".toml":
        raise ValueError(f"{path}: TOML is read, not written: add the figures to it by hand")
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        data = {}
    except ValueError:
        raise ValueError(f"{path} isn't JSON: add the figures to it by hand") from None
    for key, value in (("ppm", ppm), ("ppm_accuracy", ppm_accuracy)):
        if value is not None:
            figures[key] = float(value)
    entry = _radio_entry(data, dev)
    entry.update(figures)
    if level is not None:
        points = [dict(p) for p in level]
        for p in points:
            _station.LevelPoint.make(p)   # (ValueError for what makes no sense)
        same = lambda a, b: all(a.get(k) == b.get(k) for k in ("freq", "gain_db", "channel", "port"))
        entry["level"] = [old for old in entry.get("level", []) if not any(same(old, new) for new in points)] + points
    if gain_table is not None:
        points = [dict(p) for p in gain_table]
        for p in points:
            _station.GainPoint.make(p)
        same = lambda a, b: all(a.get(k) == b.get(k) for k in ("freq", "gain_db", "channel", "port"))
        entry["gain_table"] = [old for old in entry.get("gain_table", []) if not any(same(old, new) for new in points)] + points
    if lo is not None or lo_accuracy is not None:
        chains = entry.get("chain") or []
        if not 0 <= chain < len(chains):
            raise ValueError(f"{path}: the entry has {len(chains)} chains, none numbered {chain}: add the LO by hand")
        for key, value in (("lo", lo), ("lo_accuracy", lo_accuracy)):
            if value is not None:
                chains[chain][key] = float(value)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n")
    return entry
