"""Drivers, and the devices attached to this machine

    pysdrlib.devices.ls()            # driver names
    pysdrlib.find()                  # [DeviceInfo]: the radios plugged in, for every driver whose library is there
    pysdrlib.find(addresses=["192.168.10.2"])   # ... and ones on the network, for drivers that can reach those
    sdr = pysdrlib.open("radiohost/<driver>")                      # a radio on a `pysdrlib server`
    sdr = pysdrlib.open(pysdrlib.find()[0])          # or pysdrlib.open("<driver>", serial="...")

## Families

Some drivers share a vendor library and a package, and the package's name is a *family* name for them (`families()`; a
listing shows it as "family (driver, driver)"). Each member is a driver like any other, and what `find` lists and a server
hosts says which (`<driver>`, `<driver>-0`). The family name is taken wherever a driver is asked for, and stands for the
member of the unit found: `open("<family>")`, `open("<family>", addr=...)` (the radio at that address),
`find("<family>")` (every member's units), `"<family>@<serial>"`, `"radiohost/<family>"`. Nothing is probed over a network
without an address. `device` and `capabilities` of a family name need a unit to say which model, and raise
`err.NoDevice` with none.

A family package declares `DRIVERS = {"member": "ClassName"}` (a literal, read without importing) instead of `Device`,
with `find(addresses=None)` and `find_for(open_args)`: the `DeviceInfo`s those `open` arguments could open.

## Drivers from outside pysdrlib

A driver needs no change to this package. Register a `Device` subclass in a script,

    @pysdrlib.register("tcpiq")
    class TcpIq(pysdrlib.Device): ...

    sdr = pysdrlib.open("tcpiq", host="10.0.0.5", port=1234)      # `open` arguments go to the class's `_open`

or ship it in a package that declares an entry point, which makes it known to every program once installed:

    [project.entry-points."pysdrlib.drivers"]
    tcpiq = "my_package.tcpiq:TcpIq"

Entry points are only read (not imported) until a driver is used. A driver that fails to import is reported by `get`,
and skipped by `find`. A name is lower case letters, digits and underscores, and can't replace a driver pysdrlib ships
(unless `register(..., replace=True)`). `PYSDRLIB_NO_PLUGINS=1` ignores entry points.
"""
import ast
import contextlib
import functools
import importlib
import inspect
import os
import pathlib
import re
import sys
import tempfile
import types
from dataclasses import dataclass, field
from typing import Optional

from . import _env, err, logger
from .base.device import Device

_log = logger.new("devices")

# Packages with a `Device` that aren't local hardware drivers: they read files, or reach a driver elsewhere. `get` and
# `device` load them ("remote" is `pysdrlib.device("remote", address, driver)`); `ls` doesn't list them.
NOT_DRIVERS = ("file", "remote")

_DECLARES = re.compile(r"^(?:Device|DRIVERS)\s*=", re.MULTILINE)
_FAMILY = re.compile(r"^DRIVERS\s*=\s*(\{[^}]*\})", re.MULTILINE)

def _source(path: pathlib.Path) -> str:
    """A package's __init__.py, read and not imported (importing a driver may build its vendor library)"""
    init = path / "__init__.py"
    if path.name.startswith(("_", ".")) or not init.is_file():
        return ""
    try:
        return init.read_text(encoding="utf-8")
    except OSError:
        return ""

@functools.cache
def packages() -> tuple:
    """The packages here that are a driver (`Device = <class>` in __init__.py) or a family of them (`DRIVERS = {...}`).
    One with neither (a stub, `base`, `_ext`...) isn't a device package. Looked for once per process"""
    return tuple(sorted(p.name for p in pathlib.Path(__file__).parent.iterdir() if p.is_dir() and _DECLARES.search(_source(p))))

@functools.cache
def _shipped_families() -> dict:
    """{family: {member: class name}} of the packages that declare `DRIVERS` (shared: not to be changed)"""
    found = {}
    for name in packages():
        match = _FAMILY.search(_source(pathlib.Path(__file__).parent / name))
        if match:
            found[name] = ast.literal_eval(match[1])
    return found

@functools.cache
def _shipped() -> frozenset:
    return frozenset(set(packages()) | set(NOT_DRIVERS) | {m for members_ in _shipped_families().values() for m in members_})

# --- drivers from outside this package (`register`, and the "pysdrlib.drivers" entry points) --- #
ENTRY_POINT_GROUP = "pysdrlib.drivers"
_NAME = re.compile(r"[a-z][a-z0-9_]*")

@dataclass
class _Registered:
    name: str
    target: object                  # a Device subclass, or "module:Class" (or "module", with a `Device` in it)
    source: str                     # where it came from, for messages
    module: Optional[types.ModuleType] = None   # what `get` returns, made when first asked for

_registered: dict = {}
_member_entries: dict = {}   # member of a shipped family -> its _Registered, made when first asked for
_entry_points_read = False

