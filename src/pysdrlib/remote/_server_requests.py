"""`Server`'s radios and the requests of its control socket"""
import threading
import time
from .. import devices
from .. import err
from . import frontends as frontends_mod
from . import inventory
from . import protocol
from . import settings
from .relay import RelayWorker
from .taps import TapWorker, host as host_tap
from .worker import DeviceWorker
from ..radios import UsbEvents
from ._server_common import OPERATOR_ONLY


class _Requests:
    # --- attached radios --- #
    def scan(self):
        """Look for attached radios and log what appeared or vanished since the last scan (the first logs all of them).
        -> the list of `DeviceInfo`"""
        return self.attached.scan(self.types(), held=[w.serial() for w in list(self.workers.values())])

    def unmatched_frontends(self):
        """The frontends entries (where each is said) that match no radio attached at the last scan or hosted now"""
        radios = [(i["driver"], i["serial"], i["label"]) for i in self.available()]
        radios += [(w.type, w.serial(), type(w.device).NAME) for w in list(self.workers.values())]
        return self.frontends.unmatched(radios)

    def _scan_loop(self):
        """Look at the attached radios every `scan_interval` s, and at once when the system says a USB device came or went (where it
        can: a container is not told, and there it is the interval)"""
        usb = UsbEvents()
        try:
            while True:
                try:
                    self.scan()
                except Exception:
                    self.log.exception("looking for radios failed")
                usb.wait(self.scan_interval if self.scan_interval > 0 else 10.0, self._stop)
                if self._stop.is_set():
                    return
        finally:
            usb.close()

    def _credit_leases(self, busy):
        """The C2 thread took `busy` seconds over a request (a slow radio to open): the heartbeats sent meanwhile are still
        queued behind it, so that time is not counted as a controller's silence"""
        if self.lease <= 0 or busy < min(1.0, self.lease / 10):
            return
        now = time.monotonic()
        for w in list(self.workers.values()):
            w.last_seen = min(now, w.last_seen + busy)
            w.last_used = min(now, w.last_used + busy)

    def _expire_leases(self):
        """Take control from controllers gone silent, and close what was opened for a client and is no longer used"""
        now = time.monotonic()
        grace = self.lease if self.lease > 0 else settings.server.LEASE
        unused = []
        for w in list(self.workers.values()):
            if self.lease > 0 and w.token is not None and now - w.last_seen > self.lease:
                self.log.warning("%s: controller lease expired after %.0f s of silence (%s): transmitting stops, "
                                 "receiving goes on for %.0f s for it to come back", w.id, now - w.last_seen,
                                 protocol.describe_client(w.program, w.controller_peer), settings.server.RECLAIM_GRACE)
                w.expire()
            elif w.expired_unheard(now):
                self.log.info("%s: its controller didn't come back and nobody listens: receiving stopped", w.id)
            if w.in_use():
                w.last_used = now
            elif w.transient and now - w.last_used > grace:
                self.log.info("%s: closing it, unused for %.0f s since the client that opened it (%s)", w.id, now - w.last_used,
                              protocol.describe_client(w.program, w.controller_peer))
                unused.append(w)
        for w in unused:
            self._close_worker(w)
        if unused:      # a slow close counts against no controller's silence
            self._credit_leases(time.monotonic() - now)

    def _close_worker(self, worker):
        """Stop hosting a device. Closing joins the driver's threads, and a wedged radio can take that a long time. This
        runs on the C2 thread, so don't let it stop the server answering anyone: return after settings.server.CLOSE_WAIT regardless."""
        self.workers.pop(worker.id, None)
        self._closing.add(worker.id)
        for child in [w for w in self.workers.values() if isinstance(w, TapWorker) and w.parent == worker.id]:
            self.log.info("%s: closed with %s, which it taps", child.id, worker.id)
            self._close_worker(child)

        def close():
            try:
                worker.close()
            finally:
                self._closing.discard(worker.id)
        closer = threading.Thread(target=close, name=f"pysdrlib-{worker.id}-close", daemon=True)
        closer.start()
        closer.join(settings.server.CLOSE_WAIT)
        if closer.is_alive():
            self.log.warning("%s: still closing after %.0fs; continuing in the background", worker.id, settings.server.CLOSE_WAIT)

    # --- C2 ops --- #
    def types(self):
        """Device types clients may open: the `devices` given to the server, or every driver but `OPERATOR_ONLY` ones the
        operator hasn't named (by opening one, or in `client_args`)"""
        if self.allowed is not None:
            return self.allowed
        return [t for t in devices.ls() if t not in OPERATOR_ONLY or t in self._named_types]

    def openable(self):
        """The types to offer as a choice: those that open with no radio attached (`types` is what may be asked for)"""
        return [t for t in self.types() if not devices.needs_hardware(t)]

    def client_args(self, dtype) -> dict:
        """{"init": names, "open": names}: what a client may pass to `dtype`'s constructor and `open`: what the driver's own
        class allows (not one it inherits from), and the operator (`Server(client_args=...)`). For a family name, what
        every one of its drivers takes"""
        if dtype in devices.families():
            each = [self.client_args(driver) for driver in devices.members(dtype)]
            return {kind: tuple(n for n in each[0][kind] if all(n in other[kind] for other in each[1:])) for kind in ("init", "open")}
        cls = devices.get(dtype).Device
        declared = vars(cls)
        extra = self._allowed_args.get(dtype, ())
        # (two bools, `strict` and the software DDC: of pysdrlib's own drivers, as the rest, and not those that inherit from them)
        ours = cls.__module__.startswith("pysdrlib.")
        safe = (*(("strict",) if ours else ()), *(("ddc",) if ours and isinstance(getattr(cls, "ddc", None), property) and cls.DDC else ()))
        return {kind: (*declared.get(f"CLIENT_{kind.upper()}_ARGS", ()), *extra, *(safe if kind == "open" else ()))
                for kind in ("init", "open")}

    def _check_type(self, dtype):
        """`err.NoDevice` unless clients may open this type"""
        devices.require_type(dtype, self.types())

    def _vet(self, dtype, init_args=(), init_kwargs=None, args=(), kwargs=None):
        """Refuse what a client may not pass to a driver (see `client_args`): positional arguments, any keyword not allowed,
        and a serial, index or address that is not one (see `_check_value`)"""
        self._check_type(dtype)    # (before its module is looked at)
        if init_args or args:
            raise err.InvalidValue("a client passes a driver keyword arguments only")
        for kind, given in (("init", init_kwargs), ("open", kwargs)):
            if given is not None and not isinstance(given, dict):
                raise err.InvalidValue(f"the {kind} arguments are an object")
            for name, value in (given or {}).items():
                inventory.check_value(name, value)    # (first: a value that says too much reaches no driver)
                if name not in self.client_args(dtype)[kind]:
                    raise err.InvalidValue(f"a client may not pass {name!r} to {dtype}'s {'constructor' if kind == 'init' else 'open'}"
                                           " on this server (the operator opens such a device with --open, or allows it with --allow-arg)")

    def open_device(self, dtype, init_args=(), init_kwargs=None, args=(), kwargs=None, controlled=False, wire=None,
                    program=None, need=None, want=None, unit=None, client=False, requested=False):
        """Create and open a device of vendor package `dtype` and start hosting it.
        program/need/want: what the controller said it runs and needs (shown by `list`; see `choose`). unit: the `DeviceInfo`
        of the radio, when it was picked from the attached ones.
        client: the arguments came from a client, and are held to what it may pass (`client_args`).
        requested: it is opened for a client whose arguments were checked already. Neither: the operator's own, which
        names the type (see `OPERATOR_ONLY`).
        -> (worker, token) where token is None unless `controlled`"""
        if not (client or requested) and dtype in OPERATOR_ONLY:
            self._named_types.add(dtype)
        if client:
            self._vet(dtype, init_args, init_kwargs, args, kwargs)
        if len(self.workers) >= self.max_devices:
            raise err.Busy(f"this server hosts {len(self.workers)} devices, the most it allows (max_devices)")
        self._check_type(dtype)
        if dtype in devices.families():
            return self._open_member(dtype, init_args, init_kwargs, args, kwargs, controlled=controlled, wire=wire,
                                     program=program, need=need, want=want, client=client or requested)
        module = devices.get(dtype)
        device = module.Device(*init_args, **(init_kwargs or {}))
        device.open(*args, **(kwargs or {}))
        serial = (unit.serial if unit is not None else None) or device.caps.info.get("serial")
        chains, ports, order, where = self.frontends.entry_for(dtype, serial,
                                                               unit.label if unit is not None else module.Device.NAME)
        description = self.frontends.description_for(dtype, serial, unit.label if unit is not None else module.Device.NAME)
        try:
            if description:
                device.set_description(description)
            if ports:
                device.set_ports(ports)
            if chains:
                device.set_chains(chains)
            if order is not None:
                device.set_rx_order(order)
            profile = self.frontends.profile_for(dtype, serial, unit.label if unit is not None else module.Device.NAME)
            frontends_mod.apply_to(device, profile if self.allow_tx else {**profile, "tx": False})
        except Exception as e:
            device.close()
            raise err.InvalidValue(f"{where}: {e}") from e
        n = 0   # the lowest free: a radio that comes back is the id it was (a relay takes the far server's id for its device)
        while f"{dtype}-{n}" in self.workers or f"{dtype}-{n}" in self._closing:
            n += 1
        try:
            worker = DeviceWorker(self._net, f"{dtype}-{n}", dtype, device, wire or self.wire, self.shm, self.shm_samples, self.allow_tx)
        except BaseException:
            device.close()
            raise
        worker.unit = unit
        self.workers[worker.id] = worker
        self.log.info("hosting %s (%s) with %s: ctrl %s, rx %s", worker.id, worker.capabilities.get("name", dtype),
                      f"{self._client(program)} in control" if controlled else "no controller", worker.endpoints["ctrl"], worker.endpoints["rx"])
        token = worker.claim(program, need, want) if controlled else None
        return worker, token

    def open_tap(self, parent, offset=0.0, rate=None, channel=0, program=None):
        """Host a tap of `parent` (a hosted device with a software DDC) and give its client control. -> (worker, token)"""
        if len(self.workers) >= self.max_devices:
            raise err.Busy(f"this server hosts {len(self.workers)} devices, the most it allows (max_devices)")
        n = 1
        while f"{parent.id}-tap{n}" in self.workers or f"{parent.id}-tap{n}" in self._closing:
            n += 1
        worker = host_tap(self._net, f"{parent.id}-tap{n}", parent, offset, rate, channel, self.wire, self.shm, self.shm_samples)
        self.workers[worker.id] = worker
        self.log.info("hosting %s, a tap of %s, with %s in control: ctrl %s, rx %s", worker.id, parent.id, self._client(program),
                      worker.endpoints["ctrl"], worker.endpoints["rx"])
        return worker, worker.claim(program)

    def _open_member(self, family, init_args, init_kwargs, args, kwargs, client, **how):
        """`open_device` for a family name: the first unit those arguments could open that does open, as its driver.
        What a client passed has been vetted for the family, and is again for the driver"""
        kwargs = dict(kwargs or {})
        serial = None
        for key in ("serial", "serial_number"):
            given = kwargs.pop(key, None)
            serial = given if serial is None else serial
        units = [u for u in devices.get(family).find_for(kwargs)
                 if u.driver in self.types() and (serial is None or (u.serial or "").lower().endswith(str(serial).lower()))]
        if not units:
            raise devices.no_unit(family)
        for n, unit in enumerate(units):
            try:
                if client:
                    self._vet(unit.driver, init_args, init_kwargs, args, kwargs)
                return self.open_device(unit.driver, init_args, init_kwargs, args, {**unit.open_args, **kwargs}, unit=unit,
                                        requested=client, **how)
            except Exception as e:
                if n == len(units) - 1:
                    raise
                self.log.warning("could not open %s: %s", unit.label, e)

    def _open_type(self, dtype, init_args, init_kwargs, args, kwargs, wire=None, program=None):
        """A client's open of a device type. When that fails because of a radio nobody is using, the client gets it:
        a device left by a client is closed and opened again as asked, any other is taken over. -> (worker, token)"""
        def attempt():
            return self.open_device(dtype, init_args, init_kwargs, args, kwargs, controlled=True, wire=wire,
                                    program=program, client=True)
        self._vet(dtype, init_args, init_kwargs, args, kwargs)    # a request refused touches no radio
        try:
            return attempt()
        except Exception as e:
            error = e
        left = [w for w in self.workers.values() if devices.is_a(w.type, dtype) and w.abandoned()]
        for w in left:
            self.log.info("%s: closing it, left by its client and in the way of %s", w.id, self._client(program, "another"))
            self._close_worker(w)
        if left:
            try:
                return attempt()
            except Exception as e:
                error = e
        # Open already, with nobody in control (hosted by the operator, or someone is still watching)
        for w in self.workers.values():
            if devices.is_a(w.type, dtype) and w.token is None and not isinstance(w, (RelayWorker, TapWorker)) and not (args or kwargs or init_kwargs):
                self.log.info("%s: taken over by %s", w.id, self._client(program))
                return w, w.claim(program)
        # The driver can only say "busy" or "not found": say it when this server is what has every such radio
        units = [u for u in self.available() if devices.is_a(u["driver"], dtype)]
        if units and all(u["hosted"] for u in units):
            held = ", ".join(u["hosted"] for u in units)
            raise err.Busy(f"every {dtype} here is in use on this server, as {held}: `pysdrlib.open('SERVER/ID')` watches one. "
                           f"The driver said: {error}") from error
        raise error
