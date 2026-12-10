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
from .. import settings as root_settings
from . import frontends as frontends_mod
from . import inventory
from . import protocol
from . import settings
from .worker import DeviceWorker, Sockets
from .. import choose   # noqa: F401 (what `Server` chooses with)
from ._server_common import OPERATOR_ONLY, _clean, _program   # noqa: F401 (OPERATOR_ONLY is read from here)
from ._server_requests import _Requests
from ._server_choosing import _Choosing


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

class Server(_Requests, _Choosing):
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
        self._advertiser = None
        try:
            self._bind_c2(bind)
            if advertise:
                from .discovery import Advertiser
                self._advertiser = Advertiser(self.endpoint, name=name, kind=kind)
        except BaseException:
            # (a context dropped with a socket open can hang the process in the garbage collector)
            if self._c2 is not None:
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