def _read_entry_points():
    """Know the drivers installed packages declare. Reads their names only: nothing is imported until one is used"""
    global _entry_points_read
    if _entry_points_read:
        return
    _entry_points_read = True
    if _env.flag("PYSDRLIB_NO_PLUGINS"):
        return
    import importlib.metadata   # (only here: its import takes longer than everything else of opening a radio)
    try:
        points = importlib.metadata.entry_points(group=ENTRY_POINT_GROUP)
    except Exception as exc:   # a broken installation of some other package must not break this one
        _log.warning("could not read the %r entry points: %s", ENTRY_POINT_GROUP, exc)
        return
    shipped = _shipped()
    for point in points:
        if not _NAME.fullmatch(point.name):
            _log.warning("ignoring the driver %r (%s): a name is lower case letters, digits and underscores", point.name, point.value)
        elif point.name in shipped:
            _log.warning("ignoring the driver %r (%s): pysdrlib has a driver of that name", point.name, point.value)
        elif point.name in _registered:
            _log.debug("driver %r: %s is registered already, not using %s", point.name, _registered[point.name].source, point.value)
        else:
            _registered[point.name] = _Registered(point.name, point.value, f"entry point {point.value}")

def register(name: str, target=None, *, replace=False):
    """Make a driver known by `name`, to `ls`, `get`, `find` and `open`. Use it as a decorator on a `Device` subclass, or
    give `target`: that class, or a "module:Class" string (imported only when the driver is used)

        @pysdrlib.register("tcpiq")
        class TcpIq(pysdrlib.Device): ...

        pysdrlib.register("tcpiq", "my_package.tcpiq:TcpIq")

    Raises ValueError for a name already taken (a shipped driver, or another registered) unless `replace`; registering the
    same target again is not an error. What `pysdrlib.find` lists for it is the class's `find()` classmethod, which lists
    nothing unless you write it: a source that can't be enumerated (a TCP stream) is opened by name, with
    `pysdrlib.open(name, ...)`"""
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise ValueError(f"{name!r}: a driver name is lower case letters, digits and underscores, starting with a letter")
    def add(target):
        if isinstance(target, type):
            if not issubclass(target, Device):
                raise TypeError(f"{target!r} is not a pysdrlib Device subclass")
        elif not isinstance(target, str) or not target:
            raise TypeError("a driver is a Device subclass, or a 'module:Class' string")
        taken = _registered.get(name)
        if (taken is not None or name in _shipped()) and not replace:
            if taken is not None and taken.target == target:
                return target
            raise ValueError(f"driver {name!r} is already taken by {taken.source if taken else 'pysdrlib'}; "
                             "pass replace=True to take it over")
        _registered[name] = _Registered(name, target, "register()")
        return target
    return add if target is None else add(target)

def unregister(name: str) -> bool:
    """Forget a driver made known by `register` or an entry point (a shipped driver it replaced is back). False if
    there was none"""
    return _registered.pop(name, None) is not None

def _resolve(entry: _Registered) -> types.ModuleType:
    """The driver of a registered entry as what `get` returns: an object with `Device` and `find`"""
    if entry.module is not None:
        return entry.module
    target, finder = entry.target, None
    try:
        if isinstance(target, str):
            module_name, _, attr = target.partition(":")
            module = importlib.import_module(module_name)
            if not attr:
                finder = getattr(module, "find", None)
            target = module
            for part in (attr or "Device").split("."):
                target = getattr(target, part)
    except Exception as exc:
        raise err.NoDevice(f"driver {entry.name!r} ({entry.source}) failed to load: {exc!r}") from exc
    if not (isinstance(target, type) and issubclass(target, Device)):
        raise err.NoDevice(f"driver {entry.name!r} ({entry.source}) is {target!r}, not a pysdrlib Device subclass")
    driver = types.ModuleType(f"pysdrlib.drivers.{entry.name}", target.__doc__)
    driver.Device = target
    driver.find = finder or target.find
    driver.__file__ = getattr(sys.modules.get(target.__module__), "__file__", None)
    entry.module = driver
    return driver

# --- names: drivers, and the families that stand for one of them --- #
def families() -> dict:
    """{family name: its drivers' names} (see "Families" above). (An entry point can't take a shipped name: only
    `register` can replace a family)"""
    return {family: tuple(m) for family, m in _shipped_families().items() if family not in _registered}

def members(name: str) -> tuple:
    """The drivers `name` stands for: a family's, or itself"""
    return families().get(name, (name,))

def family_of(driver: str) -> Optional[str]:
    """The family a driver belongs to, or None"""
    if driver in _registered:
        return None
    return next((family for family, m in families().items() if driver in m), None)

def is_a(driver: str, name: str) -> bool:
    """Whether asking for `name` (a driver or a family) may give a radio of `driver`"""
    return driver == name or driver in members(name)

