"""What a server could open: the radios attached to its machine, which of them it hosts, and which fit a request.

The decisions are functions of what they are given; `Attached` keeps what the last look at the machine found.
"""
import collections
import re
import threading

from .. import choose
from .. import devices
from .. import err
from . import protocol


# Arguments that say which unit to open. A driver may put one into a vendor device string ("serial=...,addr=..."), where a
# "," or "=" in it would add arguments of the client's choosing: so these are held to being what their name says
_TEXT_ARGS = ("serial", "serial_number", "addr")
_UNIT_ARGS = _TEXT_ARGS + ("index",)

def check_value(name, value):
    """Refuse a client's value of an argument that names a unit if it could say anything else (see `_TEXT_ARGS`)"""
    if value is None or name not in _UNIT_ARGS:
        return
    if name == "index":
        if type(value) is not int or value < 0:
            raise err.InvalidValue(f"{name!r} is a whole number, 0 or more, not {value!r}")
    elif not isinstance(value, str) or "," in value or "=" in value or protocol.CONTROL.search(value):
        raise err.InvalidValue(f"{name!r} is text without ',' or '=', not {value!r}")

def unit_open_args(unit, kwargs) -> dict:
    """What to `open` an attached radio with: what the scan says picks it out, and the caller's other arguments. One that
    would pick another unit than the one chosen is refused"""
    extra = dict(kwargs or {})
    for name in _UNIT_ARGS:
        if name not in extra:
            continue
        chosen = unit.serial if name.startswith("serial") else None
        chosen = unit.open_args.get(name, chosen)
        if chosen is None or str(extra.pop(name)) != str(chosen):
            raise err.InvalidValue(f"open({name}=...) would pick another radio than the one chosen "
                                   f"({unit.label}): say which with serial= or label= when connecting")
    return {**extra, **unit.open_args}

def match_hosted(attached, hosted) -> list:
    """Which hosted device has each attached radio. attached: `DeviceInfo`s; hosted: (id, driver, serial or None) of each
    device hosted here. -> an id (or None: free) per attached radio, in order. A radio is matched by its serial; a hosted
    device whose serial isn't known is taken to have one of its driver's radios not matched so"""
    by_serial = {serial: dev_id for dev_id, _, serial in hosted if serial}
    unknown = {}
    for dev_id, driver, serial in hosted:
        if not serial:
            unknown.setdefault(driver, []).append(dev_id)
    out = []
    for info in attached:
        dev_id = by_serial.get(info.serial) if info.serial else None
        if dev_id is None and unknown.get(info.driver):
            dev_id = unknown[info.driver].pop(0)
        out.append(dev_id)
    return out

def key(info) -> tuple:
    """What tells an attached radio (a `DeviceInfo`) from the others between scans"""
    return (info.driver, info.serial or info.index, info.label)

def describe(info) -> str:
    """An attached radio as the log shows it"""
    bits = [f"serial {info.serial}"] if info.serial else ([f"index {info.index}"] if info.index is not None else [])
    return f"{info.driver}: {info.label}" + (f" ({', '.join(bits)})" if bits else "")

def pick_key(kind, target) -> str:
    """A candidate's `key`: names that radio to `Server.open_matching(pick=...)`"""
    if kind == "hosted":
        return f"hosted:{target.id}"
    return "unit:" + "|".join(str(part) for part in key(target))

def _matches(text, wanted):
    return wanted is None or (text is not None and str(wanted).lower() in str(text).lower())

# A radio that could be used: kind "hosted" (a worker) or "unit" (a `DeviceInfo`), and what a request is held against
Offer = collections.namedtuple("Offer", "kind target driver name serial caps")

def select(offers, dtype, serial, label, need, wish, adjust):
    """-> (the offers that fit, best first, as (kind, target, caps); why each of the others of that description does not
    meet `need`). adjust(caps, driver, serial, name): the capabilities of an attached radio as it will be hosted"""
    reasons, found = [], []
    for offer in offers:
        if dtype is not None and not devices.is_a(offer.driver, dtype):
            continue
        if serial is not None and str(offer.serial) != str(serial):
            continue
        caps = offer.caps
        if offer.kind == "unit":
            caps = adjust(caps, offer.driver, offer.serial, offer.name)
        if not (_matches(offer.name, label) or _matches(caps.description if caps is not None else None, label)):
            continue
        who = f"{offer.driver}: {offer.name}" + (f" (serial {offer.serial})" if offer.serial else "")
        bad = choose.problems(caps, need) if caps is not None else []
        if bad:
            reasons.append(f"{who}: {'; '.join(bad)}")
        else:
            found.append((choose.rank(caps, wish), offer.kind == "hosted", len(found), offer.kind, offer.target, caps))
    found.sort(key=lambda f: f[:3])
    return [(f[3], f[4], f[5]) for f in found], reasons

def nothing_fits(dtype, serial, label, need, reasons, available) -> err.NoDevice:
    """Why no radio is there for a request. available: the attached radios (as `Server.available` lists them)"""
    what = ", ".join(f"{k}={v}" for k, v in (("type", dtype), ("serial", serial), ("label", label)) if v is not None)
    what = (what + "; " if what else "") + f"need {need}" if need else what
    if reasons:
        return err.NoDevice(f"no radio on this server meets the request ({what}): " + " | ".join(reasons), reason="unmet")
    return err.NoDevice(f"no radio on this server is free for the request ({what or 'any'}); "
                        f"attached: {', '.join(i['label'] for i in available) or 'none'}",
                        reason="none_free" if available else "none_attached")


class Attached:
    """The radios attached to this machine, as of the last `scan`"""
    def __init__(self, log):
        self.log = log
        self._found = None              # {key: DeviceInfo} at the last scan
        self._unanswered = []           # `devices.unanswered` at the last scan
        self.revision = 0               # counts the scans that found the radios other than before (a client can tell it from a look)
        self._lock = threading.Lock()   # one look at the USB bus at a time

    def scan(self, types, held=()) -> list:
        """Look for radios of `types` and log what appeared or vanished since the last scan (the first logs all of them),
        and the radios on the USB bus that didn't answer (held: the serials of those open here, which don't).
        -> the list of `DeviceInfo`"""
        with self._lock:
            everything = devices.find()
            found = [i for i in everything if i.driver in types]
            try:
                silent = [u for u in devices.unanswered(everything, held) if u["driver"] in types]
            except Exception as exc:   # (never in the way of the scan itself)
                self.log.debug("looking for radios that didn't answer: %s", exc)
                silent = []
        before = {(u["path"], u["reason"]) for u in self._unanswered}
        for u in silent:
            if (u["path"], u["reason"]) not in before:
                self.log.warning("%s %s on USB %s: %s", u["what"], u["serial"] or "", u["path"], u["reason"])
        changed = {(u["path"], u["reason"]) for u in silent} != before
        self._unanswered = silent
        now = {key(i): i for i in found}
        if self._found is None:
            if not found:
                self.log.info("no radios found attached to this machine")
            for info in found:
                self.log.info("found %s", describe(info))
        else:
            for k, info in now.items():
                if k not in self._found:
                    self.log.info("radio connected: %s", describe(info))
            for k, info in self._found.items():
                if k not in now:
                    self.log.warning("radio disconnected: %s", describe(info))
        if changed or self._found is None or set(now) != set(self._found):
            self.revision += 1
        self._found = now
        return found

    def radios(self) -> list:
        """The `DeviceInfo`s of the last scan"""
        return list((self._found or {}).values())

    def unanswered(self) -> list:
        """The radios on the USB bus that didn't answer at the last scan (see `devices.unanswered`)"""
        return list(self._unanswered)
