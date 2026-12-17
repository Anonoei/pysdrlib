"""The drivers there are (`devices` is the API): pysdrlib's own, those registered or installed, and the family names
that stand for one of several"""
import ast
import functools
import importlib
import pathlib
import re
import sys
import types
from dataclasses import dataclass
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

def is_registered(name: str) -> bool:
    """`name` is a driver from outside pysdrlib, among those known so far"""
    return name in _registered

def _read_entry_points():
    """Know the drivers installed packages declare. Reads their names only: nothing is imported until one is used"""
    global _entry_points_read
    if _entry_points_read:
        return
    _entry_points_read = True
    if _env.flag("PYSDRLIB_NO_PLUGINS"):
        return
    import importlib.metadata  # (only here: its import takes longer than everything else of opening a radio)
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
        except Exception:   # (one that can't be loaded: assumed to)
            _log.debug("%s can't be loaded: assuming it needs hardware", name, exc_info=True)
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
        from . import targets
        if targets.is_server_address(name):
            where = targets.short(name) if ("://" in name or ":" in name) else name
            raise err.NoDevice(f"{name!r} is a server, not a driver: a radio on it is {where}/ (the server picks one), "
                               f"{where}/<driver> or {where}/<id>")
        raise err.NoDevice(f"no driver {name!r} (drivers: {describe_drivers(ls())})")
    return importlib.import_module(f".{name}", "pysdrlib")