def accepts(name: str, drivers) -> bool:
    """Whether `name` (a driver, or a family) can be had where the drivers are `drivers`"""
    return any(is_a(driver, name) for driver in drivers)

def require_type(name: str, drivers, where: str = "this server", also: str = "") -> None:
    """`err.NoDevice` (reason "no_type") unless `name` can be had among `drivers`; `also` goes in the parentheses"""
    if not accepts(name, drivers):
        raise err.NoDevice(f"{where} cannot open a device of type {name!r} ({also}types: {describe_drivers(drivers)})",
                           reason="no_type")

def describe_drivers(names) -> str:
    """Driver names as a listing shows them, a family once: "one, family (a, b), two" (none: "(none)")"""
    shown = {}
    for name in names:
        family = family_of(name)
        if family is None:
            shown.setdefault(name, [])
        else:
            shown.setdefault(family, []).append(name)
    return ", ".join(f"{name} ({', '.join(sorted(m))})" if m else name for name, m in sorted(shown.items())) or "(none)"

def no_unit(family: str) -> err.NoDevice:
    """What to raise when a family name was asked for and no unit says which of its drivers is meant"""
    return err.NoDevice(f"no {family} radio found to say which model {family!r} means: name one "
                        f"({', '.join(members(family))}), or give open() the addr= of one on a network",
                        reason="none_attached")

def resolve(name: str) -> str:
    """The driver `name` means here: itself, or for a family the driver of the first unit found attached.
    Raises err.NoDevice for a family with none"""
    if name not in families():
        return name
    units = get(name).find_for({})
    if not units:
        raise no_unit(name)
    return units[0].driver

def ls():
    """Driver names: every package here whose `__init__.py` says `Device = ...` (adding one needs no list edited), the
    members of each family package (not the family's own name: see `families`), and the ones `register`ed or installed
    with a "pysdrlib.drivers" entry point"""
    _read_entry_points()
    family = _shipped_families()
    shipped = [name for name in packages() if name not in NOT_DRIVERS and name not in family]
    return sorted(set(shipped) | {m for ms in family.values() for m in ms} | set(_registered))

_NO_HARDWARE = re.compile(r"^NEEDS_HARDWARE\s*=\s*False\b", re.MULTILINE)

@functools.cache
def _shipped_needs_hardware(package: str) -> bool:
    return not _NO_HARDWARE.search(_source(pathlib.Path(__file__).parent / package))

def needs_hardware(name: str) -> bool:
    """Whether driver `name` opens only a radio that is attached (False: `sim`, `tcpiq`... say `NEEDS_HARDWARE = False`
    beside their `Device`)"""
    _read_entry_points()
    if name in _registered:
        try:
            return bool(getattr(get(name), "NEEDS_HARDWARE", True))
        except Exception:
            return True
    package = next((f for f, members_ in _shipped_families().items() if name in members_), name)
    if package in NOT_DRIVERS or package not in packages():
        return True
    return _shipped_needs_hardware(package)

def get(name: str):
    """The device package `name` (a driver, or "file" / "remote"): something with `Device` and `find`. For a family name,
    its package: `find` and `find_for`, but no `Device` (see `resolve`). Raises err.NoDevice, naming the drivers there
    are, for one that doesn't exist (or a registered one that can't be imported)"""
    if name not in _shipped():   # (an entry point can't take a shipped name: they needn't be read for one)
        _read_entry_points()
    if name in _registered:
        return _resolve(_registered[name])
    for family, classes in _shipped_families().items():
        if name in classes:
            if name not in _member_entries:
                importlib.import_module(f".{family}", "pysdrlib")   # (a missing library is an ImportError, not wrapped)
                _member_entries[name] = _Registered(name, f"pysdrlib.{family}:{classes[name]}", "pysdrlib")
            return _resolve(_member_entries[name])
    if name not in NOT_DRIVERS and name not in packages():
        raise err.NoDevice(f"no driver {name!r} (drivers: {describe_drivers(ls())})")
    return importlib.import_module(f".{name}", "pysdrlib")

def device(name: str, *args, **kwargs) -> Device:
    """A new, unopened device of driver `name` (see `ls`); the arguments go to its constructor.
    Call `open()` on it before use. `pysdrlib.open` is the shortcut that also finds and opens an attached radio.
    A family name gives the driver of the first unit attached (`err.NoDevice` with none)"""
    return get(resolve(name)).Device(*args, **kwargs)

