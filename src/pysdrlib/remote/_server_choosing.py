"""`Server`'s choice of a radio for a client"""
import time

from .. import devices
from .. import err
from .. import choose
from ..base import caps as _caps
from . import inventory
from . import protocol
from . import relay as relay_mod
from .relay import RelayWorker
from .taps import TapWorker
from .worker import DeviceWorker
from ._server_common import _clean, _program


class _Choosing:
    # --- choosing a radio --- #
    def _hosts(self) -> list:
        """For each attached radio (as of the last scan): (its `DeviceInfo`, the id of the worker that has it, or None)"""
        attached = self.attached.radios()
        hosted = [(w.id, w.type, w.serial()) for w in self.workers.values() if not isinstance(w, (RelayWorker, TapWorker))]
        return list(zip(attached, inventory.match_hosted(attached, hosted)))

    def available(self):
        """The radios attached at the last scan, as dicts: driver, label, serial, index, `description` (the frontends
        file's, or "") and `hosted` (the id of the worker that has it open, or None)"""
        return [{"driver": info.driver, "label": info.label, "serial": info.serial, "index": info.index, "hosted": hosted,
                 "description": self.frontends.description_for(info.driver, info.serial, info.label) or ""}
                for info, hosted in self._hosts()]

    def unanswered(self):
        """The radios on this machine's USB bus that didn't answer at the last scan: dicts with driver, serial, path (its
        USB port), what, reason (see `devices.unanswered`) and description (the frontends file's, or "")"""
        return [{**u, "description": self.frontends.description_for(u["driver"], u["serial"], u["what"]) or ""}
                for u in self.attached.unanswered()]

    def caps_of(self, name):
        """The `Capabilities` of a hosted device (by id) or of a type (see `pysdrlib.capabilities`). Opens nothing"""
        worker = self.workers.get(name)
        if worker is not None:
            return worker.current_caps()
        devices.require_type(name, self.types(), also=f"hosting no device of that id; ")
        if name in devices.families():
            name = self._member_attached(name)
        caps = self._class_caps(name)
        if caps is None:
            raise err.NotSupported(f"what a {name} can do is known only once it is open")
        return self._offered(caps, name)

    def _offered(self, caps, driver, serial=None, label=None):
        """`caps` of a radio not open here, as it would be hosted"""
        caps = self.frontends.apply(caps, driver, serial, label)
        return caps if self.allow_tx or caps is None else _caps.without_tx(caps)

    def _member_attached(self, family) -> str:
        """The driver a family name means here: that of a radio attached (looking now if the last scan had none)"""
        def seen():
            return next((i.driver for i in self.attached.radios() if devices.is_a(i.driver, family) and i.driver in self.types()), None)
        driver = seen()
        if driver is None:
            self.scan()
            driver = seen()
        if driver is None:
            raise devices.no_unit(family)
        return driver

    def _class_caps(self, dtype):
        """What a radio of this driver can do, before opening one (None if that cannot be told)"""
        try:
            return devices.get(dtype).Device().caps
        except Exception:
            self.log.debug("no capabilities known for %s before it is open", dtype, exc_info=True)
            return None

    def choose(self, dtype=None, serial=None, label=None, need=None, want=None):
        """The radios a client could use for this request, best first: `[(kind, target, caps)]` with kind "hosted" (a
        `DeviceWorker` nobody controls) or "unit" (a `DeviceInfo` attached and not hosted). A radio meets the request when it
        is of type `dtype`, its serial is `serial` and its label contains `label` (case ignored), and meets all of `need`; those
        that meet most of `want` come first, attached ones before hosted ones (a free hosted radio is one a client left open). Raises `err.NoDevice` saying why when none do."""
        need, want = choose.normalize(need, "need"), choose.normalize(want, "want")
        wish = {**need, **want}     # what to rank by: of radios that meet the need, the nearest to it (and to `want`, which goes further)
        if dtype is not None:
            self._check_type(dtype)
        self.scan()     # what is attached now
        offers = [inventory.Offer("hosted", w, w.type, type(w.device).NAME, w.serial(), w.current_caps())
                  for w in self.workers.values()
                  if w.token is None and not isinstance(w, (RelayWorker, TapWorker))]   # (not one controlled, or another server's)
        by_driver = {}
        for info, hosted in self._hosts():
            if hosted is not None:
                continue
            if info.driver not in by_driver:
                by_driver[info.driver] = self._class_caps(info.driver)
            offers.append(inventory.Offer("unit", info, info.driver, info.label, info.serial, by_driver[info.driver]))
        offers += self._virtual_offers(dtype, need, offers)
        found, reasons = inventory.select(offers, dtype, serial, label, need, wish, self._offered)
        if not found:
            raise inventory.nothing_fits(dtype, serial, label, need, reasons, self.available())
        return found

    def _virtual_offers(self, dtype, need, offers):
        """The simulated radios of a type the request names, which `scan` leaves out (as `devices.open_here` has them when
        named). None when a radio of that type already offered meets `need`: a hosted one is taken over before another
        is made"""
        if dtype is None or any(o.driver == dtype and (o.caps is None or not choose.problems(o.caps, need)) for o in offers):
            return []
        units = [i for i in devices.find(dtype, virtual=True) if i.extra.get("virtual")]
        if not units:
            return []
        caps = self._class_caps(dtype)
        return [inventory.Offer("unit", i, i.driver, i.label, i.serial, caps) for i in units]

    def candidates(self, dtype=None, serial=None, label=None, need=None, want=None):
        """`choose` for a client that has not decided which server to use: the radios that fit the request, best first, as
        dicts of `kind` ("unit" attached, "hosted" open and uncontrolled), `driver`, `label`, `serial`, `id` (a hosted one's),
        `rank` (`choose.rank`, comparable between servers), `granted` and `key` (give it to `open_matching` as `pick` to open
        that radio and no other). Opens nothing; raises `err.NoDevice` like `choose`"""
        need, want = choose.normalize(need, "need"), choose.normalize(want, "want")
        wish = {**need, **want}
        out = []
        for kind, target, caps in self.choose(dtype, serial, label, need, want):
            if kind == "hosted":
                info = {"driver": target.type, "label": type(target.device).NAME, "serial": target.serial(), "id": target.id,
                        "description": caps.description if caps is not None else ""}
            else:
                info = {"driver": target.driver, "label": target.label, "serial": target.serial, "id": None,
                        "description": caps.description if caps is not None else ""}
            out.append({"kind": kind, **info, "key": inventory.pick_key(kind, target), "rank": list(choose.rank(caps, wish)),
                        "granted": choose.granted(caps, wish) if caps is not None else None})
        return out

    def _give_back(self, kind, worker):
        """Let go of a radio `open_matching` took but cannot use: a hosted one is released, one it opened is closed"""
        if kind == "hosted":
            worker.release(wait=False)
        else:
            self._close_worker(worker)

    def open_matching(self, dtype=None, serial=None, label=None, need=None, want=None, program=None, init_args=(),
                      init_kwargs=None, wire=None, pick=None, client=False, args=(), kwargs=None):
        """Open (or take over, if it is hosted and nobody controls it) the best radio for the request (see `choose`).
        pick: the `key` of one of `candidates`: open that radio or none, `err.Busy` if it no longer fits the request or is
        no longer free (a client that compared servers by `candidates` then tries its next best, which may be elsewhere).
        init_args/init_kwargs, args/kwargs: for the driver's constructor and `open` of a radio this opens. One taken over is
        open already: the constructor's are not used on it, and with arguments for `open` it is passed over.
        -> (worker, token, granted) where `granted` is what the radio can do nearest to `want` (and `need`)"""
        need, want = choose.normalize(need, "need"), choose.normalize(want, "want")
        last = None
        try:
            candidates = self.choose(dtype, serial, label, need, want)
        except err.NoDevice as e:
            if pick is None:
                raise
            raise err.Busy(f"the radio picked is no longer free for the request: {e}") from e
        if pick is not None:
            candidates = [c for c in candidates if inventory.pick_key(c[0], c[1]) == pick]
            if not candidates:
                raise err.Busy("the radio picked has been taken or has gone since it was offered")
        wish = {**need, **want}
        for i, (kind, target, caps) in enumerate(candidates):
            open_kwargs = None
            if kind != "hosted":   # outside the try: a refused argument is the answer, not a radio that failed
                if client:
                    self._vet(target.driver, init_args, init_kwargs, args, kwargs)
                open_kwargs = inventory.unit_open_args(target, kwargs)
            elif args or any(not (name in ("serial", "serial_number") and str(value) == str(target.serial()))
                             for name, value in (kwargs or {}).items()):
                last = err.InvalidValue(f"{target.id} is open already: it takes no open() arguments")
                continue
            try:
                if kind == "hosted":
                    worker, token = target, target.claim(program, need, want)
                    self.log.info("%s: taken over by %s", worker.id, self._client(program))
                else:
                    worker, token = self.open_device(target.driver, init_args, init_kwargs, args, open_kwargs,
                                                     controlled=True, wire=wire, program=program, need=need, want=want,
                                                     unit=target, requested=client)
            except Exception as e:      # taken, gone since the scan, in use by another process, no permission...: next best
                self.log.warning("could not open %s: %s", getattr(target, "label", getattr(target, "id", target)), e)
                last = e
                continue
            live = worker.current_caps()
            bad = choose.problems(live, need) if need else []
            if bad:     # the unit is not quite what its driver's class said: it refined its capabilities once open
                self.log.warning("%s does not meet the need once open: %s", worker.id, "; ".join(bad))
                last = err.NoDevice(f"{worker.id}: {'; '.join(bad)}")
                self._give_back(kind, worker)
                continue
            if wish and any(choose.rank(c, wish) < choose.rank(live, wish) for _, _, c in candidates[i + 1:]):
                # opened, it does less of `want` than the class said (discrete rates, a narrower tuner) and a later candidate
                # is expected to do more: let that one have it
                self.log.info("%s does less of the request once open than the next candidate is expected to", worker.id)
                last = err.NoDevice(f"{worker.id} meets less of `want` than another radio")
                self._give_back(kind, worker)
                continue
            granted = choose.granted(live, {**need, **want}) if (want or need) else {}
            return worker, token, granted
        raise err.NoDevice(f"every radio that fits the request failed to open: {last}")

    def relay(self, address, device=None, *, open=None, control="auto", name=None, timeout=5.0, transport="auto"):
        """Host a device of another server here, so programs on this machine share one connection to it (see `RelayWorker`).

        address: the far server's endpoint. device: the id of a device it hosts (e.g. "hackrf-0"); or open: a device type to
        open there instead (the relay then controls it, and closing the relay closes it).
        control: take control of the device if it is free ("auto"), insist on it (True: `err.Busy` if someone has it), or only
        watch it (False: local programs can receive but not change anything).
        name: the id it has here (default: the far device's). Returns the `RelayWorker`.
        """
        if len(self.workers) >= self.max_devices:
            raise err.Busy(f"this server hosts {len(self.workers)} devices, the most it allows (max_devices)")
        if (device is None) == (open is None):
            raise ValueError("give exactly one of `device` (a hosted device's id) or `open` (a device type to open there)")
        upstream = relay_mod.connect(address, device, open, control, timeout, transport)
        try:
            dev_id = base = name or upstream.id
            n = 0
            while dev_id in self.workers:
                n += 1
                dev_id = f"{base}-r{n}"
            worker = RelayWorker(self._net, dev_id, upstream, owns=open is not None, shm=self.shm, shm_samples=self.shm_samples,
                                 allow_tx=self.allow_tx)
        except BaseException:
            relay_mod.disconnect(upstream, owns=open is not None)
            raise
        self.workers[worker.id] = worker
        self.log.info("relaying %s of %s as %s", upstream.id, address, worker.id)
        return worker

    def _worker(self, msg) -> DeviceWorker:
        dev_id = msg.get("device")
        if dev_id not in self.workers:
            raise err.NoDevice(f"no hosted device {dev_id!r}")
        return self.workers[dev_id]

    def _controller(self, msg) -> DeviceWorker:
        worker = self._worker(msg)
        if not worker.is_controller(msg.get("token")):
            raise err.NotController(f"not the controller of {worker.id}")
        worker.touch()
        worker.controller_peer = self._request.peer or worker.controller_peer
        return worker

    def _named(self, msg):
        """The name of the program making a request that takes control of a radio or watches it (`program`), tidied; a
        request with none is refused, so every controller and viewer in the log and `list` says who it is"""
        program = _program(msg.get("program"))
        if program is None:
            raise err.ProtocolError(f"`{msg.get('op')}` needs `program`, the name of the program making it "
                                    f"(pysdrlib.open(..., program=NAME); this client sent none)")
        return program

    def _dispatch(self, msg):
        op = msg.get("op")
        if op == protocol.Op.TIME:
            return {"time": time.time()}
        if op == protocol.Op.HELLO:
            from .. import __version__
            why = protocol.mismatch(protocol.VERSION, __version__, msg.get("version"), msg.get("pysdrlib"), "client")
            if why:
                self.log.warning("refused a client at %s: %s", self._request.peer or "this machine", why)
                raise err.ProtocolError(why)
            self.log.info("client at %s: pysdrlib %s, protocol %s", self._request.peer or "this machine", _clean(msg.get("pysdrlib")),
                          _clean(msg.get("version")))
            return {"version": protocol.VERSION, "pysdrlib": __version__, "lease": self.lease, "types": self.types(),
                    "openable": self.openable()}
        if op == protocol.Op.METRICS:
            return self.metrics(msg.get("device"))
        if op == protocol.Op.LIST:
            return {"types": self.types(), "devices": [w.status() for w in self.workers.values()],
                    "available": self.available(), "unanswered": self.unanswered(),
                    "revision": self.attached.revision, "openable": self.openable()}
        if op == protocol.Op.CAPS:
            return self.caps_of(msg.get("device")).json()
        if op == protocol.Op.CHOOSE:
            return {"candidates": self.candidates(msg.get("type"), msg.get("serial"), msg.get("label"), msg.get("need"),
                                                  msg.get("want"))}
        if op == protocol.Op.OPEN:
            program = self._named(msg)
            granted = None
            hosted = set(self.workers)
            if any(msg.get(k) is not None for k in ("serial", "label", "need", "want", "pick")) or msg.get("type") is None:
                worker, token, granted = self.open_matching(
                    msg.get("type"), msg.get("serial"), msg.get("label"), msg.get("need"), msg.get("want"), program,
                    msg.get("init_args", []), msg.get("init_kwargs"), msg.get("wire"), pick=msg.get("pick"), client=True,
                    args=msg.get("args", []), kwargs=msg.get("kwargs"))
                self.log.info("%s: %s opened by %s", worker.id, worker.capabilities.get("name"), self._client(program))
            else:
                worker, token = self._open_type(
                    msg.get("type"), msg.get("init_args", []), msg.get("init_kwargs"),
                    msg.get("args", []), msg.get("kwargs"), wire=msg.get("wire"), program=program)
            if token is not None:
                worker.controller_peer = self._request.peer
            added = worker.id not in hosted    # (not one taken over)
            if added:     # it goes when its client does
                worker.transient = True
            return {"device": worker.id, "added": added, "token": token, "lease": self.lease, "endpoints": worker.endpoints,
                    "type": worker.type, "granted": granted}
        if op == protocol.Op.OPEN_TAP:
            program = self._named(msg)
            parent = self._controller(msg)   # (the controller of the radio makes taps of it)
            if not isinstance(msg.get("channel", 0), int) or not all(isinstance(msg.get(k), (int, float, type(None)))
                                                                      for k in ("offset", "rate")):
                raise err.InvalidValue("a tap's offset and rate are numbers, its channel a whole number")
            worker, token = self.open_tap(parent, msg.get("offset"), msg.get("rate"), msg.get("channel", 0), program)
            worker.controller_peer = self._request.peer
            return {"device": worker.id, "added": True, "token": token, "lease": self.lease, "endpoints": worker.endpoints,
                    "type": worker.type, "granted": None}
        if op == protocol.Op.ATTACH:
            program = self._named(msg)
            worker = self._worker(msg)
            self.log.info("%s: %s attached", worker.id, self._client(program))
            return {"device": worker.id, "type": worker.type, "endpoints": worker.endpoints,
                    "controlled": worker.token is not None, "wire": protocol.wire_name(worker.wire)}
        if op == protocol.Op.CLAIM:
            program = self._named(msg)
            self.log.info("%s: claimed by %s", _clean(msg.get("device")), self._client(program))
            worker = self._worker(msg)
            token = worker.claim(program)
            worker.controller_peer = self._request.peer
            return {"token": token, "lease": self.lease}
        if op == protocol.Op.RELEASE:
            worker = self._controller(msg)
            self.log.info("%s: released by its controller, %s", worker.id, self._client(worker.program))
            worker.release(wait=False)
            return None
        if op == protocol.Op.PING:
            self._controller(msg)
            return {"lease": self.lease}
        if op == protocol.Op.CLOSE:
            worker = self._controller(msg)
            self.log.info("%s: closed by its controller, %s", worker.id, self._client(worker.program))
            self._close_worker(worker)
            return None
        raise ValueError(f"unknown op {op!r}")
