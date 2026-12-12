"""pysdrlib server: hosts hardware SDRs for remote clients.

    server = Server("tcp://0.0.0.0:5555", port_range=(6000, 6100))
    server.serve_forever()          # or server.start() ... server.stop()

The C2 socket (the address given to `Server`) manages lifecycle and ownership. Every hosted device
gets its own control socket and RX stream socket on separate ports, each served by its own
threads, so a slow call on one device never blocks another. See `protocol` for the wire format.

Ownership: a device has at most one controller (the holder of its token) and any number of viewers.
Viewers may subscribe to RX and call `get_*` methods. A controller that stops talking to the server
for `lease` seconds loses control: TX stops, RX goes on for viewers, and the device stays open and can be claimed. The
controller has it back if it returns within `settings.server.RECLAIM_GRACE` (a network outage) and nobody claimed it.

Samples reach clients two ways. A client on another machine subscribes to the device's id and gets blocks of samples over
the socket. One on this machine can take them from shared memory instead (see `shm`), which costs the server one copy
of each block however many clients there are: it keeps a ring per streaming channel and tells subscribers when it has
written. The server only does the work of a way someone is using.
"""
import os
import threading
import time

import zmq

from .. import devices
from .. import err
from .. import logger
from .. import choose
from .. import settings as root_settings
from ..base import caps as _caps
from . import frontends as frontends_mod
from . import inventory
from . import protocol
from . import relay as relay_mod
from . import settings
from .relay import RelayWorker
from .taps import TapWorker, host as host_tap
from .worker import DeviceWorker, Sockets


# Drivers that open no radio but reach elsewhere (they bind and connect sockets on the server's machine, or hand over what
# other programs of its user publish): a client gets them only if the operator names them
OPERATOR_ONLY = ("tcpiq", "udpiq", "shm")

_clean = protocol.clean

def _program(name):
    """The program name a client gave, tidied for logs and `list` (None if it gave none)"""
    if name is None:
        return None
    return _clean(name) or None

def _parse_bind(bind: str):
    """-> (scheme, host_or_path, port or None)"""
    scheme, sep, rest = bind.partition("://")
    if not sep or scheme not in ("tcp", "ipc"):
        raise ValueError(f"bind must be tcp://host:port or ipc://path, got {bind!r}")
    if scheme == "ipc":
        return scheme, rest, None
    host, _, port = rest.rpartition(":")
    if not host:
        raise ValueError(f"bind must be tcp://host:port, got {bind!r}")
    return scheme, host, (None if port in ("*", "0", "") else int(port))

def _expand(names) -> list:
    """The drivers `names` (drivers or families) stand for, once each"""
    return list(dict.fromkeys(driver for name in names for driver in devices.members(name)))