def capabilities(what):
    """What a radio can do, without opening it: `what` is a driver name, a target ("server/<driver>" or
    "server/<device>", one it hosts), a DeviceInfo or a `Radio`.

        pysdrlib.capabilities("<driver>").rates
        pysdrlib.capabilities("radiohost/<driver>-0").channels

    For a radio not open, this is what its driver declares (and, on a server, the chains its frontends file gives every
    radio of that driver): a particular unit may differ, as `sdr.caps` of the opened one says. Nothing is probed over a
    network; a family name asks which of its radios is attached.
    Raises `err.NoDevice` for a driver or device there isn't"""
    from . import targets
    if isinstance(what, targets.Radio):
        what = what.target
    if isinstance(what, DeviceInfo):
        what = what.driver
    if targets.is_stream(what):
        what = targets.parse_stream(what)[0]
    if targets.is_target(what):
        t = targets.parse_target(what)
        if t.server is not None:
            if t.device is None:
                raise ValueError(f"{what!r} names no radio on that server")
            try:
                from .remote import Client
            except ImportError as exc:
                raise ImportError("asking a server needs pyzmq: pip install pysdrlib[remote]") from exc
            with Client(t.server) as client:
                return client.caps(t.device)
        what = t.device
    return device(what).caps

@dataclass(frozen=True)
class DeviceInfo:
    """One attached radio. open_args: what `Device.open` needs to get this unit (its serial, or index)"""
    driver: str
    label: str
    serial: Optional[str] = None
    index: Optional[int] = None
    open_args: dict = field(default_factory=dict)
    extra: dict = field(default_factory=dict)

    def open(self, **open_args) -> Device:
        """A Device for this unit, opened"""
        sdr = device(self.driver)
        sdr.open(**{**self.open_args, **open_args})
        return sdr

def _library_ready(name, build):
    """The driver's vendor library loads without being built first (or `build` allows building it)"""
    if name in _registered:
        return True   # a driver from outside has no vendor library of ours; one it needs fails when it is imported or opened
    name = family_of(name) or name   # a family's drivers use its library
    try:
        ext = importlib.import_module(f"._ext.{name}", "pysdrlib")
    except ModuleNotFoundError:
        return True   # no vendor library (simulated devices)
    lib = getattr(ext, "LIB", None)
    if lib is None or lib.available():
        return True
    if not build:
        return False
    try:
        lib.load(build=True)   # what `find(build=True)` allows: building the vendor library now
    except RuntimeError as exc:
        _log.debug("find: %s: %s", name, exc)
        return False
    return True

def unbuilt() -> list:
    """The drivers (a family by its own name) `find` doesn't ask, for want of their vendor library"""
    names = dict.fromkeys(family_of(name) or name for name in ls())
    return [name for name in names if not _library_ready(name, False)]

def _finder_args(finder, addresses, timeout):
    """The keywords of `find` that this driver's finder takes (a finder with none is called plain)"""
    try:
        params = inspect.signature(finder).parameters
    except (TypeError, ValueError):
        return {}
    any_keyword = any(p.kind is p.VAR_KEYWORD for p in params.values())
    wanted = {"addresses": addresses, "timeout": timeout}
    return {k: v for k, v in wanted.items() if v is not None and (k in params or any_keyword)}

@contextlib.contextmanager
def stderr_to_log():
    """While inside: what is written to the process's stderr (file descriptor 2: the vendor libraries' own messages, and
    Python's) is held, then logged at debug level, so a program whose stderr is read by another (Wireshark's extcap)
    doesn't show it as an error"""
    sys.stderr.flush()
    saved = os.dup(2)
    with tempfile.TemporaryFile() as held:
        os.dup2(held.fileno(), 2)
        try:
            yield
        finally:
            sys.stderr.flush()
            os.dup2(saved, 2)
            os.close(saved)
            held.seek(0)
            for line in held.read().decode(errors="replace").splitlines():
                if line.strip():
                    _log.debug("(stderr) %s", line)

def find(driver: Optional[str] = None, build=False, virtual=False, addresses=None, timeout=None, quiet=False) -> list:
    """The radios attached to this machine, as DeviceInfo (`driver`: a driver name, or a family's for every
    member's units; what is returned always says the driver). Only drivers whose vendor library is installed or was
    built before are asked (`pysdrlib build <driver>` builds one; `build=True` builds the ones that are missing now).
    virtual: also list simulated devices.
    addresses: network addresses (a host or "host:port", or a list of them) to look at as well. Only drivers for radios
    that can be on a network use them (their `find` takes `addresses`); the rest list what is attached here, as always.
    Without addresses nothing is probed over a network.
    timeout: seconds a driver may wait for a network answer (drivers whose `find` takes `timeout`).
    quiet: what the vendor libraries print while looking is logged at debug level, not written to stderr"""
    if quiet:
        with stderr_to_log():
            return find(driver, build, virtual, addresses, timeout)
    if isinstance(addresses, str):
        addresses = [addresses]
    addresses = list(addresses) if addresses else None
    found = []
    for name in ([driver] if driver else dict.fromkeys(family_of(n) or n for n in ls())):   # (a family is asked once)
        if not _library_ready(name, build):
            _log.debug("find: skipping %s (its library isn't installed or built)", name)
            continue
        try:
            finder = getattr(get(name), "find", None)
            if finder is None:
                continue
            for info in finder(**_finder_args(finder, addresses, timeout)):
                if info.driver != name and info.driver in _registered:
                    continue   # (a registered driver took a family member's name: its units are its own to list)
                if (virtual or not info.extra.get("virtual")) and info not in found:   # a driver may list another's units too
                    found.append(info)
        except Exception as exc:   # a driver that can't be loaded or asked has nothing attached we can use
            _log.debug("find: %s: %s", name, exc)
    return found

