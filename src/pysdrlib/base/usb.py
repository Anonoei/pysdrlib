"""Which USB link a radio is on, and how many samples a second it carries: `Device.caps.info["usb_speed"]` and
`["usb_max_rate"]`, and the warning `set_rx_sample_rate` gives past it.

The speed is the one the port and the radio agreed on (a USB 3 radio in a USB 2 port, or behind a USB 2 hub, runs
at USB 2's), read on Linux from `/sys/bus/usb/devices` by the driver's USB IDs (the ones `pysdrlib udev` writes rules
for) and the unit's serial number. Elsewhere, or where it can't tell which unit is the one open, it is not known and
nothing is said. What a link carries is what bulk transfers carry in practice (`settings.usb.CARRIES`), not its
signalling rate: USB 2.0 high speed (480 Mbit/s) about 40 MB/s, so 20 MS/s of 8-bit I/Q or 10 MS/s of 16-bit."""
import importlib
import re
from pathlib import Path

from . import settings

ROOT = Path("/sys/bus/usb/devices")
NAMES = {1.5: "low", 12: "full", 480: "high", 5000: "super", 10000: "super+", 20000: "super+"}

def ids_of(cls):
    """The USB IDs of a driver class (`USB_IDS`, or its package's `_ext` module's `UDEV`): ((what, vendor, product
    pattern or None), ...); () for a driver that has none"""
    if cls.USB_IDS is not None:
        return tuple(cls.USB_IDS)
    parts = cls.__module__.split(".")
    if len(parts) < 2 or parts[0] != "pysdrlib":
        return ()
    return package_ids(parts[1])

def package_ids(package: str):
    """The USB IDs pysdrlib's driver package `package` declares in its `_ext` module (`UDEV`), read without loading the
    driver (whose library may not be built): ((what, vendor, product pattern or None), ...); () for none"""
    try:
        ext = importlib.import_module(f"pysdrlib._ext.{package}")
    except ImportError:
        return ()
    return tuple(getattr(ext, "UDEV", ()))

def _read(path):
    try:
        return path.read_text().strip()
    except OSError:
        return None

def units(ids, root=None) -> list:
    """The units on the USB bus with these IDs (see `ids_of`): dicts with `path` (as "4-1"), `serial` (or None),
    `speed` (Mbit/s, or None), `node` (its /dev/bus/usb file) and `what` (the ID's name). [] where not Linux"""
    root = ROOT if root is None else Path(root)
    if not ids or not root.is_dir():
        return []
    found = []
    for dev in sorted(root.iterdir()):
        vendor, product = _read(dev / "idVendor"), _read(dev / "idProduct")
        if vendor is None or product is None:
            continue
        for what, v, p in ids:
            if vendor.lower() == v.lower() and (p is None or re.fullmatch(p, product, re.I)):
                speed, bus, num = _read(dev / "speed"), _read(dev / "busnum"), _read(dev / "devnum")
                found.append({"path": dev.name, "serial": _read(dev / "serial"), "speed": float(speed) if speed else None,
                              "node": f"/dev/bus/usb/{int(bus):03d}/{int(num):03d}" if bus and num else None, "what": what})
                break
    return found

def link_speed(ids, serial=None, root=None):
    """The speed (Mbit/s) of the USB link of the unit with these IDs (and `serial`, where several are attached), or
    None: not Linux, none attached, or several and no serial to tell them apart"""
    found = [(u["serial"], u["speed"]) for u in units(ids, root) if u["speed"]]
    if serial:
        mine = [s for sn, s in found if sn and sn.lower() == str(serial).lower()]
        if mine:
            return mine[0]
    return found[0][1] if len(found) == 1 else None

def name(speed):
    """"high" for 480 Mbit/s... (`caps.info["usb_speed"]`, as bladeRF's library names them)"""
    return NAMES.get(speed, f"{speed:g} Mbit/s")

def carries(speed):
    """Bytes a second the link carries in practice (`settings.usb.CARRIES`, at the fastest speed not over it)"""
    known = [s for s in settings.usb.CARRIES if s <= speed]
    return settings.usb.CARRIES[max(known)] if known else 0.0

def holders(node) -> list:
    """The process ids with `node` (a /dev/bus/usb file) open, of those this user may look into (/proc/PID/fd): a
    program of another user holding it isn't seen"""
    found = []
    try:
        target = Path(node).resolve()
    except OSError:
        return found
    for proc in Path("/proc").iterdir() if Path("/proc").is_dir() else ():
        if not proc.name.isdigit():
            continue
        try:
            if any(Path(fd).resolve() == target for fd in (proc / "fd").iterdir()):
                found.append(int(proc.name))
        except OSError:
            continue
    return found

def program(pid) -> str:
    """What process `pid` runs, for a message: "pyspecan (pid 902009)" (its `-m` module or script name), or "pid N"."""
    try:
        args = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    except OSError:
        return f"pid {pid}"
    args = [a.decode(errors="replace") for a in args if a]
    name = next((args[i + 1] for i, a in enumerate(args[:-1]) if a == "-m"), None)
    if name is None and "-c" in args:
        name = Path(args[0]).name
    if name is None:
        scripts = [a for a in args[1:] if not a.startswith("-")]
        name = Path(scripts[0] if scripts and Path(args[0]).name.startswith("python") else args[0]).name if args else None
    return f"{name} (pid {pid})" if name else f"pid {pid}"

def reset(node):
    """A USB port reset of the unit at `node` (USBDEVFS_RESET): it re-enumerates as if plugged in again, which brings
    back one stuck (a B210 after a program streaming from it died). Whatever has it open loses it. Linux only"""
    import fcntl
    import os
    fd = os.open(node, os.O_WRONLY)
    try:
        fcntl.ioctl(fd, ord("U") << 8 | 20, 0)
    finally:
        os.close(fd)
