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
import contextlib
import importlib
import inspect
import os
import re
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from . import _registry, err, logger
from ._registry import (  # noqa: F401 (the registry's names are read from here)
    ENTRY_POINT_GROUP,
    NOT_DRIVERS,
    accepts,
    describe_drivers,
    families,
    family_of,
    get,
    is_a,
    ls,
    members,
    needs_hardware,
    no_unit,
    packages,
    register,
    require_type,
    resolve,
    unregister,
)
from .base.device import Device

_log = logger.new("devices")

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
    if _registry.is_registered(name):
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
                if info.driver != name and _registry.is_registered(info.driver):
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

    from ._ext.utils import no_build
    from .base import usb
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
            elif u["node"] and Path(u["node"]).exists() and not os.access(u["node"], os.R_OK | os.W_OK):
                reason = "this user may not open it (`pysdrlib udev` writes the rule)"
            elif u["node"] and usb.holders(u["node"]):
                reason = f"open in {', '.join(usb.program(p) for p in usb.holders(u['node']))}"
            else:
                reason = (f"not answering: open in another program, or stuck "
                          f"(`pysdrlib reset {name}{'@' + u['serial'] if u['serial'] else ''}`, or unplug it)")
            out.append({"driver": name, "serial": u["serial"], "path": u["path"], "what": u["what"].split(",")[0], "reason": reason})
    return out

def _on_usb(driver: str) -> bool:
    """`driver`'s radios are on USB (a stream, a file or a network radio is not "attached")"""
    from ._ext.utils import no_build
    from .base import usb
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
        except Exception:   # (a driver that can't be loaded has no USB IDs to look for)
            _log.debug("usb units: %s can't be loaded", name, exc_info=True)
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
    from . import targets
    watch = kwargs.pop("watch", False)
    with Client(address, kwargs.get("timeout", 5.0)) as client:
        hosted, types, openable = client.list(), client.types(), client.openable()
    ids = {d["id"]: d for d in hosted}
    if watch and device is None and hosted:   # (a radio to look at: the one that is receiving, else any it hosts)
        pool = [d for d in hosted if not d["controlled"]] if claim else hosted
        if not pool:
            raise err.Busy(f"every radio on {targets.short(address)} has a controller: {', '.join(ids)}")
        device = next((d for d in pool if d["state"].get("rx")), pool[0])["id"]
        for k in ("serial", "label", "need", "want", "pick"):   # (it looks at a radio that is there: nothing to choose by)
            kwargs.pop(k, None)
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
            if not (device is None and e.reason == "none_attached" and len(openable) == 1):   # (need and want too: it is the type that is left)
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

def _hosted_on(servers, claim, timeout) -> list:
    """The addresses of `servers` (dicts with "address") that host a radio to look at (with `claim`, one nobody controls), those with
    one receiving first; a server that doesn't answer has none"""
    from .remote import Client
    receiving, other = [], []
    for server in servers:
        try:
            with Client(server["address"], timeout) as client:
                hosted = client.list()
        except (err.Error, TimeoutError, OSError):
            continue
        pool = [d for d in hosted if not d["controlled"]] if claim else hosted
        if pool:
            (receiving if any(d["state"].get("rx") for d in pool) else other).append(server["address"])
    return receiving + other

def _connect_anywhere(device, claim, reuse, discover_timeout=2.0, servers=None, **kwargs) -> Device:
    """`_connect` with no address: the best server for the request, of `servers` (addresses) or, None, of those on the
    local network"""
    from . import targets
    from .remote import discovery
    if servers is None:
        skipped = []
        servers = discovery.discover(discover_timeout, errors=skipped)
        if not servers:
            if skipped:
                raise err.NoDevice("no server announcing itself can be used: "
                                   + " | ".join(f"{address}: {why}" for address, why in skipped))
            raise err.NoDevice("no pysdrlib server announces itself on this network: start one with --advertise, or give its address")
    else:
        servers = [{"address": a, "name": targets.short(a)}
                   for a in dict.fromkeys(targets.servers(servers) if isinstance(servers, str) else map(targets.endpoint, servers))]
        if not servers:
            raise err.NoDevice("no servers given")
    if kwargs.get("watch") and device is None:   # (a radio to look at: one a server hosts already, the one receiving first)
        seen = _hosted_on(servers, claim, kwargs.get("timeout", 5.0))
        if seen:
            return _connect(seen[0], None, claim=claim, reuse=reuse, **kwargs)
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
    `init_kwargs`...); reuse=True takes over a hosted device of a type nobody controls before opening another. watch=True,
    for `"radiohost/"` alone (and `"*/"`, `"a,b/"`: the first server that hosts one, the one receiving first): look at a radio the server already hosts, the one that is receiving, else any (with `claim`,
    one nobody controls: `err.Busy` if all have a controller); a server that hosts none opens a new one, as without it.

    `"*/"` finds the servers announcing themselves on the local network (`pysdrlib.remote.discover`, which needs zeroconf;
    `discover_timeout`, default 2, is how many seconds to listen), or, given `servers=` (addresses, or a string of them),
    asks those: `open("*/", servers=["radiohost", "lab:5556"], need={"rate": 10e6})`, which `open("radiohost,lab:5556/", need=...)`
    says in one string (`"a,b/<driver>"` too). Without it nothing is looked for
    over a network. A server that has no radio attached and can open only one type (`pysdrlib server --devices sim`) opens
    that for `"radiohost/"`. A server's devices need pyzmq (`pip install pysdrlib[remote]`).

    With `what` None, `$PYSDRLIB_RADIO` (a driver or target) is opened when it is set: `PYSDRLIB_RADIO=radiohost/` points
    every program that opens "a radio" at a server's"""
    from . import _env, targets
    if what is None and serial is None and label is None:
        what = _env.get(targets.RADIO_ENV).strip() or None
    chosen = {k: v for k, v in (("label", label), ("need", need), ("want", want)) if v is not None}
    if isinstance(what, targets.Radio):
        what = what.target
    several = targets.split_servers(what)   # ("a,b/driver": the same as "*/driver" with servers=["a", "b"])
    if several is not None:
        named, rest = several
        kwargs["servers"] = targets.distinct_servers([*named, *(targets.servers(kwargs["servers"]) if kwargs.get("servers") else [])])
        what = f"*/{rest}"
    if isinstance(what, DeviceInfo):
        if chosen:
            raise ValueError(f"a DeviceInfo is one radio: not with {', '.join(chosen)}")
        if serial is not None:
            kwargs["serial"] = serial
        return what.open(**kwargs)
    if targets.is_stream(what):
        refused = [k for k in chosen if k != "want"]   # (`want` is a wish: a source that is one has nothing to choose among)
        if refused:
            raise ValueError(f"{what} is one source: not with {', '.join(refused)}")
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