def unanswered(found=None, held=(), root=None) -> list:
    """The radios on this machine's USB bus that `find` didn't list (Linux, where it can tell), each a dict: `driver`,
    `serial` (or None), `path` (its USB port, as "4-1") and `reason`: its driver's library isn't built, this user may
    not open it (no udev rule), or it didn't answer (open in another program, or stuck: unplugging it, or a USB reset,
    brings it back). found: what `find()` returned (None: asked now). held: serials of radios this process has open
    (a server's), which a driver doesn't list either"""
    import os
    from .base import usb
    from ._ext.utils import no_build
    if found is None:
        found = find()
    missing = set(unbuilt())
    held = {str(s).lower() for s in held if s}
    out, seen, seen_names = [], set(), set()
    for name in ls():
        try:
            with no_build():   # (a report: it never builds a vendor library to load a driver)
                cls = getattr(get(name), "Device", None)
            ids = usb.ids_of(cls) if cls is not None else ()
        except Exception:   # a driver that can't be loaded (its library not built): its package's USB IDs, under its own
            name = family_of(name) or name   # name or its family's (a family's members share its library and IDs)
            if name in seen_names:
                continue
            ids = usb.package_ids(name)
        seen_names.add(name)
        units = [u for u in usb.units(ids, root) if u["path"] not in seen]
        if not units:
            continue
        seen.update(u["path"] for u in units)
        mine = [i for i in found if i.driver == name or family_of(i.driver) == (family_of(name) or name)]
        serials = {str(i.serial).lower() for i in mine if i.serial} | held
        left = [u for u in units if not (u["serial"] and u["serial"].lower() in serials)]
        unmatched = sum(1 for i in mine if not (i.serial and any(u["serial"] and u["serial"].lower() == str(i.serial).lower()
                                                                for u in units)))
        for u in left[unmatched:]:   # (a unit listed without a serial accounts for one of these)
            if (family_of(name) or name) in missing:
                reason = f"its library isn't built (`pysdrlib build {family_of(name) or name}`)"
            elif u["node"] and os.path.exists(u["node"]) and not os.access(u["node"], os.R_OK | os.W_OK):
                reason = f"this user may not open it (`pysdrlib udev` writes the rule)"
            elif u["node"] and usb.holders(u["node"]):
                reason = f"open in {', '.join(usb.program(p) for p in usb.holders(u['node']))}"
            else:
                reason = (f"not answering: open in another program, or stuck "
                          f"(`pysdrlib reset {name}{'@' + u['serial'] if u['serial'] else ''}`, or unplug it)")
            out.append({"driver": name, "serial": u["serial"], "path": u["path"], "what": u["what"].split(",")[0], "reason": reason})
    return out

def _on_usb(driver: str) -> bool:
    """`driver`'s radios are on USB (a stream, a file or a network radio is not "attached")"""
    from .base import usb
    from ._ext.utils import no_build
    try:
        with no_build():
            return bool(usb.ids_of(getattr(get(driver), "Device", None)))
    except Exception:
        return bool(usb.package_ids(family_of(driver) or driver))

def why_none(driver: Optional[str] = None) -> str:
    """What to say when no `driver` radio (None: any) could be opened: the radios of it on USB that didn't answer and
    why (`unanswered`), the drivers not looked for (`unbuilt`), else where to look. "" when there is nothing to add"""
    import warnings
    name = (family_of(driver) or driver) if driver else None
    try:
        with warnings.catch_warnings():   # (other drivers' libraries, asked on the way, aren't what went wrong)
            warnings.simplefilter("ignore")
            silent = unanswered()
    except Exception:   # (an explanation is no reason to fail differently)
        _log.debug("why_none: unanswered() failed", exc_info=True)
        silent = []
    if name is not None:
        silent = [u for u in silent if (family_of(u["driver"]) or u["driver"]) == name]
    parts = [f"{u['what']} on USB {u['path']}: {u['reason']}" for u in silent]
    if parts:
        return "; ".join(parts)
    missing = [m for m in unbuilt() if name is None or m == name]
    if missing:
        return f"not looked for, library missing: {', '.join(missing)} (`pysdrlib build {' '.join(missing)}`)"
    return "`pysdrlib ls` lists the radios attached" + ("; `open(\"sim\")` needs no hardware" if driver is None else "")