class Server:
    def __init__(self, bind=None, port_range=None, devices=None, lease=None, wire="native", shm=True,
                 shm_samples=None, scan_interval=0.0, frontends=None, advertise=False, name=None, kind="server",
                 stats_interval=0.0, max_devices=None, client_args=None, allow_tx=False):
        """
        bind: C2 endpoint, tcp://host:port (port 0 or * picks one; see `endpoint`) or ipc://path; default this machine
            only, tcp://127.0.0.1 at port `pysdrlib.settings.targets.PORT`.
        port_range: (low, high) for the per-device tcp ports; default lets the OS pick.
        devices: device types clients may open; a family name means all its drivers. Default: every driver but
            `OPERATOR_ONLY` (tcpiq, udpiq, shm), each of which is added once the operator opens one or names it in
            `client_args`.
        lease: seconds a controller may be silent before it loses control (0 disables; default `settings.server.LEASE`).
        wire: default RX wire format: "native" (the device's own sample layout), "cf32", "ci8", "ci16", ...
        shm: let clients on this machine take samples from shared memory (the socket still serves the rest).
        shm_samples: samples a shared-memory ring holds (default: a quarter second at the device's top rate).
        scan_interval: seconds between looks at which radios are attached, logging the ones that appear or vanish (0 = never).
        frontends: what sits between each radio and the air (a `frontends.Frontends`, or the path of its TOML file).
        advertise: announce the server on the local network while it serves, for `discovery.discover` (needs zeroconf, and a
            bind other clients can reach such as tcp://0.0.0.0:5555). name: the name it announces (default: the host name).
        kind: what it announces itself as, "server" or "relay".
        stats_interval: seconds between log lines saying what each streaming device published, to how many subscribers,
            and what it dropped (0 = never). `metrics()` (the "metrics" request, `pysdrlib client ADDRESS stats`) has it all.
        max_devices: devices hosted at once (default `settings.server.MAX_DEVICES`); a client that asks for one more gets `err.Busy`.
        client_args: what a client may pass a driver, {type: [argument names]} on top of what the driver's class allows
            (`Device.CLIENT_INIT_ARGS`, `CLIENT_OPEN_ARGS`: for pysdrlib's own, a serial, an index, a UHD radio's `addr` and a
            simulated radio's signal; for another driver, nothing). Anything else is refused, since a driver's arguments name
            hosts, files and device strings: open those with `open_device` (`--open`), or name them here
            (`{"tcpiq": ["host", "port", "sample_format"]}`) to let clients choose them.
        allow_tx: let clients transmit. Without it every radio here is hosted as one that only receives.
        """
        self.log = logger.new("remote.server")
        if bind is None:
            bind = f"tcp://127.0.0.1:{root_settings.targets.PORT}"
        self.scheme, self._host, self._port = _parse_bind(bind)
        self.port_range = tuple(port_range) if port_range else None
        self.allowed = _expand(devices) if devices else None
        self.allow_tx = bool(allow_tx)
        self._named_types = set()                # OPERATOR_ONLY ones the operator opened, or let clients give arguments
        self.max_devices = int(settings.server.MAX_DEVICES if max_devices is None else max_devices)
        self._allowed_args = {}                 # the operator's, by driver
        for name, extra in (client_args or {}).items():
            for driver in _expand([name]):
                self._allowed_args[driver] = (*self._allowed_args.get(driver, ()), *extra)
                self._named_types.add(driver)
        self.lease = float(settings.server.LEASE if lease is None else lease)
        self.frontends = frontends_mod.load(frontends) if isinstance(frontends, (str, os.PathLike)) else (frontends or frontends_mod.Frontends())
        protocol.wire_format(wire) if wire != "native" else None    # validate now
        self.wire = wire
        self.shm = bool(shm)
        self.shm_samples = shm_samples
        self.endpoint = None        # actual C2 endpoint once bound
        self.workers: dict[str, DeviceWorker] = {}
        self.started = time.monotonic()
        self.stats_interval = float(stats_interval)
        self._stats_at = time.monotonic()
        self._stats_last = {}       # dev id -> the metrics the last stats line was worked out from
        self._closing = set()       # ids of devices being closed in the background: not given out again until they are
        self._ctx = zmq.Context()
        self._c2 = None
        self._thread = None
        self._stop = threading.Event()
        self._request = threading.local()   # the request this thread is answering: .peer, where it came from
        self.scan_interval = float(scan_interval)
        self._scan_thread = None
        self.attached = inventory.Attached(self.log)     # the radios on this machine, as of the last scan
        self._net = Sockets(self._ctx, self.scheme, self._host, self.port_range)
        self._bind_c2(bind)
        self._advertiser = None
        if advertise:
            from .discovery import Advertiser
            try:
                self._advertiser = Advertiser(self.endpoint, name=name, kind=kind)
            except BaseException:
                self._c2.close(0)
                self._ctx.term()
                raise

    # --- sockets --- #
    def _bind_c2(self, bind):
        self._c2 = self._net.socket(zmq.ROUTER)
        self._c2.setsockopt(zmq.MAXMSGSIZE, settings.worker.MAX_REQUEST_BYTES)   # (before the bind, to hold)
        if self.scheme == "tcp" and self._port is None:
            port = self._c2.bind_to_random_port(f"tcp://{self._host}")
            self.endpoint = f"tcp://{self._host}:{port}"
        else:
            self._c2.bind(bind)
            self.endpoint = bind

    # --- running --- #
    def start(self):
        """Serve in a background thread"""
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="pysdrlib-c2", daemon=True)
            self._thread.start()
        self._advertise()
        if self.scan_interval > 0 and self._scan_thread is None:
            self._scan_thread = threading.Thread(target=self._scan_loop, name="pysdrlib-scan", daemon=True)
            self._scan_thread.start()
        return self

    def serve_forever(self):
        """Serve in this thread until Ctrl+C or SIGTERM (a service being stopped), then `stop`"""
        if self.scan_interval > 0 and self._scan_thread is None:
            self._scan_thread = threading.Thread(target=self._scan_loop, name="pysdrlib-scan", daemon=True)
            self._scan_thread.start()
        try:
            self._advertise()
            self._run()
        except KeyboardInterrupt:
            pass
        finally:
            self.stop()

    def stop(self):
        """Stop serving and close every hosted device"""
        self._stop.set()
        if self._advertiser is not None:
            try:
                self._advertiser.stop()
            except Exception:
                self.log.exception("withdrawing the announcement failed")
        if self._thread is not None:
            self._thread.join()
            self._thread = None
        if self._scan_thread is not None:
            self._scan_thread.join()
            self._scan_thread = None
        for dev_id in list(self.workers):
            self.workers.pop(dev_id).close()
        if self._c2 is not None:
            self._c2.close(0)
            self._c2 = None
            self._ctx.term()

    def _advertise(self):
        if self._advertiser is not None and not self._stop.is_set():
            self._advertiser.start()

    @property
    def advertised_name(self):
        """The name the server announces on the network (None when not advertising)"""
        return self._advertiser.name if self._advertiser is not None else None

    def __enter__(self):
        return self.start()
    def __exit__(self, *exc):
        self.stop()

    def _run(self):
        from .. import __version__
        self.log.info("serving on %s (pysdrlib %s, protocol %d, lease %gs)", self.endpoint, __version__, protocol.VERSION, self.lease)
        while not self._stop.is_set():
            try:
                if self._c2.poll(settings.server.POLL_MS):
                    frames = self._c2.recv_multipart(copy=False)
                    self._request.peer = protocol.peer_of(frames[-1])
                    frames = [f.bytes for f in frames]
                    ident, req_id, op = frames[0], None, None
                    began = time.monotonic()
                    try:
                        if len(frames) != 2:   # a request is the sender's identity and one frame
                            raise err.ProtocolError(f"a request is one frame, not {len(frames) - 1}")
                        msg = protocol.unpack(frames[1])
                        req_id, op = msg.get("id"), _clean(msg.get("op"))
                        reply = protocol.ok(req_id, self._dispatch(msg))
                    except Exception as e:
                        if not isinstance(e, (err.Error, ValueError, TypeError, KeyError, AttributeError)):
                            self.log.exception("request failed (%s from %s)", op, self._request.peer or "a local client")
                        elif isinstance(e, (err.NotController, err.Busy, err.ProtocolError)):
                            self.log.info("refused %s from %s: %s", op, self._request.peer or "a local client", _clean(e))
                        else:
                            self.log.debug("%s from %s failed: %s", op, self._request.peer or "a local client", _clean(e))
                        reply = protocol.fail(req_id, e)
                    self._c2.send_multipart([ident, reply])
                    took = time.monotonic() - began
                    if took >= settings.server.SLOW_REQUEST:
                        self.log.info("%s from %s took %.1f s", op, self._request.peer or "a local client", took)
                    else:
                        self.log.debug("%s from %s: %.0f ms", op, self._request.peer or "a local client", took * 1000)
                    self._request.peer = None
                    self._credit_leases(took)
                self._expire_leases()
            except zmq.ZMQError:
                if self._stop.is_set():
                    return
            except Exception:   # whatever a peer sends, this thread answers every client of the server
                self.log.exception("the C2 loop failed")
                time.sleep(settings.server.IDLE_SLEEP)
            if self.stats_interval > 0 and time.monotonic() - self._stats_at >= self.stats_interval:
                self._log_stats()

    def _client(self, program=None, default="a client"):
        """The client this request came from, for a log line: its program and where it is"""
        return protocol.describe_client(program, getattr(self._request, "peer", None), default)

    def metrics(self, device=None):
        """{"uptime", "devices": {id: DeviceWorker.metrics()}}: what every hosted device (or just `device`) has passed"""
        workers = [self._worker({"device": device})] if device is not None else list(self.workers.values())
        return {"uptime": time.monotonic() - self.started, "devices": {w.id: w.metrics() for w in workers}}

    def _log_stats(self):
        """One line per streaming device: the rate published since the last line, subscribers, what was lost"""
        now = time.monotonic()
        elapsed, self._stats_at = now - self._stats_at, now
        last, self._stats_last = self._stats_last, {}
        for w in list(self.workers.values()):
            m = self._stats_last[w.id] = w.metrics()
            if not m["streaming"]:
                continue
            before = last.get(w.id, {"rx": {"samples": 0, "bytes": 0}, "device": None})
            rate = (m["rx"]["samples"] - before["rx"]["samples"]) / elapsed
            mbit = (m["rx"]["bytes"] - before["rx"]["bytes"]) * 8 / elapsed / 1e6
            dev, old = m["device"] or {}, before["device"] or {}
            lost = {k: dev.get(k, 0) - old.get(k, 0) for k in ("dropped", "missing")}
            self.log.info("%s: %.2f MS/s published (%.1f Mbit/s on the socket) to %d socket + %d shm subscriber(s); "
                          "device dropped %d, missed %d%s%s", w.id, rate / 1e6, mbit, m["rx"]["socket_subscribers"],
                          m["rx"]["shm_subscribers"], max(0, lost["dropped"]), max(0, lost["missing"]),
                          f"; {m['tx']['refused']} TX blocks refused" if m["tx"]["refused"] else "",
                          f"; controlled by {protocol.describe_client(w.program, w.controller_peer)}" if w.token else "")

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
        while True:
            try:
                self.scan()
            except Exception:
                self.log.exception("looking for radios failed")
            if self._stop.wait(self.scan_interval if self.scan_interval > 0 else 10.0):
                return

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
        # (a bool, the software DDC: of pysdrlib's own drivers, as the rest, and not those that inherit from them)
        safe = ("ddc",) if isinstance(getattr(cls, "ddc", None), property) and cls.DDC and cls.__module__.startswith("pysdrlib.") else ()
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
                    "available": self.available(), "unanswered": self.unanswered()
                    , "openable": self.openable()}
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