def usb_units(driver: Optional[str] = None, root=None) -> list:
    """The units on this machine's USB bus of `driver` (a driver or a family; None: every driver), as `base.usb.units`
    gives them plus `driver`. [] where not Linux"""
    from .base import usb
    out, seen = [], set()
    for name in ls():
        if driver is not None and driver not in (name, family_of(name)):
            continue
        try:
            cls = getattr(get(name), "Device", None)
        except Exception:
            continue
        for u in usb.units(usb.ids_of(cls) if cls is not None else (), root):
            if u["path"] not in seen:
                seen.add(u["path"])
                out.append({**u, "driver": name})
    return out

def reset_usb(target: str, force=False, root=None) -> dict:
    """A USB reset of one radio (`base.usb.reset`): it comes back as if plugged in again, a few seconds later.
    target: "driver", "driver@serial" or a USB port ("4-1", as `ls` shows it). Refused (err.Busy) where a process
    has it open (this one, always; another, unless `force`: it loses the radio). -> the unit reset (a dict as
    `usb_units` gives)"""
    from .base import usb
    target = str(target).strip()
    if re.fullmatch(r"\d+-[\d.]+", target):
        units = [u for u in usb_units(root=root) if u["path"] == target]
    else:
        driver, _, serial = target.partition("@")
        units = usb_units(driver, root)   # (a family's name too: "uhd")
        if serial:
            units = [u for u in units if u["serial"] and u["serial"].lower() == serial.lower()]
    if not units:
        raise err.NoDevice(f"no radio {target!r} on this machine's USB bus")
    if len(units) > 1:
        raise err.NoDevice(f"several radios match {target!r}: " +
                           ", ".join(f"{u['driver']}@{u['serial']} (USB {u['path']})" for u in units) + "; name one by serial or USB port")
    unit = units[0]
    if not unit["node"]:
        raise err.NoDevice(f"{unit['what']} on USB {unit['path']} has no device file to reset")
    held = usb.holders(unit["node"])
    import os
    if os.getpid() in held:
        raise err.Busy(f"this program has {unit['driver']}@{unit['serial']} open: close it first")
    if held and not force:
        raise err.Busy(f"{unit['driver']}@{unit['serial']} is open in {', '.join(usb.program(p) for p in held)}: stop that "
                       f"first, or force the reset (that program loses the radio)")
    try:
        usb.reset(unit["node"])
    except PermissionError as exc:
        raise err.Error(f"may not reset {unit['node']}: this user needs the radio's udev rule (`pysdrlib udev`)") from exc
    _log.info("reset %s %s on USB %s", unit["driver"], unit["serial"] or "", unit["path"])
    return unit

def _connect(address: Optional[str] = None, device: Optional[str] = None, *, claim=False, reuse=False, **kwargs) -> Device:
    """`open` for a radio on a server: `device` a type it can open or the id of one it hosts (None: it picks), at
    `address` (None: the best server on the local network for the request)"""
    try:
        from .remote import Client, RemoteDevice
    except ImportError as exc:
        raise ImportError("connecting to a server needs pyzmq: pip install pysdrlib[remote]") from exc
    if address is None:
        return _connect_anywhere(device, claim, reuse, **kwargs)
    with Client(address, kwargs.get("timeout", 5.0)) as client:
        hosted, types, openable = client.list(), client.types(), client.openable()
    ids = {d["id"]: d for d in hosted}
    choosing = any(kwargs.get(k) is not None for k in ("serial", "label", "need", "want", "pick"))
    if device is None or (choosing and device not in ids):
        if device is not None:
            require_type(device, types, address)
        # (asking for nothing: "address/" lets the server pick any radio it has)
        dev = RemoteDevice(address, device, **({"want": {}} if device is None and not choosing else {}), **kwargs)
        try:
            dev.open()
        except err.NoDevice as e:
            # Nothing attached for it to pick: a server that opens one type with no hardware (`--devices sim`) opens that
            if not (device is None and not choosing and e.reason == "none_attached" and len(openable) == 1):
                raise
            return _connect(address, openable[0], claim=claim, reuse=reuse, **kwargs)
        return dev
    if device in ids:
        dev = RemoteDevice(address, id=device, **kwargs)
        dev.open()
        if claim:
            try:
                dev.claim()
            except Exception:
                dev.close()
                raise
        return dev
    require_type(device, types, address, f"hosted: {', '.join(ids) or 'none'}; ")
    free = [d["id"] for d in hosted if is_a(d["type"], device) and not d["controlled"]]
    if reuse and free:
        return _connect(address, free[0], claim=True, **kwargs)
    dev = RemoteDevice(address, device, **kwargs)
    dev.open()
    return dev

def _connect_anywhere(device, claim, reuse, discover_timeout=2.0, servers=None, **kwargs) -> Device:
    """`_connect` with no address: the best server for the request, of `servers` (addresses) or, None, of those on the
    local network"""
    from . import targets
    from .remote import discovery
    if servers is None:
        servers = discovery.discover(discover_timeout)
        if not servers:
            raise err.NoDevice("no pysdrlib server announces itself on this network: start one with --advertise, or give its address")
    else:
        servers = [{"address": a, "name": targets.short(a)}
                   for a in dict.fromkeys(targets.servers(servers) if isinstance(servers, str) else map(targets.endpoint, servers))]
        if not servers:
            raise err.NoDevice("no servers given")
    choices, hosting, reasons = discovery.rank(servers, device, kwargs.get("serial"), kwargs.get("label"), kwargs.get("need"),
                                               kwargs.get("want"), kwargs.get("timeout", 5.0))
    if hosting:
        if len(hosting) > 1:
            raise err.NoDevice(f"{device!r} is hosted by several servers, give the address of one: "
                               + ", ".join(f"{s['address']} ({s['name']})" for s in hosting))
        return _connect(hosting[0]["address"], device, claim=claim, reuse=reuse, **kwargs)
    for server in choices:      # each fitting radio of every server, best first
        best = server["candidate"]
        # Open the radio that was ranked, and no other: if it was taken since, the server must not open its next best in
        # its place (another server's radio may be better than that), so it says Busy and the next radio here is tried.
        pick = {"pick": best["key"]} if best is not None and best.get("key") else {}
        try:
            dev = _connect(server["address"], device, claim=claim, reuse=reuse, **kwargs, **pick)
        except (err.Error, TimeoutError, OSError) as e:
            what = f"{best['label']} " if best is not None else ""
            reasons.append(f"{server['address']} ({server['name']}): {what}{type(e).__name__}: {e}")
            continue
        _log.info("connected to %s on %s (%s)", dev.id, server["address"], server["name"])
        return dev
    raise err.NoDevice(f"no server on this network has a radio for the request: {' | '.join(reasons)}")

def open(what=None, serial=None, *, label=None, need=None, want=None, program=None, claim=False, **kwargs) -> Device:
    """An opened device, here or on a `pysdrlib server`. `what` is a driver name, a target string (see
    `pysdrlib.targets`), a DeviceInfo (see `find`), a `Radio` (see `discover`), or None: pick a radio attached here.

        sdr = pysdrlib.open()                           # a radio attached here
        sdr = pysdrlib.open("<driver>")                 # ... of that driver
        sdr = pysdrlib.open("<driver>@<serial>")        # ... that unit, by (the end of) its serial
        sdr = pysdrlib.open(need={"freq": 433e6, "rate": 2e6}, want={"rate": 10e6})
        sdr = pysdrlib.open("tcpiq://host:1234")        # raw I/Q from a sender ("tcpiq://:1234" listens for one)
        sdr = pysdrlib.open("udpiq://:5004")            # raw I/Q in UDP datagrams

        sdr = pysdrlib.open("radiohost/<driver>")       # a new one on a server: you control it
        sdr = pysdrlib.open("radiohost/<driver>-0")     # one it already hosts: you receive from it
        sdr = pysdrlib.open("radiohost/<driver>-0", claim=True)   # ... and control it (`err.Busy` if someone has it)
        sdr = pysdrlib.open("radiohost/", need={"freq": 433e6})   # whichever of its radios fits
        sdr = pysdrlib.open("*/", need={"freq": 433e6})           # ... of every server on the local network
        sdr = pysdrlib.open("*/<driver>")                         # a server that has one

    serial, label: which unit: (the end of) its serial number, part of its label.
    need, want: what the program needs (a radio that cannot is not used; `err.NoDevice` says why each was left out) and
    would like: dicts of `freq` (Hz, or a (low, high) pair), `rate`, `bandwidth`, `channels`, `tx`. Of the radios that
    meet `need`, the one nearest `want` is opened, and `sdr.granted` says what it can do nearest to both.
    program: your program's name, which a server shows to others. claim: control a device a server already hosts (a
    radio here, or one you open on a server, is yours anyway).
    kwargs: here, the rest go to `Device.open`. For a server's, to `RemoteDevice` (`transport`, `timeout`, `wire`,
    `init_kwargs`...); reuse=True takes over a hosted device of a type nobody controls before opening another.

    `"*/"` finds the servers announcing themselves on the local network (`pysdrlib.remote.discover`, which needs zeroconf;
    `discover_timeout`, default 2, is how many seconds to listen), or, given `servers=` (addresses, or a string of them),
    asks those: `open("*/", servers=["radiohost", "lab:5556"], need={"rate": 10e6})`. Without it nothing is looked for
    over a network. A server that has no radio attached and can open only one type (`pysdrlib server --devices sim`) opens
    that for `"radiohost/"`. A server's devices need pyzmq (`pip install pysdrlib[remote]`).

    With `what` None, `$PYSDRLIB_RADIO` (a driver or target) is opened when it is set: `PYSDRLIB_RADIO=radiohost/` points
    every program that opens "a radio" at a server's"""
    from . import targets, _env
    if what is None and serial is None and label is None:
        what = _env.get(targets.RADIO_ENV).strip() or None
    chosen = {k: v for k, v in (("label", label), ("need", need), ("want", want)) if v is not None}
    if isinstance(what, targets.Radio):
        what = what.target
    if isinstance(what, DeviceInfo):
        if chosen:
            raise ValueError(f"a DeviceInfo is one radio: not with {', '.join(chosen)}")
        if serial is not None:
            kwargs["serial"] = serial
        return what.open(**kwargs)
    if targets.is_stream(what):
        if chosen:
            raise ValueError(f"{what} is one source: not with {', '.join(chosen)}")
        what, given = targets.parse_stream(what)
        kwargs = {**given, **kwargs}
    elif isinstance(what, str) and (what == "*" or what.startswith("*/")):
        name, _, unit = what[2:].partition("@")
        return _open_remote(None, name or None, serial or unit or None, chosen, program, claim, kwargs)
    elif targets.is_target(what):
        t = targets.parse_target(what)
        serial = serial if serial is not None else t.serial
        if t.server is not None:
            return _open_remote(t.server, t.device, serial, chosen, program, claim, kwargs)
        what = t.device
    return open_here(what, serial, label=label, need=need, want=want, open_args=kwargs)

def _open_remote(address, name, serial, chosen, program, claim, kwargs) -> Device:
    given = {k: v for k, v in (("serial", serial), ("program", program)) if v is not None}
    return _connect(address, name, claim=claim, **given, **chosen, **kwargs)

def open_here(driver=None, serial=None, *, label=None, need=None, want=None, init=None, open_args=None) -> Device:
    """An opened radio of this machine: how `open` and the command line options (`pysdrlib.options`) resolve one.

    A `driver` alone is opened as it is (`serial` goes to its `open`). With no driver, a family name, or `label`, `need`
    or `want`, it is chosen among those `find` lists (simulated ones only when `driver` names one): those matching `serial` and
    `label` and meeting `need`, nearest `want` first.
    init: arguments of the device's constructor; open_args: of its `open`"""
    init, open_args = dict(init or {}), dict(open_args or {})
    family = driver is not None and driver in families()
    if driver is not None and not family and label is None and not need and not want:
        if serial is not None:
            open_args["serial"] = serial
        sdr = device(driver, **init)
        try:
            sdr.open(**open_args)
        except err.NoDevice as e:
            hint = why_none(driver) if serial is None and _on_usb(driver) else ""
            if hint and e.args:   # (the same error, its attributes kept, saying more)
                e.args = (f"{e.args[0]} ({hint})", *e.args[1:])
            raise
        return sdr
    from . import choose
    need, want = choose.normalize(need, "need"), choose.normalize(want, "want")
    wish = {**need, **want}
    if family:   # the units these arguments could open say which of its drivers
        for key in ("serial", "serial_number"):
            given = open_args.pop(key, None)
            serial = given if serial is None else serial
        listed = get(driver).find_for(open_args)
        if not listed and serial is None and label is None:
            raise no_unit(driver)
    else:
        listed = find(driver, virtual=driver is not None)
    infos = [i for i in listed
             if (serial is None or (i.serial or "").lower().endswith(str(serial).lower()))
             and (label is None or str(label).lower() in i.label.lower())]
    if not infos and driver is not None and not family and label is None:   # (a driver that lists nothing: a file, say)
        get(driver)
        infos = [DeviceInfo(driver, driver, open_args={} if serial is None else {"serial": serial})]
    reasons, fits = [], []
    for n, info in enumerate(infos):
        try:
            caps = get(info.driver).Device().caps
        except Exception:   # nothing known before it is open: looked at then
            _log.debug("open: no capabilities known for %s before it is open", info.driver, exc_info=True)
            caps = None
        bad = choose.problems(caps, need) if caps is not None and need else []
        if bad:
            reasons.append(f"{info.label}: {'; '.join(bad)}")
        else:
            fits.append((choose.rank(caps, wish), n, info))
    for _, _, info in sorted(fits, key=lambda f: f[:2]):
        try:
            sdr = device(info.driver, **init)
            sdr.open(**{**info.open_args, **open_args})
        except (err.Error, OSError, RuntimeError) as e:
            if len(infos) == 1:
                raise
            reasons.append(f"{info.label}: {type(e).__name__}: {e}")
            continue
        bad = choose.problems(sdr.caps, need) if need else []   # (this unit may do less than its driver)
        if bad:
            sdr.close()
            reasons.append(f"{info.label}: {'; '.join(bad)}")
            continue
        sdr.granted = choose.granted(sdr.caps, wish) if wish else None
        return sdr
    wanted = " and ".join(f"{k} {v!r}" for k, v in (("serial", serial), ("label", label)) if v is not None)
    raise err.NoDevice(f"no {driver or 'radio'} attached{' with ' + wanted if wanted else ''} will do"
                       + (f": {' | '.join(reasons)}" if reasons else f" ({why_none(driver)})" if not infos else ""))
